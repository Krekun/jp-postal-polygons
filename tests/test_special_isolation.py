"""Phase 0 isolation & core invariance regression tests (AST boundaries + Gates A-F)."""

from __future__ import annotations

import ast
import importlib.util
import json
import shutil
import sys
from pathlib import Path
from types import ModuleType

import pyarrow as pa
import pyarrow.parquet as pq
from shapely.geometry import Polygon

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_PKG_DIR = REPO_ROOT / "src" / "jp_postal_polygons"


def _load_verifier() -> ModuleType:
    script_path = REPO_ROOT / "scripts" / "verify_core_invariance.py"
    spec = importlib.util.spec_from_file_location("verify_core_invariance", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["verify_core_invariance"] = module
    spec.loader.exec_module(module)
    return module


verifier = _load_verifier()

CORE_MODULES_FORBIDDING_SPECIAL: tuple[str, ...] = (
    "__init__.py",
    "analytics_db.py",
    "config.py",
    "crosswalk.py",
    "exporter.py",
    "geometry.py",
    "ingest.py",
    "match.py",
    "normalize.py",
    "population.py",
    "report.py",
    "spatial_abr.py",
    "spatial_oaza.py",
    "split_banchi.py",
    "unmapped_audit.py",
)

FORBIDDEN_CORE_CALLS_FROM_SPECIAL: frozenset[str] = frozenset(
    {
        "export_distribution",
        "run_matching",
        "run_split_banchi",
        "build_census_allocation",
        "rebuild_analytics_db",
        "_run_region_pipeline",
    }
)


def _iter_imported_modules(tree: ast.AST) -> list[tuple[str, int]]:
    """Return (module_name, lineno) for every Import / ImportFrom node in *tree*."""
    found: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((alias.name, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            found.append((mod, node.lineno))
            for alias in node.names:
                found.append((f"{mod}.{alias.name}" if mod else alias.name, node.lineno))
    return found


def test_core_modules_never_import_special_postcodes() -> None:
    """AST boundary: no core module may import special_postcodes directly or indirectly."""
    for filename in CORE_MODULES_FORBIDDING_SPECIAL:
        path = SRC_PKG_DIR / filename
        assert path.is_file(), f"Missing expected core module: {path}"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for mod_name, lineno in _iter_imported_modules(tree):
            assert "special_postcodes" not in mod_name, (
                f"Core module {filename}:{lineno} must not import {mod_name}"
            )


def test_cli_only_lazily_imports_special_postcodes() -> None:
    """cli.py must import special_postcodes ONLY inside _cmd_export_special (nowhere else)."""
    cli_path = SRC_PKG_DIR / "cli.py"
    tree = ast.parse(cli_path.read_text(encoding="utf-8"), filename=str(cli_path))
    allowed_fn: ast.FunctionDef | None = None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "_cmd_export_special":
            allowed_fn = node
            continue
        for mod_name, lineno in _iter_imported_modules(node):
            assert "special_postcodes" not in mod_name, (
                f"cli.py:{lineno} must not import {mod_name} outside _cmd_export_special"
            )
    assert allowed_fn is not None, "cli.py must define _cmd_export_special"


def test_special_postcodes_never_imports_core_build_entrypoints() -> None:
    """AST boundary: special_postcodes/ must not import or call core build/export entrypoints."""
    special_dir = SRC_PKG_DIR / "special_postcodes"
    if not special_dir.is_dir():
        return
    for py_file in sorted(special_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    assert alias.name not in FORBIDDEN_CORE_CALLS_FROM_SPECIAL, (
                        f"{py_file.name}:{node.lineno} must not import {alias.name}"
                    )
            elif isinstance(node, ast.Attribute):
                assert node.attr not in FORBIDDEN_CORE_CALLS_FROM_SPECIAL, (
                    f"{py_file.name}:{node.lineno} must not reference {node.attr}"
                )


def _create_synthetic_core_dist(dist_dir: Path, *, git_commit: str = "aaaa1111") -> None:
    """Create a minimal valid 6-Parquet + views.sql + metadata.json + checksums.sha256 dist."""
    dist_dir.mkdir(parents=True, exist_ok=True)
    poly_wkb = Polygon([(139.7, 35.6), (139.8, 35.6), (139.8, 35.7), (139.7, 35.7)]).wkb

    areas_tbl = pa.table(
        {
            "postal_code": pa.array(["1000005", "1000006"], type=pa.string()),
            "pref_code": pa.array(["13", "13"], type=pa.string()),
            "municipality_code": pa.array(["13101", "13101"], type=pa.string()),
            "ward_name": pa.array(["千代田区", "千代田区"], type=pa.string()),
            "postal_town": pa.array(["丸の内", "有楽町"], type=pa.string()),
            "area_m2": pa.array([100000.0, 50000.0], type=pa.float64()),
            "population_est": pa.array([100.0, 50.0], type=pa.float64()),
            "households_est": pa.array([40.0, 20.0], type=pa.float64()),
            "geometry": pa.array([poly_wkb, poly_wkb], type=pa.binary()),
        }
    )
    pq.write_table(areas_tbl, dist_dir / "japan_postal_areas.parquet")

    census_tbl = pa.table(
        {
            "municipality_code": pa.array(["13101", "13101", "13101"], type=pa.string()),
            "postal_code": pa.array(["1000005", "1000006", None], type=pa.string()),
            "allocated_population": pa.array([100.0, 50.0, 10.0], type=pa.float64()),
            "intersection_area_m2": pa.array([100000.0, 50000.0, 5000.0], type=pa.float64()),
            "area_weight": pa.array([1.0, 1.0, 1.0], type=pa.float64()),
            "geometry_method": pa.array(["direct", "direct", "deferred"], type=pa.string()),
        }
    )
    pq.write_table(census_tbl, dist_dir / "postal_census_crosswalk.parquet")

    crosswalk_tbl = pa.table(
        {
            "municipality": pa.array(["13101"], type=pa.string()),
            "postcode": pa.array(["1000005"], type=pa.string()),
            "match_tier": pa.array(["tier1_exact"], type=pa.string()),
        }
    )
    pq.write_table(crosswalk_tbl, dist_dir / "crosswalk.parquet")

    status_tbl = pa.table(
        {
            "municipality": pa.array(["13101"], type=pa.string()),
            "postcode": pa.array(["1000005"], type=pa.string()),
            "status": pa.array(["matched"], type=pa.string()),
        }
    )
    pq.write_table(status_tbl, dist_dir / "postal_status.parquet")

    deferred_tbl = pa.table(
        {
            "municipality": pa.array(["13101"], type=pa.string()),
            "key_code": pa.array(["131010010"], type=pa.string()),
        }
    )
    pq.write_table(deferred_tbl, dist_dir / "deferred_areas.parquet")

    cand_tbl = pa.table(
        {
            "municipality_code": pa.array(["13101"], type=pa.string()),
            "postal_code": pa.array(["1000005"], type=pa.string()),
        }
    )
    pq.write_table(cand_tbl, dist_dir / "postcode_candidates.parquet")

    views_sql = "\n".join(
        [
            "CREATE OR REPLACE VIEW v_postal_areas AS SELECT * FROM read_parquet('japan_postal_areas.parquet');",
            "CREATE OR REPLACE VIEW v_prefecture_summary AS SELECT pref_code, COUNT(*) AS postal_area_count, SUM(population_est) AS total_population_est FROM read_parquet('japan_postal_areas.parquet') GROUP BY pref_code;",
            "CREATE OR REPLACE VIEW v_tier_summary AS SELECT match_tier, COUNT(*) AS feature_count FROM read_parquet('crosswalk.parquet') GROUP BY match_tier;",
            "CREATE OR REPLACE VIEW v_postcode_candidates AS SELECT * FROM read_parquet('postcode_candidates.parquet');",
            "CREATE OR REPLACE VIEW v_unallocated_population_by_reason AS SELECT geometry_method AS unallocated_reason, COUNT(*) AS census_rows FROM read_parquet('postal_census_crosswalk.parquet') WHERE postal_code IS NULL GROUP BY geometry_method;",
            "CREATE OR REPLACE VIEW v_population_conservation_check AS SELECT municipality_code, SUM(population_est) AS postal_population_est FROM read_parquet('japan_postal_areas.parquet') GROUP BY municipality_code;",
            "",
        ]
    )
    (dist_dir / "views.sql").write_text(views_sql, encoding="utf-8", newline="\n")

    metadata = {
        "dataset_version": "v2026.12.2",
        "git_commit": git_commit,
        "counts": {"areas_count": 2},
        "population": {
            "total_allocated_population": 150.0,
            "total_unallocated_population": 10.0,
        },
        "geometry": {"same_municipality_overlap_pair_count": 0},
        "quality_gate": {"passed": True},
    }
    (dist_dir / "metadata.json").write_text(
        json.dumps(metadata, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    _rewrite_checksums(dist_dir)


def _rewrite_checksums(dist_dir: Path) -> None:
    files = sorted(
        (p for p in dist_dir.rglob("*") if p.is_file() and p.name != "checksums.sha256"),
        key=lambda p: p.relative_to(dist_dir).as_posix(),
    )
    lines = [f"{verifier.sha256_file(p)}  {p.relative_to(dist_dir).as_posix()}\n" for p in files]
    (dist_dir / "checksums.sha256").write_text("".join(lines), encoding="utf-8", newline="\n")


def test_invariance_verifier_clean_and_mutations(tmp_path: Path) -> None:
    """Mutation regression: detect 1-row, 1-population, 1-view, and metadata changes."""
    base_dir = tmp_path / "base"
    cand_dir = tmp_path / "cand"
    _create_synthetic_core_dist(base_dir, git_commit="aaaa1111")
    shutil.copytree(base_dir, cand_dir)

    baseline_json = tmp_path / "baseline.json"
    assert (
        verifier.main(["snapshot", "--dist-dir", str(base_dir), "--out", str(baseline_json)]) == 0
    )
    # Refusing to overwrite existing baseline
    assert (
        verifier.main(["snapshot", "--dist-dir", str(base_dir), "--out", str(baseline_json)]) == 2
    )

    # Clean exact match passes
    assert (
        verifier.main(
            [
                "compare",
                "--baseline",
                str(baseline_json),
                "--candidate",
                str(cand_dir),
                "--mode",
                "exact",
            ]
        )
        == 0
    )

    # Provenance-only change (git_commit) fails exact mode (Gate A) but passes build mode (Gate B)
    meta = json.loads((cand_dir / "metadata.json").read_text(encoding="utf-8"))
    meta["git_commit"] = "bbbb2222"
    (cand_dir / "metadata.json").write_text(
        json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )
    _rewrite_checksums(cand_dir)
    assert (
        verifier.main(
            [
                "compare",
                "--baseline",
                str(base_dir),
                "--candidate",
                str(cand_dir),
                "--mode",
                "exact",
            ]
        )
        == 1
    )
    assert (
        verifier.main(
            [
                "compare",
                "--baseline",
                str(base_dir),
                "--candidate",
                str(cand_dir),
                "--mode",
                "build",
            ]
        )
        == 0
    )

    # Mutation 1: change 1 population value by +0.1
    shutil.rmtree(cand_dir)
    shutil.copytree(base_dir, cand_dir)
    tbl = pq.read_table(cand_dir / "japan_postal_areas.parquet")
    mutated_pop = pa.array([100.1, 50.0], type=pa.float64())
    idx = tbl.schema.get_field_index("population_est")
    pq.write_table(
        tbl.set_column(idx, "population_est", mutated_pop), cand_dir / "japan_postal_areas.parquet"
    )
    _rewrite_checksums(cand_dir)
    errs = verifier.compare_snapshots(
        verifier.snapshot_core_dist(base_dir),
        verifier.snapshot_core_dist(cand_dir),
        mode="build",
        baseline_dist=base_dir,
        candidate_dist=cand_dir,
    )
    assert any("[Gate C]" in e for e in errs)
    assert any("[Gate D]" in e for e in errs)

    # Mutation 2: change 1 view definition in views.sql
    shutil.rmtree(cand_dir)
    shutil.copytree(base_dir, cand_dir)
    vsql = (cand_dir / "views.sql").read_text(encoding="utf-8")
    (cand_dir / "views.sql").write_text(
        vsql.replace("SUM(population_est)", "SUM(population_est) + 1"),
        encoding="utf-8",
        newline="\n",
    )
    _rewrite_checksums(cand_dir)
    errs_view = verifier.compare_snapshots(
        verifier.snapshot_core_dist(base_dir),
        verifier.snapshot_core_dist(cand_dir),
        mode="build",
        baseline_dist=base_dir,
        candidate_dist=cand_dir,
    )
    assert any("[Gate D]" in e for e in errs_view)

    # Mutation 3: drop 1 row from crosswalk.parquet
    shutil.rmtree(cand_dir)
    shutil.copytree(base_dir, cand_dir)
    cw_tbl = pq.read_table(cand_dir / "crosswalk.parquet")
    pq.write_table(cw_tbl.slice(0, 0), cand_dir / "crosswalk.parquet")
    _rewrite_checksums(cand_dir)
    errs_row = verifier.compare_snapshots(
        verifier.snapshot_core_dist(base_dir),
        verifier.snapshot_core_dist(cand_dir),
        mode="build",
        baseline_dist=base_dir,
        candidate_dist=cand_dir,
    )
    assert any("crosswalk.parquet" in e for e in errs_row)


def test_gate_f_special_invariants_detect_violations(tmp_path: Path) -> None:
    """Gate F enforces official v1 Arrow schemas, abolished-row exclusion, and per-postcode summary."""
    from jp_postal_polygons.special_postcodes.schema import (
        SpecialPostcodeRecord,
        build_detail_table,
        build_summary_table,
    )

    sp_dir = tmp_path / "special"
    sp_dir.mkdir()

    rec = SpecialPostcodeRecord(
        source="jigyosyo",
        source_version="2026.12",
        source_sha256="0" * 64,
        source_row=1,
        kind="large_office",
        postcode="1008999",
        municipality_code="13101",
        pref_code="13",
        pref_raw="東京都",
        city_raw="千代田区",
        town_raw="丸の内",
        address_detail_raw="１－１－１",
        office_kana_raw="ﾃｽﾄ",
        office_name_raw="テスト",
        old_postcode_raw="100",
        handling_office_raw="銀座",
        code_type="0",
        multi_flag="0",
        update_code="0",
        is_pobox=False,
        pobox_suffix_raw=None,
        town_key="丸の内",
        address_detail_key="1-1-1",
        building_id=None,
        building_name=None,
        floor_label=None,
        floor_number=None,
        parent_postcode="1000005",
        location_precision="block",
        geocode_method="mlit_20_0a_block",
        location_ref="mlit20a:13101:丸の内1丁目:1",
        geocode_reason="matched",
        lon=139.767,
        lat=35.681,
    )
    detail = build_detail_table([rec])
    summary = build_summary_table([rec])
    pq.write_table(detail, sp_dir / "special_postcodes.parquet")
    pq.write_table(summary, sp_dir / "special_postcode_summary.parquet")
    assert verifier.verify_special_reproducibility(sp_dir, sp_dir) == []

    # Partial schema (dropped columns) MUST be rejected by Gate F
    pq.write_table(
        summary.select(["postcode", "record_count", "located_record_count"]),
        sp_dir / "special_postcode_summary.parquet",
    )
    errs_partial = verifier.verify_special_reproducibility(sp_dir)
    assert any("does not match official v1 schema" in e for e in errs_partial)
    pq.write_table(summary, sp_dir / "special_postcode_summary.parquet")

    # Inject update_code == '5'
    bad_detail = detail.set_column(
        detail.schema.get_field_index("update_code"),
        "update_code",
        pa.array(["5"], type=pa.string()),
    )
    pq.write_table(bad_detail, sp_dir / "special_postcodes.parquet")
    errs = verifier.verify_special_reproducibility(sp_dir)
    assert any("update_code == '5'" in e for e in errs)
