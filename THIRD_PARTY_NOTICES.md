# Third-Party Notices / サードパーティ権利表示

Copyright (c) 2026 Kuretan

This project (`jp-postal-polygons`) incorporates knowledge and dictionary data from the following third-party open-source projects (runtime Python dependencies are declared in `pyproject.toml` and `uv.lock`). Please retain these notices in accordance with their respective licenses.

---

## 1. Address Normalization & Kanji Variant Dictionary References

Details of the kanji variant equivalence dictionary and normalization rules are documented in [`config/itaiji_dic_README.md`](config/itaiji_dic_README.md).

### 1.1 `t-sagara/jageocoder`
- **Source**: https://github.com/t-sagara/jageocoder
- **Referenced Component**: `jageocoder/itaiji_dic.json`
- **License**: **CC0-1.0** (Creative Commons Zero v1.0 Universal)
- **Usage in this project**: Base CJK kanji variant dictionary in `config/itaiji_dic.json` (filtered to strictly CJK ideographs; kana/okurigana rules excluded from the strict kanji dictionary).

### 1.2 `geolonia/normalize-japanese-addresses`
- **Source**: https://github.com/geolonia/normalize-japanese-addresses
- **Referenced Components**: `src/lib/dictionaries/jisDai2.ts`, `src/lib/dict.ts`
- **License**: **MIT License**
- **Usage in this project**: JIS Level-2 / Kyujitai-to-Shinjitai pairs (`jisDai2.ts`) and strictly verified unambiguous variant kanji pairs (`dict.ts`) added to `config/itaiji_dic.json` without introducing distinct-town collisions or 2-cycles.

```text
MIT License

Copyright 2020 Geolonia Inc.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

### 1.3 `digital-go-jp/abr-geocoder`
- **Source**: https://github.com/digital-go-jp/abr-geocoder
- **Referenced Component**: Unicode default-ignorable / variation selector stripping and dash/hyphen normalization knowledge
- **License**: **MIT License**
- **Usage in this project**: Reference for stripping Unicode default-ignorable and variation selector characters (BOM, zero-width spaces, SVS `\uFE00-\uFE0F`, IVS `\U000E0100-\U000E01EF`, `\u00AD`, `\u034F`) and normalizing Unicode dash/hyphen variants in `src/jp_postal_polygons/normalize.py`.

```text
Copyright (c) Digital Agency, Government of Japan (digital-go-jp/abr-geocoder)
Licensed under the MIT License: https://opensource.org/licenses/MIT
```

---

## 2. Public Reference Datasets (Digital Agency Address Base Registry)

In addition to Japan Post, e-Stat, and MLIT ISJ data (documented in [`docs/SOURCES.md`](docs/SOURCES.md)), optional spatial resolution uses the following public dataset when fetched via `--include-abr`:

### 2.1 Digital Agency Address Base Registry (`mt_town` / `mt_town_pos`)
- **Provider**: Digital Agency, Government of Japan (デジタル庁)
- **Source**: https://www.digital.go.jp/policies/base_registry_address
- **License**: **Public Data License (Version 1.0)** / **公共データ利用規約（第1.0版）** (CC BY 4.0 compatible)
- **Usage in this project**: Town master (`mt_town_pref{code}.csv.zip`) and town representative coordinates (`mt_town_pos_pref{code}.csv.zip`) are joined locally to resolve street-address homonym areas (`homonym_touri_deferred`) and absorbed towns (`abr_absorbed_town_split`) via `src/jp_postal_polygons/spatial_abr.py`. Raw ZIPs are not redistributed in the repository.
