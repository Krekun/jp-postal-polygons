"""JIS-scoped 5-tier geocoding for special postcodes (block -> town -> postal_area -> municipality -> unlocated)."""

from __future__ import annotations

import csv
import io
import math
import re
import unicodedata
import zipfile
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pyarrow.parquet as pq
import shapely
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from jp_postal_polygons.config import SourcesConfig, load_sources_config
from jp_postal_polygons.crosswalk import MunicipalityCrosswalk, load_municipality_crosswalk
from jp_postal_polygons.normalize import normalize_relaxed, normalize_text
from jp_postal_polygons.spatial_abr import load_abr_town_points
from jp_postal_polygons.special_postcodes.schema import validate_point_coords
from jp_postal_polygons.split_banchi import resolve_mlit_ward_municipality

_CHOME_NUM_RE = re.compile(r"^(.+?)([0-9]+)丁目$")
_LEADING_BLOCK_RE = re.compile(r"^([0-9]+)(?:[-－−丁目番地号の\s(（]|$)")
_CHOME_IN_DETAIL_RE = re.compile(r"^([0-9]+)丁目(.*)$")
_CHOME_HYPHEN_DETAIL_RE = re.compile(r"^([0-9]+)[-－−]([0-9]+)(?:[-－−]([0-9]+))?")
_HYPHEN_CHARS_RE = re.compile(r"[‐‑‒–—―ー−－]")
_SPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class GeocodeResult:
    """Resolved location metadata for a special postcode record."""

    lon: float | None
    lat: float | None
    location_precision: str
    geocode_method: str
    location_ref: str | None
    geocode_reason: str
    parent_postcode: str | None


def _is_valid_japan_point(lon: float, lat: float) -> bool:
    if not (math.isfinite(lon) and math.isfinite(lat)):
        return False
    if lon == 0.0 and lat == 0.0:
        return False
    return 120.0 <= lon <= 155.0 and 20.0 <= lat <= 47.0


def _pick_unique_coord(
    candidates: list[tuple[float, float, str]],
) -> tuple[float, float, str] | None:
    """Return a single coordinate if all candidates agree within ~1e-5 deg, else None (ambiguous)."""
    if not candidates:
        return None
    rounded_map: dict[tuple[float, float], str] = {}
    for lon, lat, ref in candidates:
        rlon, rlat = round(lon, 5), round(lat, 5)
        key = (rlon, rlat)
        if key not in rounded_map:
            rounded_map[key] = ref
    if len(rounded_map) != 1:
        return None
    # Deterministic: pick first sorted by ref
    lon, lat, ref = sorted(candidates, key=lambda item: (item[2], item[0], item[1]))[0]
    rlon, rlat = validate_point_coords(lon, lat)
    return rlon, rlat, ref


def normalize_detail_key(detail_raw: str | None) -> str | None:
    """Normalize address_detail_raw for matching while preserving range symbol '～'."""
    if detail_raw is None:
        return None
    stripped = detail_raw.strip()
    if not stripped:
        return None
    # Preserve '～' before NFKC/hyphen normalization
    placeholder = "\ue000"
    s = stripped.replace("～", placeholder).replace("~", placeholder)
    s = unicodedata.normalize("NFKC", s)
    s = _SPACE_RE.sub("", s)
    # Normalize hyphens between digits to ASCII '-'
    s = re.sub(r"(?<=[0-9])[‐‑‒–—―−－](?=[0-9])", "-", s)
    s = s.replace(placeholder, "～")
    return s or None


def extract_town_and_block(
    town_key: str | None,
    detail_key: str | None,
) -> tuple[str | None, str | None]:
    """Extract (chome_or_town_key, block_number) without reusing a bare first number as both."""
    if not town_key:
        return None, None
    has_chome = bool(_CHOME_NUM_RE.match(town_key))
    if not detail_key:
        return town_key, None

    if has_chome:
        m_blk = _LEADING_BLOCK_RE.match(detail_key)
        return town_key, (m_blk.group(1) if m_blk else None)

    # town_key does NOT end with N丁目; check if detail_key starts with N丁目 or N-M
    m_chome = _CHOME_IN_DETAIL_RE.match(detail_key)
    if m_chome:
        chome_town = f"{town_key}{m_chome.group(1)}丁目"
        rest = m_chome.group(2).lstrip("-")
        m_blk = _LEADING_BLOCK_RE.match(rest)
        return chome_town, (m_blk.group(1) if m_blk else None)

    m_hy = _CHOME_HYPHEN_DETAIL_RE.match(detail_key)
    if m_hy:
        # e.g. town='丸の内', detail='1-2-3' -> try '丸の内1丁目' + block '2' (never reuse '1' as both)
        chome_town = f"{town_key}{m_hy.group(1)}丁目"
        return chome_town, m_hy.group(2)

    # Single bare number without chome: do NOT reuse as both chome and block; use as block on town_key
    m_blk = _LEADING_BLOCK_RE.match(detail_key)
    return town_key, (m_blk.group(1) if m_blk else None)


@dataclass
class ReferenceGeocodeIndex:
    """In-memory JIS-scoped reference index for 5-tier geocoding."""

    # Priority 1: (muni, town_norm, block_num) -> list[(lon, lat, ref)]
    mlit_blocks: dict[tuple[str, str, str], list[tuple[float, float, str]]] = field(
        default_factory=lambda: defaultdict(list)
    )
    # Priority 2a: (muni, town_norm) -> list[(lon, lat, ref)]
    mlit_oaza: dict[tuple[str, str], list[tuple[float, float, str]]] = field(
        default_factory=lambda: defaultdict(list)
    )
    # Priority 2b: (muni, town_norm) -> list[(lon, lat, ref)]
    abr_towns: dict[tuple[str, str], list[tuple[float, float, str]]] = field(
        default_factory=lambda: defaultdict(list)
    )
    # Town name dictionary per JIS (for extracting town prefix when town_raw is empty)
    muni_town_names: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    # General postal town -> set of postcodes per JIS
    general_postcodes_by_town: dict[tuple[str, str], set[str]] = field(
        default_factory=lambda: defaultdict(set)
    )
    # Priority 3: (muni, parent_postcode) -> (lon, lat, ref)
    parent_polygon_points: dict[tuple[str, str], tuple[float, float, str]] = field(
        default_factory=dict
    )
    # Priority 4: muni -> (lon, lat, ref)
    municipality_points: dict[str, tuple[float, float, str]] = field(default_factory=dict)
    # Provenance of loaded reference datasets
    loaded_sources: dict[str, object] = field(default_factory=dict)

    def finalize_dictionaries(self) -> None:
        """Build deduplicated longest-first town name lists per municipality."""
        by_muni: dict[str, set[str]] = defaultdict(set)
        for muni, town in self.mlit_oaza:
            if town:
                by_muni[muni].add(town)
        for muni, town in self.abr_towns:
            if town:
                by_muni[muni].add(town)
        for muni, town in self.general_postcodes_by_town:
            if town:
                by_muni[muni].add(town)
        self.muni_town_names = {
            muni: sorted(names, key=lambda n: (-len(n), n)) for muni, names in by_muni.items()
        }

    def infer_town_from_detail(
        self, municipality_code: str, detail_key: str
    ) -> tuple[str | None, str | None]:
        """When town_raw is empty, match a known town prefix for the same JIS in detail_key."""
        if not detail_key or detail_key[0].isdigit():
            return None, detail_key
        detail_norm = normalize_text(detail_key)
        candidates = self.muni_town_names.get(municipality_code, [])
        matches = [t for t in candidates if detail_norm.startswith(t)]
        if not matches:
            return None, detail_key
        best_len = len(matches[0])
        longest = [t for t in matches if len(t) == best_len]
        if len(longest) != 1:
            return None, detail_key
        town = longest[0]
        rest = detail_norm[len(town) :].lstrip("-")
        return town, (rest or None)

    def lookup_parent_postcode(
        self,
        municipality_code: str,
        town_key: str | None,
        explicit_parent: str | None = None,
    ) -> str | None:
        """Resolve a unique general parent_postcode within the same JIS."""
        if explicit_parent:
            return explicit_parent
        if not town_key:
            return None
        pcs = self.general_postcodes_by_town.get((municipality_code, town_key))
        if pcs and len(pcs) == 1:
            return next(iter(pcs))
        # Also try stripping trailing N丁目 to match parent base town
        m = _CHOME_NUM_RE.match(town_key)
        if m:
            base_pcs = self.general_postcodes_by_town.get((municipality_code, m.group(1)))
            if base_pcs and len(base_pcs) == 1:
                return next(iter(base_pcs))
        return None

    def geocode(
        self,
        *,
        municipality_code: str,
        town_key: str | None,
        detail_key: str | None,
        explicit_parent_postcode: str | None = None,
        explicit_block_ref: str | None = None,
        skip_block: bool = False,
        missing_state: str | None = None,
    ) -> GeocodeResult:
        """Run strict 5-tier JIS-scoped geocoding with ambiguity downgrade."""
        parent_pc = self.lookup_parent_postcode(
            municipality_code, town_key, explicit_parent=explicit_parent_postcode
        )

        # Explicit block_ref (format: "town_norm:block_num") from config/special_buildings.csv
        if explicit_block_ref and ":" in explicit_block_ref:
            ref_town, ref_blk = explicit_block_ref.split(":", 1)
            cands = self.mlit_blocks.get(
                (municipality_code, normalize_text(ref_town), ref_blk.strip()), []
            )
            picked = _pick_unique_coord(cands)
            if picked is not None:
                lon, lat, ref = picked
                return GeocodeResult(
                    lon=lon,
                    lat=lat,
                    location_precision="block",
                    geocode_method="mlit_20_0a_block",
                    location_ref=ref,
                    geocode_reason="matched",
                    parent_postcode=parent_pc,
                )

        downgrade_reason = missing_state or "no_match"

        # Priority 1: block (MLIT 20.0a)
        # Never strip an explicit chome to fall back to a bare-town block with the same number.
        if town_key and detail_key and not skip_block:
            eff_town, blk_num = extract_town_and_block(town_key, detail_key)
            if eff_town and blk_num:
                cands = self.mlit_blocks.get((municipality_code, eff_town, blk_num), [])
                if cands:
                    picked = _pick_unique_coord(cands)
                    if picked is not None:
                        lon, lat, ref = picked
                        return GeocodeResult(
                            lon=lon,
                            lat=lat,
                            location_precision="block",
                            geocode_method="mlit_20_0a_block",
                            location_ref=ref,
                            geocode_reason="matched",
                            parent_postcode=parent_pc,
                        )
                    downgrade_reason = "ambiguous"

        # Priority 2: town (MLIT 19.0b -> ABR)
        if town_key:
            eff_town, _ = extract_town_and_block(town_key, detail_key)
            town_candidates = [t for t in dict.fromkeys((eff_town, town_key)) if t]
            for cand_town in town_candidates:
                oaza_cands = self.mlit_oaza.get((municipality_code, cand_town), [])
                if oaza_cands:
                    picked = _pick_unique_coord(oaza_cands)
                    if picked is not None:
                        lon, lat, ref = picked
                        reason = (
                            missing_state
                            if missing_state in ("missing_detail", "missing_town")
                            else ("matched" if skip_block or not detail_key else downgrade_reason)
                        )
                        return GeocodeResult(
                            lon=lon,
                            lat=lat,
                            location_precision="town",
                            geocode_method="mlit_19_0b_oaza",
                            location_ref=ref,
                            geocode_reason=reason,
                            parent_postcode=parent_pc,
                        )
                    downgrade_reason = "ambiguous"

                abr_cands = self.abr_towns.get((municipality_code, cand_town), [])
                if abr_cands:
                    picked = _pick_unique_coord(abr_cands)
                    if picked is not None:
                        lon, lat, ref = picked
                        reason = (
                            missing_state
                            if missing_state in ("missing_detail", "missing_town")
                            else ("matched" if skip_block or not detail_key else downgrade_reason)
                        )
                        return GeocodeResult(
                            lon=lon,
                            lat=lat,
                            location_precision="town",
                            geocode_method="abr_town",
                            location_ref=ref,
                            geocode_reason=reason,
                            parent_postcode=parent_pc,
                        )
                    downgrade_reason = "ambiguous"

        # Priority 3: parent_polygon_surface (same JIS + unique parent_postcode in core Parquet)
        if parent_pc:
            poly_pt = self.parent_polygon_points.get((municipality_code, parent_pc))
            if poly_pt is not None:
                lon, lat, ref = poly_pt
                return GeocodeResult(
                    lon=lon,
                    lat=lat,
                    location_precision="postal_area",
                    geocode_method="parent_polygon_surface",
                    location_ref=ref,
                    geocode_reason=missing_state or downgrade_reason,
                    parent_postcode=parent_pc,
                )

        # Priority 4: municipality_surface
        muni_pt = self.municipality_points.get(municipality_code)
        if muni_pt is not None:
            lon, lat, ref = muni_pt
            return GeocodeResult(
                lon=lon,
                lat=lat,
                location_precision="municipality",
                geocode_method="municipality_surface",
                location_ref=ref,
                geocode_reason=missing_state or downgrade_reason,
                parent_postcode=parent_pc,
            )

        # Priority 5: unlocated
        return GeocodeResult(
            lon=None,
            lat=None,
            location_precision="unlocated",
            geocode_method="none",
            location_ref=None,
            geocode_reason=missing_state or downgrade_reason,
            parent_postcode=parent_pc,
        )


def _load_core_polygon_points(
    core_dist_dir: Path,
    target_munis: set[str] | None,
    index: ReferenceGeocodeIndex,
) -> None:
    """Read core japan_postal_areas.parquet (+ deferred_areas.parquet) read-only for Priority 3 & 4."""
    areas_path = core_dist_dir / "japan_postal_areas.parquet"
    if not areas_path.is_file():
        raise FileNotFoundError(f"Core japan_postal_areas.parquet not found: {areas_path}")

    areas_tbl = pq.read_table(areas_path, columns=["municipality_code", "postal_code", "geometry"])
    muni_geoms: dict[str, list[BaseGeometry]] = defaultdict(list)

    munis = areas_tbl.column("municipality_code").to_pylist()
    pcs = areas_tbl.column("postal_code").to_pylist()
    wkbs = areas_tbl.column("geometry").to_pylist()

    for muni, pc, wkb in zip(munis, pcs, wkbs, strict=True):
        if target_munis is not None and muni not in target_munis:
            continue
        if not wkb:
            continue
        geom = shapely.from_wkb(wkb)
        if geom.is_empty:
            continue
        rep = geom.representative_point()
        if _is_valid_japan_point(rep.x, rep.y):
            rlon, rlat = validate_point_coords(rep.x, rep.y)
            index.parent_polygon_points[(muni, pc)] = (rlon, rlat, f"postal_area:{muni}:{pc}")
        muni_geoms[muni].append(geom)

    deferred_path = core_dist_dir / "deferred_areas.parquet"
    if deferred_path.is_file():
        def_tbl = pq.read_table(deferred_path, columns=["municipality", "geometry"])
        d_munis = def_tbl.column("municipality").to_pylist()
        d_wkbs = def_tbl.column("geometry").to_pylist()
        for muni, wkb in zip(d_munis, d_wkbs, strict=True):
            if target_munis is not None and muni not in target_munis:
                continue
            if not wkb:
                continue
            geom = shapely.from_wkb(wkb)
            if not geom.is_empty:
                muni_geoms[muni].append(geom)

    for muni, geoms in sorted(muni_geoms.items()):
        merged = unary_union(geoms)
        if merged.is_empty:
            continue
        rep = merged.representative_point()
        if _is_valid_japan_point(rep.x, rep.y):
            rlon, rlat = validate_point_coords(rep.x, rep.y)
            index.municipality_points[muni] = (rlon, rlat, f"municipality:{muni}")


def _load_mlit_oaza_into_index(
    raw_dir: Path,
    pref_codes: Sequence[str],
    target_munis: set[str] | None,
    city_name_to_muni: dict[tuple[str, str], str],
    sources: SourcesConfig,
    municipality_crosswalk: MunicipalityCrosswalk | None,
    index: ReferenceGeocodeIndex,
) -> int:
    """Load MLIT 19.0b oaza/chome reference points into *index*, applying municipality crosswalk."""
    loaded = 0
    subdir = raw_dir / sources.mlit_oaza_isj_raw_subdir
    ver = sources.mlit_oaza_isj_version
    old_ward_by_code = (
        {
            r.old_municipality: r.old_ward_name
            for r in municipality_crosswalk.rules
            if r.old_ward_name
        }
        if municipality_crosswalk is not None
        else {}
    )
    ward_to_code_by_pref: dict[str, dict[str, str]] = defaultdict(dict)
    for (p, cname), mcode in city_name_to_muni.items():
        ward_to_code_by_pref[p][cname] = mcode

    for pref in sorted(set(pref_codes)):
        zip_path = subdir / f"{pref}000-{ver}.zip"
        if not zip_path.is_file():
            continue
        ward_to_code = ward_to_code_by_pref.get(pref, {})
        with zipfile.ZipFile(zip_path, "r") as zf:
            csv_names = sorted(n for n in zf.namelist() if n.lower().endswith(".csv"))
            for csv_name in csv_names:
                with zf.open(csv_name, "r") as raw_fh:
                    reader = csv.reader(
                        io.TextIOWrapper(raw_fh, encoding="cp932", errors="replace", newline="")
                    )
                    header = next(reader, None)
                    if not header:
                        continue
                    col_idx = {name.strip().strip('"'): i for i, name in enumerate(header)}
                    i_muni = col_idx.get("市区町村コード")
                    i_city = col_idx.get("市区町村名")
                    i_town = col_idx.get("大字町丁目名")
                    i_lat = col_idx.get("緯度")
                    i_lon = col_idx.get("経度")
                    i_code = col_idx.get("大字町丁目コード")
                    if None in (i_muni, i_town, i_lat, i_lon):
                        continue
                    assert i_muni is not None and i_town is not None
                    assert i_lat is not None and i_lon is not None
                    for row in reader:
                        if len(row) <= max(i_muni, i_town, i_lat, i_lon):
                            continue
                        raw_muni = row[i_muni].strip().zfill(5)
                        town_name = normalize_text(row[i_town])
                        if not town_name:
                            continue
                        muni = raw_muni
                        if municipality_crosswalk is not None and municipality_crosswalk.rules:
                            in_target = target_munis is None or raw_muni in target_munis
                            if not in_target or raw_muni in old_ward_by_code:
                                ward_hint = old_ward_by_code.get(raw_muni) or (
                                    row[i_city].strip()
                                    if (i_city is not None and len(row) > i_city)
                                    else ""
                                )
                                if ward_hint:
                                    resolved = resolve_mlit_ward_municipality(
                                        ward_hint, town_name, municipality_crosswalk, ward_to_code
                                    )
                                    if resolved:
                                        muni = resolved
                        if target_munis is not None and muni not in target_munis:
                            continue
                        try:
                            lat = float(row[i_lat])
                            lon = float(row[i_lon])
                        except ValueError:
                            continue
                        if not _is_valid_japan_point(lon, lat):
                            continue
                        code = (
                            row[i_code].strip()
                            if (i_code is not None and len(row) > i_code)
                            else ""
                        )
                        ref = f"mlit19b:{code}" if code else f"mlit19b:{muni}:{town_name}"
                        index.mlit_oaza[(muni, town_name)].append((lon, lat, ref))
                        loaded += 1
    return loaded


def _load_mlit_blocks_into_index(
    raw_dir: Path,
    pref_codes: Sequence[str],
    target_munis: set[str] | None,
    city_name_to_muni: dict[tuple[str, str], str],
    sources: SourcesConfig,
    municipality_crosswalk: MunicipalityCrosswalk | None,
    index: ReferenceGeocodeIndex,
) -> int:
    """Load MLIT 20.0a block-level reference points into *index*, applying municipality crosswalk."""
    loaded = 0
    subdir = raw_dir / sources.mlit_isj_raw_subdir
    ver = sources.mlit_isj_version
    ward_to_code_by_pref: dict[str, dict[str, str]] = defaultdict(dict)
    for (p, cname), mcode in city_name_to_muni.items():
        ward_to_code_by_pref[p][cname] = mcode

    for pref in sorted(set(pref_codes)):
        zip_path = subdir / f"{pref}000-{ver}.zip"
        if not zip_path.is_file():
            continue
        ward_to_code = ward_to_code_by_pref.get(pref, {})
        with zipfile.ZipFile(zip_path, "r") as zf:
            csv_names = sorted(n for n in zf.namelist() if n.lower().endswith(".csv"))
            for csv_name in csv_names:
                with zf.open(csv_name, "r") as raw_fh:
                    reader = csv.reader(
                        io.TextIOWrapper(raw_fh, encoding="cp932", errors="replace", newline="")
                    )
                    header = next(reader, None)
                    if not header:
                        continue
                    col_idx = {name.strip().strip('"'): i for i, name in enumerate(header)}
                    i_city = col_idx.get("市区町村名")
                    i_town = col_idx.get("大字・丁目名")
                    i_blk = col_idx.get("街区符号・地番")
                    i_lat = col_idx.get("緯度")
                    i_lon = col_idx.get("経度")
                    if None in (i_city, i_town, i_blk, i_lat, i_lon):
                        continue
                    assert i_city is not None and i_town is not None and i_blk is not None
                    assert i_lat is not None and i_lon is not None
                    max_i = max(i_city, i_town, i_blk, i_lat, i_lon)
                    for row in reader:
                        if len(row) <= max_i:
                            continue
                        city_name = row[i_city].strip()
                        town_name = normalize_text(row[i_town])
                        blk = unicodedata.normalize("NFKC", row[i_blk].strip())
                        if not town_name or not blk:
                            continue
                        muni = city_name_to_muni.get((pref, city_name))
                        if (
                            not muni
                            and municipality_crosswalk is not None
                            and municipality_crosswalk.rules
                        ):
                            muni = resolve_mlit_ward_municipality(
                                city_name, town_name, municipality_crosswalk, ward_to_code
                            )
                        if not muni:
                            continue
                        if target_munis is not None and muni not in target_munis:
                            continue
                        try:
                            lat = float(row[i_lat])
                            lon = float(row[i_lon])
                        except ValueError:
                            continue
                        if not _is_valid_japan_point(lon, lat):
                            continue
                        ref = f"mlit20a:{muni}:{town_name}:{blk}"
                        index.mlit_blocks[(muni, town_name, blk)].append((lon, lat, ref))
                        loaded += 1
    return loaded


def build_reference_index(
    *,
    core_dist_dir: Path,
    raw_dir: Path,
    pref_codes: Sequence[str],
    target_munis: set[str] | None,
    city_name_to_muni: dict[tuple[str, str], str],
    general_postcodes_by_town: dict[tuple[str, str], set[str]],
    sources: SourcesConfig | None = None,
    use_abr: bool = False,
    municipality_crosswalk: MunicipalityCrosswalk | None = None,
) -> ReferenceGeocodeIndex:
    """Build complete JIS-scoped ReferenceGeocodeIndex from core dist + MLIT + optional ABR."""
    cfg = sources or load_sources_config()
    cw = municipality_crosswalk or load_municipality_crosswalk()

    index = ReferenceGeocodeIndex()
    for k, pcs in general_postcodes_by_town.items():
        index.general_postcodes_by_town[k].update(pcs)

    _load_core_polygon_points(core_dist_dir, target_munis, index)
    block_count = _load_mlit_blocks_into_index(
        raw_dir, pref_codes, target_munis, city_name_to_muni, cfg, cw, index
    )
    oaza_count = _load_mlit_oaza_into_index(
        raw_dir, pref_codes, target_munis, city_name_to_muni, cfg, cw, index
    )

    abr_count = 0
    if use_abr:
        muni_set = target_munis or set(index.municipality_points.keys())
        abr_pts = load_abr_town_points(raw_dir, pref_codes, muni_set, sources=cfg)
        for pt in abr_pts:
            if not _is_valid_japan_point(pt.lon, pt.lat):
                continue
            town_norm = f"{pt.oaza_cho_norm}{pt.chome_norm}" if pt.chome_norm else pt.oaza_cho_norm
            if not town_norm:
                continue
            ref = f"abr:{pt.municipality}:{pt.machiaza_id}"
            index.abr_towns[(pt.municipality, town_norm)].append((pt.lon, pt.lat, ref))
            relaxed = normalize_relaxed(town_norm)
            if relaxed and relaxed != town_norm:
                index.abr_towns[(pt.municipality, relaxed)].append((pt.lon, pt.lat, ref))
            abr_count += 1

    index.finalize_dictionaries()
    index.loaded_sources = {
        "mlit_20_0a_version": cfg.mlit_isj_version,
        "mlit_20_0a_points": block_count,
        "mlit_19_0b_version": cfg.mlit_oaza_isj_version,
        "mlit_19_0b_points": oaza_count,
        "abr_enabled": use_abr,
        "abr_points": abr_count,
        "parent_polygons": len(index.parent_polygon_points),
        "municipality_surfaces": len(index.municipality_points),
    }
    return index
