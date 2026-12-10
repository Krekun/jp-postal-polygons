"""Regression tests for Stage 2 planned-144 overrides and nationwide audit rules."""

from __future__ import annotations

import csv
import importlib.util
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from jp_postal_polygons.config import (
    AUDIT_REJECTED_PATH,
    OVERRIDES_DIR,
    ROOT_DIR,
    override_paths_for_prefs,
)
from jp_postal_polygons.match import EstatFeatureMeta, load_overrides, run_matching
from jp_postal_polygons.normalize import normalize_text, parse_postal_row
from jp_postal_polygons.unmapped_audit import (
    AUDIT_REJECTED_COLUMNS,
    apply_audit_rejected_override,
    find_unused_audit_rejected_keys,
    load_audit_rejected,
)

DENIED_SOURCE_DOMAINS = (
    "google.com",
    "google.co.jp",
    "yahoo.co.jp",
    "mapion.co.jp",
    "navitime.co.jp",
    "openstreetmap.org",
    "wikipedia.org",
    "zenrin.co.jp",
    "its-mo.com",
)

VALID_ARCHIVE_STATUSES = frozenset(
    {
        "verified",
        "reachable",
        "not_found",
        "restricted",
        "temporary_error",
        "content_mismatch",
        "pending",
    }
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _assert_valid_archive_fields(archive_url: str, archive_captured_at: str, context: str) -> None:
    parsed = urllib.parse.urlparse(archive_url)
    assert parsed.scheme == "https", f"Non-HTTPS archive_url ({context}): {archive_url}"
    assert parsed.hostname in ("web.archive.org", "warp.da.ndl.go.jp"), (
        f"Invalid archive host ({context}): {archive_url}"
    )
    captured_at = datetime.fromisoformat(archive_captured_at)
    assert captured_at.tzinfo is not None, f"Missing timezone in archive_captured_at ({context})"


def _load_audit_module() -> Any:
    path = ROOT_DIR / "scripts" / "audit_unmapped_nationwide.py"
    if not path.is_file():
        pytest.skip("scripts/audit_unmapped_nationwide.py is not present in container test image")
    spec = importlib.util.spec_from_file_location("audit_unmapped_nationwide", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _prow(muni: str, postcode: str, city: str, town: str):
    return parse_postal_row(
        [muni, postcode[:3], postcode, "", "", "", "", city, town, "0", "0", "0", "0", "0", "0"]
    )


def test_all_override_csvs_schema_and_no_conflicts() -> None:
    files = sorted(OVERRIDES_DIR.glob("*.csv"))
    assert len(files) >= 26
    total_rows = 0
    required_cols = (
        "municipality",
        "key_code",
        "source_name",
        "postal_code",
        "postal_town",
        "reason",
        "source_url",
        "census_year",
    )
    for csv_path in files:
        with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            assert tuple(reader.fieldnames or ()) == required_cols, f"Bad header in {csv_path}"
            for row in reader:
                muni = (row["municipality"] or "").strip()
                if not muni:
                    continue
                total_rows += 1
                assert len(muni) == 5 and muni.isdigit()
                assert row["key_code"].strip()
                assert row["source_name"].strip()
                assert len(row["postal_code"].strip()) == 7
                assert row["reason"].strip()
                src_url = (row["source_url"] or "").strip()
                assert src_url, f"Empty source_url in {csv_path}: {muni} {row['key_code']}"
                assert src_url.startswith(("http://", "https://"))
                parsed = urllib.parse.urlparse(src_url)
                host = (parsed.hostname or "").lower().rstrip(".")
                assert not any(
                    host == d or host.endswith(f".{d}") for d in DENIED_SOURCE_DOMAINS
                ), (
                    f"Source URL domain not permitted by project source adoption policy in "
                    f"{csv_path}: {src_url}"
                )
                path = parsed.path.strip("/").lower()
                assert path not in ("", "index.html", "index.htm", "top") or bool(parsed.query), (
                    f"Generic municipal homepage forbidden in {csv_path}: {src_url}"
                )
                assert row["census_year"].strip() == "2020"
    assert total_rows >= 450
    loaded = load_overrides(files)
    assert len(loaded) >= 414


def test_planned_144_approved_and_excluded_overrides() -> None:
    ov = load_overrides(
        override_paths_for_prefs(("01", "02", "03", "04", "08", "12", "15", "26", "45"))
    )
    postal_rows = [
        _prow("01228", "0741162", "深川市", "音江町（菊丘）"),
        _prow("01634", "0810204", "鹿追町", "笹川北"),
        _prow("02307", "0301402", "外ヶ浜町", "平舘"),
        _prow("03366", "0295505", "西和賀町", "湯本２９地割、湯本３０地割"),
        _prow("03366", "0295512", "西和賀町", "川尻４０地割、川尻４１地割"),
        _prow("04215", "9896401", "大崎市", "岩出山（上真山、葛岡）"),
        _prow("08207", "3070001", "結城市", "結城"),
        _prow("12221", "2760035", "八千代市", "大和田新田（高津団地）"),
        _prow("12221", "2760035", "八千代市", "高津（高津団地）"),
        _prow("12221", "2760027", "八千代市", "村上（村上団地）"),
        _prow("15103", "9518055", "新潟市中央区", "礎町通"),
        _prow("26211", "6100343", "京田辺市", "大住"),
        _prow("45206", "8830062", "日向市", "日知屋"),
        _prow("45206", "8830063", "日向市", "竹島町"),
    ]
    feats = [
        EstatFeatureMeta("01228", 0, "012280230", "字菊丘", normalize_text("字菊丘"), False),
        EstatFeatureMeta("01634", 0, "016340180", "笹川", normalize_text("笹川"), False),
        EstatFeatureMeta(
            "02307", 0, "02307001044", "字平舘後田", normalize_text("字平舘後田"), False
        ),
        EstatFeatureMeta(
            "02307",
            1,
            "02307001034",
            "字平舘石崎館長屋形",
            normalize_text("字平舘石崎館長屋形"),
            False,
        ),
        EstatFeatureMeta("03366", 0, "033660040", "湯本", normalize_text("湯本"), False),
        EstatFeatureMeta("03366", 1, "033660100", "川尻", normalize_text("川尻"), False),
        EstatFeatureMeta(
            "04215",
            0,
            "04215144001",
            "岩出山字上真山小倉",
            normalize_text("岩出山字上真山小倉"),
            False,
        ),
        EstatFeatureMeta(
            "04215",
            1,
            "04215144002",
            "岩出山字上真山菅沢",
            normalize_text("岩出山字上真山菅沢"),
            False,
        ),
        EstatFeatureMeta(
            "08207", 0, "08207001719", "大字結城上の宮", normalize_text("大字結城上の宮"), False
        ),
        EstatFeatureMeta(
            "08207", 1, "08207001700", "大字結城大谷瀬町", normalize_text("大字結城大谷瀬町"), False
        ),
        EstatFeatureMeta("12221", 0, "12221030001", "高津団地", normalize_text("高津団地"), False),
        EstatFeatureMeta("12221", 1, "12221029001", "村上団地", normalize_text("村上団地"), False),
        EstatFeatureMeta(
            "15103", 0, "15103018001", "礎町通一ノ町", normalize_text("礎町通一ノ町"), False
        ),
        EstatFeatureMeta(
            "15103", 1, "15103018004", "礎町通四ノ町", normalize_text("礎町通四ノ町"), False
        ),
        EstatFeatureMeta("26211", 0, "26211008001", "大住東林", normalize_text("大住東林"), False),
        EstatFeatureMeta(
            "26211", 1, "26211008005", "大住健康ケ丘", normalize_text("大住健康ケ丘"), False
        ),
        EstatFeatureMeta(
            "45206", 0, "45206004009", "日知屋本郷永江", normalize_text("日知屋本郷永江"), False
        ),
        EstatFeatureMeta(
            "45206", 1, "45206004038", "日知屋本郷畑浦", normalize_text("日知屋本郷畑浦"), False
        ),
    ]
    cw, ps = run_matching(feats, postal_rows, overrides=ov)
    by_kc = {r.key_code: r for r in cw}
    # Approved overrides resolve via tier0_override
    assert by_kc["012280230"].postcode == "0741162"
    assert by_kc["016340180"].postcode == "0810204"
    assert by_kc["02307001044"].postcode == "0301402"
    assert by_kc["033660040"].postcode == "0295505"
    assert by_kc["04215144001"].postcode == "9896401"
    assert by_kc["08207001719"].postcode == "3070001"
    assert by_kc["12221030001"].postcode == "2760035"
    assert by_kc["15103018001"].postcode == "9518055"
    assert by_kc["26211008001"].postcode == "6100343"
    assert by_kc["45206004009"].postcode == "8830062"

    # Excluded contaminated / conflicting polygons stay untouched by tier0_override
    for excluded_kc in (
        "02307001034",
        "033660100",
        "04215144002",
        "08207001700",
        "12221029001",
        "15103018004",
        "26211008005",
        "45206004038",
    ):
        assert by_kc[excluded_kc].match_tier != "tier0_override"

    # Both 2760035 Takatsu-danchi banchi_split postal rows resolve via tier0_override
    matched_pcs = {(r.postcode, r.town_raw): r.status for r in ps}
    assert matched_pcs[("2760035", "大和田新田（高津団地）")] == "partial_banchi_split"
    assert matched_pcs[("2760035", "高津（高津団地）")] == "partial_banchi_split"


def test_audit_script_deterministic_guards() -> None:
    audit = _load_audit_module()

    # Rule A-2: 字-detached tail allows EXACT only, never prefix/substring drift
    assert audit._rel("神田", "豊北町大字神田上") is None
    assert audit._rel("明神南", "門脇字明神") is None
    assert audit._rel("大谷地", "大谷字荒屋敷後") is None
    assert audit._rel("富根", "飛根字富根") == "EXACT"

    # Rule A-1 / A-3 / A-4 in _classify_unmatched_row
    polys = [("日知屋本郷畑浦", "日知屋本郷畑浦"), ("御坂町", "御坂町")]
    # Assigned s_name collision -> single_parent (share >= 2)
    cat, reason, _, _, share = audit._classify_unmatched_row(
        pref_code="45",
        postcode="8830062",
        town_raw="日知屋",
        polys=polys,
        rels=[(0, "CHILD_OF_E")],
        all_claim={0: {"8830062"}},
        assigned_snames={"日知屋本郷畑浦"},
        contained_map={},
        ku_mode=False,
        ku_feats=[],
        n_free=2,
    )
    assert (cat, reason) == ("source_limit", "single_parent") and share >= 2

    # MLIT foreign postcode inside polygon -> single_parent (share >= 2)
    cat, reason, _, _, share = audit._classify_unmatched_row(
        pref_code="05",
        postcode="0170873",
        town_raw="御坂",
        polys=polys,
        rels=[(1, "PARENT_OF_E")],
        all_claim={1: {"0170873"}},
        assigned_snames=set(),
        contained_map={"御坂町": {"0170873", "0170874"}},
        ku_mode=False,
        ku_feats=[],
        n_free=2,
    )
    assert (cat, reason) == ("source_limit", "single_parent") and share >= 2

    # Hokkaido numeric-ku mode: never candidate-less planned; mixed -> single_parent, empty -> no_counterpart, clean -> district_unit
    cat, reason, _, _, share = audit._classify_unmatched_row(
        pref_code="01",
        postcode="0691476",
        town_raw="西６線南",
        polys=[],
        rels=[],
        all_claim={},
        assigned_snames=set(),
        contained_map={},
        ku_mode=True,
        ku_feats=[("三〇区", False, {"0691476", "0691485"})],
        n_free=0,
    )
    assert (cat, reason) == ("source_limit", "single_parent") and share == 2

    cat, reason, _, _, _ = audit._classify_unmatched_row(
        pref_code="01",
        postcode="0691463",
        town_raw="東１３線南",
        polys=[],
        rels=[],
        all_claim={},
        assigned_snames=set(),
        contained_map={},
        ku_mode=True,
        ku_feats=[("一九区", True, set())],
        n_free=1,
    )
    assert (cat, reason) == ("source_limit", "no_counterpart")

    cat, reason, _, cand, _ = audit._classify_unmatched_row(
        pref_code="01",
        postcode="0699999",
        town_raw="テスト線",
        polys=[],
        rels=[],
        all_claim={},
        assigned_snames=set(),
        contained_map={},
        ku_mode=True,
        ku_feats=[("九九区", True, {"0699999"})],
        n_free=1,
    )
    assert (cat, reason) == ("planned", "district_unit") and cand == ["九九区"]

    # Rule A-3 in _classify_banchi_deferred: catchall sibling shares parent vs distinct koaza preserved
    cat, reason, _, _, share = audit._classify_banchi_deferred(
        postcode="9921203",
        town_raw="大沢（大沢、笠松）",
        paren_detail="大沢、笠松",
        polys=[("大字大沢", "大字大沢")],
        catchall_siblings_by_base={"大沢": {"9921303"}},
    )
    assert (cat, reason) == ("source_limit", "single_parent") and share == 2

    cat, reason, _, cand, _ = audit._classify_banchi_deferred(
        postcode="7871223",
        town_raw="勝間（勝間川）",
        paren_detail="勝間川",
        polys=[("勝間川", "勝間川")],
        catchall_siblings_by_base={"勝間": {"7871224"}},
    )
    assert (cat, reason) == ("planned", "paren_candidate") and cand == ["勝間川"]


def test_archive_override_sources_security_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archiver_path = ROOT_DIR / "scripts" / "archive_override_sources.py"
    if not archiver_path.is_file():
        pytest.skip("scripts/archive_override_sources.py is not present")
    spec = importlib.util.spec_from_file_location("archive_override_sources", archiver_path)
    assert spec is not None and spec.loader is not None
    archiver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(archiver)

    # 1. Invalid prefecture filename stem or municipality code rejected
    bad_stem_dir = tmp_path / "bad_stem"
    bad_stem_dir.mkdir()
    (bad_stem_dir / "xx.csv").write_text(
        "municipality,source_url,reason\n01101,https://example.jp/page.html,test\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="invalid prefecture CSV stem"):
        archiver.collect_override_urls(bad_stem_dir)

    bad_muni_dir = tmp_path / "bad_muni"
    bad_muni_dir.mkdir()
    (bad_muni_dir / "01.csv").write_text(
        "municipality,source_url,reason\n01101/../../etc,https://example.jp/page.html,test\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="invalid municipality code"):
        archiver.collect_override_urls(bad_muni_dir)

    # 2. Private/loopback IPs blocked in download_and_archive and stale cleanup preserves unrelated files
    ov_dir = tmp_path / "ov"
    ov_dir.mkdir()
    (ov_dir / "01.csv").write_text(
        "municipality,source_url,reason\n01101,https://127.0.0.1/secret.html,test\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    unrelated_file = out_dir / "README.txt"
    unrelated_file.write_text("keep me", encoding="utf-8")
    stale_archive = out_dir / "01_01101_00000000.html"
    stale_archive.write_text("stale", encoding="utf-8")

    monkeypatch.setattr(
        archiver.socket,
        "getaddrinfo",
        lambda host, port, *_a, **_kw: [(2, 1, 6, "", ("127.0.0.1", port))],
    )
    archived, failures = archiver.download_and_archive(out_dir=out_dir, overrides_dir=ov_dir)
    assert archived == []
    assert len(failures) == 1
    assert "Blocked non-public IP" in failures[0]["error"]
    assert unrelated_file.is_file()
    assert not stale_archive.exists()

    # 3. Redirect handler blocks disallowed policy domains and generic homepages
    handler = archiver._SafeRedirectHandler(allow_archive_hosts=False)
    orig_req = urllib.request.Request("https://www.city.example.lg.jp/info/towns.html")
    from http.client import HTTPMessage

    hdrs = HTTPMessage()
    monkeypatch.setattr(
        archiver.socket,
        "getaddrinfo",
        lambda host, port, *_a, **_kw: [(2, 1, 6, "", ("93.184.216.34", port))],
    )
    for bad_target in (
        "https://www.openstreetmap.org/way/123",
        "https://maps.google.com/place/foo",
        "https://www.city.example.lg.jp/",
    ):
        with pytest.raises(ValueError):
            handler.redirect_request(orig_req, None, 302, "Found", hdrs, bad_target)  # type: ignore[arg-type]

    # 4. Transient errors do not overwrite previously verified snapshots
    existing_entry = {
        "url": "https://www.city.example.lg.jp/towns.pdf",
        "archive_url": "https://web.archive.org/web/20250101000000/https://www.city.example.lg.jp/towns.pdf",
        "archive_provider": "wayback",
        "archive_captured_at": "2025-01-01T00:00:00+00:00",
        "archive_status": "verified",
    }
    merged = archiver._merge_archive_result(
        existing_entry,
        {
            "archive_url": "",
            "archive_provider": "",
            "archive_captured_at": "",
            "archive_verified_at": "2026-12-07T00:00:00+00:00",
            "archive_status": "temporary_error",
            "archive_error": "HTTP 503",
        },
    )
    assert merged["archive_status"] == "verified"
    assert merged["archive_url"] == existing_entry["archive_url"]
    assert merged["archive_captured_at"] == existing_entry["archive_captured_at"]
    assert merged["archive_error"] == "HTTP 503"

    # 5. Level-2 archive verification flags soft-404 HTML and non-PDF payloads as content_mismatch
    monkeypatch.setattr(
        archiver,
        "_open_public_url",
        lambda *_a, **_kw: (
            200,
            HTTPMessage(),
            "https://web.archive.org/web/20250101000000id_/https://www.city.example.lg.jp/towns.pdf",
            b"<html><title>404 Not Found</title><body>Error</body></html>" * 4,
        ),
    )
    pdf_status, *_ = archiver._verify_archive_url(
        "https://web.archive.org/web/20250101000000/https://www.city.example.lg.jp/towns.pdf",
        expected_ext=".pdf",
    )
    assert pdf_status == "content_mismatch"
    html_status, *_ = archiver._verify_archive_url(
        "https://web.archive.org/web/20250101000000/https://www.city.example.lg.jp/towns.html",
        expected_ext=".html",
    )
    assert html_status == "content_mismatch"


def test_override_sources_manifest_and_web_archives() -> None:
    manifest_path = ROOT_DIR / "data" / "override_sources" / "manifest.json"
    assert manifest_path.is_file(), f"Missing {manifest_path}"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest.get("schema_version") == 2
    entries = manifest.get("entries", [])
    assert manifest.get("entry_count") == len(entries)
    assert len(entries) >= 100

    by_url = {entry["url"]: entry for entry in entries}
    assert len(by_url) == len(entries)

    expected_base_urls: set[str] = set()
    for csv_path in sorted(OVERRIDES_DIR.glob("*.csv")):
        with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                if not (row.get("municipality") or "").strip():
                    continue
                src_url = (row.get("source_url") or "").strip()
                assert src_url
                expected_base_urls.add(urllib.parse.urldefrag(src_url).url)

    assert set(by_url) == expected_base_urls, (
        f"Manifest URLs out of sync with CSVs: "
        f"missing={sorted(expected_base_urls - set(by_url))}, "
        f"orphan={sorted(set(by_url) - expected_base_urls)}"
    )

    actual_counts = {status: 0 for status in VALID_ARCHIVE_STATUSES}
    for entry in entries:
        status = entry.get("archive_status")
        assert status in VALID_ARCHIVE_STATUSES, (
            f"Invalid archive_status for {entry['url']}: {status}"
        )
        actual_counts[status] += 1
        assert entry.get("source_type") in (
            "municipality_official",
            "public_agency",
            "reiki_system",
            "official_other",
        )
        sha = entry.get("sha256") or ""
        if sha:
            assert _SHA256_HEX_RE.fullmatch(sha), f"Invalid sha256 for {entry['url']}: {sha}"
        if status != "pending":
            verified_at = datetime.fromisoformat(entry["archive_verified_at"])
            assert verified_at.tzinfo is not None
        if status == "verified":
            _assert_valid_archive_fields(
                entry.get("archive_url", ""),
                entry.get("archive_captured_at", ""),
                entry["url"],
            )
            assert entry.get("archive_provider") in ("wayback", "warp")
            assert entry.get("archive_http_status") == 200
            assert int(entry.get("archive_verification_level") or 0) >= 2
            assert not entry.get("archive_error")
        elif status in ("not_found", "restricted", "temporary_error", "content_mismatch"):
            assert entry.get("archive_error"), (
                f"Missing archive_error for {entry['url']} ({status})"
            )

    assert manifest.get("status_counts") == actual_counts


def test_audit_rejected_csv_schema_and_validation(tmp_path: Path) -> None:
    assert AUDIT_REJECTED_PATH.is_file(), f"Missing {AUDIT_REJECTED_PATH}"
    entries = load_audit_rejected(AUDIT_REJECTED_PATH)
    assert len(entries) == 17
    munis = {e.municipality for e in entries.values()}
    assert munis == {"01206", "01428", "01648", "03366", "15210", "23215", "42212", "44204"}

    # Preserve leading zeros on both municipality and postcode, and forbid legacy viewer tokens
    for entry in entries.values():
        assert len(entry.municipality) == 5 and entry.municipality.isdigit()
        assert len(entry.postcode) == 7 and entry.postcode.isdigit()
        assert entry.target_category == "source_limit"
        assert entry.target_reason in ("single_parent", "no_counterpart")
        assert entry.verdict_ref.startswith("docs/audit/planned-144-verdict.md#idx=")
        assert entry.estat_year == "2020"
        assert entry.mlit_isj_version == "20.0a"
        assert entry.mlit_oaza_isj_version == "19.0b"
        for forbidden in (r"\b[ABC][1-5]\b", r"区分[ABC]", r"汎用ルール"):
            assert re.search(forbidden, entry.hint) is None

    # Leading-zero preservation spot-check
    assert ("01206", "0850224", "阿寒町雄別横山") in entries
    assert ("03366", "0295512", "川尻４０地割、川尻４１地割") in entries

    # Missing ledger file must raise FileNotFoundError (no silent no-op)
    with pytest.raises(FileNotFoundError, match="Audit rejected ledger not found"):
        load_audit_rejected(tmp_path / "missing_rejected.csv")

    # Duplicate key must raise ValueError
    dup_csv = tmp_path / "dup_rejected.csv"
    dup_csv.write_text(
        ",".join(AUDIT_REJECTED_COLUMNS)
        + "\n"
        + "01206,0850224,阿寒町雄別横山,source_limit,no_counterpart,テスト,ref#0,2020,20.0a,19.0b,\n"
        + "01206,0850224,阿寒町雄別横山,source_limit,no_counterpart,テスト,ref#0,2020,20.0a,19.0b,\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate rejected key"):
        load_audit_rejected(dup_csv)

    # Invalid target_category must raise ValueError
    bad_cat_csv = tmp_path / "bad_cat.csv"
    bad_cat_csv.write_text(
        ",".join(AUDIT_REJECTED_COLUMNS)
        + "\n"
        + "01206,0850224,阿寒町雄別横山,planned,no_counterpart,テスト,ref#0,2020,20.0a,19.0b,\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="target_category"):
        load_audit_rejected(bad_cat_csv)


_FIXED_PLANNED_52_FIXTURE: tuple[tuple[str, str, str, str], ...] = (
    # 17 rejected items (8 municipalities)
    ("01206", "0850224", "阿寒町雄別横山", "阿寒町雄別"),
    ("01428", "0691321", "馬追", "馬追台"),
    ("01648", "0894306", "止若内", "字止若"),
    ("03366", "0295512", "川尻４０地割、川尻４１地割", "川尻"),
    ("15210", "9480213", "赤谷", "赤谷癸"),
    ("15210", "9480216", "室島", "室島乙"),
    ("15210", "9480217", "高倉", "高倉戊"),
    ("15210", "9480218", "小脇", "小脇丁"),
    ("23215", "4840945", "青塚", "青塚新町"),
    ("42212", "8572405", "大島町中央地区", "大島町中央"),
    ("44204", "8770062", "上野町", "大字上野"),
    ("44204", "8770086", "二串町", "大字二串"),
    ("44204", "8770089", "山田町", "大字山田"),
    ("44204", "8771103", "鶴河内町", "大字鶴河内"),
    ("44204", "8771233", "三和団地", "大字三和"),
    ("44204", "8771361", "有田町", "大字有田"),
    ("44204", "8771384", "羽田町", "大字羽田"),
    # 35 Hirakawa (02210) items (3 + 5 + 16 + 11)
    ("02210", "0360131", "広船山下", "大字広船"),
    ("02210", "0360131", "広船広沢", "大字広船"),
    ("02210", "0360131", "広船福田", "大字広船"),
    ("02210", "0360171", "小国山下", "大字小国"),
    ("02210", "0360171", "小国川原田", "大字小国"),
    ("02210", "0360171", "小国川辺", "大字小国"),
    ("02210", "0360171", "小国浅瀬石山", "大字小国"),
    ("02210", "0360171", "小国深沢", "大字小国"),
    ("02210", "0360172", "葛川一本木平", "大字葛川"),
    ("02210", "0360172", "葛川上の平", "大字葛川"),
    ("02210", "0360172", "葛川唐川平", "大字葛川"),
    ("02210", "0360172", "葛川大川添", "大字葛川"),
    ("02210", "0360172", "葛川家岸", "大字葛川"),
    ("02210", "0360172", "葛川平六村下", "大字葛川"),
    ("02210", "0360172", "葛川平六沢上", "大字葛川"),
    ("02210", "0360172", "葛川折戸", "大字葛川"),
    ("02210", "0360172", "葛川毛無森", "大字葛川"),
    ("02210", "0360172", "葛川浅瀬石山", "大字葛川"),
    ("02210", "0360172", "葛川田の沢口", "大字葛川"),
    ("02210", "0360172", "葛川砂子沢", "大字葛川"),
    ("02210", "0360172", "葛川葛川出口", "大字葛川"),
    ("02210", "0360172", "葛川葛川平", "大字葛川"),
    ("02210", "0360172", "葛川葛川沢", "大字葛川"),
    ("02210", "0360172", "葛川長小股", "大字葛川"),
    ("02210", "0360173", "切明上井戸", "大字切明"),
    ("02210", "0360173", "切明坂本", "大字切明"),
    ("02210", "0360173", "切明山下", "大字切明"),
    ("02210", "0360173", "切明津根川森", "大字切明"),
    ("02210", "0360173", "切明浅瀬石山", "大字切明"),
    ("02210", "0360173", "切明温川森", "大字切明"),
    ("02210", "0360173", "切明温川沢", "大字切明"),
    ("02210", "0360173", "切明滝の森", "大字切明"),
    ("02210", "0360173", "切明滝候沢", "大字切明"),
    ("02210", "0360173", "切明螢沢", "大字切明"),
    ("02210", "0360173", "切明誉田邸", "大字切明"),
)


def test_audit_rejected_reclassifies_17_preserves_hirakawa_35_and_detects_unused() -> None:
    entries = load_audit_rejected(AUDIT_REJECTED_PATH)
    assert len(_FIXED_PLANNED_52_FIXTURE) == 52

    reclassified_count = 0
    remaining_planned: list[tuple[str, str, str, str]] = []
    matched_keys: set[tuple[str, str, str]] = set()
    for muni, pc, town, cand_name in _FIXED_PLANNED_52_FIXTURE:
        new_cat, new_reason, new_hint, new_cand, new_share, applied = apply_audit_rejected_override(
            "planned",
            "name_candidate",
            f"候補: {cand_name}",
            [cand_name],
            0,
            municipality=muni,
            postcode=pc,
            town_raw=town,
            rejected_map=entries,
        )
        if applied:
            reclassified_count += 1
            matched_keys.add((muni, pc, town))
            assert new_cat == "source_limit"
            assert new_hint
            if new_reason == "single_parent":
                assert new_share >= 2
            else:
                assert new_share == 0 and new_cand == []
        else:
            remaining_planned.append((muni, pc, town, cand_name))

    # A1 alone reduces planned 52 -> 35 (all 35 in Hirakawa 02210)
    assert reclassified_count == 17
    assert len(remaining_planned) == 35
    assert {muni for muni, _, _, _ in remaining_planned} == {"02210"}

    # Non-planned rows must never be modified even if key matches
    cat_unchanged, reason_unchanged, _, _, _, applied_non_planned = apply_audit_rejected_override(
        "source_limit",
        "no_counterpart",
        "元の理由",
        [],
        0,
        municipality="01206",
        postcode="0850224",
        town_raw="阿寒町雄別横山",
        rejected_map=entries,
    )
    assert not applied_non_planned
    assert (cat_unchanged, reason_unchanged) == ("source_limit", "no_counterpart")

    # Unused key detection: 0 unused when all 17 matched; flags stale key when present
    assert find_unused_audit_rejected_keys(matched_keys, entries) == []
    stale_key = ("99999", "9999999", "存在しない町")
    entries_with_stale = dict(entries)
    entries_with_stale[stale_key] = entries[("01206", "0850224", "阿寒町雄別横山")]
    assert find_unused_audit_rejected_keys(matched_keys, entries_with_stale) == [stale_key]


def test_process_pref_applies_audit_rejected_at_final_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Integration test: _process_pref runs normal evaluation and reclassifies rejected planned rows."""
    import jp_postal_polygons.unmapped_audit as audit_mod
    from jp_postal_polygons.config import RegionSpec
    from jp_postal_polygons.match import CrosswalkRecord, PostalStatusRecord

    def _fake_resolve_region(**_kwargs: Any) -> RegionSpec:
        return RegionSpec(
            region_id="pref_01",
            label="北海道",
            pref_codes=("01",),
            municipality_codes=("01206",),
        )

    def _fake_pipeline(_spec: RegionSpec, tmp_dir: Path) -> dict[str, Any]:
        (tmp_dir / "areas.geojson").write_text(
            json.dumps({"type": "FeatureCollection", "features": []}),
            encoding="utf-8",
        )
        return {
            "estat_features": [],
            "geometries": {},
            "split_pieces": [],
            "postal_rows": [],
            "wards": {"01206": "釧路市"},
            "sources": None,
            "crosswalk": [
                CrosswalkRecord(
                    municipality="01206",
                    ward_name="釧路市",
                    source_row=0,
                    key_code="012062580",
                    s_name="阿寒町雄別",
                    s_name_norm="阿寒町雄別",
                    postcode="",
                    match_tier="unresolved_remainder",
                    match_rule="quarantined_suspicious_remainder",
                    conflict_postcodes="0850000",
                ),
                CrosswalkRecord(
                    municipality="01206",
                    ward_name="釧路市",
                    source_row=1,
                    key_code="012069999",
                    s_name="テスト新町",
                    s_name_norm="テスト新町",
                    postcode="",
                    match_tier="unresolved_remainder",
                    match_rule="quarantined_suspicious_remainder",
                    conflict_postcodes="0850000",
                ),
            ],
            "postal_status": [
                PostalStatusRecord(
                    municipality="01206",
                    ward_name="釧路市",
                    postcode="0850224",
                    town_raw="阿寒町雄別横山",
                    category="normal",
                    paren_detail="",
                    matched_polygon_count=0,
                    match_tiers="",
                    status="unmatched",
                ),
                PostalStatusRecord(
                    municipality="01206",
                    ward_name="釧路市",
                    postcode="0859999",
                    town_raw="テスト新町",
                    category="normal",
                    paren_detail="",
                    matched_polygon_count=0,
                    match_tiers="",
                    status="unmatched",
                ),
            ],
            "metrics": {
                "overall": {
                    "postal_polygons_generated": 0,
                    "postal_unique_postcodes": 2,
                    "postal_resolvable_unique_postcodes": 2,
                    "postal_resolvable_coverage_pct": 0.0,
                    "remainder_leaked_features": 0,
                    "geometry": {"invalid_features": 0},
                },
                "by_municipality": {"01206": {"polygons_generated": 1}},
            },
        }

    monkeypatch.setattr(audit_mod, "resolve_region", _fake_resolve_region)
    monkeypatch.setattr(audit_mod, "_run_region_pipeline", _fake_pipeline)
    monkeypatch.setattr(audit_mod, "_compute_spatial_poly_postcodes", lambda **_kw: ({}, {}))
    monkeypatch.setattr(
        audit_mod,
        "build_census_allocation",
        lambda **_kw: (
            [],
            {},
            {
                "remainder_leaked_population": 0.0,
                "conservation_violations": 0,
                "kigo_e_anomalies": 0,
            },
        ),
    )

    out = audit_mod._process_pref("01", rejected_path=AUDIT_REJECTED_PATH)
    by_pc = {it["postcode"]: it for it in out["items"]}
    assert by_pc["0850224"]["c"] == "source_limit"
    assert by_pc["0850224"]["r"] == "no_counterpart"
    assert by_pc["0859999"]["c"] == "planned"
    assert by_pc["0859999"]["r"] == "name_candidate"
    assert out["matched_rejected_keys"] == [("01206", "0850224", "阿寒町雄別横山")]
    assert out["cat_counts"] == {"source_limit": 1, "planned": 1}
