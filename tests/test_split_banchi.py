"""Tests for Plan 1 (MLIT ISJ Voronoi) banchi-level splitting across regions."""

from __future__ import annotations

import json

import pytest
import shapely
from pyproj import Transformer
from shapely.geometry import Polygon, shape

from jp_postal_polygons import cli
from jp_postal_polygons.config import RAW_DIR, output_dir_for_region
from jp_postal_polygons.match import CrosswalkRecord
from jp_postal_polygons.split_banchi import MlitBlockPoint, _voronoi_split_single_feature

EXPECTED_TOKYO_SPLIT_POSTCODES = frozenset(
    {
        "1620051",
        "1690051",
        "1620052",
        "1690052",
        "1320013",
        "1340013",
        "1320015",
        "1340015",
    }
)

_AREA_TRANSFORMER = Transformer.from_crs("EPSG:4326", "EPSG:6677", always_xy=True)


def _planar_area_m2(geom) -> float:
    if geom is None or geom.is_empty:
        return 0.0
    projected = shapely.transform(geom, _AREA_TRANSFORMER.transform, interleaved=False)
    return float(projected.area)


def _ensure_built(region_id: str):
    out_dir = output_dir_for_region(region_id)
    required = (
        "areas.geojson",
        "deferred_areas.geojson",
        "split_voronoi.geojson",
        "split_block_points.geojson",
        "metrics.json",
    )
    if not all((out_dir / name).is_file() for name in required):
        if not (RAW_DIR / "utf_ken_all.zip").is_file():
            pytest.skip(
                f"Local raw data not present for {region_id}: {RAW_DIR / 'utf_ken_all.zip'}"
            )
        cli.main(["build", "--region", region_id])
    return out_dir


def test_tokyo23_voronoi_splits_and_merge() -> None:
    """Tokyo23 resolves all 4 deferred chomes into 8 Voronoi pieces merged into 952 areas."""
    out_dir = _ensure_built("tokyo23")

    deferred_fc = json.loads((out_dir / "deferred_areas.geojson").read_text(encoding="utf-8"))
    assert deferred_fc["features"] == []

    points_fc = json.loads((out_dir / "split_block_points.geojson").read_text(encoding="utf-8"))
    point_features = points_fc["features"]
    assert len(point_features) == 140
    for feat in point_features:
        props = feat["properties"]
        assert feat["geometry"]["type"] == "Point"
        assert {
            "municipality",
            "ward_name",
            "town_norm",
            "ban",
            "ban_raw",
            "postcode",
            "has_go_level_approx",
        }.issubset(props.keys())

    nishiwaseda_ban1 = [
        f["properties"]
        for f in point_features
        if f["properties"]["town_norm"] == "西早稲田2丁目" and f["properties"]["ban"] == 1
    ]
    assert len(nishiwaseda_ban1) == 1
    assert nishiwaseda_ban1[0]["postcode"] == "1620051"
    assert nishiwaseda_ban1[0]["has_go_level_approx"] is True

    split_fc = json.loads((out_dir / "split_voronoi.geojson").read_text(encoding="utf-8"))
    split_feats = split_fc["features"]
    assert len(split_feats) == 8
    geoms_by_chome: dict[str, list] = {}
    postcodes = set()
    for feat in split_feats:
        geom = shape(feat["geometry"])
        assert geom.is_valid
        assert geom.geom_type in ("Polygon", "MultiPolygon")
        props = feat["properties"]
        geoms_by_chome.setdefault(props["s_name"], []).append(geom)
        postcodes.add(props["postcode"])
        assert props["split_method"] == "voronoi"
        assert props["status"] == "estimated_split"
        assert props["area_m2"] > 0

    assert postcodes == EXPECTED_TOKYO_SPLIT_POSTCODES

    for s_name, chome_geoms in geoms_by_chome.items():
        overlap_area_m2 = 0.0
        for i in range(len(chome_geoms)):
            for j in range(i + 1, len(chome_geoms)):
                inter = chome_geoms[i].intersection(chome_geoms[j])
                if not inter.is_empty:
                    overlap_area_m2 += _planar_area_m2(inter)
        assert overlap_area_m2 < 1.0, f"{s_name} overlap={overlap_area_m2}"

    areas_fc = json.loads((out_dir / "areas.geojson").read_text(encoding="utf-8"))
    areas_feats = areas_fc["features"]
    assert len(areas_feats) >= 952
    merged_count = 0
    for feat in areas_feats:
        geom = shape(feat["geometry"])
        assert geom.is_valid
        assert geom.geom_type in ("Polygon", "MultiPolygon")
        props = feat["properties"]
        if "split_voronoi" in props["match_tier"].split(";"):
            assert props["status"] == "estimated_split_merged"
            merged_count += 1
        else:
            assert props["status"] == "estimated"
    assert merged_count == 8

    metrics = json.loads((out_dir / "metrics.json").read_text(encoding="utf-8"))
    sv = metrics["split_voronoi"]
    assert sv["total_deferred_banchi_features"] == 4
    assert sv["resolved_features"] == 4
    assert sv["unresolvable_features"] == 0
    assert sv["split_pieces_generated"] == 8
    assert sv["mlit_points_total"] == 140
    assert sv["mlit_points_inside_correct_polygon"] == 138
    assert sv["mlit_point_accuracy_pct"] == 98.57
    assert sv["overlap_area_m2"] < 1.0


def test_kyoto_city_voronoi_and_single_postcode_resolution() -> None:
    """Kyoto resolves both multi-postcode Voronoi and single-postcode MLIT features cleanly."""
    out_dir = _ensure_built("kyoto_city")

    split_fc = json.loads((out_dir / "split_voronoi.geojson").read_text(encoding="utf-8"))
    split_feats = split_fc["features"]
    assert len(split_feats) >= 8
    methods = {f["properties"]["split_method"] for f in split_feats}
    assert "voronoi" in methods
    assert "mlit_single_postcode" in methods

    for feat in split_feats:
        geom = shape(feat["geometry"])
        assert geom.is_valid
        assert geom.geom_type in ("Polygon", "MultiPolygon")
        assert feat["properties"]["status"] == "estimated_split"
        assert feat["properties"]["area_m2"] > 0

    deferred_fc = json.loads((out_dir / "deferred_areas.geojson").read_text(encoding="utf-8"))
    deferred_tiers = {f["properties"]["match_tier"] for f in deferred_fc["features"]}
    assert "homonym_touri_deferred" in deferred_tiers
    assert "banchi_split_deferred" not in deferred_tiers

    metrics = json.loads((out_dir / "metrics.json").read_text(encoding="utf-8"))
    sv = metrics["split_voronoi"]
    assert sv["resolved_features"] == 8
    assert sv["total_deferred_banchi_features"] == 11
    assert sv["unresolvable_features"] == 3
    assert sv["mlit_point_accuracy_pct"] > 90.0
    assert sv["overlap_area_m2"] < 1.0


def test_single_postcode_mlit_fallback_unit() -> None:
    """_voronoi_split_single_feature emits 1 mlit_single_postcode piece when only 1 postcode wins."""
    rec = CrosswalkRecord(
        municipality="26103",
        ward_name="京都市左京区",
        source_row=0,
        key_code="26103001103",
        s_name="岩倉北岩倉上蔵町",
        s_name_norm="岩倉北岩倉上蔵町",
        postcode="",
        match_tier="banchi_split_deferred",
        match_rule="kihon1_prefix:岩倉北",
        conflict_postcodes="6011125;6060017",
    )
    feat_geom = Polygon(
        [
            (135.78, 35.07),
            (135.79, 35.07),
            (135.79, 35.08),
            (135.78, 35.08),
            (135.78, 35.07),
        ]
    )
    pts = [
        MlitBlockPoint(
            municipality="26103",
            ward_name="京都市左京区",
            town_norm="岩倉上蔵町",
            ban=10,
            ban_raw="10",
            lon=135.785,
            lat=35.075,
            postcode="6060017",
            has_go_level_approx=False,
        )
    ]
    pieces = _voronoi_split_single_feature(
        rec=rec,
        feat_geom=feat_geom,
        town_norm="岩倉上蔵町",
        pts=pts,
        towns_by_code={("26103", "6060017"): "岩倉上蔵町（その他）"},
        ward_name="京都市左京区",
    )
    assert len(pieces) == 1
    assert pieces[0].postcode == "6060017"
    assert pieces[0].split_method == "mlit_single_postcode"
    assert pieces[0].point_count == 1
