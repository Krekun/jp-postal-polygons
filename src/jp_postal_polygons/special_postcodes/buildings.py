"""High-rise building floor postcode extractor and resolver (utf_ken_all.zip)."""

from __future__ import annotations

import csv
import hashlib
import io
import re
import unicodedata
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jp_postal_polygons.config import ROOT_DIR
from jp_postal_polygons.normalize import normalize_text, parse_postal_row
from jp_postal_polygons.special_postcodes.geocode import GeocodeResult, ReferenceGeocodeIndex
from jp_postal_polygons.special_postcodes.schema import SpecialPostcodeRecord

DEFAULT_BUILDINGS_CONFIG_PATH: Path = ROOT_DIR / "config" / "special_buildings.csv"

_LAST_PAREN_RE = re.compile(r"^(.*?)[（(]([^（）()]+)[）)]$")
_SINGLE_FLOOR_RE = re.compile(r"^([0-9]+)階$")
_SINGLE_BASEMENT_RE = re.compile(r"^(?:地下|B)([0-9]+)階?$")


@dataclass(frozen=True)
class BuildingOverrideEntry:
    """Audited building metadata entry from config/special_buildings.csv."""

    building_id: str
    municipality_code: str
    parent_town: str
    building_name: str
    block_ref: str
    parent_postcode: str
    evidence_source: str


def load_building_overrides(
    path: Path = DEFAULT_BUILDINGS_CONFIG_PATH,
) -> dict[str, BuildingOverrideEntry]:
    """Load audited building-to-parent mapping from CSV, rejecting missing file or duplicates."""
    if not path.is_file():
        raise FileNotFoundError(f"Buildings config CSV not found: {path}")
    entries: dict[str, BuildingOverrideEntry] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            bldg_id = (row.get("building_id") or "").strip()
            if not bldg_id or bldg_id.startswith("#"):
                continue
            if bldg_id in entries:
                raise ValueError(f"Duplicate building_id in {path}: {bldg_id}")
            entries[bldg_id] = BuildingOverrideEntry(
                building_id=bldg_id,
                municipality_code=(row.get("municipality_code") or "").strip(),
                parent_town=normalize_text(row.get("parent_town") or ""),
                building_name=(row.get("building_name") or "").strip(),
                block_ref=(row.get("block_ref") or "").strip(),
                parent_postcode=(row.get("parent_postcode") or "").strip(),
                evidence_source=(row.get("evidence_source") or "").strip(),
            )
    return entries


def parse_floor_number(floor_label: str) -> int | None:
    """Parse a single floor number (negative for basement); return None for unknown/compound."""
    nfkc = unicodedata.normalize("NFKC", floor_label).strip()
    if not nfkc or any(tok in nfkc for tok in ("不明", "～", "~", "・", "、", ",")):
        return None
    m_pos = _SINGLE_FLOOR_RE.fullmatch(nfkc)
    if m_pos:
        return int(m_pos.group(1))
    m_bsmt = _SINGLE_BASEMENT_RE.fullmatch(nfkc)
    if m_bsmt:
        return -int(m_bsmt.group(1))
    return None


def split_building_town_and_floor(town_raw: str) -> tuple[str, str]:
    """Split town_raw on the final parenthetical into (prefix_without_floor, floor_label)."""
    m = _LAST_PAREN_RE.match(town_raw.strip())
    if not m:
        raise ValueError(f"Cannot extract floor label from building town_raw: {town_raw!r}")
    return m.group(1).strip(), m.group(2).strip()


def compute_file_sha256(path: Path) -> str:
    """Compute lowercase SHA-256 hex digest of *path*."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def scan_utf_ken_all_context(
    postal_zip_path: Path,
    target_munis: set[str] | None = None,
) -> tuple[
    str,
    list[tuple[int, list[str]]],
    dict[tuple[str, str], str],
    dict[tuple[str, str], set[str]],
]:
    """Read utf_ken_all.zip once to collect building_floor rows, city names, and general town postcodes."""
    if not postal_zip_path.is_file():
        raise FileNotFoundError(f"Postal archive not found: {postal_zip_path}")

    postal_sha = compute_file_sha256(postal_zip_path)
    bf_raw_rows: list[tuple[int, list[str]]] = []
    city_name_to_muni: dict[tuple[str, str], str] = {}
    general_postcodes_by_town: dict[tuple[str, str], set[str]] = defaultdict(set)

    with zipfile.ZipFile(postal_zip_path, "r") as zf:
        if zf.testzip() is not None:
            raise ValueError(f"Corrupted ZIP archive: {postal_zip_path}")
        csv_names = [n for n in zf.namelist() if Path(n).name.lower() == "utf_ken_all.csv"]
        if len(csv_names) != 1:
            raise ValueError(
                f"Expected exactly 1 utf_ken_all.csv in {postal_zip_path}, found {csv_names}"
            )
        with zf.open(csv_names[0], "r") as raw_fh:
            reader = csv.reader(io.TextIOWrapper(raw_fh, encoding="utf-8-sig", newline=""))
            for row_num, row in enumerate(reader, start=1):
                if len(row) < 10:
                    continue
                muni = row[0].strip()
                if not (len(muni) == 5 and muni.isascii() and muni.isdigit()):
                    continue
                city_name = row[7].strip()
                if city_name:
                    city_name_to_muni.setdefault((muni[:2], city_name), muni)

                if target_munis is not None and muni not in target_munis:
                    continue

                parsed = parse_postal_row(row)
                if parsed.category == "building_floor":
                    bf_raw_rows.append((row_num, row))
                elif parsed.category in ("normal", "chome_only", "banchi_split"):
                    if parsed.base_town_norm:
                        general_postcodes_by_town[(muni, parsed.base_town_norm)].add(
                            parsed.postcode
                        )
                    for exp in parsed.expanded_towns_norm:
                        if exp:
                            general_postcodes_by_town[(muni, exp)].add(parsed.postcode)

    return postal_sha, bf_raw_rows, city_name_to_muni, general_postcodes_by_town


def extract_building_floor_records(
    *,
    postal_zip_path: Path,
    postal_version: str,
    postal_sha256: str,
    bf_raw_rows: list[tuple[int, list[str]]],
    general_postcodes_by_town: dict[tuple[str, str], set[str]],
    geocode_index: ReferenceGeocodeIndex,
    buildings_config_path: Path = DEFAULT_BUILDINGS_CONFIG_PATH,
) -> tuple[list[SpecialPostcodeRecord], dict[str, Any]]:
    """Build SpecialPostcodeRecords for all high-rise building floor rows (resolve once per building)."""
    _ = postal_zip_path
    overrides = load_building_overrides(buildings_config_path)

    # Build per-municipality sorted general town prefixes (longest first)
    towns_by_muni: dict[str, list[str]] = defaultdict(list)
    seen_towns: dict[str, set[str]] = defaultdict(set)
    for muni, town_norm in general_postcodes_by_town:
        if town_norm and town_norm not in seen_towns[muni]:
            seen_towns[muni].add(town_norm)
            towns_by_muni[muni].append(town_norm)
    for muni in towns_by_muni:
        towns_by_muni[muni].sort(key=lambda t: (-len(t), t))

    # Group floor rows by building_id so each building is geocoded exactly once
    building_groups: dict[str, list[tuple[int, list[str], str, str, str, str]]] = defaultdict(list)
    building_raw_prefixes: dict[str, set[str]] = defaultdict(set)

    for row_num, row in bf_raw_rows:
        muni = row[0].strip()
        town_raw = row[8].strip()
        prefix_raw, floor_label = split_building_town_and_floor(town_raw)
        prefix_norm = normalize_text(prefix_raw)

        # Match longest general town prefix in the same municipality
        parent_town_norm = ""
        bldg_name_norm = prefix_norm
        for cand_town in towns_by_muni.get(muni, ()):
            if prefix_norm.startswith(cand_town) and len(prefix_norm) > len(cand_town):
                parent_town_norm = cand_town
                bldg_name_norm = prefix_norm[len(cand_town) :]
                break

        bldg_id = f"{muni}:{parent_town_norm}:{bldg_name_norm}"
        building_raw_prefixes[bldg_id].add(prefix_raw)
        building_groups[bldg_id].append(
            (row_num, row, parent_town_norm, bldg_name_norm, floor_label, prefix_raw)
        )

    # Audit collisions: two different raw prefixes mapping to the same building_id must fail closed
    collisions = {
        bid: sorted(prefs) for bid, prefs in building_raw_prefixes.items() if len(prefs) > 1
    }
    if collisions:
        raise ValueError(f"Detected building_id collisions across raw prefixes: {collisions}")

    records: list[SpecialPostcodeRecord] = []
    building_results: dict[str, GeocodeResult] = {}

    for bldg_id in sorted(building_groups.keys()):
        group = building_groups[bldg_id]
        _, first_row, parent_town_norm, bldg_name_norm, _, _ = group[0]
        muni = first_row[0].strip()
        ov = overrides.get(bldg_id)

        eff_parent_town = ov.parent_town if (ov and ov.parent_town) else (parent_town_norm or None)
        eff_bldg_name = ov.building_name if (ov and ov.building_name) else bldg_name_norm
        explicit_parent_pc = ov.parent_postcode if (ov and ov.parent_postcode) else None
        explicit_block_ref = ov.block_ref if (ov and ov.block_ref) else None

        geo = geocode_index.geocode(
            municipality_code=muni,
            town_key=eff_parent_town,
            detail_key=None,
            explicit_parent_postcode=explicit_parent_pc,
            explicit_block_ref=explicit_block_ref,
            skip_block=not bool(explicit_block_ref),
            missing_state=None if eff_parent_town else "missing_town",
        )
        building_results[bldg_id] = geo

        for row_num, row, _, _, floor_label, _ in group:
            postcode = row[2].strip()
            pref_raw = row[6].strip()
            city_raw = row[7].strip()
            town_raw = row[8].strip()
            records.append(
                SpecialPostcodeRecord(
                    source="utf_ken_all",
                    source_version=postal_version,
                    source_sha256=postal_sha256,
                    source_row=row_num,
                    kind="building_floor",
                    postcode=postcode,
                    municipality_code=muni,
                    pref_code=muni[:2],
                    pref_raw=pref_raw,
                    city_raw=city_raw,
                    town_raw=town_raw,
                    address_detail_raw=None,
                    office_kana_raw=None,
                    office_name_raw=None,
                    old_postcode_raw=None,
                    handling_office_raw=None,
                    code_type=None,
                    multi_flag=None,
                    update_code=None,
                    is_pobox=False,
                    pobox_suffix_raw=None,
                    town_key=eff_parent_town,
                    address_detail_key=None,
                    building_id=bldg_id,
                    building_name=eff_bldg_name,
                    floor_label=floor_label,
                    floor_number=parse_floor_number(floor_label),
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
        "building_count": len(building_groups),
        "floor_record_count": len(records),
        "unique_postcode_count": len({r.postcode for r in records}),
        "override_matched_buildings": sum(1 for bid in building_groups if bid in overrides),
        "building_id_collisions": collisions,
    }
    return records, audit
