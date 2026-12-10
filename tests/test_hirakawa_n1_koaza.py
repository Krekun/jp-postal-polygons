"""Tests for A4 (M-19): multi_town_flag and Hirakawa (02210) 4-parent N:1 koaza aggregation."""

from __future__ import annotations

import zipfile
from pathlib import Path

from shapely.geometry import Polygon, box

from jp_postal_polygons.cli import _compute_hirakawa_n1_mlit_postcodes
from jp_postal_polygons.config import load_sources_config
from jp_postal_polygons.crosswalk import MunicipalityCrosswalk
from jp_postal_polygons.match import (
    EstatFeatureMeta,
    quarantine_suspicious_remainders,
    run_matching,
)
from jp_postal_polygons.normalize import ParsedPostalRow, normalize_text, parse_postal_row
from jp_postal_polygons.population import build_census_allocation

_HIRAKAWA_35_KOAZA_ROWS: tuple[tuple[str, str], ...] = (
    # 広船 (0360131): 3 rows
    ("0360131", "広船広沢"),
    ("0360131", "広船福田"),
    ("0360131", "広船山下"),
    # 小国 (0360171): 5 rows
    ("0360171", "小国浅瀬石山"),
    ("0360171", "小国川辺"),
    ("0360171", "小国川原田"),
    ("0360171", "小国深沢"),
    ("0360171", "小国山下"),
    # 葛川 (0360172): 16 rows
    ("0360172", "葛川浅瀬石山"),
    ("0360172", "葛川一本木平"),
    ("0360172", "葛川大川添"),
    ("0360172", "葛川折戸"),
    ("0360172", "葛川上の平"),
    ("0360172", "葛川唐川平"),
    ("0360172", "葛川葛川沢"),
    ("0360172", "葛川葛川平"),
    ("0360172", "葛川葛川出口"),
    ("0360172", "葛川毛無森"),
    ("0360172", "葛川砂子沢"),
    ("0360172", "葛川田の沢口"),
    ("0360172", "葛川長小股"),
    ("0360172", "葛川平六沢上"),
    ("0360172", "葛川平六村下"),
    ("0360172", "葛川家岸"),
    # 切明 (0360173): 11 rows
    ("0360173", "切明浅瀬石山"),
    ("0360173", "切明上井戸"),
    ("0360173", "切明誉田邸"),
    ("0360173", "切明坂本"),
    ("0360173", "切明滝の森"),
    ("0360173", "切明滝候沢"),
    ("0360173", "切明津根川森"),
    ("0360173", "切明温川沢"),
    ("0360173", "切明温川森"),
    ("0360173", "切明螢沢"),
    ("0360173", "切明山下"),
)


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


def test_hirakawa_n1_koaza_aggregation_full_35_rows_and_m12_quarantine_preserved() -> None:
    """Positive + M-12 boundary: all 35 real rows resolve AND unrelated remainder stays quarantined
    even when the 4 A4 postcodes were the last unmatched normal postcodes in 02210."""
    assert len(_HIRAKAWA_35_KOAZA_ROWS) == 35
    postal_rows = [
        _raw_row("02210", "0360100", "以下に掲載がない場合", multi_town="0"),
        *(_raw_row("02210", pc, town) for pc, town in _HIRAKAWA_35_KOAZA_ROWS),
    ]
    feats = [
        _feat("02210", 0, "022100420", "大字広船", jinko=736, setai=190),
        _feat("02210", 1, "022100370", "大字小国", jinko=124, setai=42),
        _feat("02210", 2, "022100400", "大字葛川", jinko=152, setai=61),
        _feat("02210", 3, "022100390", "大字切明", jinko=116, setai=52),
        # Unrelated remainder feature with no matching postal row (and no other unmatched postcode)
        _feat("02210", 4, "022100490", "大字古懸", jinko=50, setai=20),
    ]
    geoms = {
        ("02210", i): box(140.5 + i * 0.02, 40.5, 140.51 + i * 0.02, 40.51)
        for i in range(len(feats))
    }

    # Baseline before A4 (fail-closed with feature_mlit_postcodes=None)
    cw_before, ps_before = run_matching(
        feats,
        postal_rows,
        overrides={},
        wards={"02210": "平川市"},
        feature_mlit_postcodes=None,
    )
    cw_before, _ = quarantine_suspicious_remainders(cw_before, postal_rows, ps_before)
    before_unrelated = next(r for r in cw_before if r.key_code == "022100490")
    assert before_unrelated.match_tier == "unresolved_remainder"

    # After A4 with verified MLIT empty containment on the 4 parent polygons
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

    # Must-fix #3: Unrelated oaza stays quarantined (M-12 NOT lifted by A4; zero tier3_remainder leak)
    after_unrelated = by_kc["022100490"]
    assert after_unrelated.key_code == before_unrelated.key_code
    assert after_unrelated.match_tier == "unresolved_remainder"
    assert not any(r.match_tier == "tier3_remainder" for r in cw)

    # Exact 3 / 5 / 16 / 11 constituent koaza rows (35 total) all matched
    expected_counts = {"0360131": 3, "0360171": 5, "0360172": 16, "0360173": 11}
    for pc, expected_n in expected_counts.items():
        rows = [r for r in ps if r.postcode == pc]
        assert len(rows) == expected_n
        assert all(r.status == "matched" and r.matched_polygon_count == 1 for r in rows)

    # Population conservation: each parent feature's population allocated exactly once;
    # unrelated feature remains unallocated (zero leaked remainder population).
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
    assert pop_by_pc == {
        "0360131": 736.0,
        "0360171": 124.0,
        "0360172": 152.0,
        "0360173": 116.0,
    }


def test_hirakawa_n1_koaza_fails_closed_without_mlit_verification() -> None:
    """Must-fix #1: None or missing feature key in feature_mlit_postcodes must defer."""
    postal_rows = [
        _raw_row("02210", "0360100", "以下に掲載がない場合", multi_town="0"),
        _raw_row("02210", "0360131", "広船広沢"),
        _raw_row("02210", "0360131", "広船福田"),
        _raw_row("02210", "0360131", "広船山下"),
    ]
    feats = [_feat("02210", 0, "022100420", "大字広船")]

    cw_none, _ = run_matching(
        feats, postal_rows, overrides={}, wards={"02210": "平川市"}, feature_mlit_postcodes=None
    )
    assert cw_none[0].match_tier == "tier3_remainder"

    cw_missing_key, _ = run_matching(
        feats, postal_rows, overrides={}, wards={"02210": "平川市"}, feature_mlit_postcodes={}
    )
    assert cw_missing_key[0].match_tier == "tier3_remainder"


def test_cli_hirakawa_mlit_postcodes_fail_closed_and_spatial_check(tmp_path: Path) -> None:
    """Must-fix #1 CLI path: missing ZIPs / empty geom omit feature key; real MLIT points populate."""
    sources = load_sources_config()
    muni_cw = MunicipalityCrosswalk(rules=())
    wards = {"02210": "平川市"}
    postal_rows = [
        _raw_row("02210", "0360100", "以下に掲載がない場合", multi_town="0"),
        _raw_row("02210", "0360131", "広船広沢"),
        _raw_row("02210", "0360131", "広船福田"),
        _raw_row("02210", "0360131", "広船山下"),
        _raw_row("02210", "0360171", "小国川辺"),
        _raw_row("02210", "0360171", "小国山下"),
        _raw_row("02210", "0360199", "別町", multi_town="0"),
    ]
    feats = [
        _feat("02210", 0, "022100420", "大字広船"),
        _feat("02210", 1, "022100370", "大字小国"),
        _feat("02210", 2, "022100400", "大字葛川"),
    ]
    geoms = {
        ("02210", 0): box(140.50, 40.50, 140.52, 40.52),
        ("02210", 1): box(140.60, 40.60, 140.62, 40.62),
        ("02210", 2): Polygon(),  # empty geometry must be omitted (fail-closed)
    }

    # Case 1: Both MLIT ZIPs missing -> no spatial index -> empty dict (all fail-closed)
    missing_res = _compute_hirakawa_n1_mlit_postcodes(
        estat_features=feats,
        geometries=geoms,
        postal_rows=postal_rows,
        wards=wards,
        sources=sources,
        muni_crosswalk=muni_cw,
        raw_dir=tmp_path,
    )
    assert missing_res == {}

    # Case 2: MLIT 19.0b ZIP present with a foreign point ("別町" -> 0360199) inside 小国 (row 1),
    #         while 広船 (row 0) has zero foreign points and 葛川 (row 2) has empty geometry.
    oaza_dir = tmp_path / sources.mlit_oaza_isj_raw_subdir
    oaza_dir.mkdir(parents=True, exist_ok=True)
    oaza_zip = oaza_dir / f"02000-{sources.mlit_oaza_isj_version}.zip"
    csv_body = (
        '"都道府県コード","都道府県名","市区町村コード","市区町村名","大字町丁目コード",'
        '"大字町丁目名","緯度","経度","原典資料コード","大字・字・丁目区分コード"\n'
        '"02","青森県","02210","平川市","022100001","別町","40.61","140.61","0","1"\n'
    ).encode("cp932")
    with zipfile.ZipFile(oaza_zip, "w") as zf:
        zf.writestr("02_2025.csv", csv_body)

    verified_res = _compute_hirakawa_n1_mlit_postcodes(
        estat_features=feats,
        geometries=geoms,
        postal_rows=postal_rows,
        wards=wards,
        sources=sources,
        muni_crosswalk=muni_cw,
        raw_dir=tmp_path,
    )
    assert verified_res is not None
    assert ("02210", 0) in verified_res and verified_res[("02210", 0)] == set()
    assert ("02210", 1) in verified_res and verified_res[("02210", 1)] == {"0360199"}
    assert ("02210", 2) not in verified_res  # empty geometry omitted -> fail-closed

    cw, _ = run_matching(
        feats,
        postal_rows,
        overrides={},
        wards=wards,
        feature_mlit_postcodes=verified_res,
    )
    by_row = {r.source_row: r for r in cw}
    assert by_row[0].postcode == "0360131"
    assert by_row[1].match_tier == "tier3_remainder"  # foreign point 0360199 rejected
    assert by_row[2].match_tier == "tier3_remainder"  # empty geom fail-closed


def test_hirakawa_n1_koaza_rejects_duplicate_key_code_multiple_source_rows() -> None:
    """Must-fix #2: multiple source_rows sharing the same key_code must be deferred."""
    postal_rows = [
        _raw_row("02210", "0360100", "以下に掲載がない場合", multi_town="0"),
        _raw_row("02210", "0360131", "広船広沢"),
        _raw_row("02210", "0360131", "広船福田"),
        _raw_row("02210", "0360131", "広船山下"),
    ]
    feats = [
        _feat("02210", 0, "022100420", "大字広船", jinko=736, setai=190),
        _feat("02210", 1, "022100420", "大字広船", jinko=0, setai=0),
    ]
    cw, _ = run_matching(
        feats,
        postal_rows,
        overrides={},
        wards={"02210": "平川市"},
        feature_mlit_postcodes={("02210", 0): set(), ("02210", 1): set()},
    )
    assert all(r.match_tier == "tier3_remainder" for r in cw)


def test_hirakawa_n1_koaza_rejects_mismatched_koaza_prefix() -> None:
    """Negative: adding a koaza with a different parent name aborts aggregation."""
    postal_rows = [
        _raw_row("02210", "0360100", "以下に掲載がない場合", multi_town="0"),
        _raw_row("02210", "0360131", "広船広沢"),
        _raw_row("02210", "0360131", "広船福田"),
        _raw_row("02210", "0360131", "別大字小字"),
    ]
    feats = [_feat("02210", 0, "022100420", "大字広船")]
    cw, ps = run_matching(
        feats,
        postal_rows,
        overrides={},
        wards={"02210": "平川市"},
        feature_mlit_postcodes={("02210", 0): set()},
    )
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
    cw, _ = run_matching(
        feats,
        postal_rows,
        overrides={},
        wards={"02210": "平川市"},
        feature_mlit_postcodes={("02210", 0): set()},
    )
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
    cw, _ = run_matching(
        feats,
        postal_rows,
        overrides={},
        wards={"02210": "平川市"},
        feature_mlit_postcodes={("02210", 0): set()},
    )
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
