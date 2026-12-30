"""Research-only extraction of bounded PDF notice clues on an offline Linux host.

Verifies saved bytes against the transport report. A narrow, layout-dependent
IFB template yields Jalali-date/hour/symbol clues, never calendar sessions.
Poppler is optional; no tool installation, network, or PDF upload is performed.
"""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import resource
import subprocess
import tempfile
import unicodedata

import calendar_evidence_review as evidence
import calendar_notice_discovery as discovery
import calendar_notice_review as notices
import calendar_source_analysis as analysis


MAX_FILES = 12
MAX_PAGES = 20
MAX_TEXT = 512 * 1024
TOOL_TIMEOUT = 12
PDFINFO = "/usr/bin/pdfinfo"
PDFTOTEXT = "/usr/bin/pdftotext"
DATE_PATTERN = r"(14[0-9]{2}/(?:0[1-9]|1[0-2])/(?:0[1-9]|[12][0-9]|3[01]))"
NOTICE_PATTERNS = (
    r"^شماره\s*[:：]?\s*(\d{4,7})\s*/\s*(الف|ن)\s*/\s*(\d{2})\s*$",
    r"^شماره\s*/\s*(\d{4,7})\s*:\s*(الف|ن)\s*(\d{2})\s*/\s*$",
)
LAUNCH = re.compile(r"آغاز دوره معاملاتی قراردادهای اختیار معامله")
CHANGE = re.compile(r"اصلاحیه|ابطال|لغو (?:اطلاعیه|معاملات)|تغییر زمان ?بندی|تغییر ساعت|"
                    r"توقف معاملات|بازگشایی|تعلیق")
ROWS = re.compile(r"روز و ساعات معاملاتی")
CLOCK = notices.CLOCK
# Match the entire normalized hours row. Poppler can emit either orientation of
# paired parentheses around the holiday clause (sometimes including the end
# clock); no other parenthesis or body/section text is accepted.
RANGE = re.compile(r"(?:شنبه\s+تا\s+چهارشنبه\s+)?"
                   + CLOCK + r"\s*(?:الی|تا|الى)\s*([()])?\s*"
                   + CLOCK + r"\s*([()])?\s*(به جز تعطیلات رسمی)?\s*([()])?"
                   r"\s*روز و ساعات معاملاتی")
WEEKDAYS = re.compile(r"شنبه\s+تا\s+چهارشنبه")
SYMBOL_ROW = re.compile(r"^(.{1,64})\s+نماد معاملاتی دارایی پایه\s*$")
PERIOD_ROW = re.compile(r"^" + DATE_PATTERN + r"\s*(?:لغایت|تا)\s*" + DATE_PATTERN
                        + r"\s+دوره معاملاتی\s*$")
SYMBOL_LABEL = "نماد معاملاتی دارایی پایه"
PERIOD_LABEL = "دوره معاملاتی"
FUND_NAME_ROW = re.compile(r"^(.{1,192})\s+نام صندوق(?: سرمایه گذاری)?$")
ISSUER_ROW = re.compile(r"^(.{1,96})\s+نام شرکت\s*$")
PERSIAN_NAME = re.compile(r"[\u0621-\u063a\u0641-\u064a\u067e\u0686\u0698"
                          r"\u06a9\u06af\u06cc]+(?: [\u0621-\u063a\u0641-\u064a"
                          r"\u067e\u0686\u0698\u06a9\u06af\u06cc]+){1,11}")
JALALI_MONTHS = ("فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
                 "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند")
# Only recognizable detail rows of this table may separate its heading from
# the hours row. Unknown rows/sections require manual review, not proximity
# based attribution. This intentionally does not interpret their values.
TABLE_DETAIL = re.compile(
    r"(?:[0-9]{1,12}(?:[٬,][0-9]{3})*(?:\s+(?:سهم|واحد))?\s+"
    r"(?:اندازه قرارداد|اندازه هر قرارداد)(?:\s*(?:\(\s*(?:سهم|واحد)\s*\)|\)\s*(?:سهم|واحد)\s*\())?|"
    r"(?:اروپایی|آمریکایی)\s+(?:سبک اعمال|نوع اعمال)|"
    r"(?:خرید|فروش|خرید و فروش)\s+نوع اختیار معامله)")
FUND_LAUNCH_PREFIX = re.compile(
    r"^اطلاعیه آغاز دوره معاملاتی قراردادهای اختیار معامله خرید و فروش "
    r"واحدهای (?:سرمایه گذاری )?صندوق(?:\s+|$)")
FUND_TABLE_PREFIX = re.compile(
    r"^سایر مشخصات (?:نمادهای )?قراردادهای اختیار معامله "
    r"(?:خرید و فروش )?(?:واحدهای (?:سرمایه گذاری )?)?صندوق\s+")
FUND_TABLE_SUFFIX = re.compile(
    r"\s*به شرح جدول (?:زیر|ذیل)\s+(?:می ?باشد|است)\s*[:：]?\s*$")
# The normalizer removes format controls: recognize both spaced and joined
# stock-company markers rather than treating a joined marker as fund text.
FUND_MIXED_SCOPE = re.compile(r"صندوق|سهام\s*شرکت|(?<!\w)و?سهام(?!\w)")
FUND_EXPIRY_MARKER = re.compile(r"سر\s*رسید")


def normalize_line(line):
    text = unicodedata.normalize("NFKC", line).translate(evidence.IDENTIFIER_TRANSLATION)
    text = "".join(c for c in text if unicodedata.category(c) != "Cf")
    text = text.replace("معامالتی", "معاملاتی").replace("معامالت", "معاملات")
    text = text.replace("اطالعیه", "اطلاعیه").replace("اطالعات", "اطلاعات")
    text = text.replace("تعطیالت", "تعطیلات").replace("سرمایهگذاری", "سرمایه گذاری")
    text = " ".join(text.split())
    return re.sub(r"(?<=\d) ?: ?(?=\d)", ":", text)


def jalali_shape(value):
    """Check only month/day shape. No leap-year or Gregorian conversion claim."""
    if not re.fullmatch(DATE_PATTERN, value):
        return False
    _, month, day = map(int, value.split("/"))
    return day <= (31 if month <= 6 else 30)


def header(first):
    rows = first[:8]
    ids = set()
    dates = set()
    for line in rows:
        for pattern in NOTICE_PATTERNS:
            match = re.fullmatch(pattern, line)
            if match:
                ids.add("/".join(match.groups()))
        match = re.fullmatch(r"تاریخ\s*:?\s*" + DATE_PATTERN + r"\s*:?", line)
        if match and jalali_shape(match[1]):
            dates.add(match[1])
    return (next(iter(ids)) if len(ids) == 1 else None,
            next(iter(dates)) if len(dates) == 1 else None)


def page_rows(text, count):
    if type(count) is not int or not 1 <= count <= MAX_PAGES:
        raise evidence.ReviewError("INVALID_PAGE_COUNT")
    if not text or "\x00" in text:
        raise evidence.ReviewError("UNUSABLE_TEXT")
    # Poppler emits a form-feed after each rendered page, including empty pages.
    pages = text.split("\f")
    if pages and not pages[-1].strip():
        pages.pop()
    if len(pages) != count:
        raise evidence.ReviewError("PAGE_COUNT_MISMATCH")
    return [[value for line in p.splitlines() if (value := normalize_line(line))]
            for p in pages]


def single_range(line):
    """Only one exact row grammar, with no unmatched or extra parentheses."""
    match = RANGE.fullmatch(line)
    if not match or "\ufffd" in line:
        return []
    h1, m1, before_end, h2, m2, before_holiday, holiday, after_holiday = match.groups()
    if before_end or before_holiday or after_holiday:
        opening = before_end or before_holiday
        if (not holiday or not opening or (before_end and before_holiday)
                or after_holiday != (")" if opening == "(" else "(")):
            return []
    start, end = f"{int(h1):02d}:{m1}", f"{int(h2):02d}:{m2}"
    return [start + "-" + end] if start < end else []


def expiry_label(expiry):
    year, month, _ = expiry.split("/")
    return JALALI_MONTHS[int(month)-1] + r"\s+ماه\s+سال\s+" + year + r"(?!\d)"


def stock_title_pair(first, issuer, symbol, expiry):
    """Bind the exact company name and symbol only in the launch title."""
    company = re.escape(issuer)
    ticker = re.escape(symbol)
    pair = r"(?:\(\s*" + ticker + r"\s*\)|\)\s*" + ticker + r"\s*\()"
    pattern = re.compile(r"^اطلاعیه آغاز دوره معاملاتی قراردادهای اختیار معامله "
                         r"خرید و فروش سهام شرکت\s+" + company + r"\s*" + pair
                         + r"\s+در سررسید\s+" + expiry_label(expiry) + r"\s*$")
    starts = [i for i in range(min(len(first), 8))
              if first[i].startswith("اطلاعیه آغاز دوره معاملاتی")]
    return len(starts) == 1 and any(pattern.fullmatch(" ".join(first[starts[0]:starts[0]+n]))
                                    for n in range(1, 4))


def table_heading(lines):
    """Bind the immediately preceding known table, never an intervening section."""
    indices = [i for i, line in enumerate(lines) if line.startswith("سایر مشخصات")]
    if len(indices) != 1:
        return None
    index = indices[0]
    heading = lines[index]
    if (len(heading) > 1024 or "\ufffd" in heading
            or any(len(line) > 256 or not TABLE_DETAIL.fullmatch(line)
                   for line in lines[index+1:])):
        return None
    return heading


def stock_hours_heading(heading, issuer, symbol, expiry):
    """An explicit symbol must not bypass exact issuer and expiry binding."""
    ticker = re.escape(symbol)
    symbol_field = r"(?:\s+(?P<symbol>" + ticker + r"|\(\s*" + ticker + r"\s*\)|\)\s*" + ticker + r"\s*\())?"
    pattern = re.compile(r"^سایر مشخصات نمادهای قراردادهای اختیار معامله "
                         r"خرید و فروش سهام شرکت\s+" + re.escape(issuer)
                         + symbol_field + r"\s+در سررسید\s+" + expiry_label(expiry)
                         + r"\s*به شرح جدول (?:زیر|ذیل)\s+(?:می ?باشد|است)\s*[:：]?\s*$")
    match = pattern.fullmatch(heading)
    if match:
        return "SYMBOL_IN_HEADING" if match["symbol"] else "EXACT_ISSUER_TITLE_AND_TABLE"
    return None


def fund_expiry_matches(label, series):
    """If the title limits expiry months, require exact month/year coverage."""
    months = "(?:" + "|".join(JALALI_MONTHS) + ")"
    grouped = re.fullmatch(r"(" + months + r"(?:\s+ماه)?(?:\s+و\s+" + months
                           + r"(?:\s+ماه)?)*)\s+ماه\s+سال\s+(14[0-9]{2})", label)
    if grouped:
        pairs = [(grouped[2], str(JALALI_MONTHS.index(month) + 1).zfill(2))
                 for month in re.findall(months, grouped[1])]
    else:
        pairs = []
        for part in label.split(" و "):
            match = re.fullmatch(r"(" + months + r")\s+ماه\s+سال\s+(14[0-9]{2})", part)
            if not match:
                return False
            pairs.append((match[2], str(JALALI_MONTHS.index(match[1]) + 1).zfill(2)))
    expected = [tuple(row["expiry_jalali"].split("/")[:2]) for row in series]
    return (len(set(pairs)) == len(pairs) == len(expected)
            and set(pairs) == set(expected))


def fund_name_field(body, symbol, require_ticker=True):
    """Parse a bounded name and an optional, non-overridable ticker."""
    if FUND_MIXED_SCOPE.search(body) or "\ufffd" in body:
        return None
    # A parenthetical field in this narrow template is an explicit ticker,
    # not an ignorable word. Accept exactly one consistently oriented pair.
    match = re.fullmatch(r"([^()]+?)(?:\s*(?:\(\s*([^()]+?)\s*\)|"
                         r"\)\s*([^()]+?)\s*\())?", body)
    if not match:
        return None
    name = match[1].strip()
    declared = match[2] if match[2] is not None else match[3]
    words = name.split()
    if (not 1 <= len(words) <= 16 or len(name) > 192
            or any(not evidence.SYMBOL.fullmatch(word) for word in words)):
        return None
    if declared is not None:
        return (name, True) if declared.strip() == symbol else None
    if require_ticker and symbol not in words:
        return None
    return name, False


def fund_scope_body(body, symbol, series, allow_empty=False):
    """Return exact name and explicit-ticker presence, or reject the scope."""
    if not body:
        return ("", False) if allow_empty else None
    if FUND_MIXED_SCOPE.search(body) or "\ufffd" in body:
        return None
    if FUND_EXPIRY_MARKER.search(body):
        limited = re.fullmatch(r"(.+?)\s+در سر\s*رسید(?:\s*های)?\s+(.+)", body)
        if not limited or not fund_expiry_matches(limited[2], series):
            return None
        body = limited[1]
    return fund_name_field(body, symbol)


def fund_launch_scope(first, symbol, series):
    """Read the whole bounded launch title, never just a matching prefix."""
    starts = [i for i, line in enumerate(first)
              if line.startswith("اطلاعیه آغاز دوره معاملاتی")]
    if len(starts) != 1 or starts[0] >= 8:
        return None
    title = []
    for line in first[starts[0]:]:
        if title and (line.endswith((SYMBOL_LABEL, PERIOD_LABEL, "نام صندوق",
                                     "نام صندوق سرمایه گذاری"))
                      or line.startswith(("به اطلاع", "به اطالع", "به آگاهی"))):
            break
        if len(title) == 3:
            return None
        title.append(line)
    joined = " ".join(title)
    intro = FUND_LAUNCH_PREFIX.match(joined)
    if not intro or len(joined) > 1024:
        return None
    return fund_scope_body(joined[intro.end():], symbol, series, allow_empty=True)


def fund_hours_heading(heading, symbol, series, first, fund_names):
    """Bind the title, table identity and expiry; never override a contradiction."""
    intro = FUND_TABLE_PREFIX.match(heading)
    if not intro:
        return False
    name = FUND_TABLE_SUFFIX.sub("", heading[intro.end():])
    table = fund_scope_body(name, symbol, series)
    launch = fund_launch_scope(first, symbol, series)
    if table is None or launch is None:
        return False
    # When a name row is actually present it cannot contradict either title.
    # The label is optional; no missing issuer name is invented.
    for raw in fund_names:
        name_row = fund_name_field(raw.removeprefix("صندوق "), symbol, require_ticker=False)
        if name_row is None or name_row[0] != table[0]:
            return False
    # If both locations name the fund, exact normalized names must agree.
    # A generic launch title is supported only with a bare exact symbol or an
    # explicitly matching ticker in the dedicated table heading.
    return table[0] == launch[0] if launch[0] else table[0] == symbol or table[1]


def extract_clues(text, count):
    pages = page_rows(text, count)
    first = pages[0]
    notice_id, published_on = header(first)
    intro = " ".join(first[:10])
    launch = bool(LAUNCH.search(intro))
    change = bool(CHANGE.search(intro))
    scope = []
    if launch and re.search(r"واحدهای سرمایه گذاری صندوق|واحدهای صندوق", intro):
        scope.append("fund")
    if launch and re.search(r"اختیار معامله.{0,64}سهام شرکت|دارایی پایه مبتنی بر سهام", intro):
        scope.append("stock")
    result = {"notice_id_candidate": notice_id, "published_on_jalali_candidate": published_on,
              "header_page": 1 if notice_id or published_on else None,
              "category_hints": scope, "launch_candidate": launch,
              "change_candidate": change, "series_candidates": [], "hours_rows": [],
              "classification": "UNRECOGNIZED_OR_NOT_RELEVANT", "reasons": [],
              "lossy_text_pages": [{"page": i, "replacement_count": n}
                                   for i, lines in enumerate(pages, 1)
                                   if (n := sum(line.count("\ufffd") for line in lines))]}
    lossy = "\ufffd" in text
    if lossy:
        result["reasons"].append("LOSSY_TEXT_REVIEW_REQUIRED")
    if not any(pages):
        result["classification"] = "NO_EXTRACTABLE_TEXT"
        return result
    if not launch and not change:
        if lossy:
            result["classification"] = "LOSSY_TEXT_REQUIRES_REVIEW"
        return result
    issuer_bindings = []
    fund_names = []
    for page_number, lines in enumerate(pages, start=1):
        symbols, periods, issuer_rows = [], [], []
        malformed = False
        for line_number, line in enumerate(lines):
            if scope == ["fund"] and "نام صندوق" in line:
                match = FUND_NAME_ROW.fullmatch(line)
                if match:
                    fund_names.append(match[1].strip())
                else:
                    result["reasons"].append("MALFORMED_FUND_NAME_ROW")
            if line.endswith("نام شرکت"):
                match = ISSUER_ROW.fullmatch(line)
                name = match[1].strip() if match else None
                issuer_rows.append(name if name and PERSIAN_NAME.fullmatch(name) else None)
            # Recognize the label even if the value is malformed or too long.
            # A bad/duplicate row must not disappear behind a valid row.
            if SYMBOL_LABEL in line:
                match = SYMBOL_ROW.fullmatch(line)
                if not match:
                    malformed = True
                else:
                    try:
                        symbol = evidence.normalized_identifier(match[1].strip(), evidence.SYMBOL, "INVALID_SYMBOL")
                    except evidence.ReviewError:
                        malformed = True
                    else:
                        symbols.append(symbol)
            # A row-shaped occurrence that cannot be parsed is ambiguous.
            # Ordinary explanatory prose in real notices also contains the
            # words "trading period"; it is not an additional table row.
            launch_title_line = (page_number == 1 and line.count(PERIOD_LABEL) == 1
                                 and line.startswith("اطلاعیه آغاز دوره معاملاتی"))
            if (PERIOD_LABEL in line and not launch_title_line
                    and (line.startswith(PERIOD_LABEL) or line.endswith(PERIOD_LABEL)
                         or re.match(r"^(?:[0-9]{4}[/.-]|\?+|نامشخص(?:\s|$)|نامعلوم(?:\s|$))", line))):
                match = PERIOD_ROW.fullmatch(line)
                if match and all(jalali_shape(d) for d in match.groups()) and match[1] <= match[2]:
                    periods.append(match.groups())
                else:
                    malformed = True
            if len(line) > 1024:
                continue
            if ROWS.search(line):
                ranges = single_range(line)
                clean = bool(ranges)
                result["hours_rows"].append({"page": page_number, "phase_hint": "trading_hours",
                                             "_context_lines": lines[max(0, line_number-8):line_number],
                                             "ranges": ranges,
                                             "ambiguous": not clean,
                                             "lossy_row": "\ufffd" in line,
                                             "weekdays_hint": "SATURDAY_TO_WEDNESDAY" if WEEKDAYS.search(line) else None,
                                             "holiday_exception_text": bool(re.search(r"به جز تعطیلات رسمی", line))})
        if malformed:
            result["reasons"].append("MALFORMED_SERIES_ROW")
        if not malformed and len(symbols) == 1 and len(periods) == 1:
            start, end = periods[0]
            result["series_candidates"].append({"page": page_number,
                                                 "underlying_symbol": symbols[0],
                                                 "start_jalali": start, "expiry_jalali": end})
            if (scope == ["stock"] and len(issuer_rows) == 1 and issuer_rows[0]
                    and stock_title_pair(first, issuer_rows[0], symbols[0], end)):
                issuer_bindings.append(issuer_rows[0])
        elif malformed or symbols or periods:
            result["reasons"].append("UNPAIRED_OR_AMBIGUOUS_SERIES_ROW")
    if len(result["hours_rows"]) > 16 or len(result["series_candidates"]) > MAX_PAGES:
        raise evidence.ReviewError("CLUE_LIMIT")
    series = result["series_candidates"]
    hours = result["hours_rows"]
    symbols = {s["underlying_symbol"] for s in series}
    for hours_row in hours:
        context_lines = hours_row.pop("_context_lines")
        context = " ".join(context_lines)
        eligible = (len(symbols) == 1 and series and hours_row["page"] >= max(s["page"] for s in series)
            and len(context) <= 4096 and "\ufffd" not in context and not hours_row["lossy_row"]
            and not hours_row["ambiguous"]
            and "UNPAIRED_OR_AMBIGUOUS_SERIES_ROW" not in result["reasons"]
            and "MALFORMED_FUND_NAME_ROW" not in result["reasons"])
        basis = None
        heading = table_heading(context_lines) if eligible else None
        if heading and scope == ["fund"] and fund_hours_heading(heading, next(iter(symbols)), series, first,
                                                                fund_names):
            basis = "SYMBOL_IN_HEADING"
        elif heading and scope == ["stock"] and len(series) == 1 and len(issuer_bindings) == 1:
            basis = stock_hours_heading(heading, issuer_bindings[0], series[0]["underlying_symbol"],
                                        series[0]["expiry_jalali"])
        hours_row["scope_heading_match"] = bool(basis)
        hours_row["scope_heading_basis"] = basis
    if change:
        result["classification"] = "CHANGE_CANDIDATE_REQUIRES_REVIEW"
    elif (launch and notice_id and published_on and len(scope) == 1 and series
          and len({s["underlying_symbol"] for s in series}) == 1
          and len({(s["start_jalali"], s["expiry_jalali"]) for s in series}) == len(series)
          and len(hours) == 1 and not hours[0]["ambiguous"]
          and hours[0]["weekdays_hint"] and hours[0]["holiday_exception_text"]
          and hours[0]["scope_heading_match"] and not result["reasons"]):
        result["classification"] = "REGULAR_RULE_CANDIDATE"
    else:
        result["classification"] = "PARTIAL_OR_AMBIGUOUS_CLUES"
    return result


def limit_child():
    """Limit ordinary parser resources; this is not an OS security sandbox."""
    resource.setrlimit(resource.RLIMIT_CPU, (8, 8))
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_TEXT + 1,) * 2)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def run_tool(command, body, directory):
    # No shell, no user-controlled argument, no inherited environment.
    with tempfile.TemporaryFile(dir=directory) as out:
        try:
            completed = subprocess.run(command, input=body, stdout=out, stderr=subprocess.DEVNULL,
                                       timeout=TOOL_TIMEOUT, cwd=directory, check=False,
                                       env={"PATH": "/usr/bin", "LANG": "C.UTF-8", "HOME": str(directory)},
                                       preexec_fn=limit_child)
        except (OSError, subprocess.SubprocessError) as exc:
            raise evidence.ReviewError("PDF_TOOL_FAILED_OR_TIMED_OUT") from exc
        if completed.returncode != 0:
            raise evidence.ReviewError("PDF_TOOL_FAILED_OR_LIMITED")
        out.seek(0)
        data = out.read(MAX_TEXT + 1)
        if len(data) > MAX_TEXT:
            raise evidence.ReviewError("EXTRACTED_TEXT_TOO_LARGE")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise evidence.ReviewError("UNUSABLE_TEXT_ENCODING") from exc


def tools_available():
    return all(Path(path).is_file() and os.access(path, os.X_OK) for path in (PDFINFO, PDFTOTEXT))


def extract_pdf(body):
    if not tools_available():
        raise evidence.ReviewError("PDF_TOOLS_MISSING")
    with tempfile.TemporaryDirectory(prefix="options-pdf-") as directory:
        info = run_tool([PDFINFO, "-"], body, Path(directory))
        count = re.findall(r"^Pages:\s*([0-9]{1,6})\s*$", info, re.M)
        encrypted = re.findall(r"^Encrypted:\s*(\w+)", info, re.M)
        if len(count) != 1 or not 1 <= int(count[0]) <= MAX_PAGES or encrypted != ["no"]:
            raise evidence.ReviewError("PDF_PAGE_COUNT_OR_ENCRYPTION_UNSUPPORTED")
        count = int(count[0])
        text = run_tool([PDFTOTEXT, "-layout", "-enc", "UTF-8", "-", "-"], body, Path(directory))
    return count, extract_clues(text, count)


def artifact_rows(report):
    if (type(report) is not dict or type(report.get("attachments")) is not list
            or any(report.get(k) is not False for k in analysis.FLAGS)
            or len(report["attachments"]) > MAX_FILES):
        raise evidence.ReviewError("INVALID_TRANSPORT_REPORT")
    seen, seen_artifacts, result = set(), set(), []
    for row in report["attachments"]:
        if type(row) is not dict or any(row.get(k) is not False for k in analysis.FLAGS):
            raise evidence.ReviewError("INVALID_TRANSPORT_ROW")
        number = row.get("notice_file_id")
        if type(number) is not int or not 1 <= number <= 99999999 or number in seen:
            raise evidence.ReviewError("INVALID_ATTACHMENT_ID")
        seen.add(number)
        artifact = row.get("artifact")
        if artifact is None:
            continue
        if artifact != f"notice-{number}.pdf" or artifact in seen_artifacts:
            raise evidence.ReviewError("INVALID_ARTIFACT_NAME")
        seen_artifacts.add(artifact)
        url = row.get("url")
        parsed = discovery.observed_url(discovery.HOME[1][2], url)
        if parsed is None or parsed != ("attachment", url, number):
            raise evidence.ReviewError("INVALID_ARTIFACT_SOURCE")
        if (row.get("tls") != "VALIDATED" or type(row.get("http_status")) is not int
                or row["http_status"] != 200
                or row.get("content_type") not in ("application/pdf", "application/octet-stream")
                or row.get("document") not in ("PLAUSIBLE_PDF", "PDF_FORMAT_REQUIRES_REVIEW")
                or row.get("hash_complete") is not True or row.get("truncated") is not False
                or type(row.get("bytes_read")) is not int
                or not 1 <= row["bytes_read"] <= evidence.MAX_ARTIFACT
                or type(row.get("sha256")) is not str or not evidence.HASH.fullmatch(row["sha256"])):
            raise evidence.ReviewError("INCOMPLETE_TRANSPORT_EVIDENCE")
        result.append(row)
    return result


def process(report, directory):
    rows = artifact_rows(report)
    results = []
    for source in rows:
        row = dict(**analysis.FLAGS, notice_file_id=source["notice_file_id"],
                   document_sha256=source["sha256"], artifact_status="NOT_CHECKED", page_count=None,
                   clues=None, classification="UNKNOWN", reasons=[], manual_review=True)
        try:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                body = evidence.bounded_read(source["artifact"], evidence.MAX_ARTIFACT, dir_fd=fd)
            finally:
                os.close(fd)
            if len(body) != source["bytes_read"] or sha256(body).hexdigest() != source["sha256"]:
                row["artifact_status"] = "HASH_OR_SIZE_MISMATCH"
            else:
                row["artifact_status"] = "HASH_MATCH"
                if not notices.PDF_HEADER.match(body):
                    row["reasons"].append("PDF_HEADER_MISMATCH")
                else:
                    count, clues = extract_pdf(body)
                    row.update(page_count=count, clues=clues, classification=clues["classification"])
        except (OSError, evidence.ReviewError) as exc:
            row["reasons"].append(str(exc) if isinstance(exc, evidence.ReviewError) else "ARTIFACT_UNREADABLE")
        results.append(row)
    return {**analysis.FLAGS, "results": results, "checked": len(results),
            "hash_matches": sum(r["artifact_status"] == "HASH_MATCH" for r in results),
            "parsed": sum(r["clues"] is not None for r in results),
            "regular_rule_candidates": sum(r["classification"] == "REGULAR_RULE_CANDIDATE" for r in results),
            "manual_review": True}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = process(evidence.load_packet(args.report), args.evidence_dir)
    except evidence.ReviewError:
        print(json.dumps({**analysis.FLAGS, "status": "INVALID_INPUT", "manual_review": True}))
        return 2
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
