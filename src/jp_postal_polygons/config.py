"""Project configuration, constants, and nationwide region resolution."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT_DIR: Path = Path(__file__).resolve().parents[2]
RAW_DIR: Path = ROOT_DIR / "data" / "raw"
MANIFEST_PATH: Path = ROOT_DIR / "data" / "manifest.json"
SPECIAL_MANIFEST_PATH: Path = ROOT_DIR / "data" / "special_manifest.json"
REGIONS_CONFIG_PATH: Path = ROOT_DIR / "config" / "regions.json"
SOURCES_CONFIG_PATH: Path = ROOT_DIR / "config" / "sources.json"
MUNICIPALITY_CROSSWALK_PATH: Path = ROOT_DIR / "config" / "municipality_crosswalk.csv"
OVERRIDES_DIR: Path = ROOT_DIR / "config" / "overrides"
AUDIT_REJECTED_PATH: Path = ROOT_DIR / "config" / "audit" / "rejected.csv"
OUTPUT_ROOT: Path = ROOT_DIR / "output"
REGIONS_INDEX_PATH: Path = OUTPUT_ROOT / "regions_index.json"

POSTAL_URLS: list[str] = [
    "https://www.post.japanpost.jp/service/search/zipcode/download/utf/zip/utf_ken_all.zip",
    "https://www.post.japanpost.jp/zipcode/dl/utf/zip/utf_ken_all.zip",
]

JIGYOSYO_URL: str = (
    "https://www.post.japanpost.jp/service/search/zipcode/download/office/zip/jigyosyo.zip"
)

ESTAT_URL_TEMPLATE: str = (
    "https://www.e-stat.go.jp/gis/statmap-search/data"
    "?dlserveyId={survey_id}&code={city_code}&coordSys=1&format=shape&downloadType=5&datum=2011"
)

MLIT_ISJ_URL_TEMPLATE: str = (
    "https://nlftp.mlit.go.jp/isj/dls/data/{version}/{pref_code}000-{version}.zip"
)
MLIT_OAZA_ISJ_URL_TEMPLATE: str = (
    "https://nlftp.mlit.go.jp/isj/dls/data/{version}/{pref_code}000-{version}.zip"
)
ABR_TOWN_URL_TEMPLATE: str = (
    "https://data.address-br.digital.go.jp/mt_town/pref/mt_town_pref{pref_code}.csv.zip"
)
ABR_TOWN_POS_URL_TEMPLATE: str = (
    "https://data.address-br.digital.go.jp/mt_town_pos/pref/mt_town_pos_pref{pref_code}.csv.zip"
)


@dataclass(frozen=True)
class SourcesConfig:
    """Versioned dataset source configuration loaded from config/sources.json."""

    estat_year: int
    estat_survey_id: str
    estat_raw_subdir: str
    estat_manifest_key: str
    mlit_isj_version: str
    mlit_isj_raw_subdir: str
    mlit_oaza_isj_version: str
    mlit_oaza_isj_raw_subdir: str
    release_schema_version: str
    algorithm_version: str
    abr_town_raw_subdir: str = "abr_town"
    abr_town_pos_raw_subdir: str = "abr_town_pos"


def load_sources_config(path: Path = SOURCES_CONFIG_PATH) -> SourcesConfig:
    """Load dataset source versions and directory configuration from JSON."""
    if not path.is_file():
        raise FileNotFoundError(f"Sources config not found: {path}")

    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Sources config must be a JSON object: {path}")

    required_keys = (
        "estat_year",
        "estat_survey_id",
        "estat_raw_subdir",
        "estat_manifest_key",
        "mlit_isj_version",
        "mlit_isj_raw_subdir",
        "mlit_oaza_isj_version",
        "mlit_oaza_isj_raw_subdir",
        "release_schema_version",
        "algorithm_version",
    )
    missing = [key for key in required_keys if key not in raw]
    if missing:
        raise ValueError(f"Sources config {path} missing required keys: {', '.join(missing)}")

    return SourcesConfig(
        estat_year=int(raw["estat_year"]),
        estat_survey_id=str(raw["estat_survey_id"]),
        estat_raw_subdir=str(raw["estat_raw_subdir"]),
        estat_manifest_key=str(raw["estat_manifest_key"]),
        mlit_isj_version=str(raw["mlit_isj_version"]),
        mlit_isj_raw_subdir=str(raw["mlit_isj_raw_subdir"]),
        mlit_oaza_isj_version=str(raw["mlit_oaza_isj_version"]),
        mlit_oaza_isj_raw_subdir=str(raw["mlit_oaza_isj_raw_subdir"]),
        release_schema_version=str(raw["release_schema_version"]),
        algorithm_version=str(raw["algorithm_version"]),
        abr_town_raw_subdir=str(raw.get("abr_town_raw_subdir", "abr_town")),
        abr_town_pos_raw_subdir=str(raw.get("abr_town_pos_raw_subdir", "abr_town_pos")),
    )


_DEFAULT_SOURCES_CONFIG: SourcesConfig = load_sources_config()
ESTAT_SURVEY_ID: str = _DEFAULT_SOURCES_CONFIG.estat_survey_id
MLIT_ISJ_VERSION: str = _DEFAULT_SOURCES_CONFIG.mlit_isj_version
MLIT_OAZA_ISJ_VERSION: str = _DEFAULT_SOURCES_CONFIG.mlit_oaza_isj_version


@dataclass(frozen=True)
class RegionSpec:
    """Normalized specification of a target geographic build region."""

    region_id: str
    label: str
    pref_codes: tuple[str, ...]
    municipality_codes: tuple[str, ...]


def _normalize_pref_code(pref_code: str) -> str:
    """Normalize and validate a 2-digit Japanese prefecture code."""
    normalized = str(pref_code).strip().zfill(2)
    if not (normalized.isascii() and normalized.isdigit() and len(normalized) == 2):
        raise ValueError(f"Invalid prefecture code: {pref_code!r}")
    if not (1 <= int(normalized) <= 47):
        raise ValueError(f"Prefecture code out of range (01-47): {pref_code!r}")
    return normalized


def _normalize_municipality_code(city_code: str) -> str:
    """Normalize and validate a 5-digit JIS municipality code."""
    normalized = str(city_code).strip().zfill(5)
    if not (normalized.isascii() and normalized.isdigit() and len(normalized) == 5):
        raise ValueError(f"Invalid municipality code: {city_code!r}")
    return normalized


def load_regions(path: Path = REGIONS_CONFIG_PATH) -> dict[str, RegionSpec]:
    """Load region presets from JSON config deterministically."""
    if not path.is_file():
        raise FileNotFoundError(f"Regions config not found: {path}")

    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Regions config must be a JSON object: {path}")

    regions: dict[str, RegionSpec] = {}
    for region_id in sorted(raw.keys()):
        entry = raw[region_id]
        if not isinstance(entry, dict):
            raise ValueError(f"Region entry {region_id!r} must be an object")
        label = str(entry.get("label") or region_id)
        pref_codes = tuple(sorted({_normalize_pref_code(p) for p in entry.get("pref_codes", [])}))
        raw_munis = entry.get("municipality_codes") or []
        municipality_codes = tuple(sorted({_normalize_municipality_code(m) for m in raw_munis}))
        if not pref_codes:
            raise ValueError(f"Region {region_id!r} must define non-empty pref_codes")
        regions[region_id] = RegionSpec(
            region_id=region_id,
            label=label,
            pref_codes=pref_codes,
            municipality_codes=municipality_codes,
        )
    return regions


def _extract_municipalities_for_prefs_from_postal(
    pref_codes: Sequence[str],
    postal_zip_path: Path,
) -> tuple[str, ...]:
    """Extract sorted unique 5-digit municipality codes for prefectures from utf_ken_all.zip."""
    pref_set = {_normalize_pref_code(p) for p in pref_codes}
    if not pref_set:
        raise ValueError("pref_codes must not be empty")
    if not postal_zip_path.is_file():
        prefs_label = ", ".join(sorted(pref_set))
        raise FileNotFoundError(
            f"Postal archive required to resolve prefecture(s) {prefs_label}: {postal_zip_path}"
        )

    munis: set[str] = set()
    with zipfile.ZipFile(postal_zip_path, "r") as zf:
        csv_names = [name for name in zf.namelist() if Path(name).name.lower() == "utf_ken_all.csv"]
        if not csv_names:
            raise FileNotFoundError(f"utf_ken_all.csv not found inside {postal_zip_path}")
        target_name = sorted(csv_names)[0]
        with zf.open(target_name, "r") as raw_fh:
            reader = csv.reader(io.TextIOWrapper(raw_fh, encoding="utf-8-sig", newline=""))
            for row in reader:
                if not row:
                    continue
                code = row[0].strip()
                if len(code) == 5 and code.isascii() and code.isdigit() and code[:2] in pref_set:
                    munis.add(code)

    if not munis:
        prefs_label = ", ".join(sorted(pref_set))
        raise ValueError(
            f"No municipalities found for prefecture(s) {prefs_label} in {postal_zip_path}"
        )
    return tuple(sorted(munis))


def _extract_pref_municipalities_from_postal(
    pref_code: str,
    postal_zip_path: Path,
) -> tuple[str, ...]:
    """Extract sorted unique 5-digit municipality codes for a prefecture from utf_ken_all.zip."""
    return _extract_municipalities_for_prefs_from_postal((pref_code,), postal_zip_path)


def resolve_region(
    region: str | None = None,
    pref: str | None = None,
    municipalities: list[str] | None = None,
    postal_zip_path: Path | None = None,
) -> RegionSpec:
    """Resolve a target RegionSpec from preset name, prefecture code, or municipality list."""
    selectors = [
        name
        for name, present in (
            ("region", bool(region)),
            ("pref", bool(pref)),
            ("municipalities", bool(municipalities)),
        )
        if present
    ]
    if len(selectors) != 1:
        raise ValueError("Specify exactly one of region, pref, or municipalities")

    if region:
        regions = load_regions()
        if region not in regions:
            available = ", ".join(sorted(regions.keys()))
            raise ValueError(f"Unknown region {region!r}. Available: {available}")
        spec = regions[region]
        if spec.municipality_codes == ():
            zip_path = postal_zip_path or (RAW_DIR / "utf_ken_all.zip")
            munis = _extract_municipalities_for_prefs_from_postal(spec.pref_codes, zip_path)
            return RegionSpec(
                region_id=spec.region_id,
                label=spec.label,
                pref_codes=spec.pref_codes,
                municipality_codes=munis,
            )
        return spec

    if municipalities:
        munis = tuple(sorted({_normalize_municipality_code(m) for m in municipalities}))
        pref_codes = tuple(sorted({m[:2] for m in munis}))
        if len(munis) <= 3:
            region_id = "muni_" + "_".join(munis)
            label = f"市区町村 ({', '.join(munis)})"
        else:
            digest = hashlib.sha256(",".join(munis).encode("ascii")).hexdigest()[:8]
            region_id = f"muni_{munis[0]}_n{len(munis)}_{digest}"
            label = f"市区町村 ({len(munis)}件: {munis[0]} ほか)"
        return RegionSpec(
            region_id=region_id,
            label=label,
            pref_codes=pref_codes,
            municipality_codes=munis,
        )

    assert pref is not None
    norm_pref = _normalize_pref_code(pref)
    zip_path = postal_zip_path or (RAW_DIR / "utf_ken_all.zip")
    munis = _extract_pref_municipalities_from_postal(norm_pref, zip_path)
    return RegionSpec(
        region_id=f"pref_{norm_pref}",
        label=f"都道府県 {norm_pref}",
        pref_codes=(norm_pref,),
        municipality_codes=munis,
    )


def estat_url(city_code: str, survey_id: str = ESTAT_SURVEY_ID) -> str:
    """Build e-Stat census boundary shapefile download URL for a municipality."""
    norm_city = _normalize_municipality_code(city_code)
    return ESTAT_URL_TEMPLATE.format(survey_id=survey_id, city_code=norm_city)


def mlit_isj_url(pref_code: str, version: str = MLIT_ISJ_VERSION) -> str:
    """Build MLIT ISJ street-level reference point archive URL for a prefecture."""
    norm_pref = _normalize_pref_code(pref_code)
    return MLIT_ISJ_URL_TEMPLATE.format(version=version, pref_code=norm_pref)


def mlit_oaza_isj_url(pref_code: str, version: str = MLIT_OAZA_ISJ_VERSION) -> str:
    """Build MLIT Oaza ISJ reference point archive URL for a prefecture."""
    norm_pref = _normalize_pref_code(pref_code)
    return MLIT_OAZA_ISJ_URL_TEMPLATE.format(version=version, pref_code=norm_pref)


def abr_town_url(pref_code: str) -> str:
    """Build Digital Agency ABR town master archive URL for a prefecture."""
    norm_pref = _normalize_pref_code(pref_code)
    return ABR_TOWN_URL_TEMPLATE.format(pref_code=norm_pref)


def abr_town_pos_url(pref_code: str) -> str:
    """Build Digital Agency ABR town representative point archive URL for a prefecture."""
    norm_pref = _normalize_pref_code(pref_code)
    return ABR_TOWN_POS_URL_TEMPLATE.format(pref_code=norm_pref)


def override_paths_for_prefs(pref_codes: tuple[str, ...]) -> list[Path]:
    """Return sorted per-prefecture override CSV paths for the given prefecture codes."""
    normalized = sorted({_normalize_pref_code(p) for p in pref_codes})
    return [OVERRIDES_DIR / f"{pref}.csv" for pref in normalized]


def output_dir_for_region(region_id: str) -> Path:
    """Return deterministic output directory path for a region_id."""
    return OUTPUT_ROOT / region_id
