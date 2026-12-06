"""Metrics aggregation, accuracy report, and deferral/unmatched audit report generation."""

from __future__ import annotations

import csv
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from jp_postal_polygons.match import CrosswalkRecord, PostalStatusRecord
from jp_postal_polygons.normalize import normalize_text

DEFERRED_STATUSES = (
    "banchi_split_deferred",
    "partial_banchi_split",
    "homonym_touri_deferred",
    "building_floor_excluded",
    "unmatched",
)

PATTERN_ORDER = (
    "banchi_range",
    "exclusion_or_other",
    "multi_postcode_collision",
    "homonym_touri",
    "building_floor",
    "unmatched",
)

PATTERN_LABELS = {
    "banchi_range": "番地範囲指定型（番地・番号範囲による分割保留）",
    "exclusion_or_other": "除外・その他型（「を除く」「その他」「以上」等）",
    "multi_postcode_collision": "1町丁字・複数郵便番号衝突型",
    "homonym_touri": "通り名・上る下る型（街路参照による空間重複・保留）",
    "building_floor": "高層ビル階層別型（面積ゼロ・対象外）",
    "unmatched": "その他未マッチ",
}

_BANCHI_RE = re.compile(
    r"(番地|番|号|[0-9０-９一二三四五六七八九十百]+[〜~\-ー−・][0-9０-９一二三四五六七八九十百]+)"
)
_EXCLUSION_KEYWORDS = ("を除く", "その他", "以上", "以降", "以下", "以外")
_CHOME_SUFFIX_RE = re.compile(r"[0-9０-９一二三四五六七八九十百〇]+丁目$")
_EXCLUDED_TIERS = {"excluded_no_name", "excluded_water_or_empty", "water_or_empty"}
_DEFERRED_BANCHI_TIERS = {
    "banchi_split_deferred",
    "banchi_split_unresolvable",
    "deferred",
    "ambiguous",
}
_HOMONYM_TIERS = {"homonym_touri_deferred"}


def classify_deferred_pattern(rec: PostalStatusRecord) -> str:
    """Classify a deferred, excluded, or unmatched PostalStatusRecord deterministically."""
    if rec.status == "building_floor_excluded":
        return "building_floor"
    if rec.status == "homonym_touri_deferred" or rec.category == "homonym_touri":
        return "homonym_touri"
    if rec.status == "unmatched":
        return "unmatched"
    if rec.category in ("normal", "chome_only"):
        return "multi_postcode_collision"
    detail = rec.paren_detail or ""
    if any(kw in detail for kw in _EXCLUSION_KEYWORDS):
        return "exclusion_or_other"
    if _BANCHI_RE.search(detail):
        return "banchi_range"
    if detail:
        return "exclusion_or_other"
    return "multi_postcode_collision"


def _strip_chome(name_norm: str) -> str:
    """Remove trailing chome designation from normalized town name."""
    return _CHOME_SUFFIX_RE.sub("", name_norm)


def _find_corresponding_estat_names(
    rec: PostalStatusRecord,
    ward_estat_names: list[tuple[str, str]],
) -> str:
    """Find matching e-Stat S_NAME entries in the same municipality for display in reports."""
    base_raw = re.sub(r"[（(].*$", "", rec.town_raw).strip()
    if not base_raw or base_raw == "以下に掲載がない場合":
        return "なし"

    base_norm = normalize_text(base_raw)
    base_root = _strip_chome(base_norm)

    matches = sorted(
        {
            s_name
            for s_name, s_name_norm in ward_estat_names
            if s_name_norm == base_norm or _strip_chome(s_name_norm) == base_root
        }
    )

    if not matches and len(base_root) >= 2:
        root_candidates: list[tuple[int, str]] = []
        for s_name, s_name_norm in ward_estat_names:
            estat_root = _strip_chome(s_name_norm)
            if len(estat_root) >= 2 and base_root.startswith(estat_root):
                root_candidates.append((len(estat_root), s_name))
        if root_candidates:
            max_len = max(length for length, _ in root_candidates)
            matches = sorted({s_name for length, s_name in root_candidates if length == max_len})

    if not matches:
        return "なし"
    if len(matches) <= 5:
        return "、".join(matches)
    return "、".join(matches[:5]) + f"（他{len(matches) - 5}件）"


def _escape_md_cell(value: str) -> str:
    """Escape pipes and newlines for clean Markdown table cells."""
    return value.replace("|", "\\|").replace("\n", " ").replace("\r", "")


def _write_examples_csv(
    deferred_rows: list[tuple[PostalStatusRecord, str]],
    out_path: Path,
) -> None:
    """Write deferred, excluded, and unmatched rows with pattern_type to UTF-8-sig CSV."""
    columns = [
        "municipality",
        "ward_name",
        "postcode",
        "town_raw",
        "category",
        "paren_detail",
        "matched_polygon_count",
        "match_tiers",
        "status",
        "pattern_type",
    ]
    with out_path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(columns)
        for rec, pattern_type in deferred_rows:
            writer.writerow(
                [
                    rec.municipality,
                    rec.ward_name,
                    rec.postcode,
                    rec.town_raw,
                    rec.category,
                    rec.paren_detail,
                    rec.matched_polygon_count,
                    rec.match_tiers,
                    rec.status,
                    pattern_type,
                ]
            )


def _write_examples_markdown(
    deferred_rows: list[tuple[PostalStatusRecord, str]],
    estat_by_ward: dict[str, list[tuple[str, str]]],
    out_path: Path,
) -> None:
    """Write Japanese summary Markdown of pattern counts and up to 10 real examples each."""
    by_pattern: dict[str, list[PostalStatusRecord]] = defaultdict(list)
    for rec, pattern in deferred_rows:
        by_pattern[pattern].append(rec)

    lines: list[str] = [
        "# 郵便番号ポリゴン生成 保留・除外・未マッチ事例レポート",
        "",
        "## パターン別件数サマリー",
        "",
        "| パターン種別 | 説明 | 件数 |",
        "|---|---|---:|",
    ]
    for pattern in PATTERN_ORDER:
        lines.append(
            f"| `{pattern}` | {PATTERN_LABELS[pattern]} | {len(by_pattern.get(pattern, []))} |"
        )
    lines.append(f"| **合計** | 保留・除外・未マッチ合計 | **{len(deferred_rows)}** |")
    lines.append("")

    for pattern in PATTERN_ORDER:
        items = by_pattern.get(pattern, [])
        lines.append(f"## {PATTERN_LABELS[pattern]}（`{pattern}`: {len(items)}件）")
        lines.append("")
        if not items:
            lines.append("該当なし（0件）。")
            lines.append("")
            continue

        lines.append(
            "| 市区町村名 | 郵便番号 | 町域名（原文） | 括弧内詳細 | ステータス | マッチ済ポリゴン数 | 同市区町村内の対応e-Stat小地域名 |"
        )
        lines.append("|---|---|---|---|---|---:|---|")
        for rec in items[:10]:
            estat_names = _find_corresponding_estat_names(
                rec, estat_by_ward.get(rec.municipality, [])
            )
            lines.append(
                "| "
                + " | ".join(
                    _escape_md_cell(val)
                    for val in (
                        rec.ward_name,
                        rec.postcode,
                        rec.town_raw,
                        rec.paren_detail or "-",
                        rec.status,
                        str(rec.matched_polygon_count),
                        estat_names,
                    )
                )
                + " |"
            )
        lines.append("")

    out_path.write_text("\n".join(lines), encoding="utf-8")


def _write_accuracy_report(metrics: dict[str, Any], out_path: Path) -> None:
    """Write Japanese accuracy & coverage summary Markdown (accuracy_report.md)."""
    overall = metrics["overall"]
    by_muni = metrics["by_municipality"]
    sv = metrics["split_voronoi"]
    geom = overall.get("geometry", {})

    lines: list[str] = [
        "# 郵便番号ポリゴン生成 精度・カバレッジレポート",
        "",
        "## 1. 全体カバレッジサマリー",
        "",
        f"- 対象市区町村数: **{len(by_muni)}**",
        f"- 郵便番号総数（ユニーク）: **{overall['postal_unique_postcodes']}**（全行数: {overall['postal_total_rows']}）",
        f"- 生成ポリゴン数: **{overall['postal_polygons_generated']}**（有効GeoJSON: {geom.get('valid_features', 0)}）",
        f"- 全体カバー率: **{overall['postal_coverage_pct']}%**",
        f"- 非ビル階層除外カバー率: **{overall['postal_non_building_coverage_pct']}%**（分母: {overall['postal_non_building_unique_postcodes']}件）",
        f"- 解決可能カバー率（高層ビル・通り名除外）: **{overall['postal_resolvable_coverage_pct']}%**（分母: {overall['postal_resolvable_unique_postcodes']}件）",
        "",
        "## 2. e-Stat 小地域マッチング Tier 内訳",
        "",
        f"- e-Stat 総小地域数: **{overall['estat_total_features']}** / 郵便番号割当済: **{overall['estat_assigned_features']}**",
        f"- 番地分割保留: **{overall['estat_banchi_split_deferred']}** / 通り名保留: **{overall['estat_homonym_touri_deferred']}** / 名称なし除外: **{overall['estat_excluded_no_name']}** / 未マッチ: **{overall['estat_unmatched']}**",
        f"- 誤 remainder リーク（未マッチ自治体内の `tier3_remainder`）: **{overall.get('remainder_leaked_features', 0)}** 小地域 / **{overall.get('remainder_leaked_municipalities', 0)}** 自治体",
        "",
        "| Match Tier | 件数 |",
        "|---|---:|",
    ]
    for tier, cnt in sorted(overall.get("estat_tier_counts", {}).items()):
        lines.append(f"| `{tier}` | {cnt} |")

    lines.extend(
        [
            "",
            "## 3. 番地分割（Plan 1: MLIT ISJ Voronoi）精度サマリー",
            "",
            "| 指標 | 値 |",
            "|---|---:|",
            f"| 対象保留フィーチャ数 | {sv['total_deferred_banchi_features']} |",
            f"| Voronoi 分割成功フィーチャ数 | {sv['resolved_features']} |",
            f"| 分割不能保留フィーチャ数（<2郵便番号等） | {sv['unresolvable_features']} |",
            f"| 生成分割ピース数 | {sv['split_pieces_generated']} |",
            f"| MLIT 街区代表点総数 | {sv['mlit_points_total']} |",
            f"| 正解ポリゴン内包点数 | {sv['mlit_points_inside_correct_polygon']} |",
            f"| MLIT 街区点内包率 | {sv['mlit_point_accuracy_pct']}% |",
            f"| 元小地域総面積 (GRS80 m²) | {sv['source_area_m2']:,.2f} |",
            f"| 分割後合計面積 (GRS80 m²) | {sv['split_area_m2']:,.2f} |",
            f"| 分割片間オーバーラップ面積 (m²) | {sv['overlap_area_m2']:.4f} |",
            f"| 元ポリゴンとの差分ギャップ (m²) | {sv['gap_vs_source_m2']:.4f} |",
            f"| 号・枝番レベル近似点数 | {sv['sub_number_approx_count']} |",
            "",
            "## 4. 保留・除外行の内訳（日本郵便データ行基準）",
            "",
            f"- マッチ済（一部番地分割含む）: **{overall['postal_matched_rows']}**（うち一部番地分割: {overall['postal_partial_banchi_split_rows']}）",
            f"- 番地分割保留: **{overall['postal_banchi_split_deferred_rows']}**",
            f"- 通り名・上る下る型保留: **{overall['postal_homonym_touri_deferred_rows']}**",
            f"- 高層ビル階層別除外: **{overall['postal_building_floor_excluded_rows']}**",
            f"- その他未マッチ: **{overall['postal_unmatched_rows']}**",
            "",
            "## 5. 市区町村別サマリー",
            "",
            "| 市区町村コード | 市区町村名 | e-Stat割当/総数 | 生成ポリゴン/ユニーク郵便番号 | 一部番地分割 | 番地保留 | 通り名保留 | ビル除外 | 未マッチ |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )

    for muni in sorted(by_muni):
        m = by_muni[muni]
        lines.append(
            f"| `{muni}` | {_escape_md_cell(m['ward_name'])} | "
            f"{m['estat_assigned']}/{m['estat_total']} | "
            f"{m['polygons_generated']}/{m['postal_unique_codes']} | "
            f"{m['partial_banchi_split']} | "
            f"{m['banchi_split_deferred']} | "
            f"{m['homonym_touri_deferred']} | "
            f"{m['building_floor_excluded']} | "
            f"{m['unmatched']} |"
        )

    lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")


def _extract_split_voronoi_section(split_metrics: dict[str, Any] | None) -> dict[str, Any]:
    """Build deterministic split_voronoi metrics sub-dictionary."""
    sm = split_metrics or {}
    return {
        "total_deferred_banchi_features": int(sm.get("total_deferred_banchi_features", 0)),
        "resolved_features": int(sm.get("resolved_features", 0)),
        "unresolvable_features": int(sm.get("unresolvable_features", 0)),
        "split_pieces_generated": int(sm.get("split_pieces_generated", 0)),
        "mlit_points_total": int(sm.get("mlit_points_total", 0)),
        "mlit_points_inside_correct_polygon": int(sm.get("mlit_points_inside_correct_polygon", 0)),
        "mlit_point_accuracy_pct": float(sm.get("mlit_point_accuracy_pct", 0.0)),
        "overlap_area_m2": float(sm.get("overlap_area_m2", 0.0)),
        "gap_vs_source_m2": float(sm.get("gap_vs_source_m2", 0.0)),
        "source_area_m2": float(sm.get("source_area_m2", 0.0)),
        "split_area_m2": float(sm.get("split_area_m2", 0.0)),
        "sub_number_approx_count": int(sm.get("sub_number_approx_count", 0)),
        "features": list(sm.get("features", [])),
    }


def generate_reports(
    crosswalk: list[CrosswalkRecord],
    postal_status: list[PostalStatusRecord],
    geom_stats: dict[str, Any],
    out_dir: Path,
    split_metrics: dict[str, Any] | None = None,
    ward_names: dict[str, str] | None = None,
    extra_resolved_codes: set[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Generate metrics.json, accuracy_report.md, banchi_split_examples.csv, and banchi_split_examples.md."""
    out_dir.mkdir(parents=True, exist_ok=True)
    ward_map = ward_names or {}

    estat_total_features = len(crosswalk)
    estat_assigned_features = 0
    estat_excluded_no_name = 0
    estat_banchi_split_deferred = 0
    estat_homonym_touri_deferred = 0
    estat_unmatched = 0
    tier_counter: Counter[str] = Counter()

    cw_by_muni: dict[str, list[CrosswalkRecord]] = defaultdict(list)
    estat_names_by_muni: dict[str, set[tuple[str, str]]] = defaultdict(set)

    for cw in crosswalk:
        cw_by_muni[cw.municipality].append(cw)
        tier_counter[cw.match_tier] += 1
        if cw.postcode:
            estat_assigned_features += 1
        elif cw.match_tier in _EXCLUDED_TIERS:
            estat_excluded_no_name += 1
        elif cw.match_tier in _HOMONYM_TIERS:
            estat_homonym_touri_deferred += 1
        elif cw.match_tier in _DEFERRED_BANCHI_TIERS:
            estat_banchi_split_deferred += 1
        else:
            estat_unmatched += 1

        if cw.s_name and cw.match_tier not in _EXCLUDED_TIERS:
            estat_names_by_muni[cw.municipality].add((cw.s_name, cw.s_name_norm))

    ps_by_muni: dict[str, list[PostalStatusRecord]] = defaultdict(list)
    for ps in postal_status:
        ps_by_muni[ps.municipality].append(ps)

    split_resolved_codes: set[tuple[str, str]] = {
        (str(pair[0]), str(pair[1])) for pair in (split_metrics or {}).get("resolved_postcodes", [])
    } | {(str(pair[0]), str(pair[1])) for pair in (extra_resolved_codes or set())}

    leaked_munis = {
        ps.municipality
        for ps in postal_status
        if ps.status == "unmatched"
        and ps.category not in ("building_floor", "remainder", "homonym_touri")
    }
    remainder_leaked_features = sum(
        1
        for cw in crosswalk
        if cw.match_tier == "tier3_remainder" and cw.municipality in leaked_munis
    )
    remainder_leaked_municipalities = len(
        {
            cw.municipality
            for cw in crosswalk
            if cw.match_tier == "tier3_remainder" and cw.municipality in leaked_munis
        }
    )
    quarantined_remainder_features = sum(
        1 for cw in crosswalk if cw.match_tier == "unresolved_remainder"
    )
    quarantined_remainder_municipalities = len(
        {cw.municipality for cw in crosswalk if cw.match_tier == "unresolved_remainder"}
    )

    all_postal_codes = {(ps.municipality, ps.postcode) for ps in postal_status}
    generated_codes = {
        (cw.municipality, cw.postcode) for cw in crosswalk if cw.postcode
    } | split_resolved_codes
    non_building_codes = {
        (ps.municipality, ps.postcode)
        for ps in postal_status
        if ps.status != "building_floor_excluded"
    }
    resolvable_codes = {
        (ps.municipality, ps.postcode)
        for ps in postal_status
        if ps.status not in ("building_floor_excluded", "homonym_touri_deferred")
    }

    postal_total_rows = len(postal_status)
    postal_unique_postcodes = len(all_postal_codes)
    postal_polygons_generated = len(generated_codes)
    postal_matched_rows = sum(
        1 for ps in postal_status if ps.status in ("matched", "partial_banchi_split")
    )
    postal_partial_banchi_split_rows = sum(
        1 for ps in postal_status if ps.status == "partial_banchi_split"
    )
    postal_banchi_split_deferred_rows = sum(
        1 for ps in postal_status if ps.status == "banchi_split_deferred"
    )
    postal_homonym_touri_deferred_rows = sum(
        1 for ps in postal_status if ps.status == "homonym_touri_deferred"
    )
    postal_building_floor_excluded_rows = sum(
        1 for ps in postal_status if ps.status == "building_floor_excluded"
    )
    postal_unmatched_rows = sum(1 for ps in postal_status if ps.status == "unmatched")

    postal_coverage_pct = (
        round(postal_polygons_generated / postal_unique_postcodes * 100, 2)
        if postal_unique_postcodes
        else 0.0
    )
    non_building_unique = len(non_building_codes)
    postal_non_building_coverage_pct = (
        round(len(generated_codes & non_building_codes) / non_building_unique * 100, 2)
        if non_building_unique
        else 0.0
    )
    resolvable_unique = len(resolvable_codes)
    postal_resolvable_coverage_pct = (
        round(len(generated_codes & resolvable_codes) / resolvable_unique * 100, 2)
        if resolvable_unique
        else 0.0
    )

    final_geom_stats = (
        dict(split_metrics["merged_areas_geometry"])
        if split_metrics and split_metrics.get("merged_areas_geometry")
        else dict(geom_stats)
    )

    by_municipality: dict[str, dict[str, Any]] = {}
    all_munis = sorted(set(cw_by_muni.keys()) | set(ps_by_muni.keys()))
    for municipality in all_munis:
        muni_cw = cw_by_muni.get(municipality, [])
        muni_ps = ps_by_muni.get(municipality, [])
        ward_name = (
            (muni_cw[0].ward_name if muni_cw else "")
            or (muni_ps[0].ward_name if muni_ps else "")
            or ward_map.get(municipality, "")
        )
        muni_generated_codes = {cw.postcode for cw in muni_cw if cw.postcode} | {
            pc for m, pc in split_resolved_codes if m == municipality
        }
        muni_unique_codes = {ps.postcode for ps in muni_ps}

        by_municipality[municipality] = {
            "ward_name": ward_name,
            "estat_total": len(muni_cw),
            "estat_assigned": sum(1 for cw in muni_cw if cw.postcode),
            "postal_unique_codes": len(muni_unique_codes),
            "polygons_generated": len(muni_generated_codes),
            "partial_banchi_split": sum(1 for ps in muni_ps if ps.status == "partial_banchi_split"),
            "banchi_split_deferred": sum(
                1 for ps in muni_ps if ps.status == "banchi_split_deferred"
            ),
            "homonym_touri_deferred": sum(
                1 for ps in muni_ps if ps.status == "homonym_touri_deferred"
            ),
            "building_floor_excluded": sum(
                1 for ps in muni_ps if ps.status == "building_floor_excluded"
            ),
            "unmatched": sum(1 for ps in muni_ps if ps.status == "unmatched"),
        }

    split_voronoi_section = _extract_split_voronoi_section(split_metrics)

    metrics: dict[str, Any] = {
        "overall": {
            "estat_total_features": estat_total_features,
            "estat_assigned_features": estat_assigned_features,
            "estat_excluded_no_name": estat_excluded_no_name,
            "estat_banchi_split_deferred": estat_banchi_split_deferred,
            "estat_homonym_touri_deferred": estat_homonym_touri_deferred,
            "estat_unmatched": estat_unmatched,
            "estat_tier_counts": {k: tier_counter[k] for k in sorted(tier_counter)},
            "postal_total_rows": postal_total_rows,
            "postal_unique_postcodes": postal_unique_postcodes,
            "postal_polygons_generated": postal_polygons_generated,
            "postal_matched_rows": postal_matched_rows,
            "postal_partial_banchi_split_rows": postal_partial_banchi_split_rows,
            "postal_banchi_split_deferred_rows": postal_banchi_split_deferred_rows,
            "postal_homonym_touri_deferred_rows": postal_homonym_touri_deferred_rows,
            "postal_building_floor_excluded_rows": postal_building_floor_excluded_rows,
            "postal_unmatched_rows": postal_unmatched_rows,
            "postal_coverage_pct": postal_coverage_pct,
            "postal_non_building_unique_postcodes": non_building_unique,
            "postal_non_building_coverage_pct": postal_non_building_coverage_pct,
            "postal_resolvable_unique_postcodes": resolvable_unique,
            "postal_resolvable_coverage_pct": postal_resolvable_coverage_pct,
            "remainder_leaked_features": remainder_leaked_features,
            "remainder_leaked_municipalities": remainder_leaked_municipalities,
            "quarantined_remainder_features": quarantined_remainder_features,
            "quarantined_remainder_municipalities": quarantined_remainder_municipalities,
            "geometry": final_geom_stats,
        },
        "by_municipality": by_municipality,
        "split_voronoi": split_voronoi_section,
    }

    (out_dir / "metrics.json").write_text(
        json.dumps(metrics, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    _write_accuracy_report(metrics, out_dir / "accuracy_report.md")

    sorted_deferred = sorted(
        (ps for ps in postal_status if ps.status in DEFERRED_STATUSES),
        key=lambda r: (r.municipality, r.postcode, r.town_raw),
    )
    classified_deferred = [(rec, classify_deferred_pattern(rec)) for rec in sorted_deferred]

    _write_examples_csv(classified_deferred, out_dir / "banchi_split_examples.csv")
    estat_sorted_by_muni = {muni: sorted(names) for muni, names in estat_names_by_muni.items()}
    _write_examples_markdown(
        classified_deferred,
        estat_sorted_by_muni,
        out_dir / "banchi_split_examples.md",
    )

    return metrics
