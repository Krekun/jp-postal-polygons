# `itaiji_dic.json` (CJK Kanji Variant Equivalence Dictionary)

- **Total entries**: 729 single-character (`1 -> 1`) mappings
- **Properties**: Strictly CJK kanji variants, deterministically sorted (`sort_keys=True`), cycle-free, chain-free (transitively closed: no `dst` appears as a `src` key), and zero self-mappings (`src != dst`).

## Primary OSS Sources

1. **`t-sagara/jageocoder`** (`jageocoder/itaiji_dic.json`, **CC0-1.0**):
   - Base CJK kanji variant dictionary (filtered to strictly CJK ideographs; kana/okurigana rules excluded from the strict kanji dictionary).
2. **`geolonia/normalize-japanese-addresses`** (`src/lib/dictionaries/jisDai2.ts`, **MIT**):
   - JIS Level-2 / Kyujitai-to-Shinjitai pairs added for any `src` not already present (while avoiding 2-cycles with `jageocoder` canonical targets).
3. **`geolonia/normalize-japanese-addresses`** (`src/lib/dict.ts`, **MIT**) & verified project pairs:
   - Strictly verified unambiguous variant kanji pairs only (e.g., `渕→淵`, `﨑→崎`, `塚→塚`, `巿→市`, `曾→曽`, `莵→菟`→`兎`, `鴬→鶯`, `濤→涛`, `麸→麩`, `靱→靭`, `篭→籠`, `竃→竈`, `薮→藪`, `麴→麹`, etc.). Distinct-word or colliding pairs such as `釜→竈`, `舟→船`, `ニ→二`, `ハ→八`, `狛→拍`, `浪→波`, `椙→杉` are **never** included (verified 0 distinct-town collisions across all Japanese municipalities in `utf_ken_all.csv`).
4. **`digital-go-jp/abr-geocoder`** (**MIT**):
   - Reference for stripping Unicode default-ignorable / variation selector characters (BOM, zero-width spaces, SVS `\uFE00-\uFE0F`, IVS `\U000E0100-\U000E01EF`, `\u00AD`, `\u034F`) and normalizing Unicode dash/hyphen variants in `normalize.py`.

## Normalization Policy

- **`config/itaiji_dic.json` + `normalize_text()` (Strict Key)**:
  - Stores strictly CJK kanji variant equivalences (plus `ヶ`/`ヵ`→`ケ`, `之`→`の` in `normalize.py`), strips default-ignorable characters, applies NFKC, removes whitespace, and converts trailing Kanji chome numerals only at string end.
- **`normalize_relaxed()` (Relaxed Fallback Key)**:
  - Broader kana, prefix, and lexical heuristics (`大字`/`字` strip when non-empty, `ノ`→`の`, `が`→`ケ`, `ッ`/`っ`/`つ`→`ツ`, `埠頭`→`ふ頭`, `通り`→`とおり`, `番丁`→`番町`, and kanji-preceded okurigana `リ`→`り`) are isolated in `normalize_relaxed()` so they only run as a 1-to-1 non-conflicting fallback in `match.py`.
