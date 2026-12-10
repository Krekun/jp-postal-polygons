"""Build release staging artifacts for GitHub, Hugging Face, and Cloudflare site.

Strictly uses Python standard library modules only. Reads build artifacts from
``dist/{version}`` using an explicit whitelist and emits four outputs under
``dist/release-staging/{version}``:

1. ``github/``: flat GitHub Release assets, deterministic ``ZIP_STORED`` archives,
   ``dist_checksums.sha256``, and ``release_checksums.sha256``.
2. ``huggingface/``: Parquet tables, metadata, ``views_hf.sql``, ``LICENSE-DATA``,
   and a Japanese-first Dataset Card ``README.md`` with per-table ``configs``.
3. ``site/``: Cloudflare Workers Static Assets staging root with public-mode
   ``<meta>`` injection, ``dist/{version}/`` GeoJSON payloads, ``404.html``, and
   ``_headers``.
4. ``RELEASE_NOTES_{version}.md``: Japanese-first GitHub Release notes.
"""

from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import json
import re
import shutil
import sys
import urllib.parse
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

DEFAULT_VERSION = "v2026.12.3"
DEFAULT_MANIFEST = Path("data/manifest.json")
DEFAULT_SPECIAL_MANIFEST = Path("data/special_manifest.json")
DEFAULT_POSTAL_ZIP = Path("data/raw/utf_ken_all.zip")
DEFAULT_VIEWER_DIR = Path("viewer")
DEFAULT_HF_REPO = "Krekun/jp-postal-polygons"
DEFAULT_GITHUB_REPO = "Krekun/jp-postal-polygons"
DEFAULT_SITE_URL = "https://postal-data.kuretan-lab.com"

PARQUET_FILES: tuple[str, ...] = (
    "japan_postal_areas.parquet",
    "postal_census_crosswalk.parquet",
    "crosswalk.parquet",
    "postal_status.parquet",
    "deferred_areas.parquet",
    "postcode_candidates.parquet",
)

DOC_FILES: tuple[str, ...] = (
    "metadata.json",
    "accuracy_report.md",
    "views.sql",
)

SPECIAL_PARQUET_FILES: tuple[str, ...] = (
    "special_postcodes.parquet",
    "special_postcode_summary.parquet",
)

SPECIAL_DIST_FILES: tuple[str, ...] = (
    "special_postcodes.parquet",
    "special_postcode_summary.parquet",
    "special_views.sql",
    "metadata.json",
    "special_manifest.json",
    "checksums.sha256",
)

PREF_CODES: tuple[str, ...] = tuple(f"{i:02d}" for i in range(1, 48))
ZIP_FIXED_DATE_TIME: tuple[int, int, int, int, int, int] = (2026, 12, 1, 0, 0, 0)
PUBLIC_SITE_META = '<meta name="jp-postal-site-mode" content="public">'

VERSION_RE = re.compile(r"^v\d{4}\.\d{2}(?:[-.][A-Za-z0-9]+)?$")
POSTAL_VERSION_RE = re.compile(r"^\d{4}\.\d{2}(?:[-.][A-Za-z0-9]+)?$")
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

REPO_ROOT = Path(__file__).resolve().parent.parent

FALLBACK_LICENSE_DATA = """# Data License (CC BY 4.0) / データライセンス（CC BY 4.0）

Copyright (c) 2026 Kuretan

All generated data artifacts produced by jp-postal-polygons are licensed under the
Creative Commons Attribution 4.0 International (CC BY 4.0) license:
https://creativecommons.org/licenses/by/4.0/

## Primary Data Sources
1. 総務省統計局 e-Stat「令和2年（2020年）国勢調査 小地域（町丁・字等別）境界データ」（A002005212020）
2. 国土交通省（MLIT）「街区レベル位置参照情報（20.0a）」および「大字・町丁目レベル位置参照情報（19.0b）」
3. 日本郵便株式会社「住所の郵便番号データ（utf_ken_all.zip）」
4. デジタル庁「アドレス・ベース・レジストリ（町字マスター・町字位置参照データ）」

## Disclaimers
- 本データは公的機関の公表データをもとに独自アルゴリズムで加工・推計した非公式データです。
- 日本郵便・総務省・国土交通省の公式境界・公式統計ではありません。
- 郵便配達判定、契約・登記・課税等の法的・公式用途への単独利用は非推奨です（公式データとの併用を推奨）。測量法に基づく公共測量等の測量用途には使用できません。
"""


def validate_version(version: str) -> str:
    """Validate release tag identifier format (e.g. ``v2026.12.1``)."""
    if not VERSION_RE.fullmatch(version):
        raise ValueError(
            f"Invalid version identifier {version!r}; expected format like 'v2026.12.1'"
        )
    return version


def validate_postal_version(postal_ver: str) -> str:
    """Validate Japan Post version identifier format (e.g. ``2026.12``)."""
    if not POSTAL_VERSION_RE.fullmatch(postal_ver):
        raise ValueError(
            f"Invalid postal_version identifier {postal_ver!r}; expected format like '2026.12'"
        )
    return postal_ver


def validate_repo_slug(repo: str, label: str = "repository") -> str:
    """Validate ``owner/name`` repository slug."""
    if not REPO_SLUG_RE.fullmatch(repo) or ".." in repo:
        raise ValueError(f"Invalid {label} slug {repo!r}; expected 'owner/name'")
    return repo


def validate_site_url(site_url: str) -> str:
    """Validate public HTTPS base URL without whitespace, quotes, or angle brackets."""
    if any(ch in site_url for ch in ('"', "'", "<", ">")) or any(ch.isspace() for ch in site_url):
        raise ValueError(f"Invalid site URL {site_url!r}: forbidden characters or whitespace")
    parsed = urllib.parse.urlsplit(site_url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"Invalid site URL {site_url!r}: must be an https:// URL")
    return site_url.rstrip("/")


def sha256_file(path: Path) -> str:
    """Return lowercase SHA-256 hex digest for *path*."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_postal_zip_sha256(postal_zip: Path, manifest_path: Path) -> str:
    """Verify *postal_zip* SHA-256 matches ``manifest['postal']['sha256']``."""
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifest file not found: {manifest_path}")
    if not postal_zip.is_file():
        raise FileNotFoundError(f"Postal ZIP file not found: {postal_zip}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    postal_entry = manifest.get("postal")
    if not isinstance(postal_entry, dict):
        raise ValueError(f"Manifest missing 'postal' section: {manifest_path}")
    expected_raw = postal_entry.get("sha256")
    if not isinstance(expected_raw, str) or not expected_raw.strip():
        raise ValueError(f"Manifest missing 'postal.sha256': {manifest_path}")

    expected = expected_raw.strip().lower()
    actual = sha256_file(postal_zip).lower()
    if actual != expected:
        raise ValueError(f"SHA-256 mismatch for {postal_zip}: expected {expected}, got {actual}")
    return actual


def collect_whitelisted_dist_files(dist_dir: Path) -> dict[str, Path]:
    """Collect only explicitly whitelisted distribution files from *dist_dir*."""
    if not dist_dir.is_dir():
        raise FileNotFoundError(f"Distribution directory not found: {dist_dir}")

    rel_paths: list[str] = [
        *PARQUET_FILES,
        *DOC_FILES,
        "checksums.sha256",
        *(f"geojson/{code}.geojson.gz" for code in PREF_CODES),
        *(f"deferred_geojson/{code}.geojson.gz" for code in PREF_CODES),
    ]

    collected: dict[str, Path] = {}
    missing: list[str] = []
    for rel in rel_paths:
        candidate = dist_dir / rel
        if candidate.is_file():
            collected[rel] = candidate
        else:
            missing.append(rel)

    if missing:
        preview = ", ".join(missing[:5])
        suffix = f" (+{len(missing) - 5} more)" if len(missing) > 5 else ""
        raise FileNotFoundError(
            f"Missing whitelisted distribution files in {dist_dir}: {preview}{suffix}"
        )
    return collected


def collect_whitelisted_special_files(special_dist_dir: Path) -> dict[str, Path]:
    """Collect explicitly whitelisted special-postcodes files from *special_dist_dir*."""
    if not special_dist_dir.is_dir():
        raise FileNotFoundError(f"Special distribution directory not found: {special_dist_dir}")
    collected: dict[str, Path] = {}
    missing: list[str] = []
    for rel in SPECIAL_DIST_FILES:
        candidate = special_dist_dir / rel
        if candidate.is_file():
            collected[rel] = candidate
        else:
            missing.append(rel)
    if missing:
        raise FileNotFoundError(
            f"Missing whitelisted special distribution files in {special_dist_dir}: {', '.join(missing)}"
        )
    return collected


def build_special_views_hf_sql(views_sql_text: str, hf_repo: str, version: str) -> str:
    """Rewrite local Parquet references in ``special_views.sql`` to version-pinned ``hf://`` URLs."""
    validate_repo_slug(hf_repo, label="hf_repo")
    validate_version(version)
    normalized = views_sql_text.replace("\r\n", "\n")
    lines = normalized.split("\n")
    if lines and lines[0].strip().startswith("-- DuckDB analytical views"):
        lines = lines[1:]
    body = "\n".join(lines).lstrip("\n")
    pattern = re.compile(r"read_parquet\(\s*'([^']+\.parquet)'\s*\)")
    rewritten = pattern.sub(
        lambda match: f"read_parquet('hf://datasets/{hf_repo}@{version}/special/{match.group(1)}')",
        body,
    )
    header = (
        "-- DuckDB analytical views for Hugging Face Datasets (jp-postal-polygons special postcodes)\n"
        "-- Prerequisite: LOAD spatial; LOAD httpfs;\n\n"
    )
    return header + rewritten


def _write_dir_checksums(target_dir: Path, checksums_name: str = "checksums.sha256") -> Path:
    checksums_path = target_dir / checksums_name
    files = sorted(
        (p for p in target_dir.rglob("*") if p.is_file() and p.name != checksums_name),
        key=lambda p: p.relative_to(target_dir).as_posix(),
    )
    lines = [f"{sha256_file(p)}  {p.relative_to(target_dir).as_posix()}\n" for p in files]
    checksums_path.write_text("".join(lines), encoding="utf-8", newline="\n")
    return checksums_path


def _project_core_manifest_bytes(manifest_path: Path) -> bytes:
    """Return manifest bytes excluding optional 'jigyosyo' key, preserving original line endings."""
    raw_bytes = manifest_path.read_bytes()
    loaded = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(loaded, dict) or "jigyosyo" not in loaded:
        return raw_bytes
    projected = {k: v for k, v in loaded.items() if k != "jigyosyo"}
    text = json.dumps(projected, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if b"\r\n" in raw_bytes:
        text = text.replace("\n", "\r\n")
    return text.encode("utf-8")


def _is_valid_sha256_hex(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _verify_special_bundle(
    *,
    special_dist_dir: Path,
    version: str,
    core_metadata: dict[str, Any],
    dist_files: dict[str, Path],
    postal_zip: Path,
    manifest_path: Path,
    special_manifest_path: Path,
    jigyosyo_zip: Path | None,
    postal_ver: str,
) -> tuple[dict[str, Path], dict[str, Any], dict[str, Any], list[tuple[str, Path | bytes]]]:
    """Strictly validate special dist version, region, core hashes, checksums, and jigyosyo ZIP."""
    special_files = collect_whitelisted_special_files(special_dist_dir)

    # 1. Verify internal special checksums.sha256: reject duplicates, missing, or extra entries
    cs_lines = special_files["checksums.sha256"].read_text(encoding="utf-8").splitlines()
    cs_map: dict[str, str] = {}
    for line_no, line in enumerate(cs_lines, start=1):
        if not line.strip():
            continue
        if "  " not in line:
            raise ValueError(f"Malformed line {line_no} in special checksums.sha256")
        digest, rel = line.split("  ", 1)
        rel_clean = rel.strip()
        if rel_clean in cs_map:
            raise ValueError(f"Duplicate path in special checksums.sha256: {rel_clean}")
        cs_map[rel_clean] = digest.strip().lower()

    required_payloads = tuple(f for f in SPECIAL_DIST_FILES if f != "checksums.sha256")
    if set(cs_map.keys()) != set(required_payloads):
        missing_cs = sorted(set(required_payloads) - set(cs_map.keys()))
        extra_cs = sorted(set(cs_map.keys()) - set(required_payloads))
        raise ValueError(
            f"Special checksums.sha256 file set mismatch: missing={missing_cs}, extra={extra_cs}"
        )
    for rel in required_payloads:
        expected = cs_map[rel]
        if not _is_valid_sha256_hex(expected):
            raise ValueError(f"Invalid SHA-256 hex in special checksums.sha256 for {rel}")
        actual = sha256_file(special_files[rel]).lower()
        if actual != expected:
            raise ValueError(
                f"Special checksum mismatch for {rel}: expected {expected}, got {actual}"
            )

    special_metadata = json.loads(special_files["metadata.json"].read_text(encoding="utf-8"))
    special_manifest = json.loads(
        special_files["special_manifest.json"].read_text(encoding="utf-8")
    )
    if not isinstance(special_metadata, dict) or not isinstance(special_manifest, dict):
        raise ValueError("Special metadata.json and special_manifest.json must be JSON objects")

    # 2. Cross-validate core metadata, special metadata, and special manifest versions & regions
    core_ver = core_metadata.get("dataset_version")
    if core_ver != version:
        raise ValueError(
            f"Core dist dataset_version mismatch: expected {version!r}, got {core_ver!r}"
        )
    sp_ver = special_metadata.get("dataset_version")
    if sp_ver != version:
        raise ValueError(
            f"Special dist dataset_version mismatch: expected {version!r}, got {sp_ver!r}"
        )
    sp_manifest_ver = special_manifest.get("dataset_version")
    if sp_manifest_ver != version:
        raise ValueError(
            f"Special manifest dataset_version mismatch: expected {version!r}, got {sp_manifest_ver!r}"
        )

    core_qg = _as_dict(core_metadata.get("quality_gate"))
    core_region = core_qg.get("region_id")
    if not isinstance(core_region, str) or not core_region.strip():
        raise ValueError(
            "Core dist metadata.json missing required 'quality_gate.region_id' for --include-special"
        )
    sp_region = special_metadata.get("region_id")
    if not isinstance(sp_region, str) or sp_region != core_region:
        raise ValueError(
            f"Special dist region_id mismatch: core has {core_region!r}, special has {sp_region!r}"
        )

    # 3. Verify core dist (areas, deferred, metadata) and utf_ken_all hashes in special_manifest.json
    sp_inputs = _as_dict(special_manifest.get("inputs"))
    core_in = _as_dict(sp_inputs.get("core_dist"))
    if core_in.get("dataset_version") != version:
        raise ValueError(
            "Special manifest inputs.core_dist.dataset_version mismatch: "
            f"expected {version!r}, got {core_in.get('dataset_version')!r}"
        )
    if core_in.get("region_id") != core_region:
        raise ValueError(
            "Special manifest inputs.core_dist.region_id mismatch: "
            f"expected {core_region!r}, got {core_in.get('region_id')!r}"
        )

    for manifest_key, dist_rel in (
        ("japan_postal_areas_sha256", "japan_postal_areas.parquet"),
        ("deferred_areas_sha256", "deferred_areas.parquet"),
        ("metadata_sha256", "metadata.json"),
    ):
        expected_sha = str(core_in.get(manifest_key, "")).strip().lower()
        if not _is_valid_sha256_hex(expected_sha):
            raise ValueError(f"Special manifest missing valid inputs.core_dist.{manifest_key}")
        actual_sha = sha256_file(dist_files[dist_rel]).lower()
        if actual_sha != expected_sha:
            raise ValueError(
                f"Special manifest core {dist_rel} SHA-256 mismatch: "
                f"expected {expected_sha}, got {actual_sha}"
            )

    postal_in = _as_dict(sp_inputs.get("utf_ken_all"))
    expected_postal_sha = str(postal_in.get("sha256", "")).strip().lower()
    if not _is_valid_sha256_hex(expected_postal_sha):
        raise ValueError("Special manifest missing valid inputs.utf_ken_all.sha256")
    actual_postal_sha = sha256_file(postal_zip).lower()
    if actual_postal_sha != expected_postal_sha:
        raise ValueError(
            "Special manifest utf_ken_all.zip SHA-256 mismatch: "
            f"expected {expected_postal_sha}, got {actual_postal_sha}"
        )

    # 4. Build special ZIP entries and strictly reconcile sources vs inputs.jigyosyo
    special_zip_entries: list[tuple[str, Path | bytes]] = [
        (name, special_files[name]) for name in SPECIAL_DIST_FILES
    ]
    sp_sources = special_metadata.get("sources")
    if not isinstance(sp_sources, list) or not sp_sources:
        raise ValueError("Special metadata.json missing non-empty 'sources' list")
    has_jigyosyo_source = "jigyosyo" in sp_sources
    jigyosyo_info = _as_dict(sp_inputs.get("jigyosyo"))

    if has_jigyosyo_source and not jigyosyo_info:
        raise ValueError(
            "Special metadata includes 'jigyosyo' in sources, but special_manifest.json "
            "is missing required inputs.jigyosyo section"
        )
    if not has_jigyosyo_source and jigyosyo_info:
        raise ValueError(
            "Special manifest contains inputs.jigyosyo, but 'jigyosyo' is not in special metadata sources"
        )

    if has_jigyosyo_source:
        expected_j_sha = str(jigyosyo_info.get("sha256", "")).strip().lower()
        if not _is_valid_sha256_hex(expected_j_sha):
            raise ValueError(
                f"Special manifest inputs.jigyosyo.sha256 must be a valid 64-char hex digest, got {expected_j_sha!r}"
            )
        j_filename = str(jigyosyo_info.get("filename") or f"jigyosyo_{postal_ver}.zip")
        resolved_j_zip = jigyosyo_zip
        if resolved_j_zip is None:
            for cand_manifest in (special_manifest_path, manifest_path):
                if not cand_manifest.is_file():
                    continue
                manifest_obj = json.loads(cand_manifest.read_text(encoding="utf-8"))
                j_entry = _as_dict(manifest_obj.get("jigyosyo"))
                j_rel = j_entry.get("relative_path") or j_entry.get("path")
                if isinstance(j_rel, str) and j_rel.strip():
                    resolved_j_zip = Path(j_rel)
                    break
        if resolved_j_zip is None or not resolved_j_zip.is_file():
            raise FileNotFoundError(
                "Special manifest includes jigyosyo, but jigyosyo.zip was not found; "
                "pass --jigyosyo-zip or run 'jp-postal fetch --include-jigyosyo'"
            )
        actual_j_sha = sha256_file(resolved_j_zip).lower()
        if actual_j_sha != expected_j_sha:
            raise ValueError(
                f"SHA-256 mismatch for {resolved_j_zip}: "
                f"expected {expected_j_sha}, got {actual_j_sha}"
            )
        special_zip_entries.append((j_filename, resolved_j_zip))

    return special_files, special_metadata, special_manifest, special_zip_entries


def create_deterministic_stored_zip(
    entries: Sequence[tuple[str, Path | bytes]], out_zip: Path
) -> None:
    """Write a deterministic ``ZIP_STORED`` archive with sorted POSIX paths."""
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    sorted_entries = sorted(entries, key=lambda item: item[0])
    with zipfile.ZipFile(out_zip, mode="w", compression=zipfile.ZIP_STORED) as zf:
        for arcname, src in sorted_entries:
            posix_name = arcname.replace("\\", "/")
            info = zipfile.ZipInfo(filename=posix_name, date_time=ZIP_FIXED_DATE_TIME)
            info.compress_type = zipfile.ZIP_STORED
            info.create_system = 3
            info.external_attr = (0o100644 & 0xFFFF) << 16
            payload = src if isinstance(src, bytes) else src.read_bytes()
            zf.writestr(info, payload, compress_type=zipfile.ZIP_STORED)


def write_release_checksums(github_dir: Path) -> Path:
    """Write ``SHA256SUMS.txt`` for all other files in *github_dir*."""
    checksums_path = github_dir / "SHA256SUMS.txt"
    files = sorted(
        (p for p in github_dir.iterdir() if p.is_file() and p.name != checksums_path.name),
        key=lambda p: p.name,
    )
    lines = [f"{sha256_file(p)}  {p.name}\n" for p in files]
    checksums_path.write_text("".join(lines), encoding="utf-8", newline="\n")
    return checksums_path


def build_views_hf_sql(views_sql_text: str, hf_repo: str, version: str) -> str:
    """Rewrite local Parquet references in ``views.sql`` to Hugging Face ``hf://`` URLs."""
    validate_repo_slug(hf_repo, label="hf_repo")
    validate_version(version)

    normalized = views_sql_text.replace("\r\n", "\n")
    lines = normalized.split("\n")
    if lines and lines[0].strip() == (
        "-- DuckDB analytical views for jp-postal-polygons distribution Parquet files"
    ):
        lines = lines[1:]
    body = "\n".join(lines).lstrip("\n")

    pattern = re.compile(r"read_parquet\(\s*'([^']+\.parquet)'\s*\)")
    rewritten = pattern.sub(
        lambda match: f"read_parquet('hf://datasets/{hf_repo}@{version}/{match.group(1)}')",
        body,
    )
    header = (
        "-- DuckDB analytical views for Hugging Face Datasets (jp-postal-polygons)\n"
        "-- Prerequisite: LOAD spatial; LOAD httpfs;\n"
        "-- Note: For heavy analytical queries, downloading the Parquet files locally\n"
        "-- is recommended to avoid anonymous Hugging Face HTTP 429 rate limits.\n\n"
    )
    return header + rewritten


def _extract_postal_version(metadata: dict[str, Any]) -> str:
    """Extract and validate postal data version from top-level or nested ``sources``."""
    top_ver = metadata.get("postal_version")
    if isinstance(top_ver, str) and top_ver.strip():
        return validate_postal_version(top_ver.strip())
    sources = metadata.get("sources")
    if isinstance(sources, dict):
        nested_ver = sources.get("postal_version")
        if isinstance(nested_ver, str) and nested_ver.strip():
            return validate_postal_version(nested_ver.strip())
    return "2026.12"


def _as_dict(value: Any) -> dict[str, Any]:
    """Return *value* if it is a ``dict``, otherwise an empty ``dict``."""
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    """Return *value* if it is a ``list``, otherwise an empty ``list``."""
    return value if isinstance(value, list) else []


def _extract_metrics_summary(metadata: dict[str, Any], accuracy_report_text: str) -> dict[str, str]:
    """Extract formatted display metrics from *metadata* and *accuracy_report_text*."""
    counts = _as_dict(metadata.get("counts"))
    population = _as_dict(metadata.get("population"))
    geometry = _as_dict(metadata.get("geometry"))
    sources = _as_dict(metadata.get("sources"))
    pref_summary = _as_list(metadata.get("prefecture_summary"))
    quality_gate = _as_dict(metadata.get("quality_gate"))
    checks = _as_dict(quality_gate.get("checks"))

    areas_count = int(counts.get("areas_count", 0))
    partial_count = int(counts.get("partial_area_count", 0))
    deferred_count = int(counts.get("deferred_count", 0))
    candidates_count = int(counts.get("postcode_candidates_count", 0))
    crosswalk_count = int(counts.get("crosswalk_count", 0))
    census_cw_count = int(counts.get("census_crosswalk_count", 0))

    pref_count = len(pref_summary) if pref_summary else 47
    zero_primary = quality_gate.get("zero_primary_area_municipalities")
    zero_primary_count = len(zero_primary) if isinstance(zero_primary, list) else 0
    total_muni_count = (
        sum(int(p.get("municipality_count", 0)) for p in pref_summary if isinstance(p, dict))
        if pref_summary
        else 0
    )
    main_muni_count = max(total_muni_count - zero_primary_count, 0)
    total_area_km2 = (
        sum(float(p.get("area_km2", 0.0)) for p in pref_summary if isinstance(p, dict))
        if pref_summary
        else 0.0
    )

    alloc_pop = float(population.get("total_allocated_population", 0.0))
    alloc_hh = float(population.get("total_allocated_households", 0.0))
    source_pop = float(population.get("total_source_population", 0.0))
    unalloc_pop = float(population.get("total_unallocated_population", 0.0))
    alloc_pct = (alloc_pop / source_pop * 100.0) if source_pop > 0 else 0.0

    cross_muni_pairs = int(
        geometry.get(
            "cross_municipality_overlap_pair_count",
            geometry.get("overlap_pair_count", 0),
        )
    )
    same_muni_pairs = int(geometry.get("same_municipality_overlap_pair_count", 0))

    resolvable_actual = None
    resolvable_check = checks.get("all_japan_resolvable_coverage")
    if isinstance(resolvable_check, dict):
        resolvable_actual = resolvable_check.get("actual")

    def _find_report_pct(key: str) -> str | None:
        match = re.search(rf"`{re.escape(key)}`:\s*\*\*([0-9.]+)\*\*", accuracy_report_text)
        return match.group(1) if match else None

    overall_cov = _find_report_pct("postal_coverage_pct") or "-"
    non_building_cov = _find_report_pct("postal_non_building_coverage_pct") or "-"
    resolvable_cov = _find_report_pct("postal_resolvable_coverage_pct") or (
        f"{float(resolvable_actual):.2f}" if resolvable_actual is not None else "-"
    )

    total_checks = len(checks)
    passed_checks = sum(1 for c in checks.values() if isinstance(c, dict) and bool(c.get("passed")))
    qg_passed = bool(quality_gate.get("passed", False))
    qg_status = (
        f"{passed_checks}/{total_checks} {'PASS' if qg_passed else 'FAIL'}"
        if total_checks > 0
        else ("PASS" if qg_passed else "FAIL")
    )

    return {
        "postal_version": _extract_postal_version(metadata),
        "estat_year": str(sources.get("estat_year", 2020)),
        "pref_count": f"{pref_count}",
        "total_muni_count": f"{total_muni_count:,}",
        "main_muni_count": f"{main_muni_count:,}",
        "zero_primary_count": f"{zero_primary_count}",
        "areas_count": f"{areas_count:,}",
        "partial_count": f"{partial_count:,}",
        "total_area_km2": f"{total_area_km2:,.2f}",
        "deferred_count": f"{deferred_count:,}",
        "candidates_count": f"{candidates_count:,}",
        "crosswalk_count": f"{crosswalk_count:,}",
        "census_cw_count": f"{census_cw_count:,}",
        "alloc_pop": f"{alloc_pop:,.1f}",
        "alloc_hh": f"{alloc_hh:,.1f}",
        "source_pop": f"{source_pop:,.0f}",
        "unalloc_pop": f"{unalloc_pop:,.1f}",
        "alloc_pct": f"{alloc_pct:.2f}",
        "overall_cov": overall_cov,
        "non_building_cov": non_building_cov,
        "resolvable_cov": resolvable_cov,
        "cross_muni_pairs": f"{cross_muni_pairs:,}",
        "same_muni_pairs": f"{same_muni_pairs:,}",
        "qg_status": qg_status,
        "git_commit": str(metadata.get("git_commit", "unknown")),
    }


def build_hf_readme(
    metadata: dict[str, Any],
    accuracy_report_text: str,
    version: str,
    hf_repo: str,
    github_repo: str,
    site_url: str,
    special_metadata: dict[str, Any] | None = None,
) -> str:
    """Build the Japanese-first Hugging Face Dataset Card ``README.md``."""
    validate_version(version)
    validate_repo_slug(hf_repo, label="hf_repo")
    validate_repo_slug(github_repo, label="github_repo")
    site_root = validate_site_url(site_url)
    m = _extract_metrics_summary(metadata, accuracy_report_text)

    configs_lines = [
        "configs:",
        "- config_name: japan_postal_areas",
        "  default: true",
        "  data_files:",
        "  - split: train",
        "    path: japan_postal_areas.parquet",
    ]
    for parquet_name in PARQUET_FILES[1:]:
        cfg_name = parquet_name.removesuffix(".parquet")
        configs_lines.extend(
            [
                f"- config_name: {cfg_name}",
                "  data_files:",
                "  - split: train",
                f"    path: {parquet_name}",
            ]
        )
    if special_metadata is not None:
        for parquet_name in SPECIAL_PARQUET_FILES:
            cfg_name = parquet_name.removesuffix(".parquet")
            configs_lines.extend(
                [
                    f"- config_name: {cfg_name}",
                    "  data_files:",
                    "  - split: train",
                    f"    path: special/{parquet_name}",
                ]
            )

    frontmatter = "\n".join(
        [
            "---",
            "license: cc-by-4.0",
            "language:",
            "- ja",
            'pretty_name: "jp-postal-polygons（日本全国 7桁郵便番号推定ポリゴン・人口統計）"',
            "tags:",
            "- geoparquet",
            "- geospatial",
            "- postal-codes",
            "- japan",
            "- census",
            *configs_lines,
            "---",
        ]
    )

    body = f"""
# jp-postal-polygons ({version})

日本全国の 7 桁郵便番号エリア（推定ポリゴン）および 2020 年国勢調査に基づく面積按分推計人口・世帯数データセットです（**CC BY 4.0 / Kuretan**）。

- **🗺️ ブラウザで地図を見る（解説＆全国地図 Web サイト）**: {site_root}/
- **📦 QGIS用 県別GeoJSON ZIP（GitHub Releases 正本）**: https://github.com/{github_repo}/releases/tag/{version}
- **💻 ソースコード（GitHub リポジトリ）**: https://github.com/{github_repo}

## 1. 3秒で試す：DuckDB `hf://` 直接クエリ（ダウンロード不要）

> **注意**: 拡張は必ず `LOAD spatial; LOAD httpfs;` の順で読み込んでください。大量クエリや結合処理を行う場合は、匿名アクセスの HTTP 429 レート制限を避けるためローカルへダウンロードして利用することを推奨します。

```sql
INSTALL spatial;
INSTALL httpfs;
LOAD spatial;
LOAD httpfs;

SELECT postal_code, municipality_code, ward_name, postal_town,
       ROUND(population_est, 1) AS population_est, area_m2
FROM read_parquet('hf://datasets/{hf_repo}@{version}/japan_postal_areas.parquet')
WHERE pref_code = '23'
ORDER BY population_est DESC
LIMIT 20;
```

分析用ビューは同梱の [`views_hf.sql`](./views_hf.sql) を参照してください。

## 2. データの中身（3行サンプル＆結合時の注意）

1行は **「市区町村コード（`municipality_code`）× 郵便番号（`postal_code`）」** です。先頭ゼロ落ちを防ぐため、`postal_code` と `municipality_code` は **必ず文字列** として扱ってください。

| `postal_code` (文字列) | `municipality_code` (文字列) | `ward_name` | `postal_town` | `population_est` | `is_partial` |
|---|---|---|---|---:|---|
| `"1000005"` | `"13101"` | 千代田区 | 丸の内 | 12.0 | `false` |
| `"4500002"` | `"23105"` | 名古屋市中村区 | 名駅 | 1,240.0 | `false` |
| `"6180000"` | `"26303"` | 乙訓郡大山崎町 | 以下に掲載がない場合 | 145.2 | `false` |

> 同じ郵便番号が複数の市区町村にまたがる場合（例：`6180000`）は複数行になります。`postal_code` だけで JOIN すると行が増える場合があるためご注意ください。

## 3. できること・利用上の注意＆出典表記

- **⭕ 向いている用途**: 商圏分析・出店候補地の人口目安、BI可視化、郵便番号×人口の統計・機械学習
- **⚠️ 単独利用が非推奨な用途**: 郵便物の配達可否判定、登記・課税・契約などの法的／公式用途（公式データとの併用を推奨。なお測量法に基づく公共測量には使用できません）

**商用・業務利用：可能（CC BY 4.0）** — 掲載時は以下をそのまま記載してください：
```text
出典：jp-postal-polygons（Kuretan, CC BY 4.0, {site_root}/｜非公式・推定データ）
```

## 4. 収録ファイル・主な指標サマリー

| ファイル | 説明 |
|---|---|
| `japan_postal_areas.parquet` | 7桁郵便番号推定ポリゴン（GeoParquet, EPSG:4326）＋推計人口・世帯数 |
| `postal_census_crosswalk.parquet` | 郵便番号エリア × 国勢調査小地域（`KEY_CODE`）の面積按分対応表 |
| `crosswalk.parquet` | 国勢調査小地域ごとのマッチング結果・Tier 内訳 |
| `postal_status.parquet` | 日本郵便データ（`utf_ken_all`）各行の解決ステータス |
| `deferred_areas.parquet` | 町域・番地分割等のため保留・未解決とした小地域ポリゴン |
| `postcode_candidates.parquet` | 保留ポリゴンと郵便番号候補の多対多リンク |
| `views.sql` / `views_hf.sql` | DuckDB 分析用ビュー定義（ローカル用 / `hf://` 用） |
| `metadata.json` / `accuracy_report.md` | ビルドメタデータ・精度検証レポート |
| `LICENSE-DATA` | データライセンス（CC BY 4.0）および出典・免責事項 |

<details>
<summary>主な指標サマリー（{version} / 日本郵便 {m["postal_version"]} / 国勢調査 {m["estat_year"]}）</summary>

| 指標 | 値 |
|---|---:|
| 都道府県数 / 市区町村数 | {m["pref_count"]} / {m["total_muni_count"]}（主エリア {m["main_muni_count"]} + 全域保留 {m["zero_primary_count"]}） |
| 郵便番号エリア数 (`japan_postal_areas.parquet`) | **{m["areas_count"]}**（うち分割境界 `is_partial=true`: {m["partial_count"]}） |
| 総面積 | {m["total_area_km2"]} km² |
| カバレッジ（解決可能 / 非ビル / 全体） | **{m["resolvable_cov"]}%** / {m["non_building_cov"]}% / {m["overall_cov"]}% |
| 推計人口（`population_est` 合計） | **{m["alloc_pop"]}**（総人口比 {m["alloc_pct"]}%） |
| 推計世帯数（`households_est` 合計） | {m["alloc_hh"]} |
| 未配分人口（保留ポリゴン等） | {m["unalloc_pop"]} |
| 保留・未解決ポリゴン (`deferred_areas.parquet`) | {m["deferred_count"]} |
| 郵便番号候補リンク (`postcode_candidates.parquet`) | {m["candidates_count"]} |
| 同一市区町村内の重複ペア / 自治体跨ぎ重複ペア | {m["same_muni_pairs"]} / {m["cross_muni_pairs"]} |

</details>

## 5. 出典・ライセンス・免責事項

- **作成者・権利表示**: **Kuretan**（データ: **CC BY 4.0** / コード: **MIT License**）
- **一次データ出典（加工して利用）**:
  - 総務省統計局 e-Stat「令和2年（2020年）国勢調査 小地域（町丁・字等別）境界データ」（調査 ID: `A002005212020`）
  - 国土交通省（MLIT）「街区レベル位置参照情報（`20.0a`）」および「大字・町丁目レベル位置参照情報（`19.0b`）」
  - 日本郵便株式会社「住所の郵便番号データ（`utf_ken_all.zip`）」
  - デジタル庁「アドレス・ベース・レジストリ（町字マスター・町字位置参照データ）」および自治体公式資料にもとづく個別対応表
- **免責事項（必須）**:
  - 本データセットは公的機関の公表データをもとに独自アルゴリズムで加工・推計した**非公式データ**です。日本郵便株式会社・総務省・国土交通省の公式境界・公式統計ではありません。
  - 郵便配達判定、契約・登記・課税等の法的・公式用途への単独利用は非推奨です（公式データとの併用を推奨）。なお、測量法に基づく公共測量等の測量用途には使用できません。
  - 国・府省等または日本郵便株式会社が作成したかのような態様で公表することは禁止されています。
  - 地図上の空白域には未解決・対象外の住所が含まれ、人口ゼロを意味しません。自治体総数との比較には未配分分（`postal_code IS NULL`）も含めてください。
"""
    if special_metadata is not None:
        sp_counts = _as_dict(special_metadata.get("counts"))
        sp_detail = int(sp_counts.get("detail_records", 0))
        sp_summary = int(sp_counts.get("summary_postcodes", 0))
        sp_located = int(sp_counts.get("located_records", 0))
        sp_prec = _as_dict(sp_counts.get("by_precision"))
        prec_summary = " / ".join(f"{k}: {int(v):,}" for k, v in sorted(sp_prec.items()))
        body += f"""
## 6. 特殊郵便番号（高層ビル階層別・大口事業所・私書箱）点データ（`special/`）

2D 町域ポリゴン（`japan_postal_areas.parquet`）には含まれない高層ビル階層別・大口事業所個別番号・私書箱の郵便番号を、既存 6 テーブルから分離した点データ（GeoParquet 1.1.0, OGC:CRS84）として `special/` 配下に収録しています。人口・世帯数・面積按分列は持たせず、主系の人口保存則や面積統計へ一切影響しません。

| ファイル | 説明 |
|---|---|
| `special/special_postcodes.parquet` | 原票明細（{sp_detail:,} 行・座標付与 {sp_located:,} 行）。精度内訳: {prec_summary or "-"} |
| `special/special_postcode_summary.parquet` | 郵便番号検索用サマリ（{sp_summary:,} 番号） |
| `special/special_views_hf.sql` | DuckDB `hf://` 用ビュー定義（`v_special_postcodes` / `v_special_postcode_summary`） |

> 座標はいずれも街区・町字・親郵便番号面・自治体面の代表点であり、所在地の測量実測座標ではありません。
"""
    return frontmatter + "\n" + body.lstrip("\n")


def inject_public_site_meta(html: str, *, canonical_url: str | None = None) -> str:
    """Inject ``jp-postal-site-mode=public`` meta tag and optionally update canonical URL."""
    updated = html
    has_site_mode_meta = re.search(
        r"""<meta\b[^>]*\bname=["']jp-postal-site-mode["']""",
        updated,
        re.IGNORECASE,
    )
    if not has_site_mode_meta:
        charset_pattern = re.compile(r"(<meta\s+charset=[^>]*>)", re.IGNORECASE)
        if charset_pattern.search(updated):
            updated = charset_pattern.sub(
                rf"\1\n  {PUBLIC_SITE_META}",
                updated,
                count=1,
            )
        else:
            head_pattern = re.compile(r"(<head[^>]*>)", re.IGNORECASE)
            if head_pattern.search(updated):
                updated = head_pattern.sub(
                    rf"\1\n  {PUBLIC_SITE_META}",
                    updated,
                    count=1,
                )
            else:
                updated = f"{PUBLIC_SITE_META}\n{updated}"

    if canonical_url is not None:
        safe_canonical = html_lib.escape(canonical_url, quote=True)
        canonical_tag_pattern = re.compile(
            r'<link\s+([^>]*?)rel=["\']canonical["\']([^>]*?)>',
            re.IGNORECASE,
        )

        def _replace_canonical(match: re.Match[str]) -> str:
            full = match.group(0)
            href_pattern = re.compile(r'href=["\'][^"\']*["\']', re.IGNORECASE)
            if href_pattern.search(full):
                return href_pattern.sub(f'href="{safe_canonical}"', full, count=1)
            return f'<link rel="canonical" href="{safe_canonical}">'

        updated = canonical_tag_pattern.sub(_replace_canonical, updated, count=1)

    return updated


def prepare_public_site_html(raw_html: str, *, canonical_url: str | None = None) -> str:
    """Prepare viewer HTML for public static hosting.

    Injects ``jp-postal-site-mode=public``, strips ``data-local-only="true"``
    anchor blocks at build time, rewrites ``href="guide.html"`` to ``href="/"``,
    and optionally updates the canonical URL.
    """
    updated = inject_public_site_meta(raw_html, canonical_url=canonical_url)
    local_anchor_pattern = re.compile(
        r"""[ \t]*<a\b[^>]*\bdata-local-only=(["'])true\1[^>]*>.*?</a>[ \t]*\r?\n?""",
        re.IGNORECASE | re.DOTALL,
    )
    updated = local_anchor_pattern.sub("", updated)
    guide_href_pattern = re.compile(r"""href=(["'])guide\.html\1""", re.IGNORECASE)
    return guide_href_pattern.sub(r"href=\1/\1", updated)


def build_404_html(site_url: str) -> str:
    """Build a clean Japanese 404 page for Cloudflare Workers Static Assets."""
    site_root = html_lib.escape(validate_site_url(site_url), quote=True)
    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="UTF-8" />
  {PUBLIC_SITE_META}
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>ページが見つかりません (404) | jp-postal-polygons</title>
  <link rel="stylesheet" href="/shared.css" />
  <style>
    body {{
      margin: 0;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 24px;
      background: #f8fafc;
      color: #0f172a;
      font-family: var(--font-sans, system-ui, -apple-system, sans-serif);
    }}
    .notfound-card {{
      max-width: 560px;
      width: 100%;
      background: #ffffff;
      border: 1px solid #cbd5e1;
      border-radius: 12px;
      padding: 28px 24px;
      box-shadow: 0 4px 16px rgba(15, 23, 42, 0.06);
    }}
    .notfound-code {{
      display: inline-block;
      font-size: 12px;
      font-weight: 700;
      color: #1e40af;
      background: #dbeafe;
      border-radius: 999px;
      padding: 3px 10px;
      margin-bottom: 10px;
    }}
    .notfound-card h1 {{ margin: 0 0 10px; font-size: 22px; }}
    .notfound-card p {{ margin: 0 0 18px; color: #475569; line-height: 1.65; }}
    .notfound-links {{ display: flex; flex-wrap: wrap; gap: 10px; }}
    .notfound-links a {{
      display: inline-block;
      padding: 8px 14px;
      border-radius: 8px;
      border: 1px solid #cbd5e1;
      text-decoration: none;
      font-weight: 600;
      font-size: 14px;
      color: #0f172a;
      background: #f8fafc;
    }}
    .notfound-links a.primary {{
      background: #1d4ed8;
      border-color: #1d4ed8;
      color: #ffffff;
    }}
    .notfound-footer {{
      margin-top: 18px;
      padding-top: 12px;
      border-top: 1px solid #e2e8f0;
      font-size: 12px;
      color: #64748b;
    }}
  </style>
</head>
<body>
  <main class="notfound-card">
    <span class="notfound-code">404 Not Found</span>
    <h1>お探しのページが見つかりませんでした</h1>
    <p>URL が変更されたか、存在しないパスが指定されています。以下の主要ページから目的のコンテンツへお進みください。</p>
    <nav class="notfound-links" aria-label="主要ページ">
      <a class="primary" href="/">トップ・図解ガイド</a>
      <a href="/release">全国47都道府県 地図</a>
      <a href="/unmapped">未解決郵便番号一覧</a>
    </nav>
    <div class="notfound-footer">
      jp-postal-polygons by Kuretan（データ: CC BY 4.0 / {site_root}/）
    </div>
  </main>
</body>
</html>
"""


def build_headers_file(version: str = DEFAULT_VERSION) -> str:
    """Build Cloudflare Workers Static Assets ``_headers`` configuration."""
    validate_version(version)
    csp = "; ".join(
        [
            "default-src 'self'",
            "script-src 'self' 'unsafe-inline' https://unpkg.com https://static.cloudflareinsights.com",
            "style-src 'self' 'unsafe-inline' https://unpkg.com",
            "img-src 'self' data: https://tile.openstreetmap.org https://*.tile.openstreetmap.org https://unpkg.com",
            "connect-src 'self' https://cloudflareinsights.com",
            "font-src 'self'",
            "object-src 'none'",
            "base-uri 'self'",
            "form-action 'none'",
            "frame-ancestors 'none'",
        ]
    )
    return "\n".join(
        [
            "/*",
            "  X-Content-Type-Options: nosniff",
            "  X-Frame-Options: DENY",
            "  Referrer-Policy: strict-origin-when-cross-origin",
            "  Permissions-Policy: geolocation=(), camera=(), microphone=(), payment=(), usb=()",
            f"  Content-Security-Policy: {csp}",
            "",
            f"/dist/{version}/metadata.json",
            "  Cache-Control: public, max-age=3600",
            "",
            f"/dist/{version}/geojson/*",
            "  Cache-Control: public, max-age=31536000, immutable",
            "",
            f"/dist/{version}/deferred_geojson/*",
            "  Cache-Control: public, max-age=31536000, immutable",
            "",
            "/unmapped_data.js",
            "  Cache-Control: public, max-age=86400",
            "",
        ]
    )


def build_redirects_file() -> str:
    """Build Cloudflare Workers Static Assets ``_redirects`` configuration."""
    return "/guide.html / 301\n/guide / 301\n"


def build_release_notes(
    metadata: dict[str, Any],
    accuracy_report_text: str,
    version: str,
    postal_ver: str,
    hf_repo: str,
    github_repo: str,
    site_url: str,
    special_metadata: dict[str, Any] | None = None,
    special_manifest: dict[str, Any] | None = None,
) -> str:
    """Build Japanese-first ``RELEASE_NOTES_{version}.md`` from *metadata*."""
    validate_version(version)
    validate_postal_version(postal_ver)
    validate_repo_slug(hf_repo, label="hf_repo")
    validate_repo_slug(github_repo, label="github_repo")
    site_root = validate_site_url(site_url)
    m = _extract_metrics_summary(metadata, accuracy_report_text)

    special_section = ""
    if special_metadata is not None:
        sp_counts = _as_dict(special_metadata.get("counts"))
        sp_detail = int(sp_counts.get("detail_records", 0))
        sp_summary = int(sp_counts.get("summary_postcodes", 0))
        sp_located = int(sp_counts.get("located_records", 0))
        sp_prec = _as_dict(sp_counts.get("by_precision"))
        prec_str = " / ".join(f"`{k}`: {int(v):,}" for k, v in sorted(sp_prec.items()))
        sp_inputs = _as_dict(_as_dict(special_manifest).get("inputs"))
        jigyosyo_info = _as_dict(sp_inputs.get("jigyosyo"))
        jigyosyo_note = ""
        if jigyosyo_info:
            j_fname = str(jigyosyo_info.get("filename", f"jigyosyo_{postal_ver}.zip"))
            j_ver = str(jigyosyo_info.get("version", postal_ver))
            jigyosyo_note = f"\n- 同梱原本: `{j_fname}`（日本郵便 大口事業所個別番号データ `{j_ver}`、公式が自由再配布可を明記）"
        special_section = f"""
## 特殊郵便番号（高層ビル階層別・大口事業所・私書箱）点データ（第6アセット）

- **ダウンロード**: [`special_postcodes_{version}.zip`](https://github.com/{github_repo}/releases/download/{version}/special_postcodes_{version}.zip)（Hugging Face: `special/`）
- **収録件数**: 明細 **{sp_detail:,} 行** / サマリ **{sp_summary:,} 番号**（座標付与: {sp_located:,} 行）
- **位置精度内訳**: {prec_str or "-"}{jigyosyo_note}
- **検証手順**: `unzip special_postcodes_{version}.zip -d special && (cd special && sha256sum -c checksums.sha256)`
"""

    return (
        f"""# jp-postal-polygons {version}

日本全国 7 桁郵便番号推定ポリゴンおよび国勢調査小地域面積按分人口・世帯数データセット（`{version}`）の公開リリースです（**CC BY 4.0 / Kuretan**）。

## 用途別ダウンロード（直リンク3択）

| 用途 | ダウンロード | 使い方 |
|---|---|---|
| 🗺️ **QGIS で地図を使う**（県別 GeoJSON ZIP） | [`geojson_{version}.zip`](https://github.com/{github_repo}/releases/download/{version}/geojson_{version}.zip) | 解凍後、`geojson/01..47.geojson.gz` を QGIS にドラッグ＆ドロップ |
| 🦆 **Python / DuckDB で全国分析する**（全国 GeoParquet） | [`japan_postal_areas.parquet`](https://github.com/{github_repo}/releases/download/{version}/japan_postal_areas.parquet) | 110,229エリア・WGS84・人口/世帯/信頼度付き |
| 🔍 **保留エリア・詳細テーブル・再現用メタ一式** | [`extras_{version}.zip`](https://github.com/{github_repo}/releases/download/{version}/extras_{version}.zip) | 点線エリア・詳細テーブル・`metadata.json`・`views.sql`・`utf_ken_all` 等一式 |

- **🌐 ブラウザで今すぐ地図を見る**: {site_root}/ （[全国47都道府県地図]({site_root}/release) / [未解決一覧]({site_root}/unmapped)）
- **🤗 Hugging Face Datasets（`hf://` 直接クエリ用）**: https://huggingface.co/datasets/{hf_repo}

## できること・利用上の注意＆出典表記

- **⭕ 向いている用途**: 商圏分析・出店候補地の人口目安、BI可視化、郵便番号×人口の統計・機械学習
- **⚠️ 単独利用が非推奨な用途**: 郵便物の配達可否判定、登記・課税・契約などの法的／公式用途（公式データとの併用を推奨。なお測量法に基づく公共測量には使用できません）
- **📋 出典記載（商用利用可・CC BY 4.0）**:
  `出典：jp-postal-polygons（Kuretan, CC BY 4.0, {site_root}/｜非公式・推定データ）`

## DuckDB ですぐ試す（ローカル / Hugging Face `hf://`）

```sql
-- Hugging Face Datasets をダウンロードせず直接参照する場合（LOAD spatial; LOAD httpfs; の順序に注意）
INSTALL spatial;
INSTALL httpfs;
LOAD spatial;
LOAD httpfs;

SELECT postal_code, municipality_code, ward_name, postal_town,
       ROUND(population_est, 1) AS population_est
FROM read_parquet('hf://datasets/{hf_repo}@{version}/japan_postal_areas.parquet')
WHERE pref_code = '23'
ORDER BY population_est DESC
LIMIT 20;
```

<details>
<summary>主要指標サマリー・SHA-256 検証手順を見る</summary>

### 1. 主要指標サマリー

| 項目 | 値 |
|---|---:|
| データセット / 日本郵便 / 国勢調査 | `{version}` / `{postal_ver}` / `{m["estat_year"]}` |
| 都道府県数 / 市区町村数 | {m["pref_count"]} / {m["total_muni_count"]}（主エリア {m["main_muni_count"]} + 全域保留 {m["zero_primary_count"]}） |
| 生成郵便番号エリア数 | **{m["areas_count"]}**（分割境界 `is_partial=true`: {m["partial_count"]}） |
| 総面積 | {m["total_area_km2"]} km² |
| カバレッジ（解決可能 / 非ビル / 全体） | **{m["resolvable_cov"]}%** / {m["non_building_cov"]}% / {m["overall_cov"]}% |
| 推計人口 / 推計世帯数 | **{m["alloc_pop"]}**（{m["alloc_pct"]}%） / {m["alloc_hh"]} |
| 未配分人口 | {m["unalloc_pop"]} |
| 保留・未解決ポリゴン数 (`deferred_areas`) | {m["deferred_count"]} |
| 候補リンク数 (`postcode_candidates`) | {m["candidates_count"]} |
| 重複検査（同一自治体 / 自治体跨ぎ） | {m["same_muni_pairs"]} / {m["cross_muni_pairs"]} ペア |
| ビルド元 Git コミット | `{m["git_commit"]}` |

### 2. ダウンロード検証・GeoJSON 展開方法

```bash
# 1. リリースアセット全体のチェックサム検証
sha256sum -c SHA256SUMS.txt

# 2. 県別 GeoJSON・詳細一式を展開
unzip geojson_{version}.zip
unzip extras_{version}.zip

# 3. ビルド成果物（103ファイル）のチェックサム検証
sha256sum -c dist_checksums.sha256
```

</details>

## ライセンス・出典・一次アーカイブ同梱方針・免責事項

- **ライセンス**: データ成果物は **CC BY 4.0**（作成者: **Kuretan**）、プログラムコードは **MIT License** です。
- **一次データ出典（加工して利用）**:
  1. 総務省統計局 e-Stat「令和2年（2020年）国勢調査 小地域（町丁・字等別）境界データ」（調査 ID: `A002005212020`）
  2. 国土交通省（MLIT）「街区レベル位置参照情報（`20.0a`）」および「大字・町丁目レベル位置参照情報（`19.0b`）」
  3. 日本郵便株式会社「住所の郵便番号データ（`utf_ken_all.zip`）」
  4. デジタル庁「アドレス・ベース・レジストリ（町字マスター・町字位置参照データ）」および自治体公式資料にもとづく個別対応表
- **一次アーカイブの同梱方針（`utf_ken_all.zip` のみ同梱）**:
  - 本リリースには日本郵便の公開郵便番号データ `utf_ken_all_{postal_ver}.zip` のみを同梱しています。e-Stat および国土交通省の一次アーカイブ本体は再配布せず、`manifest_{version}.json`（SHA-256・取得 URL 記録）と `jp-postal fetch` により再現可能です。
  - 日本郵便の月次更新後も `{version}` を厳密再現する場合は、同梱の `utf_ken_all_{postal_ver}.zip` を `data/raw/utf_ken_all.zip` へ配置し（`manifest_{version}.json` の SHA-256 と一致確認後）、`--force` を付けずに `jp-postal fetch --region all_japan --include-oaza` を実行したうえで、`git diff --exit-code data/manifest.json` で他のソース定義が変更されていないことを確認してください。
- **免責事項**:
  - 本データセットは公的機関の公表データをもとに独自アルゴリズムで加工・推計した**非公式データ**であり、日本郵便株式会社・総務省・国土交通省の公式境界・公式統計ではありません。
  - 郵便配達判定、契約・登記・課税等の法的・公式用途への単独利用は非推奨です（公式データとの併用を推奨）。なお、測量法に基づく公共測量等の測量用途には使用できません。
  - 国・府省等または日本郵便株式会社が作成したかのような態様で公表することは禁止されています。
  - 地図上の空白域には未解決・対象外の住所が含まれ、人口ゼロを意味しません。自治体総数との比較には未配分分（`postal_code IS NULL`）も含めてください。
"""
        + special_section
    )


def _rewrite_license_data_links(license_text: str, github_repo: str, version: str) -> str:
    """Rewrite repository-relative links in ``LICENSE-DATA`` to absolute GitHub URLs."""
    base_url = f"https://github.com/{github_repo}/blob/{version}"
    rewritten = license_text
    for rel_path in ("LICENSE", "THIRD_PARTY_NOTICES.md", "docs/SOURCES.md"):
        rewritten = rewritten.replace(f"]({rel_path})", f"]({base_url}/{rel_path})")
    return rewritten


def _read_license_data(license_data_path: Path | None) -> str:
    """Return ``LICENSE-DATA`` text from *license_data_path* or repository root fallback."""
    candidates = (
        [license_data_path]
        if license_data_path is not None
        else [
            Path("LICENSE-DATA"),
            REPO_ROOT / "LICENSE-DATA",
        ]
    )
    for candidate in candidates:
        if candidate is not None and candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    return FALLBACK_LICENSE_DATA


def package_release(
    *,
    version: str = DEFAULT_VERSION,
    dist_dir: Path | None = None,
    manifest_path: Path = DEFAULT_MANIFEST,
    postal_zip: Path = DEFAULT_POSTAL_ZIP,
    viewer_dir: Path = DEFAULT_VIEWER_DIR,
    out_dir: Path | None = None,
    hf_repo: str = DEFAULT_HF_REPO,
    github_repo: str = DEFAULT_GITHUB_REPO,
    site_url: str = DEFAULT_SITE_URL,
    license_data_path: Path | None = None,
    include_special: bool = False,
    special_dist_dir: Path | None = None,
    special_manifest_path: Path = DEFAULT_SPECIAL_MANIFEST,
    jigyosyo_zip: Path | None = None,
) -> dict[str, Path]:
    """Stage GitHub, Hugging Face, Cloudflare site, and release notes outputs."""
    validate_version(version)
    validate_repo_slug(hf_repo, label="hf_repo")
    validate_repo_slug(github_repo, label="github_repo")
    site_root = validate_site_url(site_url)

    resolved_dist = dist_dir if dist_dir is not None else Path("dist") / version
    resolved_out = out_dir if out_dir is not None else Path("dist") / "release-staging" / version

    verify_postal_zip_sha256(postal_zip, manifest_path)
    dist_files = collect_whitelisted_dist_files(resolved_dist)

    if not viewer_dir.is_dir():
        raise FileNotFoundError(f"Viewer directory not found: {viewer_dir}")

    required_viewer_files = (
        "guide.html",
        "release.html",
        "unmapped.html",
        "shared.css",
        "unmapped_data.js",
    )
    for name in required_viewer_files:
        if not (viewer_dir / name).is_file():
            raise FileNotFoundError(f"Required viewer file not found: {viewer_dir / name}")

    metadata_text = dist_files["metadata.json"].read_text(encoding="utf-8")
    metadata = json.loads(metadata_text)
    if not isinstance(metadata, dict):
        raise ValueError("metadata.json must contain a JSON object")

    accuracy_report_text = dist_files["accuracy_report.md"].read_text(encoding="utf-8")
    views_sql_text = dist_files["views.sql"].read_text(encoding="utf-8")
    postal_ver = _extract_postal_version(metadata)

    # Validate special dist BEFORE deleting/mutating any existing staging directories
    special_metadata: dict[str, Any] | None = None
    special_manifest: dict[str, Any] | None = None
    special_files: dict[str, Path] | None = None
    special_zip_entries: list[tuple[str, Path | bytes]] = []
    if include_special:
        resolved_special = (
            special_dist_dir
            if special_dist_dir is not None
            else Path("dist") / "special-postcodes" / version
        )
        (
            special_files,
            special_metadata,
            special_manifest,
            special_zip_entries,
        ) = _verify_special_bundle(
            special_dist_dir=resolved_special,
            version=version,
            core_metadata=metadata,
            dist_files=dist_files,
            postal_zip=postal_zip,
            manifest_path=manifest_path,
            special_manifest_path=special_manifest_path,
            jigyosyo_zip=jigyosyo_zip,
            postal_ver=postal_ver,
        )

    github_dir = resolved_out / "github"
    hf_dir = resolved_out / "huggingface"
    site_dir = resolved_out / "site"
    for target_dir in (github_dir, hf_dir, site_dir):
        if target_dir.exists():
            shutil.rmtree(target_dir)
        target_dir.mkdir(parents=True, exist_ok=True)

    # a) github/ (5-file slim release layout)
    for name in ("japan_postal_areas.parquet", "postal_census_crosswalk.parquet"):
        shutil.copy2(dist_files[name], github_dir / name)

    geojson_entries = [
        (f"geojson/{code}.geojson.gz", dist_files[f"geojson/{code}.geojson.gz"])
        for code in PREF_CODES
    ]
    create_deterministic_stored_zip(geojson_entries, github_dir / f"geojson_{version}.zip")

    extras_entries: list[tuple[str, Path | bytes]] = [
        *(
            (name, dist_files[name])
            for name in (
                "crosswalk.parquet",
                "postal_status.parquet",
                "deferred_areas.parquet",
                "postcode_candidates.parquet",
                *DOC_FILES,
            )
        ),
        (f"manifest_{version}.json", _project_core_manifest_bytes(manifest_path)),
        (f"utf_ken_all_{postal_ver}.zip", postal_zip),
        ("dist_checksums.sha256", dist_files["checksums.sha256"]),
        *(
            (
                f"deferred_geojson/{code}.geojson.gz",
                dist_files[f"deferred_geojson/{code}.geojson.gz"],
            )
            for code in PREF_CODES
        ),
    ]
    create_deterministic_stored_zip(extras_entries, github_dir / f"extras_{version}.zip")

    if include_special:
        create_deterministic_stored_zip(
            special_zip_entries,
            github_dir / f"special_postcodes_{version}.zip",
        )

    write_release_checksums(github_dir)

    # b) huggingface/
    for name in (*PARQUET_FILES, *DOC_FILES):
        shutil.copy2(dist_files[name], hf_dir / name)

    if include_special and special_files is not None:
        hf_special_dir = hf_dir / "special"
        hf_special_dir.mkdir(parents=True, exist_ok=True)
        for name in (
            "special_postcodes.parquet",
            "special_postcode_summary.parquet",
            "special_views.sql",
            "metadata.json",
            "special_manifest.json",
        ):
            shutil.copy2(special_files[name], hf_special_dir / name)
        special_views_text = special_files["special_views.sql"].read_text(encoding="utf-8")
        (hf_special_dir / "special_views_hf.sql").write_text(
            build_special_views_hf_sql(special_views_text, hf_repo=hf_repo, version=version),
            encoding="utf-8",
            newline="\n",
        )
        _write_dir_checksums(hf_special_dir)

    license_data_text = _rewrite_license_data_links(
        _read_license_data(license_data_path),
        github_repo=github_repo,
        version=version,
    )
    (hf_dir / "LICENSE-DATA").write_text(license_data_text, encoding="utf-8", newline="\n")
    (hf_dir / "views_hf.sql").write_text(
        build_views_hf_sql(views_sql_text, hf_repo=hf_repo, version=version),
        encoding="utf-8",
        newline="\n",
    )
    (hf_dir / "README.md").write_text(
        build_hf_readme(
            metadata=metadata,
            accuracy_report_text=accuracy_report_text,
            version=version,
            hf_repo=hf_repo,
            github_repo=github_repo,
            site_url=site_root,
            special_metadata=special_metadata,
        ),
        encoding="utf-8",
        newline="\n",
    )

    # c) site/
    guide_html = (viewer_dir / "guide.html").read_text(encoding="utf-8")
    (site_dir / "index.html").write_text(
        prepare_public_site_html(guide_html, canonical_url=f"{site_root}/"),
        encoding="utf-8",
        newline="\n",
    )
    for page_name in ("release.html", "unmapped.html"):
        page_html = (viewer_dir / page_name).read_text(encoding="utf-8")
        (site_dir / page_name).write_text(
            prepare_public_site_html(page_html),
            encoding="utf-8",
            newline="\n",
        )

    shutil.copy2(viewer_dir / "shared.css", site_dir / "shared.css")
    dist_unmapped = resolved_dist / "unmapped_data.js"
    shutil.copy2(
        dist_unmapped if dist_unmapped.is_file() else (viewer_dir / "unmapped_data.js"),
        site_dir / "unmapped_data.js",
    )

    site_dist_dir = site_dir / "dist" / version
    (site_dist_dir / "geojson").mkdir(parents=True, exist_ok=True)
    (site_dist_dir / "deferred_geojson").mkdir(parents=True, exist_ok=True)
    shutil.copy2(dist_files["metadata.json"], site_dist_dir / "metadata.json")
    for code in PREF_CODES:
        shutil.copy2(
            dist_files[f"geojson/{code}.geojson.gz"],
            site_dist_dir / "geojson" / f"{code}.geojson.gz",
        )
        shutil.copy2(
            dist_files[f"deferred_geojson/{code}.geojson.gz"],
            site_dist_dir / "deferred_geojson" / f"{code}.geojson.gz",
        )

    (site_dir / "404.html").write_text(build_404_html(site_root), encoding="utf-8", newline="\n")
    (site_dir / "_headers").write_text(build_headers_file(version), encoding="utf-8", newline="\n")
    (site_dir / "_redirects").write_text(build_redirects_file(), encoding="utf-8", newline="\n")

    # d) RELEASE_NOTES_{version}.md
    release_notes_path = resolved_out / f"RELEASE_NOTES_{version}.md"
    release_notes_path.write_text(
        build_release_notes(
            metadata=metadata,
            accuracy_report_text=accuracy_report_text,
            version=version,
            postal_ver=postal_ver,
            hf_repo=hf_repo,
            github_repo=github_repo,
            site_url=site_root,
            special_metadata=special_metadata,
            special_manifest=special_manifest,
        ),
        encoding="utf-8",
        newline="\n",
    )

    return {
        "out_dir": resolved_out,
        "github_dir": github_dir,
        "huggingface_dir": hf_dir,
        "site_dir": site_dir,
        "release_notes": release_notes_path,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Stage release assets for GitHub Releases, Hugging Face, and Cloudflare site."
    )
    parser.add_argument(
        "--version",
        default=DEFAULT_VERSION,
        help=f"Release version tag (default: {DEFAULT_VERSION}).",
    )
    parser.add_argument(
        "--dist-dir",
        type=Path,
        default=None,
        help="Input build directory (default: dist/{version}).",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=DEFAULT_MANIFEST,
        help=f"Path to data manifest JSON (default: {DEFAULT_MANIFEST}).",
    )
    parser.add_argument(
        "--postal-zip",
        type=Path,
        default=DEFAULT_POSTAL_ZIP,
        help=f"Path to utf_ken_all.zip (default: {DEFAULT_POSTAL_ZIP}).",
    )
    parser.add_argument(
        "--viewer-dir",
        type=Path,
        default=DEFAULT_VIEWER_DIR,
        help=f"Path to viewer directory (default: {DEFAULT_VIEWER_DIR}).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Output staging directory (default: dist/release-staging/{version}).",
    )
    parser.add_argument(
        "--hf-repo",
        default=DEFAULT_HF_REPO,
        help=f"Hugging Face dataset repository ID (default: {DEFAULT_HF_REPO}).",
    )
    parser.add_argument(
        "--github-repo",
        default=DEFAULT_GITHUB_REPO,
        help=f"GitHub repository owner/name (default: {DEFAULT_GITHUB_REPO}).",
    )
    parser.add_argument(
        "--site-url",
        default=DEFAULT_SITE_URL,
        help=f"Public web viewer URL (default: {DEFAULT_SITE_URL}).",
    )
    parser.add_argument(
        "--include-special",
        action="store_true",
        help="Include 6th GitHub asset special_postcodes_{version}.zip and HF special/ configs.",
    )
    parser.add_argument(
        "--special-dist-dir",
        type=Path,
        default=None,
        help="Input special-postcodes build directory (default: dist/special-postcodes/{version}).",
    )
    parser.add_argument(
        "--jigyosyo-zip",
        type=Path,
        default=None,
        help="Optional explicit path to jigyosyo.zip when bundling Phase 2 special archive.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for staging release artifacts."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    outputs = package_release(
        version=args.version,
        dist_dir=args.dist_dir,
        manifest_path=args.manifest,
        postal_zip=args.postal_zip,
        viewer_dir=args.viewer_dir,
        out_dir=args.out_dir,
        hf_repo=args.hf_repo,
        github_repo=args.github_repo,
        site_url=args.site_url,
        include_special=args.include_special,
        special_dist_dir=args.special_dist_dir,
        jigyosyo_zip=args.jigyosyo_zip,
    )
    print(f"Staged release outputs under {outputs['out_dir']}:")
    for label, path in outputs.items():
        if label != "out_dir":
            print(f"  - {label}: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
