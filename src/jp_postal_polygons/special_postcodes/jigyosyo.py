"""Strict CP932 parser and geocoder for Japan Post JIGYOSYO.CSV (large offices & PO boxes)."""

from __future__ import annotations

import csv
import hashlib
import io
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jp_postal_polygons.normalize import normalize_text
from jp_postal_polygons.special_postcodes.geocode import (
    ReferenceGeocodeIndex,
    normalize_detail_key,
)
from jp_postal_polygons.special_postcodes.schema import SpecialPostcodeRecord

VALID_CODE_TYPES: frozenset[str] = frozenset({"0", "1"})
VALID_UPDATE_CODES: frozenset[str] = frozenset({"0", "1", "5"})


@dataclass(frozen=True)
class RawJigyosyoRow:
    """Validated raw 13-column record from JIGYOSYO.CSV."""

    source_row: int
    municipality_code: str
    office_kana_raw: str
    office_name_raw: str
    pref_raw: str
    city_raw: str
    town_raw: str
    address_detail_raw: str
    postcode: str
    old_postcode_raw: str
    handling_office_raw: str
    code_type: str
    multi_flag: str
    update_code: str


def compute_sha256(path: Path) -> str:
    """Compute lowercase SHA-256 hex digest of *path*."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def split_pobox_suffix(address_detail_raw: str) -> tuple[str, str | None]:
    """Safely detach a trailing parenthetical PO-box note by exact original-text offset.

    Only strips the final matching bracket pair when its inner content contains
    ``私書箱``. Facility notes or non-PO-box parentheses are never stripped.
    """
    raw = address_detail_raw
    stripped_right = raw.rstrip()
    if not stripped_right:
        return raw, None

    close_ch = stripped_right[-1]
    if close_ch == "）":
        open_ch = "（"
    elif close_ch == ")":
        open_ch = "("
    else:
        return raw, None

    depth = 0
    open_idx = -1
    for idx in range(len(stripped_right) - 1, -1, -1):
        ch = stripped_right[idx]
        if ch == close_ch:
            depth += 1
        elif ch == open_ch:
            depth -= 1
            if depth == 0:
                open_idx = idx
                break

    if open_idx < 0:
        return raw, None

    suffix = stripped_right[open_idx:]
    inner = suffix[1:-1]
    if "私書箱" not in inner:
        return raw, None

    base = stripped_right[:open_idx].rstrip()
    return base, suffix


def parse_jigyosyo_zip(
    jigyosyo_zip_path: Path,
    *,
    expected_sha256: str | None = None,
) -> tuple[str, list[RawJigyosyoRow]]:
    """Strictly validate and parse JIGYOSYO.CSV inside *jigyosyo_zip_path*.

    Rejects:
    - Corrupted ZIP / CRC error
    - Missing or duplicate JIGYOSYO.CSV at archive root (case-insensitive)
    - Non-full-archive differential ZIP names
    - Strict CP932 decode errors
    - Any row with != 13 columns
    - Invalid JIS code (5 ASCII digits), invalid postcode (7 ASCII digits),
      blank required columns (except town [5] and address_detail [6]),
      unknown code_type / multi_flag / update_code.
    - Note: old_postcode_raw [8] is NOT restricted to 5 digits (official spec allows e.g. '100').
    """
    if not jigyosyo_zip_path.is_file():
        raise FileNotFoundError(f"JIGYOSYO archive not found: {jigyosyo_zip_path}")

    actual_sha = compute_sha256(jigyosyo_zip_path)
    if expected_sha256 is not None and actual_sha != expected_sha256.strip().lower():
        raise ValueError(
            f"SHA-256 mismatch for {jigyosyo_zip_path}: "
            f"expected {expected_sha256.strip().lower()}, got {actual_sha}"
        )

    with zipfile.ZipFile(jigyosyo_zip_path, "r") as zf:
        if zf.testzip() is not None:
            raise ValueError(f"Corrupted ZIP archive (CRC failure): {jigyosyo_zip_path}")

        root_matches = [
            name
            for name in zf.namelist()
            if "/" not in name.rstrip("/") and "\\" not in name and name.lower() == "jigyosyo.csv"
        ]
        if len(root_matches) != 1:
            raise ValueError(
                f"Expected exactly 1 root-level JIGYOSYO.CSV in {jigyosyo_zip_path}, "
                f"found {zf.namelist()}"
            )

        rows: list[RawJigyosyoRow] = []
        with zf.open(root_matches[0], "r") as raw_fh:
            text_fh = io.TextIOWrapper(raw_fh, encoding="cp932", errors="strict", newline="")
            reader = csv.reader(text_fh, strict=True)
            for row_num, row in enumerate(reader, start=1):
                if len(row) != 13:
                    raise ValueError(
                        f"JIGYOSYO.CSV row {row_num}: expected 13 columns, got {len(row)}"
                    )

                muni = row[0].strip()
                if not (len(muni) == 5 and muni.isascii() and muni.isdigit()):
                    raise ValueError(
                        f"JIGYOSYO.CSV row {row_num} col 0: invalid JIS code {row[0]!r}"
                    )

                postcode = row[7].strip()
                if not (len(postcode) == 7 and postcode.isascii() and postcode.isdigit()):
                    raise ValueError(
                        f"JIGYOSYO.CSV row {row_num} col 7: invalid postcode {row[7]!r}"
                    )

                # Columns other than [5] (town) and [6] (address_detail) must not be blank
                for col_idx in (1, 2, 3, 4, 8, 9, 10, 11, 12):
                    if not row[col_idx].strip():
                        raise ValueError(
                            f"JIGYOSYO.CSV row {row_num} col {col_idx}: required column is blank"
                        )

                code_type = row[10].strip()
                if code_type not in VALID_CODE_TYPES:
                    raise ValueError(
                        f"JIGYOSYO.CSV row {row_num} col 10: unknown code_type {code_type!r}"
                    )

                multi_flag = row[11].strip()
                if not (multi_flag.isascii() and multi_flag.isdigit()):
                    raise ValueError(
                        f"JIGYOSYO.CSV row {row_num} col 11: unknown multi_flag {multi_flag!r}"
                    )

                update_code = row[12].strip()
                if update_code not in VALID_UPDATE_CODES:
                    raise ValueError(
                        f"JIGYOSYO.CSV row {row_num} col 12: unknown update_code {update_code!r}"
                    )

                rows.append(
                    RawJigyosyoRow(
                        source_row=row_num,
                        municipality_code=muni,
                        office_kana_raw=row[1].strip(),
                        office_name_raw=row[2].strip(),
                        pref_raw=row[3].strip(),
                        city_raw=row[4].strip(),
                        town_raw=row[5].strip(),
                        address_detail_raw=row[6].strip(),
                        postcode=postcode,
                        old_postcode_raw=row[8].strip(),
                        handling_office_raw=row[9].strip(),
                        code_type=code_type,
                        multi_flag=multi_flag,
                        update_code=update_code,
                    )
                )

    return actual_sha, rows


def extract_jigyosyo_records(
    *,
    jigyosyo_zip_path: Path,
    jigyosyo_version: str,
    geocode_index: ReferenceGeocodeIndex,
    target_munis: set[str] | None = None,
    expected_sha256: str | None = None,
) -> tuple[str, list[SpecialPostcodeRecord], dict[str, Any]]:
    """Parse JIGYOSYO.CSV, exclude update_code=='5', and geocode all active rows."""
    actual_sha, raw_rows = parse_jigyosyo_zip(
        jigyosyo_zip_path,
        expected_sha256=expected_sha256,
    )

    records: list[SpecialPostcodeRecord] = []
    abolished_count = 0
    pobox_count = 0
    pobox_contains_keyword_count = 0
    pobox_suffix_detached_count = 0
    empty_town_count = 0
    empty_detail_count = 0
    empty_both_count = 0

    for raw in raw_rows:
        if target_munis is not None and raw.municipality_code not in target_munis:
            continue
        if raw.update_code == "5":
            abolished_count += 1
            continue

        is_pobox = raw.code_type == "1"
        kind = "po_box" if is_pobox else "large_office"

        pobox_suffix: str | None = None
        detail_for_matching = raw.address_detail_raw
        if is_pobox:
            pobox_count += 1
            if "私書箱" in raw.address_detail_raw:
                pobox_contains_keyword_count += 1
            detail_for_matching, pobox_suffix = split_pobox_suffix(raw.address_detail_raw)
            if pobox_suffix is not None:
                pobox_suffix_detached_count += 1

        town_empty = raw.town_raw == ""
        detail_empty = detail_for_matching.strip() == ""

        if town_empty and detail_empty:
            empty_both_count += 1
            empty_town_count += 1
            empty_detail_count += 1
            town_key = None
            detail_key = None
            missing_state: str | None = "missing_both"
            skip_block = True
        elif town_empty:
            empty_town_count += 1
            raw_detail_key = normalize_detail_key(detail_for_matching)
            inferred_town, inferred_rest = (
                geocode_index.infer_town_from_detail(raw.municipality_code, raw_detail_key)
                if raw_detail_key
                else (None, None)
            )
            town_key = inferred_town
            detail_key = normalize_detail_key(inferred_rest) if inferred_town else raw_detail_key
            missing_state = "missing_town"
            skip_block = town_key is None or detail_key is None
        elif detail_empty:
            empty_detail_count += 1
            town_key = normalize_text(raw.town_raw) or None
            detail_key = None
            missing_state = "missing_detail"
            skip_block = True
        else:
            town_key = normalize_text(raw.town_raw) or None
            detail_key = normalize_detail_key(detail_for_matching)
            missing_state = None
            skip_block = detail_key is None

        geo = geocode_index.geocode(
            municipality_code=raw.municipality_code,
            town_key=town_key,
            detail_key=detail_key,
            skip_block=skip_block,
            missing_state=missing_state,
        )

        records.append(
            SpecialPostcodeRecord(
                source="jigyosyo",
                source_version=jigyosyo_version,
                source_sha256=actual_sha,
                source_row=raw.source_row,
                kind=kind,
                postcode=raw.postcode,
                municipality_code=raw.municipality_code,
                pref_code=raw.municipality_code[:2],
                pref_raw=raw.pref_raw,
                city_raw=raw.city_raw,
                town_raw=raw.town_raw,
                address_detail_raw=raw.address_detail_raw,
                office_kana_raw=raw.office_kana_raw,
                office_name_raw=raw.office_name_raw,
                old_postcode_raw=raw.old_postcode_raw,
                handling_office_raw=raw.handling_office_raw,
                code_type=raw.code_type,
                multi_flag=raw.multi_flag,
                update_code=raw.update_code,
                is_pobox=is_pobox,
                pobox_suffix_raw=pobox_suffix,
                town_key=town_key,
                address_detail_key=detail_key,
                building_id=None,
                building_name=None,
                floor_label=None,
                floor_number=None,
                parent_postcode=geo.parent_postcode,
                location_precision=geo.location_precision,
                geocode_method=geo.geocode_method,
                location_ref=geo.location_ref,
                geocode_reason=geo.geocode_reason,
                lon=geo.lon,
                lat=geo.lat,
            )
        )

    audit = {
        "raw_row_count": len(raw_rows),
        "active_record_count": len(records),
        "abolished_excluded_count": abolished_count,
        "large_office_count": sum(1 for r in records if r.kind == "large_office"),
        "po_box_count": pobox_count,
        "po_box_contains_keyword_count": pobox_contains_keyword_count,
        "po_box_suffix_detached_count": pobox_suffix_detached_count,
        "empty_town_count": empty_town_count,
        "empty_detail_count": empty_detail_count,
        "empty_both_count": empty_both_count,
        "unique_postcode_count": len({r.postcode for r in records}),
    }
    return actual_sha, records, audit
