"""Unit tests for Digital Agency ABR spatial resolution (spatial_abr.py)."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from pathlib import Path

from shapely.geometry import box

from jp_postal_polygons.config import SourcesConfig, load_sources_config
from jp_postal_polygons.match import (
    CrosswalkRecord,
    EstatFeatureMeta,
    build_postal_status_records,
    run_matching,
)
from jp_postal_polygons.normalize import normalize_text, parse_postal_row
from jp_postal_polygons.spatial_abr import load_abr_town_points, resolve_kyoto_touri_with_abr


def _prow(muni: str, postcode: str, city: str, town: str):
    return parse_postal_row(
        [muni, postcode[:3], postcode, "", "", "", "", city, town, "0", "0", "0", "0", "0", "0"]
    )


def _write_abr_zips(
    raw_dir: Path,
    pref_code: str,
    town_rows: list[dict[str, str]],
    pos_rows: list[dict[str, str]],
) -> None:
    town_dir = raw_dir / "abr_town"
    pos_dir = raw_dir / "abr_town_pos"
    town_dir.mkdir(parents=True, exist_ok=True)
    pos_dir.mkdir(parents=True, exist_ok=True)

    town_fields = [
        "lg_code",
        "machiaza_id",
        "oaza_cho",
        "chome",
        "ablt_date",
        "post_code",
    ]
    t_buf = io.StringIO()
    tw = csv.DictWriter(t_buf, fieldnames=town_fields)
    tw.writeheader()
    for row in town_rows:
        tw.writerow({k: row.get(k, "") for k in town_fields})
    with zipfile.ZipFile(town_dir / f"mt_town_pref{pref_code}.csv.zip", "w") as zf:
        zf.writestr(f"mt_town_pref{pref_code}.csv", t_buf.getvalue().encode("utf-8-sig"))

    pos_fields = ["lg_code", "machiaza_id", "rep_lon", "rep_lat", "rep_srid"]
    p_buf = io.StringIO()
    pw = csv.DictWriter(p_buf, fieldnames=pos_fields)
    pw.writeheader()
    for row in pos_rows:
        pw.writerow({k: row.get(k, "") for k in pos_fields})
    with zipfile.ZipFile(pos_dir / f"mt_town_pos_pref{pref_code}.csv.zip", "w") as zf:
        zf.writestr(f"mt_town_pos_pref{pref_code}.csv", p_buf.getvalue().encode("utf-8-sig"))


def test_sources_config_backwards_compatible_without_abr_keys(tmp_path: Path) -> None:
    minimal_path = tmp_path / "sources.json"
    minimal_path.write_text(
        json.dumps(
            {
                "estat_year": 2020,
                "estat_survey_id": "A002005212020",
                "estat_raw_subdir": "estat_2020",
                "estat_manifest_key": "estat_2020",
                "mlit_isj_version": "20.0a",
                "mlit_isj_raw_subdir": "mlit_isj",
                "mlit_oaza_isj_version": "19.0b",
                "mlit_oaza_isj_raw_subdir": "mlit_oaza_isj",
                "release_schema_version": "1.0.0",
                "algorithm_version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )
    cfg = load_sources_config(minimal_path)
    assert isinstance(cfg, SourcesConfig)
    assert cfg.abr_town_raw_subdir == "abr_town"
    assert cfg.abr_town_pos_raw_subdir == "abr_town_pos"


def test_abr_noop_when_archives_absent(tmp_path: Path) -> None:
    postal_rows = [
        _prow("26104", "6048012", "京都市中京区", "梅之木町（木屋町通御池下る）"),
        _prow("26104", "6040905", "京都市中京区", "梅之木町（その他）"),
    ]
    feats = [
        EstatFeatureMeta(
            "26104",
            0,
            "26104020015",
            "銅駝梅之木町",
            normalize_text("銅駝梅之木町"),
            False,
            kihon1="020",
        )
    ]
    cw, ps = run_matching(feats, postal_rows, overrides={}, wards={"26104": "京都市中京区"})
    geoms = {("26104", 0): box(135.768, 35.008, 135.770, 35.010)}

    assert load_abr_town_points(tmp_path / "raw", ["26"], {"26104"}, load_sources_config()) == []
    upd_cw, upd_ps, pieces, metrics = resolve_kyoto_touri_with_abr(
        crosswalk=cw,
        postal_status=ps,
        geometries=geoms,
        postal_rows=postal_rows,
        raw_dir=tmp_path / "raw",
        ward_names={"26104": "京都市中京区"},
        sources=load_sources_config(),
    )
    assert upd_cw == cw
    assert upd_ps == ps
    assert pieces == []
    assert metrics["abr_points_loaded"] == 0


def test_abr_pip_oaza_guard_kigo_e_multi_postcode_and_status(tmp_path: Path) -> None:
    # Tests:
    # 1. KIGO_E multipart atomic grouping (梅之木町 sr=0,1 -> both get 6048012)
    # 2. oaza_cho equality guard (wrong oaza_cho point inside polygon MUST NOT match)
    # 3. Semi-colon multi-postcode row (6008056;6008060) stays homonym_touri_deferred
    # 4. Status transitions: homonym_touri -> matched, sibling banchi_split (その他) -> matched
    postal_rows = [
        _prow("26104", "6048012", "京都市中京区", "梅之木町（木屋町通御池下る）"),
        _prow("26104", "6040905", "京都市中京区", "梅之木町（その他）"),
        _prow("26104", "6048099", "京都市中京区", "梅之木町（河原町通御池下る）"),
        _prow("26104", "6048011", "京都市中京区", "別町（御池通）"),
        _prow("26106", "6008056", "京都市下京区", "高辻町（高辻通烏丸東入）"),
        _prow("26106", "6008060", "京都市下京区", "高辻町（高辻通東洞院西入）"),
    ]
    feats = [
        EstatFeatureMeta(
            "26104",
            0,
            "26104020015",
            "銅駝梅之木町",
            normalize_text("銅駝梅之木町"),
            False,
            kihon1="020",
            kigo_e="E1",
        ),
        EstatFeatureMeta(
            "26104",
            1,
            "26104020015",
            "銅駝梅之木町",
            normalize_text("銅駝梅之木町"),
            False,
            kihon1="020",
            kigo_e="E2",
        ),
        EstatFeatureMeta(
            "26104",
            2,
            "26104020099",
            "銅駝梅之木町",
            normalize_text("銅駝梅之木町"),
            False,
            kihon1="020",
        ),
        EstatFeatureMeta("26106", 0, "26106001001", "高辻町", normalize_text("高辻町"), False),
    ]
    cw, ps = run_matching(
        feats,
        postal_rows,
        overrides={},
        wards={"26104": "京都市中京区", "26106": "京都市下京区"},
    )
    # Mark feat 0 and 1 as KIGO_E parts of 26104020015, feat 2 has wrong-town point inside
    geoms = {
        ("26104", 0): box(135.768, 35.008, 135.769, 35.009),
        ("26104", 1): box(135.770, 35.008, 135.771, 35.009),
        ("26104", 2): box(135.775, 35.008, 135.776, 35.009),
        ("26106", 0): box(135.760, 35.000, 135.762, 35.002),
    }

    raw_dir = tmp_path / "raw"
    _write_abr_zips(
        raw_dir,
        "26",
        town_rows=[
            # Falls inside part 0 of 26104020015 (E1) -> resolves E1+E2 atomically
            {
                "lg_code": "261041",
                "machiaza_id": "0042000",
                "oaza_cho": "梅之木町",
                "post_code": "6048012",
            },
            # Falls inside feat 2, but oaza_cho is 別町 (MUST be rejected by oaza_cho guard)
            {
                "lg_code": "261041",
                "machiaza_id": "0099000",
                "oaza_cho": "別町",
                "post_code": "6040905",
            },
            # Multi-postcode row inside 26106001001 -> MUST defer
            {
                "lg_code": "261068",
                "machiaza_id": "0001000",
                "oaza_cho": "高辻町",
                "post_code": "6008056;6008060",
            },
        ],
        pos_rows=[
            {
                "lg_code": "261041",
                "machiaza_id": "0042000",
                "rep_lon": "135.7685",
                "rep_lat": "35.0085",
                "rep_srid": "EPSG:4612",
            },
            {
                "lg_code": "261041",
                "machiaza_id": "0099000",
                "rep_lon": "135.7755",
                "rep_lat": "35.0085",
                "rep_srid": "EPSG:6668",
            },
            {
                "lg_code": "261068",
                "machiaza_id": "0001000",
                "rep_lon": "135.7610",
                "rep_lat": "35.0010",
                "rep_srid": "EPSG:4612",
            },
        ],
    )

    upd_cw, upd_ps, pieces, metrics = resolve_kyoto_touri_with_abr(
        crosswalk=cw,
        postal_status=ps,
        geometries=geoms,
        postal_rows=postal_rows,
        raw_dir=raw_dir,
        ward_names={"26104": "京都市中京区", "26106": "京都市下京区"},
        sources=load_sources_config(),
    )
    assert pieces == []
    assert upd_cw[0].postcode == "6048012"
    assert upd_cw[1].postcode == "6048012"
    assert upd_cw[0].match_tier == "tier2_abr_touri_spatial"
    assert upd_cw[1].match_rule == "abr_touri_pip"
    # feat 2 had only a 別町 point inside -> blocked by oaza_cho guard!
    assert upd_cw[2].match_tier == "homonym_touri_deferred"
    # feat 3 had multi-postcode ABR point -> stays deferred!
    assert upd_cw[3].match_tier == "homonym_touri_deferred"
    assert metrics["touri_pip_units"] == 1
    assert metrics["touri_pip_features"] == 2
    assert metrics["touri_multi_postcode_deferred_units"] == 1

    ps_by_pc = {r.postcode: r for r in upd_ps}
    assert ps_by_pc["6048012"].status == "matched"
    assert ps_by_pc["6008056"].status == "homonym_touri_deferred"
    assert ps_by_pc["6008060"].status == "homonym_touri_deferred"

    # Also verify sibling banchi_split (その他) transitions to matched when resolved via tier2_abr_touri_spatial
    sibling_cw = [
        CrosswalkRecord(
            municipality="26104",
            ward_name="京都市中京区",
            source_row=0,
            key_code="26104020015",
            s_name="銅駝梅之木町",
            s_name_norm="銅駝梅の木町",
            postcode="6040905",
            match_tier="tier2_abr_touri_spatial",
            match_rule="abr_touri_pip",
            conflict_postcodes="",
        )
    ]
    sib_ps = build_postal_status_records(sibling_cw, postal_rows, wards={"26104": "京都市中京区"})
    assert {r.postcode: r.status for r in sib_ps}["6040905"] == "matched"


def test_abr_snap_20m_and_bijection_last1(tmp_path: Path) -> None:
    # 3 units of 鷹司町 sharing exact candidate set {6028001, 6028002, 6028003}:
    # - Unit 0: PiP resolves 6028001
    # - Unit 1: 10m outside polygon -> Pass ABR-2 snap_20m resolves 6028002
    # - Unit 2: No point within 20m -> Pass ABR-3 bijection_last1 resolves 6028003
    # Also test a >20m point does NOT snap when bijection is ineligible (different town with 2 cands & 2 pts check).
    postal_rows = [
        _prow("26102", "6028001", "京都市上京区", "鷹司町（烏丸通東入）"),
        _prow("26102", "6028002", "京都市上京区", "鷹司町（室町通下る）"),
        _prow("26102", "6028003", "京都市上京区", "鷹司町（新町通西入）"),
        _prow("26102", "6028101", "京都市上京区", "遠町（堀川通上る）"),
        _prow("26102", "6028102", "京都市上京区", "遠町（堀川通下る）"),
    ]
    feats = [
        EstatFeatureMeta("26102", 0, "26102001001", "鷹司町", "鷹司町", False),
        EstatFeatureMeta("26102", 1, "26102001002", "鷹司町", "鷹司町", False),
        EstatFeatureMeta("26102", 2, "26102001003", "鷹司町", "鷹司町", False),
        EstatFeatureMeta("26102", 3, "26102002001", "遠町", "遠町", False),
    ]
    cw, ps = run_matching(feats, postal_rows, overrides={}, wards={"26102": "京都市上京区"})
    # Unit 1 sits at lat 35.02000..35.02100; 10m north is ~35.02109 (~10m at 35N)
    # 50m north is ~35.02145 (~50m)
    geoms = {
        ("26102", 0): box(135.750, 35.020, 135.751, 35.021),
        ("26102", 1): box(135.752, 35.020, 135.753, 35.021),
        ("26102", 2): box(135.755, 35.020, 135.756, 35.021),
        ("26102", 3): box(135.760, 35.020, 135.761, 35.021),
    }

    raw_dir = tmp_path / "raw"
    _write_abr_zips(
        raw_dir,
        "26",
        town_rows=[
            {
                "lg_code": "261024",
                "machiaza_id": "0001000",
                "oaza_cho": "鷹司町",
                "post_code": "6028001",
            },
            {
                "lg_code": "261024",
                "machiaza_id": "0002000",
                "oaza_cho": "鷹司町",
                "post_code": "6028002",
            },
            # 遠町 point is ~50m away -> must NOT snap via snap_20m
            {
                "lg_code": "261024",
                "machiaza_id": "0003000",
                "oaza_cho": "遠町",
                "post_code": "6028101",
            },
        ],
        pos_rows=[
            {
                "lg_code": "261024",
                "machiaza_id": "0001000",
                "rep_lon": "135.7505",
                "rep_lat": "35.0205",
                "rep_srid": "EPSG:4612",
            },
            {
                "lg_code": "261024",
                "machiaza_id": "0002000",
                "rep_lon": "135.7525",
                "rep_lat": "35.02109",
                "rep_srid": "EPSG:4612",
            },
            {
                "lg_code": "261024",
                "machiaza_id": "0003000",
                "rep_lon": "135.7605",
                "rep_lat": "35.02145",
                "rep_srid": "EPSG:4612",
            },
        ],
    )

    upd_cw, _, _, metrics = resolve_kyoto_touri_with_abr(
        crosswalk=cw,
        postal_status=ps,
        geometries=geoms,
        postal_rows=postal_rows,
        raw_dir=raw_dir,
        ward_names={"26102": "京都市上京区"},
        sources=load_sources_config(),
    )
    by_kc = {r.key_code: r for r in upd_cw}
    assert by_kc["26102001001"].postcode == "6028001"
    assert by_kc["26102001001"].match_rule == "abr_touri_pip"
    assert by_kc["26102001002"].postcode == "6028002"
    assert by_kc["26102001002"].match_rule == "abr_touri_snap_20m"
    assert by_kc["26102001003"].postcode == "6028003"
    assert by_kc["26102001003"].match_rule == "abr_touri_bijection_last1"
    assert by_kc["26102002001"].match_tier == "homonym_touri_deferred"
    assert metrics["touri_snap_units"] == 1
    assert metrics["touri_bijection_units"] == 1


def test_abr_absorbed_town_split_with_mlit_guard(tmp_path: Path) -> None:
    postal_rows = [
        _prow("26105", "6050052", "京都市東山区", "粟田口華頂町"),
        _prow("26105", "6050045", "京都市東山区", "谷川町"),
    ]
    feats = [
        EstatFeatureMeta(
            "26105",
            0,
            "26105011035",
            "粟田粟田口華頂町",
            normalize_text("粟田粟田口華頂町"),
            False,
            kihon1="011",
        )
    ]
    cw, ps = run_matching(feats, postal_rows, overrides={}, wards={"26105": "京都市東山区"})
    geoms = {("26105", 0): box(135.785, 35.005, 135.795, 35.015)}

    raw_dir = tmp_path / "raw"
    _write_abr_zips(
        raw_dir,
        "26",
        town_rows=[
            {
                "lg_code": "261050",
                "machiaza_id": "0122000",
                "oaza_cho": "谷川町",
                "post_code": "6050045",
            },
        ],
        pos_rows=[
            {
                "lg_code": "261050",
                "machiaza_id": "0122000",
                "rep_lon": "135.787",
                "rep_lat": "35.008",
                "rep_srid": "EPSG:4612",
            },
        ],
    )

    # First run WITHOUT MLIT 20.0a -> strict confirmation guard must prevent splitting!
    upd_cw_no_mlit, _, pieces_no_mlit, _ = resolve_kyoto_touri_with_abr(
        crosswalk=cw,
        postal_status=ps,
        geometries=geoms,
        postal_rows=postal_rows,
        raw_dir=raw_dir,
        ward_names={"26105": "京都市東山区"},
        sources=load_sources_config(),
    )
    assert pieces_no_mlit == []
    assert upd_cw_no_mlit[0].postcode == "6050052"

    # Now add MLIT 20.0a archive with both 粟田口華頂町 and 谷川町 points inside parent_geom
    mlit_dir = raw_dir / "mlit_isj"
    mlit_dir.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["市区町村名", "大字・丁目名", "小字・通称名", "街区符号・地番", "経度", "緯度"])
    w.writerow(["京都市東山区", "粟田口華頂町", "", "1", "135.792", "35.010"])
    w.writerow(["京都市東山区", "谷川町", "", "1", "135.787", "35.008"])
    with zipfile.ZipFile(mlit_dir / "26000-20.0a.zip", "w") as zf:
        zf.writestr("26_test.csv", buf.getvalue().encode("cp932"))

    upd_cw, upd_ps, pieces, metrics = resolve_kyoto_touri_with_abr(
        crosswalk=cw,
        postal_status=ps,
        geometries=geoms,
        postal_rows=postal_rows,
        raw_dir=raw_dir,
        ward_names={"26105": "京都市東山区"},
        sources=load_sources_config(),
    )
    assert metrics["absorbed_town_split_features"] == 1
    assert metrics["absorbed_town_split_pieces"] == 2
    assert upd_cw[0].match_tier == "oaza_spatial_split"
    assert upd_cw[0].match_rule == "abr_absorbed_town_split"
    assert upd_cw[0].conflict_postcodes == "6050045;6050052"
    assert {p.postcode for p in pieces} == {"6050045", "6050052"}
    assert all(p.split_method == "abr_mlit_absorbed_town_voronoi" for p in pieces)
    ps_by_pc = {r.postcode: r for r in upd_ps}
    assert ps_by_pc["6050045"].status == "matched"
    assert ps_by_pc["6050052"].status == "matched"
