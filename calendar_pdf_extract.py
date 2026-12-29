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
RANGE = re.compile(CLOCK + r"\s*(?:الی|تا|الى)\s*\(?\s*" + CLOCK)
WEEKDAYS = re.compile(r"شنبه\s+تا\s+چهارشنبه")
SYMBOL_ROW = re.compile(r"^(.{1,64})\s+نماد معاملاتی دارایی پایه\s*$")
PERIOD_ROW = re.compile(r"^" + DATE_PATTERN + r"\s*(?:لغایت|تا)\s*" + DATE_PATTERN
                        + r"\s+دوره معاملاتی\s*$")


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
              "classification": "UNRECOGNIZED_OR_NOT_RELEVANT", "reasons": []}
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
    for page_number, lines in enumerate(pages, start=1):
        symbols, periods = set(), set()
        for line_number, line in enumerate(lines):
            if len(line) > 1024:
                continue
            match = SYMBOL_ROW.fullmatch(line)
            if match:
                symbol = match[1].strip()
                try:
                    symbol = evidence.normalized_identifier(symbol, evidence.SYMBOL, "INVALID_SYMBOL")
                except evidence.ReviewError:
                    pass
                else:
                    symbols.add(symbol)
            match = PERIOD_ROW.fullmatch(line)
            if (match and all(jalali_shape(d) for d in match.groups()) and match[1] <= match[2]):
                periods.add(match.groups())
            if ROWS.search(line):
                ranges = []
                for h1, m1, h2, m2 in RANGE.findall(line):
                    start, end = f"{int(h1):02d}:{m1}", f"{int(h2):02d}:{m2}"
                    if start < end:
                        ranges.append(start + "-" + end)
                # Additional numeric times mean the single range is ambiguous.
                clocks = re.findall(CLOCK, line)
                seconds = bool(re.search(r"\d{1,2}:\d{2}:\d{2}", line))
                clean = len(ranges) == 1 and len(clocks) == 2 and not seconds
                result["hours_rows"].append({"page": page_number, "phase_hint": "trading_hours",
                                             "_context": " ".join(lines[max(0, line_number-8):line_number])[:4096],
                                             "ranges": ranges[:8] if clean else [],
                                             "ambiguous": not clean,
                                             "weekdays_hint": "SATURDAY_TO_WEDNESDAY" if WEEKDAYS.search(line) else None,
                                             "holiday_exception_text": bool(re.search(r"به جز تعطیلات رسمی", line))})
        if len(symbols) == 1 and len(periods) == 1:
            start, end = next(iter(periods))
            result["series_candidates"].append({"page": page_number,
                                                 "underlying_symbol": next(iter(symbols)),
                                                 "start_jalali": start, "expiry_jalali": end})
        elif symbols or periods:
            result["reasons"].append("UNPAIRED_OR_AMBIGUOUS_SERIES_ROW")
    if len(result["hours_rows"]) > 16 or len(result["series_candidates"]) > MAX_PAGES:
        raise evidence.ReviewError("CLUE_LIMIT")
    series = result["series_candidates"]
    hours = result["hours_rows"]
    symbols = {s["underlying_symbol"] for s in series}
    for hours_row in hours:
        context = hours_row.pop("_context")
        category_match = ((scope == ["fund"] and "صندوق" in context)
                          or (scope == ["stock"] and "سهام" in context))
        hours_row["scope_heading_match"] = bool(
            len(symbols) == 1 and series and hours_row["page"] >= max(s["page"] for s in series)
            and "قراردادهای اختیار معامله" in context and category_match
            and re.search(r"(?<!\w)" + re.escape(next(iter(symbols))) + r"(?!\w)", context))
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
