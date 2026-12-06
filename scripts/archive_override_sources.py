"""Archive cited official source pages/PDFs from config/overrides/*.csv offline.

Downloads every unique non-empty ``source_url`` (deduplicated after stripping
``#fragment``) into ``data/override_sources/`` and writes
``data/override_sources/manifest.json`` with SHA-256 digests and metadata.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import ipaddress
import json
import re
import socket
import sys
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from http.client import HTTPMessage
from pathlib import Path
from typing import IO

from jp_postal_polygons.config import OVERRIDES_DIR, ROOT_DIR

DEFAULT_OUT_DIR = ROOT_DIR / "data" / "override_sources"
USER_AGENT = "Mozilla/5.0 (compatible; jp-postal-polygons-archiver/1.0)"
TIMEOUT_SECONDS = 30
MAX_ARCHIVE_BYTES = 20 * 1024 * 1024
_PREF_STEM_RE = re.compile(r"^\d{2}$")
_MUNI_CODE_RE = re.compile(r"^\d{5}$")
_ARCHIVE_FILENAME_RE = re.compile(r"^\d{2}_\d{5}_[0-9a-f]{8}\.(pdf|html|txt|csv)$")


def _is_public_global_ip(raw_ip: str) -> bool:
    """Return True only when *raw_ip* is a globally routable public IP address."""
    ip = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    if (
        not ip.is_global
        or ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        mapped = ip.ipv4_mapped
        if (
            not mapped.is_global
            or mapped.is_loopback
            or mapped.is_private
            or mapped.is_link_local
            or mapped.is_multicast
            or mapped.is_reserved
            or mapped.is_unspecified
        ):
            return False
    return True


def _validate_public_http_url(url: str) -> None:
    """Validate HTTP(S) scheme and reject URLs resolving to non-global/private IPs."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Blocked invalid URL scheme or host: {url}")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    infos = socket.getaddrinfo(parsed.hostname, port)
    if not infos:
        raise ValueError(f"DNS resolution returned no addresses for {parsed.hostname}")
    for info in infos:
        raw_ip = str(info[4][0])
        if not _is_public_global_ip(raw_ip):
            raise ValueError(f"Blocked non-public IP {raw_ip} for URL {url}")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every HTTP redirect target against SSRF/IP rules before following."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved_url = urllib.parse.urljoin(req.full_url, newurl)
        _validate_public_http_url(resolved_url)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def is_generic_homepage(url: str) -> bool:
    """Return True if *url* points only to a root/index homepage."""
    parsed = urllib.parse.urlparse(url.strip())
    path = parsed.path.strip("/").lower()
    return path in ("", "index.html", "index.htm", "top") and not parsed.query


def _infer_extension(base_url: str, content_type: str, payload: bytes) -> str:
    """Determine archive file extension from payload magic bytes, MIME, or URL."""
    if payload.startswith(b"%PDF"):
        return ".pdf"
    ct = content_type.lower().split(";")[0].strip()
    if "pdf" in ct:
        return ".pdf"
    path_lower = urllib.parse.urlparse(base_url).path.lower()
    if path_lower.endswith(".pdf"):
        return ".pdf"
    if "text/plain" in ct or path_lower.endswith(".txt"):
        return ".txt"
    if "csv" in ct or path_lower.endswith(".csv"):
        return ".csv"
    return ".html"


def _looks_like_soft_404(payload: bytes, ext: str) -> str | None:
    """Check HTML/text payloads for obvious error/not-found pages."""
    if ext == ".pdf":
        if not payload.startswith(b"%PDF"):
            return "Expected PDF payload (%PDF header missing)"
        return None
    if len(payload) < 120:
        return f"Payload too small ({len(payload)} bytes)"
    sample = payload[:8192]
    text = ""
    for enc in ("utf-8", "cp932", "euc_jp", "latin-1"):
        try:
            text = sample.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    lower = text.lower()
    if "<title>" in lower:
        start = lower.find("<title>") + 7
        end = lower.find("</title>", start)
        title = lower[start:end] if end != -1 else lower[start : start + 120]
        for marker in (
            "404",
            "not found",
            "見つかりません",
            "エラーページ",
            "page cannot be found",
        ):
            if marker in title:
                return f"Soft-404 title detected: {title.strip()[:80]}"
    return None


def collect_override_urls(
    overrides_dir: Path = OVERRIDES_DIR,
) -> dict[str, dict]:
    """Collect unique base URLs from all override CSV files."""
    by_base: dict[str, dict] = {}
    for csv_path in sorted(overrides_dir.glob("*.csv")):
        pref = csv_path.stem
        if not _PREF_STEM_RE.fullmatch(pref):
            raise ValueError(f"{csv_path}: invalid prefecture CSV stem: {pref!r}")
        with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                muni = (row.get("municipality") or "").strip()
                if not muni:
                    continue
                if not _MUNI_CODE_RE.fullmatch(muni):
                    raise ValueError(f"{csv_path}: invalid municipality code: {muni!r}")
                url = (row.get("source_url") or "").strip()
                if not url:
                    continue
                if not url.startswith(("http://", "https://")):
                    raise ValueError(f"{csv_path}: invalid source_url scheme: {url}")
                if is_generic_homepage(url):
                    raise ValueError(f"{csv_path}: generic homepage URL forbidden: {url}")
                base_url = urllib.parse.urldefrag(url).url
                entry = by_base.setdefault(
                    base_url,
                    {
                        "base_url": base_url,
                        "pref": pref,
                        "primary_muni": muni,
                        "municipalities": set(),
                        "source_urls": set(),
                        "row_count": 0,
                        "reasons": [],
                    },
                )
                entry["municipalities"].add(muni)
                entry["source_urls"].add(url)
                entry["row_count"] += 1
                reason = (row.get("reason") or "").strip()
                if reason and len(entry["reasons"]) < 3 and reason not in entry["reasons"]:
                    entry["reasons"].append(reason)
    return by_base


def download_and_archive(
    out_dir: Path = DEFAULT_OUT_DIR,
    overrides_dir: Path = OVERRIDES_DIR,
    notes_by_url: dict[str, str] | None = None,
    timeout: int = TIMEOUT_SECONDS,
) -> tuple[list[dict], list[dict]]:
    """Download every unique override source URL into *out_dir* and write manifest.json."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out_dir_resolved = out_dir.resolve()
    by_base = collect_override_urls(overrides_dir)
    notes_by_url = notes_by_url or {}
    opener = urllib.request.build_opener(_SafeRedirectHandler())

    expected_filenames: set[str] = set()
    archived: list[dict] = []
    failures: list[dict] = []

    for base_url, meta in sorted(by_base.items()):
        url_hash = hashlib.sha256(base_url.encode("utf-8")).hexdigest()[:8]
        req = urllib.request.Request(
            base_url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/pdf,*/*;q=0.8",
            },
        )
        try:
            _validate_public_http_url(base_url)
            with opener.open(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                content_type = resp.headers.get("Content-Type", "")
                payload = resp.read(MAX_ARCHIVE_BYTES + 1)
            if len(payload) > MAX_ARCHIVE_BYTES:
                raise ValueError(f"Payload exceeds {MAX_ARCHIVE_BYTES} bytes")
        except Exception as exc:  # noqa: BLE001
            failures.append(
                {
                    "base_url": base_url,
                    "municipalities": sorted(meta["municipalities"]),
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            continue

        if status != 200:
            failures.append(
                {
                    "base_url": base_url,
                    "municipalities": sorted(meta["municipalities"]),
                    "error": f"HTTP {status}",
                }
            )
            continue

        ext = _infer_extension(base_url, content_type, payload)
        soft_err = _looks_like_soft_404(payload, ext)
        if soft_err is not None:
            failures.append(
                {
                    "base_url": base_url,
                    "municipalities": sorted(meta["municipalities"]),
                    "error": soft_err,
                }
            )
            continue

        filename = f"{meta['pref']}_{meta['primary_muni']}_{url_hash}{ext}"
        target = (out_dir_resolved / filename).resolve()
        if not target.is_relative_to(out_dir_resolved):
            raise ValueError(f"Archive path escapes output directory: {target}")
        target.write_bytes(payload)
        expected_filenames.add(filename)

        sha256 = hashlib.sha256(payload).hexdigest()
        archived.append(
            {
                "url": base_url,
                "source_urls": sorted(meta["source_urls"]),
                "local_path": f"data/override_sources/{filename}",
                "fetched_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "http_status": status,
                "content_type": content_type,
                "size_bytes": len(payload),
                "sha256": sha256,
                "municipalities": sorted(meta["municipalities"]),
                "row_count": meta["row_count"],
                "note": notes_by_url.get(base_url) or "; ".join(meta["reasons"]),
            }
        )

    # Remove stale archive files in out_dir that are no longer referenced
    for existing in out_dir.iterdir():
        if (
            existing.is_file()
            and _ARCHIVE_FILENAME_RE.match(existing.name)
            and existing.name not in expected_filenames
        ):
            existing.unlink()

    manifest = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "archived_count": len(archived),
        "failed_count": len(failures),
        "total_bytes": sum(item["size_bytes"] for item in archived),
        "entries": archived,
        "failures": failures,
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return archived, failures


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Download and verify all cited official source_url entries in config/overrides/*.csv."
    )
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--overrides-dir", type=Path, default=OVERRIDES_DIR)
    parser.add_argument("--notes-json", type=Path, default=None)
    parser.add_argument("--timeout", type=int, default=TIMEOUT_SECONDS)
    args = parser.parse_args()

    notes_by_url: dict[str, str] = {}
    if args.notes_json and args.notes_json.is_file():
        notes_by_url = json.loads(args.notes_json.read_text(encoding="utf-8"))

    archived, failures = download_and_archive(
        out_dir=args.out_dir,
        overrides_dir=args.overrides_dir,
        notes_by_url=notes_by_url,
        timeout=args.timeout,
    )
    total_mb = sum(x["size_bytes"] for x in archived) / (1024 * 1024)
    print(f"Archived {len(archived)} files ({total_mb:.2f} MiB) to {args.out_dir}")
    if failures:
        print(f"FAILED {len(failures)} URLs:", file=sys.stderr)
        for fail in failures:
            print(
                f"  {fail['municipalities']} {fail['base_url']} -> {fail['error']}", file=sys.stderr
            )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
