"""Unit tests for Phase 1 high-rise building floor postcode extraction and config."""

from __future__ import annotations

import csv
import zipfile
from pathlib import Path

from jp_postal_polygons.special_postcodes.buildings import (
    DEFAULT_BUILDINGS_CONFIG_PATH,
    extract_building_floor_records,
    load_building_overrides,
    parse_floor_number,
    scan_utf_ken_all_context,
    split_building_town_and_floor,
)
from jp_postal_polygons.special_postcodes.geocode import ReferenceGeocodeIndex


def test_parse_floor_number_cases() -> None:
    assert parse_floor_number("１階") == 1
    assert parse_floor_number("45階") == 45
    assert parse_floor_number("地下2階") == -2
    assert parse_floor_number("B1階") == -1
    assert parse_floor_number("地階・階層不明") is None
    assert parse_floor_number("1～3階") is None
    assert parse_floor_number("2・3階") is None


def test_split_building_town_and_floor_handles_nested_subtag() -> None:
    prefix, floor = split_building_town_and_floor("名駅ミッドランドスクエア（高層棟）（１２階）")
    assert prefix == "名駅ミッドランドスクエア（高層棟）"
    assert floor == "１２階"
    assert parse_floor_number(floor) == 12

    prefix2, floor2 = split_building_town_and_floor("丸の内ＪＰタワー（地階・階層不明）")
    assert prefix2 == "丸の内ＪＰタワー"
    assert floor2 == "地階・階層不明"
    assert parse_floor_number(floor2) is None


def test_default_buildings_config_has_86_unique_entries() -> None:
    overrides = load_building_overrides(DEFAULT_BUILDINGS_CONFIG_PATH)
    assert len(overrides) == 86
    assert all(entry.parent_postcode for entry in overrides.values())
    assert all(len(entry.municipality_code) == 5 for entry in overrides.values())


def test_building_floor_extraction_same_point_per_building_and_next_building_excluded(
    tmp_path: Path,
) -> None:
    postal_zip = tmp_path / "utf_ken_all.zip"
    rows = [
        # Normal parent town with （次のビルを除く）
        [
            "13101",
            "100  ",
            "1000005",
            "ﾄｳｷｮｳﾄ",
            "ﾁﾖﾀﾞｸ",
            "ﾏﾙﾉｳﾁ",
            "東京都",
            "千代田区",
            "丸の内（次のビルを除く）",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
        ],
        # Same building, multiple floors + unknown floor
        [
            "13101",
            "100  ",
            "1007001",
            "ﾄｳｷｮｳﾄ",
            "ﾁﾖﾀﾞｸ",
            "ﾏﾙﾉｳﾁ",
            "東京都",
            "千代田区",
            "丸の内ＪＰタワー（１階）",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
        ],
        [
            "13101",
            "100  ",
            "1007090",
            "ﾄｳｷｮｳﾄ",
            "ﾁﾖﾀﾞｸ",
            "ﾏﾙﾉｳﾁ",
            "東京都",
            "千代田区",
            "丸の内ＪＰタワー（地階・階層不明）",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
        ],
        # Different wing (A棟 vs B棟)
        [
            "13103",
            "108  ",
            "1080075",
            "ﾄｳｷｮｳﾄ",
            "ﾐﾅﾄｸ",
            "ｺｳﾅﾝ",
            "東京都",
            "港区",
            "港南（次のビルを除く）",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
        ],
        [
            "13103",
            "108  ",
            "1086001",
            "ﾄｳｷｮｳﾄ",
            "ﾐﾅﾄｸ",
            "ｺｳﾅﾝ",
            "東京都",
            "港区",
            "港南品川インターシティＡ棟（１階）",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
        ],
        [
            "13103",
            "108  ",
            "1086101",
            "ﾄｳｷｮｳﾄ",
            "ﾐﾅﾄｸ",
            "ｺｳﾅﾝ",
            "東京都",
            "港区",
            "港南品川インターシティＢ棟（１階）",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
        ],
    ]
    buf = "\n".join(",".join(f'"{c}"' for c in r) for r in rows) + "\n"
    with zipfile.ZipFile(postal_zip, "w") as zf:
        zf.writestr("utf_ken_all.csv", buf.encode("utf-8"))

    sha, bf_raw, _, general_pcs = scan_utf_ken_all_context(postal_zip)
    assert len(bf_raw) == 4
    assert ("13101", "丸の内") in general_pcs
    assert general_pcs[("13101", "丸の内")] == {"1000005"}

    idx = ReferenceGeocodeIndex()
    idx.general_postcodes_by_town.update(general_pcs)
    idx.parent_polygon_points[("13101", "1000005")] = (139.764, 35.680, "postal_area:13101:1000005")
    # Leave 13103 without parent polygon or municipality to test missing parent surface -> unlocated
    idx.finalize_dictionaries()

    cfg_path = tmp_path / "buildings.csv"
    with cfg_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(
            [
                "building_id",
                "municipality_code",
                "parent_town",
                "building_name",
                "block_ref",
                "parent_postcode",
                "evidence_source",
            ]
        )

    records, audit = extract_building_floor_records(
        postal_zip_path=postal_zip,
        postal_version="2026.12",
        postal_sha256=sha,
        bf_raw_rows=bf_raw,
        general_postcodes_by_town=general_pcs,
        geocode_index=idx,
        buildings_config_path=cfg_path,
    )
    assert audit["building_count"] == 3
    assert audit["floor_record_count"] == 4
    assert audit["building_id_collisions"] == {}

    by_pc = {r.postcode: r for r in records}
    # Same building shares identical point, building_id, and parent_postcode
    assert by_pc["1007001"].building_id == by_pc["1007090"].building_id
    assert by_pc["1007001"].lon == by_pc["1007090"].lon == 139.764
    assert by_pc["1007001"].lat == by_pc["1007090"].lat == 35.680
    assert by_pc["1007001"].floor_number == 1
    assert by_pc["1007090"].floor_number is None
    assert by_pc["1007090"].floor_label == "地階・階層不明"
    assert by_pc["1007001"].parent_postcode == "1000005"

    # Distinct wings have distinct building_ids, and missing parent polygon stays unlocated cleanly
    assert by_pc["1086001"].building_id != by_pc["1086101"].building_id
    assert by_pc["1086001"].location_precision == "unlocated"
    assert by_pc["1086001"].lon is None
    assert by_pc["1086001"].parent_postcode == "1080075"
