# Special Postcodes Core Invariance Baseline (Issue #14 / Phase 0)

本ドキュメントは、Issue #14（高層ビル階層別・大口事業所個別番号・私書箱の点データ別ファイル提供）において、既存の主系成果物を一切汚さないための不変性回帰ゲート（A〜F）の基準仕様と検証手順を定義します。

## 分離契約（Core Isolation Contract）

- **実行経路**: 独立サブコマンド `jp-postal export-special` のみで生成し、既存の `build` / `export-dist` / `export-db` からは呼び出さない。
- **Python モジュール境界**: `src/jp_postal_polygons/special_postcodes/` 配下に隔離し、`cli.py` の専用サブコマンド内でのみ遅延 import する。主系モジュール（`match.py`, `split_banchi.py`, `population.py`, `crosswalk.py`, `exporter.py`, `analytics_db.py` 等）からの直接・間接 import を `tests/test_special_isolation.py` の AST 検査で禁止する。
- **出力境界（兄弟ディレクトリ）**: 主成果物は `dist/{version}/`、特殊成果物は兄弟ディレクトリ `dist/special-postcodes/{version}/` に出力する（既存 `exporter.py` の `rglob("*")` チェックサム汚染防止のため `dist/{version}/special/` は禁止）。
- **データ境界**: 特殊側テーブルに人口・世帯数・面積按分率・統計面積列を持たせない。主系 6 Parquet・6 SQL ビュー・重複面積検査（同一自治体 0 m²）・カバレッジ分母/分子・品質ゲート・`analytics.duckdb` を変更しない。

## 不変性回帰ゲート A〜F

| ゲート | 検証内容 | 実行方法 |
|---|---|---|
| **A. 書き込み境界** | 特殊 export・包装の前後で主系 `dist/{version}/` 全ファイル（`checksums.sha256`, `views.sql` 含む）の相対パス・サイズ・SHA-256 が完全一致 | `uv run python scripts/verify_core_invariance.py compare --baseline <base> --candidate <cand> --mode exact` |
| **B. 主ビルドの変更前後** | 同一入力・環境で変更前後の主ビルドを実行し、6 Parquet・GeoJSON・`views.sql` の SHA-256 完全一致と、`metadata.json` の来歴フィールド（`git_commit` 等）以外の完全一致を検証 | `uv run python scripts/verify_core_invariance.py compare --baseline <base> --candidate <cand> --mode build` |
| **C. 内容と統計** | 6 Parquet ごとのスキーマ・行数・型付き行多重集合ハッシュ（浮動小数点 IEEE 754 ビット列・WKB・NULL 含む）と、人口・世帯数・保存則・重複 0 m²・品質ゲート測定値の一致 | `verify_core_invariance.py` により自動検証 |
| **D. SQL・分析 DB** | 6 コアビュー（`v_postal_areas`, `v_prefecture_summary`, `v_tier_summary`, `v_postcode_candidates`, `v_unallocated_population_by_reason`, `v_population_conservation_check`）の列型・行数・順序非依存ハッシュの一致 | `verify_core_invariance.py` により自動検証 |
| **E. 配布互換性** | 同一主 dist から `--include-special` OFF/ON で包装し、既存 GitHub 4 ペイロード・`site/` 全ファイル・HF 既存データ/SQL の完全一致と、OFF=5 アセット / ON=6 アセットを検証 | `uv run python scripts/verify_core_invariance.py check-packaging --staging-off <off> --staging-on <on> --version <ver>` |
| **F. 特殊側の再現性** | 同一入力 2 回生成のバイト一致、PK `(source, source_sha256, source_row)` 一意性、`sum(summary.record_count) == 明細行数`、非 NULL 点数一致、`update_code=='5'` ゼロ件、`(geometry IS NULL) == (location_precision == 'unlocated')` を検証 | `uv run python scripts/verify_core_invariance.py check-special --special-dir <a_dir> --special-dir-b <b_dir>` |

## 基準スナップショット作成

```bash
uv run python scripts/verify_core_invariance.py snapshot \
  --dist-dir dist/<version> \
  --out <baseline.json>
```

> 既存の基準 JSON への自動上書きは禁止されています（既存パスを指定すると終了コード 2 で拒否されます）。
