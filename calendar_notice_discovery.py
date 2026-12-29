"""One-shot discovery of public calendar notice links on two exchange homepages.

Only links actually present in those pages are candidates. Archive routes are
reported for review, not followed. Optional download is limited to relevant
IFB attachments on the observed public endpoint. Research only.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from html.parser import HTMLParser
from http.client import HTTPSConnection, IncompleteRead
import json
import os
from pathlib import Path
import re
import socket
import ssl
import time
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import calendar_evidence_review as evidence
import calendar_notice_review as notices
import calendar_source_analysis as analysis
import calendar_source_check as base


HOME = (("tse", 0, "https://www.tse.ir/"), ("ifb", 1, "https://www.ifb.ir/"))
ATTACHMENT = "/GetFiles/GetAnnouncmentFile.aspx"
MAX_LINKS = 32
MAX_DOWNLOADS = 6
MAX_HTML = 1024 * 1024
MAX_ANCHORS = 2048
MAX_NODES = 30000
MAX_TEXT = 256000
ARCHIVE_LABEL = re.compile(r"آرشیو|بایگانی|(?:همه|تمام|کلیه|فهرست|لیست) (?:اطلاعیه|اخبار)|"
                           r"اطلاعیه ها|\b(?:archive|all notices|all announcements)\b")
# Unknown paths are not returned or followed, even if the label sounds relevant.
ARCHIVE_PART = re.compile(
    r"(?:(?:all|market|public|trading|exchange|list|archive|news|notice|notices|"
    r"announcement|announcements|announcment|announcments|report|reports|fa|en|"
    r"details?|index){1,5})(?:\.(?:aspx|html?))?", re.I)
STRONG = frozenset({"OPTIONS_NOTICE_CANDIDATE", "TRADING_HOURS_CANDIDATE",
                    "HOLIDAY_CANDIDATE", "SUSPENSION_CANDIDATE",
                    "REOPENING_CANDIDATE", "AMENDMENT_CANDIDATE",
                    "DERIVATIVES_CANDIDATE"})
HIDDEN = {"script", "style", "template", "iframe", "svg", "select", "button",
          "textarea", "object", "noscript"}


class DiscoveryPage(HTMLParser):
    """Bounded static visible-label parser. No raw markup leaves the process."""
    def __init__(self):
        super().__init__()
        self.stack, self.anchors, self.title, self.text = [], [], [], []
        self.nodes = self.chars = 0
        self.limited = self.closed_html = self.refresh = self.has_base = False
        self.login_form = self.script = False

    def handle_starttag(self, tag, attrs):
        if self.limited:
            return
        self.nodes += 1
        if self.nodes > MAX_NODES or len(self.stack) >= 96:
            self.limited = True
            return
        if len(attrs) != len(dict(attrs)):
            self.limited = True
            return
        attrs = dict(attrs)
        inherited = bool(self.stack and self.stack[-1][1])
        hidden = inherited or tag in HIDDEN or analysis.explicitly_hidden(attrs)
        if tag == "meta" and str(attrs.get("http-equiv")).lower() == "refresh":
            self.refresh = True
        if tag == "base":
            self.has_base = True
        if tag == "input" and not hidden and str(attrs.get("type")).lower() == "password":
            self.login_form = True
        if tag == "script" and not inherited:
            self.script = True
        if tag in analysis.VOID:
            return
        anchor = None
        if tag == "a" and not hidden and any(t == "body" for t, _, _ in self.stack):
            if any(a is not None for _, _, a in self.stack):
                self.limited = True
                return
            anchor = (attrs.get("href"), [])
        self.stack.append((tag, hidden, anchor))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in analysis.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.limited:
            return
        if tag == "html":
            self.closed_html = True
        for index in reversed(range(len(self.stack))):
            if self.stack[index][0] == tag:
                removed = self.stack[index:]
                if any(anchor is not None for _, _, anchor in removed[1:]):
                    self.limited = True
                    return
                anchor = removed[0][2]
                if anchor is not None:
                    if len(self.anchors) >= MAX_ANCHORS:
                        self.limited = True
                        return
                    self.anchors.append(anchor)
                del self.stack[index:]
                break

    def handle_data(self, data):
        if self.limited or not self.stack or self.stack[-1][1]:
            return
        self.chars += len(data) + 1
        if self.chars > MAX_TEXT:
            self.limited = True
            return
        if self.stack[-1][0] == "title":
            self.title.append(data)
        elif any(t == "body" for t, _, _ in self.stack):
            self.text.append(data)
            for _, _, anchor in reversed(self.stack):
                if anchor is not None:
                    anchor[1].append(data)
                    break


def observed_url(origin, href):
    """Recognize only explicit same-exchange attachment or archive routes."""
    if (type(href) is not str or not 1 <= len(href) <= 512 or not href.isascii()
            or re.search(r"[\s\\%@;\x00-\x1f\x7f]", href) or href.startswith("#")):
        return None
    try:
        raw = urlsplit(href)
        if any(part in (".", "..") for part in raw.path.split("/")):
            return None
        url = urlsplit(urljoin(origin, href))
    except ValueError:
        return None
    site = urlsplit(origin).hostname
    if (url.scheme != "https" or url.netloc not in {site, site.removeprefix("www.")}
            or url.fragment):
        return None
    if site == "www.ifb.ir" and url.path == ATTACHMENT:
        match = re.fullmatch(r"file=([1-9][0-9]{0,7})", url.query)
        if match:
            return ("attachment", url.geturl(), int(match[1]))
        return None
    parts = url.path.strip("/").split("/")
    if (url.query or not 1 <= len(parts) <= 4 or any(not ARCHIVE_PART.fullmatch(x) for x in parts)
            or not any(re.search(r"notice|announc|archive|news", x, re.I) for x in parts)):
        return None
    return ("archive", url.geturl(), None)


def discover_html(index, origin, body, row):
    page = DiscoveryPage()
    page.feed(body.decode("utf-8-sig"))
    page.close()
    title, text = (analysis.normalize(" ".join(parts)) for parts in (page.title, page.text))
    row["document"] = analysis.page_kind(index, title, text, page.script)
    row["script_present"] = page.script
    if page.login_form:
        row["document"] = "AUTH_REQUIRED"
    if page.refresh:
        row["reasons"].append("META_REFRESH")
    if page.limited or not page.closed_html:
        row["reasons"].append("PARSE_INCOMPLETE_OR_LIMITED")
    if (page.refresh or page.limited or not page.closed_html
            or row["document"] != "EXPECTED_HTML"):
        return
    found = {}
    for href, parts in page.anchors:
        label = analysis.normalize(" ".join(parts))
        # References are taken ONLY from the label of this individual link.
        topics, refs = analysis.topics(label), analysis.references(label)
        archive = bool(ARCHIVE_LABEL.search(label))
        if not topics and not refs and not archive:
            continue
        if page.has_base and not (href or "").startswith("https://"):
            row["filtered_relevant_links"] += 1
            continue
        parsed = observed_url(origin, href)
        if parsed is None:
            row["filtered_relevant_links"] += 1
            continue
        kind, url, number = parsed
        if kind == "archive" and not (archive or "MARKET_NOTICE_CANDIDATE" in topics):
            continue
        key = (kind, number if number is not None else url)
        if key not in found:
            found[key] = {"kind": kind, "url": url, "notice_file_id": number,
                          "topics": set(), "label_references": set()}
        found[key]["topics"].update(topics)
        found[key]["label_references"].update(refs)
    items = list(found.values())
    for item in items:
        item["topics"] = sorted(item["topics"])
        item["label_references"] = sorted(item["label_references"])
        item["download_candidate"] = item["kind"] == "attachment" and (
            bool(STRONG.intersection(item["topics"])) or bool(item["label_references"]))
    items.sort(key=lambda i: (not i["download_candidate"], -len(i["label_references"]),
                              i["kind"] != "archive", i["url"]))
    row["link_count"] = len(items)
    row["links"] = items[:MAX_LINKS]
    if len(items) > MAX_LINKS:
        row["reasons"].append("OUTPUT_LINK_LIMIT")


def read_html(response, row, index, url):
    status = response.status
    if type(status) is not int or not 100 <= status <= 599:
        raise ValueError
    mime = response.headers.get_content_type().lower()
    row.update(http_status=status, content_type=mime if mime in base.HTML else "other")
    if status != 200:
        row["reasons"].append("REDIRECT" if 300 <= status < 400 else f"HTTP_{status}")
        return
    lengths = response.headers.get_all("Content-Length", [])
    transfer = response.headers.get_all("Transfer-Encoding", [])
    if (transfer and (lengths or [x.lower() for x in transfer] != ["chunked"])) or (
            lengths and (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,12}", lengths[0]))):
        row["reasons"].append("INVALID_FRAMING")
        return
    size = int(lengths[0]) if lengths else None
    if size is not None and size > MAX_HTML:
        row["truncated"] = True
        row["reasons"].append("CONTENT_TOO_LARGE")
        return
    try:
        body = response.read(MAX_HTML + 1)
    except IncompleteRead as exc:
        analysis.digest(row, exc.partial[:MAX_HTML], False)
        row["reasons"].append("INCOMPLETE_READ")
        return
    complete = (bool(body) and len(body) <= MAX_HTML and (size is None or size == len(body))
                and "Content-Range" not in response.headers)
    analysis.digest(row, body, complete)
    if not complete or mime not in base.HTML or response.headers.get("Content-Encoding", "identity").lower() != "identity":
        row["reasons"].append("INCOMPLETE_OR_UNSUPPORTED_HTML")
        return
    discover_html(index, url, body, row)


def fetch(url, row, inspect):
    """Only fixed homepages or the exact public attachment endpoint are requested."""
    allowed = {u for _, _, u in HOME}
    parsed = observed_url(HOME[1][2], url)
    if url not in allowed and (parsed is None or parsed[0] != "attachment" or parsed[1] != url):
        raise evidence.ReviewError("DESTINATION_NOT_ALLOWED")
    started = time.monotonic()
    now = datetime.now(timezone.utc)
    row.update(utc=now.isoformat(), tehran=now.astimezone(ZoneInfo("Asia/Tehran")).isoformat(),
               tls="NOT_ESTABLISHED", http_status=None, content_type=None, bytes_read=0,
               sha256=None, hash_complete=False, truncated=None, document="UNKNOWN", reasons=[])
    try:
        target = urlsplit(url)
        with base.deadline():
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            with closing(HTTPSConnection(target.hostname, timeout=10, context=context)) as conn:
                conn.connect()
                row["tls"] = "VALIDATED"
                conn.request("GET", target.path + ("?" + target.query if target.query else ""))
                with conn.getresponse() as response:
                    inspect(response, row)
    except socket.gaierror:
        row["reasons"].append("DNS_ERROR")
    except TimeoutError:
        row["reasons"].append("TIMEOUT")
    except ssl.SSLError:
        if row["tls"] != "VALIDATED":
            row["tls"] = "FAILED"
        row["reasons"].append("TLS_ERROR")
    except Exception:
        row["reasons"].append("FETCH_OR_PARSE_ERROR")
    row["duration_ms"] = round((time.monotonic() - started) * 1000)
    return row


def prior_hashes(path):
    if path is None:
        return None
    data = evidence.load_packet(path)
    if (type(data) is not dict or type(data.get("attachments")) is not list
            or any(data.get(k) is not False for k in analysis.FLAGS)):
        raise evidence.ReviewError("INVALID_BASELINE")
    hashes = {}
    if len(data["attachments"]) > 128:
        raise evidence.ReviewError("INVALID_BASELINE")
    for row in data["attachments"]:
        if (type(row) is not dict or type(row.get("notice_file_id")) is not int
                or any(row.get(k) is not False for k in analysis.FLAGS)):
            raise evidence.ReviewError("INVALID_BASELINE")
        number = row["notice_file_id"]
        if not 1 <= number <= 99999999 or number in hashes:
            raise evidence.ReviewError("INVALID_BASELINE")
        if (row.get("tls") == "VALIDATED" and row.get("http_status") == 200
                and row.get("hash_complete") is True and row.get("truncated") is False
                and row.get("artifact") == f"notice-{number}.pdf"
                and type(row.get("sha256")) is str and evidence.HASH.fullmatch(row["sha256"])):
            hashes[number] = row["sha256"]
        else:
            hashes[number] = None
    return hashes


def compare_artifact(row, baseline):
    if row["artifact"] is None or row["hash_complete"] is not True:
        return "INCONCLUSIVE"
    if baseline is None:
        return "NO_BASELINE"
    number = row["notice_file_id"]
    if number not in baseline:
        return "NEW_TO_BASELINE"
    if baseline[number] is None:
        return "INCONCLUSIVE_BASELINE"
    return "UNCHANGED_BYTES" if baseline[number] == row["sha256"] else "CHANGED_BYTES_REVIEW_REQUIRED"


def report(directory=None, baseline=None):
    started = time.monotonic()
    pages, attachments = [], []
    for name, index, url in HOME:
        row = dict(**analysis.FLAGS, origin=name, url=url, links=[], link_count=0,
                   filtered_relevant_links=0, script_present=False, manual_review=True)
        pages.append(fetch(url, row, lambda response, row: read_html(response, row, index, url)))
    candidates = [i for row in pages if row["tls"] == "VALIDATED" and row["http_status"] == 200
                  and row["hash_complete"] is True and row["document"] == "EXPECTED_HTML"
                  and not set(row["reasons"]) - {"OUTPUT_LINK_LIMIT"}
                  for i in row["links"] if i["download_candidate"]]
    if directory is not None:
        for item in candidates[:MAX_DOWNLOADS]:
            number, url = item["notice_file_id"], item["url"]
            row = dict(**analysis.FLAGS, notice_file_id=number, url=url, title="", script_present=False,
                       artifact=None, references=[], topics=[], scope_hints=[], time_points=[],
                       time_ranges=[], manual_review=True)
            row = fetch(url, row, lambda response, current: notices.inspect(response, current, directory))
            row["comparison"] = compare_artifact(row, baseline)
            attachments.append(row)
    return {**analysis.FLAGS, "homepage_checks": pages, "attachments": attachments,
            "download_candidates": len(candidates), "attempted_downloads": len(attachments),
            "saved_pdfs": sum(row["artifact"] is not None for row in attachments),
            "archive_routes_are_review_only": True, "absence_is_not_deletion": True,
            "manual_review": True, "elapsed_seconds": round(time.monotonic()-started, 3)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--check", action="store_true")
    parser.add_argument("--download", action="store_true", help="save at most six observed IFB PDFs")
    parser.add_argument("--previous", type=Path, help="optional previous research JSON for hash comparison")
    args = parser.parse_args(argv)
    if (args.download and not args.check) or (args.previous and not args.download):
        parser.error("--download requires --check; --previous requires --download")
    if not args.check:
        print("پیش‌نمایش آفلاین: فقط دو صفحه، بدون دنبال‌کردن مسیر آرشیو")
        for _, _, url in HOME:
            print(url)
        return 0
    try:
        baseline = prior_hashes(args.previous)
    except evidence.ReviewError:
        print(json.dumps({**analysis.FLAGS, "status": "INVALID_BASELINE", "manual_review": True}))
        return 2
    previous_umask = os.umask(0o077)
    try:
        directory = Path(notices.EVIDENCE_DIR) if args.download else None
        if directory is not None:
            try:
                directory.mkdir(mode=0o700, exist_ok=False)
            except OSError:
                print(json.dumps({**analysis.FLAGS, "status": "EVIDENCE_DIRECTORY_UNAVAILABLE",
                                  "manual_review": True}))
                return 2
        print(json.dumps(report(directory, baseline), ensure_ascii=False, separators=(",", ":")))
    finally:
        os.umask(previous_umask)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
