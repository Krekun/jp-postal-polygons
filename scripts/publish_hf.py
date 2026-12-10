"""Validate and optionally publish staged Hugging Face dataset artifacts.

Defaults strictly to ``--dry-run`` (zero network calls and zero third-party
imports). Passing ``--execute`` lazily imports ``huggingface_hub.HfApi`` and
uploads the validated staging directory and creates the release tag.
"""

from __future__ import annotations

import argparse
import importlib
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_REPO = "Krekun/jp-postal-polygons"
DEFAULT_TAG = "v2026.12"
DEFAULT_STAGING_DIR = Path("dist/release-staging/v2026.12/huggingface")

REQUIRED_HF_FILES: tuple[str, ...] = (
    "japan_postal_areas.parquet",
    "postal_census_crosswalk.parquet",
    "crosswalk.parquet",
    "postal_status.parquet",
    "deferred_areas.parquet",
    "postcode_candidates.parquet",
    "metadata.json",
    "accuracy_report.md",
    "views.sql",
    "views_hf.sql",
    "LICENSE-DATA",
    "README.md",
)

OPTIONAL_SPECIAL_HF_FILES: tuple[str, ...] = (
    "special/special_postcodes.parquet",
    "special/special_postcode_summary.parquet",
    "special/special_views.sql",
    "special/special_views_hf.sql",
    "special/metadata.json",
    "special/special_manifest.json",
    "special/checksums.sha256",
)


@dataclass(frozen=True)
class ValidationSummary:
    """Validated summary of a Hugging Face staging directory."""

    staging_dir: Path
    file_count: int
    total_bytes: int
    license_id: str
    config_names: tuple[str, ...]
    data_file_paths: tuple[str, ...]


def _strip_yaml_quotes(value: str) -> str:
    stripped = value.strip()
    if len(stripped) >= 2 and (
        (stripped.startswith('"') and stripped.endswith('"'))
        or (stripped.startswith("'") and stripped.endswith("'"))
    ):
        return stripped[1:-1]
    return stripped


def _extract_frontmatter_lines(readme_text: str) -> list[str]:
    normalized = readme_text.replace("\r\n", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].strip() != "---":
        raise ValueError("README.md is missing opening YAML frontmatter delimiter '---'")
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            return lines[1:idx]
    raise ValueError("README.md is missing closing YAML frontmatter delimiter '---'")


def _parse_inline_list(raw: str) -> list[str]:
    inner = raw.strip()[1:-1].strip()
    if not inner:
        return []
    return [_strip_yaml_quotes(part) for part in inner.split(",") if part.strip()]


def _parse_configs_block(lines: list[str], start_idx: int) -> tuple[list[dict[str, Any]], int]:
    """Parse the ``configs:`` block from YAML frontmatter lines."""
    configs: list[dict[str, Any]] = []
    current_cfg: dict[str, Any] | None = None
    config_item_indent: int | None = None
    in_data_files = False
    current_df: dict[str, str] | None = None

    idx = start_idx
    while idx < len(lines):
        raw_line = lines[idx]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue

        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0 and not stripped.startswith("- "):
            break

        if stripped.startswith("- "):
            if config_item_indent is None:
                config_item_indent = indent
            item_text = stripped[2:].strip()
            if indent <= config_item_indent:
                if current_cfg is not None:
                    if current_df is not None:
                        current_cfg["data_files"].append(current_df)
                        current_df = None
                    configs.append(current_cfg)
                current_cfg = {"data_files": []}
                in_data_files = False
                if ":" in item_text:
                    k, v = item_text.split(":", 1)
                    current_cfg[k.strip()] = _strip_yaml_quotes(v)
            elif in_data_files and current_cfg is not None:
                if current_df is not None:
                    current_cfg["data_files"].append(current_df)
                    current_df = None
                if ":" in item_text:
                    k, v = item_text.split(":", 1)
                    current_df = {k.strip(): _strip_yaml_quotes(v)}
                else:
                    current_cfg["data_files"].append({"path": _strip_yaml_quotes(item_text)})
        elif current_cfg is not None and ":" in stripped:
            k, v = stripped.split(":", 1)
            key = k.strip()
            val = v.strip()
            if key == "data_files" and not val:
                in_data_files = True
            elif in_data_files and current_df is not None and indent > (config_item_indent or 0):
                current_df[key] = _strip_yaml_quotes(val)
            else:
                if current_df is not None:
                    current_cfg["data_files"].append(current_df)
                    current_df = None
                in_data_files = False
                current_cfg[key] = _strip_yaml_quotes(val)

        idx += 1

    if current_cfg is not None:
        if current_df is not None:
            current_cfg["data_files"].append(current_df)
        configs.append(current_cfg)
    return configs, idx


def parse_dataset_card_frontmatter(readme_text: str) -> dict[str, Any]:
    """Parse Dataset Card YAML frontmatter using Python stdlib only."""
    lines = _extract_frontmatter_lines(readme_text)
    data: dict[str, Any] = {}
    idx = 0
    while idx < len(lines):
        raw_line = lines[idx]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue

        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent > 0 or ":" not in stripped:
            idx += 1
            continue

        key, rest = stripped.split(":", 1)
        key = key.strip()
        val = rest.strip()
        if key == "configs" and not val:
            configs, next_idx = _parse_configs_block(lines, idx + 1)
            data["configs"] = configs
            idx = next_idx
            continue

        if val.startswith("[") and val.endswith("]"):
            data[key] = _parse_inline_list(val)
            idx += 1
            continue

        if not val:
            items: list[str] = []
            next_idx = idx + 1
            while next_idx < len(lines):
                sub_raw = lines[next_idx]
                sub_stripped = sub_raw.strip()
                if not sub_stripped or sub_stripped.startswith("#"):
                    next_idx += 1
                    continue
                sub_indent = len(sub_raw) - len(sub_raw.lstrip(" "))
                if sub_indent == 0 and not sub_stripped.startswith("- "):
                    break
                if sub_stripped.startswith("- "):
                    items.append(_strip_yaml_quotes(sub_stripped[2:]))
                next_idx += 1
            data[key] = items
            idx = next_idx
            continue

        data[key] = _strip_yaml_quotes(val)
        idx += 1

    return data


def validate_staging_dir(staging_dir: Path) -> ValidationSummary:
    """Validate staged Hugging Face files, total size, and Dataset Card metadata."""
    if not staging_dir.is_dir():
        raise FileNotFoundError(f"Staging directory not found: {staging_dir}")

    missing = [name for name in REQUIRED_HF_FILES if not (staging_dir / name).is_file()]
    if missing:
        raise FileNotFoundError(f"Missing required files in {staging_dir}: {', '.join(missing)}")

    readme_text = (staging_dir / "README.md").read_text(encoding="utf-8")
    frontmatter = parse_dataset_card_frontmatter(readme_text)

    license_val = frontmatter.get("license")
    if not isinstance(license_val, str) or not license_val.strip():
        raise ValueError("Dataset Card YAML frontmatter missing non-empty 'license'")

    configs = frontmatter.get("configs")
    if not isinstance(configs, list) or not configs:
        raise ValueError("Dataset Card YAML frontmatter missing non-empty 'configs' list")

    config_names: list[str] = []
    seen_names: set[str] = set()
    data_file_paths: list[str] = []
    for cfg in configs:
        if not isinstance(cfg, dict):
            raise ValueError("Each entry in 'configs' must be a mapping")
        cfg_name = cfg.get("config_name")
        if not isinstance(cfg_name, str) or not cfg_name.strip():
            raise ValueError("Each config entry must specify 'config_name'")
        if cfg_name in seen_names:
            raise ValueError(f"Duplicate config_name in Dataset Card: {cfg_name}")
        seen_names.add(cfg_name)
        config_names.append(cfg_name)

        data_files = cfg.get("data_files")
        if not isinstance(data_files, list) or not data_files:
            raise ValueError(f"Config '{cfg_name}' must define non-empty 'data_files'")

        for entry in data_files:
            if isinstance(entry, dict):
                rel_path = entry.get("path")
            elif isinstance(entry, str):
                rel_path = entry
            else:
                rel_path = None
            if not isinstance(rel_path, str) or not rel_path.strip():
                raise ValueError(f"Config '{cfg_name}' has data_files entry without 'path'")
            resolved = (staging_dir / rel_path).resolve()
            if not resolved.is_relative_to(staging_dir.resolve()) or not resolved.is_file():
                raise FileNotFoundError(
                    f"Config '{cfg_name}' references missing data_files path: {rel_path}"
                )
            data_file_paths.append(rel_path)

    all_files = sorted(p for p in staging_dir.rglob("*") if p.is_file())
    actual_rel_files = {p.relative_to(staging_dir).as_posix() for p in all_files}
    expected_rel_files = set(REQUIRED_HF_FILES)
    if any(rel.startswith("special/") for rel in actual_rel_files):
        expected_rel_files |= set(OPTIONAL_SPECIAL_HF_FILES)
    if actual_rel_files != expected_rel_files:
        extra = sorted(actual_rel_files - expected_rel_files)
        missing_special = sorted(expected_rel_files - actual_rel_files)
        if extra:
            raise ValueError(f"Unexpected extra files in {staging_dir}: {', '.join(extra)}")
        raise FileNotFoundError(
            f"Missing required special files in {staging_dir}: {', '.join(missing_special)}"
        )
    total_bytes = sum(p.stat().st_size for p in all_files)

    return ValidationSummary(
        staging_dir=staging_dir,
        file_count=len(all_files),
        total_bytes=total_bytes,
        license_id=license_val.strip(),
        config_names=tuple(config_names),
        data_file_paths=tuple(data_file_paths),
    )


def publish_hf(
    *,
    staging_dir: Path,
    repo: str = DEFAULT_REPO,
    tag: str = DEFAULT_TAG,
    execute: bool = False,
    commit_message: str | None = None,
) -> ValidationSummary:
    """Validate *staging_dir* and upload + tag only when *execute* is True."""
    summary = validate_staging_dir(staging_dir)
    total_mib = summary.total_bytes / (1024 * 1024)
    mode_label = "EXECUTE" if execute else "DRY-RUN"

    print(f"[{mode_label}] Hugging Face Dataset Publish Summary")
    print(f"  Repository : {repo}")
    print(f"  Tag        : {tag}")
    print(f"  Staging dir: {summary.staging_dir}")
    print(f"  License    : {summary.license_id}")
    print(
        f"  Files      : {summary.file_count} ({total_mib:.2f} MiB / {summary.total_bytes:,} bytes)"
    )
    print(f"  Configs    : {', '.join(summary.config_names)}")
    print(f"  Data files : {', '.join(summary.data_file_paths)}")

    if not execute:
        print("Dry-run complete. Re-run with --execute to upload and tag.")
        return summary

    try:
        hf_hub = importlib.import_module("huggingface_hub")
    except ImportError as exc:
        raise RuntimeError(
            "huggingface_hub is required for --execute. Install it or run with --dry-run."
        ) from exc

    api = hf_hub.HfApi()
    msg = commit_message or f"Release {tag}"
    api.create_repo(repo_id=repo, repo_type="dataset", exist_ok=True)
    api.upload_folder(
        repo_id=repo,
        repo_type="dataset",
        folder_path=str(summary.staging_dir),
        commit_message=msg,
    )
    api.create_tag(
        repo_id=repo,
        repo_type="dataset",
        tag=tag,
        tag_message=msg,
    )
    print(f"Uploaded {summary.file_count} files and tagged {repo}@{tag}.")
    return summary


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate and publish staged dataset assets to Hugging Face Datasets."
    )
    parser.add_argument(
        "--staging-dir",
        type=Path,
        default=DEFAULT_STAGING_DIR,
        help=f"Path to staged huggingface/ directory (default: {DEFAULT_STAGING_DIR}).",
    )
    parser.add_argument(
        "--repo",
        default=DEFAULT_REPO,
        help=f"Hugging Face dataset repository ID (default: {DEFAULT_REPO}).",
    )
    parser.add_argument(
        "--tag",
        default=DEFAULT_TAG,
        help=f"Release tag to create on upload (default: {DEFAULT_TAG}).",
    )
    parser.add_argument(
        "--commit-message",
        default=None,
        help="Optional commit/tag message (default: 'Release <tag>').",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate staging directory and print summary without network calls (default).",
    )
    mode_group.add_argument(
        "--execute",
        action="store_true",
        help="Actually upload to Hugging Face Hub and create the release tag.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for Hugging Face dataset validation and publishing."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        publish_hf(
            staging_dir=args.staging_dir,
            repo=args.repo,
            tag=args.tag,
            execute=bool(args.execute),
            commit_message=args.commit_message,
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"Validation error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
