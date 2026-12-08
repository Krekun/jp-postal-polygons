"""Phase 1 distribution exporter: GeoParquet 1.1, DuckDB views, gzipped GeoJSON, and metadata."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import platform
import re
import subprocess
import time
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, fields, is_dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Union, get_args, get_origin, get_type_hints

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import shapely
from pyproj import CRS, proj_version_str
from shapely.geometry import MultiPolygon, Polygon, mapping
from shapely.geometry.base import BaseGeometry

from jp_postal_polygons.config import ROOT_DIR
from jp_postal_polygons.geometry import (
    COORD_DECIMALS,
    check_overlaps_strtree,
    geodesic_area_m2,
)
from jp_postal_polygons.match import CrosswalkRecord, PostalStatusRecord
from jp_postal_polygons.normalize import normalize_text

if TYPE_CHECKING:
    from jp_postal_polygons.config import SourcesConfig
    from jp_postal_polygons.population import CensusCrosswalkRow, PostalAreaStats

DISCLAIMER_TEXT = (
    "推計データ（日本郵便・e-Stat・国土交通省・デジタル庁の公表データを加工）。"
    "非公式であり、測量・登記・法務用途には使用できません。"
)

LICENSE_METADATA: dict[str, Any] = {
    "name": "CC BY 4.0",
    "url": "https://creativecommons.org/licenses/by/4.0/",
    "author": "Kuretan",
    "attribution": (
        "Created by Kuretan using Japan Post postal code data (utf_ken_all), "
        "e-Stat Population Census small-area boundaries and statistics, "
        "MLIT Block-Level (20.0a) and Oaza/Chome-Level (19.0b) Location Reference Information, "
        "and Digital Agency Address Base Registry (ABR) town data."
    ),
    "sources": [
        "日本郵便株式会社 郵便番号データ（加工して利用）",
        "総務省統計局 政府統計の総合窓口（e-Stat）国勢調査 小地域境界・統計データ（加工して利用）",
        "国土交通省 街区レベル位置参照情報（20.0a）および大字・町丁目レベル位置参照情報（19.0b）（加工して利用）",
        "デジタル庁 アドレス・ベース・レジストリ（町字マスター・町字位置参照データ、公共データ利用規約第1.0版 / CC BY 4.0 互換、加工して利用）",
    ],
    "disclaimer": (
        "本データセットは公的機関の公表データをもとに独自アルゴリズムで加工・推計した非公式データです。"
        "日本郵便・総務省・国土交通省・デジタル庁の公式見解・公式境界を示すものではなく、"
        "測量・登記・法務・ナビゲーション等の正確な位置・境界が求められる用途には使用できません。"
        "また、国・府省等または日本郵便株式会社が作成したかのような態様で公表することはできません。"
        "地図上の空白域には未解決・対象外の住所が含まれ、人口ゼロを意味しません。"
        "自治体総数との比較には未配分分（postal_code IS NULL）も含めてください。"
    ),
}

BBOX_ARROW_TYPE = pa.struct(
    [
        pa.field("xmin", pa.float64(), nullable=False),
        pa.field("ymin", pa.float64(), nullable=False),
        pa.field("xmax", pa.float64(), nullable=False),
        pa.field("ymax", pa.float64(), nullable=False),
    ]
)

AREAS_SCHEMA_FIELDS: list[pa.Field] = [
    pa.field("postal_code", pa.string(), nullable=False),
    pa.field("pref_code", pa.string(), nullable=False),
    pa.field("municipality_code", pa.string(), nullable=False),
    pa.field("ward_name", pa.string(), nullable=False),
    pa.field("postal_town", pa.string(), nullable=False),
    pa.field("is_partial", pa.bool_(), nullable=False),
    pa.field("area_m2", pa.float64(), nullable=False),
    pa.field("centroid_lon", pa.float64(), nullable=False),
    pa.field("centroid_lat", pa.float64(), nullable=False),
    pa.field("repr_lon", pa.float64(), nullable=False),
    pa.field("repr_lat", pa.float64(), nullable=False),
    pa.field("population_est", pa.float64(), nullable=True),
    pa.field("households_est", pa.float64(), nullable=True),
    pa.field("population_density_km2", pa.float64(), nullable=True),
    pa.field("household_density_km2", pa.float64(), nullable=True),
    pa.field("census_year", pa.int32(), nullable=False),
    pa.field("boundary_year", pa.int32(), nullable=False),
    pa.field("postal_version", pa.string(), nullable=False),
    pa.field("dataset_version", pa.string(), nullable=False),
    pa.field("match_method", pa.string(), nullable=False),
    pa.field("geometry_method", pa.string(), nullable=False),
    pa.field("allocation_method", pa.string(), nullable=False),
    pa.field("confidence_level", pa.string(), nullable=False),
    pa.field("quality_flags", pa.string(), nullable=False),
    pa.field("reference_point_count", pa.int32(), nullable=False),
    pa.field("source_area_count", pa.int32(), nullable=False),
    pa.field("bbox", BBOX_ARROW_TYPE, nullable=False),
    pa.field("geometry", pa.binary(), nullable=False),
]

DEFERRED_SCHEMA_FIELDS: list[pa.Field] = [
    pa.field("pref_code", pa.string(), nullable=False),
    pa.field("municipality", pa.string(), nullable=False),
    pa.field("ward_name", pa.string(), nullable=False),
    pa.field("source_row", pa.int32(), nullable=False),
    pa.field("key_code", pa.string(), nullable=False),
    pa.field("s_name", pa.string(), nullable=False),
    pa.field("s_name_norm", pa.string(), nullable=False),
    pa.field("postcode", pa.string(), nullable=False),
    pa.field("match_tier", pa.string(), nullable=False),
    pa.field("match_rule", pa.string(), nullable=False),
    pa.field("conflict_postcodes", pa.string(), nullable=False),
    pa.field("area_m2", pa.float64(), nullable=False),
    pa.field("repr_lon", pa.float64(), nullable=False),
    pa.field("repr_lat", pa.float64(), nullable=False),
    pa.field("bbox", BBOX_ARROW_TYPE, nullable=False),
    pa.field("geometry", pa.binary(), nullable=False),
]

CROSSWALK_SCHEMA = pa.schema(
    [
        pa.field("municipality", pa.string(), nullable=False),
        pa.field("ward_name", pa.string(), nullable=False),
        pa.field("source_row", pa.int32(), nullable=False),
        pa.field("key_code", pa.string(), nullable=False),
        pa.field("s_name", pa.string(), nullable=False),
        pa.field("s_name_norm", pa.string(), nullable=False),
        pa.field("postcode", pa.string(), nullable=False),
        pa.field("match_tier", pa.string(), nullable=False),
        pa.field("match_rule", pa.string(), nullable=False),
        pa.field("conflict_postcodes", pa.string(), nullable=False),
    ]
)

POSTAL_STATUS_SCHEMA = pa.schema(
    [
        pa.field("municipality", pa.string(), nullable=False),
        pa.field("ward_name", pa.string(), nullable=False),
        pa.field("postcode", pa.string(), nullable=False),
        pa.field("town_raw", pa.string(), nullable=False),
        pa.field("category", pa.string(), nullable=False),
        pa.field("paren_detail", pa.string(), nullable=False),
        pa.field("matched_polygon_count", pa.int32(), nullable=False),
        pa.field("match_tiers", pa.string(), nullable=False),
        pa.field("status", pa.string(), nullable=False),
    ]
)

POSTCODE_CANDIDATES_SCHEMA = pa.schema(
    [
        pa.field("postal_row_id", pa.string(), nullable=False),
        pa.field("municipality_code", pa.string(), nullable=False),
        pa.field("postal_code", pa.string(), nullable=False),
        pa.field("postal_town", pa.string(), nullable=False),
        pa.field("support_area_id", pa.string(), nullable=False),
        pa.field("support_area_type", pa.string(), nullable=False),
        pa.field("relation_type", pa.string(), nullable=False),
        pa.field("evidence_source", pa.string(), nullable=False),
        pa.field("evidence_ref", pa.string(), nullable=False),
        pa.field("source_version", pa.string(), nullable=False),
    ]
)


def _get_config_value(obj: Any, key: str, default: Any = None) -> Any:
    """Read an attribute or mapping key from a config object or dict."""
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _sources_to_dict(sources_config: Any, postal_version: str) -> dict[str, Any]:
    """Serialize SourcesConfig into a deterministic JSON-compatible dictionary."""
    if is_dataclass(sources_config) and not isinstance(sources_config, type):
        data = dict(asdict(sources_config))
    elif isinstance(sources_config, Mapping):
        data = dict(sources_config)
    else:
        data = {k: v for k, v in vars(sources_config).items() if not k.startswith("_")}
    data["postal_version"] = postal_version
    return {k: data[k] for k in sorted(data)}


def _normalize_multipolygon(geom: BaseGeometry) -> MultiPolygon | None:
    """Normalize any polygonal geometry into a 2D MultiPolygon, or return None."""
    if geom is None or geom.is_empty:
        return None
    if isinstance(geom, Polygon):
        polygons = [geom]
    elif isinstance(geom, MultiPolygon):
        polygons = [p for p in geom.geoms if not p.is_empty]
    elif hasattr(geom, "geoms"):
        polygons = []
        for part in geom.geoms:
            if part.is_empty:
                continue
            if isinstance(part, Polygon):
                polygons.append(part)
            elif isinstance(part, MultiPolygon):
                polygons.extend(p for p in part.geoms if not p.is_empty)
    else:
        return None
    if not polygons:
        return None
    return shapely.force_2d(MultiPolygon(polygons))


def _round_coords(coords: Any, decimals: int = COORD_DECIMALS) -> Any:
    """Recursively round GeoJSON coordinate sequences to fixed decimal places."""
    if isinstance(coords, (list, tuple)):
        if coords and isinstance(coords[0], (int, float)):
            return [round(float(v), decimals) for v in coords]
        return [_round_coords(item, decimals) for item in coords]
    return coords


def _geom_to_geojson_dict(geom: BaseGeometry, decimals: int = COORD_DECIMALS) -> dict[str, Any]:
    """Convert geometry to deterministic GeoJSON geometry dict with rounded coordinates."""
    geo_dict = mapping(geom)
    return {
        "type": str(geo_dict["type"]),
        "coordinates": _round_coords(geo_dict["coordinates"], decimals),
    }


def _crs84_projjson() -> dict[str, Any]:
    """Return the OGC:CRS84 PROJJSON dictionary."""
    return CRS("OGC:CRS84").to_json_dict()


def _build_geoparquet_metadata(global_bbox: list[float] | None) -> dict[str, Any]:
    """Build GeoParquet 1.1 metadata payload for the primary WKB geometry column."""
    col_meta: dict[str, Any] = {
        "encoding": "WKB",
        "geometry_types": ["MultiPolygon"],
        "crs": _crs84_projjson(),
        "covering": {
            "bbox": {
                "xmin": ["bbox", "xmin"],
                "ymin": ["bbox", "ymin"],
                "xmax": ["bbox", "xmax"],
                "ymax": ["bbox", "ymax"],
            }
        },
    }
    if global_bbox is not None:
        col_meta["bbox"] = global_bbox

    return {
        "version": "1.1.0",
        "primary_column": "geometry",
        "columns": {
            "geometry": col_meta,
        },
    }


def _compute_global_bbox(bboxes: list[tuple[float, float, float, float]]) -> list[float] | None:
    """Compute overall [xmin, ymin, xmax, ymax] across a list of bounding boxes."""
    if not bboxes:
        return None
    return [
        min(b[0] for b in bboxes),
        min(b[1] for b in bboxes),
        max(b[2] for b in bboxes),
        max(b[3] for b in bboxes),
    ]


def _make_bbox_array(bboxes: list[tuple[float, float, float, float]]) -> pa.StructArray:
    """Build an Arrow StructArray matching BBOX_ARROW_TYPE."""
    if not bboxes:
        return pa.array([], type=BBOX_ARROW_TYPE)
    return pa.StructArray.from_arrays(
        [
            pa.array([b[0] for b in bboxes], type=pa.float64()),
            pa.array([b[1] for b in bboxes], type=pa.float64()),
            pa.array([b[2] for b in bboxes], type=pa.float64()),
            pa.array([b[3] for b in bboxes], type=pa.float64()),
        ],
        fields=list(BBOX_ARROW_TYPE),
    )


def _write_parquet_zstd(table: pa.Table, path: Path, row_group_size: int) -> None:
    """Write a PyArrow table to Parquet with ZSTD compression and deterministic settings."""
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(
        table,
        path,
        compression="zstd",
        row_group_size=max(1, int(row_group_size)),
        use_dictionary=True,
        write_statistics=True,
    )


def _python_type_to_arrow(annotation: Any) -> tuple[pa.DataType, bool]:
    """Infer PyArrow DataType and nullability from a Python type annotation."""
    origin = get_origin(annotation)
    nullable = False
    target = annotation

    if origin is Union or str(origin) == "types.UnionType":
        args = [arg for arg in get_args(annotation) if arg is not type(None)]
        nullable = len(args) < len(get_args(annotation))
        if len(args) == 1:
            target = args[0]

    if target is str:
        return pa.string(), nullable
    if target is bool:
        return pa.bool_(), nullable
    if target is int:
        return pa.int64(), nullable
    if target is float:
        return pa.float64(), nullable
    return pa.string(), True


def _infer_dataclass_schema(
    cls: type[Any],
    rows: Sequence[Any],
) -> pa.Schema:
    """Build a deterministic PyArrow schema from a dataclass type or sample rows."""
    if is_dataclass(cls):
        try:
            hints = get_type_hints(cls)
        except Exception:
            hints = {}
        arrow_fields: list[pa.Field] = []
        for f in fields(cls):
            hint = hints.get(f.name, f.type)
            dtype, nullable = _python_type_to_arrow(hint)
            arrow_fields.append(pa.field(f.name, dtype, nullable=nullable))
        return pa.schema(arrow_fields)

    if rows and is_dataclass(rows[0]):
        return _infer_dataclass_schema(type(rows[0]), rows)

    if rows and isinstance(rows[0], Mapping):
        sample = rows[0]
        inferred_fields: list[pa.Field] = []
        for col in sample:
            val = next((r.get(col) for r in rows if r.get(col) is not None), None)
            if isinstance(val, bool):
                dtype = pa.bool_()
            elif isinstance(val, int):
                dtype = pa.int64()
            elif isinstance(val, float):
                dtype = pa.float64()
            else:
                dtype = pa.string()
            inferred_fields.append(pa.field(str(col), dtype, nullable=True))
        return pa.schema(inferred_fields)

    return pa.schema([])


def _build_areas_table(
    areas_by_key: dict[tuple[str, str], dict[str, Any]],
    postal_stats: dict[tuple[str, str], PostalAreaStats],
    dataset_version: str,
    postal_version: str,
    sources_config: Any,
) -> tuple[pa.Table, dict[tuple[str, str], MultiPolygon], list[dict[str, Any]]]:
    """Construct the GeoParquet 1.1 table and normalized MultiPolygons for japan_postal_areas."""
    census_year = int(_get_config_value(sources_config, "estat_year", 2020))
    boundary_year = int(_get_config_value(sources_config, "boundary_year", census_year))

    sorted_items = sorted(
        areas_by_key.items(),
        key=lambda item: (str(item[0][0])[:2], str(item[0][0]), str(item[0][1])),
    )

    cols: dict[str, list[Any]] = {
        f.name: [] for f in AREAS_SCHEMA_FIELDS if f.name not in ("bbox", "geometry")
    }
    bboxes: list[tuple[float, float, float, float]] = []
    wkbs: list[bytes] = []
    normalized_geoms: dict[tuple[str, str], MultiPolygon] = {}
    geojson_records: list[dict[str, Any]] = []

    for (municipality, postcode), entry in sorted_items:
        raw_geom = entry.get("geom")
        if raw_geom is None:
            continue
        multi_geom = _normalize_multipolygon(raw_geom)
        if multi_geom is None:
            continue

        muni_code = str(municipality).strip()
        postal_code = str(postcode).strip()
        pref_code = muni_code[:2]

        stats = postal_stats.get((muni_code, postal_code)) or postal_stats.get(
            (municipality, postcode)
        )

        if stats is not None:
            area_m2 = float(stats.area_m2)
            centroid_lon = float(stats.centroid_lon)
            centroid_lat = float(stats.centroid_lat)
            repr_lon = float(stats.repr_lon)
            repr_lat = float(stats.repr_lat)
            pop_est = float(stats.population_est) if stats.population_est is not None else None
            hh_est = float(stats.households_est) if stats.households_est is not None else None
            pop_dens = (
                float(stats.population_density_km2)
                if stats.population_density_km2 is not None
                else None
            )
            hh_dens = (
                float(stats.household_density_km2)
                if stats.household_density_km2 is not None
                else None
            )
            allocation_method = str(stats.allocation_method or "")
            geometry_method = str(entry.get("geometry_method") or stats.geometry_method or "")
            merged_flags = {
                f.strip()
                for raw in (stats.quality_flags, entry.get("quality_flags"))
                if raw
                for f in str(raw).split(";")
                if f.strip()
            }
            quality_flags = ";".join(sorted(merged_flags))
            source_area_count = int(stats.source_area_count)
        else:
            area_m2 = round(geodesic_area_m2(multi_geom), 4)
            centroid_pt = multi_geom.centroid
            repr_pt = multi_geom.representative_point()
            centroid_lon = round(float(centroid_pt.x), COORD_DECIMALS)
            centroid_lat = round(float(centroid_pt.y), COORD_DECIMALS)
            repr_lon = round(float(repr_pt.x), COORD_DECIMALS)
            repr_lat = round(float(repr_pt.y), COORD_DECIMALS)
            pop_est = None
            hh_est = None
            pop_dens = None
            hh_dens = None
            allocation_method = str(entry.get("allocation_method") or "unavailable")
            geometry_method = str(entry.get("geometry_method") or "")
            quality_flags = str(entry.get("quality_flags") or "")
            source_area_count = int(entry.get("source_area_count") or 0)

        ward_name = str(entry.get("ward_name") or "")
        postal_town = str(entry.get("postal_town") or "")
        is_partial = bool(entry.get("is_partial", False))
        match_method = str(entry.get("match_method") or "")
        confidence_level = str(entry.get("confidence_level") or "")
        reference_point_count = int(entry.get("reference_point_count") or 0)

        xmin, ymin, xmax, ymax = (float(v) for v in multi_geom.bounds)
        wkb = shapely.to_wkb(multi_geom, output_dimension=2)

        cols["postal_code"].append(postal_code)
        cols["pref_code"].append(pref_code)
        cols["municipality_code"].append(muni_code)
        cols["ward_name"].append(ward_name)
        cols["postal_town"].append(postal_town)
        cols["is_partial"].append(is_partial)
        cols["area_m2"].append(area_m2)
        cols["centroid_lon"].append(centroid_lon)
        cols["centroid_lat"].append(centroid_lat)
        cols["repr_lon"].append(repr_lon)
        cols["repr_lat"].append(repr_lat)
        cols["population_est"].append(pop_est)
        cols["households_est"].append(hh_est)
        cols["population_density_km2"].append(pop_dens)
        cols["household_density_km2"].append(hh_dens)
        cols["census_year"].append(census_year)
        cols["boundary_year"].append(boundary_year)
        cols["postal_version"].append(postal_version)
        cols["dataset_version"].append(dataset_version)
        cols["match_method"].append(match_method)
        cols["geometry_method"].append(geometry_method)
        cols["allocation_method"].append(allocation_method)
        cols["confidence_level"].append(confidence_level)
        cols["quality_flags"].append(quality_flags)
        cols["reference_point_count"].append(reference_point_count)
        cols["source_area_count"].append(source_area_count)
        bboxes.append((xmin, ymin, xmax, ymax))
        wkbs.append(wkb)
        normalized_geoms[(muni_code, postal_code)] = multi_geom

        geojson_records.append(
            {
                "pref_code": pref_code,
                "properties": {
                    "area_m2": area_m2,
                    "census_year": census_year,
                    "confidence_level": confidence_level,
                    "dataset_version": dataset_version,
                    "disclaimer": DISCLAIMER_TEXT,
                    "geometry_method": geometry_method,
                    "households_est": hh_est,
                    "is_partial": is_partial,
                    "match_method": match_method,
                    "municipality_code": muni_code,
                    "population_est": pop_est,
                    "postal_code": postal_code,
                    "postal_town": postal_town,
                    "pref_code": pref_code,
                    "quality_flags": quality_flags,
                    "source_area_count": source_area_count,
                    "ward_name": ward_name,
                },
                "geometry": _geom_to_geojson_dict(multi_geom, decimals=COORD_DECIMALS),
            }
        )

    global_bbox = _compute_global_bbox(bboxes)
    geo_meta = _build_geoparquet_metadata(global_bbox)
    schema = pa.schema(
        AREAS_SCHEMA_FIELDS,
        metadata={b"geo": json.dumps(geo_meta, sort_keys=True, ensure_ascii=False).encode("utf-8")},
    )

    arrays: dict[str, pa.Array] = {}
    for field in AREAS_SCHEMA_FIELDS:
        if field.name == "bbox":
            arrays["bbox"] = _make_bbox_array(bboxes)
        elif field.name == "geometry":
            arrays["geometry"] = pa.array(wkbs, type=pa.binary())
        else:
            arrays[field.name] = pa.array(cols[field.name], type=field.type)

    table = pa.table(arrays, schema=schema)
    return table, normalized_geoms, geojson_records


def _build_census_crosswalk_table(
    census_crosswalk: list[CensusCrosswalkRow],
) -> pa.Table:
    """Build deterministically sorted Arrow table for postal_census_crosswalk.parquet."""
    try:
        from jp_postal_polygons.population import CensusCrosswalkRow as RowClass
    except Exception:
        RowClass = type(census_crosswalk[0]) if census_crosswalk else object

    def _get_val(row: Any, name: str) -> Any:
        if isinstance(row, Mapping):
            return row.get(name)
        return getattr(row, name, None)

    sorted_rows = sorted(
        census_crosswalk,
        key=lambda r: (
            _get_val(r, "census_key") is None,
            str(_get_val(r, "census_key") or ""),
            _get_val(r, "postal_code") is None,
            str(_get_val(r, "postal_code") or ""),
        ),
    )

    schema = _infer_dataclass_schema(RowClass, sorted_rows)
    if len(schema) == 0:
        return pa.table({})

    columns: dict[str, pa.Array] = {}
    for field in schema:
        values = [_get_val(r, field.name) for r in sorted_rows]
        columns[field.name] = pa.array(values, type=field.type)
    return pa.table(columns, schema=schema)


def _build_crosswalk_table(crosswalk: list[CrosswalkRecord]) -> pa.Table:
    """Build deterministically sorted Arrow table for crosswalk.parquet."""
    sorted_rows = sorted(
        crosswalk,
        key=lambda r: (r.municipality, r.source_row, r.key_code, r.s_name),
    )
    arrays = {
        field.name: pa.array([getattr(r, field.name) for r in sorted_rows], type=field.type)
        for field in CROSSWALK_SCHEMA
    }
    return pa.table(arrays, schema=CROSSWALK_SCHEMA)


def _build_postal_status_table(postal_status: list[PostalStatusRecord]) -> pa.Table:
    """Build deterministically sorted Arrow table for postal_status.parquet."""
    sorted_rows = sorted(
        postal_status,
        key=lambda r: (r.municipality, r.postcode, r.town_raw),
    )
    arrays = {
        field.name: pa.array([getattr(r, field.name) for r in sorted_rows], type=field.type)
        for field in POSTAL_STATUS_SCHEMA
    }
    return pa.table(arrays, schema=POSTAL_STATUS_SCHEMA)


def _build_deferred_table(
    deferred_records: list[tuple[CrosswalkRecord, BaseGeometry]],
) -> pa.Table:
    """Build GeoParquet 1.1 Arrow table for deferred_areas.parquet."""
    sorted_records = sorted(
        deferred_records,
        key=lambda item: (item[0].municipality, item[0].key_code, item[0].source_row),
    )

    cols: dict[str, list[Any]] = {
        f.name: [] for f in DEFERRED_SCHEMA_FIELDS if f.name not in ("bbox", "geometry")
    }
    bboxes: list[tuple[float, float, float, float]] = []
    wkbs: list[bytes] = []

    for rec, raw_geom in sorted_records:
        multi_geom = _normalize_multipolygon(raw_geom)
        if multi_geom is None:
            continue
        repr_pt = multi_geom.representative_point()
        xmin, ymin, xmax, ymax = (float(v) for v in multi_geom.bounds)
        wkb = shapely.to_wkb(multi_geom, output_dimension=2)

        cols["pref_code"].append(rec.municipality[:2])
        cols["municipality"].append(rec.municipality)
        cols["ward_name"].append(rec.ward_name)
        cols["source_row"].append(int(rec.source_row))
        cols["key_code"].append(rec.key_code)
        cols["s_name"].append(rec.s_name)
        cols["s_name_norm"].append(rec.s_name_norm)
        cols["postcode"].append(rec.postcode)
        cols["match_tier"].append(rec.match_tier)
        cols["match_rule"].append(rec.match_rule)
        cols["conflict_postcodes"].append(rec.conflict_postcodes)
        cols["area_m2"].append(round(geodesic_area_m2(multi_geom), 4))
        cols["repr_lon"].append(round(float(repr_pt.x), COORD_DECIMALS))
        cols["repr_lat"].append(round(float(repr_pt.y), COORD_DECIMALS))
        bboxes.append((xmin, ymin, xmax, ymax))
        wkbs.append(wkb)

    global_bbox = _compute_global_bbox(bboxes)
    geo_meta = _build_geoparquet_metadata(global_bbox)
    schema = pa.schema(
        DEFERRED_SCHEMA_FIELDS,
        metadata={b"geo": json.dumps(geo_meta, sort_keys=True, ensure_ascii=False).encode("utf-8")},
    )

    arrays: dict[str, pa.Array] = {}
    for field in DEFERRED_SCHEMA_FIELDS:
        if field.name == "bbox":
            arrays["bbox"] = _make_bbox_array(bboxes)
        elif field.name == "geometry":
            arrays["geometry"] = pa.array(wkbs, type=pa.binary())
        else:
            arrays[field.name] = pa.array(cols[field.name], type=field.type)

    return pa.table(arrays, schema=schema)


_LEADING_OAZA_EXPORTER_RE = re.compile(r"^(?:大字|字)")
_EXCLUDED_EXPORT_TIERS = {"excluded_no_name", "excluded_water_or_empty", "water_or_empty"}


def _build_postcode_candidates_table(
    postal_status: Sequence[PostalStatusRecord],
    crosswalk: Sequence[CrosswalkRecord],
    deferred_records: Sequence[tuple[CrosswalkRecord, BaseGeometry]],
    census_year: int,
    postal_version: str,
) -> pa.Table:
    """Build deterministic candidate relation table for unresolved/deferred postal rows."""
    sorted_ps = sorted(
        postal_status,
        key=lambda r: (r.municipality, r.postcode, r.town_raw),
    )
    seq_by_key: Counter[tuple[str, str]] = Counter()
    ps_rows_by_key: dict[tuple[str, str], list[tuple[str, PostalStatusRecord]]] = defaultdict(list)
    unmatched_normal_rows: list[tuple[str, PostalStatusRecord]] = []

    for ps in sorted_ps:
        key = (ps.municipality, ps.postcode)
        seq = seq_by_key[key]
        seq_by_key[key] += 1
        postal_row_id = f"{ps.municipality}:{ps.postcode}:{seq}"
        ps_rows_by_key[key].append((postal_row_id, ps))
        if ps.status == "unmatched" and ps.category in ("normal", "chome_only"):
            unmatched_normal_rows.append((postal_row_id, ps))

    source_version = f"census:{census_year}|postal:{postal_version}"
    candidates: dict[tuple[str, str, str], tuple[str, ...]] = {}

    for rec, _geom in sorted(
        deferred_records,
        key=lambda item: (item[0].municipality, item[0].key_code, item[0].source_row),
    ):
        if rec.match_tier == "homonym_touri_deferred":
            relation_type = "street_condition"
            support_type = "deferred_polygon"
            evidence_source = "deferred_conflict_postcodes"
        elif rec.match_tier == "unresolved_remainder":
            relation_type = "quarantined_remainder"
            support_type = "quarantined_remainder_polygon"
            evidence_source = "quarantined_suspicious_remainder"
        else:
            relation_type = "banchi_or_koaza_split"
            support_type = "deferred_polygon"
            evidence_source = "deferred_conflict_postcodes"

        support_area_id = rec.key_code or f"{rec.municipality}:row:{rec.source_row}"
        for pc in sorted({p.strip() for p in rec.conflict_postcodes.split(";") if p.strip()}):
            for postal_row_id, ps in ps_rows_by_key.get((rec.municipality, pc), ()):
                dedup_key = (postal_row_id, support_area_id, relation_type)
                candidates[dedup_key] = (
                    postal_row_id,
                    rec.municipality,
                    pc,
                    ps.town_raw,
                    support_area_id,
                    support_type,
                    relation_type,
                    evidence_source,
                    rec.s_name or rec.s_name_norm,
                    source_version,
                )

    # For unmatched normal/chome_only postal rows (e.g. 平川市 大光寺一早稲田), link to matching
    # parent e-Stat polygon in the same municipality as a "within_parent" searchable candidate.
    parents_by_muni: dict[str, list[tuple[str, CrosswalkRecord]]] = defaultdict(list)
    for cw in crosswalk:
        if cw.match_tier in _EXCLUDED_EXPORT_TIERS or not cw.s_name_norm:
            continue
        base_cw = _LEADING_OAZA_EXPORTER_RE.sub("", cw.s_name_norm)
        if len(base_cw) >= 2:
            parents_by_muni[cw.municipality].append((base_cw, cw))

    for postal_row_id, ps in unmatched_normal_rows:
        base_raw = re.sub(r"[（(].*$", "", ps.town_raw).strip()
        if not base_raw:
            continue
        base_norm = _LEADING_OAZA_EXPORTER_RE.sub("", normalize_text(base_raw))
        if len(base_norm) < 2:
            continue
        matches = [
            (len(p_base), cw)
            for p_base, cw in parents_by_muni.get(ps.municipality, ())
            if base_norm == p_base or base_norm.startswith(p_base)
        ]
        if not matches:
            continue
        max_len = max(length for length, _ in matches)
        for length, cw in matches:
            if length != max_len:
                continue
            support_area_id = cw.key_code or f"{cw.municipality}:row:{cw.source_row}"
            dedup_key = (postal_row_id, support_area_id, "within_parent")
            if dedup_key not in candidates:
                candidates[dedup_key] = (
                    postal_row_id,
                    ps.municipality,
                    ps.postcode,
                    ps.town_raw,
                    support_area_id,
                    "estat_parent_polygon",
                    "within_parent",
                    "postal_town_prefix_in_estat",
                    cw.s_name,
                    source_version,
                )

    ordered_rows = [
        candidates[k]
        for k in sorted(
            candidates,
            key=lambda dk: (
                candidates[dk][1],
                candidates[dk][2],
                candidates[dk][0],
                candidates[dk][6],
                candidates[dk][4],
            ),
        )
    ]
    arrays = {
        field.name: pa.array([r[idx] for r in ordered_rows], type=field.type)
        for idx, field in enumerate(POSTCODE_CANDIDATES_SCHEMA)
    }
    return pa.table(arrays, schema=POSTCODE_CANDIDATES_SCHEMA)


def _write_deferred_geojson_gz(
    deferred_records: Sequence[tuple[CrosswalkRecord, BaseGeometry]],
    deferred_dir: Path,
    pref_codes: Sequence[str] = (),
) -> list[Path]:
    """Write deterministic gzipped deferred/quarantined GeoJSON files grouped by prefecture."""
    deferred_dir.mkdir(parents=True, exist_ok=True)
    by_pref: dict[str, list[dict[str, Any]]] = {str(p): [] for p in pref_codes}

    for rec, raw_geom in sorted(
        deferred_records,
        key=lambda item: (item[0].municipality, item[0].key_code, item[0].source_row),
    ):
        multi_geom = _normalize_multipolygon(raw_geom)
        if multi_geom is None:
            continue
        rep = multi_geom.representative_point()
        pref = rec.municipality[:2]
        by_pref.setdefault(pref, []).append(
            {
                "type": "Feature",
                "properties": {
                    "pref_code": pref,
                    "municipality_code": rec.municipality,
                    "ward_name": rec.ward_name,
                    "key_code": rec.key_code,
                    "s_name": rec.s_name,
                    "match_tier": rec.match_tier,
                    "match_rule": rec.match_rule,
                    "conflict_postcodes": rec.conflict_postcodes,
                    "area_m2": round(geodesic_area_m2(multi_geom), 4),
                    "repr_lon": round(float(rep.x), COORD_DECIMALS),
                    "repr_lat": round(float(rep.y), COORD_DECIMALS),
                },
                "geometry": _geom_to_geojson_dict(multi_geom, decimals=COORD_DECIMALS),
            }
        )

    written: list[Path] = []
    for pref in sorted(by_pref.keys()):
        payload = json.dumps(
            {"type": "FeatureCollection", "features": by_pref[pref]},
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        out_path = deferred_dir / f"{pref}.geojson.gz"
        with (
            out_path.open("wb") as raw_fh,
            gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0) as gz_fh,
        ):
            gz_fh.write(payload)
        written.append(out_path)
    return written


def _write_prefecture_geojson_gz(
    geojson_records: list[dict[str, Any]],
    geojson_dir: Path,
) -> list[Path]:
    """Write deterministic gzipped GeoJSON files grouped by prefecture code."""
    geojson_dir.mkdir(parents=True, exist_ok=True)
    by_pref: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in geojson_records:
        by_pref[rec["pref_code"]].append(
            {
                "type": "Feature",
                "properties": rec["properties"],
                "geometry": rec["geometry"],
            }
        )

    written: list[Path] = []
    for pref_code in sorted(by_pref.keys()):
        features = sorted(
            by_pref[pref_code],
            key=lambda f: (
                f["properties"]["municipality_code"],
                f["properties"]["postal_code"],
            ),
        )
        collection = {
            "type": "FeatureCollection",
            "features": features,
        }
        payload = json.dumps(
            collection,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")

        out_path = geojson_dir / f"{pref_code}.geojson.gz"
        with (
            out_path.open("wb") as raw_fh,
            gzip.GzipFile(
                filename="",
                mode="wb",
                fileobj=raw_fh,
                mtime=0,
            ) as gz_fh,
        ):
            gz_fh.write(payload)
        written.append(out_path)
    return written


def _run_overlap_check(geoms_by_key: dict[tuple[str, str], MultiPolygon]) -> dict[str, Any]:
    """Run check_overlaps_strtree across normalized geometries."""
    if not geoms_by_key:
        return {
            "checked_count": 0,
            "overlap_pair_count": 0,
            "total_overlap_area_m2": 0.0,
            "same_municipality_overlap_pair_count": 0,
            "same_municipality_overlap_area_m2": 0.0,
            "cross_municipality_overlap_pair_count": 0,
            "cross_municipality_overlap_area_m2": 0.0,
            "max_overlap_area_m2": 0.0,
            "examples": [],
        }

    items = [
        (f"{m}:{p}", geom) for (m, p), geom in sorted(geoms_by_key.items(), key=lambda kv: kv[0])
    ]
    return check_overlaps_strtree(items)


def _build_views_sql(census_schema: pa.Schema) -> str:
    """Build DuckDB SQL view definitions referencing the exported Parquet files."""
    census_cols = set(census_schema.names)
    muni_col = (
        "municipality_code"
        if "municipality_code" in census_cols
        else ("municipality" if "municipality" in census_cols else None)
    )
    pop_col = next(
        (
            c
            for c in (
                "allocated_population",
                "population_allocated",
                "population_est",
                "census_population",
                "population",
            )
            if c in census_cols
        ),
        None,
    )

    if muni_col and pop_col:
        conservation_sql = f"""CREATE OR REPLACE VIEW v_population_conservation_check AS
WITH postal_totals AS (
    SELECT
        pref_code,
        municipality_code,
        COUNT(*) AS postal_area_count,
        COUNT(population_est) AS populated_area_count,
        SUM(area_m2) AS total_area_m2,
        COALESCE(SUM(population_est), 0.0) AS postal_population_est,
        COALESCE(SUM(households_est), 0.0) AS postal_households_est
    FROM read_parquet('japan_postal_areas.parquet')
    GROUP BY pref_code, municipality_code
),
crosswalk_totals AS (
    SELECT
        {muni_col} AS municipality_code,
        COALESCE(SUM(CASE WHEN postal_code IS NOT NULL THEN {pop_col} ELSE 0.0 END), 0.0) AS crosswalk_allocated_pop,
        COALESCE(SUM(CASE WHEN postal_code IS NULL THEN {pop_col} ELSE 0.0 END), 0.0) AS crosswalk_unallocated_pop
    FROM read_parquet('postal_census_crosswalk.parquet')
    GROUP BY {muni_col}
)
SELECT
    p.pref_code,
    p.municipality_code,
    p.postal_area_count,
    p.populated_area_count,
    p.total_area_m2,
    p.postal_population_est,
    p.postal_households_est,
    COALESCE(c.crosswalk_allocated_pop, 0.0) AS crosswalk_allocated_pop,
    COALESCE(c.crosswalk_unallocated_pop, 0.0) AS crosswalk_unallocated_pop,
    p.postal_population_est - COALESCE(c.crosswalk_allocated_pop, 0.0) AS allocation_diff
FROM postal_totals p
LEFT JOIN crosswalk_totals c
    ON p.municipality_code = c.municipality_code
ORDER BY p.pref_code, p.municipality_code;"""
    else:
        conservation_sql = """CREATE OR REPLACE VIEW v_population_conservation_check AS
SELECT
    pref_code,
    municipality_code,
    COUNT(*) AS postal_area_count,
    COUNT(population_est) AS populated_area_count,
    SUM(area_m2) AS total_area_m2,
    COALESCE(SUM(population_est), 0.0) AS postal_population_est,
    COALESCE(SUM(households_est), 0.0) AS postal_households_est
FROM read_parquet('japan_postal_areas.parquet')
GROUP BY pref_code, municipality_code
ORDER BY pref_code, municipality_code;"""

    views = [
        "-- DuckDB analytical views for jp-postal-polygons distribution Parquet files",
        "",
        "CREATE OR REPLACE VIEW v_postal_areas AS",
        "SELECT *",
        "FROM read_parquet('japan_postal_areas.parquet');",
        "",
        conservation_sql,
        "",
        "CREATE OR REPLACE VIEW v_prefecture_summary AS",
        "SELECT",
        "    pref_code,",
        "    COUNT(*) AS postal_area_count,",
        "    COUNT(DISTINCT municipality_code) AS municipality_count,",
        "    COUNT(DISTINCT postal_code) AS unique_postal_codes,",
        "    SUM(area_m2) AS total_area_m2,",
        "    SUM(area_m2) / 1000000.0 AS total_area_km2,",
        "    COALESCE(SUM(population_est), 0.0) AS total_population_est,",
        "    COALESCE(SUM(households_est), 0.0) AS total_households_est,",
        "    CASE",
        "        WHEN SUM(area_m2) > 0 THEN COALESCE(SUM(population_est), 0.0) / (SUM(area_m2) / 1000000.0)",
        "        ELSE NULL",
        "    END AS population_density_km2",
        "FROM read_parquet('japan_postal_areas.parquet')",
        "GROUP BY pref_code",
        "ORDER BY pref_code;",
        "",
        "CREATE OR REPLACE VIEW v_tier_summary AS",
        "SELECT",
        "    match_tier,",
        "    COUNT(*) AS feature_count,",
        "    COUNT(DISTINCT municipality) AS municipality_count,",
        "    COUNT(DISTINCT CASE WHEN postcode <> '' THEN postcode END) AS distinct_postcodes",
        "FROM read_parquet('crosswalk.parquet')",
        "GROUP BY match_tier",
        "ORDER BY feature_count DESC, match_tier ASC;",
        "",
        "CREATE OR REPLACE VIEW v_postcode_candidates AS",
        "SELECT *",
        "FROM read_parquet('postcode_candidates.parquet');",
        "",
        "CREATE OR REPLACE VIEW v_unallocated_population_by_reason AS",
        "SELECT",
        "    geometry_method AS unallocated_reason,",
        "    COUNT(*) AS census_rows,",
        "    COALESCE(SUM(intersection_area_m2), 0.0) / 1000000.0 AS area_km2,",
        "    COALESCE(SUM(area_weight), 0.0) AS census_unit_weight_sum",
        "FROM read_parquet('postal_census_crosswalk.parquet')",
        "WHERE postal_code IS NULL",
        "GROUP BY geometry_method",
        "ORDER BY census_rows DESC, unallocated_reason ASC;",
        "",
    ]
    return "\n".join(views)


def _get_git_commit() -> str:
    """Return commit hash from JP_POSTAL_GIT_COMMIT, git HEAD, or 'unknown' on failure."""
    env_commit = os.environ.get("JP_POSTAL_GIT_COMMIT", "").strip()
    if env_commit:
        return env_commit
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        commit = proc.stdout.strip()
        return commit or "unknown"
    except Exception:
        return "unknown"


def _sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _build_prefecture_summary(
    areas_table: pa.Table,
    deferred_table: pa.Table,
    population_summary: Mapping[str, Any],
    postal_status: Sequence[PostalStatusRecord],
) -> list[dict[str, Any]]:
    """Build deterministic per-prefecture release metrics for metadata.json and release viewer."""
    pref_data: dict[str, dict[str, Any]] = {}
    unalloc_by_pref = population_summary.get("unallocated_population_by_pref") or {}
    quar_by_pref = population_summary.get("quarantined_population_by_pref") or {}

    def _get(pref: str) -> dict[str, Any]:
        return pref_data.setdefault(
            pref,
            {
                "pref_code": pref,
                "munis": set(),
                "postal_area_count": 0,
                "partial_area_count": 0,
                "area_m2": 0.0,
                "allocated_population": 0.0,
                "allocated_households": 0.0,
                "deferred_count": 0,
                "quarantined_count": 0,
                "generated_codes": set(),
                "all_codes": set(),
                "non_building_codes": set(),
                "resolvable_codes": set(),
            },
        )

    for pref, muni, pc, is_part, area, pop, hh in zip(
        areas_table["pref_code"].to_pylist(),
        areas_table["municipality_code"].to_pylist(),
        areas_table["postal_code"].to_pylist(),
        areas_table["is_partial"].to_pylist(),
        areas_table["area_m2"].to_pylist(),
        areas_table["population_est"].to_pylist(),
        areas_table["households_est"].to_pylist(),
        strict=False,
    ):
        entry = _get(str(pref))
        entry["munis"].add(str(muni))
        entry["postal_area_count"] += 1
        if is_part:
            entry["partial_area_count"] += 1
        entry["area_m2"] += float(area or 0.0)
        entry["generated_codes"].add((str(muni), str(pc)))
        if pop is not None:
            entry["allocated_population"] += float(pop)
        if hh is not None:
            entry["allocated_households"] += float(hh)

    for pref, muni, tier in zip(
        deferred_table["pref_code"].to_pylist(),
        deferred_table["municipality"].to_pylist(),
        deferred_table["match_tier"].to_pylist(),
        strict=False,
    ):
        entry = _get(str(pref))
        entry["munis"].add(str(muni))
        entry["deferred_count"] += 1
        if tier == "unresolved_remainder":
            entry["quarantined_count"] += 1

    for ps in postal_status:
        entry = _get(ps.municipality[:2])
        entry["munis"].add(ps.municipality)
        key = (ps.municipality, ps.postcode)
        entry["all_codes"].add(key)
        if ps.status != "building_floor_excluded":
            entry["non_building_codes"].add(key)
        if ps.status not in ("building_floor_excluded", "homonym_touri_deferred"):
            entry["resolvable_codes"].add(key)

    summary_rows: list[dict[str, Any]] = []
    for pref in sorted(pref_data.keys()):
        st = pref_data[pref]
        total_pc = len(st["all_codes"])
        non_bldg = len(st["non_building_codes"])
        res_cnt = len(st["resolvable_codes"])
        gen = st["generated_codes"]
        summary_rows.append(
            {
                "pref_code": pref,
                "municipality_count": len(st["munis"]),
                "postal_area_count": st["postal_area_count"],
                "partial_area_count": st["partial_area_count"],
                "postal_unique_postcodes": total_pc,
                "coverage_pct": round(len(gen) / total_pc * 100, 2) if total_pc else 0.0,
                "non_building_coverage_pct": round(
                    len(gen & st["non_building_codes"]) / non_bldg * 100, 2
                )
                if non_bldg
                else 0.0,
                "resolvable_coverage_pct": round(
                    len(gen & st["resolvable_codes"]) / res_cnt * 100, 2
                )
                if res_cnt
                else 0.0,
                "area_km2": round(st["area_m2"] / 1_000_000.0, 2),
                "allocated_population": round(st["allocated_population"], 1),
                "unallocated_population": round(float(unalloc_by_pref.get(pref, 0.0)), 1),
                "quarantined_population": round(float(quar_by_pref.get(pref, 0.0)), 1),
                "allocated_households": round(st["allocated_households"], 1),
                "deferred_count": st["deferred_count"],
                "quarantined_count": st["quarantined_count"],
            }
        )
    return summary_rows


def evaluate_quality_gate(
    *,
    region_id: str,
    areas_table: pa.Table,
    deferred_table: pa.Table,
    postal_status: Sequence[PostalStatusRecord],
    overlap_result: dict[str, Any],
    population_summary: dict[str, Any],
    overall_metrics: dict[str, Any] | None,
    expected_municipalities: Sequence[str] = (),
) -> dict[str, Any]:
    """Evaluate mandatory integrity checks and regional coverage regression gates."""
    areas_munis = set(areas_table["municipality_code"].to_pylist())
    deferred_munis = set(deferred_table["municipality"].to_pylist())
    present_munis = areas_munis | deferred_munis
    exp_munis = (
        set(expected_municipalities)
        if expected_municipalities
        else {ps.municipality for ps in postal_status}
    )
    missing_munis = sorted(exp_munis - present_munis)
    zero_primary_area_munis = sorted(exp_munis - areas_munis)

    overall_sec = (
        overall_metrics.get("overall", overall_metrics)
        if isinstance(overall_metrics, Mapping)
        else {}
    )
    invalid_features = int(
        (overall_sec.get("geometry") or {}).get("invalid_features", 0)
        if isinstance(overall_sec, Mapping)
        else 0
    )
    rem_leaked_feats = int(overall_sec.get("remainder_leaked_features", 0) or 0)
    rem_leaked_pop = float(population_summary.get("remainder_leaked_population", 0.0) or 0.0)
    res_cov_pct = float(overall_sec.get("postal_resolvable_coverage_pct", 0.0) or 0.0)

    same_muni_overlaps = int(
        overlap_result.get(
            "same_municipality_overlap_pair_count",
            overlap_result.get("overlap_pair_count", 0),
        )
    )
    checks: dict[str, dict[str, Any]] = {
        "missing_municipalities_zero": {
            "passed": len(missing_munis) == 0,
            "actual": len(missing_munis),
            "threshold": "== 0",
        },
        "invalid_features_zero": {
            "passed": invalid_features == 0,
            "actual": invalid_features,
            "threshold": "== 0",
        },
        "same_muni_overlap_zero": {
            "passed": same_muni_overlaps == 0,
            "actual": same_muni_overlaps,
            "threshold": "== 0",
        },
        "conservation_violations_zero": {
            "passed": int(population_summary.get("conservation_violations", 0)) == 0,
            "actual": int(population_summary.get("conservation_violations", 0)),
            "threshold": "== 0",
        },
        "kigo_e_anomalies_zero": {
            "passed": int(population_summary.get("kigo_e_anomalies", 0)) == 0,
            "actual": int(population_summary.get("kigo_e_anomalies", 0)),
            "threshold": "== 0",
        },
        "remainder_leaked_zero": {
            "passed": rem_leaked_feats == 0 and rem_leaked_pop == 0.0,
            "actual": {"features": rem_leaked_feats, "population": rem_leaked_pop},
            "threshold": "== 0",
        },
    }

    if region_id == "all_japan":
        checks["all_japan_resolvable_coverage"] = {
            "passed": res_cov_pct >= 91.5,
            "actual": res_cov_pct,
            "threshold": ">= 91.5%",
        }
    elif region_id == "tokyo23":
        checks["tokyo23_areas_min"] = {
            "passed": areas_table.num_rows >= 952,
            "actual": areas_table.num_rows,
            "threshold": ">= 952",
        }
    elif region_id == "kyoto_city":
        checks["kyoto_city_areas_min"] = {
            "passed": areas_table.num_rows >= 4600,
            "actual": areas_table.num_rows,
            "threshold": ">= 4600",
        }
    elif region_id == "sendai_city":
        checks["sendai_city_areas_min"] = {
            "passed": areas_table.num_rows >= 400,
            "actual": areas_table.num_rows,
            "threshold": ">= 400",
        }

    return {
        "region_id": region_id or "custom",
        "passed": all(item["passed"] for item in checks.values()),
        "zero_primary_area_municipalities": zero_primary_area_munis,
        "missing_municipalities": missing_munis,
        "checks": checks,
    }


def _build_metadata_dict(
    dataset_version: str,
    postal_version: str,
    sources_config: Any,
    overlap_result: dict[str, Any],
    population_summary: dict[str, Any],
    quality_gate: dict[str, Any] | None = None,
    prefecture_summary: list[dict[str, Any]] | None = None,
    counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Assemble distribution metadata.json structure."""
    uv_lock_path = ROOT_DIR / "uv.lock"
    uv_lock_sha256 = _sha256_file(uv_lock_path) if uv_lock_path.is_file() else "missing"

    return {
        "dataset_version": dataset_version,
        "schema_version": str(_get_config_value(sources_config, "release_schema_version", "1.0.0")),
        "algorithm_version": str(_get_config_value(sources_config, "algorithm_version", "1.0.0")),
        "git_commit": _get_git_commit(),
        "sources": _sources_to_dict(sources_config, postal_version),
        "build": {
            "python_version": platform.python_version(),
            "geos_version": shapely.geos_version_string,
            "proj_version": proj_version_str,
            "pyarrow_version": pa.__version__,
            "duckdb_version": duckdb.__version__,
            "uv_lock_sha256": uv_lock_sha256,
            "container_base_digest": os.environ.get("CONTAINER_BASE_DIGEST", "local"),
        },
        "geometry": overlap_result,
        "population": population_summary,
        "counts": counts or {},
        "quality_gate": quality_gate or {},
        "prefecture_summary": prefecture_summary or [],
        "license": LICENSE_METADATA,
    }


def _format_scalar(value: Any) -> str:
    """Format scalar values consistently for Markdown reporting."""
    if isinstance(value, float):
        return f"{value:,.4f}".rstrip("0").rstrip(".") if "." in f"{value:.4f}" else str(value)
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


# ---------------------------------------------------------------------------
# accuracy_report.md 用の定数・ヘルパー（_format_scalar の直後に配置）
# 必要な import（Counter / Mapping / Sequence / Path / Any / pa）は exporter.py に既存。
# ---------------------------------------------------------------------------

_PREF_NAMES: dict[str, str] = {
    "01": "北海道",
    "02": "青森県",
    "03": "岩手県",
    "04": "宮城県",
    "05": "秋田県",
    "06": "山形県",
    "07": "福島県",
    "08": "茨城県",
    "09": "栃木県",
    "10": "群馬県",
    "11": "埼玉県",
    "12": "千葉県",
    "13": "東京都",
    "14": "神奈川県",
    "15": "新潟県",
    "16": "富山県",
    "17": "石川県",
    "18": "福井県",
    "19": "山梨県",
    "20": "長野県",
    "21": "岐阜県",
    "22": "静岡県",
    "23": "愛知県",
    "24": "三重県",
    "25": "滋賀県",
    "26": "京都府",
    "27": "大阪府",
    "28": "兵庫県",
    "29": "奈良県",
    "30": "和歌山県",
    "31": "鳥取県",
    "32": "島根県",
    "33": "岡山県",
    "34": "広島県",
    "35": "山口県",
    "36": "徳島県",
    "37": "香川県",
    "38": "愛媛県",
    "39": "高知県",
    "40": "福岡県",
    "41": "佐賀県",
    "42": "長崎県",
    "43": "熊本県",
    "44": "大分県",
    "45": "宮崎県",
    "46": "鹿児島県",
    "47": "沖縄県",
}

# match_tier / match_method / 保留理由トークン → (日本語名, 説明)
_TIER_LABELS: dict[str, tuple[str, str]] = {
    "tier0_override": ("手動ルールで確定", "個別ルール（`config/`）で郵便番号を明示指定"),
    "tier1_exact": ("名称が完全一致", "郵便番号の町域名と国勢調査の小地域名がそのまま一致"),
    "tier2_chome_parent": ("丁目→町名で照合", "「○○1丁目」を丁目指定のない郵便町域「○○」に対応"),
    "tier2_chome_expand": (
        "丁目指定を展開して照合",
        "「○○（1〜3丁目）」のような丁目指定を展開して対応",
    ),
    "tier2_other_chome": (
        "「その他」丁目へ割当",
        "個別指定のない丁目を同じ町名の「（その他）」番号へ対応",
    ),
    "tier2_oaza_parent": ("字→大字名で照合", "小字・字単位の小地域を親の大字名で対応"),
    "tier2_group_prefix_strip": (
        "国勢調査側の冠称を外して照合",
        "小地域名に付く旧町村名などの冠称を外して対応",
    ),
    "tier2_postal_prefix_strip": (
        "郵便側の冠称を外して照合",
        "郵便町域名に付く旧町村名（例: 坂井市「丸岡町山口」）を外して対応",
    ),
    "tier2_relaxed_norm": (
        "表記ゆれを補正して照合",
        "異体字・旧字体・「ヶ/ケ」等の表記ゆれを吸収して対応",
    ),
    "tier2_direction_filter": ("方角表記で照合", "「○○（東）」のような方角付き町域を方角で対応"),
    "tier2_oaza_spatial": (
        "大字内の位置で判定",
        "大字内の位置参照点（国土交通省）から郵便番号を空間判定",
    ),
    "tier2_abr_touri_spatial": (
        "通り名住所を位置で判定",
        "京都市の通り名住所をアドレス・ベース・レジストリ代表点で空間判定",
    ),
    "oaza_spatial_split": ("大字を空間分割", "1つの大字を位置参照点で分割し複数の郵便番号へ割当"),
    "split_oaza_spatial": ("大字を空間分割", "1つの大字を位置参照点で分割し複数の郵便番号へ割当"),
    "split_voronoi": ("番地点でボロノイ分割", "番地レベルの位置参照点からボロノイ図で小地域を分割"),
    "abr_mlit_absorbed_town_voronoi": (
        "統合町名をボロノイ分割",
        "統廃合された町名の範囲を位置参照点でボロノイ分割",
    ),
    "tier3_remainder": (
        "残余番号へ割当",
        "照合できなかった小地域を市区町村の「以下に掲載がない場合」番号へ割当",
    ),
    "banchi_split_deferred": (
        "番地分割待ちで保留",
        "番地ごとに郵便番号が分かれるため、番地分割処理へ回した",
    ),
    "banchi_split_unresolvable": (
        "番地分割できず保留",
        "番地分割を試みたが郵便番号の境界を特定できなかった",
    ),
    "homonym_touri_deferred": (
        "通り名住所で保留",
        "京都市の通り名住所など、同じ町名に複数の番号があり境界を定義できない",
    ),
    "unresolved_remainder": (
        "未照合として隔離",
        "照合できず、残余番号への誤った吸い込みを防ぐため主データから隔離",
    ),
    "excluded_no_name": ("町名なしで対象外", "町丁・字名を持たない小地域（湖沼・無名地など）"),
}

_POSTAL_STATUS_LABELS: dict[str, tuple[str, str]] = {
    "matched": ("対応づけ済み", "ポリゴンを生成できた行"),
    "partial_banchi_split": (
        "一部のみ対応",
        "番地分割で、町域の一部の番地だけポリゴンに対応できた行",
    ),
    "banchi_split_deferred": (
        "番地分割で保留",
        "番地ごとに番号が分かれ、境界を確定できず保留した行",
    ),
    "building_floor_excluded": (
        "ビル階層番号（対象外）",
        "高層ビルの階ごとの番号。敷地はビル本体と同じため独自ポリゴンを作らない",
    ),
    "homonym_touri_deferred": (
        "通り名住所で保留",
        "京都市の通り名住所など、境界を原理的に定義できない行",
    ),
    "unmatched": ("対応先なし", "対応する国勢調査の小地域が見つからなかった行"),
}

# (キー, 表示名, どういうエリアか, 使い方の目安) — cli._derive_confidence_level と対応
_CONFIDENCE_GUIDE: tuple[tuple[str, str, str, str], ...] = (
    (
        "high",
        "高",
        "町域名と小地域名が（表記ゆれ補正を含めて）対応し、国勢調査の小地域境界をそのまま使用",
        "地図表示・市区町村内の集計にそのまま使える",
    ),
    (
        "medium",
        "中",
        "位置参照点からの空間分割（ボロノイ）、町域の一部のみ対応、近隣に保留ポリゴンがある等、推定を含む",
        "境界線は目安。境界付近の個別住所の判定には使わない",
    ),
    (
        "low",
        "低",
        "残余番号への割当、無名地・離島フォールバック、単一の参照点のみで確定し同町名の兄弟番号が未配置など、根拠が弱い",
        "参考程度。利用時は `quality_flags` を併せて確認",
    ),
)

# 手法の大分類。上ほど「推定の度合いが強い」。1エリアに複数手法が混在する場合は先にヒットした分類へ計上。
_MATCH_CATEGORIES: tuple[tuple[str, str, frozenset[str]], ...] = (
    (
        "残余番号への割当",
        "照合できなかった小地域を「以下に掲載がない場合」番号へ割当",
        frozenset({"tier3_remainder"}),
    ),
    (
        "番地・空間分割",
        "位置参照点（番地・大字）を使って小地域を空間的に分割・判定",
        frozenset(
            {
                "split_oaza_spatial",
                "split_voronoi",
                "oaza_spatial_split",
                "tier2_oaza_spatial",
                "tier2_abr_touri_spatial",
                "abr_mlit_absorbed_town_voronoi",
            }
        ),
    ),
    (
        "特別ルール（手動指定）",
        "データ上の例外を個別ルールで確定（`docs/special-rules-catalog.md` に記録）",
        frozenset({"tier0_override"}),
    ),
    (
        "丁目・大字フォールバック",
        "丁目や字を親の町名・大字名にまとめて照合",
        frozenset(
            {
                "tier2_chome_parent",
                "tier2_chome_expand",
                "tier2_other_chome",
                "tier2_oaza_parent",
                "tier2_direction_filter",
            }
        ),
    ),
    (
        "表記ゆれ・冠称の補正",
        "異体字・旧町村名の冠称などの差を吸収して照合",
        frozenset({"tier2_relaxed_norm", "tier2_group_prefix_strip", "tier2_postal_prefix_strip"}),
    ),
    ("完全一致", "郵便町域名と小地域名がそのまま一致", frozenset({"tier1_exact"})),
)

_GEOMETRY_CATEGORIES: tuple[tuple[str, str, frozenset[str]], ...] = (
    (
        "無名地・離島フォールバック",
        "参照点のない離島等を自治体の単一番号へ割当",
        frozenset({"unnamed_land_remainder_fallback"}),
    ),
    (
        "単一参照点で確定",
        "小地域内の参照点が1つの郵便番号のみを示すため、その番号で確定",
        frozenset({"mlit_single_postcode", "single_conflict_postcode"}),
    ),
    (
        "ボロノイ分割",
        "位置参照点からボロノイ図で小地域を分割",
        frozenset(
            {
                "voronoi",
                "mlit_oaza_voronoi",
                "mlit_oaza_spatial_voronoi",
                "abr_mlit_absorbed_town_voronoi",
            }
        ),
    ),
    (
        "小地域境界をそのまま使用",
        "国勢調査の小地域ポリゴンをそのまま（または結合して）使用",
        frozenset({"direct", "override_direct", "remainder_direct", "abr_touri_direct"}),
    ),
)

_ALLOCATION_LABELS: dict[str, tuple[str, str]] = {
    "direct": ("そのまま計上", "小地域の人口・世帯数を按分せずそのまま計上"),
    "area_weighted": ("面積按分", "小地域を分割した面積の比率で人口・世帯数を按分"),
    "area_weighted;direct": ("混在", "そのまま計上と面積按分の両方を含む"),
}

_POPULATION_METRIC_LABELS: dict[str, str] = {
    "conservation_checked_units": "保存則を検査した小地域数",
    "conservation_violations": "保存則違反の件数",
    "crosswalk_row_count": "小地域×郵便番号の対応行数",
    "kigo_e_anomalies": "飛び地データ（KIGO_E）異常の件数",
    "multi_part_kigo_e_units": "飛び地で複数ポリゴンに分かれた小地域数",
    "postal_area_count": "郵便番号エリア数",
    "quarantined_remainder_features": "隔離した未照合小地域数",
    "quarantined_remainder_municipalities": "未照合小地域がある市区町村数",
    "quarantined_remainder_population": "隔離した未照合小地域の人口",
    "remainder_leaked_features": "残余番号へ誤流入した小地域数",
    "remainder_leaked_population": "残余番号へ誤流入した人口",
    "total_allocated_households": "郵便番号エリアへ配分した世帯数",
    "total_allocated_population": "郵便番号エリアへ配分した人口",
    "total_census_units": "国勢調査小地域の総数",
    "total_source_households": "国勢調査の総世帯数（入力）",
    "total_source_population": "国勢調査の総人口（入力）",
    "total_unallocated_households": "未配分の世帯数",
    "total_unallocated_population": "未配分の人口",
}

_OVERLAP_METRIC_LABELS: dict[str, str] = {
    "checked_count": "検査したポリゴン数",
    "overlap_pair_count": "重なりのあるペア数（合計）",
    "total_overlap_area_m2": "重なり面積の合計 (m²)",
    "max_overlap_area_m2": "最大の重なり面積 (m²)",
    "same_municipality_overlap_pair_count": "同一市区町村内の重なりペア数",
    "same_municipality_overlap_area_m2": "同一市区町村内の重なり面積 (m²)",
    "cross_municipality_overlap_pair_count": "市区町村をまたぐ重なりペア数",
    "cross_municipality_overlap_area_m2": "市区町村をまたぐ重なり面積 (m²)",
    "examples": "重なりの大きい例",
}

_QUALITY_CHECK_LABELS: dict[str, tuple[str, str]] = {
    "missing_municipalities_zero": (
        "欠落市区町村ゼロ",
        "対象のすべての市区町村が出力に含まれている",
    ),
    "invalid_features_zero": ("不正な形状ゼロ", "自己交差など GIS で扱えない不正ポリゴンがない"),
    "same_muni_overlap_zero": (
        "同一市区町村内の重なりゼロ",
        "同じ市区町村の郵便番号エリア同士が重なっていない",
    ),
    "conservation_violations_zero": (
        "人口保存則の違反ゼロ",
        "各小地域で、配分した人口の合計が元の人口と一致する",
    ),
    "kigo_e_anomalies_zero": (
        "飛び地データ異常ゼロ",
        "飛び地を持つ小地域で人口の二重計上・欠落がない",
    ),
    "remainder_leaked_zero": (
        "残余番号への誤流入ゼロ",
        "照合できなかった人口が「その他」番号へ誤って流れていない",
    ),
    "all_japan_resolvable_coverage": (
        "全国カバー率が基準以上",
        "境界を定義可能な郵便番号のうちポリゴン化できた割合",
    ),
}

# NOTE: scripts/package_release.py::_extract_metrics_summary() が
#       r"`{key}`:\s*\*\*([0-9.]+)\*\*" で抽出するため、出力書式を変えないこと。
_MACHINE_READABLE_KEYS: tuple[tuple[str, str], ...] = (
    ("postal_unique_postcodes", "郵便番号の総数（重複除く）"),
    ("postal_polygons_generated", "ポリゴンを生成した郵便番号数"),
    ("postal_coverage_pct", "カバー率・全体（%）"),
    ("postal_non_building_coverage_pct", "カバー率・ビル階層番号を除く（%）"),
    ("postal_resolvable_coverage_pct", "カバー率・境界を定義可能な番号のみ（%）"),
)

_EMPTY_PREF_STATS: dict[str, Any] = {
    "munis": frozenset(),
    "polygons": 0,
    "area_m2": 0.0,
    "pop": 0.0,
    "hh": 0.0,
}


def _as_float(value: Any) -> float:
    """Coerce a metric value to float (non-numeric values become 0.0)."""
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value))
    except ValueError:
        return 0.0


def _pct_text(part: float, whole: float) -> str:
    """Format part/whole as a percentage string with one decimal place."""
    return f"{part / whole * 100:.1f}%" if whole else "-"


def _approx_jp(value: float, unit: str = "") -> str:
    """Format large numbers with Japanese 万/億 units for at-a-glance reading."""
    if abs(value) >= 100_000_000:
        return f"約{value / 100_000_000:,.2f}億{unit}"
    if abs(value) >= 10_000:
        return f"約{value / 10_000:,.1f}万{unit}"
    return f"{value:,.0f}{unit}"


def _labeled(key: str, labels: Mapping[str, tuple[str, str]]) -> tuple[str, str]:
    """Return ("日本語名（`key`）", 説明) for a raw category key."""
    if not key:
        return "（未設定）", "-"
    name, desc = labels.get(key, ("", "説明未登録"))
    return (f"{name}（`{key}`）" if name else f"`{key}`"), desc


def _split_tokens(value: Any) -> frozenset[str]:
    """Split a semicolon-joined method string into a token set."""
    return frozenset(t.strip() for t in str(value or "").split(";") if t.strip())


def _classify_method(value: Any, categories: Sequence[tuple[str, str, frozenset[str]]]) -> str:
    """Return the first (= most estimation-heavy) category whose tokens intersect *value*."""
    tokens = _split_tokens(value)
    for label, _desc, keys in categories:
        if tokens & keys:
            return label
    return "その他・未分類"


def _pref_label(pref: str) -> str:
    """Return e.g. '01 北海道'."""
    name = _PREF_NAMES.get(pref, "")
    return f"{pref} {name}" if name else pref


def _area_label(label: Any) -> str:
    """Format an overlap label 'MMMMM:PPPPPPP' as '宮崎県 45209 / 〒889-4162'."""
    muni, _, postcode = str(label).partition(":")
    pc = f"〒{postcode[:3]}-{postcode[3:]}" if len(postcode) == 7 else postcode
    pref = _PREF_NAMES.get(muni[:2], muni[:2])
    return f"{pref} {muni} / {pc}"


def _pass_mark(passed: bool) -> str:
    """Return a human-readable pass/fail mark."""
    return "✅ 合格" if passed else "❌ 不合格"


def _format_gate_value(value: Any) -> str:
    """Format a quality-gate actual value (dicts become 'k=v, k=v')."""
    if isinstance(value, Mapping):
        return ", ".join(f"{k}={_format_scalar(v)}" for k, v in value.items())
    return _format_scalar(value)


def _quality_check_label(name: str) -> tuple[str, str]:
    """Japanese label/description for a quality-gate check (region-specific checks included)."""
    if name in _QUALITY_CHECK_LABELS:
        return _QUALITY_CHECK_LABELS[name]
    if name.endswith("_areas_min"):
        return (
            "地域サンプルのエリア数が基準以上",
            "検証用地域の郵便番号エリア数が下限を下回っていない",
        )
    return (name, "説明未登録")


def _category_table(
    values: Sequence[Any],
    categories: Sequence[tuple[str, str, frozenset[str]]],
    total: int,
) -> list[str]:
    """Render an aggregated category table (strong-evidence first) for a method column."""
    counts: Counter[str] = Counter(_classify_method(v, categories) for v in values)
    rows = ["| 分類 | 内容 | 件数 | 割合 |", "|---|---|---:|---:|"]
    for label, desc, _keys in reversed(categories):
        if counts.get(label):
            rows.append(
                f"| {label} | {desc} | {counts[label]:,} | {_pct_text(counts[label], total)} |"
            )
    other = counts.get("その他・未分類", 0)
    if other:
        rows.append(
            f"| その他・未分類 | 上記に該当しない手法 | {other:,} | {_pct_text(other, total)} |"
        )
    return rows


def _raw_combo_details(summary: str, column: str, counter: Counter[str]) -> list[str]:
    """Render a collapsible table listing every raw method combination."""
    rows = [
        "<details>",
        f"<summary>{summary}</summary>",
        "",
        f"| 組み合わせ（`{column}`） | 件数 |",
        "|---|---:|",
    ]
    rows.extend(f"| `{key or '-'}` | {counter[key]:,} |" for key in sorted(counter))
    rows.extend(["", "</details>"])
    return rows


def _count_table(
    header: str,
    counter: Counter[str],
    labels: Mapping[str, tuple[str, str]],
) -> list[str]:
    """Render '| 区分 | 説明 | 件数 | 割合 |' rows sorted by count desc, then key."""
    total = sum(counter.values())
    rows = [header, "|---|---|---:|---:|"]
    for key in sorted(counter, key=lambda k: (-counter[k], k)):
        label, desc = _labeled(key, labels)
        rows.append(f"| {label} | {desc} | {counter[key]:,} | {_pct_text(counter[key], total)} |")
    return rows


def _write_accuracy_report(
    out_path: Path,
    dataset_version: str,
    postal_version: str,
    sources_config: Any,
    areas_table: pa.Table,
    crosswalk: list[CrosswalkRecord],
    postal_status: list[PostalStatusRecord],
    deferred_table: pa.Table,
    population_summary: dict[str, Any],
    overlap_result: dict[str, Any],
    overall_metrics: dict[str, Any] | None,
    benchmark_results: list[dict[str, Any]] | None,
    quality_gate: dict[str, Any] | None = None,
    candidates_count: int = 0,
) -> None:
    """Write Japanese summary accuracy report (accuracy_report.md)."""
    census_year = int(_get_config_value(sources_config, "estat_year", 2020))

    pref_codes = areas_table["pref_code"].to_pylist()
    muni_codes = areas_table["municipality_code"].to_pylist()
    areas_m2 = areas_table["area_m2"].to_pylist()
    pops = areas_table["population_est"].to_pylist()
    hhs = areas_table["households_est"].to_pylist()
    match_methods = areas_table["match_method"].to_pylist()
    geom_methods = areas_table["geometry_method"].to_pylist()
    alloc_methods = areas_table["allocation_method"].to_pylist()
    conf_levels = areas_table["confidence_level"].to_pylist()

    pref_stats: dict[str, dict[str, Any]] = {}
    for pref, muni, area, pop, hh in zip(pref_codes, muni_codes, areas_m2, pops, hhs, strict=False):
        entry = pref_stats.setdefault(
            pref,
            {"munis": set(), "polygons": 0, "area_m2": 0.0, "pop": 0.0, "hh": 0.0},
        )
        entry["munis"].add(muni)
        entry["polygons"] += 1
        entry["area_m2"] += float(area or 0.0)
        if pop is not None:
            entry["pop"] += float(pop)
        if hh is not None:
            entry["hh"] += float(hh)

    deferred_by_pref: Counter[str] = Counter(deferred_table["pref_code"].to_pylist())
    deferred_by_tier: Counter[str] = Counter(deferred_table["match_tier"].to_pylist())
    cw_tier_counts: Counter[str] = Counter(rec.match_tier for rec in crosswalk)
    ps_status_counts: Counter[str] = Counter(rec.status for rec in postal_status)
    conf_counts: Counter[str] = Counter(str(c or "") for c in conf_levels)
    alloc_counts: Counter[str] = Counter(str(a or "") for a in alloc_methods)

    total_polygons = areas_table.num_rows
    total_munis = len(set(muni_codes))
    total_prefs = len(pref_stats)
    total_area_km2 = sum(float(a or 0.0) for a in areas_m2) / 1_000_000.0
    total_pop_est = sum(float(p) for p in pops if p is not None)
    total_hh_est = sum(float(h) for h in hhs if h is not None)
    total_deferred = deferred_table.num_rows

    overall: Mapping[str, Any] = {}
    if overall_metrics:
        section = overall_metrics.get("overall", overall_metrics)
        if isinstance(section, Mapping):
            overall = section

    ps = population_summary
    src_pop = _as_float(ps.get("total_source_population", 0))
    src_hh = _as_float(ps.get("total_source_households", 0))
    alloc_pop = _as_float(ps.get("total_allocated_population", total_pop_est))
    alloc_hh = _as_float(ps.get("total_allocated_households", total_hh_est))
    unalloc_pop = _as_float(ps.get("total_unallocated_population", 0))
    unalloc_hh = _as_float(ps.get("total_unallocated_households", 0))
    quarantined_pop = _as_float(ps.get("quarantined_remainder_population", 0))
    violations = int(_as_float(ps.get("conservation_violations", 0)))

    same_pairs = int(_as_float(overlap_result.get("same_municipality_overlap_pair_count", 0)))
    same_km2 = _as_float(overlap_result.get("same_municipality_overlap_area_m2", 0)) / 1e6
    cross_pairs = int(_as_float(overlap_result.get("cross_municipality_overlap_pair_count", 0)))
    cross_km2 = _as_float(overlap_result.get("cross_municipality_overlap_area_m2", 0)) / 1e6
    max_km2 = _as_float(overlap_result.get("max_overlap_area_m2", 0)) / 1e6
    checked = int(_as_float(overlap_result.get("checked_count", 0)))
    raw_examples = overlap_result.get("examples")
    examples: list[Mapping[str, Any]] = (
        [e for e in raw_examples if isinstance(e, Mapping)]
        if isinstance(raw_examples, list)
        else []
    )
    cross_pref_examples = sum(
        1 for e in examples if str(e.get("left", ""))[:2] != str(e.get("right", ""))[:2]
    )

    gate = quality_gate or {}
    gate_checks: Mapping[str, Any] = gate.get("checks") or {}
    gate_passed = bool(gate.get("passed"))

    # ---- 冒頭: 30秒で分かる要点 -------------------------------------------------
    lines: list[str] = [
        "# 日本全国 7桁郵便番号ポリゴン 精度・配布レポート",
        "",
        f"> データセット `{dataset_version}`（日本郵便 `{postal_version}` / 国勢調査 "
        f"`{census_year}` 年）の作成結果と品質検査の記録です。"
        "本データは公的データから独自に推計した**非公式の推定境界**です。",
        "",
        "## このレポートの要点（30秒で分かるポイント）",
        "",
    ]
    if "postal_coverage_pct" in overall:
        lines.append(
            f"- **カバー率**: 全国の郵便番号 "
            f"{_as_float(overall.get('postal_unique_postcodes')):,.0f} 件のうち "
            f"{_as_float(overall.get('postal_polygons_generated')):,.0f} 件"
            f"（**{_as_float(overall['postal_coverage_pct']):.2f}%**）に推定ポリゴンを作成しました。"
            "ビルの階ごとの番号を除くと "
            f"{_as_float(overall.get('postal_non_building_coverage_pct')):.2f}%、"
            "京都市の通り名住所など境界を原理的に引けない番号も除くと "
            f"**{_as_float(overall.get('postal_resolvable_coverage_pct')):.2f}%** です。"
        )
    else:
        lines.append(
            f"- **作成数**: {total_prefs} 都道府県・{total_munis:,} 市区町村で "
            f"{total_polygons:,} 件の郵便番号エリアを作成しました。"
        )
    if total_polygons:
        conf_parts = "、".join(
            f"{name}（`{key}`）{conf_counts.get(key, 0):,} 件"
            f"（{_pct_text(conf_counts.get(key, 0), total_polygons)}）"
            for key, name, _meaning, _usage in _CONFIDENCE_GUIDE
        )
        lines.append(f"- **信頼度**: {conf_parts}。意味は「2. 作成方法の内訳」を参照。")
    if src_pop:
        lines.append(
            f"- **人口**: 国勢調査の総人口 {_approx_jp(src_pop, '人')} のうち "
            f"{_approx_jp(alloc_pop, '人')}（{_pct_text(alloc_pop, src_pop)}）を"
            f"郵便番号エリアに配分しました。残り {_approx_jp(unalloc_pop, '人')} は"
            "郵便番号を特定できない地域のため「未配分」として別管理しています"
            "（地図上の空白＝人口ゼロではありません）。"
        )
    if gate_checks:
        n_ok = sum(1 for c in gate_checks.values() if c.get("passed"))
        lines.append(
            f"- **品質検査**: 品質ゲート {n_ok}/{len(gate_checks)} 項目合格"
            f"（総合判定 {_pass_mark(gate_passed)}）。"
            f"同一市区町村内の重なり {same_pairs:,} 組、人口保存則の違反 {violations:,} 件。"
        )
    if cross_pairs:
        lines.append(
            f"- **既知の注意点**: 市区町村の境目で {cross_pairs:,} 組"
            f"（計 {cross_km2:,.2f} km²）の重なりがあります。"
            "主に元データ（国勢調査の境界）の不一致によるもので、詳細は「4.」を参照。"
        )
    lines.extend(
        [
            "- **用途の注意**: 統計・可視化・エリア分析向けの推定データです。"
            "測量・登記・ナビゲーション等、正確な境界が必要な用途には使えません。",
            "",
            "<details>",
            "<summary>用語の説明</summary>",
            "",
            "- **郵便番号エリア**: 本データが作成した、1つの7桁郵便番号に対応する推定ポリゴン。",
            "- **小地域**: 国勢調査の集計単位（町丁・字）。人口・世帯数はこの単位で公表されています。",
            "- **町域**: 日本郵便の郵便番号データ上の地名の単位（例: 「○○町（その他）」）。",
            "- **保留（deferred）**: 郵便番号を1つに決められず、主データから外して"
            " `deferred_areas.parquet` に収録した小地域。",
            "- **位置参照点**: 国土交通省の位置参照情報（街区・大字）やデジタル庁"
            "アドレス・ベース・レジストリの代表点。",
            "",
            "</details>",
        ]
    )

    # ---- 1. 全体サマリー ---------------------------------------------------------
    lines.extend(
        [
            "",
            "## 1. ビルド・全体サマリー",
            "",
            "| 項目 | 値 |",
            "|---|---:|",
            f"| データセットバージョン | `{dataset_version}` |",
            f"| 日本郵便データバージョン | `{postal_version}` |",
            f"| 国勢調査・境界の年次 | `{census_year}` |",
            f"| 都道府県数 / 市区町村数 | {total_prefs} / {total_munis:,} |",
            f"| 郵便番号エリア数 | {total_polygons:,} |",
            f"| 総面積 | {total_area_km2:,.2f} km² |",
            f"| 推計人口（エリア合計） | {total_pop_est:,.1f} 人（{_approx_jp(total_pop_est, '人')}） |",
            f"| 推計世帯数（エリア合計） | {total_hh_est:,.1f} 世帯"
            f"（{_approx_jp(total_hh_est, '世帯')}） |",
            f"| 保留・未解決ポリゴン数（`deferred_areas`） | {total_deferred:,} |",
            f"| 保留ポリゴンの郵便番号候補リンク数（`postcode_candidates`） | {candidates_count:,} |",
            "",
            "推計人口・世帯数は面積按分を含むため小数になります。",
        ]
    )
    present_keys = [(k, label) for k, label in _MACHINE_READABLE_KEYS if k in overall]
    if present_keys:
        lines.extend(
            [
                "",
                "### 主要指標（リリース自動処理が参照するキー）",
                "",
                "カバー率 ＝ ポリゴンを生成した郵便番号数 ÷ 対象郵便番号数。分母からビル階層番号"
                "（`building_floor_excluded`）や通り名保留（`homonym_touri_deferred`）を除いた値も併記します。",
                "",
            ]
        )
        # `key`: **value** 形式は scripts/package_release.py が正規表現で抽出するため変更禁止。
        for key, label in present_keys:
            lines.append(f"- {label} — `{key}`: **{_format_scalar(overall[key])}**")

    # ---- 2. 作成方法の内訳 -------------------------------------------------------
    lines.extend(
        [
            "",
            "## 2. 作成方法の内訳（マッチング・形状・人口按分）",
            "",
            "### 信頼度（`confidence_level`）",
            "",
            "各郵便番号エリアには、根拠の強さに応じて3段階の信頼度が付いています。",
            "",
            "| 信頼度 | 件数 | 割合 | どういうエリアか | 使い方の目安 |",
            "|---|---:|---:|---|---|",
        ]
    )
    for key, name, meaning, usage in _CONFIDENCE_GUIDE:
        cnt = conf_counts.get(key, 0)
        lines.append(
            f"| **{name}**（`{key}`） | {cnt:,} | {_pct_text(cnt, total_polygons)} | "
            f"{meaning} | {usage} |"
        )
    known_conf = {k for k, _n, _m, _u in _CONFIDENCE_GUIDE}
    for key in sorted(k for k in conf_counts if k not in known_conf):
        cnt = conf_counts[key]
        lines.append(
            f"| `{key or '-'}` | {cnt:,} | {_pct_text(cnt, total_polygons)} | 未定義の値 | - |"
        )

    lines.extend(
        [
            "",
            "### 郵便番号と小地域の対応づけ方法（`match_method`）",
            "",
            "1つのエリアに複数の手法が混在する場合は、**最も推定の度合いが強い手法**の分類に"
            "数えています（表は根拠の強い順）。",
            "",
            *_category_table(match_methods, _MATCH_CATEGORIES, total_polygons),
            "",
            *_raw_combo_details(
                "手法の組み合わせ別の全件数（開発者向け）", "match_method", Counter(match_methods)
            ),
            "",
            "### ポリゴン形状の作り方（`geometry_method`）",
            "",
            *_category_table(geom_methods, _GEOMETRY_CATEGORIES, total_polygons),
            "",
            *_raw_combo_details(
                "形状手法の組み合わせ別の全件数（開発者向け）",
                "geometry_method",
                Counter(geom_methods),
            ),
            "",
            "### 人口・世帯数の配分方法（`allocation_method`）",
            "",
            *_count_table("| 方法 | 内容 | 件数 | 割合 |", alloc_counts, _ALLOCATION_LABELS),
            "",
            "### 2.1 国勢調査の小地域ごとの対応づけ結果（e-Stat 小地域クロスウォーク）",
            "",
            "国勢調査の小地域1つ1つに、どの方法で郵便番号を割り当てたか"
            "（または割り当てられなかったか）の内訳です。",
            "",
            *_count_table("| 区分 | 説明 | 小地域数 | 割合 |", cw_tier_counts, _TIER_LABELS),
        ]
    )

    if deferred_by_tier:
        lines.extend(
            [
                "",
                "### 2.2 保留・未解決ポリゴンの理由",
                "",
                "郵便番号を1つに決められなかったため主データから外し、`deferred_areas.parquet` に"
                "収録した小地域です。候補の郵便番号は `postcode_candidates.parquet` で確認できます。",
                "",
                *_count_table(
                    "| 理由 | 説明 | ポリゴン数 | 割合 |", deferred_by_tier, _TIER_LABELS
                ),
            ]
        )

    if ps_status_counts:
        lines.extend(
            [
                "",
                "### 2.3 日本郵便データ（`utf_ken_all`）の各行の処理結果",
                "",
                *_count_table(
                    "| ステータス | 説明 | 行数 | 割合 |", ps_status_counts, _POSTAL_STATUS_LABELS
                ),
            ]
        )

    # ---- 3. 人口・世帯数の配分と保存則 ------------------------------------------
    lines.extend(["", "## 3. 人口・世帯数の配分と保存則チェック", ""])
    if src_pop:
        other_unalloc = max(unalloc_pop - quarantined_pop, 0.0)
        q_munis = int(_as_float(ps.get("quarantined_remainder_municipalities", 0)))
        q_feats = int(_as_float(ps.get("quarantined_remainder_features", 0)))
        lines.extend(
            [
                "国勢調査の小地域ごとの人口・世帯数を、対応する郵便番号エリアへ配分"
                "（必要に応じて面積按分）しています。",
                "",
                "| 区分 | 人口 | 世帯数 | 人口の割合 |",
                "|---|---:|---:|---:|",
                f"| 国勢調査の総数（入力） | {src_pop:,.0f} | {src_hh:,.0f} | 100.0% |",
                f"| 郵便番号エリアへ配分 | {alloc_pop:,.1f} | {alloc_hh:,.1f} | "
                f"{_pct_text(alloc_pop, src_pop)} |",
                f"| 未配分（郵便番号を特定できない地域） | {unalloc_pop:,.1f} | {unalloc_hh:,.1f} | "
                f"{_pct_text(unalloc_pop, src_pop)} |",
                f"| └ うち 未照合として隔離（`unresolved_remainder`） | {quarantined_pop:,.1f} | - | "
                f"{_pct_text(quarantined_pop, src_pop)} |",
                f"| └ うち その他（番地分割・通り名の保留など） | {other_unalloc:,.1f} | - | "
                f"{_pct_text(other_unalloc, src_pop)} |",
                "",
                f"**なぜ未配分人口（{_approx_jp(unalloc_pop, '人')}）があるのか**",
                "",
                "- 名称で照合できなかった小地域を「以下に掲載がない場合」番号へ吸い込ませると、"
                "その番号の人口が過大になります。これを防ぐため、照合できなかった小地域は"
                f" `unresolved_remainder` として隔離しています（{q_munis:,} 市区町村・{q_feats:,} 小地域）。",
                "- 番地ごとに郵便番号が分かれ境界を特定できない地域（`banchi_split_unresolvable`）や、"
                "京都市の通り名住所（`homonym_touri_deferred`）も、誤った配分を避けるため未配分にしています。",
                "- 未配分の人口は `postal_census_crosswalk.parquet` の `postal_code IS NULL` 行として"
                "保持しています。市区町村の総人口と比べるときは、この行も合算してください。",
            ]
        )

    check_rows: list[tuple[str, str, str, str]] = [
        (
            "conservation_violations",
            "人口保存則",
            "各小地域で「配分した人口の合計 ＝ 元の人口」が成り立つか"
            f"（{int(_as_float(ps.get('conservation_checked_units', 0))):,} 小地域を検査）",
            "配分漏れ・二重計上",
        ),
        (
            "kigo_e_anomalies",
            "飛び地データの整合",
            "飛び地で複数ポリゴンに分かれた小地域"
            f"（{int(_as_float(ps.get('multi_part_kigo_e_units', 0))):,} 件）で、"
            "人口を持つ代表部分が欠落・重複していないか",
            "飛び地での人口の欠落・二重計上",
        ),
        (
            "remainder_leaked_population",
            "残余番号への誤流入",
            "同じ市区町村に未照合の通常番号が残っているのに、人口が「その他」番号へ流れていないか",
            "特定の番号の人口の過大計上",
        ),
    ]
    present_checks = [row for row in check_rows if row[0] in ps]
    if present_checks:
        lines.extend(
            [
                "",
                "**保存則チェック（いずれも 0 なら合格）**",
                "",
                "| 検査 | 何を確かめているか | 防いでいる問題 | 結果 | 判定 |",
                "|---|---|---|---:|---|",
            ]
        )
        for key, name, what, risk in present_checks:
            lines.append(
                f"| {name}（`{key}`） | {what} | {risk} | {_format_scalar(ps[key])} | "
                f"{_pass_mark(_as_float(ps[key]) == 0)} |"
            )

    scalar_pop = [
        (k, v) for k, v in sorted(ps.items()) if isinstance(v, (int, float, str, bool)) or v is None
    ]
    if scalar_pop:
        lines.extend(
            [
                "",
                "<details>",
                "<summary>人口サマリーの全指標（開発者向け）</summary>",
                "",
                "| 指標 | キー | 値 |",
                "|---|---|---:|",
                *(
                    f"| {_POPULATION_METRIC_LABELS.get(k, '-')} | `{k}` | {_format_scalar(v)} |"
                    for k, v in scalar_pop
                ),
                "",
                "</details>",
            ]
        )
    elif not src_pop:
        lines.append("- 人口保存則サマリー: 集計項目なし")

    # ---- 4. 重なり検査 -----------------------------------------------------------
    cross_verdict = "既知（下記参照）" if cross_pairs else _pass_mark(True)
    lines.extend(
        [
            "",
            "## 4. ポリゴンの重なり検査（空間トポロジ検査）",
            "",
            f"{checked:,} 件のポリゴンすべてについて、他の郵便番号エリアと重なっていないかを"
            "空間インデックス（`STRtree`）で総当たり検査しています（1 m² 以下の微小な重なりは誤差として除外）。",
            "",
            "| 検査 | 何を確かめているか | 結果 | 判定 |",
            "|---|---|---:|---|",
            "| 同一市区町村内の重なり | 同じ市区町村の中で郵便番号エリア同士が重なっていないか"
            f"（品質ゲート対象） | {same_pairs:,} 組 / {same_km2:,.2f} km² | "
            f"{_pass_mark(same_pairs == 0)} |",
            "| 市区町村をまたぐ重なり | 隣り合う市区町村のエリア同士の重なり | "
            f"{cross_pairs:,} 組 / {cross_km2:,.2f} km²（最大 {max_km2:,.2f} km²） | "
            f"{cross_verdict} |",
        ]
    )
    if cross_pairs:
        example_note = (
            f"重なりの大きい上位 {len(examples)} 例のうち {cross_pref_examples} 例は都道府県境です。"
            if examples
            else ""
        )
        lines.extend(
            [
                "",
                f"**なぜ市区町村をまたぐ重なり（{cross_pairs:,} 組）があるのか**",
                "",
                "- 郵便番号エリアは国勢調査の小地域境界を元に市区町村ごとに作成しています。"
                "元データの境界線が隣り合う市区町村間で完全には一致しない箇所"
                "（山間部の境界や境界未定地など）があり、主にそこが重なりとして検出されます。"
                f"{example_note}",
                "- 同一市区町村内の重なりは品質ゲートで 0 件を保証しているため、市区町村単位の集計には"
                "影響しません。複数の市区町村をまたいで面積を合計する場合は、この重なり分を考慮してください。",
            ]
        )
    lines.extend(
        [
            "",
            "<details>",
            "<summary>重なり検査の全指標と上位の例（開発者向け）</summary>",
            "",
            "| 指標 | キー | 値 |",
            "|---|---|---:|",
        ]
    )
    for key in sorted(overlap_result):
        val = overlap_result[key]
        shown = f"{len(val)} 件" if isinstance(val, (list, dict)) else _format_scalar(val)
        lines.append(f"| {_OVERLAP_METRIC_LABELS.get(key, '-')} | `{key}` | {shown} |")
    if examples:
        lines.extend(["", "| 順位 | エリアA | エリアB | 重なり面積 (m²) |", "|---:|---|---|---:|"])
        for rank, ex in enumerate(examples[:10], start=1):
            lines.append(
                f"| {rank} | {_area_label(ex.get('left'))} | {_area_label(ex.get('right'))} | "
                f"{_format_scalar(ex.get('overlap_area_m2'))} |"
            )
    lines.extend(["", "</details>"])

    # ---- 5. 都道府県別 -----------------------------------------------------------
    lines.extend(
        [
            "",
            "## 5. 都道府県別サマリー",
            "",
            "| 都道府県 | 市区町村数 | エリア数 | 面積 (km²) | 推計人口 | 推計世帯数 | 保留ポリゴン数 |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for pref in sorted(set(pref_stats) | set(deferred_by_pref)):
        st = pref_stats.get(pref, _EMPTY_PREF_STATS)
        lines.append(
            f"| {_pref_label(pref)} | {len(st['munis']):,} | {st['polygons']:,} | "
            f"{st['area_m2'] / 1_000_000.0:,.2f} | {st['pop']:,.1f} | {st['hh']:,.1f} | "
            f"{deferred_by_pref.get(pref, 0):,} |"
        )
    lines.append(
        f"| **全国合計** | **{total_munis:,}** | **{total_polygons:,}** | "
        f"**{total_area_km2:,.2f}** | **{total_pop_est:,.1f}** | **{total_hh_est:,.1f}** | "
        f"**{total_deferred:,}** |"
    )

    # ---- 6. ベンチマーク（任意） -------------------------------------------------
    if benchmark_results:
        lines.extend(
            [
                "",
                "## 6. Row Group ベンチマーク結果（開発者向け）",
                "",
                "| Row Group サイズ | Row Group 数 | ファイルサイズ (bytes) | 書き込み (秒) | "
                "全件読み込み (秒) | BBox 絞り込み (秒) | 絞り込み件数 |",
                "|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for row in benchmark_results:
            lines.append(
                f"| {row['row_group_size']:,} | {row['num_row_groups']:,} | "
                f"{row['file_size_bytes']:,} | {row['write_seconds']:.4f} | "
                f"{row['full_read_seconds']:.4f} | {row['bbox_filter_seconds']:.4f} | "
                f"{row['bbox_filtered_rows']:,} |"
            )

    # ---- 7. 品質ゲート -----------------------------------------------------------
    lines.extend(["", "## 7. 品質ゲート判定結果", ""])
    if gate_checks:
        lines.extend(
            [
                f"- 総合判定: **{'PASS' if gate_passed else 'FAIL'}**（{_pass_mark(gate_passed)}）"
                f"（`region_id={gate.get('region_id', '-')}`）",
                "- 品質ゲート強制モードでは、1 項目でも不合格ならビルドは失敗として扱われます。",
                "",
                "| 検査項目 | 何を確かめているか | 判定 | 実測値 | 基準 |",
                "|---|---|---|---:|---:|",
            ]
        )
        for chk_name, chk_info in gate_checks.items():
            label, desc = _quality_check_label(str(chk_name))
            lines.append(
                f"| {label}（`{chk_name}`） | {desc} | {_pass_mark(bool(chk_info.get('passed')))} | "
                f"{_format_gate_value(chk_info.get('actual'))} | `{chk_info.get('threshold', '-')}` |"
            )
    else:
        lines.append("- 品質ゲート: 未実行")

    # ---- 8. 出典・ライセンス -----------------------------------------------------
    lines.extend(
        [
            "",
            "## 8. 出典・ライセンス・免責事項",
            "",
            f"- ライセンス: **CC BY 4.0**（作成者: **{LICENSE_METADATA['author']}**）",
            "- 出典: 日本郵便株式会社（郵便番号データ）、総務省統計局 e-Stat（国勢調査小地域境界・統計データ）、国土交通省（街区レベル位置参照情報 20.0a・大字・町丁目レベル位置参照情報 19.0b）、デジタル庁（アドレス・ベース・レジストリ）を加工して作成。",
            f"- 免責事項: {LICENSE_METADATA['disclaimer']}",
            "",
        ]
    )

    out_path.write_text("\n".join(lines), encoding="utf-8")


def _write_checksums(out_dir: Path) -> Path:
    """Write sha256sum-compatible checksums.sha256 for all files under out_dir."""
    checksum_path = out_dir / "checksums.sha256"
    targets = sorted(
        (p for p in out_dir.rglob("*") if p.is_file() and p.resolve() != checksum_path.resolve()),
        key=lambda p: p.relative_to(out_dir).as_posix(),
    )
    lines = [f"{_sha256_file(path)}  {path.relative_to(out_dir).as_posix()}" for path in targets]
    content = "\n".join(lines) + ("\n" if lines else "")
    checksum_path.write_text(content, encoding="utf-8")
    return checksum_path


def benchmark_row_groups(
    areas_table: pa.Table,
    work_dir: Path,
    sizes: tuple[int, ...] = (2048, 8192, 32768),
) -> list[dict[str, Any]]:
    """Benchmark ZSTD Parquet write, full scan, and bbox filter performance across row group sizes."""
    work_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []

    has_bbox = "bbox" in areas_table.column_names and areas_table.num_rows > 0
    if has_bbox:
        mid_idx = areas_table.num_rows // 2
        sample_bbox = areas_table["bbox"][mid_idx].as_py()
        cx = (float(sample_bbox["xmin"]) + float(sample_bbox["xmax"])) * 0.5
        cy = (float(sample_bbox["ymin"]) + float(sample_bbox["ymax"])) * 0.5
        q_xmin, q_xmax = cx - 0.05, cx + 0.05
        q_ymin, q_ymax = cy - 0.05, cy + 0.05
    else:
        q_xmin = q_xmax = q_ymin = q_ymax = 0.0

    for rg_size in sizes:
        tmp_path = work_dir / f"_benchmark_rg_{rg_size}.parquet"
        try:
            t0 = time.perf_counter()
            _write_parquet_zstd(areas_table, tmp_path, row_group_size=rg_size)
            write_seconds = time.perf_counter() - t0

            file_size_bytes = tmp_path.stat().st_size
            num_row_groups = pq.ParquetFile(tmp_path).metadata.num_row_groups

            t1 = time.perf_counter()
            _ = pq.read_table(tmp_path)
            full_read_seconds = time.perf_counter() - t1

            t2 = time.perf_counter()
            if has_bbox:
                con = duckdb.connect(":memory:")
                try:
                    row = con.execute(
                        "SELECT COUNT(*) FROM read_parquet(?) "
                        "WHERE bbox.xmin <= ? AND bbox.xmax >= ? "
                        "AND bbox.ymin <= ? AND bbox.ymax >= ?",
                        [tmp_path.as_posix(), q_xmax, q_xmin, q_ymax, q_ymin],
                    ).fetchone()
                    filtered_rows = row[0] if row is not None else 0
                finally:
                    con.close()
            else:
                filtered_rows = 0
            bbox_filter_seconds = time.perf_counter() - t2

            results.append(
                {
                    "row_group_size": int(rg_size),
                    "num_row_groups": int(num_row_groups),
                    "file_size_bytes": int(file_size_bytes),
                    "write_seconds": round(write_seconds, 6),
                    "full_read_seconds": round(full_read_seconds, 6),
                    "bbox_filter_seconds": round(bbox_filter_seconds, 6),
                    "bbox_filtered_rows": int(filtered_rows),
                }
            )
        finally:
            if tmp_path.exists():
                tmp_path.unlink()

    return results


def export_distribution(
    areas_by_key: dict[tuple[str, str], dict[str, Any]],
    postal_stats: dict[tuple[str, str], PostalAreaStats],
    census_crosswalk: list[CensusCrosswalkRow],
    population_summary: dict[str, Any],
    crosswalk: list[CrosswalkRecord],
    postal_status: list[PostalStatusRecord],
    deferred_records: list[tuple[CrosswalkRecord, BaseGeometry]],
    out_dir: Path,
    dataset_version: str,
    postal_version: str,
    sources_config: SourcesConfig,
    row_group_size: int = 8192,
    run_benchmark: bool = False,
    overall_metrics: dict[str, Any] | None = None,
    region_id: str = "",
    expected_municipalities: Sequence[str] = (),
    enforce_quality_gate: bool = False,
) -> dict[str, Any]:
    """Export all Phase 1 GeoParquet, Parquet, gzipped GeoJSON, SQL, metadata, and checksums."""
    out_dir.mkdir(parents=True, exist_ok=True)

    areas_table, normalized_geoms, geojson_records = _build_areas_table(
        areas_by_key=areas_by_key,
        postal_stats=postal_stats,
        dataset_version=dataset_version,
        postal_version=postal_version,
        sources_config=sources_config,
    )
    areas_path = out_dir / "japan_postal_areas.parquet"
    _write_parquet_zstd(areas_table, areas_path, row_group_size=row_group_size)

    census_table = _build_census_crosswalk_table(census_crosswalk)
    census_path = out_dir / "postal_census_crosswalk.parquet"
    _write_parquet_zstd(census_table, census_path, row_group_size=row_group_size)

    crosswalk_table = _build_crosswalk_table(crosswalk)
    crosswalk_path = out_dir / "crosswalk.parquet"
    _write_parquet_zstd(crosswalk_table, crosswalk_path, row_group_size=row_group_size)

    postal_status_table = _build_postal_status_table(postal_status)
    postal_status_path = out_dir / "postal_status.parquet"
    _write_parquet_zstd(postal_status_table, postal_status_path, row_group_size=row_group_size)

    deferred_table = _build_deferred_table(deferred_records)
    deferred_path = out_dir / "deferred_areas.parquet"
    _write_parquet_zstd(deferred_table, deferred_path, row_group_size=row_group_size)

    census_year = int(_get_config_value(sources_config, "estat_year", 2020))
    candidates_table = _build_postcode_candidates_table(
        postal_status=postal_status,
        crosswalk=crosswalk,
        deferred_records=deferred_records,
        census_year=census_year,
        postal_version=postal_version,
    )
    candidates_path = out_dir / "postcode_candidates.parquet"
    _write_parquet_zstd(candidates_table, candidates_path, row_group_size=row_group_size)

    geojson_files = _write_prefecture_geojson_gz(
        geojson_records=geojson_records,
        geojson_dir=out_dir / "geojson",
    )
    written_prefs = [p.stem.split(".")[0] for p in geojson_files]
    deferred_geojson_files = _write_deferred_geojson_gz(
        deferred_records=deferred_records,
        deferred_dir=out_dir / "deferred_geojson",
        pref_codes=written_prefs,
    )

    views_path = out_dir / "views.sql"
    views_path.write_text(
        _build_views_sql(census_table.schema),
        encoding="utf-8",
    )

    overlap_result = _run_overlap_check(normalized_geoms)

    benchmark_results: list[dict[str, Any]] | None = None
    if run_benchmark:
        benchmark_results = benchmark_row_groups(areas_table, work_dir=out_dir)

    prefecture_summary = _build_prefecture_summary(
        areas_table=areas_table,
        deferred_table=deferred_table,
        population_summary=population_summary,
        postal_status=postal_status,
    )
    quality_gate = evaluate_quality_gate(
        region_id=region_id,
        areas_table=areas_table,
        deferred_table=deferred_table,
        postal_status=postal_status,
        overlap_result=overlap_result,
        population_summary=population_summary,
        overall_metrics=overall_metrics,
        expected_municipalities=expected_municipalities,
    )
    counts_dict = {
        "areas_count": int(areas_table.num_rows),
        "partial_area_count": int(sum(1 for v in areas_table["is_partial"].to_pylist() if v)),
        "census_crosswalk_count": int(census_table.num_rows),
        "crosswalk_count": int(crosswalk_table.num_rows),
        "postal_status_count": int(postal_status_table.num_rows),
        "deferred_count": int(deferred_table.num_rows),
        "postcode_candidates_count": int(candidates_table.num_rows),
    }

    metadata = _build_metadata_dict(
        dataset_version=dataset_version,
        postal_version=postal_version,
        sources_config=sources_config,
        overlap_result=overlap_result,
        population_summary=population_summary,
        quality_gate=quality_gate,
        prefecture_summary=prefecture_summary,
        counts=counts_dict,
    )
    if benchmark_results is not None:
        metadata["benchmark_row_groups"] = benchmark_results

    metadata_path = out_dir / "metadata.json"
    metadata_path.write_text(
        json.dumps(metadata, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    report_path = out_dir / "accuracy_report.md"
    _write_accuracy_report(
        out_path=report_path,
        dataset_version=dataset_version,
        postal_version=postal_version,
        sources_config=sources_config,
        areas_table=areas_table,
        crosswalk=crosswalk,
        postal_status=postal_status,
        deferred_table=deferred_table,
        population_summary=population_summary,
        overlap_result=overlap_result,
        overall_metrics=overall_metrics,
        benchmark_results=benchmark_results,
        quality_gate=quality_gate,
        candidates_count=candidates_table.num_rows,
    )

    checksum_path = _write_checksums(out_dir)

    if enforce_quality_gate and not quality_gate["passed"]:
        failed = [
            f"{k}={v['actual']} (expected {v['threshold']})"
            for k, v in quality_gate["checks"].items()
            if not v["passed"]
        ]
        raise RuntimeError(f"Quality gate failed for {region_id}: {', '.join(failed)}")

    return {
        "areas_count": areas_table.num_rows,
        "census_crosswalk_count": census_table.num_rows,
        "crosswalk_count": crosswalk_table.num_rows,
        "postal_status_count": postal_status_table.num_rows,
        "deferred_count": deferred_table.num_rows,
        "postcode_candidates_count": candidates_table.num_rows,
        "geojson_prefecture_count": len(geojson_files),
        "deferred_geojson_prefecture_count": len(deferred_geojson_files),
        "overlap_check": overlap_result,
        "quality_gate": quality_gate,
        "benchmark_row_groups": benchmark_results,
        "files": {
            "japan_postal_areas": str(areas_path),
            "postal_census_crosswalk": str(census_path),
            "crosswalk": str(crosswalk_path),
            "postal_status": str(postal_status_path),
            "deferred_areas": str(deferred_path),
            "postcode_candidates": str(candidates_path),
            "geojson_files": [str(p) for p in geojson_files],
            "deferred_geojson_files": [str(p) for p in deferred_geojson_files],
            "views_sql": str(views_path),
            "metadata_json": str(metadata_path),
            "accuracy_report_md": str(report_path),
            "checksums_sha256": str(checksum_path),
        },
    }
