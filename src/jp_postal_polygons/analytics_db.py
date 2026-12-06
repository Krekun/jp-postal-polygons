"""Deterministic DuckDB analytical database builder for built postal polygon regions."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import duckdb
from shapely.geometry import shape

from jp_postal_polygons.config import OUTPUT_ROOT, load_regions
from jp_postal_polygons.geometry import geodesic_area_m2

_SCHEMA_SQL = """
CREATE TABLE regions (
    region_id VARCHAR,
    label VARCHAR,
    municipality_count INTEGER,
    postal_total_rows INTEGER,
    postal_unique_postcodes INTEGER,
    postal_polygons_generated INTEGER,
    postal_coverage_pct DOUBLE,
    postal_non_building_coverage_pct DOUBLE,
    postal_resolvable_coverage_pct DOUBLE,
    estat_total_features INTEGER,
    estat_assigned_features INTEGER,
    estat_banchi_split_deferred INTEGER,
    estat_homonym_touri_deferred INTEGER,
    voronoi_resolved_features INTEGER,
    voronoi_unresolvable_features INTEGER,
    mlit_points_total INTEGER,
    mlit_points_inside_correct INTEGER,
    mlit_point_accuracy_pct DOUBLE,
    overlap_area_m2 DOUBLE,
    gap_vs_source_m2 DOUBLE
);

CREATE TABLE municipalities (
    region_id VARCHAR,
    pref_code VARCHAR,
    municipality VARCHAR,
    ward_name VARCHAR,
    estat_total INTEGER,
    estat_assigned INTEGER,
    postal_unique_codes INTEGER,
    polygons_generated INTEGER,
    coverage_pct DOUBLE,
    partial_banchi_split INTEGER,
    banchi_split_deferred INTEGER,
    homonym_touri_deferred INTEGER,
    building_floor_excluded INTEGER,
    unmatched INTEGER
);

CREATE TABLE postal_status (
    region_id VARCHAR,
    pref_code VARCHAR,
    municipality VARCHAR,
    ward_name VARCHAR,
    postcode VARCHAR,
    town_raw VARCHAR,
    category VARCHAR,
    paren_detail VARCHAR,
    matched_polygon_count INTEGER,
    match_tiers VARCHAR,
    status VARCHAR
);

CREATE TABLE crosswalk (
    region_id VARCHAR,
    pref_code VARCHAR,
    municipality VARCHAR,
    ward_name VARCHAR,
    source_row INTEGER,
    key_code VARCHAR,
    s_name VARCHAR,
    s_name_norm VARCHAR,
    postcode VARCHAR,
    match_tier VARCHAR,
    match_rule VARCHAR,
    conflict_postcodes VARCHAR
);

CREATE TABLE areas_summary (
    region_id VARCHAR,
    pref_code VARCHAR,
    municipality VARCHAR,
    ward_name VARCHAR,
    postcode VARCHAR,
    postal_town VARCHAR,
    match_tier VARCHAR,
    source_parts INTEGER,
    area_m2 DOUBLE,
    rep_lon DOUBLE,
    rep_lat DOUBLE,
    geom_type VARCHAR,
    status VARCHAR
);

CREATE TABLE voronoi_splits (
    region_id VARCHAR,
    pref_code VARCHAR,
    municipality VARCHAR,
    ward_name VARCHAR,
    key_code VARCHAR,
    s_name VARCHAR,
    town_norm VARCHAR,
    piece_count INTEGER,
    mlit_points INTEGER,
    mlit_points_inside_correct INTEGER,
    point_accuracy_pct DOUBLE,
    source_area_m2 DOUBLE,
    split_area_m2 DOUBLE,
    overlap_area_m2 DOUBLE,
    gap_vs_source_m2 DOUBLE,
    sub_number_approx_count INTEGER
);

CREATE TABLE mlit_block_points (
    region_id VARCHAR,
    pref_code VARCHAR,
    municipality VARCHAR,
    ward_name VARCHAR,
    town_norm VARCHAR,
    ban INTEGER,
    ban_raw VARCHAR,
    postcode VARCHAR,
    lon DOUBLE,
    lat DOUBLE,
    has_go_level_approx BOOLEAN
);
"""

_INDEXES_AND_VIEWS_SQL = """
CREATE INDEX idx_municipalities_region_pref ON municipalities (region_id, pref_code);
CREATE INDEX idx_postal_status_region_postcode ON postal_status (region_id, postcode);
CREATE INDEX idx_crosswalk_region_postcode ON crosswalk (region_id, postcode);
CREATE INDEX idx_areas_summary_region_postcode ON areas_summary (region_id, postcode);

CREATE VIEW v_region_accuracy AS
SELECT
    region_id,
    label,
    municipality_count,
    postal_unique_postcodes,
    postal_polygons_generated,
    postal_coverage_pct,
    postal_non_building_coverage_pct,
    postal_resolvable_coverage_pct,
    voronoi_resolved_features,
    voronoi_unresolvable_features,
    mlit_points_total,
    mlit_points_inside_correct,
    mlit_point_accuracy_pct,
    overlap_area_m2,
    gap_vs_source_m2
FROM regions
ORDER BY region_id;

CREATE VIEW v_tier_distribution AS
SELECT
    region_id,
    match_tier,
    COUNT(*)::INTEGER AS feature_count,
    ROUND(COUNT(*) * 100.0 / SUM(COUNT(*)) OVER (PARTITION BY region_id), 2) AS pct
FROM crosswalk
GROUP BY region_id, match_tier
ORDER BY region_id, feature_count DESC, match_tier;

CREATE VIEW v_unmatched_by_municipality AS
SELECT
    region_id,
    pref_code,
    municipality,
    ward_name,
    postal_unique_codes,
    polygons_generated,
    coverage_pct,
    unmatched,
    homonym_touri_deferred,
    banchi_split_deferred,
    building_floor_excluded
FROM municipalities
ORDER BY unmatched DESC, homonym_touri_deferred DESC, region_id, municipality;

CREATE VIEW v_prefecture_summary AS
SELECT
    region_id,
    pref_code,
    COUNT(DISTINCT municipality)::INTEGER AS municipality_count,
    SUM(estat_total)::INTEGER AS estat_total,
    SUM(estat_assigned)::INTEGER AS estat_assigned,
    SUM(postal_unique_codes)::INTEGER AS postal_unique_codes,
    SUM(polygons_generated)::INTEGER AS polygons_generated,
    CASE
        WHEN SUM(postal_unique_codes) > 0
        THEN ROUND(SUM(polygons_generated) * 100.0 / SUM(postal_unique_codes), 2)
        ELSE 0.0
    END AS coverage_pct,
    SUM(partial_banchi_split)::INTEGER AS partial_banchi_split,
    SUM(banchi_split_deferred)::INTEGER AS banchi_split_deferred,
    SUM(homonym_touri_deferred)::INTEGER AS homonym_touri_deferred,
    SUM(building_floor_excluded)::INTEGER AS building_floor_excluded,
    SUM(unmatched)::INTEGER AS unmatched
FROM municipalities
GROUP BY region_id, pref_code
ORDER BY region_id, pref_code;
"""


def _load_region_labels(output_root: Path) -> dict[str, str]:
    """Load region labels from config/regions.json with fallback to regions_index.json."""
    labels: dict[str, str] = {}
    index_path = output_root / "regions_index.json"
    if index_path.is_file():
        try:
            index_data = json.loads(index_path.read_text(encoding="utf-8"))
            for item in index_data.get("regions", []):
                if (
                    isinstance(item, dict)
                    and isinstance(item.get("region_id"), str)
                    and isinstance(item.get("label"), str)
                    and item["label"]
                ):
                    labels[item["region_id"]] = item["label"]
        except (json.JSONDecodeError, OSError):
            pass

    try:
        for region_id, spec in load_regions().items():
            labels[region_id] = spec.label
    except (FileNotFoundError, ValueError):
        pass

    return labels


def _collect_region_rows(
    region_id: str,
    label: str,
    metrics: dict[str, Any],
) -> tuple[tuple[Any, ...], list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    """Extract regions row, municipalities rows, and voronoi_splits rows from metrics.json."""
    overall = metrics.get("overall", {})
    by_muni = metrics.get("by_municipality", {})
    sv = metrics.get("split_voronoi", {})

    region_row = (
        region_id,
        label,
        len(by_muni),
        int(overall.get("postal_total_rows", 0)),
        int(overall.get("postal_unique_postcodes", 0)),
        int(overall.get("postal_polygons_generated", 0)),
        float(overall.get("postal_coverage_pct", 0.0)),
        float(overall.get("postal_non_building_coverage_pct", 0.0)),
        float(overall.get("postal_resolvable_coverage_pct", 0.0)),
        int(overall.get("estat_total_features", 0)),
        int(overall.get("estat_assigned_features", 0)),
        int(overall.get("estat_banchi_split_deferred", 0)),
        int(overall.get("estat_homonym_touri_deferred", 0)),
        int(sv.get("resolved_features", 0)),
        int(sv.get("unresolvable_features", 0)),
        int(sv.get("mlit_points_total", 0)),
        int(sv.get("mlit_points_inside_correct_polygon", 0)),
        float(sv.get("mlit_point_accuracy_pct", 0.0)),
        float(sv.get("overlap_area_m2", 0.0)),
        float(sv.get("gap_vs_source_m2", 0.0)),
    )

    muni_rows: list[tuple[Any, ...]] = []
    for municipality in sorted(by_muni.keys()):
        m = by_muni[municipality]
        postal_unique = int(m.get("postal_unique_codes", 0))
        polygons_gen = int(m.get("polygons_generated", 0))
        coverage_pct = round(polygons_gen / postal_unique * 100, 2) if postal_unique else 0.0
        muni_rows.append(
            (
                region_id,
                municipality[:2],
                municipality,
                str(m.get("ward_name", "")),
                int(m.get("estat_total", 0)),
                int(m.get("estat_assigned", 0)),
                postal_unique,
                polygons_gen,
                coverage_pct,
                int(m.get("partial_banchi_split", 0)),
                int(m.get("banchi_split_deferred", 0)),
                int(m.get("homonym_touri_deferred", 0)),
                int(m.get("building_floor_excluded", 0)),
                int(m.get("unmatched", 0)),
            )
        )

    voronoi_rows: list[tuple[Any, ...]] = []
    for feat in sv.get("features", []):
        muni = str(feat.get("municipality", ""))
        mlit_pts = int(feat.get("mlit_points", 0))
        mlit_inside = int(feat.get("mlit_points_inside_correct_polygon", 0))
        point_acc = round(mlit_inside / mlit_pts * 100, 2) if mlit_pts else 0.0
        voronoi_rows.append(
            (
                region_id,
                muni[:2],
                muni,
                str(feat.get("ward_name", "")),
                str(feat.get("key_code", "")),
                str(feat.get("s_name", "")),
                str(feat.get("town_norm", "")),
                int(feat.get("piece_count", 0)),
                mlit_pts,
                mlit_inside,
                point_acc,
                float(feat.get("source_area_m2", 0.0)),
                float(feat.get("split_area_m2", 0.0)),
                float(feat.get("overlap_area_m2", 0.0)),
                float(feat.get("gap_vs_source_m2", 0.0)),
                int(feat.get("sub_number_approx_count", 0)),
            )
        )

    return region_row, muni_rows, voronoi_rows


def _read_postal_status_rows(region_id: str, csv_path: Path) -> list[tuple[Any, ...]]:
    """Read postal_status.csv rows for DuckDB insertion."""
    if not csv_path.is_file():
        return []
    rows: list[tuple[Any, ...]] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            muni = str(row.get("municipality", ""))
            rows.append(
                (
                    region_id,
                    muni[:2],
                    muni,
                    str(row.get("ward_name", "")),
                    str(row.get("postcode", "")),
                    str(row.get("town_raw", "")),
                    str(row.get("category", "")),
                    str(row.get("paren_detail", "")),
                    int(row.get("matched_polygon_count") or 0),
                    str(row.get("match_tiers", "")),
                    str(row.get("status", "")),
                )
            )
    return rows


def _read_crosswalk_rows(region_id: str, csv_path: Path) -> list[tuple[Any, ...]]:
    """Read crosswalk.csv rows for DuckDB insertion."""
    if not csv_path.is_file():
        return []
    rows: list[tuple[Any, ...]] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            muni = str(row.get("municipality", ""))
            rows.append(
                (
                    region_id,
                    muni[:2],
                    muni,
                    str(row.get("ward_name", "")),
                    int(row.get("source_row") or 0),
                    str(row.get("key_code", "")),
                    str(row.get("s_name", "")),
                    str(row.get("s_name_norm", "")),
                    str(row.get("postcode", "")),
                    str(row.get("match_tier", "")),
                    str(row.get("match_rule", "")),
                    str(row.get("conflict_postcodes", "")),
                )
            )
    return rows


def _read_areas_summary_rows(region_id: str, geojson_path: Path) -> list[tuple[Any, ...]]:
    """Read areas.geojson features and compute geodesic area_m2 for DuckDB insertion."""
    if not geojson_path.is_file():
        return []
    data = json.loads(geojson_path.read_text(encoding="utf-8"))
    rows: list[tuple[Any, ...]] = []
    for feat in data.get("features", []):
        props = feat.get("properties") or {}
        geom_dict = feat.get("geometry")
        geom = shape(geom_dict) if geom_dict else None
        area_m2 = geodesic_area_m2(geom) if geom is not None else 0.0
        geom_type = str((geom_dict or {}).get("type", ""))
        muni = str(props.get("municipality", ""))
        rep_lon = props.get("rep_lon")
        rep_lat = props.get("rep_lat")
        rows.append(
            (
                region_id,
                muni[:2],
                muni,
                str(props.get("ward_name", "")),
                str(props.get("postcode", "")),
                str(props.get("postal_town", "")),
                str(props.get("match_tier", "")),
                int(props.get("source_parts") or 0),
                float(area_m2),
                float(rep_lon) if rep_lon is not None else None,
                float(rep_lat) if rep_lat is not None else None,
                geom_type,
                str(props.get("status", "")),
            )
        )
    return rows


def _read_mlit_block_point_rows(region_id: str, geojson_path: Path) -> list[tuple[Any, ...]]:
    """Read split_block_points.geojson features for DuckDB insertion."""
    if not geojson_path.is_file():
        return []
    data = json.loads(geojson_path.read_text(encoding="utf-8"))
    rows: list[tuple[Any, ...]] = []
    for feat in data.get("features", []):
        props = feat.get("properties") or {}
        coords = (feat.get("geometry") or {}).get("coordinates") or []
        lon = float(coords[0]) if len(coords) >= 2 and coords[0] is not None else None
        lat = float(coords[1]) if len(coords) >= 2 and coords[1] is not None else None
        muni = str(props.get("municipality", ""))
        ban_val = props.get("ban")
        rows.append(
            (
                region_id,
                muni[:2],
                muni,
                str(props.get("ward_name", "")),
                str(props.get("town_norm", "")),
                int(ban_val) if ban_val is not None else None,
                str(props.get("ban_raw", "")),
                str(props.get("postcode", "")),
                lon,
                lat,
                bool(props.get("has_go_level_approx", False)),
            )
        )
    return rows


def _remove_stale_tmp(tmp_path: Path) -> None:
    """Remove any leftover temporary DuckDB or WAL file."""
    for candidate in (tmp_path, Path(str(tmp_path) + ".wal")):
        if candidate.exists():
            candidate.unlink()


def rebuild_analytics_db(
    output_root: Path = OUTPUT_ROOT,
    db_path: Path | None = None,
) -> dict[str, int]:
    """Rebuild deterministic DuckDB analytics database from all built output regions."""
    target_path = db_path or (output_root / "analytics.duckdb")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(".duckdb.tmp")
    _remove_stale_tmp(tmp_path)

    labels = _load_region_labels(output_root)

    region_rows: list[tuple[Any, ...]] = []
    muni_rows: list[tuple[Any, ...]] = []
    postal_status_rows: list[tuple[Any, ...]] = []
    crosswalk_rows: list[tuple[Any, ...]] = []
    areas_rows: list[tuple[Any, ...]] = []
    voronoi_rows: list[tuple[Any, ...]] = []
    mlit_point_rows: list[tuple[Any, ...]] = []

    if output_root.is_dir():
        region_dirs = sorted(
            (p for p in output_root.iterdir() if p.is_dir() and (p / "metrics.json").is_file()),
            key=lambda p: p.name,
        )
        for region_dir in region_dirs:
            region_id = region_dir.name
            metrics = json.loads((region_dir / "metrics.json").read_text(encoding="utf-8"))
            label = labels.get(region_id, region_id)

            r_row, m_rows, v_rows = _collect_region_rows(region_id, label, metrics)
            region_rows.append(r_row)
            muni_rows.extend(m_rows)
            voronoi_rows.extend(v_rows)

            postal_status_rows.extend(
                _read_postal_status_rows(region_id, region_dir / "postal_status.csv")
            )
            crosswalk_rows.extend(_read_crosswalk_rows(region_id, region_dir / "crosswalk.csv"))
            areas_rows.extend(_read_areas_summary_rows(region_id, region_dir / "areas.geojson"))
            mlit_point_rows.extend(
                _read_mlit_block_point_rows(region_id, region_dir / "split_block_points.geojson")
            )

    table_inserts: list[tuple[str, list[tuple[Any, ...]], str]] = [
        (
            "regions",
            region_rows,
            "INSERT INTO regions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ),
        (
            "municipalities",
            muni_rows,
            "INSERT INTO municipalities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ),
        (
            "postal_status",
            postal_status_rows,
            "INSERT INTO postal_status VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ),
        (
            "crosswalk",
            crosswalk_rows,
            "INSERT INTO crosswalk VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ),
        (
            "areas_summary",
            areas_rows,
            "INSERT INTO areas_summary VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ),
        (
            "voronoi_splits",
            voronoi_rows,
            "INSERT INTO voronoi_splits VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ),
        (
            "mlit_block_points",
            mlit_point_rows,
            "INSERT INTO mlit_block_points VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ),
    ]

    conn = duckdb.connect(str(tmp_path))
    try:
        conn.execute(_SCHEMA_SQL)
        for _table_name, rows, insert_sql in table_inserts:
            if rows:
                conn.executemany(insert_sql, rows)
        conn.execute(_INDEXES_AND_VIEWS_SQL)
        conn.commit()
    finally:
        conn.close()

    tmp_path.replace(target_path)

    return {table_name: len(rows) for table_name, rows, _ in table_inserts}
