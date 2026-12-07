"""Regression tests for Phase 1 Kyoto City quick-win fixes."""

from __future__ import annotations

from jp_postal_polygons.config import OVERRIDES_DIR
from jp_postal_polygons.match import (
    CrosswalkRecord,
    EstatFeatureMeta,
    build_postal_status_records,
    load_overrides,
    run_matching,
)
from jp_postal_polygons.normalize import normalize_text, parse_postal_row


def _prow(muni: str, postcode: str, city: str, town: str):
    return parse_postal_row(
        [muni, postcode[:3], postcode, "", "", "", "", city, town, "0", "0", "0", "0", "0", "0"]
    )


def test_pass2_kihon1_prefix_touri_hint_and_deferral() -> None:
    postal_rows = [
        _prow("26102", "6020000", "京都市上京区", "以下に掲載がない場合"),
        _prow("26102", "6028041", "京都市上京区", "東堀川通下立売上る"),
        _prow("26102", "6028042", "京都市上京区", "勘解由小路町"),
        _prow("26102", "6028043", "京都市上京区", "下立売通油小路東入"),
        _prow("26102", "6028044", "京都市上京区", "中務町"),
        _prow("26102", "6028370", "京都市上京区", "一番町"),
        _prow("26102", "6028372", "京都市上京区", "二番町"),
        _prow("26102", "6028373", "京都市上京区", "三番町"),
        _prow(
            "26102",
            "6028046",
            "京都市上京区",
            "近衛町（油小路通下立売上る、油小路通出水下る、出水通油小路西入、出水通油小路東入）",
        ),
        _prow(
            "26102",
            "6028019",
            "京都市上京区",
            "近衛町（下長者町通室町西入、下長者町通室町東入、出水通烏丸西入、室町通出水上る）",
        ),
        _prow("26102", "6028052", "京都市上京区", "鷹司町（下長者町通小川東入）"),
        _prow("26102", "6028002", "京都市上京区", "鷹司町（下長者町通烏丸西入）"),
        _prow("26102", "6028371", "京都市上京区", "西町（一条通御前東入）"),
        _prow(
            "26102",
            "6028374",
            "京都市上京区",
            "西町（一条通御前西入、一条通天神道西入、天神道一条上る）",
        ),
        _prow("26102", "6020956", "京都市上京区", "西町（元誓願寺通油小路西入）"),
    ]
    # Include non-parenthetical anchor features in each KIHON1 group so Pass 2 selects the prefix.
    feats = [
        EstatFeatureMeta(
            "26102",
            0,
            "26102013001",
            "滋野東堀川通下立売上る",
            normalize_text("滋野東堀川通下立売上る"),
            False,
            kihon1="013",
        ),
        EstatFeatureMeta(
            "26102",
            1,
            "26102013002",
            "滋野勘解由小路町",
            normalize_text("滋野勘解由小路町"),
            False,
            kihon1="013",
        ),
        EstatFeatureMeta(
            "26102",
            2,
            "26102013003",
            "滋野下立売通油小路東入",
            normalize_text("滋野下立売通油小路東入"),
            False,
            kihon1="013",
        ),
        EstatFeatureMeta(
            "26102",
            3,
            "26102013004",
            "滋野中務町",
            normalize_text("滋野中務町"),
            False,
            kihon1="013",
        ),
        EstatFeatureMeta(
            "26102",
            4,
            "26102013009",
            "滋野近衛町（油小路通）",
            normalize_text("滋野近衛町（油小路通）"),
            False,
            kihon1="013",
        ),
        EstatFeatureMeta(
            "26102",
            5,
            "26102013026",
            "滋野近衛町（室町通）",
            normalize_text("滋野近衛町（室町通）"),
            False,
            kihon1="013",
        ),
        EstatFeatureMeta(
            "26102",
            6,
            "26102013036",
            "滋野鷹司町（烏丸西入）",
            normalize_text("滋野鷹司町（烏丸西入）"),
            False,
            kihon1="013",
        ),
        EstatFeatureMeta(
            "26102",
            7,
            "26102013017",
            "滋野鷹司町（西洞院西入）",
            normalize_text("滋野鷹司町（西洞院西入）"),
            False,
            kihon1="013",
        ),
        EstatFeatureMeta(
            "26102",
            8,
            "26102016001",
            "仁和一番町",
            normalize_text("仁和一番町"),
            False,
            kihon1="016",
        ),
        EstatFeatureMeta(
            "26102",
            9,
            "26102016002",
            "仁和二番町",
            normalize_text("仁和二番町"),
            False,
            kihon1="016",
        ),
        EstatFeatureMeta(
            "26102",
            10,
            "26102016003",
            "仁和三番町",
            normalize_text("仁和三番町"),
            False,
            kihon1="016",
        ),
        EstatFeatureMeta(
            "26102",
            11,
            "26102016011",
            "仁和西町（天神西入）",
            normalize_text("仁和西町（天神西入）"),
            False,
            kihon1="016",
        ),
        EstatFeatureMeta(
            "26102",
            12,
            "26102016023",
            "仁和西町（下ノ森西入）",
            normalize_text("仁和西町（下ノ森西入）"),
            False,
            kihon1="016",
        ),
    ]
    cw, _ = run_matching(feats, postal_rows, overrides={}, wards={"26102": "京都市上京区"})
    by_kc = {r.key_code: r for r in cw}

    # Unambiguous street hints resolve directly instead of leaking to 6020000
    assert by_kc["26102013009"].postcode == "6028046"
    assert by_kc["26102013009"].match_tier == "tier2_group_prefix_strip"
    assert by_kc["26102013009"].match_rule == "kihon1_prefix_touri_hint:滋埜"

    assert by_kc["26102013026"].postcode == "6028019"
    assert by_kc["26102013026"].match_tier == "tier2_group_prefix_strip"

    assert by_kc["26102013036"].postcode == "6028002"
    assert by_kc["26102013036"].match_tier == "tier2_group_prefix_strip"

    # Unmatched street hints defer cleanly to homonym_touri_deferred (never 6020000)
    assert by_kc["26102013017"].postcode == ""
    assert by_kc["26102013017"].match_tier == "homonym_touri_deferred"
    assert by_kc["26102013017"].conflict_postcodes == "6028002;6028052"

    assert by_kc["26102016011"].postcode == ""
    assert by_kc["26102016011"].match_tier == "homonym_touri_deferred"
    assert by_kc["26102016011"].conflict_postcodes == "6020956;6028371;6028374"

    assert by_kc["26102016023"].postcode == ""
    assert by_kc["26102016023"].match_tier == "homonym_touri_deferred"


def test_pass2_kihon1_prefix_before_paren_dbf_truncation_and_competing_guard() -> None:
    base_postal = [
        _prow("26109", "6120000", "京都市伏見区", "以下に掲載がない場合"),
        _prow("26109", "6128031", "京都市伏見区", "桃山町板倉周防"),
        _prow("26109", "6128032", "京都市伏見区", "桃山町大蔵"),
        _prow("26109", "6128034", "京都市伏見区", "桃山町泰長老"),
    ]
    feats = [
        EstatFeatureMeta(
            "26109",
            0,
            "26109018001",
            "桃山桃山町板倉周防",
            normalize_text("桃山桃山町板倉周防"),
            False,
            kihon1="018",
        ),
        EstatFeatureMeta(
            "26109",
            1,
            "26109018002",
            "桃山桃山町大蔵",
            normalize_text("桃山桃山町大蔵"),
            False,
            kihon1="018",
        ),
        EstatFeatureMeta(
            "26109",
            2,
            "26109018037",
            "桃山桃山町泰長老（観月橋団地",
            normalize_text("桃山桃山町泰長老（観月橋団地"),
            False,
            kihon1="018",
        ),
    ]
    cw, _ = run_matching(feats, base_postal, overrides={}, wards={"26109": "京都市伏見区"})
    by_kc = {r.key_code: r for r in cw}
    assert by_kc["26109018037"].postcode == "6128034"
    assert by_kc["26109018037"].match_tier == "tier2_group_prefix_strip"
    assert by_kc["26109018037"].match_rule == "kihon1_prefix_before_paren:桃山"

    # Negative check: competing longer non-chome child blocks unsafe before-paren truncation
    with_competing = [
        *base_postal,
        _prow("26109", "6128099", "京都市伏見区", "桃山町泰長老東"),
    ]
    cw_guarded, _ = run_matching(
        feats, with_competing, overrides={}, wards={"26109": "京都市伏見区"}
    )
    guarded_by_kc = {r.key_code: r for r in cw_guarded}
    assert guarded_by_kc["26109018037"].postcode != "6128034"
    assert guarded_by_kc["26109018037"].match_tier == "tier3_remainder"


def test_sibling_other_catchall_aligns_with_homonym_touri_deferred() -> None:
    postal_rows = [
        _prow("26106", "6008202", "京都市下京区", "川端町（その他）"),
        _prow(
            "26106",
            "6008252",
            "京都市下京区",
            "川端町（木津屋橋通堀川西入、堀川通木津屋橋上る）",
        ),
        _prow("26106", "6008207", "京都市下京区", "上之町（その他）"),
        _prow(
            "26106",
            "6008266",
            "京都市下京区",
            "上之町（大宮通木津屋橋上る、大宮通七条下る）",
        ),
        _prow("26106", "6008826", "京都市下京区", "西新屋敷上之町"),
        _prow("26106", "6008827", "京都市下京区", "西新屋敷太夫町"),
    ]
    feats = [
        EstatFeatureMeta(
            "26106",
            0,
            "26106005005",
            "安寧川端町",
            normalize_text("安寧川端町"),
            False,
            kihon1="005",
        ),
        EstatFeatureMeta(
            "26106",
            1,
            "26106005010",
            "安寧上之町",
            normalize_text("安寧上之町"),
            False,
            kihon1="005",
        ),
        EstatFeatureMeta(
            "26106",
            2,
            "26106007020",
            "大内西新屋敷上之町",
            normalize_text("大内西新屋敷上之町"),
            False,
            kihon1="007",
        ),
        EstatFeatureMeta(
            "26106",
            3,
            "26106007021",
            "大内西新屋敷太夫町",
            normalize_text("大内西新屋敷太夫町"),
            False,
            kihon1="007",
        ),
        EstatFeatureMeta(
            "26106",
            4,
            "26106023001",
            "崇仁川端町",
            normalize_text("崇仁川端町"),
            False,
            kihon1="023",
        ),
        EstatFeatureMeta(
            "26106",
            5,
            "26106023004",
            "崇仁上之町",
            normalize_text("崇仁上之町"),
            False,
            kihon1="023",
        ),
    ]
    cw, ps = run_matching(feats, postal_rows, overrides={}, wards={"26106": "京都市下京区"})
    ps_by_pc = {r.postcode: r for r in ps}
    assert ps_by_pc["6008202"].status == "homonym_touri_deferred"
    assert ps_by_pc["6008252"].status == "homonym_touri_deferred"
    assert ps_by_pc["6008207"].status == "homonym_touri_deferred"
    assert ps_by_pc["6008266"].status == "homonym_touri_deferred"
    assert ps_by_pc["6008826"].status == "matched"
    assert all(
        r.match_tier == "homonym_touri_deferred"
        for r in cw
        if r.key_code not in {"26106007020", "26106007021"}
    )

    # Guard check: if a genuine banchi_split_deferred crosswalk record exists for the town, keep banchi_split_deferred
    extra_cw = [
        *cw,
        CrosswalkRecord(
            municipality="26106",
            ward_name="京都市下京区",
            source_row=99,
            key_code="26106999999",
            s_name="川端町",
            s_name_norm="川端町",
            postcode="",
            match_tier="banchi_split_deferred",
            match_rule="banchi_split",
            conflict_postcodes="6008202",
        ),
    ]
    ps_guarded = build_postal_status_records(extra_cw, postal_rows, wards={"26106": "京都市下京区"})
    ps_guarded_by_pc = {r.postcode: r for r in ps_guarded}
    assert ps_guarded_by_pc["6008202"].status == "banchi_split_deferred"
    assert ps_guarded_by_pc["6008207"].status == "homonym_touri_deferred"


def test_kyoto_phase1_overrides_26_csv() -> None:
    ov = load_overrides([OVERRIDES_DIR / "26.csv"])
    postal_rows = [
        _prow("26104", "6040071", "京都市中京区", "大文字町（丸太町通堀川東入）"),
        _prow("26104", "6048043", "京都市中京区", "東大文字町"),
        _prow("26104", "6048054", "京都市中京区", "西大文字町"),
        _prow("26105", "6050941", "京都市東山区", "三十三間堂廻り町"),
        _prow("26108", "6168474", "京都市右京区", "嵯峨樒原清水町"),
    ]
    feats = [
        EstatFeatureMeta(
            "26104",
            0,
            "26104022023",
            "生祥大文字町",
            normalize_text("生祥大文字町"),
            False,
            kihon1="022",
        ),
        EstatFeatureMeta(
            "26104",
            1,
            "26104022024",
            "生祥大文字町",
            normalize_text("生祥大文字町"),
            False,
            kihon1="022",
        ),
        EstatFeatureMeta(
            "26104",
            2,
            "26104001008",
            "教業大文字町",
            normalize_text("教業大文字町"),
            False,
            kihon1="001",
        ),
        EstatFeatureMeta(
            "26105",
            0,
            "26105006018",
            "一橋三十三間堂廻リ",
            normalize_text("一橋三十三間堂廻リ"),
            False,
            kihon1="006",
        ),
        EstatFeatureMeta(
            "26108",
            0,
            "26108019003",
            "宕陰嵯峨樒原清水",
            normalize_text("宕陰嵯峨樒原清水"),
            False,
            kihon1="019",
        ),
    ]
    cw, _ = run_matching(
        feats,
        postal_rows,
        overrides=ov,
        wards={
            "26104": "京都市中京区",
            "26105": "京都市東山区",
            "26108": "京都市右京区",
        },
    )
    by_kc = {r.key_code: r for r in cw}
    assert by_kc["26104022023"].postcode == "6048043"
    assert by_kc["26104022023"].match_tier == "tier0_override"
    assert by_kc["26104022024"].postcode == "6048054"
    assert by_kc["26104022024"].match_tier == "tier0_override"
    assert by_kc["26104001008"].postcode == ""
    assert by_kc["26104001008"].match_tier != "tier0_override"
    assert by_kc["26105006018"].postcode == "6050941"
    assert by_kc["26105006018"].match_tier == "tier0_override"
    assert by_kc["26108019003"].postcode == "6168474"
    assert by_kc["26108019003"].match_tier == "tier0_override"
