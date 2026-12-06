"""Regression tests for Step Q3 Part 1 (Hokkaido 条・線・号・区 normalization and gou parent)."""

from __future__ import annotations

from jp_postal_polygons.match import EstatFeatureMeta, run_matching
from jp_postal_polygons.normalize import normalize_relaxed, normalize_text, parse_postal_row


def test_hokkaido_jo_sen_gou_ku_relaxed_normalization() -> None:
    assert normalize_text("十条") == "十条"

    assert normalize_relaxed("四区一条") == "4区1条"
    assert normalize_relaxed("西神楽四線四号") == "西神楽4線4号"
    assert normalize_relaxed("東鷹栖一線") == normalize_relaxed("東鷹栖１線")
    assert normalize_relaxed("東二線") == "東2線"
    assert normalize_relaxed("北三号") == "北3号"

    # Non-numeral kanji before 条/線/号/区 must stay intact
    assert normalize_relaxed("上条") == "上条"
    assert normalize_relaxed("北条") == "北条"
    assert normalize_relaxed("北区") == "北区"
    assert normalize_relaxed("中線") == "中線"
    assert normalize_relaxed("本号") == "本号"


def test_hokkaido_gou_parent_matching_and_child_guard() -> None:
    postal_rows = [
        parse_postal_row(
            [
                "01204",
                "070  ",
                "0700971",
                "ホッカイドウ",
                "アサヒカワシ",
                "4ク1ジョウ",
                "北海道",
                "旭川市",
                "４区１条",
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
                "01204",
                "071  ",
                "0710184",
                "ホッカイドウ",
                "アサヒカワシ",
                "ニシカグラ4セン",
                "北海道",
                "旭川市",
                "西神楽４線",
                "0",
                "0",
                "0",
                "0",
                "0",
                "0",
            ]
        ),
        parse_postal_row(
            [
                "01204",
                "071  ",
                "0718151",
                "ホッカイドウ",
                "アサヒカワシ",
                "ヒガシタカス1セン",
                "北海道",
                "旭川市",
                "東鷹栖１線",
                "0",
                "0",
                "0",
                "0",
                "0",
                "0",
            ]
        ),
        # Parent "西神楽5線" ALSO has an explicit child "西神楽5線3号" -> child guard prevents swallowing
        parse_postal_row(
            [
                "01204",
                "071  ",
                "0710185",
                "ホッカイドウ",
                "アサヒカワシ",
                "ニシカグラ5セン",
                "北海道",
                "旭川市",
                "西神楽５線",
                "0",
                "0",
                "0",
                "0",
                "0",
                "0",
            ]
        ),
        parse_postal_row(
            [
                "01204",
                "071  ",
                "0710199",
                "ホッカイドウ",
                "アサヒカワシ",
                "ニシカグラ5セン3ゴウ",
                "北海道",
                "旭川市",
                "西神楽５線３号",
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
            "01204", 0, "01204001", "四区一条一丁目", normalize_text("四区一条一丁目"), False
        ),
        EstatFeatureMeta(
            "01204", 1, "01204002", "西神楽四線四号", normalize_text("西神楽四線四号"), False
        ),
        EstatFeatureMeta(
            "01204", 2, "01204003", "東鷹栖一線五号", normalize_text("東鷹栖一線五号"), False
        ),
        EstatFeatureMeta(
            "01204", 3, "01204004", "西神楽五線四号", normalize_text("西神楽五線四号"), False
        ),
    ]
    cw, _ = run_matching(feats, postal_rows, overrides={}, wards={"01204": "旭川市"})
    by_kc = {r.key_code: r for r in cw}

    assert by_kc["01204001"].postcode == "0700971"
    assert by_kc["01204001"].match_tier == "tier2_relaxed_norm"
    assert by_kc["01204002"].postcode == "0710184"
    assert by_kc["01204002"].match_rule == "hokkaido_gou_parent"
    assert by_kc["01204003"].postcode == "0718151"
    assert by_kc["01204003"].match_rule == "hokkaido_gou_parent"
    assert by_kc["01204004"].match_tier == "unmatched"
