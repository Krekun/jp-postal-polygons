# Issue & PR 草案（実測検証反映版）

---

## Issue 草案

**タイトル**
```text
不完全・単一点暫定確定（3770434型等）の抑止と「完全確定」エリアとの明確な区別
```

**本文**
```markdown
## 背景・気づき
群馬県吾妻郡中之条町の `3770434`（山田（その他））を確認したところ、以下のような中途半端な状態になっていた。

- `3770434` が 1ポリゴンだけ信頼度B（`medium`）で確定している
- その横に `3770434;3770543`（吾妻郡中之条町 大字山田）の保留ポリゴンが残っている
- 一方、他所のデータでは「大字山田」全体が `3770434` 込みで表示されているケースもある

現状だと「完璧に確定できていないのに、代表点がたまたま落ちた 1ポリゴンだけ確定している」状態になっており、**普通の 100% 確定エリアとこういう怪しい・不完全なエリアを明確に区別したい**。

## 原因と全国調査の補足（`v2026.12.1` 全 110,229 エリア）
- 日本郵便データ上、`3770543 山田（寺社原、細尾）` と `3770434 山田（その他）` の 2コードに分かれるが、e-Stat 小地域ポリゴンには小字境界が無く `S_NAME = "大字山田"` の 4ポリゴンが存在する。
- 中之条町は MLIT 街区レベル (`20.0a`) が無く大字レベル (`19.0b`) にフォールバックし、「大字山田」の代表点 1点が落ちた 1ポリゴンだけが `catchall_postcode`（`3770434`）として `mlit_single_postcode` 確定、残り 3ポリゴンが保留になっていた。
- 全 47都道府県で類似事例を調査した結果、以下の内訳が判明した：
  - **パターンA（`3770434` 完全同型：単一点確定＋横に保留ポリゴン残存）**：**64件**（推計人口 65,442人）
  - **パターンB（隠れ丸呑み型：単一点確定・保留なし、だが同大字の兄弟郵便番号が未割当）**：**192件**（推計人口 255,401人、うち 15件は `is_partial=False` 扱い）
  - **パターンC（全兄弟カバー済み / 兄弟なし）**：**132件**
    - うち ①②（兄弟が別ポリゴン等で確定済み／無名大字分割）は正常なため**対象外（維持）**
    - うち ③（北海道芽室町 `0820002 北明（光勇）` のように `（その他）` 兄弟が無い単独括弧付き小字で、`0000` 残余域を飲み込むリスクあり）は要注意
  - **その他**：現在 `confidence_level = "high"` の中にも `is_partial = True` が **485件**（うち横に保留ポリゴンあり 19件）混在していた。

## 対応方針
1. **片割れ・丸呑み確定の抑止（S-14）**
   - MLIT `19.0b` 大字代表点の `oaza_catchall` のみを根拠とする場合、同一自治体・同一大字に未解決の非 catchall 領土的兄弟が残っていれば確定させず保留へ統一する（全兄弟が独立解決済みのパターンC①②や `20.0a` 街区点ルートは維持）。
2. **信頼度・網羅性・`quality_flags` の厳格分離（P-5）**
   - `high`（信頼度A）は明示 allowlist（完全一致・丁目展開・オーバーライド）かつ `is_partial=False` かつ保留競合無しのみに限定。
   - 空間推定や `direct` でも一部欠損・保留競合ありは `medium`（信頼度B）。
   - `remainder` 系、および単一点確定で未割当兄弟や単独小字残余リスクがあるエリアは `low`（信頼度C）へ降格し、`quality_flags` を Parquet / GeoJSON 双方へ出力する。
3. **地図ビューアでの可視化**
   - `viewer/release.html` で信頼度バッジ（A/B/C）と網羅性バッジ（`一部収録` / `全域収録`）を分離表示し、`信頼度（A/B/C）` 色分けモードを追加する。

## 受け入れ条件
- [x] `3770434` のような未解決兄弟ありの `19.0b` catchall-only 確定が抑止され、保留へ統一されること
- [x] パターンC①②（例：一関市 `中里（その他）`）や京都市 `20.0a` 単一収束など正当なケースが壊れないこと
- [x] `high` に `is_partial=True` や保留競合ありエリアが混入せず、`quality_flags` が Parquet / GeoJSON に反映されること
- [x] `accuracy_report.md` に 30秒要約・日本語ラベル・都道府県名・品質ゲート解説が入り、利用者が直感的に読めること
- [x] `v2026.12.2` 全国全件ビルド（品質ゲート 7/7 PASS）および README / Viewer / ステージング数値が同期されていること
- [x] `pytest` / `ruff` / `ty` がすべてパスし、`docs/special-rules-catalog.md` にルールが記録されていること
```

---

## PR 草案

**タイトル**
```text
fix: 19.0b catchall 単独確定の抑止・信頼度/網羅性の明確分離・accuracy_report 刷新（v2026.12.2）
```

**本文**
```markdown
Closes #<issue-number>

## 概要
`3770434`（群馬県吾妻郡中之条町 山田（その他））型の「MLIT `19.0b` 大字代表点 1点だけで 1ポリゴンだけ確定し、横に保留ポリゴンが残る／未割当小字を丸呑みする」挙動を抑止し、完全確定（`high`）と空間推定・一部収録（`medium`）・暫定/要注意（`low`）をデータおよび地図ビューア上で明確に区別できるようにしました。

## 主な変更点
- **Layer 1（`src/jp_postal_polygons/split_banchi.py` / S-14）**
  - `_build_unresolved_non_catchall_siblings()` により処理前の凍結スナップショットを構築。
  - `_resolve_oaza_points_for_feature()` でマッチ点の由来（`koaza_exact` / `koaza_suffix` / `single_conflict` / `oaza_catchall`）を判別し、**全点が `oaza_catchall` のみ**かつ**同一自治体・同一大字に未解決の非 catchall 領土的兄弟が残存する**場合は `[]` を返して保留へ統一。
  - 全兄弟が独立解決済みのパターンC①②、MLIT `20.0a` 街区点ルート、`unnamed_land_oaza_split` は維持。
- **Layer 2（`src/jp_postal_polygons/cli.py`, `src/jp_postal_polygons/exporter.py` / P-5）**
  - `_derive_confidence_level()` を弱根拠最優先＋`_HIGH_CONFIDENCE_TIERS` 明示 allowlist 方式へ刷新。
    - `low`：`tier3_remainder` / `unnamed_land_remainder_fallback`（混合アグリゲート含む）、または単一点確定（`mlit_single_postcode` / `single_conflict_postcode`）＋`unmapped_sibling_postcode` / `standalone_koaza_remainder_risk`。
    - `medium`：空間推定・分割手法、または `is_partial=True` / `deferred_conflict_present`。
    - `high`：全構成要素が `_HIGH_CONFIDENCE_TIERS` かつ `is_partial=False` かつ保留競合無しのみ。
  - `export_distribution()` で `stats.quality_flags` と `area.quality_flags` を union・重複排除・ソートして Parquet および GeoJSON の両方へ出力（既存経路でのフラグ欠落を修正）。
- **Layer 3（`viewer/release.html`）**
  - `#colorMode` に `信頼度（A/B/C）` を追加。
  - 選択カードで信頼度バッジ（A/B/C）と網羅性バッジ（`一部収録` / `全域収録`）を分離表示し、`quality_flags` に応じた日本語理由を表示。
- **精度レポートの全面刷新（`src/jp_postal_polygons/exporter.py`）**
  - `_write_accuracy_report()` を刷新し、冒頭に「このレポートの要点（30秒で分かるポイント）」・用語集を追加。
  - 85行以上あったセミコロン結合の手法一覧を根拠の強さに応じた6分類＋信頼度 `high`/`medium`/`low` 解説へ整理し、生の組み合わせ表や全指標は `<details>` に格納。
  - 保存則・重なり検査・品質ゲートに「何を確かめ、何を防ぐのか」の日本語説明を追加し、都道府県別サマリーに県名（`01 北海道`〜`47 沖縄県`）と全国合計行を追加。
  - `scripts/package_release.py` が参照する `` `postal_coverage_pct`: **91.13** `` 等の機械可読形式は維持。
- **全国ビルド `v2026.12.2` 反映・ドキュメント・ガードレール**
  - `README.md`, `README.en.md`, `viewer/guide.html`, `viewer/release.html`, `viewer/unmapped.html`, `viewer/unmapped_data.js`, `wrangler.jsonc`, `scripts/package_release.py`, `tests/test_release_packaging.py` を `v2026.12.2` および最新実測値へ更新。
  - `AGENTS.md` にビルド・梱包前後のブランチ／`HEAD`・`metadata.json` (`git_commit`) 突合ルールを追記。
- **テスト・ドキュメント**
  - `tests/test_confidence_and_partial_guard.py` を追加（中之条町 `3770434` 抑止、一関市パターンC①維持、信頼度判定・混合アグリゲート、`exporter.py` の `quality_flags` union）。
  - `docs/special-rules-catalog.md` に `S-14`・`P-5` を追記。

## アプローチ選択の理由・却下した代替案
- **採用理由**：
  - 凍結スナップショットによる町単位の未解決兄弟チェックにより、処理順に依存しない決定論性を保ちながらパターンA/B のみを安全に抑止し、正常なパターンC①②を壊さないようにした。
  - `direct` で一部欠損があるケース（例：4丁目 exact＋5丁目保留）は `high` から外しつつも、`tier3_remainder` と同一の `low` ではなく `medium`＋`一部収録` バッジとして表現する方が実態に合うと判断した。
- **却下した代替案**：
  - `mlit_single_postcode` の一律廃止：京都市等の `20.0a` 街区点による正当な単一収束やパターンC①②まで失われるため却下。
  - フィーチャ内のみの小字点チェック：別ポリゴンで兄弟小字がすでに `direct` 解決済みのパターンC①を誤って抑止してしまうため却下。

## 検証結果（実データビルド Before `v2026.12.1` vs After 含む）
### 1. 単体・結合テスト / 静的解析
- `uv run pytest -v`：**232 passed**（`accuracy_report.md` 刷新前の全件テスト）
- `uv run pytest tests/test_release_packaging.py tests/test_confidence_and_partial_guard.py -v`：**16 passed**（最終編集後）
- `uvx ruff check .`：**0 errors**
- `uvx ruff format --check .`：**0 diffs**
- `uvx ty check`：**0 errors**
- `uv run python scripts/publish_hf.py --staging-dir dist/release-staging/v2026.12.2/huggingface --tag v2026.12.2 --dry-run`：**PASS**（12 files / 279.65 MiB）

### 2. 実データビルド前後差分（`jp-postal fetch --include-oaza` → `jp-postal export-dist`）
- **群馬県全域（`--pref 10`、35自治体）**：`areas=1,440→1,437`, `deferred=8→11`, `overlaps=0 (0 m2)`, `conservation_violations=0`
  - `10421` 中之条町 `3770434 山田（その他）`：確定側から除外され、`大字山田` 4ポリゴンすべてが `deferred_areas`（`3770434;3770543`）へ統一
  - `10421` 中之条町 `3770433 折田（その他）`：確定側から除外され、`大字折田` 5ポリゴンすべてが `deferred_areas`（`3770433;3770544`）へ統一
  - `10425` 嬬恋村 `3771524 鎌原（その他）`：確定側から除外され、`deferred_areas` へ統一
  - `10449` みなかみ町 `3791404 相俣`・`3791409 湯宿温泉`・`3791411 新巻`（パターンC②）：ジオメトリ・確定状態（`medium`, `mlit_single_postcode`）無傷で維持
  - `high & is_partial=True`：`1件 → 0件`
- **代表ピン留め5自治体（`01637` 芽室町・`01235` 石狩市・`03209` 一関市・`13223` 武蔵村山市・`16210` 南砺市）**：`areas=547→546`, `deferred=16→17`, `overlaps=0 (0 m2)`, `conservation_violations=0`
  - `01637` 芽室町 `0820078 渋山（その他）`（パターンB）：確定側から除外され保留へ統一
  - `01637` 芽室町 `0820002 北明（光勇）`・`0820003 西士狩（国見）`（パターンC③）：`medium` → `low` (`is_partial=True`, `standalone_koaza_remainder_risk`)
  - `01235` 石狩市 `0613361 八幡（その他）`（旧 `high & is_partial=True`）：`high` → `medium` (`is_partial=True`, `deferred_conflict_present`)
  - `03209` 一関市 `0210002 中里（その他）`・`13223` 武蔵村山市 `2080032 三ツ木（１〜５丁目）`（パターンC①）：無傷で維持
  - `16210` 南砺市 `9391561 福野`（パターンB・旧 `is_partial=False` 抜け）：`medium / is_partial=False` → `low / is_partial=True` (`unmapped_sibling_postcode`)
  - `high & is_partial=True`：`19件 → 0件`
- **京都市（`--region kyoto_city`、11区）**：`areas=4,640`（変化なし）, `deferred=92`（変化なし）, `overlaps=0 (0 m2)`, `conservation_violations=0`
  - `20.0a` 街区点単一収束・ABR 通り名解決を維持しつつ、`high & is_partial=True`：`1件 → 0件`

### 3. 全国 47都道府県一括ビルド前後差分（`v2026.12.1` → `v2026.12.2`）
- **主出力エリア数**：`110,229` → **`110,163`**（`-66`、うち `is_partial=true`: `1,186` → **`1,146`**）
- **信頼度内訳**：
  - `high`: `101,155` → **`100,669`**（`-486`）
  - `medium`: `8,644` → **`8,846`**（`+202`）
  - `low`: `430` → **`648`**（`+218`）
- **保留・未解決ポリゴン**：`3,952` → **`4,020`**（`+68`、うち `banchi_split_unresolvable`: `261` → `329`）
- **品質ゲート**：**7/7 PASS**（`conservation_violations=0`, `same_municipality_overlap_pair_count=0`, `postal_resolvable_coverage_pct=93.81%`）
```
