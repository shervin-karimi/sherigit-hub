"""One-shot retrieval of five published IFB attachments, plus the TSE route diagnostic.

Research only. The PDF bytes are preserved privately for offline review and never
executed, rendered or parsed by an external program on the VPS.
"""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPSConnection, IncompleteRead
import json
import os
from pathlib import Path
import re
import socket
import ssl
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import calendar_source_analysis as analysis
import calendar_source_check as base


NOTICE_IDS = (26213, 26209, 26210, 26211, 26212)
NOTICE_URLS = tuple(
    f"https://www.ifb.ir/GetFiles/GetAnnouncmentFile.aspx?file={number}"
    for number in NOTICE_IDS
)
EVIDENCE_DIR = "notice-evidence"
LIMIT = base.LIMIT
PDF_HEADER = re.compile(rb"%PDF-(?:1\.[0-7]|2\.0)[ \t]*[\r\n]")
CLOCK = r"(?<!\d)(?<!\d:)([01]?\d|2[0-3]):([0-5]\d)(?!\d|:\d)"
CLOCK_RANGE = CLOCK + r"\s*(?:تا|الی|الى|to|[-–—])\s*" + CLOCK
SCOPE_PATTERNS = {
    "OPTIONS_TEXT": r"اختیار ?(?:معامله|خرید|فروش)|\b(?:equity|stock|call|put) options?\b",
    "STOCK_UNDERLYING_TEXT": r"دارایی پایه.{0,60}(?:سهام|stock|equity)",
    "FUND_UNDERLYING_TEXT": r"دارایی پایه.{0,60}(?:صندوق|fund)|اختیار.{0,60}(?:صندوق|fund)",
    "DERIVATIVES_TEXT": r"مشتقه|\bderivatives?\b",
}


def html_hints(body, row):
    """Export bounded, fixed-format clues. They do not associate dates and hours."""
    page = analysis.PublicPage()
    page.feed(body.decode("utf-8-sig"))
    page.close()
    title, text = (analysis.normalize(" ".join(parts)) for parts in (page.title, page.text))
    row["title"] = analysis.safe_text(title)
    row["document"] = analysis.page_kind(1, title, text, page.script)
    row["script_present"] = page.script
    if page.login_form:
        row["document"] = "AUTH_REQUIRED"
    if page.refresh:
        row["reasons"].append("META_REFRESH")
    if page.limited or not page.closed_html:
        row["reasons"].append("HTML_INCOMPLETE_OR_LIMITED")
    if (row["document"] != "EXPECTED_HTML"
            or page.refresh or page.limited or not page.closed_html):
        return
    row["references"] = analysis.references(text)
    row["topics"] = analysis.topics(text)
    row["scope_hints"] = [name for name, pattern in SCOPE_PATTERNS.items()
                          if re.search(pattern, text)]
    # Keep seconds attached to their timestamp so neither half can match HH:MM.
    clock_text = re.sub(r"(?<=\d) ?: ?(?=\d)", ":", text)
    times = sorted({f"{int(h):02d}:{m}" for h, m in re.findall(CLOCK, clock_text)})
    ranges = set()
    for h1, m1, h2, m2 in re.findall(CLOCK_RANGE, clock_text):
        start, end = f"{int(h1):02d}:{m1}", f"{int(h2):02d}:{m2}"
        if start < end:
            ranges.add(f"{start}-{end}")
    row["time_points"], row["time_ranges"] = times[:12], sorted(ranges)[:12]
    row["reasons"].append("HTML_CLUES_ONLY")


def inspect(response, row, directory):
    status = response.status
    if type(status) is not int or not 100 <= status <= 599:
        raise ValueError
    mime = response.headers.get_content_type().lower()
    row.update(http_status=status, content_type=mime if mime in (
        *base.HTML, "application/pdf", "application/octet-stream", "text/plain") else "other")
    if status != 200:
        row["reasons"].append("REDIRECT" if 300 <= status < 400 else f"HTTP_{status}")
        return
    lengths = response.headers.get_all("Content-Length", [])
    transfer = response.headers.get_all("Transfer-Encoding", [])
    if (transfer and (lengths or [v.lower() for v in transfer] != ["chunked"])) or (
            lengths and (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,12}", lengths[0]))):
        row["reasons"].append("INVALID_FRAMING")
        return
    size = int(lengths[0]) if lengths else None
    if size is not None and size > LIMIT:
        row["truncated"] = True
        row["reasons"].append("CONTENT_TOO_LARGE")
        return
    try:
        body = response.read(LIMIT + 1)
    except IncompleteRead as err:
        analysis.digest(row, err.partial[:LIMIT], False)
        row["reasons"].append("INCOMPLETE_READ")
        return
    large = len(body) > LIMIT
    complete = (bool(body) and not large and (size is None or size == len(body))
                and "Content-Range" not in response.headers)
    analysis.digest(row, body, complete)
    if not complete:
        row["reasons"].append("CONTENT_TOO_LARGE" if large else "EMPTY_OR_INCOMPLETE")
        return
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        row["reasons"].append("UNSUPPORTED_ENCODING")
        return
    if mime in ("application/pdf", "application/octet-stream") and PDF_HEADER.match(body):
        # A complete, PDF-framed body is preserved even if the basic plausibility
        # heuristic does not recognize its cross-reference format. Never open it here.
        row["document"] = ("PLAUSIBLE_PDF" if base.plausible_pdf(body)
                           else "PDF_FORMAT_REQUIRES_REVIEW")
        filename = f"notice-{row['notice_file_id']}.pdf"
        destination = directory / filename
        created = False
        try:
            with destination.open("xb") as file:
                created = True
                if file.write(body) != len(body):
                    raise OSError("short write")
            row["artifact"] = filename
        except BaseException:
            if created:
                destination.unlink(missing_ok=True)
            raise
        row["reasons"].append("OFFLINE_PDF_REVIEW_REQUIRED")
    elif mime in base.HTML:
        html_hints(body, row)
    else:
        row["reasons"].append("UNKNOWN_OR_MISMATCHED_FORMAT")


def probe(index, directory):
    number, url = NOTICE_IDS[index], NOTICE_URLS[index]
    now, start = datetime.now(timezone.utc), time.monotonic()
    row = dict(**analysis.FLAGS, notice_file_id=number, url=url, utc=now.isoformat(),
               tehran=None, tls="NOT_ESTABLISHED", http_status=None, content_type=None,
               bytes_read=0, sha256=None, hash_complete=False, truncated=None,
               document="UNKNOWN", title="", script_present=False, artifact=None,
               references=[], topics=[], scope_hints=[], time_points=[], time_ranges=[],
               reasons=[], manual_review=True)
    try:
        target = urlsplit(url)
        row["tehran"] = now.astimezone(ZoneInfo("Asia/Tehran")).isoformat()
        with base.deadline():
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            with closing(HTTPSConnection(target.hostname, timeout=10, context=context)) as conn:
                conn.connect()
                row["tls"] = "VALIDATED"
                conn.request("GET", target.path + "?" + target.query)
                with conn.getresponse() as response:
                    inspect(response, row, directory)
    except socket.gaierror:
        row["reasons"].append("DNS_ERROR")
    except TimeoutError:
        row["reasons"].append("TIMEOUT")
    except ssl.SSLError:
        if row["tls"] != "VALIDATED":
            row["tls"] = "FAILED"
        row["reasons"].append("TLS_ERROR")
    except Exception:
        row["reasons"].append("FETCH_OR_SAVE_ERROR")
    row["duration_ms"] = round((time.monotonic() - start) * 1000)
    return row


def report(directory):
    start = time.monotonic()
    notices = [probe(i, directory) for i in range(len(NOTICE_IDS))]
    # Reuse the already-approved homepage only to report sanitized route shapes.
    tse = analysis.probe(0)
    return dict(**analysis.FLAGS, checked=len(notices) + 1,
                attachments=notices, tse_homepage=tse,
                saved_pdfs=sum(r["artifact"] is not None for r in notices),
                elapsed_seconds=round(time.monotonic() - start, 3))


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    if not args.check:
        print("پیش‌نمایش آفلاین دریافت پنج پیوست فرابورس و بررسی مسیرهای بورس تهران")
        for url in NOTICE_URLS:
            print(url)
        print(base.RESOURCES[0][1])
        return
    # Fixed location in a fresh isolated working directory. No overwrites.
    directory = Path(EVIDENCE_DIR)
    previous = os.umask(0o077)
    try:
        try:
            directory.mkdir(mode=0o700, exist_ok=False)
        except OSError:
            parser.error("notice-evidence already exists or cannot be created")
        print(json.dumps(report(directory), ensure_ascii=False, separators=(",", ":")))
    finally:
        os.umask(previous)


if __name__ == "__main__":
    main()
