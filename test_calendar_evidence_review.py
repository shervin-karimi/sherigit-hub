"""Offline regression: inputs are synthetic unless explicitly described by the test."""
from contextlib import redirect_stdout, redirect_stderr
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import calendar_evidence_review as app


BODY = b"%PDF-1.7\nSynthetic research fixture, not an actual PDF or exchange notice.\n"
DIGEST = sha256(BODY).hexdigest()


def scope(*, venue="ifb", category="fund", symbol="امتیاز", expiry="2027-01-25", phase="trading_hours"):
    return {"venue": venue, "instrument_type": "option", "underlying_category": category,
            "underlying_symbol": symbol, "series_expiry": expiry, "trading_phase": phase}


def claim(record_id="rule-a", **changes):
    base = {"record_id": record_id, "source_kind": "published_document",
            "publisher_id": "ifb", "origin_publisher_id": "ifb",
            "notice_id": "12222/الف/05",
            "source_url": "https://www.ifb.ir/GetFiles/GetAnnouncmentFile.aspx?file=26213",
            "document_sha256": DIGEST, "artifact": "notice-26213.pdf",
            "published_on": "2026-12-27", "retrieved_at": "2026-12-29T05:11:23+00:00",
            "valid_from": "2026-12-30", "valid_until": "2027-01-25",
            "scope": scope(), "kind": "regular_rule", "hours": ["09:00-12:30"],
            "weekdays": [0, 1, 2, 5, 6], "related_record_ids": []}
    return {**base, **changes}


def packet(*claims, target=None, requested_day="2026-12-30",
           as_of="2026-12-29T05:12:00Z"):
    return {"schema_version": 1, "as_of": as_of, "requested_day": requested_day,
            "target": target or scope(), "claims": list(claims)}


class ReviewTests(unittest.TestCase):
    def setUp(self):
        for name in ("socket.socket", "socket.getaddrinfo", "socket.create_connection"):
            guard = patch(name, side_effect=AssertionError("network forbidden"))
            mock = guard.start()
            self.addCleanup(guard.stop)
            self.addCleanup(mock.assert_not_called)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.artifact = self.root / "notice-26213.pdf"
        self.artifact.write_bytes(BODY)

    def verify_flags(self, result):
        for row in [result, *result.get("applicable", [])]:
            for key, value in app.FLAGS.items():
                self.assertIs(row[key], value)
        self.assertNotIn("sessions", result)
        self.assertNotIn("proposed_hours", result)
        self.assertTrue(result["manual_review"])

    def review(self, *claims, **kwargs):
        result = app.review(packet(*claims, **kwargs), self.root)
        self.verify_flags(result)
        return result

    def test_hash_match_rule_never_dated_session(self):
        r = self.review(claim())
        self.assertEqual(r["status"], "REGULAR_RULE_ONLY")
        self.assertEqual(r["applicable"][0]["artifact_status"], "HASH_MATCH")
        self.assertEqual(r["applicable"][0]["hours_claimed"], ["09:00-12:30"])
        self.assertEqual(r["provenance"]["independence"], "UNVERIFIED")
        self.assertEqual(r["applicable"][0]["issues"], [])

    def test_empty(self):
        self.assertEqual(self.review()["status"], "UNKNOWN")

    def test_split_categories(self):
        stock = claim("stock-a", scope=scope(category="stock", symbol=None, expiry=None),
                      hours=["09:00-13:00"])
        r = self.review(claim(), stock)
        self.assertEqual(r["status"], "REGULAR_RULE_ONLY")
        self.assertEqual(r["excluded"][0]["record_id"], "stock-a")
        self.assertIn("underlying_category_mismatch", r["excluded"][0]["reasons"])

    def test_venue_mismatch(self):
        tse = claim("tse-a", scope=scope(venue="tse"),
                    publisher_id="tse", origin_publisher_id="tse",
                    source_url="https://www.tse.ir/notices/5")
        r = self.review(claim(), tse)
        self.assertIn("venue_mismatch", r["excluded"][0]["reasons"])

    def test_instrument_scope_not_supported(self):
        value = claim()
        value["scope"]["instrument_type"] = "stock"
        with self.assertRaises(app.ReviewError):
            self.review(value)

    def test_same_category_other_symbol(self):
        r = self.review(claim("other", scope=scope(symbol="اهرم")))
        self.assertEqual(r["status"], "UNKNOWN")
        self.assertIn("underlying_symbol_mismatch", r["excluded"][0]["reasons"])

    def test_expiry_mismatch(self):
        r = self.review(claim("other", scope=scope(expiry="2027-02-21")))
        self.assertIn("series_expiry_mismatch", r["excluded"][0]["reasons"])

    def test_fund_specific_not_category_wide(self):
        r = self.review(claim(), target=scope(symbol=None, expiry=None))
        self.assertEqual(r["status"], "UNKNOWN")

    def test_category_rule_applies_to_explicit_target_not_other_category(self):
        r = self.review(claim(scope=scope(symbol=None, expiry=None)))
        self.assertEqual(r["status"], "REGULAR_RULE_ONLY")

    def test_hours_phase_not_continuous(self):
        r = self.review(claim(), target=scope(phase="continuous"))
        self.assertEqual(r["status"], "UNKNOWN")
        self.assertIn("trading_phase_mismatch", r["excluded"][0]["reasons"])

    def test_arabic_persian_symbol_and_notice_digits(self):
        r = self.review(claim(scope=scope(symbol="امتياز"), notice_id="۱۲۲۲۲/الف/۰۵"),
                        claim("rule-b"))
        self.assertEqual(len(r["applicable"]), 2)
        self.assertEqual(r["provenance"]["shared_notice_claims"], [["rule-a", "rule-b"]])

    def test_expiry_without_symbol(self):
        with self.assertRaises(app.ReviewError):
            self.review(claim(scope=scope(symbol=None)))

    def test_after_expiry_request(self):
        with self.assertRaises(app.ReviewError):
            self.review(claim(), requested_day="2027-01-26")

    def test_before_effective_date(self):
        r = self.review(claim(), requested_day="2026-12-29")
        self.assertEqual(r["status"], "UNKNOWN")
        self.assertIn("outside_validity", r["excluded"][0]["reasons"])

    def test_weekday_is_not_closure_or_session_creation(self):
        r = self.review(claim(), requested_day="2026-12-31")  # Thursday
        self.assertEqual(r["status"], "UNKNOWN")
        self.assertIn("outside_claimed_weekdays_not_proof_of_closure", r["excluded"][0]["reasons"])

    def test_hours_conflict(self):
        alt = claim("rule-b", hours=["09:00-13:00"], notice_id="12223/الف/05")
        r = self.review(claim(), alt)
        self.assertEqual(r["status"], "CONFLICTING_EVIDENCE")
        self.assertIn("DIFFERENT_APPLICABLE_HOUR_CLAIMS", r["issues"])
        self.assertEqual(len(r["applicable"]), 2)

    def test_adjoining_claims_are_equivalent(self):
        r = self.review(claim(), claim("rule-b", hours=["11:00-12:30", "09:00-11:00"]))
        self.assertEqual(r["status"], "REGULAR_RULE_ONLY")

    def test_real_gap_is_conflict(self):
        r = self.review(claim(), claim("rule-b", hours=["09:00-11:00", "11:01-12:30"]))
        self.assertEqual(r["status"], "CONFLICTING_EVIDENCE")

    def test_broader_and_narrower_conflict_preserved(self):
        broad = claim("broad", scope=scope(symbol=None, expiry=None), hours=["09:00-13:00"])
        r = self.review(claim(), broad)
        self.assertEqual(r["status"], "CONFLICTING_EVIDENCE")

    def test_dated_session_is_still_non_authorizing(self):
        dated = claim(kind="dated_session", valid_until="2026-12-30", weekdays=[])
        r = self.review(dated)
        self.assertEqual(r["status"], "DATED_CLAIMS_REVIEW_REQUIRED")

    def test_dated_closure_overrides_neither_rule_nor_authority(self):
        closed = claim("closed", kind="dated_closure", valid_until="2026-12-30",
                       weekdays=[], hours=[])
        r = self.review(claim(), closed)
        self.assertEqual(r["status"], "RESTRICTION_REQUIRES_REVIEW")
        self.assertEqual(len(r["applicable"]), 2)

    def test_closure_vs_dated_session(self):
        closed = claim("closed", kind="dated_closure", valid_until="2026-12-30",
                       weekdays=[], hours=[])
        opened = claim(kind="dated_session", valid_until="2026-12-30", weekdays=[])
        r = self.review(opened, closed)
        self.assertEqual(r["status"], "CONFLICTING_EVIDENCE")
        self.assertIn("DATED_SESSION_VS_RESTRICTION", r["issues"])

    def test_all_phases_suspension_applies_but_not_other_market(self):
        suspension = claim("suspension", kind="suspension", weekdays=[], hours=[],
                           scope=scope(phase="all_phases", expiry=None), valid_until=None)
        r = self.review(claim(), suspension)
        self.assertEqual(r["status"], "RESTRICTION_REQUIRES_REVIEW")
        self.assertEqual(len(r["applicable"]), 2)
        self.assertEqual(self.review(suspension, target=scope(category="stock"))["status"], "UNKNOWN")

    def test_reopening_does_not_remove_suspension(self):
        suspension = claim("suspension", kind="suspension", weekdays=[], hours=[])
        reopen = claim("reopening", kind="reopening", weekdays=[], hours=[],
                       valid_until="2026-12-30", related_record_ids=["suspension"])
        self.assertEqual(self.review(suspension, reopen)["status"], "CONFLICTING_EVIDENCE")
        self.assertEqual(self.review(reopen)["status"], "REOPENING_REQUIRES_REVIEW")

    def test_amendment_never_silently_supersedes(self):
        amended = claim("amended", kind="amendment", weekdays=[], hours=["09:00-13:00"],
                        related_record_ids=["rule-a"])
        r = self.review(claim(), amended)
        self.assertEqual(r["status"], "CONFLICTING_EVIDENCE")
        self.assertEqual(r["applicable"][0]["relations"][0]["reason"], "RELATION_UNVERIFIED")
        r = self.review(amended)
        self.assertEqual(r["status"], "AMENDMENT_REQUIRES_REVIEW")
        self.assertEqual(r["applicable"][0]["relations"][0]["reason"], "UNKNOWN_REFERENCE")

    def test_wrong_scope_amendment_reference(self):
        other = claim("rule-a", scope=scope(symbol="اهرم"))
        amended = claim("amended", kind="amendment", weekdays=[], hours=["09:00-13:00"],
                        related_record_ids=["rule-a"])
        r = self.review(other, amended)
        self.assertEqual(r["applicable"][0]["relations"][0]["reason"],
                         "REFERENCE_SCOPE_OR_ORIGIN_MISMATCH")

    def test_future_retrieval_and_publication(self):
        r = self.review(claim(published_on="2026-12-31", retrieved_at="2026-12-30T00:00:00Z"))
        self.assertEqual(r["status"], "STALE_OR_INCONSISTENT_EVIDENCE")
        self.assertTrue({"FUTURE_PUBLICATION", "PUBLICATION_AFTER_RETRIEVAL", "FUTURE_RETRIEVAL"}
                        <= set(r["applicable"][0]["issues"]))

    def test_tehran_publication_date_boundary(self):
        r = self.review(claim(published_on="2026-12-29", retrieved_at="2026-12-28T21:00:00Z"))
        self.assertNotIn("PUBLICATION_AFTER_RETRIEVAL", r["applicable"][0]["issues"])

    def test_retrieval_age_threshold(self):
        source = claim(retrieved_at="2026-12-28T05:12:00Z")
        self.assertEqual(self.review(source)["status"], "REGULAR_RULE_ONLY")
        source["retrieved_at"] = "2026-12-28T05:11:59Z"
        self.assertEqual(self.review(source)["status"], "STALE_OR_INCONSISTENT_EVIDENCE")

    def test_stale_conflict_not_hidden(self):
        r = self.review(claim(), claim("stale", retrieved_at="2026-12-27T12:00:00Z",
                                       hours=["09:00-13:00"]))
        self.assertEqual(r["status"], "CONFLICTING_EVIDENCE")
        stale = next(row for row in r["applicable"] if row["record_id"] == "stale")
        self.assertIn("RETRIEVAL_AGE_WARNING", stale["issues"])

    def test_open_ended_validity_warning(self):
        r = self.review(claim(valid_until=None))
        self.assertIn("OPEN_ENDED_VALIDITY", r["applicable"][0]["issues"])

    def test_expiration_warning_even_for_historical_query(self):
        r = self.review(claim(), as_of="2027-01-26T05:12:00Z")
        self.assertIn("EXPIRED_AT_REVIEW", r["applicable"][0]["issues"])

    def test_no_artifact_no_evidence(self):
        r = app.review(packet(claim()))
        self.verify_flags(r)
        self.assertEqual(r["status"], "INSUFFICIENT_EVIDENCE")
        self.assertEqual(r["applicable"][0]["artifact_status"], "NOT_CHECKED")
        r = self.review(claim(artifact=None))
        self.assertEqual(r["applicable"][0]["artifact_status"], "NOT_PROVIDED")

    def test_hash_mismatch(self):
        self.artifact.write_bytes(b"other")
        r = self.review(claim())
        self.assertEqual(r["status"], "INSUFFICIENT_EVIDENCE")
        self.assertIn("ARTIFACT_HASH_MISMATCH", r["issues"])

    def test_artifact_missing_symlink_hardlink_rejected(self):
        self.artifact.unlink()
        self.assertEqual(self.review(claim())["applicable"][0]["artifact_status"], "UNREADABLE_OR_UNSAFE")
        target = self.root / "other.pdf"
        target.write_bytes(BODY)
        self.artifact.symlink_to(target)
        self.assertEqual(self.review(claim())["applicable"][0]["artifact_status"], "UNREADABLE_OR_UNSAFE")
        self.artifact.unlink()
        self.artifact.hardlink_to(target)
        self.assertEqual(self.review(claim())["applicable"][0]["artifact_status"], "UNREADABLE_OR_UNSAFE")

    def test_republication_not_independent(self):
        pub = claim("republished", source_kind="republication", publisher_id="news",
                    source_url="https://news.example/notice/123")
        r = self.review(claim(), pub)
        self.assertEqual(r["provenance"]["shared_notice_claims"], [["republished", "rule-a"]])
        self.assertEqual(r["provenance"]["shared_document_claims"], [["republished", "rule-a"]])
        self.assertEqual(r["provenance"]["independence"], "UNVERIFIED")
        self.assertEqual(self.review(pub)["status"], "INSUFFICIENT_EVIDENCE")

    def test_same_digest_with_conflicting_claimed_origins(self):
        pub = claim("wrong-origin", source_kind="republication", publisher_id="news",
                    origin_publisher_id="other", source_url="https://news.example/notice/123")
        r = self.review(claim(), pub)
        self.assertIn("SAME_DIGEST_DIFFERENT_CLAIMED_ORIGINS", r["issues"])
        self.assertEqual(r["status"], "INSUFFICIENT_EVIDENCE")

    def test_malformed_claims(self):
        for changes in ({"hours": ["09:00-12:30", "12:00-13:00"]},
                        {"hours": ["09:00-09:00"]}, {"hours": ["9:00-12:30"]},
                        {"hours": ["09:00:30-12:30"]}, {"hours": ["09:00-24:00"]},
                        {"weekdays": [True]}, {"weekdays": [5, 5]},
                        {"kind": "dated_session", "weekdays": []},
                        {"kind": "amendment", "weekdays": []},
                        {"valid_from": "2026-02-30"}, {"valid_until": "2026-12-20"},
                        {"retrieved_at": "2026-12-29T05:11:23"},
                        {"retrieved_at": "2026-12-29T05:11:23-00:00"},
                        {"execution_eligible": True}, {"published_on": None},
                        {"document_sha256": "bad"}, {"artifact": "../notice-26213.pdf"},
                        {"artifact": "notice-26214.pdf"}, {"publisher_id": "other"},
                        {"source_url": "https://evil.example/Notice/5"},
                        {"source_url": "https://www.ifb.ir/"},
                        {"source_url": "https://user:pw@www.ifb.ir/doc"},
                        {"source_url": "https://www.ifb.ir/doc?token=bad"},
                        {"source_url": "https://www.ifb.ir/doc#fragment"}):
            with self.subTest(changes=changes), self.assertRaises(app.ReviewError):
                self.review(claim(**changes))

    def test_duplicate_record_ids_and_limit(self):
        with self.assertRaises(app.ReviewError):
            self.review(claim(), claim())
        with self.assertRaises(app.ReviewError):
            self.review(*(claim(f"id-{i}") for i in range(app.MAX_CLAIMS + 1)))

    def test_invalid_ifb_attachment_url_even_without_artifact(self):
        for suffix in ("", "?id=26213", "?file=123456789"):
            with self.assertRaises(app.ReviewError):
                self.review(claim(artifact=None, source_url=
                                  "https://www.ifb.ir/GetFiles/GetAnnouncmentFile.aspx" + suffix))

    def test_all_phases_cannot_declare_regular_hours(self):
        with self.assertRaises(app.ReviewError):
            self.review(claim(scope=scope(phase="all_phases")))

    def test_hash_failure_does_not_hide_conflict(self):
        r = self.review(claim(), claim("tampered", document_sha256="0" * 64,
                                       hours=["09:00-13:00"]))
        self.assertEqual(r["status"], "CONFLICTING_EVIDENCE")
        self.assertIn("ARTIFACT_HASH_MISMATCH", r["issues"])

    def test_self_amendment_reference(self):
        with self.assertRaises(app.ReviewError):
            self.review(claim(kind="amendment", weekdays=[], related_record_ids=["rule-a"]))

    def test_deterministic_order_and_unchanged_input(self):
        data = packet(claim("z"), claim("a"))
        snapshot = deepcopy(data)
        a = app.review(data, self.root)
        data["claims"].reverse()
        b = app.review(data, self.root)
        self.assertEqual(a, b)
        data["claims"].reverse()
        self.assertEqual(data, snapshot)

    def test_cli(self):
        p = self.root / "packet.json"
        p.write_text(json.dumps(packet(claim()), ensure_ascii=False))
        with redirect_stdout(StringIO()) as out:
            code = app.main(["--input", str(p), "--evidence-dir", str(self.root)])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.verify_flags(data)
        self.assertEqual(data["status"], "REGULAR_RULE_ONLY")

    def test_invalid_packet_cli_fail_closed(self):
        p = self.root / "packet.json"
        for text in ('{"schema_version":1,"schema_version":2}', '{"x":NaN}', 'not json',
                     '{"x":' + "9" * 5000 + "}",
                     json.dumps({**packet(claim()), "applied": True}),
                     json.dumps({**packet(claim()), "target": {"secret": "SHOULD_NOT_LEAK"}})):
            p.write_text(text)
            with redirect_stdout(StringIO()) as out:
                code = app.main(["--input", str(p)])
            self.assertEqual(code, 2)
            result = json.loads(out.getvalue())
            self.verify_flags(result)
            self.assertEqual(result["status"], "INVALID_INPUT")
            self.assertNotIn("SHOULD_NOT_LEAK", out.getvalue())

    def test_cli_without_input_no_network(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            app.main([])

    def test_packet_size_bound(self):
        p = self.root / "packet.json"
        p.write_bytes(b"x" * (app.MAX_PACKET + 1))
        with self.assertRaises(app.ReviewError):
            app.load_packet(p)

    def test_artifact_size_bound(self):
        self.artifact.write_bytes(b"x" * (app.MAX_ARTIFACT + 1))
        self.assertEqual(self.review(claim())["applicable"][0]["artifact_status"],
                         "UNREADABLE_OR_UNSAFE")


if __name__ == "__main__":
    unittest.main()
