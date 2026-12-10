"""End-to-end tests for export-special sibling output, strict core/manifest checks, and Gate A/F."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from shapely.geometry import Polygon

from jp_postal_polygons.config import RegionSpec
from jp_postal_polygons.special_postcodes.export import export_special_postcodes


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_mini_core_dist(
    core_dir: Path,
    *,
    version: str = "v2026.12.2",
    region_id: str = "tokyo23",
    postal_version: str = "2026.12",
) -> None:
    core_dir.mkdir(parents=True, exist_ok=True)
    poly_wkb = Polygon([(139.76, 35.67), (139.77, 35.67), (139.77, 35.68), (139.76, 35.68)]).wkb
    areas = pa.table(
        {
            "postal_code": pa.array(["1000005"], type=pa.string()),
            "pref_code": pa.array(["13"], type=pa.string()),
            "municipality_code": pa.array(["13101"], type=pa.string()),
            "geometry": pa.array([poly_wkb], type=pa.binary()),
        }
    )
    pq.write_table(areas, core_dir / "japan_postal_areas.parquet")

    deferred = pa.table(
        {
            "municipality": pa.array(["13101"], type=pa.string()),
            "geometry": pa.array([poly_wkb], type=pa.binary()),
        }
    )
    pq.write_table(deferred, core_dir / "deferred_areas.parquet")

    (core_dir / "metadata.json").write_text(
        json.dumps(
            {
                "dataset_version": version,
                "sources": {"postal_version": postal_version},
                "quality_gate": {"region_id": region_id, "passed": True},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )

    lines = [
        f"{_sha256_file(core_dir / name)}  {name}\n"
        for name in sorted(
            ("deferred_areas.parquet", "japan_postal_areas.parquet", "metadata.json")
        )
    ]
    (core_dir / "checksums.sha256").write_text("".join(lines), encoding="utf-8", newline="\n")


def _make_mini_postal_zip(path: Path) -> Path:
    rows = [
        [
            "13101",
            "100  ",
            "1000005",
            "ﾄｳｷｮｳﾄ",
            "ﾁﾖﾀﾞｸ",
            "ﾏﾙﾉｳﾁ",
            "東京都",
            "千代田区",
            "丸の内（次のビルを除く）",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
        ],
        [
            "13101",
            "100  ",
            "1007001",
            "ﾄｳｷｮｳﾄ",
            "ﾁﾖﾀﾞｸ",
            "ﾏﾙﾉｳﾁ",
            "東京都",
            "千代田区",
            "丸の内ＪＰタワー（１階）",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
        ],
    ]
    buf = "\n".join(",".join(f'"{c}"' for c in r) for r in rows) + "\n"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("utf_ken_all.csv", buf.encode("utf-8"))
    return path


def _make_mini_manifest(manifest_path: Path, postal_zip: Path) -> Path:
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(
            {
                "postal": {
                    "relative_path": "data/raw/utf_ken_all.zip",
                    "sha256": _sha256_file(postal_zip),
                }
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return manifest_path


def _make_mini_jigyosyo_zip(path: Path) -> Path:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(
        [
            "13101",
            "ﾃｽﾄ",
            "テスト本社",
            "東京都",
            "千代田区",
            "丸の内",
            "１－１－１",
            "1008999",
            "100",
            "銀座",
            "0",
            "0",
            "0",
        ]
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("JIGYOSYO.CSV", buf.getvalue().encode("cp932"))
    return path


def test_export_special_atomic_reproducible_and_strict_guards(tmp_path: Path) -> None:
    core_dir = tmp_path / "dist" / "v2026.12.2"
    _make_mini_core_dist(core_dir, region_id="tokyo23")
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    postal_zip = _make_mini_postal_zip(raw_dir / "utf_ken_all.zip")
    manifest_path = _make_mini_manifest(tmp_path / "manifest.json", postal_zip)
    jigyosyo_zip = _make_mini_jigyosyo_zip(raw_dir / "jigyosyo.zip")

    spec = RegionSpec(
        region_id="tokyo23",
        label="Tokyo 23",
        pref_codes=("13",),
        municipality_codes=("13101",),
    )

    # Guard: cannot write inside core_dir
    with pytest.raises(ValueError, match="sibling directory"):
        export_special_postcodes(
            region_spec=spec,
            dataset_version="v2026.12.2",
            postal_version="2026.12",
            sources=["building-floor"],
            core_dist_dir=core_dir,
            out_dir=core_dir / "special",
            raw_dir=raw_dir,
            manifest_path=manifest_path,
            postal_zip_path=postal_zip,
        )

    # Must-fix #1: same-version different-region core dist rejected
    all_japan_spec = RegionSpec(
        region_id="all_japan",
        label="All Japan",
        pref_codes=("13",),
        municipality_codes=("13101",),
    )
    with pytest.raises(ValueError, match="Region mismatch"):
        export_special_postcodes(
            region_spec=all_japan_spec,
            dataset_version="v2026.12.2",
            postal_version="2026.12",
            sources=["building-floor"],
            core_dist_dir=core_dir,
            out_dir=tmp_path / "dist" / "special-postcodes" / "wrong_region",
            raw_dir=raw_dir,
            manifest_path=manifest_path,
            postal_zip_path=postal_zip,
        )

    # Guard: version mismatch rejected
    with pytest.raises(ValueError, match="Version mismatch"):
        export_special_postcodes(
            region_spec=spec,
            dataset_version="v2099.01",
            postal_version="2026.12",
            sources=["building-floor"],
            core_dist_dir=core_dir,
            out_dir=tmp_path / "dist" / "special-postcodes" / "v2099.01",
            raw_dir=raw_dir,
            manifest_path=manifest_path,
            postal_zip_path=postal_zip,
        )

    # Must-fix #2: postal_version mismatch rejected
    with pytest.raises(ValueError, match="Postal version mismatch"):
        export_special_postcodes(
            region_spec=spec,
            dataset_version="v2026.12.2",
            postal_version="2099.01",
            sources=["building-floor"],
            core_dist_dir=core_dir,
            out_dir=tmp_path / "dist" / "special-postcodes" / "wrong_postal_ver",
            raw_dir=raw_dir,
            manifest_path=manifest_path,
            postal_zip_path=postal_zip,
        )

    # Must-fix #2: swapped utf_ken_all.zip fails manifest SHA-256 verification
    swapped_postal = _make_mini_postal_zip(tmp_path / "swapped_postal.zip")
    swapped_postal.write_bytes(swapped_postal.read_bytes() + b"tampered")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        export_special_postcodes(
            region_spec=spec,
            dataset_version="v2026.12.2",
            postal_version="2026.12",
            sources=["building-floor"],
            core_dist_dir=core_dir,
            out_dir=tmp_path / "dist" / "special-postcodes" / "swapped",
            raw_dir=raw_dir,
            manifest_path=manifest_path,
            postal_zip_path=swapped_postal,
        )

    # Must-fix #1: missing deferred_areas.parquet + missing checksum entry is unconditionally rejected
    no_def_core = tmp_path / "dist" / "no_deferred"
    _make_mini_core_dist(no_def_core, region_id="tokyo23")
    (no_def_core / "deferred_areas.parquet").unlink()
    kept_lines = [
        line
        for line in (no_def_core / "checksums.sha256").read_text(encoding="utf-8").splitlines()
        if "deferred_areas.parquet" not in line
    ]
    (no_def_core / "checksums.sha256").write_text(
        "\n".join(kept_lines) + "\n", encoding="utf-8", newline="\n"
    )
    with pytest.raises(FileNotFoundError, match="deferred_areas.parquet"):
        export_special_postcodes(
            region_spec=spec,
            dataset_version="v2026.12.2",
            postal_version="2026.12",
            sources=["building-floor"],
            core_dist_dir=no_def_core,
            out_dir=tmp_path / "dist" / "special-postcodes" / "no_def_out",
            raw_dir=raw_dir,
            manifest_path=manifest_path,
            postal_zip_path=postal_zip,
        )

    out_dir = tmp_path / "dist" / "special-postcodes" / "v2026.12.2"
    meta = export_special_postcodes(
        region_spec=spec,
        dataset_version="v2026.12.2",
        postal_version="2026.12",
        sources=["building-floor", "jigyosyo"],
        core_dist_dir=core_dir,
        out_dir=out_dir,
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        postal_zip_path=postal_zip,
        jigyosyo_zip_path=jigyosyo_zip,
        jigyosyo_version="2026.12",
    )
    assert meta["counts"]["detail_records"] == 2
    assert meta["counts"]["summary_postcodes"] == 2

    sp_manifest = json.loads((out_dir / "special_manifest.json").read_text(encoding="utf-8"))
    assert "deferred_areas_sha256" in sp_manifest["inputs"]["core_dist"]

    # Check GeoParquet 1.1.0 metadata
    detail_tbl = pq.read_table(out_dir / "special_postcodes.parquet")
    geo = json.loads(detail_tbl.schema.metadata[b"geo"].decode("utf-8"))
    assert geo["version"] == "1.1.0"
    assert geo["primary_column"] == "geometry"
    assert geo["columns"]["geometry"]["encoding"] == "WKB"
    assert geo["columns"]["geometry"]["geometry_types"] == ["Point"]
    assert geo["columns"]["geometry"]["crs"]["id"]["code"] == "CRS84"

    # Check special_views.sql works in DuckDB
    sql_text = (out_dir / "special_views.sql").read_text(encoding="utf-8")
    for fname in ("special_postcodes.parquet", "special_postcode_summary.parquet"):
        sql_text = sql_text.replace(f"'{fname}'", f"'{(out_dir / fname).resolve().as_posix()}'")
    con = duckdb.connect(":memory:")
    try:
        con.execute(sql_text)
        assert con.sql("SELECT COUNT(*) FROM v_special_postcodes").fetchall() == [(2,)]
        assert con.sql("SELECT COUNT(*) FROM v_special_postcode_summary").fetchall() == [(2,)]
    finally:
        con.close()

    # Idempotent re-run with identical inputs succeeds
    export_special_postcodes(
        region_spec=spec,
        dataset_version="v2026.12.2",
        postal_version="2026.12",
        sources=["building-floor", "jigyosyo"],
        core_dist_dir=core_dir,
        out_dir=out_dir,
        raw_dir=raw_dir,
        manifest_path=manifest_path,
        postal_zip_path=postal_zip,
        jigyosyo_zip_path=jigyosyo_zip,
        jigyosyo_version="2026.12",
    )

    # Different content into same out_dir must fail without overwriting
    with pytest.raises(FileExistsError, match="refusing to overwrite"):
        export_special_postcodes(
            region_spec=spec,
            dataset_version="v2026.12.2",
            postal_version="2026.12",
            sources=["building-floor"],
            core_dist_dir=core_dir,
            out_dir=out_dir,
            raw_dir=raw_dir,
            manifest_path=manifest_path,
            postal_zip_path=postal_zip,
        )
