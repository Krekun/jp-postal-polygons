# AGENTS.md — jp-postal-polygons

Deterministic nationwide generator of Japanese 7-digit estimated postal code polygons and census statistics (Python >= 3.11, `uv`).

## Commands
- **Setup**: `uv sync`
- **Test**: `uv run pytest -v`
- **Lint / Format / Typecheck**: `uvx ruff check .`, `uvx ruff format --check .`, `uvx ty check`
- **Fetch / Build (sample region)**: `uv run jp-postal fetch --region tokyo23 --include-oaza` / `uv run jp-postal build --region tokyo23`

## Layout
- `src/jp_postal_polygons/` — Core matching, splitting, CLI (`jp-postal`)
- `tests/` — Pytest suite
- `config/` — Dictionaries & overrides (e.g., `itaiji_dic.json`)
- `docs/` — Guides, `special-rules-catalog.md`, `audit/`
- `viewer/` — Web map viewer
- `data/`, `output/`, `dist/` — Inputs, local outputs, release artifacts (do not commit generated data blindly)

## Invariants
- Preserve deterministic builds and auditability across all 47 prefectures.
- Record any region-specific exception, data anomaly, or matching workaround in `docs/` (`docs/special-rules-catalog.md` and `docs/README.md`) in addition to code comments.
- Before running `export-dist` or release packaging (`scripts/package_release.py`), always verify `git branch --show-current` and `git rev-parse HEAD` match the intended branch/commit (especially after any wait or user prompt), and verify `dist/<version>/metadata.json` (`git_commit`) matches `HEAD` immediately after build.
