"""Unit tests for jp_postal_polygons.normalize."""

from __future__ import annotations

import json

import pytest

from jp_postal_polygons.normalize import (
    ITAIJI_DIC_PATH,
    VARIANT_CHAR_MAP,
    ParsedPostalRow,
    normalize_relaxed,
    normalize_text,
    parse_ban_spec,
    parse_postal_row,
    strip_chome,
)


def _make_row(
    town_raw: str,
    *,
    municipality: str = "13101",
    postcode: str = "1000001",
    pref_name: str = "東京都",
    city_name: str = "千代田区",
    multi_flag: str = "0",
) -> list[str]:
    return [
        municipality,
        "100  ",
        postcode,
        "トウキョウト",
        "チヨダク",
        "DUMMY",
        pref_name,
        city_name,
        town_raw,
        multi_flag,
        "0",
        "0",
        "0",
        "0",
        "0",
    ]


class TestNormalizeText:
    """Tests for normalize_text."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("丸の内一丁目", "丸の内1丁目"),
            ("丸の内十丁目", "丸の内10丁目"),
            ("丸の内十一丁目", "丸の内11丁目"),
            ("丸の内二十三丁目", "丸の内23丁目"),
            ("丸の内１丁目", "丸の内1丁目"),
            ("　丸の内　二丁目 ", "丸の内2丁目"),
            ("一番町", "一番町"),
            ("二番町", "二番町"),
            ("三軒茶屋", "三軒茶屋"),
            ("四谷", "四谷"),
            ("五反田", "五反田"),
            ("六本木", "六本木"),
            ("八重洲", "八重州"),
            ("九段北", "九段北"),
            ("十条", "十条"),
            ("百人町", "百人町"),
            ("一番町一丁目", "一番町1丁目"),
            ("三軒茶屋二丁目", "三軒茶屋2丁目"),
            ("六本木六丁目", "六本木6丁目"),
            ("八重洲二丁目", "八重州2丁目"),
            ("百人町三丁目", "百人町3丁目"),
            ("九段北四丁目", "九段北4丁目"),
        ],
    )
    def test_chome_and_numeral_preservation(self, raw: str, expected: str) -> None:
        assert normalize_text(raw) == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("西ヶ原一丁目", "西ケ原1丁目"),
            ("西ヵ原", "西ケ原"),
            ("一之江町", "一の江町"),
            ("麴町", "麹町"),
            ("檜町", "桧町"),
            ("櫻田", "桜田"),
            ("澤町", "沢町"),
            ("濱松町", "浜松町"),
            ("渡邊", "渡辺"),
            ("渡邉", "渡辺"),
            ("髙輪", "高輪"),
            ("大塚", "大塚"),
            ("大塚", "大塚"),
            ("堯町", "尭町"),
            ("槇町", "槙町"),
            ("遙町", "遥町"),
            ("兩國", "両国"),
            ("廣尾", "広尾"),
            ("榮町", "栄町"),
            ("十條", "十条"),
            ("千住龍田町", "千住竜田町"),
            ("齊藤", "斉藤"),
            ("齋藤", "斉藤"),
            ("鴬谷町", "鶯谷町"),
            ("松濤", "松涛"),
            ("小川靱屋町", "小川靭屋町"),
            ("葛篭屋町", "葛籠屋町"),
            ("燈篭町", "灯籠町"),
            ("竃町", "竈町"),
            ("中堂寺薮ノ内町", "中堂寺藪ノ内町"),
            ("久世大薮町", "久世大藪町"),
            ("峯", "峰"),
            ("渕", "淵"),
            ("﨑", "崎"),
            ("塚", "塚"),
            ("曾", "曽"),
            ("鴬", "鶯"),
            ("濤", "涛"),
            ("薮", "藪"),
            ("篭", "籠"),
        ],
    )
    def test_variant_characters(self, raw: str, expected: str) -> None:
        assert normalize_text(raw) == expected

    def test_variant_character_equivalence(self) -> None:
        assert normalize_text("鴬谷町") == normalize_text("鶯谷町")
        assert normalize_text("松濤") == normalize_text("松涛")
        assert normalize_text("靱屋町") == normalize_text("靭屋町")
        assert normalize_text("葛篭屋町") == normalize_text("葛籠屋町")
        assert normalize_text("燈篭町") == normalize_text("燈籠町")
        assert normalize_text("竃町") == normalize_text("竈町")
        assert normalize_text("中堂寺薮ノ内町") == normalize_text("中堂寺藪ノ内町")
        assert normalize_text("久世大薮町") == normalize_text("久世大藪町")

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("葛\U000e0100飾", "葛飾"),
            ("葛\ufe00飾", "葛飾"),
            ("\ufeff丸の内\u200b一\u2060丁目", "丸の内1丁目"),
            ("西\u00adヶ\u034f原", "西ケ原"),
        ],
    )
    def test_default_ignorable_and_ivs_svs_removal(self, raw: str, expected: str) -> None:
        assert normalize_text(raw) == expected


class TestItaijiDictionary:
    """Integrity checks for config/itaiji_dic.json and VARIANT_CHAR_MAP."""

    def test_itaiji_dic_integrity(self) -> None:
        assert ITAIJI_DIC_PATH.is_file()
        dic = json.loads(ITAIJI_DIC_PATH.read_text(encoding="utf-8"))
        assert isinstance(dic, dict)
        assert len(dic) >= 700
        for src, dst in dic.items():
            assert len(src) == 1
            assert len(dst) == 1
            assert src != dst
            assert dst not in dic

    def test_variant_char_map_includes_particles(self) -> None:
        assert VARIANT_CHAR_MAP["ヶ"] == "ケ"
        assert VARIANT_CHAR_MAP["ヵ"] == "ケ"
        assert VARIANT_CHAR_MAP["之"] == "の"
        assert VARIANT_CHAR_MAP["峯"] == "峰"
        assert VARIANT_CHAR_MAP["渕"] == "淵"
        assert VARIANT_CHAR_MAP["﨑"] == "崎"
        assert VARIANT_CHAR_MAP["塚"] == "塚"
        assert VARIANT_CHAR_MAP["曾"] == "曽"


class TestNormalizeRelaxed:
    """Tests for normalize_relaxed."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("大字上鳥羽", "上鳥羽"),
            ("字中島", "中島"),
            ("大字", "大字"),
            ("字", "字"),
            ("東ノ口", "東の口"),
            ("東之口", "東の口"),
            ("霞が関", "霞ケ関"),
            ("霞ヶ関", "霞ケ関"),
            ("一ツ橋", "一ツ橋"),
            ("一ッ橋", "一ツ橋"),
            ("一つ橋", "一ツ橋"),
            ("晴海埠頭", "晴海ふ頭"),
            ("三十三間堂廻リ", "三十三間堂廻り"),
            ("センター", "センター"),
            ("パーク", "パーク"),
            ("通り二丁目", "とおり2丁目"),
            ("一番丁", "一番町"),
        ],
    )
    def test_normalize_relaxed(self, raw: str, expected: str) -> None:
        assert normalize_relaxed(raw) == expected

    def test_relaxed_equivalences(self) -> None:
        assert normalize_relaxed("東ノ口") == normalize_relaxed("東之口")
        assert normalize_relaxed("霞が関") == normalize_relaxed("霞ヶ関")
        assert (
            normalize_relaxed("一ツ橋")
            == normalize_relaxed("一ッ橋")
            == normalize_relaxed("一つ橋")
        )


class TestStripChome:
    """Tests for strip_chome."""

    @pytest.mark.parametrize(
        ("norm_name", "expected"),
        [
            ("丸の内1丁目", "丸の内"),
            ("丸の内23丁目", "丸の内"),
            ("一番町1丁目", "一番町"),
            ("一番町", "一番町"),
            ("三軒茶屋", "三軒茶屋"),
            ("十条", "十条"),
        ],
    )
    def test_strip_chome(self, norm_name: str, expected: str) -> None:
        assert strip_chome(norm_name) == expected


class TestParsePostalRow:
    """Tests for parse_postal_row across all 5 categories."""

    def test_remainder(self) -> None:
        parsed = parse_postal_row(_make_row("以下に掲載がない場合", postcode="1000000"))
        assert isinstance(parsed, ParsedPostalRow)
        assert parsed.category == "remainder"
        assert parsed.base_town_norm == "以下に掲載がない場合"
        assert parsed.expanded_towns_norm == ()
        assert parsed.paren_detail == ""
        assert parsed.multi_postcode_flag is False

    def test_normal(self) -> None:
        parsed = parse_postal_row(_make_row("千住龍田町", municipality="13121", postcode="1200042"))
        assert parsed.category == "normal"
        assert parsed.base_town_norm == "千住竜田町"
        assert parsed.expanded_towns_norm == ("千住竜田町",)
        assert parsed.paren_detail == ""

    @pytest.mark.parametrize(
        ("town_raw", "expected_expanded"),
        [
            ("一ツ橋（１丁目）", ("一ツ橋1丁目",)),
            ("芝（１〜３丁目）", ("芝1丁目", "芝2丁目", "芝3丁目")),
            ("芝（1~3丁目）", ("芝1丁目", "芝2丁目", "芝3丁目")),
            ("芝（1-3丁目）", ("芝1丁目", "芝2丁目", "芝3丁目")),
            ("海岸（１、２丁目）", ("海岸1丁目", "海岸2丁目")),
            ("海岸（1・2丁目）", ("海岸1丁目", "海岸2丁目")),
            ("海岸（1,2丁目）", ("海岸1丁目", "海岸2丁目")),
            (
                "芝（1~5、7丁目）",
                ("芝1丁目", "芝2丁目", "芝3丁目", "芝4丁目", "芝5丁目", "芝7丁目"),
            ),
            ("一ツ橋（1丁目、2丁目）", ("一ツ橋1丁目", "一ツ橋2丁目")),
            ("芝（一〜三丁目）", ("芝1丁目", "芝2丁目", "芝3丁目")),
        ],
    )
    def test_chome_only_expansion(
        self,
        town_raw: str,
        expected_expanded: tuple[str, ...],
    ) -> None:
        parsed = parse_postal_row(_make_row(town_raw, multi_flag="1"))
        assert parsed.category == "chome_only"
        assert parsed.multi_postcode_flag is True
        assert parsed.expanded_towns_norm == expected_expanded
        assert parsed.paren_detail != ""

    @pytest.mark.parametrize(
        "town_raw",
        [
            "サンプル（1~19番地）",
            "戸山（その他）",
            "戸山（３丁目１８・２１番）",
            "サンプル（〇〇を除く）",
            "江戸川（１〜３丁目、４丁目１〜１４番）",
            "西瑞江（３丁目、４丁目３〜９番）",
            "西瑞江（４丁目１〜２番・１０〜２７番、５丁目）",
            "テスト（5~2丁目）",
        ],
    )
    def test_banchi_split(self, town_raw: str) -> None:
        parsed = parse_postal_row(_make_row(town_raw, multi_flag="1"))
        assert parsed.category == "banchi_split"
        assert parsed.expanded_towns_norm == ()
        assert parsed.paren_detail != ""

    @pytest.mark.parametrize(
        ("town_raw", "expected_filter"),
        [
            ("サンプル（丁目）", "with_chome"),
            ("サンプル（番地）", "without_chome"),
        ],
    )
    def test_chome_presence_filters(self, town_raw: str, expected_filter: str) -> None:
        parsed = parse_postal_row(_make_row(town_raw, multi_flag="1"))
        assert parsed.category == "normal"
        assert parsed.base_town_norm == "サンプル"
        assert parsed.expanded_towns_norm == ("サンプル",)
        assert parsed.chome_presence_filter == expected_filter

    @pytest.mark.parametrize(
        "town_raw",
        [
            "油屋町（蛸薬師通烏丸東入、蛸薬師通東洞院西入、東洞院通錦小路上る、東洞院通蛸薬師下る）",
            "菊屋町（堺町通四条上る、堺町通錦小路下る）",
        ],
    )
    def test_homonym_touri(self, town_raw: str) -> None:
        parsed = parse_postal_row(
            _make_row(
                town_raw,
                municipality="26104",
                postcode="6048146",
                pref_name="京都府",
                city_name="京都市中京区",
            )
        )
        assert parsed.category == "homonym_touri"
        assert parsed.expanded_towns_norm == ()
        assert parsed.paren_detail != ""

    def test_normal_excluding_next_buildings(self) -> None:
        parsed = parse_postal_row(_make_row("大手町（次のビルを除く）", postcode="1000004"))
        assert parsed.category == "normal"
        assert parsed.base_town_norm == "大手町"
        assert parsed.expanded_towns_norm == ("大手町",)
        assert parsed.paren_detail == "次のビルを除く"

    @pytest.mark.parametrize(
        "town_raw",
        [
            "霞が関霞が関ビル（１階）",
            "大手町ＪＡビル（１階）",
            "大手町ＪＡビル（地階・階層不明）",
            "西新宿住友ビル（高層棟）",
            "テストビル（Ｂ１）",
            "テストビル（地階）",
        ],
    )
    def test_building_floor(self, town_raw: str) -> None:
        parsed = parse_postal_row(_make_row(town_raw, postcode="1006801"))
        assert parsed.category == "building_floor"
        assert parsed.expanded_towns_norm == ()
        assert parsed.paren_detail != ""


class TestParseBanSpec:
    """Tests for parse_ban_spec across all real Tokyo 23 wards banchi_range specs."""

    @pytest.mark.parametrize(
        ("spec", "expected_nums", "expected_go_split"),
        [
            ("1番1〜23号、2番", frozenset({1, 2}), True),
            ("18・21番", frozenset({18, 21}), False),
            ("1〜14番", frozenset(range(1, 15)), False),
            ("3〜9番", frozenset(range(3, 10)), False),
            ("1〜2番・10〜27番", frozenset({1, 2} | set(range(10, 28))), False),
            ("1番1・2・3号、2番", frozenset({1, 2}), True),
            ("267、268番地", frozenset({267, 268}), False),
            ("55、57-6、60番地", frozenset({55, 57, 60}), True),
            ("55、57−6、60番地", frozenset({55, 57, 60}), True),
            ("55、57‐6、60番地", frozenset({55, 57, 60}), True),
            ("55、57–6、60番地", frozenset({55, 57, 60}), True),
            ("55、57—6、60番地", frozenset({55, 57, 60}), True),
            ("277の2、279の1、3〜5、281の2〜9番地", frozenset({3, 4, 5, 277, 279, 281}), True),
        ],
    )
    def test_real_specs(
        self,
        spec: str,
        expected_nums: frozenset[int],
        expected_go_split: bool,
    ) -> None:
        nums, has_go = parse_ban_spec(spec)
        assert nums == expected_nums
        assert has_go is expected_go_split


class TestBanchiSplitDetails:
    """Tests for whole_chomes_norm, partial_chome_rules, and is_other_catchall."""

    @pytest.mark.parametrize(
        ("town_raw", "expected_whole", "expected_partial", "expected_other"),
        [
            (
                "西早稲田（２丁目１番１〜２３号、２番）",
                (),
                (("西早稲田2丁目", "1番1〜23号、2番"),),
                False,
            ),
            ("西早稲田（その他）", (), (), True),
            ("戸山（３丁目１８・２１番）", (), (("戸山3丁目", "18・21番"),), False),
            ("戸山（その他）", (), (), True),
            (
                "江戸川（１〜３丁目、４丁目１〜１４番）",
                ("江戸川1丁目", "江戸川2丁目", "江戸川3丁目"),
                (("江戸川4丁目", "1〜14番"),),
                False,
            ),
            ("江戸川（その他）", (), (), True),
            (
                "西瑞江（３丁目、４丁目３〜９番）",
                ("西瑞江3丁目",),
                (("西瑞江4丁目", "3〜9番"),),
                False,
            ),
            (
                "西瑞江（４丁目１〜２番・１０〜２７番、５丁目）",
                ("西瑞江5丁目",),
                (("西瑞江4丁目", "1〜2番・10〜27番"),),
                False,
            ),
        ],
    )
    def test_tokyo23_banchi_split_rows(
        self,
        town_raw: str,
        expected_whole: tuple[str, ...],
        expected_partial: tuple[tuple[str, str], ...],
        expected_other: bool,
    ) -> None:
        parsed = parse_postal_row(_make_row(town_raw, multi_flag="1"))
        assert parsed.category == "banchi_split"
        assert parsed.whole_chomes_norm == expected_whole
        assert parsed.partial_chome_rules == expected_partial
        assert parsed.is_other_catchall is expected_other
