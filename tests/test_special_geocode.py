"""Unit tests for 5-tier JIS-scoped geocoding precedence, ambiguity downgrade, and validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from jp_postal_polygons.special_postcodes.geocode import (
    ReferenceGeocodeIndex,
    extract_town_and_block,
    normalize_detail_key,
)
from jp_postal_polygons.special_postcodes.schema import validate_point_coords


def test_normalize_detail_key_preserves_range_tilde() -> None:
    assert normalize_detail_key("１－２－３") == "1-2-3"
    assert normalize_detail_key("１～５番地") == "1～5番地"
    assert normalize_detail_key("   ") is None
    assert normalize_detail_key(None) is None


def test_extract_town_and_block_never_reuses_bare_number_as_chome_and_block() -> None:
    # Bare single number without chome: keep bare town, use number as block only
    assert extract_town_and_block("丸の内", "5") == ("丸の内", "5")
    # Explicit chome + block
    assert extract_town_and_block("丸の内1丁目", "2-3") == ("丸の内1丁目", "2")
    # Hyphenated chome-block in detail
    assert extract_town_and_block("丸の内", "1-2-3") == ("丸の内1丁目", "2")
    # Chome in detail
    assert extract_town_and_block("丸の内", "2丁目7-2") == ("丸の内2丁目", "7")


def test_five_tier_precedence_and_ambiguity_downgrade() -> None:
    idx = ReferenceGeocodeIndex()
    # Ambiguous block candidates -> must downgrade to town!
    idx.mlit_blocks[("13101", "丸の内1丁目", "1")].extend(
        [
            (139.760, 35.680, "mlit20a:a"),
            (139.770, 35.690, "mlit20a:b"),
        ]
    )
    # Unique town candidate
    idx.mlit_oaza[("13101", "丸の内1丁目")].append((139.765, 35.681, "mlit19b:13101001"))
    # ABR fallback town (no MLIT 19.0b)
    idx.abr_towns[("13101", "大手町")].append((139.766, 35.686, "abr:13101:0001"))
    # Parent polygon fallback
    idx.general_postcodes_by_town[("13101", "丸の内1丁目")].add("1000005")
    idx.general_postcodes_by_town[("13101", "霞が関")].add("1000013")
    idx.parent_polygon_points[("13101", "1000013")] = (139.751, 35.675, "postal_area:13101:1000013")
    # Municipality fallback
    idx.municipality_points["13101"] = (139.753, 35.694, "municipality:13101")
    idx.finalize_dictionaries()

    # Ambiguous block -> downgrades to town (mlit_19_0b_oaza) with geocode_reason='ambiguous'
    r1 = idx.geocode(municipality_code="13101", town_key="丸の内1丁目", detail_key="1-1")
    assert r1.location_precision == "town"
    assert r1.geocode_method == "mlit_19_0b_oaza"
    assert r1.geocode_reason == "ambiguous"
    assert r1.parent_postcode == "1000005"

    # ABR fallback
    r2 = idx.geocode(municipality_code="13101", town_key="大手町", detail_key=None)
    assert r2.location_precision == "town"
    assert r2.geocode_method == "abr_town"

    # Parent polygon fallback
    r3 = idx.geocode(municipality_code="13101", town_key="霞が関", detail_key=None)
    assert r3.location_precision == "postal_area"
    assert r3.geocode_method == "parent_polygon_surface"
    assert r3.parent_postcode == "1000013"

    # Municipality fallback
    r4 = idx.geocode(municipality_code="13101", town_key="未知町", detail_key=None)
    assert r4.location_precision == "municipality"
    assert r4.geocode_method == "municipality_surface"

    # Unknown JIS -> unlocated
    r5 = idx.geocode(municipality_code="99999", town_key="未知町", detail_key=None)
    assert r5.location_precision == "unlocated"
    assert r5.geocode_method == "none"
    assert r5.lon is None and r5.lat is None


def test_validate_point_coords_rejects_nan_and_zero() -> None:
    with pytest.raises(ValueError, match="Non-finite"):
        validate_point_coords(float("nan"), 35.6)
    with pytest.raises(ValueError, match="Placeholder"):
        validate_point_coords(0.0, 0.0)
    with pytest.raises(ValueError, match="Out-of-range"):
        validate_point_coords(200.0, 35.6)


def test_explicit_chome_never_falls_back_to_bare_town_block() -> None:
    """Must-fix #5: when chome block is missing/ambiguous, downgrade to town (never bare-town block)."""
    idx = ReferenceGeocodeIndex()
    # Bare town '丸の内' block 2 exists, but '丸の内1丁目' block 2 is missing!
    idx.mlit_blocks[("13101", "丸の内", "2")].append((139.760, 35.680, "mlit20a:wrong_block"))
    idx.mlit_oaza[("13101", "丸の内1丁目")].append((139.765, 35.681, "mlit19b:13101001"))
    idx.finalize_dictionaries()

    res = idx.geocode(municipality_code="13101", town_key="丸の内", detail_key="1-2-3")
    assert res.location_precision == "town"
    assert res.geocode_method == "mlit_19_0b_oaza"
    assert res.location_ref == "mlit19b:13101001"

    # Also when '丸の内1丁目' block 2 is ambiguous, must NOT fall back to bare '丸の内' block 2
    idx.mlit_blocks[("13101", "丸の内1丁目", "2")].extend(
        [
            (139.761, 35.681, "mlit20a:a"),
            (139.769, 35.689, "mlit20a:b"),
        ]
    )
    res_amb = idx.geocode(municipality_code="13101", town_key="丸の内", detail_key="1-2-3")
    assert res_amb.location_precision == "town"
    assert res_amb.geocode_reason == "ambiguous"


def test_mlit_loaders_apply_municipality_crosswalk(tmp_path: Path) -> None:
    """Should-fix: MLIT 19.0b & 20.0a loaders remap reorganized wards via municipality_crosswalk."""
    import zipfile

    from jp_postal_polygons.config import SourcesConfig
    from jp_postal_polygons.crosswalk import load_municipality_crosswalk
    from jp_postal_polygons.special_postcodes.geocode import (
        _load_mlit_blocks_into_index,
        _load_mlit_oaza_into_index,
    )

    sources = SourcesConfig(
        estat_year=2020,
        estat_survey_id="A002005212020",
        estat_raw_subdir="estat",
        estat_manifest_key="estat",
        mlit_isj_version="20.0a",
        mlit_isj_raw_subdir="mlit_isj",
        mlit_oaza_isj_version="19.0b",
        mlit_oaza_isj_raw_subdir="mlit_oaza_isj",
        release_schema_version="1.0.0",
        algorithm_version="1.0.0",
    )
    cw = load_municipality_crosswalk()

    raw_dir = tmp_path / "raw"
    (raw_dir / "mlit_oaza_isj").mkdir(parents=True)
    (raw_dir / "mlit_isj").mkdir(parents=True)

    oaza_csv = (
        '"都道府県コード","都道府県名","市区町村コード","市区町村名","大字町丁目コード","大字町丁目名","緯度","経度"\r\n'
        '"22","静岡県","22131","浜松市中区","221310001","板屋町","34.705","137.737"\r\n'
        '"22","静岡県","22999","未知市","229990001","未知町","34.700","137.700"\r\n'
    )
    with zipfile.ZipFile(raw_dir / "mlit_oaza_isj" / "22000-19.0b.zip", "w") as zf:
        zf.writestr("22_2025.csv", oaza_csv.encode("cp932"))

    blk_csv = (
        "市区町村名,大字・丁目名,街区符号・地番,緯度,経度\r\n"
        "浜松市中区,板屋町,111,34.706,137.738\r\n"
        "浜松市中央区,元城町,103,34.711,137.726\r\n"
        "未知市,未知町,1,34.700,137.700\r\n"
    )
    with zipfile.ZipFile(raw_dir / "mlit_isj" / "22000-20.0a.zip", "w") as zf:
        zf.writestr("22_2021.csv", blk_csv.encode("cp932"))

    idx = ReferenceGeocodeIndex()
    city_map = {("22", "浜松市中央区"): "22138"}
    oaza_n = _load_mlit_oaza_into_index(raw_dir, ["22"], {"22138"}, city_map, sources, cw, idx)
    blk_n = _load_mlit_blocks_into_index(raw_dir, ["22"], {"22138"}, city_map, sources, cw, idx)

    assert oaza_n == 1
    assert ("22138", "板屋町") in idx.mlit_oaza
    assert ("22999", "未知町") not in idx.mlit_oaza
    assert blk_n == 2
    # Old ward name '浜松市中区' remapped via crosswalk to 22138, direct '浜松市中央区' stays 22138
    assert ("22138", "板屋町", "111") in idx.mlit_blocks
    assert ("22138", "元城町", "103") in idx.mlit_blocks
    assert all(m == "22138" for m, _, _ in idx.mlit_blocks)
