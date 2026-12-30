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
STOCK_TITLE = ("تاریخ1405/10/07 :\nشماره/12345 :الف05/\n"
               "اطلاعیه آغاز دوره معاملاتی قراردادهای اختیار معامله خرید و فروش سهام\n"
               "شرکت آزمایشی نمونه )نمادک( در سررسید بهمن ماه سال 1405\n")
STOCK_SERIES = ("آزمایشی نمونه نام شرکت\nنمادک نماد معاملاتی دارایی پایه\n"
                "1405/10/12 لغایت 1405/11/11 دوره معاملاتی\n")
STOCK_SCOPE = ("سایر مشخصات نمادهای قراردادهای اختیار معامله خرید و فروش سهام شرکت "
               "آزمایشی نمونه در سررسید بهمن ماه سال 1405به شرح جدول زیر میباشد:\n")
STOCK_HOURS = "شنبه تا چهارشنبه 9:00الی ) 12:30به جز تعطیلات رسمی( روز و ساعات معاملاتی\n"
STOCK_TEXT = STOCK_TITLE + STOCK_SERIES + "\f" + STOCK_SCOPE + STOCK_HOURS + "\f"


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

    def test_rtl_stock_issuer_binding(self):
        result = app.extract_clues(STOCK_TEXT, 2)
        row = result["hours_rows"][0]
        self.assertEqual(result["classification"], "REGULAR_RULE_CANDIDATE")
        self.assertEqual(row["ranges"], ["09:00-12:30"])
        self.assertEqual(row["scope_heading_basis"], "EXACT_ISSUER_TITLE_AND_TABLE")
        self.assertTrue(row["scope_heading_match"])
        self.assertFalse(row["ambiguous"])
        self.assertFalse(row["lossy_row"])
        self.assertEqual(result["lossy_text_pages"], [])
        self.assertNotIn("_context_lines", row)

    def test_logical_and_rtl_parentheses(self):
        for value in ("9:00 الی (12:30 به جز تعطیلات رسمی)",
                      "9:00 الی )12:30 به جز تعطیلات رسمی(",
                      "9:00 الی 12:30 (به جز تعطیلات رسمی)",
                      "9:00 الی 12:30 )به جز تعطیلات رسمی(",
                      "9:00 الی 12:30 به جز تعطیلات رسمی"):
            with self.subTest(value=value):
                line = "شنبه تا چهارشنبه " + value + " روز و ساعات معاملاتی"
                self.assertEqual(app.single_range(line), ["09:00-12:30"])
        logical = STOCK_TEXT.replace(")نمادک(", "(نمادک)")
        self.assertEqual(app.extract_clues(logical, 2)["classification"], "REGULAR_RULE_CANDIDATE")

    def test_unbalanced_or_extra_clock_in_rtl_layout(self):
        for value in ("9:00 الی )12:30 به جز تعطیلات رسمی)",
                      "9:00 الی (12:30 به جز تعطیلات رسمی(",
                      "9:00 الی )12:30 به جز تعطیلات رسمی",
                      "9:00 الی 12:30 به جز تعطیلات رسمی(",
                      "9:00 الی ))12:30 به جز تعطیلات رسمی((",
                      "9:00 الی )12:30:01 به جز تعطیلات رسمی(",
                      "9:00:01 الی )12:30 به جز تعطیلات رسمی(",
                      "9:00 الی )12:30 به جز تعطیلات رسمی( یا 13:00",
                      "9:00 الی 12:30 یا 24:00 به جز تعطیلات رسمی",
                      "9:00 الی 12:30 یا 12:99 به جز تعطیلات رسمی",
                      "9:00 الی 12:30 یا 123:00 به جز تعطیلات رسمی",
                      "9:00 الی 12:30 یا 9:0 به جز تعطیلات رسمی",
                      "9:00 الی )13:60 به جز تعطیلات رسمی(",
                      "9:00 الی )8:30 به جز تعطیلات رسمی("):
            with self.subTest(value=value):
                self.assertEqual(app.single_range("شنبه تا چهارشنبه " + value + " روز و ساعات معاملاتی"), [])

    def assert_no_stock_heading_match(self, text):
        result = app.extract_clues(text, 2)
        self.assertFalse(result["hours_rows"][0]["scope_heading_match"])
        self.assertIsNone(result["hours_rows"][0]["scope_heading_basis"])
        self.assertNotEqual(result["classification"], "REGULAR_RULE_CANDIDATE")

    def test_issuer_must_match_all_three_locations(self):
        for text in (STOCK_TEXT.replace("شرکت آزمایشی نمونه )نمادک(", "شرکت دیگر نمونه )نمادک("),
                     STOCK_TEXT.replace("آزمایشی نمونه نام شرکت", "دیگر نمونه نام شرکت"),
                     STOCK_TEXT.replace(STOCK_SCOPE, STOCK_SCOPE.replace("آزمایشی نمونه", "دیگر نمونه")),
                     STOCK_TEXT.replace(STOCK_SCOPE, STOCK_SCOPE.replace("آزمایشی نمونه", "آزمایشی نمونه دیگر")),
                     STOCK_TEXT.replace(")نمادک(", ")نماددیگر("),
                     STOCK_TEXT.replace(")نمادک(", "نمادک"),
                     STOCK_TEXT.replace(")نمادک(", ")نمادک)")):
            with self.subTest(text=text):
                self.assert_no_stock_heading_match(text)

    def test_issuer_requires_unique_valid_row(self):
        for name_rows in ("",
                          "آزمایشی نمونه نام شرکت\nدیگر نمونه نام شرکت\n",
                          "آزمایشی نمونه نام شرکت\nآزمایشی نمونه نام شرکت\n",
                          "آزمایشی نمونه نام شرکت\n" + "ا"*200 + " نام شرکت\n",
                          "آزمایشی نمونه\ufffd نام شرکت\n"):
            with self.subTest(name_rows=name_rows):
                self.assert_no_stock_heading_match(STOCK_TEXT.replace("آزمایشی نمونه نام شرکت\n", name_rows))

    def test_issuer_title_must_match_series_expiry_month_and_year(self):
        for replacement in ("اسفند ماه سال 1405", "بهمن ماه سال 1406"):
            self.assert_no_stock_heading_match(STOCK_TEXT.replace(STOCK_TITLE,
                    STOCK_TITLE.replace("بهمن ماه سال 1405", replacement)))
            self.assert_no_stock_heading_match(STOCK_TEXT.replace(STOCK_SCOPE,
                    STOCK_SCOPE.replace("بهمن ماه سال 1405", replacement)))
        self.assert_no_stock_heading_match(STOCK_TEXT.replace("1405/11/11 دوره معاملاتی",
                                                               "1405/12/11 دوره معاملاتی"))

    def test_no_binding_from_unrelated_nearby_text(self):
        for heading in ("اطلاعات قراردادهای اختیار معامله سهام شرکت آزمایشی نمونه\n",
                        "سایر مشخصات قراردادهای اختیار معامله سهام شرکت دیگر\n"
                        "متن عمومی آزمایشی نمونه نمادک\n",
                        STOCK_SCOPE + STOCK_SCOPE.replace("آزمایشی نمونه", "دیگر نمونه")):
            self.assert_no_stock_heading_match(STOCK_TEXT.replace(STOCK_SCOPE, heading))

    def test_title_and_heading_cannot_include_other_series(self):
        self.assert_no_stock_heading_match(STOCK_TEXT.replace(STOCK_TITLE,
                    STOCK_TITLE.replace("سال 1405\n", "سال 1405 و اسفند\n")))
        self.assert_no_stock_heading_match(STOCK_TEXT.replace(STOCK_SCOPE,
                    STOCK_SCOPE.replace("میباشد:\n", "میباشد: و شرکت دیگر\n")))

    def test_loss_on_other_page_preserves_clues_but_blocks_regular(self):
        text = STOCK_TEXT.replace("تاریخ1405", "متن\ufffd\nتاریخ1405", 1) + "فرمول \ufffd\ufffd\f"
        result = app.extract_clues(text, 3)
        self.assertEqual(result["hours_rows"][0]["ranges"], ["09:00-12:30"])
        self.assertTrue(result["hours_rows"][0]["scope_heading_match"])
        self.assertIn("LOSSY_TEXT_REVIEW_REQUIRED", result["reasons"])
        self.assertEqual(result["lossy_text_pages"],
                         [{"page": 1, "replacement_count": 1}, {"page": 3, "replacement_count": 2}])
        self.assertEqual(result["classification"], "PARTIAL_OR_AMBIGUOUS_CLUES")

    def test_loss_in_hours_row_cannot_yield_range(self):
        for replacement in ("9:00\ufffd", "9:\ufffd00", "12:30\ufffd"):
            value = STOCK_TEXT.replace("9:00", replacement)
            result = app.extract_clues(value, 2)
            row = result["hours_rows"][0]
            self.assertEqual(row["ranges"], [])
            self.assertTrue(row["lossy_row"])
            self.assertTrue(row["ambiguous"])
            self.assertFalse(row["scope_heading_match"])

    def test_loss_in_title_or_heading_cannot_bind(self):
        for text in (STOCK_TEXT.replace("شرکت آزمایشی نمونه )نمادک(", "شرکت آزمایشی\ufffd نمونه )نمادک("),
                     STOCK_TEXT.replace(STOCK_SCOPE, STOCK_SCOPE.replace("آزمایشی", "آزمایشی\ufffd"))):
            self.assert_no_stock_heading_match(text)

    def test_stock_fallback_does_not_infer_multiple_series(self):
        value = (STOCK_TITLE + STOCK_SERIES + "\f"
                 + STOCK_SERIES.replace("1405/11/11", "1405/12/11") + "\f"
                 + STOCK_SCOPE + STOCK_HOURS + "\f")
        result = app.extract_clues(value, 3)
        self.assertFalse(result["hours_rows"][0]["scope_heading_match"])
        self.assertNotEqual(result["classification"], "REGULAR_RULE_CANDIDATE")

    def test_explicit_stock_symbol_cannot_override_wrong_expiry(self):
        explicit = STOCK_SCOPE.replace("آزمایشی نمونه", "آزمایشی نمونه نمادک")
        for expiry in ("اسفند ماه سال 1405", "بهمن ماه سال 1406"):
            self.assert_no_stock_heading_match(STOCK_TEXT.replace(
                STOCK_SCOPE, explicit.replace("بهمن ماه سال 1405", expiry)))

    def test_explicit_stock_symbol_cannot_override_wrong_issuer(self):
        explicit = STOCK_SCOPE.replace("آزمایشی نمونه", "آزمایشی نمونه نمادک")
        for heading in (explicit.replace("آزمایشی نمونه", "دیگر نمونه"),
                        explicit.replace("آزمایشی نمونه", "آزمایشی نمونه دیگر"),
                        explicit):
            text = STOCK_TEXT.replace(STOCK_SCOPE, heading)
            if heading == explicit:
                # The heading itself agrees with the title but not the table.
                text = text.replace("آزمایشی نمونه نام شرکت", "دیگر نمونه نام شرکت")
            self.assert_no_stock_heading_match(text)

    def test_parentheses_and_other_prefix_must_match_entire_hours_row(self):
        for value in (")9:00 الی 12:30 به جز تعطیلات رسمی",
                      "(9:00 الی 12:30 به جز تعطیلات رسمی",
                      ")9:00 الی 12:30 (به جز تعطیلات رسمی)",
                      ")9:00 الی )12:30 به جز تعطیلات رسمی(",
                      "توقف 9:00 الی 12:30 به جز تعطیلات رسمی",
                      "9:00 الی 12:30 به جز تعطیلات رسمی روز و ساعات معاملاتی سایر بازارها"):
            with self.subTest(value=value):
                line = "شنبه تا چهارشنبه " + value
                if "روز و ساعات معاملاتی" not in line:
                    line += " روز و ساعات معاملاتی"
                result = app.extract_clues(STOCK_TEXT.replace(STOCK_HOURS, line + "\n"), 2)
                row = result["hours_rows"][0]
                self.assertEqual(row["ranges"], [])
                self.assertTrue(row["ambiguous"])
                self.assertFalse(row["scope_heading_match"])
                self.assertNotEqual(result["classification"], "REGULAR_RULE_CANDIDATE")

    def test_mixed_fund_and_stock_heading_cannot_bind(self):
        for heading in (SCOPE.rstrip() + " و سهام شرکت دیگر نمونه\n",
                        SCOPE.rstrip() + " و صندوق دیگری\n"):
            result = app.extract_clues(TEXT.replace(SCOPE, heading), 3)
            self.assertFalse(result["hours_rows"][0]["scope_heading_match"])
            self.assertNotEqual(result["classification"], "REGULAR_RULE_CANDIDATE")

    def test_explicit_fund_expiry_must_cover_all_listed_series(self):
        for suffix in ("در سررسید بهمن ماه سال 1405",
                       "در سررسیدهای بهمن و اسفند ماه سال 1406",
                       "در سررسیدهای بهمن و دی ماه سال 1405",
                       "در سررسیدهای بهمن و بهمن ماه سال 1405",
                       "در سررسید نامشخص"):
            result = app.extract_clues(TEXT.replace(SCOPE, SCOPE.rstrip() + " " + suffix + "\n"), 3)
            self.assertFalse(result["hours_rows"][0]["scope_heading_match"])
            self.assertNotEqual(result["classification"], "REGULAR_RULE_CANDIDATE")

    def test_explicit_fund_expiry_can_match_grouped_series(self):
        for expiry in ("بهمن و اسفند ماه سال 1405",
                       "بهمن ماه سال 1405 و اسفند ماه سال 1405"):
            heading = SCOPE.rstrip() + " در سررسیدهای " + expiry + " به شرح جدول زیر میباشد:\n"
            result = app.extract_clues(TEXT.replace(SCOPE, heading), 3)
            self.assertEqual(result["classification"], "REGULAR_RULE_CANDIDATE")

    def assert_no_fund_scope_match(self, text, count=3):
        result = app.extract_clues(text, count)
        self.assertFalse(result["hours_rows"][0]["scope_heading_match"])
        self.assertIsNone(result["hours_rows"][0]["scope_heading_basis"])
        self.assertNotEqual(result["classification"], "REGULAR_RULE_CANDIDATE")

    def test_fund_heading_explicit_conflicting_ticker_cannot_bind(self):
        for suffix in (" اول فرابورس (نماددیگر)", " اول فرابورس )نماددیگر(",
                       " (امتیاز) (نماددیگر)", " (امتیاز", " امتیاز)"):
            with self.subTest(suffix=suffix):
                self.assert_no_fund_scope_match(TEXT.replace(SCOPE, SCOPE.rstrip() + suffix + "\n"))

    def test_fund_launch_conflicting_ticker_or_name_cannot_bind(self):
        for suffix in (" دیگر (نماددیگر)", " امتیاز اول فرابورس (نماددیگر)",
                       "\nدیگر )نماددیگر(", " امتیاز اول فرابورس (امتیاز)"):
            with self.subTest(suffix=suffix):
                # Last variant has a different full fund name in the table;
                # agreement on a token or ticker alone must not replace it.
                title = HEADER.rstrip() + suffix + "\n"
                heading = SCOPE if "اول فرابورس (امتیاز)" not in suffix else SCOPE.replace(
                    "امتیاز", "امتیاز دوم فرابورس (امتیاز)")
                self.assert_no_fund_scope_match(TEXT.replace(HEADER, title).replace(SCOPE, heading))

    def test_split_fund_expiry_is_not_treated_as_unrestricted(self):
        for delimiter in ("سر رسید", "سر رسیدهای", "سر\u200cرسیدهای"):
            for label in ("دی ماه سال 1406", "بهمن و اسفند ماه سال 1406"):
                with self.subTest(delimiter=delimiter, label=label):
                    self.assert_no_fund_scope_match(TEXT.replace(
                        SCOPE, SCOPE.rstrip() + " در " + delimiter + " " + label + "\n"))

    def test_joined_mixed_scope_markers_still_block_fund_binding(self):
        for other in ("و سهام\u200cشرکت دیگر", "و سهامشرکت دیگر", "و صندوق\u200cدیگر",
                      "و\u200cسهام\u200cشرکت\u200cدیگر", "و\u200cسهام"):
            with self.subTest(other=other):
                heading = SCOPE.rstrip() + " " + other + "\n"
                self.assert_no_fund_scope_match(TEXT.replace(SCOPE, heading))
                title = HEADER.rstrip() + " امتیاز " + other + "\n"
                self.assert_no_fund_scope_match(TEXT.replace(HEADER, title).replace(SCOPE, heading))

    def test_invalid_additional_period_row_is_not_silently_discarded(self):
        for extra in ("1405/10/09 لغایت 1405/12/31 دوره معاملاتی",
                      "نامشخص دوره معاملاتی", "دوره معاملاتی",
                      "1405/10/09 لغایت 1405/12/31 دوره معاملاتی توضیح",
                      "دوره معاملاتی نامشخص"):
            with self.subTest(extra=extra):
                result = app.extract_clues(TEXT.replace(SERIES_A, SERIES_A + extra + "\n"), 3)
                self.assertIn("MALFORMED_SERIES_ROW", result["reasons"])
                self.assertNotEqual(result["classification"], "REGULAR_RULE_CANDIDATE")
                self.assertFalse(result["hours_rows"][0]["scope_heading_match"])

    def test_invalid_additional_symbol_row_is_not_silently_discarded(self):
        for extra in ("??? نماد معاملاتی دارایی پایه",
                      "نماد معاملاتی دارایی پایه",
                      "??? نماد معاملاتی دارایی پایه توضیح",
                      "نماد معاملاتی دارایی پایه ???",
                      "ا"*1025 + " نماد معاملاتی دارایی پایه"):
            with self.subTest(extra=extra):
                result = app.extract_clues(TEXT.replace(SERIES_A, SERIES_A + extra + "\n"), 3)
                self.assertIn("MALFORMED_SERIES_ROW", result["reasons"])
                self.assertNotEqual(result["classification"], "REGULAR_RULE_CANDIDATE")
                self.assertFalse(result["hours_rows"][0]["scope_heading_match"])

    def test_duplicate_valid_series_rows_are_ambiguous(self):
        for repeat in SERIES_A.splitlines():
            result = app.extract_clues(TEXT.replace(SERIES_A, SERIES_A + repeat + "\n"), 3)
            self.assertIn("UNPAIRED_OR_AMBIGUOUS_SERIES_ROW", result["reasons"])
            self.assertNotEqual(result["classification"], "REGULAR_RULE_CANDIDATE")
            self.assertFalse(result["hours_rows"][0]["scope_heading_match"])

    def test_malformed_series_on_other_page_blocks_scope(self):
        text = HEADER + SERIES_A + "\f" + SERIES_B + "\f??? نماد معاملاتی دارایی پایه\f" + SCOPE + HOURS + "\f"
        result = app.extract_clues(text, 4)
        self.assertIn("MALFORMED_SERIES_ROW", result["reasons"])
        self.assertFalse(result["hours_rows"][0]["scope_heading_match"])
        self.assertNotEqual(result["classification"], "REGULAR_RULE_CANDIDATE")

    def test_named_fund_with_consistent_title_heading_and_ticker_binds(self):
        for symbol_field in ("(امتیاز)", ")امتیاز("):
            title = HEADER.rstrip() + "\nامتیاز اول فرابورس " + symbol_field + "\n"
            heading = SCOPE.rstrip() + " اول فرابورس " + symbol_field + " در سر رسیدهای بهمن و اسفند ماه سال 1405\n"
            result = app.extract_clues(TEXT.replace(HEADER, title).replace(SCOPE, heading), 3)
            self.assertEqual(result["classification"], "REGULAR_RULE_CANDIDATE")
            self.assertTrue(result["hours_rows"][0]["scope_heading_match"])

    def test_named_fund_consistent_plain_title_and_heading_binds(self):
        title = HEADER.rstrip() + " امتیاز اول فرابورس\n"
        heading = SCOPE.rstrip() + " اول فرابورس\n"
        result = app.extract_clues(TEXT.replace(HEADER, title).replace(SCOPE, heading), 3)
        self.assertEqual(result["classification"], "REGULAR_RULE_CANDIDATE")

    def test_present_fund_name_row_must_not_contradict_titles(self):
        title = HEADER.rstrip() + " امتیاز اول فرابورس (امتیاز)\n"
        heading = SCOPE.rstrip() + " اول فرابورس (امتیاز)\n"
        named = TEXT.replace(HEADER, title).replace(SCOPE, heading)
        valid = named.replace(SERIES_A, "صندوق امتیاز اول فرابورس نام صندوق\n" + SERIES_A)
        self.assertEqual(app.extract_clues(valid, 3)["classification"], "REGULAR_RULE_CANDIDATE")
        for row in ("صندوق دیگر نام صندوق", "امتیاز اول فرابورس (نماددیگر) نام صندوق",
                    "نام صندوق"):
            self.assert_no_fund_scope_match(named.replace(SERIES_A, row + "\n" + SERIES_A))

    def test_generic_fund_title_requires_explicit_ticker_or_bare_symbol(self):
        long_name = SCOPE.rstrip() + " اول فرابورس"
        self.assert_no_fund_scope_match(TEXT.replace(SCOPE, long_name + "\n"))
        confirmed = TEXT.replace(SCOPE, long_name + " (امتیاز)\n")
        self.assertEqual(app.extract_clues(confirmed, 3)["classification"], "REGULAR_RULE_CANDIDATE")

    def test_malformed_stock_row_blocks_scope_too(self):
        for extra in ("??? نماد معاملاتی دارایی پایه",
                      "1405/10/12 لغایت 1405/12/31 دوره معاملاتی"):
            result = app.extract_clues(STOCK_TEXT.replace(STOCK_SERIES, STOCK_SERIES + extra + "\n"), 2)
            self.assertIn("MALFORMED_SERIES_ROW", result["reasons"])
            self.assertFalse(result["hours_rows"][0]["scope_heading_match"])
            self.assertNotEqual(result["classification"], "REGULAR_RULE_CANDIDATE")

    def test_observed_fund_layout_preserves_both_series_and_hours(self):
        title = HEADER.rstrip() + (
            "\nسرمایه گذاری امتیاز اول (امتیاز) در سررسیدهای بهمن ماه و اسفند ماه سال 1405\n"
            "به اطالع متقاضیان محترم میرساند\n")
        heading = ("سایر مشخصات نمادهای قراردادهای اختیار معامله خرید و فروش "
                   "واحدهای سرمایه گذاری صندوق سرمایه گذاری امتیاز اول در سررسیدهای "
                   "بهمن ماه و اسفند ماه سال 1405به شرح جدول زیر میباشد:\n")
        footnote = "* منظور از نحوه درج ،حداقل تعداد قراردادها طی دوره معاملاتی است\n"
        explanatory = ".1پس از پایان دوره معاملاتی قراردادهای اختیار معامله ،اطلاعات تکمیلی\n"
        text = (title + SERIES_A + "\f" + SERIES_B + footnote + "\f" + heading
                + "1,000 اندازه قرارداد (واحد)\n" + HOURS + "\f" + explanatory + "\f")
        result = app.extract_clues(text, 4)
        self.assertEqual(result["classification"], "REGULAR_RULE_CANDIDATE")
        self.assertEqual(len(result["series_candidates"]), 2)
        self.assertEqual(result["hours_rows"][0]["ranges"], ["09:00-12:30"])
        self.assertTrue(result["hours_rows"][0]["scope_heading_match"])

    def test_observed_stock_layout_preserves_clues_but_lossy_review(self):
        footnote = "* منظور از نحوه درج ،حداقل تعداد قراردادها طی دوره معاملاتی است\n"
        explanatory = ".1پس از پایان دوره معاملاتی قراردادهای اختیار معامله ،اطلاعات تکمیلی\n"
        text = (STOCK_TITLE + STOCK_SERIES + footnote + "\f" + STOCK_SCOPE
                + "1,675 اندازه قرارداد )سهم(\n" + STOCK_HOURS + "\f"
                + explanatory + "متن\ufffd\f")
        result = app.extract_clues(text, 3)
        self.assertEqual(result["classification"], "PARTIAL_OR_AMBIGUOUS_CLUES")
        self.assertEqual(result["reasons"], ["LOSSY_TEXT_REVIEW_REQUIRED"])
        self.assertEqual(len(result["series_candidates"]), 1)
        self.assertEqual(result["hours_rows"][0]["ranges"], ["09:00-12:30"])
        self.assertTrue(result["hours_rows"][0]["scope_heading_match"])

    def test_unrelated_section_cannot_inherit_preceding_heading(self):
        for other in ("جدول زمان معامله برای قراردادهای دیگر\n",
                      "اطلاعات بازار سهام دیگر\n",
                      "سایر اطلاعات قراردادهای دیگر\n",
                      "جدول بازار دیگر\n1675 سهم اندازه قرارداد\nاروپایی سبک اعمال\n"):
            with self.subTest(other=other):
                self.assert_no_stock_heading_match(STOCK_TEXT.replace(STOCK_SCOPE, STOCK_SCOPE + other))
                result = app.extract_clues(TEXT.replace(SCOPE, SCOPE + other), 3)
                self.assertFalse(result["hours_rows"][0]["scope_heading_match"])
                self.assertNotEqual(result["classification"], "REGULAR_RULE_CANDIDATE")

    def test_explicit_stock_symbol_with_full_consistent_scope_still_binds(self):
        for ticker in ("نمادک", "(نمادک)", ")نمادک("):
            heading = STOCK_SCOPE.replace("آزمایشی نمونه", "آزمایشی نمونه " + ticker)
            result = app.extract_clues(STOCK_TEXT.replace(STOCK_SCOPE, heading), 2)
            self.assertEqual(result["classification"], "REGULAR_RULE_CANDIDATE")
            self.assertEqual(result["hours_rows"][0]["scope_heading_basis"], "SYMBOL_IN_HEADING")

    def test_known_table_details_preserve_adjacency(self):
        details = "1675 سهم اندازه قرارداد\nاروپایی سبک اعمال\n"
        result = app.extract_clues(STOCK_TEXT.replace(STOCK_SCOPE, STOCK_SCOPE + details), 2)
        self.assertEqual(result["classification"], "REGULAR_RULE_CANDIDATE")
        result = app.extract_clues(TEXT.replace(SCOPE, SCOPE + details), 3)
        self.assertEqual(result["classification"], "REGULAR_RULE_CANDIDATE")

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
