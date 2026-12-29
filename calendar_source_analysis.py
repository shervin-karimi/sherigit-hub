"""Research-only summaries of eight public documents. Never follow extracted links."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from html.parser import HTMLParser
from http.client import HTTPSConnection, IncompleteRead
import json
import re
import socket
import ssl
import sys
import time
from urllib.parse import urljoin, urlsplit, unquote, quote
from zoneinfo import ZoneInfo

import calendar_source_check as base


FLAGS = dict(execution_eligible=False, applied=False, source_verified=False)
MAX_LINKS, MAX_HEADINGS, MAX_OUTPUT = 6, 4, 65536
TOPICS = {
    "OPTIONS_NOTICE_CANDIDATE": r"اختیار ?(?:معامله|خرید|فروش)|\b(?:call|put|equity|stock|index) options?\b|"
                                r"\boptions? (?:trading|contracts?|market|expiry|chain)\b",
    "TRADING_HOURS_CANDIDATE": r"زمان ?بندی معاملات|ساعت معاملات|جلسه معاملاتی|تغییر ساعت|تقویم معاملاتی|"
                               r"پیش ?گشایش|حراج پیوسته|trading calendar|change (?:in|of) trading hours|(?:market|trading) (?:calendar|hours|sessions?|schedule)"
                               r"|pre[- ]?opening|continuous auction",
    "HOLIDAY_CANDIDATE": r"تعطیل|holidays?|market closure",
    "SUSPENSION_CANDIDATE": r"تعلیق|توقف معاملات|suspension|trading halt|suspended",
    "REOPENING_CANDIDATE": r"بازگشایی|reopen|resumption|resuming trading",
    "AMENDMENT_CANDIDATE": r"اصلاحیه|ابطال|amendment|cancell?ation|revision|correction",
    "DERIVATIVES_CANDIDATE": r"مشتقه|\bderivatives?\b",
    "MARKET_NOTICE_CANDIDATE": r"اطلاعیه|مدیریت عملیات بازار|پیام ناظر|وضعیت بازار|"
                               r"supervisor|notices?|announcements?|market status|market operations",
}
DOC_TOPICS = {
    "MARKET_CALENDAR": r"تقویم (?:بازار|معاملاتی)|(?:market|trading) calendar",
    "SESSIONS": r"جلسه معاملاتی|جلسات معاملاتی|trading sessions?",
    "SUPERVISOR_MESSAGES": r"پیام (?:های )?ناظر|supervisor messages?",
    "EXCHANGE_NOTICES": r"اطلاعیه|exchange notices?",
    "SCHEDULES": r"زمان ?بندی معاملات|ساعت معاملات|trading (?:hours|schedule)",
    "MARKET_STATUS": r"وضعیت بازار|market status",
    "HOLIDAYS": r"تعطیل|holiday",
}
REFERENCES = ("12153/الف/05", "1405/09/23", "1405/10/08")
RESTRICTED = {"ACCESS_RESTRICTION", "COOKIE_CHALLENGE", "AUTH_REQUIRED"}
RECOGNIZED = {"EXPECTED_HTML", "PLAUSIBLE_PDF", "PUBLIC_API_DOCUMENTATION"}
HOSTS = {urlsplit(url).hostname for _, url, _ in base.RESOURCES}
HOSTS.update(host.removeprefix("www.") for host in tuple(HOSTS))
# Only simple public routes, short publication numbers and explicitly public ID keys.
ROUTE = re.compile(r"(?:news|details?|notices?|announcements?|documents?|files?|download|public|"
                   r"market|options?|trading|hours|calendar|reports?|fa|en|posts?|articles?|"
                   r"getfiles|getannouncmentfile|[0-9]{1,8})(?:[.-](?:pdf|aspx|html?|[0-9]{1,8}))*", re.I)


def public_link(origin, href, rejected=None):
    """Report only short public routes. Never print rejected URL components."""
    def reject(code):
        if rejected is not None:
            rejected[code] = rejected.get(code, 0) + 1
        return None

    if (not href or len(href) > 1024 or href.startswith("#")
            or re.search(r"[\s\\@;\x00-\x1f\x7f]", href)):
        return reject("INVALID_REFERENCE")
    try:
        raw = urlsplit(href)
        if "%" in raw.netloc or not raw.netloc.isascii():
            return reject("INVALID_REFERENCE")
        target = urlsplit(urljoin(origin, href))
    except ValueError:
        return reject("INVALID_REFERENCE")
    if target.scheme != "https" or target.netloc.lower() not in HOSTS:
        return reject("SCHEME_OR_HOST")
    if target.query and not re.fullmatch(r"(?:id|file|newsid|noticeid)=[0-9]{1,8}", target.query, re.I):
        return reject("QUERY_FILTERED")
    parts = target.path.strip("/").split("/")
    if len(parts) > 6:
        return reject("PATH_FILTERED")
    for pos, part in enumerate(parts):
        if part.isascii() and ROUTE.fullmatch(part):
            continue
        # A Persian slug must be the final component of a public article path.
        try:
            slug = unquote(part, errors="strict")
        except UnicodeDecodeError:
            return reject("INVALID_ENCODING")
        if (pos != len(parts) - 1 or pos == 0 or len(slug) > 96
                or not re.fullmatch(r"[آ-غف-يپچژکیگءؤئۀ]+(?:[-_\u200c][آ-غف-يپچژکیگءؤئۀ]+)*", slug)
                or not safe_text(normalize(slug.replace("_", " ")))):
            return reject("PATH_FILTERED")
    path = quote(target.path, safe="/%.-_")
    url = target._replace(netloc=target.hostname, path=path, fragment="").geturl()
    return url if len(url) <= 768 else reject("URL_LIMIT")


PUBLIC_ROUTE_WORDS = frozenset(
    "news detail details notice notices announcement announcements document documents "
    "file files download public market options trading hours calendar reports fa en posts articles "
    "getfiles getannouncmentfile.aspx".split()
)


def rejected_path_shape(origin, href):
    """Describe a same-host path using fixed words and placeholders only."""
    if not href or len(href) > 1024 or re.search(r"[\s\\@;\x00-\x1f\x7f]", href):
        return "UNSAFE_OR_UNKNOWN"
    try:
        target = urlsplit(urljoin(origin, href))
    except ValueError:
        return "UNSAFE_OR_UNKNOWN"
    if target.scheme != "https" or target.netloc.lower() != urlsplit(origin).netloc.lower():
        return "OTHER_HOST_OR_SCHEME"
    segments = target.path.strip("/").split("/")
    shape = []
    for part in segments[:6]:
        lower = part.lower()
        if lower in PUBLIC_ROUTE_WORDS:
            shape.append(lower)
        elif re.fullmatch(r"[0-9]{1,8}", part):
            shape.append("{number}")
        elif "%" in part:
            shape.append("{encoded}")
        elif not part.isascii():
            shape.append("{unicode}")
        else:
            shape.append("{other}")
    if len(segments) > 6:
        shape.append("{more}")
    return "/" + "/".join(shape) + ("?{query}" if target.query else "")


def normalize(value):
    text = base.normalized([value]).translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    return re.sub(r" */ *", "/", text)


def references(text):
    return [ref for ref in REFERENCES if re.search(r"(?<!\d)" + ref + r"(?!\d)", text)]


def topics(text):
    found = [name for name, pattern in TOPICS.items() if re.search(pattern, text)]
    if not found and references(text):
        found.append("MARKET_NOTICE_CANDIDATE")
    return found


# Export only familiar public words, never arbitrary title, heading or anchor text.
WORDS = set("""
بورس تهران فرابورس ایران اوراق بهادار و سازمان شرکت مدیریت فناوری سایت صفحه اصلی نخست
مرکز تقویم دانشگاه موسسه مؤسسه ژئوفیزیک سال رسمی کشور هجری شمسی سنا پایگاه خبری بازار سرمایه
اختیار معامله خرید فروش مشتقه ابزارهای اطلاعیه های ها عملیات پیام ناظر زمان بندی معاملات ساعت
جلسه معاملاتی تغییر تعطیلی تعلیق توقف بازگشایی اصلاحیه ابطال پیش گشایش حراج پیوسته دارایی پایه
صندوق گذاری وضعیت مستندات سامانه عمومی راهنما در برای از به با جدید سهام روز تاریخ
دسترسی ممنوع محدود مسدود خطا ورود کوکی درخواست فعال سازی تعمیرات بروزرسانی خدمات
tse ifb seo sena senanews tsetmc tehran stock exchange securities organization iran fara bourse
calendar university of center centre home news public market capital technology management company
api docs documentation swagger ui openapi redoc access denied forbidden error login required maintenance
options option derivatives derivative underlying asset investment fund trading session sessions schedule
hours change notice notices announcement announcements supervisor messages status holiday holidays closure
suspension halt reopening amendment cancellation pre opening continuous auction and the
""".split())


def safe_text(value):
    if "/" in value and any("/" in part and part not in REFERENCES for part in value.split()):
        return ""
    tokens = re.findall(r"[\w/]+", value)
    if not tokens or any(t not in WORDS and t not in REFERENCES and not re.fullmatch(
            r"(?:14\d\d|20\d\d|[45]\d\d)", t) for t in tokens):
        return ""
    return value[:96] if re.fullmatch(r"[\w /،:|().\-–—]+", value) else ""


VOID = set("area base br col embed hr img input link meta param source track wbr".split())
HEADINGS = set("h1 h2 h3 h4 h5 h6".split())


def explicitly_hidden(attrs):
    """Recognize common inline hiding rules without rendering CSS."""
    if "hidden" in attrs or str(attrs.get("aria-hidden")).strip().lower() == "true":
        return True
    style = re.sub(r"/\*.*?\*/", "", attrs.get("style") or "", flags=re.S)
    for declaration in style.lower().split(";"):
        key, _, value = declaration.partition(":")
        value = re.sub(r"!\s*important\s*$", "", value).strip()
        key = key.strip()
        if ((key == "display" and value == "none")
                or (key == "visibility" and value in ("hidden", "collapse"))
                or (key == "content-visibility" and value == "hidden")
                or (key == "opacity" and re.fullmatch(r"[+-]?(?:0+|0*\.0+)%?", value))):
            return True
    return False


class PublicPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.text, self.title, self.items = [], [], []
        self.login_form = False
        self.script = self.has_base = self.limited = self.closed_html = False
        self.chars = 0
        self.refresh = False

    def handle_starttag(self, tag, attrs):
        if len(self.stack) >= 64 or len(self.items) >= 512:
            self.limited = True
            return
        attrs = dict(attrs)
        if tag == "meta" and str(attrs.get("http-equiv")).lower() == "refresh":
            self.refresh = True
        if tag == "base":
            self.has_base = True
        hidden = (bool(self.stack and self.stack[-1][1]) or tag in
                  {"script", "style", "template", "iframe", "svg", "select", "button", "textarea", "object"}
                  or explicitly_hidden(attrs))
        if tag == "input" and not hidden and str(attrs.get("type")).lower() == "password":
            self.login_form = True
        if tag in VOID:
            return
        if tag == "script" and not (self.stack and self.stack[-1][1]):
            self.script = True
        label = None
        if not hidden and (tag == "a" or tag in HEADINGS) and any(t == "body" for t, _, _ in self.stack):
            label = []
            self.items.append((tag, attrs.get("href"), label))
        self.stack.append((tag, hidden, label))

    def handle_endtag(self, tag):
        if tag == "html":
            self.closed_html = True
        for i in reversed(range(len(self.stack))):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        if self.limited or not self.stack or self.stack[-1][1]:
            return
        self.chars += len(data) + 1
        if self.chars > 128000:
            self.limited = True
            return
        if self.stack[-1][0] == "title":
            self.title.append(data)
        elif any(t == "body" for t, _, _ in self.stack):
            self.text.append(data)
            for _, _, label in reversed(self.stack):
                if label is not None:
                    label.append(data)


def page_kind(index, title, text, script):
    combined = title + " " + text
    if base._COOKIE_CHALLENGE.search(combined):
        return "COOKIE_CHALLENGE"
    if re.search(r"access denied|forbidden|request blocked|captcha|verify you are human|"
                 r"دسترسی.{0,60}(?:ممنوع|مسدود|محدود|ندارید|وجود ندارد|غیرمجاز)", combined):
        return "ACCESS_RESTRICTION"
    if re.search(r"\b(?:login|sign in)\b|ورود به سامانه", title) or re.search(
            r"login required|authentication required|please (?:log|sign) in|ورود الزامی|وارد شوید", combined):
        return "AUTH_REQUIRED"
    if re.search(r"just a moment|request rejected|کد امنیتی را وارد", combined):
        return "ACCESS_RESTRICTION"
    if re.search(r"page not found|\bhttp [45]\d\d\b|"
                 r"صفحه[ٔی]? (?:ی )?(?:(?:مورد ?نظر|درخواستی) )?(?:(?:یافت|پیدا) نشد|وجود ندارد)|"
                 r"(?:کد )?خطا(?:ی)?\s*[:\-]?\s*[45]\d\d\b", combined):
        return "UNKNOWN_HTML"
    if re.search(r"service unavailable|bad gateway|internal server error|maintenance|temporarily unavailable|در حال (?:تعمیر|به روز رسانی|بروزرسانی)", combined):
        return "MAINTENANCE"
    if re.search(r"enable javascript|javascript (?:is )?required|جاوا ?اسکریپت.{0,32}فعال", combined) or (
            script and len(text) < 24):
        return "JAVASCRIPT_DEPENDENT"
    if not title or not text or re.search(r"\b(?:[45]\d\d|error|not found|blocked|denied)\b|خطا", title):
        return "UNKNOWN_HTML"
    if index == 4:
        if base.source_title(title, base.RESOURCES[index][2]):
            return "PUBLIC_API_DOCUMENTATION"
        if re.search(r"swagger|openapi|redoc|api documentation|مستندات", combined):
            return "GENERIC_DOCUMENTATION"
        return "UNKNOWN_HTML"
    if index == 5 and title == "پایگاه خبری بازار سرمایه ایران":
        return "EXPECTED_HTML"
    if index != 7 and base.source_title(title, base.RESOURCES[index][2]):
        return "EXPECTED_HTML"
    return "UNEXPECTED_HTML"


def analyze_html(index, body, row):
    page = PublicPage()
    page.feed(body.decode("utf-8-sig"))
    page.close()
    title, text = (normalize(" ".join(parts)) for parts in (page.title, page.text))
    row.update(title=safe_text(title), visible_content=bool(text), references=references(text),
               document=page_kind(index, title, text, page.script), topics=topics(text))
    if page.refresh:
        row["reasons"].append("META_REFRESH")
    if not title:
        row["reasons"].append("NO_TITLE")
    if page.script:
        row["script_present"] = True
    if page.login_form and row["document"] not in RESTRICTED:
        row["document"] = "AUTH_REQUIRED"
    if not page.closed_html:
        row["reasons"].append("INCOMPLETE_HTML")
    if index == 4 and row["document"] not in RESTRICTED:
        row["documentation_topics"] = [k for k, pattern in DOC_TOPICS.items() if re.search(pattern, text)]
    if index == 7:
        row["reasons"].append("HTML_INSTEAD_OF_PDF")
    if page.limited:
        row["reasons"].append("PARSE_LIMIT")
    if title and not row["title"]:
        row["reasons"].append("TITLE_FILTERED")
    if row["document"] in RESTRICTED or row["document"] == "UNKNOWN_HTML":
        row["references"] = []
        row["documentation_topics"] = []
        row["topics"] = []
        return
    origin = base.RESOURCES[index][1]
    links = {}
    for tag, href, parts in page.items:
        label = normalize(" ".join(parts))
        hints = topics(label)
        if not hints:
            if tag == "a":
                row["unrelated_links"] += 1
            continue
        if tag in HEADINGS:
            heading = safe_text(label)
            if heading and len(row["headings"]) < MAX_HEADINGS:
                row["headings"].append(heading)
            continue
        if page.has_base and not (href or "").startswith("https://"):
            counts = row["rejected_links"]
            counts["BASE_RELATIVE"] = counts.get("BASE_RELATIVE", 0) + 1
            continue
        url = public_link(origin, href, row["rejected_links"])
        if url:
            links.setdefault(url, set()).update(hints)
        else:
            shape = rejected_path_shape(origin, href)
            shapes = row["rejected_path_shapes"]
            if shape in shapes or len(shapes) < 8:
                shapes[shape] = shapes.get(shape, 0) + 1
    candidates = []
    for url, hints in links.items():
        category = next(name for name in TOPICS if name in hints)
        candidates.append(dict(url=url, external=urlsplit(url).hostname != urlsplit(origin).hostname,
                               category=category))
    candidates.sort(key=lambda x: (list(TOPICS).index(x["category"]), x["external"], x["url"]))
    row.update(links=candidates[:MAX_LINKS], link_count=len(candidates),
               options_links=sum(x["category"] == "OPTIONS_NOTICE_CANDIDATE" for x in candidates))


def digest(row, body, complete):
    row.update(bytes_read=len(body), sha256=sha256(body).hexdigest(),
               hash_complete=complete, truncated=not complete)


def inspect(index, response, row):
    status = response.status
    if type(status) is not int or not 100 <= status <= 599:
        raise ValueError
    mime = response.headers.get_content_type().lower()
    row.update(http_status=status, content_type=mime if mime in (
        *base.HTML, "application/pdf", "application/json", "text/plain", "application/octet-stream") else "other")
    if status != 200:
        if status in (401, 403, 429):
            row["document"] = "ACCESS_RESTRICTION"
        if status == 206:
            row["truncated"] = True
        row["reasons"].append("REDIRECT" if 300 <= status < 400 else "HTTP_ERROR")
        return
    lengths = response.headers.get_all("Content-Length", [])
    transfer = response.headers.get_all("Transfer-Encoding", [])
    if (transfer and (lengths or [v.lower() for v in transfer] != ["chunked"])) or (
            lengths and (len(lengths) != 1 or not re.fullmatch("[0-9]{1,12}", lengths[0]))):
        raise ValueError
    size = int(lengths[0]) if lengths else None
    try:
        body = response.read(base.LIMIT + 1)
    except IncompleteRead as err:
        digest(row, err.partial[:base.LIMIT], False)
        row["reasons"].append("INCOMPLETE_READ")
        return
    large = max(size or 0, len(body)) > base.LIMIT
    complete = (bool(body) and not large and (size is None or size == len(body))
                and "Content-Range" not in response.headers)
    digest(row, body, complete)
    if not complete:
        row["reasons"].append("CONTENT_TOO_LARGE" if large else "EMPTY_OR_INCOMPLETE")
        return
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        row["reasons"].append("UNSUPPORTED_ENCODING")
    elif mime in base.HTML:
        analyze_html(index, body, row)
    elif mime == "application/pdf" and base.plausible_pdf(body):
        row["document"] = "PLAUSIBLE_PDF"
        if index != 7:
            row["reasons"].append("UNEXPECTED_PDF")
    else:
        row["reasons"].append("UNKNOWN_FORMAT")


def probe(index):
    name, url, _ = base.RESOURCES[index]
    now = datetime.now(timezone.utc)
    start = time.monotonic()
    row = dict(**FLAGS, source=name, utc=now.isoformat(), tehran=None, tls="NOT_ESTABLISHED",
               http_status=None, content_type=None, bytes_read=0, truncated=None, sha256=None,
               hash_complete=False, title="", headings=[], visible_content=False, document="UNKNOWN",
               script_present=False, rejected_links={}, rejected_path_shapes={}, unrelated_links=0,
               links=[], link_count=0, options_links=0, topics=[], references=[], documentation_topics=[], reasons=[])
    try:
        with base.deadline():
            row["tehran"] = now.astimezone(ZoneInfo("Asia/Tehran")).isoformat()
            target = urlsplit(url)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            with closing(HTTPSConnection(target.hostname, timeout=10 if index == 1 else base.SOCKET_SECONDS, context=context)) as conn:
                conn.connect()
                row["tls"] = "VALIDATED"
                conn.request("GET", target.path + ("?" + target.query if target.query else ""))
                with conn.getresponse() as response:
                    inspect(index, response, row)
    except socket.gaierror:
        row["reasons"].append("DNS_ERROR")
    except TimeoutError:
        row["reasons"].append("TIMEOUT")
    except ssl.SSLError:
        if row["tls"] != "VALIDATED":
            row["tls"] = "FAILED"
        row["reasons"].append("TLS_ERROR")
    except Exception:
        row["reasons"].append("READ_OR_PARSE_ERROR")
    row["manual_review"] = bool(row["reasons"]) or row["document"] not in RECOGNIZED
    row["reasons"].append(row["document"])
    row["classification"] = next(iter(row["topics"]), "GENERAL_INFORMATION" if row["visible_content"] else "UNKNOWN")
    row["duration_ms"] = round((time.monotonic() - start) * 1000)
    return row


def compare(a, b):
    if not all(r["hash_complete"] and r["sha256"] and r["bytes_read"] for r in (a, b)):
        return "INCONCLUSIVE"
    return "SAME_COMPLETE_CONTENT" if a["sha256"] == b["sha256"] else "DIFFERENT_COMPLETE_CONTENT"


def report():
    start = time.monotonic()
    rows = [probe(i) for i in range(len(base.RESOURCES))]
    restricted = sum(r["document"] in RESTRICTED for r in rows)
    known = sum(not r["manual_review"] for r in rows)
    return dict(**FLAGS, results=rows, checked=len(rows),
                transport_success=sum(r["http_status"] == 200 for r in rows),
                recognizable=known, inconclusive=len(rows) - known - restricted, restricted=restricted,
                javascript=sum(r["document"] == "JAVASCRIPT_DEPENDENT" for r in rows),
                relevant_links=sum(r["link_count"] for r in rows),
                options_candidates=sum(r["options_links"] or int("OPTIONS_NOTICE_CANDIDATE" in r["topics"])
                                       for r in rows),
                calendar_comparison=compare(*rows[-2:]), elapsed_seconds=round(time.monotonic() - start, 3))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="calendar_source_analysis.py", allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--check", action="store_true")
    parser.add_argument("--json", action="store_true")
    argv = sys.argv[1:] if argv is None else argv
    if len(set(argv)) != len(argv):
        parser.error("duplicate arguments")
    args = parser.parse_args(argv)
    if not args.check:
        if args.json:
            parser.error("--json requires --check")
        print("پیش‌نمایش آفلاین بررسی عنوان، پیوندها و هش اسناد عمومی")
        for name, url, _ in base.RESOURCES:
            print(name, url)
        return
    data = report()
    if args.json:
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode()) >= MAX_OUTPUT:
            encoded = json.dumps(dict(**FLAGS, error="OUTPUT_LIMIT"))
        print(encoded)
        return
    for r in data["results"]:
        print(r["source"], r["http_status"], r["document"], r["title"], "پیوند", r["link_count"],
              "نیازمند بررسی" if r["manual_review"] else "")
    print("بررسی {checked} | پاسخ ۲۰۰ {transport_success} | شناخته‌شده {recognizable} | نامشخص {inconclusive} | "
          "محدود {restricted} | جاوااسکریپت {javascript}\nپیوند {relevant_links} | نامزد اختیار {options_candidates} | "
          "تقویم {calendar_comparison} | {elapsed_seconds} ثانیه".format(**data))
    print("صرفاً پژوهشی، بدون تأیید منبع یا مجوز معامله")


if __name__ == "__main__":
    main()
