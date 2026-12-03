"""Free public scan: /scan (GET the form, POST the upload).

The free VENOM scan. A visitor uploads code or config files; the scan
engine (sincor2.scan_engine, ported from the validated VENOM Auditor)
reads them as data — never executes, imports, or renders them back —
and returns a rating and a deliberately short findings list (one line
per finding; the long-form detail is the paid Pilot manual), plus the
upsell to the VENOM Pilot, where a human team does the full audit and
writes the fix.

Upload safety (this endpoint is an attack surface by design):
  * static analysis only; content is never executed or imported;
  * text/code extensions only, plus bare .env-style names; anything
    else is rejected before it is read;
  * hard caps: 20 files, 256 KB per file, 1 MB total across the
    submission (the app also enforces a 1 MB request ceiling);
  * zip archives are NOT accepted in this version — single/multi-file
    upload only, stated on the page;
  * binary content (NUL bytes / non-UTF-8) is rejected;
  * nothing uploaded is written to disk, logged, or kept after the
    request — files are read into memory, scanned, and dropped;
  * filenames are reduced to a sanitised basename before display and
    are rendered through Jinja escaping like everything else;
  * findings never contain the secret value (see scan_engine.MASK);
  * POST /scan is throttled per client IP (fixed window, in-memory —
    see _rate_limit_retry_after below). The app runs behind a single
    trusted edge proxy with ProxyFix enabled, so request.remote_addr
    is the address the edge observed; that is the bucket key.

Free means free: no price on the scan, no account, no email gate.
"""
from __future__ import annotations

import os
import re
import threading
import time

from flask import Blueprint, make_response, render_template, request

from sincor2 import scan_engine, storefront

scan_bp = Blueprint("scan", __name__)

MAX_FILES = 20
MAX_FILE_BYTES = 256 * 1024
MAX_TOTAL_BYTES = 1 * 1024 * 1024

# Per-IP throttle for the scan POST: bounded request frequency on top
# of the per-request cost caps above. Deliberately dependency-free —
# a fixed window in a dict, not a limiter service.
RATE_LIMIT = int(os.environ.get("SINCOR_SCAN_RATE_LIMIT", "20"))
RATE_WINDOW_SECONDS = int(os.environ.get("SINCOR_SCAN_RATE_WINDOW_SECONDS", "600"))
_RATE_MAX_TRACKED_IPS = 4096

_rate_lock = threading.Lock()
_rate_buckets: dict[str, tuple[float, int]] = {}


def _rate_limit_retry_after(ip: str) -> int | None:
    """Count one scan request from ``ip`` in the current fixed window.

    Returns None when the request is within the limit (and counts it),
    or the number of seconds until the window resets when it is not.
    """
    now = time.monotonic()
    with _rate_lock:
        start, count = _rate_buckets.get(ip, (now, 0))
        if now - start >= RATE_WINDOW_SECONDS:
            start, count = now, 0
        if count >= RATE_LIMIT:
            return max(1, int(RATE_WINDOW_SECONDS - (now - start)) + 1)
        if ip not in _rate_buckets and len(_rate_buckets) >= _RATE_MAX_TRACKED_IPS:
            # Bound memory: drop expired windows first; if the table is
            # still full, evict the oldest window rather than grow.
            for key in [k for k, (s, _) in _rate_buckets.items()
                        if now - s >= RATE_WINDOW_SECONDS]:
                del _rate_buckets[key]
            if len(_rate_buckets) >= _RATE_MAX_TRACKED_IPS:
                oldest = min(_rate_buckets, key=lambda k: _rate_buckets[k][0])
                del _rate_buckets[oldest]
        _rate_buckets[ip] = (start, count + 1)
        return None

ALLOWED_EXTENSIONS = {
    ".py", ".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs",
    ".json", ".env", ".txt", ".md", ".yml", ".yaml", ".toml",
    ".ini", ".cfg", ".conf", ".properties", ".sh", ".bash",
    ".sol", ".rs", ".go", ".rb", ".php", ".java", ".c", ".h",
    ".cpp", ".hpp", ".cs", ".xml", ".lock",
}
# Extensionless names that are still plain-text config.
ALLOWED_BASENAMES = {".env", "dockerfile", "makefile"}

_UNSAFE_NAME_CHARS = re.compile(r"[^A-Za-z0-9._\-]+")


def _sanitize_filename(raw: str) -> str:
    name = os.path.basename((raw or "").replace("\\", "/")).strip()
    name = _UNSAFE_NAME_CHARS.sub("_", name)
    return name[:120]


def _allowed(filename: str) -> bool:
    lowered = filename.lower()
    if lowered in ALLOWED_BASENAMES:
        return True
    _, ext = os.path.splitext(lowered)
    return ext in ALLOWED_EXTENSIONS


def _pilot_checkout_url() -> str:
    """The VENOM Pilot checkout, read from the catalog record so the
    scan upsell can never drift from the store's own link."""
    record = storefront.get_product("venom-security-review")
    if record:
        for option in storefront.checkout_options(record):
            if option.get("env") == "SINCOR_STORE_PAYPAL_P53_PILOT" and option.get("enabled"):
                return option["url"]
    return "https://www.paypal.com/ncp/payment/KDEQPUQKQH46W"


def _render(error: str | None = None, result: dict | None = None, status: int = 200):
    return (
        render_template(
            "scan.html",
            error=error,
            result=result,
            pilot_url=_pilot_checkout_url(),
            max_files=MAX_FILES,
            max_total_kb=MAX_TOTAL_BYTES // 1024,
        ),
        status,
    )


@scan_bp.get("/scan")
def scan_form():
    return _render()


@scan_bp.post("/scan")
def scan_run():
    retry_after = _rate_limit_retry_after(request.remote_addr or "unknown")
    if retry_after is not None:
        resp = make_response(
            _render(
                error=(
                    "Too many scans from this connection in a short window. "
                    "Give it a few minutes and run it again."
                ),
                status=429,
            )
        )
        resp.headers["Retry-After"] = str(retry_after)
        return resp
    uploads = [f for f in request.files.getlist("files") if f and f.filename]
    if not uploads:
        return _render(error="Choose at least one file to scan.", status=400)
    if len(uploads) > MAX_FILES:
        return _render(
            error=f"Too many files — the free scan takes at most {MAX_FILES} at a time.",
            status=400,
        )

    files: list[tuple[str, str]] = []
    total = 0
    for upload in uploads:
        filename = _sanitize_filename(upload.filename)
        if not filename or not _allowed(filename):
            return _render(
                error=(
                    f"“{filename or upload.filename}” is not a text or code file type "
                    "the scan accepts. Upload source or config files "
                    "(.py, .js, .ts, .json, .env, .yml, .toml, .sol and similar)."
                ),
                status=400,
            )
        raw = upload.stream.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            return _render(
                error=f"“{filename}” is over the per-file limit of {MAX_FILE_BYTES // 1024} KB.",
                status=400,
            )
        total += len(raw)
        if total > MAX_TOTAL_BYTES:
            return _render(
                error=f"The upload is over the {MAX_TOTAL_BYTES // (1024 * 1024)} MB total limit for the free scan.",
                status=400,
            )
        if b"\x00" in raw:
            return _render(
                error=f"“{filename}” looks like a binary file. The scan reads text and code only.",
                status=400,
            )
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return _render(
                error=f"“{filename}” is not UTF-8 text. The scan reads text and code only.",
                status=400,
            )
        files.append((filename, text))

    result = scan_engine.scan_files(files)
    return _render(result=result)
