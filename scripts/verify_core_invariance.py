"""Core invariance verification harness (Gates A-F) for special-postcodes isolation.

Verifies that adding or running special-postcode pipelines (high-rise building
floors, large-office individual postcodes, PO boxes) never mutates core
distribution artifacts, 6 Parquet tables, 6 DuckDB views, population
conservation, overlap checks, quality gates, or release packaging.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import struct
import sys
from pathlib import Path
from typing import Any

import duckdb
import pyarrow.parquet as pq

CORE_PARQUET_FILES: tuple[str, ...] = (
    "japan_postal_areas.parquet",
    "postal_census_crosswalk.parquet",
    "crosswalk.parquet",
    "postal_status.parquet",
    "deferred_areas.parquet",
    "postcode_candidates.parquet",
)

CORE_VIEW_NAMES: tuple[str, ...] = (
    "v_postal_areas",
    "v_prefecture_summary",
    "v_tier_summary",
    "v_postcode_candidates",
    "v_unallocated_population_by_reason",
    "v_population_conservation_check",
)

PROVENANCE_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "git_commit",
        "built_at",
        "build_timestamp",
        "generated_at",
        "export_timestamp",
        "environment",
    }
)

EXPECTED_SPECIAL_DETAIL_SCHEMA: tuple[tuple[str, str, bool], ...] = (
    ("source", "string", False),
    ("source_version", "string", False),
    ("source_sha256", "string", False),
    ("source_row", "int32", False),
    ("kind", "string", False),
    ("postcode", "string", False),
    ("municipality_code", "string", False),
    ("pref_code", "string", False),
    ("pref_raw", "string", False),
    ("city_raw", "string", False),
    ("town_raw", "string", False),
    ("address_detail_raw", "string", True),
    ("office_kana_raw", "string", True),
    ("office_name_raw", "string", True),
    ("old_postcode_raw", "string", True),
    ("handling_office_raw", "string", True),
    ("code_type", "string", True),
    ("multi_flag", "string", True),
    ("update_code", "string", True),
    ("is_pobox", "bool", False),
    ("pobox_suffix_raw", "string", True),
    ("town_key", "string", True),
    ("address_detail_key", "string", True),
    ("building_id", "string", True),
    ("building_name", "string", True),
    ("floor_label", "string", True),
    ("floor_number", "int16", True),
    ("parent_postcode", "string", True),
    ("location_precision", "string", False),
    ("geocode_method", "string", False),
    ("location_ref", "string", True),
    ("geocode_reason", "string", False),
    ("geometry", "binary", True),
)

EXPECTED_SPECIAL_SUMMARY_SCHEMA: tuple[tuple[str, str, bool], ...] = (
    ("postcode", "string", False),
    ("record_count", "int32", False),
    ("kinds", "list<element: string not null>", False),
    ("municipality_codes", "list<element: string not null>", False),
    ("raw_address_count", "int32", False),
    ("located_record_count", "int32", False),
)


def sha256_file(path: Path) -> str:
    """Return lowercase SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def snapshot_directory_tree(root: Path) -> dict[str, dict[str, Any]]:
    """Snapshot relative POSIX paths, byte sizes, and SHA-256 for every file under *root*."""
    if not root.is_dir():
        raise FileNotFoundError(f"Directory not found: {root}")
    entries: dict[str, dict[str, Any]] = {}
    for path in sorted((p for p in root.rglob("*") if p.is_file()), key=lambda p: p.as_posix()):
        rel = path.relative_to(root).as_posix()
        entries[rel] = {
            "size_bytes": path.stat().st_size,
            "sha256": sha256_file(path),
        }
    return entries


def _encode_scalar(val: Any) -> bytes:
    """Deterministically encode a Python/Arrow scalar value including float64 bit patterns."""
    if val is None:
        return b"\x00"
    if isinstance(val, bool):
        return b"\x01" + (b"\x01" if val else b"\x00")
    if isinstance(val, int):
        return b"\x02" + str(val).encode("ascii")
    if isinstance(val, float):
        if math.isnan(val):
            return b"\x03NAN"
        # Normalize -0.0 to +0.0 only? No: preserve exact IEEE 754 bit pattern.
        return b"\x03" + struct.pack("!d", val)
    if isinstance(val, (bytes, bytearray, memoryview)):
        raw = bytes(val)
        return b"\x04" + struct.pack("!I", len(raw)) + raw
    if isinstance(val, str):
        encoded = val.encode("utf-8")
        return b"\x05" + struct.pack("!I", len(encoded)) + encoded
    if isinstance(val, list):
        parts = [b"\x06", struct.pack("!I", len(val))]
        for item in val:
            enc = _encode_scalar(item)
            parts.append(struct.pack("!I", len(enc)))
            parts.append(enc)
        return b"".join(parts)
    if isinstance(val, dict):
        items = sorted(val.items(), key=lambda kv: str(kv[0]))
        parts = [b"\x07", struct.pack("!I", len(items))]
        for k, v in items:
            ke = _encode_scalar(str(k))
            ve = _encode_scalar(v)
            parts.append(struct.pack("!II", len(ke), len(ve)))
            parts.append(ke)
            parts.append(ve)
        return b"".join(parts)
    text = repr(val).encode("utf-8")
    return b"\x08" + struct.pack("!I", len(text)) + text


def hash_parquet_table(path: Path) -> dict[str, Any]:
    """Compute schema, row count, geo metadata, and typed-row multiset SHA-256 for a Parquet file."""
    table = pq.read_table(path)
    schema_desc = [
        {
            "name": field.name,
            "type": str(field.type),
            "nullable": bool(field.nullable),
        }
        for field in table.schema
    ]
    geo_meta: Any = None
    if table.schema.metadata and b"geo" in table.schema.metadata:
        geo_meta = json.loads(table.schema.metadata[b"geo"].decode("utf-8"))

    row_hashes: list[bytes] = []
    columns = [table.column(i).to_pylist() for i in range(table.num_columns)]
    for row_idx in range(table.num_rows):
        h = hashlib.sha256()
        for col_idx in range(table.num_columns):
            enc = _encode_scalar(columns[col_idx][row_idx])
            h.update(struct.pack("!I", len(enc)))
            h.update(enc)
        row_hashes.append(h.digest())

    row_hashes.sort()
    multiset_digest = hashlib.sha256()
    for rh in row_hashes:
        multiset_digest.update(rh)

    return {
        "row_count": int(table.num_rows),
        "schema": schema_desc,
        "geo_metadata": geo_meta,
        "multiset_sha256": multiset_digest.hexdigest(),
    }


def _strip_provenance(metadata: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of metadata without build-time provenance fields."""
    return {k: v for k, v in metadata.items() if k not in PROVENANCE_METADATA_KEYS}


def snapshot_duckdb_views(dist_dir: Path) -> dict[str, dict[str, Any]]:
    """Execute views.sql in DuckDB against *dist_dir* and hash all 6 core views."""
    views_sql_path = dist_dir / "views.sql"
    if not views_sql_path.is_file():
        raise FileNotFoundError(f"views.sql not found in {dist_dir}")

    sql_text = views_sql_path.read_text(encoding="utf-8")
    # Rewrite relative parquet references to absolute paths inside dist_dir
    for parquet_name in CORE_PARQUET_FILES:
        abs_posix = (dist_dir / parquet_name).resolve().as_posix()
        sql_text = sql_text.replace(f"'{parquet_name}'", f"'{abs_posix}'")

    con = duckdb.connect(":memory:")
    try:
        con.execute(sql_text)
        result: dict[str, dict[str, Any]] = {}
        for view_name in CORE_VIEW_NAMES:
            rel = con.sql(f"SELECT * FROM {view_name}")
            col_info = [
                {"name": name, "type": str(dtype)}
                for name, dtype in zip(rel.columns, rel.dtypes, strict=True)
            ]
            rows = rel.fetchall()
            row_hashes: list[bytes] = []
            for row in rows:
                h = hashlib.sha256()
                for val in row:
                    enc = _encode_scalar(val)
                    h.update(struct.pack("!I", len(enc)))
                    h.update(enc)
                row_hashes.append(h.digest())
            row_hashes.sort()
            multiset_digest = hashlib.sha256()
            for rh in row_hashes:
                multiset_digest.update(rh)
            result[view_name] = {
                "columns": col_info,
                "row_count": len(rows),
                "multiset_sha256": multiset_digest.hexdigest(),
            }
        return result
    finally:
        con.close()


def snapshot_analytics_db(db_path: Path) -> dict[str, Any]:
    """Snapshot table/view list and order-independent result hashes for analytics.duckdb."""
    if not db_path.is_file():
        raise FileNotFoundError(f"analytics.duckdb not found: {db_path}")
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        objs = con.sql(
            "SELECT table_name, table_type FROM information_schema.tables "
            "WHERE table_schema = 'main' ORDER BY table_name"
        ).fetchall()
        results: dict[str, Any] = {}
        for name, ttype in objs:
            rel = con.sql(f'SELECT * FROM "{name}"')
            rows = rel.fetchall()
            row_hashes: list[bytes] = []
            for row in rows:
                h = hashlib.sha256()
                for val in row:
                    enc = _encode_scalar(val)
                    h.update(struct.pack("!I", len(enc)))
                    h.update(enc)
                row_hashes.append(h.digest())
            row_hashes.sort()
            md = hashlib.sha256()
            for rh in row_hashes:
                md.update(rh)
            results[name] = {
                "type": str(ttype),
                "columns": [
                    {"name": c, "type": str(t)}
                    for c, t in zip(rel.columns, rel.dtypes, strict=True)
                ],
                "row_count": len(rows),
                "multiset_sha256": md.hexdigest(),
            }
        return results
    finally:
        con.close()


def snapshot_core_dist(
    dist_dir: Path,
    *,
    output_dir: Path | None = None,
    analytics_db_path: Path | None = None,
) -> dict[str, Any]:
    """Capture a complete Gates A-D invariance snapshot for a core distribution directory."""
    if not dist_dir.is_dir():
        raise FileNotFoundError(f"Distribution directory not found: {dist_dir}")

    files = snapshot_directory_tree(dist_dir)

    parquets: dict[str, dict[str, Any]] = {}
    for name in CORE_PARQUET_FILES:
        pq_path = dist_dir / name
        if not pq_path.is_file():
            raise FileNotFoundError(f"Missing core Parquet file: {pq_path}")
        parquets[name] = hash_parquet_table(pq_path)

    metadata_path = dist_dir / "metadata.json"
    if not metadata_path.is_file():
        raise FileNotFoundError(f"Missing metadata.json in {dist_dir}")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    if not isinstance(metadata, dict):
        raise ValueError("metadata.json must be a JSON object")

    views = snapshot_duckdb_views(dist_dir)

    snap: dict[str, Any] = {
        "schema_version": 1,
        "files": files,
        "parquets": parquets,
        "metadata_core": _strip_provenance(metadata),
        "views": views,
    }
    if output_dir is not None:
        if not output_dir.is_dir():
            raise FileNotFoundError(f"Specified output_dir not found: {output_dir}")
        snap["output_files"] = snapshot_directory_tree(output_dir)
    if analytics_db_path is not None:
        if not analytics_db_path.is_file():
            raise FileNotFoundError(f"Specified analytics.duckdb not found: {analytics_db_path}")
        snap["analytics_db"] = snapshot_analytics_db(analytics_db_path)
    return snap


def _parse_checksums_file(path: Path) -> dict[str, str]:
    """Parse a sha256sum file into {rel_path: sha256}."""
    entries: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, rel = line.split("  ", 1)
        entries[rel] = digest
    return entries


def compare_snapshots(
    baseline: dict[str, Any],
    candidate: dict[str, Any],
    *,
    mode: str = "exact",
    baseline_dist: Path | None = None,
    candidate_dist: Path | None = None,
) -> list[str]:
    """Compare two core snapshots and return a list of invariance violations (empty = PASS)."""
    if mode not in ("exact", "build"):
        raise ValueError(f"Unsupported mode: {mode!r} (expected 'exact' or 'build')")

    errors: list[str] = []

    base_files = baseline.get("files", {})
    cand_files = candidate.get("files", {})
    base_keys = set(base_files.keys())
    cand_keys = set(cand_files.keys())

    if base_keys != cand_keys:
        missing = sorted(base_keys - cand_keys)
        extra = sorted(cand_keys - base_keys)
        if missing:
            errors.append(f"[Gate A/B] Missing files in candidate: {missing}")
        if extra:
            errors.append(f"[Gate A/B] Unexpected extra files in candidate: {extra}")

    allowed_provenance_files = {"metadata.json", "checksums.sha256"} if mode == "build" else set()
    for rel in sorted(base_keys & cand_keys):
        if rel in allowed_provenance_files:
            continue
        if base_files[rel] != cand_files[rel]:
            errors.append(
                f"[Gate {'A' if mode == 'exact' else 'B'}] File mismatch for {rel}: "
                f"baseline={base_files[rel]} vs candidate={cand_files[rel]}"
            )

    if mode == "build" and baseline_dist is not None and candidate_dist is not None:
        base_cs_path = baseline_dist / "checksums.sha256"
        cand_cs_path = candidate_dist / "checksums.sha256"
        if base_cs_path.is_file() and cand_cs_path.is_file():
            base_cs = _parse_checksums_file(base_cs_path)
            cand_cs = _parse_checksums_file(cand_cs_path)
            if set(base_cs.keys()) != set(cand_cs.keys()):
                errors.append("[Gate B] checksums.sha256 file set changed")
            else:
                for rel in sorted(base_cs.keys()):
                    if rel == "metadata.json":
                        continue
                    if base_cs[rel] != cand_cs[rel]:
                        errors.append(f"[Gate B] checksums.sha256 entry mismatch for {rel}")

    if baseline.get("metadata_core") != candidate.get("metadata_core"):
        errors.append("[Gate B/C] metadata.json core fields (excluding provenance) differ")

    base_pq = baseline.get("parquets", {})
    cand_pq = candidate.get("parquets", {})
    for name in CORE_PARQUET_FILES:
        if base_pq.get(name) != cand_pq.get(name):
            errors.append(f"[Gate C] Parquet content/schema mismatch for {name}")

    base_views = baseline.get("views", {})
    cand_views = candidate.get("views", {})
    for view_name in CORE_VIEW_NAMES:
        if base_views.get(view_name) != cand_views.get(view_name):
            errors.append(f"[Gate D] DuckDB view mismatch for {view_name}")

    if ("output_files" in baseline or "output_files" in candidate) and baseline.get(
        "output_files"
    ) != candidate.get("output_files"):
        errors.append("[Gate A] output/ directory tree changed")

    if ("analytics_db" in baseline or "analytics_db" in candidate) and baseline.get(
        "analytics_db"
    ) != candidate.get("analytics_db"):
        errors.append("[Gate D] analytics.duckdb tables/views/results changed")

    return errors


def verify_packaging_compatibility(
    staging_off: Path,
    staging_on: Path,
    version: str,
) -> list[str]:
    """Gate E: verify --include-special OFF vs ON preserves core GitHub, site, and HF payloads."""
    errors: list[str] = []

    gh_off = staging_off / "github"
    gh_on = staging_on / "github"
    core_gh_assets = (
        "japan_postal_areas.parquet",
        "postal_census_crosswalk.parquet",
        f"geojson_{version}.zip",
        f"extras_{version}.zip",
    )

    off_names = {p.name for p in gh_off.iterdir() if p.is_file()}
    on_names = {p.name for p in gh_on.iterdir() if p.is_file()}
    expected_off = {*core_gh_assets, "SHA256SUMS.txt"}
    expected_on = {*core_gh_assets, f"special_postcodes_{version}.zip", "SHA256SUMS.txt"}
    if off_names != expected_off:
        errors.append(f"[Gate E] OFF github assets mismatch: {sorted(off_names)}")
    if on_names != expected_on:
        errors.append(f"[Gate E] ON github assets mismatch: {sorted(on_names)}")

    for name in core_gh_assets:
        p_off = gh_off / name
        p_on = gh_on / name
        if p_off.is_file() and p_on.is_file() and sha256_file(p_off) != sha256_file(p_on):
            errors.append(f"[Gate E] Core GitHub asset SHA-256 changed for {name}")

    site_off = snapshot_directory_tree(staging_off / "site")
    site_on = snapshot_directory_tree(staging_on / "site")
    if site_off != site_on:
        errors.append("[Gate E] site/ tree differs between --include-special OFF and ON")

    hf_off = staging_off / "huggingface"
    hf_on = staging_on / "huggingface"
    hf_core_files = (
        *CORE_PARQUET_FILES,
        "metadata.json",
        "accuracy_report.md",
        "views.sql",
        "views_hf.sql",
    )
    for name in hf_core_files:
        p_off = hf_off / name
        p_on = hf_on / name
        if not p_off.is_file() or not p_on.is_file():
            errors.append(f"[Gate E] Missing HF core file: {name}")
        elif sha256_file(p_off) != sha256_file(p_on):
            errors.append(f"[Gate E] HF core file SHA-256 changed for {name}")

    return errors


def verify_special_reproducibility(
    special_dir_a: Path,
    special_dir_b: Path | None = None,
) -> list[str]:
    """Gate F: verify special-postcodes invariants and optional two-run byte determinism."""
    errors: list[str] = []

    if special_dir_b is not None:
        tree_a = snapshot_directory_tree(special_dir_a)
        tree_b = snapshot_directory_tree(special_dir_b)
        if tree_a != tree_b:
            errors.append("[Gate F] Special export output is not byte-for-byte reproducible")

    detail_path = special_dir_a / "special_postcodes.parquet"
    summary_path = special_dir_a / "special_postcode_summary.parquet"
    if not detail_path.is_file():
        return [*errors, f"[Gate F] Missing {detail_path}"]
    if not summary_path.is_file():
        return [*errors, f"[Gate F] Missing {summary_path}"]

    detail_tbl = pq.read_table(detail_path)
    summary_tbl = pq.read_table(summary_path)

    # Strict official Arrow schema verification for both tables (no partial-schema bypass)
    actual_detail_schema = tuple((f.name, str(f.type), bool(f.nullable)) for f in detail_tbl.schema)
    if actual_detail_schema != EXPECTED_SPECIAL_DETAIL_SCHEMA:
        errors.append("[Gate F] special_postcodes.parquet schema does not match official v1 schema")
        return errors

    actual_summary_schema = tuple(
        (f.name, str(f.type), bool(f.nullable)) for f in summary_tbl.schema
    )
    if actual_summary_schema != EXPECTED_SPECIAL_SUMMARY_SCHEMA:
        errors.append(
            "[Gate F] special_postcode_summary.parquet schema does not match official v1 schema"
        )
        return errors

    # Check PK uniqueness: (source, source_sha256, source_row)
    sources = detail_tbl.column("source").to_pylist()
    shas = detail_tbl.column("source_sha256").to_pylist()
    rows = detail_tbl.column("source_row").to_pylist()
    pks = list(zip(sources, shas, rows, strict=True))
    if len(pks) != len(set(pks)):
        errors.append("[Gate F] Duplicate primary keys (source, source_sha256, source_row)")

    # Check update_code == '5' excluded
    update_codes = detail_tbl.column("update_code").to_pylist()
    if any(uc == "5" for uc in update_codes):
        errors.append("[Gate F] Abolished rows (update_code == '5') found in detail table")

    # Check geometry IS NULL <=> location_precision == 'unlocated'
    geoms = detail_tbl.column("geometry").to_pylist()
    precs = detail_tbl.column("location_precision").to_pylist()
    postcodes = detail_tbl.column("postcode").to_pylist()
    located_detail = 0
    for idx, (geom, prec) in enumerate(zip(geoms, precs, strict=True)):
        is_null = geom is None
        is_unlocated = prec == "unlocated"
        if is_null != is_unlocated:
            errors.append(
                f"[Gate F] Row {idx} violates geometry-NULL <=> unlocated: "
                f"geom_null={is_null}, precision={prec!r}"
            )
            break
        if not is_null:
            located_detail += 1

    # Check summary PK uniqueness and mandatory per-postcode recomputation against detail table
    sum_postcodes = summary_tbl.column("postcode").to_pylist()
    if len(sum_postcodes) != len(set(sum_postcodes)):
        errors.append("[Gate F] Duplicate postcodes in special_postcode_summary.parquet")
    if sum_postcodes != sorted(sum_postcodes):
        errors.append(
            "[Gate F] special_postcode_summary.parquet is not sorted ascending by postcode"
        )

    sum_records = sum(summary_tbl.column("record_count").to_pylist())
    if sum_records != detail_tbl.num_rows:
        errors.append(
            f"[Gate F] sum(summary.record_count)={sum_records} != detail_rows={detail_tbl.num_rows}"
        )

    sum_located = sum(summary_tbl.column("located_record_count").to_pylist())
    if sum_located != located_detail:
        errors.append(
            f"[Gate F] sum(summary.located_record_count)={sum_located} != located_detail={located_detail}"
        )

    by_pc: dict[str, dict[str, Any]] = {}
    kinds_col = detail_tbl.column("kind").to_pylist()
    munis_col = detail_tbl.column("municipality_code").to_pylist()
    pref_col = detail_tbl.column("pref_raw").to_pylist()
    city_col = detail_tbl.column("city_raw").to_pylist()
    town_col = detail_tbl.column("town_raw").to_pylist()
    det_col = detail_tbl.column("address_detail_raw").to_pylist()
    for pc, k, m, pr, ci, tw, dt, gm in zip(
        postcodes,
        kinds_col,
        munis_col,
        pref_col,
        city_col,
        town_col,
        det_col,
        geoms,
        strict=True,
    ):
        acc = by_pc.setdefault(
            pc,
            {"count": 0, "kinds": set(), "munis": set(), "addrs": set(), "located": 0},
        )
        acc["count"] += 1
        acc["kinds"].add(k)
        acc["munis"].add(m)
        acc["addrs"].add((pr, ci, tw, dt))
        if gm is not None:
            acc["located"] += 1

    expected_rows = [
        (
            pc,
            acc["count"],
            sorted(acc["kinds"]),
            sorted(acc["munis"]),
            len(acc["addrs"]),
            acc["located"],
        )
        for pc, acc in sorted(by_pc.items())
    ]
    actual_rows = list(
        zip(
            summary_tbl.column("postcode").to_pylist(),
            summary_tbl.column("record_count").to_pylist(),
            summary_tbl.column("kinds").to_pylist(),
            summary_tbl.column("municipality_codes").to_pylist(),
            summary_tbl.column("raw_address_count").to_pylist(),
            summary_tbl.column("located_record_count").to_pylist(),
            strict=True,
        )
    )
    if actual_rows != expected_rows:
        errors.append("[Gate F] Per-postcode summary recomputation does not match detail table")

    return errors


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify core distribution invariance (Gates A-F) for special-postcodes."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    snap_p = sub.add_parser("snapshot", help="Capture a core distribution baseline JSON.")
    snap_p.add_argument("--dist-dir", type=Path, required=True)
    snap_p.add_argument("--output-dir", type=Path, default=None)
    snap_p.add_argument("--analytics-db", type=Path, default=None)
    snap_p.add_argument("--out", type=Path, required=True)

    cmp_p = sub.add_parser("compare", help="Compare baseline JSON or dist dir against candidate.")
    cmp_p.add_argument("--baseline", type=Path, required=True, help="Baseline JSON or dist dir.")
    cmp_p.add_argument("--candidate", type=Path, required=True, help="Candidate dist dir.")
    cmp_p.add_argument("--baseline-output-dir", type=Path, default=None)
    cmp_p.add_argument("--candidate-output-dir", type=Path, default=None)
    cmp_p.add_argument("--baseline-analytics-db", type=Path, default=None)
    cmp_p.add_argument("--candidate-analytics-db", type=Path, default=None)
    cmp_p.add_argument("--mode", choices=("exact", "build"), default="exact")

    pkg_p = sub.add_parser("check-packaging", help="Gate E: compare staging OFF vs ON.")
    pkg_p.add_argument("--staging-off", type=Path, required=True)
    pkg_p.add_argument("--staging-on", type=Path, required=True)
    pkg_p.add_argument("--version", required=True)

    sp_p = sub.add_parser("check-special", help="Gate F: verify special output invariants.")
    sp_p.add_argument("--special-dir", type=Path, required=True)
    sp_p.add_argument("--special-dir-b", type=Path, default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "snapshot":
        if args.out.exists():
            print(
                f"ERROR: Refusing to overwrite existing baseline file: {args.out}",
                file=sys.stderr,
            )
            return 2
        snap = snapshot_core_dist(
            args.dist_dir,
            output_dir=args.output_dir,
            analytics_db_path=args.analytics_db,
        )
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(snap, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        print(f"Baseline snapshot written to {args.out}")
        return 0

    if args.command == "compare":
        base_dist = args.baseline if args.baseline.is_dir() else None
        baseline = (
            snapshot_core_dist(
                args.baseline,
                output_dir=args.baseline_output_dir,
                analytics_db_path=args.baseline_analytics_db,
            )
            if args.baseline.is_dir()
            else json.loads(args.baseline.read_text(encoding="utf-8"))
        )
        candidate = snapshot_core_dist(
            args.candidate,
            output_dir=args.candidate_output_dir,
            analytics_db_path=args.candidate_analytics_db,
        )
        errors = compare_snapshots(
            baseline,
            candidate,
            mode=args.mode,
            baseline_dist=base_dist,
            candidate_dist=args.candidate,
        )
    elif args.command == "check-packaging":
        errors = verify_packaging_compatibility(args.staging_off, args.staging_on, args.version)
    else:
        errors = verify_special_reproducibility(args.special_dir, args.special_dir_b)

    if errors:
        for err in errors:
            print(f"FAIL: {err}", file=sys.stderr)
        return 1
    print("PASS: All invariance checks succeeded.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
