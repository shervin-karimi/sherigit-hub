"""One-shot diagnostic for public documents on Ubuntu. No market data or redirects."""

import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from html.parser import HTMLParser
import unicodedata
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
    ("بورس تهران", "https://www.tse.ir/",
     ("بورس تهران", "بورس اوراق بهادار تهران", "tehran stock exchange", "tehran securities exchange", "tse")),
    ("فرابورس", "https://www.ifb.ir/", ("فرابورس", "fara bourse", "ifb")),
    ("سازمان بورس", "https://www.seo.ir/", ("سازمان بورس", "securities and exchange organization", "seo")),
    ("تابلوی بازار", "https://www.tsetmc.com/", ("مدیریت فناوری بورس تهران", "tsetmc")),
    ("مستندات", "https://api.tsetmc.com/docs/", ("swagger", "redoc", "openapi", "مستندات", "docs", "documentation")),
    ("سنا", "https://www.sena.ir/", ("سنا", "sena", "senanews")),
    ("مرکز تقویم", "https://calendar.ut.ac.ir/",
     ("مرکز تقویم", "calendar center", "calendar centre", "تقویم دانشگاه تهران")),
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


class PageText(HTMLParser):
    """Collect title and body separately, ignoring comments and executable text."""

    def __init__(self):
        super().__init__()
        self.titles = []
        self.body = []
        self.active = None
        self.hidden = 0
        self.started = self.finished = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "template"):
            self.hidden += 1
        elif not self.hidden:
            if tag == "html":
                self.started = True
            elif tag == "title":
                self.titles.append([])
                self.active = self.titles[-1]
            elif tag == "body":
                self.active = self.body

    def handle_endtag(self, tag):
        if tag in ("script", "style", "template"):
            self.hidden = max(0, self.hidden - 1)
        elif not self.hidden:
            if tag in ("body", "title"):
                self.active = None
            if tag == "html":
                self.finished = True

    def handle_data(self, data):
        if self.active is not None and not self.hidden:
            self.active.append(data)


def normalized(parts):
    value = unicodedata.normalize("NFKC", " ".join(parts)).casefold()
    return " ".join(value.translate(str.maketrans("يكى۰۱۲۳۴۵۶۷۸۹", "یکی0123456789",
                                                 "\u200e\u200fـ")).replace("\u200c", " ").split())


def matches(title, markers):
    return any(re.search(r"(?<!\w)" + re.escape(m) + r"(?!\w)", title) for m in markers)


def source_title(title, markers):
    # A technology-company title can contain the full exchange name.
    board, docs = RESOURCES[3][2], RESOURCES[4][2]
    if matches(title, docs):
        return markers == docs and (matches(title, board) or "tsetmc.com" in title)
    if matches(title, board):
        return markers == board
    identities = [m for _, _, m in RESOURCES if m and matches(title, m)]
    return identities == [markers]


def plausible_pdf(body):
    """Check PDF framing and the last cross-reference pointer, without decoding streams."""
    if not re.match(rb"%PDF-(?:1\.[0-7]|2\.0)[ \t]*[\r\n]", body):
        return False
    if re.search(rb"(?i)<(?:!doctype\s+html|html|body)\b", body[:1024]):
        return False
    tail = re.search(rb"\bstartxref\s+([0-9]{1,10})\s+%%EOF\s*\Z", body[-1024:])
    if not tail or not re.search(rb"(?m)^[0-9]+[ \t]+[0-9]+[ \t]+obj\b", body):
        return False
    offset = int(tail[1])
    if not 8 <= offset < len(body) or b"endobj" not in body[:offset]:
        return False
    section = body[offset:]
    if re.match(rb"xref\s+\d+\s+\d+\s+\d{10} \d{5} [nf]\b", section):
        return (b"trailer" in section and re.search(rb"/Root\s+\d+\s+\d+\s+R\b", section) is not None
                and re.search(rb"/Size\s+\d+\b", section) is not None)
    return (re.match(rb"\d+\s+\d+\s+obj\s*<<", section) is not None
            and all(re.search(pattern, section[:4096]) for pattern in
                    (rb"/Type\s*/XRef\b", rb"/Size\s+\d+\b", rb"/W\s*\[", rb"/Root\s+\d+\s+\d+\s+R\b"))
            and b"stream" in section and b"endstream" in section and b"endobj" in section)


# Match a directive or obligation, not nearby words such as فعالان.
_COOKIE = r"کوکی(?: ?ها(?:ی)?)?(?: مرورگر)?"
_ACTIVATE = r"فعال(?: ?سازی| کردن)"
_COOKIE_CHALLENGE = re.compile(
    rf"\b(?:enable (?:javascript and )?cookies|cookies must be enabled|"
    rf"{_COOKIE}(?: را)? فعال (?:کنید|نمایید)|"
    rf"درخواست {_ACTIVATE} {_COOKIE}|"
    rf"{_ACTIVATE} {_COOKIE}(?: برای ادامه)? (?:الزامی|ضروری|لازم) است)\b"
)


def expected(body, mime, markers):
    if not markers:
        return mime == "application/pdf" and plausible_pdf(body)
    if mime not in HTML or b"cf-chl-" in body.lower():
        return False
    page = PageText()
    try:
        page.feed(body.decode("utf-8-sig"))
        page.close()
    except (UnicodeError, ValueError, AssertionError):
        return False
    if not page.started or not page.finished or len(page.titles) != 1:
        return False
    title, text = normalized(page.titles[0]), normalized(page.body)
    if not text or not 1 <= len(title) <= 512:
        return False
    if re.search(r"\b(?:error|blocked|denied|unavailable|login|[45]\d\d)\b|"
                 r"not found|sign in|خطا|محدود|مسدود|ورود", title):
        return False
    if _COOKIE_CHALLENGE.search(text) or _COOKIE_CHALLENGE.search(title):
        return False
    if re.search(r"forbidden|access denied|request (?:rejected|blocked)|verify you are human|"
                 r"captcha|just a moment|"
                 r"service unavailable|too many requests|bad gateway|internal server error|"
                 r"page not found|temporarily unavailable|(?:http|error|خطا)\s*[:\-]?\s*[45]\d\d\b|"
                 r"دسترسی به این صفحه امکان ندارد|صفحه مورد نظر یافت نشد|"
                 r"دسترسی.{0,60}(?:غیرمجاز|غیر مجاز|مسدود|ممنوع|محدود|امکان پذیر نیست|وجود ندارد|ندارید)|"
                 r"کد امنیتی را وارد", title + " " + text):
        return False
    return source_title(title, markers)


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
