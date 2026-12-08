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

    total_polygons = areas_table.num_rows
    total_munis = len(set(muni_codes))
    total_prefs = len(pref_stats)
    total_area_km2 = sum(float(a or 0.0) for a in areas_m2) / 1_000_000.0
    total_pop_est = sum(float(p) for p in pops if p is not None)
    total_hh_est = sum(float(h) for h in hhs if h is not None)

    lines: list[str] = [
        "# 日本全国 7桁郵便番号ポリゴン 精度・配布レポート",
        "",
        "## 1. ビルド・全体サマリー",
        "",
        f"- データセットバージョン: `{dataset_version}`",
        f"- 日本郵便データバージョン: `{postal_version}`",
        f"- 国勢調査・境界年次: `{census_year}`",
        f"- 出力都道府県数: **{total_prefs}** / 市区町村数: **{total_munis:,}**",
        f"- 生成郵便番号エリア数: **{total_polygons:,}**（総面積: {total_area_km2:,.2f} km²）",
        f"- 推計総人口: **{total_pop_est:,.1f}** / 推計総世帯数: **{total_hh_est:,.1f}**",
        f"- 保留・未解決ポリゴン数: **{deferred_table.num_rows:,}**",
        f"- 候補関係リンク数 (`postcode_candidates`): **{candidates_count:,}**",
    ]

    if overall_metrics:
        overall_section = overall_metrics.get("overall", overall_metrics)
        if isinstance(overall_section, Mapping):
            for key in (
                "postal_unique_postcodes",
                "postal_polygons_generated",
                "postal_coverage_pct",
                "postal_non_building_coverage_pct",
                "postal_resolvable_coverage_pct",
            ):
                if key in overall_section:
                    lines.append(f"- `{key}`: **{_format_scalar(overall_section[key])}**")

    lines.extend(
        [
            "",
            "## 2. マッチング・ジオメトリ・人口按分手法の内訳",
            "",
            "| 項目 | カテゴリ | 件数 |",
            "|---|---|---:|",
        ]
    )
    for label, counter in (
        ("match_method", Counter(match_methods)),
        ("geometry_method", Counter(geom_methods)),
        ("allocation_method", Counter(alloc_methods)),
        ("confidence_level", Counter(conf_levels)),
    ):
        for key in sorted(counter):
            lines.append(f"| `{label}` | `{key or '-'}` | {counter[key]:,} |")

    lines.extend(
        [
            "",
            "### 2.1 e-Stat 小地域クロスウォーク Tier 内訳",
            "",
            "| Match Tier | 件数 |",
            "|---|---:|",
        ]
    )
    for tier in sorted(cw_tier_counts):
        lines.append(f"| `{tier}` | {cw_tier_counts[tier]:,} |")

    if deferred_by_tier:
        lines.extend(
            [
                "",
                "### 2.2 保留・未解決ポリゴン内訳",
                "",
                "| Match Tier | 件数 |",
                "|---|---:|",
            ]
        )
        for tier in sorted(deferred_by_tier):
            lines.append(f"| `{tier}` | {deferred_by_tier[tier]:,} |")

    if ps_status_counts:
        lines.extend(
            [
                "",
                "### 2.3 日本郵便データ行ステータス内訳",
                "",
                "| ステータス | 行数 |",
                "|---|---:|",
            ]
        )
        for st in sorted(ps_status_counts):
            lines.append(f"| `{st}` | {ps_status_counts[st]:,} |")

    lines.extend(
        [
            "",
            "## 3. 人口・世帯数推計および保存則チェック",
            "",
        ]
    )
    scalar_pop = [
        (k, v)
        for k, v in sorted(population_summary.items())
        if isinstance(v, (int, float, str, bool)) or v is None
    ]
    if scalar_pop:
        lines.append("| 指標 | 値 |")
        lines.append("|---|---:|")
        for key, val in scalar_pop:
            lines.append(f"| `{key}` | {_format_scalar(val)} |")
    else:
        lines.append("- 人口保存則サマリー: 集計項目なし")

    lines.extend(
        [
            "",
            "## 4. 空間トポロジ検査（`STRtree` 重なり検査結果）",
            "",
            "| 指標 | 値 |",
            "|---|---:|",
        ]
    )
    for key in sorted(overlap_result):
        val = overlap_result[key]
        if isinstance(val, (list, dict)):
            lines.append(f"| `{key}` | {len(val)} 件 |")
        else:
            lines.append(f"| `{key}` | {_format_scalar(val)} |")

    lines.extend(
        [
            "",
            "## 5. 都道府県別・地域別サマリー",
            "",
            "| 都道府県コード | 市区町村数 | エリア数 | 面積 (km²) | 推計人口 | 推計世帯数 | 保留ポリゴン数 |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for pref in sorted(pref_stats):
        st = pref_stats[pref]
        lines.append(
            f"| `{pref}` | {len(st['munis']):,} | {st['polygons']:,} | "
            f"{st['area_m2'] / 1_000_000.0:,.2f} | {st['pop']:,.1f} | {st['hh']:,.1f} | "
            f"{deferred_by_pref.get(pref, 0):,} |"
        )

    if benchmark_results:
        lines.extend(
            [
                "",
                "## 6. Row Group ベンチマーク結果",
                "",
                "| Row Group Size | Row Groups | File Size (bytes) | Write (s) | Full Read (s) | BBox Filter (s) | Filtered Rows |",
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

    lines.extend(
        [
            "",
            "## 7. 品質ゲート判定結果",
            "",
        ]
    )
    if quality_gate and quality_gate.get("checks"):
        gate_status = "PASS" if quality_gate.get("passed") else "FAIL"
        lines.append(
            f"- 総合判定: **{gate_status}** (`region_id={quality_gate.get('region_id', '-')}`)"
        )
        lines.append("")
        lines.append("| 検査項目 | 判定 | 実測値 | 閾値 |")
        lines.append("|---|---|---:|---:|")
        for chk_name, chk_info in quality_gate["checks"].items():
            mark = "PASS" if chk_info["passed"] else "FAIL"
            lines.append(
                f"| `{chk_name}` | **{mark}** | `{chk_info['actual']}` | `{chk_info['threshold']}` |"
            )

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
