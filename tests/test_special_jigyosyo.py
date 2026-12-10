"""Unit tests for Phase 2 JIGYOSYO.CSV strict CP932 parsing, PO boxes, and edge cases."""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path

import pytest

from jp_postal_polygons.special_postcodes.geocode import ReferenceGeocodeIndex
from jp_postal_polygons.special_postcodes.jigyosyo import (
    extract_jigyosyo_records,
    parse_jigyosyo_zip,
    split_pobox_suffix,
)


def _write_jigyosyo_zip(path: Path, rows: list[list[str]], *, encoding: str = "cp932") -> Path:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerows(rows)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("JIGYOSYO.CSV", buf.getvalue().encode(encoding))
    return path


def _make_row(
    *,
    muni: str = "01101",
    kana: str = "ﾃｽﾄｼﾞｷﾞﾖｳｼﾖ",
    name: str = "テスト事業所",
    pref: str = "北海道",
    city: str = "札幌市中央区",
    town: str = "北一条西",
    detail: str = "２丁目１",
    postcode: str = "0608606",
    old_pc: str = "060",
    handling: str = "札幌中央",
    code_type: str = "0",
    multi_flag: str = "0",
    update_code: str = "0",
) -> list[str]:
    return [
        muni,
        kana,
        name,
        pref,
        city,
        town,
        detail,
        postcode,
        old_pc,
        handling,
        code_type,
        multi_flag,
        update_code,
    ]


def test_split_pobox_suffix_preserves_facility_parens() -> None:
    base, suffix = split_pobox_suffix("９丁目１－５（札幌中央郵便局私書箱第２９号）")
    assert base == "９丁目１－５"
    assert suffix == "（札幌中央郵便局私書箱第２９号）"

    # Facility note without 私書箱 must NOT be stripped
    base2, suffix2 = split_pobox_suffix("１丁目２－３（○○ビル内）")
    assert base2 == "１丁目２－３（○○ビル内）"
    assert suffix2 is None


def test_parse_jigyosyo_strict_validations(tmp_path: Path) -> None:
    # 1. Valid 3-digit old_postcode ('100'), leading zero postcode, CP932 special chars (㈱, Ⅰ)
    z_ok = _write_jigyosyo_zip(
        tmp_path / "ok.zip",
        [
            _make_row(
                muni="13101",
                name="㈱テストⅠ号館",
                pref="東京都",
                city="千代田区",
                town="丸の内",
                detail="１－１－１",
                postcode="0108570",
                old_pc="100",
            )
        ],
    )
    sha, rows = parse_jigyosyo_zip(z_ok)
    assert len(sha) == 64
    assert len(rows) == 1
    assert rows[0].old_postcode_raw == "100"
    assert rows[0].postcode == "0108570"
    assert rows[0].office_name_raw == "㈱テストⅠ号館"

    # 2. Hash mismatch raises
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        parse_jigyosyo_zip(z_ok, expected_sha256="0" * 64)

    # 3. Wrong column count raises
    z_cols = _write_jigyosyo_zip(tmp_path / "bad_cols.zip", [["01101", "a", "b"]])
    with pytest.raises(ValueError, match="expected 13 columns"):
        parse_jigyosyo_zip(z_cols)

    # 4. Unknown code_type / update_code / bad JIS raises
    z_flag = _write_jigyosyo_zip(tmp_path / "bad_flag.zip", [_make_row(code_type="9")])
    with pytest.raises(ValueError, match="unknown code_type"):
        parse_jigyosyo_zip(z_flag)

    z_upd = _write_jigyosyo_zip(tmp_path / "bad_upd.zip", [_make_row(update_code="9")])
    with pytest.raises(ValueError, match="unknown update_code"):
        parse_jigyosyo_zip(z_upd)

    z_jis = _write_jigyosyo_zip(tmp_path / "bad_jis.zip", [_make_row(muni="1310")])
    with pytest.raises(ValueError, match="invalid JIS code"):
        parse_jigyosyo_zip(z_jis)

    # 5. Invalid CP932 byte sequence raises UnicodeDecodeError
    z_bad_enc = tmp_path / "bad_cp932.zip"
    with zipfile.ZipFile(z_bad_enc, "w") as zf:
        zf.writestr("JIGYOSYO.CSV", b"\x81\x20")
    with pytest.raises(UnicodeDecodeError):
        parse_jigyosyo_zip(z_bad_enc)

    # 6. Differential ZIP without root JIGYOSYO.CSV raises
    z_diff = tmp_path / "jadd_2612.zip"
    with zipfile.ZipFile(z_diff, "w") as zf:
        zf.writestr("JADD2612.CSV", b"")
    with pytest.raises(ValueError, match="Expected exactly 1 root-level JIGYOSYO.CSV"):
        parse_jigyosyo_zip(z_diff)


def test_extract_jigyosyo_edge_cases(tmp_path: Path) -> None:
    rows = [
        # Active large_office
        _make_row(postcode="0608606", town="北一条西", detail="２丁目１", update_code="0"),
        # Second record sharing same postcode (must NOT be deduplicated)
        _make_row(
            postcode="0608606",
            name="別事業所",
            town="北一条西",
            detail="２丁目１（別棟）",
            multi_flag="1",
        ),
        # Abolished row (update_code == '5') must be excluded from output without affecting sibling
        _make_row(postcode="0608606", name="廃止事業所", update_code="5"),
        # PO box WITH suffix
        _make_row(
            postcode="0608703",
            town="北一条西",
            detail="２丁目１（札幌中央郵便局私書箱第２９号）",
            code_type="1",
        ),
        # PO box WITHOUT 私書箱 keyword
        _make_row(
            postcode="0608704",
            town="北一条西",
            detail="２丁目１",
            code_type="1",
        ),
        # Empty town, town prefix inferable from detail
        _make_row(
            muni="04207",
            pref="宮城県",
            city="名取市",
            town="",
            detail="杜せきのした５丁目３－１",
            postcode="9811292",
        ),
        # Empty town, digits-only detail -> must NOT guess town
        _make_row(
            muni="04207",
            pref="宮城県",
            city="名取市",
            town="",
            detail="３７１０",
            postcode="9811293",
        ),
        # Empty detail -> town precision, skip block
        _make_row(
            postcode="0608705",
            town="北一条西",
            detail="",
        ),
        # Both empty (like 7372195 in JIS 34215) -> municipality_surface
        _make_row(
            muni="34215",
            pref="広島県",
            city="江田島市",
            town="",
            detail="",
            postcode="7372195",
        ),
    ]
    zpath = _write_jigyosyo_zip(tmp_path / "jigyosyo.zip", rows)

    idx = ReferenceGeocodeIndex()
    idx.mlit_blocks[("01101", "北一条西2丁目", "1")].append(
        (141.354, 43.062, "mlit20a:01101:北一条西2丁目:1")
    )
    idx.mlit_oaza[("01101", "北一条西")].append((141.350, 43.060, "mlit19b:01101001"))
    idx.mlit_oaza[("04207", "杜せきのした5丁目")].append((140.900, 38.160, "mlit19b:04207001"))
    idx.mlit_blocks[("04207", "杜せきのした5丁目", "3")].append(
        (140.901, 38.161, "mlit20a:04207:杜せきのした5丁目:3")
    )
    idx.municipality_points["04207"] = (140.880, 38.170, "municipality:04207")
    idx.municipality_points["34215"] = (132.450, 34.240, "municipality:34215")
    idx.finalize_dictionaries()

    _, records, audit = extract_jigyosyo_records(
        jigyosyo_zip_path=zpath,
        jigyosyo_version="2026.12",
        geocode_index=idx,
    )

    assert audit["raw_row_count"] == 9
    assert audit["abolished_excluded_count"] == 1
    assert audit["active_record_count"] == 8
    assert audit["po_box_count"] == 2
    assert audit["po_box_contains_keyword_count"] == 1
    assert audit["po_box_suffix_detached_count"] == 1
    assert audit["empty_both_count"] == 1

    # Sibling records sharing 0608606 both preserved
    recs_606 = [r for r in records if r.postcode == "0608606"]
    assert len(recs_606) == 2
    assert all(r.location_precision == "block" for r in recs_606)

    # PO box with suffix
    rec_pobox = next(r for r in records if r.postcode == "0608703")
    assert rec_pobox.is_pobox is True
    assert rec_pobox.kind == "po_box"
    assert rec_pobox.pobox_suffix_raw == "（札幌中央郵便局私書箱第２９号）"
    assert rec_pobox.location_precision == "block"

    # PO box without keyword
    rec_pobox_no_kw = next(r for r in records if r.postcode == "0608704")
    assert rec_pobox_no_kw.is_pobox is True
    assert rec_pobox_no_kw.pobox_suffix_raw is None

    # Empty town with inferable prefix -> block
    rec_mori = next(r for r in records if r.postcode == "9811292")
    assert rec_mori.town_key == "杜せきのした5丁目"
    assert rec_mori.location_precision == "block"

    # Empty town with digits only -> must NOT guess town -> municipality fallback
    rec_digits = next(r for r in records if r.postcode == "9811293")
    assert rec_digits.town_key is None
    assert rec_digits.location_precision == "municipality"
    assert rec_digits.geocode_reason == "missing_town"

    # Empty detail -> town precision
    rec_no_detail = next(r for r in records if r.postcode == "0608705")
    assert rec_no_detail.location_precision == "town"
    assert rec_no_detail.geocode_reason == "missing_detail"

    # Both empty -> municipality_surface
    rec_both = next(r for r in records if r.postcode == "7372195")
    assert rec_both.location_precision == "municipality"
    assert rec_both.geocode_method == "municipality_surface"
    assert rec_both.geocode_reason == "missing_both"
