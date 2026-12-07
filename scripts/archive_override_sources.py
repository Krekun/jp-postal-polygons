"""Archive cited official source pages/PDFs from config/overrides/*.csv offline.

Downloads every unique non-empty ``source_url`` (deduplicated after stripping
``#fragment``) into ``data/override_sources/`` and maintains
``data/override_sources/manifest.json`` (schema v2) as the single source of truth
for SHA-256 digests, source provenance metadata, and Web Archive verification.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import ipaddress
import json
import random
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from email.message import Message
from http.client import HTTPMessage
from pathlib import Path
from typing import IO, Any

from jp_postal_polygons.config import OVERRIDES_DIR, ROOT_DIR

DEFAULT_OUT_DIR = ROOT_DIR / "data" / "override_sources"
USER_AGENT = "Mozilla/5.0 (compatible; jp-postal-polygons-archiver/1.0)"
TIMEOUT_SECONDS = 30
MAX_ARCHIVE_BYTES = 20 * 1024 * 1024
VERIFY_PROBE_BYTES = 8192
WAYBACK_CDX_ENDPOINT = "https://web.archive.org/cdx/search/cdx"
WAYBACK_AVAILABLE_ENDPOINT = "https://archive.org/wayback/available"
WAYBACK_SAVE_ENDPOINT = "https://web.archive.org/save/"
WARP_SEARCH_ENDPOINT = "https://warp.da.ndl.go.jp/search/search"

VALID_ARCHIVE_STATUSES: tuple[str, ...] = (
    "verified",
    "reachable",
    "not_found",
    "restricted",
    "temporary_error",
    "content_mismatch",
    "pending",
)
VALID_ARCHIVE_STATUS_SET = frozenset(VALID_ARCHIVE_STATUSES)

DISALLOWED_SOURCE_DOMAINS: tuple[str, ...] = (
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
ARCHIVE_HOSTS: tuple[str, ...] = ("web.archive.org", "warp.da.ndl.go.jp")

_PREF_STEM_RE = re.compile(r"^\d{2}$")
_MUNI_CODE_RE = re.compile(r"^\d{5}$")
_ARCHIVE_FILENAME_RE = re.compile(r"^\d{2}_\d{5}_[0-9a-f]{8}\.(pdf|html|txt|csv)$")
_WAYBACK_TS_RE = re.compile(r"/web/(\d{14})(?:[a-z_]+)?/")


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


def _normalize_host(hostname: str | None) -> str:
    """Normalize a URL hostname for policy matching."""
    return (hostname or "").strip().rstrip(".").lower()


def _is_disallowed_source_host(host: str) -> bool:
    """Return True if *host* matches a domain disallowed by the project source adoption policy."""
    normalized = _normalize_host(host)
    return any(
        normalized == domain or normalized.endswith(f".{domain}")
        for domain in DISALLOWED_SOURCE_DOMAINS
    )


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


def is_generic_homepage(url: str) -> bool:
    """Return True if *url* points only to a root/index homepage."""
    parsed = urllib.parse.urlparse(url.strip())
    path = parsed.path.strip("/").lower()
    return path in ("", "index.html", "index.htm", "top") and not parsed.query


def _validate_source_policy_url(url: str, *, allow_archive_hosts: bool = False) -> None:
    """Validate *url* against the project source adoption policy and generic-homepage rule."""
    parsed = urllib.parse.urlparse(url.strip())
    host = _normalize_host(parsed.hostname)
    if not host:
        raise ValueError(f"Missing host in URL: {url}")
    if _is_disallowed_source_host(host):
        raise ValueError(
            f"Source URL domain not permitted by project source adoption policy: {url}"
        )
    if allow_archive_hosts and host in ARCHIVE_HOSTS:
        return
    if is_generic_homepage(url):
        raise ValueError(f"Generic homepage URL forbidden by source policy: {url}")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every HTTP redirect hop against SSRF/IP, source-policy, and hop-limit rules."""

    def __init__(self, *, allow_archive_hosts: bool = False, max_redirects: int = 5) -> None:
        super().__init__()
        self.allow_archive_hosts = allow_archive_hosts
        self.max_redirects = max_redirects

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        visited = getattr(req, "redirect_dict", None) or {}
        if len(visited) + 1 > self.max_redirects:
            raise ValueError(f"Exceeded max redirects ({self.max_redirects}) for {req.full_url}")
        resolved_url = urllib.parse.urljoin(req.full_url, newurl)
        _validate_source_policy_url(resolved_url, allow_archive_hosts=self.allow_archive_hosts)
        _validate_public_http_url(resolved_url)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _HostRateLimiter:
    """Thread-safe per-host minimum request interval limiter."""

    def __init__(self, default_delay: float = 0.5) -> None:
        self.default_delay = max(0.0, default_delay)
        self._lock = threading.Lock()
        self._next_allowed: dict[str, float] = {}

    def wait(self, url: str) -> None:
        host = _normalize_host(urllib.parse.urlparse(url).hostname)
        if not host:
            return
        min_interval = (
            max(self.default_delay, 1.0) if host == "web.archive.org" else self.default_delay
        )
        if min_interval <= 0:
            return
        while True:
            with self._lock:
                now = time.monotonic()
                allowed_at = self._next_allowed.get(host, now)
                if now >= allowed_at:
                    self._next_allowed[host] = now + min_interval
                    return
                wait_for = allowed_at - now
            time.sleep(wait_for)


def _retry_after_seconds(headers: Message | None, attempt: int) -> float:
    """Compute polite retry delay honoring Retry-After header when present."""
    if headers is not None:
        raw_ra = (headers.get("Retry-After") or "").strip()
        if raw_ra.isdigit():
            return min(30.0, max(1.0, float(int(raw_ra))))
    base = 1.5 * (2**attempt)
    return min(20.0, base + random.uniform(0.0, 0.4))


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


def _decode_sample_text(payload: bytes) -> str:
    """Decode up to 8 KiB of payload bytes with common Japanese encodings."""
    sample = payload[:8192]
    for enc in ("utf-8", "cp932", "euc_jp", "latin-1"):
        try:
            return sample.decode(enc)
        except UnicodeDecodeError:
            continue
    return ""


def _looks_like_soft_404(payload: bytes, ext: str, *, allow_small: bool = False) -> str | None:
    """Check PDF magic bytes or HTML/text payloads for obvious error/not-found pages."""
    if ext == ".pdf":
        if not payload.startswith(b"%PDF"):
            return "Expected PDF payload (%PDF header missing)"
        return None
    if not allow_small and len(payload) < 120:
        return f"Payload too small ({len(payload)} bytes)"
    lower = _decode_sample_text(payload).lower()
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
        if "wayback machine" in title and (
            "has not archived" in lower or "not in archive" in lower or "cannot find" in lower
        ):
            return "Wayback Machine error/not-archived page detected"
    return None


def _infer_source_type_and_publisher(url: str) -> tuple[str, str | None]:
    """Infer provisional source_type and publisher host metadata from URL."""
    host = _normalize_host(urllib.parse.urlparse(url).hostname)
    if not host:
        return "official_other", None
    if host.endswith("g-reiki.net") or host.endswith("d1-law.com"):
        return "reiki_system", host
    if host.endswith(".go.jp") or host == "post.japanpost.jp":
        return "public_agency", host
    if host.endswith(".lg.jp") or any(
        token in host for token in ("city.", "town.", "village.", "pref.")
    ):
        return "municipality_official", host
    return "official_other", host


def _build_status_counts(entries: list[dict[str, Any]]) -> dict[str, int]:
    """Build deterministic counts across all controlled archive_status values."""
    counts = {status: 0 for status in VALID_ARCHIVE_STATUSES}
    for entry in entries:
        status = str(entry.get("archive_status") or "pending")
        if status in counts:
            counts[status] += 1
        else:
            counts["temporary_error"] += 1
    return counts


def _normalize_legacy_archive_status(entry: dict[str, Any]) -> str:
    """Map legacy schema v1 archive_status strings into the 7 controlled statuses."""
    raw = str(entry.get("archive_status") or "").strip()
    if raw in VALID_ARCHIVE_STATUS_SET:
        return raw
    if raw == "unavailable":
        return "not_found"
    if raw == "blocked":
        return "restricted"
    if raw.startswith("verify_failed:"):
        err = raw.split(":", 1)[1].lower()
        if "404" in err or "410" in err:
            return "not_found"
        if "403" in err or "429" in err or "captcha" in err:
            return "restricted"
        return "temporary_error"
    if entry.get("archive_url") and entry.get("archive_http_status") == 200:
        return "verified"
    return "pending"


def _merge_archive_result(existing: dict[str, Any], new_res: dict[str, Any]) -> dict[str, Any]:
    """Merge *new_res* onto *existing* while protecting verified snapshots from transient errors."""
    merged = dict(existing)
    prev_status = str(existing.get("archive_status") or "")
    new_status = str(new_res.get("archive_status") or "")
    if (
        prev_status == "verified"
        and existing.get("archive_url")
        and new_status in ("temporary_error", "restricted")
    ):
        merged["archive_verified_at"] = new_res.get(
            "archive_verified_at", existing.get("archive_verified_at", "")
        )
        merged["archive_error"] = new_res.get("archive_error")
        return merged
    merged.update(new_res)
    return merged


def collect_override_urls(
    overrides_dir: Path = OVERRIDES_DIR,
) -> dict[str, dict[str, Any]]:
    """Collect unique base URLs from all override CSV files."""
    by_base: dict[str, dict[str, Any]] = {}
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
                _validate_source_policy_url(url)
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


def _parse_wayback_timestamp(raw_ts: str) -> str:
    """Convert a 14-digit Wayback timestamp (YYYYMMDDHHMMSS) to ISO-8601 UTC."""
    digits = re.sub(r"\D", "", raw_ts)[:14]
    if len(digits) < 8:
        raise ValueError(f"Invalid Wayback timestamp: {raw_ts!r}")
    digits = digits.ljust(14, "0")
    dt = datetime.strptime(digits, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    return dt.isoformat(timespec="seconds")


def _normalize_archive_url(archive_url: str) -> str:
    """Normalize Wayback archive URLs to https://web.archive.org/..."""
    if archive_url.startswith("http://web.archive.org/"):
        return "https://" + archive_url[len("http://") :]
    return archive_url


def _to_wayback_raw_url(archive_url: str) -> str:
    """Return Wayback ``id_`` URL when possible so Level-2 inspects original payload."""
    m = re.match(r"^(https://web\.archive\.org/web/\d{14})(?:[a-z_]+)?(/.*)$", archive_url)
    if not m:
        return archive_url
    return f"{m.group(1)}id_{m.group(2)}"


def _is_captcha_or_antibot(status: int, body_sample: bytes) -> bool:
    """Return True if an HTTP response indicates a CAPTCHA or anti-bot challenge."""
    if status in (403, 429):
        text = body_sample.decode("utf-8", errors="ignore").lower()
        for marker in ("captcha", "turnstile", "hcaptcha", "recaptcha", "verify you are human"):
            if marker in text:
                return True
    text = body_sample[:4096].decode("utf-8", errors="ignore").lower()
    return any(marker in text for marker in ("g-recaptcha", "h-captcha", "cf-turnstile", "captcha"))


def _open_public_url(
    url: str,
    opener: urllib.request.OpenerDirector,
    timeout: int,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    max_bytes: int = MAX_ARCHIVE_BYTES + 1,
    rate_limiter: _HostRateLimiter | None = None,
    allow_archive_hosts: bool = False,
) -> tuple[int, HTTPMessage, str, bytes]:
    """Validate URL policy + public IP, apply host rate limit, and return response tuple."""
    _validate_source_policy_url(url, allow_archive_hosts=allow_archive_hosts)
    _validate_public_http_url(url)
    if rate_limiter is not None:
        rate_limiter.wait(url)
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method=method)
    with opener.open(req, timeout=timeout) as resp:
        status = int(getattr(resp, "status", 200))
        final_url = str(resp.geturl())
        body = b"" if method == "HEAD" else resp.read(max_bytes)
        return status, resp.headers, final_url, body


def _resolve_wayback_cdx(
    url: str,
    opener: urllib.request.OpenerDirector,
    timeout: int,
    rate_limiter: _HostRateLimiter | None = None,
) -> tuple[str, str] | None:
    """Query Wayback CDX API for the latest 200 snapshot of *url*."""
    query = urllib.parse.urlencode(
        {
            "url": url,
            "output": "json",
            "filter": "statuscode:200",
            "collapse": "timestamp:6",
            "limit": "-1",
            "fl": "timestamp,original,statuscode,mimetype",
        }
    )
    cdx_url = f"{WAYBACK_CDX_ENDPOINT}?{query}"
    _, _, _, body = _open_public_url(
        cdx_url,
        opener,
        timeout,
        rate_limiter=rate_limiter,
        allow_archive_hosts=True,
    )
    rows = json.loads(body.decode("utf-8"))
    if not isinstance(rows, list) or len(rows) < 2:
        return None
    timestamp, original = str(rows[-1][0]), str(rows[-1][1])
    captured_at = _parse_wayback_timestamp(timestamp)
    archive_url = f"https://web.archive.org/web/{timestamp}/{original}"
    return archive_url, captured_at


def _resolve_wayback_available(
    url: str,
    opener: urllib.request.OpenerDirector,
    timeout: int,
    rate_limiter: _HostRateLimiter | None = None,
) -> tuple[str, str] | None:
    """Fallback query to Wayback availability API."""
    query = urllib.parse.urlencode({"url": url})
    avail_url = f"{WAYBACK_AVAILABLE_ENDPOINT}?{query}"
    _, _, _, body = _open_public_url(
        avail_url,
        opener,
        timeout,
        rate_limiter=rate_limiter,
        allow_archive_hosts=True,
    )
    data = json.loads(body.decode("utf-8"))
    closest = (data.get("archived_snapshots") or {}).get("closest") or {}
    if not closest.get("available") or str(closest.get("status")) != "200":
        return None
    archive_url = _normalize_archive_url(str(closest["url"]))
    captured_at = _parse_wayback_timestamp(str(closest["timestamp"]))
    return archive_url, captured_at


def _submit_wayback_save(
    url: str,
    opener: urllib.request.OpenerDirector,
    timeout: int,
    rate_limiter: _HostRateLimiter | None = None,
) -> tuple[str, str, str | None]:
    """Politely submit *url* to Wayback Save Page Now; stop immediately on CAPTCHA/anti-bot."""
    save_url = f"{WAYBACK_SAVE_ENDPOINT}{url}"
    try:
        status, headers, final_url, body = _open_public_url(
            save_url,
            opener,
            timeout=min(timeout, 25),
            headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
            max_bytes=8192,
            rate_limiter=rate_limiter,
            allow_archive_hosts=True,
        )
    except urllib.error.HTTPError as exc:
        sample = exc.read(4096) if hasattr(exc, "read") else b""
        if _is_captcha_or_antibot(exc.code, sample):
            return "", "", f"Blocked by CAPTCHA/anti-bot (HTTP {exc.code})"
        return "", "", f"Save Page Now HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001
        return "", "", f"Save Page Now {type(exc).__name__}: {exc}"
    if _is_captcha_or_antibot(status, body):
        return "", "", "Blocked by CAPTCHA/anti-bot"
    content_loc = headers.get("Content-Location", "")
    for candidate in (final_url, content_loc):
        m = _WAYBACK_TS_RE.search(candidate)
        if m:
            ts = m.group(1)
            full_url = (
                candidate if candidate.startswith("http") else f"https://web.archive.org{candidate}"
            )
            return _normalize_archive_url(full_url), _parse_wayback_timestamp(ts), None
    return "", "", f"Save Page Now returned status {status} without snapshot timestamp"


def _resolve_ndl_warp(
    url: str,
    opener: urllib.request.OpenerDirector,
    timeout: int,
    rate_limiter: _HostRateLimiter | None = None,
) -> tuple[str, str] | None:
    """Query NDL WARP search for an archived snapshot of *url* without inventing timestamps."""
    query = urllib.parse.urlencode({"url": url})
    search_url = f"{WARP_SEARCH_ENDPOINT}?{query}"
    try:
        status, _, _, body = _open_public_url(
            search_url,
            opener,
            timeout=min(timeout, 12),
            max_bytes=65536,
            rate_limiter=rate_limiter,
            allow_archive_hosts=True,
        )
    except Exception:  # noqa: BLE001
        return None
    if status != 200:
        return None
    text = body.decode("utf-8", errors="ignore")
    m = re.search(r"https://warp\.da\.ndl\.go\.jp/info:ndljp/pid/\d+/[^\s\"'<>]+", text)
    if not m:
        return None
    return m.group(0), ""


def _verify_archive_url(
    archive_url: str,
    opener: urllib.request.OpenerDirector | None = None,
    timeout: int = TIMEOUT_SECONDS,
    *,
    expected_ext: str = "",
    rate_limiter: _HostRateLimiter | None = None,
) -> tuple[str, int | None, str, int, str | None]:
    """Run Level 1-2 verification on *archive_url*.

    Returns ``(archive_status, http_status, content_type, verification_level, error)``.
    """
    active_opener = opener or urllib.request.build_opener(
        _SafeRedirectHandler(allow_archive_hosts=True)
    )
    probe_url = _to_wayback_raw_url(archive_url)
    host = _normalize_host(urllib.parse.urlparse(archive_url).hostname)
    last_status: int | None = None
    last_err: str | None = "Verification failed"

    for attempt in range(3):
        retry_hdrs: Message | None = None
        for hdrs in ({"Range": f"bytes=0-{VERIFY_PROBE_BYTES - 1}"}, None):
            try:
                status, resp_headers, _, body = _open_public_url(
                    probe_url,
                    active_opener,
                    timeout=timeout,
                    method="GET",
                    headers=hdrs,
                    max_bytes=VERIFY_PROBE_BYTES,
                    rate_limiter=rate_limiter,
                    allow_archive_hosts=True,
                )
                ct = (resp_headers.get("Content-Type") or "").strip()
                if status in (200, 206):
                    if _is_captcha_or_antibot(status, body):
                        return "restricted", status, ct, 1, "Blocked by CAPTCHA/anti-bot"
                    if expected_ext == ".pdf":
                        if host == "warp.da.ndl.go.jp" and not body.startswith(b"%PDF"):
                            return "reachable", 200, ct, 1, None
                        pdf_err = _looks_like_soft_404(body, ".pdf")
                        if pdf_err is not None:
                            return "content_mismatch", 200, ct, 2, pdf_err
                        return "verified", 200, ct, 2, None
                    if host == "warp.da.ndl.go.jp":
                        soft_err = _looks_like_soft_404(body, ".html", allow_small=True)
                        if soft_err is not None:
                            return "content_mismatch", 200, ct, 2, soft_err
                        return "reachable", 200, ct, 1, None
                    soft_err = _looks_like_soft_404(body, ".html", allow_small=True)
                    if soft_err is not None:
                        return "content_mismatch", 200, ct, 2, soft_err
                    return "verified", 200, ct, 2, None
                if hdrs is not None and status in (405, 416, 501):
                    continue
                if status in (404, 410):
                    return "not_found", status, ct, 1, f"HTTP {status}"
                if status in (403, 429):
                    if status == 429 and attempt < 2:
                        last_status, last_err, retry_hdrs = status, f"HTTP {status}", resp_headers
                        break
                    return "restricted", status, ct, 1, f"HTTP {status}"
                last_status, last_err, retry_hdrs = status, f"HTTP {status}", resp_headers
                break
            except urllib.error.HTTPError as exc:
                sample = exc.read(4096) if hasattr(exc, "read") else b""
                if hdrs is not None and exc.code in (405, 416, 501):
                    continue
                if exc.code in (404, 410):
                    return "not_found", exc.code, "", 1, f"HTTP {exc.code}"
                if exc.code == 403 or _is_captcha_or_antibot(exc.code, sample):
                    return "restricted", exc.code, "", 1, f"HTTP {exc.code}"
                last_status, last_err, retry_hdrs = exc.code, f"HTTP {exc.code}", exc.headers
                if exc.code == 429 and attempt == 2:
                    return "restricted", exc.code, "", 1, f"HTTP {exc.code}"
                break
            except Exception as exc:  # noqa: BLE001
                last_status, last_err = None, f"{type(exc).__name__}: {exc}"
                break

        if last_status is not None and last_status not in (429, 500, 502, 503, 504):
            return "temporary_error", last_status, "", 1, last_err
        if attempt < 2:
            time.sleep(_retry_after_seconds(retry_hdrs, attempt))

    return "temporary_error", last_status, "", 1, last_err


def resolve_and_verify_archive(
    url: str,
    timeout: int = TIMEOUT_SECONDS,
    delay_seconds: float = 0.5,
    allow_save_fallback: bool = True,
    *,
    expected_ext: str = "",
    rate_limiter: _HostRateLimiter | None = None,
) -> dict[str, Any]:
    """Resolve and Level-2 verify a Web Archive snapshot for *url* without bypassing CAPTCHAs."""
    opener = urllib.request.build_opener(_SafeRedirectHandler(allow_archive_hosts=True))
    limiter = rate_limiter or _HostRateLimiter(delay_seconds)
    candidate: tuple[str, str, str] | None = None
    last_error: str | None = None
    saw_transient = False

    for attempt in range(3):
        try:
            cdx_res = _resolve_wayback_cdx(url, opener, timeout, rate_limiter=limiter)
            if cdx_res is not None:
                candidate = (cdx_res[0], "wayback", cdx_res[1])
            break
        except urllib.error.HTTPError as exc:
            last_error = f"CDX HTTP {exc.code}"
            if exc.code in (429, 500, 502, 503, 504):
                saw_transient = True
                if attempt < 2:
                    time.sleep(_retry_after_seconds(exc.headers, attempt))
                    continue
            break
        except Exception as exc:  # noqa: BLE001
            last_error = f"CDX {type(exc).__name__}: {exc}"
            saw_transient = True
            if attempt < 2:
                time.sleep(_retry_after_seconds(None, attempt))
                continue
            break

    if candidate is None:
        try:
            avail_res = _resolve_wayback_available(url, opener, timeout, rate_limiter=limiter)
            if avail_res is not None:
                candidate = (avail_res[0], "wayback", avail_res[1])
        except Exception as exc:  # noqa: BLE001
            last_error = last_error or f"Available {type(exc).__name__}: {exc}"

    if candidate is None:
        warp_res = _resolve_ndl_warp(url, opener, timeout, rate_limiter=limiter)
        if warp_res is not None:
            candidate = (warp_res[0], "warp", warp_res[1])

    if candidate is None and allow_save_fallback:
        save_url, save_ts, save_err = _submit_wayback_save(
            url, opener, timeout, rate_limiter=limiter
        )
        if save_url:
            candidate = (save_url, "wayback", save_ts)
        elif save_err:
            last_error = save_err

    verified_at = datetime.now(UTC).isoformat(timespec="seconds")
    if candidate is None:
        if last_error and "captcha" in last_error.lower():
            status_label = "restricted"
        elif saw_transient or (
            last_error
            and any(k in last_error for k in ("500", "502", "503", "504", "429", "Timeout"))
        ):
            status_label = "temporary_error"
        else:
            status_label = "not_found"
        return {
            "archive_url": "",
            "archive_provider": "",
            "archive_captured_at": "",
            "archive_verified_at": verified_at,
            "archive_http_status": None,
            "archive_content_type": "",
            "archive_verification_level": 0,
            "archive_status": status_label,
            "archive_error": last_error or "No snapshot found in Wayback Machine or NDL WARP",
        }

    archive_url, provider, captured_at = candidate
    arch_status, http_status, arch_ct, level, verify_err = _verify_archive_url(
        archive_url,
        opener,
        timeout,
        expected_ext=expected_ext,
        rate_limiter=limiter,
    )
    return {
        "archive_url": archive_url,
        "archive_provider": provider,
        "archive_captured_at": captured_at,
        "archive_verified_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "archive_http_status": http_status,
        "archive_content_type": arch_ct,
        "archive_verification_level": level,
        "archive_status": arch_status,
        "archive_error": verify_err,
    }


def _expected_ext_for_entry(entry: dict[str, Any]) -> str:
    """Determine expected extension (.pdf/.html/etc.) from manifest entry."""
    local_path = str(entry.get("local_path") or "")
    if local_path:
        return Path(local_path).suffix.lower()
    return _infer_extension(
        str(entry.get("url") or ""),
        str(entry.get("content_type") or ""),
        b"",
    )


def _normalize_entry_schema_v2(
    entry: dict[str, Any],
    *,
    source_urls: list[str] | None = None,
    municipalities: list[str] | None = None,
    row_count: int | None = None,
) -> dict[str, Any]:
    """Upgrade/normalize a single manifest entry to schema v2 without dropping existing data."""
    url = str(entry["url"])
    inferred_type, inferred_pub = _infer_source_type_and_publisher(url)
    normalized = dict(entry)
    if source_urls is not None:
        normalized["source_urls"] = source_urls
    if municipalities is not None:
        normalized["municipalities"] = municipalities
    if row_count is not None:
        normalized["row_count"] = row_count

    normalized.setdefault("local_path", "")
    normalized.setdefault("fetched_at", "")
    normalized.setdefault("http_status", None)
    normalized.setdefault("content_type", "")
    normalized.setdefault("size_bytes", 0)
    normalized.setdefault("sha256", "")
    normalized.setdefault("note", "")

    normalized["source_type"] = normalized.get("source_type") or inferred_type
    normalized["publisher"] = normalized.get("publisher") or inferred_pub
    normalized.setdefault("source_title", None)
    normalized.setdefault("published_at", None)
    normalized.setdefault("license", None)
    normalized.setdefault("license_url", None)
    normalized.setdefault("license_verified_at", None)

    arch_status = _normalize_legacy_archive_status(normalized)
    normalized["archive_status"] = arch_status
    normalized.setdefault("archive_url", "")
    normalized.setdefault("archive_provider", "")
    normalized.setdefault("archive_captured_at", "")
    normalized.setdefault("archive_verified_at", "")
    normalized.setdefault("archive_http_status", None)
    normalized.setdefault("archive_content_type", "")
    if "archive_verification_level" not in normalized:
        if arch_status == "verified":
            normalized["archive_verification_level"] = 2
        elif arch_status in (
            "reachable",
            "content_mismatch",
            "not_found",
            "restricted",
            "temporary_error",
        ):
            normalized["archive_verification_level"] = 1
        else:
            normalized["archive_verification_level"] = 0
    normalized.setdefault("archive_sha256", None)
    if arch_status == "verified":
        normalized["archive_error"] = None
    else:
        normalized.setdefault("archive_error", None)
    return normalized


def _finalize_manifest(
    entries: list[dict[str, Any]], *, failures: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Build top-level schema v2 manifest structure."""
    sorted_entries = sorted(entries, key=lambda item: str(item["url"]))
    status_counts = _build_status_counts(sorted_entries)
    result: dict[str, Any] = {
        "schema_version": 2,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "entry_count": len(sorted_entries),
        "status_counts": status_counts,
        "total_bytes": sum(int(item.get("size_bytes") or 0) for item in sorted_entries),
        "entries": sorted_entries,
    }
    if failures:
        result["failures"] = failures
    return result


def sync_manifest_metadata(
    manifest_path: Path,
    overrides_dir: Path = OVERRIDES_DIR,
) -> tuple[dict[str, int], dict[str, int]]:
    """Synchronize manifest.json (schema v2) offline from config/overrides/*.csv."""
    existing_by_url: dict[str, dict[str, Any]] = {}
    before_counts = {status: 0 for status in VALID_ARCHIVE_STATUSES}
    if manifest_path.is_file():
        old_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        old_entries = old_manifest.get("entries", [])
        before_counts = _build_status_counts(old_entries)
        existing_by_url = {str(e["url"]): e for e in old_entries if e.get("url")}

    by_base = collect_override_urls(overrides_dir)
    merged_entries: list[dict[str, Any]] = []
    for base_url, meta in sorted(by_base.items()):
        existing = existing_by_url.get(
            base_url, {"url": base_url, "note": "; ".join(meta["reasons"])}
        )
        if not existing.get("note") and meta["reasons"]:
            existing = dict(existing, note="; ".join(meta["reasons"]))
        merged_entries.append(
            _normalize_entry_schema_v2(
                existing,
                source_urls=sorted(meta["source_urls"]),
                municipalities=sorted(meta["municipalities"]),
                row_count=int(meta["row_count"]),
            )
        )

    new_manifest = _finalize_manifest(merged_entries)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(new_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return before_counts, new_manifest["status_counts"]


def update_manifest_archives(
    manifest_path: Path,
    timeout: int = TIMEOUT_SECONDS,
    workers: int = 1,
    delay_seconds: float = 0.5,
    force_verify: bool = False,
    allow_save_fallback: bool = True,
) -> tuple[int, int]:
    """Update Web Archive metadata in an existing manifest.json without re-downloading files."""
    socket.setdefaulttimeout(timeout)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries: list[dict[str, Any]] = [
        _normalize_entry_schema_v2(e) for e in manifest.get("entries", [])
    ]
    before_counts = _build_status_counts(entries)
    rate_limiter = _HostRateLimiter(delay_seconds)
    lock = threading.Lock()
    to_process: list[tuple[int, dict[str, Any]]] = []
    for idx, entry in enumerate(entries):
        if (
            not force_verify
            and entry.get("archive_status") == "verified"
            and entry.get("archive_http_status") == 200
            and entry.get("archive_url")
            and int(entry.get("archive_verification_level") or 0) >= 2
        ):
            continue
        to_process.append((idx, entry))

    def _worker(item: tuple[int, dict[str, Any]]) -> tuple[int, dict[str, Any]]:
        idx, entry = item
        expected_ext = _expected_ext_for_entry(entry)
        if not force_verify and entry.get("archive_url") and entry.get("archive_provider"):
            opener = urllib.request.build_opener(_SafeRedirectHandler(allow_archive_hosts=True))
            arch_status, http_status, arch_ct, level, verify_err = _verify_archive_url(
                entry["archive_url"],
                opener,
                timeout,
                expected_ext=expected_ext,
                rate_limiter=rate_limiter,
            )
            return idx, {
                "archive_verified_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "archive_http_status": http_status,
                "archive_content_type": arch_ct,
                "archive_verification_level": level,
                "archive_status": arch_status,
                "archive_error": verify_err,
            }
        res = resolve_and_verify_archive(
            entry["url"],
            timeout=timeout,
            delay_seconds=delay_seconds,
            allow_save_fallback=allow_save_fallback,
            expected_ext=expected_ext,
            rate_limiter=rate_limiter,
        )
        return idx, res

    if to_process:
        completed = 0
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = [pool.submit(_worker, item) for item in to_process]
            for fut in as_completed(futures):
                idx, res = fut.result()
                with lock:
                    entries[idx] = _merge_archive_result(entries[idx], res)
                    completed += 1
                    print(
                        f"[{completed}/{len(to_process)}] {entries[idx]['url']} -> "
                        f"{entries[idx].get('archive_status')} ({entries[idx].get('archive_provider')})",
                        flush=True,
                    )
                    if completed % 5 == 0 or completed == len(to_process):
                        updated = _finalize_manifest(entries)
                        manifest_path.write_text(
                            json.dumps(updated, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8",
                        )

    final_manifest = _finalize_manifest(entries)
    manifest_path.write_text(
        json.dumps(final_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    after_counts = final_manifest["status_counts"]
    print(f"Status diff: before={before_counts} -> after={after_counts}", flush=True)
    return after_counts["verified"], len(entries)


def download_and_archive(
    out_dir: Path = DEFAULT_OUT_DIR,
    overrides_dir: Path = OVERRIDES_DIR,
    notes_by_url: dict[str, str] | None = None,
    timeout: int = TIMEOUT_SECONDS,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Download unique override source URLs into *out_dir* and merge-update manifest.json."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out_dir_resolved = out_dir.resolve()
    manifest_path = out_dir / "manifest.json"
    existing_by_url: dict[str, dict[str, Any]] = {}
    if manifest_path.is_file():
        old_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        existing_by_url = {
            str(e["url"]): e for e in old_manifest.get("entries", []) if e.get("url")
        }

    by_base = collect_override_urls(overrides_dir)
    notes_by_url = notes_by_url or {}
    opener = urllib.request.build_opener(_SafeRedirectHandler(allow_archive_hosts=False))

    expected_filenames: set[str] = set()
    entries: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []

    for base_url, meta in sorted(by_base.items()):
        existing = existing_by_url.get(base_url, {"url": base_url})
        url_hash = hashlib.sha256(base_url.encode("utf-8")).hexdigest()[:8]
        req = urllib.request.Request(
            base_url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/pdf,*/*;q=0.8",
            },
        )
        error_msg: str | None = None
        status = 0
        content_type = ""
        payload = b""
        try:
            _validate_source_policy_url(base_url)
            _validate_public_http_url(base_url)
            with opener.open(req, timeout=timeout) as resp:
                status = int(getattr(resp, "status", 200))
                content_type = resp.headers.get("Content-Type", "")
                payload = resp.read(MAX_ARCHIVE_BYTES + 1)
            if len(payload) > MAX_ARCHIVE_BYTES:
                raise ValueError(f"Payload exceeds {MAX_ARCHIVE_BYTES} bytes")
            if status != 200:
                error_msg = f"HTTP {status}"
            else:
                ext = _infer_extension(base_url, content_type, payload)
                error_msg = _looks_like_soft_404(payload, ext)
        except Exception as exc:  # noqa: BLE001
            error_msg = f"{type(exc).__name__}: {exc}"

        if error_msg is not None:
            failures.append(
                {
                    "base_url": base_url,
                    "municipalities": sorted(meta["municipalities"]),
                    "error": error_msg,
                }
            )
            if existing.get("sha256"):
                existing_path = str(existing.get("local_path") or "")
                if existing_path:
                    expected_filenames.add(Path(existing_path).name)
                entries.append(
                    _normalize_entry_schema_v2(
                        existing,
                        source_urls=sorted(meta["source_urls"]),
                        municipalities=sorted(meta["municipalities"]),
                        row_count=int(meta["row_count"]),
                    )
                )
            continue

        ext = _infer_extension(base_url, content_type, payload)
        filename = f"{meta['pref']}_{meta['primary_muni']}_{url_hash}{ext}"
        target = (out_dir_resolved / filename).resolve()
        if not target.is_relative_to(out_dir_resolved):
            raise ValueError(f"Archive path escapes output directory: {target}")
        target.write_bytes(payload)
        expected_filenames.add(filename)

        sha256 = hashlib.sha256(payload).hexdigest()
        merged = dict(existing)
        merged.update(
            {
                "url": base_url,
                "local_path": f"data/override_sources/{filename}",
                "fetched_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "http_status": status,
                "content_type": content_type,
                "size_bytes": len(payload),
                "sha256": sha256,
                "note": notes_by_url.get(base_url)
                or existing.get("note")
                or "; ".join(meta["reasons"]),
            }
        )
        entries.append(
            _normalize_entry_schema_v2(
                merged,
                source_urls=sorted(meta["source_urls"]),
                municipalities=sorted(meta["municipalities"]),
                row_count=int(meta["row_count"]),
            )
        )

    for existing_file in out_dir.iterdir():
        if (
            existing_file.is_file()
            and _ARCHIVE_FILENAME_RE.match(existing_file.name)
            and existing_file.name not in expected_filenames
        ):
            existing_file.unlink()

    manifest = _finalize_manifest(entries, failures=failures or None)
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return entries, failures


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Download and verify all cited official source_url entries in config/overrides/*.csv."
    )
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--overrides-dir", type=Path, default=OVERRIDES_DIR)
    parser.add_argument("--notes-json", type=Path, default=None)
    parser.add_argument("--timeout", type=int, default=TIMEOUT_SECONDS)
    parser.add_argument(
        "--sync-manifest-only",
        action="store_true",
        help="Offline sync/migrate manifest.json (schema v2) from config/overrides/*.csv.",
    )
    parser.add_argument(
        "--update-archives-only",
        action="store_true",
        help="Update Web Archive metadata in manifest.json without re-downloading local files.",
    )
    parser.add_argument("--archive-workers", type=int, default=1)
    parser.add_argument("--archive-delay", type=float, default=0.5)
    parser.add_argument("--force-verify-archives", action="store_true")
    parser.add_argument(
        "--no-save-fallback",
        action="store_true",
        help="Do not submit missing URLs to Wayback Save Page Now.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 1 if any entry is not archive_status=='verified'.",
    )
    args = parser.parse_args()

    manifest_path = args.out_dir / "manifest.json"
    if args.sync_manifest_only:
        before_counts, after_counts = sync_manifest_metadata(
            manifest_path=manifest_path,
            overrides_dir=args.overrides_dir,
        )
        print(f"Synced {manifest_path}: before={before_counts} -> after={after_counts}")
        return 0

    if args.update_archives_only:
        if not manifest_path.is_file():
            print(f"Manifest not found: {manifest_path}", file=sys.stderr)
            return 1
        verified, total = update_manifest_archives(
            manifest_path=manifest_path,
            timeout=args.timeout,
            workers=args.archive_workers,
            delay_seconds=args.archive_delay,
            force_verify=args.force_verify_archives,
            allow_save_fallback=not args.no_save_fallback,
        )
        print(f"Verified Web Archives: {verified}/{total} entries in {manifest_path}")
        if args.strict and verified != total:
            return 1
        return 0

    notes_by_url: dict[str, str] = {}
    if args.notes_json and args.notes_json.is_file():
        notes_by_url = json.loads(args.notes_json.read_text(encoding="utf-8"))

    archived, failures = download_and_archive(
        out_dir=args.out_dir,
        overrides_dir=args.overrides_dir,
        notes_by_url=notes_by_url,
        timeout=args.timeout,
    )
    total_mb = sum(int(x.get("size_bytes") or 0) for x in archived) / (1024 * 1024)
    print(f"Processed {len(archived)} entries ({total_mb:.2f} MiB) to {args.out_dir}")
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
