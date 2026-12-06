"""Phase 1 tests for GeoParquet 1.1 exporter, DuckDB views, gzip determinism, and checksums."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import duckdb
import pyarrow.parquet as pq
import pytest
from shapely.geometry import Polygon

from jp_postal_polygons import exporter
from jp_postal_polygons.config import load_sources_config
from jp_postal_polygons.exporter import export_distribution
from jp_postal_polygons.match import CrosswalkRecord, EstatFeatureMeta, PostalStatusRecord
from jp_postal_polygons.population import build_census_allocation


def test_export_distribution_geoparquet_duckdb_and_reproducibility(tmp_path: Path) -> None:
    poly_a = Polygon([(139.70, 35.68), (139.71, 35.68), (139.71, 35.69), (139.70, 35.69)])
    poly_b = Polygon([(139.72, 35.68), (139.73, 35.68), (139.73, 35.69), (139.72, 35.69)])
    poly_def = Polygon([(139.74, 35.68), (139.75, 35.68), (139.75, 35.69), (139.74, 35.69)])

    feats = [
        EstatFeatureMeta(
            "13104",
            0,
            "13104001001",
            "テスト1丁目",
            "テスト1丁目",
            False,
            source_municipality="13104",
            jinko=120,
            setai=60,
            kigo_e="",
            kbsum=2,
        ),
        EstatFeatureMeta(
            "13104",
            1,
            "13104002001",
            "テスト2丁目",
            "テスト2丁目",
            False,
            source_municipality="13104",
            jinko=80,
            setai=35,
            kigo_e="",
            kbsum=1,
        ),
        EstatFeatureMeta(
            "13104",
            2,
            "13104003001",
            "保留町",
            "保留町",
            False,
            source_municipality="13104",
            jinko=50,
            setai=25,
            kigo_e="",
            kbsum=1,
        ),
    ]
    geometries = {("13104", 0): poly_a, ("13104", 1): poly_b, ("13104", 2): poly_def}
    crosswalk = [
        CrosswalkRecord(
            "13104",
            "新宿区",
            0,
            "13104001001",
            "テスト1丁目",
            "テスト1丁目",
            "1600001",
            "tier1_exact",
            "exact_normal",
            "",
        ),
        CrosswalkRecord(
            "13104",
            "新宿区",
            1,
            "13104002001",
            "テスト2丁目",
            "テスト2丁目",
            "1600002",
            "tier1_exact",
            "exact_normal",
            "",
        ),
        CrosswalkRecord(
            "13104",
            "新宿区",
            2,
            "13104003001",
            "保留町",
            "保留町",
            "",
            "banchi_split_unresolvable",
            "banchi_split",
            "1600003;1600004",
        ),
    ]
    postal_status = [
        PostalStatusRecord(
            "13104", "新宿区", "1600001", "テスト1丁目", "normal", "", 1, "tier1_exact", "matched"
        ),
        PostalStatusRecord(
            "13104", "新宿区", "1600002", "テスト2丁目", "normal", "", 1, "tier1_exact", "matched"
        ),
    ]

    areas_by_key = {
        ("13104", "1600001"): {
            "geom": poly_a,
            "ward_name": "新宿区",
            "postal_town": "テスト1丁目",
            "match_method": "tier1_exact",
            "geometry_method": "direct",
            "confidence_level": "high",
            "reference_point_count": 0,
            "source_area_count": 1,
        },
        ("13104", "1600002"): {
            "geom": poly_b,
            "ward_name": "新宿区",
            "postal_town": "テスト2丁目",
            "match_method": "tier1_exact",
            "geometry_method": "direct",
            "confidence_level": "high",
            "reference_point_count": 0,
            "source_area_count": 1,
        },
    }
    merged_geoms = {("13104", "1600001"): poly_a, ("13104", "1600002"): poly_b}
    census_cw, postal_stats, pop_summary = build_census_allocation(
        estat_features=feats,
        crosswalk=crosswalk,
        geometries=geometries,
        split_pieces=[],
        census_year=2020,
        postal_version="2026.12",
        dataset_version="v2026.12",
        merged_area_geoms=merged_geoms,
    )
    sources = load_sources_config()

    dist1 = tmp_path / "dist1"
    dist2 = tmp_path / "dist2"
    export_distribution(
        areas_by_key=areas_by_key,
        postal_stats=postal_stats,
        census_crosswalk=census_cw,
        population_summary=pop_summary,
        crosswalk=crosswalk,
        postal_status=postal_status,
        deferred_records=[(crosswalk[2], poly_def)],
        out_dir=dist1,
        dataset_version="v2026.12",
        postal_version="2026.12",
        sources_config=sources,
        row_group_size=2048,
        run_benchmark=True,
    )
    export_distribution(
        areas_by_key=areas_by_key,
        postal_stats=postal_stats,
        census_crosswalk=census_cw,
        population_summary=pop_summary,
        crosswalk=crosswalk,
        postal_status=postal_status,
        deferred_records=[(crosswalk[2], poly_def)],
        out_dir=dist2,
        dataset_version="v2026.12",
        postal_version="2026.12",
        sources_config=sources,
        row_group_size=2048,
        run_benchmark=False,
    )

    # 1. GeoParquet 1.1 metadata validation
    pf = pq.ParquetFile(dist1 / "japan_postal_areas.parquet")
    geo_meta = json.loads(pf.schema_arrow.metadata[b"geo"].decode("utf-8"))
    assert geo_meta["version"] == "1.1.0"
    assert geo_meta["primary_column"] == "geometry"
    geom_col = geo_meta["columns"]["geometry"]
    assert geom_col["encoding"] == "WKB"
    assert geom_col["geometry_types"] == ["MultiPolygon"]
    assert geom_col["crs"]["id"] == {"authority": "OGC", "code": "CRS84"}
    assert "bbox" in geom_col["covering"]

    # 2. Deterministic gzip GeoJSON bit-for-bit reproducibility & required viewer properties
    gz1 = (dist1 / "geojson" / "13.geojson.gz").read_bytes()
    gz2 = (dist2 / "geojson" / "13.geojson.gz").read_bytes()
    assert gz1 == gz2

    import gzip

    fc_13 = json.loads(gzip.decompress(gz1).decode("utf-8"))
    for feat in fc_13["features"]:
        assert feat["properties"]["confidence_level"] in ("high", "medium", "low")
        assert isinstance(feat["properties"]["source_area_count"], int)

    # 3. DuckDB parquet & views.sql execution
    con = duckdb.connect(":memory:")
    try:
        views_sql = (dist1 / "views.sql").read_text(encoding="utf-8")
        # Run views.sql with current working directory pointed to dist1
        con.execute(views_sql.replace("read_parquet('", f"read_parquet('{dist1.as_posix()}/"))
        rows = con.execute(
            "SELECT postal_code, population_est FROM v_postal_areas ORDER BY postal_code"
        ).fetchall()
        assert rows == [("1600001", 120.0), ("1600002", 80.0)]
        cons = con.execute(
            "SELECT municipality_code, postal_area_count, postal_population_est FROM v_population_conservation_check"
        ).fetchall()
        assert cons == [("13104", 2, 200.0)]
        cw_row = con.execute(
            f"SELECT COUNT(*) FROM read_parquet('{(dist1 / 'postal_census_crosswalk.parquet').as_posix()}')"
        ).fetchone()
        assert cw_row is not None
        cw_cnt = cw_row[0]
        assert cw_cnt == 3
    finally:
        con.close()

    # 4. metadata.json license, conservation, and overlap summary
    meta = json.loads((dist1 / "metadata.json").read_text(encoding="utf-8"))
    assert meta["license"]["author"] == "Kuretan"
    assert meta["license"]["name"] == "CC BY 4.0"
    assert meta["geometry"]["overlap_pair_count"] == 0
    assert meta["population"]["conservation_violations"] == 0
    assert len(meta["benchmark_row_groups"]) == 3

    # 5. checksums.sha256 verification
    for line in (dist1 / "checksums.sha256").read_text(encoding="utf-8").splitlines():
        expected_hex, rel_path = line.split("  ", 1)
        actual_hex = hashlib.sha256((dist1 / rel_path).read_bytes()).hexdigest()
        assert actual_hex == expected_hex


def test_get_git_commit_env_override_and_whitespace_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail_git(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("git rev-parse should not be called when JP_POSTAL_GIT_COMMIT is set")

    monkeypatch.setenv("JP_POSTAL_GIT_COMMIT", "  deadbeef1234567890  ")
    monkeypatch.setattr(exporter.subprocess, "run", _fail_git)
    assert exporter._get_git_commit() == "deadbeef1234567890"

    called = False

    class _FakeProc:
        stdout = "abc123def456\n"

    def _mock_git(*_args: object, **_kwargs: object) -> _FakeProc:
        nonlocal called
        called = True
        return _FakeProc()

    monkeypatch.setenv("JP_POSTAL_GIT_COMMIT", "   \t  ")
    monkeypatch.setattr(exporter.subprocess, "run", _mock_git)
    assert exporter._get_git_commit() == "abc123def456"
    assert called is True


def test_benchmark_row_groups_parameterizes_parquet_path_with_quotes(tmp_path: Path) -> None:
    import pyarrow as pa

    tbl = pa.table(
        {
            "postal_code": ["1000001", "1000002"],
            "bbox": [
                {"xmin": 139.70, "ymin": 35.68, "xmax": 139.71, "ymax": 35.69},
                {"xmin": 139.72, "ymin": 35.68, "xmax": 139.73, "ymax": 35.69},
            ],
        }
    )
    quoted_work_dir = tmp_path / "dir'with'quotes"
    quoted_work_dir.mkdir(parents=True)
    results = exporter.benchmark_row_groups(tbl, quoted_work_dir, sizes=(2048,))
    assert len(results) == 1
    assert results[0]["bbox_filtered_rows"] >= 0
