"""One-shot diagnostic for public documents on Ubuntu. No market data or redirects."""

import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from html import unescape
from http.client import HTTPSConnection
import json
import re
import signal
import socket
import ssl
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


RESOURCES = (
    ("بورس تهران", "https://www.tse.ir/", ("بورس", "tehran stock", "tse")),
    ("فرابورس", "https://www.ifb.ir/", ("فرابورس", "fara bourse", "ifb")),
    ("سازمان بورس", "https://www.seo.ir/", ("بورس", "securities", "seo")),
    ("تابلوی بازار", "https://www.tsetmc.com/", ("بورس", "tsetmc")),
    ("مستندات", "https://api.tsetmc.com/docs/", ("swagger", "redoc", "tsetmc", "openapi")),
    ("سنا", "https://www.sena.ir/", ("سنا", "بازار سرمایه", "sena")),
    ("مرکز تقویم", "https://calendar.ut.ac.ir/", ("تقویم", "calendar")),
    ("تقویم ۱۴۰۵", "https://calendar.ut.ac.ir/documents/2139738/7092644/Calendar-1405.pdf/"
     "64228cbb-f4de-dc32-4d2b-57db3c8e322f?t=1761972997587", ()),
)
SOCKET_SECONDS = 6
TOTAL_SECONDS = 15
LIMIT = 4 * 1024 * 1024
UNCERTAIN = ("REDIRECT_REQUIRES_REVIEW", "CONTENT_TOO_LARGE", "UNEXPECTED_CONTENT")
HTML = ("text/html", "application/xhtml+xml")


@contextmanager
def deadline():
    # Bound DNS and slow trickle responses too. Standalone Linux main thread only.
    def expired(*_):
        raise TimeoutError

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, TOTAL_SECONDS)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def expected(body, mime, markers):
    if not markers:
        return (mime == "application/pdf" and body.startswith(b"%PDF-")
                and b" obj" in body and body.rstrip().endswith(b"%%EOF"))
    if mime not in HTML:
        return False
    page = unescape(body.decode("utf-8", "replace")).casefold()
    title = re.search(r"<title\b[^>]*>([^<]{1,512})</title\s*>", page)
    if not title or not re.search(r"<html\b", page) or "</html>" not in page:
        return False
    if re.search(r"error|forbidden|blocked|denied|captcha|just a moment|unavailable|"
                 r"not found|login|sign in|[45]\d\d|خطا|محدود|مسدود|ورود", title[1]):
        return False
    if any(word in page for word in ("access denied", "request rejected", "verify you are human",
                                     "cf-chl-", "just a moment", "403 forbidden", "دسترسی غیرمجاز", "دسترسی شما مسدود")):
        return False
    return any(marker in title[1] for marker in markers)


def inspect_response(response, row, markers):
    status = response.status
    if type(status) is not int or not 100 <= status <= 599:
        return "OTHER_ERROR"
    row["http_status"] = status
    mime = response.headers.get_content_type().lower()
    row["content_type"] = mime if mime in (*HTML, "application/pdf", "application/json",
                                           "text/plain", "application/octet-stream") else "other"
    if 300 <= status < 400:
        return "REDIRECT_REQUIRES_REVIEW"
    if status in (403, 404, 429):
        return f"HTTP_{status}"
    if status >= 500:
        return "HTTP_5XX"
    if status != 200:
        return "OTHER_ERROR"
    lengths = response.headers.get_all("Content-Length", [])
    if lengths and (len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit()
                    or "Transfer-Encoding" in response.headers):
        return "OTHER_ERROR"
    size = int(lengths[0]) if lengths else None
    if size is not None and size > LIMIT:
        return "CONTENT_TOO_LARGE"
    body = response.read(LIMIT + 1)
    row["bytes_read"] = len(body)
    if len(body) > LIMIT:
        return "CONTENT_TOO_LARGE"
    if size is not None and len(body) != size:
        return "OTHER_ERROR"
    if not expected(body, mime, markers):
        return "UNEXPECTED_CONTENT"
    row["sha256"] = sha256(body).hexdigest()
    return "SUCCESS"


def probe(index):
    name, url, markers = RESOURCES[index]
    start = time.monotonic()
    now = datetime.now(timezone.utc)
    row = dict(source=name, utc=now.isoformat(), tehran=None,
               tls="NOT_ESTABLISHED", http_status=None, content_type=None, bytes_read=0)
    try:
        row["tehran"] = now.astimezone(ZoneInfo("Asia/Tehran")).isoformat()
        with deadline():
            target = urlsplit(url)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            with closing(HTTPSConnection(target.hostname, timeout=SOCKET_SECONDS, context=context)) as conn:
                conn.connect()
                row["tls"] = "VALIDATED"
                conn.request("GET", target.path + ("?" + target.query if target.query else ""))
                with conn.getresponse() as response:
                    result = inspect_response(response, row, markers)
    except ZoneInfoNotFoundError:
        result = "OTHER_ERROR"
    except socket.gaierror:
        result = "DNS_ERROR"
    except TimeoutError:
        result = "READ_TIMEOUT" if row["tls"] == "VALIDATED" else "CONNECTION_TIMEOUT"
    except ssl.SSLError:
        if row["tls"] != "VALIDATED":
            row["tls"] = "FAILED"
        result = "TLS_ERROR"
    except Exception:
        # Never export exception text, URLs from headers or local system details.
        result = "OTHER_ERROR"
    row.update(outcome=result, expected_content=result == "SUCCESS", manual_review=result != "SUCCESS",
               duration_ms=round((time.monotonic() - start) * 1000))
    return row


def main(argv=None):
    parser = argparse.ArgumentParser(prog="calendar_source_check.py", allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--check", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if not args.check:
        if args.json:
            parser.error("--json requires --check")
        print("پیش‌نمایش بدون اتصال شبکه")
        for name, url, _ in RESOURCES:
            print(name, url)
        return
    start = time.monotonic()
    rows = [probe(i) for i in range(len(RESOURCES))]
    ok = sum(r["expected_content"] for r in rows)
    unsure = sum(r["outcome"] in UNCERTAIN for r in rows)
    failed = len(rows) - ok - unsure
    elapsed = round(time.monotonic() - start, 3)
    if args.json:
        print(json.dumps(dict(results=rows, checked=len(rows), successful=ok, failed=failed,
                              inconclusive=unsure, elapsed_seconds=elapsed, execution_eligible=False,
                              applied=False, source_verified=False), ensure_ascii=False, separators=(",", ":")))
        return
    for r in rows:
        print(f"{r['source']} | {r['outcome']} | HTTP {r['http_status']} | TLS {r['tls']}")
        print(f"UTC {r['utc']} | تهران {r['tehran']}")
        print(f"{r['content_type']} | {r['bytes_read']} B | {r['duration_ms']} ms | "
              + ("نیازمند بررسی" if r["manual_review"] else "محتوای مورد انتظار"))
    print(f"بررسی {len(rows)} | موفق {ok} | ناموفق {failed} | نامشخص {unsure} | {elapsed} ثانیه")
    print("موفقیت اتصال، اصالت منبع یا کامل بودن تقویم را تأیید نمی‌کند.")


if __name__ == "__main__":
    main()
