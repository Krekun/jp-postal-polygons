"""Run nationwide pipeline across all 47 prefectures and audit unmapped postcodes (schema v2)."""

from __future__ import annotations

import csv
import io
import json
import re
import tempfile
import time
import zipfile
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from shapely import STRtree
from shapely.geometry import Point, shape
from shapely.geometry.base import BaseGeometry

from jp_postal_polygons.cli import _run_region_pipeline
from jp_postal_polygons.config import (
    AUDIT_REJECTED_PATH,
    RAW_DIR,
    ROOT_DIR,
    SourcesConfig,
    resolve_region,
)
from jp_postal_polygons.crosswalk import (
    MunicipalityCrosswalk,
    load_municipality_crosswalk,
    resolve_mlit_ward_municipality,
)
from jp_postal_polygons.match import CrosswalkRecord, PostalStatusRecord
from jp_postal_polygons.normalize import ParsedPostalRow, normalize_text
from jp_postal_polygons.population import build_census_allocation
from jp_postal_polygons.spatial_oaza import _resolve_muni_oaza_points
from jp_postal_polygons.split_banchi import (
    _coerce_crosswalk,
    _load_mlit_oaza_points,
    _OazaPoint,
)

_NUMERIC_KU_RE = re.compile(r"^[0-9０-９一二三四五六七八九十〇]+区$")
_NUMERIC_PAREN_RE = re.compile(
    r"^[0-9０-９一二三四五六七八九十百〇~〜～\-−‐、・,番地号のみ以上以下以降以外その他\s()（）]+$"
)
_NOTE_RE = re.compile(r"(の次に番地がくる場合|以下に掲載がない場合|一円)$")
_GENERIC_TOK = frozenset({"その他", "以下", "以上", "番地", "全域", "地区", "丁目", "大字"})

PREF_NAMES: dict[str, str] = {
    "01": "北海道",
    "02": "青森県",
    "03": "岩手県",
    "04": "宮城県",
    "05": "秋田県",
    "06": "山形県",
    "07": "福島県",
    "08": "茨城県",
    "09": "栃木県",
    "10": "群馬県",
    "11": "埼玉県",
    "12": "千葉県",
    "13": "東京都",
    "14": "神奈川県",
    "15": "新潟県",
    "16": "富山県",
    "17": "石川県",
    "18": "福井県",
    "19": "山梨県",
    "20": "長野県",
    "21": "岐阜県",
    "22": "静岡県",
    "23": "愛知県",
    "24": "三重県",
    "25": "滋賀県",
    "26": "京都府",
    "27": "大阪府",
    "28": "兵庫県",
    "29": "奈良県",
    "30": "和歌山県",
    "31": "鳥取県",
    "32": "島根県",
    "33": "岡山県",
    "34": "広島県",
    "35": "山口県",
    "36": "徳島県",
    "37": "香川県",
    "38": "愛媛県",
    "39": "高知県",
    "40": "福岡県",
    "41": "佐賀県",
    "42": "長崎県",
    "43": "熊本県",
    "44": "大分県",
    "45": "宮崎県",
    "46": "鹿児島県",
    "47": "沖縄県",
}

CATEGORY_SPECS: list[dict[str, Any]] = [
    {
        "key": "planned",
        "label": "今後対応予定（個別調査・対応表の追記）",
        "description": (
            "対応しそうな国勢調査の区域が見つかっており、自治体の資料を調べて"
            "個別対応表に追記すれば地図にできる見込みのもの。"
        ),
        "badge": "warn",
        "in_table": True,
        "reasons": [
            ("name_candidate", "同じ名前に近い未割当の区域がある"),
            ("paren_candidate", "括弧内の地名と同名の区域がある"),
            ("district_unit", "区単位（一九区など）の区域で収録"),
        ],
    },
    {
        "key": "source_limit",
        "label": "元データの制約（境界・位置情報が足りない）",
        "description": (
            "国勢調査の地図に該当する町域がない、または1つの区域に複数の郵便番号が重なる、"
            "番地ごとの位置データが足りないなど、元データだけでは境界を引けないもの。"
        ),
        "badge": "neutral",
        "in_table": True,
        "reasons": [
            ("single_parent", "1つの親の区域に複数の番号が重なる"),
            ("no_counterpart", "対応する町域が国勢調査に見つからない"),
            ("paren_no_boundary", "括弧内の地名に対応する境界がない"),
            ("no_split_points", "番地・範囲を切り分ける位置データが足りない"),
        ],
    },
    {
        "key": "kyoto_street",
        "label": "元データの制約（京都の通り名型住所）",
        "description": (
            "「○○通△△上る」のように道路沿いに複数の番号が並ぶ住所で、面では区切れないもの。"
            "地図では点線の保留エリアとして表示。"
        ),
        "badge": "neutral",
        "in_table": True,
        "reasons": [
            ("kyoto_street", "「通り＋上る・下る」型で面に分けられない"),
        ],
    },
    {
        "key": "building_floor",
        "label": "地図の対象外（高層ビルの階ごとの番号）",
        "description": (
            "階ごとに郵便番号が違う超高層ビルなど、平面の地図では表せないもの。"
            "地図化率の計算から除外済み。"
        ),
        "badge": "neutral",
        "in_table": False,
        "reasons": [
            ("building_floor", "高層ビルの階ごとの郵便番号（2D地図の対象外）"),
        ],
    },
]

_REL_ORDER = {"EXACT": 0, "PARENT_OF_E": 1, "CHILD_OF_E": 2}
_ASSIGNED_KEEP_TIERS = frozenset(
    {"tier3_remainder", "unresolved_remainder", "unmatched", "banchi_split_deferred"}
)
AUDIT_REJECTED_COLUMNS: tuple[str, ...] = (
    "municipality",
    "postcode",
    "town_raw",
    "target_category",
    "target_reason",
    "hint",
    "verdict_ref",
    "estat_year",
    "mlit_isj_version",
    "mlit_oaza_isj_version",
    "notes",
)
_VALID_SOURCE_LIMIT_REASONS: frozenset[str] = frozenset(
    r_key
    for spec in CATEGORY_SPECS
    if spec["key"] == "source_limit"
    for r_key, _ in spec["reasons"]
)
AuditRejectedKey = tuple[str, str, str]


@dataclass(frozen=True)
class AuditRejectedEntry:
    """Machine-readable audit ledger row for previously rejected planned candidates (Rule A-5)."""

    municipality: str
    postcode: str
    town_raw: str
    target_category: str
    target_reason: str
    hint: str
    verdict_ref: str
    estat_year: str
    mlit_isj_version: str
    mlit_oaza_isj_version: str
    notes: str = ""

    @property
    def key(self) -> AuditRejectedKey:
        """Return exact lookup key (municipality, postcode, town_raw)."""
        return (self.municipality, self.postcode, self.town_raw)


def load_audit_rejected(
    path: Path = AUDIT_REJECTED_PATH,
) -> dict[AuditRejectedKey, AuditRejectedEntry]:
    """Load and validate config/audit/rejected.csv preserving leading zeros on codes.

    例: docs/audit/planned-144-verdict.md で一次データ・空間監査により却下確定済みの
    8自治体17行（01206 阿寒町雄別横山, 01428 馬追, 01648 止若内, 03366 川尻40・41地割,
    15210 赤谷/室島/高倉/小脇, 23215 青塚, 42212 大島町中央地区, 44204 日田市7町）を
    機械可読に保持し、最終分類段階でのみ planned -> source_limit へ振り替える。
    """
    if not path.is_file():
        raise FileNotFoundError(f"Audit rejected ledger not found: {path}")

    entries: dict[AuditRejectedKey, AuditRejectedEntry] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        header = tuple(reader.fieldnames or ())
        if header != AUDIT_REJECTED_COLUMNS:
            raise ValueError(
                f"Invalid header in {path}: expected {AUDIT_REJECTED_COLUMNS}, got {header}"
            )
        for line_no, raw in enumerate(reader, start=2):
            muni = (raw.get("municipality") or "").strip()
            if not muni or muni.startswith("#"):
                continue
            postcode = (raw.get("postcode") or "").strip()
            town_raw = (raw.get("town_raw") or "").strip()
            target_category = (raw.get("target_category") or "").strip()
            target_reason = (raw.get("target_reason") or "").strip()
            hint = (raw.get("hint") or "").strip()
            verdict_ref = (raw.get("verdict_ref") or "").strip()
            estat_year = (raw.get("estat_year") or "").strip()
            mlit_isj_version = (raw.get("mlit_isj_version") or "").strip()
            mlit_oaza_isj_version = (raw.get("mlit_oaza_isj_version") or "").strip()
            notes = (raw.get("notes") or "").strip()

            if not (muni.isascii() and muni.isdigit() and len(muni) == 5):
                raise ValueError(f"{path}:{line_no}: invalid municipality code {muni!r}")
            if not (postcode.isascii() and postcode.isdigit() and len(postcode) == 7):
                raise ValueError(f"{path}:{line_no}: invalid postcode {postcode!r}")
            if not town_raw:
                raise ValueError(f"{path}:{line_no}: empty town_raw")
            if target_category != "source_limit":
                raise ValueError(
                    f"{path}:{line_no}: target_category must be 'source_limit', got {target_category!r}"
                )
            if target_reason not in _VALID_SOURCE_LIMIT_REASONS:
                raise ValueError(
                    f"{path}:{line_no}: invalid target_reason {target_reason!r} "
                    f"(allowed: {sorted(_VALID_SOURCE_LIMIT_REASONS)})"
                )
            if not hint:
                raise ValueError(f"{path}:{line_no}: empty hint")
            if not verdict_ref:
                raise ValueError(f"{path}:{line_no}: empty verdict_ref")
            if not (estat_year and mlit_isj_version and mlit_oaza_isj_version):
                raise ValueError(f"{path}:{line_no}: missing source data version metadata")

            entry = AuditRejectedEntry(
                municipality=muni,
                postcode=postcode,
                town_raw=town_raw,
                target_category=target_category,
                target_reason=target_reason,
                hint=hint,
                verdict_ref=verdict_ref,
                estat_year=estat_year,
                mlit_isj_version=mlit_isj_version,
                mlit_oaza_isj_version=mlit_oaza_isj_version,
                notes=notes,
            )
            if entry.key in entries:
                raise ValueError(f"{path}:{line_no}: duplicate rejected key {entry.key!r}")
            entries[entry.key] = entry
    return entries


def apply_audit_rejected_override(
    cat: str,
    reason: str,
    hint: str,
    cand: list[str],
    share: int,
    *,
    municipality: str,
    postcode: str,
    town_raw: str,
    rejected_map: Mapping[AuditRejectedKey, AuditRejectedEntry],
) -> tuple[str, str, str, list[str], int, bool]:
    """Reclassify a final-stage 'planned' row to 'source_limit' if present in rejected_map.

    事前除外や行スキップは行わず、競合・空間評価を通常通り実行した結果が ``planned`` であり、
    かつ ``(municipality, postcode, town_raw)`` が既却下台帳に完全一致した場合のみ振り替える。
    """
    if cat != "planned":
        return cat, reason, hint, cand, share, False
    entry = rejected_map.get((municipality, postcode, town_raw))
    if entry is None:
        return cat, reason, hint, cand, share, False
    if entry.target_reason == "single_parent":
        return (
            entry.target_category,
            entry.target_reason,
            entry.hint,
            cand[:3],
            max(share, 2),
            True,
        )
    return entry.target_category, entry.target_reason, entry.hint, [], 0, True


def find_unused_audit_rejected_keys(
    matched_keys: Iterable[AuditRejectedKey],
    rejected_map: Mapping[AuditRejectedKey, AuditRejectedEntry],
) -> list[AuditRejectedKey]:
    """Return sorted keys present in rejected_map that did not match any planned row."""
    matched_set = set(matched_keys)
    return sorted(k for k in rejected_map if k not in matched_set)


def _core(text: str) -> str:
    """Normalize a town/oaza name and strip generic administrative affixes."""
    n = normalize_text(text)
    n = re.sub(r"^(?:大字|字)", "", n)
    n = re.sub(r"[甲乙丙丁]$", "", n)
    if len(n) > 2:
        n = re.sub(r"[町村]$", "", n)
    return n


def _parts_structured(s_name: str) -> tuple[list[str], list[str], list[str]]:
    """Split an e-Stat name into (full_parts, head_parts, tail_parts) around the first 字.

    例:
    - 35201 下関市「豊北町大字神田上」vs「神田」、04202 石巻市「門脇字明神」vs「明神南」:
      `tail_parts`（字の後ろ）は完全一致（EXACT）のみ許可する。
    - 04321 大河原町「大谷字荒屋敷後」vs「大谷地」:
      `head_parts`（字の前）に対し異なる長い町名（CHILD_OF_E: 大谷地が 大谷 で始まる）を
      誤マッチさせないため、`head_parts` は EXACT / PARENT_OF_E のみ許可する。
    """
    n = normalize_text(s_name)
    full = [_core(n)] if len(_core(n)) >= 2 else []
    head_parts: list[str] = []
    tail_parts: list[str] = []
    if "字" in n[1:]:
        head, tail = n.split("字", 1)
        hc = _core(head)
        tc = _core(tail)
        if len(hc) >= 2 and hc not in full:
            head_parts.append(hc)
        if len(tc) >= 2 and tc not in full and tc not in head_parts:
            tail_parts.append(tc)
    return full, head_parts, tail_parts


def _parts(s_name: str) -> set[str]:
    """Extract comparable core parts (full and split around the first 字) of an e-Stat name."""
    full, head_parts, tail_parts = _parts_structured(s_name)
    return set(full) | set(head_parts) | set(tail_parts)


def _rel(town: str, s_name: str) -> str | None:
    """Return relation type between postal token and e-Stat name, or None."""
    tc = _core(town)
    if len(tc) < 2:
        return None
    full, head_parts, tail_parts = _parts_structured(s_name)
    best: str | None = None
    for p in full:
        if p == tc:
            return "EXACT"
        if p.startswith(tc):
            best = best or "PARENT_OF_E"
        elif tc.startswith(p):
            best = best or "CHILD_OF_E"
    for p in head_parts:
        if p == tc:
            return "EXACT"
        if p.startswith(tc):
            best = best or "PARENT_OF_E"
    for p in tail_parts:
        if p == tc:
            return "EXACT"
    return best


def _dedup_preserve(values: list[str]) -> list[str]:
    """Deduplicate strings while preserving insertion order."""
    seen: set[str] = set()
    out: list[str] = []
    for v in values:
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out


def _is_catchall_paren(paren_detail: str | None) -> bool:
    """Return True if paren_detail only represents 'その他' or numeric banchi ranges."""
    detail = (paren_detail or "").strip()
    if not detail:
        return True
    toks = [
        x.strip()
        for x in re.split(r"[、，,・]", detail)
        if x.strip() and not _NUMERIC_PAREN_RE.match(x.strip()) and x.strip() not in _GENERIC_TOK
    ]
    return len(toks) == 0


def _load_mlit_20a_town_centroids(
    mlit_zip_path: Path,
    target_munis: set[str],
    wards: dict[str, str],
    muni_crosswalk: MunicipalityCrosswalk | list[Any] | tuple[Any, ...] | None,
) -> list[tuple[_OazaPoint, str]]:
    """Load 4-decimal (~11m) deduplicated MLIT 20.0a points per (muni, oaza, koaza).

    例: 05204 大館市「御坂町」内の「美園町」(3件)、12221 八千代市「村上団地」内の「上高野」(2件)、
    45201 宮崎市「大字恒久北/東」内の「古城町」「南町三丁目」のように、町全体で平均重心化すると
    消えてしまう境界近傍の他郵便番号混在を正確に検出するため、約11m格子(小数4桁)で重複除去した
    街区代表点をそのまま返す。
    """
    if not mlit_zip_path.is_file() or not target_munis:
        return []
    cw_obj = _coerce_crosswalk(muni_crosswalk)
    ward_to_code = {name: code for code, name in wards.items() if name}
    seen_grid: set[tuple[str, str, str, float, float]] = set()
    out: list[tuple[_OazaPoint, str]] = []

    with zipfile.ZipFile(mlit_zip_path, "r") as zf:
        for csv_name in sorted(n for n in zf.namelist() if n.lower().endswith(".csv")):
            with zf.open(csv_name, "r") as fh:
                reader = csv.DictReader(
                    io.TextIOWrapper(fh, encoding="cp932", errors="replace", newline="")
                )
                for row in reader:
                    oaza_raw = (row.get("大字・丁目名") or row.get("大字町丁目名") or "").strip()
                    oaza_norm = normalize_text(oaza_raw)
                    if not oaza_norm:
                        continue
                    ward_name_raw = (row.get("市区町村名") or "").strip()
                    muni = ward_to_code.get(ward_name_raw, "")
                    if not muni and cw_obj is not None and cw_obj.rules and ward_name_raw:
                        muni = (
                            resolve_mlit_ward_municipality(
                                ward_name_raw, oaza_norm, cw_obj, ward_to_code
                            )
                            or ""
                        )
                    if not muni or muni not in target_munis:
                        continue
                    lon_raw = (row.get("経度") or "").strip()
                    lat_raw = (row.get("緯度") or "").strip()
                    if not lon_raw or not lat_raw:
                        continue
                    lon = round(float(lon_raw), 4)
                    lat = round(float(lat_raw), 4)
                    koaza_raw = (row.get("小字・通称名") or "").strip()
                    koaza_norm = normalize_text(koaza_raw)
                    gkey = (muni, oaza_norm, koaza_norm, lon, lat)
                    if gkey in seen_grid:
                        continue
                    seen_grid.add(gkey)
                    combined = (
                        normalize_text(f"{oaza_norm}{koaza_norm}") if koaza_norm else oaza_norm
                    )
                    pt = _OazaPoint(
                        municipality=muni,
                        town_raw=f"{oaza_norm}{koaza_norm}",
                        town_norm=combined,
                        lon=lon,
                        lat=lat,
                    )
                    out.append((pt, oaza_norm))
    out.sort(key=lambda item: (item[0].municipality, item[0].town_norm, item[0].lon, item[0].lat))
    return out


def _compute_spatial_poly_postcodes(
    target_munis: set[str],
    crosswalk: list[CrosswalkRecord],
    geometries: dict[tuple[str, int], BaseGeometry],
    postal_rows: list[ParsedPostalRow],
    wards: dict[str, str],
    sources: SourcesConfig,
) -> tuple[dict[tuple[str, str], set[str]], dict[tuple[str, int], set[str]]]:
    """Map unmapped s_name_norm and feature rows to resolved MLIT 19.0b/20.0a postcodes inside them."""
    if not target_munis:
        return {}, {}
    muni_cw = load_municipality_crosswalk()
    pref_codes = sorted({m[:2] for m in target_munis})

    pts_19b_by_muni: dict[str, list[_OazaPoint]] = defaultdict(list)
    pts_20a_by_muni: dict[str, list[tuple[_OazaPoint, str]]] = defaultdict(list)
    for pref in pref_codes:
        oaza_zip = (
            RAW_DIR
            / sources.mlit_oaza_isj_raw_subdir
            / f"{pref}000-{sources.mlit_oaza_isj_version}.zip"
        )
        if oaza_zip.is_file():
            for m, lst in _load_mlit_oaza_points(oaza_zip, target_munis, wards, muni_cw).items():
                pts_19b_by_muni[m].extend(lst)
        isj_zip = (
            RAW_DIR / sources.mlit_isj_raw_subdir / f"{pref}000-{sources.mlit_isj_version}.zip"
        )
        if isj_zip.is_file():
            for pt, oaza_norm in _load_mlit_20a_town_centroids(
                isj_zip, target_munis, wards, muni_cw
            ):
                pts_20a_by_muni[pt.municipality].append((pt, oaza_norm))

    rows_by_muni: dict[str, list[ParsedPostalRow]] = defaultdict(list)
    for pr in postal_rows:
        if pr.municipality in target_munis:
            rows_by_muni[pr.municipality].append(pr)

    trees_by_muni: dict[str, tuple[STRtree, list[str]]] = {}
    for m in target_munis:
        resolved = _resolve_muni_oaza_points(
            pts_19b_by_muni.get(m, []),
            rows_by_muni.get(m, []),
            pts_20a_by_muni.get(m, []),
        )
        if resolved:
            geom_pts = [Point(pt.lon, pt.lat) for pt, _ in resolved]
            pt_pcs = [pc for _, pc in resolved]
            trees_by_muni[m] = (STRtree(geom_pts), pt_pcs)

    pcs_by_sname: dict[tuple[str, str], set[str]] = defaultdict(set)
    pcs_by_feat: dict[tuple[str, int], set[str]] = defaultdict(set)
    for cw in crosswalk:
        m = cw.municipality
        if m not in trees_by_muni:
            continue
        is_ku = bool(_NUMERIC_KU_RE.match(cw.s_name_norm))
        if (
            cw.match_tier not in ("tier3_remainder", "unresolved_remainder", "unmatched")
            and not is_ku
        ):
            continue
        geom = geometries.get((m, cw.source_row))
        if geom is None or geom.is_empty:
            continue
        tree, pt_pcs = trees_by_muni[m]
        cand_indices = tree.query(geom, predicate="contains")
        for idx in cand_indices:
            pc = pt_pcs[int(idx)]
            pcs_by_feat[(m, cw.source_row)].add(pc)
            if cw.s_name_norm:
                pcs_by_sname[(m, cw.s_name_norm)].add(pc)
    return dict(pcs_by_sname), dict(pcs_by_feat)


def _classify_banchi_deferred(
    postcode: str,
    town_raw: str,
    paren_detail: str | None,
    polys: list[tuple[str, str]],
    assigned_snames: set[str] | None = None,
    non_catchall_claim: dict[int, set[str]] | None = None,
    catchall_siblings_by_base: dict[str, set[str]] | None = None,
    poly_contained_pcs: dict[str, set[str]] | None = None,
) -> tuple[str, str, str, list[str], int]:
    """Classify a banchi_split_deferred row into planned/source_limit with hint, candidates, and share.

    例:
    - 06202 山形県米沢市「大沢（大沢、笠松）」は親ポリゴン「大字大沢」を「大沢（その他）」と共有するため single_parent。
    - 39387 高知県仁淀川町「用居甲（出丸…）」は「用居」を「用居乙（瓜生野…）」と共有するため single_parent。
    - 12221 千葉県八千代市「村上（村上団地）」は「村上団地」内に「上高野 (2760022)」の20a点を含むため paren_no_boundary。
    """
    assigned = assigned_snames or set()
    nc_claim = non_catchall_claim or {}
    ca_sibs = catchall_siblings_by_base or {}
    contained_map = poly_contained_pcs or {}

    t_base = re.sub(r"[（(].*$", "", town_raw).strip()
    t_base_core = _core(t_base)

    toks = [
        x.strip()
        for x in re.split(r"[、，,・]", paren_detail or "")
        if x.strip() and not _NUMERIC_PAREN_RE.match(x.strip()) and x.strip() not in _GENERIC_TOK
    ]
    raw_hits: list[tuple[int, str, str, str]] = []
    for tk in toks:
        for pi, (s_raw, _) in enumerate(polys):
            r = _rel(tk, s_raw)
            if r in ("EXACT", "PARENT_OF_E"):
                raw_hits.append((pi, tk, s_raw, r))

    if raw_hits:
        safe_hits: list[tuple[int, str, str, str]] = []
        max_share = 0
        contaminated_reasons: list[str] = []
        for pi, tk, s_raw, r in raw_hits:
            s_norm = polys[pi][1]
            if s_norm in assigned:
                contaminated_reasons.append(f"既割当の同名区域「{s_raw}」と競合")
                continue
            foreign_pcs = contained_map.get(s_norm, set()) - {postcode}
            if foreign_pcs:
                contaminated_reasons.append(f"区域「{s_raw}」に別郵便番号の地点が混在")
                continue
            # Check competing sibling postcodes (non-catchall claims + catch-all siblings sharing the same parent polygon)
            peers = set(nc_claim.get(pi, set()))
            if _core(tk) == t_base_core or _core(s_raw) == t_base_core:
                peers |= ca_sibs.get(t_base_core, set())
            if len(peers - {postcode}) >= 1:
                max_share = max(max_share, len(peers | {postcode}))
                continue
            safe_hits.append((pi, tk, s_raw, r))

        if safe_hits:
            safe_hits.sort(key=lambda item: _REL_ORDER[item[3]])
            _, best_tok, best_poly, _ = safe_hits[0]
            cand = _dedup_preserve([s_raw for _, _, s_raw, _ in safe_hits])
            hint = f"括弧内「{best_tok}」と同名の区域「{best_poly}」あり"
            return "planned", "paren_candidate", hint, cand, 0

        if max_share >= 2:
            raw_hits.sort(key=lambda item: _REL_ORDER[item[3]])
            cand = _dedup_preserve([s_raw for _, _, s_raw, _ in raw_hits])[:3]
            return (
                "source_limit",
                "single_parent",
                f"区域「{cand[0]}」を{max_share}件の郵便番号が共有（細かい境界なし）",
                cand,
                max_share,
            )

        tok_str = "・".join(toks[:3]) + ("等" if len(toks) > 3 else "")
        reason_detail = (
            contaminated_reasons[0]
            if contaminated_reasons
            else f"括弧内「{tok_str}」に単独対応する境界なし"
        )
        return "source_limit", "paren_no_boundary", reason_detail, [], 0

    if toks:
        tok_str = "・".join(toks[:3]) + ("等" if len(toks) > 3 else "")
        hint = f"括弧内「{tok_str}」に対応する区域・位置データなし"
        return "source_limit", "paren_no_boundary", hint, [], 0

    if not (paren_detail or "").strip():
        return (
            "source_limit",
            "no_split_points",
            "同じ町名が複数の郵便番号に分かれているが、この範囲を切り分ける位置データが足りない",
            [],
            0,
        )

    return (
        "source_limit",
        "no_split_points",
        "番地・範囲ごとに境界を引く位置データが足りない",
        [],
        0,
    )


def _classify_unmatched_row(
    pref_code: str,
    postcode: str,
    town_raw: str,
    polys: list[tuple[str, str]],
    rels: list[tuple[int, str]],
    all_claim: dict[int, set[str]],
    assigned_snames: set[str],
    contained_map: dict[str, set[str]],
    ku_mode: bool,
    ku_feats: list[tuple[str, bool, set[str]]],
    n_free: int,
) -> tuple[str, str, str, list[str], int]:
    """Classify one unmatched normal/chome_only postal row into planned or source_limit.

    Applies deterministic guards (Rules A-1, A-3, A-4):
    - Excludes s_name_norm values already assigned to another postcode (e.g., 45206 日知屋本郷畑浦).
    - Excludes polygons claimed by multiple real-address postcodes across the municipality
      (e.g., 41204 多久市 東多久町 vs 東多久町納所, 01664 標茶町 塘路原野 vs 塘路).
    - Excludes polygons spatially containing MLIT 19.0b/20.0a points of another postcode
      (e.g., 01637 芽室町 北伏古, 05204 大館市 御坂町, 15210 十日町市 赤谷癸).
    - For Hokkaido numeric-ku mode (01428 長沼町, 01458 東川町), requires clean MLIT point
      support inside an unmapped ○区 polygon instead of emitting candidate-less district_unit.
    """
    unique_hits: list[tuple[int, str]] = []
    max_share_seen = 0
    for pi, r in rels:
        s_norm = polys[pi][1]
        if s_norm in assigned_snames:
            max_share_seen = max(max_share_seen, 2)
            continue
        foreign_pcs = contained_map.get(s_norm, set()) - {postcode}
        if foreign_pcs:
            max_share_seen = max(max_share_seen, 1 + len(foreign_pcs))
            continue
        claims = all_claim.get(pi, set())
        if len(claims - {postcode}) >= 1:
            max_share_seen = max(max_share_seen, len(claims | {postcode}))
            continue
        unique_hits.append((pi, r))

    if rels and unique_hits:
        unique_hits.sort(key=lambda pr: _REL_ORDER[pr[1]])
        cand = _dedup_preserve([polys[pi][0] for pi, _ in unique_hits])
        hint = "候補: " + "、".join(cand[:3]) + (" ほか" if len(cand) > 3 else "")
        return "planned", "name_candidate", hint, cand, 0

    if rels and max_share_seen >= 2:
        sorted_rl = sorted(
            rels,
            key=lambda pr: (-len(all_claim.get(pr[0], set())), _REL_ORDER[pr[1]]),
        )
        best_pi, _ = sorted_rl[0]
        share = max(
            max_share_seen,
            max(len(all_claim.get(pi, set())) for pi, _ in rels),
        )
        best_poly = polys[best_pi][0]
        cand = _dedup_preserve([polys[pi][0] for pi, _ in sorted_rl])[:3]
        hint = f"区域「{best_poly}」1つを{share}件の郵便番号が共有（細かい境界なし）"
        return "source_limit", "single_parent", hint, cand, share

    if ku_mode and pref_code == "01":
        clean_ku_names = [
            s_name for s_name, is_unmapped, pcs in ku_feats if is_unmapped and pcs == {postcode}
        ]
        mixed_ku = [
            (s_name, len(pcs)) for s_name, _, pcs in ku_feats if postcode in pcs and len(pcs) >= 2
        ]
        if clean_ku_names:
            cand = _dedup_preserve(clean_ku_names)
            hint = "候補区: " + "、".join(cand[:3]) + (" ほか" if len(cand) > 3 else "")
            return "planned", "district_unit", hint, cand, 0
        if mixed_ku:
            mixed_ku.sort(key=lambda x: -x[1])
            share = max(x[1] for x in mixed_ku)
            cand = _dedup_preserve([x[0] for x in mixed_ku])[:3]
            hint = f"行政区「{cand[0]}」内に{share}件の郵便番号が混在（境界分離不能）"
            return "source_limit", "single_parent", hint, cand, share
        return (
            "source_limit",
            "no_counterpart",
            "未割当の「○区」区域内に対応する位置データがない",
            [],
            0,
        )

    if n_free == 0:
        return "source_limit", "no_counterpart", "同じ市区町村に未割当の区域が残っていない", [], 0
    return (
        "source_limit",
        "no_counterpart",
        f"同じ市区町村の未割当区域（{n_free}件）に対応する名称がない",
        [],
        0,
    )


def _process_pref(
    pref_code: str,
    rejected_path: Path = AUDIT_REJECTED_PATH,
) -> dict[str, Any]:
    """Run pipeline for one prefecture and classify all unmapped postal rows."""
    rejected_map = load_audit_rejected(rejected_path)
    spec = resolve_region(pref=pref_code, postal_zip_path=RAW_DIR / "utf_ken_all.zip")

    with tempfile.TemporaryDirectory(prefix=f"jp_audit_{pref_code}_") as td:
        tmp_dir = Path(td)
        res = _run_region_pipeline(spec, tmp_dir)
        areas_gj = json.loads((tmp_dir / "areas.geojson").read_text(encoding="utf-8"))
        merged_geoms = {
            (f["properties"]["municipality"], f["properties"]["postcode"]): shape(f["geometry"])
            for f in areas_gj.get("features", [])
        }
        leaked_munis = {
            ps.municipality
            for ps in res["postal_status"]
            if ps.status == "unmatched"
            and ps.category not in ("building_floor", "remainder", "homonym_touri")
        }
        _, _, pop_sum = build_census_allocation(
            estat_features=res["estat_features"],
            crosswalk=res["crosswalk"],
            geometries=res["geometries"],
            split_pieces=res["split_pieces"],
            census_year=2020,
            postal_version="2026.12",
            dataset_version="v2026.12-audit-v2",
            merged_area_geoms=merged_geoms,
            leaked_remainder_munis=leaked_munis,
        )

    metrics = res["metrics"]
    overall = metrics["overall"]
    by_muni = metrics["by_municipality"]
    crosswalk = res["crosswalk"]
    postal_status = res["postal_status"]

    # Rule A-1: Collect (municipality, s_name_norm) already assigned to a meaningful postcode.
    # match.py の load_overrides() は (municipality, normalize_text(source_name)) を主キーとし
    # 同名全フィーチャへ適用されるため、45206 日向市「日知屋本郷畑浦」のように一部フィーチャが
    # 他郵便番号へ既割当の s_name は候補から除外する。
    assigned_snames_by_muni: dict[str, set[str]] = defaultdict(set)
    for cw in crosswalk:
        if cw.match_tier not in _ASSIGNED_KEEP_TIERS and cw.postcode and cw.s_name_norm:
            assigned_snames_by_muni[cw.municipality].add(cw.s_name_norm)

    # Collect per-municipality leftover e-Stat polygon names (deduped)
    rem_estat_by_muni: dict[str, list[tuple[str, str]]] = defaultdict(list)
    rem_set_by_muni: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for cw in crosswalk:
        if cw.match_tier in ("tier3_remainder", "unresolved_remainder", "unmatched") and cw.s_name:
            pair = (cw.s_name, cw.s_name_norm)
            if pair not in rem_set_by_muni[cw.municipality]:
                rem_estat_by_muni[cw.municipality].append(pair)
                rem_set_by_muni[cw.municipality].add(pair)

    # Identify municipalities needing MLIT spatial containment checks
    candidate_munis = {
        ps.municipality
        for ps in postal_status
        if ps.status in ("unmatched", "banchi_split_deferred")
        and ps.category not in ("building_floor", "remainder", "homonym_touri")
        and not _NOTE_RE.search(ps.town_raw)
        and rem_estat_by_muni.get(ps.municipality)
    }
    poly_pcs_by_sname, poly_pcs_by_feat = _compute_spatial_poly_postcodes(
        target_munis=candidate_munis,
        crosswalk=crosswalk,
        geometries=res["geometries"],
        postal_rows=res["postal_rows"],
        wards=res["wards"],
        sources=res["sources"],
    )
    poly_pcs_by_muni: dict[str, dict[str, set[str]]] = defaultdict(dict)
    for (m_code, s_norm), pcs in poly_pcs_by_sname.items():
        poly_pcs_by_muni[m_code][s_norm] = pcs

    # Rule A-3: Competing postcode graph across ALL real-address rows in each municipality
    # (matched, partial_banchi_split, banchi_split_deferred, and unmatched) so catch-all parents
    # like 41204 多久市「東多久町」 or 01664 標茶町「塘路原野」 do not falsely claim sibling polygons.
    all_real_rows_by_muni: dict[str, list[PostalStatusRecord]] = defaultdict(list)
    for ps in postal_status:
        if ps.category not in (
            "building_floor",
            "remainder",
            "homonym_touri",
        ) and not _NOTE_RE.search(ps.town_raw):
            all_real_rows_by_muni[ps.municipality].append(ps)

    muni_ku_mode: dict[str, bool] = {}
    muni_all_claim: dict[str, dict[int, set[str]]] = {}
    muni_non_catchall_claim: dict[str, dict[int, set[str]]] = {}
    muni_catchall_by_base: dict[str, dict[str, set[str]]] = {}
    muni_rels: dict[str, dict[tuple[str, str], list[tuple[int, str]]]] = {}
    muni_n_free: dict[str, int] = {}

    for m, all_rows in all_real_rows_by_muni.items():
        polys = rem_estat_by_muni.get(m, [])
        muni_ku_mode[m] = sum(1 for _, s_norm in polys if _NUMERIC_KU_RE.match(s_norm)) >= 3
        all_claim: dict[int, set[str]] = defaultdict(set)
        nc_claim: dict[int, set[str]] = defaultdict(set)
        ca_by_base: dict[str, set[str]] = defaultdict(set)
        rels: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
        seen_unmatched_keys: set[tuple[str, str]] = set()

        for ps in all_rows:
            t_base = re.sub(r"[（(].*$", "", ps.town_raw).strip()
            t_base_core = _core(t_base)
            is_catchall = ps.category == "banchi_split" and _is_catchall_paren(ps.paren_detail)
            if is_catchall and len(t_base_core) >= 2:
                ca_by_base[t_base_core].add(ps.postcode)

            # Determine which polygons this real-address row relates to
            tokens_to_check = [t_base]
            if ps.category == "banchi_split" and ps.paren_detail and not is_catchall:
                tokens_to_check.extend(
                    x.strip()
                    for x in re.split(r"[、，,・]", ps.paren_detail)
                    if x.strip()
                    and not _NUMERIC_PAREN_RE.match(x.strip())
                    and x.strip() not in _GENERIC_TOK
                )
            matched_pis: set[int] = set()
            for tok in tokens_to_check:
                for pi, (s_raw, _) in enumerate(polys):
                    if _rel(tok, s_raw) is not None:
                        matched_pis.add(pi)
            for pi in matched_pis:
                all_claim[pi].add(ps.postcode)
                if not is_catchall:
                    nc_claim[pi].add(ps.postcode)

            if ps.status == "unmatched":
                rkey = (ps.postcode, t_base)
                if rkey not in seen_unmatched_keys:
                    seen_unmatched_keys.add(rkey)
                    for pi, (s_raw, _) in enumerate(polys):
                        r = _rel(t_base, s_raw)
                        if r is not None:
                            rels[rkey].append((pi, r))

        muni_all_claim[m] = all_claim
        muni_non_catchall_claim[m] = nc_claim
        muni_catchall_by_base[m] = ca_by_base
        muni_rels[m] = rels
        muni_n_free[m] = sum(1 for pi in range(len(polys)) if not all_claim[pi])

    # Precompute numeric-ku spatial containment for Hokkaido district_unit audit (Rule A-4)
    ku_feats_by_muni: dict[str, list[tuple[str, bool, set[str]]]] = defaultdict(list)
    for cw in crosswalk:
        if cw.municipality in candidate_munis and _NUMERIC_KU_RE.match(cw.s_name_norm):
            is_unmapped = cw.match_tier in ("tier3_remainder", "unresolved_remainder", "unmatched")
            ku_feats_by_muni[cw.municipality].append(
                (
                    cw.s_name,
                    is_unmapped,
                    poly_pcs_by_feat.get((cw.municipality, cw.source_row), set()),
                )
            )

    cat_counts: Counter[str] = Counter()
    reason_counts: Counter[str] = Counter()
    unused_remainder_rows = 0
    matched_rejected_keys: set[AuditRejectedKey] = set()
    items: list[dict[str, Any]] = []

    for ps in postal_status:
        m = ps.municipality
        st = ps.status
        if st in ("matched", "partial_banchi_split"):
            continue

        polys = rem_estat_by_muni.get(m, [])
        share = 0
        cand: list[str] = []

        if st == "building_floor_excluded":
            cat = "building_floor"
            reason = "building_floor"
            cat_counts[cat] += 1
            reason_counts[reason] += 1
            continue

        if st == "homonym_touri_deferred":
            cat = "kyoto_street"
            reason = "kyoto_street"
            hint = "「通り＋上る・下る」型で面に分けられない"
        elif st == "banchi_split_deferred":
            cat, reason, hint, cand, share = _classify_banchi_deferred(
                postcode=ps.postcode,
                town_raw=ps.town_raw,
                paren_detail=ps.paren_detail,
                polys=polys,
                assigned_snames=assigned_snames_by_muni.get(m),
                non_catchall_claim=muni_non_catchall_claim.get(m),
                catchall_siblings_by_base=muni_catchall_by_base.get(m),
                poly_contained_pcs=poly_pcs_by_muni.get(m),
            )
        elif ps.category == "remainder" or _NOTE_RE.search(ps.town_raw):
            unused_remainder_rows += 1
            continue
        elif st == "unmatched":
            t_base = re.sub(r"[（(].*$", "", ps.town_raw).strip()
            rkey = (ps.postcode, t_base)
            cat, reason, hint, cand, share = _classify_unmatched_row(
                pref_code=pref_code,
                postcode=ps.postcode,
                town_raw=ps.town_raw,
                polys=polys,
                rels=muni_rels.get(m, {}).get(rkey, []),
                all_claim=muni_all_claim.get(m, {}),
                assigned_snames=assigned_snames_by_muni.get(m, set()),
                contained_map=poly_pcs_by_muni.get(m, {}),
                ku_mode=muni_ku_mode.get(m, False),
                ku_feats=ku_feats_by_muni.get(m, []),
                n_free=muni_n_free.get(m, len(polys)),
            )
        else:
            continue

        # Final classification stage (Rule A-5): reclassify verified rejected planned items only
        # after normal candidate/conflict/spatial evaluation has completed.
        cat, reason, hint, cand, share, rejected_applied = apply_audit_rejected_override(
            cat,
            reason,
            hint,
            cand,
            share,
            municipality=m,
            postcode=ps.postcode,
            town_raw=ps.town_raw,
            rejected_map=rejected_map,
        )
        if rejected_applied:
            matched_rejected_keys.add((m, ps.postcode, ps.town_raw))

        cat_counts[cat] += 1
        reason_counts[reason] += 1
        items.append(
            {
                "c": cat,
                "r": reason,
                "pref_code": pref_code,
                "pref_name": PREF_NAMES[pref_code],
                "muni": m,
                "ward": ps.ward_name,
                "postcode": ps.postcode,
                "town": ps.town_raw,
                "hint": hint,
                "cand": cand,
                "share": share,
            }
        )

    return {
        "pref_code": pref_code,
        "pref_name": PREF_NAMES[pref_code],
        "muni_count": len(by_muni),
        "missing_munis": sum(1 for bm in by_muni.values() if bm["polygons_generated"] == 0),
        "overall": overall,
        "population": {
            "leaked_pop": pop_sum["remainder_leaked_population"],
            "conservation_violations": pop_sum["conservation_violations"],
            "kigo_e_anomalies": pop_sum["kigo_e_anomalies"],
        },
        "cat_counts": dict(cat_counts),
        "reason_counts": dict(reason_counts),
        "unused_remainder_rows": unused_remainder_rows,
        "matched_rejected_keys": sorted(matched_rejected_keys),
        "items": items,
    }


def _validate_payload(payload: dict[str, Any], js_text: str) -> None:
    """Assert schema v2 invariants before writing snapshot files."""
    cats = payload["categories"]
    items = payload["items"]
    cat_by_key = {c["key"]: c for c in cats}

    for c in cats:
        reason_sum = sum(r["count"] for r in c["reasons"])
        assert reason_sum == c["count"], (
            f"reason sum mismatch for {c['key']}: {reason_sum} != {c['count']}"
        )
        if c["in_table"]:
            item_cnt = sum(1 for it in items if it["c"] == c["key"])
            assert item_cnt == c["count"], (
                f"item count mismatch for {c['key']}: {item_cnt} != {c['count']}"
            )
        else:
            assert not any(it["c"] == c["key"] for it in items), (
                f"non-table category {c['key']} in items"
            )

    valid_reasons_by_cat = {c["key"]: {r["key"] for r in c["reasons"]} for c in cats}
    for it in items:
        assert it["c"] != "building_floor"
        assert it["r"] in valid_reasons_by_cat[it["c"]], f"invalid reason {it['r']} under {it['c']}"
        if it["c"] == "planned":
            assert it["cand"] or it["r"] == "district_unit", f"planned item missing cand: {it}"
        if it["r"] == "single_parent":
            assert it["share"] >= 2, f"single_parent share < 2: {it}"

    assert "building_floor" in cat_by_key and not cat_by_key["building_floor"]["in_table"]
    for forbidden in (r"\b[ABC][1-5]\b", r"区分[ABC]", r"汎用ルール"):
        m = re.search(forbidden, js_text)
        assert m is None, f"forbidden legacy token {m.group(0)!r} found in unmapped_data.js"


def main(argv: list[str] | None = None) -> None:
    """Execute nationwide audit and emit unmapped_data.js and JSON summary."""
    import argparse

    parser = argparse.ArgumentParser(description="Audit nationwide unmapped postcodes.")
    parser.add_argument("legacy_summary_out", nargs="?", type=Path, default=None)
    parser.add_argument("--out-js", type=Path, default=None)
    parser.add_argument("--out-json", type=Path, default=None)
    cli_args = parser.parse_args(argv)
    t0 = time.perf_counter()
    prefs = sorted(PREF_NAMES.keys())
    results: list[dict[str, Any]] = []

    with ProcessPoolExecutor(max_workers=4) as pool:
        futs = {pool.submit(_process_pref, pref): pref for pref in prefs}
        for fut in as_completed(futs):
            pref = futs[fut]
            res = fut.result()
            results.append(res)
            ov = res["overall"]
            print(
                f"[{len(results):2}/47] {pref} {PREF_NAMES[pref]}: "
                f"{ov['postal_polygons_generated']}/{ov['postal_unique_postcodes']} "
                f"(res={ov['postal_resolvable_coverage_pct']}%), cats={res['cat_counts']}",
                flush=True,
            )

    results.sort(key=lambda r: str(r["pref_code"]))

    tot_unique = sum(r["overall"]["postal_unique_postcodes"] for r in results)
    tot_gen = sum(r["overall"]["postal_polygons_generated"] for r in results)
    tot_res_denom = sum(r["overall"]["postal_resolvable_unique_postcodes"] for r in results)
    tot_res_num = sum(
        round(
            r["overall"]["postal_resolvable_unique_postcodes"]
            * r["overall"]["postal_resolvable_coverage_pct"]
            / 100.0
        )
        for r in results
    )
    tot_leaked_feats = sum(r["overall"]["remainder_leaked_features"] for r in results)
    tot_leaked_pop = sum(r["population"]["leaked_pop"] for r in results)
    tot_cons_viol = sum(r["population"]["conservation_violations"] for r in results)
    tot_kigo_anom = sum(r["population"]["kigo_e_anomalies"] for r in results)
    tot_invalid_feats = sum(r["overall"]["geometry"].get("invalid_features", 0) for r in results)
    tot_munis = sum(int(r["muni_count"]) for r in results)
    missing_munis = sum(int(r["missing_munis"]) for r in results)
    unused_remainder_rows = sum(int(r["unused_remainder_rows"]) for r in results)

    total_cats: Counter[str] = Counter()
    total_reasons: Counter[str] = Counter()
    all_items: list[dict[str, Any]] = []
    all_matched_rejected: set[AuditRejectedKey] = set()

    for r in results:
        for k, v in r["cat_counts"].items():
            total_cats[k] += int(v)
        for k, v in r["reason_counts"].items():
            total_reasons[k] += int(v)
        all_items.extend(r["items"])
        for mk in r.get("matched_rejected_keys", ()):
            all_matched_rejected.add((str(mk[0]), str(mk[1]), str(mk[2])))

    rejected_map = load_audit_rejected(AUDIT_REJECTED_PATH)
    unused_rejected = find_unused_audit_rejected_keys(all_matched_rejected, rejected_map)
    if unused_rejected:
        print(
            f"WARNING: {len(unused_rejected)} unused key(s) in {AUDIT_REJECTED_PATH}: "
            f"{unused_rejected}",
            flush=True,
        )

    categories_payload: list[dict[str, Any]] = []
    for spec in CATEGORY_SPECS:
        cat_key = str(spec["key"])
        reasons_payload = [
            {
                "key": r_key,
                "label": r_label,
                "count": total_reasons[r_key],
            }
            for r_key, r_label in spec["reasons"]
        ]
        categories_payload.append(
            {
                "key": cat_key,
                "label": spec["label"],
                "description": spec["description"],
                "badge": spec["badge"],
                "in_table": spec["in_table"],
                "count": total_cats[cat_key],
                "reasons": reasons_payload,
            }
        )

    payload: dict[str, Any] = {
        "schema_version": 2,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "summary": {
            "municipalities": tot_munis,
            "missing_municipalities": missing_munis,
            "postal_unique_postcodes": tot_unique,
            "polygons_generated": tot_gen,
            "resolvable_coverage_pct": round(tot_res_num / tot_res_denom * 100, 2)
            if tot_res_denom
            else 0.0,
            "coverage_pct": round(tot_gen / tot_unique * 100, 2) if tot_unique else 0.0,
            "baseline_resolvable_coverage_pct": 82.23,
            "quality": {
                "invalid_features": tot_invalid_feats,
                "conservation_violations": tot_cons_viol,
                "kigo_e_anomalies": tot_kigo_anom,
                "remainder_leaked_features": tot_leaked_feats,
                "remainder_leaked_population": round(tot_leaked_pop, 1),
            },
            "notes": {
                "unused_remainder_rows": unused_remainder_rows,
            },
        },
        "categories": categories_payload,
        "prefectures": [{"code": r["pref_code"], "name": r["pref_name"]} for r in results],
        "items": all_items,
    }

    js_text = (
        "window.UNMAPPED_AUDIT_DATA = "
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        + ";\n"
    )
    _validate_payload(payload, js_text)

    js_out = cli_args.out_js or (ROOT_DIR / "viewer" / "unmapped_data.js")
    js_out.parent.mkdir(parents=True, exist_ok=True)
    js_out.write_text(js_text, encoding="utf-8")

    summary_out = (
        cli_args.out_json
        or cli_args.legacy_summary_out
        or (ROOT_DIR / "scripts" / "unmapped_audit_summary.json")
    )
    summary_only: dict[str, Any] = {k: v for k, v in payload.items() if k != "items"}
    summary_only["sample_items_by_reason"] = {
        r_obj["key"]: [it for it in all_items if it["r"] == r_obj["key"]][:25]
        for c_obj in categories_payload
        if c_obj["in_table"]
        for r_obj in c_obj["reasons"]
    }
    summary_out.parent.mkdir(parents=True, exist_ok=True)
    summary_out.write_text(
        json.dumps(summary_only, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    elapsed = round(time.perf_counter() - t0, 1)
    print(
        f"Audit complete in {elapsed}s: "
        f"munis={tot_munis} (missing={missing_munis}), polygons={tot_gen}/{tot_unique} "
        f"({payload['summary']['coverage_pct']}%, res={payload['summary']['resolvable_coverage_pct']}%), "
        f"cats={dict(total_cats)}, reasons={dict(total_reasons)}, "
        f"unused_remainder={unused_remainder_rows}, js_bytes={js_out.stat().st_size:,}"
    )


if __name__ == "__main__":
    main()
