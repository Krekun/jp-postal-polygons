"""Deterministic spatial resolution using Digital Agency Address Base Registry (ABR)."""

from __future__ import annotations

import csv
import io
import re
import zipfile
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import shapely
from pyproj import Transformer
from shapely.geometry import Point
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from jp_postal_polygons.config import SourcesConfig, load_sources_config
from jp_postal_polygons.crosswalk import MunicipalityCrosswalk, load_municipality_crosswalk
from jp_postal_polygons.geometry import (
    COORD_DECIMALS,
    _to_rounded_geojson_and_geom,
    get_utm_transformer,
    project_to_utm,
)
from jp_postal_polygons.match import (
    CrosswalkRecord,
    PostalStatusRecord,
    build_postal_status_records,
)
from jp_postal_polygons.normalize import (
    ParsedPostalRow,
    normalize_relaxed,
    normalize_text,
)
from jp_postal_polygons.split_banchi import (
    MlitBlockPoint,
    SplitPiece,
    SplitRuleSpec,
    _build_towns_by_code,
    _candidate_town_keys,
    _voronoi_split_single_feature,
    load_mlit_block_points,
)

_PAREN_TAIL_RE = re.compile(r"[（(].*$")
_LEADING_OAZA_RE = re.compile(r"^(?:大字|字)")

_SNAP_MAX_DISTANCE_M = 20.0
_EXCLUDED_PARENT_TIERS = frozenset(
    {
        "tier0_override",
        "tier3_remainder",
        "oaza_spatial_split",
        "banchi_split_deferred",
        "tier2_abr_touri_spatial",
        "unresolved_remainder",
        "excluded_no_name",
        "excluded_water_or_empty",
        "water_or_empty",
    }
)
_PRIOR_EXTRA_TIERS = frozenset(
    {
        "split_oaza_spatial",
        "split_voronoi",
        "mlit_oaza_voronoi",
        "unnamed_land_remainder_fallback",
    }
)

_TO_WGS84_TRANSFORMERS: dict[str, Transformer] = {}


@dataclass(frozen=True)
class AbrTownPoint:
    """Representative point from Digital Agency Address Base Registry (ABR) town tables."""

    municipality: str
    machiaza_id: str
    oaza_cho_norm: str
    oaza_cho_relaxed: str
    chome_norm: str
    post_code: str
    is_multi_postcode: bool
    lon: float
    lat: float


def _get_to_wgs84_transformer(srid: str) -> Transformer:
    """Return cached pyproj Transformer from source SRID to EPSG:4326."""
    key = srid.strip().upper() or "EPSG:4612"
    if key not in _TO_WGS84_TRANSFORMERS:
        _TO_WGS84_TRANSFORMERS[key] = Transformer.from_crs(key, "EPSG:4326", always_xy=True)
    return _TO_WGS84_TRANSFORMERS[key]


def load_abr_town_points(
    raw_dir: Path,
    pref_codes: Sequence[str],
    target_municipalities: set[str],
    sources: SourcesConfig | None = None,
) -> list[AbrTownPoint]:
    """Load and join Digital Agency ABR mt_town and mt_town_pos archives for target municipalities."""
    if not pref_codes or not target_municipalities:
        return []

    sources_cfg = sources if sources is not None else load_sources_config()
    points: list[AbrTownPoint] = []

    for pref_code in sorted(set(pref_codes)):
        town_zip = raw_dir / sources_cfg.abr_town_raw_subdir / f"mt_town_pref{pref_code}.csv.zip"
        pos_zip = (
            raw_dir / sources_cfg.abr_town_pos_raw_subdir / f"mt_town_pos_pref{pref_code}.csv.zip"
        )
        if not town_zip.is_file() or not pos_zip.is_file():
            continue

        pos_by_key: dict[tuple[str, str], tuple[float, float]] = {}
        with zipfile.ZipFile(pos_zip, "r") as zf:
            csv_names = sorted(n for n in zf.namelist() if n.lower().endswith(".csv"))
            for csv_name in csv_names:
                with zf.open(csv_name, "r") as raw_fh:
                    reader = csv.DictReader(
                        io.TextIOWrapper(raw_fh, encoding="utf-8-sig", newline="")
                    )
                    for row in reader:
                        lg_code = (row.get("lg_code") or "").strip()
                        muni = lg_code[:5]
                        if muni not in target_municipalities:
                            continue
                        machiaza_id = (row.get("machiaza_id") or "").strip()
                        lon_raw = (row.get("rep_lon") or "").strip()
                        lat_raw = (row.get("rep_lat") or "").strip()
                        if not machiaza_id or not lon_raw or not lat_raw:
                            continue
                        try:
                            raw_lon = float(lon_raw)
                            raw_lat = float(lat_raw)
                        except ValueError:
                            continue
                        srid = (row.get("rep_srid") or "").strip() or "EPSG:4612"
                        if srid.upper() in ("EPSG:4326", "OGC:CRS84", "WGS84"):
                            wgs_lon, wgs_lat = raw_lon, raw_lat
                        else:
                            transformer = _get_to_wgs84_transformer(srid)
                            wgs_lon, wgs_lat = transformer.transform(raw_lon, raw_lat)
                        pos_by_key[(lg_code, machiaza_id)] = (float(wgs_lon), float(wgs_lat))

        if not pos_by_key:
            continue

        with zipfile.ZipFile(town_zip, "r") as zf:
            csv_names = sorted(n for n in zf.namelist() if n.lower().endswith(".csv"))
            for csv_name in csv_names:
                with zf.open(csv_name, "r") as raw_fh:
                    reader = csv.DictReader(
                        io.TextIOWrapper(raw_fh, encoding="utf-8-sig", newline="")
                    )
                    for row in reader:
                        if (row.get("ablt_date") or "").strip() != "":
                            continue
                        lg_code = (row.get("lg_code") or "").strip()
                        muni = lg_code[:5]
                        if muni not in target_municipalities:
                            continue
                        machiaza_id = (row.get("machiaza_id") or "").strip()
                        coords = pos_by_key.get((lg_code, machiaza_id))
                        if coords is None:
                            continue
                        raw_post_code = (row.get("post_code") or "").strip()
                        if not raw_post_code:
                            continue
                        pcs = [pc.strip() for pc in raw_post_code.split(";") if pc.strip()]
                        if not pcs:
                            continue
                        oaza_raw = (row.get("oaza_cho") or "").strip()
                        oaza_norm = normalize_text(oaza_raw)
                        if not oaza_norm:
                            continue
                        oaza_relaxed = normalize_relaxed(oaza_raw)
                        chome_norm = normalize_text((row.get("chome") or "").strip())
                        is_multi = len(pcs) > 1
                        lon, lat = coords
                        for pc in pcs:
                            points.append(
                                AbrTownPoint(
                                    municipality=muni,
                                    machiaza_id=machiaza_id,
                                    oaza_cho_norm=oaza_norm,
                                    oaza_cho_relaxed=oaza_relaxed,
                                    chome_norm=chome_norm,
                                    post_code=pc,
                                    is_multi_postcode=is_multi,
                                    lon=lon,
                                    lat=lat,
                                )
                            )

    points.sort(key=lambda p: (p.municipality, p.machiaza_id, p.post_code, p.lon, p.lat))
    return points


def _effective_town_norm(rec: CrosswalkRecord) -> str:
    """Strip kihon1_prefix and any trailing (...) street/parenthetical suffix."""
    text = rec.s_name_norm
    if rec.match_rule.startswith("kihon1_prefix:"):
        prefix = rec.match_rule.split(":", 1)[1]
        if prefix and text.startswith(prefix):
            text = text[len(prefix) :]
    return _PAREN_TAIL_RE.sub("", text).strip()


def _point_matches_town(pt: AbrTownPoint, eff_town: str, eff_town_relaxed: str) -> bool:
    """Mandatory oaza_cho equality guard preventing cross-town ABR bleed."""
    if pt.oaza_cho_norm == eff_town:
        return True
    if pt.oaza_cho_relaxed == eff_town_relaxed:
        return True
    return bool(pt.chome_norm and pt.oaza_cho_norm + pt.chome_norm == eff_town)


def _empty_abr_metrics() -> dict[str, Any]:
    """Return zeroed ABR resolution metrics dictionary."""
    return {
        "abr_points_loaded": 0,
        "touri_pip_units": 0,
        "touri_pip_features": 0,
        "touri_snap_units": 0,
        "touri_snap_features": 0,
        "touri_bijection_units": 0,
        "touri_bijection_features": 0,
        "touri_multi_postcode_deferred_units": 0,
        "absorbed_town_split_features": 0,
        "absorbed_town_split_pieces": 0,
    }


def resolve_kyoto_touri_with_abr(
    crosswalk: list[CrosswalkRecord],
    postal_status: list[PostalStatusRecord],
    geometries: dict[tuple[str, int], BaseGeometry],
    postal_rows: list[ParsedPostalRow],
    raw_dir: Path,
    ward_names: dict[str, str],
    sources: SourcesConfig | None = None,
    municipality_crosswalk: MunicipalityCrosswalk | Sequence[Any] | None = None,
) -> tuple[list[CrosswalkRecord], list[PostalStatusRecord], list[SplitPiece], dict[str, Any]]:
    """Resolve Kyoto street-address homonyms and ABR-confirmed absorbed towns."""
    touri_munis = {
        rec.municipality for rec in crosswalk if rec.match_tier == "homonym_touri_deferred"
    }
    unmatched_normal_munis = {
        st.municipality
        for st in postal_status
        if st.status == "unmatched" and st.category == "normal"
    }
    target_munis = touri_munis | unmatched_normal_munis
    if not target_munis:
        return list(crosswalk), list(postal_status), [], _empty_abr_metrics()

    sources_cfg = sources if sources is not None else load_sources_config()
    pref_codes = sorted({m[:2] for m in target_munis})
    abr_points = load_abr_town_points(
        raw_dir=raw_dir,
        pref_codes=pref_codes,
        target_municipalities=target_munis,
        sources=sources_cfg,
    )
    if not abr_points:
        return list(crosswalk), list(postal_status), [], _empty_abr_metrics()

    updated_crosswalk = list(crosswalk)

    # Index ABR points per municipality with STRtree for fast spatial queries
    abr_by_muni: dict[str, list[AbrTownPoint]] = defaultdict(list)
    for pt in abr_points:
        abr_by_muni[pt.municipality].append(pt)

    point_geoms_by_muni: dict[str, list[Point]] = {}
    point_tree_by_muni: dict[str, shapely.STRtree] = {}
    for muni, pts in abr_by_muni.items():
        geoms = [Point(pt.lon, pt.lat) for pt in pts]
        point_geoms_by_muni[muni] = geoms
        point_tree_by_muni[muni] = shapely.STRtree(geoms)

    # Logical census unit grouping (KIGO_E atomic resolution)
    unit_indices: dict[tuple[str, str], list[int]] = defaultdict(list)
    for idx, rec in enumerate(updated_crosswalk):
        if rec.match_tier != "homonym_touri_deferred":
            continue
        ukey = (rec.municipality, rec.key_code if rec.key_code else f"row_{rec.source_row}")
        unit_indices[ukey].append(idx)

    unit_geom_map: dict[tuple[str, str], BaseGeometry] = {}
    unit_town_map: dict[tuple[str, str], str] = {}
    unit_candidates_map: dict[tuple[str, str], frozenset[str]] = {}
    group_units_map: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)

    for ukey in sorted(unit_indices):
        muni, _ = ukey
        idxs = unit_indices[ukey]
        first_rec = updated_crosswalk[idxs[0]]
        eff_town = _effective_town_norm(first_rec)
        cands = frozenset(
            pc.strip()
            for idx in idxs
            for pc in updated_crosswalk[idx].conflict_postcodes.split(";")
            if pc.strip()
        )
        part_geoms: list[BaseGeometry] = []
        for idx in idxs:
            raw_geom = geometries.get((muni, updated_crosswalk[idx].source_row))
            if raw_geom is None or raw_geom.is_empty:
                continue
            rounded = _to_rounded_geojson_and_geom(raw_geom, decimals=COORD_DECIMALS)
            if rounded is not None:
                part_geoms.append(rounded[1])
        if not part_geoms or not eff_town or not cands:
            continue

        unit_geom_map[ukey] = part_geoms[0] if len(part_geoms) == 1 else unary_union(part_geoms)
        unit_town_map[ukey] = eff_town
        unit_candidates_map[ukey] = cands
        group_units_map[(muni, eff_town)].append(ukey)

    resolved_pc_by_unit: dict[tuple[str, str], str] = {}
    multi_postcode_units: set[tuple[str, str]] = set()
    touri_pip_units = 0
    touri_pip_features = 0
    touri_snap_units = 0
    touri_snap_features = 0
    touri_bijection_units = 0
    touri_bijection_features = 0

    def _assign_unit(ukey: tuple[str, str], postcode: str, rule_name: str) -> int:
        resolved_pc_by_unit[ukey] = postcode
        idxs = unit_indices[ukey]
        for idx in idxs:
            updated_crosswalk[idx] = replace(
                updated_crosswalk[idx],
                postcode=postcode,
                match_tier="tier2_abr_touri_spatial",
                match_rule=rule_name,
                conflict_postcodes="",
            )
        return len(idxs)

    # Pass ABR-1: Strict point-in-polygon with oaza_cho equality guard
    for ukey in sorted(unit_geom_map):
        muni, _ = ukey
        muni_pts = abr_by_muni.get(muni)
        if not muni_pts:
            continue
        unit_geom = unit_geom_map[ukey]
        eff_town = unit_town_map[ukey]
        eff_town_rel = normalize_relaxed(eff_town)
        cand_set = unit_candidates_map[ukey]
        tree = point_tree_by_muni[muni]
        pt_geoms = point_geoms_by_muni[muni]

        hits: list[AbrTownPoint] = []
        for raw_j in sorted(int(j) for j in tree.query(unit_geom)):
            pt = muni_pts[raw_j]
            if not _point_matches_town(pt, eff_town, eff_town_rel):
                continue
            if unit_geom.covers(pt_geoms[raw_j]):
                hits.append(pt)

        if not hits:
            continue

        single_pcs = {
            pt.post_code for pt in hits if not pt.is_multi_postcode and pt.post_code in cand_set
        }
        has_multi = any(pt.is_multi_postcode for pt in hits)
        if len(single_pcs) == 1 and not has_multi:
            touri_pip_units += 1
            touri_pip_features += _assign_unit(ukey, next(iter(single_pcs)), "abr_touri_pip")
        elif len(single_pcs) > 1 or has_multi:
            multi_postcode_units.add(ukey)

    # Pass ABR-2: <= 20.0m local UTM snap for remaining non-multi units
    for (muni, eff_town), group_units in sorted(group_units_map.items()):
        muni_pts = abr_by_muni.get(muni)
        if not muni_pts:
            continue
        unresolved_units = [ukey for ukey in group_units if ukey not in resolved_pc_by_unit]
        if not unresolved_units:
            continue
        eligible_units = [ukey for ukey in unresolved_units if ukey not in multi_postcode_units]
        if not eligible_units:
            continue

        claimed_pcs = {
            resolved_pc_by_unit[ukey] for ukey in group_units if ukey in resolved_pc_by_unit
        }
        eff_town_rel = normalize_relaxed(eff_town)
        group_cands = frozenset().union(*(unit_candidates_map[ukey] for ukey in unresolved_units))
        cand_pts = [
            pt
            for pt in muni_pts
            if not pt.is_multi_postcode
            and pt.post_code in group_cands
            and pt.post_code not in claimed_pcs
            and _point_matches_town(pt, eff_town, eff_town_rel)
        ]
        if not cand_pts:
            continue

        ref_lon = cand_pts[0].lon
        utm_tf = get_utm_transformer(ref_lon)
        unresolved_utm = {
            ukey: project_to_utm(unit_geom_map[ukey], utm_tf) for ukey in unresolved_units
        }

        snapped_pcs_by_unit: dict[tuple[str, str], set[str]] = defaultdict(set)
        for pt in cand_pts:
            pt_utm = Point(*utm_tf.transform(pt.lon, pt.lat))
            dists = [
                (ukey, float(unresolved_utm[ukey].distance(pt_utm))) for ukey in unresolved_units
            ]
            min_dist = min(d for _, d in dists)
            if min_dist > _SNAP_MAX_DISTANCE_M:
                continue
            closest_units = [ukey for ukey, d in dists if d == min_dist]
            if len(closest_units) != 1:
                continue
            closest_u = closest_units[0]
            if closest_u in multi_postcode_units:
                continue
            if pt.post_code in unit_candidates_map[closest_u]:
                snapped_pcs_by_unit[closest_u].add(pt.post_code)

        for ukey in sorted(eligible_units):
            matched_pcs = snapped_pcs_by_unit.get(ukey, set())
            if len(matched_pcs) == 1:
                touri_snap_units += 1
                touri_snap_features += _assign_unit(
                    ukey, next(iter(matched_pcs)), "abr_touri_snap_20m"
                )

    # Pass ABR-3: Bijection last-1 deduction within exact-candidate groups
    for (_muni, _eff_town), group_units in sorted(group_units_map.items()):
        cand_sets = {unit_candidates_map[ukey] for ukey in group_units}
        if len(cand_sets) != 1:
            continue
        shared_cands = next(iter(cand_sets))
        if len(shared_cands) < 2 or len(group_units) != len(shared_cands):
            continue
        if any(ukey in multi_postcode_units for ukey in group_units):
            continue

        resolved_in_group = [ukey for ukey in group_units if ukey in resolved_pc_by_unit]
        unresolved_in_group = [ukey for ukey in group_units if ukey not in resolved_pc_by_unit]
        resolved_pcs = {resolved_pc_by_unit[ukey] for ukey in resolved_in_group}

        if (
            len(resolved_in_group) == len(shared_cands) - 1
            and len(resolved_pcs) == len(shared_cands) - 1
            and resolved_pcs.issubset(shared_cands)
            and len(unresolved_in_group) == 1
        ):
            rem_pc = next(iter(shared_cands - resolved_pcs))
            touri_bijection_units += 1
            touri_bijection_features += _assign_unit(
                unresolved_in_group[0], rem_pc, "abr_touri_bijection_last1"
            )

    # Pass ABR-4: Absorbed town split inside already-matched single e-Stat polygon
    abr_split_pieces: list[SplitPiece] = []
    absorbed_town_split_features = 0

    unmatched_normal_rows: dict[tuple[str, str], ParsedPostalRow] = {}
    unmatched_status_keys = {
        (st.municipality, st.postcode)
        for st in postal_status
        if st.status == "unmatched" and st.category == "normal"
    }
    if unmatched_status_keys:
        for prow in postal_rows:
            key = (prow.municipality, prow.postcode)
            if (
                key in unmatched_status_keys
                and prow.category == "normal"
                and key not in unmatched_normal_rows
            ):
                unmatched_normal_rows[key] = prow

    if unmatched_normal_rows:
        key_code_counts: Counter[tuple[str, str]] = Counter(
            (rec.municipality, rec.key_code) for rec in updated_crosswalk if rec.key_code
        )
        cw_indices_by_muni: dict[str, list[int]] = defaultdict(list)
        for idx, rec in enumerate(updated_crosswalk):
            cw_indices_by_muni[rec.municipality].append(idx)

        # Group candidate (muni, parent_idx) -> list of (child_pc, child_base_town_norm)
        parent_candidates: dict[tuple[str, int], list[tuple[str, str]]] = defaultdict(list)
        parent_geom_cache: dict[tuple[str, int], BaseGeometry] = {}

        for muni, child_pc in sorted(unmatched_normal_rows):
            prow = unmatched_normal_rows[(muni, child_pc)]
            muni_pts = abr_by_muni.get(muni)
            if not muni_pts:
                continue
            child_base_norm = prow.base_town_norm
            child_base_rel = normalize_relaxed(child_base_norm)
            matching_child_pts = [
                pt
                for pt in muni_pts
                if pt.post_code == child_pc
                and not pt.is_multi_postcode
                and _point_matches_town(pt, child_base_norm, child_base_rel)
            ]
            if not matching_child_pts:
                continue

            for idx in cw_indices_by_muni.get(muni, ()):
                parent_rec = updated_crosswalk[idx]
                if not parent_rec.postcode or parent_rec.match_tier in _EXCLUDED_PARENT_TIERS:
                    continue
                if parent_rec.key_code and key_code_counts[(muni, parent_rec.key_code)] > 1:
                    continue
                if parent_rec.postcode == child_pc:
                    continue

                cache_key = (muni, idx)
                if cache_key not in parent_geom_cache:
                    raw_geom = geometries.get((muni, parent_rec.source_row))
                    if raw_geom is None or raw_geom.is_empty:
                        continue
                    rounded = _to_rounded_geojson_and_geom(raw_geom, decimals=COORD_DECIMALS)
                    if rounded is None:
                        continue
                    parent_geom_cache[cache_key] = rounded[1]
                parent_geom = parent_geom_cache[cache_key]

                if any(parent_geom.covers(Point(pt.lon, pt.lat)) for pt in matching_child_pts):
                    parent_candidates[cache_key].append((child_pc, child_base_norm))

        if parent_candidates:
            muni_cw = (
                municipality_crosswalk
                if municipality_crosswalk is not None
                else load_municipality_crosswalk()
            )
            towns_by_code = _build_towns_by_code(postal_rows)
            merged_wards = {
                prow.municipality: prow.city_name
                for prow in postal_rows
                if prow.municipality and prow.city_name
            }
            merged_wards.update(ward_names)

            # Group parent candidates by prefecture so each MLIT 20.0a ZIP is read at most once
            parents_by_pref: dict[str, list[tuple[str, int]]] = defaultdict(list)
            for muni, parent_idx in sorted(parent_candidates):
                parents_by_pref[muni[:2]].append((muni, parent_idx))

            for pref_code, pref_parents in sorted(parents_by_pref.items()):
                mlit_zip_path = (
                    raw_dir
                    / sources_cfg.mlit_isj_raw_subdir
                    / f"{pref_code}000-{sources_cfg.mlit_isj_version}.zip"
                )
                if not mlit_zip_path.is_file():
                    continue

                # Build targeted SplitRuleSpec map for all parent & child town names in this pref
                postal_towns_by_muni_pc: dict[tuple[str, str], set[str]] = defaultdict(set)
                for prow in postal_rows:
                    if prow.municipality[:2] != pref_code:
                        continue
                    if prow.category in ("building_floor", "remainder"):
                        continue
                    if prow.base_town_norm:
                        postal_towns_by_muni_pc[(prow.municipality, prow.postcode)].add(
                            prow.base_town_norm
                        )
                    for exp in prow.expanded_towns_norm:
                        if exp:
                            postal_towns_by_muni_pc[(prow.municipality, prow.postcode)].add(exp)

                pref_rules: dict[tuple[str, str], SplitRuleSpec] = {}
                for muni, parent_idx in pref_parents:
                    parent_rec = updated_crosswalk[parent_idx]
                    ward_name = parent_rec.ward_name or merged_wards.get(muni, "")
                    parent_eff = _effective_town_norm(parent_rec)
                    parent_rule = SplitRuleSpec(
                        municipality=muni,
                        ward_name=ward_name,
                        town_norm=parent_eff,
                        explicit_rules=(),
                        catchall_postcode=parent_rec.postcode,
                        fallback_postcode=parent_rec.postcode,
                    )
                    parent_keys = set(_candidate_town_keys(parent_rec))
                    if parent_eff:
                        parent_keys.add(parent_eff)
                    for ptown in postal_towns_by_muni_pc.get((muni, parent_rec.postcode), ()):
                        parent_keys.add(ptown)
                    for pkey in list(parent_keys):
                        stripped_p = _LEADING_OAZA_RE.sub("", pkey)
                        if stripped_p:
                            parent_keys.add(stripped_p)
                    for pkey in sorted(parent_keys):
                        pref_rules.setdefault((muni, pkey), parent_rule)

                    for child_pc, child_base_norm in parent_candidates[(muni, parent_idx)]:
                        child_rule = SplitRuleSpec(
                            municipality=muni,
                            ward_name=ward_name,
                            town_norm=child_base_norm,
                            explicit_rules=(),
                            catchall_postcode=child_pc,
                            fallback_postcode=child_pc,
                        )
                        child_keys = {child_base_norm}
                        stripped_c = _LEADING_OAZA_RE.sub("", child_base_norm)
                        if stripped_c:
                            child_keys.add(stripped_c)
                        for ckey in sorted(child_keys):
                            pref_rules.setdefault((muni, ckey), child_rule)

                mlit_pts = load_mlit_block_points(
                    mlit_zip_path=mlit_zip_path,
                    rules_by_town=pref_rules,
                    wards=merged_wards,
                    municipality_crosswalk=muni_cw,
                )
                mlit_by_muni: dict[str, list[MlitBlockPoint]] = defaultdict(list)
                for mp in mlit_pts:
                    mlit_by_muni[mp.municipality].append(mp)

                for muni, parent_idx in pref_parents:
                    parent_rec = updated_crosswalk[parent_idx]
                    parent_geom = parent_geom_cache[(muni, parent_idx)]
                    muni_mlit = mlit_by_muni.get(muni, [])
                    if not muni_mlit:
                        continue

                    child_pc_set = {pc for pc, _ in parent_candidates[(muni, parent_idx)]}
                    allowed_pcs = {parent_rec.postcode} | child_pc_set
                    inside_mlit = [
                        mp
                        for mp in muni_mlit
                        if mp.postcode in allowed_pcs and parent_geom.covers(Point(mp.lon, mp.lat))
                    ]
                    present_pcs = {mp.postcode for mp in inside_mlit}
                    confirmed_child_pcs = present_pcs & child_pc_set
                    if parent_rec.postcode not in present_pcs or not confirmed_child_pcs:
                        continue

                    confirmed_allowed = {parent_rec.postcode} | confirmed_child_pcs
                    confirmed_pts = [mp for mp in inside_mlit if mp.postcode in confirmed_allowed]
                    parent_eff = _effective_town_norm(parent_rec)
                    ward_name = parent_rec.ward_name or merged_wards.get(muni, "")

                    pieces = _voronoi_split_single_feature(
                        rec=parent_rec,
                        feat_geom=parent_geom,
                        town_norm=parent_eff or parent_rec.s_name_norm,
                        pts=confirmed_pts,
                        towns_by_code=towns_by_code,
                        ward_name=ward_name,
                    )
                    tagged = [
                        replace(p, split_method="abr_mlit_absorbed_town_voronoi") for p in pieces
                    ]
                    piece_pcs = {p.postcode for p in tagged}
                    if (
                        len(tagged) >= 2
                        and parent_rec.postcode in piece_pcs
                        and bool(piece_pcs & confirmed_child_pcs)
                    ):
                        abr_split_pieces.extend(tagged)
                        updated_crosswalk[parent_idx] = replace(
                            parent_rec,
                            postcode="",
                            match_tier="oaza_spatial_split",
                            match_rule="abr_absorbed_town_split",
                            conflict_postcodes=";".join(sorted(piece_pcs)),
                        )
                        absorbed_town_split_features += 1

    # Preserve prior extra split pieces reflected in input postal_status + append new ABR pieces
    prior_extra_set: set[tuple[str, str, str]] = set()
    for ps in postal_status:
        if ps.matched_polygon_count <= 0 or not ps.match_tiers:
            continue
        for tier in ps.match_tiers.split(";"):
            t_clean = tier.strip()
            if t_clean in _PRIOR_EXTRA_TIERS:
                prior_extra_set.add((ps.municipality, ps.postcode, t_clean))

    combined_extra = sorted(prior_extra_set) + [
        (p.municipality, p.postcode, "abr_mlit_absorbed_town_voronoi") for p in abr_split_pieces
    ]
    updated_status = build_postal_status_records(
        crosswalk=updated_crosswalk,
        postal_rows=postal_rows,
        wards=ward_names,
        extra_matched_pieces=combined_extra,
    )

    summary = {
        "abr_points_loaded": len(abr_points),
        "touri_pip_units": touri_pip_units,
        "touri_pip_features": touri_pip_features,
        "touri_snap_units": touri_snap_units,
        "touri_snap_features": touri_snap_features,
        "touri_bijection_units": touri_bijection_units,
        "touri_bijection_features": touri_bijection_features,
        "touri_multi_postcode_deferred_units": len(multi_postcode_units),
        "absorbed_town_split_features": absorbed_town_split_features,
        "absorbed_town_split_pieces": len(abr_split_pieces),
    }
    return updated_crosswalk, updated_status, abr_split_pieces, summary
