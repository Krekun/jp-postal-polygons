"""Regression tests for Step Q2 (P1 text passes, MLIT 19.0b spatial split, 20.0a koaza column, leak metrics)."""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path

from shapely.geometry import Polygon

from jp_postal_polygons.config import load_sources_config
from jp_postal_polygons.match import EstatFeatureMeta, run_matching
from jp_postal_polygons.normalize import ParsedPostalRow, normalize_text, parse_postal_row
from jp_postal_polygons.population import build_census_allocation
from jp_postal_polygons.report import generate_reports
from jp_postal_polygons.spatial_oaza import resolve_oaza_koaza_spatial
from jp_postal_polygons.split_banchi import build_split_rules, load_mlit_block_points


def _prow(muni: str, postcode: str, city: str, town: str) -> ParsedPostalRow:
    return parse_postal_row(
        [muni, postcode[:3], postcode, "", "", "", "", city, town, "0", "0", "0", "0", "0", "0"]
    )


def test_pass26_koaza_paren_inline_paren_and_aza_parent() -> None:
    # Covers M-5:
    # - 36468 Tsurugi: banchi_split paren koaza matched directly via 貞光字馬出
    # - 26210 Yawata: inline paren stripped (八幡（八幡）大谷 -> 八幡大谷) & before-paren (上奈良（有都）サグリ前 -> 上奈良)
    #   with guard ensuring 八幡（八幡）別町 does NOT collapse into 八幡 when 八幡大谷 child exists
    # - 07208 Kitakata / 04213 Kurihara: 字 parent & longest koaza prefix fallback
    postal_rows = [
        _prow("36468", "7794101", "美馬郡つるぎ町", "貞光（馬出、大須賀）"),
        _prow("26210", "6148046", "八幡市", "八幡大谷"),
        _prow("26210", "6148001", "八幡市", "八幡"),
        _prow("26210", "6148294", "八幡市", "上奈良"),
        _prow("07208", "9660004", "喜多方市", "岩月町喜多方"),
        _prow("04213", "9872301", "栗原市", "一迫嶋躰"),
        _prow("04213", "9872302", "栗原市", "一迫真坂"),
    ]
    feats = [
        EstatFeatureMeta("36468", 0, "36468001", "貞光字馬出", normalize_text("貞光字馬出"), False),
        EstatFeatureMeta(
            "26210", 0, "26210001", "八幡（八幡）大谷", normalize_text("八幡（八幡）大谷"), False
        ),
        EstatFeatureMeta(
            "26210",
            1,
            "26210002",
            "上奈良（有都）サグリ前",
            normalize_text("上奈良（有都）サグリ前"),
            False,
        ),
        EstatFeatureMeta(
            "07208",
            0,
            "07208001",
            "岩月町喜多方字北沢ノ目",
            normalize_text("岩月町喜多方字北沢ノ目"),
            False,
        ),
        EstatFeatureMeta(
            "04213", 0, "04213001", "一迫字嶋躰境田前", normalize_text("一迫字嶋躰境田前"), False
        ),
    ]
    cw, _ = run_matching(feats, postal_rows, overrides={})
    by_kc = {r.key_code: r for r in cw}

    assert by_kc["36468001"].postcode == "7794101"
    assert by_kc["36468001"].match_rule == "postal_koaza_paren_match"
    assert by_kc["26210001"].postcode == "6148046"
    assert by_kc["26210001"].match_rule == "estat_inline_paren_strip"
    assert by_kc["26210002"].postcode == "6148294"
    assert by_kc["26210002"].match_rule == "estat_before_paren_parent"
    assert by_kc["07208001"].postcode == "9660004"
    assert by_kc["07208001"].match_rule == "estat_aza_parent"
    assert by_kc["04213001"].postcode == "9872301"
    assert by_kc["04213001"].match_rule == "estat_koaza_prefix_parent"


def test_pass27_postal_heisei_prefix_strip_and_collision_guard() -> None:
    # Covers M-6: 18210 Sakai / 03215 Oshu style reverse prefix stripping with collision safety
    postal_rows = [
        _prow("18210", "9100200", "坂井市", "以下に掲載がない場合"),
        _prow("18210", "9100203", "坂井市", "丸岡町山口"),
        _prow("18210", "9100204", "坂井市", "丸岡町山竹田"),
        _prow("18210", "9100206", "坂井市", "丸岡町川上"),
        _prow("18210", "9100299", "坂井市", "丸岡町新庄"),  # collides with 坂井町新庄
        _prow("18210", "9190599", "坂井市", "坂井町新庄"),
    ]
    feats = [
        EstatFeatureMeta("18210", 0, "18210001", "山口", "山口", False),
        EstatFeatureMeta("18210", 1, "18210002", "山竹田", "山竹田", False),
        EstatFeatureMeta("18210", 2, "18210003", "川上", "川上", False),
        EstatFeatureMeta("18210", 3, "18210004", "新庄", "新庄", False),
    ]
    cw, _ = run_matching(feats, postal_rows, overrides={})
    by_kc = {r.key_code: r for r in cw}
    assert by_kc["18210001"].postcode == "9100203"
    assert by_kc["18210002"].postcode == "9100204"
    assert by_kc["18210003"].postcode == "9100206"
    assert all(
        by_kc[k].match_tier == "tier2_postal_prefix_strip"
        for k in ("18210001", "18210002", "18210003")
    )
    # Colliding "新庄" MUST NOT be guessed in Pass 2.7
    assert by_kc["18210004"].match_tier == "tier3_remainder"


def test_spatial_oaza_pass_sa_sb_and_safety_guards(tmp_path: Path) -> None:
    # Covers S-6 (remainder rescue + river drift block) & S-7 (parent koaza split + neighbor block)
    postal_rows = [
        _prow("23220", "4920000", "稲沢市", "以下に掲載がない場合"),
        _prow("23220", "4928008", "稲沢市", "赤池町"),
        _prow("23220", "4928004", "稲沢市", "赤池裏田町"),
        _prow("23220", "4928167", "稲沢市", "長束町"),
        _prow(
            "23220", "4928223", "稲沢市", "奥田井之下町"
        ),  # unrelated neighbor inside 長束町 bbox
        _prow("23220", "4928991", "稲沢市", "坂井新庄"),
    ]
    # e-Stat features:
    # 0: 赤池町 (matched 4928008, contains child 赤池裏田町 point -> should split via Pass S-B)
    # 1: 長束町 (matched 4928167, contains unrelated 奥田井之下町 point -> MUST NOT split)
    # 2: 新庄 (tier3_remainder, contains 坂井新庄 point -> rescued 1to1 via Pass S-A)
    # 3: 河川敷 (tier3_remainder, contains matched 4928008 only & name unrelated -> MUST NOT drift)
    feats = [
        EstatFeatureMeta(
            "23220",
            0,
            "23220001",
            "赤池町",
            "赤池町",
            False,
            source_municipality="23220",
            jinko=200,
            setai=80,
        ),
        EstatFeatureMeta(
            "23220",
            1,
            "23220002",
            "長束町",
            "長束町",
            False,
            source_municipality="23220",
            jinko=100,
            setai=40,
        ),
        EstatFeatureMeta(
            "23220",
            2,
            "23220003",
            "新庄",
            "新庄",
            False,
            source_municipality="23220",
            jinko=50,
            setai=20,
        ),
        EstatFeatureMeta(
            "23220",
            3,
            "23220004",
            "河川敷",
            "河川敷",
            False,
            source_municipality="23220",
            jinko=0,
            setai=0,
        ),
    ]
    geoms = {
        ("23220", 0): Polygon([(136.80, 35.25), (136.82, 35.25), (136.82, 35.26), (136.80, 35.26)]),
        ("23220", 1): Polygon([(136.83, 35.25), (136.85, 35.25), (136.85, 35.26), (136.83, 35.26)]),
        ("23220", 2): Polygon([(136.86, 35.25), (136.88, 35.25), (136.88, 35.26), (136.86, 35.26)]),
        ("23220", 3): Polygon([(136.89, 35.25), (136.91, 35.25), (136.91, 35.26), (136.89, 35.26)]),
    }
    cw, ps = run_matching(feats, postal_rows, overrides={}, wards={"23220": "稲沢市"})

    raw_dir = tmp_path / "raw"
    oaza_dir = raw_dir / "mlit_oaza_isj"
    oaza_dir.mkdir(parents=True)
    buf = io.StringIO()
    writer = csv.DictWriter(
        buf,
        fieldnames=["都道府県名", "市区町村コード", "市区町村名", "大字町丁目名", "経度", "緯度"],
    )
    writer.writeheader()
    for t, lon, lat in [
        ("赤池町", "136.805", "35.255"),
        ("赤池裏田町", "136.815", "35.255"),
        ("長束町", "136.835", "35.255"),
        ("奥田井之下町", "136.845", "35.255"),
        ("坂井新庄", "136.870", "35.255"),
        ("赤池町", "136.900", "35.255"),
    ]:
        writer.writerow(
            {
                "都道府県名": "愛知県",
                "市区町村コード": "23220",
                "市区町村名": "稲沢市",
                "大字町丁目名": t,
                "経度": lon,
                "緯度": lat,
            }
        )
    with zipfile.ZipFile(oaza_dir / "23000-19.0b.zip", "w") as zf:
        zf.writestr("23_19b.csv", buf.getvalue().encode("cp932"))

    new_cw, new_ps, pieces, summary = resolve_oaza_koaza_spatial(
        crosswalk=cw,
        postal_status=ps,
        geometries=geoms,
        postal_rows=postal_rows,
        raw_dir=raw_dir,
        ward_names={"23220": "稲沢市"},
        sources=load_sources_config(),
        municipality_crosswalk=[],
    )
    by_kc = {r.key_code: r for r in new_cw}
    assert by_kc["23220001"].match_tier == "oaza_spatial_split"
    assert by_kc["23220001"].match_rule == "mlit_oaza_parent_koaza_split"
    assert {p.postcode for p in pieces if p.source_row == 0} == {"4928008", "4928004"}
    assert by_kc["23220002"].postcode == "4928167"  # NOT split by 奥田井之下町!
    assert by_kc["23220003"].postcode == "4928991"  # 坂井新庄 rescued 1to1!
    assert by_kc["23220003"].match_tier == "tier2_oaza_spatial"
    assert by_kc["23220004"].match_tier == "tier3_remainder"  # 河川敷 protected from drift!
    assert summary["remainder_rescued_1to1"] == 1
    assert summary["parent_koaza_split_features"] == 1

    # Verify leaked remainder population tracks remaining leaked remainder munis cleanly
    leaked_munis = {
        r.municipality
        for r in new_ps
        if r.status == "unmatched"
        and r.category not in ("building_floor", "remainder", "homonym_touri")
    }
    _, _, pop_sum = build_census_allocation(
        estat_features=feats,
        crosswalk=new_cw,
        geometries=geoms,
        split_pieces=pieces,
        census_year=2020,
        postal_version="2026.12",
        dataset_version="v2026.12",
        leaked_remainder_munis=leaked_munis,
    )
    assert pop_sum["conservation_violations"] == 0
    report_metrics = generate_reports(
        new_cw,
        new_ps,
        {"valid_features": 4, "invalid_features": 0},
        tmp_path / "rep",
        extra_resolved_codes={(p.municipality, p.postcode) for p in pieces},
    )
    assert report_metrics["overall"]["remainder_leaked_features"] == 1


def test_mlit_20a_koaza_column_matching(tmp_path: Path) -> None:
    # Covers S-8: MLIT 20.0a 小字・通称名 column matching for paren-koaza towns
    postal_rows = [
        _prow("36468", "7794101", "美馬郡つるぎ町", "貞光（馬出、大須賀）"),
        _prow("36468", "7794102", "美馬郡つるぎ町", "貞光（大坊、西山）"),
    ]
    feats = [
        EstatFeatureMeta("36468", 0, "36468001", "貞光", "貞光", False),
    ]
    cw, _ = run_matching(feats, postal_rows, overrides={}, wards={"36468": "美馬郡つるぎ町"})
    assert cw[0].match_tier == "banchi_split_deferred"

    _, rules = build_split_rules(cw, postal_rows, ward_names={"36468": "美馬郡つるぎ町"})
    assert len(rules[("36468", "貞光")].koaza_rules) == 4

    mlit_zip = tmp_path / "36000-20.0a.zip"
    buf = io.StringIO()
    writer = csv.DictWriter(
        buf,
        fieldnames=["市区町村名", "大字・丁目名", "小字・通称名", "街区符号・地番", "経度", "緯度"],
    )
    writer.writeheader()
    writer.writerow(
        {
            "市区町村名": "美馬郡つるぎ町",
            "大字・丁目名": "貞光",
            "小字・通称名": "字馬出",
            "街区符号・地番": "",
            "経度": "134.050",
            "緯度": "34.030",
        }
    )
    writer.writerow(
        {
            "市区町村名": "美馬郡つるぎ町",
            "大字・丁目名": "貞光",
            "小字・通称名": "大坊",
            "街区符号・地番": "",
            "経度": "134.060",
            "緯度": "34.030",
        }
    )
    with zipfile.ZipFile(mlit_zip, "w") as zf:
        zf.writestr("36_20a.csv", buf.getvalue().encode("cp932"))

    pts = load_mlit_block_points(mlit_zip, rules, {"36468": "美馬郡つるぎ町"})
    assert [(p.ban_raw, p.postcode) for p in pts] == [("字馬出", "7794101"), ("大坊", "7794102")]
