"""Tests for 19.0b catchall guard (S-14) and strict confidence/quality_flags separation (P-5)."""

from __future__ import annotations

import json
from pathlib import Path

from shapely.geometry import Polygon

from jp_postal_polygons.cli import _derive_confidence_level
from jp_postal_polygons.config import load_sources_config
from jp_postal_polygons.exporter import export_distribution
from jp_postal_polygons.match import CrosswalkRecord
from jp_postal_polygons.normalize import ParsedPostalRow
from jp_postal_polygons.population import PostalAreaStats
from jp_postal_polygons.split_banchi import (
    SplitRuleSpec,
    _build_unresolved_non_catchall_siblings,
    _OazaPoint,
    _resolve_oaza_points_for_feature,
)


def _make_postal_row(
    *,
    muni: str,
    postcode: str,
    town_raw: str,
    base_town_norm: str,
    category: str = "banchi_split",
    paren_detail: str = "",
    is_other_catchall: bool = False,
) -> ParsedPostalRow:
    return ParsedPostalRow(
        municipality=muni,
        postcode=postcode,
        pref_name="テスト県",
        city_name="テスト町",
        town_raw=town_raw,
        multi_postcode_flag=True,
        category=category,
        base_town_norm=base_town_norm,
        expanded_towns_norm=(base_town_norm,),
        paren_detail=paren_detail,
        is_other_catchall=is_other_catchall,
    )


def test_19b_catchall_suppressed_when_non_catchall_sibling_unresolved() -> None:
    """Nakanojo 3770434/3770543 pattern: 19.0b catchall must be suppressed when sibling is unresolved."""
    muni = "10421"
    postal_rows = [
        _make_postal_row(
            muni=muni,
            postcode="3770543",
            town_raw="山田（寺社原、細尾）",
            base_town_norm="山田",
            paren_detail="寺社原、細尾",
            is_other_catchall=False,
        ),
        _make_postal_row(
            muni=muni,
            postcode="3770434",
            town_raw="山田（その他）",
            base_town_norm="山田",
            paren_detail="その他",
            is_other_catchall=True,
        ),
    ]
    crosswalk = [
        CrosswalkRecord(
            municipality=muni,
            ward_name="吾妻郡中之条町",
            source_row=0,
            key_code="10421006001",
            s_name="大字山田",
            s_name_norm="大字山田",
            postcode="",
            match_tier="banchi_split_deferred",
            match_rule="banchi_split",
            conflict_postcodes="3770434;3770543",
        )
    ]
    unresolved_by_town = _build_unresolved_non_catchall_siblings(crosswalk, postal_rows)
    assert unresolved_by_town[(muni, "山田")] == {"3770543"}

    rule = SplitRuleSpec(
        municipality=muni,
        ward_name="吾妻郡中之条町",
        town_norm="大字山田",
        explicit_rules=(),
        catchall_postcode="3770434",
        fallback_postcode="3770434",
        koaza_rules=(),
    )
    feat_geom = Polygon([(138.78, 36.58), (138.80, 36.58), (138.80, 36.60), (138.78, 36.60)])
    oaza_pts = [_OazaPoint(muni, "大字山田", "大字山田", 138.79, 36.59)]

    pts = _resolve_oaza_points_for_feature(
        rec=crosswalk[0],
        feat_geom=feat_geom,
        eff_town="大字山田",
        oaza_points=oaza_pts,
        rule=rule,
        muni_postal_rows=postal_rows,
        ward_name="吾妻郡中之条町",
        unresolved_non_catchall_siblings=unresolved_by_town[(muni, "山田")],
    )
    assert pts == []


def test_19b_catchall_preserved_when_all_siblings_independently_resolved() -> None:
    """Pattern C-1: if sibling (沢田) is already resolved, 19.0b catchall (その他) is preserved."""
    muni = "03209"
    postal_rows = [
        _make_postal_row(
            muni=muni,
            postcode="0210005",
            town_raw="中里（沢田）",
            base_town_norm="中里",
            paren_detail="沢田",
            is_other_catchall=False,
        ),
        _make_postal_row(
            muni=muni,
            postcode="0210002",
            town_raw="中里（その他）",
            base_town_norm="中里",
            paren_detail="その他",
            is_other_catchall=True,
        ),
    ]
    crosswalk = [
        CrosswalkRecord(
            municipality=muni,
            ward_name="一関市",
            source_row=0,
            key_code="03209001",
            s_name="中里字沢田",
            s_name_norm="中里字沢田",
            postcode="0210005",
            match_tier="tier1_exact",
            match_rule="exact_normal",
            conflict_postcodes="",
        ),
        CrosswalkRecord(
            municipality=muni,
            ward_name="一関市",
            source_row=1,
            key_code="03209002",
            s_name="中里",
            s_name_norm="中里",
            postcode="",
            match_tier="banchi_split_deferred",
            match_rule="banchi_split",
            conflict_postcodes="0210002;0210005",
        ),
    ]
    unresolved_by_town = _build_unresolved_non_catchall_siblings(crosswalk, postal_rows)
    assert unresolved_by_town.get((muni, "中里"), set()) == set()

    rule = SplitRuleSpec(
        municipality=muni,
        ward_name="一関市",
        town_norm="中里",
        explicit_rules=(),
        catchall_postcode="0210002",
        fallback_postcode="0210002",
        koaza_rules=(),
    )
    feat_geom = Polygon([(141.10, 38.90), (141.12, 38.90), (141.12, 38.92), (141.10, 38.92)])
    oaza_pts = [_OazaPoint(muni, "中里", "中里", 141.11, 38.91)]

    pts = _resolve_oaza_points_for_feature(
        rec=crosswalk[1],
        feat_geom=feat_geom,
        eff_town="中里",
        oaza_points=oaza_pts,
        rule=rule,
        muni_postal_rows=postal_rows,
        ward_name="一関市",
        unresolved_non_catchall_siblings=unresolved_by_town.get((muni, "中里"), set()),
    )
    assert len(pts) == 1
    assert pts[0].postcode == "0210002"


def test_derive_confidence_level_strict_rules() -> None:
    """Verify weakest-evidence precedence and high allowlist in _derive_confidence_level."""
    assert _derive_confidence_level("tier1_exact", set()) == "high"
    assert _derive_confidence_level("tier0_override;tier2_chome_expand", set()) == "high"

    # 4 chome exact + 5 chome deferred -> medium (not high, not low)
    assert (
        _derive_confidence_level("tier1_exact", set(), is_partial=True, has_deferred_conflict=True)
        == "medium"
    )

    # Pattern B: mlit_single_postcode with unmapped territorial sibling -> low
    assert (
        _derive_confidence_level(
            "split_voronoi",
            {"mlit_single_postcode"},
            is_partial=True,
            has_unmapped_sibling_on_single=True,
        )
        == "low"
    )

    # Pattern C-3: standalone koaza with municipal remainder risk -> low
    assert (
        _derive_confidence_level(
            "split_voronoi",
            {"mlit_single_postcode"},
            is_partial=True,
            has_standalone_koaza_remainder_risk=True,
        )
        == "low"
    )

    # Mixed spatial + remainder aggregate -> low (weakest evidence wins)
    assert (
        _derive_confidence_level(
            "split_voronoi;tier3_remainder",
            {"voronoi"},
        )
        == "low"
    )


def test_exporter_merges_area_and_stats_quality_flags(tmp_path: Path) -> None:
    """export_distribution unions area.quality_flags and stats.quality_flags into GeoJSON."""
    poly = Polygon([(139.70, 35.68), (139.71, 35.68), (139.71, 35.69), (139.70, 35.69)])
    areas_by_key = {
        ("13101", "1000001"): {
            "geom": poly,
            "ward_name": "千代田区",
            "postal_town": "千代田",
            "is_partial": True,
            "match_method": "tier1_exact",
            "geometry_method": "direct",
            "confidence_level": "medium",
            "quality_flags": "deferred_conflict_present;partial_coverage",
            "reference_point_count": 0,
            "source_area_count": 1,
        }
    }
    postal_stats = {
        ("13101", "1000001"): PostalAreaStats(
            municipality_code="13101",
            postal_code="1000001",
            area_m2=1000.0,
            centroid_lon=139.705,
            centroid_lat=35.685,
            repr_lon=139.705,
            repr_lat=35.685,
            population_est=100.0,
            households_est=50.0,
            population_density_km2=100000.0,
            household_density_km2=50000.0,
            allocation_method="direct_sum",
            geometry_method="direct",
            quality_flags="census_confidential_null",
            source_area_count=1,
        )
    }

    export_distribution(
        areas_by_key=areas_by_key,
        postal_stats=postal_stats,
        census_crosswalk=[],
        population_summary={},
        crosswalk=[],
        postal_status=[],
        deferred_records=[],
        out_dir=tmp_path,
        dataset_version="vtest",
        postal_version="2026-01",
        sources_config=load_sources_config(),
        run_benchmark=False,
    )

    gj_path = tmp_path / "geojson" / "13.geojson.gz"
    import gzip

    data = json.loads(gzip.decompress(gj_path.read_bytes()).decode("utf-8"))
    props = data["features"][0]["properties"]
    assert (
        props["quality_flags"]
        == "census_confidential_null;deferred_conflict_present;partial_coverage"
    )
    assert props["confidence_level"] == "medium"
    assert props["is_partial"] is True
