# jp-postal-polygons（日本の7桁郵便番号エリア地図＆推計人口データ）

🇯🇵 日本語 | [🇺🇸 English](README.en.md)

**全国47都道府県・110,167エリアの「推定 7桁郵便番号ポリゴン」と「2020年国勢調査 推計人口・世帯数」** を無料で使えるオープンデータ（データ: **CC BY 4.0** / コード: **MIT**）です。

- **🗺️ ブラウザで今すぐ見る（公開 Web 地図）**: **https://postal-data.kuretan-lab.com/**
- **📦 ファイルをダウンロード（GitHub Releases `v2026.12.3`・正本）**: **https://github.com/Krekun/jp-postal-polygons/releases/tag/v2026.12.3**
- **🤗 DuckDB / Python で直接読む（Hugging Face）**: **https://huggingface.co/datasets/Krekun/jp-postal-polygons**

> ※ 本データは公的オープンデータをもとに独自ルールで推計した **非公式データ** です。商圏分析や配送エリアの概算向けであり、個別住所の配達可否判定・登記・課税等の法的／公式用途への単独利用は非推奨です（公式データとの併用を推奨。測量法に基づく公共測量には使用できません）。

---

## 1. できること・利用上の注意（商用・業務利用OK）

| ⭕ 向いている用途 | ⚠️ 単独利用が非推奨な用途（公式データ併用推奨） |
|---|---|
| 郵便番号単位の商圏分析・出店候補地の人口目安 | 郵便物の配達可否判定・住所の正式判定 |
| BIツール・Webアプリでのヒートマップやエリア可視化 | 契約・登記・課税・選挙区など法的・公的証明 |
| 郵便番号 × 2020年人口・世帯数を使った統計・機械学習 | 1m単位の厳密な境界位置が必須の業務（測量法に基づく公共測量には使用不可） |

**📋 商用・業務利用：可能（CC BY 4.0）** — 地図画像や分析レポートへの掲載時は以下をそのままコピーして記載してください（※データ丸ごとの再配布・アプリ組込等の詳細表記は [docs/SOURCES.md](docs/SOURCES.md) をご参照ください）：
```text
出典：jp-postal-polygons（Kuretan, CC BY 4.0, https://postal-data.kuretan-lab.com/｜非公式・推定データ）
```

> **郵便番号を扱う上での常識＆本データの前提**
> - **民間管理・毎月更新**：郵便番号は行政境界ではなく民間（日本郵便）が配達用に管理しており、毎月更新されます（国勢調査は5年ごと）。
> - **高層ビル階別・大口事業所・私書箱は別ファイル（点データ）で提供**：高層ビルのフロア別専用番号や大口事業所個別番号・私書箱は 2D ポリゴンには含まれませんが、既存 6 テーブルと分離した別ファイル（`special_postcodes.parquet` / `special_postcodes_{version}.zip`・Hugging Face `special/`）で点データ・番号サマリとして提供しています。
> - **「0000」などの予備番号と飛び地**：町名一覧にない場所用の幅広い予備番号（末尾 `0000` 等）や、飛び地が多く含まれます。

---

## 2. データの中身（実データ3行サンプル＆結合の注意点）

1行は **「市区町村コード（`municipality_code`）× 郵便番号（`postal_code`）」** です。先頭ゼロ落ちを防ぐため、`postal_code` と `municipality_code` は **必ず文字列** として扱ってください。

| `postal_code` (文字列) | `municipality_code` (文字列) | `ward_name` | `postal_town` | `population_est` | `is_partial` | `geometry` |
|---|---|---|---|---:|---|---|
| `"1000005"` | `"13101"` | 千代田区 | 丸の内 | 12.0 | `false` | `MULTIPOLYGON(...)` |
| `"4500002"` | `"23105"` | 名古屋市中村区 | 名駅 | 1,240.0 | `false` | `MULTIPOLYGON(...)` |
| `"6180000"` | `"26303"` | 乙訓郡大山崎町 | 以下に掲載がない場合 | 145.2 | `false` | `MULTIPOLYGON(...)` |

> **結合（JOIN）時の注意**: 同じ郵便番号が複数の市区町村にまたがる場合（例：`6180000` は京都府大山崎町と大阪府島本町にまたがる）は複数行になります。`postal_code` だけで JOIN すると行が増える場合があるため、必要に応じて `municipality_code` と組み合わせてください。

---

## 3. すぐ使う（用途別2択）

### 🗺️ QGIS で地図を使う（県別 GeoJSON ZIP）
1. [GitHub Releases (`v2026.12.3`)](https://github.com/Krekun/jp-postal-polygons/releases/tag/v2026.12.3) から **`geojson_v2026.12.3.zip`** をダウンロードして解凍します。
2. 使いたい都道府県のファイル（例：愛知県なら `geojson/23.geojson.gz`）を **QGIS の地図画面にドラッグ＆ドロップ** します。
3. 「地物情報表示」ツールでエリアをクリックすると、郵便番号と推計人口を確認できます。

### 🦆 Python / DuckDB で分析する（ダウンロード不要・`hf://` 直接クエリ）
Hugging Face 上の GeoParquet をローカルに落とさず直接 SQL で集計できます（空間型を読むため **`LOAD spatial;` の後に `LOAD httpfs;` の順でロード**してください）。

```sql
INSTALL spatial;
INSTALL httpfs;
LOAD spatial;
LOAD httpfs;

SELECT postal_code, municipality_code, ward_name, postal_town,
       ROUND(population_est, 1) AS pop, is_partial
FROM read_parquet('hf://datasets/Krekun/jp-postal-polygons@v2026.12.3/japan_postal_areas.parquet')
WHERE pref_code = '23'
LIMIT 10;
```

- **全国 GeoParquet を手元にダウンロードする場合**: [japan_postal_areas.parquet (GitHub Releases)](https://github.com/Krekun/jp-postal-polygons/releases/download/v2026.12.3/japan_postal_areas.parquet)
- **その他の配布ファイル一覧・チェックサム検証**:
  <details>
  <summary>全配布ファイル一覧と SHA-256 検証手順を見る</summary>

  | ファイル | 内容 |
  |---|---|
  | `japan_postal_areas.parquet` | 全国 **110,167** ポリゴン（GeoParquet 1.1・WGS84・人口/世帯/信頼度/`is_partial` 付き） |
  | `postal_census_crosswalk.parquet` | 国勢調査小地域 ⇔ 郵便番号の面積按分テーブル（**225,514行**・未配分分は `postal_code IS NULL` で保持） |
  | `deferred_areas.parquet` | 保留・隔離した **4,016** ポリゴン（うち隔離 `unresolved_remainder` **3,682**） |
  | `postcode_candidates.parquet` | 地図確定外・分割保留の郵便番号と参考エリアを結ぶ検索用別表（**13,722行**） |
  | `special_postcodes_v2026.12.3.zip` | 高層ビル階別・大口事業所・私書箱の点データ別配布（明細 **25,845行** / サマリ **25,621番号**） |
  | `geojson/{01..47}.geojson.gz` | 都道府県別の gzip 圧縮 GeoJSON（主地図エリア） |
  | `deferred_geojson/{01..47}.geojson.gz` | 都道府県別の gzip 圧縮 GeoJSON（点線表示用の保留・隔離エリア） |
  | `views.sql` / `metadata.json` / `accuracy_report.md` | DuckDB 分析用ビュー定義・品質チェック結果・日本語精度レポート |

  ```bash
  # リリースアセット全体の SHA-256 検証
  sha256sum -c SHA256SUMS.txt

  # dist/v2026.12.3/ へ展開して 103 ファイルを検証
  mkdir -p dist/v2026.12.3
  cp japan_postal_areas.parquet postal_census_crosswalk.parquet dist/v2026.12.3/
  unzip -o geojson_v2026.12.3.zip -d dist/v2026.12.3/
  unzip -o extras_v2026.12.3.zip -d dist/v2026.12.3/
  (cd dist/v2026.12.3 && sha256sum -c dist_checksums.sha256)
  ```
  </details>

---

## 4. 信頼性とカバー率の見方

1. **地図上の空白や点線は「人が住んでいない（人口ゼロ）」という意味ではありません**（高層ビル・通り名型・2020年以降の新設町・誤混入防止の隔離エリアなどが含まれます）。
2. **市区町村全体の合計人口と合わせる時は、必ず未配分分（`postal_code IS NULL`）も足してください。**
3. **カバー率 3つの数字の違い**（全国 `utf_ken_all` ユニーク郵便番号 **120,882件** に対する割合）：
   - **全体カバー率 `91.14%`**（`110,167 ÷ 120,882`）：すべての郵便番号を分母にした素の割合
   - **高層ビル除外 `93.80%` 相当** / **解決可能カバー率 `93.81%`**：2D地図に描けない高層ビルの階別専用番号（3,437件）等を分母から除いた実用ベース

---

## 5. 開発背景・仕組み・自分でビルドする（詳細）

<details>
<summary>なぜ作ったか・ルール概要・全国ビルド結果・ローカルビューア・Docker再現手順を見る</summary>

### なぜ作ったのか（データの民主化）
配達エリア設計や商圏分析に欠かせない **「7桁の郵便番号ポリゴン」** には、これまで無料で使えるオープンな全国データは一般公開されていませんでした（上5桁までは有志公開例がある一方、実務で必要な7桁全国版は有償の商用製品（全国版は **数十万〜100万円以上** が一般的）が中心でした）。本プロジェクトは **作成コードを MIT ライセンスで全公開** し、気になる箇所があれば誰でも AI にコードを読ませて判断理由をたどれる **「データの民主化」** を目指しています（生成データは CC BY 4.0）。

### 決定論的マッチングと色ルール
「似ている地名」の曖昧一致（ファジーマッチ）は行わず、確定できない場所は無理に塗らず「点線エリア」として隔離しています。詳しくは [docs/special-rules-catalog.md](docs/special-rules-catalog.md) をご覧ください。

### 全国ビルド結果（`v2026.12.3` 実測サマリー）
- **対象自治体数**: 1,892（47都道府県、主地図 1,890 ＋ 全件隔離 2 ＝ 欠落 0）
- **主出力エリア数**: 110,167 ポリゴン（うち `is_partial=true` 1,146件、総面積 `358,156.79 km²`）
- **推計人口（2020年）**: 割当済 `125,400,964.5 人`（`99.41%`） / 未配分 `745,111.5 人`（`0.59%`、合計ズレ 0件）
- **保留・隔離ポリゴン（点線）**: 4,016 ポリゴン（うち隔離 3,682）
- **特殊郵便番号（点データ別配布）**: 明細 25,845 行 / サマリ 25,621 番号（高層ビル 86 ビル・3,437 番号、大口事業所 20,264 行、私書箱 2,144 行、座標付与 25,845 / 未解決 0）

### ローカル HTTP サーバーで全3画面を開く
```bash
uv run python -m http.server 8765 --bind 127.0.0.1
# → http://127.0.0.1:8765/viewer/guide.html
```

### 自分でビルド・検証する（Docker / uv）
```bash
uv sync
uv run pytest -v

# 特定地域のみ試す場合:
uv run jp-postal fetch --region tokyo23 --include-oaza
uv run jp-postal build --region tokyo23

# Docker 統一Linux環境で全国47都道府県リリースをオフラインビルド:
docker build --target test -t jp-postal-polygons:test .
docker run --rm --network none jp-postal-polygons:test pytest -v
docker build --target runtime -t jp-postal-polygons:latest .
docker run --rm --network none \
  -e JP_POSTAL_GIT_COMMIT="$(git rev-parse HEAD)" \
  -v "${PWD}/data:/app/data:ro" \
  -v "${PWD}/dist:/app/dist" \
  jp-postal-polygons:latest export-dist \
  --region all_japan --version v2026.12.3 \
  --out-dir /app/dist/v2026.12.3 \
  --row-group-size 8192 --enforce-quality-gate
```

### ドキュメント一覧
- [ドキュメント案内・目次 (`docs/README.md`)](docs/README.md)
- [DuckDB でのデータ確認・SQL 分析ガイド (`docs/duckdb-guide.md`)](docs/duckdb-guide.md)
- [日本の住所のクセとルールベース判定・限界ガイド (`docs/address-matching-guide.md`)](docs/address-matching-guide.md)
- [特殊処理・例外ルール一覧 (`docs/special-rules-catalog.md`)](docs/special-rules-catalog.md)
- [全47県 未紐付け監査 (`docs/audit/unmapped-audit.md`)](docs/audit/unmapped-audit.md)
- [旧 `planned` 144件 精査・採否判定記録 (`docs/audit/planned-144-verdict.md`)](docs/audit/planned-144-verdict.md)
- [異体字辞書仕様 (`config/itaiji_dic_README.md`)](config/itaiji_dic_README.md)

</details>

---

## 6. 出典・ライセンス・免責事項

- **ライセンス分離構成（作成者・著作権者名義: `Kuretan`）**
  - **プログラムコード・設定・スクリプト**: **[MIT License](LICENSE)**（`Copyright (c) 2026 Kuretan`）
  - **生成データ成果物（推定郵便番号ポリゴン、Crosswalk、レポート等）**: **[CC BY 4.0](LICENSE-DATA)**（`Kuretan`）
  - **由来 OSS・依存ライブラリ権利表示**: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)
  - **一次データ出典・利用条件・日英表示テンプレート**: [docs/SOURCES.md](docs/SOURCES.md)
- **入力データ出典**
  1. **総務省統計局 e-Stat**「令和2年（2020年）国勢調査 小地域（町丁・字等別）境界データ」（調査 ID: `A002005212020`）
  2. **国土交通省（MLIT）**「街区レベル位置参照情報 (`20.0a`)」「大字・町丁目レベル位置参照情報 (`19.0b`)」（測量用途不可）
  3. **日本郵便株式会社**「住所の郵便番号データ (`utf_ken_all.zip`)」および「事業所の個別郵便番号データ (`jigyosyo.zip`・特殊郵便番号点データ用)」
  4. **デジタル庁**「アドレス・ベース・レジストリ（町字マスター・町字位置参照データ）」
  5. **自治体公式資料にもとづく個別対応表**（`config/overrides/*.csv` / 出典台帳 `data/override_sources/manifest.json`）
- **免責事項**: 本データセットは公的資料をもとに独自ルールで加工・推計した非公式データです。郵便物の配達可否判定・登記・課税等の法的／公式用途への単独利用は非推奨（公式データとの併用を推奨）です。なお、法令・原典規約上の制限として、測量法に基づく公共測量等の測量用途への使用および**国・府省等や日本郵便株式会社が作成したかのような態様での公表はできません**（詳細は [docs/SOURCES.md](docs/SOURCES.md)）。
