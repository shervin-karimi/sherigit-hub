"""Synthetic public documents only. No transport allowed."""

from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from hashlib import sha256
from http.client import IncompleteRead
from io import StringIO
import json
from pathlib import Path
import ssl
import unittest
from unittest.mock import MagicMock, patch

import calendar_source_analysis as app
from test_calendar_source_check import html, pdf


def anchor(href, label="اختیار معامله"):
    return f'<a href="{href}">{label}</a>'


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        for name in ("socket.socket", "socket.getaddrinfo", "socket.create_connection"):
            guard = patch(name, side_effect=AssertionError)
            mock = guard.start()
            self.addCleanup(guard.stop)
            self.addCleanup(mock.assert_not_called)
        transport = patch.object(app, "HTTPSConnection")
        self.factory = transport.start()
        self.addCleanup(transport.stop)
        self.conn = self.factory.return_value
        self.response = MagicMock(status=200)
        self.response.headers = Message()
        self.response.headers["Content-Type"] = "text/html"
        self.conn.getresponse.return_value.__enter__.return_value = self.response
        self.response.read.return_value = html("بورس تهران", "متن عمومی")

    def cli(self, *args):
        buf = StringIO()
        with redirect_stdout(buf), redirect_stderr(StringIO()):
            app.main(args)
        return buf.getvalue()

    def page(self, text="متن عمومی", title="بورس تهران", index=0):
        self.response.read.return_value = html(title, text)
        return app.probe(index)

    def test_default(self):
        self.assertIn("آفلاین", self.cli())
        self.factory.assert_not_called()

    def test_dry(self):
        self.assertEqual(self.cli("--dry-run").count("https://"), 8)
        self.factory.assert_not_called()

    def test_explicit_mode(self):
        for args in (("--ch",), ("--check", "--dry-run"), ("--json",), ("--check", "https://invalid")):
            with self.assertRaises(SystemExit):
                self.cli(*args)
        self.factory.assert_not_called()

    def test_allowlist_and_tls(self):
        app.report()
        hosts = [call.args[0] for call in self.factory.call_args_list]
        self.assertEqual(hosts, [app.urlsplit(url).hostname for _, url, _ in app.base.RESOURCES])
        for call, (_, url, _) in zip(self.conn.request.call_args_list, app.base.RESOURCES):
            target = app.urlsplit(url)
            self.assertEqual(call.args, ("GET", target.path + ("?" + target.query if target.query else "")))
        context = self.factory.call_args.kwargs["context"]
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    def test_exchange(self):
        row = self.page("<h1>اطلاعیه‌های بازار</h1>")
        self.assertEqual(row["document"], "EXPECTED_HTML")
        self.assertEqual(row["headings"], ["اطلاعیه های بازار"])
        self.assertFalse(row["manual_review"])
        self.assertEqual(row["sha256"], sha256(self.response.read.return_value).hexdigest())

    def test_persian_title(self):
        self.assertEqual(self.page(title="  بورس   تهران ۱۴۰۵ ")["title"], "بورس تهران 1405")

    def test_arabic_variants(self):
        row = self.page("اختيار خريد", "مركز تقويم دانشگاه تهران", 6)
        self.assertEqual(row["title"], "مرکز تقویم دانشگاه تهران")
        self.assertEqual(row["classification"], "OPTIONS_NOTICE_CANDIDATE")

    def test_options_anchor(self):
        link = self.page(anchor("/news/21", "اختیار <b>فروش</b>"))["links"][0]
        self.assertEqual(link["category"], "OPTIONS_NOTICE_CANDIDATE")

    def test_hours(self):
        for text in ("حراج پیوسته", "زمان‌بندی معاملات", "Trading hours", "پیش‌گشایش"):
            self.assertEqual(self.page(text)["classification"], "TRADING_HOURS_CANDIDATE")

    def test_event_types(self):
        for text, kind in (("بازگشایی", "REOPENING"), ("توقف معاملات", "SUSPENSION"),
                           ("تعطیلی", "HOLIDAY"), ("اصلاحیه", "AMENDMENT"), ("پیام ناظر", "MARKET_NOTICE")):
            self.assertEqual(self.page(text)["classification"], kind + "_CANDIDATE")

    def test_dates(self):
        self.assertEqual(self.page("۱۴۰۵/۰۹/۲۳ و 1405/10/08")["references"], list(app.REFERENCES[1:]))

    def test_notice(self):
        self.assertEqual(self.page("١٢١٥٣ / الف / ۰۵")["references"], ["12153/الف/05"])

    def test_dedup_and_priority(self):
        row = self.page(anchor("news/1", "اطلاعیه") + anchor("/news/1#one") + anchor("/news/2", "تعطیلی"))
        self.assertEqual(row["link_count"], 2)
        self.assertEqual(row["options_links"], 1)
        self.assertTrue(row["links"][0]["url"].endswith("/1"))

    def test_relative(self):
        link = self.page(anchor("../news/details/123"))["links"][0]
        self.assertEqual(link["url"], "https://www.tse.ir/news/details/123")
        self.assertFalse(link["external"])

    def test_unsafe(self):
        for url in ("javascript:void(0)", "http://www.tse.ir/news", "file:///news", "data:text/html,test",
                    "https://user:pass@www.tse.ir/news", "//127.0.0.1/news", "/private/token"):
            self.assertFalse(self.page(anchor(url))["links"])

    def test_rejected_shape(self):
        origin = "https://www.tse.ir/"
        self.assertEqual(app.rejected_path_shape(origin, "/fa/privateName/1234?token=SECRET"),
                         "/fa/{other}/{number}?{query}")
        self.assertEqual(app.rejected_path_shape(origin, "/%.../اختیار"),
                         "/{encoded}/{unicode}")
        self.assertEqual(app.rejected_path_shape(origin, "//elsewhere.invalid/news"),
                         "OTHER_HOST_OR_SCHEME")

    def test_rejected_shapes_are_sanitized(self):
        row = self.page(anchor("/privateName/news?token=SECRET"))
        self.assertFalse(row["links"])
        serialized = str(row)
        self.assertIn("/{other}/news?{query}", serialized)
        self.assertNotIn("privateName", serialized)
        self.assertNotIn("SECRET", serialized)

    def test_query(self):
        for q in ("token=abc", "id=1&amp;sig=abc", "session=abc", "id=09121234567"):
            self.assertFalse(self.page(anchor("/news?" + q))["links"])
        self.assertTrue(self.page(anchor("/news?id=12"))["links"])

    def test_external(self):
        link = self.page(anchor("https://www.ifb.ir/GetFiles/GetAnnouncmentFile.aspx?file=17"))["links"][0]
        self.assertTrue(link["external"])

    def test_base_tag(self):
        self.assertFalse(self.page('<base href="https://invalid/">' + anchor("news"))["links"])

    def test_js(self):
        row = self.page('<div id="root"></div><script>hiddenData()</script>')
        self.assertEqual(row["document"], "JAVASCRIPT_DEPENDENT")
        self.assertFalse(row["visible_content"])

    def test_block(self):
        self.assertEqual(self.page("دسترسی شما مسدود است")["document"], "ACCESS_RESTRICTION")

    def test_cookie(self):
        self.assertEqual(self.page("درخواست فعال‌سازی کوکی")["document"], "COOKIE_CHALLENGE")

    def test_cookie_notice(self):
        self.assertEqual(self.page("این سایت از کوکی استفاده می‌کند. اطلاعیه فعالان بازار")["document"],
                         "EXPECTED_HTML")

    def test_maintenance(self):
        self.assertEqual(self.page("Under maintenance")["document"], "MAINTENANCE")

    def test_wrong_identity(self):
        row = self.page(title="فرابورس")
        self.assertEqual(row["document"], "UNEXPECTED_HTML")
        self.assertTrue(row["manual_review"])

    def test_pdf(self):
        self.response.read.return_value = pdf()
        self.response.headers.replace_header("Content-Type", "application/pdf")
        self.assertEqual(app.probe(7)["document"], "PLAUSIBLE_PDF")

    def test_html_for_pdf(self):
        row = self.page(title="مرکز تقویم", index=7)
        self.assertIn("HTML_INSTEAD_OF_PDF", row["reasons"])
        self.assertTrue(row["manual_review"])

    def test_same(self):
        self.assertEqual(app.compare(app.probe(6), app.probe(7)), "SAME_COMPLETE_CONTENT")

    def test_equal_size(self):
        a, b = self.page("one", index=6), self.page("two", index=7)
        self.assertEqual(a["bytes_read"], b["bytes_read"])
        self.assertEqual(app.compare(a, b), "DIFFERENT_COMPLETE_CONTENT")

    def test_truncated(self):
        self.response.headers["Content-Length"] = "5000"
        a = app.probe(6)
        self.assertTrue(a["truncated"])
        self.assertEqual(app.compare(a, a), "INCONCLUSIVE")

    def test_incomplete_chunk(self):
        self.response.read.side_effect = IncompleteRead(b"partial")
        row = app.probe(7)
        self.assertEqual(row["sha256"], sha256(b"partial").hexdigest())
        self.assertFalse(row["hash_complete"])

    def test_malformed(self):
        self.response.read.return_value = b"<html><title>TSE</title><body>open"
        self.assertTrue(app.probe(0)["manual_review"])

    def test_oversize(self):
        self.response.read.return_value = b"x" * (app.base.LIMIT + 1)
        row = app.probe(7)
        self.assertTrue(row["truncated"])
        self.response.read.assert_called_once_with(app.base.LIMIT + 1)
        self.assertIn("CONTENT_TOO_LARGE", row["reasons"])

    def test_isolation(self):
        self.conn.connect.side_effect = [OSError("private"), *([None] * 7)]
        data = app.report()
        self.assertEqual(data["transport_success"], 7)
        self.assertEqual(data["checked"], 8)
        self.assertNotIn("private", str(data))

    def test_json(self):
        result = json.loads(self.cli("--check", "--json"))
        self.assertEqual(result["checked"], 8)
        self.assertEqual(result["calendar_comparison"], "SAME_COMPLETE_CONTENT")
        self.assertIn("تهران", result["results"][0]["source"])

    def test_redaction(self):
        self.response.headers["Set-Cookie"] = "SECRET"
        text = "<h1>اطلاعیه SECRET</h1> /home/private " + anchor("/news?token=SECRET")
        row = self.page(text, "بورس تهران SECRET user@example.org")
        for value in ("secret", "/home", "example.org"):
            self.assertNotIn(value, str(row).lower())

    def test_invisible_subtrees(self):
        for style in ("opacity:0", "OPACITY: 0.00 !important;", "opacity: .0%", "opacity:0/**/;",
                      "visibility:collapse", "content-visibility: hidden", "display: none !important"):
            with self.subTest(style=style):
                row = self.page(f'<div style="{style}"><h2>تعطیلی</h2>' + anchor("/news/21")
                                + '<input type="password">۱۴۰۵/۱۰/۰۸</div>خبر')
                self.assertEqual(row["document"], "EXPECTED_HTML")
                self.assertFalse(row["topics"] or row["links"] or row["references"] or row["headings"])

    def test_nonzero_opacity_is_visible(self):
        for style in ("opacity:0.1", "opacity:0.01%", "--opacity:0", "fill-opacity:0"):
            with self.subTest(style=style):
                self.assertTrue(self.page(f'<div style="{style}">' + anchor("/news/21") + "</div>")["links"])

    def test_missing_page_does_not_export_notice(self):
        row = self.page("صفحه مورد نظر یافت نشد ۱۴۰۵/۱۰/۰۸ " + anchor("/news/21"))
        self.assertTrue(row["manual_review"])
        self.assertFalse(row["topics"] or row["links"] or row["references"])

    def test_error_pattern_does_not_match_notice_year(self):
        self.assertEqual(self.page("اطلاعیه اصلاح خطای سال ۱۴۰۵")["document"], "EXPECTED_HTML")

    def test_hidden(self):
        for attr in ("hidden", 'style="display:none"', 'aria-hidden="true"'):
            row = self.page(f"<div {attr}>" + anchor("/news") + "</div>بازار")
            self.assertFalse(row["links"] or row["topics"])

    def test_limits(self):
        self.response.read.return_value = html("بورس تهران " * 20,
            "".join("<h1>تعلیق</h1>" + anchor(f"/news/{i}") for i in range(600)))
        output = self.cli("--check", "--json")
        self.assertLess(len(output.encode()), app.MAX_OUTPUT)
        row = json.loads(output)["results"][0]
        self.assertLessEqual(len(row["title"]), 96)
        self.assertEqual(len(row["links"]), 6)
        self.assertEqual(len(row["headings"]), 4)
        self.assertIn("PARSE_LIMIT", row["reasons"])

    def test_no_follow(self):
        self.response.read.return_value = html("بورس تهران", anchor("/news/42"))
        self.cli("--check")
        self.assertEqual(self.conn.request.call_count, 8)
        self.assertNotIn("/news/42", str(self.conn.request.call_args_list))

    def test_redirect(self):
        self.response.status = 302
        self.response.headers["Location"] = "https://invalid/secret"
        row = app.probe(0)
        self.assertNotIn("secret", str(row))
        self.conn.request.assert_called_once()
        self.response.read.assert_not_called()

    def test_flags(self):
        self.response.status = 403
        result = app.report()
        self.assertEqual(result["restricted"], 8)
        for row in [result] + result["results"]:
            for key in ("execution_eligible", "applied", "source_verified"):
                self.assertIs(row[key], False)

    def test_no_writes(self):
        with patch("builtins.open") as file, patch("os.open") as raw, patch.object(Path, "open") as path:
            self.cli("--check")
            for mock in (file, raw, path):
                mock.assert_not_called()

    def test_login_form(self):
        row = self.page('<form><input type="password" value="SECRET"></form>', "TSETMC Docs", 4)
        self.assertEqual(row["document"], "AUTH_REQUIRED")
        self.assertNotIn("SECRET", str(row))

    def test_heading_only_candidate(self):
        self.response.read.return_value = html("بورس تهران", "<h2>اختیار خرید</h2>")
        data = app.report()
        self.assertEqual(data["relevant_links"], 0)
        self.assertGreater(data["options_candidates"], 0)

    def test_empty_and_partial(self):
        self.response.read.return_value = b""
        self.assertEqual(app.compare(app.probe(6), app.probe(7)), "INCONCLUSIVE")
        self.response.status = 206
        self.assertTrue(app.probe(7)["truncated"])

    def test_invalid_framing(self):
        self.response.headers["Content-Length"] = "256"
        self.response.headers["Transfer-Encoding"] = "chunked"
        self.assertFalse(app.probe(0)["hash_complete"])
        self.response.read.assert_not_called()

    def test_duplicate_check(self):
        with self.assertRaises(SystemExit):
            self.cli("--check", "--check")
        self.factory.assert_not_called()

    def test_persian_public_slug(self):
        from urllib.parse import quote
        path = "/news/123/اختیار-معامله"
        row = self.page(anchor(path) + anchor(quote(path)))
        self.assertEqual(row["link_count"], 1)
        self.assertEqual(row["links"][0]["url"], "https://www.tse.ir" + quote(path))

    def test_filtered_paths_do_not_leak(self):
        bad = ["%FF", "%2Fnews", "%00", "%2E%2E", "%252F", "خصوصی", "اختیار-09121111111",
               "اختیار?token=SECRET", "اختیار%3Fid=3", "اختیار%5Cخبر"]
        row = self.page("".join(anchor("/news/1/" + x) for x in bad))
        self.assertEqual(row["links"], [])
        self.assertEqual(sum(row["rejected_links"].values()), len(bad))
        for x in ("SECRET", "خصوصی", "09121111111"):
            self.assertNotIn(x, str(row))

    def test_generic_options_and_funds(self):
        for text in ("Options", "HTTP OPTIONS", "Investment fund", "صندوق سرمایه‌گذاری",
                     "دارایی پایه", "مشتقه", "derivatives"):
            self.assertNotIn("OPTIONS_NOTICE_CANDIDATE", self.page(text)["topics"])
        for text in ("اختیار معامله", "اختیار خرید", "اختیار فروش", "put options", "option contracts"):
            self.assertIn("OPTIONS_NOTICE_CANDIDATE", self.page(text)["topics"])

    def test_observed_news_title(self):
        title = "پایگاه خبری بازار سرمایه ایران"
        self.assertEqual(self.page(title=title, index=5)["document"], "EXPECTED_HTML")
        self.assertTrue(self.page(title=title, index=0)["manual_review"])
        self.assertTrue(self.page("Access denied", title, 5)["manual_review"])

    def test_public_form_wrapper(self):
        body = '<form><input type="hidden" value="SECRET"><select><option>تعطیلی</option></select>'
        row = self.page(body + anchor("/news/12") + "</form>")
        self.assertEqual(row["options_links"], 1)
        self.assertNotIn("HOLIDAY_CANDIDATE", row["topics"])
        self.assertNotIn("SECRET", str(row))

    def test_calendar_hints(self):
        self.response.read.return_value = b'<html><head><meta http-equiv="refresh" content="0;url=SECRET"></head><body>wait<script></script></body></html>'
        row = app.probe(7)
        self.assertTrue(row["script_present"])
        self.assertIn("NO_TITLE", row["reasons"])
        self.assertIn("META_REFRESH", row["reasons"])
        self.assertIn("HTML_INSTEAD_OF_PDF", row["reasons"])
        self.assertNotIn("SECRET", str(row))
        self.assertEqual(self.conn.request.call_count, 1)

    def test_ifb_only_timeout(self):
        app.report()
        self.assertEqual([x.kwargs["timeout"] for x in self.factory.call_args_list],
                         [6, 10, 6, 6, 6, 6, 6, 6])

    def test_link_diagnostics(self):
        row = self.page('<base href="/">' + anchor("news/1") + anchor("/news", "خانه"))
        self.assertEqual(row["unrelated_links"], 1)
        self.assertEqual(row["rejected_links"], {"BASE_RELATIVE": 1})

    def test_error_body_and_docs_without_financial_context(self):
        self.assertTrue(self.page("HTTP ۵۰۳")["manual_review"])
        row = self.page("Options | Market calendar", "Swagger UI", 4)
        self.assertEqual(row["documentation_topics"], ["MARKET_CALENDAR"])
        self.assertNotIn("OPTIONS_NOTICE_CANDIDATE", row["topics"])

    def test_docs(self):
        text = "Market calendar, trading sessions, supervisor messages, exchange notices, trading schedule, market status, holidays"
        row = self.page(text, "TSETMC API Documentation", 4)
        self.assertEqual(row["document"], "PUBLIC_API_DOCUMENTATION")
        self.assertEqual(len(row["documentation_topics"]), 7)
        self.assertEqual(self.page(text, "Swagger UI", 4)["document"], "GENERIC_DOCUMENTATION")
        self.assertEqual(self.page("Authentication required", "TSETMC Docs", 4)["document"], "AUTH_REQUIRED")


if __name__ == "__main__":
    unittest.main()
