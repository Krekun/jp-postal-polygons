"""KIGO_E-aware census population/household area-weighted allocation and conservation checks."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

import shapely
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union
from shapely.validation import make_valid

from jp_postal_polygons.geometry import COORD_DECIMALS, _extract_polygonal, geodesic_area_m2
from jp_postal_polygons.match import CrosswalkRecord, EstatFeatureMeta
from jp_postal_polygons.split_banchi import SplitPiece

_CONSERVATION_TOLERANCE = 1e-5
# 座標小数点以下6桁丸め・Voronoi クリップで生じる微小な面積差分（<=0.5% かつ <=10 m^2 目安）は
# 比例正規化して保存則（割当合計 = 1.0）を保つ（例: 東京都新宿区 西早稲田二丁目・江戸川区 江戸川四丁目 等）
_ROUNDING_PARTITION_REL_TOL = 0.005
_ROUNDING_PARTITION_ABS_TOL_M2 = 10.0


@dataclass(frozen=True)
class CensusCrosswalkRow:
    """Area-weighted correspondence between one census unit and one postcode (or unallocated)."""

    postal_code: str | None
    census_key: str
    census_year: int
    postal_version: str
    dataset_version: str
    municipality_code: str
    source_municipality_code: str
    source_area_m2: float
    intersection_area_m2: float
    area_weight: float
    allocation_method: str
    geometry_method: str
    quality_flags: str


@dataclass(frozen=True)
class PostalAreaStats:
    """Aggregated geometry and basic census statistics for one (municipality, postcode)."""

    municipality_code: str
    postal_code: str
    area_m2: float
    centroid_lon: float
    centroid_lat: float
    repr_lon: float
    repr_lat: float
    population_est: float | None
    households_est: float | None
    population_density_km2: float | None
    household_density_km2: float | None
    allocation_method: str
    geometry_method: str
    quality_flags: str
    source_area_count: int


def _safe_intersection_area_m2(geom_a: BaseGeometry, geom_b: BaseGeometry) -> float:
    """Compute geodesic intersection area in m^2 between two polygonal geometries."""
    try:
        inter = geom_a.intersection(geom_b)
    except shapely.errors.GEOSException:
        inter = make_valid(geom_a).intersection(make_valid(geom_b))
    if inter.is_empty or inter.geom_type in (
        "Point",
        "MultiPoint",
        "LineString",
        "MultiLineString",
    ):
        return 0.0
    poly = _extract_polygonal(inter)
    if poly is None:
        return 0.0
    return geodesic_area_m2(poly)


def _select_feature_split_pieces(
    feat: EstatFeatureMeta,
    pieces_by_key: dict[tuple[str, int], list[SplitPiece]],
) -> list[SplitPiece]:
    """Return split pieces belonging to one e-Stat feature, handling merged wards safely."""
    candidates = pieces_by_key.get((feat.municipality, feat.source_row), [])
    if not candidates:
        return []
    if len({p.s_name for p in candidates}) > 1:
        matched = [p for p in candidates if p.s_name == feat.s_name]
        if matched:
            return matched
    return candidates


def build_census_allocation(
    estat_features: list[EstatFeatureMeta] | tuple[EstatFeatureMeta, ...],
    crosswalk: list[CrosswalkRecord] | tuple[CrosswalkRecord, ...],
    geometries: dict[tuple[str, int], BaseGeometry],
    split_pieces: list[SplitPiece] | tuple[SplitPiece, ...],
    census_year: int,
    postal_version: str,
    dataset_version: str,
    merged_area_geoms: dict[tuple[str, str], BaseGeometry] | None = None,
    leaked_remainder_munis: set[str] | frozenset[str] | None = None,
) -> tuple[list[CensusCrosswalkRow], dict[tuple[str, str], PostalAreaStats], dict[str, Any]]:
    """Allocate e-Stat census population and households to postal polygons with conservation checks."""
    cw_by_key: dict[tuple[str, str, int], CrosswalkRecord] = {}
    cw_by_row: dict[tuple[str, int], CrosswalkRecord] = {}
    for rec in crosswalk:
        cw_by_key[(rec.municipality, rec.key_code, rec.source_row)] = rec
        if (rec.municipality, rec.source_row) not in cw_by_row:
            cw_by_row[(rec.municipality, rec.source_row)] = rec

    pieces_by_key: dict[tuple[str, int], list[SplitPiece]] = defaultdict(list)
    for piece in split_pieces:
        pieces_by_key[(piece.municipality, piece.source_row)].append(piece)

    grouped_units: dict[
        tuple[str, str],
        list[tuple[EstatFeatureMeta, BaseGeometry, float, CrosswalkRecord | None]],
    ] = defaultdict(list)

    for feat in sorted(
        estat_features,
        key=lambda f: (
            getattr(f, "source_municipality", "") or f.municipality,
            f.key_code,
            f.municipality,
            f.source_row,
        ),
    ):
        if feat.is_water_or_empty:
            continue
        src_muni = getattr(feat, "source_municipality", "") or feat.municipality
        geom = geometries.get((feat.municipality, feat.source_row))
        if geom is None and src_muni != feat.municipality:
            geom = geometries.get((src_muni, feat.source_row))
        if geom is None or geom.is_empty:
            continue
        part_area_m2 = geodesic_area_m2(geom)
        if part_area_m2 <= 0.0:
            continue

        cw_rec = (
            cw_by_key.get((feat.municipality, feat.key_code, feat.source_row))
            or cw_by_key.get((src_muni, feat.key_code, feat.source_row))
            or cw_by_row.get((feat.municipality, feat.source_row))
        )
        census_key = feat.key_code or f"row_{feat.source_row}"
        grouped_units[(src_muni, census_key)].append((feat, geom, part_area_m2, cw_rec))

    crosswalk_rows: list[CensusCrosswalkRow] = []
    area_contributions: dict[
        tuple[str, str],
        list[tuple[CensusCrosswalkRow, int | None, int | None, set[str]]],
    ] = defaultdict(list)
    area_geoms_fallback: dict[tuple[str, str], list[BaseGeometry]] = defaultdict(list)

    multi_part_kigo_e_units = 0
    kigo_e_anomalies = 0
    kigo_e_anomaly_examples: list[dict[str, Any]] = []
    conservation_checked_units = 0
    conservation_violations = 0
    leaked_muni_set = set(leaked_remainder_munis) if leaked_remainder_munis else set()
    total_source_population = 0.0
    total_source_households = 0.0
    total_unallocated_population = 0.0
    total_unallocated_households = 0.0
    remainder_leaked_population = 0.0
    unallocated_population_by_reason: dict[str, float] = defaultdict(float)
    unallocated_population_by_pref: dict[str, float] = defaultdict(float)
    quarantined_population_by_pref: dict[str, float] = defaultdict(float)
    quarantined_remainder_features = 0
    quarantined_remainder_munis: set[str] = set()
    quarantined_remainder_population = 0.0

    for src_muni, census_key in sorted(grouped_units.keys()):
        items = grouped_units[(src_muni, census_key)]
        kigo_e_values = [(getattr(f, "kigo_e", "") or "").strip() for f, _, _, _ in items]
        is_multi_part = len(items) > 1 or any(ke != "" for ke in kigo_e_values)
        if is_multi_part:
            multi_part_kigo_e_units += 1

        # e-Stat 2020 で複数ポリゴン分割される小地域（最大 E28、例: 沖縄県那覇市宇栄原五丁目、
        # 北海道別海町野付、島根県知夫村 E1〜E17）は KIGO_E="E1" のみに JINKO/SETAI が入り E2以降は0。
        # 北海道帯広市川西町 (01207023355) や島根県知夫村 (325270010) のように DBF 行順で E2/E4 が
        # E1 より先に出現するため、行順ではなく KIGO_E 値で代表行を判定する。
        primary_items = [
            item for item in items if (getattr(item[0], "kigo_e", "") or "").strip() in ("", "E1")
        ]
        secondary_items = [
            item
            for item in items
            if (getattr(item[0], "kigo_e", "") or "").strip() not in ("", "E1")
        ]
        e1_items = [
            item for item in primary_items if (getattr(item[0], "kigo_e", "") or "").strip() == "E1"
        ]

        unit_flags: set[str] = set()
        if len(items) > 1:
            unit_flags.add("kigo_e_multipart")
            if not e1_items:
                kigo_e_anomalies += 1
                unit_flags.add("kigo_e_missing_e1")
                if len(kigo_e_anomaly_examples) < 20:
                    kigo_e_anomaly_examples.append(
                        {
                            "source_municipality": src_muni,
                            "census_key": census_key,
                            "reason": "missing_e1_in_multipart_unit",
                        }
                    )
        elif len(items) == 1 and kigo_e_values[0] not in ("", "E1"):
            kigo_e_anomalies += 1
            unit_flags.add("kigo_e_single_non_e1")
            if len(kigo_e_anomaly_examples) < 20:
                kigo_e_anomaly_examples.append(
                    {
                        "source_municipality": src_muni,
                        "census_key": census_key,
                        "reason": f"single_row_unexpected_kigo_e:{kigo_e_values[0]}",
                    }
                )

        if len(primary_items) > 1:
            kigo_e_anomalies += 1
            unit_flags.add("kigo_e_duplicate_primary")
            if len(kigo_e_anomaly_examples) < 20:
                kigo_e_anomaly_examples.append(
                    {
                        "source_municipality": src_muni,
                        "census_key": census_key,
                        "reason": "multiple_primary_kigo_e_rows",
                    }
                )

        for sec_feat, _, _, _ in secondary_items:
            sec_jinko = getattr(sec_feat, "jinko", None)
            sec_setai = getattr(sec_feat, "setai", None)
            sec_kbsum = getattr(sec_feat, "kbsum", None)
            if (
                (sec_jinko is not None and sec_jinko != 0)
                or (sec_setai is not None and sec_setai != 0)
                or (sec_kbsum is not None and sec_kbsum != 0)
            ):
                kigo_e_anomalies += 1
                unit_flags.add("kigo_e_nonzero_secondary")
                if len(kigo_e_anomaly_examples) < 20:
                    kigo_e_anomaly_examples.append(
                        {
                            "source_municipality": src_muni,
                            "census_key": census_key,
                            "reason": f"nonzero_secondary_kigo_e:{getattr(sec_feat, 'kigo_e', '')}",
                        }
                    )

        rep_candidates = e1_items if e1_items else primary_items
        if rep_candidates:
            rep_feat = rep_candidates[0][0]
            source_jinko: int | None = getattr(rep_feat, "jinko", None)
            source_setai: int | None = getattr(rep_feat, "setai", None)
        else:
            source_jinko = None
            source_setai = None

        if any((getattr(f, "kigo_d", "") or "").strip() for f, _, _, _ in items):
            unit_flags.add("kigo_d")
        if any((getattr(f, "kigo_i", "") or "").strip() for f, _, _, _ in items):
            unit_flags.add("kigo_i")
        if source_jinko is None:
            unit_flags.add("jinko_null")
        else:
            total_source_population += float(source_jinko)
        if source_setai is None:
            unit_flags.add("setai_null")
        else:
            total_source_households += float(source_setai)

        source_area_m2 = sum(part_area for _, _, part_area, _ in items)
        if source_area_m2 <= 0.0:
            continue

        # Aggregate (output_municipality, postal_code) -> [intersection_area, set[geom_method]]
        unit_alloc_area: dict[tuple[str, str | None], float] = defaultdict(float)
        unit_geom_methods: dict[tuple[str, str | None], set[str]] = defaultdict(set)
        unit_leaked_rem_area: dict[tuple[str, str | None], float] = defaultdict(float)

        for feat, geom, part_area_m2, cw_rec in items:
            out_muni = cw_rec.municipality if cw_rec is not None else feat.municipality
            feat_pieces = _select_feature_split_pieces(feat, pieces_by_key)

            if feat_pieces:
                raw_piece_areas: list[float] = []
                for piece in feat_pieces:
                    inter_area = _safe_intersection_area_m2(geom, piece.geom)
                    if inter_area == 0.0 and len(feat_pieces) == 1 and piece.area_m2 > 0.0:
                        inter_area = part_area_m2
                    raw_piece_areas.append(inter_area)

                raw_sum = sum(raw_piece_areas)
                if raw_sum > 0.0:
                    tol = max(
                        _ROUNDING_PARTITION_ABS_TOL_M2,
                        part_area_m2 * _ROUNDING_PARTITION_REL_TOL,
                    )
                    scale = (part_area_m2 / raw_sum) if abs(raw_sum - part_area_m2) <= tol else 1.0
                    allocated_sum = 0.0
                    for piece, raw_area in zip(feat_pieces, raw_piece_areas, strict=False):
                        if raw_area <= 0.0:
                            continue
                        adj_area = raw_area * scale
                        allocated_sum += adj_area
                        alloc_key = (piece.municipality, piece.postcode)
                        unit_alloc_area[alloc_key] += adj_area
                        unit_geom_methods[alloc_key].add(piece.split_method or "voronoi")
                        area_geoms_fallback[(piece.municipality, piece.postcode)].append(piece.geom)
                    if scale == 1.0 and part_area_m2 - allocated_sum > tol:
                        unalloc_key = (out_muni, None)
                        unit_alloc_area[unalloc_key] += part_area_m2 - allocated_sum
                        unit_geom_methods[unalloc_key].add("split_gap")
                else:
                    unalloc_key = (out_muni, None)
                    unit_alloc_area[unalloc_key] += part_area_m2
                    unit_geom_methods[unalloc_key].add("split_empty")
            elif cw_rec is not None and cw_rec.postcode:
                alloc_key = (cw_rec.municipality, cw_rec.postcode)
                unit_alloc_area[alloc_key] += part_area_m2
                unit_geom_methods[alloc_key].add("direct")
                area_geoms_fallback[(cw_rec.municipality, cw_rec.postcode)].append(geom)
                if (
                    cw_rec.match_tier == "tier3_remainder"
                    and cw_rec.municipality in leaked_muni_set
                ):
                    unit_leaked_rem_area[alloc_key] += part_area_m2
            else:
                unalloc_key = (out_muni, None)
                unit_alloc_area[unalloc_key] += part_area_m2
                reason = (
                    cw_rec.match_tier if (cw_rec is not None and cw_rec.match_tier) else "unmatched"
                )
                unit_geom_methods[unalloc_key].add(reason)
                if reason == "unresolved_remainder":
                    quarantined_remainder_features += 1
                    quarantined_remainder_munis.add(out_muni)

        weights_by_key: dict[tuple[str, str | None], float] = {
            alloc_key: inter_area / source_area_m2
            for alloc_key, inter_area in unit_alloc_area.items()
        }
        total_weight = sum(weights_by_key.values())
        conservation_checked_units += 1
        if abs(total_weight - 1.0) > _CONSERVATION_TOLERANCE:
            conservation_violations += 1
            unit_flags.add("conservation_violation")

        unit_flags_str = ";".join(sorted(unit_flags))
        is_single_full_alloc = (
            len(weights_by_key) == 1
            and next(iter(weights_by_key.keys()))[1] is not None
            and abs(total_weight - 1.0) <= _CONSERVATION_TOLERANCE
        )

        for alloc_key in sorted(weights_by_key.keys(), key=lambda k: (k[0], k[1] or "")):
            out_muni, postal_code = alloc_key
            inter_area = unit_alloc_area[alloc_key]
            area_weight = weights_by_key[alloc_key]
            if postal_code is None:
                alloc_method = "unallocated"
            elif is_single_full_alloc:
                alloc_method = "direct"
            else:
                alloc_method = "area_weighted"

            geom_method = ";".join(sorted(unit_geom_methods[alloc_key]))
            row = CensusCrosswalkRow(
                postal_code=postal_code,
                census_key=census_key,
                census_year=census_year,
                postal_version=postal_version,
                dataset_version=dataset_version,
                municipality_code=out_muni,
                source_municipality_code=src_muni,
                source_area_m2=source_area_m2,
                intersection_area_m2=inter_area,
                area_weight=area_weight,
                allocation_method=alloc_method,
                geometry_method=geom_method,
                quality_flags=unit_flags_str,
            )
            crosswalk_rows.append(row)

            if postal_code is None:
                if source_jinko is not None:
                    unalloc_pop = float(source_jinko) * area_weight
                    total_unallocated_population += unalloc_pop
                    unalloc_reason = geom_method or "unmatched"
                    unallocated_population_by_reason[unalloc_reason] += unalloc_pop
                    unallocated_population_by_pref[out_muni[:2]] += unalloc_pop
                    if "unresolved_remainder" in unalloc_reason:
                        quarantined_remainder_population += unalloc_pop
                        quarantined_population_by_pref[out_muni[:2]] += unalloc_pop
                if source_setai is not None:
                    total_unallocated_households += float(source_setai) * area_weight
            else:
                if source_jinko is not None and unit_leaked_rem_area.get(alloc_key, 0.0) > 0.0:
                    remainder_leaked_population += float(source_jinko) * (
                        unit_leaked_rem_area[alloc_key] / source_area_m2
                    )
                area_contributions[(out_muni, postal_code)].append(
                    (row, source_jinko, source_setai, unit_flags)
                )

    crosswalk_rows.sort(
        key=lambda r: (
            r.municipality_code,
            r.census_key,
            r.source_municipality_code,
            r.postal_code or "",
        )
    )

    postal_stats: dict[tuple[str, str], PostalAreaStats] = {}
    total_allocated_population = 0.0
    total_allocated_households = 0.0

    for area_key in sorted(area_contributions.keys()):
        muni_code, postcode = area_key
        contribs = area_contributions[area_key]

        pop_sum = 0.0
        has_pop = False
        has_null_pop = False
        hh_sum = 0.0
        has_hh = False
        has_null_hh = False
        alloc_methods: set[str] = set()
        geom_methods: set[str] = set()
        combined_flags: set[str] = set()
        source_units: set[tuple[str, str]] = set()

        for row, src_jinko, src_setai, u_flags in contribs:
            alloc_methods.add(row.allocation_method)
            if row.geometry_method:
                geom_methods.update(m for m in row.geometry_method.split(";") if m)
            combined_flags.update(u_flags)
            source_units.add((row.source_municipality_code, row.census_key))

            if src_jinko is None:
                has_null_pop = True
            else:
                has_pop = True
                pop_sum += float(src_jinko) * row.area_weight

            if src_setai is None:
                has_null_hh = True
            else:
                has_hh = True
                hh_sum += float(src_setai) * row.area_weight

        if has_pop and has_null_pop:
            combined_flags.add("partial_jinko_null")
        if has_hh and has_null_hh:
            combined_flags.add("partial_setai_null")

        population_est: float | None = pop_sum if has_pop else None
        households_est: float | None = hh_sum if has_hh else None
        if population_est is not None:
            total_allocated_population += population_est
        if households_est is not None:
            total_allocated_households += households_est

        area_geom = merged_area_geoms.get(area_key) if merged_area_geoms is not None else None
        if area_geom is None:
            fallback_parts = area_geoms_fallback.get(area_key, [])
            if fallback_parts:
                area_geom = _extract_polygonal(make_valid(unary_union(fallback_parts)))

        if area_geom is not None and not area_geom.is_empty:
            area_m2 = geodesic_area_m2(area_geom)
            centroid = area_geom.centroid
            repr_pt = area_geom.representative_point()
            centroid_lon = round(float(centroid.x), COORD_DECIMALS)
            centroid_lat = round(float(centroid.y), COORD_DECIMALS)
            repr_lon = round(float(repr_pt.x), COORD_DECIMALS)
            repr_lat = round(float(repr_pt.y), COORD_DECIMALS)
        else:
            area_m2 = 0.0
            centroid_lon = 0.0
            centroid_lat = 0.0
            repr_lon = 0.0
            repr_lat = 0.0

        if area_m2 > 0.0:
            area_km2 = area_m2 / 1_000_000.0
            pop_density = (population_est / area_km2) if population_est is not None else None
            hh_density = (households_est / area_km2) if households_est is not None else None
        else:
            pop_density = None
            hh_density = None

        postal_stats[area_key] = PostalAreaStats(
            municipality_code=muni_code,
            postal_code=postcode,
            area_m2=area_m2,
            centroid_lon=centroid_lon,
            centroid_lat=centroid_lat,
            repr_lon=repr_lon,
            repr_lat=repr_lat,
            population_est=population_est,
            households_est=households_est,
            population_density_km2=pop_density,
            household_density_km2=hh_density,
            allocation_method=";".join(sorted(alloc_methods)),
            geometry_method=";".join(sorted(geom_methods)),
            quality_flags=";".join(sorted(combined_flags)),
            source_area_count=len(source_units),
        )

    summary: dict[str, Any] = {
        "total_census_units": len(grouped_units),
        "multi_part_kigo_e_units": multi_part_kigo_e_units,
        "kigo_e_anomalies": kigo_e_anomalies,
        "kigo_e_anomaly_examples": kigo_e_anomaly_examples,
        "conservation_checked_units": conservation_checked_units,
        "conservation_violations": conservation_violations,
        "total_source_population": total_source_population,
        "total_allocated_population": total_allocated_population,
        "total_unallocated_population": total_unallocated_population,
        "total_source_households": total_source_households,
        "total_allocated_households": total_allocated_households,
        "total_unallocated_households": total_unallocated_households,
        "remainder_leaked_population": remainder_leaked_population,
        "quarantined_remainder_features": quarantined_remainder_features,
        "quarantined_remainder_municipalities": len(quarantined_remainder_munis),
        "quarantined_remainder_population": round(quarantined_remainder_population, 1),
        "unallocated_population_by_reason": {
            k: round(v, 1) for k, v in sorted(unallocated_population_by_reason.items())
        },
        "unallocated_population_by_pref": {
            k: round(v, 1) for k, v in sorted(unallocated_population_by_pref.items())
        },
        "quarantined_population_by_pref": {
            k: round(v, 1) for k, v in sorted(quarantined_population_by_pref.items())
        },
        "postal_area_count": len(postal_stats),
        "crosswalk_row_count": len(crosswalk_rows),
    }
    return crosswalk_rows, postal_stats, summary
