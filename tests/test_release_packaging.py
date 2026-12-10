"""Offline unit tests for release staging and Hugging Face dry-run validation."""

from __future__ import annotations

import gzip
import hashlib
import importlib.util
import json
import os
import shutil
import sys
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_script_module(name: str, rel_path: str) -> ModuleType:
    script_path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


package_release = _load_script_module("package_release", "scripts/package_release.py")
publish_hf = _load_script_module("publish_hf", "scripts/publish_hf.py")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _create_release_fixture(
    tmp_path: Path,
    *,
    version: str = "v2026.12",
    top_level_postal_version: str | None = None,
) -> dict[str, Path]:
    """Create a complete synthetic release input tree under *tmp_path*."""
    data_dir = tmp_path / "data"
    raw_dir = data_dir / "raw"
    raw_dir.mkdir(parents=True)

    postal_zip = raw_dir / "utf_ken_all.zip"
    with zipfile.ZipFile(postal_zip, "w") as zf:
        zf.writestr(
            "utf_ken_all.csv",
            '01101,"060  ","0600000","北海道","札幌市中央区","以下に掲載がない場合"\n',
        )

    postal_sha = _sha256_bytes(postal_zip.read_bytes())
    manifest_path = data_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "postal": {
                    "relative_path": "data/raw/utf_ken_all.zip",
                    "sha256": postal_sha,
                    "type": "japanpost_utf_ken_all",
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    dist_dir = tmp_path / "dist" / version
    (dist_dir / "geojson").mkdir(parents=True)
    (dist_dir / "deferred_geojson").mkdir(parents=True)

    metadata: dict[str, Any] = {
        "dataset_version": version,
        "git_commit": "0123456789abcdef0123456789abcdef01234567",
        "counts": {
            "areas_count": 108732,
            "partial_area_count": 1146,
            "deferred_count": 5780,
            "postcode_candidates_count": 15786,
            "crosswalk_count": 231931,
            "census_crosswalk_count": 224184,
        },
        "population": {
            "total_allocated_population": 125044686.0533,
            "total_allocated_households": 55372980.0654,
            "total_source_population": 126146076.0,
            "total_unallocated_population": 1101389.9467,
        },
        "geometry": {
            "cross_municipality_overlap_pair_count": 3560,
            "same_municipality_overlap_pair_count": 0,
        },
        "prefecture_summary": [
            {"pref_code": f"{i:02d}", "municipality_count": 40, "area_km2": 7617.56}
            for i in range(1, 48)
        ],
        "quality_gate": {
            "region_id": "all_japan",
            "passed": True,
            "zero_primary_area_municipalities": ["03485", "19442"],
            "checks": {
                "missing_municipalities_zero": {"actual": 0, "passed": True, "threshold": "== 0"},
                "invalid_features_zero": {"actual": 0, "passed": True, "threshold": "== 0"},
                "same_muni_overlap_zero": {"actual": 0, "passed": True, "threshold": "== 0"},
                "conservation_violations_zero": {
                    "actual": 0,
                    "passed": True,
                    "threshold": "== 0",
                },
                "kigo_e_anomalies_zero": {"actual": 0, "passed": True, "threshold": "== 0"},
                "remainder_leaked_zero": {
                    "actual": {"features": 0, "population": 0.0},
                    "passed": True,
                    "threshold": "== 0",
                },
                "all_japan_resolvable_coverage": {
                    "actual": 92.79,
                    "passed": True,
                    "threshold": ">= 91.5%",
                },
            },
        },
        "sources": {
            "estat_year": 2020,
            "postal_version": "2026.12",
        },
    }
    if top_level_postal_version is not None:
        metadata["postal_version"] = top_level_postal_version
        del metadata["sources"]["postal_version"]

    (dist_dir / "metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2),
        encoding="utf-8",
        newline="\n",
    )
    (dist_dir / "accuracy_report.md").write_text(
        "\n".join(
            [
                "# 精度レポート",
                "- `postal_coverage_pct`: **89.95**",
                "- `postal_non_building_coverage_pct`: **92.58**",
                "- `postal_resolvable_coverage_pct`: **92.79**",
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )
    (dist_dir / "views.sql").write_text(
        "\n".join(
            [
                "-- DuckDB analytical views for jp-postal-polygons distribution Parquet files",
                "",
                "CREATE OR REPLACE VIEW v_postal_areas AS",
                "SELECT * FROM read_parquet('japan_postal_areas.parquet');",
                "CREATE OR REPLACE VIEW v_tier_summary AS",
                "SELECT * FROM read_parquet('crosswalk.parquet');",
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )

    for parquet_name in package_release.PARQUET_FILES:
        (dist_dir / parquet_name).write_bytes(f"PAR1-{parquet_name}".encode())

    for i in range(1, 48):
        code = f"{i:02d}"
        gz_payload = gzip.compress(
            json.dumps({"type": "FeatureCollection", "pref": code}).encode("utf-8"),
            mtime=0,
        )
        (dist_dir / "geojson" / f"{code}.geojson.gz").write_bytes(gz_payload)
        def_payload = gzip.compress(
            json.dumps({"type": "FeatureCollection", "deferred": code}).encode("utf-8"),
            mtime=0,
        )
        (dist_dir / "deferred_geojson" / f"{code}.geojson.gz").write_bytes(def_payload)

    # Stray files that MUST NEVER be packaged
    (dist_dir / "dbeaver_views.duckdb").write_bytes(b"stray-duckdb-file")
    (dist_dir / "notes.txt").write_text("stray note", encoding="utf-8")
    (dist_dir / "geojson" / "99_stray.geojson.gz").write_bytes(b"stray-gz")

    checksum_rel_files = sorted(
        [
            *package_release.PARQUET_FILES,
            *package_release.DOC_FILES,
            *(f"geojson/{i:02d}.geojson.gz" for i in range(1, 48)),
            *(f"deferred_geojson/{i:02d}.geojson.gz" for i in range(1, 48)),
        ]
    )
    checksum_lines = [
        f"{_sha256_bytes((dist_dir / rel).read_bytes())}  {rel}\n" for rel in checksum_rel_files
    ]
    (dist_dir / "checksums.sha256").write_text(
        "".join(checksum_lines), encoding="utf-8", newline="\n"
    )

    viewer_dir = tmp_path / "viewer"
    viewer_dir.mkdir(parents=True)
    (viewer_dir / "guide.html").write_text(
        "\n".join(
            [
                "<!DOCTYPE html>",
                '<html lang="ja">',
                "<head>",
                '  <meta charset="UTF-8" />',
                '  <link rel="canonical" href="https://postal-data.kuretan-lab.com/guide.html" />',
                "  <title>Guide</title>",
                "</head>",
                "<body>",
                '  <a class="pill" href="guide.html">Guide</a>',
                '  <a class="pill" href="index.html" data-local-only="true">Local Debug</a>',
                '  <a class="screen-card" href="index.html" data-local-only="true">',
                "    <h3>Detail</h3>",
                "    <p>Local card</p>",
                "  </a>",
                '  <script>const p = !!document.querySelector(\'meta[name="jp-postal-site-mode"][content="public"]\');</script>',
                "</body>",
                "</html>",
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )
    for page_name in ("release.html", "unmapped.html"):
        (viewer_dir / page_name).write_text(
            "\n".join(
                [
                    "<!DOCTYPE html>",
                    '<html lang="ja">',
                    "<head>",
                    '  <meta charset="UTF-8" />',
                    f"  <title>{page_name}</title>",
                    "</head>",
                    "<body>ok"
                    '<a class="pill" href="guide.html">Guide</a>'
                    '<a class="pill" href="index.html" data-local-only="true">Local Debug</a>'
                    '<script>const p = !!document.querySelector(\'meta[name="jp-postal-site-mode"][content="public"]\');</script>'
                    "</body>",
                    "</html>",
                    "",
                ]
            ),
            encoding="utf-8",
            newline="\n",
        )
    (viewer_dir / "shared.css").write_text("body { margin: 0; }\n", encoding="utf-8")
    (viewer_dir / "unmapped_data.js").write_text("window.UNMAPPED = [];\n", encoding="utf-8")
    # Local-only files that must NEVER be copied to site/
    (viewer_dir / "index.html").write_text("<html>local only</html>\n", encoding="utf-8")
    (viewer_dir / "output").mkdir()
    (viewer_dir / "output" / "local.json").write_text("{}\n", encoding="utf-8")

    license_data = tmp_path / "LICENSE-DATA"
    license_data.write_text(
        "\n".join(
            [
                "Copyright (c) 2026 Kuretan",
                "CC BY 4.0",
                "Code: [LICENSE](LICENSE)",
                "Notices: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)",
                "Sources: [docs/SOURCES.md](docs/SOURCES.md)",
                "",
            ]
        ),
        encoding="utf-8",
    )

    return {
        "dist_dir": dist_dir,
        "manifest": manifest_path,
        "postal_zip": postal_zip,
        "viewer_dir": viewer_dir,
        "license_data": license_data,
        "out_dir": tmp_path / "staging" / version,
    }


def _verify_sha256_manifest(base_dir: Path, manifest_path: Path) -> list[str]:
    text = manifest_path.read_text(encoding="utf-8")
    assert "\r" not in text
    checked: list[str] = []
    for line in text.splitlines():
        expected_hash, rel_path = line.split("  ", 1)
        actual_hash = _sha256_bytes((base_dir / rel_path).read_bytes())
        assert actual_hash == expected_hash, f"Checksum mismatch for {rel_path}"
        checked.append(rel_path)
    return checked


def test_package_release_github_assets_and_checksums(tmp_path: Path) -> None:
    fx = _create_release_fixture(tmp_path)
    outputs = package_release.package_release(
        version="v2026.12",
        dist_dir=fx["dist_dir"],
        manifest_path=fx["manifest"],
        postal_zip=fx["postal_zip"],
        viewer_dir=fx["viewer_dir"],
        out_dir=fx["out_dir"],
        license_data_path=fx["license_data"],
    )
    github_dir = outputs["github_dir"]

    expected_names = {
        "japan_postal_areas.parquet",
        "postal_census_crosswalk.parquet",
        "geojson_v2026.12.zip",
        "extras_v2026.12.zip",
        "SHA256SUMS.txt",
    }
    actual_names = {p.name for p in github_dir.iterdir()}
    assert actual_names == expected_names
    assert not (github_dir / "dbeaver_views.duckdb").exists()
    assert not (github_dir / "notes.txt").exists()

    checked = _verify_sha256_manifest(github_dir, github_dir / "SHA256SUMS.txt")
    assert checked == sorted(expected_names - {"SHA256SUMS.txt"})

    # Expand both ZIPs into a temp dir and verify all 103 dist_checksums.sha256 entries
    verify_dir = tmp_path / "verify_expand"
    shutil.copytree(github_dir, verify_dir)
    with zipfile.ZipFile(verify_dir / "geojson_v2026.12.zip") as zf:
        zf.extractall(verify_dir)
    with zipfile.ZipFile(verify_dir / "extras_v2026.12.zip") as zf:
        zf.extractall(verify_dir)
    dist_checked = _verify_sha256_manifest(verify_dir, verify_dir / "dist_checksums.sha256")
    assert len(dist_checked) == 103


def test_zip_stored_determinism_across_runs(tmp_path: Path) -> None:
    fx = _create_release_fixture(tmp_path)
    out1 = tmp_path / "run1"
    out2 = tmp_path / "run2"

    res1 = package_release.package_release(
        version="v2026.12",
        dist_dir=fx["dist_dir"],
        manifest_path=fx["manifest"],
        postal_zip=fx["postal_zip"],
        viewer_dir=fx["viewer_dir"],
        out_dir=out1,
        license_data_path=fx["license_data"],
    )

    # Mutate mtimes of source geojson files before second run
    for gz in (fx["dist_dir"] / "geojson").glob("*.geojson.gz"):
        os.utime(gz, (1_700_000_000, 1_700_000_000))

    res2 = package_release.package_release(
        version="v2026.12",
        dist_dir=fx["dist_dir"],
        manifest_path=fx["manifest"],
        postal_zip=fx["postal_zip"],
        viewer_dir=fx["viewer_dir"],
        out_dir=out2,
        license_data_path=fx["license_data"],
    )

    for zip_name, expected_count in (("geojson_v2026.12.zip", 47), ("extras_v2026.12.zip", 57)):
        z1 = (res1["github_dir"] / zip_name).read_bytes()
        z2 = (res2["github_dir"] / zip_name).read_bytes()
        assert z1 == z2, f"{zip_name} must be byte-for-byte deterministic"

        with zipfile.ZipFile(res1["github_dir"] / zip_name) as zf:
            infos = zf.infolist()
            assert len(infos) == expected_count
            names = [info.filename for info in infos]
            assert names == sorted(names)
            for info in infos:
                assert info.compress_type == zipfile.ZIP_STORED
                assert info.date_time == (2026, 12, 1, 0, 0, 0)
                assert info.external_attr == (0o100644 << 16)
                assert "99_stray" not in info.filename


def test_postal_zip_sha256_mismatch_raises(tmp_path: Path) -> None:
    fx = _create_release_fixture(tmp_path)
    fx["postal_zip"].write_bytes(b"corrupted-zip-bytes")

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        package_release.package_release(
            version="v2026.12",
            dist_dir=fx["dist_dir"],
            manifest_path=fx["manifest"],
            postal_zip=fx["postal_zip"],
            viewer_dir=fx["viewer_dir"],
            out_dir=fx["out_dir"],
            license_data_path=fx["license_data"],
        )


def test_top_level_postal_version_in_metadata(tmp_path: Path) -> None:
    fx = _create_release_fixture(tmp_path, top_level_postal_version="2026.11")
    outputs = package_release.package_release(
        version="v2026.12",
        dist_dir=fx["dist_dir"],
        manifest_path=fx["manifest"],
        postal_zip=fx["postal_zip"],
        viewer_dir=fx["viewer_dir"],
        out_dir=fx["out_dir"],
        license_data_path=fx["license_data"],
    )
    with zipfile.ZipFile(outputs["github_dir"] / "extras_v2026.12.zip") as zf:
        assert "utf_ken_all_2026.11.zip" in zf.namelist()


def test_huggingface_staging_and_fallback_license(tmp_path: Path) -> None:
    fx = _create_release_fixture(tmp_path)
    missing_license = tmp_path / "NONEXISTENT-LICENSE-DATA"

    outputs = package_release.package_release(
        version="v2026.12",
        dist_dir=fx["dist_dir"],
        manifest_path=fx["manifest"],
        postal_zip=fx["postal_zip"],
        viewer_dir=fx["viewer_dir"],
        out_dir=fx["out_dir"],
        license_data_path=missing_license,
    )
    hf_dir = outputs["huggingface_dir"]

    for parquet_name in package_release.PARQUET_FILES:
        assert (hf_dir / parquet_name).is_file()
    assert not (hf_dir / "dbeaver_views.duckdb").exists()

    license_text = (hf_dir / "LICENSE-DATA").read_text(encoding="utf-8")
    assert "CC BY 4.0" in license_text
    assert "Kuretan" in license_text
    assert "20.0a" in license_text
    assert "19.0b" in license_text

    views_hf = (hf_dir / "views_hf.sql").read_text(encoding="utf-8")
    assert "LOAD spatial; LOAD httpfs;" in views_hf
    assert (
        "read_parquet('hf://datasets/Krekun/jp-postal-polygons@v2026.12/japan_postal_areas.parquet')"
        in views_hf
    )
    assert (
        "read_parquet('hf://datasets/Krekun/jp-postal-polygons@v2026.12/crosswalk.parquet')"
        in views_hf
    )
    assert "read_parquet('japan_postal_areas.parquet')" not in views_hf
    assert (
        "-- DuckDB analytical views for jp-postal-polygons distribution Parquet files"
        not in views_hf
    )

    readme = (hf_dir / "README.md").read_text(encoding="utf-8")
    fm = publish_hf.parse_dataset_card_frontmatter(readme)
    assert fm["license"] == "cc-by-4.0"
    assert fm["language"] == ["ja"]
    assert fm["tags"] == ["geoparquet", "geospatial", "postal-codes", "japan", "census"]
    assert len(fm["configs"]) == 6
    assert [c["config_name"] for c in fm["configs"]] == [
        p.removesuffix(".parquet") for p in package_release.PARQUET_FILES
    ]
    for cfg, parquet_name in zip(fm["configs"], package_release.PARQUET_FILES, strict=True):
        assert cfg["data_files"][0]["path"] == parquet_name

    assert "108,732" in readme
    assert "125,044,686.1" in readme
    assert "Kuretan" in readme
    assert "CC BY 4.0" in readme
    assert "20.0a" in readme
    assert "19.0b" in readme
    assert "非公式データ" in readme
    assert "公共測量" in readme
    assert "日本郵便株式会社が作成したかのような態様で公表" in readme


def test_huggingface_license_data_rewrites_relative_links(tmp_path: Path) -> None:
    fx = _create_release_fixture(tmp_path)
    outputs = package_release.package_release(
        version="v2026.12",
        dist_dir=fx["dist_dir"],
        manifest_path=fx["manifest"],
        postal_zip=fx["postal_zip"],
        viewer_dir=fx["viewer_dir"],
        out_dir=fx["out_dir"],
        license_data_path=fx["license_data"],
    )
    hf_license = (outputs["huggingface_dir"] / "LICENSE-DATA").read_text(encoding="utf-8")
    base = "https://github.com/Krekun/jp-postal-polygons/blob/v2026.12"
    assert f"]({base}/LICENSE)" in hf_license
    assert f"]({base}/THIRD_PARTY_NOTICES.md)" in hf_license
    assert f"]({base}/docs/SOURCES.md)" in hf_license
    assert "](LICENSE)" not in hf_license
    assert "](THIRD_PARTY_NOTICES.md)" not in hf_license
    assert "](docs/SOURCES.md)" not in hf_license


def test_site_staging_public_meta_canonical_and_exclusions(tmp_path: Path) -> None:
    fx = _create_release_fixture(tmp_path)
    outputs = package_release.package_release(
        version="v2026.12",
        dist_dir=fx["dist_dir"],
        manifest_path=fx["manifest"],
        postal_zip=fx["postal_zip"],
        viewer_dir=fx["viewer_dir"],
        out_dir=fx["out_dir"],
        site_url="https://postal-data.kuretan-lab.com/",
        license_data_path=fx["license_data"],
    )
    site_dir = outputs["site_dir"]

    meta_tag = '<meta name="jp-postal-site-mode" content="public">'
    index_html = (site_dir / "index.html").read_text(encoding="utf-8")
    release_html = (site_dir / "release.html").read_text(encoding="utf-8")
    unmapped_html = (site_dir / "unmapped.html").read_text(encoding="utf-8")

    assert not (site_dir / "guide.html").exists()

    for content in (index_html, release_html, unmapped_html):
        assert content.count(meta_tag) == 1
        assert "Local Debug" not in content
        assert 'href="guide.html"' not in content
        assert 'href="/"' in content

    assert "Local card" not in index_html

    # Verify idempotency if inject_public_site_meta is called again
    assert package_release.inject_public_site_meta(index_html).count(meta_tag) == 1

    assert '<link rel="canonical" href="https://postal-data.kuretan-lab.com/" />' in index_html
    assert "local only" not in index_html
    assert not (site_dir / "output").exists()
    assert not (site_dir / "dist" / "v2026.12" / "japan_postal_areas.parquet").exists()
    assert not (site_dir / "dist" / "v2026.12" / "dbeaver_views.duckdb").exists()

    assert (site_dir / "shared.css").is_file()
    assert (site_dir / "unmapped_data.js").is_file()
    assert (site_dir / "dist" / "v2026.12" / "metadata.json").is_file()
    assert (site_dir / "dist" / "v2026.12" / "geojson" / "01.geojson.gz").is_file()
    assert (site_dir / "dist" / "v2026.12" / "deferred_geojson" / "47.geojson.gz").is_file()
    assert not (site_dir / "dist" / "v2026.12" / "geojson" / "99_stray.geojson.gz").exists()

    not_found = (site_dir / "404.html").read_text(encoding="utf-8")
    assert 'href="/"' in not_found
    assert 'href="/release"' in not_found
    assert 'href="/unmapped"' in not_found

    redirects = (site_dir / "_redirects").read_text(encoding="utf-8")
    assert redirects == "/guide.html / 301\n/guide / 301\n"

    headers = (site_dir / "_headers").read_text(encoding="utf-8")
    assert "X-Content-Type-Options: nosniff" in headers
    assert "X-Frame-Options: DENY" in headers
    assert "Referrer-Policy: strict-origin-when-cross-origin" in headers
    assert (
        "Permissions-Policy: geolocation=(), camera=(), microphone=(), payment=(), usb=()"
        in headers
    )
    assert "Content-Security-Policy: default-src 'self';" in headers
    assert "https://static.cloudflareinsights.com" in headers
    assert "connect-src 'self' https://cloudflareinsights.com" in headers
    assert "frame-ancestors 'none'" in headers
    assert "/dist/v2026.12/metadata.json\n  Cache-Control: public, max-age=3600" in headers
    assert (
        "/dist/v2026.12/geojson/*\n  Cache-Control: public, max-age=31536000, immutable" in headers
    )
    assert (
        "/dist/v2026.12/deferred_geojson/*\n  Cache-Control: public, max-age=31536000, immutable"
        in headers
    )
    assert "/unmapped_data.js\n  Cache-Control: public, max-age=86400" in headers


def test_package_release_identifier_validation_rejections(tmp_path: Path) -> None:
    fx = _create_release_fixture(tmp_path)

    with pytest.raises(ValueError, match="Invalid version"):
        package_release.package_release(
            version="../evil",
            dist_dir=fx["dist_dir"],
            manifest_path=fx["manifest"],
            postal_zip=fx["postal_zip"],
            viewer_dir=fx["viewer_dir"],
            out_dir=fx["out_dir"],
            license_data_path=fx["license_data"],
        )

    with pytest.raises(ValueError, match="Invalid hf_repo"):
        package_release.package_release(
            version="v2026.12",
            dist_dir=fx["dist_dir"],
            manifest_path=fx["manifest"],
            postal_zip=fx["postal_zip"],
            viewer_dir=fx["viewer_dir"],
            out_dir=fx["out_dir"],
            hf_repo="owner/repo'inject",
            license_data_path=fx["license_data"],
        )

    with pytest.raises(ValueError, match="Invalid site URL"):
        package_release.package_release(
            version="v2026.12",
            dist_dir=fx["dist_dir"],
            manifest_path=fx["manifest"],
            postal_zip=fx["postal_zip"],
            viewer_dir=fx["viewer_dir"],
            out_dir=fx["out_dir"],
            site_url='http://example.com/"bad',
            license_data_path=fx["license_data"],
        )

    bad_meta = json.loads((fx["dist_dir"] / "metadata.json").read_text(encoding="utf-8"))
    bad_meta["postal_version"] = "../../evil"
    (fx["dist_dir"] / "metadata.json").write_text(json.dumps(bad_meta), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid postal_version"):
        package_release.package_release(
            version="v2026.12",
            dist_dir=fx["dist_dir"],
            manifest_path=fx["manifest"],
            postal_zip=fx["postal_zip"],
            viewer_dir=fx["viewer_dir"],
            out_dir=fx["out_dir"],
            license_data_path=fx["license_data"],
        )


def test_wrangler_jsonc_is_valid() -> None:
    wrangler_path = REPO_ROOT / "wrangler.jsonc"
    assert wrangler_path.is_file()
    data = json.loads(wrangler_path.read_text(encoding="utf-8"))
    assert data["name"] == "jp-postal-polygons-site"
    assert data["workers_dev"] is False
    assert data["assets"]["directory"] == "dist/release-staging/v2026.12.2/site"
    assert data["assets"]["not_found_handling"] == "404-page"
    assert data["assets"]["html_handling"] == "auto-trailing-slash"
    assert data["routes"] == [{"pattern": "postal-data.kuretan-lab.com", "custom_domain": True}]


def test_release_notes_contains_metrics_and_policies(tmp_path: Path) -> None:
    fx = _create_release_fixture(tmp_path)
    outputs = package_release.package_release(
        version="v2026.12",
        dist_dir=fx["dist_dir"],
        manifest_path=fx["manifest"],
        postal_zip=fx["postal_zip"],
        viewer_dir=fx["viewer_dir"],
        out_dir=fx["out_dir"],
        license_data_path=fx["license_data"],
    )
    notes = outputs["release_notes"].read_text(encoding="utf-8")
    assert "7/7 PASS" not in notes
    assert "品質ゲート" not in notes
    assert "108,732" in notes
    assert "92.79%" in notes
    assert "https://postal-data.kuretan-lab.com/" in notes
    assert "LOAD spatial;" in notes
    assert "LOAD httpfs;" in notes
    assert "sha256sum -c SHA256SUMS.txt" in notes
    assert "sha256sum -c dist_checksums.sha256" in notes
    assert "Kuretan" in notes
    assert "CC BY 4.0" in notes
    assert "20.0a" in notes
    assert "19.0b" in notes
    assert "utf_ken_all_2026.12.zip" in notes
    assert "data/raw/utf_ken_all.zip" in notes
    assert "jp-postal fetch --region all_japan --include-oaza" in notes
    assert "git diff --exit-code data/manifest.json" in notes
    assert "https://postal-data.kuretan-lab.com/release" in notes
    assert "https://postal-data.kuretan-lab.com/unmapped" in notes
    assert "日本郵便株式会社が作成したかのような態様で公表" in notes


def test_publish_hf_dry_run_pass_and_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fx = _create_release_fixture(tmp_path)
    outputs = package_release.package_release(
        version="v2026.12",
        dist_dir=fx["dist_dir"],
        manifest_path=fx["manifest"],
        postal_zip=fx["postal_zip"],
        viewer_dir=fx["viewer_dir"],
        out_dir=fx["out_dir"],
        license_data_path=fx["license_data"],
    )
    hf_dir = outputs["huggingface_dir"]

    # Ensure --dry-run succeeds even if huggingface_hub cannot be imported
    monkeypatch.setitem(sys.modules, "huggingface_hub", None)
    rc = publish_hf.main(
        [
            "--staging-dir",
            str(hf_dir),
            "--repo",
            "Krekun/jp-postal-polygons",
            "--tag",
            "v2026.12",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert "[DRY-RUN]" in captured.out
    assert "Krekun/jp-postal-polygons" in captured.out
    assert "japan_postal_areas.parquet" in captured.out

    # Explicit --dry-run also passes
    assert publish_hf.main(["--staging-dir", str(hf_dir), "--tag", "v2026.12", "--dry-run"]) == 0

    # Unexpected extra file in staging_dir is rejected
    extra_file = hf_dir / "stray_secret.txt"
    extra_file.write_text("oops", encoding="utf-8")
    with pytest.raises(ValueError, match="Unexpected extra files"):
        publish_hf.validate_staging_dir(hf_dir)
    assert publish_hf.main(["--staging-dir", str(hf_dir)]) == 1
    extra_file.unlink()

    # --execute calls create_repo(..., exist_ok=True) before upload_folder & create_tag
    calls: list[tuple[str, dict[str, Any]]] = []

    class _MockHfApi:
        def create_repo(self, **kwargs: Any) -> None:
            calls.append(("create_repo", kwargs))

        def upload_folder(self, **kwargs: Any) -> None:
            calls.append(("upload_folder", kwargs))

        def create_tag(self, **kwargs: Any) -> None:
            calls.append(("create_tag", kwargs))

    class _MockHub(ModuleType):
        HfApi = _MockHfApi

    monkeypatch.setitem(sys.modules, "huggingface_hub", _MockHub("huggingface_hub"))
    assert (
        publish_hf.main(
            [
                "--staging-dir",
                str(hf_dir),
                "--repo",
                "Krekun/jp-postal-polygons",
                "--tag",
                "v2026.12",
                "--execute",
            ]
        )
        == 0
    )
    assert [name for name, _ in calls] == ["create_repo", "upload_folder", "create_tag"]
    assert calls[0][1] == {
        "repo_id": "Krekun/jp-postal-polygons",
        "repo_type": "dataset",
        "exist_ok": True,
    }
    assert calls[1][1]["repo_id"] == "Krekun/jp-postal-polygons"
    assert calls[1][1]["repo_type"] == "dataset"
    assert calls[2][1]["tag"] == "v2026.12"

    # Missing required Parquet file fails
    (hf_dir / "crosswalk.parquet").unlink()
    assert publish_hf.main(["--staging-dir", str(hf_dir)]) == 1
    (hf_dir / "crosswalk.parquet").write_bytes(b"restored")

    # data_files path pointing to missing file fails
    bad_readme = (
        (hf_dir / "README.md")
        .read_text(encoding="utf-8")
        .replace(
            "path: postcode_candidates.parquet",
            "path: missing_table.parquet",
        )
    )
    (hf_dir / "README.md").write_text(bad_readme, encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="missing_table.parquet"):
        publish_hf.validate_staging_dir(hf_dir)
    assert publish_hf.main(["--staging-dir", str(hf_dir)]) == 1

    # Contradictory flags fail argparse cleanly
    with pytest.raises(SystemExit) as exc_info:
        publish_hf.main(["--dry-run", "--execute"])
    assert exc_info.value.code == 2


def test_ux_ordering_in_release_notes_and_hf_readme(tmp_path: Path) -> None:
    fx = _create_release_fixture(tmp_path)
    outputs = package_release.package_release(
        version="v2026.12",
        dist_dir=fx["dist_dir"],
        manifest_path=fx["manifest"],
        postal_zip=fx["postal_zip"],
        viewer_dir=fx["viewer_dir"],
        out_dir=fx["out_dir"],
        license_data_path=fx["license_data"],
    )
    notes = outputs["release_notes"].read_text(encoding="utf-8")
    assert "用途別ダウンロード" in notes
    assert notes.index("用途別ダウンロード") < notes.index("<details>")

    hf_readme = (outputs["huggingface_dir"] / "README.md").read_text(encoding="utf-8")
    assert (
        "hf://datasets/Krekun/jp-postal-polygons@v2026.12/japan_postal_areas.parquet" in hf_readme
    )
    assert hf_readme.index("hf://datasets/") < hf_readme.index("<details>")


def test_package_release_include_special_gate_e_and_hf_special(tmp_path: Path) -> None:
    """Gate E + Must-fix #3/#4: OFF vs ON byte invariance (LF & CRLF) and strict special validation."""
    fx = _create_release_fixture(tmp_path)

    # Create synthetic jigyosyo.zip and special dist directory with real core/postal hashes
    jigyosyo_zip = tmp_path / "data" / "raw" / "special" / "jigyosyo" / "jigyosyo.zip"
    jigyosyo_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(jigyosyo_zip, "w") as zf:
        zf.writestr("JIGYOSYO.CSV", b"13101,test\r\n")
    j_sha = _sha256_bytes(jigyosyo_zip.read_bytes())

    special_dir = tmp_path / "dist" / "special-postcodes" / "v2026.12"
    special_dir.mkdir(parents=True)
    (special_dir / "special_postcodes.parquet").write_bytes(b"PAR1-special-detail")
    (special_dir / "special_postcode_summary.parquet").write_bytes(b"PAR1-special-summary")
    (special_dir / "special_views.sql").write_text(
        "-- DuckDB analytical views for jp-postal-polygons special postcodes Parquet files\n\n"
        "CREATE OR REPLACE VIEW v_special_postcodes AS\n"
        "SELECT * FROM read_parquet('special_postcodes.parquet');\n\n"
        "CREATE OR REPLACE VIEW v_special_postcode_summary AS\n"
        "SELECT * FROM read_parquet('special_postcode_summary.parquet');\n",
        encoding="utf-8",
        newline="\n",
    )
    (special_dir / "metadata.json").write_text(
        json.dumps(
            {
                "dataset_version": "v2026.12",
                "region_id": "all_japan",
                "sources": ["building-floor", "jigyosyo"],
                "counts": {
                    "detail_records": 25845,
                    "summary_postcodes": 25621,
                    "located_records": 25845,
                    "by_precision": {"block": 15000, "town": 10000, "postal_area": 845},
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (special_dir / "special_manifest.json").write_text(
        json.dumps(
            {
                "dataset_version": "v2026.12",
                "inputs": {
                    "core_dist": {
                        "dataset_version": "v2026.12",
                        "region_id": "all_japan",
                        "japan_postal_areas_sha256": _sha256_bytes(
                            (fx["dist_dir"] / "japan_postal_areas.parquet").read_bytes()
                        ),
                        "metadata_sha256": _sha256_bytes(
                            (fx["dist_dir"] / "metadata.json").read_bytes()
                        ),
                        "deferred_areas_sha256": _sha256_bytes(
                            (fx["dist_dir"] / "deferred_areas.parquet").read_bytes()
                        ),
                    },
                    "utf_ken_all": {
                        "version": "2026.12",
                        "sha256": _sha256_bytes(fx["postal_zip"].read_bytes()),
                    },
                    "jigyosyo": {
                        "version": "2026.12",
                        "sha256": j_sha,
                        "filename": "jigyosyo_2026.12.zip",
                    },
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )

    def _rewrite_sp_checksums(sp_root: Path) -> None:
        sp_lines = [
            f"{_sha256_bytes((sp_root / f).read_bytes())}  {f}\n"
            for f in sorted(
                (
                    "special_postcodes.parquet",
                    "special_postcode_summary.parquet",
                    "special_views.sql",
                    "metadata.json",
                    "special_manifest.json",
                )
            )
        ]
        (sp_root / "checksums.sha256").write_text("".join(sp_lines), encoding="utf-8", newline="\n")

    _rewrite_sp_checksums(special_dir)

    out_off = tmp_path / "staging_off" / "v2026.12"
    out_on = tmp_path / "staging_on" / "v2026.12"

    package_release.package_release(
        version="v2026.12",
        dist_dir=fx["dist_dir"],
        manifest_path=fx["manifest"],
        postal_zip=fx["postal_zip"],
        viewer_dir=fx["viewer_dir"],
        out_dir=out_off,
        license_data_path=fx["license_data"],
        include_special=False,
    )
    res_on = package_release.package_release(
        version="v2026.12",
        dist_dir=fx["dist_dir"],
        manifest_path=fx["manifest"],
        postal_zip=fx["postal_zip"],
        viewer_dir=fx["viewer_dir"],
        out_dir=out_on,
        license_data_path=fx["license_data"],
        include_special=True,
        special_dist_dir=special_dir,
        jigyosyo_zip=jigyosyo_zip,
    )

    verifier = _load_script_module("verify_core_invariance", "scripts/verify_core_invariance.py")
    assert verifier.verify_packaging_compatibility(out_off, out_on, "v2026.12") == []

    # Verify 6th GitHub asset contains jigyosyo_2026.12.zip and exact byte match on restore
    sp_zip = res_on["github_dir"] / "special_postcodes_v2026.12.zip"
    assert sp_zip.is_file()
    with zipfile.ZipFile(sp_zip) as zf:
        names = set(zf.namelist())
        assert "jigyosyo_2026.12.zip" in names
        assert "special_postcodes.parquet" in names
        assert "special_postcode_summary.parquet" in names
        assert _sha256_bytes(zf.read("jigyosyo_2026.12.zip")) == j_sha

    # Verify HF special/ staging validates cleanly with publish_hf.validate_staging_dir
    hf_on = res_on["huggingface_dir"]
    summary = publish_hf.validate_staging_dir(hf_on)
    assert "special_postcodes" in summary.config_names
    assert "special_postcode_summary" in summary.config_names
    assert "special/special_postcodes.parquet" in summary.data_file_paths
    assert (hf_on / "special" / "special_views_hf.sql").is_file()
    hf_sp_sql = (hf_on / "special" / "special_views_hf.sql").read_text(encoding="utf-8")
    assert (
        "hf://datasets/Krekun/jp-postal-polygons@v2026.12/special/special_postcodes.parquet"
        in hf_sp_sql
    )
    assert not (hf_on / "special" / "jigyosyo_2026.12.zip").exists()
    checked_hf_sp = _verify_sha256_manifest(
        hf_on / "special", hf_on / "special" / "checksums.sha256"
    )
    assert "jigyosyo_2026.12.zip" not in checked_hf_sp

    # Must-fix #2: non-standard compact manifest.json (no trailing newline) & CRLF stay byte-identical
    # because jigyosyo is stored in separate data/special_manifest.json, never mutating manifest.json.
    base_manifest_obj = json.loads(fx["manifest"].read_text(encoding="utf-8"))
    special_manifest_file = tmp_path / "data" / "special_manifest.json"
    for fmt_label, raw_manifest_bytes in (
        ("compact_no_nl", json.dumps(base_manifest_obj, separators=(",", ":")).encode("utf-8")),
        (
            "crlf",
            (json.dumps(base_manifest_obj, indent=2, sort_keys=True) + "\n")
            .replace("\n", "\r\n")
            .encode("utf-8"),
        ),
    ):
        fx["manifest"].write_bytes(raw_manifest_bytes)
        out_before = tmp_path / f"st_{fmt_label}_before"
        package_release.package_release(
            version="v2026.12",
            dist_dir=fx["dist_dir"],
            manifest_path=fx["manifest"],
            postal_zip=fx["postal_zip"],
            viewer_dir=fx["viewer_dir"],
            out_dir=out_before,
            license_data_path=fx["license_data"],
            include_special=False,
        )
        special_manifest_file.write_text(
            json.dumps(
                {"jigyosyo": {"relative_path": str(jigyosyo_zip), "sha256": j_sha}},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        out_after_off = tmp_path / f"st_{fmt_label}_after_off"
        out_after_on = tmp_path / f"st_{fmt_label}_after_on"
        package_release.package_release(
            version="v2026.12",
            dist_dir=fx["dist_dir"],
            manifest_path=fx["manifest"],
            postal_zip=fx["postal_zip"],
            viewer_dir=fx["viewer_dir"],
            out_dir=out_after_off,
            license_data_path=fx["license_data"],
            include_special=False,
            special_manifest_path=special_manifest_file,
        )
        package_release.package_release(
            version="v2026.12",
            dist_dir=fx["dist_dir"],
            manifest_path=fx["manifest"],
            postal_zip=fx["postal_zip"],
            viewer_dir=fx["viewer_dir"],
            out_dir=out_after_on,
            license_data_path=fx["license_data"],
            include_special=True,
            special_dist_dir=special_dir,
            special_manifest_path=special_manifest_file,
            jigyosyo_zip=jigyosyo_zip,
        )
        sha_before = _sha256_bytes((out_before / "github" / "extras_v2026.12.zip").read_bytes())
        sha_off = _sha256_bytes((out_after_off / "github" / "extras_v2026.12.zip").read_bytes())
        sha_on = _sha256_bytes((out_after_on / "github" / "extras_v2026.12.zip").read_bytes())
        assert sha_before == sha_off == sha_on, f"extras ZIP differed under {fmt_label}"

    # Must-fix #4: corrupted special file fails BEFORE deleting existing staging directory
    sentinel = out_on / "github" / "sentinel_preserved.txt"
    sentinel.write_text("keep", encoding="utf-8")
    (special_dir / "special_postcodes.parquet").write_bytes(b"CORRUPTED")
    with pytest.raises(ValueError, match="Special checksum mismatch"):
        package_release.package_release(
            version="v2026.12",
            dist_dir=fx["dist_dir"],
            manifest_path=fx["manifest"],
            postal_zip=fx["postal_zip"],
            viewer_dir=fx["viewer_dir"],
            out_dir=out_on,
            license_data_path=fx["license_data"],
            include_special=True,
            special_dist_dir=special_dir,
            jigyosyo_zip=jigyosyo_zip,
        )
    assert sentinel.is_file(), (
        "Existing staging directory must not be wiped when special validation fails"
    )
    (special_dir / "special_postcodes.parquet").write_bytes(b"PAR1-special-detail")

    # Should-fix #5: duplicate, missing, and extra entries in special checksums.sha256 rejected
    orig_cs = (special_dir / "checksums.sha256").read_text(encoding="utf-8")
    cs_lines = orig_cs.splitlines()
    for bad_cs, match_err in (
        (orig_cs + cs_lines[0] + "\n", "Duplicate path"),
        ("\n".join(cs_lines[:-1]) + "\n", "file set mismatch"),
        (orig_cs + f"{'a' * 64}  stray_file.txt\n", "file set mismatch"),
    ):
        (special_dir / "checksums.sha256").write_text(bad_cs, encoding="utf-8", newline="\n")
        with pytest.raises(ValueError, match=match_err):
            package_release.package_release(
                version="v2026.12",
                dist_dir=fx["dist_dir"],
                manifest_path=fx["manifest"],
                postal_zip=fx["postal_zip"],
                viewer_dir=fx["viewer_dir"],
                out_dir=out_on,
                license_data_path=fx["license_data"],
                include_special=True,
                special_dist_dir=special_dir,
                jigyosyo_zip=jigyosyo_zip,
            )
    (special_dir / "checksums.sha256").write_text(orig_cs, encoding="utf-8", newline="\n")

    # Must-fix #3: version mismatch, region mismatch, and missing core region_id fail BEFORE wiping staging
    orig_sp_meta = (special_dir / "metadata.json").read_text(encoding="utf-8")
    wrong_region_meta = json.loads(orig_sp_meta)
    wrong_region_meta["region_id"] = "tokyo23"
    (special_dir / "metadata.json").write_text(
        json.dumps(wrong_region_meta, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    _rewrite_sp_checksums(special_dir)
    with pytest.raises(ValueError, match="region_id mismatch"):
        package_release.package_release(
            version="v2026.12",
            dist_dir=fx["dist_dir"],
            manifest_path=fx["manifest"],
            postal_zip=fx["postal_zip"],
            viewer_dir=fx["viewer_dir"],
            out_dir=out_on,
            license_data_path=fx["license_data"],
            include_special=True,
            special_dist_dir=special_dir,
            jigyosyo_zip=jigyosyo_zip,
        )
    assert sentinel.is_file()
    (special_dir / "metadata.json").write_text(orig_sp_meta, encoding="utf-8", newline="\n")
    _rewrite_sp_checksums(special_dir)

    orig_core_meta = (fx["dist_dir"] / "metadata.json").read_text(encoding="utf-8")
    no_reg_core = json.loads(orig_core_meta)
    del no_reg_core["quality_gate"]["region_id"]
    (fx["dist_dir"] / "metadata.json").write_text(
        json.dumps(no_reg_core, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    with pytest.raises(ValueError, match="missing required 'quality_gate.region_id'"):
        package_release.package_release(
            version="v2026.12",
            dist_dir=fx["dist_dir"],
            manifest_path=fx["manifest"],
            postal_zip=fx["postal_zip"],
            viewer_dir=fx["viewer_dir"],
            out_dir=out_on,
            license_data_path=fx["license_data"],
            include_special=True,
            special_dist_dir=special_dir,
            jigyosyo_zip=jigyosyo_zip,
        )
    assert sentinel.is_file()
    (fx["dist_dir"] / "metadata.json").write_text(orig_core_meta, encoding="utf-8", newline="\n")

    # Must-fix #1: missing deferred_areas_sha256 in special_manifest.json is rejected
    orig_sp_manifest = (special_dir / "special_manifest.json").read_text(encoding="utf-8")
    no_def_manifest = json.loads(orig_sp_manifest)
    del no_def_manifest["inputs"]["core_dist"]["deferred_areas_sha256"]
    (special_dir / "special_manifest.json").write_text(
        json.dumps(no_def_manifest, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    _rewrite_sp_checksums(special_dir)
    with pytest.raises(ValueError, match="deferred_areas_sha256"):
        package_release.package_release(
            version="v2026.12",
            dist_dir=fx["dist_dir"],
            manifest_path=fx["manifest"],
            postal_zip=fx["postal_zip"],
            viewer_dir=fx["viewer_dir"],
            out_dir=out_on,
            license_data_path=fx["license_data"],
            include_special=True,
            special_dist_dir=special_dir,
            jigyosyo_zip=jigyosyo_zip,
        )

    # Must-fix #4: sources includes 'jigyosyo' but inputs.jigyosyo is missing -> rejected
    no_j_manifest = json.loads(orig_sp_manifest)
    del no_j_manifest["inputs"]["jigyosyo"]
    (special_dir / "special_manifest.json").write_text(
        json.dumps(no_j_manifest, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    _rewrite_sp_checksums(special_dir)
    with pytest.raises(ValueError, match="missing required inputs.jigyosyo"):
        package_release.package_release(
            version="v2026.12",
            dist_dir=fx["dist_dir"],
            manifest_path=fx["manifest"],
            postal_zip=fx["postal_zip"],
            viewer_dir=fx["viewer_dir"],
            out_dir=out_on,
            license_data_path=fx["license_data"],
            include_special=True,
            special_dist_dir=special_dir,
            jigyosyo_zip=jigyosyo_zip,
        )
    assert sentinel.is_file()

    # Must-fix #4: empty jigyosyo sha256 in special_manifest.json is rejected
    bad_sp_manifest = json.loads(orig_sp_manifest)
    bad_sp_manifest["inputs"]["jigyosyo"]["sha256"] = ""
    (special_dir / "special_manifest.json").write_text(
        json.dumps(bad_sp_manifest, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    _rewrite_sp_checksums(special_dir)
    with pytest.raises(ValueError, match="valid 64-char hex digest"):
        package_release.package_release(
            version="v2026.12",
            dist_dir=fx["dist_dir"],
            manifest_path=fx["manifest"],
            postal_zip=fx["postal_zip"],
            viewer_dir=fx["viewer_dir"],
            out_dir=out_on,
            license_data_path=fx["license_data"],
            include_special=True,
            special_dist_dir=special_dir,
            jigyosyo_zip=jigyosyo_zip,
        )
