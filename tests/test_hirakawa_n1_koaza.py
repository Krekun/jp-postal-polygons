"""Tests for A4 (M-19): multi_town_flag and Hirakawa (02210) 4-parent N:1 koaza aggregation."""

from __future__ import annotations

from shapely.geometry import box

from jp_postal_polygons.match import (
    EstatFeatureMeta,
    quarantine_suspicious_remainders,
    run_matching,
)
from jp_postal_polygons.normalize import ParsedPostalRow, normalize_text, parse_postal_row
from jp_postal_polygons.population import build_census_allocation


def _raw_row(
    muni: str,
    postcode: str,
    town: str,
    *,
    city: str = "平川市",
    multi_postcode: str = "0",
    multi_town: str = "1",
) -> ParsedPostalRow:
    return parse_postal_row(
        [
            muni,
            postcode[:3],
            postcode,
            "",
            "",
            "",
            "青森県",
            city,
            town,
            multi_postcode,
            "1",
            "0",
            multi_town,
            "0",
            "0",
        ]
    )


def _feat(
    muni: str,
    source_row: int,
    key_code: str,
    s_name: str,
    *,
    jinko: int = 100,
    setai: int = 40,
) -> EstatFeatureMeta:
    return EstatFeatureMeta(
        municipality=muni,
        source_row=source_row,
        key_code=key_code,
        s_name=s_name,
        s_name_norm=normalize_text(s_name),
        is_water_or_empty=False,
        jinko=jinko,
        setai=setai,
    )


def test_parse_postal_row_extracts_multi_town_flag() -> None:
    r_true = _raw_row("02210", "0360131", "広船山下", multi_town="1")
    r_false = _raw_row("02210", "0360131", "広船山下", multi_town="0")
    assert r_true.multi_town_flag is True
    assert r_true.multi_postcode_flag is False
    assert r_false.multi_town_flag is False


def test_hirakawa_n1_koaza_aggregation_positive_and_population_conservation() -> None:
    postal_rows = [
        _raw_row("02210", "0360100", "以下に掲載がない場合", multi_town="0"),
        # 広船 (0360131) - 3 rows
        _raw_row("02210", "0360131", "広船広沢"),
        _raw_row("02210", "0360131", "広船福田"),
        _raw_row("02210", "0360131", "広船山下"),
        # 小国 (0360171) - 2 rows
        _raw_row("02210", "0360171", "小国川辺"),
        _raw_row("02210", "0360171", "小国山下"),
        # 葛川 (0360172) - 2 rows
        _raw_row("02210", "0360172", "葛川折戸"),
        _raw_row("02210", "0360172", "葛川家岸"),
        # 切明 (0360173) - 2 rows
        _raw_row("02210", "0360173", "切明坂本"),
        _raw_row("02210", "0360173", "切明山下"),
        # Unrelated unmatched postal row so M-12 quarantine stays active for remaining oaza
        _raw_row("02210", "0380102", "碇ケ関古懸安田"),
    ]
    feats = [
        _feat("02210", 0, "022100420", "大字広船", jinko=736, setai=190),
        _feat("02210", 1, "022100370", "大字小国", jinko=124, setai=42),
        _feat("02210", 2, "022100400", "大字葛川", jinko=152, setai=61),
        _feat("02210", 3, "022100390", "大字切明", jinko=116, setai=52),
        _feat("02210", 4, "022100490", "大字古懸", jinko=50, setai=20),
    ]
    geoms = {
        ("02210", i): box(140.5 + i * 0.02, 40.5, 140.51 + i * 0.02, 40.51)
        for i in range(len(feats))
    }
    cw, ps = run_matching(
        feats,
        postal_rows,
        overrides={},
        wards={"02210": "平川市"},
        feature_mlit_postcodes={("02210", i): set() for i in range(4)},
    )
    cw, _ = quarantine_suspicious_remainders(cw, postal_rows, ps)

    # Exactly 1 crosswalk record per key_code (no N-row duplication)
    assert len(cw) == len(feats)
    by_kc = {r.key_code: r for r in cw}
    assert by_kc["022100420"].postcode == "0360131"
    assert by_kc["022100370"].postcode == "0360171"
    assert by_kc["022100400"].postcode == "0360172"
    assert by_kc["022100390"].postcode == "0360173"
    for kc in ("022100420", "022100370", "022100400", "022100390"):
        assert by_kc[kc].match_tier == "tier2_oaza_parent"
        assert by_kc[kc].match_rule.startswith("hirakawa_n1_koaza_parent:")

    # Unrelated oaza stays quarantined (zero tier3_remainder leak)
    assert by_kc["022100490"].match_tier == "unresolved_remainder"
    assert not any(r.match_tier == "tier3_remainder" for r in cw)

    # All constituent koaza postal rows for the 4 postcodes are matched
    by_pc = {
        pc: [r for r in ps if r.postcode == pc]
        for pc in ("0360131", "0360171", "0360172", "0360173")
    }
    for _pc, rows in by_pc.items():
        assert len(rows) >= 2
        assert all(r.status == "matched" and r.matched_polygon_count == 1 for r in rows)

    # Population conservation: each parent feature's population allocated exactly once
    _, stats, pop_sum = build_census_allocation(
        estat_features=feats,
        crosswalk=cw,
        geometries=geoms,
        split_pieces=[],
        census_year=2020,
        postal_version="2026.12",
        dataset_version="test",
    )
    assert pop_sum["conservation_violations"] == 0
    assert pop_sum["remainder_leaked_population"] == 0.0
    pop_by_pc = {s.postal_code: s.population_est for s in stats.values()}
    assert pop_by_pc["0360131"] == 736.0
    assert pop_by_pc["0360171"] == 124.0
    assert pop_by_pc["0360172"] == 152.0
    assert pop_by_pc["0360173"] == 116.0


def test_hirakawa_n1_koaza_rejects_mismatched_koaza_prefix() -> None:
    """Negative: adding a koaza with a different parent name aborts aggregation."""
    postal_rows = [
        _raw_row("02210", "0360100", "以下に掲載がない場合", multi_town="0"),
        _raw_row("02210", "0360131", "広船広沢"),
        _raw_row("02210", "0360131", "広船福田"),
        _raw_row("02210", "0360131", "別大字小字"),
    ]
    feats = [_feat("02210", 0, "022100420", "大字広船")]
    cw, ps = run_matching(feats, postal_rows, overrides={}, wards={"02210": "平川市"})
    assert cw[0].match_tier == "tier3_remainder"
    assert all(r.status == "unmatched" for r in ps if r.postcode == "0360131")


def test_hirakawa_n1_koaza_rejects_multi_town_flag_false() -> None:
    """Negative: flipping multi_town_flag to False on even one row aborts aggregation."""
    postal_rows = [
        _raw_row("02210", "0360100", "以下に掲載がない場合", multi_town="0"),
        _raw_row("02210", "0360131", "広船広沢", multi_town="1"),
        _raw_row("02210", "0360131", "広船福田", multi_town="0"),
    ]
    feats = [_feat("02210", 0, "022100420", "大字広船")]
    cw, _ = run_matching(feats, postal_rows, overrides={}, wards={"02210": "平川市"})
    assert cw[0].match_tier == "tier3_remainder"


def test_hirakawa_n1_koaza_rejects_sibling_postcode() -> None:
    """Negative: presence of a sibling postcode under the same parent aborts aggregation."""
    postal_rows = [
        _raw_row("02210", "0360100", "以下に掲載がない場合", multi_town="0"),
        _raw_row("02210", "0360131", "広船広沢"),
        _raw_row("02210", "0360131", "広船福田"),
        _raw_row("02210", "0360199", "広船新町", multi_town="0"),
    ]
    feats = [_feat("02210", 0, "022100420", "大字広船")]
    cw, _ = run_matching(feats, postal_rows, overrides={}, wards={"02210": "平川市"})
    assert cw[0].match_tier == "tier3_remainder"


def test_hirakawa_n1_koaza_rejects_foreign_mlit_point() -> None:
    """Negative: foreign postcode MLIT point inside parent polygon aborts aggregation."""
    postal_rows = [
        _raw_row("02210", "0360100", "以下に掲載がない場合", multi_town="0"),
        _raw_row("02210", "0360131", "広船広沢"),
        _raw_row("02210", "0360131", "広船福田"),
    ]
    feats = [_feat("02210", 0, "022100420", "大字広船")]
    cw, _ = run_matching(
        feats,
        postal_rows,
        overrides={},
        wards={"02210": "平川市"},
        feature_mlit_postcodes={("02210", 0): {"0360199"}},
    )
    assert cw[0].match_tier == "tier3_remainder"
