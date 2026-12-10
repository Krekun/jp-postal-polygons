"""Arrow/GeoParquet 1.1.0 schemas, controlled vocabularies, and deterministic writers."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import shapely
from pyproj import CRS
from shapely.geometry import Point

SPECIAL_SCHEMA_VERSION = "1.0.0"

VALID_SOURCES: frozenset[str] = frozenset({"utf_ken_all", "jigyosyo"})
VALID_KINDS: frozenset[str] = frozenset({"building_floor", "large_office", "po_box"})
VALID_PRECISIONS: frozenset[str] = frozenset(
    {"block", "town", "postal_area", "municipality", "unlocated"}
)
VALID_GEOCODE_METHODS: frozenset[str] = frozenset(
    {
        "mlit_20_0a_block",
        "mlit_19_0b_oaza",
        "abr_town",
        "parent_polygon_surface",
        "municipality_surface",
        "none",
    }
)
VALID_GEOCODE_REASONS: frozenset[str] = frozenset(
    {
        "matched",
        "missing_town",
        "missing_detail",
        "missing_both",
        "ambiguous",
        "no_match",
        "invalid_reference",
    }
)

DETAIL_SCHEMA_FIELDS: list[pa.Field] = [
    pa.field("source", pa.string(), nullable=False),
    pa.field("source_version", pa.string(), nullable=False),
    pa.field("source_sha256", pa.string(), nullable=False),
    pa.field("source_row", pa.int32(), nullable=False),
    pa.field("kind", pa.string(), nullable=False),
    pa.field("postcode", pa.string(), nullable=False),
    pa.field("municipality_code", pa.string(), nullable=False),
    pa.field("pref_code", pa.string(), nullable=False),
    pa.field("pref_raw", pa.string(), nullable=False),
    pa.field("city_raw", pa.string(), nullable=False),
    pa.field("town_raw", pa.string(), nullable=False),
    pa.field("address_detail_raw", pa.string(), nullable=True),
    pa.field("office_kana_raw", pa.string(), nullable=True),
    pa.field("office_name_raw", pa.string(), nullable=True),
    pa.field("old_postcode_raw", pa.string(), nullable=True),
    pa.field("handling_office_raw", pa.string(), nullable=True),
    pa.field("code_type", pa.string(), nullable=True),
    pa.field("multi_flag", pa.string(), nullable=True),
    pa.field("update_code", pa.string(), nullable=True),
    pa.field("is_pobox", pa.bool_(), nullable=False),
    pa.field("pobox_suffix_raw", pa.string(), nullable=True),
    pa.field("town_key", pa.string(), nullable=True),
    pa.field("address_detail_key", pa.string(), nullable=True),
    pa.field("building_id", pa.string(), nullable=True),
    pa.field("building_name", pa.string(), nullable=True),
    pa.field("floor_label", pa.string(), nullable=True),
    pa.field("floor_number", pa.int16(), nullable=True),
    pa.field("parent_postcode", pa.string(), nullable=True),
    pa.field("location_precision", pa.string(), nullable=False),
    pa.field("geocode_method", pa.string(), nullable=False),
    pa.field("location_ref", pa.string(), nullable=True),
    pa.field("geocode_reason", pa.string(), nullable=False),
    pa.field("geometry", pa.binary(), nullable=True),
]

SUMMARY_SCHEMA: pa.Schema = pa.schema(
    [
        pa.field("postcode", pa.string(), nullable=False),
        pa.field("record_count", pa.int32(), nullable=False),
        pa.field("kinds", pa.list_(pa.field("item", pa.string(), nullable=False)), nullable=False),
        pa.field(
            "municipality_codes",
            pa.list_(pa.field("item", pa.string(), nullable=False)),
            nullable=False,
        ),
        pa.field("raw_address_count", pa.int32(), nullable=False),
        pa.field("located_record_count", pa.int32(), nullable=False),
    ]
)


@dataclass(frozen=True)
class SpecialPostcodeRecord:
    """Single source record in special_postcodes.parquet."""

    source: str
    source_version: str
    source_sha256: str
    source_row: int
    kind: str
    postcode: str
    municipality_code: str
    pref_code: str
    pref_raw: str
    city_raw: str
    town_raw: str
    address_detail_raw: str | None
    office_kana_raw: str | None
    office_name_raw: str | None
    old_postcode_raw: str | None
    handling_office_raw: str | None
    code_type: str | None
    multi_flag: str | None
    update_code: str | None
    is_pobox: bool
    pobox_suffix_raw: str | None
    town_key: str | None
    address_detail_key: str | None
    building_id: str | None
    building_name: str | None
    floor_label: str | None
    floor_number: int | None
    parent_postcode: str | None
    location_precision: str
    geocode_method: str
    location_ref: str | None
    geocode_reason: str
    lon: float | None
    lat: float | None

    def sort_key(self) -> tuple[str, str, str, str, int]:
        """Deterministic output sort key."""
        return (
            self.pref_code,
            self.municipality_code,
            self.postcode,
            self.source,
            self.source_row,
        )


def validate_point_coords(lon: float, lat: float) -> tuple[float, float]:
    """Validate finite WGS84/CRS84 point coordinates in Japan bounds (reject NaN and (0,0))."""
    if not (math.isfinite(lon) and math.isfinite(lat)):
        raise ValueError(f"Non-finite coordinates: lon={lon!r}, lat={lat!r}")
    if lon == 0.0 and lat == 0.0:
        raise ValueError("Placeholder (0, 0) coordinate is forbidden")
    if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
        raise ValueError(f"Out-of-range coordinates: lon={lon!r}, lat={lat!r}")
    return round(float(lon), 6), round(float(lat), 6)


def point_to_wkb(lon: float, lat: float) -> bytes:
    """Serialize a 2D point as deterministic little-endian (NDR) WKB bytes."""
    rlon, rlat = validate_point_coords(lon, lat)
    pt = shapely.force_2d(Point(rlon, rlat))
    if pt.is_empty:
        raise ValueError("Empty Point geometry is forbidden")
    return bytes(shapely.to_wkb(pt, byte_order=1))


def _crs84_projjson() -> dict[str, Any]:
    return CRS("OGC:CRS84").to_json_dict()


def build_geoparquet_point_metadata(global_bbox: list[float] | None) -> dict[str, Any]:
    """Build GeoParquet 1.1.0 metadata for a 2D WKB Point geometry column."""
    col_meta: dict[str, Any] = {
        "encoding": "WKB",
        "geometry_types": ["Point"],
        "crs": _crs84_projjson(),
    }
    if global_bbox is not None:
        col_meta["bbox"] = global_bbox
    return {
        "version": "1.1.0",
        "primary_column": "geometry",
        "columns": {
            "geometry": col_meta,
        },
    }


def validate_record(rec: SpecialPostcodeRecord) -> None:
    """Validate controlled vocabularies and invariants on a single record."""
    if rec.source not in VALID_SOURCES:
        raise ValueError(f"Invalid source: {rec.source!r}")
    if len(rec.source_sha256) != 64 or rec.source_sha256 != rec.source_sha256.lower():
        raise ValueError(f"Invalid source_sha256: {rec.source_sha256!r}")
    if rec.source_row < 1:
        raise ValueError(f"source_row must be >= 1, got {rec.source_row}")
    if rec.kind not in VALID_KINDS:
        raise ValueError(f"Invalid kind: {rec.kind!r}")
    if rec.is_pobox != (rec.kind == "po_box"):
        raise ValueError(f"is_pobox={rec.is_pobox} inconsistent with kind={rec.kind!r}")
    if not (len(rec.postcode) == 7 and rec.postcode.isascii() and rec.postcode.isdigit()):
        raise ValueError(f"Invalid postcode: {rec.postcode!r}")
    if not (
        len(rec.municipality_code) == 5
        and rec.municipality_code.isascii()
        and rec.municipality_code.isdigit()
    ):
        raise ValueError(f"Invalid municipality_code: {rec.municipality_code!r}")
    if rec.pref_code != rec.municipality_code[:2]:
        raise ValueError(f"pref_code={rec.pref_code!r} != municipality_code[:2]")
    if rec.update_code == "5":
        raise ValueError("Abolished record (update_code == '5') must be excluded before export")
    if rec.location_precision not in VALID_PRECISIONS:
        raise ValueError(f"Invalid location_precision: {rec.location_precision!r}")
    if rec.geocode_method not in VALID_GEOCODE_METHODS:
        raise ValueError(f"Invalid geocode_method: {rec.geocode_method!r}")
    if rec.geocode_reason not in VALID_GEOCODE_REASONS:
        raise ValueError(f"Invalid geocode_reason: {rec.geocode_reason!r}")

    has_coords = rec.lon is not None and rec.lat is not None
    if (rec.lon is None) != (rec.lat is None):
        raise ValueError("lon and lat must both be set or both be None")
    if has_coords and rec.location_precision == "unlocated":
        raise ValueError("Located coordinates cannot have location_precision='unlocated'")
    if not has_coords and rec.location_precision != "unlocated":
        raise ValueError(
            f"Missing coordinates must have location_precision='unlocated', got {rec.location_precision!r}"
        )


def build_detail_table(records: Sequence[SpecialPostcodeRecord]) -> pa.Table:
    """Build a deterministically sorted GeoParquet 1.1.0 Arrow table from *records*."""
    sorted_records = sorted(records, key=lambda r: r.sort_key())

    seen_pks: set[tuple[str, str, int]] = set()
    wkb_list: list[bytes | None] = []
    lons: list[float] = []
    lats: list[float] = []

    for rec in sorted_records:
        validate_record(rec)
        pk = (rec.source, rec.source_sha256, rec.source_row)
        if pk in seen_pks:
            raise ValueError(f"Duplicate primary key: {pk}")
        seen_pks.add(pk)
        if rec.lon is not None and rec.lat is not None:
            rlon, rlat = validate_point_coords(rec.lon, rec.lat)
            wkb_list.append(point_to_wkb(rlon, rlat))
            lons.append(rlon)
            lats.append(rlat)
        else:
            wkb_list.append(None)

    global_bbox = [min(lons), min(lats), max(lons), max(lats)] if lons else None
    geo_meta = build_geoparquet_point_metadata(global_bbox)
    schema = pa.schema(
        DETAIL_SCHEMA_FIELDS,
        metadata={b"geo": json.dumps(geo_meta, ensure_ascii=False, sort_keys=True).encode("utf-8")},
    )

    columns = {
        "source": pa.array([r.source for r in sorted_records], type=pa.string()),
        "source_version": pa.array([r.source_version for r in sorted_records], type=pa.string()),
        "source_sha256": pa.array([r.source_sha256 for r in sorted_records], type=pa.string()),
        "source_row": pa.array([r.source_row for r in sorted_records], type=pa.int32()),
        "kind": pa.array([r.kind for r in sorted_records], type=pa.string()),
        "postcode": pa.array([r.postcode for r in sorted_records], type=pa.string()),
        "municipality_code": pa.array(
            [r.municipality_code for r in sorted_records], type=pa.string()
        ),
        "pref_code": pa.array([r.pref_code for r in sorted_records], type=pa.string()),
        "pref_raw": pa.array([r.pref_raw for r in sorted_records], type=pa.string()),
        "city_raw": pa.array([r.city_raw for r in sorted_records], type=pa.string()),
        "town_raw": pa.array([r.town_raw for r in sorted_records], type=pa.string()),
        "address_detail_raw": pa.array(
            [r.address_detail_raw for r in sorted_records], type=pa.string()
        ),
        "office_kana_raw": pa.array([r.office_kana_raw for r in sorted_records], type=pa.string()),
        "office_name_raw": pa.array([r.office_name_raw for r in sorted_records], type=pa.string()),
        "old_postcode_raw": pa.array(
            [r.old_postcode_raw for r in sorted_records], type=pa.string()
        ),
        "handling_office_raw": pa.array(
            [r.handling_office_raw for r in sorted_records], type=pa.string()
        ),
        "code_type": pa.array([r.code_type for r in sorted_records], type=pa.string()),
        "multi_flag": pa.array([r.multi_flag for r in sorted_records], type=pa.string()),
        "update_code": pa.array([r.update_code for r in sorted_records], type=pa.string()),
        "is_pobox": pa.array([r.is_pobox for r in sorted_records], type=pa.bool_()),
        "pobox_suffix_raw": pa.array(
            [r.pobox_suffix_raw for r in sorted_records], type=pa.string()
        ),
        "town_key": pa.array([r.town_key for r in sorted_records], type=pa.string()),
        "address_detail_key": pa.array(
            [r.address_detail_key for r in sorted_records], type=pa.string()
        ),
        "building_id": pa.array([r.building_id for r in sorted_records], type=pa.string()),
        "building_name": pa.array([r.building_name for r in sorted_records], type=pa.string()),
        "floor_label": pa.array([r.floor_label for r in sorted_records], type=pa.string()),
        "floor_number": pa.array([r.floor_number for r in sorted_records], type=pa.int16()),
        "parent_postcode": pa.array([r.parent_postcode for r in sorted_records], type=pa.string()),
        "location_precision": pa.array(
            [r.location_precision for r in sorted_records], type=pa.string()
        ),
        "geocode_method": pa.array([r.geocode_method for r in sorted_records], type=pa.string()),
        "location_ref": pa.array([r.location_ref for r in sorted_records], type=pa.string()),
        "geocode_reason": pa.array([r.geocode_reason for r in sorted_records], type=pa.string()),
        "geometry": pa.array(wkb_list, type=pa.binary()),
    }
    return pa.table(columns, schema=schema)


def build_summary_table(records: Sequence[SpecialPostcodeRecord]) -> pa.Table:
    """Build special_postcode_summary.parquet table (PK: postcode, ascending)."""
    grouped: dict[str, list[SpecialPostcodeRecord]] = defaultdict(list)
    for rec in records:
        grouped[rec.postcode].append(rec)

    postcodes = sorted(grouped.keys())
    record_counts: list[int] = []
    kinds_list: list[list[str]] = []
    muni_codes_list: list[list[str]] = []
    raw_addr_counts: list[int] = []
    located_counts: list[int] = []

    for pc in postcodes:
        recs = grouped[pc]
        record_counts.append(len(recs))
        kinds_list.append(sorted({r.kind for r in recs}))
        muni_codes_list.append(sorted({r.municipality_code for r in recs}))
        raw_addrs = {(r.pref_raw, r.city_raw, r.town_raw, r.address_detail_raw) for r in recs}
        raw_addr_counts.append(len(raw_addrs))
        located_counts.append(sum(1 for r in recs if r.lon is not None and r.lat is not None))

    return pa.table(
        {
            "postcode": pa.array(postcodes, type=pa.string()),
            "record_count": pa.array(record_counts, type=pa.int32()),
            "kinds": pa.array(kinds_list, type=pa.list_(pa.field("item", pa.string(), False))),
            "municipality_codes": pa.array(
                muni_codes_list, type=pa.list_(pa.field("item", pa.string(), False))
            ),
            "raw_address_count": pa.array(raw_addr_counts, type=pa.int32()),
            "located_record_count": pa.array(located_counts, type=pa.int32()),
        },
        schema=SUMMARY_SCHEMA,
    )


def write_parquet_deterministic(table: pa.Table, path: Path, row_group_size: int = 8192) -> None:
    """Write a PyArrow table to Parquet with deterministic ZSTD settings."""
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(
        table,
        path,
        compression="zstd",
        compression_level=3,
        row_group_size=row_group_size,
        use_dictionary=True,
        write_statistics=True,
        version="2.6",
    )
