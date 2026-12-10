"""Data ingestion and manifest verification for Japan Post, e-Stat, and MLIT ISJ sources."""

from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import io
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from jp_postal_polygons.config import (
    JIGYOSYO_URL,
    MANIFEST_PATH,
    POSTAL_URLS,
    RAW_DIR,
    ROOT_DIR,
    SPECIAL_MANIFEST_PATH,
    RegionSpec,
    SourcesConfig,
    _extract_municipalities_for_prefs_from_postal,
    abr_town_pos_url,
    abr_town_url,
    estat_url,
    load_regions,
    load_sources_config,
    mlit_isj_url,
    mlit_oaza_isj_url,
    resolve_region,
)
from jp_postal_polygons.crosswalk import (
    load_municipality_crosswalk,
    source_estat_codes_for_targets,
)

USER_AGENT = "jp-postal-polygons/0.1.0"
REQUEST_TIMEOUT_SEC = 60
MAX_RETRIES = 3
POLITE_DELAY_SEC = 0.2
_MANIFEST_WRITE_LOCK = threading.Lock()


@contextlib.contextmanager
def _interprocess_file_lock(lock_path: Path) -> Generator[None, None, None]:
    """Acquire both an in-process threading lock and a cross-platform OS file lock."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _MANIFEST_WRITE_LOCK, lock_path.open("a+b") as lock_fh:
        if sys.platform == "win32":
            import msvcrt

            lock_fh.seek(0)
            if lock_fh.tell() == 0 and lock_path.stat().st_size == 0:
                lock_fh.write(b"\0")
                lock_fh.flush()
            lock_fh.seek(0)
            msvcrt.locking(lock_fh.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock_fh.seek(0)
                msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _atomic_write_json(target_path: Path, payload: dict) -> None:
    """Write JSON atomically using a unique temp file under an inter-process lock."""
    lock_path = target_path.parent / f".{target_path.name}.lock"
    with _interprocess_file_lock(lock_path):
        tmp_path = target_path.parent / (
            f".{target_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        )
        try:
            tmp_path.write_text(
                json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp_path, target_path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)


def _load_existing_special_manifest(path: Path = SPECIAL_MANIFEST_PATH) -> dict:
    """Load existing data/special_manifest.json if present and valid JSON, else return empty dict."""
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _sha256_file(path: Path) -> str:
    """Compute hex-encoded SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_valid_postal_zip(path: Path) -> bool:
    """Return True if path is a valid ZIP archive containing utf_ken_all.csv."""
    if not path.is_file():
        return False
    try:
        with zipfile.ZipFile(path, "r") as zf:
            if zf.testzip() is not None:
                return False
            names = [Path(name).name.lower() for name in zf.namelist()]
            return "utf_ken_all.csv" in names
    except (zipfile.BadZipFile, OSError):
        return False


def _is_valid_estat_zip(path: Path) -> bool:
    """Return True if path is a valid ZIP archive containing .shp and .prj files."""
    if not path.is_file():
        return False
    try:
        with zipfile.ZipFile(path, "r") as zf:
            if zf.testzip() is not None:
                return False
            names = [name.lower() for name in zf.namelist()]
            has_shp = any(name.endswith(".shp") for name in names)
            has_prj = any(name.endswith(".prj") for name in names)
            return has_shp and has_prj
    except (zipfile.BadZipFile, OSError):
        return False


def _is_valid_isj_zip(path: Path) -> bool:
    """Return True if path is a valid ZIP archive containing at least one .csv file."""
    if not path.is_file():
        return False
    try:
        with zipfile.ZipFile(path, "r") as zf:
            if zf.testzip() is not None:
                return False
            names = [name.lower() for name in zf.namelist()]
            return any(name.endswith(".csv") for name in names)
    except (zipfile.BadZipFile, OSError):
        return False


def _is_valid_jigyosyo_zip(path: Path) -> bool:
    """Return True if path is a valid ZIP archive containing a single root JIGYOSYO.CSV (strict CP932, 13 cols)."""
    if not path.is_file():
        return False
    try:
        with zipfile.ZipFile(path, "r") as zf:
            if zf.testzip() is not None:
                return False
            root_matches = [
                name
                for name in zf.namelist()
                if "/" not in name.rstrip("/")
                and "\\" not in name
                and name.lower() == "jigyosyo.csv"
            ]
            if len(root_matches) != 1:
                return False
            with zf.open(root_matches[0], "r") as raw_fh:
                reader = csv.reader(
                    io.TextIOWrapper(raw_fh, encoding="cp932", errors="strict", newline=""),
                    strict=True,
                )
                row_count = 0
                for row in reader:
                    if len(row) != 13:
                        return False
                    row_count += 1
                return row_count > 0
    except (zipfile.BadZipFile, OSError, UnicodeDecodeError, csv.Error):
        return False


def _fetch_jigyosyo(
    force: bool,
    existing_manifest: dict,
    *,
    version: str | None = None,
) -> dict[str, str | int]:
    """Download Japan Post jigyosyo.zip to data/raw/special/jigyosyo/{sha256}/jigyosyo.zip."""
    existing_entry = existing_manifest.get("jigyosyo")
    if not force and isinstance(existing_entry, dict):
        rel = existing_entry.get("relative_path") or existing_entry.get("path")
        expected_sha = existing_entry.get("sha256")
        if isinstance(rel, str) and isinstance(expected_sha, str):
            existing_path = (ROOT_DIR / rel).resolve()
            if (
                existing_path.is_file()
                and _is_valid_jigyosyo_zip(existing_path)
                and _sha256_file(existing_path) == expected_sha
            ):
                return dict(existing_entry)

    staging_dir = RAW_DIR / "special" / "jigyosyo"
    staging_dir.mkdir(parents=True, exist_ok=True)
    tmp_zip = staging_dir / f".download_{os.getpid()}.zip"
    try:
        _download_to_path(JIGYOSYO_URL, tmp_zip, _is_valid_jigyosyo_zip)
        sha = _sha256_file(tmp_zip)
        final_dest = staging_dir / sha / "jigyosyo.zip"
        final_dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp_zip, final_dest)
    finally:
        if tmp_zip.exists():
            tmp_zip.unlink(missing_ok=True)

    entry = _build_entry_metadata(
        final_dest,
        JIGYOSYO_URL,
        entry_type="japanpost_jigyosyo",
        version=version,
    )
    entry["path"] = entry["relative_path"]
    return entry


def _download_to_path(url: str, dest: Path, validator) -> None:
    """Download URL to dest atomically after validating with validator."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.with_suffix(dest.suffix + ".tmp")
    last_error: Exception | None = None

    for attempt in range(MAX_RETRIES):
        time.sleep(POLITE_DELAY_SEC)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with (
                urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SEC) as resp,
                tmp_path.open("wb") as out_fh,
            ):
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out_fh.write(chunk)
            if not validator(tmp_path):
                raise ValueError(f"Downloaded archive failed validation: {url}")
            os.replace(tmp_path, dest)
            return
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            last_error = exc
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            if attempt + 1 < MAX_RETRIES:
                time.sleep(1.0 * (2**attempt))

    raise RuntimeError(f"Failed to download {url} after {MAX_RETRIES} attempts") from last_error


def _build_entry_metadata(
    path: Path,
    url: str,
    *,
    entry_type: str | None = None,
    survey_id: str | None = None,
    city_name: str | None = None,
    version: str | None = None,
) -> dict[str, str | int]:
    """Create deterministic manifest metadata dict for a downloaded file."""
    abs_path = Path(os.path.abspath(path))
    abs_root = Path(os.path.abspath(ROOT_DIR))
    if abs_path.is_relative_to(abs_root):
        rel_path = abs_path.relative_to(abs_root).as_posix()
    else:
        rel_path = path.resolve().relative_to(ROOT_DIR.resolve()).as_posix()
    entry: dict[str, str | int] = {
        "relative_path": rel_path,
        "sha256": _sha256_file(path),
        "size_bytes": path.stat().st_size,
        "url": url,
    }
    if entry_type is not None:
        entry["type"] = entry_type
    if survey_id is not None:
        entry["survey_id"] = survey_id
    if city_name is not None:
        entry["city_name"] = city_name
    if version is not None:
        entry["version"] = version
    return entry


def _load_existing_manifest() -> dict:
    """Load existing manifest.json if present and valid JSON, else return empty dict."""
    if not MANIFEST_PATH.is_file():
        return {}
    try:
        loaded = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _load_city_names_from_postal(postal_zip_path: Path) -> dict[str, str]:
    """Build deterministic municipality_code -> city_name lookup from utf_ken_all.zip."""
    if not postal_zip_path.is_file():
        return {}
    city_names: dict[str, str] = {}
    with zipfile.ZipFile(postal_zip_path, "r") as zf:
        csv_names = [name for name in zf.namelist() if Path(name).name.lower() == "utf_ken_all.csv"]
        if not csv_names:
            return {}
        target_name = sorted(csv_names)[0]
        with zf.open(target_name, "r") as raw_fh:
            reader = csv.reader(io.TextIOWrapper(raw_fh, encoding="utf-8-sig", newline=""))
            for row in reader:
                if not row or len(row) < 8:
                    continue
                code = row[0].strip()
                name = row[7].strip()
                if code and name and code not in city_names:
                    city_names[code] = name
    return city_names


def _fetch_postal(force: bool, existing_manifest: dict) -> dict[str, str | int]:
    """Download Japan Post utf_ken_all.zip unless already valid and force is False."""
    dest = RAW_DIR / "utf_ken_all.zip"
    if not force and _is_valid_postal_zip(dest):
        existing_url = existing_manifest.get("postal", {}).get("url")
        url = existing_url if isinstance(existing_url, str) else POSTAL_URLS[0]
        return _build_entry_metadata(dest, url, entry_type="japanpost_utf_ken_all")

    errors: list[str] = []
    for url in POSTAL_URLS:
        try:
            _download_to_path(url, dest, _is_valid_postal_zip)
            return _build_entry_metadata(dest, url, entry_type="japanpost_utf_ken_all")
        except Exception as exc:
            errors.append(f"{url}: {exc}")

    raise RuntimeError("Failed to download Japan Post postal ZIP: " + "; ".join(errors))


def _fetch_estat_archive(
    city_code: str,
    city_name: str | None,
    survey_id: str,
    subdir: str,
    force: bool,
) -> tuple[str, dict[str, str | int]]:
    """Download a single e-Stat shapefile ZIP unless valid and force is False."""
    url = estat_url(city_code=city_code, survey_id=survey_id)
    dest = RAW_DIR / subdir / f"{city_code}.zip"
    if force or not _is_valid_estat_zip(dest):
        _download_to_path(url, dest, _is_valid_estat_zip)
    return city_code, _build_entry_metadata(
        dest,
        url,
        survey_id=survey_id,
        city_name=city_name,
    )


def _fetch_mlit_pref_archive(
    pref_code: str,
    version: str,
    subdir: str,
    url_builder: Callable[[str, str], str],
    force: bool,
) -> tuple[str, dict[str, str | int]]:
    """Download an MLIT ISJ prefecture archive unless valid and force is False."""
    url = url_builder(pref_code, version)
    dest = RAW_DIR / subdir / f"{pref_code}000-{version}.zip"
    if force or not _is_valid_isj_zip(dest):
        _download_to_path(url, dest, _is_valid_isj_zip)
    return pref_code, _build_entry_metadata(dest, url, version=version)


def _fetch_mlit_isj_pref(
    pref_code: str,
    force: bool,
    sources: SourcesConfig | None = None,
) -> tuple[str, dict[str, str | int]]:
    """Download MLIT ISJ prefecture archive unless valid and force is False."""
    cfg = sources or load_sources_config()
    return _fetch_mlit_pref_archive(
        pref_code=pref_code,
        version=cfg.mlit_isj_version,
        subdir=cfg.mlit_isj_raw_subdir,
        url_builder=mlit_isj_url,
        force=force,
    )


def _fetch_mlit_oaza_isj_pref(
    pref_code: str,
    force: bool,
    sources: SourcesConfig | None = None,
) -> tuple[str, dict[str, str | int]]:
    """Download MLIT Oaza ISJ prefecture archive unless valid and force is False."""
    cfg = sources or load_sources_config()
    return _fetch_mlit_pref_archive(
        pref_code=pref_code,
        version=cfg.mlit_oaza_isj_version,
        subdir=cfg.mlit_oaza_isj_raw_subdir,
        url_builder=mlit_oaza_isj_url,
        force=force,
    )


def _fetch_abr_pref_archive(
    pref_code: str,
    subdir: str,
    filename_template: str,
    url_builder: Callable[[str], str],
    force: bool,
    entry_type: str,
) -> tuple[str, dict[str, str | int]]:
    """Download a Digital Agency ABR prefecture archive unless valid and force is False."""
    url = url_builder(pref_code)
    dest = RAW_DIR / subdir / filename_template.format(pref_code=pref_code)
    if force or not _is_valid_isj_zip(dest):
        _download_to_path(url, dest, _is_valid_isj_zip)
    return pref_code, _build_entry_metadata(dest, url, entry_type=entry_type)


def _fetch_abr_town_pref(
    pref_code: str,
    force: bool,
    sources: SourcesConfig | None = None,
) -> tuple[str, dict[str, str | int]]:
    """Download Digital Agency ABR town master archive unless valid and force is False."""
    cfg = sources or load_sources_config()
    return _fetch_abr_pref_archive(
        pref_code=pref_code,
        subdir=cfg.abr_town_raw_subdir,
        filename_template="mt_town_pref{pref_code}.csv.zip",
        url_builder=abr_town_url,
        force=force,
        entry_type="digital_agency_abr_town",
    )


def _fetch_abr_town_pos_pref(
    pref_code: str,
    force: bool,
    sources: SourcesConfig | None = None,
) -> tuple[str, dict[str, str | int]]:
    """Download Digital Agency ABR town position archive unless valid and force is False."""
    cfg = sources or load_sources_config()
    return _fetch_abr_pref_archive(
        pref_code=pref_code,
        subdir=cfg.abr_town_pos_raw_subdir,
        filename_template="mt_town_pos_pref{pref_code}.csv.zip",
        url_builder=abr_town_pos_url,
        force=force,
        entry_type="digital_agency_abr_town_pos",
    )


def fetch_region(
    region: RegionSpec,
    force: bool = False,
    include_oaza: bool = False,
    include_abr: bool = False,
    include_jigyosyo: bool = False,
) -> dict:
    """Fetch raw Japan Post, e-Stat, MLIT ISJ, and optional ABR archives into manifest.json."""
    sources = load_sources_config()
    estat_key = sources.estat_manifest_key
    estat_subdir = sources.estat_raw_subdir
    mlit_isj_key = sources.mlit_isj_raw_subdir
    mlit_oaza_key = sources.mlit_oaza_isj_raw_subdir
    abr_town_key = sources.abr_town_raw_subdir
    abr_pos_key = sources.abr_town_pos_raw_subdir

    existing_manifest = _load_existing_manifest()
    postal_entry = _fetch_postal(force=force, existing_manifest=existing_manifest)

    postal_zip_path = RAW_DIR / "utf_ken_all.zip"
    target_codes = (
        region.municipality_codes
        if region.municipality_codes
        else _extract_municipalities_for_prefs_from_postal(region.pref_codes, postal_zip_path)
    )
    cw = load_municipality_crosswalk()
    estat_codes = source_estat_codes_for_targets(target_codes, cw)
    cw_ward_names = {
        rule.old_municipality: rule.old_ward_name for rule in cw.rules if rule.old_ward_name
    }

    city_names = _load_city_names_from_postal(postal_zip_path)
    existing_estat = existing_manifest.get(estat_key)
    existing_estat_map: dict[str, dict[str, str | int]] = (
        dict(existing_estat) if isinstance(existing_estat, dict) else {}
    )
    fetched_estat: dict[str, dict[str, str | int]] = {}

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = {}
        for code in estat_codes:
            existing_entry = existing_estat_map.get(code)
            raw_city_name = (
                existing_entry.get("city_name") if isinstance(existing_entry, dict) else None
            )
            fallback_city_name = raw_city_name if isinstance(raw_city_name, str) else None
            futures[
                executor.submit(
                    _fetch_estat_archive,
                    code,
                    city_names.get(code) or cw_ward_names.get(code) or fallback_city_name,
                    sources.estat_survey_id,
                    estat_subdir,
                    force,
                )
            ] = code
        for future in as_completed(futures):
            city_code, entry = future.result()
            fetched_estat[city_code] = entry

    fetched_mlit: dict[str, dict[str, str | int]] = {}
    for pref_code in sorted(region.pref_codes):
        code, mlit_entry = _fetch_mlit_isj_pref(pref_code=pref_code, force=force, sources=sources)
        fetched_mlit[code] = mlit_entry

    fetched_oaza: dict[str, dict[str, str | int]] = {}
    if include_oaza:
        for pref_code in sorted(region.pref_codes):
            code, oaza_entry = _fetch_mlit_oaza_isj_pref(
                pref_code=pref_code, force=force, sources=sources
            )
            fetched_oaza[code] = oaza_entry

    fetched_abr_town: dict[str, dict[str, str | int]] = {}
    fetched_abr_pos: dict[str, dict[str, str | int]] = {}
    if include_abr:
        for pref_code in sorted(region.pref_codes):
            code, abr_town_entry = _fetch_abr_town_pref(
                pref_code=pref_code, force=force, sources=sources
            )
            fetched_abr_town[code] = abr_town_entry
            code_pos, abr_pos_entry = _fetch_abr_town_pos_pref(
                pref_code=pref_code, force=force, sources=sources
            )
            fetched_abr_pos[code_pos] = abr_pos_entry

    # Merge only the fetched deltas under an inter-process file lock so concurrent fetches
    # never clobber each other, and skip writing when core manifest content is unchanged
    # (preserving exact on-disk bytes across OSes and non-standard formatting).
    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock_path = MANIFEST_PATH.parent / f".{MANIFEST_PATH.name}.lock"
    with _interprocess_file_lock(lock_path):
        latest = _load_existing_manifest()

        def _copy_section(key: str) -> dict:
            val = latest.get(key)
            return dict(val) if isinstance(val, dict) else {}

        merged_estat = _copy_section(estat_key)
        merged_estat.update(fetched_estat)

        merged_mlit = _copy_section(mlit_isj_key)
        merged_mlit.update(fetched_mlit)

        merged_oaza = _copy_section(mlit_oaza_key)
        merged_oaza.update(fetched_oaza)

        merged_abr_town = _copy_section(abr_town_key)
        merged_abr_town.update(fetched_abr_town)

        merged_abr_pos = _copy_section(abr_pos_key)
        merged_abr_pos.update(fetched_abr_pos)

        manifest: dict = {
            estat_key: {code: merged_estat[code] for code in sorted(merged_estat)},
            mlit_isj_key: {code: merged_mlit[code] for code in sorted(merged_mlit)},
            "postal": postal_entry,
        }
        if include_oaza or merged_oaza:
            manifest[mlit_oaza_key] = {code: merged_oaza[code] for code in sorted(merged_oaza)}
        if include_abr or merged_abr_town:
            manifest[abr_town_key] = {
                code: merged_abr_town[code] for code in sorted(merged_abr_town)
            }
        if include_abr or merged_abr_pos:
            manifest[abr_pos_key] = {code: merged_abr_pos[code] for code in sorted(merged_abr_pos)}

        if not MANIFEST_PATH.is_file() or manifest != latest:
            tmp_path = MANIFEST_PATH.parent / (
                f".{MANIFEST_PATH.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
            )
            try:
                tmp_path.write_text(
                    json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                os.replace(tmp_path, MANIFEST_PATH)
            finally:
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)

    # Record optional jigyosyo in dedicated sibling data/special_manifest.json so data/manifest.json
    # stays 100% untouched across OSes and non-standard formatting.
    if include_jigyosyo:
        existing_special = _load_existing_special_manifest()
        jigyosyo_entry = _fetch_jigyosyo(force=force, existing_manifest=existing_special)
        SPECIAL_MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
        sp_lock = SPECIAL_MANIFEST_PATH.parent / f".{SPECIAL_MANIFEST_PATH.name}.lock"
        with _interprocess_file_lock(sp_lock):
            latest_special = _load_existing_special_manifest()
            updated_special = dict(latest_special)
            updated_special["jigyosyo"] = jigyosyo_entry
            if not SPECIAL_MANIFEST_PATH.is_file() or updated_special != latest_special:
                tmp_sp = SPECIAL_MANIFEST_PATH.parent / (
                    f".{SPECIAL_MANIFEST_PATH.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
                )
                try:
                    tmp_sp.write_text(
                        json.dumps(updated_special, indent=2, sort_keys=True, ensure_ascii=False)
                        + "\n",
                        encoding="utf-8",
                    )
                    os.replace(tmp_sp, SPECIAL_MANIFEST_PATH)
                finally:
                    if tmp_sp.exists():
                        tmp_sp.unlink(missing_ok=True)

    return manifest


def fetch_all(
    force: bool = False,
    include_oaza: bool = False,
    include_abr: bool = False,
    include_jigyosyo: bool = False,
) -> dict:
    """Fetch all regions configured in config/regions.json."""
    regions = load_regions()
    if not regions:
        raise ValueError("No regions configured in regions.json")

    if any(not spec.municipality_codes for spec in regions.values()) and not _is_valid_postal_zip(
        RAW_DIR / "utf_ken_all.zip"
    ):
        _fetch_postal(force=False, existing_manifest=_load_existing_manifest())

    manifest: dict = {}
    for region_id in sorted(regions.keys()):
        resolved = resolve_region(region=region_id)
        manifest = fetch_region(
            resolved,
            force=force,
            include_oaza=include_oaza,
            include_abr=include_abr,
            include_jigyosyo=include_jigyosyo,
        )
    return manifest


def _iter_manifest_entries(node: object):
    """Yield every file entry dict in the manifest."""
    if isinstance(node, dict):
        if "relative_path" in node and "sha256" in node:
            yield node
        else:
            for key in sorted(node.keys()):
                yield from _iter_manifest_entries(node[key])


def _verify_entry(entry: object, label: str) -> None:
    """Verify a single manifest entry exists on disk and matches its SHA-256."""
    if not isinstance(entry, dict):
        raise ValueError(f"Malformed manifest entry for {label}: {entry}")

    rel_path = entry.get("relative_path")
    expected_sha = entry.get("sha256")
    if not isinstance(rel_path, str) or not isinstance(expected_sha, str):
        raise ValueError(f"Malformed manifest entry for {label}: {entry}")

    root_resolved = ROOT_DIR.resolve()
    file_path = (root_resolved / Path(rel_path)).resolve()
    if not file_path.is_relative_to(root_resolved):
        raise ValueError(f"Manifest path escapes repository root ({label}): {rel_path}")
    if not file_path.is_file():
        raise ValueError(f"Missing manifest file ({label}): {rel_path}")

    actual_sha = _sha256_file(file_path)
    if actual_sha != expected_sha:
        raise ValueError(
            f"SHA-256 mismatch for {rel_path} ({label}): expected {expected_sha}, got {actual_sha}"
        )


def verify_manifest(region: RegionSpec | None = None) -> dict:
    """Verify data/manifest.json entries exist on disk and match recorded SHA-256 digests."""
    if not MANIFEST_PATH.is_file():
        raise ValueError(f"Manifest file not found: {MANIFEST_PATH}")

    try:
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise ValueError(f"Failed to read manifest {MANIFEST_PATH}: {exc}") from exc

    if not isinstance(manifest, dict):
        raise ValueError(f"Malformed manifest JSON root: {MANIFEST_PATH}")

    sources = load_sources_config()
    estat_key = sources.estat_manifest_key
    mlit_isj_key = sources.mlit_isj_raw_subdir
    mlit_oaza_key = sources.mlit_oaza_isj_raw_subdir
    abr_town_key = sources.abr_town_raw_subdir
    abr_pos_key = sources.abr_town_pos_raw_subdir

    required_keys = ("postal", estat_key, mlit_isj_key)
    for key in required_keys:
        if key not in manifest:
            raise ValueError(f"Manifest missing required section: {key}")

    if not isinstance(manifest[estat_key], dict):
        raise ValueError(f"Manifest section {estat_key} must be an object")
    if not isinstance(manifest[mlit_isj_key], dict):
        raise ValueError(f"Manifest section {mlit_isj_key} must be an object")
    for opt_key in (mlit_oaza_key, abr_town_key, abr_pos_key):
        if opt_key in manifest and not isinstance(manifest[opt_key], dict):
            raise ValueError(f"Manifest section {opt_key} must be an object")

    _verify_entry(manifest["postal"], "postal")

    if region is not None:
        target_codes = (
            region.municipality_codes
            if region.municipality_codes
            else _extract_municipalities_for_prefs_from_postal(
                region.pref_codes, RAW_DIR / "utf_ken_all.zip"
            )
        )
        cw = load_municipality_crosswalk()
        estat_codes = source_estat_codes_for_targets(target_codes, cw)

        estat_map = manifest[estat_key]
        for city_code in estat_codes:
            if city_code not in estat_map:
                raise ValueError(f"Manifest {estat_key} missing municipality: {city_code}")
            _verify_entry(estat_map[city_code], f"{estat_key}.{city_code}")

        mlit_map = manifest[mlit_isj_key]
        for pref_code in sorted(region.pref_codes):
            if pref_code not in mlit_map:
                raise ValueError(f"Manifest {mlit_isj_key} missing prefecture: {pref_code}")
            _verify_entry(mlit_map[pref_code], f"{mlit_isj_key}.{pref_code}")

        for opt_key in (mlit_oaza_key, abr_town_key, abr_pos_key):
            if opt_key in manifest:
                opt_map = manifest[opt_key]
                for pref_code in sorted(region.pref_codes):
                    if pref_code in opt_map:
                        _verify_entry(opt_map[pref_code], f"{opt_key}.{pref_code}")
    else:
        # Exclude optional special-postcodes key ('jigyosyo') from core manifest verification
        core_manifest = {k: v for k, v in manifest.items() if k != "jigyosyo"}
        entries = list(_iter_manifest_entries(core_manifest))
        if not entries:
            raise ValueError(f"Manifest contains no file entries: {MANIFEST_PATH}")
        for entry in entries:
            _verify_entry(entry, str(entry.get("relative_path", "unknown")))

    return manifest


def verify_jigyosyo_manifest(
    special_manifest_path: Path = SPECIAL_MANIFEST_PATH,
) -> dict[str, str | int]:
    """Verify the 'jigyosyo' entry in data/special_manifest.json for special-postcodes builds."""
    if not special_manifest_path.is_file():
        raise ValueError(f"Special manifest file not found: {special_manifest_path}")
    manifest = json.loads(special_manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or "jigyosyo" not in manifest:
        raise ValueError(
            f"Special manifest missing required 'jigyosyo' section: {special_manifest_path}"
        )
    entry = manifest["jigyosyo"]
    _verify_entry(entry, "jigyosyo")
    return entry


def main() -> None:
    """CLI entrypoint for incremental, region-aware data ingestion."""
    parser = argparse.ArgumentParser(
        description="Fetch Japan Post, e-Stat, and MLIT ISJ raw datasets."
    )
    parser.add_argument(
        "--region",
        default=None,
        help="Preset region ID from config/regions.json (e.g. tokyo23, kyoto_city, all_japan).",
    )
    parser.add_argument(
        "--pref",
        default=None,
        help="2-digit prefecture code (e.g. 13, 26).",
    )
    parser.add_argument(
        "--municipalities",
        nargs="+",
        default=None,
        help="One or more 5-digit JIS municipality codes.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download files even if valid archives already exist locally.",
    )
    parser.add_argument(
        "--include-oaza",
        action="store_true",
        help="Also download MLIT Oaza ISJ oaza/chome archives.",
    )
    parser.add_argument(
        "--include-abr",
        action="store_true",
        help="Also download Digital Agency ABR town and town position archives.",
    )
    args = parser.parse_args()

    sources = load_sources_config()
    estat_key = sources.estat_manifest_key
    mlit_isj_key = sources.mlit_isj_raw_subdir
    mlit_oaza_key = sources.mlit_oaza_isj_raw_subdir
    abr_town_key = sources.abr_town_raw_subdir
    abr_pos_key = sources.abr_town_pos_raw_subdir

    if args.region or args.pref or args.municipalities:
        needs_postal = bool(args.pref and not args.region and not args.municipalities)
        if args.region and not args.pref and not args.municipalities:
            preset = load_regions().get(args.region)
            if preset is not None and not preset.municipality_codes:
                needs_postal = True
        if needs_postal and not _is_valid_postal_zip(RAW_DIR / "utf_ken_all.zip"):
            _fetch_postal(force=False, existing_manifest=_load_existing_manifest())

        region_spec = resolve_region(
            region=args.region,
            pref=args.pref,
            municipalities=args.municipalities,
        )
        manifest = fetch_region(
            region_spec,
            force=args.force,
            include_oaza=args.include_oaza,
            include_abr=args.include_abr,
        )
        verified = verify_manifest(region_spec)
        cw = load_municipality_crosswalk()
        estat_count = len(source_estat_codes_for_targets(region_spec.municipality_codes, cw))
        mlit_count = len(region_spec.pref_codes)
        extra_parts = "".join(
            f", {key}={len(verified[key])}"
            for key in (mlit_oaza_key, abr_town_key, abr_pos_key)
            if key in verified
        )
        print(
            f"Ingest complete ({region_spec.region_id}): postal=1, "
            f"{estat_key}={estat_count} (total_manifest={len(verified[estat_key])}), "
            f"{mlit_isj_key}={mlit_count} (total_manifest={len(verified[mlit_isj_key])})"
            f"{extra_parts}, manifest_verified={manifest == verified}"
        )
    else:
        manifest = fetch_all(
            force=args.force,
            include_oaza=args.include_oaza,
            include_abr=args.include_abr,
        )
        verified = verify_manifest()
        estat_count = len(verified.get(estat_key, {}))
        mlit_count = len(verified.get(mlit_key := mlit_isj_key, {}))
        extra_parts = "".join(
            f", {key}={len(verified[key])}"
            for key in (mlit_oaza_key, abr_town_key, abr_pos_key)
            if key in verified
        )
        print(
            f"Ingest complete (all): postal=1, {estat_key}={estat_count}, "
            f"{mlit_key}={mlit_count}{extra_parts}, manifest_verified={manifest == verified}"
        )


if __name__ == "__main__":
    main()
