"""Static discovery and bounded transport tests; no actual network."""
from contextlib import redirect_stdout, redirect_stderr
from email.message import Message
from io import StringIO
from pathlib import Path
import json
import os
import ssl
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import calendar_notice_discovery as app
from test_calendar_source_check import html, pdf


def anchor(href, label):
    return f'<a href="{href}">{label}</a>'


def attachment(number):
    return f"{app.ATTACHMENT}?file={number}"


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        for name in ("socket.socket", "socket.getaddrinfo", "socket.create_connection"):
            p = patch(name, side_effect=AssertionError("network forbidden"))
            mock = p.start()
            self.addCleanup(p.stop)
            self.addCleanup(mock.assert_not_called)
        mock = patch.object(app, "HTTPSConnection")
        self.factory = mock.start()
        self.addCleanup(mock.stop)
        self.conn = self.factory.return_value
        self.response = MagicMock(status=200)
        self.response.headers = Message()
        self.response.headers["Content-Type"] = "text/html"
        self.conn.getresponse.return_value.__enter__.return_value = self.response
        self.response.read.return_value = html("فرابورس ایران", anchor(attachment(26213), "اختیار معامله"))
        tmp = tempfile.TemporaryDirectory()
        self.root = Path(tmp.name)
        self.addCleanup(tmp.cleanup)

    def cli(self, *args):
        buf = StringIO()
        with redirect_stdout(buf), redirect_stderr(StringIO()):
            code = app.main(args)
        return code, buf.getvalue()

    def parse(self, body, title="فرابورس ایران", index=1):
        row = dict(document="UNKNOWN", reasons=[], links=[], link_count=0, filtered_relevant_links=0)
        app.discover_html(index, app.HOME[index][2], html(title, body), row)
        return row

    def test_preview_default(self):
        for args in ((), ("--dry-run",)):
            code, out = self.cli(*args)
            self.assertEqual(code, 0)
            self.assertEqual(out.count("https://"), 2)
        self.factory.assert_not_called()

    def test_explicit_download_only(self):
        for args in (("--download",), ("--check", "--dry-run"), ("--check", "--previous", "x"),
                     ("--ch",), ("--check", "https://evil.example/")):
            with self.assertRaises(SystemExit):
                self.cli(*args)
        self.factory.assert_not_called()

    def test_homepage_only(self):
        result = app.report()
        self.assertEqual(result["attempted_downloads"], 0)
        self.assertEqual(self.factory.call_count, 2)
        self.assertEqual([x.args[0] for x in self.factory.call_args_list], ["www.tse.ir", "www.ifb.ir"])
        for call in self.factory.call_args_list:
            context = call.kwargs["context"]
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        for call in self.conn.request.call_args_list:
            self.assertEqual(call.args, ("GET", "/"))
        for row in [result, *result["homepage_checks"]]:
            for key, val in app.analysis.FLAGS.items():
                self.assertIs(row[key], val)

    def test_observed_only(self):
        r = self.parse(anchor(attachment(26213), "اختیار معامله")
                       + anchor(attachment(26212), "اطلاعیه")
                       + "12153/الف/05")
        self.assertEqual(r["link_count"], 2)
        self.assertTrue(r["links"][0]["download_candidate"])
        self.assertEqual(r["links"][0]["notice_file_id"], 26213)
        self.assertEqual(r["links"][0]["label_references"], [])
        self.assertFalse(r["links"][1]["download_candidate"])

    def test_exact_reference_in_link_label(self):
        r = self.parse(anchor(attachment(100), "اطلاعیه ۱۲۱۵۳ / الف / ۰۵"))
        self.assertEqual(r["links"][0]["label_references"], ["12153/الف/05"])
        self.assertTrue(r["links"][0]["download_candidate"])

    def test_archive_candidates_not_downloads(self):
        r = self.parse(anchor("/MarketAnnouncements.aspx", "آرشیو اطلاعیه ها")
                       + anchor("/AllAnnouncments.aspx", "همه اطلاعیه ها"))
        self.assertEqual(r["link_count"], 2)
        self.assertTrue(all(x["kind"] == "archive" and not x["download_candidate"] for x in r["links"]))

    def test_tse_attachment_not_guessed(self):
        r = self.parse(anchor(attachment(26213), "اختیار معامله"), "بورس تهران", 0)
        self.assertEqual(r["link_count"], 0)

    def test_unknown_paths_redacted(self):
        r = self.parse(anchor("/secret-folder/abc", "همه اطلاعیه ها")
                       + anchor("/MarketAnnouncements.aspx?token=SECRET", "آرشیو"))
        self.assertEqual(r["filtered_relevant_links"], 2)
        self.assertNotIn("SECRET", str(r))
        self.assertNotIn("secret-folder", str(r))

    def test_filtered_public_archive_route_is_review_only(self):
        href = "/Market/All-Messages.aspx?page=2&amp;typeid=1"
        r = self.parse(anchor(href, "آرشیو اطلاعیه ها")
                       + anchor(attachment(26213), "اختیار معامله"))
        self.assertEqual(r["link_count"], 1)
        self.assertEqual(r["links"][0]["notice_file_id"], 26213)
        self.assertEqual(r["filtered_relevant_links"], 1)
        item = r["filtered_link_diagnostics"][0]
        self.assertEqual(item["review_only_url"],
                         "https://www.ifb.ir/Market/All-Messages.aspx?page=2&typeid=1")
        self.assertEqual(item["path_shape"], "/market/all-messages.aspx?{query}")
        self.assertEqual(item["reason"], "QUERY_FILTERED")
        self.assertTrue(item["archive_label"])
        self.assertTrue(item["manual_review"])
        self.assertEqual(item["count"], 1)

    def test_diagnostics_never_export_unrecognized_components_or_labels(self):
        links = (
            ("/private/SUPERSECRET?token=SECRET1", "آرشیو PRIVATE_LABEL"),
            ("/Market/All-Messages.aspx?token=SECRET2", "آرشیو"),
            ("https://other.example/News/SECRET3", "آرشیو"),
            ("/News/%53ECRET4", "آرشیو"),
            ("/اخبار/نامخصوصی", "آرشیو"),
            ("/News/List.aspx#SECRET5", "آرشیو"),
            ("/../News/SECRET6", "آرشیو"),
            ("https://user:SECRET7@www.ifb.ir/News", "آرشیو"),
        )
        r = self.parse("".join(anchor(href, label) for href, label in links))
        self.assertEqual(r["filtered_relevant_links"], len(links))
        self.assertEqual(r["link_count"], 0)
        output = json.dumps(r, ensure_ascii=False)
        for value in ("SUPERSECRET", "SECRET1", "SECRET2", "SECRET3", "SECRET4",
                      "SECRET5", "SECRET6", "SECRET7", "PRIVATE_LABEL",
                      "other.example", "نامخصوصی"):
            self.assertNotIn(value, output)
        self.assertTrue(all(item["review_only_url"] is None
                            for item in r["filtered_link_diagnostics"]))
        shapes = {item["path_shape"] for item in r["filtered_link_diagnostics"]}
        self.assertIn("/news/{encoded}", shapes)
        self.assertIn("/{unicode}/{unicode}", shapes)

    def test_review_query_and_attachment_filters_are_not_weakened(self):
        for href in ("/News/List.aspx?page=1&amp;PAGE=2",
                     "/News/List.aspx?type=private",
                     "/News/List.aspx?page=123456789",
                     "/News/List.aspx?page=1&amp;id=2&amp;sectionid=3&amp;typeid=4",
                     attachment(1) + "&amp;token=SECRET",
                     app.ATTACHMENT + "?id=1"):
            with self.subTest(href=href):
                r = self.parse(anchor(href, "آرشیو اطلاعیه ها"))
                self.assertEqual(r["link_count"], 0)
                self.assertEqual(r["filtered_relevant_links"], 1)
                self.assertIsNone(r["filtered_link_diagnostics"][0]["review_only_url"])

    def test_diagnostics_group_counts_and_label_references(self):
        url = "/Market/All-Messages.aspx?page=1"
        r = self.parse(anchor(url, "آرشیو") * 2
                       + anchor(url, "اطلاعیه 12153/الف/05"))
        self.assertEqual(r["filtered_relevant_links"], 3)
        items = r["filtered_link_diagnostics"]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["label_references"], ["12153/الف/05"])
        self.assertEqual(items[0]["count"], 1)
        self.assertEqual(items[1]["label_references"], [])
        self.assertEqual(items[1]["count"], 2)

    def test_diagnostics_output_limit_prioritizes_exact_reference(self):
        body = "".join(anchor(f"/Market/All-Messages.aspx?page={i}", "آرشیو")
                       for i in range(1, 9))
        with patch.object(app, "MAX_FILTERED_GROUPS", 2):
            r = self.parse(body + anchor("/Market/All-Messages.aspx?page=99",
                                         "اطلاعیه 12153/الف/05"))
        self.assertEqual(r["filtered_relevant_links"], 9)
        self.assertTrue(r["filtered_link_diagnostics_truncated"])
        self.assertEqual(len(r["filtered_link_diagnostics"]), 2)
        self.assertEqual(r["filtered_link_diagnostics"][0]["label_references"], ["12153/الف/05"])

    def test_base_relative_diagnostic_never_resolves_against_unknown_base(self):
        href = "/Market/All-Messages.aspx?page=2"
        r = self.parse('<base href="https://other.example/">'
                       + anchor(href, "آرشیو")
                       + anchor("https://www.ifb.ir" + href, "آرشیو"))
        items = r["filtered_link_diagnostics"]
        self.assertEqual(r["filtered_relevant_links"], 2)
        relative = next(item for item in items if item["reason"] == "BASE_RELATIVE")
        self.assertIsNone(relative["review_only_url"])
        self.assertIsNone(relative["path_shape"])
        self.assertNotIn("other.example", str(r))

    def test_review_only_routes_never_trigger_downloads(self):
        body = anchor("/Market/All-Messages.aspx?page=2", "آرشیو معاملات اختیار معامله")
        self.response.read.side_effect = [html("بورس تهران", body),
                                          html("فرابورس ایران", body)]
        r = app.report(self.root)
        self.assertEqual(r["download_candidates"], 0)
        self.assertEqual(r["attempted_downloads"], 0)
        self.assertEqual(self.conn.request.call_count, 2)
        self.assertTrue(all(call.args == ("GET", "/") for call in self.conn.request.call_args_list))
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertTrue(all(row["filtered_link_diagnostics"][0]["review_only_url"]
                            for row in r["homepage_checks"]))

    def test_restricted_page_never_exports_diagnostics(self):
        r = self.parse("دسترسی ممنوع" + anchor("/Market/All-Messages.aspx?page=2", "آرشیو"))
        self.assertEqual(r["filtered_relevant_links"], 0)
        self.assertEqual(r["filtered_link_diagnostics"], [])
        self.assertFalse(r["filtered_link_diagnostics_truncated"])

    def test_reject_unsafe_urls(self):
        for href in (
            "https://evil.example" + attachment(1), "//127.0.0.1" + attachment(1),
            "http://www.ifb.ir" + attachment(1), "https://user:pw@www.ifb.ir" + attachment(1),
            attachment(1) + "&token=secret", attachment(1) + "#part",
            "/../" + attachment(1).lstrip("/"), "/%47etFiles/GetAnnouncmentFile.aspx?file=1",
            attachment(0), attachment(123456789), "https://www.ifb.ir:443" + attachment(1),
            "/GetFiles/GetAnnouncmentFile.aspx?id=1",
        ):
            with self.subTest(href=href):
                self.assertIsNone(app.observed_url(app.HOME[1][2], href))

    def test_no_follow_arbitrary_url(self):
        with self.assertRaises(app.evidence.ReviewError):
            app.fetch("https://www.ifb.ir/MarketAnnouncements.aspx", {}, lambda *_: None)
        self.factory.assert_not_called()

    def test_hide_controls(self):
        r = self.parse('<div style="opacity:0">' + anchor(attachment(10), "اختیار معامله")
                       + '</div><script>' + anchor(attachment(11), "اختیار معامله") + '</script>'
                       + '<div aria-hidden="true">' + anchor(attachment(12), "اطلاعیه") + '</div>'
                       + anchor(attachment(13), "اطلاعیه آغاز دوره معاملاتی قراردادهای اختیار معامله"))
        self.assertEqual([x["notice_file_id"] for x in r["links"]], [13])

    def test_restrictions_fail_closed(self):
        for text, title in (("دسترسی ممنوع", "فرابورس ایران"), ("صفحه مورد نظر یافت نشد", "فرابورس ایران"),
                            ("درخواست فعال‌سازی کوکی", "فرابورس ایران"), ("", "بورس تهران"),
                            ('<meta http-equiv="refresh" content="0">', "فرابورس ایران"),
                            ('<input type="password">', "فرابورس ایران")):
            r = self.parse(text + anchor(attachment(1), "اختیار معامله"), title)
            self.assertEqual(r["links"], [])

    def test_base_relative_rejected(self):
        r = self.parse('<base href="https://evil.example/">'
                       + anchor(attachment(5), "اختیار معامله")
                       + anchor("https://www.ifb.ir" + attachment(6), "اختیار معامله"))
        self.assertEqual([x["notice_file_id"] for x in r["links"]], [6])

    def test_parser_over_512_anchors(self):
        many = "".join(anchor("/junk", "عمومی") for _ in range(600))
        r = self.parse(many + anchor(attachment(2), "اختیار معامله"))
        self.assertEqual(r["links"][0]["notice_file_id"], 2)

    def test_parser_limit_fails_closed(self):
        with patch.object(app, "MAX_ANCHORS", 1):
            r = self.parse(anchor(attachment(1), "اختیار معامله") + anchor(attachment(2), "اختیار معامله"))
        self.assertEqual(r["links"], [])
        self.assertIn("PARSE_INCOMPLETE_OR_LIMITED", r["reasons"])

    def test_unclosed_anchor_and_nested_anchor(self):
        for s in ('<a href="/news">اطلاعیه', '<a href="/news"><a href="/archive">آرشیو</a></a>'):
            r = self.parse(s)
            self.assertEqual(r["links"], [])

    def test_duplicate_anchor_aliases_dedup(self):
        r = self.parse(anchor("https://ifb.ir" + attachment(1), "اطلاعیه")
                       + anchor(attachment(1), "اختیار معامله"))
        self.assertEqual(r["link_count"], 1)
        self.assertTrue(r["links"][0]["download_candidate"])

    def test_output_bound_prioritizes_target_reference(self):
        body = "".join(anchor(attachment(i), "اختیار معامله") for i in range(1, 41))
        r = self.parse(body + anchor(attachment(555), "اطلاعیه 12153/الف/05"))
        self.assertEqual(len(r["links"]), app.MAX_LINKS)
        self.assertEqual(r["links"][0]["notice_file_id"], 555)
        self.assertIn("OUTPUT_LINK_LIMIT", r["reasons"])

    def test_transport_bound(self):
        self.response.headers["Content-Length"] = str(app.MAX_HTML + 1)
        r = app.report()
        self.assertTrue(all(row["truncated"] for row in r["homepage_checks"]))
        self.response.read.assert_not_called()

    def test_redirect_never_followed(self):
        self.response.status = 302
        self.response.headers["Location"] = "https://evil.example/secret"
        r = app.report()
        self.assertEqual(self.conn.request.call_count, 2)
        self.assertNotIn("secret", str(r))
        self.response.read.assert_not_called()

    def test_optional_download_bound_exact_observed_routes(self):
        first = self.response
        second = MagicMock(status=200)
        second.headers = Message()
        second.headers["Content-Type"] = "text/html"
        second.read.return_value = html("فرابورس ایران", "".join(
            anchor(attachment(i), "اختیار معامله") for i in range(20, 30))
            + anchor("/MarketAnnouncements.aspx", "آرشیو اطلاعیه ها"))
        third = MagicMock(status=200)
        third.headers = Message()
        third.headers["Content-Type"] = "application/pdf"
        third.read.return_value = pdf()
        self.conn.getresponse.return_value.__enter__.side_effect = [first, second] + [third] * app.MAX_DOWNLOADS
        directory = self.root / "private"
        directory.mkdir(mode=0o700)
        r = app.report(directory, {})
        self.assertEqual(r["download_candidates"], 10)
        self.assertEqual(r["attempted_downloads"], 6)
        self.assertEqual(r["saved_pdfs"], 6)
        self.assertEqual([call.args[1] for call in self.conn.request.call_args_list[2:]],
                         [attachment(i) for i in range(20, 26)])
        self.assertEqual(set(x.name for x in directory.iterdir()),
                         {f"notice-{i}.pdf" for i in range(20, 26)})
        self.assertTrue(all(x["comparison"] == "NEW_TO_BASELINE" for x in r["attachments"]))

    def test_timeout_after_page_inspection_cannot_download(self):
        def fake_fetch(url, row, inspect):
            row.update(tls="VALIDATED", http_status=200, hash_complete=True,
                       document="EXPECTED_HTML", reasons=["TIMEOUT"])
            row["links"] = [{"download_candidate": True, "notice_file_id": 1,
                             "url": "https://www.ifb.ir" + attachment(1)}]
            return row
        with patch.object(app, "fetch", side_effect=fake_fetch) as mock:
            r = app.report(self.root)
        self.assertEqual(mock.call_count, 2)
        self.assertEqual(r["attempted_downloads"], 0)

    def test_actual_prior_report_shape_and_comparison(self):
        digest = "a" * 64
        p = self.root / "previous.json"
        row = dict(**app.analysis.FLAGS, notice_file_id=1, artifact="notice-1.pdf",
                   sha256=digest, hash_complete=True, truncated=False,
                   tls="VALIDATED", http_status=200)
        p.write_text(json.dumps(dict(**app.analysis.FLAGS, attachments=[row])))
        self.assertEqual(app.prior_hashes(p), {1: digest})
        row["tls"] = "FAILED"
        p.write_text(json.dumps(dict(**app.analysis.FLAGS, attachments=[row])))
        self.assertEqual(app.prior_hashes(p), {1: None})

    def test_hash_comparison(self):
        digest = "a" * 64
        row = {"artifact": "notice-1.pdf", "hash_complete": True, "sha256": digest, "notice_file_id": 1}
        for baseline, expected in ((None, "NO_BASELINE"), ({}, "NEW_TO_BASELINE"),
                                   ({1: digest}, "UNCHANGED_BYTES"),
                                   ({1: "b" * 64}, "CHANGED_BYTES_REVIEW_REQUIRED"),
                                   ({1: None}, "INCONCLUSIVE_BASELINE")):
            self.assertEqual(app.compare_artifact(row, baseline), expected)
        self.assertEqual(app.compare_artifact({**row, "hash_complete": False}, {}), "INCONCLUSIVE")

    def test_invalid_prior_record_fails_without_connection(self):
        p = self.root / "previous.json"
        p.write_text(json.dumps({"attachments": [{"notice_file_id": 1}, {"notice_file_id": 1}]}))
        code, out = self.cli("--check", "--download", "--previous", str(p))
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["status"], "INVALID_BASELINE")
        self.factory.assert_not_called()

    def test_existing_directory_refused(self):
        old = Path.cwd()
        try:
            os.chdir(self.root)
            Path(app.notices.EVIDENCE_DIR).mkdir()
            code, out = self.cli("--check", "--download")
        finally:
            os.chdir(old)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["status"], "EVIDENCE_DIRECTORY_UNAVAILABLE")
        self.factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
