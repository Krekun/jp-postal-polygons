"""Deterministic spatial rescue and splitting using MLIT 19.0b oaza and 20.0a koaza points."""

from __future__ import annotations

import csv
import io
import re
import zipfile
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import shapely
from shapely.geometry import Point
from shapely.geometry.base import BaseGeometry

from jp_postal_polygons.config import SourcesConfig, load_sources_config
from jp_postal_polygons.crosswalk import (
    MunicipalityCrosswalk,
    load_municipality_crosswalk,
    resolve_mlit_ward_municipality,
)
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
    build_pure_koaza_catchall_by_base,
    koaza_overlaps_explicit_tokens,
)
from jp_postal_polygons.normalize import (
    ParsedPostalRow,
    is_whole_municipality_ichien,
    normalize_relaxed,
    normalize_relaxed_variants,
    normalize_text,
    strip_chome,
)
from jp_postal_polygons.split_banchi import (
    MlitBlockPoint,
    SplitPiece,
    SplitRuleSpec,
    _build_towns_by_code,
    _candidate_town_keys,
    _coerce_crosswalk,
    _load_mlit_oaza_points,
    _OazaPoint,
    _voronoi_split_single_feature,
    load_mlit_block_points,
)

_LEADING_OAZA_RE = re.compile(r"^(?:大字|字)")
_PAREN_ANY_RE = re.compile(r"[（(][^）)]*[）)]")
_SUFFIX_MUNI_TOWN_RE = re.compile(r"(?:町|村)$")
_NUMERIC_PAREN_TOK_RE = re.compile(
    r"^[0-9０-９一二三四五六七八九十百〇~〜～\-−‐・,番地号のみ以上以下以降以外その他\s]+$"
)
_SB2_MIN_INTERIOR_DIST_M = 15.0
_SB2_MIN_20A_POINTS = 5
_EXCLUDED_SB2_HOST_TIERS = frozenset(
    {
        "tier0_override",
        "tier3_remainder",
        "oaza_spatial_split",
        "tier2_oaza_spatial",
        "banchi_split_deferred",
        "unresolved_remainder",
        "excluded_no_name",
        "excluded_water_or_empty",
        "water_or_empty",
    }
)


def _extract_name_root(s_name_norm: str, match_rule: str = "") -> str:
    """Extract normalized root town name for spatial parent-child consistency checks."""
    text = s_name_norm
    if match_rule.startswith("kihon1_prefix:"):
        prefix = match_rule.split(":", 1)[1]
        if prefix and text.startswith(prefix):
            text = text[len(prefix) :]
    text = _PAREN_ANY_RE.sub("", text)
    text = _LEADING_OAZA_RE.sub("", text)
    work = re.sub(r"^大字", "", text)
    if "字" in work:
        aza_idx = work.index("字")
        if aza_idx >= 2:
            text = work[:aza_idx]
    text = strip_chome(text)
    stripped_suffix = _SUFFIX_MUNI_TOWN_RE.sub("", text)
    if len(stripped_suffix) >= 2:
        text = stripped_suffix
    return text


def _load_mlit_20a_koaza_points(
    mlit_zip_path: Path,
    target_munis: set[str],
    wards: dict[str, str],
    municipality_crosswalk: MunicipalityCrosswalk | Sequence[Any] | None = None,
) -> dict[str, list[tuple[_OazaPoint, str]]]:
    """Load mean centroids per (municipality, oaza, koaza) from MLIT 20.0a ISJ archive.

    例: 02210 青森県平川市「大光寺」14小字、42208 長崎県松浦市「志佐町」6小字(免)、
    23229 愛知県豊明市「沓掛町」76小字のように 19.0b には大字1点しか無いが 20.0a
    「小字・通称名」列に小字別の街区・地番点群が揃う自治体を空間救援するために使う。
    16000-20.0a.zip 等で列順が県により異なるため必ず csv.DictReader のヘッダ名で参照する。
    """
    if not mlit_zip_path.is_file():
        return {}
    cw_obj = _coerce_crosswalk(municipality_crosswalk)
    ward_to_code: dict[str, str] = {name: code for code, name in wards.items() if name}
    sums: dict[tuple[str, str, str], list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])

    with zipfile.ZipFile(mlit_zip_path, "r") as zf:
        csv_names = sorted(name for name in zf.namelist() if name.lower().endswith(".csv"))
        for csv_name in csv_names:
            with zf.open(csv_name, "r") as raw_fh:
                reader = csv.DictReader(
                    io.TextIOWrapper(raw_fh, encoding="cp932", errors="replace", newline="")
                )
                for row in reader:
                    koaza_raw = (row.get("小字・通称名") or "").strip()
                    if not koaza_raw:
                        continue
                    oaza_raw = (row.get("大字・丁目名") or row.get("大字町丁目名") or "").strip()
                    oaza_norm = normalize_text(oaza_raw)
                    koaza_norm = normalize_text(koaza_raw)
                    if not oaza_norm or not koaza_norm:
                        continue
                    ward_name_raw = (row.get("市区町村名") or "").strip()
                    muni = ward_to_code.get(ward_name_raw, "")
                    if not muni and cw_obj is not None and cw_obj.rules and ward_name_raw:
                        muni = (
                            resolve_mlit_ward_municipality(
                                ward_name_raw, oaza_norm, cw_obj, ward_to_code
                            )
                            or ""
                        )
                    if not muni or muni not in target_munis:
                        continue
                    lon_raw = (row.get("経度") or "").strip()
                    lat_raw = (row.get("緯度") or "").strip()
                    if not lon_raw or not lat_raw:
                        continue
                    acc = sums[(muni, oaza_norm, koaza_norm)]
                    acc[0] += float(lon_raw)
                    acc[1] += float(lat_raw)
                    acc[2] += 1.0

    by_muni: dict[str, list[tuple[_OazaPoint, str]]] = defaultdict(list)
    for (muni, oaza_norm, koaza_norm), (sum_lon, sum_lat, cnt) in sorted(sums.items()):
        combined = normalize_text(f"{oaza_norm}{koaza_norm}")
        pt = _OazaPoint(
            municipality=muni,
            town_raw=f"{oaza_norm}{koaza_norm}",
            town_norm=combined,
            lon=round(sum_lon / cnt, COORD_DECIMALS),
            lat=round(sum_lat / cnt, COORD_DECIMALS),
        )
        by_muni[muni].append((pt, oaza_norm))
    return dict(by_muni)


def _resolve_muni_oaza_points(
    oaza_points: list[_OazaPoint],
    muni_postal_rows: list[ParsedPostalRow],
    koaza_20a_points: Sequence[tuple[_OazaPoint, str]] = (),
) -> list[tuple[_OazaPoint, str]]:
    """Resolve MLIT 19.0b oaza points and 20.0a koaza centroids to unique postcodes."""
    muni_row_count = len(muni_postal_rows)
    strict_map: dict[str, set[str]] = defaultdict(set)
    relaxed_map: dict[str, set[str]] = defaultdict(set)
    chome_parent_map: dict[str, set[str]] = defaultdict(set)
    koaza_paren_strict: dict[str, set[str]] = defaultdict(set)
    koaza_paren_rel: dict[str, set[str]] = defaultdict(set)
    normal_only_map: dict[str, set[str]] = defaultdict(set)
    numeric_banchi_bases: set[str] = set()
    chome_only_bases: set[str] = set()
    all_town_bases: set[str] = set()

    for prow in muni_postal_rows:
        if prow.category in ("building_floor", "remainder", "homonym_touri"):
            continue
        if is_whole_municipality_ichien(prow.town_raw, muni_row_count):
            continue
        b_str = _LEADING_OAZA_RE.sub("", prow.base_town_norm)
        for b_key in dict.fromkeys(b for b in (prow.base_town_norm, b_str) if b):
            all_town_bases.add(b_key)
        if prow.category == "chome_only":
            if prow.base_town_norm:
                chome_only_bases.add(prow.base_town_norm)
            if b_str:
                chome_only_bases.add(b_str)
        if prow.category == "normal":
            normal_only_map[prow.base_town_norm].add(prow.postcode)
            if b_str:
                normal_only_map[b_str].add(prow.postcode)
        if prow.category == "banchi_split" and prow.paren_detail and not prow.is_other_catchall:
            base_str = b_str
            detail_norm = normalize_text(prow.paren_detail)
            has_koaza_tok = False
            for part in re.split(r"[、・,]", detail_norm):
                tok = part.strip()
                if not tok or tok == "その他" or _NUMERIC_PAREN_TOK_RE.match(tok):
                    continue
                if tok.endswith(("丁目", "番地", "番", "号")):
                    continue
                has_koaza_tok = True
                for b_name in dict.fromkeys(b for b in (prow.base_town_norm, base_str) if b):
                    for key_str in (f"{b_name}字{tok}", f"{b_name}{tok}"):
                        koaza_paren_strict[key_str].add(prow.postcode)
                        koaza_paren_rel[normalize_relaxed(key_str)].add(prow.postcode)
            if not has_koaza_tok:
                numeric_banchi_bases.add(prow.base_town_norm)
                if base_str:
                    numeric_banchi_bases.add(base_str)

        candidates = (
            prow.expanded_towns_norm if prow.expanded_towns_norm else (prow.base_town_norm,)
        )
        for cand in candidates:
            if not cand:
                continue
            strict_map[cand].add(prow.postcode)
            stripped = _LEADING_OAZA_RE.sub("", cand)
            if stripped:
                strict_map[stripped].add(prow.postcode)
            parent = strip_chome(cand)
            if parent:
                chome_parent_map[parent].add(prow.postcode)
            for rel_var in normalize_relaxed_variants(cand):
                if rel_var:
                    relaxed_map[rel_var].add(prow.postcode)

    pure_other_catchall_map = build_pure_koaza_catchall_by_base(
        muni_postal_rows, muni_row_count=muni_row_count
    )

    def _lookup_postcode(pt: _OazaPoint, oaza_hint: str = "") -> str:
        pt_stripped = _LEADING_OAZA_RE.sub("", pt.town_norm) or pt.town_norm
        for key in (pt.town_norm, pt_stripped):
            pcs = strict_map.get(key)
            if pcs and len(pcs) == 1:
                return next(iter(pcs))

        for rel_var in normalize_relaxed_variants(pt.town_norm):
            pcs = relaxed_map.get(rel_var)
            if pcs and len(pcs) == 1:
                return next(iter(pcs))

        for key in (strip_chome(pt.town_norm), strip_chome(pt_stripped)):
            pcs = chome_parent_map.get(key)
            if pcs and len(pcs) == 1:
                return next(iter(pcs))

        for key in (pt.town_norm, pt_stripped):
            pcs = koaza_paren_strict.get(key)
            if pcs and len(pcs) == 1:
                return next(iter(pcs))
        for rel_var in normalize_relaxed_variants(pt.town_norm):
            pcs = koaza_paren_rel.get(rel_var)
            if pcs and len(pcs) == 1:
                return next(iter(pcs))

        # 23229 豊明市「沓掛町」(normal)＋「沓掛町（勅使）」および 04102 仙台市宮城野区「岩切」(normal)
        # のように親大字が一意の normal 郵便番号（かつ競合する別子町名に一致しない）または純粋小字の
        # （その他）キャッチオールである残余 20.0a 小字点を親郵便番号へ解決する。
        if oaza_hint:
            oaza_stripped = _LEADING_OAZA_RE.sub("", oaza_hint) or oaza_hint
            if (
                oaza_hint not in numeric_banchi_bases
                and oaza_stripped not in numeric_banchi_bases
                and oaza_hint not in chome_only_bases
                and oaza_stripped not in chome_only_bases
            ):
                for key in dict.fromkeys((oaza_hint, oaza_stripped)):
                    has_competing_prefix = any(
                        len(b) > len(key)
                        and b.startswith(key)
                        and (pt.town_norm.startswith(b) or pt_stripped.startswith(b))
                        for b in all_town_bases
                    )
                    if has_competing_prefix:
                        continue
                    pcs = normal_only_map.get(key)
                    if pcs and len(pcs) == 1:
                        return next(iter(pcs))
                    catchall_info = pure_other_catchall_map.get(key)
                    if catchall_info is not None:
                        catchall_pc, toks = catchall_info
                        koaza_tail = (
                            pt.town_norm[len(oaza_hint) :]
                            if pt.town_norm.startswith(oaza_hint)
                            else (pt_stripped[len(key) :] if pt_stripped.startswith(key) else "")
                        )
                        if koaza_tail and not koaza_overlaps_explicit_tokens(koaza_tail, toks):
                            return catchall_pc
        return ""

    resolved: list[tuple[_OazaPoint, str]] = []
    seen_coords: set[tuple[str, float, float, str]] = set()
    for pt in oaza_points:
        postcode = _lookup_postcode(pt)
        if postcode:
            sig = (postcode, pt.lon, pt.lat, pt.town_norm)
            if sig not in seen_coords:
                seen_coords.add(sig)
                resolved.append((pt, postcode))
    for pt, oaza_hint in koaza_20a_points:
        postcode = _lookup_postcode(pt, oaza_hint=oaza_hint)
        if postcode:
            sig = (postcode, pt.lon, pt.lat, pt.town_norm)
            if sig not in seen_coords:
                seen_coords.add(sig)
                resolved.append((pt, postcode))

    return resolved


def resolve_oaza_koaza_spatial(
    crosswalk: list[CrosswalkRecord],
    postal_status: list[PostalStatusRecord],
    geometries: dict[tuple[str, int], BaseGeometry],
    postal_rows: list[ParsedPostalRow],
    raw_dir: Path,
    ward_names: dict[str, str],
    sources: SourcesConfig | None = None,
    municipality_crosswalk: MunicipalityCrosswalk | Sequence[Any] | None = None,
) -> tuple[list[CrosswalkRecord], list[PostalStatusRecord], list[SplitPiece], dict[str, Any]]:
    """Rescue unmatched/remainder features and parent-absorbed koazas via MLIT 19.0b points.

    - Pass S-A (remainder/unmatched 空間救済): 平成合併で同名衝突（坂井市「新庄」等）や
      大字のみ e-Stat（江南市 43件 / 吉野川市 23件 等）のために `tier3_remainder` に流れた
      ポリゴンへ MLIT 19.0b 点を落とし、1郵便番号なら直接確定、複数なら Voronoi 分割する。
      ※ 東京都大田区「多摩川河川敷（下流）」のように未マッチ郵便番号が無い自治体での
      対岸点誤吸収を防ぐため、「当該点が未マッチ郵便番号」または「小地域名ルートが一致」
      のいずれかを満たす点のみ採用する。
    - Pass S-B (親大字ポリゴン内の未マッチ小字分割): 愛知県稲沢市「赤池町」→「赤池裏田町」等・
      「下津鞍掛町」→「下津油田町」等、京都市左京区「修学院馬場脇町」→「修学院安養坊」等の
      ように親大字だけが既マッチで子小字が同一ポリゴン内に含まれる場合、接頭辞整合ガード
      （「長束町」vs「奥田井之下町」等の隣接誤取り込み防止）付きで親シード＋子小字 Voronoi 分割する。
    """
    unmatched_pcs_by_muni: dict[str, set[str]] = defaultdict(set)
    unmatched_normal_pcs_by_muni: dict[str, set[str]] = defaultdict(set)
    for st in postal_status:
        is_koaza_deferred = (
            st.status == "banchi_split_deferred"
            and bool(st.paren_detail)
            and not _NUMERIC_PAREN_TOK_RE.match(normalize_text(st.paren_detail))
        )
        if (st.status == "unmatched" or is_koaza_deferred) and st.category not in (
            "building_floor",
            "remainder",
            "homonym_touri",
        ):
            unmatched_pcs_by_muni[st.municipality].add(st.postcode)
            if st.status == "unmatched" and st.category == "normal":
                unmatched_normal_pcs_by_muni[st.municipality].add(st.postcode)

    if not unmatched_pcs_by_muni:
        return (
            list(crosswalk),
            list(postal_status),
            [],
            {
                "target_municipalities": 0,
                "remainder_rescued_1to1": 0,
                "remainder_split_features": 0,
                "parent_koaza_split_features": 0,
                "parent_cluster_split_features": 0,
                "spatial_split_pieces": 0,
            },
        )

    sources_cfg = sources if sources is not None else load_sources_config()
    muni_cw = (
        municipality_crosswalk
        if municipality_crosswalk is not None
        else load_municipality_crosswalk()
    )
    towns_by_code = _build_towns_by_code(postal_rows)

    postal_rows_by_muni: dict[str, list[ParsedPostalRow]] = defaultdict(list)
    for prow in postal_rows:
        postal_rows_by_muni[prow.municipality].append(prow)

    target_munis_by_pref: dict[str, set[str]] = defaultdict(set)
    for muni in unmatched_pcs_by_muni:
        target_munis_by_pref[muni[:2]].add(muni)

    merged_wards = {
        prow.municipality: prow.city_name
        for prow in postal_rows
        if prow.municipality and prow.city_name
    }
    merged_wards.update(ward_names)

    oaza_by_pref: dict[str, dict[str, list[_OazaPoint]]] = {}
    koaza_20a_by_pref: dict[str, dict[str, list[tuple[_OazaPoint, str]]]] = {}
    for pref_code, munis_in_pref in sorted(target_munis_by_pref.items()):
        oaza_zip_path = (
            raw_dir
            / sources_cfg.mlit_oaza_isj_raw_subdir
            / f"{pref_code}000-{sources_cfg.mlit_oaza_isj_version}.zip"
        )
        if oaza_zip_path.is_file():
            oaza_by_pref[pref_code] = _load_mlit_oaza_points(
                oaza_zip_path=oaza_zip_path,
                target_munis=munis_in_pref,
                wards=merged_wards,
                municipality_crosswalk=muni_cw,
            )
        else:
            oaza_by_pref[pref_code] = {}

        mlit_20a_path = (
            raw_dir
            / sources_cfg.mlit_isj_raw_subdir
            / f"{pref_code}000-{sources_cfg.mlit_isj_version}.zip"
        )
        koaza_20a_by_pref[pref_code] = _load_mlit_20a_koaza_points(
            mlit_zip_path=mlit_20a_path,
            target_munis=munis_in_pref,
            wards=merged_wards,
            municipality_crosswalk=muni_cw,
        )

    updated_crosswalk = list(crosswalk)
    cw_indices_by_muni: dict[str, list[int]] = defaultdict(list)
    for idx, rec in enumerate(updated_crosswalk):
        cw_indices_by_muni[rec.municipality].append(idx)
    key_code_counts: Counter[tuple[str, str]] = Counter(
        (rec.municipality, rec.key_code) for rec in updated_crosswalk if rec.key_code
    )

    spatial_pieces: list[SplitPiece] = []
    remainder_rescued_1to1 = 0
    remainder_split_features = 0
    parent_koaza_split_features = 0
    parent_cluster_split_features = 0
    sb2_candidates_by_pref: dict[
        str,
        list[
            tuple[
                str,
                int,
                BaseGeometry,
                list[tuple[_OazaPoint, str]],
                list[tuple[_OazaPoint, str]],
            ]
        ],
    ] = defaultdict(list)

    for muni in sorted(unmatched_pcs_by_muni.keys()):
        oaza_pts = oaza_by_pref.get(muni[:2], {}).get(muni, [])
        koaza_20a_pts = koaza_20a_by_pref.get(muni[:2], {}).get(muni, [])
        if not oaza_pts and not koaza_20a_pts:
            continue

        muni_prows = postal_rows_by_muni.get(muni, [])
        resolved_oaza = _resolve_muni_oaza_points(
            oaza_pts, muni_prows, koaza_20a_points=koaza_20a_pts
        )
        if not resolved_oaza:
            continue

        point_geoms = [Point(pt.lon, pt.lat) for pt, _ in resolved_oaza]
        point_tree = shapely.STRtree(point_geoms)
        unmatched_pcs = set(unmatched_pcs_by_muni[muni])
        ward_name = ward_names.get(muni, "")

        # Pass S-A: Rescue tier3_remainder / unmatched e-Stat polygons
        for idx in cw_indices_by_muni.get(muni, ()):
            rec = updated_crosswalk[idx]
            if rec.match_tier not in ("tier3_remainder", "unmatched"):
                continue
            raw_geom = geometries.get((muni, rec.source_row))
            if raw_geom is None or raw_geom.is_empty:
                continue
            rounded = _to_rounded_geojson_and_geom(raw_geom, decimals=COORD_DECIMALS)
            if rounded is None:
                continue
            _, clean_geom = rounded

            cand_indices = point_tree.query(clean_geom)
            if len(cand_indices) == 0:
                continue

            s_root = _extract_name_root(rec.s_name_norm, rec.match_rule)
            kept_pts: list[MlitBlockPoint] = []
            for raw_j in sorted(int(j) for j in cand_indices):
                pt, pc = resolved_oaza[raw_j]
                if not clean_geom.covers(point_geoms[raw_j]):
                    continue
                pt_root = _extract_name_root(pt.town_norm)
                name_related = (
                    len(s_root) >= 2
                    and len(pt_root) >= 2
                    and (
                        pt_root.endswith(s_root)
                        or s_root.endswith(pt_root)
                        or pt_root.startswith(s_root)
                        or s_root.startswith(pt_root)
                    )
                )
                if pc not in unmatched_pcs and not name_related:
                    continue
                kept_pts.append(
                    MlitBlockPoint(
                        municipality=muni,
                        ward_name=rec.ward_name or ward_name,
                        town_norm=pt.town_norm,
                        ban=0,
                        ban_raw=pt.town_raw,
                        lon=pt.lon,
                        lat=pt.lat,
                        postcode=pc,
                        has_go_level_approx=False,
                        unassigned_ban=False,
                    )
                )

            distinct_pcs = sorted({p.postcode for p in kept_pts if p.postcode})
            if not distinct_pcs:
                continue
            if len(distinct_pcs) == 1:
                updated_crosswalk[idx] = replace(
                    rec,
                    postcode=distinct_pcs[0],
                    match_tier="tier2_oaza_spatial",
                    match_rule="mlit_oaza_spatial_1to1",
                )
                remainder_rescued_1to1 += 1
            else:
                pieces = _voronoi_split_single_feature(
                    rec=rec,
                    feat_geom=clean_geom,
                    town_norm=rec.s_name_norm,
                    pts=kept_pts,
                    towns_by_code=towns_by_code,
                    ward_name=rec.ward_name or ward_name,
                )
                tagged = [replace(p, split_method="mlit_oaza_spatial_voronoi") for p in pieces]
                if len(tagged) >= 2:
                    spatial_pieces.extend(tagged)
                    updated_crosswalk[idx] = replace(
                        rec,
                        postcode="",
                        match_tier="oaza_spatial_split",
                        match_rule="mlit_oaza_spatial_voronoi",
                        conflict_postcodes=";".join(distinct_pcs),
                    )
                    remainder_split_features += 1
                elif len(tagged) == 1:
                    updated_crosswalk[idx] = replace(
                        rec,
                        postcode=tagged[0].postcode,
                        match_tier="tier2_oaza_spatial",
                        match_rule="mlit_oaza_spatial_1to1",
                    )
                    remainder_rescued_1to1 += 1

        covered_after_sa = {
            updated_crosswalk[idx].postcode
            for idx in cw_indices_by_muni.get(muni, ())
            if updated_crosswalk[idx].postcode
        } | {p.postcode for p in spatial_pieces if p.municipality == muni}
        still_unmatched_pcs = unmatched_pcs - covered_after_sa
        if not still_unmatched_pcs:
            continue

        # Pass S-B: Split ALREADY-MATCHED parent polygons that absorb unmatched child koazas
        for idx in cw_indices_by_muni.get(muni, ()):
            rec = updated_crosswalk[idx]
            if not rec.postcode or rec.match_tier in (
                "tier0_override",
                "tier3_remainder",
                "oaza_spatial_split",
                "tier2_oaza_spatial",
            ):
                continue

            raw_geom = geometries.get((muni, rec.source_row))
            if raw_geom is None or raw_geom.is_empty:
                continue
            parent_root = _extract_name_root(rec.s_name_norm, rec.match_rule)
            if len(parent_root) < 2:
                continue

            rounded = _to_rounded_geojson_and_geom(raw_geom, decimals=COORD_DECIMALS)
            if rounded is None:
                continue
            _, clean_geom = rounded

            cand_indices = point_tree.query(clean_geom)
            if len(cand_indices) == 0:
                continue

            child_pts: list[MlitBlockPoint] = []
            parent_pts: list[MlitBlockPoint] = []
            for raw_j in sorted(int(j) for j in cand_indices):
                pt, pc = resolved_oaza[raw_j]
                pt_geom = point_geoms[raw_j]
                if pc == rec.postcode and clean_geom.covers(pt_geom):
                    parent_pts.append(
                        MlitBlockPoint(
                            municipality=muni,
                            ward_name=rec.ward_name or ward_name,
                            town_norm=pt.town_norm,
                            ban=0,
                            ban_raw=pt.town_raw,
                            lon=pt.lon,
                            lat=pt.lat,
                            postcode=pc,
                            has_go_level_approx=False,
                            unassigned_ban=False,
                        )
                    )
                    continue

                if pc not in still_unmatched_pcs:
                    continue
                if not clean_geom.contains(pt_geom):
                    continue
                pt_root = _extract_name_root(pt.town_norm)
                if len(pt_root) < 2:
                    continue
                # Name-prefix consistency guard: prevents neighbor spillover (e.g. 長束町 vs 奥田井之下町)
                # while allowing parent-child splits (e.g. 下津鞍掛町 -> 下津油田町, 修学院馬場脇町 -> 修学院安養坊).
                if not (
                    pt_root.startswith(parent_root)
                    or parent_root.startswith(pt_root)
                    or pt_root[:2] == parent_root[:2]
                ):
                    continue

                child_pts.append(
                    MlitBlockPoint(
                        municipality=muni,
                        ward_name=rec.ward_name or ward_name,
                        town_norm=pt.town_norm,
                        ban=0,
                        ban_raw=pt.town_raw,
                        lon=pt.lon,
                        lat=pt.lat,
                        postcode=pc,
                        has_go_level_approx=False,
                        unassigned_ban=False,
                    )
                )

            if not child_pts:
                continue

            if not parent_pts:
                rep = clean_geom.representative_point()
                rep_lon = round(float(rep.x), COORD_DECIMALS)
                rep_lat = round(float(rep.y), COORD_DECIMALS)
                existing_coords = {(p.lon, p.lat) for p in child_pts}
                if (rep_lon, rep_lat) in existing_coords:
                    rep_lon = round(rep_lon + 10.0 ** (-COORD_DECIMALS), COORD_DECIMALS)
                parent_pts.append(
                    MlitBlockPoint(
                        municipality=muni,
                        ward_name=rec.ward_name or ward_name,
                        town_norm=rec.s_name_norm,
                        ban=0,
                        ban_raw=rec.s_name,
                        lon=rep_lon,
                        lat=rep_lat,
                        postcode=rec.postcode,
                        has_go_level_approx=False,
                        unassigned_ban=False,
                    )
                )

            combined_pts = parent_pts + child_pts
            pieces = _voronoi_split_single_feature(
                rec=rec,
                feat_geom=clean_geom,
                town_norm=rec.s_name_norm,
                pts=combined_pts,
                towns_by_code=towns_by_code,
                ward_name=rec.ward_name or ward_name,
            )
            tagged = [replace(p, split_method="mlit_oaza_spatial_voronoi") for p in pieces]
            piece_pcs = {p.postcode for p in tagged}
            if len(tagged) >= 2 and rec.postcode in piece_pcs:
                spatial_pieces.extend(tagged)
                all_pcs = sorted(piece_pcs)
                updated_crosswalk[idx] = replace(
                    rec,
                    postcode="",
                    match_tier="oaza_spatial_split",
                    match_rule="mlit_oaza_parent_koaza_split",
                    conflict_postcodes=";".join(all_pcs),
                )
                parent_koaza_split_features += 1

        # Collect Pass S-B2 candidates (non-prefix interior 19.0b points >= 15m from boundary)
        covered_after_sb1 = {
            updated_crosswalk[idx].postcode
            for idx in cw_indices_by_muni.get(muni, ())
            if updated_crosswalk[idx].postcode
        } | {p.postcode for p in spatial_pieces if p.municipality == muni}
        still_unmatched_normal = unmatched_normal_pcs_by_muni.get(muni, set()) - covered_after_sb1
        if still_unmatched_normal and oaza_pts:
            oaza_sigs = {(pt.town_norm, pt.lon, pt.lat) for pt in oaza_pts}
            unmatched_19b = [
                (pt, pc, pt_geom)
                for (pt, pc), pt_geom in zip(resolved_oaza, point_geoms, strict=True)
                if pc in still_unmatched_normal and (pt.town_norm, pt.lon, pt.lat) in oaza_sigs
            ]
            matched_19b = [
                (pt, pc, pt_geom)
                for (pt, pc), pt_geom in zip(resolved_oaza, point_geoms, strict=True)
                if pc not in still_unmatched_normal and (pt.town_norm, pt.lon, pt.lat) in oaza_sigs
            ]
            if unmatched_19b:
                for idx in cw_indices_by_muni.get(muni, ()):
                    rec = updated_crosswalk[idx]
                    if not rec.postcode or rec.match_tier in _EXCLUDED_SB2_HOST_TIERS:
                        continue
                    if rec.key_code and key_code_counts[(muni, rec.key_code)] > 1:
                        continue
                    raw_geom = geometries.get((muni, rec.source_row))
                    if raw_geom is None or raw_geom.is_empty:
                        continue
                    rounded = _to_rounded_geojson_and_geom(raw_geom, decimals=COORD_DECIMALS)
                    if rounded is None:
                        continue
                    _, clean_geom = rounded

                    inside_19b = [
                        (pt, pc, pt_geom)
                        for pt, pc, pt_geom in unmatched_19b
                        if pc != rec.postcode and clean_geom.contains(pt_geom)
                    ]
                    if not inside_19b:
                        continue
                    utm_tf = get_utm_transformer(inside_19b[0][0].lon)
                    clean_geom_utm = project_to_utm(clean_geom, utm_tf)
                    interior_children: list[tuple[_OazaPoint, str]] = []
                    for pt, pc, _pt_geom in inside_19b:
                        pt_utm = Point(*utm_tf.transform(pt.lon, pt.lat))
                        if (
                            float(clean_geom_utm.boundary.distance(pt_utm))
                            >= _SB2_MIN_INTERIOR_DIST_M
                        ):
                            interior_children.append((pt, pc))
                    if not interior_children:
                        continue

                    parent_19b_pts = [
                        (pt, pc)
                        for pt, pc, pt_geom in matched_19b
                        if pc == rec.postcode and clean_geom.covers(pt_geom)
                    ]
                    sb2_candidates_by_pref[muni[:2]].append(
                        (muni, idx, clean_geom, interior_children, parent_19b_pts)
                    )

    # Pass S-B2: Non-prefix interior-cluster parent split (e.g. 富士市 天間/中里/三ツ沢/森島/船津)
    # 19.0b >= 15m 内包かつ MLIT 20.0a が対象町名で 5点以上厳密内包する場合のみ 20.0a 点群で分割し、
    # 北見市「大通東」・帯広市「西三条北一丁目」(2.2m境界ズレ)等の誤分割を防止する。
    if sb2_candidates_by_pref:
        postal_towns_by_muni_pc: dict[tuple[str, str], set[str]] = defaultdict(set)
        for prow in postal_rows:
            if prow.category in ("building_floor", "remainder", "homonym_touri"):
                continue
            if prow.base_town_norm:
                postal_towns_by_muni_pc[(prow.municipality, prow.postcode)].add(prow.base_town_norm)
            for exp in prow.expanded_towns_norm:
                if exp:
                    postal_towns_by_muni_pc[(prow.municipality, prow.postcode)].add(exp)

        for pref_code, host_items in sorted(sb2_candidates_by_pref.items()):
            mlit_20a_path = (
                raw_dir
                / sources_cfg.mlit_isj_raw_subdir
                / f"{pref_code}000-{sources_cfg.mlit_isj_version}.zip"
            )
            if not mlit_20a_path.is_file():
                continue

            pref_rules: dict[tuple[str, str], SplitRuleSpec] = {}
            ambiguous_rule_keys: set[tuple[str, str]] = set()

            def _register_rule_key(
                m_code: str,
                key_town: str,
                rule_spec: SplitRuleSpec,
                rules_map: dict[tuple[str, str], SplitRuleSpec] = pref_rules,
                ambig_set: set[tuple[str, str]] = ambiguous_rule_keys,
            ) -> None:
                if not key_town:
                    return
                rkey = (m_code, key_town)
                if rkey in ambig_set:
                    return
                existing = rules_map.get(rkey)
                if (
                    existing is not None
                    and existing.catchall_postcode != rule_spec.catchall_postcode
                ):
                    del rules_map[rkey]
                    ambig_set.add(rkey)
                else:
                    rules_map[rkey] = rule_spec

            for muni, host_idx, _clean_geom, interior_children, _parent_19b in host_items:
                parent_rec = updated_crosswalk[host_idx]
                ward_name = parent_rec.ward_name or merged_wards.get(muni, "")
                parent_rule = SplitRuleSpec(
                    municipality=muni,
                    ward_name=ward_name,
                    town_norm=parent_rec.s_name_norm,
                    explicit_rules=(),
                    catchall_postcode=parent_rec.postcode,
                    fallback_postcode=parent_rec.postcode,
                )
                parent_keys = set(_candidate_town_keys(parent_rec))
                for ptown in postal_towns_by_muni_pc.get((muni, parent_rec.postcode), ()):
                    parent_keys.add(ptown)
                    stripped_p = _LEADING_OAZA_RE.sub("", ptown)
                    if stripped_p:
                        parent_keys.add(stripped_p)
                for pkey in sorted(parent_keys):
                    _register_rule_key(muni, pkey, parent_rule)

                for pt_19b, child_pc in interior_children:
                    child_rule = SplitRuleSpec(
                        municipality=muni,
                        ward_name=ward_name,
                        town_norm=pt_19b.town_norm,
                        explicit_rules=(),
                        catchall_postcode=child_pc,
                        fallback_postcode=child_pc,
                    )
                    child_keys = {pt_19b.town_norm}
                    for ptown in postal_towns_by_muni_pc.get((muni, child_pc), ()):
                        child_keys.add(ptown)
                    for ckey in list(child_keys):
                        stripped_c = _LEADING_OAZA_RE.sub("", ckey)
                        if stripped_c:
                            child_keys.add(stripped_c)
                    for ckey in sorted(child_keys):
                        _register_rule_key(muni, ckey, child_rule)

            if not pref_rules:
                continue
            mlit_pts = load_mlit_block_points(
                mlit_zip_path=mlit_20a_path,
                rules_by_town=pref_rules,
                wards=merged_wards,
                municipality_crosswalk=muni_cw,
            )
            mlit_by_muni: dict[str, list[MlitBlockPoint]] = defaultdict(list)
            for mp in mlit_pts:
                mlit_by_muni[mp.municipality].append(mp)

            for muni, host_idx, clean_geom, interior_children, parent_19b_pts in host_items:
                parent_rec = updated_crosswalk[host_idx]
                muni_mlit = mlit_by_muni.get(muni, [])
                if not muni_mlit:
                    continue

                child_pc_set = {pc for _, pc in interior_children}
                allowed_pcs = {parent_rec.postcode} | child_pc_set
                inside_by_pc: dict[str, list[MlitBlockPoint]] = defaultdict(list)
                for mp in muni_mlit:
                    if mp.postcode in allowed_pcs and clean_geom.covers(Point(mp.lon, mp.lat)):
                        inside_by_pc[mp.postcode].append(mp)

                corroborated_child_pcs = sorted(
                    pc
                    for pc in child_pc_set
                    if len(inside_by_pc.get(pc, ())) >= _SB2_MIN_20A_POINTS
                )
                if not corroborated_child_pcs:
                    continue

                ward_name = parent_rec.ward_name or merged_wards.get(muni, "")
                child_pts_20a = [mp for pc in corroborated_child_pcs for mp in inside_by_pc[pc]]
                parent_pts_20a = list(inside_by_pc.get(parent_rec.postcode, ()))
                if not parent_pts_20a and parent_19b_pts:
                    parent_pts_20a = [
                        MlitBlockPoint(
                            municipality=muni,
                            ward_name=ward_name,
                            town_norm=pt.town_norm,
                            ban=0,
                            ban_raw=pt.town_raw,
                            lon=pt.lon,
                            lat=pt.lat,
                            postcode=parent_rec.postcode,
                            has_go_level_approx=False,
                            unassigned_ban=False,
                        )
                        for pt, _ in parent_19b_pts
                    ]
                if not parent_pts_20a:
                    rep = clean_geom.representative_point()
                    rep_lon = round(float(rep.x), COORD_DECIMALS)
                    rep_lat = round(float(rep.y), COORD_DECIMALS)
                    existing_coords = {(p.lon, p.lat) for p in child_pts_20a}
                    if (rep_lon, rep_lat) in existing_coords:
                        rep_lon = round(rep_lon + 10.0 ** (-COORD_DECIMALS), COORD_DECIMALS)
                    parent_pts_20a = [
                        MlitBlockPoint(
                            municipality=muni,
                            ward_name=ward_name,
                            town_norm=parent_rec.s_name_norm,
                            ban=0,
                            ban_raw=parent_rec.s_name,
                            lon=rep_lon,
                            lat=rep_lat,
                            postcode=parent_rec.postcode,
                            has_go_level_approx=False,
                            unassigned_ban=False,
                        )
                    ]

                pieces = _voronoi_split_single_feature(
                    rec=parent_rec,
                    feat_geom=clean_geom,
                    town_norm=parent_rec.s_name_norm,
                    pts=parent_pts_20a + child_pts_20a,
                    towns_by_code=towns_by_code,
                    ward_name=ward_name,
                )
                tagged = [replace(p, split_method="mlit_oaza_spatial_voronoi") for p in pieces]
                piece_pcs = {p.postcode for p in tagged}
                if (
                    len(tagged) >= 2
                    and parent_rec.postcode in piece_pcs
                    and bool(piece_pcs & set(corroborated_child_pcs))
                ):
                    spatial_pieces.extend(tagged)
                    updated_crosswalk[host_idx] = replace(
                        parent_rec,
                        postcode="",
                        match_tier="oaza_spatial_split",
                        match_rule="mlit_oaza_parent_cluster_split",
                        conflict_postcodes=";".join(sorted(piece_pcs)),
                    )
                    parent_cluster_split_features += 1

    extra_matched = [
        (piece.municipality, piece.postcode, "split_oaza_spatial") for piece in spatial_pieces
    ]
    updated_status = build_postal_status_records(
        crosswalk=updated_crosswalk,
        postal_rows=postal_rows,
        wards=ward_names,
        extra_matched_pieces=extra_matched,
    )
    summary = {
        "target_municipalities": len(unmatched_pcs_by_muni),
        "remainder_rescued_1to1": remainder_rescued_1to1,
        "remainder_split_features": remainder_split_features,
        "parent_koaza_split_features": parent_koaza_split_features,
        "parent_cluster_split_features": parent_cluster_split_features,
        "spatial_split_pieces": len(spatial_pieces),
    }
    return updated_crosswalk, updated_status, spatial_pieces, summary
