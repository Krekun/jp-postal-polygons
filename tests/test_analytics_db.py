"""Unit tests for DuckDB analytics database builder."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import duckdb
import pytest

from jp_postal_polygons.analytics_db import rebuild_analytics_db
from jp_postal_polygons.config import OUTPUT_ROOT


def _write_synthetic_region(
    region_dir: Path, region_id: str, municipality: str, ward_name: str
) -> None:
    region_dir.mkdir(parents=True, exist_ok=True)
    metrics = {
        "overall": {
            "postal_total_rows": 2,
            "postal_unique_postcodes": 2,
            "postal_polygons_generated": 1,
            "postal_coverage_pct": 50.0,
            "postal_non_building_coverage_pct": 50.0,
            "postal_resolvable_coverage_pct": 100.0,
            "estat_total_features": 1,
            "estat_assigned_features": 1,
            "estat_banchi_split_deferred": 0,
            "estat_homonym_touri_deferred": 0,
        },
        "by_municipality": {
            municipality: {
                "ward_name": ward_name,
                "estat_total": 1,
                "estat_assigned": 1,
                "postal_unique_codes": 2,
                "polygons_generated": 1,
                "partial_banchi_split": 0,
                "banchi_split_deferred": 0,
                "homonym_touri_deferred": 0,
                "building_floor_excluded": 0,
                "unmatched": 1,
            }
        },
        "split_voronoi": {
            "resolved_features": 1,
            "unresolvable_features": 0,
            "mlit_points_total": 2,
            "mlit_points_inside_correct_polygon": 2,
            "mlit_point_accuracy_pct": 100.0,
            "overlap_area_m2": 0.0,
            "gap_vs_source_m2": 0.5,
            "features": [
                {
                    "municipality": municipality,
                    "ward_name": ward_name,
                    "key_code": f"{municipality}001001",
                    "s_name": "テスト一丁目",
                    "town_norm": "テスト1丁目",
                    "piece_count": 2,
                    "mlit_points": 2,
                    "mlit_points_inside_correct_polygon": 2,
                    "source_area_m2": 1000.0,
                    "split_area_m2": 999.5,
                    "overlap_area_m2": 0.0,
                    "gap_vs_source_m2": 0.5,
                    "sub_number_approx_count": 0,
                }
            ],
        },
    }
    (region_dir / "metrics.json").write_text(json.dumps(metrics), encoding="utf-8")

    with (region_dir / "postal_status.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(
            [
                "municipality",
                "ward_name",
                "postcode",
                "town_raw",
                "category",
                "paren_detail",
                "matched_polygon_count",
                "match_tiers",
                "status",
            ]
        )
        w.writerow(
            [
                municipality,
                ward_name,
                "1000001",
                "テスト",
                "normal",
                "",
                "1",
                "tier1_exact",
                "matched",
            ]
        )

    with (region_dir / "crosswalk.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(
            [
                "municipality",
                "ward_name",
                "source_row",
                "key_code",
                "s_name",
                "s_name_norm",
                "postcode",
                "match_tier",
                "match_rule",
                "conflict_postcodes",
            ]
        )
        w.writerow(
            [
                municipality,
                ward_name,
                "0",
                f"{municipality}001001",
                "テスト一丁目",
                "テスト1丁目",
                "1000001",
                "tier1_exact",
                "exact",
                "",
            ]
        )

    areas_geojson = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "municipality": municipality,
                    "ward_name": ward_name,
                    "postcode": "1000001",
                    "postal_town": "テスト",
                    "match_tier": "tier1_exact",
                    "source_parts": 1,
                    "rep_lon": 139.75,
                    "rep_lat": 35.68,
                    "status": "estimated",
                },
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [139.75, 35.68],
                            [139.751, 35.68],
                            [139.751, 35.681],
                            [139.75, 35.681],
                            [139.75, 35.68],
                        ]
                    ],
                },
            }
        ],
    }
    (region_dir / "areas.geojson").write_text(json.dumps(areas_geojson), encoding="utf-8")

    points_geojson = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "municipality": municipality,
                    "ward_name": ward_name,
                    "town_norm": "テスト1丁目",
                    "ban": 1,
                    "ban_raw": "1",
                    "postcode": "1000001",
                    "has_go_level_approx": False,
                },
                "geometry": {"type": "Point", "coordinates": [139.7505, 35.6805]},
            }
        ],
    }
    (region_dir / "split_block_points.geojson").write_text(
        json.dumps(points_geojson), encoding="utf-8"
    )


def test_rebuild_analytics_db_tables_and_views(tmp_path: Path) -> None:
    _write_synthetic_region(tmp_path / "tokyo23", "tokyo23", "13101", "千代田区")
    db_path = tmp_path / "analytics.duckdb"
    stale_tmp = db_path.with_suffix(".duckdb.tmp")
    stale_tmp.write_text("stale", encoding="utf-8")

    counts = rebuild_analytics_db(tmp_path, db_path=db_path)
    assert counts == {
        "regions": 1,
        "municipalities": 1,
        "postal_status": 1,
        "crosswalk": 1,
        "areas_summary": 1,
        "voronoi_splits": 1,
        "mlit_block_points": 1,
    }
    assert db_path.is_file()
    assert not stale_tmp.exists()

    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        reg_acc = conn.execute(
            "SELECT region_id, label, postal_coverage_pct FROM v_region_accuracy"
        ).fetchall()
        assert reg_acc == [("tokyo23", "東京23区", 50.0)]

        tier_dist = conn.execute(
            "SELECT region_id, match_tier, feature_count, pct FROM v_tier_distribution"
        ).fetchall()
        assert tier_dist == [("tokyo23", "tier1_exact", 1, 100.0)]

        unmatched = conn.execute(
            "SELECT region_id, pref_code, coverage_pct, unmatched FROM v_unmatched_by_municipality"
        ).fetchall()
        assert unmatched == [("tokyo23", "13", 50.0, 1)]

        pref_sum = conn.execute(
            "SELECT region_id, pref_code, municipality_count, coverage_pct FROM v_prefecture_summary"
        ).fetchall()
        assert pref_sum == [("tokyo23", "13", 1, 50.0)]

        area_val = conn.execute("SELECT area_m2, geom_type FROM areas_summary").fetchone()
        assert area_val is not None
        assert area_val[0] > 0.0
        assert area_val[1] == "Polygon"
    finally:
        conn.close()


def _count_csv_rows(path: Path) -> int:
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return sum(1 for _ in csv.DictReader(fh))


def _count_geojson_features(path: Path) -> int:
    data = json.loads(path.read_text(encoding="utf-8"))
    return len(data.get("features", []))


def test_real_analytics_db_matches_built_regions() -> None:
    db_path = OUTPUT_ROOT / "analytics.duckdb"
    if not db_path.is_file():
        pytest.skip(f"Local built DuckDB not present: {db_path}")

    expected_tables = {
        "regions",
        "municipalities",
        "postal_status",
        "crosswalk",
        "areas_summary",
        "voronoi_splits",
        "mlit_block_points",
    }
    expected_views = {
        "v_region_accuracy",
        "v_tier_distribution",
        "v_unmatched_by_municipality",
        "v_prefecture_summary",
    }

    target_regions = ("tokyo23", "kyoto_city")
    expected_postal_total = 0
    expected_crosswalk_total = 0
    expected_areas_total = 0
    for region_id in target_regions:
        region_dir = OUTPUT_ROOT / region_id
        expected_postal_total += _count_csv_rows(region_dir / "postal_status.csv")
        expected_crosswalk_total += _count_csv_rows(region_dir / "crosswalk.csv")
        expected_areas_total += _count_geojson_features(region_dir / "areas.geojson")

    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        schema_rows = conn.execute(
            "SELECT table_name, table_type FROM information_schema.tables "
            "WHERE table_schema = 'main'"
        ).fetchall()
        actual_tables = {name for name, ttype in schema_rows if ttype == "BASE TABLE"}
        actual_views = {name for name, ttype in schema_rows if ttype == "VIEW"}
        assert actual_tables == expected_tables
        assert actual_views == expected_views

        region_ids = {row[0] for row in conn.execute("SELECT region_id FROM regions").fetchall()}
        assert set(target_regions).issubset(region_ids)

        postal_row = conn.execute(
            "SELECT COUNT(*) FROM postal_status WHERE region_id IN ('tokyo23', 'kyoto_city')"
        ).fetchone()
        crosswalk_row = conn.execute(
            "SELECT COUNT(*) FROM crosswalk WHERE region_id IN ('tokyo23', 'kyoto_city')"
        ).fetchone()
        areas_row = conn.execute(
            "SELECT COUNT(*) FROM areas_summary WHERE region_id IN ('tokyo23', 'kyoto_city')"
        ).fetchone()
        assert postal_row is not None
        assert crosswalk_row is not None
        assert areas_row is not None
        postal_count = postal_row[0]
        crosswalk_count = crosswalk_row[0]
        areas_count = areas_row[0]

        assert postal_count == expected_postal_total
        assert crosswalk_count == expected_crosswalk_total
        assert areas_count == expected_areas_total

        reg_acc_rows = conn.execute(
            "SELECT region_id, label, municipality_count, postal_polygons_generated, "
            "postal_coverage_pct, postal_resolvable_coverage_pct "
            "FROM v_region_accuracy"
        ).fetchall()
        assert len(reg_acc_rows) >= 2
        assert set(target_regions).issubset({r[0] for r in reg_acc_rows})
        for _rid, label, muni_cnt, poly_gen, cov_pct, res_pct in reg_acc_rows:
            assert label
            assert muni_cnt > 0
            assert poly_gen > 0
            assert 0.0 <= cov_pct <= 100.0
            assert 0.0 <= res_pct <= 100.0

        tier_rows = conn.execute(
            "SELECT region_id, match_tier, feature_count, pct FROM v_tier_distribution"
        ).fetchall()
        assert len(tier_rows) > 0
        for rid, match_tier, feat_cnt, pct in tier_rows:
            assert rid
            assert match_tier
            assert feat_cnt > 0
            assert 0.0 < pct <= 100.0

        unmatched_rows = conn.execute(
            "SELECT region_id, pref_code, municipality, ward_name, "
            "postal_unique_codes, coverage_pct, unmatched "
            "FROM v_unmatched_by_municipality"
        ).fetchall()
        assert len(unmatched_rows) > 0
        for rid, pref_code, muni, ward_name, unique_codes, cov_pct, unmatched in unmatched_rows:
            assert rid
            assert len(pref_code) == 2 and pref_code.isdigit()
            assert len(muni) == 5 and muni.isdigit()
            assert ward_name
            assert unique_codes > 0
            assert 0.0 <= cov_pct <= 100.0
            assert unmatched >= 0

        pref_rows = conn.execute(
            "SELECT region_id, pref_code, municipality_count, "
            "postal_unique_codes, polygons_generated, coverage_pct "
            "FROM v_prefecture_summary"
        ).fetchall()
        assert len(pref_rows) >= 2
        assert {("tokyo23", "13"), ("kyoto_city", "26")}.issubset({(r[0], r[1]) for r in pref_rows})
        for rid, pref_code, muni_cnt, unique_codes, poly_gen, cov_pct in pref_rows:
            assert rid
            assert len(pref_code) == 2 and pref_code.isdigit()
            assert muni_cnt > 0
            assert unique_codes > 0
            assert poly_gen >= 0
            assert 0.0 <= cov_pct <= 100.0
    finally:
        conn.close()
