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
    RegionSpec,
    output_dir_for_region,
    resolve_region,
)
from jp_postal_polygons.crosswalk import (
    load_municipality_crosswalk,
    source_estat_codes_for_targets,
)
from jp_postal_polygons.ingest import verify_manifest

REGIONS = ("tokyo23", "kyoto_city", "sendai_city")
CANARY_EDGE_CASE_MUNICIPALITIES = (
    "01104",
    "04207",
    "22138",
    "22139",
    "22140",
    "22210",
    "26208",
    "32527",
    "41206",
)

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


def _require_local_raw_data_for_spec(region: RegionSpec) -> None:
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
    cw = load_municipality_crosswalk()
    estat_codes = source_estat_codes_for_targets(region.municipality_codes, cw)
    for section_key, codes in (
        ("estat_2020", estat_codes),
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
                    pytest.skip(f"Local raw archive not present for {region.region_id}: {raw_path}")


def _require_local_raw_data(region_id: str) -> None:
    """Skip integration tests cleanly when local raw archives for a preset are absent."""
    _require_local_raw_data_for_spec(resolve_region(region=region_id))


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

    cw = load_municipality_crosswalk()
    estat = manifest["estat_2020"]
    for code in source_estat_codes_for_targets(region.municipality_codes, cw):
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


def test_sendai_city_key_rules() -> None:
    """Verify M-18, S-12, and zero remainder leaks on built sendai_city outputs."""
    out_dir = _ensure_region_outputs_exist("sendai_city")
    metrics = json.loads((out_dir / "metrics.json").read_text(encoding="utf-8"))
    overall = metrics["overall"]
    assert overall["postal_polygons_generated"] >= 400
    assert overall["remainder_leaked_features"] == 0

    rows_by_kc: dict[str, list[dict[str, str]]] = {}
    with (out_dir / "crosswalk.csv").open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            rows_by_kc.setdefault(row["key_code"], []).append(row)

    assert all(
        r["postcode"] == "9800845" and r["match_rule"] == "postal_koaza_other_catchall"
        for r in rows_by_kc["04101004001"]
    )
    assert any(
        r["postcode"] == "9800845" and r["match_rule"] == "postal_koaza_other_catchall"
        for r in rows_by_kc["04101004003"]
    )
    assert any(
        r["postcode"] == "9830821" and r["match_rule"] == "mlit_oaza_spatial_1to1"
        for r in rows_by_kc["04102004202"]
    )


def test_canary_edge_cases_determinism_and_rules(tmp_path: Path) -> None:
    """Run deterministic 9-muni canary covering X-1, S-13, N-11/M-8, M-16, M-17, G-2/S-5, & guards."""
    spec = resolve_region(municipalities=list(CANARY_EDGE_CASE_MUNICIPALITIES))
    _require_local_raw_data_for_spec(spec)
    verify_manifest(spec)

    run1_dir = tmp_path / "run1"
    run2_dir = tmp_path / "run2"
    cli._run_region_pipeline(spec, out_dir=run1_dir)
    cli._run_region_pipeline(spec, out_dir=run2_dir)

    for name in DETERMINISM_TARGET_FILES:
        assert _sha256_file(run1_dir / name) == _sha256_file(run2_dir / name)
        assert (run1_dir / name).read_bytes() == (run2_dir / name).read_bytes()

    metrics = json.loads((run1_dir / "metrics.json").read_text(encoding="utf-8"))
    overall = metrics["overall"]
    assert overall["geometry"]["invalid_features"] == 0
    assert overall["geometry"].get("same_municipality_overlap_pair_count", 0) == 0
    assert overall["remainder_leaked_features"] == 0

    by_muni = metrics["by_municipality"]
    for ham_ward in ("22138", "22139", "22140"):
        assert by_muni[ham_ward]["polygons_generated"] > 0
    assert by_muni["22210"]["polygons_generated"] >= 135
    assert by_muni["32527"]["polygons_generated"] >= 5

    # Verify postal completeness against utf_ken_all.zip
    muni_set = set(spec.municipality_codes)
    raw_keys: list[tuple[str, str, str]] = []
    with zipfile.ZipFile(RAW_DIR / "utf_ken_all.zip", "r") as zf:
        csv_name = sorted(n for n in zf.namelist() if Path(n).name.lower() == "utf_ken_all.csv")[0]
        with zf.open(csv_name, "r") as raw_fh:
            for row in csv.reader(io.TextIOWrapper(raw_fh, encoding="utf-8-sig", newline="")):
                if row and len(row) >= 10 and row[0].strip() in muni_set:
                    raw_keys.append((row[0].strip(), row[2].strip(), row[8].strip()))
    status_keys: list[tuple[str, str, str]] = []
    with (run1_dir / "postal_status.csv").open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            status_keys.append((row["municipality"], row["postcode"], row["town_raw"]))
    assert Counter(status_keys) == Counter(raw_keys)

    # Rule-specific spot checks across all 9 canary municipalities
    cw_rows: list[dict[str, str]] = []
    with (run1_dir / "crosswalk.csv").open("r", encoding="utf-8-sig", newline="") as fh:
        cw_rows = list(csv.DictReader(fh))

    fuji_sb2 = [
        r
        for r in cw_rows
        if r["municipality"] == "22210" and r["match_rule"] == "mlit_oaza_parent_cluster_split"
    ]
    assert len(fuji_sb2) >= 7
    assert any(
        r["municipality"] == "01104"
        and r["match_tier"] == "tier2_direction_filter"
        and r["postcode"] in ("0030022", "0030023")
        for r in cw_rows
    )
    assert any(
        r["municipality"] == "41206" and r["match_rule"] == "estat_oaza_prefix_medial_oaza"
        for r in cw_rows
    )
    assert any(
        r["municipality"] == "26208"
        and r["s_name"] == "寺戸（森本）"
        and r["postcode"] == "6170003"
        and r["match_rule"] == "estat_inline_paren_in_town"
        for r in cw_rows
    )
    assert any(
        r["municipality"] == "26208" and r["match_rule"] == "estat_oaza_prefix_cho_stem"
        for r in cw_rows
    )
    assert any(
        r["municipality"] == "32527" and r["match_rule"] == "unnamed_land_oaza_split"
        for r in cw_rows
    )
    # Negative controls in 04207 名取市:
    assert all(
        r["postcode"] != "9811204"
        for r in cw_rows
        if r["municipality"] == "04207" and r["s_name"] == "閖上字東須賀"
    )
    assert all(
        r["postcode"] != "9811203"
        for r in cw_rows
        if r["municipality"] == "04207" and r["s_name"] == "下増田字南原"
    )
