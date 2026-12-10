"""Atomic, deterministic exporter for sibling dist/special-postcodes/{version}/ artifacts."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from jp_postal_polygons.config import (
    MANIFEST_PATH,
    RAW_DIR,
    ROOT_DIR,
    SPECIAL_MANIFEST_PATH,
    RegionSpec,
    load_sources_config,
)
from jp_postal_polygons.special_postcodes.buildings import (
    DEFAULT_BUILDINGS_CONFIG_PATH,
    extract_building_floor_records,
    scan_utf_ken_all_context,
)
from jp_postal_polygons.special_postcodes.geocode import build_reference_index
from jp_postal_polygons.special_postcodes.jigyosyo import extract_jigyosyo_records
from jp_postal_polygons.special_postcodes.schema import (
    SPECIAL_SCHEMA_VERSION,
    SpecialPostcodeRecord,
    build_detail_table,
    build_summary_table,
    write_parquet_deterministic,
)

SUPPORTED_SPECIAL_SOURCES: tuple[str, ...] = ("building-floor", "jigyosyo")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _get_git_commit() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT_DIR,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return out.strip()
    except Exception:
        return "unknown"


def build_special_views_sql() -> str:
    """Return DuckDB view definitions for special_postcodes.parquet and special_postcode_summary.parquet."""
    return "\n".join(
        [
            "-- DuckDB analytical views for jp-postal-polygons special postcodes Parquet files",
            "",
            "CREATE OR REPLACE VIEW v_special_postcodes AS",
            "SELECT *",
            "FROM read_parquet('special_postcodes.parquet');",
            "",
            "CREATE OR REPLACE VIEW v_special_postcode_summary AS",
            "SELECT *",
            "FROM read_parquet('special_postcode_summary.parquet');",
            "",
        ]
    )


def _write_checksums(target_dir: Path) -> Path:
    checksums_path = target_dir / "checksums.sha256"
    files = sorted(
        (p for p in target_dir.rglob("*") if p.is_file() and p.name != "checksums.sha256"),
        key=lambda p: p.relative_to(target_dir).as_posix(),
    )
    lines = [f"{_sha256_file(p)}  {p.relative_to(target_dir).as_posix()}\n" for p in files]
    checksums_path.write_text("".join(lines), encoding="utf-8", newline="\n")
    return checksums_path


def _snapshot_tree_hashes(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): _sha256_file(p)
        for p in sorted((p for p in root.rglob("*") if p.is_file()), key=lambda p: p.as_posix())
    }


def _resolve_jigyosyo_from_manifest(
    special_manifest_path: Path,
    manifest_path: Path,
    jigyosyo_zip_override: Path | None,
) -> tuple[Path, str | None, str | None]:
    """Return (zip_path, expected_sha256, url) for jigyosyo from special_manifest.json."""
    if jigyosyo_zip_override is not None:
        return jigyosyo_zip_override, None, None
    for candidate in (special_manifest_path, manifest_path):
        if not candidate.is_file():
            continue
        manifest = json.loads(candidate.read_text(encoding="utf-8"))
        entry = manifest.get("jigyosyo") if isinstance(manifest, dict) else None
        if isinstance(entry, dict):
            rel_path = entry.get("relative_path") or entry.get("path")
            sha = entry.get("sha256")
            url = entry.get("url")
            if not isinstance(rel_path, str) or not isinstance(sha, str):
                raise ValueError(f"Malformed 'jigyosyo' manifest entry in {candidate}: {entry}")
            zip_path = (ROOT_DIR / rel_path).resolve()
            return zip_path, sha, (url if isinstance(url, str) else None)
    raise ValueError(
        f"JIGYOSYO manifest entry not found in {special_manifest_path}; "
        "run 'jp-postal fetch --include-jigyosyo' or pass --jigyosyo-zip"
    )


def _parse_checksums_file(path: Path) -> dict[str, str]:
    """Parse a sha256sum file into {rel_path: sha256_lower}."""
    if not path.is_file():
        raise FileNotFoundError(f"Core dist checksums.sha256 not found: {path}")
    entries: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, rel = line.split("  ", 1)
        entries[rel.strip()] = digest.strip().lower()
    return entries


def _verify_core_dist_file(
    core_dist_dir: Path,
    checksums: dict[str, str],
    rel_name: str,
) -> str:
    """Verify a core dist file exists and matches core dist checksums.sha256."""
    file_path = core_dist_dir / rel_name
    if not file_path.is_file():
        raise FileNotFoundError(f"Core dist file not found: {file_path}")
    expected = checksums.get(rel_name)
    if not expected:
        raise ValueError(f"Core dist checksums.sha256 missing entry for {rel_name}")
    actual = _sha256_file(file_path).lower()
    if actual != expected:
        raise ValueError(
            f"Core dist SHA-256 mismatch for {rel_name}: expected {expected}, got {actual}"
        )
    return actual


def _verify_postal_zip_against_manifest(postal_zip_path: Path, manifest_path: Path) -> str:
    """Verify utf_ken_all.zip SHA-256 matches data/manifest.json['postal']['sha256']."""
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifest not found for postal verification: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    postal_entry = manifest.get("postal") if isinstance(manifest, dict) else None
    expected = (
        postal_entry.get("sha256").strip().lower()
        if isinstance(postal_entry, dict) and isinstance(postal_entry.get("sha256"), str)
        else ""
    )
    if len(expected) != 64:
        raise ValueError(f"Manifest missing valid 'postal.sha256': {manifest_path}")
    actual = _sha256_file(postal_zip_path).lower()
    if actual != expected:
        raise ValueError(
            f"SHA-256 mismatch for {postal_zip_path} vs manifest: expected {expected}, got {actual}"
        )
    return actual


def export_special_postcodes(
    *,
    region_spec: RegionSpec,
    dataset_version: str,
    postal_version: str,
    sources: Sequence[str],
    core_dist_dir: Path,
    out_dir: Path,
    raw_dir: Path = RAW_DIR,
    manifest_path: Path = MANIFEST_PATH,
    special_manifest_path: Path = SPECIAL_MANIFEST_PATH,
    postal_zip_path: Path | None = None,
    jigyosyo_zip_path: Path | None = None,
    jigyosyo_version: str | None = None,
    buildings_config_path: Path = DEFAULT_BUILDINGS_CONFIG_PATH,
    use_abr: bool = False,
    row_group_size: int = 8192,
) -> dict[str, Any]:
    """Build and atomically publish dist/special-postcodes/{version}/ without touching core dist."""
    requested_sources = tuple(dict.fromkeys(s.strip() for s in sources if s.strip()))
    if not requested_sources:
        raise ValueError("At least one source must be specified via --sources")
    unknown = [s for s in requested_sources if s not in SUPPORTED_SPECIAL_SOURCES]
    if unknown:
        raise ValueError(
            f"Unsupported special source(s): {unknown}. Supported: {list(SUPPORTED_SPECIAL_SOURCES)}"
        )

    # Validate core dist directory, checksums, and strict version/region/postal_version alignment
    core_checksums = _parse_checksums_file(core_dist_dir / "checksums.sha256")
    core_meta_sha = _verify_core_dist_file(core_dist_dir, core_checksums, "metadata.json")
    core_areas_sha = _verify_core_dist_file(
        core_dist_dir, core_checksums, "japan_postal_areas.parquet"
    )
    # deferred_areas.parquet is unconditionally required and verified against core checksums.sha256
    core_deferred_sha = _verify_core_dist_file(
        core_dist_dir, core_checksums, "deferred_areas.parquet"
    )

    core_meta_path = core_dist_dir / "metadata.json"
    core_meta = json.loads(core_meta_path.read_text(encoding="utf-8"))
    if not isinstance(core_meta, dict):
        raise ValueError(f"Core dist metadata.json must be a JSON object: {core_meta_path}")

    core_ver = core_meta.get("dataset_version")
    if not isinstance(core_ver, str) or not core_ver.strip():
        raise ValueError("Core dist metadata.json missing required 'dataset_version'")
    if core_ver != dataset_version:
        raise ValueError(
            f"Version mismatch: core dist has dataset_version={core_ver!r}, requested {dataset_version!r}"
        )

    quality_gate = core_meta.get("quality_gate")
    core_region = quality_gate.get("region_id") if isinstance(quality_gate, dict) else None
    if not isinstance(core_region, str) or not core_region.strip():
        raise ValueError("Core dist metadata.json missing required 'quality_gate.region_id'")
    if core_region != region_spec.region_id:
        raise ValueError(
            f"Region mismatch: core dist has quality_gate.region_id={core_region!r}, "
            f"requested {region_spec.region_id!r}"
        )

    core_sources_meta = core_meta.get("sources")
    core_postal_ver = (
        core_sources_meta.get("postal_version")
        if isinstance(core_sources_meta, dict)
        and isinstance(core_sources_meta.get("postal_version"), str)
        else core_meta.get("postal_version")
    )
    if not isinstance(core_postal_ver, str) or not core_postal_ver.strip():
        raise ValueError("Core dist metadata.json missing required postal_version")
    if core_postal_ver.strip() != postal_version.strip():
        raise ValueError(
            f"Postal version mismatch: core dist has postal_version={core_postal_ver!r}, "
            f"requested {postal_version!r}"
        )

    resolved_out = out_dir.resolve()
    resolved_core = core_dist_dir.resolve()
    if resolved_out == resolved_core or resolved_out.is_relative_to(resolved_core):
        raise ValueError(
            f"Special output directory {resolved_out} must be a sibling directory, "
            f"never inside core dist {resolved_core}"
        )

    resolved_postal_zip = postal_zip_path or (raw_dir / "utf_ken_all.zip")
    _verify_postal_zip_against_manifest(resolved_postal_zip, manifest_path)
    target_munis = set(region_spec.municipality_codes) if region_spec.municipality_codes else None

    postal_sha, bf_raw_rows, city_name_to_muni, general_postcodes_by_town = (
        scan_utf_ken_all_context(resolved_postal_zip, target_munis=target_munis)
    )

    sources_cfg = load_sources_config()
    geocode_index = build_reference_index(
        core_dist_dir=core_dist_dir,
        raw_dir=raw_dir,
        pref_codes=region_spec.pref_codes,
        target_munis=target_munis,
        city_name_to_muni=city_name_to_muni,
        general_postcodes_by_town=general_postcodes_by_town,
        sources=sources_cfg,
        use_abr=use_abr,
    )

    all_records: list[SpecialPostcodeRecord] = []
    source_audits: dict[str, Any] = {}
    core_dist_manifest_entry: dict[str, Any] = {
        "dataset_version": dataset_version,
        "region_id": region_spec.region_id,
        "postal_version": postal_version,
        "japan_postal_areas_sha256": core_areas_sha,
        "deferred_areas_sha256": core_deferred_sha,
        "metadata_sha256": core_meta_sha,
    }
    manifest_inputs: dict[str, Any] = {
        "core_dist": core_dist_manifest_entry,
        "utf_ken_all": {
            "version": postal_version,
            "sha256": postal_sha,
            "size_bytes": resolved_postal_zip.stat().st_size,
        },
    }

    if "building-floor" in requested_sources:
        bf_records, bf_audit = extract_building_floor_records(
            postal_zip_path=resolved_postal_zip,
            postal_version=postal_version,
            postal_sha256=postal_sha,
            bf_raw_rows=bf_raw_rows,
            general_postcodes_by_town=general_postcodes_by_town,
            geocode_index=geocode_index,
            buildings_config_path=buildings_config_path,
        )
        all_records.extend(bf_records)
        source_audits["building_floor"] = bf_audit

    if "jigyosyo" in requested_sources:
        j_zip, j_expected_sha, j_url = _resolve_jigyosyo_from_manifest(
            special_manifest_path=special_manifest_path,
            manifest_path=manifest_path,
            jigyosyo_zip_override=jigyosyo_zip_path,
        )
        eff_j_ver = jigyosyo_version or postal_version
        j_sha, j_records, j_audit = extract_jigyosyo_records(
            jigyosyo_zip_path=j_zip,
            jigyosyo_version=eff_j_ver,
            geocode_index=geocode_index,
            target_munis=target_munis,
            expected_sha256=j_expected_sha,
        )
        all_records.extend(j_records)
        source_audits["jigyosyo"] = j_audit
        manifest_inputs["jigyosyo"] = {
            "version": eff_j_ver,
            "sha256": j_sha,
            "size_bytes": j_zip.stat().st_size,
            "url": j_url
            or "https://www.post.japanpost.jp/service/search/zipcode/download/office/zip/jigyosyo.zip",
            "filename": f"jigyosyo_{eff_j_ver}.zip",
        }

    detail_table = build_detail_table(all_records)
    summary_table = build_summary_table(all_records)

    kind_counts = dict(sorted(Counter(r.kind for r in all_records).items()))
    precision_counts = dict(sorted(Counter(r.location_precision for r in all_records).items()))
    method_counts = dict(sorted(Counter(r.geocode_method for r in all_records).items()))
    reason_counts = dict(sorted(Counter(r.geocode_reason for r in all_records).items()))

    config_hash = _sha256_file(buildings_config_path) if buildings_config_path.is_file() else "none"
    metadata_payload: dict[str, Any] = {
        "dataset_version": dataset_version,
        "postal_version": postal_version,
        "region_id": region_spec.region_id,
        "sources": list(requested_sources),
        "schema_version": SPECIAL_SCHEMA_VERSION,
        "buildings_config_sha256": config_hash,
        "git_commit": _get_git_commit(),
        "counts": {
            "detail_records": int(detail_table.num_rows),
            "summary_postcodes": int(summary_table.num_rows),
            "located_records": sum(1 for r in all_records if r.lon is not None),
            "unlocated_records": sum(1 for r in all_records if r.lon is None),
            "by_kind": kind_counts,
            "by_precision": precision_counts,
            "by_method": method_counts,
            "by_reason": reason_counts,
        },
        "source_audits": source_audits,
        "reference_inputs": geocode_index.loaded_sources,
    }

    special_manifest: dict[str, Any] = {
        "dataset_version": dataset_version,
        "schema_version": SPECIAL_SCHEMA_VERSION,
        "inputs": manifest_inputs,
        "reference_inputs": geocode_index.loaded_sources,
    }

    # Build in temporary directory on the SAME filesystem as out_dir, then publish atomically
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=f".tmp_special_{dataset_version}_", dir=out_dir.parent))
    try:
        write_parquet_deterministic(
            detail_table,
            tmp_dir / "special_postcodes.parquet",
            row_group_size=row_group_size,
        )
        write_parquet_deterministic(
            summary_table,
            tmp_dir / "special_postcode_summary.parquet",
            row_group_size=row_group_size,
        )
        (tmp_dir / "special_views.sql").write_text(
            build_special_views_sql(), encoding="utf-8", newline="\n"
        )
        (tmp_dir / "metadata.json").write_text(
            json.dumps(metadata_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        (tmp_dir / "special_manifest.json").write_text(
            json.dumps(special_manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        _write_checksums(tmp_dir)

        if not out_dir.exists():
            os.replace(tmp_dir, out_dir)
        else:
            existing_hashes = _snapshot_tree_hashes(out_dir)
            new_hashes = _snapshot_tree_hashes(tmp_dir)
            if existing_hashes != new_hashes:
                raise FileExistsError(
                    f"Existing special output at {out_dir} differs from newly built output; "
                    "refusing to overwrite."
                )
            shutil.rmtree(tmp_dir)
    except Exception:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    return metadata_payload
