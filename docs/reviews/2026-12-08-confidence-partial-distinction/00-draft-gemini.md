You are reviewing a design proposal for `jp-postal-polygons` (deterministic Japanese 7-digit postal code polygon generator, Python >= 3.11).
Please review this proposal critically and answer the 3 questions at the end. Do NOT edit any files.

## Background & Measured Nationwide Findings (v2026.12.1: 110,229 areas, 3,952 deferred)
Case study: Gunma-ken Nakanojo-machi (`10421`):
- `utf_ken_all.csv` has `3770543 山田（寺社原、細尾）` and `3770434 山田（その他）`.
- e-Stat 2020 has 4 polygons all named `S_NAME = "大字山田"` (no koaza boundaries).
- MLIT `20.0a` has 0 points, so `split_banchi.py::_resolve_oaza_points_for_feature()` falls back to MLIT `19.0b`, which has only 1 representative point for `大字山田`.
- Because `not has_numeric_bans` and `rule.catchall_postcode == "3770434"`, that 1 point receives `3770434`, causing ONLY the 1 polygon containing that point to be resolved as `mlit_single_postcode` (`confidence_level="medium"`, `is_partial=True`), while the other 3 `大字山田` polygons stay `banchi_split_unresolvable` (`conflict_postcodes="3770434;3770543"`).

Nationwide audit of all 388 `mlit_single_postcode` areas:
- Pattern A (exact `3770434`-type: `mlit_single_postcode` + deferred polygon(s) still citing this postcode): **64 areas** (pop 65,442; 47 are `（その他）`; all 64 have `is_partial=True`).
- Pattern B (hidden swallow: `mlit_single_postcode` + NO deferred polygon, BUT sibling postcode on same `base_town` is unmapped): **192 areas** (pop 255,401; 148 are `（その他）`; 15 even have `is_partial=False`, e.g., `9391561 福野` while `9391562 福野（浦町）` is unmapped).
- Pattern C (all siblings mapped or no siblings): **132 areas** — mostly legitimate (e.g. `2080032 三ツ木（１〜５丁目）` with `2080033` mapped, or `3791404 相俣` unnamed-land oaza split). Exception C-3: standalone paren-koaza with no `（その他）` sibling (e.g. Hokkaido Memuro `0820002 北明（光勇）` where remainder is `0820000`, marked `is_partial=True`).
- Additionally, across ALL 110,229 areas:
  - `confidence_level="high"` currently contains **485 areas with `is_partial=True`** (19 of which also have deferred polygons citing them).
  - Non-`mlit_single_postcode` areas with deferred polygons citing them: **54 areas** (`voronoi` 25, `direct` 17, `unnamed_land_remainder_fallback` 7, `override_direct` 2, `abr_touri_direct` 2, `mlit_oaza_spatial_voronoi` 1).

User requirement:
- Keep Pattern C-1 and C-2 untouched (out of scope, they are legitimate).
- Clearly distinguish true 100% deterministic areas (`high`) from suspect/incomplete ones (Pattern A, Pattern B, Pattern C-3, `is_partial=True`, deferred-conflict-present).

## Proposed Design (2 Layers)

### Layer 1: Guard MLIT 19.0b catchall-only resolution in `src/jp_postal_polygons/split_banchi.py`
In `_resolve_oaza_points_for_feature()` (lines 579-591):
- Currently, when a `19.0b` point matches the parent town (`cand_keys`) and `rule.catchall_postcode` exists and `not has_numeric_bans`, it unconditionally assigns `rule.catchall_postcode`.
- Proposed change: Do NOT allow a `19.0b` oaza catchall-only point (`rule.catchall_postcode`) to resolve a feature unless at least one non-catchall sibling postcode (`koaza_tokens` or `conflict_codes`) was ALSO matched inside the same feature (or across the municipality's deferred features for that town? Wait — evaluate feature-level vs town-level!).
- Specifically: if all matched `19.0b` points inside a feature came solely from the `rule.catchall_postcode` fallback branch (zero explicit `koaza_tokens` matches), return `[]` so the feature stays `banchi_split_unresolvable` instead of resolving 1 arbitrary polygon (Pattern A) or swallowing unmapped koaza siblings (Pattern B).
- Note: Do NOT break `test_kyoto_city_voronoi_and_single_postcode_resolution` (which uses `20.0a` block points, not `19.0b` fallback) or `unnamed_land_oaza_split` (separate function `_resolve_unnamed_land_oaza_points`).

### Layer 2: Strict `confidence_level`, `is_partial`, `quality_flags`, and Viewer distinction
1. In `src/jp_postal_polygons/cli.py`:
   - Compute `deferred_conflict_keys: set[tuple[str, str]]` from `deferred_records` (`(muni, pc)` for each `pc` in `conflict_postcodes`).
   - Compute `unmapped_sibling_keys: set[tuple[str, str]]` from `postal_status`: for each `(muni, base_town)` (excluding `building_floor` and `remainder`), if a postcode is mapped but another sibling postcode sharing the exact same `base_town` in `muni` is unmapped (`status in ("unmatched", "banchi_split_deferred", "homonym_touri_deferred")`), flag `(muni, pc)`.
     - Careful: only apply `unmapped_sibling` downgrade when the mapped postcode used `mlit_single_postcode` / `single_conflict_postcode` (or always as a `quality_flag` / `is_partial`? Evaluate!).
   - Update `is_partial`: include `deferred_conflict_keys` (and for `mlit_single_postcode` / `single_conflict_postcode`, include `unmapped_sibling_keys`).
   - Update `_derive_confidence_level(match_tier_str, split_methods, *, is_partial=False, has_deferred_conflict=False, has_unmapped_sibling_on_single=False)`:
     - `low`: if `tier3_remainder` / `unnamed_land_remainder_fallback`, OR `is_partial`, OR `has_deferred_conflict`, OR `has_unmapped_sibling_on_single`.
     - `medium`: if any spatial/split method (`voronoi`, `mlit_oaza_*`, `abr_*`, `tier2_oaza_spatial`, `tier2_abr_touri_spatial`, `mlit_single_postcode`, `single_conflict_postcode`) and NOT `low`.
     - `high`: ONLY `direct` / `override_direct` (exact/chome/override) AND NOT `is_partial` AND NOT `has_deferred_conflict`.
   - Record deterministic `quality_flags` (semicolon-joined, existing Parquet column) such as `partial_coverage`, `deferred_conflict_present`, `unmapped_sibling_postcode` without breaking existing Parquet/GeoJSON schema.
2. In `viewer/release.html` (and `viewer/shared.css` if needed):
   - Surface `confidence_level` clearly on the selected area card & popup (e.g., 確定(A) / 空間推定(B) / 一部・暫定(C) badge) and optionally a confidence color mode in `#colorMode` so users can visually separate 100% deterministic areas from suspect/partial ones.

## Review Questions
1. **Blind spots & false positives/negatives**: In Layer 1 (`_resolve_oaza_points_for_feature`), could suppressing catchall-only `19.0b` points break any legitimate Pattern C-1/C-2 cases (e.g., where `19.0b` has 1 point in polygon 1 for `（その他）` and polygon 2 was already matched directly to `（沢田）` via `match.py`)? Should the guard check whether ALL non-catchall sibling postcodes are already resolved/mapped, rather than only checking inside the single feature?
2. **Contradictions / over-constraints in Layer 2**: Should `is_partial=True` on a `direct` area (e.g., 485 areas where 1-4 chome are exact `direct` and 5 chome is deferred) be downgraded all the way to `low` (same tier as `tier3_remainder`), or should `high` -> `medium` vs `low` be differentiated? And what about `unmapped_sibling_keys` when the sibling is a `direct`-excluded or `building_floor` or `paren_no_boundary` building/complex (like `雇用促進住宅`)?
3. **Top 3 concrete improvements**: Give your top 3 concrete, actionable refinements to make this design rock-solid, deterministic, and minimal-risk before we implement it.