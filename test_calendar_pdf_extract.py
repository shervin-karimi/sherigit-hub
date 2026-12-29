"""Offline regression for narrow notice extraction and evidence binding."""
from contextlib import redirect_stdout, redirect_stderr
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import calendar_pdf_extract as app
from test_calendar_source_check import pdf

HEADER = ("تاریخ1405/10/06 :\nشماره/12222 :الف05/\n"
          "اطلاعیه آغاز دوره معاملاتی قراردادهای اختیار معامله خرید و فروش واحدهای سرمایه گذاری صندوق\n")
SERIES_A = "امتیاز نماد معاملاتی دارایی پایه\n1405/10/09 لغایت 1405/11/05 دوره معاملاتی\n"
SERIES_B = "امتیاز نماد معاملاتی دارایی پایه\n1405/10/09 لغایت 1405/12/02 دوره معاملاتی\n"
SCOPE = "سایر مشخصات قراردادهای اختیار معامله صندوق امتیاز\n"
HOURS = "شنبه تا چهارشنبه 9:00 الی (12:30 به جز تعطیلات رسمی) روز و ساعات معاملاتی\n"
TEXT = HEADER + SERIES_A + "\f" + SERIES_B + "\f" + SCOPE + HOURS + "\f"


def report(body, **overrides):
    row = dict(**app.analysis.FLAGS, notice_file_id=26213, artifact="notice-26213.pdf",
               url="https://www.ifb.ir/GetFiles/GetAnnouncmentFile.aspx?file=26213",
               tls="VALIDATED", http_status=200, content_type="application/pdf",
               document="PLAUSIBLE_PDF", hash_complete=True, truncated=False,
               bytes_read=len(body), sha256=sha256(body).hexdigest())
    row.update(overrides)
    return dict(**app.analysis.FLAGS, attachments=[row])


class ExtractionTests(unittest.TestCase):
    def setUp(self):
        for name in ("socket.socket", "socket.getaddrinfo", "socket.create_connection"):
            p = patch(name, side_effect=AssertionError("network forbidden"))
            mock = p.start()
            self.addCleanup(p.stop)
            self.addCleanup(mock.assert_not_called)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.body = pdf()
        self.file = self.directory / "notice-26213.pdf"
        self.file.write_bytes(self.body)

    def test_scoped_template(self):
        result = app.extract_clues(TEXT, 3)
        self.assertEqual(result["classification"], "REGULAR_RULE_CANDIDATE")
        self.assertEqual(result["notice_id_candidate"], "12222/الف/05")
        self.assertEqual(result["published_on_jalali_candidate"], "1405/10/06")
        self.assertEqual(result["category_hints"], ["fund"])
        self.assertEqual([x["expiry_jalali"] for x in result["series_candidates"]],
                         ["1405/11/05", "1405/12/02"])
        self.assertEqual(result["hours_rows"][0]["ranges"], ["09:00-12:30"])
        self.assertEqual(result["hours_rows"][0]["page"], 3)
        self.assertTrue(result["hours_rows"][0]["scope_heading_match"])
        self.assertNotIn("_context", result["hours_rows"][0])

    def test_logical_header_and_persian_digits(self):
        text = TEXT.replace("شماره/12222 :الف05/", "شماره: ۱۲۲۲۲/الف/۰۵")
        self.assertEqual(app.extract_clues(text, 3)["notice_id_candidate"], "12222/الف/05")

    def test_change_never_regular(self):
        x = app.extract_clues(TEXT.replace("اطلاعیه آغاز", "اصلاحیه تغییر ساعت آغاز"), 3)
        self.assertEqual(x["classification"], "CHANGE_CANDIDATE_REQUIRES_REVIEW")

    def test_wrong_phase_does_not_create_regular(self):
        x = app.extract_clues(TEXT.replace("روز و ساعات معاملاتی", "حراج پیوسته"), 3)
        self.assertEqual(x["hours_rows"], [])
        self.assertNotEqual(x["classification"], "REGULAR_RULE_CANDIDATE")

    def test_unrelated_hours_scope(self):
        for replacement in ("قراردادهای اختیار معامله صندوق دیگر", "اطلاعیه صندوق امتیاز",
                            "قراردادهای اختیار معامله سهام امتیاز", ""):
            with self.subTest(replacement=replacement):
                x = app.extract_clues(TEXT.replace(SCOPE, replacement + "\n"), 3)
                self.assertFalse(x["hours_rows"][0]["scope_heading_match"])
                self.assertNotEqual(x["classification"], "REGULAR_RULE_CANDIDATE")

    def test_time_ambiguity(self):
        for replacement in ("9:00:11 الی 12:30", "9:00 الی 12:30 یا 13:00",
                            "12:30 الی 9:00", "9:00 و 12:30"):
            x = app.extract_clues(TEXT.replace("9:00 الی (12:30", replacement), 3)
            self.assertTrue(x["hours_rows"][0]["ambiguous"])
            self.assertEqual(x["hours_rows"][0]["ranges"], [])

    def test_missing_weekday_or_holiday(self):
        for phrase in ("شنبه تا چهارشنبه", "به جز تعطیلات رسمی"):
            self.assertNotEqual(app.extract_clues(TEXT.replace(phrase, ""), 3)["classification"],
                                "REGULAR_RULE_CANDIDATE")

    def test_lossy_text(self):
        x = app.extract_clues(TEXT.replace("صندوق", "صندوق\ufffd", 1), 3)
        self.assertIn("LOSSY_TEXT_REVIEW_REQUIRED", x["reasons"])
        self.assertNotEqual(x["classification"], "REGULAR_RULE_CANDIDATE")

    def test_multiple_symbols_or_periods(self):
        for second in (SERIES_B.replace("امتیاز", "دیگر"),
                       SERIES_B + SERIES_A, SERIES_A):
            value = app.extract_clues(HEADER + SERIES_A + "\f" + second + "\f" + SCOPE + HOURS + "\f", 3)
            self.assertNotEqual(value["classification"], "REGULAR_RULE_CANDIDATE")

    def test_impossible_date_not_paired(self):
        for v in ("1405/12/31", "1405/09/00", "1405/07/01"):
            x = app.extract_clues(TEXT.replace("1405/11/05", v), 3)
            self.assertIn("UNPAIRED_OR_AMBIGUOUS_SERIES_ROW", x["reasons"])

    def test_page_boundary_pairing(self):
        x = app.extract_clues(HEADER + "امتیاز نماد معاملاتی دارایی پایه\f"
                              + "1405/10/09 لغایت 1405/12/02 دوره معاملاتی\f"
                              + SCOPE + HOURS + "\f", 3)
        self.assertEqual(x["series_candidates"], [])
        self.assertNotEqual(x["classification"], "REGULAR_RULE_CANDIDATE")

    def test_no_text_unrecognized(self):
        self.assertEqual(app.extract_clues("\f", 1)["classification"], "NO_EXTRACTABLE_TEXT")
        self.assertEqual(app.extract_clues("متن نامرتبط\f", 1)["classification"],
                         "UNRECOGNIZED_OR_NOT_RELEVANT")
        self.assertEqual(app.extract_clues("متن\ufffd\f", 1)["classification"],
                         "LOSSY_TEXT_REQUIRES_REVIEW")

    def test_page_count_and_nul(self):
        for text, n in ((TEXT, 2), (TEXT, 0), (TEXT, 21), ("a\x00\f", 1), ("", 1)):
            with self.assertRaises(app.evidence.ReviewError):
                app.extract_clues(text, n)

    def test_report_flags_and_binding(self):
        for changes in ({"applied": True}, {"sha256": "bad"}, {"artifact": "../notice-26213.pdf"},
                        {"url": "https://evil.example/notice.pdf"}, {"tls": "FAILED"},
                        {"http_status": 302}, {"hash_complete": False}, {"bytes_read": True},
                        {"truncated": True}, {"notice_file_id": True}, {"content_type": "text/html"}):
            with self.subTest(changes=changes), self.assertRaises(app.evidence.ReviewError):
                app.artifact_rows(report(self.body, **changes))
        r = report(self.body)
        r["attachments"] *= 2
        with self.assertRaises(app.evidence.ReviewError):
            app.artifact_rows(r)

    def test_missing_top_flags(self):
        r = report(self.body)
        del r["source_verified"]
        with self.assertRaises(app.evidence.ReviewError):
            app.artifact_rows(r)

    def test_hash_size_mismatch_no_parser(self):
        with patch.object(app, "extract_pdf") as mock:
            for updates in ({"sha256": "a" * 64}, {"bytes_read": len(self.body)+1}):
                r = app.process(report(self.body, **updates), self.directory)
                self.assertEqual(r["results"][0]["artifact_status"], "HASH_OR_SIZE_MISMATCH")
            mock.assert_not_called()

    def test_symlink_rejected(self):
        self.file.unlink()
        target = self.directory / "target"
        target.write_bytes(self.body)
        self.file.symlink_to(target)
        with patch.object(app, "extract_pdf") as mock:
            r = app.process(report(self.body), self.directory)
            self.assertNotEqual(r["results"][0]["artifact_status"], "HASH_MATCH")
            mock.assert_not_called()

    def test_pdf_header_mismatch(self):
        body = b"not a PDF"
        self.file.write_bytes(body)
        with patch.object(app, "extract_pdf") as mock:
            r = app.process(report(body), self.directory)
            self.assertIn("PDF_HEADER_MISMATCH", r["results"][0]["reasons"])
            mock.assert_not_called()

    def test_process_retains_all_safety_flags(self):
        with patch.object(app, "extract_pdf", return_value=(3, app.extract_clues(TEXT, 3))) as mock:
            r = app.process(report(self.body), self.directory)
            mock.assert_called_once_with(self.body)
            self.assertEqual(r["regular_rule_candidates"], 1)
            for x in (r, *r["results"]):
                for key in app.analysis.FLAGS:
                    self.assertIs(x[key], False)

    def test_missing_tools_is_inconclusive(self):
        with patch.object(app, "tools_available", return_value=False):
            r = app.process(report(self.body), self.directory)
            self.assertEqual(r["parsed"], 0)
            self.assertEqual(r["hash_matches"], 1)
            self.assertIn("PDF_TOOLS_MISSING", r["results"][0]["reasons"])

    def test_pdf_commands_and_page_limit(self):
        with patch.object(app, "tools_available", return_value=True), patch.object(app, "run_tool") as mock:
            mock.side_effect = ["Pages: 3\nEncrypted: no\n", TEXT]
            count, clues = app.extract_pdf(self.body)
            self.assertEqual(count, 3)
            self.assertEqual(clues["classification"], "REGULAR_RULE_CANDIDATE")
            self.assertEqual(mock.call_args_list[0].args[0], [app.PDFINFO, "-"])
            self.assertEqual(mock.call_args_list[1].args[0], [app.PDFTOTEXT, "-layout", "-enc", "UTF-8", "-", "-"])
            for info in ("Pages: 21\nEncrypted: no\n", "Pages: 3\nEncrypted: yes\n", "Pages: 3\n"):
                mock.reset_mock()
                mock.side_effect = None
                mock.return_value = info
                with self.assertRaises(app.evidence.ReviewError):
                    app.extract_pdf(self.body)
                self.assertEqual(mock.call_count, 1)

    def test_cli_invalid(self):
        path = self.directory / "result.json"
        path.write_text("{}")
        out = StringIO()
        with redirect_stdout(out), redirect_stderr(StringIO()):
            code = app.main(["--report", str(path), "--evidence-dir", str(self.directory)])
        self.assertEqual(code, 2)
        self.assertIs(json.loads(out.getvalue())["execution_eligible"], False)


if __name__ == "__main__":
    unittest.main()
