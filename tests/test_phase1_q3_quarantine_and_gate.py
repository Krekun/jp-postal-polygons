"""Tests for Step Q3 suspicious remainder quarantine, postcode_candidates, is_partial, and Quality Gate."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import duckdb
import pyarrow.parquet as pq
import pytest
from shapely.geometry import Polygon

from jp_postal_polygons.config import load_sources_config
from jp_postal_polygons.exporter import evaluate_quality_gate, export_distribution
from jp_postal_polygons.match import (
    CrosswalkRecord,
    EstatFeatureMeta,
    PostalStatusRecord,
    build_postal_status_records,
    quarantine_suspicious_remainders,
    run_matching,
)
from jp_postal_polygons.normalize import parse_postal_row
from jp_postal_polygons.population import build_census_allocation
from jp_postal_polygons.split_banchi import run_split_banchi


def _prow(muni: str, postcode: str, city: str, town: str):
    return parse_postal_row(
        [muni, postcode[:3], postcode, "", "", "", "", city, town, "0", "0", "0", "0", "0", "0"]
    )


def test_quarantine_suspicious_remainders_preserves_benign_and_ichien() -> None:
    postal_rows = [
        # 04213 栗原市: has unmatched normal town 未収録町 -> tier3_remainder MUST be quarantined
        _prow("04213", "9872200", "栗原市", "以下に掲載がない場合"),
        _prow("04213", "9872201", "栗原市", "既知町"),
        _prow("04213", "9872299", "栗原市", "未収録町"),
        # 13101 千代田区: all non-building towns matched -> benign tier3_remainder MUST stay
        _prow("13101", "1000000", "千代田区", "以下に掲載がない場合"),
        _prow("13101", "1000001", "千代田区", "千代田"),
        # 20409 平谷村: single ○○村一円 -> MUST stay tier3_remainder
        _prow("20409", "3950601", "平谷村", "平谷村一円"),
    ]
    feats = [
        EstatFeatureMeta("04213", 0, "04213001", "既知町", "既知町", False),
        EstatFeatureMeta("04213", 1, "04213002", "謎小字", "謎小字", False),
        EstatFeatureMeta("13101", 0, "13101001", "千代田", "千代田", False),
        EstatFeatureMeta("13101", 1, "13101002", "皇居外周", "皇居外周", False),
        EstatFeatureMeta("20409", 0, "20409001", "", "", False),
    ]
    wards = {"04213": "栗原市", "13101": "千代田区", "20409": "平谷村"}
    cw, ps = run_matching(feats, postal_rows, overrides={}, wards=wards)
    cw_q, q_stats = quarantine_suspicious_remainders(cw, postal_rows, ps)

    assert q_stats == {"quarantined_features": 1, "quarantined_municipalities": 1}
    by_kc = {r.key_code: r for r in cw_q}
    assert by_kc["04213002"].match_tier == "unresolved_remainder"
    assert by_kc["04213002"].postcode == ""
    assert by_kc["04213002"].conflict_postcodes == "9872200"
    assert by_kc["13101002"].match_tier == "tier3_remainder"
    assert by_kc["13101002"].postcode == "1000000"
    assert by_kc["20409001"].match_tier == "tier3_remainder"
    assert by_kc["20409001"].postcode == "3950601"

    ps_after = build_postal_status_records(cw_q, postal_rows, wards=wards)
    ps_map = {(r.municipality, r.postcode): r for r in ps_after}
    assert ps_map[("04213", "9872200")].matched_polygon_count == 0
    assert ps_map[("13101", "1000000")].matched_polygon_count == 1


def test_export_candidates_is_partial_deferred_geojson_and_quality_gate(tmp_path: Path) -> None:
    p1 = Polygon([(141.00, 38.70), (141.01, 38.70), (141.01, 38.71), (141.00, 38.71)])
    p_quar = Polygon([(141.02, 38.70), (141.03, 38.70), (141.03, 38.71), (141.02, 38.71)])
    p_touri = Polygon([(135.75, 35.00), (135.76, 35.00), (135.76, 35.01), (135.75, 35.01)])

    feats = [
        EstatFeatureMeta(
            "04213",
            0,
            "04213001",
            "大字栗原",
            "大字栗原",
            False,
            source_municipality="04213",
            jinko=100,
            setai=40,
            kigo_e="",
        ),
        EstatFeatureMeta(
            "04213",
            1,
            "04213002",
            "謎小字",
            "謎小字",
            False,
            source_municipality="04213",
            jinko=55,
            setai=22,
            kigo_e="",
        ),
        EstatFeatureMeta(
            "26106",
            0,
            "26106001",
            "材木町",
            "材木町",
            False,
            source_municipality="26106",
            jinko=30,
            setai=15,
            kigo_e="",
        ),
    ]
    geometries = {("04213", 0): p1, ("04213", 1): p_quar, ("26106", 0): p_touri}
    crosswalk = [
        CrosswalkRecord(
            "04213",
            "栗原市",
            0,
            "04213001",
            "大字栗原",
            "大字栗原",
            "9872201",
            "tier1_exact",
            "exact_normal",
            "",
        ),
        CrosswalkRecord(
            "04213",
            "栗原市",
            1,
            "04213002",
            "謎小字",
            "謎小字",
            "",
            "unresolved_remainder",
            "quarantined_suspicious_remainder",
            "9872200",
        ),
        CrosswalkRecord(
            "26106",
            "京都市下京区",
            0,
            "26106001",
            "材木町",
            "材木町",
            "",
            "homonym_touri_deferred",
            "homonym_touri",
            "6008016",
        ),
    ]
    postal_status = [
        PostalStatusRecord(
            "04213",
            "栗原市",
            "9872200",
            "以下に掲載がない場合",
            "remainder",
            "",
            0,
            "",
            "unmatched",
        ),
        PostalStatusRecord(
            "04213", "栗原市", "9872201", "栗原", "normal", "", 1, "tier1_exact", "matched"
        ),
        PostalStatusRecord(
            "04213", "栗原市", "9872202", "栗原新田", "normal", "", 0, "", "unmatched"
        ),
        PostalStatusRecord(
            "26106",
            "京都市下京区",
            "6008016",
            "材木町（木屋町通松原下る）",
            "homonym_touri",
            "木屋町通松原下る",
            0,
            "",
            "homonym_touri_deferred",
        ),
    ]
    areas_by_key = {
        ("04213", "9872201"): {
            "geom": p1,
            "ward_name": "栗原市",
            "postal_town": "栗原",
            "is_partial": True,
            "match_method": "tier1_exact",
            "geometry_method": "direct",
            "confidence_level": "high",
            "reference_point_count": 0,
            "source_area_count": 1,
        }
    }
    census_cw, postal_stats, pop_summary = build_census_allocation(
        estat_features=feats,
        crosswalk=crosswalk,
        geometries=geometries,
        split_pieces=[],
        census_year=2020,
        postal_version="2026.12",
        dataset_version="v2026.12",
        merged_area_geoms={("04213", "9872201"): p1},
        leaked_remainder_munis={"04213"},
    )
    assert pop_summary["remainder_leaked_population"] == 0.0
    assert pop_summary["quarantined_remainder_features"] == 1
    assert pop_summary["quarantined_remainder_population"] == 55.0
    assert pop_summary["unallocated_population_by_reason"]["unresolved_remainder"] == 55.0
    assert pop_summary["quarantined_population_by_pref"]["04"] == 55.0

    dist_dir = tmp_path / "dist_ok"
    res = export_distribution(
        areas_by_key=areas_by_key,
        postal_stats=postal_stats,
        census_crosswalk=census_cw,
        population_summary=pop_summary,
        crosswalk=crosswalk,
        postal_status=postal_status,
        deferred_records=[(crosswalk[1], p_quar), (crosswalk[2], p_touri)],
        out_dir=dist_dir,
        dataset_version="v2026.12",
        postal_version="2026.12",
        sources_config=load_sources_config(),
        row_group_size=2048,
        region_id="custom",
        expected_municipalities=["04213", "26106"],
        enforce_quality_gate=True,
    )
    assert res["quality_gate"]["passed"] is True

    areas_tbl = pq.read_table(dist_dir / "japan_postal_areas.parquet")
    assert areas_tbl["is_partial"].to_pylist() == [True]

    cand_tbl = pq.read_table(dist_dir / "postcode_candidates.parquet")
    rels = set(cand_tbl["relation_type"].to_pylist())
    assert {"quarantined_remainder", "street_condition", "within_parent"}.issubset(rels)

    gz_04 = json.loads(
        gzip.decompress((dist_dir / "deferred_geojson" / "04.geojson.gz").read_bytes()).decode(
            "utf-8"
        )
    )
    assert gz_04["features"][0]["properties"]["match_tier"] == "unresolved_remainder"

    con = duckdb.connect(":memory:")
    try:
        views_sql = (dist_dir / "views.sql").read_text(encoding="utf-8")
        con.execute(views_sql.replace("read_parquet('", f"read_parquet('{dist_dir.as_posix()}/"))
        unalloc = con.execute(
            "SELECT unallocated_reason, census_rows FROM v_unallocated_population_by_reason ORDER BY unallocated_reason"
        ).fetchall()
        assert ("homonym_touri_deferred", 1) in unalloc
        assert ("unresolved_remainder", 1) in unalloc
        cand_row = con.execute("SELECT COUNT(*) FROM v_postcode_candidates").fetchone()
        assert cand_row is not None
        cand_cnt = cand_row[0]
        assert cand_cnt == cand_tbl.num_rows
    finally:
        con.close()

    # Negative check: enforce_quality_gate must raise RuntimeError when regional check fails
    with pytest.raises(RuntimeError, match="Quality gate failed"):
        export_distribution(
            areas_by_key=areas_by_key,
            postal_stats=postal_stats,
            census_crosswalk=census_cw,
            population_summary=pop_summary,
            crosswalk=crosswalk,
            postal_status=postal_status,
            deferred_records=[(crosswalk[1], p_quar), (crosswalk[2], p_touri)],
            out_dir=tmp_path / "dist_fail",
            dataset_version="v2026.12",
            postal_version="2026.12",
            sources_config=load_sources_config(),
            row_group_size=2048,
            region_id="tokyo23",
            expected_municipalities=["04213", "26106"],
            enforce_quality_gate=True,
        )


def test_quality_gate_allows_cross_muni_overlaps_but_blocks_same_muni_overlaps() -> None:
    p1 = Polygon([(141.00, 38.70), (141.01, 38.70), (141.01, 38.71), (141.00, 38.71)])
    p2 = Polygon([(141.005, 38.70), (141.015, 38.70), (141.015, 38.71), (141.005, 38.71)])

    import pyarrow as pa

    areas_tbl = pa.table({"municipality_code": ["04213", "04214"]})
    deferred_tbl = pa.table({"municipality": pa.array([], type=pa.string())})
    postal_status = [
        PostalStatusRecord(
            "04213", "栗原市", "9872201", "栗原", "normal", "", 1, "tier1_exact", "matched"
        ),
        PostalStatusRecord(
            "04214", "登米市", "9870511", "迫町", "normal", "", 1, "tier1_exact", "matched"
        ),
    ]

    gate_cross_only = evaluate_quality_gate(
        region_id="custom",
        areas_table=areas_tbl,
        deferred_table=deferred_tbl,
        postal_status=postal_status,
        overlap_result={
            "checked_count": 2,
            "overlap_pair_count": 5,
            "cross_municipality_overlap_pair_count": 5,
            "same_municipality_overlap_pair_count": 0,
        },
        population_summary={
            "conservation_violations": 0,
            "kigo_e_anomalies": 0,
            "remainder_leaked_population": 0.0,
        },
        overall_metrics={
            "geometry": {"invalid_features": 0},
            "remainder_leaked_features": 0,
            "postal_resolvable_coverage_pct": 95.0,
        },
        expected_municipalities=["04213", "04214"],
    )
    assert gate_cross_only["passed"] is True
    assert gate_cross_only["checks"]["same_muni_overlap_zero"]["passed"] is True
    assert gate_cross_only["checks"]["same_muni_overlap_zero"]["actual"] == 0

    gate_same_muni = evaluate_quality_gate(
        region_id="custom",
        areas_table=areas_tbl,
        deferred_table=deferred_tbl,
        postal_status=postal_status,
        overlap_result={
            "checked_count": 2,
            "overlap_pair_count": 6,
            "cross_municipality_overlap_pair_count": 5,
            "same_municipality_overlap_pair_count": 1,
        },
        population_summary={
            "conservation_violations": 0,
            "kigo_e_anomalies": 0,
            "remainder_leaked_population": 0.0,
        },
        overall_metrics={
            "geometry": {"invalid_features": 0},
            "remainder_leaked_features": 0,
            "postal_resolvable_coverage_pct": 95.0,
        },
        expected_municipalities=["04213", "04214"],
    )
    assert gate_same_muni["passed"] is False
    assert gate_same_muni["checks"]["same_muni_overlap_zero"]["passed"] is False
    assert gate_same_muni["checks"]["same_muni_overlap_zero"]["actual"] == 1
    assert p1.intersects(p2)


def test_run_split_banchi_preserves_unresolved_remainder_in_deferred_geojson(
    tmp_path: Path,
) -> None:
    p_split = Polygon([(141.00, 38.70), (141.01, 38.70), (141.01, 38.71), (141.00, 38.71)])
    p_quar = Polygon([(141.02, 38.70), (141.03, 38.70), (141.03, 38.71), (141.02, 38.71)])
    crosswalk = [
        CrosswalkRecord(
            municipality="04213",
            ward_name="栗原市",
            source_row=0,
            key_code="04213001",
            s_name="栗原一丁目",
            s_name_norm="栗原1丁目",
            postcode="",
            match_tier="banchi_split_deferred",
            match_rule="banchi_conflict",
            conflict_postcodes="9872201;9872202",
        ),
        CrosswalkRecord(
            municipality="04213",
            ward_name="栗原市",
            source_row=1,
            key_code="04213002",
            s_name="謎小字",
            s_name_norm="謎小字",
            postcode="",
            match_tier="unresolved_remainder",
            match_rule="quarantined_suspicious_remainder",
            conflict_postcodes="9872200",
        ),
    ]
    postal_rows = [
        _prow("04213", "9872200", "栗原市", "以下に掲載がない場合"),
        _prow("04213", "9872201", "栗原市", "栗原（１丁目１〜５番）"),
        _prow("04213", "9872202", "栗原市", "栗原（１丁目６〜１０番）"),
    ]
    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    run_split_banchi(
        crosswalk=crosswalk,
        geometries={("04213", 0): p_split, ("04213", 1): p_quar},
        postal_rows=postal_rows,
        raw_dir=tmp_path / "raw",
        out_dir=out_dir,
        ward_names={"04213": "栗原市"},
    )
    deferred_fc = json.loads((out_dir / "deferred_areas.geojson").read_text(encoding="utf-8"))
    by_kc = {f["properties"]["key_code"]: f["properties"] for f in deferred_fc["features"]}
    assert "04213002" in by_kc
    assert by_kc["04213002"]["match_tier"] == "unresolved_remainder"
    assert by_kc["04213002"]["defer_reason"] == "unresolved_remainder"
    assert by_kc["04213002"]["conflict_postcodes"] == "9872200"
    assert by_kc["04213001"]["match_tier"] == "banchi_split_unresolvable"
