# 日本全国郵便番号ポリゴン 特殊処理・例外ルールカタログ

- **作成日**: 2026-12-01（Step Q1 完了時点）
- **最終更新**: 2026-12-02（Step Q3・旧 `planned` 144件精査およびルール A-1〜A-4 反映時点）
- **目的**: 日本郵便・e-Stat 国勢調査小地域・国交省位置参照情報（ISJ）という性質の異なる3一次データを全国規模で突き合わせる際に不可避となる「地域固有表記」「データ不備」「幾何・境界例外」への特殊処理を、**なぜ必要か・どの自治体/町字実例に基づくか・どこに実装されているか**とセットで一元管理する。

> [!IMPORTANT]
> **運用ルール（恒久）**
> 汎用的な標準処理を除き、今後新しく特殊処理やデータ不備対策を追加・変更する際は、**① 実装コード内の理由コメント（具体的自治体名・町字名込み）** と **② 本カタログ [`docs/special-rules-catalog.md`](special-rules-catalog.md)** の **両方** を必ず同時に更新すること。

---

## 1. 住所正規化・日本郵便行パース（`src/jp_postal_polygons/normalize.py`）

| # | ルール・処理名 | なぜ入れたか（理由） | 具体的な自治体・町字実例 | 実装箇所・シンボル |
|---|---|---|---|---|
| **N-1** | **異体字・旧字体統合辞書** (`itaiji_dic.json` + `ヶ/ヵ→ケ`, `之→の`) | `utf_ken_all` と e-Stat 間で新字体/旧字体・異体字や `ヶ/ヵ/ケ`・`之/の` の表記揺れが頻発するため。`t-sagara/jageocoder` (CC0) ＋ `geolonia/normalize-japanese-addresses` (`jisDai2.ts`, MIT) 由来の729字推移閉包辞書を構築（`utf_ken_all.zip` 全件で別町名衝突0件、`舟→船` 等の危険ペアは除外）。 | 京都市下京区 `有隣塩竃町`→`塩竈町`、`稚松本塩竃町`→`本塩竈町`、各地の `ヶ`/`ヵ`/`之` | [`_load_variant_char_map()`](../src/jp_postal_polygons/normalize.py#L16-L25) / [`config/itaiji_dic.json`](../config/itaiji_dic.json) |
| **N-2** | **Default-Ignorable・IVS/SVS 除去 ＆ Unicode ダッシュ統一** | 異体字セレクタ（`\uFE00-\uFE0F`, `\U000E0100-\U000E01EF`）・ゼロ幅文字・BOM 等が NFKC や完全一致を阻害するため。`digital-go-jp/abr-geocoder` (MIT) ＋ `jageocoder` 準拠で NFKC 前に除去。ダッシュ類は `'-'` へ統一しつつ、番地範囲記号 `〜/～/~` は `parse_ban_spec()` 用に温存。 | 異体字セレクタ混入住所、全角ダッシュ `−`/`‐`/`–`/`—` 混在の番地指定 | [`_DEFAULT_IGNORABLE_RE`](../src/jp_postal_polygons/normalize.py#L31-L38) / [`_UNICODE_DASH_RE`](../src/jp_postal_polygons/normalize.py#L34-L38) |
| **N-3** | **末尾限定 漢数字丁目変換** | `〇丁目` を無差別にアラビア数字変換すると、町名途中の漢数字・数字地名が誤変換されるため、文字列末尾の `<漢数字>丁目$` のみを変換。 | 東京都北区 `十条`（`normalize_text("十条") == "十条"` を保全）、東京都新宿区 `丸の内一丁目`→`丸の内1丁目` | [`_TRAILING_KANJI_CHOME_RE`](../src/jp_postal_polygons/normalize.py#L64-L65) / [`normalize_text()`](../src/jp_postal_polygons/normalize.py) |
| **N-4** | **Relaxed 正規化：仮名・送り仮名揺れ** (`ノ→の`, `リ→り`, `ッ/っ/つ→ツ`, `が→ケ`, 語彙置換, 先頭 `大字/字` 除去) | `geolonia` `dict.ts` 由来。常時適用すると別町名衝突の危険があるため、Strict 不一致かつ自治体内で1対1非衝突のときのみ適用。`リ→り` はカタカナ外来語を壊さないよう漢字直後に限定。 | 京都市右京区 `嵯峨嵯峨中ノ島町`↔`嵯峨中之島町`、`嵯峨嵯峨大覚寺門前登リ町`↔`嵯峨大覚寺門前登り町` | [`normalize_relaxed()`](../src/jp_postal_polygons/normalize.py) / `_KANJI_RI_RE` |
| **N-5** | **Relaxed 正規化：北海道 `条線号区`・`第N`・`番町/の町`・末尾 `N丁` 漢数字変換** | `utf_ken_all` が算用数字・e-Stat が漢数字（または逆）の区画単位表記を、Strict 不一致かつ1対1非衝突限定で吸収。非数字漢字（`上条`/`北条`/`北区` 等）および東京都千代田区 `一番町` の常時変換は禁止し `normalize_text()` を汚染しない。 | 北海道旭川市 `新富一条一丁目`↔`新富１条`、`西神楽四線四号`↔`西神楽４線4号`、浦臼町 `浦臼第一`↔`浦臼第１`、富山市 `新庄北部第一`、三重県名張市 `すずらん台東一番町`↔`１番町`、新潟市中央区 `西湊町通一ノ町`、大阪府堺市堺区 `遠里小野町一丁` | `_KANJI_HOKKAIDO_UNIT_RE` / `_KANJI_DAI_UNIT_RE` / `_KANJI_BANCHO_NOMACHI_RE` / `_KANJI_TRAILING_CHO_UNIT_RE` / [`normalize_relaxed()`](../src/jp_postal_polygons/normalize.py) |
| **N-6** | **Relaxed バリアント：中間 `大字`/`字` 除去** | 沖縄県等で e-Stat 側にのみ旧間切＋`字`＋集落名の中間 `字` が入り、郵便番号側では省略されるケースを救済するため第2バリアントを生成。 | 沖縄県南城市 `玉城字垣花`↔`玉城垣花`、宮古島市 `平良字大神`↔`平良大神` | `_MIDDLE_OAZA_RE` / [`normalize_relaxed_variants()`](../src/jp_postal_polygons/normalize.py) |
| **N-7** | **全町村単一郵便番号 `○○一円` 判定** | 町村全域が1郵便番号の自治体では、日本郵便側が `以下に掲載がない場合` ではなく `○○村一円` / `○○町一円` 1行のみを持つため `remainder` 扱いが必要。一方、実在町名 `一円` と誤認しないよう `muni_row_count == 1` かつ `村一円`/`町一円` 末尾に厳格限定。 | 適用: 長野県王滝村 `王滝村一円`、平谷村 `平谷村一円`、香川県直島町 `直島町一円` 等22町村<br>除外: 滋賀県多賀町（`25443`、40行中1行）の実在町名 `一円`（`5220317`） | [`is_whole_municipality_ichien()`](../src/jp_postal_polygons/normalize.py) |
| **N-8** | **高層ビル階層別郵便番号除外 ＆ `（次のビルを除く）` 通常扱い** | 超高層ビルの階層別郵便番号は2次元町域ポリゴンとして表現不能（同一座標重複の原因）のため除外し、親町域の `（次のビルを除く）` は通常町域として扱う。 | 東京23区（千代田区・港区・新宿区等）の超高層ビル群 | `_BUILDING_FLOOR_RE` / `parse_postal_row()` |
| **N-9** | **号・枝番分割の近似フラグ検出** (`has_go_level_approx`) | MLIT 街区レベル ISJ (`20.0a`) は「番（街区）」単位でしか代表点を持たないため、「1番1〜23号」のような号レベルの郵便番号境界は番単位で近似せざるを得ない。その事実をメタフラグで明示する。 | 東京都新宿区 `西早稲田二丁目`（`1620051`: `2丁目1番1〜23号、2番`） | `_HAS_SUB_SPLIT_RE` / [`parse_ban_spec()`](../src/jp_postal_polygons/normalize.py) |
| **N-10** | **通り名・上る下る住所の明示保留判定（`通` 京都市限定ガード）** | 京都市中心部等の通り名＋方角指定住所は1小地域ポリゴンが街路沿いに複数郵便番号を共有し境界定義不能なため `homonym_touri_deferred` とする。一方、単独の `"通"` を全国適用すると小字・団地名の約20件に誤検知するため `"通"` 判定は京都市（`261xx`）に限定。 | 京都市下京・中京・上京・東山区（計254件）<br>誤検知回避: 青森県六戸町 `犬落瀬（…通目木…）`、福島市 `桜本（木通沢）`、徳島市 `川内町（平石流通団地）`、美馬市 `美馬町（…中通…）` | `_TOURI_KEYWORDS` / `_TOURI_NON_KYOTO_KEYWORDS` / `parse_postal_row()` |
| **N-11** | **括弧内方角サフィックス保持** (`direction_suffix_filter`) | `南郷通（南）` のように括弧内が単一の方角（南/北/東/西）の郵便番号について、e-Stat 側が `南郷通一丁目南`・`石崎町東一区` と方角を持つ場合は直接確定し、持たない地域は既存 `banchi_split` を温存するため `direction_suffix_filter` 属性を付与する。 | 確定対象: `01104` 札幌市白石区 `南郷通（南）/（北）`・`本通（南）/（北）`、`17202` 石川県七尾市 `石崎町（東）/（西）`<br>フォールバック温存: `01667` 鶴居村 `中雪裡（西）`、`36342` 神山町 `神領（北）` | `ParsedPostalRow.direction_suffix_filter` / [`parse_postal_row()`](../src/jp_postal_polygons/normalize.py) |
| **N-12** | **Q3 区分A補完：`第N地割〜第M地割` 連番展開** (`_expand_chiwari_base_range`) | 岩手県洋野町 `種市第８地割〜第１４地割（玉川、戸類家）` 等のように、基本町名部に地割番号レンジがあり括弧内は参考小字列挙のみの行について、`whole_chomes_norm`・`expanded_towns_norm` へ連番展開し、e-Stat `種市第八地割` 等と 1対1 確定させる（上限200連番、親 `種市` のみの場合は多番号衝突保護を維持）。 | `03507` 岩手県洋野町 `種市第８地割〜第１４地割（玉川、戸類家）`（全11行）↔ `種市第一一地割`等、`03366` 西和賀町 `下左草７７地割〜下左草８０地割` | [`_expand_chiwari_base_range()`](../src/jp_postal_polygons/normalize.py) / [`parse_postal_row()`](../src/jp_postal_polygons/normalize.py) |

---

## 2. 決定論的マッチング（`src/jp_postal_polygons/match.py`）

| # | ルール・処理名 | なぜ入れたか（理由） | 具体的な自治体・町字実例 | 実装箇所・シンボル |
|---|---|---|---|---|
| **M-1** | **Tier 0 手動オーバーライド主キー変更＋3タプル曖昧解消** | 2020年以降の国勢調査年次変更時に `KEY_CODE` が変わっても追従できるよう `(municipality, source_name_norm)` を主キー化し、同一自治体・同町名で郵便番号だけ異なる例外のみ `key_code` 3タプルで解決する。 | 東京都千代田区 `三崎町`→`神田三崎町`、`猿楽町`→`神田猿楽町` | [`load_overrides()`](../src/jp_postal_polygons/match.py) / [`_lookup_override()`](../src/jp_postal_polygons/match.py) / `config/overrides/` |
| **M-2** | **Pass 2：`KIHON1` グループ共通接頭辞剥離** | 京都市等の元学区・旧村名が e-Stat 側の `S_NAME` 先頭にだけ連結され `KIHON1` 上位コードでまとまっているケースを、過半一致・非衝突の決定論的条件で剥離する。 | 京都市下京区 `有隣塩竃町`→`塩竈町`、`稚松本塩竃町`→`本塩竈町`、右京区 `嵯峨嵯峨中ノ島町`→`嵯峨中之島町`、左京区 `岩倉...` | `run_matching()` Pass 2 |
| **M-3** | **Pass 2.5：1対1非衝突限定 Relaxed マッチ** | N-4〜N-6 の緩やかな正規化を、Strict 不一致かつ衝突ゼロの1対1ペアのみに適用。 | 北海道旭川市 `新富一条一丁目`→`新富１条`、沖縄県南城市 `玉城字垣花`→`玉城垣花` | [`_match_relaxed_against_index()`](../src/jp_postal_polygons/match.py) |
| **M-4** | **Q1 P0-1：無名陸地ポリゴンのルーティング** | G-2 で救済された `S_NAME=""` の陸地ポリゴンについて、単一郵便番号町村はそのまま `tier3_remainder`（`○○一円`）へ流し、複数郵便番号がある自治体は誤った代表番号吸収を防ぐため空間分割パイプライン（`unnamed_land_oaza_split`）へ送る。 | 単一: `20409` 長野県平谷村、`37364` 香川県直島町等7町村<br>複数: `32527` 島根県知夫村、`43506` 熊本県湯前町、`04501` 宮城県色麻町、`03215` 岩手県奥州市 | `run_matching()` Pass 1 (`unnamed_land_oaza_split`) |
| **M-5** | **Q2 P1：括弧小字直接照合・e-Stat 括弧区名剥離 ＆ `字` 親大字フォールバック** (`tier2_oaza_parent`) | 郵便番号側の括弧内小字列挙（例: つるぎ町）と e-Stat の `大字字小字` の1対1一致、および e-Stat 側の括弧区表記・小字細分化による大字止まり郵便番号との不一致を決定論的に解消する（子町名衝突時は誤集約抑止、最長前方一致時は1郵便番号のみ採用）。 | 括弧小字: `36468` 徳島県つるぎ町 `貞光字馬出`→`7794101 貞光（馬出、...）`、`30422` 太地町、`28214` 宝塚市<br>括弧区剥離: `26210` 京都府八幡市 `八幡（八幡）大谷`→`八幡大谷`、`上奈良（有都）サグリ前`→`上奈良`<br>`字`親大字: `07208` 福島県喜多方市 `岩月町喜多方字北沢ノ目`→`岩月町喜多方`、`04213` 宮城県栗原市 `一迫字嶋躰境田前`→`一迫嶋躰` | `_run_pass26_oaza_parent()` ([match.py](../src/jp_postal_polygons/match.py)) |
| **M-6** | **Q2/Q3：郵便番号側・平成合併旧町村名冠称の逆剥離** (`tier2_postal_prefix_strip`) | 平成の大合併都市で郵便番号側にだけ旧町村・旧市名の冠称が付き e-Stat 側に付かない非対称性を解消。無冠称町名や他旧町村と衝突する場合は空間解決へ委ねる。`〇〇町`/`〇〇村` は2町字で100%一致する合併町村も救済し、剥離後親大字での前方一致も非衝突限定で許可。 | `18210` 福井県坂井市 `丸岡町山口`↔`山口`、`25209` 甲賀市 `甲南町上馬杉`↔`上馬杉`、`26212` 京丹後市 `峰山町橋木`↔`橋木`・`大宮町五十河`→`五十河新宮`、`03215` 奥州市 `水沢佐倉河`、`04212` 登米市 `迫町佐沼`・`津山町柳津/横山`（衝突除外: `丸岡町新庄` vs `坂井町新庄`） | `_run_pass27_postal_prefix_strip()` ([match.py](../src/jp_postal_polygons/match.py)) |
| **M-7** | **Q3 P2：北海道末尾 `<digits>号` 親線名フォールバック** (`hokkaido_gou_parent`) | 北海道農村・市街周縁部で e-Stat が `西神楽四線四号` のように末尾に `〇号` を持ち、郵便番号が親線 `西神楽４線` 単位で付与されているケースを、競合子町名が存在しない1対1条件で親線名へ集約する。 | 北海道旭川市 (`01204`) `西神楽四線四号`→`0710184 西神楽４線`、`東鷹栖一線四号`→`0718151 東鷹栖１線` | `_run_pass26_oaza_parent()` ([match.py](../src/jp_postal_polygons/match.py)) |
| **M-8** | **Q3 区分A：括弧方角サフィックス照合** (`paren_direction_suffix` / `relaxed_paren_direction_suffix`) | N-11 で抽出した `direction_suffix_filter` を用いて、`南郷通一丁目南` や `石崎町東一区`（`区`・末尾方角除去後 `normalize_text()`→`strip_chome()`）を対応する郵便番号へ1対1確定する。 | `01104` 札幌市白石区 `南郷通一丁目南`→`0030022 南郷通（南）`（142件）、`17202` 七尾市 `石崎町東一区`→`9260172 石崎町（東）` | `_lookup_direction_suffix_match()` ([match.py](../src/jp_postal_polygons/match.py)) |
| **M-9** | **Q3 区分A：単位語尾（`丁`・`番町/の町`・北海道 `条+方角`）親フォールバック** | e-Stat が街区・区画単位（`一丁`、`一番町`/`一ノ町`、北海道 `〇条東/西`）まで細分化され、郵便番号が大字1件のみのケースを競合子町名不在条件で救済。名張市 `すずらん台東1番町` や札幌市 `北一条東/西` 等の別郵便番号地域は `_has_competing_child()` で保護。 | `27141` 堺市堺区 `遠里小野町一丁`→`遠里小野町`、`15103` 新潟市中央区 `旭町通一番町`→`旭町通`・`西湊町通一ノ町`→`西湊町通`、`01693` 標津町 `北一条東`→`北一条` | `_run_pass26_oaza_parent()` Step 4 (`cho_unit_parent`, `bancho_nomachi_parent`, `hokkaido_jo_direction_parent`) |
| **M-10** | **Q3 区分A：二重冠称・括弧小字・方角地区語尾剥離・一意小字末尾・岩手 `地割` 1対1・非`字`大字前方一致** | e-Stat 側の重複大字（`太田太田…`）に対して直マッチ＋括弧内小字＋`東部/西部/南部/北部/中部(第N)` 語尾剥離（競合子町名不在時）を行い、さらに括弧内小字のみへの方角語尾剥離、同一大字内の一意 `字` 末尾小字、単一郵便番号の岩手県 `地割`、`字` なし非衝突大字+小字連結を段階的に確定する。 | `16202` 高岡市 `太田太田伊勢領`→`太田伊勢領`・`太田太田旦保`→`太田（旦保）`・`太田太田中村東部`→`太田（中村）`・`太田太田辰ノ口北部`→`太田（辰ノ口）`・`太田雨晴中部`→`太田（雨晴）`、`35215` 周南市 `大字徳山字馬屋`→`馬屋`、`03366` 西和賀町 `下左草`、`03201` 盛岡市 `下太田新堰端`→`下太田` | `_run_pass26_oaza_parent()` Steps 0.25, 0.5, 2c, 5, 6 ([match.py](../src/jp_postal_polygons/match.py)) |
| **M-11** | **Q3 区分A：自治体名語幹接頭辞剥離** (`muni_stem_prefix`) | 自治体中心部で `KIHON1` が分散し Pass 2 が発火しないまま e-Stat 側のみ自治体名語幹（`雫石町`→`雫石`）が先頭に付くケースを、3件以上一致・他郵便番号語尾非衝突の条件で剥離する。 | `03301` 岩手県雫石町 `雫石高前田`→`高前田`、`雫石八卦`→`八卦` | `_run_muni_stem_prefix_strip()` ([match.py](../src/jp_postal_polygons/match.py)) |
| **M-12** | **Q3 公開品質：疑義残余 `tier3_remainder` の隔離** (`unresolved_remainder`) | 未マッチ通常郵便番号が残る自治体（`○○村一円`/`○○町一円` 除く）では、`以下に掲載がない場合` (`tier3_remainder`) への流出が他町域の誤人口・誤境界を生むため、主出力 `areas` へ入れず `unresolved_remainder` として `deferred_areas` と未配分経路へ隔離する。 | 隔離対象: `04213` 栗原市、`03215` 奥州市、`07205` 白河市等（未マッチ有自治体）<br>維持対象: `20409` 平谷村・`37364` 直島町（`○○一円`）および全通常番号一致済み自治体 | [`quarantine_suspicious_remainders()`](../src/jp_postal_polygons/match.py) / [`cli.py`](../src/jp_postal_polygons/cli.py) |

---

## 3. 自治体再編クロスウォーク（`src/jp_postal_polygons/crosswalk.py`, [`config/municipality_crosswalk.csv`](../config/municipality_crosswalk.csv)）

| # | ルール・処理名 | なぜ入れたか（理由） | 具体的な自治体・町字実例 | 実装箇所・シンボル |
|---|---|---|---|---|
| **X-1** | **2024年行政区再編 1対多クロスウォーク ＆ MLIT 旧区名解決** | e-Stat 2020 境界および MLIT ISJ `20.0a`/`19.0b` が再編前の旧区コード・旧区名のまま提供されており、1対1置換では旧北区分割や同名異区衝突を誤結合するため、優先順位付き（`key_code > s_name_exact > s_name_prefix > ward_default`）ルールで現行区へ割り当てる。 | 静岡県浜松市（2024-01-01 旧7区 `22131`–`22137` → 新3区 `22138` 中央区・`22139` 浜名区・`22140` 天竜区）：旧北区 `22135` の三方原7町字（三方原町・初生町 等）→`22138`、残余57町字→`22139`、および旧中区 `上島一〜七丁目` vs 旧浜北区 `上島` | [`_match_rules()`](../src/jp_postal_polygons/crosswalk.py) / [`resolve_target_municipality()`](../src/jp_postal_polygons/crosswalk.py) / [`resolve_mlit_ward_municipality()`](../src/jp_postal_polygons/crosswalk.py) |

---

## 4. 空間データ読込・座標丸め修復・重複除去（`src/jp_postal_polygons/geometry.py`）

| # | ルール・処理名 | なぜ入れたか（理由） | 具体的な自治体・町字実例 | 実装箇所・シンボル |
|---|---|---|---|---|
| **G-1** | **DBF 秘匿/欠損 (`X`, `*`, `-`) と実値 `0` の厳格区別** | 無人地区（実値 `0`）と統計秘匿値（`NULL` 相当）を混同すると人口密度計算・合算統計が歪むため。 | 全国 e-Stat DBF 秘匿小地域 vs 無人埋立地・山林小地域 | [`_is_null_dbf_value()`](../src/jp_postal_polygons/geometry.py) / `_parse_optional_int()` |
| **G-2** | **水部判定 (`HCODE=8154`) と Q1 P0-1 無名陸地救済** | 従来 `S_NAME=""` を一律除外したため、`HCODE=8101`（陸地・有人）かつ無名の9町村が丸ごと消滅、および混在都市の有人無名小地域107件が脱落していた。自治体内に町名付き陸地が無い場合や `JINKO > 0`（および同 `KEY_CODE` の `E2+` 枝番）を陸地救済しつつ、町名有り自治体の `JINKO=0` 無名港湾・埋立地は除外を維持する。 | 救済（丸ごと欠落9町村）: `20409` 平谷村, `20410` 根羽村, `20412` 売木村, `20414` 泰阜村, `32527` 知夫村, `37364` 直島町, `43506` 湯前町, `44322` 姫島村, `47356` 渡名喜村<br>救済（有人無名）: `03215` 奥州市, `04501` 色麻町, `04505` 美里町 等<br>除外維持: `13108` 東京都江東区 `131089990`（無名・`JINKO=0`） | [`_is_water_record()`](../src/jp_postal_polygons/geometry.py) / [`_is_water_or_empty_record()`](../src/jp_postal_polygons/geometry.py) / [`load_estat_ward_shapes()`](../src/jp_postal_polygons/geometry.py) |
| **G-3** | **Q1 P0-2：6桁座標丸め自己交差のグリッド修復** | 小数点以下6桁（約11cm）へ丸める際、微小な凹みや狭隘部で自己交差が発生し、そのまま `make_valid` 後再丸めでも修復不能・サイレント脱落していた25郵便番号（約6.5万人）を、`set_precision(10^-6)`・`buffer(0)`・`make_valid` でグリッド上に修復して救済する。 | `13209` 東京都町田市 `本町田` (`1940032`)・`山崎町` (`1950074`)、`43205` 熊本県水俣市 `袋` (`8670034`)、`33213` 岡山県赤磐市 `奥吉原` (`7090713`)、`18201` 福井県福井市 `江守中` 等25件 | [`_to_rounded_geojson_and_geom()`](../src/jp_postal_polygons/geometry.py) |
| **G-4** | **Q1 P0-3：同一自治体内スリバー重なり決定論的除去** | 6桁丸めおよび Voronoi クリップ境界の半グリッド（最大 `0.5e-6` 度）ズレにより同一自治体内で発生した微小重複（24ペア・`157.91 m²`）を、`STRtree` 検出→大面積側からの厳密差分（残存時は `0.55e-6`/`1.05e-6` 度ミットバッファ差分）でゼロ化する。都道府県境の重なり（元 e-Stat 起因：初回ビルド時 `3,213` ペア、現行 `v2026.12` は `3,560` ペア）は非改変で分離報告する。 | `01213` 北海道苫小牧市 `0530001`/`0530002` (`49.03 m²`)、`08220` 茨城県つくば市 `3004246`/`3050801` (`12.48 m²`)、`13123` 東京都江戸川区 `1320013`/`1340015` (`1.49 m²`) 等 | [`resolve_intra_municipality_overlaps()`](../src/jp_postal_polygons/geometry.py) / [`check_overlaps_strtree()`](../src/jp_postal_polygons/geometry.py) / [`finalize_and_write_areas_geojson()`](../src/jp_postal_polygons/geometry.py) |

---

## 5. 番地・大字空間分割（`src/jp_postal_polygons/split_banchi.py`）

| # | ルール・処理名 | なぜ入れたか（理由） | 具体的な自治体・町字実例 | 実装箇所・シンボル |
|---|---|---|---|---|
| **S-1** | **MLIT ISJ CSV の `cp932` 不正バイト置換 (`errors="replace"`)** | 一次データ ZIP に含まれる単一不正バイトで県全体処理が異常終了するのを防ぐ（他46県＋e-Stat全1,896件はエラー0件）。 | 島根県 `32000-20.0a.zip` 内 `32_2021.csv`（江津市嘉久志町 `ｲ1387続内\x91`） | [`load_mlit_block_points()`](../src/jp_postal_polygons/split_banchi.py) / `_load_mlit_oaza_points()` |
| **S-2** | **`KIHON1` 接頭辞剥離前後の両キー＆先頭 `大字/字` 両引き** | e-Stat 側で `KIHON1` 共通接頭辞や `大字` を剥離した際、MLIT ISJ 側が元の表記のまま残っていると点群が0件扱いになるため、両方および先頭 `大字/字` 除去をエイリアス登録する。 | 長野県長野市 `大字鶴賀`（両引きしないと1,178点が欠落） | `_candidate_town_keys()` / [`build_split_rules()`](../src/jp_postal_polygons/split_banchi.py) |
| **S-3** | **同一座標重なり番地の多数決タイブレーク ＆ 単一郵便番号即時確定** | 住居表示未実施区域では異なる地番が同一座標を共有するため、最多郵便番号（同数時は最小郵便番号）で決定論的代表点化する。また `banchi_split` 指定でも町内の全 MLIT 点が1郵便番号に収束する場合は Voronoi せず元ポリゴンを即時確定する。 | 同一座標重複: 東京都江戸川区 `江戸川四丁目`<br>単一郵便番号即時確定: 京都市・石川県等の多数町域 | [`_voronoi_split_single_feature()`](../src/jp_postal_polygons/split_banchi.py) |
| **S-4** | **MLIT 大字・町丁目レベル ISJ (`19.0b`) フォールバック** | 街区レベル ISJ (`20.0a`) は非都市計画区域を含む検証96自治体の34.8%で丸ごと欠落するため、20.0a 点が0件の場合に `19.0b` の大字/小字点群へフォールバックする。 | 沖縄県41自治体中20自治体、長野県・石川県の郡部町村等 | `_load_mlit_oaza_points()` / `_resolve_oaza_points_for_feature()` |
| **S-5** | **Q1 P0-1：無名複数郵便番号自治体の大字 `19.0b` 分割 ＆ 離島フォールバック** | e-Stat に町名が無くても `19.0b` 大字点群から複数郵便番号領域を空間復元する。無人離島・点0件小地域のみ当該自治体の単一 `remainder` 郵便番号へフォールバックする。 | `32527` 島根県知夫村（主島は `mlit_oaza_voronoi`、離島 `E2〜E17` は `unnamed_land_remainder_fallback` `6840100`）、`43506` 熊本県湯前町（18郵便番号へ分割） | [`_resolve_unnamed_land_oaza_points()`](../src/jp_postal_polygons/split_banchi.py) / [`run_split_banchi()`](../src/jp_postal_polygons/split_banchi.py) |
| **S-6** | **Q2 P1：MLIT `19.0b` 点包含による `tier3_remainder` / 未マッチ空間救済** (`tier2_oaza_spatial` / `split_oaza_spatial`) | 平成合併で同名衝突（`新庄` 等）や大字単位ズレにより `tier3_remainder` に落ちた小地域を MLIT `19.0b` 代表点包含で1対1確定または Voronoi 分割する。未マッチ郵便番号が0件の自治体では河川敷等の対岸誤吸収を防ぐため、点側または小地域名の整合を条件とする。 | `18210` 坂井市、`25209` 甲賀市、`23217` 江南市、`36205` 吉野川市 `鴨島町`、`13121` 東京都足立区 `入谷町，舎人町`→`1210834`/`1210835`<br>誤吸収抑止: `13111` 大田区 `多摩川河川敷（下流）` | [`resolve_oaza_koaza_spatial()`](../src/jp_postal_polygons/spatial_oaza.py) Pass S-A |
| **S-7** | **Q2 P1：既マッチ親大字ポリゴンの未マッチ子小字 Voronoi 分割** (`mlit_oaza_parent_koaza_split`) | e-Stat が親大字1ポリゴンのみで郵便番号側が子小字へ細分化されている場合、親が単一番号を独占してしまうのを防ぐため、親シード点＋包含された未マッチ子小字点群で Voronoi 分割する（隣接地ドリフト防止のため頭文字2文字以上の町名接頭辞整合を必須とする）。 | `23220` 愛知県稲沢市 `赤池町`→`赤池裏田町`/`赤池陣出町`等・`下津鞍掛町`→`下津油田町`等、`26103` 京都市左京区 `修学院馬場脇町`→`修学院安養坊`等<br>隣接地抑止: `23220 稲沢市 長束町` vs `奥田井之下町` | [`resolve_oaza_koaza_spatial()`](../src/jp_postal_polygons/spatial_oaza.py) Pass S-B |
| **S-8** | **Q2 P1：MLIT `20.0a` `小字・通称名` 列照合** (`koaza_rules`) | 郵便番号の括弧内が数値番地ではなく小字・通称・地区名で記述されている `banchi_split` 町域について、MLIT `20.0a` の `小字・通称名` 列を優先照合して `banchi_split_unresolvable` を解消する。 | `36468` 徳島県つるぎ町、`30422` 和歌山県太地町、`28214` 兵庫県宝塚市、`36204` 徳島県阿南市 `橘町（タテアジロ/小勝）` | `SplitRuleSpec.koaza_rules` / [`load_mlit_block_points()`](../src/jp_postal_polygons/split_banchi.py) |
| **S-9** | **Q3 区分A補完：大字空間救済における MLIT `20.0a` 小字・通称名重心統合** | `19.0b` が親大字1点しか持たない自治体でも `20.0a` の `小字・通称名` 列に子小字点群が収録されている場合、`(大字, 小字)` 平均座標と括弧小字ルール（＋混合町域の残余小字→単一 `normal` 親）を組み合わせて残余ポリゴンを 1対1 確定または Voronoi 分割する（CSV 列順差異のため `DictReader` ヘッダ参照必須）。 | `02210` 青森県平川市 `大字大光寺`（14小字→`0360101`）、`42208` 長崎県松浦市 `志佐町`（6免）、`23229` 愛知県豊明市 `沓掛町寺内`（76小字→`4701101`〜`4701109` へ分割） | [`_load_mlit_20a_koaza_points()`](../src/jp_postal_polygons/spatial_oaza.py) / [`resolve_oaza_koaza_spatial()`](../src/jp_postal_polygons/spatial_oaza.py) |

---

## 6. 人口・世帯按分と保存則（`src/jp_postal_polygons/population.py`）

| # | ルール・処理名 | なぜ入れたか（理由） | 具体的な自治体・町字実例 | 実装箇所・シンボル |
|---|---|---|---|---|
| **P-1** | **`KIGO_E in ("", "E1")` 行順非依存集約** | e-Stat で複数ポリゴン分割される小地域（最大 `E28`）は `E1` のみに人口・世帯が入り `E2` 以降は `0` だが、DBF のレコード順では `E2` や `E4` が `E1` より先に出現することがあるため、行順ではなく `KIGO_E` の値そのもので代表行を判定する。 | 行順逆転: 北海道帯広市川西町 (`01207023355`, `E2` 先行)、島根県知夫村 (`325270010`, `E4` 先行)<br>多パート例: 沖縄県那覇市宇栄原五丁目、北海道別海町野付 | [`build_census_allocation()`](../src/jp_postal_polygons/population.py) |
| **P-2** | **丸め・Voronoi クリップ微差分の比例正規化** | 6桁座標丸め・Voronoi 分割境界の `<= 0.5%` かつ `<= 10 m²` 程度の微小面積差で人口保存則（合計重み `= 1.0`）が破綻しないよう、分割片面積を元の小地域面積へ比例スケーリングする。 | 東京都新宿区 `西早稲田二丁目`、江戸川区 `江戸川四丁目` 等全分割小地域 | `_ROUNDING_PARTITION_REL_TOL` / `_ROUNDING_PARTITION_ABS_TOL_M2` |
| **P-3** | **Q2 P1：誤 `remainder` リーク監視指標** (`remainder_leaked_population` / `remainder_leaked_features`) | 同一自治体内に未マッチ通常郵便番号が残存しているにもかかわらず `tier3_remainder`（`0000` 系代表番号）へ吸い込まれた誤配分人口・小地域数を定量監視し、改善効果を検証するため。 | Q1→Q2 改善例: `03215` 奥州市・`23447` 武豊町・`18210` 坂井市 等（Q3 隔離適用後は主出力リーク `0` を検証） | [`build_census_allocation()`](../src/jp_postal_polygons/population.py) / [`generate_reports()`](../src/jp_postal_polygons/report.py) |
| **P-4** | **Q3 公開品質：隔離残余の未配分透明化 ＆ 候補関係テーブル** (`unallocated_population_by_reason` / `postcode_candidates.parquet`) | 疑義残余・通り名保留・番地分割不能を単一郵便番号人口に混ぜずに `postal_code = NULL`（`unallocated_population_by_reason`）へ送り、検索・親町域参照需要には `postcode_candidates.parquet` と `is_partial` フラグで正確に応答する。 | 全47都道府県 `postal_census_crosswalk.parquet`、`postcode_candidates.parquet`、`japan_postal_areas.parquet` | [`build_census_allocation()`](../src/jp_postal_polygons/population.py) / [`export_distribution()`](../src/jp_postal_polygons/exporter.py) |

---

## 7. 未収録監査・分類ルール（[`scripts/audit_unmapped_nationwide.py`](../scripts/audit_unmapped_nationwide.py)）

| # | ルール・処理名 | なぜ入れたか（理由） | 具体的な自治体・町字実例 | 実装箇所・シンボル |
|---|---|---|---|---|
| **A-1** | **実効選択範囲（`s_name_norm`）の既割当衝突除外** | `match.py` の `load_overrides()` が `(municipality, normalize_text(source_name))` を主キーとして同名全フィーチャに適用されるため、一部フィーチャが既に別郵便番号へ割当済みの `s_name` を `planned` 候補にすると既割当を上書き破壊してしまうため除外する。 | `45206` 宮崎県日向市 `日知屋本郷畑浦`（1フィーチャが `8830063 竹島町` に既割当）、`08229` 茨城県稲敷市 `江戸崎`（`3000504 江戸崎甲`）、`38205` 愛媛県新居浜市 `阿島`（`7920896 阿島（その他）`） | `_ASSIGNED_KEEP_TIERS` / `_classify_unmatched_row()` / `_classify_banchi_deferred()` ([audit_unmapped_nationwide.py](../scripts/audit_unmapped_nationwide.py)) |
| **A-2** | **`字` 後ろ断片の完全一致限定** (`_parts_structured`) | `A字B` 形式の `s_name` から親大字 `A` を切り離した `B`（`tail_parts`）に対し前方包含（`PARENT_OF_E` / `CHILD_OF_E`）を許すと、旧町村・大字が異なる無関係な別町域を誤候補に拾うため、`tail_parts` の照合は完全一致（`EXACT`）のみに制限する。 | 誤候補除外: `35201` 山口県下関市 `神田`→`豊北町大字神田上`、`04202` 宮城県石巻市 `明神南`→`門脇字明神`、`04321` 宮城県大河原町 `大谷地`→`大谷字...`<br>正当保全: `05202` 秋田県能代市 `二ツ井町飛根（富根）`→`飛根字富根` | [`_parts_structured()`](../scripts/audit_unmapped_nationwide.py) / [`_rel()`](../scripts/audit_unmapped_nationwide.py) |
| **A-3** | **全実住所郵便番号による親共有・競合グラフ** | 従来の未マッチ同士のみの競合判定では、既に `matched` や `banchi_split_deferred`（`その他`・甲乙）となっている兄弟郵便番号との親ポリゴン共有を見落とし、包括親郵便番号や兄弟行を `planned` に誤分類するため、全実住所行で競合を検証する（`（その他）` 補集合による正当な小字括弧の誤ブロックは回避）。 | `41204` 佐賀県多久市 `8460011 東多久町`（既マッチ `8460014 東多久町納所` 等と競合）、`01664` 北海道標茶町 `塘路原野`（`塘路（その他）` と競合）、`06202` 山形県米沢市 `大沢（大沢、笠松）`（`大沢（その他）` と共有）、`39387` 高知県仁淀川町 `用居甲（…）`（`用居乙` と共有） | `_is_catchall_paren()` / `_classify_banchi_deferred()` / `_process_pref()` ([audit_unmapped_nationwide.py](../scripts/audit_unmapped_nationwide.py)) |
| **A-4** | **MLIT 19.0b/20.0a 空間混在チェック ＆ `district_unit` 空候補禁止** | 名称上は 1対1 に見えてもポリゴン内に別郵便番号の MLIT 点が混在する区画を `single_parent`/`paren_no_boundary` へ倒し、また北海道の `○区` 単位自治体で MLIT 点の単独裏付けが無いまま候補ゼロで `planned / district_unit` に出す誤分類を廃止する。 | 空間混在除外: `01637` 北海道芽室町 `北伏古`（`北伏古南` 混在）、`05204` 秋田県大館市 `御坂町`（`美園町` 混在）、`12221` 千葉県八千代市 `村上団地`（`上高野` 混在）、`15210` 新潟県十日町市 `赤谷癸`（`越ケ沢壬` 混在）、`45201` 宮崎市 `大字恒久北/東`（`古城町`/`南町3丁目` 混在）<br>`district_unit` 整理: `01428` 長沼町（30件）・`01458` 東川町（4件） | [`_load_mlit_20a_town_centroids()`](../scripts/audit_unmapped_nationwide.py) / [`_compute_spatial_poly_postcodes()`](../scripts/audit_unmapped_nationwide.py) / [`_classify_unmatched_row()`](../scripts/audit_unmapped_nationwide.py) |
