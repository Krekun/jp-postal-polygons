# Synthesis: 不完全・単一点暫定確定（3770434型等）の抑止と信頼度・網羅性の明確分離

- **日時**: 2026-12-08
- **レビュー**: [00-draft-gemini.md](00-draft-gemini.md) / [02-review-codex.md](02-review-codex.md)（GPT-6.2-Astra）

## 採用した主要決定（Astra レビュー反映）

1. **Layer 1（`split_banchi.py` / S-14）**:
   - `19.0b` 大字フォールバックのガードは「フィーチャ内小字有無」ではなく、**「特徴量の根拠が `oaza_catchall` のみ」かつ「凍結スナップショット上で同一自治体・同一 `base_town_norm` に未解決の非 catchall 領土的兄弟が残存する」場合のみ抑止**する。
   - これにより `3770434 山田（その他）` の片割れ確定（Pattern A）や `19.0b` 丸呑み（Pattern B）を防ぎつつ、兄弟が独立解決済みの Pattern C-1/C-2（例：`中里（沢田）` 解決済みの `中里（その他）`）、`20.0a` 街区点ルート、`unnamed_land_oaza_split` を完全に維持する。
2. **Layer 2（`cli.py` + `exporter.py` / P-5）**:
   - `_derive_confidence_level()` は弱根拠最優先＋`high` 明示 allowlist 方式にする。
   - `high`：全構成要素が `_HIGH_CONFIDENCE_TIERS`（`direct` / `override_direct`）かつ `is_partial=False` かつ `has_deferred_conflict=False`。
   - `medium`：空間推定・分割、または `direct` だが `is_partial=True` / `has_deferred_conflict=True`（例：4丁目 exact + 5丁目保留）。
   - `low`：`tier3_remainder` / `unnamed_land_remainder_fallback`（混合アグリゲート含む）、または `mlit_single_postcode` / `single_conflict_postcode` で `unmapped_sibling_postcode` もしくは `standalone_koaza_remainder_risk`（Pattern C-3 `北明（光勇）` 型）がある場合。
   - `exporter.py` で `stats.quality_flags` と `area.quality_flags` を union・重複排除・ソートして Parquet と GeoJSON の両方へ出力する。
3. **Layer 3（`viewer/release.html`）**:
   - 信頼度バッジ（`high`/`medium`/`low`）と網羅性バッジ（`一部収録`/`全域収録`）を分離表示し、`#colorMode` に `confidence` モードを追加する。
