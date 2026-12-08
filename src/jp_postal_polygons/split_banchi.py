"""Deterministic banchi-level splitting for deferred chome/towns using Plan 1 (MLIT ISJ Voronoi)."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import unicodedata
import zipfile
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import shapely
from shapely.geometry import MultiPoint, Point
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union
from shapely.validation import make_valid

from jp_postal_polygons.config import load_sources_config
from jp_postal_polygons.crosswalk import (
    MunicipalityCrosswalk,
    load_municipality_crosswalk,
    resolve_mlit_ward_municipality,
)
from jp_postal_polygons.geometry import (
    COORD_DECIMALS,
    _extract_polygonal,
    _to_rounded_geojson_and_geom,
    build_deferred_geojson,
    finalize_and_write_areas_geojson,
    geodesic_area_m2,
)
from jp_postal_polygons.match import CrosswalkRecord
from jp_postal_polygons.normalize import (
    ITAIJI_DIC_PATH,
    ParsedPostalRow,
    is_whole_municipality_ichien,
    normalize_relaxed,
    normalize_relaxed_variants,
    normalize_text,
    parse_ban_spec,
    strip_chome,
)

_BAN_INT_RE = re.compile(r"^(\d+)")
_ANY_INT_RE = re.compile(r"(\d+)")
_LEADING_OAZA_RE = re.compile(r"^(?:大字|字)")
_NUMERIC_TOKEN_RE = re.compile(
    r"^[0-9０-９一二三四五六七八九十百〇~〜～\-−‐番地号のみ以上以下以降以外]+$"
)


@dataclass(frozen=True)
class ExplicitBanRule:
    """Parsed ban-level rule for one postcode within a target chome or town."""

    postcode: str
    ban_set: frozenset[int]
    has_sub_split: bool
    raw_spec: str


@dataclass(frozen=True)
class SplitRuleSpec:
    """Postcode assignment rules for one deferred (municipality, town_norm)."""

    municipality: str
    ward_name: str
    town_norm: str
    explicit_rules: tuple[ExplicitBanRule, ...]
    catchall_postcode: str | None
    fallback_postcode: str | None
    koaza_rules: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class MlitBlockPoint:
    """Single MLIT ISJ block/lot point assigned to a postcode."""

    municipality: str
    ward_name: str
    town_norm: str
    ban: int
    ban_raw: str
    lon: float
    lat: float
    postcode: str
    has_go_level_approx: bool
    unassigned_ban: bool = False


@dataclass(frozen=True)
class SplitPiece:
    """Resulting polygon piece for one (municipality, source_row, postcode)."""

    municipality: str
    ward_name: str
    source_row: int
    s_name: str
    town_norm: str
    postcode: str
    postal_town: str
    split_method: str
    point_count: int
    has_go_level_approx: bool
    area_m2: float
    rep_lon: float
    rep_lat: float
    geojson_geom: dict[str, Any]
    geom: BaseGeometry


def _effective_town_norm(rec: CrosswalkRecord) -> str:
    """Return normalized town/chome name after removing any KIHON1 group prefix."""
    if rec.match_rule.startswith("kihon1_prefix:"):
        prefix = rec.match_rule.split(":", 1)[1]
        if prefix and rec.s_name_norm.startswith(prefix):
            return rec.s_name_norm[len(prefix) :]
    return rec.s_name_norm


def _candidate_town_keys(rec: CrosswalkRecord) -> list[str]:
    """Return ordered unique candidate town_norm keys for MLIT ISJ lookup."""
    eff_town = _effective_town_norm(rec)
    raw_candidates = [eff_town, rec.s_name_norm]
    for base in (eff_town, rec.s_name_norm):
        stripped = _LEADING_OAZA_RE.sub("", base)
        if stripped:
            raw_candidates.append(stripped)
    seen: set[str] = set()
    ordered: list[str] = []
    for cand in raw_candidates:
        if cand and cand not in seen:
            seen.add(cand)
            ordered.append(cand)
    return ordered


def _build_towns_by_code(postal_rows: list[ParsedPostalRow]) -> dict[tuple[str, str], str]:
    """Build deterministic ';'-joined town_raw lookup keyed by (municipality, postcode)."""
    grouped: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in postal_rows:
        grouped[(row.municipality, row.postcode)].add(row.town_raw)
    return {key: ";".join(sorted(names)) for key, names in grouped.items()}


def build_split_rules(
    crosswalk: list[CrosswalkRecord],
    postal_rows: list[ParsedPostalRow],
    ward_names: dict[str, str] | None = None,
) -> tuple[
    dict[tuple[str, int], CrosswalkRecord],
    dict[tuple[str, str], SplitRuleSpec],
]:
    """Build deterministic postcode assignment rules for all deferred banchi-split features."""
    ward_map = dict(ward_names) if ward_names else {}
    for row in postal_rows:
        if row.municipality not in ward_map and row.city_name:
            ward_map[row.municipality] = row.city_name

    deferred_features: dict[tuple[str, int], CrosswalkRecord] = {}
    records_by_town: dict[tuple[str, str], list[CrosswalkRecord]] = defaultdict(list)

    for rec in sorted(
        (r for r in crosswalk if r.match_tier == "banchi_split_deferred"),
        key=lambda r: (r.municipality, r.source_row, r.key_code),
    ):
        deferred_features[(rec.municipality, rec.source_row)] = rec
        if rec.match_rule == "unnamed_land_oaza_split":
            continue
        eff_town = _effective_town_norm(rec)
        records_by_town[(rec.municipality, eff_town)].append(rec)

    banchi_rows_by_muni: dict[str, list[ParsedPostalRow]] = defaultdict(list)
    for row in postal_rows:
        if row.category == "banchi_split":
            banchi_rows_by_muni[row.municipality].append(row)

    rules_by_town: dict[tuple[str, str], SplitRuleSpec] = {}
    for key in sorted(records_by_town):
        muni, town_norm = key
        recs = records_by_town[key]
        base_town = strip_chome(town_norm)
        muni_rows = sorted(
            banchi_rows_by_muni.get(muni, []),
            key=lambda r: (r.postcode, r.town_raw),
        )

        explicit_rules: list[ExplicitBanRule] = []
        catchall_candidates: list[str] = []
        koaza_candidates: set[tuple[str, str]] = set()

        for row in muni_rows:
            for rule_chome, spec in row.partial_chome_rules:
                if rule_chome == town_norm:
                    ban_set, has_sub = parse_ban_spec(spec)
                    explicit_rules.append(
                        ExplicitBanRule(
                            postcode=row.postcode,
                            ban_set=ban_set,
                            has_sub_split=has_sub,
                            raw_spec=spec,
                        )
                    )
                    # 徳島県つるぎ町 (36468, 40件)・阿南市 (36204 橘町タテアジロ等)・
                    # 和歌山県太地町 (30422, 13件)・兵庫県宝塚市 (28214, 9件) 等の括弧内小字・通称名を
                    # MLIT 20.0a「小字・通称名」列との照合用に登録する。
                    detail_norm = normalize_text(spec)
                    for part in re.split(r"[、・,]", detail_norm):
                        tok = part.strip()
                        if not tok or tok == "その他" or _NUMERIC_TOKEN_RE.match(tok):
                            continue
                        koaza_candidates.add((tok, row.postcode))
            if row.base_town_norm == base_town and row.paren_detail:
                detail_norm = normalize_text(row.paren_detail)
                for part in re.split(r"[、・,]", detail_norm):
                    tok = part.strip()
                    if not tok or tok == "その他" or _NUMERIC_TOKEN_RE.match(tok):
                        continue
                    koaza_candidates.add((tok, row.postcode))
            if row.is_other_catchall and row.base_town_norm == base_town:
                catchall_candidates.append(row.postcode)

        conflict_codes = sorted(
            {code for rec in recs for code in rec.conflict_postcodes.split(";") if code}
        )
        catchall_postcode = catchall_candidates[0] if catchall_candidates else None
        fallback_postcode = conflict_codes[0] if conflict_codes else catchall_postcode
        ward_name = recs[0].ward_name or ward_map.get(muni, "")

        # Drop koaza tokens that map to multiple postcodes to stay 100% deterministic
        token_pcs: dict[str, set[str]] = defaultdict(set)
        for tok, pc in koaza_candidates:
            token_pcs[tok].add(pc)
        unique_koaza = tuple(
            sorted(
                ((tok, next(iter(pcs))) for tok, pcs in token_pcs.items() if len(pcs) == 1),
                key=lambda item: (-len(item[0]), item[1], item[0]),
            )
        )

        rules_by_town[key] = SplitRuleSpec(
            municipality=muni,
            ward_name=ward_name,
            town_norm=town_norm,
            explicit_rules=tuple(sorted(explicit_rules, key=lambda r: (r.postcode, r.raw_spec))),
            catchall_postcode=catchall_postcode,
            fallback_postcode=fallback_postcode,
            koaza_rules=unique_koaza,
        )

    # Register original s_name_norm and leading 大字/字-stripped aliases so KIHON1 prefix
    # stripping never drops MLIT points that still carry the unstripped town name.
    # 例: 長野県長野市「大字鶴賀」（KIHON1剥離後も MLIT ISJ 20.0a が「大字鶴賀」表記のまま持つため、
    # 1,178点を取りこぼさず両引きする）。
    for key in sorted(records_by_town):
        muni, _ = key
        primary_rule = rules_by_town[key]
        for rec in records_by_town[key]:
            for alias_town in _candidate_town_keys(rec):
                alias_key = (muni, alias_town)
                if alias_key not in rules_by_town:
                    rules_by_town[alias_key] = primary_rule

    return deferred_features, rules_by_town


def _resolve_ban_postcode(rule: SplitRuleSpec, ban: int) -> tuple[str, bool, bool]:
    """Resolve (postcode, has_go_level_approx, unassigned_ban) for a single ban integer."""
    matched = [er for er in rule.explicit_rules if ban in er.ban_set]
    if len(matched) == 1:
        er = matched[0]
        ban_has_approx = False
        if er.has_sub_split:
            detail_nfkc = re.sub(r"\s+", "", unicodedata.normalize("NFKC", er.raw_spec))
            ban_has_approx = bool(
                re.search(rf"(?:^|[、・,]){ban}(?:番[^、,]*号|(?:の|[-−‐]))", detail_nfkc)
            )
        return er.postcode, ban_has_approx, False

    if len(matched) > 1:
        chosen = sorted(matched, key=lambda r: r.postcode)[0]
        return chosen.postcode, chosen.has_sub_split, False

    if rule.catchall_postcode is not None:
        return rule.catchall_postcode, False, False

    return rule.fallback_postcode or "", False, True


def _coerce_crosswalk(crosswalk_obj: Any | None) -> MunicipalityCrosswalk | None:
    """Normalize a MunicipalityCrosswalk or sequence of rules to MunicipalityCrosswalk."""
    if crosswalk_obj is None:
        return None
    if isinstance(crosswalk_obj, MunicipalityCrosswalk):
        return crosswalk_obj
    return MunicipalityCrosswalk(rules=tuple(crosswalk_obj))


def load_mlit_block_points(
    mlit_zip_path: Path,
    rules_by_town: dict[tuple[str, str], SplitRuleSpec],
    wards: dict[str, str],
    municipality_crosswalk: MunicipalityCrosswalk | Sequence[Any] | None = None,
) -> list[MlitBlockPoint]:
    """Load MLIT ISJ block/lot points from a prefecture archive and assign postcodes."""
    if not mlit_zip_path.is_file():
        raise FileNotFoundError(f"MLIT ISJ archive not found: {mlit_zip_path}")

    cw_obj = _coerce_crosswalk(municipality_crosswalk)
    ward_to_code: dict[str, str] = {name: code for code, name in wards.items() if name}
    for rule in rules_by_town.values():
        if rule.ward_name and rule.ward_name not in ward_to_code:
            ward_to_code[rule.ward_name] = rule.municipality

    points: list[MlitBlockPoint] = []
    with zipfile.ZipFile(mlit_zip_path, "r") as zf:
        csv_names = sorted(name for name in zf.namelist() if name.lower().endswith(".csv"))
        if not csv_names:
            raise FileNotFoundError(f"No CSV file found in {mlit_zip_path}")

        for csv_name in csv_names:
            with zf.open(csv_name, "r") as raw_fh:
                # Upstream Shimane 32000-20.0a CSV has a single invalid cp932 trailing byte.
                reader = csv.DictReader(
                    io.TextIOWrapper(raw_fh, encoding="cp932", errors="replace", newline="")
                )
                for row in reader:
                    ward_name_raw = (row.get("市区町村名") or "").strip()
                    town_norm = normalize_text((row.get("大字・丁目名") or "").strip())
                    muni = ward_to_code.get(ward_name_raw, "")
                    if not muni and cw_obj is not None and cw_obj.rules:
                        muni = (
                            resolve_mlit_ward_municipality(
                                ward_name_raw, town_norm, cw_obj, ward_to_code
                            )
                            or ""
                        )
                    if not muni:
                        continue
                    key = (muni, town_norm)
                    if key not in rules_by_town:
                        continue

                    rule = rules_by_town[key]
                    lon_raw = (row.get("経度") or "").strip()
                    lat_raw = (row.get("緯度") or "").strip()
                    if not lon_raw or not lat_raw:
                        continue
                    lon = round(float(lon_raw), COORD_DECIMALS)
                    lat = round(float(lat_raw), COORD_DECIMALS)

                    # 徳島県つるぎ町・阿南市・和歌山県太地町等の括弧内小字/通称指定を
                    # MLIT 20.0a「小字・通称名」列で先に決定論的照合する。
                    koaza_raw = (row.get("小字・通称名") or "").strip()
                    koaza_pc = ""
                    if koaza_raw and rule.koaza_rules:
                        koaza_norm = normalize_text(koaza_raw)
                        koaza_rel = normalize_relaxed(koaza_raw)
                        for tok, pc in rule.koaza_rules:
                            tok_rel = normalize_relaxed(tok)
                            if koaza_norm == tok or koaza_rel == tok_rel:
                                koaza_pc = pc
                                break
                        if not koaza_pc:
                            for tok, pc in rule.koaza_rules:
                                if len(tok) >= 2 and (
                                    koaza_norm.endswith(tok)
                                    or koaza_rel.endswith(normalize_relaxed(tok))
                                ):
                                    koaza_pc = pc
                                    break
                    if koaza_pc:
                        points.append(
                            MlitBlockPoint(
                                municipality=muni,
                                ward_name=rule.ward_name,
                                town_norm=town_norm,
                                ban=0,
                                ban_raw=koaza_raw,
                                lon=lon,
                                lat=lat,
                                postcode=koaza_pc,
                                has_go_level_approx=False,
                                unassigned_ban=False,
                            )
                        )
                        continue

                    ban_raw = (row.get("街区符号・地番") or "").strip()
                    ban_match = _BAN_INT_RE.match(ban_raw) or _ANY_INT_RE.search(ban_raw)
                    if ban_match is None:
                        continue
                    ban = int(ban_match.group(1))

                    postcode, has_approx, unassigned = _resolve_ban_postcode(rule, ban)
                    points.append(
                        MlitBlockPoint(
                            municipality=muni,
                            ward_name=rule.ward_name,
                            town_norm=town_norm,
                            ban=ban,
                            ban_raw=ban_raw,
                            lon=lon,
                            lat=lat,
                            postcode=postcode,
                            has_go_level_approx=has_approx,
                            unassigned_ban=unassigned,
                        )
                    )

    points.sort(
        key=lambda p: (
            p.municipality,
            p.town_norm,
            p.ban,
            p.lon,
            p.lat,
            p.postcode,
        )
    )
    return points


@dataclass(frozen=True)
class _OazaPoint:
    """Representative point from MLIT oaza/cho-chome level ISJ archive."""

    municipality: str
    town_raw: str
    town_norm: str
    lon: float
    lat: float


def _load_mlit_oaza_points(
    oaza_zip_path: Path,
    target_munis: set[str],
    wards: dict[str, str],
    municipality_crosswalk: MunicipalityCrosswalk | Sequence[Any] | None = None,
) -> dict[str, list[_OazaPoint]]:
    """Load MLIT oaza/cho-chome level representative points grouped by target municipality."""
    cw_obj = _coerce_crosswalk(municipality_crosswalk)
    ward_to_code: dict[str, str] = {name: code for code, name in wards.items() if name}
    old_ward_by_code: dict[str, str] = {}
    if cw_obj is not None:
        for cw_entry in cw_obj.rules:
            old_code = str(getattr(cw_entry, "old_municipality", "") or "").strip()
            old_ward = str(getattr(cw_entry, "old_ward_name", "") or "").strip()
            if old_code and old_ward and old_code not in old_ward_by_code:
                old_ward_by_code[old_code] = old_ward

    by_muni: dict[str, list[_OazaPoint]] = defaultdict(list)
    with zipfile.ZipFile(oaza_zip_path, "r") as zf:
        csv_names = sorted(name for name in zf.namelist() if name.lower().endswith(".csv"))
        if not csv_names:
            return {}
        for csv_name in csv_names:
            with zf.open(csv_name, "r") as raw_fh:
                # Upstream Shimane 32000-20.0a CSV has a single invalid cp932 trailing byte.
                reader = csv.DictReader(
                    io.TextIOWrapper(raw_fh, encoding="cp932", errors="replace", newline="")
                )
                for row in reader:
                    raw_muni = (row.get("市区町村コード") or "").strip().zfill(5)
                    town_raw = (row.get("大字町丁目名") or "").strip()
                    town_norm = normalize_text(town_raw)
                    if not raw_muni or not town_norm:
                        continue

                    muni = raw_muni if raw_muni in target_munis else ""
                    if not muni and cw_obj is not None and cw_obj.rules:
                        ward_hint = (
                            old_ward_by_code.get(raw_muni) or (row.get("市区町村名") or "").strip()
                        )
                        if ward_hint:
                            resolved = (
                                resolve_mlit_ward_municipality(
                                    ward_hint, town_norm, cw_obj, ward_to_code
                                )
                                or ""
                            )
                            if resolved in target_munis:
                                muni = resolved
                    if not muni:
                        continue

                    lon_raw = (row.get("経度") or "").strip()
                    lat_raw = (row.get("緯度") or "").strip()
                    if not lon_raw or not lat_raw:
                        continue
                    by_muni[muni].append(
                        _OazaPoint(
                            municipality=muni,
                            town_raw=town_raw,
                            town_norm=town_norm,
                            lon=round(float(lon_raw), COORD_DECIMALS),
                            lat=round(float(lat_raw), COORD_DECIMALS),
                        )
                    )

    for muni in by_muni:
        by_muni[muni].sort(key=lambda p: (p.town_norm, p.lon, p.lat, p.town_raw))
    return dict(by_muni)


_DEFERRED_OR_EXCLUDED_TIERS = frozenset(
    {
        "banchi_split_deferred",
        "banchi_split_unresolvable",
        "homonym_touri_deferred",
        "unresolved_remainder",
        "unmatched",
        "water_or_empty",
        "excluded_no_name",
        "excluded_water_or_empty",
    }
)


def _build_unresolved_non_catchall_siblings(
    crosswalk: list[CrosswalkRecord],
    postal_rows: list[ParsedPostalRow],
) -> dict[tuple[str, str], set[str]]:
    """Build frozen snapshot of unresolved non-catchall territorial siblings per (muni, town)."""
    independently_resolved: set[tuple[str, str]] = {
        (rec.municipality, rec.postcode)
        for rec in crosswalk
        if rec.postcode and rec.match_tier not in _DEFERRED_OR_EXCLUDED_TIERS
    }
    unresolved_by_town: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in postal_rows:
        if row.category in ("building_floor", "remainder") or row.is_other_catchall:
            continue
        base = row.base_town_norm
        if not base:
            continue
        if (row.municipality, row.postcode) in independently_resolved:
            continue
        unresolved_by_town[(row.municipality, base)].add(row.postcode)
        stripped = _LEADING_OAZA_RE.sub("", base)
        if stripped and stripped != base:
            unresolved_by_town[(row.municipality, stripped)].add(row.postcode)
    return unresolved_by_town


def _resolve_oaza_points_for_feature(
    rec: CrosswalkRecord,
    feat_geom: BaseGeometry,
    eff_town: str,
    oaza_points: list[_OazaPoint],
    rule: SplitRuleSpec | None,
    muni_postal_rows: list[ParsedPostalRow],
    ward_name: str,
    unresolved_non_catchall_siblings: set[str] | None = None,
) -> list[MlitBlockPoint]:
    """Match MLIT oaza/cho-chome points inside feat_geom to postcodes for fallback splitting."""
    inside = [pt for pt in oaza_points if feat_geom.covers(Point(pt.lon, pt.lat))]
    if not inside:
        return []

    conflict_codes = sorted(
        {code.strip() for code in rec.conflict_postcodes.split(";") if code.strip()}
    )
    conflict_set = set(conflict_codes)
    cand_keys = set(_candidate_town_keys(rec))

    koaza_tokens: list[tuple[str, str]] = []
    for prow in muni_postal_rows:
        if conflict_set and prow.postcode not in conflict_set:
            continue
        if not conflict_set and prow.base_town_norm not in cand_keys:
            continue
        if prow.category == "banchi_split" and prow.paren_detail:
            detail_norm = normalize_text(prow.paren_detail)
            for part in re.split(r"[、・,]", detail_norm):
                tok = part.strip()
                if not tok or tok == "その他" or _NUMERIC_TOKEN_RE.match(tok):
                    continue
                koaza_tokens.append((tok, prow.postcode))
        elif prow.category in ("normal", "chome_only") and prow.postcode in conflict_set:
            for exp in prow.expanded_towns_norm:
                if exp and exp not in cand_keys:
                    koaza_tokens.append((exp, prow.postcode))

    koaza_tokens = sorted(set(koaza_tokens), key=lambda item: (-len(item[0]), item[1], item[0]))
    has_numeric_bans = bool(rule and any(er.ban_set for er in rule.explicit_rules))

    matched_points: list[MlitBlockPoint] = []
    source_kinds: list[str] = []
    for pt in inside:
        pt_stripped = _LEADING_OAZA_RE.sub("", pt.town_norm) or pt.town_norm
        postcode = ""
        source_kind = ""

        # 1. Exact koaza / sub-area token match
        for tok, pc in koaza_tokens:
            if (
                pt.town_norm == tok
                or pt_stripped == tok
                or pt.town_norm == f"{eff_town}{tok}"
                or pt.town_norm == f"{rec.s_name_norm}{tok}"
            ):
                postcode = pc
                source_kind = "koaza_exact"
                break

        # 2. Suffix koaza match (e.g. 鶴賀権堂町 -> 権堂町)
        if not postcode:
            for tok, pc in koaza_tokens:
                if len(tok) >= 2 and (pt.town_norm.endswith(tok) or pt_stripped.endswith(tok)):
                    postcode = pc
                    source_kind = "koaza_suffix"
                    break

        # 3. Single conflict postcode or non-numeric catchall town match
        if not postcode and len(conflict_codes) == 1:
            postcode = conflict_codes[0]
            source_kind = "single_conflict"
        elif (
            not postcode
            and rule is not None
            and rule.catchall_postcode is not None
            and not has_numeric_bans
            and (
                pt.town_norm in cand_keys
                or pt_stripped in cand_keys
                or strip_chome(pt.town_norm) in cand_keys
                or strip_chome(pt_stripped) in cand_keys
            )
        ):
            postcode = rule.catchall_postcode
            source_kind = "oaza_catchall"

        if not postcode:
            continue

        source_kinds.append(source_kind)
        matched_points.append(
            MlitBlockPoint(
                municipality=rec.municipality,
                ward_name=ward_name,
                town_norm=pt.town_norm,
                ban=0,
                ban_raw=pt.town_raw,
                lon=pt.lon,
                lat=pt.lat,
                postcode=postcode,
                has_go_level_approx=False,
                unassigned_ban=False,
            )
        )

    if (
        matched_points
        and all(kind == "oaza_catchall" for kind in source_kinds)
        and unresolved_non_catchall_siblings
    ):
        return []

    return matched_points


def _resolve_unnamed_land_oaza_points(
    rec: CrosswalkRecord,
    feat_geom: BaseGeometry,
    oaza_points: list[_OazaPoint],
    muni_postal_rows: list[ParsedPostalRow],
    ward_name: str,
) -> list[MlitBlockPoint]:
    """Resolve MLIT 19.0b oaza points inside an unnamed land polygon to unique postcodes.

    e-Stat S_NAME が空だが自治体内に複数郵便番号が存在する町村（島根県知夫村 32527,
    熊本県湯前町 43506 等）で、大字・町丁目レベル 19.0b の位置参照点を使って町域を復元する。
    """
    inside = [pt for pt in oaza_points if feat_geom.covers(Point(pt.lon, pt.lat))]
    if not inside:
        return []

    muni_row_count = len(muni_postal_rows)
    strict_map: dict[str, set[str]] = defaultdict(set)
    relaxed_map: dict[str, set[str]] = defaultdict(set)
    chome_parent_map: dict[str, set[str]] = defaultdict(set)

    for prow in muni_postal_rows:
        if prow.category in ("building_floor", "remainder"):
            continue
        if is_whole_municipality_ichien(prow.town_raw, muni_row_count):
            continue
        candidates = [prow.base_town_norm, *prow.expanded_towns_norm]
        for cand in candidates:
            if not cand:
                continue
            strict_map[cand].add(prow.postcode)
            stripped = _LEADING_OAZA_RE.sub("", cand)
            if stripped:
                strict_map[stripped].add(prow.postcode)
            parent = strip_chome(cand)
            if parent:
                chome_parent_map[parent].add(prow.postcode)
            for rel_var in normalize_relaxed_variants(cand):
                if rel_var:
                    relaxed_map[rel_var].add(prow.postcode)

    matched_points: list[MlitBlockPoint] = []
    for pt in inside:
        pt_stripped = _LEADING_OAZA_RE.sub("", pt.town_norm) or pt.town_norm
        postcode = ""

        # 1. Strict exact match (raw or leading 大字/字 stripped)
        for key in (pt.town_norm, pt_stripped):
            pcs = strict_map.get(key)
            if pcs and len(pcs) == 1:
                postcode = next(iter(pcs))
                break

        # 2. Strict 1-to-1 relaxed equivalence match
        if not postcode:
            for rel_var in normalize_relaxed_variants(pt.town_norm):
                pcs = relaxed_map.get(rel_var)
                if pcs and len(pcs) == 1:
                    postcode = next(iter(pcs))
                    break

        # 3. Parent-town fallback when MLIT has X1丁目 and postal has X
        if not postcode:
            for key in (strip_chome(pt.town_norm), strip_chome(pt_stripped)):
                pcs = chome_parent_map.get(key)
                if pcs and len(pcs) == 1:
                    postcode = next(iter(pcs))
                    break

        if not postcode:
            continue

        matched_points.append(
            MlitBlockPoint(
                municipality=rec.municipality,
                ward_name=ward_name,
                town_norm=pt.town_norm,
                ban=0,
                ban_raw=pt.town_raw,
                lon=pt.lon,
                lat=pt.lat,
                postcode=postcode,
                has_go_level_approx=False,
                unassigned_ban=False,
            )
        )

    return matched_points


def _file_sha256(path: Path) -> str:
    """Return SHA-256 hex digest of a file, or empty string if missing."""
    if not path.is_file():
        return ""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def compute_split_dependency_hash(
    source_geom: BaseGeometry,
    rules: SplitRuleSpec | list[SplitRuleSpec] | tuple[SplitRuleSpec, ...] | None,
    points: list[MlitBlockPoint] | tuple[MlitBlockPoint, ...],
    algorithm_version: str = "",
    itaiji_dic_hash: str = "",
    overrides_hash: str = "",
) -> str:
    """Compute a deterministic SHA-256 dependency hash for a banchi-split feature unit."""
    polygonal = _extract_polygonal(source_geom) or source_geom
    norm_geom = shapely.normalize(polygonal)
    wkb_hex = shapely.to_wkb(norm_geom, hex=False, byte_order=1, include_srid=False).hex()

    if rules is None:
        rule_list: list[SplitRuleSpec] = []
    elif isinstance(rules, SplitRuleSpec):
        rule_list = [rules]
    else:
        rule_list = list(rules)

    sorted_rules = sorted(
        rule_list,
        key=lambda r: (
            r.municipality,
            r.town_norm,
            r.catchall_postcode or "",
            r.fallback_postcode or "",
        ),
    )
    serialized_rules = [
        {
            "municipality": r.municipality,
            "ward_name": r.ward_name,
            "town_norm": r.town_norm,
            "catchall_postcode": r.catchall_postcode,
            "fallback_postcode": r.fallback_postcode,
            "explicit_rules": [
                {
                    "postcode": er.postcode,
                    "ban_set": sorted(er.ban_set),
                    "has_sub_split": er.has_sub_split,
                    "raw_spec": er.raw_spec,
                }
                for er in sorted(r.explicit_rules, key=lambda x: (x.postcode, x.raw_spec))
            ],
        }
        for r in sorted_rules
    ]

    sorted_points = sorted(
        points,
        key=lambda p: (
            p.municipality,
            p.town_norm,
            p.ban,
            p.ban_raw,
            round(p.lon, COORD_DECIMALS),
            round(p.lat, COORD_DECIMALS),
            p.postcode,
            p.has_go_level_approx,
            p.unassigned_ban,
        ),
    )
    serialized_points = [
        [
            p.municipality,
            p.town_norm,
            p.ban,
            p.ban_raw,
            round(p.lon, COORD_DECIMALS),
            round(p.lat, COORD_DECIMALS),
            p.postcode,
            p.has_go_level_approx,
            p.unassigned_ban,
        ]
        for p in sorted_points
    ]

    algo_ver = algorithm_version or load_sources_config().algorithm_version
    itaiji_hash = itaiji_dic_hash or _file_sha256(ITAIJI_DIC_PATH)

    payload = {
        "wkb_hex": wkb_hex,
        "rules": serialized_rules,
        "points": serialized_points,
        "algorithm_version": algo_ver,
        "itaiji_dic_hash": itaiji_hash,
        "overrides_hash": overrides_hash,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def _write_block_points_geojson(points: list[MlitBlockPoint], out_path: Path) -> None:
    """Export assigned MLIT block points as a GeoJSON FeatureCollection."""
    features = [
        {
            "type": "Feature",
            "properties": {
                "municipality": p.municipality,
                "ward_name": p.ward_name,
                "town_norm": p.town_norm,
                "ban": p.ban,
                "ban_raw": p.ban_raw,
                "postcode": p.postcode,
                "has_go_level_approx": p.has_go_level_approx,
            },
            "geometry": {
                "type": "Point",
                "coordinates": [p.lon, p.lat],
            },
        }
        for p in points
    ]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(
            {"type": "FeatureCollection", "features": features},
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )


def _write_split_pieces_geojson(pieces: list[SplitPiece], out_path: Path) -> None:
    """Write Voronoi split pieces GeoJSON sorted deterministically."""
    sorted_pieces = sorted(
        pieces,
        key=lambda p: (p.municipality, p.source_row, p.s_name, p.postcode),
    )
    features = [
        {
            "type": "Feature",
            "properties": {
                "municipality": piece.municipality,
                "ward_name": piece.ward_name,
                "s_name": piece.s_name,
                "town_norm": piece.town_norm,
                "postcode": piece.postcode,
                "postal_town": piece.postal_town,
                "split_method": piece.split_method,
                "point_count": piece.point_count,
                "has_go_level_approx": piece.has_go_level_approx,
                "area_m2": piece.area_m2,
                "rep_lon": piece.rep_lon,
                "rep_lat": piece.rep_lat,
                "status": "estimated_split",
            },
            "geometry": piece.geojson_geom,
        }
        for piece in sorted_pieces
    ]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(
            {"type": "FeatureCollection", "features": features},
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )


def _write_merged_areas_geojson(
    crosswalk: list[CrosswalkRecord],
    geometries: dict[tuple[str, int], BaseGeometry],
    towns_by_code: dict[tuple[str, str], str],
    split_pieces: list[SplitPiece],
    ward_names: dict[str, str],
    out_path: Path,
) -> dict[str, int]:
    """Combine base matched polygons with Voronoi split pieces and merge by (municipality, postcode)."""
    base_grouped: dict[tuple[str, str], list[CrosswalkRecord]] = defaultdict(list)
    for rec in crosswalk:
        if rec.postcode:
            base_grouped[(rec.municipality, rec.postcode)].append(rec)

    split_grouped: dict[tuple[str, str], list[SplitPiece]] = defaultdict(list)
    for piece in split_pieces:
        split_grouped[(piece.municipality, piece.postcode)].append(piece)

    all_keys = sorted(set(base_grouped.keys()) | set(split_grouped.keys()))
    invalid_features = 0
    rounded_by_key: dict[tuple[str, str], tuple[dict[str, Any], BaseGeometry]] = {}
    properties_by_key: dict[tuple[str, str], dict[str, Any]] = {}

    for municipality, postcode in all_keys:
        recs = base_grouped.get((municipality, postcode), [])
        pieces = split_grouped.get((municipality, postcode), [])

        geoms: list[BaseGeometry] = [
            geometries[(municipality, rec.source_row)]
            for rec in recs
            if (municipality, rec.source_row) in geometries
        ]
        geoms.extend(piece.geom for piece in pieces)

        if not geoms:
            invalid_features += 1
            continue

        merged = unary_union(geoms)
        rounded = _to_rounded_geojson_and_geom(merged, decimals=COORD_DECIMALS)
        if rounded is None:
            invalid_features += 1
            continue

        key = (municipality, postcode)
        rounded_by_key[key] = rounded
        ward_name = (
            (recs[0].ward_name if recs else "")
            or (pieces[0].ward_name if pieces else "")
            or ward_names.get(municipality, "")
        )
        tiers = {r.match_tier for r in recs if r.match_tier}
        spatial_methods = ("mlit_oaza_spatial_voronoi", "abr_mlit_absorbed_town_voronoi")
        banchi_pieces = [p for p in pieces if p.split_method not in spatial_methods]
        oaza_spatial_pieces = [p for p in pieces if p.split_method == "mlit_oaza_spatial_voronoi"]
        abr_spatial_pieces = [
            p for p in pieces if p.split_method == "abr_mlit_absorbed_town_voronoi"
        ]
        if banchi_pieces:
            tiers.add("split_voronoi")
            if oaza_spatial_pieces:
                tiers.add("split_oaza_spatial")
            if abr_spatial_pieces:
                tiers.add("abr_mlit_absorbed_town_voronoi")
            status = "estimated_split_merged"
        elif oaza_spatial_pieces or abr_spatial_pieces:
            if oaza_spatial_pieces:
                tiers.add("split_oaza_spatial")
            if abr_spatial_pieces:
                tiers.add("abr_mlit_absorbed_town_voronoi")
            status = "estimated"
        else:
            status = "estimated"

        properties_by_key[key] = {
            "municipality": municipality,
            "ward_name": ward_name,
            "postcode": postcode,
            "postal_town": towns_by_code.get(key, ""),
            "match_tier": ";".join(sorted(tiers)),
            "source_parts": len(geoms),
            "status": status,
        }

    return finalize_and_write_areas_geojson(
        rounded_by_key=rounded_by_key,
        properties_by_key=properties_by_key,
        total_features=len(all_keys),
        initial_invalid_features=invalid_features,
        out_path=out_path,
        decimals=COORD_DECIMALS,
    )


def _voronoi_split_single_feature(
    rec: CrosswalkRecord,
    feat_geom: BaseGeometry,
    town_norm: str,
    pts: list[MlitBlockPoint],
    towns_by_code: dict[tuple[str, str], str],
    ward_name: str,
) -> list[SplitPiece]:
    """Run clipped Voronoi splitting on one deferred feature geometry."""
    coord_groups: dict[tuple[float, float], list[MlitBlockPoint]] = defaultdict(list)
    for pt in pts:
        if pt.postcode:
            coord_groups[(pt.lon, pt.lat)].append(pt)

    unique_coords = sorted(coord_groups.keys())
    if not unique_coords:
        return []

    # 東京都江戸川区「江戸川四丁目」（住居表示未実施により同一座標に複数地番が重なる箇所）では
    # 同一座標点の最多郵便番号で代表させ、同数の場合は最小郵便番号で決定論的にタイブレークする。
    coord_postcode: dict[tuple[float, float], str] = {}
    for coord in unique_coords:
        counts = Counter(p.postcode for p in coord_groups[coord])
        max_cnt = max(counts.values())
        coord_postcode[coord] = min(pc for pc, cnt in counts.items() if cnt == max_cnt)

    winning_postcodes = sorted(set(coord_postcode.values()))
    if len(winning_postcodes) == 1:
        # 京都市・石川県等 banchi_split 表記だが当該丁目内の全 MLIT 街区点が単一郵便番号へ収束する場合は即時確定
        single_pc = winning_postcodes[0]
        rounded = _to_rounded_geojson_and_geom(feat_geom, decimals=COORD_DECIMALS)
        if rounded is None:
            return []
        geojson_geom, final_geom = rounded
        rep = final_geom.representative_point()
        pc_pts = [p for p in pts if p.postcode == single_pc]
        return [
            SplitPiece(
                municipality=rec.municipality,
                ward_name=ward_name,
                source_row=rec.source_row,
                s_name=rec.s_name,
                town_norm=town_norm,
                postcode=single_pc,
                postal_town=towns_by_code.get((rec.municipality, single_pc), ""),
                split_method="mlit_single_postcode",
                point_count=len(pc_pts),
                has_go_level_approx=any(p.has_go_level_approx for p in pc_pts),
                area_m2=round(geodesic_area_m2(final_geom), 2),
                rep_lon=round(float(rep.x), COORD_DECIMALS),
                rep_lat=round(float(rep.y), COORD_DECIMALS),
                geojson_geom=geojson_geom,
                geom=final_geom,
            )
        ]

    voronoi_coll = shapely.voronoi_polygons(
        MultiPoint(unique_coords),
        extend_to=feat_geom.buffer(0.01),
    )

    cells_by_postcode: dict[str, list[BaseGeometry]] = defaultdict(list)
    coord_points = [(coord, Point(coord[0], coord[1])) for coord in unique_coords]
    for cell in voronoi_coll.geoms:
        matched_coord: tuple[float, float] | None = None
        for coord, pt_geom in coord_points:
            if cell.covers(pt_geom):
                matched_coord = coord
                break
        if matched_coord is None:
            matched_coord = min(
                coord_points,
                key=lambda item: (cell.distance(item[1]), item[0]),
            )[0]
        cells_by_postcode[coord_postcode[matched_coord]].append(cell)

    points_by_postcode: dict[str, list[MlitBlockPoint]] = defaultdict(list)
    for pt in pts:
        if pt.postcode:
            points_by_postcode[pt.postcode].append(pt)

    pieces: list[SplitPiece] = []
    for postcode in sorted(cells_by_postcode):
        merged = unary_union(cells_by_postcode[postcode]).intersection(feat_geom)
        valid_poly = _extract_polygonal(make_valid(merged))
        if valid_poly is None:
            continue
        rounded = _to_rounded_geojson_and_geom(valid_poly, decimals=COORD_DECIMALS)
        if rounded is None:
            continue
        geojson_geom, final_geom = rounded
        rep = final_geom.representative_point()
        pc_pts = points_by_postcode.get(postcode, [])
        pieces.append(
            SplitPiece(
                municipality=rec.municipality,
                ward_name=ward_name,
                source_row=rec.source_row,
                s_name=rec.s_name,
                town_norm=town_norm,
                postcode=postcode,
                postal_town=towns_by_code.get((rec.municipality, postcode), ""),
                split_method="voronoi",
                point_count=len(pc_pts),
                has_go_level_approx=any(p.has_go_level_approx for p in pc_pts),
                area_m2=round(geodesic_area_m2(final_geom), 2),
                rep_lon=round(float(rep.x), COORD_DECIMALS),
                rep_lat=round(float(rep.y), COORD_DECIMALS),
                geojson_geom=geojson_geom,
                geom=final_geom,
            )
        )

    return pieces


def _empty_split_metrics(merged_areas_stats: dict[str, int] | None = None) -> dict[str, Any]:
    """Return deterministic zeroed split_voronoi metrics dict."""
    result: dict[str, Any] = {
        "total_deferred_banchi_features": 0,
        "resolved_features": 0,
        "unresolvable_features": 0,
        "split_pieces_generated": 0,
        "mlit_points_total": 0,
        "mlit_points_inside_correct_polygon": 0,
        "mlit_point_accuracy_pct": 0.0,
        "overlap_area_m2": 0.0,
        "gap_vs_source_m2": 0.0,
        "source_area_m2": 0.0,
        "split_area_m2": 0.0,
        "sub_number_approx_count": 0,
        "resolved_postcodes": [],
        "features": [],
    }
    if merged_areas_stats is not None:
        result["merged_areas_geometry"] = merged_areas_stats
    return result


def run_split_banchi(
    crosswalk: list[CrosswalkRecord],
    geometries: dict[tuple[str, int], BaseGeometry],
    postal_rows: list[ParsedPostalRow],
    raw_dir: Path,
    out_dir: Path,
    ward_names: dict[str, str] | None = None,
    sources: Any | None = None,
    municipality_crosswalk: MunicipalityCrosswalk | Sequence[Any] | None = None,
    overrides_hash: str = "",
    split_pieces_out: list[SplitPiece] | None = None,
    extra_split_pieces: Sequence[SplitPiece] | None = None,
) -> dict[str, Any]:
    """Run Plan 1 (MLIT ISJ Voronoi) banchi splitting, merge GeoJSONs, and return accuracy metrics."""
    sources_cfg = sources if sources is not None else load_sources_config()
    muni_crosswalk = (
        municipality_crosswalk
        if municipality_crosswalk is not None
        else load_municipality_crosswalk()
    )
    itaiji_hash = _file_sha256(ITAIJI_DIC_PATH)

    ward_map = dict(ward_names) if ward_names else {}
    for row in postal_rows:
        if row.municipality not in ward_map and row.city_name:
            ward_map[row.municipality] = row.city_name

    deferred_features, rules_by_town = build_split_rules(
        crosswalk, postal_rows, ward_names=ward_map
    )
    extra_pieces = list(extra_split_pieces) if extra_split_pieces else []
    if not deferred_features:
        merged_areas_stats = None
        if extra_pieces:
            merged_areas_stats = _write_merged_areas_geojson(
                crosswalk=crosswalk,
                geometries=geometries,
                towns_by_code=_build_towns_by_code(postal_rows),
                split_pieces=extra_pieces,
                ward_names=ward_map,
                out_path=out_dir / "areas.geojson",
            )
        return _empty_split_metrics(merged_areas_stats)

    pref_codes = sorted({muni[:2] for muni, _ in deferred_features})
    all_points: list[MlitBlockPoint] = []
    for pref_code in pref_codes:
        mlit_zip_path = (
            raw_dir
            / sources_cfg.mlit_isj_raw_subdir
            / f"{pref_code}000-{sources_cfg.mlit_isj_version}.zip"
        )
        if mlit_zip_path.is_file():
            all_points.extend(
                load_mlit_block_points(
                    mlit_zip_path,
                    rules_by_town,
                    ward_map,
                    municipality_crosswalk=muni_crosswalk,
                )
            )

    all_points.sort(
        key=lambda p: (
            p.municipality,
            p.town_norm,
            p.ban,
            p.lon,
            p.lat,
            p.postcode,
        )
    )

    points_by_town: dict[tuple[str, str], list[MlitBlockPoint]] = defaultdict(list)
    for pt in all_points:
        points_by_town[(pt.municipality, pt.town_norm)].append(pt)

    postal_rows_by_muni: dict[str, list[ParsedPostalRow]] = defaultdict(list)
    remainder_candidates: dict[str, set[str]] = defaultdict(set)
    muni_row_counts = Counter(prow.municipality for prow in postal_rows)
    for prow in postal_rows:
        postal_rows_by_muni[prow.municipality].append(prow)
        if prow.category == "remainder" or is_whole_municipality_ichien(
            prow.town_raw, muni_row_counts[prow.municipality]
        ):
            remainder_candidates[prow.municipality].add(prow.postcode)
    remainder_by_muni: dict[str, str] = {
        muni: next(iter(pcs)) for muni, pcs in remainder_candidates.items() if len(pcs) == 1
    }

    # MLIT 街区レベル 20.0a は非都市計画区域を含む全96検証自治体のうち34.8%（沖縄県 20/41 自治体等）で
    # 丸ごと欠落しているため、20.0a 点が0件の場合のみ大字・町丁目レベル 19.0b（mlit_oaza_isj）へフォールバックする。
    target_munis_by_pref: dict[str, set[str]] = defaultdict(set)
    for muni, _ in deferred_features:
        target_munis_by_pref[muni[:2]].add(muni)
    oaza_cache: dict[str, dict[str, list[_OazaPoint]]] = {}
    oaza_fallback_points: list[MlitBlockPoint] = []

    towns_by_code = _build_towns_by_code(postal_rows)
    unresolved_siblings_by_town = _build_unresolved_non_catchall_siblings(crosswalk, postal_rows)
    all_pieces: list[SplitPiece] = []
    resolved_keys: set[tuple[str, int]] = set()
    unresolvable_keys: set[tuple[str, int]] = set()

    total_pts = 0
    total_pts_correct = 0
    total_overlap = 0.0
    total_gap = 0.0
    total_source_area = 0.0
    total_split_area = 0.0
    total_sub_approx = 0
    feature_reports: list[dict[str, Any]] = []

    for feat_key in sorted(deferred_features):
        rec = deferred_features[feat_key]
        raw_geom = geometries.get(feat_key)
        if raw_geom is None:
            unresolvable_keys.add(feat_key)
            continue
        rounded = _to_rounded_geojson_and_geom(raw_geom, decimals=COORD_DECIMALS)
        if rounded is None:
            unresolvable_keys.add(feat_key)
            continue
        geojson_geom, feat_geom = rounded

        eff_town = _effective_town_norm(rec)
        ward_name = rec.ward_name or ward_map.get(rec.municipality, "")
        rule = rules_by_town.get((rec.municipality, eff_town))

        def _get_oaza_muni_points(muni_code: str) -> list[_OazaPoint]:
            pref_code = muni_code[:2]
            if pref_code not in oaza_cache:
                oaza_zip_path = (
                    raw_dir
                    / sources_cfg.mlit_oaza_isj_raw_subdir
                    / f"{pref_code}000-{sources_cfg.mlit_oaza_isj_version}.zip"
                )
                if oaza_zip_path.is_file():
                    oaza_cache[pref_code] = _load_mlit_oaza_points(
                        oaza_zip_path=oaza_zip_path,
                        target_munis=target_munis_by_pref[pref_code],
                        wards=ward_map,
                        municipality_crosswalk=muni_crosswalk,
                    )
                else:
                    oaza_cache[pref_code] = {}
            return oaza_cache[pref_code].get(muni_code, [])

        if rec.match_rule == "unnamed_land_oaza_split":
            # S_NAME="" 救済ポリゴン（島根県知夫村 32527, 熊本県湯前町 43506 等）:
            # 19.0b 大字点群で空間分割を試み、無人離島（知夫村 E2〜E17 等）で点が0件のポリゴンのみ
            # 当該自治体の単一 remainder 郵便番号へ安全にフォールバックする。
            oaza_muni_pts = _get_oaza_muni_points(rec.municipality)
            inside_pts = (
                _resolve_unnamed_land_oaza_points(
                    rec=rec,
                    feat_geom=feat_geom,
                    oaza_points=oaza_muni_pts,
                    muni_postal_rows=postal_rows_by_muni.get(rec.municipality, []),
                    ward_name=ward_name,
                )
                if oaza_muni_pts
                else []
            )
            if inside_pts:
                oaza_fallback_points.extend(inside_pts)
                raw_pieces = _voronoi_split_single_feature(
                    rec=rec,
                    feat_geom=feat_geom,
                    town_norm=eff_town,
                    pts=inside_pts,
                    towns_by_code=towns_by_code,
                    ward_name=ward_name,
                )
                feat_pieces = [
                    replace(p, split_method="mlit_oaza_voronoi")
                    if p.split_method == "voronoi"
                    else p
                    for p in raw_pieces
                ]
            elif rec.municipality in remainder_by_muni:
                rem_pc = remainder_by_muni[rec.municipality]
                rep = feat_geom.representative_point()
                feat_pieces = [
                    SplitPiece(
                        municipality=rec.municipality,
                        ward_name=ward_name,
                        source_row=rec.source_row,
                        s_name=rec.s_name,
                        town_norm=eff_town,
                        postcode=rem_pc,
                        postal_town=towns_by_code.get((rec.municipality, rem_pc), ""),
                        split_method="unnamed_land_remainder_fallback",
                        point_count=0,
                        has_go_level_approx=False,
                        area_m2=round(geodesic_area_m2(feat_geom), 2),
                        rep_lon=round(float(rep.x), COORD_DECIMALS),
                        rep_lat=round(float(rep.y), COORD_DECIMALS),
                        geojson_geom=geojson_geom,
                        geom=feat_geom,
                    )
                ]
            else:
                feat_pieces = []
        else:
            town_pts: list[MlitBlockPoint] = []
            for cand_town in _candidate_town_keys(rec):
                town_pts.extend(points_by_town.get((rec.municipality, cand_town), []))
            inside_pts = [pt for pt in town_pts if feat_geom.covers(Point(pt.lon, pt.lat))]

            if not inside_pts:
                oaza_muni_pts = _get_oaza_muni_points(rec.municipality)
                if oaza_muni_pts:
                    town_base = strip_chome(eff_town)
                    town_base_stripped = _LEADING_OAZA_RE.sub("", town_base) or town_base
                    unresolved_siblings = unresolved_siblings_by_town.get(
                        (rec.municipality, town_base),
                        unresolved_siblings_by_town.get(
                            (rec.municipality, town_base_stripped), set()
                        ),
                    )
                    inside_pts = _resolve_oaza_points_for_feature(
                        rec=rec,
                        feat_geom=feat_geom,
                        eff_town=eff_town,
                        oaza_points=oaza_muni_pts,
                        rule=rule,
                        muni_postal_rows=postal_rows_by_muni.get(rec.municipality, []),
                        ward_name=ward_name,
                        unresolved_non_catchall_siblings=unresolved_siblings,
                    )
                    if inside_pts:
                        oaza_fallback_points.extend(inside_pts)

            distinct_postcodes = {pt.postcode for pt in inside_pts if pt.postcode}
            if distinct_postcodes:
                feat_pieces = _voronoi_split_single_feature(
                    rec=rec,
                    feat_geom=feat_geom,
                    town_norm=eff_town,
                    pts=inside_pts,
                    towns_by_code=towns_by_code,
                    ward_name=ward_name,
                )
            else:
                conflict_codes = sorted(
                    {code.strip() for code in rec.conflict_postcodes.split(";") if code.strip()}
                )
                if len(conflict_codes) == 1:
                    single_pc = conflict_codes[0]
                    rep = feat_geom.representative_point()
                    feat_pieces = [
                        SplitPiece(
                            municipality=rec.municipality,
                            ward_name=ward_name,
                            source_row=rec.source_row,
                            s_name=rec.s_name,
                            town_norm=eff_town,
                            postcode=single_pc,
                            postal_town=towns_by_code.get((rec.municipality, single_pc), ""),
                            split_method="single_conflict_postcode",
                            point_count=0,
                            has_go_level_approx=False,
                            area_m2=round(geodesic_area_m2(feat_geom), 2),
                            rep_lon=round(float(rep.x), COORD_DECIMALS),
                            rep_lat=round(float(rep.y), COORD_DECIMALS),
                            geojson_geom=geojson_geom,
                            geom=feat_geom,
                        )
                    ]
                else:
                    feat_pieces = []

        if not feat_pieces:
            unresolvable_keys.add(feat_key)
            continue

        resolved_keys.add(feat_key)
        all_pieces.extend(feat_pieces)

        piece_by_pc = {p.postcode: p for p in feat_pieces}
        pts_correct = sum(
            1
            for pt in inside_pts
            if pt.postcode in piece_by_pc
            and piece_by_pc[pt.postcode].geom.covers(Point(pt.lon, pt.lat))
        )
        sub_approx_pts = sum(1 for pt in inside_pts if pt.has_go_level_approx)

        pcs_sorted = sorted(piece_by_pc)
        overlap_m2 = 0.0
        for i in range(len(pcs_sorted)):
            for j in range(i + 1, len(pcs_sorted)):
                inter = piece_by_pc[pcs_sorted[i]].geom.intersection(
                    piece_by_pc[pcs_sorted[j]].geom
                )
                if not inter.is_empty:
                    overlap_m2 += geodesic_area_m2(inter)

        source_area = round(geodesic_area_m2(feat_geom), 2)
        split_area = round(sum(p.area_m2 for p in feat_pieces), 2)
        union_splits = unary_union([p.geom for p in feat_pieces])
        gap_m2 = round(geodesic_area_m2(feat_geom.symmetric_difference(union_splits)), 4)

        dep_hash = compute_split_dependency_hash(
            source_geom=feat_geom,
            rules=rule,
            points=inside_pts,
            algorithm_version=sources_cfg.algorithm_version,
            itaiji_dic_hash=itaiji_hash,
            overrides_hash=overrides_hash,
        )

        total_pts += len(inside_pts)
        total_pts_correct += pts_correct
        total_overlap += overlap_m2
        total_gap += gap_m2
        total_source_area += source_area
        total_split_area += split_area
        total_sub_approx += sub_approx_pts

        feature_reports.append(
            {
                "municipality": rec.municipality,
                "ward_name": ward_name,
                "key_code": rec.key_code,
                "s_name": rec.s_name,
                "town_norm": eff_town,
                "source_area_m2": source_area,
                "split_area_m2": split_area,
                "overlap_area_m2": round(overlap_m2, 4),
                "gap_vs_source_m2": gap_m2,
                "mlit_points": len(inside_pts),
                "mlit_points_inside_correct_polygon": pts_correct,
                "sub_number_approx_count": sub_approx_pts,
                "piece_count": len(feat_pieces),
                "postcodes": pcs_sorted,
                "dependency_hash": dep_hash,
            }
        )

    exported_points = sorted(
        all_points + oaza_fallback_points,
        key=lambda p: (
            p.municipality,
            p.town_norm,
            p.ban,
            p.lon,
            p.lat,
            p.postcode,
        ),
    )
    _write_block_points_geojson(exported_points, out_dir / "split_block_points.geojson")

    all_pieces.sort(key=lambda p: (p.municipality, p.source_row, p.s_name, p.postcode))
    if split_pieces_out is not None:
        split_pieces_out.extend(all_pieces)
    _write_split_pieces_geojson(all_pieces, out_dir / "split_voronoi.geojson")

    merged_areas_stats = _write_merged_areas_geojson(
        crosswalk=crosswalk,
        geometries=geometries,
        towns_by_code=towns_by_code,
        split_pieces=all_pieces + extra_pieces,
        ward_names=ward_map,
        out_path=out_dir / "areas.geojson",
    )

    updated_deferred_crosswalk: list[CrosswalkRecord] = []
    for rec in crosswalk:
        key = (rec.municipality, rec.source_row)
        if key in resolved_keys:
            continue
        if key in unresolvable_keys:
            updated_deferred_crosswalk.append(replace(rec, match_tier="banchi_split_unresolvable"))
        elif rec.match_tier in (
            "banchi_split_deferred",
            "homonym_touri_deferred",
            "unresolved_remainder",
        ):
            updated_deferred_crosswalk.append(rec)

    build_deferred_geojson(
        updated_deferred_crosswalk,
        geometries,
        out_dir / "deferred_areas.geojson",
        ward_names=ward_map,
        deferred_tiers=(
            "banchi_split_deferred",
            "banchi_split_unresolvable",
            "homonym_touri_deferred",
            "unresolved_remainder",
        ),
    )

    resolved_postcodes = sorted({(p.municipality, p.postcode) for p in all_pieces})
    accuracy_pct = round(total_pts_correct / total_pts * 100, 2) if total_pts else 0.0

    return {
        "total_deferred_banchi_features": len(deferred_features),
        "resolved_features": len(resolved_keys),
        "unresolvable_features": len(unresolvable_keys),
        "split_pieces_generated": len(all_pieces),
        "mlit_points_total": total_pts,
        "mlit_points_inside_correct_polygon": total_pts_correct,
        "mlit_point_accuracy_pct": accuracy_pct,
        "overlap_area_m2": round(total_overlap, 4),
        "gap_vs_source_m2": round(total_gap, 4),
        "source_area_m2": round(total_source_area, 2),
        "split_area_m2": round(total_split_area, 2),
        "sub_number_approx_count": total_sub_approx,
        "resolved_postcodes": resolved_postcodes,
        "merged_areas_geometry": merged_areas_stats,
        "features": feature_reports,
    }
