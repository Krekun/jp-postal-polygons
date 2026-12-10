"""Command-line interface for jp-postal-polygons."""

from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from shapely import STRtree
from shapely.geometry import Point, shape
from shapely.geometry.base import BaseGeometry

from jp_postal_polygons import ingest
from jp_postal_polygons.analytics_db import rebuild_analytics_db
from jp_postal_polygons.config import (
    OUTPUT_ROOT,
    RAW_DIR,
    REGIONS_INDEX_PATH,
    ROOT_DIR,
    RegionSpec,
    SourcesConfig,
    load_regions,
    load_sources_config,
    output_dir_for_region,
    override_paths_for_prefs,
    resolve_region,
)
from jp_postal_polygons.crosswalk import (
    MunicipalityCrosswalk,
    load_municipality_crosswalk,
    resolve_target_municipality,
    source_estat_codes_for_targets,
)
from jp_postal_polygons.exporter import export_distribution
from jp_postal_polygons.geometry import (
    build_areas_geojson,
    build_deferred_geojson,
    load_estat_ward_shapes,
)
from jp_postal_polygons.match import (
    HIRAKAWA_N1_KOAZA_PARENTS,
    HIRAKAWA_N1_TARGET_MUNIS,
    CrosswalkRecord,
    EstatFeatureMeta,
    PostalStatusRecord,
    build_postal_status_records,
    load_overrides,
    load_postal_rows,
    load_postal_wards,
    quarantine_suspicious_remainders,
    run_matching,
    write_crosswalk_csv,
    write_postal_status_csv,
)
from jp_postal_polygons.normalize import ParsedPostalRow
from jp_postal_polygons.population import build_census_allocation
from jp_postal_polygons.report import generate_reports
from jp_postal_polygons.spatial_abr import resolve_kyoto_touri_with_abr
from jp_postal_polygons.spatial_oaza import (
    _load_mlit_20a_koaza_points,
    _resolve_muni_oaza_points,
    resolve_oaza_koaza_spatial,
)
from jp_postal_polygons.split_banchi import SplitPiece, _load_mlit_oaza_points, run_split_banchi


def _parse_municipalities_arg(raw_values: list[str] | None) -> list[str] | None:
    """Parse space- or comma-separated municipality codes into a flat list."""
    if not raw_values:
        return None
    codes = [item.strip() for value in raw_values for item in value.split(",") if item.strip()]
    return codes or None


def _resolve_cli_region(
    region: str | None,
    pref: str | None,
    municipalities: list[str] | None,
    *,
    default_region: str | None = None,
) -> RegionSpec:
    """Resolve RegionSpec from CLI selector flags, applying default_region if none given."""
    if not region and not pref and not municipalities:
        region = default_region
    return resolve_region(
        region=region,
        pref=pref,
        municipalities=municipalities,
        postal_zip_path=RAW_DIR / "utf_ken_all.zip",
    )


def _compute_overrides_hash(override_paths: list[Path]) -> str:
    """Compute a deterministic SHA-256 over existing override CSV files."""
    digest = hashlib.sha256()
    for path in sorted(override_paths):
        if path.is_file():
            digest.update(path.name.encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
    return digest.hexdigest()


def _load_region_estat_features(
    region_spec: RegionSpec,
    sources: SourcesConfig,
    muni_crosswalk: MunicipalityCrosswalk,
) -> tuple[list[EstatFeatureMeta], dict[tuple[str, int], BaseGeometry]]:
    """Load e-Stat shapefiles for region_spec, expanding and remapping via crosswalk."""
    target_set = set(region_spec.municipality_codes)
    source_codes = source_estat_codes_for_targets(region_spec.municipality_codes, muni_crosswalk)

    raw_by_target: dict[str, list[tuple[EstatFeatureMeta, BaseGeometry | None, str]]] = defaultdict(
        list
    )
    for src_code in source_codes:
        zip_path = RAW_DIR / sources.estat_raw_subdir / f"{src_code}.zip"
        ward_metas, ward_geoms = load_estat_ward_shapes(zip_path, src_code)
        for meta in ward_metas:
            target_code = resolve_target_municipality(
                old_municipality=src_code,
                key_code=meta.key_code,
                s_name=meta.s_name,
                s_name_norm=meta.s_name_norm,
                crosswalk=muni_crosswalk,
            )
            if target_code not in target_set:
                continue
            geom = ward_geoms.get((src_code, meta.source_row))
            raw_by_target[target_code].append((meta, geom, src_code))

    estat_features: list[EstatFeatureMeta] = []
    geometries: dict[tuple[str, int], BaseGeometry] = {}

    for target_code in sorted(raw_by_target.keys()):
        items = raw_by_target[target_code]
        has_remap = any(src_code != target_code for _, _, src_code in items)
        if not has_remap:
            for meta, geom, src_code in items:
                updated_meta = (
                    meta
                    if meta.source_municipality == src_code
                    else replace(meta, source_municipality=src_code)
                )
                estat_features.append(updated_meta)
                if geom is not None:
                    geometries[(target_code, meta.source_row)] = geom
        else:
            for new_row, (meta, geom, src_code) in enumerate(items):
                updated_meta = replace(
                    meta,
                    municipality=target_code,
                    source_municipality=src_code,
                    source_row=new_row,
                )
                estat_features.append(updated_meta)
                if geom is not None:
                    geometries[(target_code, new_row)] = geom

    return estat_features, geometries


def _compute_hirakawa_n1_mlit_postcodes(
    estat_features: Sequence[EstatFeatureMeta],
    geometries: dict[tuple[str, int], BaseGeometry],
    postal_rows: Sequence[ParsedPostalRow],
    wards: dict[str, str],
    sources: SourcesConfig,
    muni_crosswalk: MunicipalityCrosswalk,
    raw_dir: Path,
) -> dict[tuple[str, int], set[str]] | None:
    """Resolve MLIT 19.0b/20.0a postcodes inside candidate parent polygons for Hirakawa N:1 guard."""
    target_munis = {
        feat.municipality
        for feat in estat_features
        if feat.municipality in HIRAKAWA_N1_TARGET_MUNIS
    }
    if not target_munis:
        return None

    target_parent_names_by_muni: dict[str, set[str]] = defaultdict(set)
    for m_code, _pc in HIRAKAWA_N1_KOAZA_PARENTS:
        if m_code in target_munis:
            target_parent_names_by_muni[m_code].add(HIRAKAWA_N1_KOAZA_PARENTS[(m_code, _pc)])

    candidate_feats = [
        feat
        for feat in estat_features
        if feat.municipality in target_munis
        and feat.s_name_norm.removeprefix("大字").removeprefix("字")
        in target_parent_names_by_muni[feat.municipality]
    ]
    if not candidate_feats:
        return {}

    pref_codes = sorted({m[:2] for m in target_munis})
    pts_19b_by_muni: dict[str, list[Any]] = defaultdict(list)
    pts_20a_by_muni: dict[str, list[Any]] = defaultdict(list)
    for pref in pref_codes:
        oaza_zip = (
            raw_dir
            / sources.mlit_oaza_isj_raw_subdir
            / f"{pref}000-{sources.mlit_oaza_isj_version}.zip"
        )
        if oaza_zip.is_file():
            for m_code, lst in _load_mlit_oaza_points(
                oaza_zip, target_munis, wards, muni_crosswalk
            ).items():
                pts_19b_by_muni[m_code].extend(lst)
        isj_zip = (
            raw_dir / sources.mlit_isj_raw_subdir / f"{pref}000-{sources.mlit_isj_version}.zip"
        )
        if isj_zip.is_file():
            for m_code, lst in _load_mlit_20a_koaza_points(
                isj_zip, target_munis, wards, muni_crosswalk
            ).items():
                pts_20a_by_muni[m_code].extend(lst)

    rows_by_muni: dict[str, list[ParsedPostalRow]] = defaultdict(list)
    for pr in postal_rows:
        if pr.municipality in target_munis:
            rows_by_muni[pr.municipality].append(pr)

    trees_by_muni: dict[str, tuple[STRtree, list[str]]] = {}
    for m_code in target_munis:
        resolved = _resolve_muni_oaza_points(
            pts_19b_by_muni.get(m_code, []),
            rows_by_muni.get(m_code, []),
            pts_20a_by_muni.get(m_code, []),
        )
        if resolved:
            geom_pts = [Point(pt.lon, pt.lat) for pt, _ in resolved]
            pt_pcs = [pc for _, pc in resolved]
            trees_by_muni[m_code] = (STRtree(geom_pts), pt_pcs)

    contained_by_feat: dict[tuple[str, int], set[str]] = {}
    for feat in candidate_feats:
        m_code = feat.municipality
        geom = geometries.get((m_code, feat.source_row))
        # Fail-closed: omit features whose geometry is missing/empty or whose municipality
        # has no resolved MLIT spatial index (e.g., both MLIT ZIPs missing), so Pass 2.8
        # never treats unverified features as contamination-free.
        if geom is None or geom.is_empty or m_code not in trees_by_muni:
            continue
        tree, pt_pcs = trees_by_muni[m_code]
        pcs: set[str] = set()
        for pt_idx in tree.query(geom, predicate="contains"):
            pcs.add(pt_pcs[int(pt_idx)])
        contained_by_feat[(m_code, feat.source_row)] = pcs
    return contained_by_feat


def _run_region_pipeline(
    region_spec: RegionSpec,
    out_dir: Path,
) -> dict[str, Any]:
    """Run matching, GeoJSON export, banchi splitting, and reports into out_dir."""
    sources = load_sources_config()
    muni_crosswalk = load_municipality_crosswalk()

    postal_zip_path = RAW_DIR / "utf_ken_all.zip"
    wards = load_postal_wards(postal_zip_path, region_spec.municipality_codes)
    postal_rows = load_postal_rows(postal_zip_path, wards)

    estat_features, geometries = _load_region_estat_features(
        region_spec=region_spec,
        sources=sources,
        muni_crosswalk=muni_crosswalk,
    )

    override_paths = override_paths_for_prefs(region_spec.pref_codes)
    overrides = load_overrides(override_paths)
    overrides_hash = _compute_overrides_hash(override_paths)

    feature_mlit_postcodes = _compute_hirakawa_n1_mlit_postcodes(
        estat_features=estat_features,
        geometries=geometries,
        postal_rows=postal_rows,
        wards=wards,
        sources=sources,
        muni_crosswalk=muni_crosswalk,
        raw_dir=RAW_DIR,
    )
    crosswalk, postal_status = run_matching(
        estat_features,
        postal_rows,
        overrides,
        wards=wards,
        feature_mlit_postcodes=feature_mlit_postcodes,
    )
    crosswalk, postal_status, spatial_pieces, spatial_metrics = resolve_oaza_koaza_spatial(
        crosswalk=crosswalk,
        postal_status=postal_status,
        geometries=geometries,
        postal_rows=postal_rows,
        raw_dir=RAW_DIR,
        ward_names=wards,
        sources=sources,
        municipality_crosswalk=muni_crosswalk,
    )
    crosswalk, postal_status, abr_split_pieces, abr_metrics = resolve_kyoto_touri_with_abr(
        crosswalk=crosswalk,
        postal_status=postal_status,
        geometries=geometries,
        postal_rows=postal_rows,
        raw_dir=RAW_DIR,
        ward_names=wards,
        sources=sources,
        municipality_crosswalk=muni_crosswalk,
    )
    if abr_split_pieces:
        spatial_pieces = [*spatial_pieces, *abr_split_pieces]
    # 根拠不足の疑義残余 (tier3_remainder) が誤って単一郵便番号ポリゴン/人口へ流入する経路を
    # 遮断するため、未マッチ通常郵便番号が残る自治体（〇〇一円除く）の残余を隔離する。
    crosswalk, quarantine_metrics = quarantine_suspicious_remainders(
        crosswalk=crosswalk,
        postal_rows=postal_rows,
        postal_status=postal_status,
    )
    extra_pre_split_pieces = [
        (p.municipality, p.postcode, _piece_status_tier_label(p.split_method))
        for p in spatial_pieces
    ]
    postal_status = build_postal_status_records(
        crosswalk=crosswalk,
        postal_rows=postal_rows,
        wards=wards,
        extra_matched_pieces=extra_pre_split_pieces,
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    write_crosswalk_csv(crosswalk, out_dir / "crosswalk.csv")
    write_postal_status_csv(postal_status, out_dir / "postal_status.csv")

    geom_stats = build_areas_geojson(
        crosswalk,
        geometries,
        postal_rows,
        out_dir / "areas.geojson",
        ward_names=wards,
    )
    deferred_count = build_deferred_geojson(
        crosswalk,
        geometries,
        out_dir / "deferred_areas.geojson",
        ward_names=wards,
    )
    split_pieces: list[SplitPiece] = []
    split_metrics = run_split_banchi(
        crosswalk=crosswalk,
        geometries=geometries,
        postal_rows=postal_rows,
        raw_dir=RAW_DIR,
        out_dir=out_dir,
        ward_names=wards,
        sources=sources,
        municipality_crosswalk=muni_crosswalk,
        overrides_hash=overrides_hash,
        split_pieces_out=split_pieces,
        extra_split_pieces=spatial_pieces,
    )
    all_split_pieces = split_pieces + spatial_pieces
    extra_resolved_codes = {(p.municipality, p.postcode) for p in spatial_pieces}

    # Refresh postal_status including postcodes resolved during run_split_banchi
    # (e.g., unnamed_land_oaza_split in 03215 奥州市, 23447 武豊町, 32527 知夫村, 43506 湯前町)
    extra_status_pieces = [
        (p.municipality, p.postcode, _piece_status_tier_label(p.split_method))
        for p in all_split_pieces
    ]
    postal_status = build_postal_status_records(
        crosswalk=crosswalk,
        postal_rows=postal_rows,
        wards=wards,
        extra_matched_pieces=extra_status_pieces,
    )
    write_postal_status_csv(postal_status, out_dir / "postal_status.csv")

    final_geom_stats = split_metrics.get("merged_areas_geometry") or geom_stats
    metrics = generate_reports(
        crosswalk,
        postal_status,
        final_geom_stats,
        out_dir,
        split_metrics=split_metrics,
        ward_names=wards,
        extra_resolved_codes=extra_resolved_codes,
    )
    return {
        "sources": sources,
        "wards": wards,
        "postal_rows": postal_rows,
        "estat_features": estat_features,
        "geometries": geometries,
        "crosswalk": crosswalk,
        "postal_status": postal_status,
        "split_pieces": all_split_pieces,
        "split_metrics": split_metrics,
        "spatial_metrics": spatial_metrics,
        "abr_metrics": abr_metrics,
        "quarantine_metrics": quarantine_metrics,
        "deferred_count": deferred_count,
        "metrics": metrics,
    }


def _update_regions_index(current_region: RegionSpec) -> None:
    """Scan built output/*/metrics.json directories and write sorted output/regions_index.json."""
    labels: dict[str, str] = {}
    try:
        for rid, spec in load_regions().items():
            labels[rid] = spec.label
    except (FileNotFoundError, ValueError):
        pass

    if REGIONS_INDEX_PATH.is_file():
        try:
            existing = json.loads(REGIONS_INDEX_PATH.read_text(encoding="utf-8"))
            for item in existing.get("regions", []):
                if isinstance(item, dict) and isinstance(item.get("region_id"), str):
                    rid = item["region_id"]
                    if rid not in labels and isinstance(item.get("label"), str):
                        labels[rid] = item["label"]
        except (json.JSONDecodeError, OSError):
            pass

    labels[current_region.region_id] = current_region.label

    entries: list[dict[str, object]] = []
    if OUTPUT_ROOT.is_dir():
        for subdir in sorted(OUTPUT_ROOT.iterdir(), key=lambda p: p.name):
            if not subdir.is_dir():
                continue
            metrics_path = subdir / "metrics.json"
            if not metrics_path.is_file():
                continue
            metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
            overall = metrics.get("overall", {})
            by_muni = metrics.get("by_municipality", {})
            sv = metrics.get("split_voronoi", {})
            region_id = subdir.name
            entries.append(
                {
                    "region_id": region_id,
                    "label": labels.get(region_id, region_id),
                    "municipality_count": len(by_muni),
                    "polygons_generated": int(overall.get("postal_polygons_generated", 0)),
                    "non_building_coverage_pct": float(
                        overall.get("postal_non_building_coverage_pct", 0.0)
                    ),
                    "mlit_point_accuracy_pct": float(sv.get("mlit_point_accuracy_pct", 0.0)),
                }
            )

    REGIONS_INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    REGIONS_INDEX_PATH.write_text(
        json.dumps({"regions": entries}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _cmd_fetch(
    force: bool,
    include_oaza: bool = False,
    include_abr: bool = False,
    include_jigyosyo: bool = False,
    region: str | None = None,
    pref: str | None = None,
    municipalities: list[str] | None = None,
) -> RegionSpec | None:
    """Fetch raw Japan Post, e-Stat, MLIT ISJ, and optional ABR/JIGYOSYO archives and verify manifest."""
    sources = load_sources_config()
    estat_key = sources.estat_manifest_key
    mlit_key = sources.mlit_isj_raw_subdir
    oaza_key = sources.mlit_oaza_isj_raw_subdir
    abr_town_key = sources.abr_town_raw_subdir
    abr_pos_key = sources.abr_town_pos_raw_subdir

    if region or pref or municipalities:
        if pref and not region and not municipalities:
            ingest._fetch_postal(force=force, existing_manifest=ingest._load_existing_manifest())
        region_spec = _resolve_cli_region(region, pref, municipalities)
        ingest.fetch_region(
            region_spec,
            force=force,
            include_oaza=include_oaza,
            include_abr=include_abr,
            include_jigyosyo=include_jigyosyo,
        )
        verified = ingest.verify_manifest(region_spec)
        if include_jigyosyo:
            ingest.verify_jigyosyo_manifest()
        extra_msg = "".join(
            f", {key}={len(verified.get(key, {}))}"
            for key in (oaza_key, abr_town_key, abr_pos_key)
            if key in verified
        )
        if include_jigyosyo:
            extra_msg += ", jigyosyo=1"
        print(
            f"Fetch complete ({region_spec.region_id}): postal=1, "
            f"{estat_key}={len(region_spec.municipality_codes)} "
            f"(total_manifest={len(verified.get(estat_key, {}))}), "
            f"{mlit_key}={len(region_spec.pref_codes)}{extra_msg} (manifest verified)"
        )
        return region_spec

    ingest.fetch_all(
        force=force,
        include_oaza=include_oaza,
        include_abr=include_abr,
        include_jigyosyo=include_jigyosyo,
    )
    verified = ingest.verify_manifest()
    if include_jigyosyo:
        ingest.verify_jigyosyo_manifest()
    estat_count = len(verified.get(estat_key, {}))
    mlit_count = len(verified.get(mlit_key, {}))
    extra_msg = "".join(
        f", {key}={len(verified.get(key, {}))}"
        for key in (oaza_key, abr_town_key, abr_pos_key)
        if key in verified
    )
    if include_jigyosyo:
        extra_msg += ", jigyosyo=1"
    print(
        f"Fetch complete (all): postal=1, {estat_key}={estat_count}, "
        f"{mlit_key}={mlit_count}{extra_msg} (manifest verified)"
    )
    return None


def _cmd_build(region_spec: RegionSpec) -> None:
    """Build deterministic estimated postal polygons, Voronoi splits, and audit reports."""
    ingest.verify_manifest(region_spec)
    out_dir = output_dir_for_region(region_spec.region_id)
    result = _run_region_pipeline(region_spec, out_dir=out_dir)

    _update_regions_index(region_spec)
    db_path = OUTPUT_ROOT / "analytics.duckdb"
    rebuild_analytics_db(OUTPUT_ROOT, db_path=db_path)

    metrics = result["metrics"]
    overall = metrics["overall"]
    sv = metrics["split_voronoi"]
    deferred_count = result["deferred_count"]
    print(
        f"Build complete ({region_spec.region_id}): "
        f"estat={overall['estat_assigned_features']}/{overall['estat_total_features']} assigned, "
        f"polygons={overall['postal_polygons_generated']}/{overall['postal_unique_postcodes']} "
        f"({overall['postal_coverage_pct']}%, "
        f"non-building {overall['postal_non_building_coverage_pct']}%, "
        f"resolvable {overall['postal_resolvable_coverage_pct']}%), "
        f"initial_deferred={deferred_count}, "
        f"voronoi={sv['resolved_features']}/{sv['total_deferred_banchi_features']} resolved "
        f"(point_acc={sv['mlit_point_accuracy_pct']}%), "
        f"output={out_dir}, "
        f"analytics_db={db_path}"
    )


def _piece_status_tier_label(split_method: str) -> str:
    """Map SplitPiece.split_method to the postal_status match_tiers label."""
    if split_method == "mlit_oaza_spatial_voronoi":
        return "split_oaza_spatial"
    if split_method in (
        "mlit_oaza_voronoi",
        "unnamed_land_remainder_fallback",
        "abr_mlit_absorbed_town_voronoi",
    ):
        return split_method
    return "split_voronoi"


def _derive_geometry_method(match_tier_str: str, split_methods: set[str]) -> str:
    """Derive a concise geometry_method label from match tiers and split methods."""
    if split_methods:
        if len(split_methods) == 1:
            return next(iter(split_methods))
        return ";".join(sorted(split_methods))
    if "tier0_override" in match_tier_str:
        return "override_direct"
    if "tier2_abr_touri_spatial" in match_tier_str:
        return "abr_touri_direct"
    if "tier3_remainder" in match_tier_str:
        return "remainder_direct"
    return "direct"


_HIGH_CONFIDENCE_TIERS: frozenset[str] = frozenset(
    {
        "tier0_override",
        "tier1_exact",
        "tier2_chome_expand",
        "tier2_chome_parent",
        "tier2_other_chome",
        "tier2_group_prefix_strip",
        "tier2_postal_prefix_strip",
        "tier2_oaza_parent",
        "tier2_direction_filter",
        "tier2_relaxed_norm",
    }
)

_SPATIAL_CONFIDENCE_TIERS: frozenset[str] = frozenset(
    {
        "tier2_oaza_spatial",
        "tier2_abr_touri_spatial",
        "split_voronoi",
        "split_oaza_spatial",
        "oaza_spatial_split",
    }
)

_SPATIAL_SPLIT_METHODS: frozenset[str] = frozenset(
    {
        "voronoi",
        "mlit_oaza_voronoi",
        "mlit_oaza_spatial_voronoi",
        "abr_mlit_absorbed_town_voronoi",
        "mlit_single_postcode",
        "single_conflict_postcode",
    }
)


def _derive_confidence_level(
    match_tier_str: str,
    split_methods: set[str],
    *,
    is_partial: bool = False,
    has_deferred_conflict: bool = False,
    has_unmapped_sibling_on_single: bool = False,
    has_standalone_koaza_remainder_risk: bool = False,
) -> str:
    """Derive deterministic confidence_level with weakest-evidence precedence and high allowlist."""
    tiers = {t.strip() for t in match_tier_str.split(";") if t.strip()}
    if (
        "unnamed_land_remainder_fallback" in split_methods
        or "tier3_remainder" in tiers
        or has_unmapped_sibling_on_single
        or has_standalone_koaza_remainder_risk
    ):
        return "low"
    if (
        bool(split_methods & _SPATIAL_SPLIT_METHODS)
        or bool(tiers & _SPATIAL_CONFIDENCE_TIERS)
        or is_partial
        or has_deferred_conflict
        or (bool(tiers) and not tiers.issubset(_HIGH_CONFIDENCE_TIERS))
    ):
        return "medium"
    return "high"


def _cmd_export_dist(
    region_spec: RegionSpec,
    dataset_version: str,
    postal_version: str,
    out_dir: Path,
    row_group_size: int,
    run_benchmark: bool,
    enforce_quality_gate: bool = False,
    emit_unmapped: bool = False,
) -> None:
    """Run Option A census allocation and export distribution artifacts into out_dir."""
    ingest.verify_manifest(region_spec)

    with tempfile.TemporaryDirectory(prefix="jp_postal_dist_") as tmp_dir_str:
        tmp_build_dir = Path(tmp_dir_str)
        result = _run_region_pipeline(region_spec, out_dir=tmp_build_dir)

        sources: SourcesConfig = result["sources"]
        estat_features: list[EstatFeatureMeta] = result["estat_features"]
        geometries: dict[tuple[str, int], BaseGeometry] = result["geometries"]
        crosswalk: list[CrosswalkRecord] = result["crosswalk"]
        postal_status: list[PostalStatusRecord] = result["postal_status"]
        split_pieces: list[SplitPiece] = result["split_pieces"]
        metrics: dict[str, Any] = result["metrics"]

        split_methods_by_key: dict[tuple[str, str], set[str]] = defaultdict(set)
        split_points_by_key: dict[tuple[str, str], int] = defaultdict(int)
        for piece in split_pieces:
            split_methods_by_key[(piece.municipality, piece.postcode)].add(piece.split_method)
            split_points_by_key[(piece.municipality, piece.postcode)] += int(piece.point_count)

        statuses_by_key: dict[tuple[str, str], set[str]] = defaultdict(set)
        for ps in postal_status:
            if ps.category not in ("building_floor", "remainder"):
                statuses_by_key[(ps.municipality, ps.postcode)].add(ps.status)
        partial_postcodes: set[tuple[str, str]] = {
            k
            for k, sts in statuses_by_key.items()
            if "partial_banchi_split" in sts
            or (
                bool(sts & {"matched"})
                and bool(sts & {"unmatched", "banchi_split_deferred", "homonym_touri_deferred"})
            )
        }

        deferred_geojson = json.loads(
            (tmp_build_dir / "deferred_areas.geojson").read_text(encoding="utf-8")
        )
        deferred_records: list[tuple[CrosswalkRecord, BaseGeometry]] = []
        deferred_conflict_keys: set[tuple[str, str]] = set()
        for idx, feat in enumerate(deferred_geojson.get("features", [])):
            props = feat["properties"]
            geom = shape(feat["geometry"])
            muni_def = str(props.get("municipality") or "").strip()
            conflicts_raw = str(props.get("conflict_postcodes") or "")
            for pc in conflicts_raw.split(";"):
                pc_clean = pc.strip()
                if muni_def and pc_clean:
                    deferred_conflict_keys.add((muni_def, pc_clean))
            deferred_records.append(
                (
                    CrosswalkRecord(
                        municipality=str(props.get("municipality") or ""),
                        ward_name=str(props.get("ward_name") or ""),
                        source_row=idx,
                        key_code=str(props.get("key_code") or ""),
                        s_name=str(props.get("s_name") or ""),
                        s_name_norm="",
                        postcode="",
                        match_tier=str(props.get("match_tier") or ""),
                        match_rule=str(props.get("defer_reason") or ""),
                        conflict_postcodes=conflicts_raw,
                    ),
                    geom,
                )
            )

        areas_geojson = json.loads((tmp_build_dir / "areas.geojson").read_text(encoding="utf-8"))
        mapped_area_keys: set[tuple[str, str]] = {
            (
                str(feat["properties"]["municipality"]).strip(),
                str(feat["properties"]["postcode"]).strip(),
            )
            for feat in areas_geojson.get("features", [])
        }

        postal_rows = result["postal_rows"]
        building_floor_keys: set[tuple[str, str]] = {
            (ps.municipality, ps.postcode)
            for ps in postal_status
            if ps.category == "building_floor"
        }
        munis_with_remainder: set[str] = {
            row.municipality for row in postal_rows if row.category == "remainder"
        }
        territorial_by_base: dict[tuple[str, str], list[Any]] = defaultdict(list)
        for row in postal_rows:
            if row.category in ("building_floor", "remainder") or not row.base_town_norm:
                continue
            territorial_by_base[(row.municipality, row.base_town_norm)].append(row)

        unmapped_sibling_keys: set[tuple[str, str]] = set()
        standalone_koaza_remainder_keys: set[tuple[str, str]] = set()
        for (muni_b, _base_b), rows_b in territorial_by_base.items():
            pcs_b = {r.postcode for r in rows_b}
            if len(pcs_b) >= 2:
                has_unmapped = any(
                    (muni_b, pc) not in mapped_area_keys and (muni_b, pc) not in building_floor_keys
                    for pc in pcs_b
                )
                if has_unmapped:
                    for pc in pcs_b:
                        if (muni_b, pc) in mapped_area_keys:
                            unmapped_sibling_keys.add((muni_b, pc))
            elif len(pcs_b) == 1 and muni_b in munis_with_remainder:
                only_row = rows_b[0]
                if (
                    only_row.category == "banchi_split"
                    and not only_row.is_other_catchall
                    and bool(only_row.paren_detail)
                    and (muni_b, only_row.postcode) in mapped_area_keys
                ):
                    standalone_koaza_remainder_keys.add((muni_b, only_row.postcode))

        areas_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        merged_area_geoms: dict[tuple[str, str], BaseGeometry] = {}

        for feat in areas_geojson.get("features", []):
            props = feat["properties"]
            muni = str(props["municipality"]).strip()
            postcode = str(props["postcode"]).strip()
            geom = shape(feat["geometry"])
            match_method = str(props.get("match_tier") or "")
            s_methods = split_methods_by_key.get((muni, postcode), set())

            is_single_point_method = bool(
                s_methods & {"mlit_single_postcode", "single_conflict_postcode"}
            )
            has_deferred_conflict = (muni, postcode) in deferred_conflict_keys
            has_unmapped_sibling_on_single = (
                is_single_point_method and (muni, postcode) in unmapped_sibling_keys
            )
            has_standalone_koaza_risk = (
                is_single_point_method and (muni, postcode) in standalone_koaza_remainder_keys
            )
            is_partial = (
                (muni, postcode) in partial_postcodes
                or has_deferred_conflict
                or has_unmapped_sibling_on_single
                or has_standalone_koaza_risk
            )

            area_flags: set[str] = set()
            if is_partial:
                area_flags.add("partial_coverage")
            if has_deferred_conflict:
                area_flags.add("deferred_conflict_present")
            if has_unmapped_sibling_on_single:
                area_flags.add("unmapped_sibling_postcode")
            if has_standalone_koaza_risk:
                area_flags.add("standalone_koaza_remainder_risk")

            areas_by_key[(muni, postcode)] = {
                "geom": geom,
                "ward_name": str(props.get("ward_name") or ""),
                "postal_town": str(props.get("postal_town") or ""),
                "is_partial": is_partial,
                "match_method": match_method,
                "geometry_method": _derive_geometry_method(match_method, s_methods),
                "confidence_level": _derive_confidence_level(
                    match_method,
                    s_methods,
                    is_partial=is_partial,
                    has_deferred_conflict=has_deferred_conflict,
                    has_unmapped_sibling_on_single=has_unmapped_sibling_on_single,
                    has_standalone_koaza_remainder_risk=has_standalone_koaza_risk,
                ),
                "quality_flags": ";".join(sorted(area_flags)),
                "reference_point_count": split_points_by_key.get((muni, postcode), 0),
                "source_area_count": int(props.get("source_parts") or 0),
            }
            merged_area_geoms[(muni, postcode)] = geom

        leaked_remainder_munis = {
            ps.municipality
            for ps in postal_status
            if ps.status == "unmatched"
            and ps.category not in ("building_floor", "remainder", "homonym_touri")
        }
        census_crosswalk, postal_stats, population_summary = build_census_allocation(
            estat_features=estat_features,
            crosswalk=crosswalk,
            geometries=geometries,
            split_pieces=split_pieces,
            census_year=sources.estat_year,
            postal_version=postal_version,
            dataset_version=dataset_version,
            merged_area_geoms=merged_area_geoms,
            leaked_remainder_munis=leaked_remainder_munis,
        )

        summary = export_distribution(
            areas_by_key=areas_by_key,
            postal_stats=postal_stats,
            census_crosswalk=census_crosswalk,
            population_summary=population_summary,
            crosswalk=crosswalk,
            postal_status=postal_status,
            deferred_records=deferred_records,
            out_dir=out_dir,
            dataset_version=dataset_version,
            postal_version=postal_version,
            sources_config=sources,
            row_group_size=row_group_size,
            run_benchmark=run_benchmark,
            overall_metrics=metrics.get("overall"),
            region_id=region_spec.region_id,
            expected_municipalities=region_spec.municipality_codes,
            enforce_quality_gate=enforce_quality_gate,
        )

    overlap_info = summary["overlap_check"]
    if emit_unmapped and region_spec.region_id == "all_japan":
        from jp_postal_polygons.unmapped_audit import main as _run_unmapped_audit

        _run_unmapped_audit(
            [
                "--out-js",
                str(out_dir / "unmapped_data.js"),
                "--out-json",
                str(out_dir / "unmapped_audit_summary.json"),
            ]
        )
    print(
        f"Export complete ({region_spec.region_id}, {dataset_version}): "
        f"areas={summary['areas_count']}, "
        f"census_crosswalk={summary['census_crosswalk_count']}, "
        f"geojson_prefs={summary['geojson_prefecture_count']}, "
        f"overlaps={overlap_info['overlap_pair_count']} ({overlap_info['total_overlap_area_m2']} m2), "
        f"conservation_violations={population_summary['conservation_violations']}, "
        f"out_dir={out_dir}"
    )


def _cmd_export_db() -> None:
    """Rebuild output/analytics.duckdb from all built output regions."""
    db_path = OUTPUT_ROOT / "analytics.duckdb"
    counts = rebuild_analytics_db(OUTPUT_ROOT, db_path=db_path)
    counts_str = ", ".join(f"{name}={count}" for name, count in counts.items())
    print(f"Analytics DB rebuilt ({db_path}): {counts_str}")


def _cmd_export_special(
    *,
    region_spec: RegionSpec,
    dataset_version: str,
    postal_version: str,
    sources_raw: str,
    core_dist_dir: Path,
    out_dir: Path,
    jigyosyo_zip: Path | None,
    jigyosyo_version: str | None,
    use_abr: bool,
    row_group_size: int,
) -> None:
    """Lazily import special_postcodes and export sibling dist/special-postcodes/{version}/."""
    from jp_postal_polygons.special_postcodes.export import export_special_postcodes

    sources = [item.strip() for item in sources_raw.split(",") if item.strip()]
    meta = export_special_postcodes(
        region_spec=region_spec,
        dataset_version=dataset_version,
        postal_version=postal_version,
        sources=sources,
        core_dist_dir=core_dist_dir,
        out_dir=out_dir,
        jigyosyo_zip_path=jigyosyo_zip,
        jigyosyo_version=jigyosyo_version,
        use_abr=use_abr,
        row_group_size=row_group_size,
    )
    counts = meta["counts"]
    print(
        f"Special export complete ({region_spec.region_id}, {dataset_version}, "
        f"sources={','.join(meta['sources'])}): "
        f"detail={counts['detail_records']}, "
        f"summary={counts['summary_postcodes']}, "
        f"located={counts['located_records']}, "
        f"unlocated={counts['unlocated_records']}, "
        f"out_dir={out_dir}"
    )


def _add_region_selector_args(parser: argparse.ArgumentParser) -> None:
    """Add --region, --pref, and --municipalities selector flags to a subparser."""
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
        help="Comma- or space-separated 5-digit JIS municipality codes.",
    )


def _build_parser() -> argparse.ArgumentParser:
    """Construct top-level argparse parser with fetch, build, all, export-dist, and export-db."""
    parser = argparse.ArgumentParser(
        prog="jp-postal",
        description="Deterministic nationwide generator of estimated Japan postal code polygons.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    fetch_parser = subparsers.add_parser(
        "fetch",
        help="Download raw Japan Post, e-Stat, and MLIT ISJ datasets and write manifest.json.",
    )
    fetch_parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download files even if valid archives already exist locally.",
    )
    fetch_parser.add_argument(
        "--include-oaza",
        action="store_true",
        help="Also fetch MLIT Oaza/Chome-level ISJ archives and record in manifest.json.",
    )
    fetch_parser.add_argument(
        "--include-abr",
        action="store_true",
        help="Also fetch Digital Agency ABR town and town position archives and record in manifest.json.",
    )
    fetch_parser.add_argument(
        "--include-jigyosyo",
        action="store_true",
        help="Also fetch Japan Post JIGYOSYO.CSV archive for special-postcodes export.",
    )
    _add_region_selector_args(fetch_parser)

    build_parser = subparsers.add_parser(
        "build",
        help="Verify manifest, match town names, split banchi via Voronoi, and export GeoJSON/reports.",
    )
    _add_region_selector_args(build_parser)

    all_parser = subparsers.add_parser(
        "all",
        help="Run fetch followed by build.",
    )
    all_parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download files even if valid archives already exist locally.",
    )
    all_parser.add_argument(
        "--include-oaza",
        action="store_true",
        help="Also fetch MLIT Oaza/Chome-level ISJ archives and record in manifest.json.",
    )
    all_parser.add_argument(
        "--include-abr",
        action="store_true",
        help="Also fetch Digital Agency ABR town and town position archives and record in manifest.json.",
    )
    _add_region_selector_args(all_parser)

    dist_parser = subparsers.add_parser(
        "export-dist",
        help="Run Option A allocation and export GeoParquet 1.1, gzip GeoJSON, views.sql, and checksums.",
    )
    _add_region_selector_args(dist_parser)
    default_ver = datetime.now(UTC).strftime("v%Y.%m")
    default_postal_ver = datetime.now(UTC).strftime("%Y.%m")
    dist_parser.add_argument(
        "--version",
        default=default_ver,
        help=f"Release CalVer version tag (default: {default_ver}).",
    )
    dist_parser.add_argument(
        "--postal-version",
        default=default_postal_ver,
        help=f"Japan Post source version label (default: {default_postal_ver}).",
    )
    dist_parser.add_argument(
        "--out-dir",
        default=None,
        help="Output distribution directory (default: dist/<version>).",
    )
    dist_parser.add_argument(
        "--row-group-size",
        type=int,
        default=8192,
        help="GeoParquet row group size (default: 8192).",
    )
    dist_parser.add_argument(
        "--benchmark-row-groups",
        action="store_true",
        help="Benchmark row group sizes (2048, 8192, 32768) and include results in metadata/report.",
    )
    dist_parser.add_argument(
        "--enforce-quality-gate",
        action="store_true",
        help="Fail with non-zero exit if any mandatory integrity or regression gate check fails.",
    )
    dist_parser.add_argument(
        "--emit-unmapped",
        action="store_true",
        help="Also emit unmapped_data.js into out_dir when region is all_japan.",
    )

    subparsers.add_parser(
        "export-db",
        help="Rebuild output/analytics.duckdb from all built region outputs.",
    )

    special_parser = subparsers.add_parser(
        "export-special",
        help="Export isolated special-postcodes point datasets into dist/special-postcodes/<version>.",
    )
    _add_region_selector_args(special_parser)
    special_parser.add_argument(
        "--version",
        default=default_ver,
        help=f"Release CalVer version tag matching core dist (default: {default_ver}).",
    )
    special_parser.add_argument(
        "--postal-version",
        default=default_postal_ver,
        help=f"Japan Post source version label (default: {default_postal_ver}).",
    )
    special_parser.add_argument(
        "--sources",
        required=True,
        help="Comma-separated special sources to include (e.g. 'building-floor' or 'building-floor,jigyosyo').",
    )
    special_parser.add_argument(
        "--core-dist-dir",
        default=None,
        help="Read-only core distribution directory (default: dist/<version>).",
    )
    special_parser.add_argument(
        "--out-dir",
        default=None,
        help="Sibling special output directory (default: dist/special-postcodes/<version>).",
    )
    special_parser.add_argument(
        "--jigyosyo-zip",
        default=None,
        help="Optional explicit path to jigyosyo.zip (otherwise resolved from data/special_manifest.json).",
    )
    special_parser.add_argument(
        "--jigyosyo-version",
        default=None,
        help="Optional JIGYOSYO source version label (defaults to --postal-version).",
    )
    special_parser.add_argument(
        "--use-abr",
        action="store_true",
        help="Enable optional Digital Agency ABR town position lookup.",
    )
    special_parser.add_argument(
        "--row-group-size",
        type=int,
        default=8192,
        help="GeoParquet row group size (default: 8192).",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entrypoint for jp-postal."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "export-db":
        _cmd_export_db()
        return

    munis = _parse_municipalities_arg(args.municipalities)

    if args.command == "fetch":
        _cmd_fetch(
            force=args.force,
            include_oaza=args.include_oaza,
            include_abr=args.include_abr,
            include_jigyosyo=args.include_jigyosyo,
            region=args.region,
            pref=args.pref,
            municipalities=munis,
        )
    elif args.command == "build":
        region_spec = _resolve_cli_region(
            args.region,
            args.pref,
            munis,
            default_region="tokyo23",
        )
        _cmd_build(region_spec)
    elif args.command == "all":
        fetched_spec = _cmd_fetch(
            force=args.force,
            include_oaza=args.include_oaza,
            include_abr=args.include_abr,
            region=args.region,
            pref=args.pref,
            municipalities=munis,
        )
        region_spec = fetched_spec or _resolve_cli_region(
            args.region,
            args.pref,
            munis,
            default_region="tokyo23",
        )
        _cmd_build(region_spec)
    elif args.command == "export-dist":
        region_spec = _resolve_cli_region(
            args.region,
            args.pref,
            munis,
            default_region="all_japan",
        )
        out_dir = Path(args.out_dir) if args.out_dir else (ROOT_DIR / "dist" / args.version)
        _cmd_export_dist(
            region_spec=region_spec,
            dataset_version=args.version,
            postal_version=args.postal_version,
            out_dir=out_dir,
            row_group_size=args.row_group_size,
            run_benchmark=args.benchmark_row_groups,
            enforce_quality_gate=args.enforce_quality_gate,
            emit_unmapped=args.emit_unmapped,
        )
    elif args.command == "export-special":
        region_spec = _resolve_cli_region(
            args.region,
            args.pref,
            munis,
            default_region="all_japan",
        )
        core_dist_dir = (
            Path(args.core_dist_dir) if args.core_dist_dir else (ROOT_DIR / "dist" / args.version)
        )
        out_dir = (
            Path(args.out_dir)
            if args.out_dir
            else (ROOT_DIR / "dist" / "special-postcodes" / args.version)
        )
        _cmd_export_special(
            region_spec=region_spec,
            dataset_version=args.version,
            postal_version=args.postal_version,
            sources_raw=args.sources,
            core_dist_dir=core_dist_dir,
            out_dir=out_dir,
            jigyosyo_zip=Path(args.jigyosyo_zip) if args.jigyosyo_zip else None,
            jigyosyo_version=args.jigyosyo_version,
            use_abr=args.use_abr,
            row_group_size=args.row_group_size,
        )


if __name__ == "__main__":
    main()
