"""Offline-only transport and CLI tests."""

import contextlib
from email.message import Message
import io
import json
from pathlib import Path
import socket
import ssl
import unittest
from unittest.mock import MagicMock, patch

import calendar_source_check as check


PAGE = "<html><title>بورس تهران</title><body>بازار</body></html>".encode()


TITLES = ("بورس تهران", "فرابورس ایران", "سازمان بورس و اوراق بهادار",
          "شرکت مدیریت فناوری بورس تهران", "TSETMC API Documentation", "پایگاه خبری سنا",
          "مرکز تقویم دانشگاه تهران 1405")


def html(title, text="متن عمومی"):
    return f"<html><head><title>{title}</title></head><body>{text}</body></html>".encode()


def pdf():
    data = b"%PDF-1.7\n"
    offsets = []
    for i, obj in enumerate((b"/Type /Catalog /Pages 2 0 R", b"/Type /Pages /Kids [3 0 R] /Count 1",
                             b"/Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] /Resources <<>>"), 1):
        offsets.append(len(data))
        data += f"{i} 0 obj\n<< ".encode() + obj + b" >>\nendobj\n"
    pointer = len(data)
    data += b"xref\n0 4\n0000000000 65535 f \n"
    for offset in offsets:
        data += f"{offset:010d} 00000 n \n".encode()
    return data + b"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % pointer


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        for target in ("socket.socket", "socket.getaddrinfo", "socket.create_connection"):
            guard = patch(target, side_effect=AssertionError("network forbidden"))
            mock = guard.start()
            self.addCleanup(guard.stop)
            self.addCleanup(mock.assert_not_called)
        transport = patch.object(check, "HTTPSConnection")
        self.factory = transport.start()
        self.addCleanup(transport.stop)
        self.conn = self.factory.return_value
        self.response = MagicMock(status=200)
        self.response.headers = Message()
        self.response.headers["Content-Type"] = "text/html; charset=utf-8"
        self.response.read.return_value = PAGE
        self.conn.getresponse.return_value.__enter__.return_value = self.response

    def output(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            check.main(args)
        return buf.getvalue()

    def outcome(self, status=200):
        self.response.status = status
        return check.probe(0)["outcome"]

    def test_default(self):
        self.assertIn("بدون اتصال", self.output())
        self.factory.assert_not_called()

    def test_dry(self):
        self.assertEqual(self.output("--dry-run").count("https://"), 8)
        self.factory.assert_not_called()

    def test_explicit_only(self):
        for args in [("--ch",), ("--json",), ("--check", "--dry-run"), ("--check", "https://invalid")]:
            with self.assertRaises(SystemExit):
                self.output(*args)
        self.factory.assert_not_called()

    def test_allowlist(self):
        self.assertEqual([x[1] for x in check.RESOURCES], [
            "https://www.tse.ir/", "https://www.ifb.ir/", "https://www.seo.ir/",
            "https://www.tsetmc.com/", "https://api.tsetmc.com/docs/", "https://www.sena.ir/",
            "https://calendar.ut.ac.ir/", "https://calendar.ut.ac.ir/documents/2139738/7092644/"
            "Calendar-1405.pdf/64228cbb-f4de-dc32-4d2b-57db3c8e322f?t=1761972997587"])

    def test_html(self):
        row = check.probe(0)
        self.assertEqual(row["outcome"], "SUCCESS")
        self.assertEqual(row["bytes_read"], len(PAGE))
        self.assertFalse(row["manual_review"])
        self.assertEqual(row["tls"], "VALIDATED")
        self.assertTrue(row["utc"].endswith("+00:00"))
        self.assertTrue(row["tehran"].endswith("+03:30"))
        self.conn.request.assert_called_once_with("GET", "/")
        self.response.read.assert_called_once_with(check.LIMIT + 1)
        ctx = self.factory.call_args.kwargs["context"]
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)

    def test_pdf(self):
        self.response.headers.replace_header("Content-Type", "application/pdf")
        self.response.read.return_value = pdf()
        self.assertTrue(check.probe(7)["expected_content"])
        self.assertTrue(self.conn.request.call_args.args[1].endswith("?t=1761972997587"))

    def test_fake_pdf(self):
        self.response.headers.replace_header("Content-Type", "application/pdf")
        self.assertEqual(check.probe(7)["outcome"], "UNEXPECTED_CONTENT")

    def test_block_page(self):
        for body in (b"<html><title>TSE Forbidden</title></html>", PAGE.replace(b"<body>", b"Access Denied"),
                     b"<html><title>unrelated</title></html>", b""):
            self.response.read.return_value = body
            self.assertEqual(self.outcome(), "UNEXPECTED_CONTENT")

    def test_denial_despite_correct_title(self):
        for text in ("امکان دسترسی به این سایت وجود ندارد", "403 - Access to this resource is forbidden",
                     "Please enable cookies to continue", "Access <b>denied</b>", "دسترسي شما محدود شده",
                     "Verify you are human", "Just a moment", "دسترسی غیرمجاز", "خطای ۴۰۳ - دسترسی ممنوع"):
            with self.subTest(text=text):
                self.response.read.return_value = html(TITLES[0], text)
                row = check.probe(0)
                self.assertEqual(row["outcome"], "UNEXPECTED_CONTENT")
                self.assertTrue(row["manual_review"])
                self.assertFalse(row["expected_content"])
                self.assertNotIn("sha256", row)

    def test_mandatory_cookie_challenges(self):
        for message in (
            "درخواست فعال‌سازی کوکی",
            "برای ادامه فعال سازی کوکی الزامی است",
            "لطفاً کوکی‌ها را فعال کنید",
            "جهت ادامه باید کوکی را فعال کنید",
            "Please enable cookies",
            "Cookies must be enabled to continue",
        ):
            with self.subTest(message=message):
                self.response.read.return_value = html(TITLES[0], message)
                self.assertEqual(self.outcome(), "UNEXPECTED_CONTENT")

    def test_informational_cookie_notices(self):
        for message in (
            "این سایت از کوکی استفاده می‌کند.",
            "این سایت از کوکی استفاده می‌کند. اطلاعیه فعالان بازار",
            "سیاست استفاده از کوکی",
            "اطلاعات فعالان بازار سرمایه",
            "This website uses cookies.",
            "راهنمای فعال‌سازی کوکی در مرورگر",
            "کوکی فعال است",
        ):
            with self.subTest(message=message):
                self.response.read.return_value = html(TITLES[0], message)
                self.assertEqual(self.outcome(), "SUCCESS")

    def test_cookie_normalization_and_order(self):
        for message in ("درخواست  فعالسازی   كوكي‌ها", "کوکیهای مرورگر را فعال نمایید",
                        "کوکی‌ ها را فعال‌ کنید", "فعال کردن کوکی برای ادامه الزامی است",
                        "COOKIES   MUST BE ENABLED", "Please <b>enable</b> cookies"):
            with self.subTest(message=message):
                self.response.read.return_value = html(TITLES[0], message)
                self.assertEqual(self.outcome(), "UNEXPECTED_CONTENT")

    def test_challenge_and_server_errors_in_body(self):
        for text in ('<div id="cf-chl-test">wait</div>', "HTTP 503", "خطا ۴۰۴", "Page not found"):
            self.response.read.return_value = html(TITLES[0], text)
            self.assertEqual(self.outcome(), "UNEXPECTED_CONTENT")

    def test_years_in_titles(self):
        for year in ("1405", "۱۴۰۵", "١٤٠٥", "1403", "1500"):
            self.response.read.return_value = html("مرکز تقویم دانشگاه تهران " + year)
            self.assertEqual(check.probe(6)["outcome"], "SUCCESS")

    def test_actual_status_codes_in_title(self):
        for code in ("403", "۴۰۵", "500", "۵۰۳"):
            self.response.read.return_value = html("بورس تهران - " + code)
            self.assertEqual(self.outcome(), "UNEXPECTED_CONTENT")

    def test_visible_text_only(self):
        self.response.read.return_value = html(TITLES[0], "<script>captcha</script><!--Forbidden--> بازار")
        self.assertEqual(self.outcome(), "SUCCESS")
        self.response.read.return_value = html(TITLES[0], "<script>market</script>")
        self.assertEqual(self.outcome(), "UNEXPECTED_CONTENT")

    def test_cross_resource_matrix(self):
        for i, body in enumerate([html(t) for t in TITLES] + [pdf()]):
            self.response.read.return_value = body
            self.response.headers.replace_header("Content-Type", "application/pdf" if i == 7 else "text/html")
            for j in range(8):
                with self.subTest(document=i, destination=j):
                    row = check.probe(j)
                    self.assertEqual(row["outcome"], "SUCCESS" if i == j else "UNEXPECTED_CONTENT")

    def test_generic_and_substring_titles(self):
        for title in ("بورس", "بازار سرمایه", "Swagger UI", "TSETMC", "notse", "فرابورس", "بورس تهران - سنا"):
            self.response.read.return_value = html(title)
            self.assertEqual(self.outcome(), "UNEXPECTED_CONTENT")
        self.response.read.return_value = html("TSETMC")
        self.assertFalse(check.probe(4)["expected_content"])

    def test_pdf_rejects_marker_only_and_corruption(self):
        self.response.headers.replace_header("Content-Type", "application/pdf")
        for data in (b"%PDF-1.7\nnot a document obj\n%%EOF", b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n",
                     pdf()[:-8], pdf().replace(b"/Root", b"/Fake"), pdf().replace(b"xref\n0", b"nope\n0"),
                     pdf().split(b"startxref")[0] + b"startxref\n999999\n%%EOF"):
            self.response.read.return_value = data
            self.assertEqual(check.probe(7)["outcome"], "UNEXPECTED_CONTENT")

    def test_pdf_cross_reference_stream(self):
        data = pdf().split(b"xref")[0]
        stream = (b"4 0 obj\n<< /Type /XRef /Size 5 /Root 1 0 R /W [1 2 1] /Length 20 >>\nstream\n"
                  + bytes(20) + b"\nendstream\nendobj\nstartxref\n%d\n%%%%EOF" % len(data))
        self.assertTrue(check.expected(data + stream, "application/pdf", ()))

    def test_json_contract_with_wrong_content(self):
        report = json.loads(self.output("--check", "--json"))
        self.assertEqual((report["successful"], report["failed"], report["inconclusive"]), (1, 0, 7))
        fields = {"source", "utc", "tehran", "tls", "http_status", "content_type", "bytes_read",
                  "outcome", "expected_content", "manual_review", "duration_ms"}
        for i, row in enumerate(report["results"]):
            self.assertEqual(set(row), fields | ({"sha256"} if i == 0 else set()))

    def test_403(self):
        self.assertEqual(self.outcome(403), "HTTP_403")

    def test_404(self):
        self.assertEqual(self.outcome(404), "HTTP_404")

    def test_429_no_retry(self):
        self.assertEqual(self.outcome(429), "HTTP_429")
        self.conn.request.assert_called_once()

    def test_5xx(self):
        self.assertEqual(self.outcome(503), "HTTP_5XX")

    def test_missing_timezone_stops_before_transport(self):
        with patch.object(check, "ZoneInfo", side_effect=check.ZoneInfoNotFoundError):
            self.assertEqual(self.outcome(), "OTHER_ERROR")
        self.factory.assert_not_called()

    def test_dns(self):
        self.conn.connect.side_effect = socket.gaierror()
        self.assertEqual(self.outcome(), "DNS_ERROR")

    def test_connect_timeout(self):
        self.conn.connect.side_effect = socket.timeout()
        self.assertEqual(self.outcome(), "CONNECTION_TIMEOUT")

    def test_read_timeout(self):
        self.response.read.side_effect = socket.timeout()
        self.assertEqual(self.outcome(), "READ_TIMEOUT")

    def test_tls_failure(self):
        self.conn.connect.side_effect = ssl.SSLCertVerificationError()
        row = check.probe(0)
        self.assertEqual((row["outcome"], row["tls"]), ("TLS_ERROR", "FAILED"))
        self.conn.request.assert_not_called()

    def test_redirect(self):
        self.response.headers["Location"] = "https://invalid/"
        self.assertEqual(self.outcome(302), "REDIRECT_REQUIRES_REVIEW")
        self.conn.request.assert_called_once()
        self.response.read.assert_not_called()

    def test_size_header(self):
        self.response.headers["Content-Length"] = str(check.LIMIT + 1)
        self.assertEqual(self.outcome(), "CONTENT_TOO_LARGE")
        self.response.read.assert_not_called()

    def test_size_stream(self):
        self.response.read.return_value = b"x" * (check.LIMIT + 1)
        self.assertEqual(self.outcome(), "CONTENT_TOO_LARGE")

    def test_invalid_length(self):
        self.response.headers["Content-Length"] = "1000"
        self.assertEqual(self.outcome(), "OTHER_ERROR")

    def test_invalid_response(self):
        self.assertEqual(self.outcome(None), "OTHER_ERROR")

    def test_isolation_and_json(self):
        self.conn.connect.side_effect = [OSError("private"), *([None] * 7)]
        self.response.read.side_effect = [html(t) for t in TITLES[1:]] + [PAGE]
        report = json.loads(self.output("--check", "--json"))
        self.assertEqual(self.factory.call_count, 8)
        self.assertEqual(self.conn.request.call_count, 7)
        self.assertEqual(report["results"][0]["outcome"], "OTHER_ERROR")
        self.assertEqual(report["results"][2]["outcome"], "SUCCESS")
        self.assertEqual(report["checked"], 8)
        self.assertEqual(report["successful"] + report["failed"] + report["inconclusive"], 8)
        for key in ("execution_eligible", "source_verified", "applied"):
            self.assertIs(report[key], False)

    def test_persian(self):
        self.assertIn("بررسی 8 | موفق", self.output("--check"))

    def test_no_leaks(self):
        self.conn.connect.side_effect = [OSError("/private/SECRET"), *([None] * 7)]
        self.response.headers["Set-Cookie"] = "SECRET"
        self.response.headers.replace_header("Content-Type", "text/SECRET")
        self.response.read.return_value = b"SECRET"
        self.assertNotIn("secret", self.output("--check", "--json").lower())

    def test_no_writes(self):
        with patch("builtins.open", side_effect=AssertionError), patch("os.open") as raw, \
                patch.object(Path, "open") as path:
            self.assertEqual(self.outcome(), "SUCCESS")
            raw.assert_not_called()
            path.assert_not_called()


if __name__ == "__main__":
    unittest.main()
