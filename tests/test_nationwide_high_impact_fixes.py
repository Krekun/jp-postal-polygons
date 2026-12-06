"""Regression tests for nationwide high-impact matching & spatial rules (M-16..M-18, S-12, S-13)."""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path

from shapely.geometry import box

from jp_postal_polygons.config import load_sources_config
from jp_postal_polygons.match import EstatFeatureMeta, run_matching
from jp_postal_polygons.normalize import normalize_text, parse_postal_row
from jp_postal_polygons.spatial_oaza import resolve_oaza_koaza_spatial


def _prow(muni: str, postcode: str, city: str, town: str):
    return parse_postal_row(
        [muni, postcode[:3], postcode, "", "", "", "", city, town, "0", "0", "0", "0", "0", "0"]
    )


def _feat(muni: str, row: int, key_code: str, s_name: str) -> EstatFeatureMeta:
    return EstatFeatureMeta(
        municipality=muni,
        source_row=row,
        key_code=key_code,
        s_name=s_name,
        s_name_norm=normalize_text(s_name),
        is_water_or_empty=False,
    )


def _write_mlit_19b_zip(
    raw_dir: Path,
    pref_code: str,
    rows: list[tuple[str, str, str, float, float]],
) -> None:
    oaza_dir = raw_dir / "mlit_oaza_isj"
    oaza_dir.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["市区町村コード", "市区町村名", "大字町丁目名", "経度", "緯度"])
    for muni, city_name, oaza_name, lon, lat in rows:
        writer.writerow([muni, city_name, oaza_name, f"{lon:.6f}", f"{lat:.6f}"])
    with zipfile.ZipFile(oaza_dir / f"{pref_code}000-19.0b.zip", "w") as zf:
        zf.writestr(f"{pref_code}000-19.0b.csv", buf.getvalue().encode("cp932"))


def _write_mlit_20a_zip(
    raw_dir: Path,
    pref_code: str,
    rows: list[tuple[str, str, str, str, float, float]],
) -> None:
    isj_dir = raw_dir / "mlit_isj"
    isj_dir.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["市区町村名", "大字・丁目名", "小字・通称名", "街区符号・地番", "経度", "緯度"]
    )
    for city_name, oaza_name, koaza_name, ban_raw, lon, lat in rows:
        writer.writerow([city_name, oaza_name, koaza_name, ban_raw, f"{lon:.6f}", f"{lat:.6f}"])
    with zipfile.ZipFile(isj_dir / f"{pref_code}000-20.0a.zip", "w") as zf:
        zf.writestr(f"{pref_code}000-20.0a.csv", buf.getvalue().encode("cp932"))


def test_m16_medial_oaza_stripping_without_medial_aza_false_positives() -> None:
    postal_rows = [
        # 41206 武雄市: 武雄町大字富岡宮埜町 -> 武雄町富岡 (should match)
        _prow("41206", "8430000", "武雄市", "以下に掲載がない場合"),
        _prow("41206", "8430024", "武雄市", "武雄町富岡"),
        # 41201 佐賀市: 諸富町大字大堂陣内 -> 諸富町大堂 (should match)
        _prow("41201", "8402100", "佐賀市", "以下に掲載がない場合"),
        _prow("41201", "8402104", "佐賀市", "諸富町大堂"),
        # 04207 名取市: 閖上字東須賀 MUST NOT match 閖上東 (medial 字 is NOT stripped)
        _prow("04207", "9811200", "名取市", "以下に掲載がない場合"),
        _prow("04207", "9811213", "名取市", "閖上"),
        _prow("04207", "9811204", "名取市", "閖上東"),
        # 04213 栗原市: 築館字富大沢 MUST NOT match 築館富
        _prow("04213", "9872200", "栗原市", "以下に掲載がない場合"),
        _prow("04213", "9872201", "栗原市", "築館富"),
        _prow("04213", "9872205", "栗原市", "築館"),
    ]
    feats = [
        _feat("41206", 0, "41206001", "武雄町大字富岡宮埜町"),
        _feat("41201", 0, "41201001", "諸富町大字大堂陣内"),
        _feat("04207", 0, "04207001", "閖上字東須賀"),
        _feat("04213", 0, "04213001", "築館字富大沢"),
    ]
    cw, _ = run_matching(
        feats,
        postal_rows,
        overrides={},
        wards={"41206": "武雄市", "41201": "佐賀市", "04207": "名取市", "04213": "栗原市"},
    )
    by_kc = {r.key_code: r for r in cw}
    assert by_kc["41206001"].postcode == "8430024"
    assert by_kc["41206001"].match_rule == "estat_oaza_prefix_medial_oaza"
    assert by_kc["41201001"].postcode == "8402104"
    assert by_kc["41201001"].match_rule == "estat_oaza_prefix_medial_oaza"
    # Competing child 閖上東/築館富 blocks parent 閖上/築館, AND medial 字 is NOT stripped:
    assert by_kc["04207001"].postcode == "9811200"
    assert by_kc["04207001"].match_tier == "tier3_remainder"
    assert by_kc["04213001"].postcode == "9872200"
    assert by_kc["04213001"].match_tier == "tier3_remainder"


def test_m17_inline_paren_in_town_and_cho_stem_with_guards() -> None:
    postal_rows = [
        # 26208 向日市: inline paren X(Y) must resolve via Y町, plus non-paren 物集女<koaza> -> 物集女町
        _prow("26208", "6170000", "向日市", "以下に掲載がない場合"),
        _prow("26208", "6170001", "向日市", "物集女町"),
        _prow("26208", "6170002", "向日市", "寺戸町"),
        _prow("26208", "6170003", "向日市", "森本町"),
        _prow("26208", "6170004", "向日市", "鶏冠井町"),
        # 33203 津山市: directional (北) must NOT match 北町
        _prow("33203", "7080000", "津山市", "以下に掲載がない場合"),
        _prow("33203", "7080001", "津山市", "北町"),
        _prow("33203", "7080002", "津山市", "坪井"),
        # 99001 synthetic: muni has BOTH 山野 and 山野町 -> MUST NOT map (山野) to 山野町
        _prow("99001", "9990000", "テスト市", "以下に掲載がない場合"),
        _prow("99001", "9990001", "テスト市", "山野"),
        _prow("99001", "9990002", "テスト市", "山野町"),
    ]
    feats = [
        _feat("26208", 0, "26208001", "寺戸（寺戸）七ノ坪"),
        _feat("26208", 1, "26208002", "寺戸（森本）"),
        _feat("26208", 2, "26208003", "向日（鶏冠井）荒内"),
        _feat("26208", 3, "26208004", "物集女森ノ上"),
        _feat("26208", 4, "26208005", "物集女中海道"),
        _feat("33203", 0, "33203001", "押入（北）"),
        _feat("99001", 0, "99001001", "旧村（山野）字一"),
    ]
    cw, _ = run_matching(
        feats,
        postal_rows,
        overrides={},
        wards={"26208": "向日市", "33203": "津山市", "99001": "テスト市"},
    )
    by_kc = {r.key_code: r for r in cw}
    assert by_kc["26208001"].postcode == "6170002"
    assert by_kc["26208001"].match_rule == "estat_inline_paren_in_town"
    # Critical: 寺戸（森本） routes to 森本町 (6170003), NOT 寺戸町 (6170002)!
    assert by_kc["26208002"].postcode == "6170003"
    assert by_kc["26208002"].match_rule == "estat_inline_paren_in_town"
    assert by_kc["26208003"].postcode == "6170004"
    assert by_kc["26208004"].postcode == "6170001"
    assert by_kc["26208004"].match_rule == "estat_oaza_prefix_cho_stem"
    assert by_kc["26208005"].postcode == "6170001"
    assert by_kc["26208005"].match_rule == "estat_oaza_prefix_cho_stem"
    # Negative controls:
    assert by_kc["33203001"].match_tier == "tier3_remainder"
    assert by_kc["99001001"].postcode != "9990002"
    assert by_kc["99001001"].match_tier == "tier3_remainder"


def test_m18_pure_koaza_other_catchall_with_numeric_and_prefix_guards() -> None:
    postal_rows = [
        # 04101 仙台市青葉区: pure-koaza 荒巻
        _prow("04101", "9800000", "仙台市青葉区", "以下に掲載がない場合"),
        _prow("04101", "9810945", "仙台市青葉区", "荒巻（西雷神、仁田谷地、坊主門）"),
        _prow("04101", "9800845", "仙台市青葉区", "荒巻（その他）"),
        # 02201 青森市: mixed numeric 滝沢（下川原１９０−１） -> MUST NOT route 滝沢字下川原 to catchall
        _prow("02201", "0300000", "青森市", "以下に掲載がない場合"),
        _prow("02201", "0300924", "青森市", "滝沢（下川原１９０−１）"),
        _prow("02201", "0300925", "青森市", "滝沢（その他）"),
        # 04207 名取市: mixed qualifier 下増田（南原無番地...） -> MUST NOT route 下増田字南原 to catchall
        _prow("04207", "9890000", "名取市", "以下に掲載がない場合"),
        _prow("04207", "9892401", "名取市", "下増田（南原無番地、仙台空港関係施設）"),
        _prow("04207", "9811203", "名取市", "下増田（その他）"),
    ]
    feats = [
        _feat("04101", 0, "04101001", "荒巻字青葉"),
        _feat("04101", 1, "04101002", "荒巻字三居沢"),
        _feat("02201", 0, "02201001", "大字滝沢字下川原"),
        _feat("04207", 0, "04207001", "下増田字南原"),
    ]
    cw, _ = run_matching(
        feats,
        postal_rows,
        overrides={},
        wards={"04101": "仙台市青葉区", "02201": "青森市", "04207": "名取市"},
    )
    by_kc = {r.key_code: r for r in cw}
    assert by_kc["04101001"].postcode == "9800845"
    assert by_kc["04101001"].match_rule == "postal_koaza_other_catchall"
    assert by_kc["04101002"].postcode == "9800845"
    assert by_kc["04101002"].match_rule == "postal_koaza_other_catchall"
    assert by_kc["02201001"].match_tier == "tier3_remainder"
    assert by_kc["04207001"].match_tier == "tier3_remainder"


def test_s12_mlit_20a_koaza_normal_parent_rescue_sendai_iwakiri(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw"
    _write_mlit_20a_zip(
        raw_dir,
        "04",
        [
            ("仙台市宮城野区", "岩切", "三所南", "10", 140.930, 38.305),
            ("仙台市宮城野区", "岩切", "三所南", "11", 140.931, 38.306),
            # Competing child 岩切分台 should NOT collapse back to 岩切
            ("仙台市宮城野区", "岩切", "分台", "1", 140.945, 38.310),
        ],
    )
    postal_rows = [
        _prow("04102", "9830000", "仙台市宮城野区", "以下に掲載がない場合"),
        _prow("04102", "9830821", "仙台市宮城野区", "岩切"),
        _prow("04102", "9830828", "仙台市宮城野区", "岩切分台"),
        _prow("04102", "9830811", "仙台市宮城野区", "小田原清水沼通"),  # unmatched trigger
    ]
    feats = [
        _feat("04102", 0, "04102004202", "岩切字三所南"),
    ]
    geoms = {("04102", 0): box(140.925, 38.300, 140.935, 38.310)}
    wards = {"04102": "仙台市宮城野区"}
    cw, ps = run_matching(feats, postal_rows, overrides={}, wards=wards)
    assert cw[0].match_tier == "tier3_remainder"

    cw2, _ps2, pieces, summary = resolve_oaza_koaza_spatial(
        crosswalk=cw,
        postal_status=ps,
        geometries=geoms,
        postal_rows=postal_rows,
        raw_dir=raw_dir,
        ward_names=wards,
        sources=load_sources_config(),
        municipality_crosswalk=(),
    )
    assert pieces == []
    assert summary["remainder_rescued_1to1"] == 1
    assert cw2[0].postcode == "9830821"
    assert cw2[0].match_tier == "tier2_oaza_spatial"


def test_s13_pass_sb2_interior_cluster_split_and_outlier_guards(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw"
    # Host polygon: (138.640, 35.170) .. (138.660, 35.190) (~1.8 km x 2.2 km)
    _write_mlit_19b_zip(
        raw_dir,
        "22",
        [
            ("22210", "富士市", "入山瀬", 138.645, 35.175),
            ("22210", "富士市", "天間", 138.655, 35.185),  # > 15m strictly inside
            ("22210", "富士市", "境界町", 138.64004, 35.180),  # ~3.6m from west edge (< 15m)
            ("22210", "富士市", "少数町", 138.650, 35.180),  # > 15m inside, but only 2 20a pts
        ],
    )
    rows_20a = [("富士市", "入山瀬", "", str(i), 138.644 + i * 0.0002, 35.175) for i in range(1, 7)]
    rows_20a.extend(
        [("富士市", "天間", "", str(i), 138.654 + i * 0.0002, 35.185) for i in range(1, 7)]
    )
    rows_20a.extend(
        [("富士市", "境界町", "", str(i), 138.6401 + i * 0.0001, 35.180) for i in range(1, 7)]
    )
    rows_20a.extend(
        [("富士市", "少数町", "", str(i), 138.650 + i * 0.0001, 35.180) for i in range(1, 3)]
    )
    _write_mlit_20a_zip(raw_dir, "22", rows_20a)

    postal_rows = [
        _prow("22210", "4170000", "富士市", "以下に掲載がない場合"),
        _prow("22210", "4190204", "富士市", "入山瀬"),
        _prow("22210", "4190205", "富士市", "天間"),
        _prow("22210", "4190291", "富士市", "境界町"),
        _prow("22210", "4190292", "富士市", "少数町"),
    ]
    feats = [_feat("22210", 0, "222101320", "入山瀬")]
    geoms = {("22210", 0): box(138.640, 35.170, 138.660, 35.190)}
    wards = {"22210": "富士市"}
    cw, ps = run_matching(feats, postal_rows, overrides={}, wards=wards)
    assert cw[0].postcode == "4190204"

    cw2, ps2, pieces, summary = resolve_oaza_koaza_spatial(
        crosswalk=cw,
        postal_status=ps,
        geometries=geoms,
        postal_rows=postal_rows,
        raw_dir=raw_dir,
        ward_names=wards,
        sources=load_sources_config(),
        municipality_crosswalk=(),
    )
    assert summary["parent_cluster_split_features"] == 1
    assert cw2[0].match_tier == "oaza_spatial_split"
    assert cw2[0].match_rule == "mlit_oaza_parent_cluster_split"
    assert cw2[0].conflict_postcodes == "4190204;4190205"

    piece_pcs = {p.postcode for p in pieces}
    assert piece_pcs == {"4190204", "4190205"}
    status_by_pc = {r.postcode: r.status for r in ps2}
    assert status_by_pc["4190204"] == "matched"
    assert status_by_pc["4190205"] == "matched"
    assert status_by_pc["4190291"] == "unmatched"  # < 15m boundary point rejected
    assert status_by_pc["4190292"] == "unmatched"  # < 5 MLIT 20.0a points rejected
