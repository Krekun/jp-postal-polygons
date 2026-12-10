# jp-postal-polygons (Japan 7-Digit Postal Code Polygons & Estimated Population)

[🇯🇵 日本語](README.md) | 🇺🇸 English

Open, free, and reproducible **estimated 7-digit postal code polygons** and **2020 Census area-weighted population & household estimates** across all 47 prefectures of Japan (**110,167 areas**; Data: **CC BY 4.0**, Code: **MIT**).

- **🗺️ Interactive Web Map**: **https://postal-data.kuretan-lab.com/**
- **📦 Download Files (GitHub Releases `v2026.12.3`)**: **https://github.com/Krekun/jp-postal-polygons/releases/tag/v2026.12.3**
- **🤗 Query Directly with DuckDB / Python (Hugging Face)**: **https://huggingface.co/datasets/Krekun/jp-postal-polygons**

> **Disclaimer**: These are **unofficial estimated data** derived from public open datasets. Suitable for trade-area analysis and rough delivery-zone planning; standalone reliance for official postal delivery verification, legal registration, or taxation is **not recommended** (use alongside official sources). Statutory public surveying under Japan's Survey Act and misleading government-authorship claims remain prohibited.

---

## 1. Suitable Uses & Usage Notes (Commercial Use OK)

| ⭕ Suitable Uses | ⚠️ Not Recommended for Standalone Use (Use Official Data Alongside) |
|---|---|
| Trade-area analysis & rough population estimates by postal code | Official postal delivery verification or routing |
| Heatmaps and area visualizations in BI tools / Web apps | Legal, tax, registration, or electoral boundary proof |
| Statistical analysis & ML combining postal codes with 2020 Census | 1m-precision navigation (public surveying under the Survey Act is prohibited) |

**📋 Commercial Use: Allowed (CC BY 4.0)** — Minimal attribution for maps/slides/reports (see [docs/SOURCES.md](docs/SOURCES.md) for full redistribution notices):
```text
Source: jp-postal-polygons by Kuretan (CC BY 4.0, https://postal-data.kuretan-lab.com/ — unofficial estimated data)
```

> **Key Facts About Japanese Postal Codes & This Dataset**
> - **Private management & monthly updates**: Postal codes are managed by Japan Post for mail delivery (not administrative boundaries) and are updated **monthly** (while the Census is every 5 years).
> - **Skyscraper floors, large-business codes & PO boxes provided as separate point files**: Floor-specific skyscraper codes, individual large-business codes (`JIGYOSYO.CSV`), and PO boxes are excluded from 2D polygons, and are provided separately as point data (`special_postcodes.parquet` / `special_postcodes_{version}.zip` and Hugging Face `special/`; **25,845** detail rows / **25,621** unique codes: 86 skyscrapers / 3,437 floor codes, 20,264 large-office rows, 2,144 PO-box rows).
> - **Catch-all `0000` codes & exclaves**: Includes broad catch-all codes (`0000`, "areas not listed below") and many exclaves (*tobichi*).

---

## 2. Schema & Sample Rows

Each row represents **`municipality_code` × `postal_code`**. Always treat `postal_code` and `municipality_code` as **strings** to preserve leading zeros.

| `postal_code` (string) | `municipality_code` (string) | `ward_name` | `postal_town` | `population_est` | `is_partial` | `geometry` |
|---|---|---|---|---:|---|---|
| `"1000005"` | `"13101"` | 千代田区 | 丸の内 | 12.0 | `false` | `MULTIPOLYGON(...)` |
| `"4500002"` | `"23105"` | 名古屋市中村区 | 名駅 | 1,240.0 | `false` | `MULTIPOLYGON(...)` |
| `"6180000"` | `"26303"` | 乙訓郡大山崎町 | 以下に掲載がない場合 | 145.2 | `false` | `MULTIPOLYGON(...)` |

> **JOIN Tip**: A single postal code can span multiple municipalities (e.g., `6180000`), resulting in multiple rows.

---

## 3. Quick Start

### 🗺️ QGIS (Prefecture GeoJSON ZIP)
1. Download and unzip `geojson_v2026.12.3.zip` from [GitHub Releases](https://github.com/Krekun/jp-postal-polygons/releases/tag/v2026.12.3).
2. Drag & drop a prefecture file (e.g., `geojson/23.geojson.gz` for Aichi) into QGIS.

### 🦆 DuckDB / Python (Zero-Download `hf://` Query)
Load `spatial` **before** `httpfs`:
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

---

## 4. License & Primary Sources
- **Code**: [MIT License](LICENSE) (`Copyright (c) 2026 Kuretan`)
- **Data**: [CC BY 4.0](LICENSE-DATA) (`Kuretan`)
- **Primary Sources**: e-Stat 2020 Census (`A002005212020`), MLIT Location Reference Information (`20.0a` / `19.0b`), Japan Post (`utf_ken_all.zip`), Digital Agency Address Base Registry (ABR), and municipal official override tables (`config/overrides/*.csv` / `data/override_sources/manifest.json`). See [docs/SOURCES.md](docs/SOURCES.md) for full details.
