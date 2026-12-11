# ドキュメント一覧（jp-postal-polygons）

**jp-postal-polygons** の利用・権利表示・品質監査・ルール仕様に関するドキュメント案内です。プロジェクト全体の概要と使い方はルートの [`README.md`](../README.md) を参照してください。

## 1. 利用者向け（ガイド・出典・ライセンス・免責）

| ドキュメント | 内容 |
|---|---|
| [`address-matching-guide.md`](address-matching-guide.md) | 日本の住所のクセ（異体字・大字/小字・平成の大合併・ご当地ルール等）とルールベース判定・限界の解説ガイド |
| [`duckdb-guide.md`](duckdb-guide.md) | 全国配布 Parquet・`views.sql` とローカル `analytics.duckdb` の構造解説、SQL / Python 分析クエリ集 |
| [`SOURCES.md`](SOURCES.md) | 一次データ4ソース（e-Stat・MLIT・日本郵便・デジタル庁 ABR）の正式名称、利用規約、原本 ZIP 再配布ポリシー、出典・免責テンプレート |
| [`LICENSE`](../LICENSE) / [`LICENSE-DATA`](../LICENSE-DATA) | ライセンス定義（コード・設定: MIT License / 生成データ成果物: CC BY 4.0、名義 `Kuretan`） |
| [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md) | 異体字辞書・正規化ロジック等で利用しているサードパーティ OSS の権利表示 |

## 2. 開発者向け（ルール仕様・辞書）

| ドキュメント | 内容 |
|---|---|
| [`special-rules-catalog.md`](special-rules-catalog.md) | 全国展開および京都市・全国高インパクト対応・Issue #13（A1/A4）で導入した特殊処理・例外ルール（正規化 N-1〜N-13・照合 M-1〜M-19・空間分割 S-1〜S-14・人口按分 P-1〜P-5・監査分類 A-1〜A-5）の理由・自治体実例・実装箇所カタログ |
| [`config/itaiji_dic_README.md`](../config/itaiji_dic_README.md) | 異体字・旧字体辞書 `itaiji_dic.json`（729字）の出典と正規化ポリシー |

## 3. 監査・未解決データ

| ドキュメント | 内容 |
|---|---|
| [`audit/unmapped-audit.md`](audit/unmapped-audit.md) | 全国47都道府県における未紐付け・分割不能郵便番号の全件監査結果と 4分類定義（スキーマ v2） |
| [`audit/planned-144-verdict.md`](audit/planned-144-verdict.md) | 旧 `planned` 144件の全件精査・採否判定レポート（実行メタデータ・採否根拠・`overrides` 反映結果・既却下17行の根拠台帳 [`config/audit/rejected.csv`](../config/audit/rejected.csv) 対応） |
| [`audit/special-postcodes-baseline.md`](audit/special-postcodes-baseline.md) | 特殊郵便番号（高層ビル・大口事業所・私書箱）分離契約と主系不変性回帰ゲート A〜F の基準仕様 |
| [`audit/inland-water-polygons.md`](audit/inland-water-polygons.md) | 内水面・湖沼ポリゴン（`HCODE=8101`）の全国 e-Stat・国土数値情報 W09 空間交差調査および現行正本維持方針 |
