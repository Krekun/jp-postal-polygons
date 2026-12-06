"""Historical-to-current municipality boundary crosswalk resolution.

Primary motivating case: 静岡県浜松市 2024-01-01 行政区再編（旧7区 22131–22137 → 新3区 22138 中央区・
22139 浜名区・22140 天竜区）。2020年国勢調査 e-Stat 小地域境界・MLIT ISJ 20.0a/19.0b は再編前の旧7区のまま
提供されており、特に旧北区（22135）が三方原地区7町字（→22138 中央区）と残余57町字（→22139 浜名区）へ
1対多分割されるため、単なる自治体コード置換ではなく町字/KEY_CODE単位の優先度付きクロスウォークを要する。
"""

from __future__ import annotations

import csv
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from jp_postal_polygons.config import (
    MUNICIPALITY_CROSSWALK_PATH,
    _normalize_municipality_code,
)
from jp_postal_polygons.normalize import normalize_text

VALID_MATCH_SCOPES: frozenset[str] = frozenset(
    {"key_code", "s_name_exact", "s_name_prefix", "ward_default"}
)


@dataclass(frozen=True)
class MunicipalityCrosswalkRule:
    """Single rule mapping a historical e-Stat/MLIT municipality to a current code."""

    old_municipality: str
    new_municipality: str
    match_scope: str
    pattern: str
    old_ward_name: str
    new_ward_name: str
    effective_date: str
    note: str


@dataclass(frozen=True)
class MunicipalityCrosswalk:
    """Container for deterministic municipality boundary crosswalk rules."""

    rules: tuple[MunicipalityCrosswalkRule, ...] = ()


def load_municipality_crosswalk(
    path: Path = MUNICIPALITY_CROSSWALK_PATH,
) -> MunicipalityCrosswalk:
    """Load municipality crosswalk rules from CSV (empty rules if missing or empty)."""
    if not path.is_file():
        return MunicipalityCrosswalk(rules=())

    content = path.read_text(encoding="utf-8-sig")
    if not content.strip():
        return MunicipalityCrosswalk(rules=())

    reader = csv.DictReader(content.splitlines())
    if reader.fieldnames is None:
        return MunicipalityCrosswalk(rules=())

    rules: list[MunicipalityCrosswalkRule] = []
    for row in reader:
        if not any((value or "").strip() for value in row.values()):
            continue
        old_muni = _normalize_municipality_code(row.get("old_municipality", ""))
        new_muni = _normalize_municipality_code(row.get("new_municipality", ""))
        match_scope = (row.get("match_scope") or "").strip()
        if match_scope not in VALID_MATCH_SCOPES:
            raise ValueError(f"Invalid match_scope {match_scope!r} in crosswalk {path}")
        rules.append(
            MunicipalityCrosswalkRule(
                old_municipality=old_muni,
                new_municipality=new_muni,
                match_scope=match_scope,
                pattern=(row.get("pattern") or "").strip(),
                old_ward_name=(row.get("old_ward_name") or "").strip(),
                new_ward_name=(row.get("new_ward_name") or "").strip(),
                effective_date=(row.get("effective_date") or "").strip(),
                note=(row.get("note") or "").strip(),
            )
        )
    return MunicipalityCrosswalk(rules=tuple(rules))


def source_estat_codes_for_targets(
    target_codes: Sequence[str],
    crosswalk: MunicipalityCrosswalk,
) -> list[str]:
    """Expand current target municipality codes to source e-Stat codes via crosswalk.

    Target codes that appear as ``new_municipality`` in the crosswalk are replaced by
    their corresponding ``old_municipality`` codes. Codes absent from the crosswalk are
    retained unchanged. Returns a sorted deduplicated list.
    """
    new_to_old: dict[str, set[str]] = {}
    for rule in crosswalk.rules:
        new_to_old.setdefault(rule.new_municipality, set()).add(rule.old_municipality)

    resolved: set[str] = set()
    for code in target_codes:
        norm_code = _normalize_municipality_code(code)
        if norm_code in new_to_old:
            resolved.update(new_to_old[norm_code])
        else:
            resolved.add(norm_code)
    return sorted(resolved)


def _match_rules(
    rules: Sequence[MunicipalityCrosswalkRule],
    *,
    key_code: str | None = None,
    name_raw: str | None = None,
    name_norm: str = "",
) -> str | None:
    """Resolve new_municipality from candidate rules by strict priority order."""
    if not rules:
        return None

    # key_code > s_name_exact > s_name_prefix > ward_default の優先順:
    # 例: 静岡県浜松市旧北区 (22135) で三方原地区7町字（三方原町・初生町 等）を新中央区 (22138) へ先に確定し、
    # 残余57町字を ward_default で新浜名区 (22139) へ振り分ける（1対多分割）。
    if key_code is not None:
        key_clean = key_code.strip()
        for rule in rules:
            if rule.match_scope == "key_code" and rule.pattern and key_clean == rule.pattern:
                return rule.new_municipality

    for rule in rules:
        if rule.match_scope != "s_name_exact" or not rule.pattern:
            continue
        pattern_norm = normalize_text(rule.pattern)
        if (name_raw is not None and name_raw == rule.pattern) or name_norm == pattern_norm:
            return rule.new_municipality

    for rule in rules:
        if rule.match_scope != "s_name_prefix" or not rule.pattern:
            continue
        pattern_norm = normalize_text(rule.pattern)
        if (name_raw is not None and name_raw.startswith(rule.pattern)) or name_norm.startswith(
            pattern_norm
        ):
            return rule.new_municipality

    for rule in rules:
        if rule.match_scope == "ward_default":
            return rule.new_municipality

    return None


def resolve_target_municipality(
    old_municipality: str,
    key_code: str,
    s_name: str,
    s_name_norm: str,
    crosswalk: MunicipalityCrosswalk,
) -> str:
    """Resolve an e-Stat feature's current municipality code using priority rules.

    Priority: ``key_code`` > ``s_name_exact`` > ``s_name_prefix`` > ``ward_default``.
    Returns ``old_municipality`` unchanged when no rule matches.
    """
    if not crosswalk.rules:
        return old_municipality

    norm_old = _normalize_municipality_code(old_municipality)
    candidates = [rule for rule in crosswalk.rules if rule.old_municipality == norm_old]
    matched = _match_rules(
        candidates,
        key_code=key_code,
        name_raw=s_name,
        name_norm=s_name_norm,
    )
    return matched if matched is not None else old_municipality


def resolve_mlit_ward_municipality(
    old_ward_name: str,
    town_norm: str,
    crosswalk: MunicipalityCrosswalk,
    current_wards: dict[str, str] | None = None,
) -> str | None:
    """Resolve an MLIT ISJ ward/municipality name and town to a current municipality code.

    Crosswalk rules matching ``old_ward_name`` take precedence (matching ``town_norm``
    against ``s_name_exact`` / ``s_name_prefix`` before falling back to ``ward_default``),
    correctly handling split wards as well as renamed or code-changed wards. If no
    crosswalk rule applies, falls back to ``current_wards`` lookup by ward name.
    """
    ward_key = old_ward_name.strip()
    if not ward_key:
        return None

    # MLIT ISJ 20.0a/19.0b 側には市区町村コード再編前の旧区名が入っている（例: 浜松市の旧中区「上島一〜七丁目」
    # と旧浜北区「上島」の同名異区衝突、旧北区の三方原7町字↔中央区 vs 残余↔浜名区）。old_ward_name 単位で
    # 町名ルールを先に評価して誤結合を防ぐ。
    ward_rules = [rule for rule in crosswalk.rules if rule.old_ward_name == ward_key]
    if ward_rules:
        matched = _match_rules(
            ward_rules,
            key_code=None,
            name_raw=None,
            name_norm=town_norm,
        )
        if matched is not None:
            return matched

    if current_wards and ward_key in current_wards:
        return current_wards[ward_key]

    return None
