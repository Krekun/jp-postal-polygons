"""Integration and reproducibility tests for the nationwide jp-postal-polygons pipeline."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import shutil
import zipfile
from collections import Counter
from pathlib import Path

import pytest
from shapely.geometry import shape

from jp_postal_polygons import cli
from jp_postal_polygons.config import (
    MANIFEST_PATH,
    RAW_DIR,
    REGIONS_INDEX_PATH,
    ROOT_DIR,
    output_dir_for_region,
    resolve_region,
)
from jp_postal_polygons.ingest import verify_manifest

REGIONS = ("tokyo23", "kyoto_city")

EXPECTED_OUTPUT_FILES = (
    "areas.geojson",
    "deferred_areas.geojson",
    "split_voronoi.geojson",
    "split_block_points.geojson",
    "crosswalk.csv",
    "postal_status.csv",
    "metrics.json",
    "accuracy_report.md",
    "banchi_split_examples.csv",
    "banchi_split_examples.md",
)

DETERMINISM_TARGET_FILES = (
    "crosswalk.csv",
    "postal_status.csv",
    "metrics.json",
    "accuracy_report.md",
    "areas.geojson",
    "deferred_areas.geojson",
    "split_voronoi.geojson",
    "split_block_points.geojson",
)


def _sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _require_local_raw_data(region_id: str) -> None:
    """Skip integration tests cleanly when local raw archives are absent (e.g. CI)."""
    postal_zip = RAW_DIR / "utf_ken_all.zip"
    if not postal_zip.is_file():
        pytest.skip(f"Local raw data not present: {postal_zip}")
    if not MANIFEST_PATH.is_file():
        pytest.skip(f"Local manifest not present: {MANIFEST_PATH}")
    try:
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return
    if not isinstance(manifest, dict):
        return
    region = resolve_region(region=region_id)
    for section_key, codes in (
        ("estat_2020", region.municipality_codes),
        ("mlit_isj", region.pref_codes),
    ):
        section = manifest.get(section_key)
        if not isinstance(section, dict):
            continue
        for code in codes:
            entry = section.get(code)
            if isinstance(entry, dict) and isinstance(entry.get("relative_path"), str):
                raw_path = ROOT_DIR / entry["relative_path"]
                if not raw_path.is_file():
                    pytest.skip(f"Local raw archive not present for {region_id}: {raw_path}")


def _ensure_region_outputs_exist(region_id: str) -> Path:
    """Build a region if any expected output artifact is missing and return its output dir."""
    out_dir = output_dir_for_region(region_id)
    if not all((out_dir / name).is_file() for name in EXPECTED_OUTPUT_FILES):
        _require_local_raw_data(region_id)
        cli.main(["build", "--region", region_id])
    return out_dir


@pytest.mark.parametrize("region_id", REGIONS)
def test_manifest_valid_for_region(region_id: str) -> None:
    """verify_manifest(region) succeeds and contains postal, estat_2020, and mlit_isj entries."""
    _require_local_raw_data(region_id)
    region = resolve_region(region=region_id)
    manifest = verify_manifest(region)

    assert "postal" in manifest
    assert manifest["postal"].get("relative_path") == "data/raw/utf_ken_all.zip"
    assert len(str(manifest["postal"].get("sha256", ""))) == 64

    estat = manifest["estat_2020"]
    for code in region.municipality_codes:
        assert code in estat
        assert len(str(estat[code].get("sha256", ""))) == 64

    mlit = manifest["mlit_isj"]
    for pref in region.pref_codes:
        assert pref in mlit
        assert len(str(mlit[pref].get("sha256", ""))) == 64


@pytest.mark.parametrize("region_id", REGIONS)
def test_outputs_and_geometry_valid(region_id: str) -> None:
    """All output artifacts exist and every exported GeoJSON feature is valid."""
    out_dir = _ensure_region_outputs_exist(region_id)

    for filename in EXPECTED_OUTPUT_FILES:
        path = out_dir / filename
        assert path.is_file(), f"Missing output file: {path}"
        assert path.stat().st_size > 0, f"Empty output file: {path}"

    assert REGIONS_INDEX_PATH.is_file()
    regions_index = json.loads(REGIONS_INDEX_PATH.read_text(encoding="utf-8"))
    indexed_ids = {entry["region_id"] for entry in regions_index.get("regions", [])}
    assert region_id in indexed_ids

    geojson = json.loads((out_dir / "areas.geojson").read_text(encoding="utf-8"))
    assert geojson.get("type") == "FeatureCollection"
    features = geojson.get("features", [])
    assert len(features) > 0

    for feat in features:
        geom = shape(feat["geometry"])
        assert geom.is_valid, f"Invalid geometry for {feat.get('properties')}"
        assert geom.geom_type in ("Polygon", "MultiPolygon")

        props = feat["properties"]
        assert props["status"] in ("estimated", "estimated_split_merged")
        postcode = props["postcode"]
        assert isinstance(postcode, str)
        assert len(postcode) == 7 and postcode.isdigit()

        rep_lon = props["rep_lon"]
        rep_lat = props["rep_lat"]
        assert 120 < rep_lon < 155
        assert 20 < rep_lat < 46

    metrics = json.loads((out_dir / "metrics.json").read_text(encoding="utf-8"))
    assert metrics["overall"]["geometry"]["valid_features"] == len(features)
    assert metrics["overall"]["geometry"]["invalid_features"] == 0
    assert metrics["split_voronoi"]["mlit_point_accuracy_pct"] > 0
    assert metrics["split_voronoi"]["overlap_area_m2"] < 1.0


@pytest.mark.parametrize("region_id", REGIONS)
def test_postal_completeness(region_id: str) -> None:
    """Every municipality row in utf_ken_all.zip appears in postal_status.csv."""
    _require_local_raw_data(region_id)
    region = resolve_region(region=region_id)
    out_dir = _ensure_region_outputs_exist(region_id)

    postal_zip_path = RAW_DIR / "utf_ken_all.zip"
    assert postal_zip_path.is_file()
    muni_set = set(region.municipality_codes)

    raw_keys: list[tuple[str, str, str]] = []
    with zipfile.ZipFile(postal_zip_path, "r") as zf:
        csv_names = sorted(
            name for name in zf.namelist() if Path(name).name.lower() == "utf_ken_all.csv"
        )
        assert csv_names
        with zf.open(csv_names[0], "r") as raw_fh:
            reader = csv.reader(io.TextIOWrapper(raw_fh, encoding="utf-8-sig", newline=""))
            for row in reader:
                if not row or len(row) < 10:
                    continue
                municipality = row[0].strip()
                if municipality in muni_set:
                    raw_keys.append((municipality, row[2].strip(), row[8].strip()))

    status_keys: list[tuple[str, str, str]] = []
    with (out_dir / "postal_status.csv").open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            status_keys.append((row["municipality"], row["postcode"], row["town_raw"]))

    assert len(status_keys) == len(raw_keys)
    assert set(status_keys) == set(raw_keys)
    assert Counter(status_keys) == Counter(raw_keys)


@pytest.mark.parametrize("region_id", REGIONS)
def test_deterministic_rebuild(region_id: str, tmp_path: Path) -> None:
    """Two consecutive builds produce 100% bit-for-bit identical SHA-256 hashes."""
    _require_local_raw_data(region_id)
    out_dir = output_dir_for_region(region_id)

    cli.main(["build", "--region", region_id])
    run1_hashes = {name: _sha256_file(out_dir / name) for name in DETERMINISM_TARGET_FILES}
    run1_dir = tmp_path / region_id / "run1"
    run1_dir.mkdir(parents=True, exist_ok=True)
    for name in DETERMINISM_TARGET_FILES:
        shutil.copy2(out_dir / name, run1_dir / name)

    cli.main(["build", "--region", region_id])
    run2_hashes = {name: _sha256_file(out_dir / name) for name in DETERMINISM_TARGET_FILES}

    assert run1_hashes == run2_hashes
    for name in DETERMINISM_TARGET_FILES:
        assert (out_dir / name).read_bytes() == (run1_dir / name).read_bytes()
