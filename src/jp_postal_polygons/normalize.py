"""Pure deterministic Japanese address normalization and Japan Post row parsing."""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

REMAINDER_TOWN = "以下に掲載がない場合"

ITAIJI_DIC_PATH: Path = Path(__file__).resolve().parents[2] / "config" / "itaiji_dic.json"


def _load_variant_char_map() -> dict[str, str]:
    """Load strict CJK kanji variant mappings and add explicit kana/particle rules."""
    # itaiji_dic.json は t-sagara/jageocoder (CC0) ＋ geolonia/normalize-japanese-addresses (MIT, jisDai2.ts)
    # 由来の729字推移閉包マップ（utf_ken_all.zip 全件で別町名衝突0件、危険ペア 舟→船 等は除外）。
    # 例: 京都市下京区 有隣塩竃町→塩竈町、稚松本塩竃町→本塩竈町、および各地の ヶ/ヵ→ケ・之→の 表記揺れ。
    raw: dict[str, str] = json.loads(ITAIJI_DIC_PATH.read_text(encoding="utf-8"))
    merged = dict(raw)
    merged.update({"ヶ": "ケ", "ヵ": "ケ", "之": "の"})
    return merged


VARIANT_CHAR_MAP: dict[str, str] = _load_variant_char_map()

_VARIANT_TRANSLATION = str.maketrans(VARIANT_CHAR_MAP)

# digital-go-jp/abr-geocoder (MIT) + jageocoder 由来: 異体字セレクタ (IVS/SVS)・ゼロ幅文字を NFKC 前に除去
_DEFAULT_IGNORABLE_RE = re.compile(
    r"[\u00AD\u034F\u200B-\u200D\u2060\uFE00-\uFE0F\uFEFF\U000E0100-\U000E01EF]"
)
# 番地範囲記号 〜/～/~ は parse_ban_spec 向けに温存しつつ Unicode ダッシュ類を '-' へ統一
_UNICODE_DASH_RE = re.compile(
    r"[\u002D\uFE63\uFF0D\u2010\u2011\u2043\u02D6\u2212\u2012\u2013\u2014\u2015\uFE58]"
)
_LEADING_OAZA_RE = re.compile(r"^(?:大字|字)")
# 沖縄県南城市「玉城字垣花」↔「玉城垣花」、宮古島市「平良字大神」↔「平良大神」など町名途中の「大字/字」表記差吸収用
_MIDDLE_OAZA_RE = re.compile(
    r"(?<=[\u3040-\u309f\u30a0-\u30ff\u3400-\u4dbf\u4e00-\u9fff々ー])(?:大字|字)(?=.)"
)
# geolonia dict.ts 由来の促音揺れ（Strict 不一致かつ1対1非衝突時のみ normalize_relaxed で使用）
_RELAXED_TSU_TRANSLATION = str.maketrans({"ッ": "ツ", "っ": "ツ", "つ": "ツ"})
# 京都市右京区「嵯峨嵯峨大覚寺門前登リ町」↔「嵯峨大覚寺門前登り町」（カタカナ外来語保護のため漢字直後のみ）
_KANJI_RI_RE = re.compile(r"(?<=[\u3400-\u4dbf\u4e00-\u9fff])リ")
# 北海道旭川市「新富一条一丁目」↔「新富１条」、「四区一条」↔「４区１条」、「西神楽四線四号」↔「西神楽４線」、
# 札幌市北区「北十条西」、郡部の「東二線」「北三号」等の条・線・号・区表記吸収
# （上条・北条・北区・中線・本号等の非数字漢字は漢数字マッチ対象外として保護）
_KANJI_HOKKAIDO_UNIT_RE = re.compile(r"(?<![0-9])([一二三四五六七八九十百〇]+)([条線号区])")
# 北海道浦臼町「浦臼第一」↔「浦臼第1」・富山市「新庄北部第一」・岩手県雫石町「繋第五地割」等の第N漢数字吸収
_KANJI_DAI_UNIT_RE = re.compile(r"第([一二三四五六七八九十百〇]+)")
# 三重県名張市「すずらん台東一番町」↔「1番町」・新潟市中央区「西湊町通一ノ町」等の番町/の町吸収
# （Strict 不一致時限定、かつ東京都千代田区「一番丁」↔「一番町」保護のため先頭1文字以上の前置町名を必須とする）
_CHIWARI_BASE_RANGE_RE = re.compile(r"^(.+?)(第?)(\d+)地割[〜～~](?:.+?第?)?(\d+)地割$")


def _expand_chiwari_base_range(base_town_norm: str) -> tuple[str, ...]:
    """Expand contiguous chiwari ranges such as 岩手県九戸郡洋野町 '種市第8地割〜第14地割'."""
    # 例: 03507 岩手県洋野町「種市第８地割〜第１４地割（玉川、戸類家）」等11行 ↔ e-Stat「種市第八地割」〜「種市第一四地割」、
    # および 03366 西和賀町「下左草７７地割〜下左草８０地割」。上限200連番を超過する場合は安全側で展開しない。
    m = _CHIWARI_BASE_RANGE_RE.match(base_town_norm)
    if m is None:
        return ()
    prefix, dai_mark, start_str, end_str = m.groups()
    start, end = int(start_str), int(end_str)
    if start < 0 or end < start or end - start > 200:
        return ()
    return tuple(f"{prefix}{dai_mark}{num}地割" for num in range(start, end + 1))


_KANJI_BANCHO_NOMACHI_RE = re.compile(r"(?<=.)([一二三四五六七八九十百〇]+)(番町|の町)")
# 大阪府堺市各区「遠里小野町一丁」・「宮山台一丁」等の末尾〇丁（丁目ではない）吸収（Strict 不一致時のみ）
_KANJI_TRAILING_CHO_UNIT_RE = re.compile(
    r"(?<![一二三四五六七八九十百〇0-9])([一二三四五六七八九十百〇]+)丁$"
)

_KANJI_DIGITS: dict[str, int] = {
    "〇": 0,
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}

# 末尾のみ丁目漢数字を変換（東京都北区「十条」や街道名が「10条」に化ける誤変換を防止）
_TRAILING_KANJI_CHOME_RE = re.compile(r"([一二三四五六七八九十百〇0-9]+)丁目$")
_STRIP_CHOME_RE = re.compile(r"\d+丁目$")
_WHITESPACE_RE = re.compile(r"\s+")
_PAREN_START_RE = re.compile(r"[（(]")
# 東京23区（千代田区・港区・新宿区等）の超高層ビル階層別郵便番号を 2D 町域ポリゴンから除外
_BUILDING_FLOOR_RE = re.compile(r"(階|階層不明|高層棟|地階|B\d+)")
_CHOME_RANGE_RE = re.compile(
    r"^([一二三四五六七八九十百〇0-9]+)(?:[~〜～\-−‐]([一二三四五六七八九十百〇0-9]+))?$"
)
_BAN_RANGE_RE = re.compile(
    r"^([一二三四五六七八九十百〇0-9]+)(?:[~〜～]([一二三四五六七八九十百〇0-9]+))?$"
)
_SUB_BAN_RE = re.compile(r"^([0-9]+)(?:の|[-−‐]).*$")
# 東京都新宿区「西早稲田二丁目（1番1〜23号、2番）」など MLIT 街区点(1番1点)で分割不能な号レベル近似の検出
_HAS_SUB_SPLIT_RE = re.compile(r"(?:\d+(?:の|[-−‐])\d+|号)")
_CHOME_PREFIX_RE = re.compile(r"^([一二三四五六七八九十百〇0-9]+)丁目(.+)$")
# 京都市中心部（261xx）の「〇〇通〇〇上る/下る/東入/西入」等の通り名住所を明示保留にする判定。
# 単独の「通」文字のみは青森県六戸町「犬落瀬（…通目木…）」・福島市「桜本（木通沢）」・
# 徳島市「川内町（平石流通団地）」・美馬市「美馬町（…中通…）」等の小字/団地名に誤検知するため京都市域限定とする。
_TOURI_NON_KYOTO_KEYWORDS = ("上る", "下る", "東入", "西入", "上ル", "下ル")
_TOURI_KEYWORDS = ("通",) + _TOURI_NON_KYOTO_KEYWORDS
_TOURI_EXCLUDE_BANCHI_RE = re.compile(r"(?:番地|番|[0-9]+[〜～~][0-9]+)")


def _kanji_or_arabic_to_int(token: str) -> int | None:
    """Convert an Arabic or Kanji numeral string (1..999) into an integer."""
    if not token:
        return None
    if token.isascii() and token.isdigit():
        return int(token)

    if "〇" in token and "十" not in token and "百" not in token:
        digits: list[str] = []
        for ch in token:
            if ch in _KANJI_DIGITS:
                digits.append(str(_KANJI_DIGITS[ch]))
            elif ch.isascii() and ch.isdigit():
                digits.append(ch)
            else:
                return None
        return int("".join(digits))

    total = 0
    current = 0
    for ch in token:
        if ch in _KANJI_DIGITS:
            if ch == "〇":
                return None
            current = current * 10 + _KANJI_DIGITS[ch] if current else _KANJI_DIGITS[ch]
        elif ch.isascii() and ch.isdigit():
            current = current * 10 + int(ch)
        elif ch == "十":
            total += (current if current != 0 else 1) * 10
            current = 0
        elif ch == "百":
            total += (current if current != 0 else 1) * 100
            current = 0
        else:
            return None
    return total + current


def _strip_default_ignorable(s: str) -> str:
    """Remove BOM, zero-width chars, soft hyphens, and Unicode variation selectors."""
    return _DEFAULT_IGNORABLE_RE.sub("", s)


def _normalize_dashes(s: str) -> str:
    """Normalize Unicode dash and hyphen characters to ASCII '-' (preserving 〜/～/~)."""
    return _UNICODE_DASH_RE.sub("-", s)


def normalize_text(s: str) -> str:
    """Deterministically normalize Japanese town names for exact matching.

    Strips default-ignorable characters, applies NFKC normalization, removes all
    whitespace, applies deterministic variant-character mapping, and converts
    trailing Kanji chome numerals ONLY at the end of the string into Arabic
    digits + '丁目'.
    """
    text = _strip_default_ignorable(s)
    text = unicodedata.normalize("NFKC", text)
    text = _WHITESPACE_RE.sub("", text)
    text = text.translate(_VARIANT_TRANSLATION)

    def _replace_trailing_chome(match: re.Match[str]) -> str:
        num = _kanji_or_arabic_to_int(match.group(1))
        if num is None or num <= 0:
            return match.group(0)
        return f"{num}丁目"

    return _TRAILING_KANJI_CHOME_RE.sub(_replace_trailing_chome, text)


def _replace_kanji_hokkaido_unit(match: re.Match[str]) -> str:
    """Convert a Kanji numeral immediately preceding '条'/'線'/'号'/'区' to Arabic digits."""
    num = _kanji_or_arabic_to_int(match.group(1))
    if num is None or num <= 0:
        return match.group(0)
    return f"{num}{match.group(2)}"


def _replace_kanji_dai_unit(match: re.Match[str]) -> str:
    """Convert '第<Kanji>' ordinal expressions to '第<arabic>' in relaxed matching."""
    num = _kanji_or_arabic_to_int(match.group(1))
    if num is None or num <= 0:
        return match.group(0)
    return f"第{num}"


def _replace_kanji_suffix_unit(match: re.Match[str], suffix: str) -> str:
    """Convert '<Kanji><suffix>' to '<arabic><suffix>' in relaxed matching."""
    num = _kanji_or_arabic_to_int(match.group(1))
    if num is None or num <= 0:
        return match.group(0)
    return f"{num}{suffix}"


def normalize_relaxed(s: str) -> str:
    """Apply safe non-strict address equivalences for 1-to-1 fallback matching.

    Runs strict normalize_text(s) first, then applies deterministic heuristics:
    1. Strip leading '大字' or '字' only if the remainder is non-empty.
    2. Replace 'ノ' -> 'の'.
    3. Replace 'が' -> 'ケ'.
    4. Replace 'ッ', 'っ', 'つ' -> 'ツ'.
    5. Replace '埠頭' -> 'ふ頭', '通り' -> 'とおり', '番丁' -> '番町'.
    6. Replace kanji-preceded okurigana 'リ' -> 'り' without altering loanwords.
    7. Convert kanji numerals immediately preceding '条'/'線'/'号'/'区', '第<N>',
       '<N>番町'/'<N>の町', and trailing '<N>丁' into Arabic digits.
    """
    # geolonia dict.ts 由来ルールを Strict 不一致・1対1非衝突限定で段階適用:
    # 京都市右京区 嵯峨嵯峨中ノ島町↔嵯峨中之島町 (ノ→の)、嵯峨嵯峨大覚寺門前登リ町 (リ→り)、
    # 北海道旭川市 新富一条一丁目↔新富１条・四区一条↔４区１条・西神楽四線四号↔西神楽４線4号、
    # 北海道浦臼町 浦臼第一↔浦臼第1、三重県名張市 すずらん台東一番町↔1番町、堺市 遠里小野町一丁↔1丁 等を救済。
    text = normalize_text(s)
    stripped = _LEADING_OAZA_RE.sub("", text)
    if stripped:
        text = stripped
    text = text.replace("ノ", "の")
    text = text.replace("が", "ケ")
    text = text.translate(_RELAXED_TSU_TRANSLATION)
    text = text.replace("埠頭", "ふ頭")
    text = text.replace("通り", "とおり")
    text = text.replace("番丁", "番町")
    text = _KANJI_RI_RE.sub("り", text)
    text = _KANJI_HOKKAIDO_UNIT_RE.sub(_replace_kanji_hokkaido_unit, text)
    text = _KANJI_DAI_UNIT_RE.sub(_replace_kanji_dai_unit, text)
    text = _KANJI_BANCHO_NOMACHI_RE.sub(lambda m: _replace_kanji_suffix_unit(m, m.group(2)), text)
    text = _KANJI_TRAILING_CHO_UNIT_RE.sub(lambda m: _replace_kanji_suffix_unit(m, "丁"), text)
    return text


def normalize_relaxed_variants(s: str) -> tuple[str, ...]:
    """Return ordered unique relaxed normalization variants for fallback matching.

    The first element is always ``normalize_relaxed(s)``. When medial '大字'
    or '字' markers appear between kana/kanji and at least one trailing
    character (e.g. '玉城字垣花' -> '玉城垣花'), a second variant with those
    medial markers removed is appended.
    """
    base = normalize_relaxed(s)
    stripped_mid = _MIDDLE_OAZA_RE.sub("", base)
    if stripped_mid and stripped_mid != base:
        return (base, stripped_mid)
    return (base,)


def is_whole_municipality_ichien(town_raw: str, muni_row_count: int) -> bool:
    """Return True only when a municipality has a single postal row ending in 村一円/町一円."""
    # 長野県王滝村「王滝村一円」・平谷村「平谷村一円」・香川県直島町「直島町一円」等22町村は
    # 「以下に掲載がない場合」の代わりに町村名+一円1行のみを持つため remainder 扱いとする。
    # 一方、滋賀県多賀町 (25443, 40行中1行) の実在町名「一円」(5220317) を誤吸収しないよう
    # muni_row_count == 1 かつ 村一円/町一円 末尾のみに厳格限定する。
    return muni_row_count == 1 and town_raw.strip().endswith(("村一円", "町一円"))


def strip_chome(norm_name: str) -> str:
    """Remove trailing '<digits>丁目' from a normalized town name."""
    return _STRIP_CHOME_RE.sub("", norm_name)


def _split_paren(town_raw: str) -> tuple[str, str, bool]:
    """Split town_raw into (base_raw, paren_detail, has_paren)."""
    cleaned = _strip_default_ignorable(town_raw)
    match = _PAREN_START_RE.search(cleaned)
    if match is None:
        return cleaned, "", False
    base_raw = cleaned[: match.start()]
    rest = cleaned[match.end() :]
    paren_detail = rest[:-1] if rest.endswith(("）", ")")) else rest
    return base_raw, paren_detail, True


def _parse_chome_only_numbers(detail_nfkc: str) -> list[int] | None:
    """Parse NFKC parenthesis content if it is purely chome specification(s)."""
    normalized_detail = _normalize_dashes(detail_nfkc)
    if not normalized_detail.endswith("丁目"):
        return None
    parts = [part for part in re.split(r"[、・,]", normalized_detail) if part]
    if not parts:
        return None

    numbers: list[int] = []
    for part in parts:
        spec = part[:-2] if part.endswith("丁目") else part
        match = _CHOME_RANGE_RE.match(spec)
        if match is None:
            return None
        start = _kanji_or_arabic_to_int(match.group(1))
        if start is None or start <= 0:
            return None
        if match.group(2) is None:
            numbers.append(start)
        else:
            end = _kanji_or_arabic_to_int(match.group(2))
            if end is None or end < start or end - start > 100:
                return None
            numbers.extend(range(start, end + 1))

    return list(dict.fromkeys(numbers))


def parse_ban_spec(spec: str) -> tuple[frozenset[int], bool]:
    """Parse a banchi/ban specification string into block numbers and a sub-split flag."""
    detail = _normalize_dashes(
        _WHITESPACE_RE.sub("", unicodedata.normalize("NFKC", _strip_default_ignorable(spec)))
    )
    has_sub_split = bool(_HAS_SUB_SPLIT_RE.search(detail))
    cleaned = re.sub(r"番[^、,]*?号", "番", detail)
    cleaned = re.sub(r"(?:番地|番)$", "", cleaned)

    numbers: set[int] = set()
    for token in re.split(r"[、・,]", cleaned):
        if not token:
            continue
        stripped = re.sub(r"(?:番地|番)$", "", token)
        sub_match = _SUB_BAN_RE.match(stripped)
        if sub_match is not None:
            has_sub_split = True
            numbers.add(int(sub_match.group(1)))
            continue
        match = _BAN_RANGE_RE.match(stripped)
        if match is None:
            continue
        start = _kanji_or_arabic_to_int(match.group(1))
        if start is None or start < 0:
            continue
        if match.group(2) is None:
            numbers.add(start)
        else:
            end = _kanji_or_arabic_to_int(match.group(2))
            if end is None or end < start or end - start > 10000:
                continue
            numbers.update(range(start, end + 1))

    return frozenset(numbers), has_sub_split


def _parse_banchi_split_details(
    base_town_norm: str,
    detail_nfkc: str,
) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...], bool]:
    """Extract whole-chome expansions, per-chome banchi rules, and catchall flag."""
    if detail_nfkc == "その他":
        return (), (), True

    whole_chomes: list[str] = []
    partial_by_chome: dict[str, list[str]] = {}
    current_chome: str | None = None

    for seg in re.split(r"[、,]", detail_nfkc):
        if not seg:
            continue

        chome_nums = _parse_chome_only_numbers(seg)
        if chome_nums is not None:
            for num in chome_nums:
                chome_name = f"{base_town_norm}{num}丁目"
                if chome_name not in whole_chomes:
                    whole_chomes.append(chome_name)
            current_chome = None
            continue

        prefix_match = _CHOME_PREFIX_RE.match(seg)
        if prefix_match is not None:
            chome_num = _kanji_or_arabic_to_int(prefix_match.group(1))
            rest = prefix_match.group(2)
            if chome_num is not None and chome_num > 0:
                chome_name = f"{base_town_norm}{chome_num}丁目"
                current_chome = chome_name
                partial_by_chome.setdefault(chome_name, []).append(rest)
                continue

        if current_chome is not None:
            partial_by_chome.setdefault(current_chome, []).append(seg)
        else:
            partial_by_chome.setdefault(base_town_norm, []).append(seg)

    partial_rules = tuple((chome, "、".join(parts)) for chome, parts in partial_by_chome.items())
    return tuple(whole_chomes), partial_rules, False


@dataclass(frozen=True)
class ParsedPostalRow:
    """Normalized and categorized representation of one Japan Post utf_ken_all row."""

    municipality: str
    postcode: str
    pref_name: str
    city_name: str
    town_raw: str
    multi_postcode_flag: bool
    category: str
    base_town_norm: str
    expanded_towns_norm: tuple[str, ...]
    paren_detail: str
    whole_chomes_norm: tuple[str, ...] = ()
    partial_chome_rules: tuple[tuple[str, str], ...] = ()
    is_other_catchall: bool = False
    chome_presence_filter: str = ""
    direction_suffix_filter: str = ""
    multi_town_flag: bool = False


def parse_postal_row(row: list[str]) -> ParsedPostalRow:
    """Parse a raw utf_ken_all.csv row into a categorized ParsedPostalRow."""
    municipality = row[0].strip()
    postcode = row[2].strip()
    pref_name = row[6].strip()
    city_name = row[7].strip()
    town_raw = row[8].strip()
    multi_postcode_flag = row[9].strip() == "1"
    # utf_ken_all.csv 列12 (0-indexed): 1郵便番号が複数町域を表すフラグ（例: 02210 平川市 広船/小国/葛川/切明）
    multi_town_flag = len(row) > 12 and row[12].strip() == "1"

    base_raw, paren_detail, has_paren = _split_paren(town_raw)
    base_town_norm = normalize_text(base_raw)

    if town_raw == REMAINDER_TOWN or base_town_norm == REMAINDER_TOWN:
        return ParsedPostalRow(
            municipality=municipality,
            postcode=postcode,
            pref_name=pref_name,
            city_name=city_name,
            town_raw=town_raw,
            multi_postcode_flag=multi_postcode_flag,
            category="remainder",
            base_town_norm=base_town_norm,
            expanded_towns_norm=(),
            paren_detail="",
            multi_town_flag=multi_town_flag,
        )

    if not has_paren:
        chiwari_expanded = _expand_chiwari_base_range(base_town_norm)
        return ParsedPostalRow(
            municipality=municipality,
            postcode=postcode,
            pref_name=pref_name,
            city_name=city_name,
            town_raw=town_raw,
            multi_postcode_flag=multi_postcode_flag,
            category="normal",
            base_town_norm=base_town_norm,
            expanded_towns_norm=chiwari_expanded or (base_town_norm,),
            paren_detail="",
            multi_town_flag=multi_town_flag,
        )

    detail_nfkc = _WHITESPACE_RE.sub("", unicodedata.normalize("NFKC", paren_detail))

    # 東京23区等の高層ビル所在町域にある「（次のビルを除く）」は親町域そのものの郵便番号なので normal 扱い
    if detail_nfkc == "次のビルを除く":
        return ParsedPostalRow(
            municipality=municipality,
            postcode=postcode,
            pref_name=pref_name,
            city_name=city_name,
            town_raw=town_raw,
            multi_postcode_flag=multi_postcode_flag,
            category="normal",
            base_town_norm=base_town_norm,
            expanded_towns_norm=(base_town_norm,),
            paren_detail=paren_detail,
            multi_town_flag=multi_town_flag,
        )

    if _BUILDING_FLOOR_RE.search(detail_nfkc):
        return ParsedPostalRow(
            municipality=municipality,
            postcode=postcode,
            pref_name=pref_name,
            city_name=city_name,
            town_raw=town_raw,
            multi_postcode_flag=multi_postcode_flag,
            category="building_floor",
            base_town_norm=base_town_norm,
            expanded_towns_norm=(),
            paren_detail=paren_detail,
            multi_town_flag=multi_town_flag,
        )

    if detail_nfkc in ("丁目",):
        return ParsedPostalRow(
            municipality=municipality,
            postcode=postcode,
            pref_name=pref_name,
            city_name=city_name,
            town_raw=town_raw,
            multi_postcode_flag=multi_postcode_flag,
            category="normal",
            base_town_norm=base_town_norm,
            expanded_towns_norm=(base_town_norm,),
            paren_detail=paren_detail,
            chome_presence_filter="with_chome",
            multi_town_flag=multi_town_flag,
        )

    if detail_nfkc in ("番地",):
        return ParsedPostalRow(
            municipality=municipality,
            postcode=postcode,
            pref_name=pref_name,
            city_name=city_name,
            town_raw=town_raw,
            multi_postcode_flag=multi_postcode_flag,
            category="normal",
            base_town_norm=base_town_norm,
            expanded_towns_norm=(base_town_norm,),
            paren_detail=paren_detail,
            chome_presence_filter="without_chome",
            multi_town_flag=multi_town_flag,
        )

    chome_numbers = _parse_chome_only_numbers(detail_nfkc)
    if chome_numbers is not None:
        expanded = tuple(f"{base_town_norm}{num}丁目" for num in chome_numbers)
        return ParsedPostalRow(
            municipality=municipality,
            postcode=postcode,
            pref_name=pref_name,
            city_name=city_name,
            town_raw=town_raw,
            multi_postcode_flag=multi_postcode_flag,
            category="chome_only",
            base_town_norm=base_town_norm,
            expanded_towns_norm=expanded,
            paren_detail=paren_detail,
            multi_town_flag=multi_town_flag,
        )

    touri_keywords = (
        _TOURI_KEYWORDS if municipality.startswith("261") else _TOURI_NON_KYOTO_KEYWORDS
    )
    if any(kw in detail_nfkc for kw in touri_keywords) and not _TOURI_EXCLUDE_BANCHI_RE.search(
        detail_nfkc
    ):
        return ParsedPostalRow(
            municipality=municipality,
            postcode=postcode,
            pref_name=pref_name,
            city_name=city_name,
            town_raw=town_raw,
            multi_postcode_flag=multi_postcode_flag,
            category="homonym_touri",
            base_town_norm=base_town_norm,
            expanded_towns_norm=(),
            paren_detail=paren_detail,
            multi_town_flag=multi_town_flag,
        )

    # 札幌市白石区「南郷通（南）/（北）」「本通（南）/（北）」・石川県七尾市「石崎町（東）/（西）」等の
    # 末尾方角サフィックス指定を保持する（鶴居村「中雪裡（西）」のように e-Stat 側に方角がない場合のため
    # category="banchi_split" のまま維持し、match.py 側で方角一致時のみ直接確定する）。
    direction_filter = detail_nfkc if detail_nfkc in ("南", "北", "東", "西") else ""

    whole_chomes_norm, partial_chome_rules, is_other_catchall = _parse_banchi_split_details(
        base_town_norm,
        detail_nfkc,
    )
    chiwari_expanded = (
        _expand_chiwari_base_range(base_town_norm)
        if (
            not whole_chomes_norm
            and not is_other_catchall
            and not re.search(r"[0-9番]", detail_nfkc)
        )
        else ()
    )
    if chiwari_expanded:
        whole_chomes_norm = chiwari_expanded
        partial_chome_rules = ()
    return ParsedPostalRow(
        municipality=municipality,
        postcode=postcode,
        pref_name=pref_name,
        city_name=city_name,
        town_raw=town_raw,
        multi_postcode_flag=multi_postcode_flag,
        category="banchi_split",
        base_town_norm=base_town_norm,
        expanded_towns_norm=chiwari_expanded,
        paren_detail=paren_detail,
        whole_chomes_norm=whole_chomes_norm,
        partial_chome_rules=partial_chome_rules,
        is_other_catchall=is_other_catchall,
        direction_suffix_filter=direction_filter,
        multi_town_flag=multi_town_flag,
    )
