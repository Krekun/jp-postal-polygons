"""Regression tests for Step Q1 (P0-1 unnamed land, P0-2 rounded geometry repair, P0-3 overlaps)."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import shapefile
from pyproj import CRS
from shapely.geometry import Polygon

from jp_postal_polygons.config import load_sources_config
from jp_postal_polygons.geometry import (
    _is_water_or_empty_record,
    _to_rounded_geojson_and_geom,
    build_areas_geojson,
    check_overlaps_strtree,
    geodesic_area_m2,
    load_estat_ward_shapes,
    resolve_intra_municipality_overlaps,
)
from jp_postal_polygons.match import run_matching
from jp_postal_polygons.normalize import parse_postal_row
from jp_postal_polygons.population import build_census_allocation
from jp_postal_polygons.split_banchi import run_split_banchi


def _write_synthetic_estat_zip(
    zip_path: Path,
    records: Sequence[tuple[dict[str, Any], Sequence[tuple[float, float]]]],
) -> None:
    """Create a minimal WGS84 e-Stat-style shapefile ZIP for unit testing."""
    stem = zip_path.with_suffix("")
    writer = shapefile.Writer(str(stem), encoding="cp932")
    writer.field("KEY_CODE", "C", 20)
    writer.field("S_NAME", "C", 80)
    writer.field("KIHON1", "C", 10)
    writer.field("HCODE", "N", 6)
    writer.field("JINKO", "N", 10)
    writer.field("SETAI", "N", 10)
    writer.field("KIGO_E", "C", 6)
    writer.field("KBSUM", "N", 8)

    for rec, ring in records:
        pts: list[Any] = list(ring)
        writer.poly([pts])
        writer.record(
            KEY_CODE=str(rec.get("KEY_CODE", "")),
            S_NAME=str(rec.get("S_NAME", "")),
            KIHON1=str(rec.get("KIHON1", "")),
            HCODE=int(rec.get("HCODE", 8101)),
            JINKO=int(rec.get("JINKO", 0)),
            SETAI=int(rec.get("SETAI", 0)),
            KIGO_E=str(rec.get("KIGO_E", "")),
            KBSUM=int(rec.get("KBSUM", 0)),
        )
    writer.close()

    prj_wkt = CRS("EPSG:4326").to_wkt("WKT1_GDAL")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for ext in (".shp", ".shx", ".dbf", ".cpg"):
            fpath = stem.with_suffix(ext)
            if fpath.exists():
                zf.write(fpath, arcname=fpath.name)
                fpath.unlink()
        zf.writestr(f"{stem.name}.prj", prj_wkt.encode("ascii"))


def _write_synthetic_oaza_zip(
    zip_path: Path,
    rows: list[dict[str, str]],
) -> None:
    """Create a minimal MLIT 19.0b oaza CSV ZIP for unit testing."""
    buf = io.StringIO()
    fieldnames = ["都道府県名", "市区町村コード", "市区町村名", "大字町丁目名", "経度", "緯度"]
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("synthetic_19b.csv", buf.getvalue().encode("cp932"))


def test_p0_1_unnamed_land_rescue_and_water_koto_guard(tmp_path: Path) -> None:
    # 1. Record-level helper distinguishes HCODE=8154 vs unnamed JINKO>0 vs unnamed JINKO=0
    assert _is_water_or_empty_record("", {"HCODE": 8154, "JINKO": 10}) is True
    assert _is_water_or_empty_record("水面調査区", {"HCODE": 8154, "JINKO": 0}) is True
    assert _is_water_or_empty_record("", {"HCODE": 8101, "JINKO": 387}) is False
    assert _is_water_or_empty_record("", {"HCODE": 8101, "JINKO": 0}) is True

    # 2. Mixed municipality (like 13108 Koto-ku or 03215 Oshu-shi):
    # - named town -> kept
    # - unnamed HCODE=8101 JINKO=0 (131089990 style) -> STILL excluded
    # - unnamed HCODE=8101 JINKO>0 and its E2 part sharing KEY_CODE -> RESCUED
    # - HCODE=8154 water -> STILL excluded
    mixed_zip = tmp_path / "13108.zip"
    _write_synthetic_estat_zip(
        mixed_zip,
        [
            (
                {
                    "KEY_CODE": "131080010",
                    "S_NAME": "豊洲一丁目",
                    "KIHON1": "0010",
                    "HCODE": 8101,
                    "JINKO": 500,
                    "SETAI": 250,
                },
                [(139.79, 35.65), (139.80, 35.65), (139.80, 35.66), (139.79, 35.66)],
            ),
            (
                {
                    "KEY_CODE": "131089990",
                    "S_NAME": "",
                    "KIHON1": "9990",
                    "HCODE": 8101,
                    "JINKO": 0,
                    "SETAI": 0,
                },
                [(139.81, 35.62), (139.82, 35.62), (139.82, 35.63), (139.81, 35.63)],
            ),
            (
                {
                    "KEY_CODE": "131088880",
                    "S_NAME": "",
                    "KIHON1": "8880",
                    "HCODE": 8101,
                    "JINKO": 120,
                    "SETAI": 60,
                    "KIGO_E": "E1",
                },
                [(139.83, 35.64), (139.84, 35.64), (139.84, 35.65), (139.83, 35.65)],
            ),
            (
                {
                    "KEY_CODE": "131088880",
                    "S_NAME": "",
                    "KIHON1": "8880",
                    "HCODE": 8101,
                    "JINKO": 0,
                    "SETAI": 0,
                    "KIGO_E": "E2",
                },
                [(139.845, 35.64), (139.85, 35.64), (139.85, 35.65), (139.845, 35.65)],
            ),
            (
                {
                    "KEY_CODE": "131089999",
                    "S_NAME": "",
                    "KIHON1": "9999",
                    "HCODE": 8154,
                    "JINKO": 0,
                    "SETAI": 0,
                },
                [(139.78, 35.63), (139.79, 35.63), (139.79, 35.64), (139.78, 35.64)],
            ),
        ],
    )
    metas, _ = load_estat_ward_shapes(mixed_zip, "13108")
    by_key = {(m.key_code, m.kigo_e): m for m in metas}
    assert by_key[("131080010", "")].is_water_or_empty is False
    assert by_key[("131089990", "")].is_water_or_empty is True
    assert by_key[("131088880", "E1")].is_water_or_empty is False
    assert by_key[("131088880", "E2")].is_water_or_empty is False
    assert by_key[("131089999", "")].is_water_or_empty is True

    # 3. Single-postcode municipality where ALL land rows are unnamed (e.g., 37364 Naoshima / 20409 Hiraya):
    # even E2+ uninhabited islets (JINKO=0) must be rescued (while HCODE=8154 stays excluded).
    ichien_zip = tmp_path / "20409.zip"
    _write_synthetic_estat_zip(
        ichien_zip,
        [
            (
                {
                    "KEY_CODE": "204090010",
                    "S_NAME": "",
                    "KIHON1": "0010",
                    "HCODE": 8101,
                    "JINKO": 387,
                    "SETAI": 180,
                    "KIGO_E": "E1",
                },
                [(137.60, 35.30), (137.65, 35.30), (137.65, 35.35), (137.60, 35.35)],
            ),
            (
                {
                    "KEY_CODE": "204090020",
                    "S_NAME": "",
                    "KIHON1": "0020",
                    "HCODE": 8101,
                    "JINKO": 0,
                    "SETAI": 0,
                },
                [(137.66, 35.30), (137.67, 35.30), (137.67, 35.31), (137.66, 35.31)],
            ),
        ],
    )
    metas_20409, geoms_20409 = load_estat_ward_shapes(ichien_zip, "20409")
    assert all(not m.is_water_or_empty for m in metas_20409)

    postal_20409 = [
        parse_postal_row(
            [
                "20409",
                "395  ",
                "3950601",
                "ナガノケン",
                "シモイナグンヒラヤムラ",
                "ヒラヤムライチエン",
                "長野県",
                "下伊那郡平谷村",
                "平谷村一円",
                "0",
                "0",
                "0",
                "0",
                "0",
                "0",
            ]
        )
    ]
    cw_20409, _ = run_matching(
        metas_20409, postal_20409, overrides={}, wards={"20409": "下伊那郡平谷村"}
    )
    assert [r.postcode for r in cw_20409] == ["3950601", "3950601"]
    assert all(r.match_tier == "tier3_remainder" for r in cw_20409)

    out_20409 = tmp_path / "out_20409"
    geom_stats = build_areas_geojson(
        cw_20409, geoms_20409, postal_20409, out_20409 / "areas.geojson"
    )
    assert geom_stats["valid_features"] == 1
    assert geom_stats["invalid_features"] == 0


def test_p0_1_multi_postcode_unnamed_municipality_oaza_voronoi_and_islet_fallback(
    tmp_path: Path,
) -> None:
    # Simulate 32527 Chibu-mura / 43506 Yunomae-machi: E2 islet appears BEFORE E1 in DBF!
    zip_path = tmp_path / "32527.zip"
    _write_synthetic_estat_zip(
        zip_path,
        [
            (
                {
                    "KEY_CODE": "325270010",
                    "S_NAME": "",
                    "KIHON1": "0010",
                    "HCODE": 8101,
                    "JINKO": 0,
                    "SETAI": 0,
                    "KIGO_E": "E2",
                },
                [(133.08, 36.00), (133.09, 36.00), (133.09, 36.01), (133.08, 36.01)],
            ),
            (
                {
                    "KEY_CODE": "325270010",
                    "S_NAME": "",
                    "KIHON1": "0010",
                    "HCODE": 8101,
                    "JINKO": 634,
                    "SETAI": 330,
                    "KIGO_E": "E1",
                },
                [(133.00, 36.00), (133.06, 36.00), (133.06, 36.04), (133.00, 36.04)],
            ),
        ],
    )
    metas, geoms = load_estat_ward_shapes(zip_path, "32527")
    assert all(not m.is_water_or_empty for m in metas)

    postal_rows = [
        parse_postal_row(
            [
                "32527",
                "684  ",
                "6840100",
                "シマネケン",
                "オキグンチブムラ",
                "イカニケイサイガナイバアイ",
                "島根県",
                "隠岐郡知夫村",
                "以下に掲載がない場合",
                "0",
                "0",
                "0",
                "0",
                "0",
                "0",
            ]
        ),
        parse_postal_row(
            [
                "32527",
                "684  ",
                "6840104",
                "シマネケン",
                "オキグンチブムラ",
                "ウスゲ",
                "島根県",
                "隠岐郡知夫村",
                "薄毛",
                "0",
                "0",
                "0",
                "0",
                "0",
                "0",
            ]
        ),
        parse_postal_row(
            [
                "32527",
                "684  ",
                "6840106",
                "シマネケン",
                "オキグンチブムラ",
                "クリイ",
                "島根県",
                "隠岐郡知夫村",
                "来居",
                "0",
                "0",
                "0",
                "0",
                "0",
                "0",
            ]
        ),
    ]
    cw, _ = run_matching(metas, postal_rows, overrides={}, wards={"32527": "隠岐郡知夫村"})
    assert all(r.match_tier == "banchi_split_deferred" for r in cw)
    assert all(r.match_rule == "unnamed_land_oaza_split" for r in cw)

    raw_dir = tmp_path / "raw"
    oaza_dir = raw_dir / "mlit_oaza_isj"
    oaza_dir.mkdir(parents=True)
    _write_synthetic_oaza_zip(
        oaza_dir / "32000-19.0b.zip",
        [
            {
                "都道府県名": "島根県",
                "市区町村コード": "32527",
                "市区町村名": "知夫村",
                "大字町丁目名": "薄毛",
                "経度": "133.015",
                "緯度": "36.020",
            },
            {
                "都道府県名": "島根県",
                "市区町村コード": "32527",
                "市区町村名": "知夫村",
                "大字町丁目名": "来居",
                "経度": "133.045",
                "緯度": "36.020",
            },
        ],
    )
    out_dir = tmp_path / "out_32527"
    sources = load_sources_config()

    split_pieces = []
    metrics = run_split_banchi(
        crosswalk=cw,
        geometries=geoms,
        postal_rows=postal_rows,
        raw_dir=raw_dir,
        out_dir=out_dir,
        ward_names={"32527": "隠岐郡知夫村"},
        sources=sources,
        municipality_crosswalk=[],
        split_pieces_out=split_pieces,
    )
    assert metrics["resolved_features"] == 2
    assert metrics["unresolvable_features"] == 0
    assert {p.postcode for p in split_pieces} == {"6840100", "6840104", "6840106"}
    methods = {p.postcode: p.split_method for p in split_pieces}
    assert methods["6840104"] == "mlit_oaza_voronoi"
    assert methods["6840106"] == "mlit_oaza_voronoi"
    assert methods["6840100"] == "unnamed_land_remainder_fallback"

    areas_gj = json.loads((out_dir / "areas.geojson").read_text(encoding="utf-8"))
    assert len(areas_gj["features"]) == 3

    _, _, pop_summary = build_census_allocation(
        estat_features=metas,
        crosswalk=cw,
        geometries=geoms,
        split_pieces=split_pieces,
        census_year=2020,
        postal_version="2026.12",
        dataset_version="v2026.12",
    )
    assert pop_summary["conservation_violations"] == 0
    assert pop_summary["kigo_e_anomalies"] == 0
    assert abs(pop_summary["total_source_population"] - 634.0) < 1e-6
    assert abs(pop_summary["total_allocated_population"] - 634.0) < 1e-3


def test_p0_2_rounded_geometry_self_intersection_repair() -> None:
    # Construct a valid concave C-shaped / nearly-pinched polygon whose naive 6-decimal
    # coordinate rounding introduces a self-intersection/pinch, verifying repair succeeds.
    poly = Polygon(
        [
            (139.4500001, 35.5500001),
            (139.4600001, 35.5500001),
            (139.4600001, 35.5600001),
            (139.4550004, 35.5550006),
            (139.4550006, 35.5600001),
            (139.4549999, 35.5550004),
            (139.4500001, 35.5600001),
        ]
    )
    assert poly.is_valid
    result = _to_rounded_geojson_and_geom(poly, decimals=6)
    assert result is not None
    geojson_dict, final_geom = result
    assert final_geom.is_valid
    assert not final_geom.is_empty
    assert geojson_dict["type"] in ("Polygon", "MultiPolygon")


def test_p0_3_intra_municipality_overlap_resolution_and_strtree_breakdown() -> None:
    poly_large = Polygon([(141.60, 42.63), (141.62, 42.63), (141.62, 42.65), (141.60, 42.65)])
    poly_small = Polygon(
        [(141.6195, 42.635), (141.625, 42.635), (141.625, 42.640), (141.6195, 42.640)]
    )
    poly_other_muni = Polygon(
        [(141.6195, 42.635), (141.625, 42.635), (141.625, 42.640), (141.6195, 42.640)]
    )

    r_large = _to_rounded_geojson_and_geom(poly_large)
    r_small = _to_rounded_geojson_and_geom(poly_small)
    r_other = _to_rounded_geojson_and_geom(poly_other_muni)
    assert r_large is not None and r_small is not None and r_other is not None

    before = check_overlaps_strtree(
        [
            ("01213:0530001", r_large[1]),
            ("01213:0530002", r_small[1]),
            ("01999:0599999", r_other[1]),
        ],
        area_tolerance_m2=1.0,
    )
    assert before["same_municipality_overlap_pair_count"] == 1
    assert before["cross_municipality_overlap_pair_count"] == 2

    cleaned, resolved_count = resolve_intra_municipality_overlaps(
        {
            ("01213", "0530001"): r_large,
            ("01213", "0530002"): r_small,
            ("01999", "0599999"): r_other,
        }
    )
    assert resolved_count >= 1
    assert geodesic_area_m2(cleaned[("01213", "0530001")][1]) > 0.0
    assert geodesic_area_m2(cleaned[("01213", "0530002")][1]) > 0.0

    after = check_overlaps_strtree(
        [
            ("01213:0530001", cleaned[("01213", "0530001")][1]),
            ("01213:0530002", cleaned[("01213", "0530002")][1]),
            ("01999:0599999", cleaned[("01999", "0599999")][1]),
        ],
        area_tolerance_m2=1e-4,
    )
    assert after["same_municipality_overlap_pair_count"] == 0
    assert after["same_municipality_overlap_area_m2"] == 0.0
    # Cross-municipality overlaps intentionally untouched
    assert after["cross_municipality_overlap_pair_count"] >= 1
