"""Phase 1 tests for nationwide normalization, KIGO_E population allocation, STRtree overlaps, and dep hash."""

from __future__ import annotations

import pytest
from shapely.geometry import Polygon

from jp_postal_polygons.geometry import check_overlaps_strtree, geodesic_area_m2
from jp_postal_polygons.match import CrosswalkRecord, EstatFeatureMeta, run_matching
from jp_postal_polygons.normalize import (
    is_whole_municipality_ichien,
    normalize_relaxed,
    normalize_relaxed_variants,
    normalize_text,
    parse_postal_row,
)
from jp_postal_polygons.population import build_census_allocation
from jp_postal_polygons.split_banchi import (
    ExplicitBanRule,
    MlitBlockPoint,
    SplitRuleSpec,
    compute_split_dependency_hash,
)


def test_hokkaido_jo_and_okinawa_aza_relaxed_normalization() -> None:
    # Crucial existing invariant: normalize_text("十条") must remain "十条"
    assert normalize_text("十条") == "十条"

    assert normalize_relaxed("新富一条") == "新富1条"
    assert normalize_relaxed("北十条西") == "北10条西"
    assert normalize_relaxed("東二十三条") == "東23条"
    # Non-numeral kanji before 条 must stay intact
    assert normalize_relaxed("上条") == "上条"
    assert normalize_relaxed("北条") == "北条"

    # Okinawa middle 字 variant
    assert "玉城垣花" in normalize_relaxed_variants("玉城字垣花")
    assert "平良大神" in normalize_relaxed_variants("平良字大神")

    # End-to-end Pass 2.5 matching for Hokkaido 条+丁目 and Okinawa middle 字
    postal_rows = [
        parse_postal_row(
            [
                "01204",
                "078  ",
                "0788231",
                "ホッカイドウ",
                "アサヒカワシ",
                "シントミ1ジョウ",
                "北海道",
                "旭川市",
                "新富１条",
                "0",
                "0",
                "1",
                "0",
                "0",
                "0",
            ]
        ),
        parse_postal_row(
            [
                "47215",
                "901  ",
                "9010602",
                "オキナワケン",
                "ナンジョウシ",
                "タマグスクカキノハナ",
                "沖縄県",
                "南城市",
                "玉城垣花",
                "0",
                "0",
                "0",
                "0",
                "0",
                "0",
            ]
        ),
    ]
    feats = [
        EstatFeatureMeta(
            municipality="01204",
            source_row=0,
            key_code="01204001001",
            s_name="新富一条一丁目",
            s_name_norm=normalize_text("新富一条一丁目"),
            is_water_or_empty=False,
        ),
        EstatFeatureMeta(
            municipality="47215",
            source_row=0,
            key_code="47215001001",
            s_name="玉城字垣花",
            s_name_norm=normalize_text("玉城字垣花"),
            is_water_or_empty=False,
        ),
    ]
    cw, _ = run_matching(
        feats,
        postal_rows,
        overrides={},
        wards={"01204": "旭川市", "47215": "南城市"},
    )
    by_code = {r.municipality: r for r in cw}
    assert by_code["01204"].postcode == "0788231"
    assert by_code["01204"].match_tier == "tier2_relaxed_norm"
    assert by_code["47215"].postcode == "9010602"
    assert by_code["47215"].match_tier == "tier2_relaxed_norm"


def test_ichien_remainder_vs_real_oaza_ichien() -> None:
    assert is_whole_municipality_ichien("王滝村一円", 1) is True
    assert is_whole_municipality_ichien("直島町一円", 1) is True
    assert is_whole_municipality_ichien("王滝村一円", 2) is False
    # 25443 Shiga Taga-cho has a real town named "一円" among 40 rows
    assert is_whole_municipality_ichien("一円", 40) is False
    assert is_whole_municipality_ichien("一円", 1) is False

    postal_rows = [
        parse_postal_row(
            [
                "20429",
                "397  ",
                "3970201",
                "ナガノケン",
                "キソグンオウタキムラ",
                "オウタキムライチエン",
                "長野県",
                "木曽郡王滝村",
                "王滝村一円",
                "0",
                "0",
                "0",
                "0",
                "0",
                "0",
            ]
        )
    ]
    feats = [
        EstatFeatureMeta(
            municipality="20429",
            source_row=0,
            key_code="20429001000",
            s_name="三浦",
            s_name_norm="三浦",
            is_water_or_empty=False,
        )
    ]
    cw, _ = run_matching(feats, postal_rows, overrides={}, wards={"20429": "木曽郡王滝村"})
    assert cw[0].postcode == "3970201"
    assert cw[0].match_tier == "tier3_remainder"


def test_kigo_e_aggregation_row_order_conservation_and_null_vs_zero() -> None:
    # Simulate E2 appearing BEFORE E1 in DBF row order (observed in Obihiro 01207023355)
    poly_e2 = Polygon([(140.0, 35.0), (140.001, 35.0), (140.001, 35.001), (140.0, 35.001)])
    poly_e1 = Polygon([(140.01, 35.0), (140.013, 35.0), (140.013, 35.001), (140.01, 35.001)])
    poly_zero = Polygon([(140.02, 35.0), (140.021, 35.0), (140.021, 35.001), (140.02, 35.001)])
    poly_null = Polygon([(140.03, 35.0), (140.031, 35.0), (140.031, 35.001), (140.03, 35.001)])

    feats = [
        EstatFeatureMeta(
            municipality="01207",
            source_row=0,
            key_code="01207023355",
            s_name="川西町",
            s_name_norm="川西町",
            is_water_or_empty=False,
            source_municipality="01207",
            jinko=0,
            setai=0,
            kigo_e="E2",
            kbsum=0,
        ),
        EstatFeatureMeta(
            municipality="01207",
            source_row=1,
            key_code="01207023355",
            s_name="川西町",
            s_name_norm="川西町",
            is_water_or_empty=False,
            source_municipality="01207",
            jinko=100,
            setai=40,
            kigo_e="E1",
            kbsum=5,
        ),
        EstatFeatureMeta(
            municipality="01207",
            source_row=2,
            key_code="01207099901",
            s_name="無人町",
            s_name_norm="無人町",
            is_water_or_empty=False,
            source_municipality="01207",
            jinko=0,
            setai=0,
            kigo_e="",
            kbsum=1,
        ),
        EstatFeatureMeta(
            municipality="01207",
            source_row=3,
            key_code="01207099902",
            s_name="秘匿町",
            s_name_norm="秘匿町",
            is_water_or_empty=False,
            source_municipality="01207",
            jinko=None,
            setai=None,
            kigo_e="",
            kbsum=None,
        ),
    ]
    geometries = {
        ("01207", 0): poly_e2,
        ("01207", 1): poly_e1,
        ("01207", 2): poly_zero,
        ("01207", 3): poly_null,
    }
    crosswalk = [
        CrosswalkRecord(
            "01207",
            "帯広市",
            0,
            "01207023355",
            "川西町",
            "川西町",
            "0891182",
            "tier1_exact",
            "exact_normal",
            "",
        ),
        CrosswalkRecord(
            "01207",
            "帯広市",
            1,
            "01207023355",
            "川西町",
            "川西町",
            "0891181",
            "tier1_exact",
            "exact_normal",
            "",
        ),
        CrosswalkRecord(
            "01207",
            "帯広市",
            2,
            "01207099901",
            "無人町",
            "無人町",
            "0891190",
            "tier1_exact",
            "exact_normal",
            "",
        ),
        CrosswalkRecord(
            "01207",
            "帯広市",
            3,
            "01207099902",
            "秘匿町",
            "秘匿町",
            "0891191",
            "tier1_exact",
            "exact_normal",
            "",
        ),
    ]

    census_rows, stats, summary = build_census_allocation(
        estat_features=feats,
        crosswalk=crosswalk,
        geometries=geometries,
        split_pieces=[],
        census_year=2020,
        postal_version="2026.12",
        dataset_version="v2026.12",
    )

    assert summary["kigo_e_anomalies"] == 0
    assert summary["conservation_violations"] == 0
    assert summary["multi_part_kigo_e_units"] == 1
    assert summary["total_source_population"] == pytest.approx(100.0)
    assert summary["total_allocated_population"] == pytest.approx(100.0)

    # Weights for 01207023355 must sum to 1.0 (~0.25 and ~0.75)
    kawanishi_rows = [r for r in census_rows if r.census_key == "01207023355"]
    assert len(kawanishi_rows) == 2
    assert sum(r.area_weight for r in kawanishi_rows) == pytest.approx(1.0, abs=1e-6)
    pop_a = stats[("01207", "0891181")].population_est
    pop_b = stats[("01207", "0891182")].population_est
    assert pop_a is not None and pop_b is not None
    pop_sum = pop_a + pop_b
    assert pop_sum == pytest.approx(100.0, abs=1e-5)

    # Strict distinction: real 0 vs NULL
    assert stats[("01207", "0891190")].population_est == 0.0
    assert stats[("01207", "0891191")].population_est is None
    assert stats[("01207", "0891191")].households_est is None

    # Anomaly detection if E2+ carries non-zero population
    bad_feats = list(feats)
    bad_feats[0] = EstatFeatureMeta(
        municipality="01207",
        source_row=0,
        key_code="01207023355",
        s_name="川西町",
        s_name_norm="川西町",
        is_water_or_empty=False,
        source_municipality="01207",
        jinko=50,
        setai=20,
        kigo_e="E2",
        kbsum=2,
    )
    _, _, bad_summary = build_census_allocation(
        estat_features=bad_feats,
        crosswalk=crosswalk,
        geometries=geometries,
        split_pieces=[],
        census_year=2020,
        postal_version="2026.12",
        dataset_version="v2026.12",
    )
    assert bad_summary["kigo_e_anomalies"] == 1


def test_strtree_overlap_and_split_dependency_hash() -> None:
    p1 = Polygon([(139.0, 35.0), (139.01, 35.0), (139.01, 35.01), (139.0, 35.01)])
    p2 = Polygon([(139.02, 35.0), (139.03, 35.0), (139.03, 35.01), (139.02, 35.01)])
    p3 = Polygon([(139.005, 35.0), (139.015, 35.0), (139.015, 35.01), (139.005, 35.01)])

    clean = check_overlaps_strtree([("a", p1), ("b", p2)], area_tolerance_m2=1.0)
    assert clean["overlap_pair_count"] == 0
    assert clean["total_overlap_area_m2"] == 0.0

    overlapping = check_overlaps_strtree([("a", p1), ("c", p3)], area_tolerance_m2=1.0)
    assert overlapping["overlap_pair_count"] == 1
    assert overlapping["total_overlap_area_m2"] == pytest.approx(
        geodesic_area_m2(p1.intersection(p3)), rel=1e-3
    )

    rule = SplitRuleSpec(
        municipality="13104",
        ward_name="新宿区",
        town_norm="戸山3丁目",
        explicit_rules=(ExplicitBanRule("1620052", frozenset({18, 21}), False, "18・21番"),),
        catchall_postcode="1620052",
        fallback_postcode="1620052",
    )
    pt1 = MlitBlockPoint("13104", "新宿区", "戸山3丁目", 18, "18", 139.71, 35.70, "1620052", False)
    pt2 = MlitBlockPoint(
        "13104", "新宿区", "戸山3丁目", 19, "19", 139.712, 35.702, "1690052", False
    )
    h1 = compute_split_dependency_hash(p1, rule, [pt1, pt2], "1.0.0", "itaiji", "ov")
    h2 = compute_split_dependency_hash(p1, rule, [pt2, pt1], "1.0.0", "itaiji", "ov")
    assert h1 == h2  # Order-independent deterministic sort

    pt2_moved = MlitBlockPoint(
        "13104", "新宿区", "戸山3丁目", 19, "19", 139.715, 35.702, "1690052", False
    )
    h3 = compute_split_dependency_hash(p1, rule, [pt1, pt2_moved], "1.0.0", "itaiji", "ov")
    assert h1 != h3
