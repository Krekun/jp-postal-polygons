"""Phase 1 tests for sources config, all_japan preset, municipality crosswalk, and overrides."""

from __future__ import annotations

from pathlib import Path

import pytest

from jp_postal_polygons import ingest
from jp_postal_polygons.config import (
    RAW_DIR,
    estat_url,
    load_regions,
    load_sources_config,
    mlit_isj_url,
    mlit_oaza_isj_url,
    resolve_region,
)
from jp_postal_polygons.crosswalk import (
    load_municipality_crosswalk,
    resolve_mlit_ward_municipality,
    resolve_target_municipality,
    source_estat_codes_for_targets,
)
from jp_postal_polygons.match import EstatFeatureMeta, load_overrides, run_matching
from jp_postal_polygons.normalize import normalize_text, parse_postal_row


def test_sources_config_and_urls() -> None:
    cfg = load_sources_config()
    assert cfg.estat_year == 2020
    assert cfg.estat_survey_id == "A002005212020"
    assert cfg.mlit_isj_version == "20.0a"
    assert cfg.mlit_oaza_isj_version == "19.0b"
    assert "A002005212020" in estat_url("13101")
    assert "13000-20.0a.zip" in mlit_isj_url("13")
    assert "13000-19.0b.zip" in mlit_oaza_isj_url("13")


def test_all_japan_preset_resolution() -> None:
    regions = load_regions()
    assert "all_japan" in regions
    assert len(regions["all_japan"].pref_codes) == 47
    postal_zip = RAW_DIR / "utf_ken_all.zip"
    if postal_zip.is_file():
        spec = resolve_region(region="all_japan", postal_zip_path=postal_zip)
        assert len(spec.pref_codes) == 47
        assert len(spec.municipality_codes) == 1892


def test_hamamatsu_crosswalk_one_to_many_and_mlit_ward_resolution() -> None:
    cw = load_municipality_crosswalk()
    assert len(cw.rules) >= 14

    src_codes = source_estat_codes_for_targets(["22138", "22139", "22140"], cw)
    assert src_codes == ["22131", "22132", "22133", "22134", "22135", "22136", "22137"]

    # Unchanged codes pass through 1-to-1
    assert source_estat_codes_for_targets(["13101", "22140"], cw) == ["13101", "22137"]

    # 1-to-many split of old Kita-ku (22135)
    assert (
        resolve_target_municipality("22135", "22135001001", "三方原町", "三方原町", cw) == "22138"
    )
    assert (
        resolve_target_municipality("22135", "22135002001", "細江町気賀", "細江町気賀", cw)
        == "22139"
    )
    assert resolve_target_municipality("22131", "22131001001", "元城町", "元城町", cw) == "22138"
    assert resolve_target_municipality("22136", "22136001001", "貴布祢", "貴布祢", cw) == "22139"
    assert (
        resolve_target_municipality("22137", "22137001001", "二俣町二俣", "二俣町二俣", cw)
        == "22140"
    )

    # MLIT ISJ old ward name lookup
    current_wards = {"22138": "浜松市中央区", "22139": "浜松市浜名区", "22140": "浜松市天竜区"}
    assert resolve_mlit_ward_municipality("浜松市北区", "三幸町", cw, current_wards) == "22138"
    assert resolve_mlit_ward_municipality("浜松市北区", "都田町", cw, current_wards) == "22139"
    assert (
        resolve_mlit_ward_municipality("浜松市天竜区", "二俣町二俣", cw, current_wards) == "22140"
    )


def test_overrides_primary_key_migration_and_collision_detection(tmp_path: Path) -> None:
    ov_path = tmp_path / "13.csv"
    ov_path.write_text(
        "\n".join(
            [
                "municipality,key_code,source_name,postal_code,postal_town,reason,source_url,census_year",
                "13101,OLD99999999,三崎町一丁目,1010061,神田三崎町,test,https://example.com,2020",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    overrides = load_overrides(ov_path)
    assert ("13101", normalize_text("三崎町一丁目")) in overrides

    # Different key_code in e-Stat feature still matches via (municipality, source_name_norm)
    feats = [
        EstatFeatureMeta(
            municipality="13101",
            source_row=0,
            key_code="NEW11111111",
            s_name="三崎町一丁目",
            s_name_norm=normalize_text("三崎町一丁目"),
            is_water_or_empty=False,
        )
    ]
    postal_rows = [
        parse_postal_row(
            [
                "13101",
                "101  ",
                "1010061",
                "トウキョウト",
                "チヨダク",
                "カンダミサキチョウ",
                "東京都",
                "千代田区",
                "神田三崎町",
                "0",
                "0",
                "1",
                "0",
                "0",
                "0",
            ]
        )
    ]
    cw, _ = run_matching(feats, postal_rows, overrides, wards={"13101": "千代田区"})
    assert cw[0].match_tier == "tier0_override"
    assert cw[0].postcode == "1010061"

    # Unresolvable collision (same municipality + source_name_norm, different postcodes, no distinct key_code)
    bad_path = tmp_path / "bad.csv"
    bad_path.write_text(
        "\n".join(
            [
                "municipality,key_code,source_name,postal_code,postal_town,reason,source_url,census_year",
                "13101,,重複町,1000001,町A,test,,2020",
                "13101,,重複町,1000002,町B,test,,2020",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Conflicting"):
        load_overrides(bad_path)


def test_verify_entry_rejects_path_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ingest, "ROOT_DIR", tmp_path)
    with pytest.raises(ValueError, match="escapes repository root"):
        ingest._verify_entry({"relative_path": "../outside.zip", "sha256": "0" * 64}, "postal")
    with pytest.raises(ValueError, match="escapes repository root"):
        ingest._verify_entry(
            {"relative_path": str((tmp_path.parent / "abs.zip").resolve()), "sha256": "0" * 64},
            "postal",
        )
