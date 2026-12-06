"""Shapefile loading, CRS reprojection, polygon merging, and GeoJSON export."""

from __future__ import annotations

import json
import math
import zipfile
from collections import defaultdict
from dataclasses import fields
from pathlib import Path
from typing import Any

import numpy as np
import shapefile
import shapely
from pyproj import CRS, Geod, Transformer
from shapely.geometry import MultiPolygon, Polygon, mapping, shape
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union
from shapely.validation import make_valid

from jp_postal_polygons.match import CrosswalkRecord, EstatFeatureMeta
from jp_postal_polygons.normalize import ParsedPostalRow, normalize_text

COORD_DECIMALS = 6
_EMPTY_MARKERS = {"", "-", "‐", "－", "−", "ー"}
_NULL_VALUE_MARKERS = _EMPTY_MARKERS | {"X", "x", "NULL", "NONE", "NAN"}
_GEOD = Geod(ellps="GRS80")


def _is_null_dbf_value(text: str) -> bool:
    """Return True if a stripped DBF value represents NULL/suppressed/missing data."""
    # e-Stat 国勢調査 DBF では秘匿・欠損（「X」「*」「-」）を実値 0（無人地区）と厳格区別する必要がある
    if not text or text in _NULL_VALUE_MARKERS or text.upper() in _NULL_VALUE_MARKERS:
        return True
    return set(text) <= {"*", "＊", "-"}


def _parse_optional_int(val: Any) -> int | None:
    """Parse an integer DBF field while strictly distinguishing NULL from 0."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if not math.isfinite(val):
            return None
        return int(round(val))
    text = str(val).strip()
    if _is_null_dbf_value(text):
        return None
    try:
        return int(text)
    except ValueError:
        try:
            parsed = float(text)
        except ValueError:
            return None
        if not math.isfinite(parsed):
            return None
        return int(round(parsed))


def _parse_optional_float(val: Any) -> float | None:
    """Parse a float DBF field while strictly distinguishing NULL from 0.0."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        parsed = float(val)
        return parsed if math.isfinite(parsed) else None
    text = str(val).strip()
    if _is_null_dbf_value(text):
        return None
    try:
        parsed = float(text)
    except ValueError:
        return None
    return parsed if math.isfinite(parsed) else None


def geodesic_area_m2(geom: BaseGeometry) -> float:
    """Compute geodesic area in square meters on the GRS80 ellipsoid."""
    if geom is None or geom.is_empty:
        return 0.0
    area, _ = _GEOD.geometry_area_perimeter(geom)
    return abs(float(area))


def _extract_polygonal(geom: BaseGeometry) -> BaseGeometry | None:
    """Extract valid Polygon or MultiPolygon from a geometry, or return None."""
    if geom.is_empty:
        return None
    if not geom.is_valid:
        geom = make_valid(geom)
    if geom.is_empty:
        return None
    if isinstance(geom, (Polygon, MultiPolygon)):
        return geom

    polygons: list[Polygon] = []
    if hasattr(geom, "geoms"):
        for part in geom.geoms:
            if part.is_empty:
                continue
            if isinstance(part, Polygon):
                polygons.append(part)
            elif isinstance(part, MultiPolygon):
                polygons.extend(p for p in part.geoms if not p.is_empty)
    if not polygons:
        return None
    if len(polygons) == 1:
        return polygons[0]
    return MultiPolygon(polygons)


def _round_coords(coords: Any, decimals: int = COORD_DECIMALS) -> Any:
    """Recursively round GeoJSON coordinate sequences to fixed decimal places."""
    if isinstance(coords, (list, tuple)):
        if coords and isinstance(coords[0], (int, float)):
            return [round(float(v), decimals) for v in coords]
        return [_round_coords(item, decimals) for item in coords]
    return coords


def _validate_rounded_dict(
    geom: BaseGeometry,
    decimals: int,
) -> tuple[dict[str, Any], BaseGeometry] | None:
    """Round a polygonal geometry to fixed decimals and return it only if valid."""
    polygonal = _extract_polygonal(geom)
    if polygonal is None:
        return None
    geo_dict = mapping(polygonal)
    rounded_dict: dict[str, Any] = {
        "type": geo_dict["type"],
        "coordinates": _round_coords(geo_dict["coordinates"], decimals),
    }
    rounded_geom = shape(rounded_dict)
    if (
        rounded_geom.is_valid
        and not rounded_geom.is_empty
        and isinstance(rounded_geom, (Polygon, MultiPolygon))
    ):
        return rounded_dict, rounded_geom
    return None


def _to_rounded_geojson_and_geom(
    geom: BaseGeometry,
    decimals: int = COORD_DECIMALS,
) -> tuple[dict[str, Any], BaseGeometry] | None:
    """Round geometry coordinates to fixed decimals while preserving validity."""
    # 小数点以下6桁丸めにより自己交差が生じたポリゴン（例: 東京都町田市 13209 本町田/山崎町、
    # 熊本県水俣市 43205 袋、岡山県赤磐市 33213 奥吉原 等25郵便番号のサイレント消失）を救済するため、
    # 単純丸め失敗時は set_precision(10^-decimals) および buffer(0) で座標グリッド上に修復してから丸める。
    polygonal = _extract_polygonal(geom)
    if polygonal is None:
        return None

    direct = _validate_rounded_dict(polygonal, decimals)
    if direct is not None:
        return direct

    geo_dict = mapping(polygonal)
    rounded_geom = shape(
        {
            "type": geo_dict["type"],
            "coordinates": _round_coords(geo_dict["coordinates"], decimals),
        }
    )
    repaired = _extract_polygonal(make_valid(rounded_geom))
    if repaired is not None:
        direct_repaired = _validate_rounded_dict(repaired, decimals)
        if direct_repaired is not None:
            return direct_repaired

    grid_size = 10.0 ** (-decimals)
    candidates: list[BaseGeometry] = []
    if repaired is not None:
        candidates.append(repaired)
    candidates.append(polygonal)

    try:
        buffered = _extract_polygonal(polygonal.buffer(0))
        if buffered is not None:
            candidates.append(buffered)
    except shapely.errors.GEOSException:
        pass

    for cand in candidates:
        try:
            snapped = shapely.set_precision(cand, grid_size=grid_size)
        except shapely.errors.GEOSException:
            continue
        snapped_poly = _extract_polygonal(make_valid(snapped))
        if snapped_poly is None:
            continue
        result = _validate_rounded_dict(snapped_poly, decimals)
        if result is not None:
            return result

    return None


def _is_water_record(s_name: str, rec: dict[str, Any]) -> bool:
    """Return True only when an e-Stat record is explicitly a water zone."""
    # HCODE="8154"（水面調査区）および「水面」を含む名称は常に陸地集計対象外
    if "水面" in s_name:
        return True
    hcode = str(rec.get("HCODE") or "").strip()
    return hcode == "8154"


def _is_water_or_empty_record(s_name: str, rec: dict[str, Any]) -> bool:
    """Return True if an e-Stat record represents water or uninhabited unnamed area."""
    if _is_water_record(s_name, rec):
        return True
    if s_name in _EMPTY_MARKERS:
        # 無名 (S_NAME="") でも JINKO>0 の一般調査区 (HCODE=8101) は陸地として救済する
        # （例: 香川県直島町 37364・長野県平谷村 20409・島根県知夫村 32527・熊本県湯前町 43506 等9町村、
        # および岩手県奥州市 03215・宮城県色麻町 04501 等の有人無名小地域）。
        # 一方、東京都江東区 131089990 のような JINKO=0 の無名埋立地・港湾部は除外を維持する。
        jinko = _parse_optional_int(rec.get("JINKO"))
        return not (jinko is not None and jinko > 0)
    return False


def load_estat_ward_shapes(
    zip_path: Path,
    municipality: str,
) -> tuple[list[EstatFeatureMeta], dict[tuple[str, int], BaseGeometry]]:
    """Load e-Stat census ward shapefile from zip, reproject to WGS84, and validate."""
    with zipfile.ZipFile(zip_path, "r") as zf:
        prj_names = sorted(name for name in zf.namelist() if name.lower().endswith(".prj"))
        if not prj_names:
            raise ValueError(f"No .prj file found in {zip_path}")
        prj_wkt = zf.read(prj_names[0]).decode("ascii", errors="strict")

    src_crs = CRS.from_wkt(prj_wkt)
    transformer = Transformer.from_crs(src_crs, "EPSG:4326", always_xy=True)

    def _project_coords(coords: np.ndarray) -> np.ndarray:
        xs, ys = transformer.transform(coords[:, 0], coords[:, 1])
        return np.column_stack((xs, ys))

    meta_field_names = frozenset(f.name for f in fields(EstatFeatureMeta))
    raw_rows: list[dict[str, Any]] = []
    geometries: dict[tuple[str, int], BaseGeometry] = {}

    reader = shapefile.Reader(str(zip_path), encoding="cp932")
    with reader:
        for i, sr in enumerate(reader.iterShapeRecords()):
            if sr.record is None:
                continue
            rec = sr.record.as_dict()
            key_code = str(rec.get("KEY_CODE") or "").strip()
            s_name = str(rec.get("S_NAME") or "").strip()
            kihon1 = str(rec.get("KIHON1") or "").strip()
            s_name_norm = normalize_text(s_name)
            jinko = _parse_optional_int(rec.get("JINKO"))
            is_water = _is_water_record(s_name, rec)

            extra_kwargs = {
                "source_municipality": municipality,
                "jinko": jinko,
                "setai": _parse_optional_int(rec.get("SETAI")),
                "kigo_e": str(rec.get("KIGO_E") or "").strip(),
                "kigo_d": str(rec.get("KIGO_D") or "").strip(),
                "kigo_i": str(rec.get("KIGO_I") or "").strip(),
                "kbsum": _parse_optional_int(rec.get("KBSUM")),
                "source_area_dbf": _parse_optional_float(rec.get("AREA")),
                "source_perimeter_dbf": _parse_optional_float(rec.get("PERIMETER")),
                "x_code": _parse_optional_float(rec.get("X_CODE")),
                "y_code": _parse_optional_float(rec.get("Y_CODE")),
            }
            raw_rows.append(
                {
                    "source_row": i,
                    "key_code": key_code,
                    "s_name": s_name,
                    "s_name_norm": s_name_norm,
                    "kihon1": kihon1,
                    "jinko": jinko,
                    "is_water": is_water,
                    "filtered_extra": {
                        k: v for k, v in extra_kwargs.items() if k in meta_field_names
                    },
                }
            )

            if sr.shape is None or sr.shape.shapeType == shapefile.NULL:
                continue
            raw_geom = shape(sr.shape.__geo_interface__)
            projected = shapely.transform(raw_geom, _project_coords)
            valid_geom = _extract_polygonal(make_valid(projected))
            if valid_geom is not None:
                geometries[(municipality, i)] = valid_geom

    # 自治体単位の文脈で S_NAME="" の無名調査区（HCODE != "8154"）を陸地救済するか判定:
    # 1) 自治体内の全非水部小地域が無名の場合（長野県平谷村 20409・根羽村 20410・直島町 37364・
    #    島根県知夫村 32527・熊本県湯前町 43506 等9町村の複数パート E2+・離島含む全行を救済）
    # 2) JINKO > 0、または同一 KEY_CODE 群に JINKO > 0 が存在する場合（岩手県奥州市 03215・
    #    宮城県色麻町 04501 の有人無名小地域および E2 以降分割片を救済）
    # 3) 逆に他小地域に町名があり自身と同一 KEY_CODE も JINKO<=0 の無名行（例: 東京都江東区 131089990
    #    JINKO=0 の無名港湾・埋立地）は引き続き水部・空地として除外し、既存23区精度を変えない。
    has_any_named_land = any(
        (not row["is_water"]) and (row["s_name"] not in _EMPTY_MARKERS) for row in raw_rows
    )
    populated_key_codes = {
        row["key_code"]
        for row in raw_rows
        if (not row["is_water"])
        and row["key_code"]
        and (row["jinko"] is not None and row["jinko"] > 0)
    }

    metas: list[EstatFeatureMeta] = []
    for row in raw_rows:
        if row["is_water"]:
            is_water_or_empty = True
        elif row["s_name"] not in _EMPTY_MARKERS:
            is_water_or_empty = False
        else:
            jinko = row["jinko"]
            is_rescued = (
                (not has_any_named_land)
                or (jinko is not None and jinko > 0)
                or (bool(row["key_code"]) and row["key_code"] in populated_key_codes)
            )
            is_water_or_empty = not is_rescued

        metas.append(
            EstatFeatureMeta(
                municipality=municipality,
                source_row=row["source_row"],
                key_code=row["key_code"],
                s_name=row["s_name"],
                s_name_norm=row["s_name_norm"],
                is_water_or_empty=is_water_or_empty,
                kihon1=row["kihon1"],
                **row["filtered_extra"],
            )
        )

    return metas, geometries


def _polygonal_intersection_area_m2(geom_a: BaseGeometry, geom_b: BaseGeometry) -> float:
    """Compute geodesic polygonal intersection area in m^2 between two geometries."""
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
    polygonal = _extract_polygonal(inter)
    if polygonal is None:
        return 0.0
    return geodesic_area_m2(polygonal)


def resolve_intra_municipality_overlaps(
    rounded_by_key: dict[tuple[str, str], tuple[dict[str, Any], BaseGeometry]],
    decimals: int = COORD_DECIMALS,
    area_tolerance_m2: float = 1e-4,
    max_passes: int = 4,
) -> tuple[dict[tuple[str, str], tuple[dict[str, Any], BaseGeometry]], int]:
    """Deterministically remove polygonal overlaps within each municipality.

    6桁座標丸めや Voronoi クリップ境界で生じた同一自治体内重なり（例: 北海道苫小牧市 01213
    の 0530001/0530002 [49.03 m2]、茨城県つくば市 08220 [12.48 m2]、東京都江戸川区 13123 の
    1320013/1340015 [1.49 m2] 等）を検出・除去し、同一自治体内重複 0.0 m2 を保証する。
    """
    result = dict(rounded_by_key)
    keys_by_muni: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for key in sorted(result):
        keys_by_muni[key[0]].append(key)

    resolved_count = 0

    for muni in sorted(keys_by_muni):
        muni_keys = keys_by_muni[muni]
        if len(muni_keys) < 2:
            continue

        for _ in range(max_passes):
            geom_list = [result[k][1] for k in muni_keys]
            tree = shapely.STRtree(geom_list)
            pairs: list[tuple[float, tuple[str, str], tuple[str, str]]] = []

            for i, key_a in enumerate(muni_keys):
                geom_a = geom_list[i]
                for raw_j in tree.query(geom_a):
                    j = int(raw_j)
                    if j <= i:
                        continue
                    key_b = muni_keys[j]
                    area_m2 = _polygonal_intersection_area_m2(geom_a, geom_list[j])
                    if area_m2 > area_tolerance_m2:
                        pairs.append((area_m2, key_a, key_b))

            if not pairs:
                break

            pairs.sort(key=lambda item: (-item[0], item[1][1], item[2][1]))
            modified_in_pass = 0

            for _, key_a, key_b in pairs:
                geom_a = result[key_a][1]
                geom_b = result[key_b][1]
                cur_area = _polygonal_intersection_area_m2(geom_a, geom_b)
                if cur_area <= area_tolerance_m2:
                    continue

                area_a = geodesic_area_m2(geom_a)
                area_b = geodesic_area_m2(geom_b)
                if area_a > area_b or (area_a == area_b and key_a[1] > key_b[1]):
                    victim_key, keeper_key = key_a, key_b
                else:
                    victim_key, keeper_key = key_b, key_a

                victim_geom = result[victim_key][1]
                keeper_geom = result[keeper_key][1]

                # 小数点以下6桁丸め (分解能 1e-6 度、最大丸め誤差 0.5e-6 度) で境界頂点が隣接ポリゴン側へ
                # 半グリッド食い込む現象（茨城県つくば市 08220・東京都江戸川区 13123 等）に対応するため、
                # 1) まず厳密差分で 0 m2 化を試み、2) 6桁丸め後に重なりが残る場合のみ
                # 半グリッド超の極小バッファ (0.55e-6, 1.05e-6 度) を差し引いて 0 m2 化する。
                best_trimmed: tuple[dict[str, Any], BaseGeometry] | None = None
                best_area = cur_area
                half_grid = 10.0 ** (-decimals)
                for buf_dist in (
                    0.0,
                    0.55 * half_grid,
                    1.05 * half_grid,
                    2.05 * half_grid,
                    5.05 * half_grid,
                ):
                    try:
                        cutter = (
                            make_valid(keeper_geom)
                            if buf_dist == 0.0
                            else make_valid(keeper_geom).buffer(buf_dist, join_style="mitre")
                        )
                        diff_geom = make_valid(victim_geom).difference(cutter)
                    except shapely.errors.GEOSException:
                        continue
                    candidate = _to_rounded_geojson_and_geom(diff_geom, decimals=decimals)
                    if candidate is None or geodesic_area_m2(candidate[1]) <= 0.0:
                        continue
                    new_area = _polygonal_intersection_area_m2(candidate[1], keeper_geom)
                    if new_area <= area_tolerance_m2:
                        best_trimmed = candidate
                        best_area = new_area
                        break
                    if new_area < best_area:
                        best_trimmed = candidate
                        best_area = new_area

                if best_trimmed is not None and best_area < cur_area:
                    result[victim_key] = best_trimmed
                    resolved_count += 1
                    modified_in_pass += 1

            if modified_in_pass == 0:
                break

    return result, resolved_count


def check_overlaps_strtree(
    geometries: list[tuple[str, BaseGeometry]],
    area_tolerance_m2: float = 1.0,
) -> dict[str, Any]:
    """Detect polygonal overlaps exceeding area_tolerance_m2 using shapely.STRtree."""
    valid_items = [
        (str(label), geom) for label, geom in geometries if geom is not None and not geom.is_empty
    ]
    checked_count = len(valid_items)
    if checked_count < 2:
        return {
            "checked_count": checked_count,
            "overlap_pair_count": 0,
            "total_overlap_area_m2": 0.0,
            "max_overlap_area_m2": 0.0,
            "same_municipality_overlap_pair_count": 0,
            "same_municipality_overlap_area_m2": 0.0,
            "cross_municipality_overlap_pair_count": 0,
            "cross_municipality_overlap_area_m2": 0.0,
            "examples": [],
        }

    geom_list = [geom for _, geom in valid_items]
    tree = shapely.STRtree(geom_list)
    overlaps: list[tuple[float, str, str]] = []
    same_muni_pairs = 0
    same_muni_area = 0.0
    cross_muni_pairs = 0
    cross_muni_area = 0.0

    for i, (label_a, geom_a) in enumerate(valid_items):
        candidate_indices = tree.query(geom_a)
        for raw_j in candidate_indices:
            j = int(raw_j)
            if j <= i:
                continue
            label_b, geom_b = valid_items[j]
            area_m2 = _polygonal_intersection_area_m2(geom_a, geom_b)
            if area_m2 > area_tolerance_m2:
                left, right = sorted((label_a, label_b))
                overlaps.append((area_m2, left, right))
                muni_a = left.split(":", 1)[0] if ":" in left else ""
                muni_b = right.split(":", 1)[0] if ":" in right else ""
                if muni_a and muni_a == muni_b:
                    same_muni_pairs += 1
                    same_muni_area += area_m2
                else:
                    cross_muni_pairs += 1
                    cross_muni_area += area_m2

    overlaps.sort(key=lambda item: (-item[0], item[1], item[2]))
    total_overlap = sum(item[0] for item in overlaps)
    max_overlap = overlaps[0][0] if overlaps else 0.0
    examples = [
        {
            "left": left,
            "right": right,
            "overlap_area_m2": round(area_m2, 4),
        }
        for area_m2, left, right in overlaps[:20]
    ]

    return {
        "checked_count": checked_count,
        "overlap_pair_count": len(overlaps),
        "total_overlap_area_m2": round(total_overlap, 4),
        "max_overlap_area_m2": round(max_overlap, 4),
        "same_municipality_overlap_pair_count": same_muni_pairs,
        "same_municipality_overlap_area_m2": round(same_muni_area, 4),
        "cross_municipality_overlap_pair_count": cross_muni_pairs,
        "cross_municipality_overlap_area_m2": round(cross_muni_area, 4),
        "examples": examples,
    }


def finalize_and_write_areas_geojson(
    rounded_by_key: dict[tuple[str, str], tuple[dict[str, Any], BaseGeometry]],
    properties_by_key: dict[tuple[str, str], dict[str, Any]],
    total_features: int,
    initial_invalid_features: int,
    out_path: Path,
    decimals: int = COORD_DECIMALS,
) -> dict[str, int]:
    """Remove intra-municipality overlaps, build GeoJSON features, and write areas.geojson."""
    cleaned_geoms, _ = resolve_intra_municipality_overlaps(rounded_by_key, decimals=decimals)

    features: list[dict[str, Any]] = []
    valid_features = 0
    invalid_features = initial_invalid_features
    polygon_count = 0
    multipolygon_count = 0

    for key in sorted(cleaned_geoms.keys()):
        geojson_geom, final_geom = cleaned_geoms[key]
        valid_features += 1
        if final_geom.geom_type == "Polygon":
            polygon_count += 1
        elif final_geom.geom_type == "MultiPolygon":
            multipolygon_count += 1

        rep = final_geom.representative_point()
        props = dict(properties_by_key[key])
        props["rep_lon"] = round(float(rep.x), decimals)
        props["rep_lat"] = round(float(rep.y), decimals)
        features.append(
            {
                "type": "Feature",
                "properties": props,
                "geometry": geojson_geom,
            }
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(
            {"type": "FeatureCollection", "features": features},
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )

    return {
        "total_features": total_features,
        "valid_features": valid_features,
        "invalid_features": invalid_features,
        "polygon_count": polygon_count,
        "multipolygon_count": multipolygon_count,
    }


def build_areas_geojson(
    crosswalk: list[CrosswalkRecord],
    geometries: dict[tuple[str, int], BaseGeometry],
    postal_rows: list[ParsedPostalRow],
    out_path: Path,
    ward_names: dict[str, str] | None = None,
) -> dict[str, int]:
    """Merge matched e-Stat geometries per (municipality, postcode) and write GeoJSON."""
    ward_map = ward_names or {}
    grouped: dict[tuple[str, str], list[CrosswalkRecord]] = defaultdict(list)
    for rec in crosswalk:
        if rec.postcode:
            grouped[(rec.municipality, rec.postcode)].append(rec)

    towns_by_code: dict[tuple[str, str], set[str]] = defaultdict(set)
    for prow in postal_rows:
        towns_by_code[(prow.municipality, prow.postcode)].add(prow.town_raw)

    total_features = 0
    invalid_features = 0
    rounded_by_key: dict[tuple[str, str], tuple[dict[str, Any], BaseGeometry]] = {}
    properties_by_key: dict[tuple[str, str], dict[str, Any]] = {}

    for municipality, postcode in sorted(grouped.keys()):
        recs = grouped[(municipality, postcode)]
        geoms = [
            geometries[(municipality, rec.source_row)]
            for rec in recs
            if (municipality, rec.source_row) in geometries
        ]
        total_features += 1
        if not geoms:
            invalid_features += 1
            continue

        merged = unary_union(geoms)
        rounded_result = _to_rounded_geojson_and_geom(merged, decimals=COORD_DECIMALS)
        if rounded_result is None:
            invalid_features += 1
            continue

        key = (municipality, postcode)
        rounded_by_key[key] = rounded_result
        ward_name = recs[0].ward_name or ward_map.get(municipality, "")
        postal_town = ";".join(sorted(towns_by_code.get(key, set())))
        match_tier = ";".join(sorted({r.match_tier for r in recs if r.match_tier}))
        properties_by_key[key] = {
            "municipality": municipality,
            "ward_name": ward_name,
            "postcode": postcode,
            "postal_town": postal_town,
            "match_tier": match_tier,
            "source_parts": len(geoms),
            "status": "estimated",
        }

    return finalize_and_write_areas_geojson(
        rounded_by_key=rounded_by_key,
        properties_by_key=properties_by_key,
        total_features=total_features,
        initial_invalid_features=invalid_features,
        out_path=out_path,
        decimals=COORD_DECIMALS,
    )


def build_deferred_geojson(
    crosswalk: list[CrosswalkRecord],
    geometries: dict[tuple[str, int], BaseGeometry],
    out_path: Path,
    ward_names: dict[str, str] | None = None,
    deferred_tiers: tuple[str, ...] = (
        "banchi_split_deferred",
        "banchi_split_unresolvable",
        "homonym_touri_deferred",
        "unresolved_remainder",
    ),
) -> int:
    """Export deferred/unresolved e-Stat polygons to GeoJSON for map inspection."""
    ward_map = ward_names or {}
    allowed_tiers = set(deferred_tiers)
    deferred_records = sorted(
        (rec for rec in crosswalk if rec.match_tier in allowed_tiers),
        key=lambda rec: (rec.municipality, rec.key_code, rec.source_row),
    )

    features: list[dict[str, Any]] = []
    for rec in deferred_records:
        geom = geometries.get((rec.municipality, rec.source_row))
        if geom is None:
            continue

        rounded_result = _to_rounded_geojson_and_geom(geom, decimals=COORD_DECIMALS)
        if rounded_result is None:
            continue

        geojson_geom, final_geom = rounded_result
        rep = final_geom.representative_point()
        ward_name = rec.ward_name or ward_map.get(rec.municipality, "")

        features.append(
            {
                "type": "Feature",
                "properties": {
                    "municipality": rec.municipality,
                    "ward_name": ward_name,
                    "key_code": rec.key_code,
                    "s_name": rec.s_name,
                    "match_tier": rec.match_tier,
                    "defer_reason": rec.match_tier,
                    "conflict_postcodes": rec.conflict_postcodes,
                    "rep_lon": round(float(rep.x), COORD_DECIMALS),
                    "rep_lat": round(float(rep.y), COORD_DECIMALS),
                    "status": rec.match_tier,
                },
                "geometry": geojson_geom,
            }
        )

    collection = {
        "type": "FeatureCollection",
        "features": features,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(collection, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return len(features)


_UTM_TRANSFORMERS: dict[int, Transformer] = {}


def get_utm_transformer(lon: float) -> Transformer:
    """Return cached WGS84 -> local WGS84/UTM zone Transformer for meter-scale checks."""
    zone = int((lon + 180.0) // 6.0) + 1
    if zone not in _UTM_TRANSFORMERS:
        _UTM_TRANSFORMERS[zone] = Transformer.from_crs(
            "EPSG:4326", f"EPSG:326{zone:02d}", always_xy=True
        )
    return _UTM_TRANSFORMERS[zone]


def _transform_coords_array(coords: Any, transformer: Transformer) -> Any:
    """Vectorized coordinate transform compatible with shapely.transform."""
    xs, ys = transformer.transform(coords[:, 0], coords[:, 1])
    return np.column_stack((xs, ys))


def project_to_utm(geom: BaseGeometry, transformer: Transformer) -> BaseGeometry:
    """Transform a Shapely geometry using a cached pyproj Transformer."""
    return shapely.transform(
        geom,
        lambda coords: _transform_coords_array(coords, transformer),
        interleaved=True,
    )
