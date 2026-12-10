"""Deterministic matching between e-Stat features and Japan Post rows."""

from __future__ import annotations

import csv
import io
import os
import re
import zipfile
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from pathlib import Path
from typing import TypedDict

from jp_postal_polygons.normalize import (
    ParsedPostalRow,
    is_whole_municipality_ichien,
    normalize_relaxed,
    normalize_relaxed_variants,
    normalize_text,
    parse_postal_row,
    strip_chome,
)

OverrideKey = tuple[str, str] | tuple[str, str, str]


class _PostalIndex(TypedDict):
    """Deterministic lookup tables built from parsed Japan Post rows."""

    normal_codes: dict[tuple[str, str], set[str]]
    normal_with_chome_codes: dict[tuple[str, str], set[str]]
    normal_without_chome_codes: dict[tuple[str, str], set[str]]
    chome_expand_codes: dict[tuple[str, str], set[str]]
    chome_base_codes: dict[tuple[str, str], set[str]]
    whole_chome_map: dict[tuple[str, str], set[str]]
    partial_chome_map: dict[tuple[str, str], set[str]]
    other_catchall_codes: dict[tuple[str, str], set[str]]
    whole_town_banchi: dict[tuple[str, str], set[str]]
    homonym_touri_codes: dict[tuple[str, str], set[str]]
    dir_filter_codes: dict[tuple[str, str, str], set[str]]
    relaxed_dir_filter_codes: dict[tuple[str, str, str], set[str]]
    banchi_parent_bases: set[tuple[str, str]]
    chome_only_bases: set[tuple[str, str]]
    remainder_code: dict[str, str]
    muni_named_postcodes: dict[str, set[str]]
    all_nonfloor_by_key: dict[tuple[str, str], set[str]]
    relaxed_normal_codes: dict[tuple[str, str], set[str]]
    relaxed_normal_with_chome_codes: dict[tuple[str, str], set[str]]
    relaxed_normal_without_chome_codes: dict[tuple[str, str], set[str]]
    relaxed_chome_expand_codes: dict[tuple[str, str], set[str]]
    relaxed_whole_chome_codes: dict[tuple[str, str], set[str]]
    relaxed_conflict_keys: set[tuple[str, str]]
    relaxed_homonym_touri_keys: set[tuple[str, str]]
    relaxed_whole_town_banchi_keys: set[tuple[str, str]]
    relaxed_banchi_parent_bases: set[tuple[str, str]]
    relaxed_chome_only_bases: set[tuple[str, str]]
    relaxed_variant_normal_codes: dict[tuple[str, str], set[str]]
    relaxed_variant_normal_with_chome_codes: dict[tuple[str, str], set[str]]
    relaxed_variant_normal_without_chome_codes: dict[tuple[str, str], set[str]]
    relaxed_variant_chome_expand_codes: dict[tuple[str, str], set[str]]
    relaxed_variant_whole_chome_codes: dict[tuple[str, str], set[str]]
    relaxed_variant_conflict_keys: set[tuple[str, str]]
    relaxed_variant_homonym_touri_keys: set[tuple[str, str]]
    relaxed_variant_whole_town_banchi_keys: set[tuple[str, str]]
    relaxed_variant_banchi_parent_bases: set[tuple[str, str]]
    relaxed_variant_chome_only_bases: set[tuple[str, str]]


@dataclass(frozen=True)
class EstatFeatureMeta:
    """Normalized metadata for a single e-Stat census polygon feature."""

    municipality: str
    source_row: int
    key_code: str
    s_name: str
    s_name_norm: str
    is_water_or_empty: bool
    kihon1: str = ""
    source_municipality: str = ""
    jinko: int | None = None
    setai: int | None = None
    kigo_e: str = ""
    kigo_d: str = ""
    kigo_i: str = ""
    kbsum: int | None = None
    source_area_dbf: float | None = None
    source_perimeter_dbf: float | None = None
    x_code: float | None = None
    y_code: float | None = None


@dataclass(frozen=True)
class CrosswalkRecord:
    """Deterministic mapping from an e-Stat polygon feature to a postcode."""

    municipality: str
    ward_name: str
    source_row: int
    key_code: str
    s_name: str
    s_name_norm: str
    postcode: str
    match_tier: str
    match_rule: str
    conflict_postcodes: str


@dataclass(frozen=True)
class PostalStatusRecord:
    """Coverage and status record for one Japan Post utf_ken_all row."""

    municipality: str
    ward_name: str
    postcode: str
    town_raw: str
    category: str
    paren_detail: str
    matched_polygon_count: int
    match_tiers: str
    status: str


def load_postal_wards(
    postal_zip_path: Path,
    municipality_codes: tuple[str, ...] | list[str] | set[str],
) -> dict[str, str]:
    """Derive deterministic {municipality_code: city_name} lookup from utf_ken_all.zip."""
    targets = {str(code).strip() for code in municipality_codes if str(code).strip()}
    if not targets:
        return {}

    wards: dict[str, str] = {}
    with zipfile.ZipFile(postal_zip_path, "r") as zf:
        csv_names = [name for name in zf.namelist() if Path(name).name.lower() == "utf_ken_all.csv"]
        if not csv_names:
            raise FileNotFoundError(f"utf_ken_all.csv not found inside {postal_zip_path}")
        target_name = sorted(csv_names)[0]
        with zf.open(target_name, "r") as raw_fh:
            reader = csv.reader(io.TextIOWrapper(raw_fh, encoding="utf-8-sig", newline=""))
            for row in reader:
                if not row or len(row) < 8:
                    continue
                code = row[0].strip()
                if code in targets and code not in wards:
                    city_name = row[7].strip()
                    if city_name:
                        wards[code] = city_name

    return {code: wards[code] for code in sorted(wards)}


def load_postal_rows(
    postal_zip_path: Path,
    wards: dict[str, str],
) -> list[ParsedPostalRow]:
    """Load and parse utf_ken_all.csv rows belonging to target municipalities."""
    with zipfile.ZipFile(postal_zip_path, "r") as zf:
        csv_names = [name for name in zf.namelist() if Path(name).name.lower() == "utf_ken_all.csv"]
        if not csv_names:
            raise FileNotFoundError(f"utf_ken_all.csv not found inside {postal_zip_path}")
        target_name = sorted(csv_names)[0]
        with zf.open(target_name, "r") as raw_fh:
            reader = csv.reader(io.TextIOWrapper(raw_fh, encoding="utf-8-sig", newline=""))
            rows: list[ParsedPostalRow] = []
            for row in reader:
                if not row or len(row) < 10:
                    continue
                if row[0].strip() in wards:
                    rows.append(parse_postal_row(row))
    return rows


def load_overrides(paths: list[Path] | Path) -> dict[OverrideKey, dict[str, str]]:
    """Load manual override CSVs keyed primarily by (municipality, normalize_text(source_name)).

    ``key_code`` and ``census_year`` are retained in each row dict as audit
    metadata. If multiple rows share the same ``(municipality, source_name_norm)``
    with different ``postal_code`` values and non-empty distinct ``key_code``
    values, they are keyed by ``(municipality, key_code, source_name_norm)``.
    Unresolvable ``postal_code`` collisions raise ``ValueError``.
    """
    path_list = [paths] if isinstance(paths, Path) else list(paths)
    grouped: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)

    for path in sorted(path_list):
        if not path.is_file():
            continue
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                muni = (row.get("municipality") or "").strip()
                if not muni or muni.startswith("#"):
                    continue
                source_name = (row.get("source_name") or "").strip()
                source_name_norm = normalize_text(source_name)
                cleaned = {k: (v or "").strip() for k, v in row.items() if k is not None}
                grouped[(muni, source_name_norm)].append(cleaned)

    overrides: dict[OverrideKey, dict[str, str]] = {}
    for (muni, source_name_norm), entries in sorted(grouped.items()):
        distinct_postcodes = {e.get("postal_code", "") for e in entries}
        if len(distinct_postcodes) <= 1:
            overrides[(muni, source_name_norm)] = entries[0]
            continue

        key_codes = [e.get("key_code", "") for e in entries]
        if any(not kc for kc in key_codes) or len(set(key_codes)) != len(entries):
            raise ValueError(
                "Conflicting override postal_code for "
                f"({muni!r}, {source_name_norm!r}): {sorted(distinct_postcodes)} "
                f"cannot be resolved by distinct key_code ({key_codes!r})"
            )

        for entry in entries:
            overrides[(muni, entry["key_code"], source_name_norm)] = entry

    return overrides


def _build_postal_index(postal_rows: list[ParsedPostalRow]) -> _PostalIndex:
    """Build deterministic lookup tables from parsed Japan Post rows."""
    normal_codes: dict[tuple[str, str], set[str]] = defaultdict(set)
    normal_with_chome_codes: dict[tuple[str, str], set[str]] = defaultdict(set)
    normal_without_chome_codes: dict[tuple[str, str], set[str]] = defaultdict(set)
    chome_expand_codes: dict[tuple[str, str], set[str]] = defaultdict(set)
    chome_base_codes: dict[tuple[str, str], set[str]] = defaultdict(set)
    whole_chome_map: dict[tuple[str, str], set[str]] = defaultdict(set)
    partial_chome_map: dict[tuple[str, str], set[str]] = defaultdict(set)
    other_catchall_codes: dict[tuple[str, str], set[str]] = defaultdict(set)
    whole_town_banchi: dict[tuple[str, str], set[str]] = defaultdict(set)
    homonym_touri_codes: dict[tuple[str, str], set[str]] = defaultdict(set)
    dir_filter_codes: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    relaxed_dir_filter_codes: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    banchi_parent_bases: set[tuple[str, str]] = set()
    chome_only_bases: set[tuple[str, str]] = set()
    remainder_codes: dict[str, set[str]] = defaultdict(set)
    muni_named_postcodes: dict[str, set[str]] = defaultdict(set)
    all_nonfloor_by_key: dict[tuple[str, str], set[str]] = defaultdict(set)

    muni_row_counts = Counter(row.municipality for row in postal_rows)

    relaxed_normal_codes: dict[tuple[str, str], set[str]] = defaultdict(set)
    relaxed_normal_with_chome_codes: dict[tuple[str, str], set[str]] = defaultdict(set)
    relaxed_normal_without_chome_codes: dict[tuple[str, str], set[str]] = defaultdict(set)
    relaxed_chome_expand_codes: dict[tuple[str, str], set[str]] = defaultdict(set)
    relaxed_whole_chome_codes: dict[tuple[str, str], set[str]] = defaultdict(set)
    relaxed_conflict_keys: set[tuple[str, str]] = set()
    relaxed_homonym_touri_keys: set[tuple[str, str]] = set()
    relaxed_whole_town_banchi_keys: set[tuple[str, str]] = set()
    relaxed_banchi_parent_bases: set[tuple[str, str]] = set()
    relaxed_chome_only_bases: set[tuple[str, str]] = set()

    relaxed_variant_normal_codes: dict[tuple[str, str], set[str]] = defaultdict(set)
    relaxed_variant_normal_with_chome_codes: dict[tuple[str, str], set[str]] = defaultdict(set)
    relaxed_variant_normal_without_chome_codes: dict[tuple[str, str], set[str]] = defaultdict(set)
    relaxed_variant_chome_expand_codes: dict[tuple[str, str], set[str]] = defaultdict(set)
    relaxed_variant_whole_chome_codes: dict[tuple[str, str], set[str]] = defaultdict(set)
    relaxed_variant_conflict_keys: set[tuple[str, str]] = set()
    relaxed_variant_homonym_touri_keys: set[tuple[str, str]] = set()
    relaxed_variant_whole_town_banchi_keys: set[tuple[str, str]] = set()
    relaxed_variant_banchi_parent_bases: set[tuple[str, str]] = set()
    relaxed_variant_chome_only_bases: set[tuple[str, str]] = set()

    def _add_relaxed_code(
        primary_map: dict[tuple[str, str], set[str]],
        variant_map: dict[tuple[str, str], set[str]],
        muni: str,
        raw_norm: str,
        postcode: str,
    ) -> None:
        variants = normalize_relaxed_variants(raw_norm)
        primary_map[(muni, variants[0])].add(postcode)
        for v in variants[1:]:
            variant_map[(muni, v)].add(postcode)

    def _add_relaxed_key(
        primary_set: set[tuple[str, str]],
        variant_set: set[tuple[str, str]],
        muni: str,
        raw_norm: str,
    ) -> None:
        variants = normalize_relaxed_variants(raw_norm)
        primary_set.add((muni, variants[0]))
        for v in variants[1:]:
            variant_set.add((muni, v))

    for row in postal_rows:
        m = row.municipality
        # 長野県王滝村「王滝村一円」・平谷村「平谷村一円」・香川県直島町「直島町一円」等の単一行自治体のみ remainder 登録
        if is_whole_municipality_ichien(row.town_raw, muni_row_counts[m]):
            remainder_codes[m].add(row.postcode)
        if row.category == "building_floor":
            continue
        if row.category == "remainder":
            remainder_codes[m].add(row.postcode)
            continue
        if not is_whole_municipality_ichien(row.town_raw, muni_row_counts[m]):
            muni_named_postcodes[m].add(row.postcode)
        if row.category == "homonym_touri":
            homonym_touri_codes[(m, row.base_town_norm)].add(row.postcode)
            all_nonfloor_by_key[(m, row.base_town_norm)].add(row.postcode)
            _add_relaxed_key(
                relaxed_conflict_keys, relaxed_variant_conflict_keys, m, row.base_town_norm
            )
            _add_relaxed_key(
                relaxed_homonym_touri_keys,
                relaxed_variant_homonym_touri_keys,
                m,
                row.base_town_norm,
            )
            continue
        if row.category == "normal":
            if row.chome_presence_filter == "with_chome":
                normal_with_chome_codes[(m, row.base_town_norm)].add(row.postcode)
                _add_relaxed_code(
                    relaxed_normal_with_chome_codes,
                    relaxed_variant_normal_with_chome_codes,
                    m,
                    row.base_town_norm,
                    row.postcode,
                )
            elif row.chome_presence_filter == "without_chome":
                normal_without_chome_codes[(m, row.base_town_norm)].add(row.postcode)
                _add_relaxed_code(
                    relaxed_normal_without_chome_codes,
                    relaxed_variant_normal_without_chome_codes,
                    m,
                    row.base_town_norm,
                    row.postcode,
                )
            else:
                normal_codes[(m, row.base_town_norm)].add(row.postcode)
                all_nonfloor_by_key[(m, row.base_town_norm)].add(row.postcode)
                _add_relaxed_code(
                    relaxed_normal_codes,
                    relaxed_variant_normal_codes,
                    m,
                    row.base_town_norm,
                    row.postcode,
                )
            continue
        if row.category == "chome_only":
            chome_only_bases.add((m, row.base_town_norm))
            chome_base_codes[(m, row.base_town_norm)].add(row.postcode)
            _add_relaxed_key(
                relaxed_chome_only_bases,
                relaxed_variant_chome_only_bases,
                m,
                row.base_town_norm,
            )
            for expanded in row.expanded_towns_norm:
                chome_expand_codes[(m, expanded)].add(row.postcode)
                all_nonfloor_by_key[(m, expanded)].add(row.postcode)
                _add_relaxed_code(
                    relaxed_chome_expand_codes,
                    relaxed_variant_chome_expand_codes,
                    m,
                    expanded,
                    row.postcode,
                )
            continue
        if row.category == "banchi_split":
            if row.direction_suffix_filter:
                dir_filter_codes[(m, row.base_town_norm, row.direction_suffix_filter)].add(
                    row.postcode
                )
                for v in normalize_relaxed_variants(row.base_town_norm):
                    relaxed_dir_filter_codes[(m, v, row.direction_suffix_filter)].add(row.postcode)
            banchi_parent_bases.add((m, row.base_town_norm))
            _add_relaxed_key(
                relaxed_banchi_parent_bases,
                relaxed_variant_banchi_parent_bases,
                m,
                row.base_town_norm,
            )
            if row.is_other_catchall:
                other_catchall_codes[(m, row.base_town_norm)].add(row.postcode)
                all_nonfloor_by_key[(m, row.base_town_norm)].add(row.postcode)
                _add_relaxed_key(
                    relaxed_conflict_keys,
                    relaxed_variant_conflict_keys,
                    m,
                    row.base_town_norm,
                )
                continue

            row_partial_keys = {chome for chome, _ in row.partial_chome_rules}
            for chome, _ in row.partial_chome_rules:
                if chome == row.base_town_norm:
                    whole_town_banchi[(m, row.base_town_norm)].add(row.postcode)
                    all_nonfloor_by_key[(m, row.base_town_norm)].add(row.postcode)
                    _add_relaxed_key(
                        relaxed_conflict_keys,
                        relaxed_variant_conflict_keys,
                        m,
                        row.base_town_norm,
                    )
                    _add_relaxed_key(
                        relaxed_whole_town_banchi_keys,
                        relaxed_variant_whole_town_banchi_keys,
                        m,
                        row.base_town_norm,
                    )
                else:
                    partial_chome_map[(m, chome)].add(row.postcode)
                    all_nonfloor_by_key[(m, chome)].add(row.postcode)
                    _add_relaxed_key(relaxed_conflict_keys, relaxed_variant_conflict_keys, m, chome)

            for whole_chome in row.whole_chomes_norm:
                if whole_chome not in row_partial_keys:
                    whole_chome_map[(m, whole_chome)].add(row.postcode)
                    all_nonfloor_by_key[(m, whole_chome)].add(row.postcode)
                    _add_relaxed_code(
                        relaxed_whole_chome_codes,
                        relaxed_variant_whole_chome_codes,
                        m,
                        whole_chome,
                        row.postcode,
                    )

            if not row.partial_chome_rules and not row.whole_chomes_norm:
                whole_town_banchi[(m, row.base_town_norm)].add(row.postcode)
                all_nonfloor_by_key[(m, row.base_town_norm)].add(row.postcode)
                _add_relaxed_key(
                    relaxed_conflict_keys,
                    relaxed_variant_conflict_keys,
                    m,
                    row.base_town_norm,
                )
                _add_relaxed_key(
                    relaxed_whole_town_banchi_keys,
                    relaxed_variant_whole_town_banchi_keys,
                    m,
                    row.base_town_norm,
                )

    remainder_code: dict[str, str] = {
        m: next(iter(codes)) for m, codes in remainder_codes.items() if len(codes) == 1
    }

    return {
        "normal_codes": normal_codes,
        "normal_with_chome_codes": normal_with_chome_codes,
        "normal_without_chome_codes": normal_without_chome_codes,
        "chome_expand_codes": chome_expand_codes,
        "chome_base_codes": chome_base_codes,
        "whole_chome_map": whole_chome_map,
        "partial_chome_map": partial_chome_map,
        "other_catchall_codes": other_catchall_codes,
        "whole_town_banchi": whole_town_banchi,
        "homonym_touri_codes": homonym_touri_codes,
        "dir_filter_codes": dir_filter_codes,
        "relaxed_dir_filter_codes": relaxed_dir_filter_codes,
        "banchi_parent_bases": banchi_parent_bases,
        "chome_only_bases": chome_only_bases,
        "remainder_code": remainder_code,
        "muni_named_postcodes": muni_named_postcodes,
        "all_nonfloor_by_key": all_nonfloor_by_key,
        "relaxed_normal_codes": relaxed_normal_codes,
        "relaxed_normal_with_chome_codes": relaxed_normal_with_chome_codes,
        "relaxed_normal_without_chome_codes": relaxed_normal_without_chome_codes,
        "relaxed_chome_expand_codes": relaxed_chome_expand_codes,
        "relaxed_whole_chome_codes": relaxed_whole_chome_codes,
        "relaxed_conflict_keys": relaxed_conflict_keys,
        "relaxed_homonym_touri_keys": relaxed_homonym_touri_keys,
        "relaxed_whole_town_banchi_keys": relaxed_whole_town_banchi_keys,
        "relaxed_banchi_parent_bases": relaxed_banchi_parent_bases,
        "relaxed_chome_only_bases": relaxed_chome_only_bases,
        "relaxed_variant_normal_codes": relaxed_variant_normal_codes,
        "relaxed_variant_normal_with_chome_codes": relaxed_variant_normal_with_chome_codes,
        "relaxed_variant_normal_without_chome_codes": relaxed_variant_normal_without_chome_codes,
        "relaxed_variant_chome_expand_codes": relaxed_variant_chome_expand_codes,
        "relaxed_variant_whole_chome_codes": relaxed_variant_whole_chome_codes,
        "relaxed_variant_conflict_keys": relaxed_variant_conflict_keys,
        "relaxed_variant_homonym_touri_keys": relaxed_variant_homonym_touri_keys,
        "relaxed_variant_whole_town_banchi_keys": relaxed_variant_whole_town_banchi_keys,
        "relaxed_variant_banchi_parent_bases": relaxed_variant_banchi_parent_bases,
        "relaxed_variant_chome_only_bases": relaxed_variant_chome_only_bases,
    }


_STRIP_KU_SUFFIX_RE = re.compile(r"\d+区$")


def _lookup_direction_suffix_match(
    m: str,
    candidate_name: str,
    dir_filter_codes: dict[tuple[str, str, str], set[str]],
    other_catchall_codes: dict[tuple[str, str], set[str]],
    allow_ku_strip: bool = True,
) -> str | None:
    """Resolve '<base>(?:<n>丁目)?<南|北|東|西>(?:<n>区)?' against paren-direction rows.

    例: 札幌市白石区「南郷通1丁目南」↔「南郷通（南）」、石川県七尾市「石崎町東一区」↔「石崎町（東）」。
    """
    variants = [candidate_name]
    if allow_ku_strip:
        ku_stripped = _STRIP_KU_SUFFIX_RE.sub("", candidate_name)
        if ku_stripped and ku_stripped != candidate_name:
            variants.append(ku_stripped)

    for work in variants:
        if len(work) < 3 or work[-1] not in ("南", "北", "東", "西"):
            continue
        d_char = work[-1]
        # 「南郷通一丁目南」では「丁目」が末尾でないため、方角1字を除いた文字列に対して
        # normalize_text()（末尾漢数字丁目→算用数字丁目）を当ててから strip_chome() する。
        base_cand = strip_chome(normalize_text(work[:-1]))
        if not base_cand or other_catchall_codes.get((m, base_cand)):
            continue
        pcs = dir_filter_codes.get((m, base_cand, d_char), set())
        if len(pcs) == 1:
            return next(iter(pcs))
    return None


def _match_name_against_index(
    m: str,
    name: str,
    index: _PostalIndex,
) -> tuple[str, str, str, str] | None:
    """Match a normalized town name against postal index tables (excluding remainder).

    Returns (postcode, match_tier, match_rule, conflict_postcodes) or None if unmatched.
    """
    normal_codes = index["normal_codes"]
    normal_with_chome_codes = index["normal_with_chome_codes"]
    normal_without_chome_codes = index["normal_without_chome_codes"]
    chome_expand_codes = index["chome_expand_codes"]
    chome_base_codes = index["chome_base_codes"]
    whole_chome_map = index["whole_chome_map"]
    partial_chome_map = index["partial_chome_map"]
    other_catchall_codes = index["other_catchall_codes"]
    whole_town_banchi = index["whole_town_banchi"]
    homonym_touri_codes = index["homonym_touri_codes"]
    dir_filter_codes = index["dir_filter_codes"]
    banchi_parent_bases = index["banchi_parent_bases"]
    chome_only_bases = index["chome_only_bases"]

    parent = strip_chome(name)
    has_chome = parent != name

    exact_normal_plain = normal_codes.get((m, name), set())
    exact_without_chome = (
        normal_without_chome_codes.get((m, name), set()) if not has_chome else set()
    )
    exact_normal = exact_normal_plain | exact_without_chome

    exact_chome = chome_expand_codes.get((m, name), set())
    exact_whole_chome = whole_chome_map.get((m, name), set())
    exact_partial_chome = partial_chome_map.get((m, name), set())
    exact_town_banchi = whole_town_banchi.get((m, name), set())
    exact_other_catchall = other_catchall_codes.get((m, name), set())

    parent_town_banchi = whole_town_banchi.get((m, parent), set()) if has_chome else set()
    parent_other_catchall = other_catchall_codes.get((m, parent), set()) if has_chome else set()
    parent_normal_plain = normal_codes.get((m, parent), set()) if has_chome else set()
    parent_with_chome = normal_with_chome_codes.get((m, parent), set()) if has_chome else set()
    parent_normal = parent_normal_plain | parent_with_chome
    parent_chome_all = chome_base_codes.get((m, parent), set()) if has_chome else set()

    # 0. Homonym street-address (通り名・上る下る) deferral.
    homonym_exact = homonym_touri_codes.get((m, name), set())
    homonym_parent = homonym_touri_codes.get((m, parent), set()) if has_chome else set()
    homonym_hits = homonym_exact | homonym_parent
    if homonym_hits:
        candidates = (
            homonym_hits
            | exact_normal
            | exact_chome
            | exact_whole_chome
            | exact_partial_chome
            | exact_town_banchi
            | exact_other_catchall
            | parent_town_banchi
            | parent_other_catchall
            | parent_normal
            | parent_chome_all
        )
        return ("", "homonym_touri_deferred", "homonym_touri", ";".join(sorted(candidates)))

    exact_combined = exact_normal | exact_chome
    exact_all = exact_combined | exact_whole_chome

    # 1. Exact-level partial banchi_split, whole-town banchi_split, or multi-postcode collision.
    is_exact_banchi = (
        (m, name) in partial_chome_map
        or (m, name) in whole_town_banchi
        or (has_chome and (m, parent) in whole_town_banchi)
    )
    if is_exact_banchi or len(exact_all) > 1:
        candidates = (
            exact_all
            | exact_partial_chome
            | exact_town_banchi
            | exact_other_catchall
            | parent_town_banchi
            | parent_other_catchall
            | parent_normal
        )
        rule = "banchi_split" if is_exact_banchi else "postcode_conflict"
        return ("", "banchi_split_deferred", rule, ";".join(sorted(candidates)))

    # 2. Unambiguous exact normal match.
    if len(exact_normal) == 1 and not exact_chome and not exact_whole_chome:
        return (next(iter(exact_normal)), "tier1_exact", "exact_normal", "")

    # 3. Unambiguous chome_only expanded match.
    if len(exact_chome) == 1 and not exact_normal and not exact_whole_chome:
        return (next(iter(exact_chome)), "tier2_chome_expand", "chome_expand", "")

    # Exact normal + chome_only pointing to the exact same single postcode.
    if len(exact_combined) == 1 and not exact_whole_chome:
        return (next(iter(exact_combined)), "tier1_exact", "exact_normal", "")

    # 4. Whole-chome match from mixed banchi_split specification.
    if len(exact_whole_chome) == 1:
        return (next(iter(exact_whole_chome)), "tier2_chome_expand", "mixed_whole_chome", "")

    # 5. Catchall ("その他") whole-chome match for remaining chomes of a split town.
    if (
        has_chome
        and len(parent_other_catchall) == 1
        and not exact_normal
        and not exact_chome
        and not exact_whole_chome
        and not exact_partial_chome
        and not parent_normal
        and not parent_chome_all
    ):
        return (
            next(iter(parent_other_catchall)),
            "tier2_other_chome",
            "banchi_other_whole_chome",
            "",
        )

    # 6. Parent-level conflict or chome_parent fallback.
    if has_chome:
        parent_all = parent_normal | parent_town_banchi | parent_chome_all | parent_other_catchall
        has_parent_conflict = (
            (m, parent) in whole_town_banchi
            or len(parent_other_catchall) > 1
            or len(parent_normal) > 1
            or (
                bool(parent_normal)
                and bool(parent_chome_all | parent_other_catchall)
                and len(parent_all) > 1
            )
        )
        if has_parent_conflict:
            rule = (
                "banchi_split"
                if ((m, parent) in whole_town_banchi or len(parent_other_catchall) > 1)
                else "postcode_conflict"
            )
            return ("", "banchi_split_deferred", rule, ";".join(sorted(parent_all)))

        if (
            len(parent_normal) == 1
            and (m, parent) not in chome_only_bases
            and (m, parent) not in banchi_parent_bases
        ):
            return (next(iter(parent_normal)), "tier2_chome_parent", "chome_parent", "")

    if dir_filter_codes and not exact_all and not exact_partial_chome and not exact_town_banchi:
        dir_pc = _lookup_direction_suffix_match(m, name, dir_filter_codes, other_catchall_codes)
        if dir_pc is not None:
            return (dir_pc, "tier2_direction_filter", "paren_direction_suffix", "")

    return None


def _match_relaxed_against_index(
    m: str,
    name_norm: str,
    index: _PostalIndex,
) -> tuple[str, str, str, str] | None:
    """Match a town name via relaxed normalization ONLY when strictly 1-to-1 and conflict-free."""
    relaxed_normal_codes = index["relaxed_normal_codes"]
    relaxed_normal_with_chome_codes = index["relaxed_normal_with_chome_codes"]
    relaxed_normal_without_chome_codes = index["relaxed_normal_without_chome_codes"]
    relaxed_chome_expand_codes = index["relaxed_chome_expand_codes"]
    relaxed_whole_chome_codes = index["relaxed_whole_chome_codes"]
    relaxed_dir_filter_codes = index["relaxed_dir_filter_codes"]
    relaxed_conflict_keys = index["relaxed_conflict_keys"]
    relaxed_homonym_touri_keys = index["relaxed_homonym_touri_keys"]
    relaxed_whole_town_banchi_keys = index["relaxed_whole_town_banchi_keys"]
    relaxed_banchi_parent_bases = index["relaxed_banchi_parent_bases"]
    relaxed_chome_only_bases = index["relaxed_chome_only_bases"]

    relaxed_variant_normal_codes = index["relaxed_variant_normal_codes"]
    relaxed_variant_normal_with_chome_codes = index["relaxed_variant_normal_with_chome_codes"]
    relaxed_variant_normal_without_chome_codes = index["relaxed_variant_normal_without_chome_codes"]
    relaxed_variant_chome_expand_codes = index["relaxed_variant_chome_expand_codes"]
    relaxed_variant_whole_chome_codes = index["relaxed_variant_whole_chome_codes"]
    relaxed_variant_conflict_keys = index["relaxed_variant_conflict_keys"]
    relaxed_variant_homonym_touri_keys = index["relaxed_variant_homonym_touri_keys"]
    relaxed_variant_whole_town_banchi_keys = index["relaxed_variant_whole_town_banchi_keys"]
    relaxed_variant_banchi_parent_bases = index["relaxed_variant_banchi_parent_bases"]
    relaxed_variant_chome_only_bases = index["relaxed_variant_chome_only_bases"]

    parent = strip_chome(name_norm)
    has_chome = parent != name_norm
    name_variants = normalize_relaxed_variants(name_norm)
    parent_variants = normalize_relaxed_variants(parent) if has_chome else ("",)

    def _lookup(
        names: tuple[str, ...],
        parents: tuple[str, ...],
        *,
        include_variants: bool,
    ) -> tuple[str, str, str, str] | None:
        conflict_keys = (
            relaxed_conflict_keys | relaxed_variant_conflict_keys
            if include_variants
            else relaxed_conflict_keys
        )
        homonym_keys = (
            relaxed_homonym_touri_keys | relaxed_variant_homonym_touri_keys
            if include_variants
            else relaxed_homonym_touri_keys
        )
        whole_banchi_keys = (
            relaxed_whole_town_banchi_keys | relaxed_variant_whole_town_banchi_keys
            if include_variants
            else relaxed_whole_town_banchi_keys
        )
        banchi_parents = (
            relaxed_banchi_parent_bases | relaxed_variant_banchi_parent_bases
            if include_variants
            else relaxed_banchi_parent_bases
        )
        chome_bases = (
            relaxed_chome_only_bases | relaxed_variant_chome_only_bases
            if include_variants
            else relaxed_chome_only_bases
        )

        if any((m, vn) in conflict_keys for vn in names):
            return None
        if has_chome and any(
            (m, vp) in homonym_keys or (m, vp) in whole_banchi_keys for vp in parents
        ):
            return None

        exact_all: set[str] = set()
        for vn in names:
            exact_all |= relaxed_normal_codes.get((m, vn), set())
            if not has_chome:
                exact_all |= relaxed_normal_without_chome_codes.get((m, vn), set())
            exact_all |= relaxed_chome_expand_codes.get((m, vn), set())
            exact_all |= relaxed_whole_chome_codes.get((m, vn), set())
            if include_variants:
                exact_all |= relaxed_variant_normal_codes.get((m, vn), set())
                if not has_chome:
                    exact_all |= relaxed_variant_normal_without_chome_codes.get((m, vn), set())
                exact_all |= relaxed_variant_chome_expand_codes.get((m, vn), set())
                exact_all |= relaxed_variant_whole_chome_codes.get((m, vn), set())

        if len(exact_all) > 1:
            return None
        if len(exact_all) == 1:
            return (next(iter(exact_all)), "tier2_relaxed_norm", "relaxed_exact", "")

        if has_chome:
            if any(
                (m, vp) in conflict_keys or (m, vp) in banchi_parents or (m, vp) in chome_bases
                for vp in parents
            ):
                return None
            parent_normal: set[str] = set()
            for vp in parents:
                parent_normal |= relaxed_normal_codes.get((m, vp), set())
                parent_normal |= relaxed_normal_with_chome_codes.get((m, vp), set())
                if include_variants:
                    parent_normal |= relaxed_variant_normal_codes.get((m, vp), set())
                    parent_normal |= relaxed_variant_normal_with_chome_codes.get((m, vp), set())
            if len(parent_normal) == 1:
                return (next(iter(parent_normal)), "tier2_relaxed_norm", "relaxed_chome_parent", "")

        if relaxed_dir_filter_codes and not exact_all:
            for vn in names:
                dir_pc = _lookup_direction_suffix_match(m, vn, relaxed_dir_filter_codes, {})
                if dir_pc is not None:
                    return (
                        dir_pc,
                        "tier2_direction_filter",
                        "relaxed_paren_direction_suffix",
                        "",
                    )

        return None

    primary = _lookup((name_variants[0],), (parent_variants[0],), include_variants=False)
    if primary is not None:
        return primary
    return _lookup(name_variants, parent_variants, include_variants=True)


def _make_record(
    feat: EstatFeatureMeta,
    ward_name: str,
    postcode: str,
    match_tier: str,
    match_rule: str,
    conflict_postcodes: str = "",
) -> CrosswalkRecord:
    """Construct a CrosswalkRecord from a feature and match result."""
    return CrosswalkRecord(
        municipality=feat.municipality,
        ward_name=ward_name,
        source_row=feat.source_row,
        key_code=feat.key_code,
        s_name=feat.s_name,
        s_name_norm=feat.s_name_norm,
        postcode=postcode,
        match_tier=match_tier,
        match_rule=match_rule,
        conflict_postcodes=conflict_postcodes,
    )


def _lookup_override(
    overrides: Mapping[OverrideKey, dict[str, str]],
    municipality: str,
    key_code: str,
    s_name: str,
    s_name_norm: str,
) -> dict[str, str] | None:
    """Resolve Tier 0 override with disambiguated 3-tuple and legacy key fallback."""
    # 例: 東京都千代田区「三崎町」→神田三崎町、「猿楽町」→神田猿楽町（2020年以降の国勢調査年次変更に耐えるため
    # (municipality, s_name_norm) を主キーとし、同名で郵便番号が異なる例外のみ key_code 3タプルで解決する）。
    for candidate in (
        (municipality, key_code, s_name_norm),
        (municipality, key_code, s_name),
        (municipality, s_name_norm),
        (municipality, s_name),
    ):
        if candidate in overrides:
            return overrides[candidate]
    return None


_PAREN_ANY_RE = re.compile(r"[（(][^）)]*[）)]")
_FIRST_PAREN_CONTENT_RE = re.compile(r"[（(]([^）)]+)[）)]")
_LEADING_OAZA_RE = re.compile(r"^(?:大字|字)")
_MEDIAL_OAZA_ONLY_RE = re.compile(r"(?<=.)大字(?=.)")
_MIDDLE_ALL_OAZA_RE = re.compile(r"(?:大字|字)")
_POSTAL_CHOMURA_PREFIX_RE = re.compile(r"^(.{2,}?[町村])(.+)$")


_NUMERIC_PAREN_TOK_RE = re.compile(
    r"^[0-9０-９一二三四五六七八九十百〇~〜～\-−‐番地号のみ以上以下以降以外その他]+$"
)
_BANCHI_QUALIFIER_TOK_RE = re.compile(r"(?:[0-9０-９]|番地|無番地|丁目|番|号)")
_NON_TOWN_PAREN_TOKENS: frozenset[str] = frozenset(
    {
        "北",
        "南",
        "東",
        "西",
        "上",
        "下",
        "中",
        "新",
        "旧",
        "本",
        "内",
        "外",
        "上流",
        "下流",
        "右岸",
        "左岸",
        "飛地",
    }
)
_STRIP_GOU_RE = re.compile(r"\d+号$")
_STRIP_CHO_UNIT_RE = re.compile(r"\d+丁$")
_STRIP_BANCHO_NOMACHI_RE = re.compile(r"\d+(?:番町|の町)$")
_HOKKAIDO_JO_DIR_RE = re.compile(r"^(.+\d+条)[東西南北]$")
_CHIWARI_BASE_RE = re.compile(
    r"^(.+?)(?:第)?(?:\d+|[一二三四五六七八九十百〇]+)地割(?:[〜～~].*)?$"
)
_GENERIC_2CHAR_OAZA_PREFIXES: frozenset[str] = frozenset(
    {
        "大字",
        "新町",
        "本町",
        "中央",
        "北町",
        "南町",
        "東町",
        "西町",
        "駅前",
        "栄町",
        "緑町",
        "幸町",
        "旭町",
        "寿町",
        "仲町",
        "元町",
        "中町",
    }
)


def _extract_estat_oaza_candidates(s_name_norm: str) -> tuple[str, str] | None:
    """Return (raw_before_aza, leading_oaza_stripped) when 字 separates oaza and koaza."""
    work = re.sub(r"^大字", "", s_name_norm)
    if "字" not in work:
        return None
    aza_idx = work.index("字")
    if aza_idx < 2:
        return None
    raw_prefix_len = len(s_name_norm) - len(work) + aza_idx
    raw_before_aza = s_name_norm[:raw_prefix_len]
    stripped_before_aza = work[:aza_idx]
    return raw_before_aza, stripped_before_aza


def _build_muni_postal_towns(
    postal_rows: Sequence[ParsedPostalRow],
) -> dict[str, list[tuple[str, str, str]]]:
    """Build per-municipality non-building/non-remainder/non-homonym town list."""
    muni_row_counts = Counter(row.municipality for row in postal_rows)
    muni_postal_towns: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for row in postal_rows:
        m = row.municipality
        if row.category in ("building_floor", "remainder", "homonym_touri"):
            continue
        if is_whole_municipality_ichien(row.town_raw, muni_row_counts[m]):
            continue
        cands = row.expanded_towns_norm if row.expanded_towns_norm else (row.base_town_norm,)
        for cand in cands:
            if cand:
                muni_postal_towns[m].append((cand, normalize_relaxed(cand), row.postcode))
    return muni_postal_towns


def _has_competing_child_in_towns(
    muni_postal_towns: Mapping[str, list[tuple[str, str, str]]],
    muni: str,
    prefix: str,
    *,
    ignore_prefix: str | None = None,
    strip_medial_oaza: bool = False,
) -> bool:
    """Return True if municipality has a longer non-chome town starting with prefix."""
    pref_rel = normalize_relaxed(prefix)
    pref_med = _MEDIAL_OAZA_ONLY_RE.sub("", prefix) if strip_medial_oaza else prefix
    pref_med_rel = normalize_relaxed(pref_med) if strip_medial_oaza else pref_rel
    ignore_rel = normalize_relaxed(ignore_prefix) if ignore_prefix else None
    for base_norm, base_rel, _ in muni_postal_towns.get(muni, ()):
        if ignore_prefix and (
            base_norm == ignore_prefix
            or strip_chome(base_norm) == ignore_prefix
            or (ignore_rel and (base_rel == ignore_rel or strip_chome(base_rel) == ignore_rel))
        ):
            continue
        if (
            len(base_norm) > len(prefix)
            and base_norm.startswith(prefix)
            and strip_chome(base_norm) != prefix
        ):
            return True
        if (
            len(base_rel) > len(pref_rel)
            and base_rel.startswith(pref_rel)
            and strip_chome(base_rel) != pref_rel
        ):
            return True
        if strip_medial_oaza:
            base_med = _MEDIAL_OAZA_ONLY_RE.sub("", base_norm)
            base_med_rel = _MEDIAL_OAZA_ONLY_RE.sub("", base_rel)
            if (
                len(base_med) > len(pref_med)
                and base_med.startswith(pref_med)
                and strip_chome(base_med) != pref_med
            ):
                return True
            if (
                len(base_med_rel) > len(pref_med_rel)
                and base_med_rel.startswith(pref_med_rel)
                and strip_chome(base_med_rel) != pref_med_rel
            ):
                return True
    return False


def koaza_overlaps_explicit_tokens(
    koaza_tail: str,
    explicit_tokens: tuple[tuple[str, str], ...],
) -> bool:
    """Return True if koaza_tail equals or prefix-overlaps any explicit sibling token."""
    koaza_rel = normalize_relaxed(koaza_tail)
    return any(
        koaza_tail == t_norm
        or t_norm.startswith(koaza_tail)
        or koaza_tail.startswith(t_norm)
        or koaza_rel == t_rel
        or t_rel.startswith(koaza_rel)
        or koaza_rel.startswith(t_rel)
        for t_norm, t_rel in explicit_tokens
    )


def build_pure_koaza_catchall_by_base(
    muni_postal_rows: Sequence[ParsedPostalRow],
    muni_row_count: int | None = None,
) -> dict[str, tuple[str, tuple[tuple[str, str], ...]]]:
    """Build pure-koaza (その他) catchall map keyed by base town name for one municipality.

    Only qualifies base town groups that consist exclusively of banchi_split rows
    with exactly 1 catchall postcode, >=1 explicit koaza-only sibling row, and zero
    numeric/chome/normal/touri siblings (preventing numeric-banchi spillover such as
    青森市 滝沢字下川原 -> 滝沢（下川原190-1） or 名取市 下増田字南原 -> 下増田（南原無番地）).
    """
    row_count = len(muni_postal_rows) if muni_row_count is None else muni_row_count
    rows_by_base: dict[str, list[ParsedPostalRow]] = defaultdict(list)
    for row in muni_postal_rows:
        if row.category in ("building_floor", "remainder"):
            continue
        if is_whole_municipality_ichien(row.town_raw, row_count):
            continue
        base_stripped = _LEADING_OAZA_RE.sub("", row.base_town_norm)
        for b_name in dict.fromkeys(b for b in (row.base_town_norm, base_stripped) if len(b) >= 2):
            rows_by_base[b_name].append(row)

    result: dict[str, tuple[str, tuple[tuple[str, str], ...]]] = {}
    for b_name, rows in sorted(rows_by_base.items()):
        if any(r.category != "banchi_split" for r in rows):
            continue
        catchall_pcs = {r.postcode for r in rows if r.is_other_catchall}
        if len(catchall_pcs) != 1:
            continue
        non_catchall = [r for r in rows if not r.is_other_catchall]
        if not non_catchall or not any(r.paren_detail for r in non_catchall):
            continue

        disqualified = False
        explicit_tokens: set[tuple[str, str]] = set()
        for r in non_catchall:
            if (
                r.direction_suffix_filter
                or r.whole_chomes_norm
                or any(rule_chome != r.base_town_norm for rule_chome, _ in r.partial_chome_rules)
            ):
                disqualified = True
                break
            detail_norm = normalize_text(r.paren_detail)
            for part in re.split(r"[、・,]", detail_norm):
                tok = part.strip()
                if not tok or tok == "その他":
                    continue
                if _NUMERIC_PAREN_TOK_RE.match(tok) or _BANCHI_QUALIFIER_TOK_RE.search(tok):
                    disqualified = True
                    break
                explicit_tokens.add((tok, normalize_relaxed(tok)))
            if disqualified:
                break

        if not disqualified and explicit_tokens:
            result[b_name] = (next(iter(catchall_pcs)), tuple(sorted(explicit_tokens)))

    return result


def _build_pure_koaza_catchall_index(
    postal_rows: Sequence[ParsedPostalRow],
    muni_row_counts: Counter[str],
) -> dict[str, list[tuple[str, str, tuple[tuple[str, str], ...]]]]:
    """Build pure-koaza (その他) catchall lookup keyed by municipality."""
    rows_by_muni: dict[str, list[ParsedPostalRow]] = defaultdict(list)
    for row in postal_rows:
        rows_by_muni[row.municipality].append(row)

    by_muni: dict[str, list[tuple[str, str, tuple[tuple[str, str], ...]]]] = {}
    for m, m_rows in rows_by_muni.items():
        base_map = build_pure_koaza_catchall_by_base(m_rows, muni_row_count=muni_row_counts[m])
        if base_map:
            entries = [(b_name, pc, toks) for b_name, (pc, toks) in base_map.items()]
            entries.sort(key=lambda item: (-len(item[0]), item[0], item[1]))
            by_muni[m] = entries
    return by_muni


def _run_pass26_oaza_parent(
    still_unmatched: list[tuple[int, EstatFeatureMeta]],
    postal_rows: Sequence[ParsedPostalRow],
    index: _PostalIndex,
    ward_names: Mapping[str, str],
    records_by_idx: dict[int, CrosswalkRecord],
    muni_postal_towns: dict[str, list[tuple[str, str, str]]] | None = None,
) -> list[tuple[int, EstatFeatureMeta]]:
    """Match e-Stat koaza/parenthetical sub-areas to unambiguous parent Oaza postcodes.

    - 括弧区名剥離: 京都府八幡市「八幡（八幡）大谷」→「八幡大谷」、「上奈良（有都）サグリ前」→「上奈良」。
      ※ 同自治体内に「八幡大谷」等の長い子町名がある場合は「八幡」への誤集約を抑止する。
    - 字親大字マッチ: 福島県喜多方市「岩月町喜多方字北沢ノ目」→「岩月町喜多方」、
      宮城県栗原市「一迫字嶋躰境田前」→「一迫嶋躰」（字省略最長前方一致）。
    """
    muni_row_counts = Counter(row.municipality for row in postal_rows)
    if muni_postal_towns is None:
        muni_postal_towns = _build_muni_postal_towns(postal_rows)
    koaza_paren_strict: dict[tuple[str, str], set[str]] = defaultdict(set)
    koaza_paren_rel: dict[tuple[str, str], set[str]] = defaultdict(set)
    chiwari_strict: dict[tuple[str, str], set[str]] = defaultdict(set)
    chiwari_rel: dict[tuple[str, str], set[str]] = defaultdict(set)
    chiwari_nonchiwari_bases: dict[str, set[str]] = defaultdict(set)

    for row in postal_rows:
        m = row.municipality
        if row.category in ("building_floor", "remainder", "homonym_touri"):
            continue
        if is_whole_municipality_ichien(row.town_raw, muni_row_counts[m]):
            continue
        cands = row.expanded_towns_norm if row.expanded_towns_norm else (row.base_town_norm,)
        for cand in cands:
            if cand:
                chi_m = _CHIWARI_BASE_RE.match(cand)
                if chi_m is not None:
                    c_base = _LEADING_OAZA_RE.sub("", chi_m.group(1))
                    if len(c_base) >= 2:
                        chiwari_strict[(m, c_base)].add(row.postcode)
                        chiwari_rel[(m, normalize_relaxed(c_base))].add(row.postcode)
                else:
                    chiwari_nonchiwari_bases[m].add(_LEADING_OAZA_RE.sub("", strip_chome(cand)))

        # 徳島県つるぎ町「貞光（馬出、大須賀、...）」↔ e-Stat「貞光字馬出」や
        # 兵庫県宝塚市・和歌山県太地町等のように、郵便番号括弧内に小字名が列挙され
        # e-Stat 側に「大字字小字」が既に存在する場合の1対1テキスト照合インデックス。
        if row.category == "banchi_split" and row.paren_detail and not row.is_other_catchall:
            base_stripped = _LEADING_OAZA_RE.sub("", row.base_town_norm)
            detail_norm = normalize_text(row.paren_detail)
            for part in re.split(r"[、・,]", detail_norm):
                tok = part.strip()
                if not tok or tok == "その他" or _NUMERIC_PAREN_TOK_RE.match(tok):
                    continue
                if tok.endswith(("丁目", "番地", "番", "号")):
                    continue
                for b_name in dict.fromkeys(b for b in (row.base_town_norm, base_stripped) if b):
                    for key_str in (f"{b_name}字{tok}", f"{b_name}{tok}"):
                        koaza_paren_strict[(m, key_str)].add(row.postcode)
                        koaza_paren_rel[(m, normalize_relaxed(key_str))].add(row.postcode)

    def _has_competing_child(muni: str, prefix: str) -> bool:
        return _has_competing_child_in_towns(muni_postal_towns, muni, prefix)

    def _try_direct_match(muni: str, cand: str) -> str | None:
        if not cand:
            return None
        res = _match_name_against_index(muni, cand, index)
        if res is not None and res[0]:
            return res[0]
        rel = _match_relaxed_against_index(muni, cand, index)
        if rel is not None and rel[0]:
            return rel[0]
        return None

    # Pass 2.6 Step 2 用の小字末尾一意性・Step 6 用の非字大字前方一致頻度マップを事前集計
    aza_tail_counts: Counter[tuple[str, str]] = Counter()
    unmatched_no_lead_list: dict[str, list[str]] = defaultdict(list)
    for _idx, feat in still_unmatched:
        s_nl = _LEADING_OAZA_RE.sub("", feat.s_name_norm) or feat.s_name_norm
        unmatched_no_lead_list[feat.municipality].append(s_nl)
        if "字" in s_nl:
            tail = s_nl.rsplit("字", 1)[1]
            if len(tail) >= 2:
                aza_tail_counts[(feat.municipality, normalize_relaxed(tail))] += 1

    # Build unique prefix-free postal oaza lookup for Step 6 (e.g. 盛岡市 下太田新堰端 -> 下太田)
    # plus medial-大字-stripped forms (M-16), bare town stems (M-17), and pure-koaza (その他) index (M-18).
    pure_koaza_catchall = _build_pure_koaza_catchall_index(postal_rows, muni_row_counts)
    bare_town_stems: dict[str, set[str]] = defaultdict(set)
    postal_unique_bases: dict[str, list[tuple[str, str, str, str, str]]] = {}
    cho_stem_bases: dict[str, list[tuple[str, str, str]]] = {}

    for m_code, items_m in muni_postal_towns.items():
        base_pcs: dict[str, set[str]] = defaultdict(set)
        base_med_pcs: dict[str, set[str]] = defaultdict(set)
        for b_norm, b_rel, pc in items_m:
            b_clean = _LEADING_OAZA_RE.sub("", strip_chome(b_norm))
            b_rel_clean = _LEADING_OAZA_RE.sub("", strip_chome(b_rel))
            for stem_cand in (strip_chome(b_norm), b_clean, strip_chome(b_rel), b_rel_clean):
                if stem_cand:
                    bare_town_stems[m_code].add(stem_cand)
            if len(b_clean) >= 2:
                base_pcs[b_clean].add(pc)
                b_med = _MEDIAL_OAZA_ONLY_RE.sub("", b_clean)
                if len(b_med) >= 2:
                    base_med_pcs[b_med].add(pc)

        entries_m: list[tuple[str, str, str, str, str]] = []
        cho_entries_m: list[tuple[str, str, str]] = []
        seen_entry_keys: set[tuple[str, str, str]] = set()
        for b_clean, pcs in sorted(base_pcs.items()):
            if len(pcs) != 1:
                continue
            pc = next(iter(pcs))
            if not _has_competing_child(m_code, b_clean):
                b_med = _MEDIAL_OAZA_ONLY_RE.sub("", b_clean)
                ekey = (b_clean, b_med, pc)
                if ekey not in seen_entry_keys:
                    seen_entry_keys.add(ekey)
                    entries_m.append(
                        (b_clean, normalize_relaxed(b_clean), b_med, normalize_relaxed(b_med), pc)
                    )
            if b_clean.endswith("町") and len(b_clean) >= 3:
                stem = b_clean[:-1]
                stem_rel = normalize_relaxed(stem)
                if (
                    len(stem) >= 2
                    and stem not in _GENERIC_2CHAR_OAZA_PREFIXES
                    and stem not in bare_town_stems[m_code]
                    and stem_rel not in bare_town_stems[m_code]
                    and not _has_competing_child_in_towns(
                        muni_postal_towns, m_code, stem, ignore_prefix=b_clean
                    )
                    and sum(
                        1
                        for u in unmatched_no_lead_list.get(m_code, ())
                        if u.startswith(stem) and not u.startswith(b_clean)
                    )
                    >= 2
                ):
                    cho_entries_m.append((stem, stem_rel, pc))

        for b_med, pcs in sorted(base_med_pcs.items()):
            if len(pcs) != 1 or b_med in base_pcs:
                continue
            if not _has_competing_child_in_towns(
                muni_postal_towns, m_code, b_med, strip_medial_oaza=True
            ):
                pc = next(iter(pcs))
                ekey = ("", b_med, pc)
                if ekey not in seen_entry_keys:
                    seen_entry_keys.add(ekey)
                    entries_m.append(("", "", b_med, normalize_relaxed(b_med), pc))

        postal_unique_bases[m_code] = entries_m
        cho_stem_bases[m_code] = cho_entries_m

    def _try_koaza_paren(muni: str, cand: str) -> str | None:
        if not cand:
            return None
        pcs = koaza_paren_strict.get((muni, cand))
        if pcs and len(pcs) == 1:
            return next(iter(pcs))
        pcs_rel = koaza_paren_rel.get((muni, normalize_relaxed(cand)))
        if pcs_rel and len(pcs_rel) == 1:
            return next(iter(pcs_rel))
        return None

    # 富山県高岡市「太田太田中村東部/西部」「太田太田辰ノ口北部/東部第一」「太田雨晴中部」等の方角・地区分割語尾
    subdir_suffix_re = re.compile(r"(?:東部|西部|南部|北部|中部)(?:第[一二三四五六七八九十0-9]+)?$")

    remaining: list[tuple[int, EstatFeatureMeta]] = []
    for idx, feat in still_unmatched:
        m = feat.municipality
        ward_name = ward_names.get(m, "")
        matched_code: str | None = None
        matched_rule = ""

        # 0. Exact 1-to-1 match against parenthetical koaza tokens (e.g. つるぎ町 貞光字馬出 -> 7794101)
        s_stripped = _LEADING_OAZA_RE.sub("", feat.s_name_norm)
        for s_cand in dict.fromkeys(c for c in (feat.s_name_norm, s_stripped) if c):
            code = _try_koaza_paren(m, s_cand)
            if code is not None:
                matched_code = code
                matched_rule = "postal_koaza_paren_match"
                break

        # 0.25 Sub-direction suffix strip on parenthetical koaza (e.g. 高岡市 太田雨晴中部 -> 太田雨晴)
        if matched_code is None:
            for s_cand in dict.fromkeys(c for c in (feat.s_name_norm, s_stripped) if c):
                stem = subdir_suffix_re.sub("", s_cand)
                if stem and stem != s_cand and len(stem) >= 2 and not _has_competing_child(m, stem):
                    code = _try_koaza_paren(m, stem)
                    if code is not None:
                        matched_code = code
                        matched_rule = "postal_koaza_paren_subdir"
                        break

        # 0.5 Doubled prefix strip (e.g. 富山県高岡市 太田太田伊勢領/太田太田旦保/太田太田中村東部)
        if matched_code is None:
            for s_cand in dict.fromkeys(c for c in (feat.s_name_norm, s_stripped) if len(c) >= 5):
                for k in range(2, len(s_cand) // 2 + 1):
                    if s_cand[:k] == s_cand[k : 2 * k] and len(s_cand) > 2 * k:
                        rest = s_cand[k:]
                        code = _try_direct_match(m, rest)
                        if code is not None:
                            matched_code = code
                            matched_rule = "estat_doubled_prefix_strip"
                            break
                        code = _try_koaza_paren(m, rest)
                        if code is not None:
                            matched_code = code
                            matched_rule = "estat_doubled_prefix_koaza_paren"
                            break
                        stem = subdir_suffix_re.sub("", rest)
                        if (
                            stem
                            and stem != rest
                            and len(stem) >= 2
                            and not _has_competing_child(m, stem)
                        ):
                            code = _try_direct_match(m, stem) or _try_koaza_paren(m, stem)
                            if code is not None:
                                matched_code = code
                                matched_rule = "estat_doubled_prefix_subdir"
                                break
                if matched_code is not None:
                    break

        # 0.75 Pure-koaza (その他) catchall routing (e.g. 仙台市青葉区 荒巻字青葉/三居沢 -> 9800845,
        # 名古屋市緑区 鳴海町字母呂後 -> 4580801). Rejects parens, digits, competing towns, and any
        # strict/relaxed overlap with explicit sibling paren tokens.
        if (
            matched_code is None
            and "（" not in feat.s_name
            and "(" not in feat.s_name
            and m in pure_koaza_catchall
        ):
            catchall_entries = pure_koaza_catchall[m]
            by_base = {b: (pc, toks) for b, pc, toks in catchall_entries}
            cand_koaza_pairs: list[tuple[str, str, str, tuple[tuple[str, str], ...]]] = []
            if "字" in s_stripped:
                b_part, k_part = s_stripped.rsplit("字", 1)
                b_part_nl = _LEADING_OAZA_RE.sub("", b_part)
                for b_key in (b_part, b_part_nl):
                    if b_key in by_base and k_part:
                        pc_c, toks_c = by_base[b_key]
                        cand_koaza_pairs.append((b_key, k_part, pc_c, toks_c))
                        break
            else:
                for b_key, pc_c, toks_c in catchall_entries:
                    if len(s_stripped) > len(b_key) and s_stripped.startswith(b_key):
                        has_longer_town = any(
                            len(bt) > len(b_key) and s_stripped.startswith(bt)
                            for bt in bare_town_stems.get(m, ())
                        )
                        if not has_longer_town:
                            cand_koaza_pairs.append((b_key, s_stripped[len(b_key) :], pc_c, toks_c))
                        break

            for _b_key, koaza_tail, pc_c, toks_c in cand_koaza_pairs:
                if not koaza_tail or re.search(r"[0-9０-９()（）]", koaza_tail):
                    continue
                if _has_competing_child(m, feat.s_name_norm):
                    continue
                if not koaza_overlaps_explicit_tokens(koaza_tail, toks_c):
                    matched_code = pc_c
                    matched_rule = "postal_koaza_other_catchall"
                    break

        # 1. e-Stat inline parenthetical district strip (e.g. 八幡（八幡）大谷 -> 八幡大谷,
        # 上奈良（有都）サグリ前 -> 上奈良, 向日市 寺戸（森本） -> 森本町).
        if matched_code is None and ("（" in feat.s_name or "(" in feat.s_name):
            no_paren = normalize_text(_PAREN_ANY_RE.sub("", feat.s_name))
            if no_paren and no_paren != feat.s_name_norm:
                code = _try_direct_match(m, no_paren)
                if code is not None:
                    matched_code = code
                    matched_rule = "estat_inline_paren_strip"
            if matched_code is None:
                before_paren = normalize_text(re.split(r"[（(]", feat.s_name, maxsplit=1)[0])
                if len(before_paren) >= 2 and not _has_competing_child(m, before_paren):
                    code = _try_direct_match(m, before_paren)
                    if code is not None:
                        matched_code = code
                        matched_rule = "estat_before_paren_parent"
            if matched_code is None:
                paren_match = _FIRST_PAREN_CONTENT_RE.search(feat.s_name)
                if paren_match is not None:
                    in_paren = normalize_text(paren_match.group(1))
                    if (
                        len(in_paren) >= 2
                        and in_paren not in _NON_TOWN_PAREN_TOKENS
                        and not _NUMERIC_PAREN_TOK_RE.match(in_paren)
                    ):
                        if not _has_competing_child(m, in_paren):
                            code = _try_direct_match(m, in_paren)
                            if code is not None:
                                matched_code = code
                                matched_rule = "estat_inline_paren_in_town"
                        if matched_code is None and not in_paren.endswith("町"):
                            in_paren_rel = normalize_relaxed(in_paren)
                            m_stems = bare_town_stems.get(m, set())
                            cand_cho = f"{in_paren}町"
                            if (
                                in_paren not in m_stems
                                and in_paren_rel not in m_stems
                                and not _has_competing_child(m, cand_cho)
                            ):
                                code = _try_direct_match(m, cand_cho)
                                if code is not None:
                                    matched_code = code
                                    matched_rule = "estat_inline_paren_in_town"

        # 2. 字 parent Oaza / longest koaza prefix fallback / unique koaza tail
        if matched_code is None:
            aza_info = _extract_estat_oaza_candidates(feat.s_name_norm)
            if aza_info is not None:
                raw_oaza, stripped_oaza = aza_info
                if not _has_competing_child(m, stripped_oaza):
                    for cand_oaza in (raw_oaza, stripped_oaza):
                        code = _try_direct_match(m, cand_oaza)
                        if code is not None:
                            matched_code = code
                            matched_rule = "estat_aza_parent"
                            break

                if matched_code is None:
                    no_aza = _MIDDLE_ALL_OAZA_RE.sub("", feat.s_name_norm)
                    no_aza_rel = normalize_relaxed(no_aza)
                    oaza_rel = normalize_relaxed(stripped_oaza)
                    prefix_hits: list[tuple[int, str]] = []
                    for base_norm, base_rel, pc in muni_postal_towns.get(m, ()):
                        if len(base_norm) >= len(stripped_oaza) + 2 and no_aza.startswith(
                            base_norm
                        ):
                            prefix_hits.append((len(base_norm), pc))
                        elif len(base_rel) >= len(oaza_rel) + 2 and no_aza_rel.startswith(base_rel):
                            prefix_hits.append((len(base_rel), pc))
                    if prefix_hits:
                        max_len = max(length for length, _ in prefix_hits)
                        top_pcs = {pc for length, pc in prefix_hits if length == max_len}
                        if len(top_pcs) == 1:
                            matched_code = next(iter(top_pcs))
                            matched_rule = "estat_koaza_prefix_parent"

                # 2c. 山口県周南市「大字徳山字馬屋」→「馬屋」・「大字徳山字大河内」→「大河内」等、
                # 字以降の小字名が自治体内の未一致「字」特徴量中で一意であり競合子町名がない場合のみ救済する。
                if matched_code is None and s_stripped and "字" in s_stripped:
                    koaza_tail = s_stripped.rsplit("字", 1)[1]
                    if (
                        len(koaza_tail) >= 2
                        and aza_tail_counts.get((m, normalize_relaxed(koaza_tail)), 0) == 1
                        and not _has_competing_child(m, koaza_tail)
                    ):
                        code = _try_direct_match(m, koaza_tail)
                        if code is not None:
                            matched_code = code
                            matched_rule = "estat_aza_koaza_tail"

        # 3. Hokkaido trailing '<digits>号' parent fallback
        # 北海道旭川市「西神楽四線四号」→「西神楽4線」(0710184)・「東鷹栖一線四号」→「東鷹栖1線」等、
        # e-Stat 末尾のみ号番号が付与され、同自治体内に競合する子号町名が存在しない場合のみ親線名へ寄せる。
        rel_name = normalize_relaxed(feat.s_name_norm)
        if matched_code is None and _STRIP_GOU_RE.search(rel_name):
            parent_rel = _STRIP_GOU_RE.sub("", rel_name)
            if len(parent_rel) >= 2 and not _has_competing_child(m, parent_rel):
                rel_hit = _match_relaxed_against_index(m, parent_rel, index)
                if rel_hit is not None and rel_hit[0]:
                    matched_code = rel_hit[0]
                    matched_rule = "hokkaido_gou_parent"

        # 4. Unit-suffix parent fallbacks (堺市 丁 / 新潟市 番町・の町 / 北海道標津町 条+方角)
        if (
            matched_code is None
            and not rel_name.endswith("丁目")
            and _STRIP_CHO_UNIT_RE.search(rel_name)
        ):
            # 4a. 大阪府堺市堺区「遠里小野町一丁〜三丁」→「遠里小野町」・南区「宮山台一丁〜三丁」→「宮山台」
            parent_rel = _STRIP_CHO_UNIT_RE.sub("", rel_name)
            if len(parent_rel) >= 2 and not _has_competing_child(m, parent_rel):
                rel_hit = _match_relaxed_against_index(m, parent_rel, index)
                if rel_hit is not None and rel_hit[0]:
                    matched_code = rel_hit[0]
                    matched_rule = "cho_unit_parent"

        if matched_code is None and _STRIP_BANCHO_NOMACHI_RE.search(rel_name):
            # 4b. 新潟市中央区「旭町通一番町/二番町」→「旭町通」・「西湊町通一ノ町」→「西湊町通」
            # （名張市「すずらん台東1番町/2番町」等は _has_competing_child で誤集約を防止）
            parent_rel = _STRIP_BANCHO_NOMACHI_RE.sub("", rel_name)
            if len(parent_rel) >= 2 and not _has_competing_child(m, parent_rel):
                rel_hit = _match_relaxed_against_index(m, parent_rel, index)
                if rel_hit is not None and rel_hit[0]:
                    matched_code = rel_hit[0]
                    matched_rule = "bancho_nomachi_parent"

        if matched_code is None and m.startswith("01"):
            # 4c. 北海道標津町「北一条東」「北一条西一丁目」→「北一条」（札幌・北見等は競合ガードで除外）
            base_jo = strip_chome(rel_name)
            jo_dir_match = _HOKKAIDO_JO_DIR_RE.match(base_jo)
            if jo_dir_match is not None:
                parent_jo = jo_dir_match.group(1)
                if len(parent_jo) >= 3 and not _has_competing_child(m, parent_jo):
                    rel_hit = _match_relaxed_against_index(m, parent_jo, index)
                    if rel_hit is not None and rel_hit[0]:
                        matched_code = rel_hit[0]
                        matched_rule = "hokkaido_jo_direction_parent"

        # 5. Iwate 地割 1:1 parent fallback (e.g. 岩手県西和賀町 下左草７７地割〜８０地割 ↔ 下左草)
        # 複数郵便番号に割れる洋野町「種市第N地割」等は len(pcs) > 1 のため自動スキップ。
        if matched_code is None:
            for s_cand in dict.fromkeys(c for c in (s_stripped, feat.s_name_norm) if len(c) >= 2):
                pcs = chiwari_strict.get((m, s_cand))
                if not pcs or len(pcs) != 1:
                    pcs = chiwari_rel.get((m, normalize_relaxed(s_cand)))
                if (
                    pcs
                    and len(pcs) == 1
                    and not any(nb.startswith(s_cand) for nb in chiwari_nonchiwari_bases.get(m, ()))
                ):
                    matched_code = next(iter(pcs))
                    matched_rule = "postal_chiwari_parent"
                    break

        # 6. Prefix-free non-字 Oaza parent fallback (e.g. 盛岡市 下太田新堰端→下太田、岩国市 美和町北中山中山→美和町北中山)
        # 複合小地域（例: 足立区「入谷町，舎人町」）や河川敷・括弧付区域（例: 大田区「多摩川河川敷（上流）」）は
        # 空間分割パイプライン (Pass S-A) へ残すため誤集約を明示抑止する。
        if matched_code is None and not any(
            tok in feat.s_name
            for tok in ("，", ",", "・", "（", "(", "河川敷", "国有林", "埋立地", "海面")
        ):
            s_target = s_stripped or feat.s_name_norm
            s_target_rel = normalize_relaxed(s_target)
            has_medial_oaza = bool(_MEDIAL_OAZA_ONLY_RE.search(s_target))
            s_target_med = _MEDIAL_OAZA_ONLY_RE.sub("", s_target) if has_medial_oaza else s_target
            s_target_med_rel = normalize_relaxed(s_target_med) if has_medial_oaza else s_target_rel
            prefix_cands: list[tuple[int, str, bool]] = []
            for b_clean, b_rel, b_med, b_med_rel, pc in postal_unique_bases.get(m, ()):
                used_medial = False
                if b_clean and len(s_target) > len(b_clean) and s_target.startswith(b_clean):
                    matched_len = len(b_clean)
                    matched_base = b_clean
                elif b_rel and len(s_target_rel) > len(b_rel) and s_target_rel.startswith(b_rel):
                    matched_len = len(b_rel)
                    matched_base = b_rel
                elif (
                    b_med
                    and (has_medial_oaza or not b_clean)
                    and len(s_target_med) > len(b_med)
                    and s_target_med.startswith(b_med)
                ):
                    matched_len = len(b_med)
                    matched_base = b_med
                    used_medial = True
                elif (
                    b_med_rel
                    and (has_medial_oaza or not b_clean)
                    and len(s_target_med_rel) > len(b_med_rel)
                    and s_target_med_rel.startswith(b_med_rel)
                ):
                    matched_len = len(b_med_rel)
                    matched_base = b_med_rel
                    used_medial = True
                else:
                    continue

                if (
                    matched_len >= 3
                    or feat.s_name_norm.startswith("大字")
                    or (
                        matched_len == 2
                        and matched_base not in _GENERIC_2CHAR_OAZA_PREFIXES
                        and sum(
                            1
                            for u in unmatched_no_lead_list.get(m, ())
                            if u.startswith(matched_base)
                        )
                        >= 2
                    )
                ):
                    prefix_cands.append((matched_len, pc, used_medial))

            if prefix_cands:
                max_len = max(length for length, _, _ in prefix_cands)
                top_hits = [(pc, um) for length, pc, um in prefix_cands if length == max_len]
                top_pcs = {pc for pc, _ in top_hits}
                if len(top_pcs) == 1:
                    matched_code = next(iter(top_pcs))
                    matched_rule = (
                        "estat_oaza_prefix_medial_oaza"
                        if any(um for _, um in top_hits)
                        else "estat_oaza_prefix_parent"
                    )
            elif cho_stem_bases.get(m):
                stem_cands: list[tuple[int, str]] = []
                for stem, stem_rel, pc in cho_stem_bases[m]:
                    if len(s_target) > len(stem) and s_target.startswith(stem):
                        stem_cands.append((len(stem), pc))
                    elif len(s_target_rel) > len(stem_rel) and s_target_rel.startswith(stem_rel):
                        stem_cands.append((len(stem_rel), pc))
                if stem_cands:
                    max_len = max(length for length, _ in stem_cands)
                    top_pcs = {pc for length, pc in stem_cands if length == max_len}
                    if len(top_pcs) == 1:
                        matched_code = next(iter(top_pcs))
                        matched_rule = "estat_oaza_prefix_cho_stem"

        if matched_code is not None:
            records_by_idx[idx] = _make_record(
                feat,
                ward_name,
                matched_code,
                "tier2_oaza_parent",
                matched_rule,
            )
        else:
            remaining.append((idx, feat))

    return remaining


def _run_muni_stem_prefix_strip(
    still_unmatched: list[tuple[int, EstatFeatureMeta]],
    postal_rows: Sequence[ParsedPostalRow],
    index: _PostalIndex,
    ward_names: Mapping[str, str],
    records_by_idx: dict[int, CrosswalkRecord],
) -> list[tuple[int, EstatFeatureMeta]]:
    """Strip municipal stem prefix on e-Stat names (e.g. 岩手県雫石町 '雫石高前田' -> '高前田')."""
    # Pass 2 (KIHON1 剥離) が KIHON1 グループ内の共通接頭辞に依拠するため、自治体中心部の各町字で
    # KIHON1 が分かれている場合に自治体名語幹（雫石町→「雫石」）を無衝突条件で剥離する。
    muni_postal_all: dict[str, set[str]] = defaultdict(set)
    for row in postal_rows:
        if row.category in ("building_floor", "remainder", "homonym_touri"):
            continue
        cands = row.expanded_towns_norm if row.expanded_towns_norm else (row.base_town_norm,)
        for cand in cands:
            if cand:
                muni_postal_all[row.municipality].add(cand)

    by_muni: dict[str, list[tuple[int, EstatFeatureMeta]]] = defaultdict(list)
    for item in still_unmatched:
        by_muni[item[1].municipality].append(item)

    remaining: list[tuple[int, EstatFeatureMeta]] = []
    for m in sorted(by_muni.keys()):
        items = by_muni[m]
        ward_name = ward_names.get(m, "")
        if not ward_name.endswith(("市", "町", "村")):
            remaining.extend(items)
            continue
        stem = normalize_text(ward_name[:-1])
        if len(stem) < 2:
            remaining.extend(items)
            continue

        # Precompute suffix conflicts against postal rows that carry OTHER prefixes
        postal_set = muni_postal_all.get(m, set())
        hits: list[tuple[int, EstatFeatureMeta, str, str, str, str]] = []
        for idx, feat in items:
            s_cand = _LEADING_OAZA_RE.sub("", feat.s_name_norm) or feat.s_name_norm
            if not s_cand.startswith(stem) or len(s_cand) <= len(stem):
                continue
            tail = s_cand[len(stem) :]
            if len(tail) < 2:
                continue
            # Ensure tail isn't also a suffix of another distinct postal town ending in tail
            if any(p != tail and p.endswith(tail) and p != s_cand for p in postal_set):
                continue
            res = _match_name_against_index(m, tail, index)
            if res is None:
                res = _match_relaxed_against_index(m, tail, index)
            if res is not None and res[0]:
                hits.append((idx, feat, res[0], res[1], res[2], res[3]))

        if len(hits) >= 3:
            matched_indices = set()
            for idx, feat, pc, _tier, _rule, conflicts in hits:
                matched_indices.add(idx)
                records_by_idx[idx] = _make_record(
                    feat,
                    ward_name,
                    pc,
                    "tier2_group_prefix_strip",
                    f"muni_stem_prefix:{stem}",
                    conflicts,
                )
            for idx, feat in items:
                if idx not in matched_indices:
                    remaining.append((idx, feat))
        else:
            remaining.extend(items)

    return remaining


def _run_pass27_postal_prefix_strip(
    still_unmatched: list[tuple[int, EstatFeatureMeta]],
    postal_rows: Sequence[ParsedPostalRow],
    ward_names: Mapping[str, str],
    records_by_idx: dict[int, CrosswalkRecord],
) -> list[tuple[int, EstatFeatureMeta]]:
    """Reverse Heisei-merger prefix stripping on Japan Post rows without collisions.

    Pass 2 (KIHON1 剥離) の対称処理として、平成合併で郵便番号側にのみ旧町村名冠称が付与されている
    自治体（例: 福井県坂井市「丸岡町山口」↔「山口」、滋賀県甲賀市「甲南町上馬杉」↔「上馬杉」、
    京都府京丹後市「峰山町橋木」↔「橋木」、岩手県奥州市「水沢佐倉河」↔「佐倉河字明神堂」、
    宮城県登米市「迫町佐沼」↔「佐沼字下田中」）を決定論的に救済する。
    剥離後に他旧町村や無冠称町名と衝突する町名（例: 「丸岡町新庄」と「坂井町新庄」）は確定せず空間解決へ委ねる。
    """
    muni_row_counts = Counter(row.municipality for row in postal_rows)
    postal_by_muni: dict[str, list[ParsedPostalRow]] = defaultdict(list)
    for row in postal_rows:
        postal_by_muni[row.municipality].append(row)

    matched_pcs_by_muni: dict[str, set[str]] = defaultdict(set)
    for rec in records_by_idx.values():
        if rec.postcode:
            matched_pcs_by_muni[rec.municipality].add(rec.postcode)

    unmatched_by_muni: dict[str, list[tuple[int, EstatFeatureMeta]]] = defaultdict(list)
    for item in still_unmatched:
        unmatched_by_muni[item[1].municipality].append(item)

    remaining: list[tuple[int, EstatFeatureMeta]] = []
    for m in sorted(unmatched_by_muni.keys()):
        items = unmatched_by_muni[m]
        ward_name = ward_names.get(m, "")
        all_rows_m = postal_by_muni.get(m, [])
        matched_pcs = matched_pcs_by_muni.get(m, set())

        unm_rows = [
            row
            for row in all_rows_m
            if row.postcode not in matched_pcs
            and row.category in ("normal", "chome_only")
            and not is_whole_municipality_ichien(row.town_raw, muni_row_counts[m])
        ]
        if len(unm_rows) < 2:
            remaining.extend(items)
            continue

        # Precompute candidate e-Stat match keys (strict + relaxed) for unmatched features
        feat_strict_keys: dict[int, tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = {}
        feat_relaxed_keys: dict[int, tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = {}
        all_feat_strict: set[str] = set()
        all_feat_rel: set[str] = set()

        for idx, feat in items:
            s_exact = feat.s_name_norm
            s_stripped = _LEADING_OAZA_RE.sub("", s_exact)
            exact_tuple = tuple(dict.fromkeys(k for k in (s_exact, s_stripped) if k))
            parent_tuple = tuple(
                dict.fromkeys(p for k in exact_tuple for p in (strip_chome(k),) if p and p != k)
            )
            aza_info = _extract_estat_oaza_candidates(s_exact)
            oaza_tuple = (
                tuple(dict.fromkeys(k for k in aza_info if k)) if aza_info is not None else ()
            )
            feat_strict_keys[idx] = (exact_tuple, parent_tuple, oaza_tuple)
            rel_exact = tuple(dict.fromkeys(normalize_relaxed(k) for k in exact_tuple if k))
            rel_parent = tuple(dict.fromkeys(normalize_relaxed(k) for k in parent_tuple if k))
            rel_oaza = tuple(dict.fromkeys(normalize_relaxed(k) for k in oaza_tuple if k))
            feat_relaxed_keys[idx] = (rel_exact, rel_parent, rel_oaza)
            all_feat_strict.update(exact_tuple + parent_tuple + oaza_tuple)
            all_feat_rel.update(rel_exact + rel_parent + rel_oaza)

        # Generate candidate prefixes from unmatched postal base towns
        prefix_rows: dict[str, list[ParsedPostalRow]] = defaultdict(list)
        for row in unm_rows:
            base = row.base_town_norm
            if not base:
                continue
            cm_match = _POSTAL_CHOMURA_PREFIX_RE.match(base)
            if cm_match is not None:
                prefix_rows[cm_match.group(1)].append(row)
            for k in range(2, min(6, len(base))):
                prefix_rows[base[:k]].append(row)

        candidate_prefixes: list[str] = []
        for pref, rows_p in prefix_rows.items():
            # 例: 宮城県登米市「津山町柳津」「津山町横山」（2町字で100%一致）等のため〇〇町/村は2件から候補化
            min_rows = 2 if pref.endswith(("町", "村")) else 5
            if len({(r.postcode, r.base_town_norm) for r in rows_p}) >= min_rows:
                candidate_prefixes.append(pref)
        candidate_prefixes.sort(key=lambda p: (-len(p), p))

        accepted_prefixes: list[str] = []
        accepted_row_sets: list[set[str]] = []
        for pref in candidate_prefixes:
            rows_p = prefix_rows[pref]
            towns_p = {r.base_town_norm for r in rows_p}
            if any(
                long_p.startswith(pref) and len(towns_p - long_towns) <= max(1, len(towns_p) // 5)
                for long_p, long_towns in zip(accepted_prefixes, accepted_row_sets, strict=False)
            ):
                continue

            strict_hit_count = 0
            rel_hit_count = 0
            local_strict_pcs: dict[str, set[str]] = defaultdict(set)
            local_rel_pcs: dict[str, set[str]] = defaultdict(set)
            for r in rows_p:
                cands = r.expanded_towns_norm if r.expanded_towns_norm else (r.base_town_norm,)
                for cand in cands:
                    if not cand.startswith(pref) or len(cand) <= len(pref):
                        continue
                    stripped = cand[len(pref) :]
                    local_strict_pcs[stripped].add(r.postcode)
                    s2 = _LEADING_OAZA_RE.sub("", stripped)
                    if s2:
                        local_strict_pcs[s2].add(r.postcode)
                        local_rel_pcs[normalize_relaxed(s2)].add(r.postcode)
                    local_rel_pcs[normalize_relaxed(stripped)].add(r.postcode)

            for idx, _ in items:
                ex_s, pa_s, oa_s = feat_strict_keys[idx]
                if any(len(local_strict_pcs.get(k, ())) == 1 for k in ex_s + pa_s + oa_s):
                    strict_hit_count += 1
                    continue
                ex_r, pa_r, oa_r = feat_relaxed_keys[idx]
                if any(len(local_rel_pcs.get(k, ())) == 1 for k in ex_r + pa_r + oa_r):
                    rel_hit_count += 1

            distinct_cnt = len({(r.postcode, r.base_town_norm) for r in rows_p})
            required_hits = 2 if (pref.endswith(("町", "村")) and distinct_cnt == 2) else 3
            if strict_hit_count + rel_hit_count >= required_hits:
                accepted_prefixes.append(pref)
                accepted_row_sets.append(towns_p)

        if not accepted_prefixes:
            remaining.extend(items)
            continue

        # Global anti-collision lookup combining all unstripped postal rows and accepted stripped rows
        global_strict: dict[str, set[tuple[str, str]]] = defaultdict(set)
        global_rel: dict[str, set[tuple[str, str]]] = defaultdict(set)

        for row in all_rows_m:
            if row.category in ("building_floor", "remainder", "homonym_touri"):
                continue
            if is_whole_municipality_ichien(row.town_raw, muni_row_counts[m]):
                continue
            cands = row.expanded_towns_norm if row.expanded_towns_norm else (row.base_town_norm,)
            for cand in cands:
                if not cand:
                    continue
                global_strict[cand].add((row.postcode, ""))
                global_rel[normalize_relaxed(cand)].add((row.postcode, ""))
                s2 = _LEADING_OAZA_RE.sub("", cand)
                if s2:
                    global_strict[s2].add((row.postcode, ""))
                    global_rel[normalize_relaxed(s2)].add((row.postcode, ""))
                # 他の「〇〇町<町名>」「〇〇村<町名>」（例: 坂井町新庄が1〜2件しかなく接頭辞候補に
                # 残らなかった場合でも、丸岡町新庄→新庄の曖昧マッチを抑止する）も衝突ガードに登録する。
                cm_match = _POSTAL_CHOMURA_PREFIX_RE.match(cand)
                if cm_match is not None and row.postcode not in matched_pcs:
                    tail = cm_match.group(2)
                    global_strict[tail].add((row.postcode, ""))
                    global_rel[normalize_relaxed(tail)].add((row.postcode, ""))
                    tail_s = _LEADING_OAZA_RE.sub("", tail)
                    if tail_s:
                        global_strict[tail_s].add((row.postcode, ""))
                        global_rel[normalize_relaxed(tail_s)].add((row.postcode, ""))

        for pref in accepted_prefixes:
            for row in prefix_rows[pref]:
                cands = (
                    row.expanded_towns_norm if row.expanded_towns_norm else (row.base_town_norm,)
                )
                for cand in cands:
                    if not cand.startswith(pref) or len(cand) <= len(pref):
                        continue
                    stripped = cand[len(pref) :]
                    global_strict[stripped].add((row.postcode, pref))
                    global_rel[normalize_relaxed(stripped)].add((row.postcode, pref))
                    s2 = _LEADING_OAZA_RE.sub("", stripped)
                    if s2:
                        global_strict[s2].add((row.postcode, pref))
                        global_rel[normalize_relaxed(s2)].add((row.postcode, pref))

        def _resolve_from_groups(
            key_groups: tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]],
            lookup: dict[str, set[tuple[str, str]]],
        ) -> tuple[str, str] | None:
            for keys in key_groups:
                hits: set[tuple[str, str]] = set()
                for k in keys:
                    hits |= lookup.get(k, set())
                if hits:
                    pcs = {pc for pc, _ in hits}
                    prefs = {p for _, p in hits if p}
                    if len(pcs) == 1 and prefs:
                        return next(iter(pcs)), sorted(prefs)[0]
                    return None
            return None

        stripped_prefix_bases: list[tuple[str, str, str]] = []
        for k, entries in global_strict.items():
            if len(k) < 2 or (len(k) == 2 and k in _GENERIC_2CHAR_OAZA_PREFIXES):
                continue
            pcs = {pc for pc, _ in entries}
            prefs = {p for _, p in entries if p}
            if len(pcs) == 1 and prefs:
                if any(
                    ok != k and ok.startswith(k) and strip_chome(ok) != k for ok in global_strict
                ):
                    continue
                stripped_prefix_bases.append((k, next(iter(pcs)), sorted(prefs)[0]))
        stripped_prefix_bases.sort(key=lambda item: (-len(item[0]), item[1], item[0]))

        for idx, feat in items:
            resolved = _resolve_from_groups(feat_strict_keys[idx], global_strict)
            if resolved is None:
                resolved = _resolve_from_groups(feat_relaxed_keys[idx], global_rel)
            if resolved is None:
                # 接頭辞剥離後の親大字名（例: 京丹後市「大宮町五十河」→「五十河新宮」）が非衝突で前方一致する場合も救済
                for s_cand in feat_strict_keys[idx][0]:
                    hits_pref = [
                        (len(k), pc, p)
                        for k, pc, p in stripped_prefix_bases
                        if len(s_cand) > len(k) and s_cand.startswith(k)
                    ]
                    if hits_pref:
                        max_l = max(pref_len for pref_len, _, _ in hits_pref)
                        top_p = {(pc, p) for pref_len, pc, p in hits_pref if pref_len == max_l}
                        if len(top_p) == 1:
                            resolved = next(iter(top_p))
                            break
            if resolved is not None:
                postcode, used_pref = resolved
                records_by_idx[idx] = _make_record(
                    feat,
                    ward_name,
                    postcode,
                    "tier2_postal_prefix_strip",
                    f"postal_prefix:{used_pref}",
                )
            else:
                remaining.append((idx, feat))

    return remaining


# A4 (M-19): 青森県平川市 (02210) 4大字限定の N:1 小字→大字集約対象マップ。
# 郵便側が小字単位（utf_ken_all.csv 列12 multi_town_flag == 1、計35行）、e-Stat 側が大字単位
# （大字広船 / 大字小国 / 大字葛川 / 大字切明）の粒度差に対し、番号ごとの全構成小字行の親名一致・
# multi_town_flag==True・multi_postcode_flag==False・兄弟番号不在・既割当非衝突・
# 親面内への他番号 MLIT 点非混入を全件検証してから親大字を採用する。
HIRAKAWA_N1_KOAZA_PARENTS: dict[tuple[str, str], str] = {
    ("02210", "0360131"): "広船",
    ("02210", "0360171"): "小国",
    ("02210", "0360172"): "葛川",
    ("02210", "0360173"): "切明",
}
HIRAKAWA_N1_TARGET_MUNIS: frozenset[str] = frozenset(m for m, _ in HIRAKAWA_N1_KOAZA_PARENTS)


def _run_pass28_hirakawa_n1_koaza_aggregate(
    still_unmatched: list[tuple[int, EstatFeatureMeta]],
    postal_rows: Sequence[ParsedPostalRow],
    ward_names: Mapping[str, str],
    records_by_idx: dict[int, CrosswalkRecord],
    feature_mlit_postcodes: Mapping[tuple[str, int], set[str]] | None = None,
) -> list[tuple[int, EstatFeatureMeta]]:
    """Aggregate Hirakawa (02210) 4-parent N:1 koaza rows onto their parent oaza feature.

    crosswalk には元フィーチャ（key_code）につき1回のみ割当を記録し、構成小字行数（N行）による
    人口多重配分を防止する。MLIT 空間検査結果（feature_mlit_postcodes）が未提供または対象
    フィーチャ未検査の場合を含め、いずれかのガード条件から逸脱した場合はフェイルクローズで自動保留とする。
    """
    if not still_unmatched or feature_mlit_postcodes is None:
        return still_unmatched

    unmatched_munis = {feat.municipality for _, feat in still_unmatched}
    target_munis = unmatched_munis & HIRAKAWA_N1_TARGET_MUNIS
    if not target_munis:
        return still_unmatched

    rows_by_muni: dict[str, list[ParsedPostalRow]] = defaultdict(list)
    rows_by_muni_pc: dict[tuple[str, str], list[ParsedPostalRow]] = defaultdict(list)
    for row in postal_rows:
        if row.municipality in target_munis:
            rows_by_muni[row.municipality].append(row)
            rows_by_muni_pc[(row.municipality, row.postcode)].append(row)

    assigned_pcs_by_muni: dict[str, set[str]] = defaultdict(set)
    assigned_oazas_by_muni: dict[str, set[str]] = defaultdict(set)
    for rec in records_by_idx.values():
        if rec.municipality not in target_munis:
            continue
        if rec.postcode:
            assigned_pcs_by_muni[rec.municipality].add(rec.postcode)
        if rec.s_name_norm:
            stripped = _LEADING_OAZA_RE.sub("", rec.s_name_norm)
            if stripped:
                assigned_oazas_by_muni[rec.municipality].add(stripped)

    unmatched_by_muni_oaza: dict[tuple[str, str], list[tuple[int, EstatFeatureMeta]]] = defaultdict(
        list
    )
    for idx, feat in still_unmatched:
        if feat.municipality in target_munis and feat.s_name_norm:
            oaza = _LEADING_OAZA_RE.sub("", feat.s_name_norm)
            if oaza:
                unmatched_by_muni_oaza[(feat.municipality, oaza)].append((idx, feat))

    matched_indices: set[int] = set()
    for (m, target_pc), parent_name in sorted(HIRAKAWA_N1_KOAZA_PARENTS.items()):
        if m not in target_munis:
            continue
        parent_norm = normalize_text(parent_name)

        # 1. Existing assignment conflict guard (postcode or parent oaza already assigned)
        if target_pc in assigned_pcs_by_muni[m] or parent_norm in assigned_oazas_by_muni[m]:
            continue

        # 2. All constituent postal rows for target_pc must be N>=2 normal koaza rows
        #    with multi_town_flag==True, multi_postcode_flag==False, and parent_norm prefix.
        pc_rows = rows_by_muni_pc.get((m, target_pc), [])
        if len(pc_rows) < 2:
            continue
        all_constituents_valid = True
        for pr in pc_rows:
            base_stripped = _LEADING_OAZA_RE.sub("", pr.base_town_norm)
            if (
                pr.category != "normal"
                or not pr.multi_town_flag
                or pr.multi_postcode_flag
                or not base_stripped.startswith(parent_norm)
                or len(base_stripped) <= len(parent_norm)
            ):
                all_constituents_valid = False
                break
        if not all_constituents_valid:
            continue

        # 3. Sibling postcode absence guard: no other non-floor/non-remainder postcode in
        #    municipality m may share parent_norm as exact name or prefix.
        has_sibling_pc = False
        for other in rows_by_muni[m]:
            if other.postcode == target_pc or other.category in ("building_floor", "remainder"):
                continue
            other_names = (
                other.base_town_norm,
                *other.expanded_towns_norm,
                *other.whole_chomes_norm,
            )
            for oname in other_names:
                ostripped = _LEADING_OAZA_RE.sub("", oname)
                if ostripped == parent_norm or ostripped.startswith(parent_norm):
                    has_sibling_pc = True
                    break
            if has_sibling_pc:
                break
        if has_sibling_pc:
            continue

        # 4. Target parent e-Stat feature lookup: must map to exactly 1 feature (1 source_row / 1 key_code)
        #    so population.py never double-counts across multiple source_rows sharing one key_code.
        cand_feats = unmatched_by_muni_oaza.get((m, parent_norm), [])
        if len(cand_feats) != 1:
            continue

        idx, feat = cand_feats[0]

        # 5. Foreign MLIT point non-contamination guard inside parent polygon (fail-closed:
        #    missing key means spatial verification did not complete -> defer).
        feat_key = (m, feat.source_row)
        if feat_key not in feature_mlit_postcodes:
            continue
        if feature_mlit_postcodes[feat_key] - {target_pc}:
            continue

        # 6. Record assignment ONCE for the single parent feature to prevent population double-counting.
        ward_name = ward_names.get(m, "")
        records_by_idx[idx] = _make_record(
            feat,
            ward_name,
            target_pc,
            "tier2_oaza_parent",
            f"hirakawa_n1_koaza_parent:{parent_norm}",
        )
        matched_indices.add(idx)
        assigned_pcs_by_muni[m].add(target_pc)
        assigned_oazas_by_muni[m].add(parent_norm)

    if not matched_indices:
        return still_unmatched
    return [(idx, feat) for idx, feat in still_unmatched if idx not in matched_indices]


def build_postal_status_records(
    crosswalk: Sequence[CrosswalkRecord],
    postal_rows: Sequence[ParsedPostalRow],
    wards: Mapping[str, str] | None = None,
    index: _PostalIndex | None = None,
    extra_matched_pieces: Sequence[tuple[str, str, str]] = (),
) -> list[PostalStatusRecord]:
    """Compute PostalStatusRecord list from resolved crosswalk and optional split pieces."""
    ward_names: dict[str, str] = dict(wards) if wards else {}
    for row in postal_rows:
        if row.municipality not in ward_names and row.city_name:
            ward_names[row.municipality] = row.city_name

    idx_obj = index if index is not None else _build_postal_index(list(postal_rows))
    matched_counts: Counter[tuple[str, str]] = Counter()
    matched_tiers: dict[tuple[str, str], set[str]] = defaultdict(set)
    banchi_deferred_town_keys: set[tuple[str, str]] = set(idx_obj["partial_chome_map"]) | set(
        idx_obj["whole_town_banchi"]
    )
    deferred_town_keys: set[tuple[str, str]] = set(banchi_deferred_town_keys)
    homonym_deferred_postcodes: set[tuple[str, str]] = set()

    all_nonfloor_by_key = idx_obj["all_nonfloor_by_key"]
    for key, codes in all_nonfloor_by_key.items():
        if len(codes) > 1:
            deferred_town_keys.add(key)

    for rec in crosswalk:
        if rec.postcode:
            matched_counts[(rec.municipality, rec.postcode)] += 1
            matched_tiers[(rec.municipality, rec.postcode)].add(rec.match_tier)
        elif rec.match_tier == "homonym_touri_deferred":
            for pc in rec.conflict_postcodes.split(";"):
                pc_clean = pc.strip()
                if pc_clean:
                    homonym_deferred_postcodes.add((rec.municipality, pc_clean))
        elif rec.match_tier == "banchi_split_deferred":
            if rec.match_rule == "unnamed_land_oaza_split":
                continue
            eff_name = rec.s_name_norm
            if rec.match_rule.startswith("kihon1_prefix:"):
                prefix = rec.match_rule.split(":", 1)[1]
                if eff_name.startswith(prefix):
                    eff_name = eff_name[len(prefix) :]
            for k in (
                (rec.municipality, rec.s_name_norm),
                (rec.municipality, strip_chome(rec.s_name_norm)),
                (rec.municipality, eff_name),
                (rec.municipality, strip_chome(eff_name)),
            ):
                deferred_town_keys.add(k)
                banchi_deferred_town_keys.add(k)

    for muni_code, postcode, tier_label in extra_matched_pieces:
        if postcode:
            matched_counts[(muni_code, postcode)] += 1
            if tier_label:
                matched_tiers[(muni_code, postcode)].add(tier_label)

    sorted_postal = sorted(
        postal_rows,
        key=lambda r: (r.municipality, r.postcode, r.town_raw),
    )
    postal_statuses: list[PostalStatusRecord] = []
    for row in sorted_postal:
        ward_name = ward_names.get(row.municipality, row.city_name)
        count = matched_counts.get((row.municipality, row.postcode), 0)
        tiers_str = ";".join(sorted(matched_tiers.get((row.municipality, row.postcode), set())))

        if row.category == "building_floor":
            status = "building_floor_excluded"
        elif row.category == "homonym_touri":
            status = "matched" if count > 0 else "homonym_touri_deferred"
        elif row.category == "banchi_split":
            # 例: 京都市下京区 川端町(その他 6008202)・上之町(その他 6008207) は
            # 同一町名の通り名保留 (homonym_touri_deferred) に吸収される兄弟郵便番号のため、
            # 実体のある番地分割待ち (banchi_split_deferred) ではなく homonym_touri_deferred へ揃える。
            if (
                count == 0
                and (row.municipality, row.postcode) in homonym_deferred_postcodes
                and (row.municipality, row.base_town_norm) not in banchi_deferred_town_keys
            ):
                status = "homonym_touri_deferred"
            elif count > 0 and (
                row.direction_suffix_filter
                or "tier2_abr_touri_spatial"
                in matched_tiers.get((row.municipality, row.postcode), set())
            ):
                status = "matched"
            else:
                status = "partial_banchi_split" if count > 0 else "banchi_split_deferred"
        elif count > 0:
            status = "matched"
        elif (row.municipality, row.base_town_norm) in deferred_town_keys or any(
            (row.municipality, exp) in deferred_town_keys for exp in row.expanded_towns_norm
        ):
            status = "banchi_split_deferred"
        else:
            status = "unmatched"

        postal_statuses.append(
            PostalStatusRecord(
                municipality=row.municipality,
                ward_name=ward_name,
                postcode=row.postcode,
                town_raw=row.town_raw,
                category=row.category,
                paren_detail=row.paren_detail,
                matched_polygon_count=count,
                match_tiers=tiers_str,
                status=status,
            )
        )
    return postal_statuses


def quarantine_suspicious_remainders(
    crosswalk: Sequence[CrosswalkRecord],
    postal_rows: Sequence[ParsedPostalRow],
    postal_status: Sequence[PostalStatusRecord],
) -> tuple[list[CrosswalkRecord], dict[str, int]]:
    """Quarantine tier3_remainder records in municipalities with unresolved named postcodes.

    同一自治体内に未マッチの通常郵便番号（高層ビル・通り名除外）が残存している場合、
    「以下に掲載がない場合」(tier3_remainder) へ小地域が流出すると実在しない郵便番号別人口の
    誤配分（例: 04213 栗原市・03215 奥州市・07205 白河市等）を招くため、根拠の弱い
    tier3_remainder を unresolved_remainder へ隔離して deferred_areas ＋ 未配分経路へ送る。
    一方、全域単一郵便番号の「○○村一円」「○○町一円」（例: 20409 平谷村・37364 直島町）と、
    未マッチ通常郵便番号が0件の自治体における正当な残余は主出力に維持する。
    """
    muni_row_counts = Counter(row.municipality for row in postal_rows)
    ichien_munis = {
        row.municipality
        for row in postal_rows
        if is_whole_municipality_ichien(row.town_raw, muni_row_counts[row.municipality])
    }
    suspicious_munis = {
        ps.municipality
        for ps in postal_status
        if ps.status == "unmatched"
        and ps.category not in ("building_floor", "remainder", "homonym_touri")
    }
    # A4 (M-19) のみを理由に既存の M-12 隔離が解除され、無関係な残余面が tier3_remainder へ
    # 流出するのを防ぐため、A4 集約が適用された自治体も M-12 隔離対象に維持する。
    a4_munis = {
        rec.municipality
        for rec in crosswalk
        if rec.match_rule.startswith("hirakawa_n1_koaza_parent:")
    }
    suspicious_munis = (suspicious_munis | a4_munis) - ichien_munis

    quarantined_features = 0
    quarantined_munis: set[str] = set()
    updated: list[CrosswalkRecord] = []

    for rec in crosswalk:
        if rec.match_tier == "tier3_remainder" and rec.municipality in suspicious_munis:
            quarantined_features += 1
            quarantined_munis.add(rec.municipality)
            updated.append(
                CrosswalkRecord(
                    municipality=rec.municipality,
                    ward_name=rec.ward_name,
                    source_row=rec.source_row,
                    key_code=rec.key_code,
                    s_name=rec.s_name,
                    s_name_norm=rec.s_name_norm,
                    postcode="",
                    match_tier="unresolved_remainder",
                    match_rule="quarantined_suspicious_remainder",
                    conflict_postcodes=rec.postcode,
                )
            )
        else:
            updated.append(rec)

    return updated, {
        "quarantined_features": quarantined_features,
        "quarantined_municipalities": len(quarantined_munis),
    }


def run_matching(
    estat_features: list[EstatFeatureMeta],
    postal_rows: list[ParsedPostalRow],
    overrides: Mapping[OverrideKey, dict[str, str]],
    wards: dict[str, str] | None = None,
    feature_mlit_postcodes: Mapping[tuple[str, int], set[str]] | None = None,
) -> tuple[list[CrosswalkRecord], list[PostalStatusRecord]]:
    """Run deterministic matching across all e-Stat features and Japan Post rows."""
    ward_names: dict[str, str] = dict(wards) if wards else {}
    for row in postal_rows:
        if row.municipality not in ward_names and row.city_name:
            ward_names[row.municipality] = row.city_name

    index = _build_postal_index(postal_rows)
    remainder_code = index["remainder_code"]
    muni_named_postcodes = index["muni_named_postcodes"]
    muni_postal_towns = _build_muni_postal_towns(postal_rows)
    homonym_touri_details: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
    for row in postal_rows:
        if row.category == "homonym_touri":
            homonym_touri_details[(row.municipality, row.base_town_norm)].append(
                (row.postcode, normalize_text(row.paren_detail))
            )
    sorted_features = sorted(
        estat_features,
        key=lambda f: (f.municipality, f.source_row, f.key_code, f.s_name),
    )

    records_by_idx: dict[int, CrosswalkRecord] = {}
    unmatched_by_group: dict[tuple[str, str], list[tuple[int, EstatFeatureMeta]]] = defaultdict(
        list
    )
    still_unmatched: list[tuple[int, EstatFeatureMeta]] = []

    # Pass 1: Tier 0 override, water/empty exclusion, and direct Tier 1 / Tier 2 / deferrals.
    for idx, feat in enumerate(sorted_features):
        m = feat.municipality
        ward_name = ward_names.get(m, "")
        ov_entry = _lookup_override(overrides, m, feat.key_code, feat.s_name, feat.s_name_norm)
        if ov_entry is not None:
            ov_code = ov_entry.get("postal_code", "").strip()
            if ov_code:
                records_by_idx[idx] = _make_record(
                    feat, ward_name, ov_code, "tier0_override", "override"
                )
            else:
                records_by_idx[idx] = _make_record(
                    feat, ward_name, "", "unmatched", "override_unmatched"
                )
            continue

        if feat.is_water_or_empty:
            records_by_idx[idx] = _make_record(
                feat, ward_name, "", "excluded_no_name", "water_or_empty"
            )
            continue

        if not feat.s_name_norm:
            # S_NAME="" のまま救済された陸地ポリゴン:
            # - 複数郵便番号を持つ自治体（島根県知夫村 32527, 熊本県湯前町 43506, 宮城県色麻町 04501,
            #   岩手県奥州市 03215 等）はいきなり remainder へ落とさず、MLIT 19.0b 大字点群による
            #   空間分割 (unnamed_land_oaza_split) へ送る。
            # - 単一「○○一円」郵便番号の7町村（平谷村 20409, 直島町 37364 等）は Pass 3 remainder へ流す。
            named_pcs = muni_named_postcodes.get(m, set())
            if len(named_pcs) >= 2:
                records_by_idx[idx] = _make_record(
                    feat,
                    ward_name,
                    "",
                    "banchi_split_deferred",
                    "unnamed_land_oaza_split",
                    ";".join(sorted(named_pcs)),
                )
                continue
            still_unmatched.append((idx, feat))
            continue

        res = _match_name_against_index(m, feat.s_name_norm, index)
        if res is not None:
            postcode, tier, rule, conflicts = res
            records_by_idx[idx] = _make_record(feat, ward_name, postcode, tier, rule, conflicts)
            continue

        if feat.kihon1:
            unmatched_by_group[(m, feat.kihon1)].append((idx, feat))
        else:
            still_unmatched.append((idx, feat))

    # Pass 2: Nationwide deterministic KIHON1 group common-prefix stripping.
    # 京都市の学区・旧村冠称（例: 下京区 有隣塩竃町→塩竈町、稚松本塩竃町→本塩竈町、
    # 右京区 嵯峨嵯峨中ノ島町→嵯峨中之島町、左京区 岩倉...）のように、同一 KIHON1 グループ内で
    # e-Stat 側のみに共通接頭辞が付与されている町名群を非衝突・過半一致条件付きで剥離する。
    for (m, _kihon1), items in sorted(unmatched_by_group.items()):
        ward_name = ward_names.get(m, "")
        if len(items) < 2:
            still_unmatched.extend(items)
            continue

        group_feats = [feat for _, feat in items]
        lcp = os.path.commonprefix([f.s_name_norm for f in group_feats])
        selected_prefix: str | None = None

        if len(lcp) >= 1:
            baseline_hits = sum(
                1
                for f in group_feats
                if _match_name_against_index(m, f.s_name_norm, index) is not None
                or _match_relaxed_against_index(m, f.s_name_norm, index) is not None
            )
            min_required = max(2, (len(group_feats) + 1) // 2)
            best_hits = 0
            best_len = 0
            for k in range(1, len(lcp) + 1):
                hits_k = sum(
                    1
                    for f in group_feats
                    if len(f.s_name_norm) > k
                    and (
                        _match_name_against_index(m, f.s_name_norm[k:], index) is not None
                        or _match_relaxed_against_index(m, f.s_name_norm[k:], index) is not None
                    )
                )
                if hits_k > best_hits:
                    best_hits = hits_k
                    best_len = k

            if best_hits > baseline_hits and (
                best_hits >= min_required
                or (baseline_hits == 0 and best_len >= 2 and best_hits >= 3)
            ):
                selected_prefix = lcp[:best_len]

        if selected_prefix is None:
            still_unmatched.extend(items)
            continue

        prefix_len = len(selected_prefix)
        for idx, feat in items:
            stripped = feat.s_name_norm[prefix_len:]
            res = _match_name_against_index(m, stripped, index) if stripped else None
            is_relaxed = False
            if res is None and stripped:
                res = _match_relaxed_against_index(m, stripped, index)
                is_relaxed = res is not None
            # Pass 2 接頭辞剥離後に括弧が残るケース:
            # 1) 京都市上京区 滋野近衛町(油小路通) / 仁和西町(天神西入) 等は括弧前が homonym_touri のため、
            #    通り名ヒントで1意特定できれば確定し、特定不能なら homonym_touri_deferred へ送って
            #    6020000 (tier3_remainder) への誤流出を防止する。
            # 2) 京都市伏見区 桃山桃山町泰長老(観月橋団地 等（DBF 切り詰め含む）は競合子町名がない場合のみ
            #    括弧前町名 (桃山町泰長老 -> 6128034) へ確定する。
            if res is None and stripped and "(" in stripped:
                before_paren, after_open = stripped.split("(", 1)
                in_paren = after_open.rstrip(")")
                if len(before_paren) >= 2:
                    paren_res = _match_name_against_index(m, before_paren, index)
                    if paren_res is None:
                        paren_res = _match_relaxed_against_index(m, before_paren, index)
                    if paren_res is not None:
                        p_code, p_tier, _p_rule, p_conflicts = paren_res
                        if p_tier == "homonym_touri_deferred":
                            hint_pcs: set[str] = set()
                            if in_paren:
                                in_paren_rel = normalize_relaxed(in_paren)
                                candidate_rows = (
                                    homonym_touri_details.get((m, before_paren))
                                    or homonym_touri_details.get((m, strip_chome(before_paren)))
                                    or ()
                                )
                                for cand_pc, detail_norm in candidate_rows:
                                    if in_paren in detail_norm or (
                                        in_paren_rel
                                        and in_paren_rel in normalize_relaxed(detail_norm)
                                    ):
                                        hint_pcs.add(cand_pc)
                            if len(hint_pcs) == 1:
                                records_by_idx[idx] = _make_record(
                                    feat,
                                    ward_name,
                                    next(iter(hint_pcs)),
                                    "tier2_group_prefix_strip",
                                    f"kihon1_prefix_touri_hint:{selected_prefix}",
                                )
                                continue
                            records_by_idx[idx] = _make_record(
                                feat,
                                ward_name,
                                "",
                                "homonym_touri_deferred",
                                f"kihon1_prefix:{selected_prefix}",
                                p_conflicts,
                            )
                            continue
                        if p_code and not _has_competing_child_in_towns(
                            muni_postal_towns, m, before_paren
                        ):
                            records_by_idx[idx] = _make_record(
                                feat,
                                ward_name,
                                p_code,
                                "tier2_group_prefix_strip",
                                f"kihon1_prefix_before_paren:{selected_prefix}",
                            )
                            continue
            if res is None:
                still_unmatched.append((idx, feat))
                continue
            postcode, tier, _rule, conflicts = res
            if postcode:
                rule = (
                    f"kihon1_prefix_relaxed:{selected_prefix}"
                    if is_relaxed
                    else f"kihon1_prefix:{selected_prefix}"
                )
                records_by_idx[idx] = _make_record(
                    feat,
                    ward_name,
                    postcode,
                    "tier2_group_prefix_strip",
                    rule,
                )
            else:
                records_by_idx[idx] = _make_record(
                    feat,
                    ward_name,
                    "",
                    tier,
                    f"kihon1_prefix:{selected_prefix}",
                    conflicts,
                )

    # Pass 2.5: Strictly 1-to-1 non-conflicting relaxed normalization fallback.
    # 例: 北海道旭川市 新富一条一丁目→新富１条、沖縄県南城市 玉城字垣花→玉城垣花、
    # 京都市右京区 嵯峨嵯峨大覚寺門前登リ町→嵯峨大覚寺門前登り町（Strict 不一致かつ1対1非衝突限定）。
    remaining_after_relaxed: list[tuple[int, EstatFeatureMeta]] = []
    for idx, feat in still_unmatched:
        m = feat.municipality
        ward_name = ward_names.get(m, "")
        res = _match_relaxed_against_index(m, feat.s_name_norm, index)
        if res is not None:
            postcode, tier, rule, conflicts = res
            records_by_idx[idx] = _make_record(feat, ward_name, postcode, tier, rule, conflicts)
        else:
            remaining_after_relaxed.append((idx, feat))
    still_unmatched = remaining_after_relaxed

    # Pass 2.6: e-Stat parenthetical district strip & 字 parent Oaza fallback
    still_unmatched = _run_pass26_oaza_parent(
        still_unmatched=still_unmatched,
        postal_rows=postal_rows,
        index=index,
        ward_names=ward_names,
        records_by_idx=records_by_idx,
        muni_postal_towns=muni_postal_towns,
    )

    # Pass 2.6b: Municipality stem prefix stripping (e.g. 岩手県雫石町 雫石高前田 -> 高前田)
    still_unmatched = _run_muni_stem_prefix_strip(
        still_unmatched=still_unmatched,
        postal_rows=postal_rows,
        index=index,
        ward_names=ward_names,
        records_by_idx=records_by_idx,
    )

    # Pass 2.7: Postal-side Heisei-merger old-municipality prefix stripping (1-to-1 collision-free)
    still_unmatched = _run_pass27_postal_prefix_strip(
        still_unmatched=still_unmatched,
        postal_rows=postal_rows,
        ward_names=ward_names,
        records_by_idx=records_by_idx,
    )

    # Pass 2.8 (M-19 / A4): Hirakawa (02210) 4-parent N:1 koaza -> oaza aggregation
    still_unmatched = _run_pass28_hirakawa_n1_koaza_aggregate(
        still_unmatched=still_unmatched,
        postal_rows=postal_rows,
        ward_names=ward_names,
        records_by_idx=records_by_idx,
        feature_mlit_postcodes=feature_mlit_postcodes,
    )

    # Pass 3: Tier 3 remainder fallback or unmatched.
    for idx, feat in still_unmatched:
        m = feat.municipality
        ward_name = ward_names.get(m, "")
        if m in remainder_code:
            records_by_idx[idx] = _make_record(
                feat, ward_name, remainder_code[m], "tier3_remainder", "remainder"
            )
        else:
            records_by_idx[idx] = _make_record(feat, ward_name, "", "unmatched", "unmatched")

    crosswalk = [records_by_idx[i] for i in range(len(sorted_features))]
    postal_statuses = build_postal_status_records(
        crosswalk=crosswalk,
        postal_rows=postal_rows,
        wards=ward_names,
        index=index,
    )
    return crosswalk, postal_statuses


def write_crosswalk_csv(records: list[CrosswalkRecord], path: Path) -> None:
    """Write deterministically sorted CrosswalkRecord rows to a UTF-8-sig CSV."""
    path.parent.mkdir(parents=True, exist_ok=True)
    header = [f.name for f in fields(CrosswalkRecord)]
    sorted_records = sorted(
        records,
        key=lambda r: (r.municipality, r.source_row, r.key_code, r.s_name),
    )
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        for rec in sorted_records:
            writer.writerow([getattr(rec, col) for col in header])


def write_postal_status_csv(records: list[PostalStatusRecord], path: Path) -> None:
    """Write deterministically sorted PostalStatusRecord rows to a UTF-8-sig CSV."""
    path.parent.mkdir(parents=True, exist_ok=True)
    header = [f.name for f in fields(PostalStatusRecord)]
    sorted_records = sorted(
        records,
        key=lambda r: (r.municipality, r.postcode, r.town_raw),
    )
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        for rec in sorted_records:
            writer.writerow([getattr(rec, col) for col in header])
