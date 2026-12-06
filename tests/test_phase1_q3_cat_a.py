"""Regression tests for Step Q3 Category A generic address matching extensions."""

from __future__ import annotations

from jp_postal_polygons.config import OVERRIDES_DIR
from jp_postal_polygons.match import EstatFeatureMeta, load_overrides, run_matching
from jp_postal_polygons.normalize import (
    normalize_relaxed,
    normalize_text,
    parse_postal_row,
)


def _prow(muni: str, postcode: str, city: str, town: str):
    return parse_postal_row(
        [muni, postcode[:3], postcode, "", "", "", "", city, town, "0", "0", "0", "0", "0", "0"]
    )


def test_q3_cat_a_relaxed_units_and_strict_preservation() -> None:
    # normalize_text() must keep 一番町/十条 intact and not collapse 番丁/一丁; normalize_relaxed() handles 第N, 番町, の町, 丁
    assert normalize_text("一番町") == "一番町"
    assert normalize_text("遠里小野町一丁").endswith("一丁")
    assert normalize_relaxed("一番丁") == "一番町"
    assert normalize_relaxed("浦臼第一") == normalize_relaxed("浦臼第１") == "浦臼第1"
    assert normalize_relaxed("すずらん台東一番町") == normalize_relaxed("すずらん台東１番町")
    assert normalize_relaxed("西湊町通一ノ町") == "西湊町通1の町"
    assert normalize_relaxed("遠里小野町一丁") == normalize_relaxed("遠里小野町1丁")
    # Positional kanji numerals with 条/線/号/区
    assert normalize_relaxed("西神楽南一三号") == "西神楽南13号"
    assert normalize_relaxed("一〇区") == "10区"


def test_q3_cat_a_homonym_touri_kyoto_vs_non_kyoto() -> None:
    kyoto = _prow("26106", "6008016", "京都市下京区", "材木町（木屋町通松原下る）")
    rokuho = _prow("02405", "0330071", "六戸町", "犬落瀬（通目木、高森）")
    tokushima = _prow("36201", "7710138", "徳島市", "川内町（平石流通団地）")
    kyoto_non_touri = _prow(
        "26106", "6008888", "京都市下京区", "テスト町（上る下る以外１〜５番地）"
    )

    assert kyoto.category == "homonym_touri"
    assert kyoto_non_touri.category == "banchi_split"
    assert rokuho.category == "banchi_split"
    assert tokushima.category == "banchi_split"


def test_q3_cat_a_paren_direction_filter_with_fallback() -> None:
    postal_rows = [
        _prow("01104", "0030022", "札幌市白石区", "南郷通（南）"),
        _prow("01104", "0030023", "札幌市白石区", "南郷通（北）"),
        _prow("17202", "9260172", "七尾市", "石崎町（東）"),
        _prow("17202", "9260173", "七尾市", "石崎町（西）"),
        # 鶴居村 lacks direction suffix on e-Stat side -> stays deferred for spatial/banchi split
        _prow("01667", "0851202", "鶴居村", "中雪裡（西）"),
        _prow("01667", "0851207", "鶴居村", "中雪裡（東）"),
    ]
    assert postal_rows[0].direction_suffix_filter == "南"
    assert postal_rows[0].category == "banchi_split"

    feats = [
        EstatFeatureMeta(
            "01104", 0, "01104001", "南郷通一丁目南", normalize_text("南郷通一丁目南"), False
        ),
        EstatFeatureMeta(
            "01104", 1, "01104002", "南郷通二十丁目北", normalize_text("南郷通二十丁目北"), False
        ),
        EstatFeatureMeta(
            "17202", 0, "17202001", "石崎町東一区", normalize_text("石崎町東一区"), False
        ),
        EstatFeatureMeta("01667", 0, "01667001", "中雪裡", normalize_text("中雪裡"), False),
    ]
    cw, ps = run_matching(feats, postal_rows, overrides={})
    by_kc = {r.key_code: r for r in cw}
    assert by_kc["01104001"].postcode == "0030022"
    assert by_kc["01104002"].postcode == "0030023"
    assert by_kc["17202001"].postcode == "9260172"
    assert by_kc["01667001"].match_tier == "banchi_split_deferred"

    ps_by_pc = {r.postcode: r for r in ps}
    assert ps_by_pc["0030022"].status == "matched"
    assert ps_by_pc["9260172"].status == "matched"


def test_q3_cat_a_pass26_unit_parents_chiwari_prefix_and_guards() -> None:
    postal_rows = [
        # 堺区 cho_unit_parent
        _prow("27141", "5900001", "堺市堺区", "遠里小野町"),
        # 新潟市 bancho_nomachi_parent
        _prow("15103", "9518026", "新潟市中央区", "西湊町通"),
        # 名張市 competing child guard: すずらん台東1番町 exists, so 2番町 MUST NOT collapse
        _prow("24208", "5180401", "名張市", "すずらん台東1番町"),
        _prow("24208", "5180400", "名張市", "以下に掲載がない場合"),
        # 標津町 hokkaido_jo_direction_parent + 札幌市 competing child guard
        _prow("01693", "0861631", "標津町", "北一条"),
        _prow("01101", "0600000", "札幌市中央区", "以下に掲載がない場合"),
        _prow("01101", "0600031", "札幌市中央区", "北一条東"),
        _prow("01101", "0600001", "札幌市中央区", "北一条西"),
        # 高岡市 doubled prefix + 周南市 unique 字 koaza tail + 盛岡市 non-字 oaza prefix
        _prow("16202", "9330131", "高岡市", "太田伊勢領"),
        _prow("35215", "7450001", "周南市", "馬屋"),
        _prow("03201", "0200051", "盛岡市", "下太田"),
        # 盛岡市 generic 2-char word guard (新町 must NOT swallow 新町テスト without >=2 or generic exemption)
        _prow("03201", "0200001", "盛岡市", "新町"),
        # 西和賀町 1:1 chiwari + 洋野町 multi-postcode chiwari guard
        _prow("03366", "0295501", "西和賀町", "下左草７７地割〜下左草８０地割"),
        _prow("03507", "0287901", "洋野町", "種市第８地割〜第１４地割（玉川）"),
        _prow("03507", "0287902", "洋野町", "種市第４地割〜第７地割（宿戸）"),
        # 雫石町 municipality stem prefix (need >=3 hits)
        _prow("03301", "0200501", "雫石町", "高前田"),
        _prow("03301", "0200502", "雫石町", "八卦"),
        _prow("03301", "0200503", "雫石町", "町裏"),
        # 登米市 2-town Pass 2.7 + 京丹後市 post-strip prefix
        _prow("04212", "9860401", "登米市", "津山町柳津"),
        _prow("04212", "9860402", "登米市", "津山町横山"),
        _prow("26212", "6292511", "京丹後市", "大宮町口大野"),
        _prow("26212", "6292512", "京丹後市", "大宮町五十河"),
        _prow("26212", "6292513", "京丹後市", "大宮町奥大野"),
        _prow("26212", "6292504", "京丹後市", "大宮町善王寺"),
    ]
    feats = [
        EstatFeatureMeta("27141", 0, "27141001", "遠里小野町一丁", "遠里小野町一丁", False),
        EstatFeatureMeta("15103", 0, "15103001", "西湊町通一ノ町", "西湊町通一ノ町", False),
        EstatFeatureMeta(
            "24208",
            0,
            "24208001",
            "すずらん台東二番町",
            normalize_text("すずらん台東二番町"),
            False,
        ),
        EstatFeatureMeta(
            "01693", 0, "01693001", "北一条西一丁目", normalize_text("北一条西一丁目"), False
        ),
        EstatFeatureMeta(
            "01101", 0, "01101001", "北一条南一丁目", normalize_text("北一条南一丁目"), False
        ),
        EstatFeatureMeta("16202", 0, "16202001", "太田太田伊勢領", "太田太田伊勢領", False),
        EstatFeatureMeta("35215", 0, "35215001", "大字徳山字馬屋", "大字徳山字馬屋", False),
        EstatFeatureMeta("03201", 0, "03201001", "下太田新堰端", "下太田新堰端", False),
        EstatFeatureMeta("03201", 1, "03201002", "新町単独テスト", "新町単独テスト", False),
        EstatFeatureMeta("03366", 0, "03366001", "下左草", "下左草", False),
        EstatFeatureMeta("03507", 0, "03507001", "種市", "種市", False),
        EstatFeatureMeta("03301", 0, "03301001", "雫石高前田", "雫石高前田", False),
        EstatFeatureMeta("03301", 1, "03301002", "雫石八卦", "雫石八卦", False),
        EstatFeatureMeta("03301", 2, "03301003", "雫石町裏", "雫石町裏", False),
        EstatFeatureMeta("04212", 0, "04212001", "柳津", "柳津", False),
        EstatFeatureMeta("04212", 1, "04212002", "横山字地志貝", "横山字地志貝", False),
        EstatFeatureMeta("26212", 0, "26212001", "口大野", "口大野", False),
        EstatFeatureMeta("26212", 1, "26212002", "五十河新宮", "五十河新宮", False),
        EstatFeatureMeta("26212", 2, "26212003", "奥大野", "奥大野", False),
        EstatFeatureMeta("26212", 3, "26212004", "善王寺", "善王寺", False),
    ]
    wards = {
        "27141": "堺市堺区",
        "15103": "新潟市中央区",
        "24208": "名張市",
        "01693": "標津町",
        "01101": "札幌市中央区",
        "16202": "高岡市",
        "35215": "周南市",
        "03201": "盛岡市",
        "03366": "西和賀町",
        "03507": "洋野町",
        "03301": "雫石町",
        "04212": "登米市",
        "26212": "京丹後市",
    }
    cw, _ = run_matching(feats, postal_rows, overrides={}, wards=wards)
    by_kc = {r.key_code: r for r in cw}

    assert by_kc["27141001"].postcode == "5900001"
    assert by_kc["27141001"].match_rule == "cho_unit_parent"
    assert by_kc["15103001"].postcode == "9518026"
    assert by_kc["15103001"].match_rule == "bancho_nomachi_parent"
    assert by_kc["24208001"].postcode == "5180400"  # must NOT mis-map to 5180401
    assert by_kc["01693001"].postcode == "0861631"
    assert by_kc["01693001"].match_rule == "hokkaido_jo_direction_parent"
    assert by_kc["01101001"].postcode == "0600000"  # protected by competing child
    assert by_kc["16202001"].postcode == "9330131"
    assert by_kc["16202001"].match_rule == "estat_doubled_prefix_strip"
    assert by_kc["35215001"].postcode == "7450001"
    assert by_kc["35215001"].match_rule == "estat_aza_koaza_tail"
    assert by_kc["03201001"].postcode == "0200051"
    assert by_kc["03201001"].match_rule == "estat_oaza_prefix_parent"
    assert by_kc["03201002"].match_tier == "unmatched"
    assert by_kc["03366001"].postcode == "0295501"
    assert by_kc["03366001"].match_rule == "postal_chiwari_parent"
    assert by_kc["03507001"].match_tier == "unmatched"
    assert by_kc["03301001"].postcode == "0200501"
    assert by_kc["03301002"].postcode == "0200502"
    assert by_kc["03301003"].postcode == "0200503"
    assert by_kc["04212001"].postcode == "9860401"
    assert by_kc["04212002"].postcode == "9860402"
    assert by_kc["26212002"].postcode == "6292512"


def test_overrides_files_load_without_conflicts() -> None:
    paths = sorted(OVERRIDES_DIR.glob("*.csv"))
    assert paths, "Expected override CSV files under config/overrides/"
    loaded = load_overrides(paths)
    assert loaded


def test_q3_cat_a_chiwari_range_and_doubled_prefix_koaza_subdir() -> None:
    # 1. 洋野町 chiwari range with explanatory paren (種市第8地割〜第14地割) matches e-Stat 種市第一一地割
    # 2. 高岡市 太田太田旦保 / 太田太田中村東部 / 太田太田辰ノ口東部第一 / 太田雨晴中部
    postal_rows = [
        _prow("03507", "0287901", "洋野町", "種市第８地割〜第１４地割（玉川、戸類家）"),
        _prow("03507", "0287902", "洋野町", "種市第４地割〜第７地割（宿戸）"),
        _prow("16202", "9330132", "高岡市", "太田（中村）"),
        _prow("16202", "9330134", "高岡市", "太田（辰ノ口）"),
        _prow("16202", "9330134", "高岡市", "太田（旦保）"),
        _prow("16202", "9330135", "高岡市", "太田（雨晴）"),
    ]
    assert "種市第11地割" in postal_rows[0].whole_chomes_norm
    assert "種市第11地割" in postal_rows[0].expanded_towns_norm

    feats = [
        EstatFeatureMeta(
            "03507", 0, "03507100005", "種市第一一地割", normalize_text("種市第一一地割"), False
        ),
        EstatFeatureMeta(
            "03507", 1, "03507100003", "種市第四地割", normalize_text("種市第四地割"), False
        ),
        EstatFeatureMeta(
            "16202", 0, "16202033007", "太田太田旦保", normalize_text("太田太田旦保"), False
        ),
        EstatFeatureMeta(
            "16202", 1, "16202033002", "太田太田中村東部", normalize_text("太田太田中村東部"), False
        ),
        EstatFeatureMeta(
            "16202",
            2,
            "16202033009",
            "太田太田辰ノ口東部第一",
            normalize_text("太田太田辰ノ口東部第一"),
            False,
        ),
        EstatFeatureMeta(
            "16202", 3, "16202033013", "太田雨晴中部", normalize_text("太田雨晴中部"), False
        ),
    ]
    wards = {"03507": "洋野町", "16202": "高岡市"}
    cw, _ = run_matching(feats, postal_rows, overrides={}, wards=wards)
    by_kc = {r.key_code: r for r in cw}
    assert by_kc["03507100005"].postcode == "0287901"
    assert by_kc["03507100003"].postcode == "0287902"
    assert by_kc["16202033007"].postcode == "9330134"
    assert by_kc["16202033007"].match_rule == "estat_doubled_prefix_koaza_paren"
    assert by_kc["16202033002"].postcode == "9330132"
    assert by_kc["16202033002"].match_rule == "estat_doubled_prefix_subdir"
    assert by_kc["16202033009"].postcode == "9330134"
    assert by_kc["16202033009"].match_rule == "estat_doubled_prefix_subdir"
    assert by_kc["16202033013"].postcode == "9330135"
    assert by_kc["16202033013"].match_rule == "postal_koaza_paren_subdir"


def test_q3_cat_a_spatial_oaza_with_20a_koaza_centroids(tmp_path) -> None:
    import csv
    import io
    import zipfile

    from shapely.geometry import box

    from jp_postal_polygons.config import load_sources_config
    from jp_postal_polygons.spatial_oaza import resolve_oaza_koaza_spatial

    raw_dir = tmp_path / "raw"
    (raw_dir / "mlit_isj").mkdir(parents=True)
    (raw_dir / "mlit_oaza_isj").mkdir(parents=True)

    # Synthetic 20.0a zip with swapped header order (like 16000-20.0a.zip) for 02210 大光寺 & 23229 沓掛町
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["経度", "小字・通称名", "大字・丁目名", "緯度", "市区町村名"])
    writer.writerow(["140.550", "一滝本", "大字大光寺", "40.580", "平川市"])
    writer.writerow(["140.560", "一滝本", "大字大光寺", "40.580", "平川市"])
    with zipfile.ZipFile(raw_dir / "mlit_isj" / "02000-20.0a.zip", "w") as zf:
        zf.writestr("02_test.csv", buf.getvalue().encode("cp932"))

    buf23 = io.StringIO()
    w23 = csv.writer(buf23)
    w23.writerow(["市区町村名", "大字・丁目名", "小字・通称名", "緯度", "経度"])
    w23.writerow(["豊明市", "沓掛町", "勅使", "35.060", "137.010"])
    w23.writerow(["豊明市", "沓掛町", "上高根", "35.060", "137.030"])
    w23.writerow(["豊明市", "沓掛町", "寺内", "35.060", "137.050"])
    with zipfile.ZipFile(raw_dir / "mlit_isj" / "23000-20.0a.zip", "w") as zf:
        zf.writestr("23_test.csv", buf23.getvalue().encode("cp932"))

    postal_rows = [
        _prow("02210", "0360101", "平川市", "大光寺一滝本"),
        _prow("02210", "0360100", "平川市", "以下に掲載がない場合"),
        _prow("23229", "4701101", "豊明市", "沓掛町"),
        _prow("23229", "4701102", "豊明市", "沓掛町（勅使）"),
        _prow("23229", "4701105", "豊明市", "沓掛町（上高根）"),
        _prow("23229", "4701100", "豊明市", "以下に掲載がない場合"),
    ]
    feats = [
        EstatFeatureMeta("02210", 0, "022100290", "大字大光寺", "大字大光寺", False),
        EstatFeatureMeta("23229", 0, "23229001002", "沓掛町寺内", "沓掛町寺内", False),
    ]
    cw, ps = run_matching(
        feats, postal_rows, overrides={}, wards={"02210": "平川市", "23229": "豊明市"}
    )
    geoms = {
        ("02210", 0): box(140.54, 40.57, 140.57, 40.59),
        ("23229", 0): box(137.00, 35.05, 137.06, 35.07),
    }
    sources = load_sources_config()
    upd_cw, upd_ps, pieces, summary = resolve_oaza_koaza_spatial(
        crosswalk=cw,
        postal_status=ps,
        geometries=geoms,
        postal_rows=postal_rows,
        raw_dir=raw_dir,
        ward_names={"02210": "平川市", "23229": "豊明市"},
        sources=sources,
    )
    by_kc = {r.key_code: r for r in upd_cw}
    assert by_kc["022100290"].postcode == "0360101"
    assert by_kc["022100290"].match_tier == "tier2_oaza_spatial"
    assert by_kc["23229001002"].match_tier == "oaza_spatial_split"
    assert {p.postcode for p in pieces} == {"4701101", "4701102", "4701105"}
    ps_by_pc = {r.postcode: r for r in upd_ps}
    assert ps_by_pc["4701102"].status == "partial_banchi_split"
    assert ps_by_pc["4701105"].status == "partial_banchi_split"
    assert summary["spatial_split_pieces"] == 3
