# DuckDB でのデータ確認・SQL 分析ガイド

> **このガイドについて**  
> **jp-postal-polygons** が出力する郵便番号ポリゴン・面積按分テーブル・検証メトリクスを、**DuckDB**（Python API または DuckDB CLI）から手早く確認・集計・空間検索するための実践ガイドです。

---

## 1. 2つの DuckDB 環境の違いと自動格納の仕組み

本プロジェクトには、用途の異なる **2種類の DuckDB 分析環境** があります。目的に応じて使い分けてください。

| 比較項目 | 全国配布版（Parquet ＋ `views.sql`） | ローカル検証用 DB（`output/analytics.duckdb`） |
|---|---|---|
| **配置場所** | `dist/v2026.12/`（一般形式: `dist/vYYYY.MM/`） | `output/analytics.duckdb` |
| **対象範囲** | 全国47都道府県（または `export-dist` 指定地域） | ローカルで `build` 済みの地域のみ（例：`tokyo23`, `kyoto_city`） |
| **主な用途** | **分析・GIS・配布用の正本データ**（人口推計・面積按分・ポリゴン幾何・未配分監査） | **ビルド検証・開発デバッグ用**（カバー率・ボロノイ点一致率・未マッチ内訳の地域比較） |
| **ジオメトリ列** | あり（GeoParquet 1.1 `GEOMETRY('OGC:CRS84')` ＋ `bbox`） | なし（数値・属性サマリーのみ。面積 `area_m2` と代表点 `rep_lon` / `rep_lat` を保持） |
| **人口・世帯按分** | あり（`population_est`, `households_est`, `postal_census_crosswalk.parquet`） | なし |

### CLI コマンド実行時の自動格納仕様

[`src/jp_postal_polygons/cli.py`](../src/jp_postal_polygons/cli.py) の各サブコマンドは、次のようにファイルや DB を出力・更新します。

1. **`uv run jp-postal build` / `uv run jp-postal all`（特定地域ビルド）**
   - 指定地域（未指定時は既定の `tokyo23`）の GeoJSON / CSV / `metrics.json` を `output/{region_id}/` へ生成し、`output/regions_index.json` を更新します。
   - その後、**オプションなしで自動的に `output/analytics.duckdb` を再構築**します（`--skip-db` のようなスキップフラグはありません）。
   - 再構築時は `output/` 直下の `metrics.json` を持つすべてのビルド済み地域ディレクトリ（例：`kyoto_city`, `tokyo23`）をスキャンして一時ファイル経由で丸ごと作り直すため、別地域の先行ビルド結果も消えずに統合されます。
2. **`uv run jp-postal export-db`（ローカル検証 DB の手動再構築）**
   - 地域ビルド自体はやり直さず、既存の `output/*/` 配下の成果物から `output/analytics.duckdb` だけを再構築します。
3. **`uv run jp-postal export-dist`（全国配布版 Parquet ＋ `views.sql` の生成）**
   - 処理は OS の一時ディレクトリ上で独立して実行され、指定出力先（既定：`dist/vYYYY.MM/`）に **Parquet 6本・`views.sql`・都道府県別 gzip GeoJSON・`metadata.json`・`accuracy_report.md`・`checksums.sha256`** のみを書き出します。
   - **`export-dist` は `output/` や `output/analytics.duckdb` を一切変更しません。**

> [!NOTE]
> `output/analytics.duckdb` は単一ファイル DB のため、Jupyter Notebook 等の別プロセスが接続したままだと Windows 等でファイルロックが発生し、他のプロセスや `build` / `export-db` から開けない場合があります。分析が終わったら接続を閉じてください。

---

## 2. テーブル・ビュー構造の一覧

### 2.1 全国配布版（`dist/v2026.12/`）

#### Parquet ファイル（6本）

| ファイル名 | 行数 (`v2026.12`) | 主キー・粒度の目安 | 主な内容・主要カラム |
|---|---:|---|---|
| `japan_postal_areas.parquet` | 108,732 | `(municipality_code, postal_code)` | 主出力ポリゴン（GeoParquet 1.1）。`postal_code`, `pref_code`, `municipality_code`, `ward_name`, `postal_town`, `is_partial`, `area_m2`, `centroid_lon`, `centroid_lat`, `repr_lon`, `repr_lat`, `population_est`, `households_est`, `population_density_km2`, `household_density_km2`, `census_year`, `boundary_year`, `postal_version`, `dataset_version`, `match_method`, `geometry_method`, `allocation_method`, `confidence_level`, `quality_flags`, `reference_point_count`, `source_area_count`, `bbox`, `geometry` |
| `postal_census_crosswalk.parquet` | 224,184 | `(census_key, municipality_code, postal_code)` | 国勢調査小地域 ⇔ 郵便番号の面積按分対応表。`postal_code`（未配分時は `NULL`）, `census_key`, `census_year`, `postal_version`, `dataset_version`, `municipality_code`, `source_municipality_code`, `source_area_m2`, `intersection_area_m2`, `area_weight`, `allocation_method`, `geometry_method`, `quality_flags` |
| `crosswalk.parquet` | 231,931 | `(municipality, source_row)` | e-Stat 小地域フィーチャごとの照合結果明細。`municipality`, `ward_name`, `source_row`, `key_code`, `s_name`, `s_name_norm`, `postcode`, `match_tier`, `match_rule`, `conflict_postcodes` |
| `postal_status.parquet` | 124,531 | 日本郵便 CSV の実データ行単位 | 郵便番号行ごとの判定ステータス明細。`municipality`, `ward_name`, `postcode`, `town_raw`, `category`, `paren_detail`, `matched_polygon_count`, `match_tiers`, `status` |
| `deferred_areas.parquet` | 5,780 | 保留・隔離ポリゴン単位 | 郵便番号・人口を確定せず点線表示用に隔離した境界ポリゴン（GeoParquet 1.1）。`pref_code`, `municipality`, `ward_name`, `source_row`, `key_code`, `s_name`, `s_name_norm`, `postcode`, `match_tier`, `match_rule`, `conflict_postcodes`, `area_m2`, `repr_lon`, `repr_lat`, `bbox`, `geometry` |
| `postcode_candidates.parquet` | 15,786 | `postal_row_id` ＋ 支援エリア候補 | 主地図に確定できなかった郵便番号行と参考エリアを結ぶ検索補助表。`postal_row_id`, `municipality_code`, `postal_code`, `postal_town`, `support_area_id`, `support_area_type`, `relation_type`, `evidence_source`, `evidence_ref`, `source_version` |

> [!TIP]
> 全国では同じ 7桁郵便番号が複数の市区町村コードにまたがるケースが一部存在するため、`japan_postal_areas.parquet` は `postal_code` 単体（108,681件）ではなく **`(municipality_code, postal_code)` の組み合わせ（108,732件）** で一意になります。結合や `GROUP BY` を行う際は `municipality_code` も含めるのが安全です。

#### `views.sql` で定義される分析用ビュー（6ビュー）

| ビュー名 | 参照元 Parquet | 行数 (`v2026.12`) | 主な用途・出力カラム |
|---|---|---:|---|
| `v_postal_areas` | `japan_postal_areas.parquet` | 108,732 | 主出力ポリゴン全列のエイリアスビュー |
| `v_population_conservation_check` | `japan_postal_areas.parquet` | 1,890 | 市区町村別（`pref_code`, `municipality_code`）のエリア数・面積・配分済み人口/世帯合計 |
| `v_prefecture_summary` | `japan_postal_areas.parquet` | 47 | 都道府県別（`pref_code`）の市区町村数・エリア数・面積（`total_area_km2`）・推計人口・世帯数・人口密度 |
| `v_tier_summary` | `crosswalk.parquet` | 17 | `match_tier` 別のフィーチャ数・対象自治体数・ユニーク郵便番号数 |
| `v_postcode_candidates` | `postcode_candidates.parquet` | 15,786 | 保留・未確定郵便番号の参考候補ビュー |
| `v_unallocated_population_by_reason` | `postal_census_crosswalk.parquet` | 3 | `postal_code IS NULL`（未配分小地域）の理由別（`unallocated_reason`）件数・面積（`area_km2`）・小地域重み合計（`census_unit_weight_sum`） |

### 2.2 ローカル検証用 DB（`output/analytics.duckdb`）

#### テーブル（7本）

| テーブル名 | 主な内容・用途 |
|---|---|
| `regions` | ビルド済み地域単位（`region_id`, `label`）の総括指標（カバー率、非ビルカバー率、解決可能カバー率、ボロノイ点一致率、重なり・ギャップ面積） |
| `municipalities` | 自治体別（`region_id`, `municipality`）の e-Stat 割当数・郵便番号カバー率・保留/除外/未マッチ件数 |
| `postal_status` | 地域別の `postal_status.csv` 集約（`region_id`, `pref_code`, `municipality`, `postcode`, `category`, `status` 等） |
| `crosswalk` | 地域別の `crosswalk.csv` 集約（`region_id`, `municipality`, `key_code`, `s_name`, `postcode`, `match_tier` 等） |
| `areas_summary` | 生成済み `areas.geojson` の属性・測地線面積（`area_m2`）・代表点サマリー（ジオメトリ本体は除く） |
| `voronoi_splits` | 番地分割（ボロノイ）対象フィーチャごとの点数・点一致率・面積差明細 |
| `mlit_block_points` | ボロノイ分割に用いた MLIT 街区・小字代表点（`lon`, `lat`, `postcode`, `has_go_level_approx` 等） |

#### ビュー（4ビュー）

| ビュー名 | 主な内容・用途 |
|---|---|
| `v_region_accuracy` | `regions` から精度・カバー率・ボロノイ指標を見やすく抽出した地域別サマリー |
| `v_tier_distribution` | 地域別の `match_tier` 構成件数と構成比（`pct`） |
| `v_unmatched_by_municipality` | 未マッチ数・通り名保留数の多い順に並んだ自治体別未解決状況 |
| `v_prefecture_summary` | `municipalities` を `(region_id, pref_code)` ごとに集計した都道府県別サマリー |

---

## 3. コピペで使える実践 SQL / Python クエリ集

以下のクエリはすべて `dist/v2026.12/` および `output/analytics.duckdb` の実データに対して動作確認済みです。

### 3.1 基本セットアップ（`views.sql` を読み込む）

`dist/v2026.12/views.sql` は同じディレクトリ内の相対パス（例：`read_parquet('japan_postal_areas.parquet')`）を記述しています。リポジトリルートから実行する場合はパスを置換して読み込むか、`dist/v2026.12/` へ移動して実行してください。

**Python（`uv run python`）から利用する場合：**

```python
from pathlib import Path
import duckdb

dist_dir = Path("dist/v2026.12")
con = duckdb.connect()
views_sql = (dist_dir / "views.sql").read_text(encoding="utf-8")
con.execute(views_sql.replace("read_parquet('", f"read_parquet('{dist_dir.as_posix()}/"))

print(con.sql("SELECT COUNT(*) AS area_count FROM v_postal_areas"))
```

**DuckDB CLI から利用する場合（`dist/v2026.12` へ移動して実行）：**

```bash
cd dist/v2026.12
duckdb -c ".read views.sql" -c "SELECT COUNT(*) AS area_count FROM v_postal_areas;"
```

### 3.2 都道府県別・市区町村別サマリーを確認する

`v_prefecture_summary` で都道府県別の総面積・推計人口・人口密度を確認し、`v_population_conservation_check` で特定の市区町村（例：千代田区 `13101`、京都市中京区 `26104`）を確認します。

```sql
-- 都道府県別の推計人口上位5都府県
SELECT
    pref_code,
    municipality_count,
    postal_area_count,
    ROUND(total_area_km2, 1) AS area_km2,
    ROUND(total_population_est, 0) AS pop_est,
    ROUND(total_households_est, 0) AS hh_est,
    ROUND(population_density_km2, 1) AS pop_density_km2
FROM v_prefecture_summary
ORDER BY total_population_est DESC
LIMIT 5;

-- 市区町村別のエリア数・推計人口・世帯数（配分済み分）
SELECT
    pref_code,
    municipality_code,
    postal_area_count,
    populated_area_count,
    ROUND(total_area_m2 / 1e6, 2) AS area_km2,
    ROUND(postal_population_est, 1) AS pop_est,
    ROUND(postal_households_est, 1) AS hh_est
FROM v_population_conservation_check
WHERE municipality_code IN ('13101', '26104')
ORDER BY municipality_code;
```

### 3.3 郵便番号・町名で検索する

`v_postal_areas` から 7桁郵便番号（ハイフンなし）や市区町村名・町名で検索し、照合手法や信頼度（`confidence_level`）、一部範囲のみ確定（`is_partial`）を確認します。

```sql
-- 郵便番号または町名で検索
SELECT
    postal_code,
    ward_name,
    postal_town,
    match_method,
    geometry_method,
    confidence_level,
    is_partial,
    ROUND(area_m2 / 1e6, 3) AS area_km2,
    ROUND(population_est, 1) AS pop_est
FROM v_postal_areas
WHERE postal_code IN ('1000005', '0600001', '6008103')
   OR (ward_name LIKE '京都市%' AND postal_town LIKE '%塩竈%')
ORDER BY postal_code;
```

主地図に出力されていない郵便番号（高層ビル階別、番地分割保留、未解決など）の理由や参考候補エリアを調べたい場合は、`postal_status.parquet` と `v_postcode_candidates` を参照します。

```sql
-- ステータス・カテゴリ別の郵便番号行数サマリー
SELECT
    status,
    category,
    COUNT(*) AS cnt
FROM read_parquet('dist/v2026.12/postal_status.parquet')
GROUP BY status, category
ORDER BY cnt DESC;

-- 例: 札幌市白石区 (01104) の参考候補リンクを確認
SELECT
    municipality_code,
    postal_code,
    postal_town,
    support_area_type,
    relation_type,
    evidence_ref
FROM v_postcode_candidates
WHERE municipality_code = '01104'
LIMIT 5;
```

### 3.4 保留・未配分人口（紫点線等）を確認する

安全のため郵便番号や人口を割り当てず隔離した領域（地図の点線枠）の内訳は、`v_unallocated_population_by_reason` および `deferred_areas.parquet` で確認できます。

```sql
-- 保留理由別の未配分小地域行数・面積・小地域重み合計
SELECT
    unallocated_reason,
    census_rows,
    ROUND(area_km2, 2) AS area_km2,
    ROUND(census_unit_weight_sum, 2) AS census_unit_weight_sum
FROM v_unallocated_population_by_reason
ORDER BY census_rows DESC;

-- 保留・隔離ポリゴン (deferred_areas.parquet) の種別件数と面積
SELECT
    match_tier,
    match_rule,
    COUNT(*) AS polygon_count,
    ROUND(SUM(area_m2) / 1e6, 2) AS area_km2
FROM read_parquet('dist/v2026.12/deferred_areas.parquet')
GROUP BY match_tier, match_rule
ORDER BY polygon_count DESC;
```

> [!IMPORTANT]
> **自治体の公式総人口と比べる際の注意**  
> `japan_postal_areas.parquet`（および `v_population_conservation_check`）の `population_est` は、**郵便番号ポリゴンへ確定配分できた分の人口のみ**を合算しています。  
> `unresolved_remainder`（紫点線）や `homonym_touri_deferred`（茶点線）、`banchi_split_unresolvable`（灰点線）がある自治体では、その分の人口は `postal_census_crosswalk.parquet` の `postal_code IS NULL` 行として未配分のまま保持されているため、主地図側の合計だけでは自治体の総人口と一致しません（例：全小地域が `unresolved_remainder` となる岩手県田野畑村 `03485` や山梨県小菅村 `19442` は主出力 `v_population_conservation_check` には登場しません）。

### 3.5 `postal_census_crosswalk.parquet` で任意の小地域統計を面積按分結合する

お手元の国勢調査小地域統計（`KEY_CODE` ＝ `census_key` 単位の年齢別人口・昼間人口・従業者数など）を郵便番号エリア単位へ集計したい場合は、`postal_census_crosswalk.parquet` の `area_weight`（各 `census_key` ごとに合計 `1.0` となる面積按分比率）を掛けて集約します。

**比率（割合・平均）を求める場合は、先に分子と分母をそれぞれ郵便番号単位で `SUM` してから割り算してください**（小地域ごとの比率に `area_weight` を掛けて足すのは統計的に誤りです）。

```sql
WITH custom_census_stats AS (
    -- 例: 独自の小地域統計テーブルを想定（実際には CSV/Parquet を読込）
    -- census_key ごとの総人口と 65 歳以上人口（実数）
    SELECT
        census_key,
        1000.0 AS total_pop,
        280.0 AS elderly_pop
    FROM (
        SELECT DISTINCT census_key
        FROM read_parquet('dist/v2026.12/postal_census_crosswalk.parquet')
        WHERE municipality_code = '13101'
    )
),
allocated AS (
    SELECT
        cw.municipality_code,
        cw.postal_code,
        -- 1. まず分子・分母の実数をそれぞれ area_weight で按分して合算する
        SUM(s.total_pop * cw.area_weight) AS est_total_pop,
        SUM(s.elderly_pop * cw.area_weight) AS est_elderly_pop,
        SUM(cw.intersection_area_m2) AS allocated_area_m2
    FROM read_parquet('dist/v2026.12/postal_census_crosswalk.parquet') AS cw
    JOIN custom_census_stats AS s
      ON cw.census_key = s.census_key
    WHERE cw.postal_code IS NOT NULL
    GROUP BY cw.municipality_code, cw.postal_code
)
SELECT
    a.municipality_code,
    a.postal_code,
    p.ward_name,
    p.postal_town,
    ROUND(a.est_total_pop, 1) AS est_total_pop,
    ROUND(a.est_elderly_pop, 1) AS est_elderly_pop,
    -- 2. 合算後に割り算して比率を求める
    ROUND(a.est_elderly_pop * 100.0 / NULLIF(a.est_total_pop, 0), 2) AS elderly_pct
FROM allocated AS a
JOIN read_parquet('dist/v2026.12/japan_postal_areas.parquet') AS p
  ON a.municipality_code = p.municipality_code
 AND a.postal_code = p.postal_code
ORDER BY a.est_total_pop DESC
LIMIT 5;
```

### 3.6 DuckDB `spatial` 拡張で緯度経度から推定郵便番号を引く

`japan_postal_areas.parquet` は GeoParquet 1.1 形式で WGS84（`OGC:CRS84`、経度・緯度順）の `geometry` 列と外接矩形 `bbox` 列を持っています。空間関数（`ST_Contains`, `ST_Point`）を使うには DuckDB の `spatial` 拡張が必要です。

> [!NOTE]
> `LOAD spatial;` を実行した環境で `spatial` 拡張が未インストールの場合、初回のみ `INSTALL spatial;`（ネットワーク接続が必要）を実行して拡張を取得してください。一度取得すれば、以降は `LOAD spatial;` だけでオフライン利用できます。

`bbox` 列で先に矩形絞り込みを入れてから `ST_Contains` を評価すると高速に検索できます。

```sql
-- 初回のみ必要な場合: INSTALL spatial;
LOAD spatial;

WITH target_points AS (
    SELECT '東京駅周辺' AS name, 139.7671 AS lon, 35.6812 AS lat
    UNION ALL
    SELECT '京都市役所周辺' AS name, 135.7681 AS lon, 35.0116 AS lat
)
SELECT
    pt.name,
    a.postal_code,
    a.ward_name,
    a.postal_town,
    a.confidence_level,
    ROUND(a.population_est, 1) AS pop_est
FROM target_points AS pt
JOIN read_parquet('dist/v2026.12/japan_postal_areas.parquet') AS a
  ON a.bbox.xmin <= pt.lon AND a.bbox.xmax >= pt.lon
 AND a.bbox.ymin <= pt.lat AND a.bbox.ymax >= pt.lat
 AND ST_Contains(a.geometry, ST_Point(pt.lon, pt.lat))
ORDER BY pt.name;
```

### 3.7 ローカル検証用 DB（`output/analytics.duckdb`）を確認する

特定地域ビルド後に生成された `output/analytics.duckdb` を参照して、地域ごとのカバー率や未マッチ自治体、適用された照合ルール内訳を確認する例です。

**DuckDB CLI から開く場合（読み取り専用 `-readonly` 推奨）：**

```bash
duckdb -readonly output/analytics.duckdb -c "SELECT region_id, label, municipality_count, postal_polygons_generated, postal_non_building_coverage_pct, mlit_point_accuracy_pct FROM v_region_accuracy ORDER BY region_id;"
```

**Python（`uv run python`）から確認する場合：**

```python
import duckdb

with duckdb.connect("output/analytics.duckdb", read_only=True) as db:
    print(
        db.sql("""
        SELECT
            region_id,
            label,
            municipality_count,
            postal_polygons_generated,
            postal_non_building_coverage_pct,
            mlit_point_accuracy_pct
        FROM v_region_accuracy
        ORDER BY region_id
    """)
    )

    print(
        db.sql("""
        SELECT
            region_id,
            ward_name,
            coverage_pct,
            unmatched,
            homonym_touri_deferred,
            banchi_split_deferred,
            building_floor_excluded
        FROM v_unmatched_by_municipality
        LIMIT 5
    """)
    )

    print(
        db.sql("""
        SELECT
            region_id,
            match_tier,
            feature_count,
            pct
        FROM v_tier_distribution
        WHERE region_id = 'tokyo23'
        LIMIT 5
    """)
    )
```

---

## 4. 出典・ライセンス・非公式免責・関連ドキュメント

- **データライセンス**: 生成データ成果物は **CC BY 4.0**（名義：`Kuretan`）、コード・設定は **MIT License** です。二次利用時の出典・加工表示・法令/原典規約上の制限の詳細は [`SOURCES.md`](SOURCES.md) および [`LICENSE-DATA`](../LICENSE-DATA) をご確認ください。高層ビル階層別・大口事業所個別番号・私書箱は主系 6 テーブルとは分離した別ファイル（`special_postcodes.parquet` / `special_postcode_summary.parquet`・`special_views.sql`）で点データとして提供しています。
- **非公式データである旨の免責**: 本プロジェクトの出力は、総務省 e-Stat 国勢調査小地域境界・国土交通省位置参照情報・日本郵便データ・デジタル庁 ABR を名寄せして作成した **推定郵便番号区域・特殊郵便番号代表点および面積按分推計値** であり、日本郵便株式会社・総務省・国土交通省・デジタル庁による公式な郵便番号境界・実測座標・公式統計ではありません。配達判定、契約・登記・課税等の法的・公式用途への単独利用は非推奨です（公式データとの併用を推奨）。なお、法令・原典規約上の制限として、測量法に基づく公共測量等の測量用途への使用および国・府省等・日本郵便株式会社が作成したかのような態様での公表はできません。

### 関連ドキュメント

- [`README.md`](../README.md) — プロジェクト全体の概要・クイックスタート・Docker ビルド手順
- [`SOURCES.md`](SOURCES.md) — 一次データ3ソースの出典・利用規約・クレジット表記テンプレート
- [`address-matching-guide.md`](address-matching-guide.md) — 日本の住所のクセ・ルールベース判定の仕組みと限界
- [`special-rules-catalog.md`](special-rules-catalog.md) — 全国展開で導入した特殊処理・例外ルール一覧
- [`audit/unmapped-audit.md`](audit/unmapped-audit.md) — 全47都道府県 未紐付け・分割不能データの全件監査と分類定義
