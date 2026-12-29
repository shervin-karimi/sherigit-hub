"""Offline-only notice diagnostics and evidence retention tests."""
from contextlib import redirect_stdout, redirect_stderr
from email.message import Message
from hashlib import sha256
from http.client import IncompleteRead
from io import StringIO
import json
import os
from pathlib import Path
import ssl
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import calendar_notice_review as app
from test_calendar_source_check import html, pdf


class NoticeTests(unittest.TestCase):
    def setUp(self):
        for target in ("socket.socket", "socket.getaddrinfo", "socket.create_connection"):
            guard = patch(target, side_effect=AssertionError("network forbidden"))
            mock = guard.start()
            self.addCleanup(guard.stop)
            self.addCleanup(mock.assert_not_called)
        transport = patch.object(app, "HTTPSConnection")
        self.factory = transport.start()
        self.addCleanup(transport.stop)
        self.conn = self.factory.return_value
        self.response = MagicMock(status=200)
        self.response.headers = Message()
        self.response.headers["Content-Type"] = "application/pdf"
        self.response.read.return_value = pdf()
        self.conn.getresponse.return_value.__enter__.return_value = self.response
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        old = Path.cwd()
        self.addCleanup(os.chdir, old)
        os.chdir(root.name)
        self.directory = Path("test-evidence")
        self.directory.mkdir(mode=0o700)

    def cli(self, *args):
        buf = StringIO()
        with redirect_stdout(buf), redirect_stderr(StringIO()):
            app.main(args)
        return buf.getvalue()

    def probe(self, **kwargs):
        row = app.probe(0, self.directory)
        for key, expected in kwargs.items():
            self.assertEqual(row[key], expected, key)
        for key, expected in app.analysis.FLAGS.items():
            self.assertIs(row[key], expected)
        self.assertTrue(row["manual_review"])
        return row

    def test_preview_modes(self):
        for args in ((), ("--dry-run",)):
            preview = self.cli(*args)
            self.assertEqual(preview.count("https://"), 6)
            self.assertIn("file=26213", preview)
        self.factory.assert_not_called()
        self.assertFalse(Path(app.EVIDENCE_DIR).exists())

    def test_invalid_args(self):
        for args in (("--ch",), ("--check", "--dry-run"), ("--check", "https://invalid")):
            with self.assertRaises(SystemExit):
                self.cli(*args)
        self.factory.assert_not_called()
        self.assertFalse(Path(app.EVIDENCE_DIR).exists())

    def test_fixed_allowlist(self):
        with patch.object(app.analysis, "probe", return_value={"source": "TSE"}) as tse:
            report = app.report(self.directory)
        expected = [26213, 26209, 26210, 26211, 26212]
        self.assertEqual([x["notice_file_id"] for x in report["attachments"]], expected)
        self.assertEqual(report["checked"], 6)
        self.assertEqual(report["saved_pdfs"], 5)
        for i, call in zip(expected, self.conn.request.call_args_list):
            self.assertEqual(call.args, ("GET", f"/GetFiles/GetAnnouncmentFile.aspx?file={i}"))
            self.assertFalse(call.kwargs)
        for call in self.factory.call_args_list:
            self.assertEqual(call.args[0], "www.ifb.ir")
            self.assertEqual(call.kwargs["timeout"], 10)
            context = call.kwargs["context"]
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        tse.assert_called_once_with(0)

    def test_pdf_artifact(self):
        body = self.response.read.return_value
        row = self.probe(document="PLAUSIBLE_PDF", artifact="notice-26213.pdf",
                         sha256=sha256(body).hexdigest(), hash_complete=True, tls="VALIDATED")
        self.assertEqual((self.directory / row["artifact"]).read_bytes(), body)

    def test_octet_pdf(self):
        self.response.headers.replace_header("Content-Type", "application/octet-stream")
        self.probe(document="PLAUSIBLE_PDF", artifact="notice-26213.pdf")

    def test_pdf_framed_but_unverified(self):
        self.response.read.return_value = b"%PDF-1.7\nnot a complete PDF"
        self.probe(document="PDF_FORMAT_REQUIRES_REVIEW", artifact="notice-26213.pdf")

    def test_mismatch_and_no_pdf_header(self):
        for mime, body in (("application/pdf", b"<html>not a PDF</html>"),
                           ("text/plain", pdf()), ("application/pdf", b"%PDF-99\nfake")):
            self.response.headers.replace_header("Content-Type", mime)
            self.response.read.return_value = body
            self.probe(artifact=None)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_redirect_not_followed(self):
        self.response.status = 302
        self.response.headers["Location"] = "https://invalid/secret"
        row = self.probe(artifact=None, http_status=302)
        self.assertIn("REDIRECT", row["reasons"])
        self.assertNotIn("secret", str(row))
        self.conn.request.assert_called_once()
        self.response.read.assert_not_called()

    def test_large_advertised(self):
        self.response.headers["Content-Length"] = str(app.LIMIT + 1)
        self.probe(artifact=None, truncated=True)
        self.response.read.assert_not_called()

    def test_large_body(self):
        self.response.read.return_value = b"x" * (app.LIMIT + 1)
        self.probe(artifact=None, truncated=True, hash_complete=False)
        self.response.read.assert_called_once_with(app.LIMIT + 1)

    def test_incomplete(self):
        self.response.read.side_effect = IncompleteRead(b"%PDF-1.7\n")
        self.probe(artifact=None, hash_complete=False)

    def test_length_mismatch(self):
        self.response.headers["Content-Length"] = str(len(pdf()) + 1)
        self.probe(artifact=None, hash_complete=False)

    def test_ambiguous_framing(self):
        self.response.headers["Content-Length"] = str(len(pdf()))
        self.response.headers["Transfer-Encoding"] = "chunked"
        self.assertIn("INVALID_FRAMING", self.probe(artifact=None)["reasons"])
        self.response.read.assert_not_called()

    def test_partial_content(self):
        self.response.headers["Content-Range"] = "bytes 0-399/500"
        self.probe(artifact=None, hash_complete=False)

    def test_encoding(self):
        self.response.headers["Content-Encoding"] = "gzip"
        self.assertIn("UNSUPPORTED_ENCODING", self.probe(artifact=None)["reasons"])

    def set_html(self, text, title="فرابورس ایران"):
        self.response.headers.replace_header("Content-Type", "text/html")
        self.response.read.return_value = html(title, text)

    def test_html_hints(self):
        self.set_html("اطلاعیه ۱۲۱۵۳ / الف / ۰۵ مورخ ۱۴۰۵/۰۹/۲۳ اجرای ۱۴۰۵/۱۰/۰۸ "
                      "اختیار معامله مشتقه دارایی پایه مبتنی بر سهام ۹:۰۰ تا ۱۳:۰۰")
        row = self.probe(artifact=None, document="EXPECTED_HTML",
                         time_points=["09:00", "13:00"], time_ranges=["09:00-13:00"])
        self.assertEqual(row["references"], list(app.analysis.REFERENCES))
        self.assertIn("OPTIONS_TEXT", row["scope_hints"])
        self.assertIn("STOCK_UNDERLYING_TEXT", row["scope_hints"])
        self.assertIn("DERIVATIVES_TEXT", row["scope_hints"])
        self.assertNotIn("FUND_UNDERLYING_TEXT", row["scope_hints"])

    def test_fund(self):
        self.set_html("اختیار معامله صندوق دارایی پایه صندوق ٠٩:٠٠ الی ١٣:٠٠")
        row = self.probe(time_ranges=["09:00-13:00"])
        self.assertIn("FUND_UNDERLYING_TEXT", row["scope_hints"])
        self.assertNotIn("STOCK_UNDERLYING_TEXT", row["scope_hints"])

    def test_seconds_are_not_session_times(self):
        for text in ("زمان ثبت 09:10:30 تا 13:15:00", "۰۹:۱۰:۳۰ الی ۱۳:۱۵:۰۰",
                     "09:10 : 30 تا 13:15 : 00", "09:10:30.123", "12:45:59"):
            with self.subTest(text=text):
                self.set_html(text)
                self.probe(time_ranges=[], time_points=[])

    def test_mixed_precision_preserves_independent_minutes(self):
        self.set_html("ثبت 09:10:30 تا 13:15 و بازار ۹:۰۰ تا ۱۲:۳۰")
        self.probe(time_points=["09:00", "12:30", "13:15"], time_ranges=["09:00-12:30"])

    def test_persian_error_has_no_notice_clues(self):
        for error in ("صفحه مورد نظر یافت نشد", "صفحهٔ موردنظر پیدا نشد",
                      "صفحه درخواستی وجود ندارد", "خطای ۴۰۴", "خطا: ۵۰۳"):
            with self.subTest(error=error):
                self.set_html(error + " ۱۴۰۵/۱۰/۰۸ اختیار معامله 09:00 تا 13:00")
                self.probe(document="UNKNOWN_HTML", references=[], scope_hints=[],
                           time_points=[], time_ranges=[], topics=[])

    def test_hidden_notice_is_ignored(self):
        self.set_html('<div style="opacity:0"><b>اختیار معامله ۱۴۰۵/۱۰/۰۸ 09:00 تا 13:00</b></div>'
                      'اطلاعیه ۱۰:۰۰ تا ۱۱:۰۰')
        self.probe(references=[], scope_hints=[], time_points=["10:00", "11:00"],
                   time_ranges=["10:00-11:00"])

    def test_label_colon_keeps_minute_precision(self):
        self.set_html("ساعت:09:00 تا 13:00")
        self.probe(time_points=["09:00", "13:00"], time_ranges=["09:00-13:00"])

    def test_bad_clock(self):
        self.set_html("13:00 تا 09:00 و 25:00 و 12:99")
        self.probe(time_ranges=[], time_points=["09:00", "13:00"])

    def test_html_non_evidence(self):
        for title, text in (("فرابورس", "دسترسی ممنوع ۱۴۰۵/۱۰/۰۸ 09:00"),
                            ("بورس تهران", "اختیار معامله ۱۴۰۵/۱۰/۰۸ 09:00"),
                            ("فرابورس", '<meta http-equiv="refresh" content="0"> 09:00'),
                            ("فرابورس", '<script>09:00 ۱۴۰۵/۱۰/۰۸</script>')):
            self.set_html(text, title)
            self.probe(artifact=None, references=[], time_points=[], scope_hints=[])

    def test_no_raw_text_or_headers(self):
        self.response.headers["Set-Cookie"] = "SensitiveValue"
        self.set_html("اختیار معامله SensitiveValue person@example.org /home/person 09:00",
                      "فرابورس SensitiveValue")
        row = self.probe()
        for token in ("SensitiveValue", "example.org", "/home/person"):
            self.assertNotIn(token.lower(), str(row).lower())

    def test_existing_artifact_not_replaced(self):
        target = self.directory / "notice-26213.pdf"
        target.write_bytes(b"preserve")
        self.probe(artifact=None)
        self.assertEqual(target.read_bytes(), b"preserve")

    def test_failed_write_cleanup(self):
        target = self.directory / "notice-26213.pdf"
        original = Path.open

        class FailedWrite:
            def __enter__(self):
                self.stream = original(target, "xb")
                return self

            def write(self, data):
                self.stream.write(data[:12])
                raise OSError("disk full")

            def __exit__(self, *exc):
                self.stream.close()

        with patch.object(Path, "open", return_value=FailedWrite()):
            self.probe(artifact=None)
        self.assertFalse(target.exists())

    def test_existing_directory_refused(self):
        Path(app.EVIDENCE_DIR).mkdir()
        with self.assertRaises(SystemExit):
            self.cli("--check")
        self.factory.assert_not_called()

    def test_cli_json_and_private_files(self):
        with patch.object(app.analysis, "probe", return_value=dict(app.analysis.FLAGS)):
            row = json.loads(self.cli("--check"))
        directory = Path(app.EVIDENCE_DIR)
        self.assertEqual(row["saved_pdfs"], 5)
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        for path in directory.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for item in [row, row["tse_homepage"], *row["attachments"]]:
            for key, expected in app.analysis.FLAGS.items():
                self.assertIs(item[key], expected)

    def test_failure_isolation(self):
        self.conn.connect.side_effect = [TimeoutError("secret"), *([None] * 4)]
        with patch.object(app.analysis, "probe", return_value={}):
            row = app.report(self.directory)
        self.assertEqual(row["saved_pdfs"], 4)
        self.assertIn("TIMEOUT", row["attachments"][0]["reasons"])
        self.assertNotIn("secret", str(row))


if __name__ == "__main__":
    unittest.main()
