"""Deterministic pilot tests with temporary ledgers and synthetic HTTP bodies."""

from contextlib import closing, redirect_stdout
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from io import StringIO
import json
from pathlib import Path
from shutil import copy2, copytree
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from paper_limits import BotPolicy, PaperLimits
from paper_quotes import load_catalog
from paper_trading import PaperTrading
import shadow_collector as collector
import shadow_pilot as pilot
from shadow_pilot_dashboard import read_report
import shadow_watch as watch
from test_shadow_collection import APPEND, READ_STREAM, body


class PilotTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / "pilot"
        self.now = datetime(2026, 11, 22, 6, tzinfo=timezone.utc)
        self.config = self.root / "pilot.json"
        self.calendar = self.root / "tehran.json"
        self.settings = {"root": str(self.output), "calendar": str(self.calendar),
                         "windows": ["09:00-12:30"], "capture_interval_seconds": 120}
        self.write(self.config, self.settings)
        days = ["2026-11-15", "2026-11-16", "2026-11-17", "2026-11-18",
                "2026-11-21", "2026-11-22", "2026-11-29", "2026-12-06", "2026-12-22"]
        self.write(self.calendar, {"source": "synthetic calendar",
                                   "sessions": {day: ["09:00-12:30"] for day in days}})
        self.socket_guard = patch("socket.socket", side_effect=AssertionError("network forbidden"))
        self.addCleanup(self.socket_guard.stop)
        self.socket_guard.start()
        self.use_patch("shadow_collector.utc_now", side_effect=lambda: self.now)
        self.use_patch("shadow_watch.DEFAULT_ARCHIVE", new=self.root / "no-legacy")
        self.use_patch("shadow_collector.append", side_effect=lambda *a, **kw:
                       APPEND(*a, **kw, dataset_class=collector.SYNTHETIC))
        self.use_patch("shadow_collector.read_stream", side_effect=lambda root:
                       READ_STREAM(root, collector.SYNTHETIC))
        self.fetch = self.use_patch("shadow_collector.fetch",
                                    side_effect=lambda **_: (body(), self.now, {"Date": "not exchange time"}))

    def use_patch(self, target, **kwargs):
        mock = patch(target, **kwargs)
        self.addCleanup(mock.stop)
        return mock.start()

    @staticmethod
    def write(path, value):
        path.write_bytes(collector.json_bytes(value))
        path.chmod(0o600)

    def enable_paper(self):
        self.policy = BotPolicy("pilot", "one", PaperLimits(
            2, 5000, 200, 6000, 7000, 1, 5000, 25, 3000,
        ))
        self.contracts = [{
            "ins_code": "202", "option_type": "CALL", "symbol": "sample CALL", "contract_size": 10,
            "source": "independent-fixture", "first_trading_date": "2026-11-15",
            "last_trading_date": "2026-12-21", "expires_at": "2026-12-23T12:00:00+00:00",
        }]
        self.paths = {key: self.root / key for key in pilot.PAPER_FIELDS}
        self.write(self.paths["policy"], asdict(self.policy))
        self.write(self.paths["catalog"], self.contracts)
        self.key = b"pilot-test-key-not-for-production"
        self.paths["key"].write_bytes(self.key)
        self.paths["key"].chmod(0o600)
        self.ledger = PaperTrading(self.paths["db"], clock=lambda: self.now,
                                   catalog=load_catalog(self.contracts), policy=self.policy)
        self.ledger.initialize(100_000)
        self.paths["db"].chmod(0o600)
        self.settings["paper"] = {key: str(path) for key, path in self.paths.items()}
        self.write(self.config, self.settings)

    def sign(self, sequence, *, entries=(), quote_changes=None):
        quote = {
            "ins_code": "202", "symbol": "sample CALL", "contract_size": 10,
            "option_type": "CALL", "source": "independent-fixture", "quote_class": "provider",
            "best_bid": 99, "best_ask": 100, "quoted_at": self.now.isoformat(),
            "received_at": self.now.isoformat(),
            "bid_volume": 10,
            "ask_volume": 10,
        } | (quote_changes or {})
        updates = [{"ins_code": "202", "order_id": order, "quantity": quantity, "market": {
            "observed_at": quote["quoted_at"], "strike": 1_000, "underlying_closing_price": 1_000,
            "trade_count": 40, "trade_volume": 200, "bid_volume": 10, "ask_volume": 10,
        }} for order, quantity in entries]
        payload = {"schema": 1, "sequence": sequence, "issued_at": self.now.isoformat(),
                   "evidence_ref": "TEST ONLY", "quotes": [quote], "entries": updates}
        hs = hmac.digest(self.key, collector.json_bytes(payload), hashlib.sha256).hex()
        self.write(self.paths["feed"], {"payload": payload, "hmac_sha256": hs})

    def report(self):
        return pilot.tick(self.config)

    def test_calendar_exhaustion_is_visible_without_capture(self):
        self.now += timedelta(days=40)
        check = pilot.tick(self.config, dry_run=True)
        self.assertFalse(self.output.exists())
        report = self.report()
        self.assertEqual(check["پوشش تقویم"], report["پوشش تقویم"])
        self.assertEqual(report["پوشش تقویم"]["status"], "exhausted")
        self.assertEqual(report["گردآوری"]["علت"], "no_listed_session")
        self.fetch.assert_not_called()

    def test_calendar_windows_are_half_open_in_tehran(self):
        schedule = pilot.schedule
        sessions = {"2026-11-22": schedule.intervals(["09:00-12:30"])}
        windows = schedule.intervals(["08:00-09:00", "09:30-10:00", "12:00-13:00"])
        result = schedule.calendar_coverage(sessions, windows, self.now)
        self.assertEqual(result["status"], "last_day")
        self.assertEqual(result["first_start_tehran"], "2026-11-22 09:30")
        self.assertEqual(result["last_end_tehran"], "2026-11-22 12:30")
        self.assertEqual(schedule.calendar_coverage(sessions, windows, self.now + timedelta(hours=3))["status"],
                         "exhausted")
        self.assertEqual(schedule.calendar_coverage(sessions, windows[:1], self.now)["status"], "no_overlap")

    def test_future_overlap_does_not_authorize_missing_day(self):
        self.now += timedelta(days=1)
        check = pilot.tick(self.config, dry_run=True)
        self.assertEqual(check["پوشش تقویم"]["first_start_tehran"], "2026-11-29 09:00")
        self.assertEqual(check["پوشش تقویم"]["status"], "scheduled")
        self.assertEqual(check["مانع"], "no_listed_session")
        self.assertFalse(check["پنجرهٔ فعال"])
        self.fetch.assert_not_called()

    def test_optional_review_is_read_only_even_when_both_inputs_agree(self):
        self.now += timedelta(days=1)
        pair = [self.root / name for name in ("a.json", "b.json")]
        for path in pair:
            self.write(path, {"source": path.name, "sessions": {"2026-11-23": ["09:00-12:30"]}})
        original = self.calendar.read_bytes()
        result = pilot.tick(self.config, review=pair)
        review = result["پوشش تقویم"]["review"]
        self.assertEqual(len(review["days"]), 14)
        self.assertEqual(review["days"]["2026-11-23"]["status"], "review_only")
        self.assertFalse(review["execution_eligible"] or review["applied"] or review["source_verified"])
        self.assertEqual(result["گردآوری"]["علت"], "no_listed_session")
        self.assertEqual(self.calendar.read_bytes(), original)
        self.fetch.assert_not_called()

    def test_review_rejects_invalid_and_duplicate_inputs(self):
        other = self.root / "b.json"
        for raw in (None, self.calendar.read_bytes(), b'{"source":"x","source":"y","sessions":{}}'):
            if raw is not None:
                other.write_bytes(raw)
            check = pilot.tick(self.config, dry_run=True, review=(self.calendar, other))
            review = check["پوشش تقویم"]["review"]
            self.assertEqual(review["error"], "invalid_calendar_inputs")
            for flag in ("execution_eligible", "source_verified", "applied"):
                self.assertIs(review[flag], False)
        self.fetch.assert_not_called()

    def test_review_ignores_elapsed_slots_and_rejects_same_source(self):
        a, b = self.root / "a.json", self.root / "b.json"
        hours = {"2026-11-22": ["09:00-09:30"]}
        self.write(a, {"source": "Example", "sessions": hours})
        self.write(b, {"source": " EXAMPLE ", "sessions": hours})
        with self.assertRaises(ValueError):
            pilot.schedule.review_calendars({}, [], (a, b), self.now)
        self.write(b, {"source": "b", "sessions": hours})
        result = pilot.schedule.review_calendars({}, pilot.schedule.intervals(["09:00-12:00"]), (a, b), self.now)
        self.assertEqual(result["days"]["2026-11-22"]["status"], "no_overlap")

    def test_review_cases_and_tehran_midnight(self):
        self.now = datetime(2026, 11, 21, 20, 30, tzinfo=timezone.utc)
        a, b = self.root / "a.json", self.root / "b.json"
        days = {"2026-11-22": ["09:00-10:00"], "2026-11-23": ["09:00-10:00"],
                "2026-11-24": ["12:30-13:00"], "2026-11-25": ["09:00-10:00"]}
        self.write(a, {"source": "a", "sessions": days})
        del days["2026-11-25"]
        days["2026-11-23"] = ["09:30-10:00"]
        self.write(b, {"source": "b", "sessions": days})
        result = pilot.tick(self.config, dry_run=True, review=(a, b))
        review = result["پوشش تقویم"]["review"]["days"]
        self.assertEqual(min(review), "2026-11-22")
        self.assertEqual([r["status"] for r in list(review.values())[:5]],
                         ["active_conflict", "disagreement", "no_overlap", "one_source_only", "missing_evidence"])
        self.assertTrue(all("proposed_hours" not in r for r in review.values()))

    def review_pair(self, first=None, second=None, *, legacy=False, at=None, active=True):
        self.now = at or datetime.fromisoformat("2026-12-26T08:00:00+03:30").astimezone(timezone.utc)
        day = "2026-12-26"
        self.settings["windows"] = ["09:00-12:00"]
        self.write(self.config, self.settings)
        self.write(self.calendar, {"source": "active", "sessions": {
            day if active else "2026-12-25": ["09:00-12:00"]}})
        paths = (self.root / "a", self.root / "b")
        for path, changes in zip(paths, (first, second)):
            name = path.name
            data = dict(source=name, sessions={day: ["09:00-12:00"]})
            if not legacy:
                data.update(source_id=name, publisher_id=name, origin_publisher_id=name,
                            origin_document_id=name, notice_id=name,
                            published_at="2026-12-24T10:00:00+03:30", retrieved_at="2026-12-25T10:00:00Z",
                            effective_date=day, valid_until="2027-01-08", venue="TSE",
                            instrument_type="option", market="options", underlying_category="stock",
                            trading_phase="continuous")
            data.update(changes or {})
            self.write(path, data)
        before = self.calendar.read_bytes()
        result = pilot.tick(self.config, dry_run=True, review=paths)
        self.assertEqual(self.calendar.read_bytes(), before)
        self.assertFalse(self.output.exists())
        self.fetch.assert_not_called()
        review = result["پوشش تقویم"]["review"]
        for flag in ("execution_eligible", "source_verified", "applied"):
            self.assertIs(review[flag], False)
        return review

    def test_legacy_provenance_and_freshness_remain_unknown(self):
        review = self.review_pair(legacy=True)
        self.assertIn("missing_provenance", review["independence"])
        self.assertIn("unspecified", review["scope"])
        self.assertEqual(review["days"]["2026-12-26"]["freshness"]["a"], ["missing_freshness"])

    def test_canonical_identity_and_republished_notice(self):
        review = self.review_pair(second=dict(source_id="A", origin_publisher_id="a",
                                              origin_document_id="a", notice_id="a"))
        self.assertEqual(set(review["independence"]), {"same_identity", "shared_document",
                         "shared_notice", "same_publisher", "republication"})

    def test_same_publisher_distinct_files(self):
        review = self.review_pair(second=dict(publisher_id="A", origin_publisher_id="a"), active=False)
        self.assertNotEqual(*review["input_sha256"])
        self.assertEqual(review["independence"], ["same_publisher"])
        self.assertNotIn("proposed_hours", review["days"]["2026-12-26"])

    def test_declared_validity_is_inclusive_per_tehran_date(self):
        review = self.review_pair(dict(valid_until="2026-12-26"))
        self.assertEqual(review["independence"], ["unverified"])
        self.assertEqual(review["days"]["2026-12-26"]["freshness"]["a"], [])
        self.assertEqual(review["days"]["2026-12-27"]["freshness"]["a"], ["outside_validity"])

    def test_freshness_independent_failures(self):
        for changes, expected in [
            (dict(valid_until="2026-12-25", effective_date="2026-12-24"), "expired"),
            (dict(retrieved_at="2026-12-26T04:30:01Z"), "future_retrieval"),
            (dict(published_at="2026-12-25T13:30:01+03:30"), "publication_after_retrieval"),
            (dict(effective_date="2027-02-01"), "invalid_range"),
            (dict(effective_date="2026-12-27"), "outside_validity"),
        ]:
            with self.subTest(expected):
                row = self.review_pair(changes, active=False)["days"]["2026-12-26"]
                self.assertIn(expected, row["freshness"]["a"])
                self.assertNotIn("proposed_hours", row)

    def test_scope_mismatches_suppress_proposals(self):
        for key, value in (("venue", "IFB"), ("instrument_type", "equity"), ("market", "cash"),
                           ("underlying_category", "fund"), ("trading_phase", "auction")):
            with self.subTest(key):
                review = self.review_pair({key: value}, active=False)
                self.assertIn(key + "_mismatch", review["scope"])
                self.assertEqual(review["days"]["2026-12-26"]["status"], "insufficient_evidence")
        equity = dict(instrument_type="equity", market="cash")
        self.assertIn("unsupported_scope", self.review_pair(equity, equity)["scope"])

    def test_one_missing_cannot_hide_active_conflict(self):
        row = self.review_pair(dict(sessions={"2026-12-26": ["09:00-11:00"]}),
                               dict(sessions={"2026-12-27": ["09:00-12:00"]}))["days"]["2026-12-26"]
        self.assertEqual(row["status"], "one_source_only")
        self.assertEqual((row["a_vs_active"], row["b_vs_active"], row["a_vs_b"]),
                         ("conflict", "unknown", "unknown"))
        self.assertEqual(row["remaining_overlap"], {"a": True, "b": None, "active": True, "both_sources": None})

    def test_disjoint_hours_inside_the_same_window(self):
        review = self.review_pair(dict(sessions={"2026-12-26": ["09:00-10:00"]}),
                                  dict(sessions={"2026-12-26": ["10:00-11:00"]}))
        overlap = review["days"]["2026-12-26"]["remaining_overlap"]
        self.assertTrue(overlap["a"] and overlap["b"])
        self.assertIs(overlap["both_sources"], False)

    def test_complete_claims_do_not_authorize_capture(self):
        at = datetime.fromisoformat("2026-12-26T06:00:00+00:00")
        review = self.review_pair(active=False, at=at)
        self.assertEqual(review["days"]["2026-12-26"]["proposed_hours"], ["09:00-12:00"])
        pair = [self.root / name for name in ("a", "b")]
        result = pilot.tick(self.config, review=pair)
        self.assertEqual(result["گردآوری"]["علت"], "no_listed_session")
        self.fetch.assert_not_called()

    def test_simultaneous_conflicts_are_deterministic(self):
        a = dict(sessions={"2026-12-26": ["12:00-13:00"]}, venue="IFB", notice_id="b")
        b = dict(sessions={"2026-12-26": ["09:00-11:00"]}, valid_until="2026-12-25")
        review = self.review_pair(a, b)
        self.assertEqual(review, self.review_pair(a, b))
        row = review["days"]["2026-12-26"]
        self.assertEqual(row["status"], "disagreement")
        for key in ("a_vs_active", "b_vs_active", "a_vs_b"):
            self.assertEqual(row[key], "conflict")
        self.assertFalse(row["remaining_overlap"]["a"])
        self.assertIn("expired", row["freshness"]["b"])
        self.assertIn("venue_mismatch", review["scope"])
        self.assertIn("shared_notice", review["independence"])

    def test_explicit_closed_is_review_only(self):
        closed = dict(sessions={"2026-12-26": []})
        days = self.review_pair(closed, closed, active=False)["days"]
        self.assertEqual(days["2026-12-26"]["status"], "closed")
        self.assertEqual(days["2026-12-27"]["availability"]["a"], "unknown")
        self.assertEqual(self.review_pair(closed, closed)["days"]["2026-12-26"]["status"], "active_conflict")
        with self.assertRaises(ValueError):
            pilot.schedule.load_calendar(self.root / "a")

    def test_midnight_and_half_open_review_horizon(self):
        midnight = datetime.fromisoformat("2026-12-25T20:30:00+00:00")
        for delta in (-1, 0):
            days = self.review_pair(at=midnight + timedelta(seconds=delta))["days"]
            self.assertEqual(len(days), 14)
            self.assertEqual(min(days), "2026-12-25" if delta else "2026-12-26")
            self.assertEqual(max(days), "2027-01-07" if delta else "2027-01-08")
        row = self.review_pair(at=midnight + timedelta(hours=12))["days"]["2026-12-26"]
        self.assertEqual(row["status"], "no_overlap")
        self.assertIs(row["remaining_overlap"]["active"], False)

    def test_invalid_metadata_is_redacted_and_fail_closed(self):
        for key, value in (("published_at", "2026-12-25T11:00:00"),
                           ("retrieved_at", "2026-12-25T11:00:00-00:00"), ("effective_date", False),
                           ("venue", ["TSE"]), ("publisher_id", "x" * 129), ("market", None),
                           ("unknown", "/private/token"), ("notice_id", "https://secret.invalid")):
            with self.subTest(key):
                self.assertEqual(self.review_pair({key: value}), dict(error="invalid_calendar_inputs",
                                 execution_eligible=False, applied=False, source_verified=False))

    def test_scheduled_capture_seals_and_scans_all_sides_after_restart(self):
        self.assertTrue(pilot.tick(self.config, dry_run=True)["پنجرهٔ فعال"])
        self.fetch.assert_not_called()
        first = self.report()
        observed = first["مشاهدات و غربال پژوهشی"]
        self.assertEqual(observed["پوشش"]["CALL"]["قرارداد"], 1)
        self.assertEqual(observed["پوشش"]["PUT"]["قرارداد"], 1)
        self.assertIsNone(observed["آخرین ثبت"]["exchange_quote_timestamp"])
        self.assertFalse(first["صلاحیت اجرای مشاهده"])
        self.assertEqual(first["دفتر آزمایشی"]["وضعیت"], "فقط مشاهده")
        self.now += timedelta(seconds=60)
        self.assertEqual(self.report()["گردآوری"]["علت"], "persistent_capture_rate_limit")
        self.now += timedelta(seconds=60)
        second = self.report()
        self.assertEqual(second["گردآوری"]["علت"], "duplicate body SHA-256")
        self.assertEqual(second["مشاهدات و غربال پژوهشی"]["تعداد ثبت روز"], 1)
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(pilot.status(self.config)["وضعیت"], "ok")

    def test_failed_http_attempt_is_reserved_and_stale_health_is_detected(self):
        self.fetch.side_effect = OSError("offline fixture transport failed")
        result = self.report()
        self.assertEqual(result["گردآوری"]["علت"], "offline fixture transport failed")
        self.assertEqual(pilot.status(self.config)["وضعیت"], "degraded")
        self.now += timedelta(seconds=10)
        self.assertEqual(self.report()["گردآوری"]["علت"], "persistent_capture_rate_limit")
        self.fetch.assert_called_once()
        self.now += timedelta(minutes=4)
        self.assertEqual(pilot.status(self.config)["وضعیت"], "گزارش قدیمی یا ناقص")

    def test_observation_backup_restores_seals_report_and_attempt_reservation(self):
        def seal_heads(directory):
            stream = directory / "observations"
            with collector.locked(stream, exclusive=False):
                return [row["head_sha256"] for row in READ_STREAM(stream, collector.SYNTHETIC)]

        self.report()
        self.now += timedelta(seconds=120)
        self.fetch.side_effect = lambda **_: (body(101), self.now, {})
        self.report()
        expected_heads = seal_heads(self.output)
        self.assertEqual(len(expected_heads), 2)
        report_path = self.output / "reports" / "2026-11-22.json"
        report_bytes = report_path.read_bytes()
        backup = self.root / "backup"
        copytree(self.output, backup)
        self.assertEqual(seal_heads(backup), expected_heads)

        def verify_cli(root):
            out = StringIO()
            with patch("shadow_pilot.os.umask"), redirect_stdout(out):
                status = pilot.main(["verify-archive", "--root", str(root), "--expected-count", "2",
                                     "--expected-head", expected_heads[-1]])
            return status, json.loads(out.getvalue())

        def verify_error_cli(root, head=expected_heads[-1]):
            out = StringIO()
            with patch("shadow_pilot.os.umask"), patch("shadow_collector.log_event"), redirect_stdout(out):
                status = pilot.main(["verify-archive", "--root", str(root),
                                     "--expected-count", "2", "--expected-head", head])
            return status, json.loads(out.getvalue())

        self.assertEqual(verify_cli(backup), (0, {"count": 2, "head_sha256": expected_heads[-1], "matches": True}))
        self.assertEqual(verify_error_cli(backup, head="not-a-hash"),
                         (1, {"error": "archive verification failed"}))
        with self.assertRaises(ValueError):
            pilot.inspect_archive(backup, expected_count=2)
        with self.assertRaises(ValueError):
            pilot.inspect_archive(backup, expected_count=-1, expected_head="empty")
        with self.assertRaises(ValueError):
            pilot.inspect_archive(backup, expected_count=2, expected_head="not-a-hash")
        empty_root = self.root / "empty-archive"
        pilot.private_directory(empty_root)
        pilot.private_directory(empty_root / "observations")
        self.assertEqual(pilot.inspect_archive(empty_root), {"count": 0, "head_sha256": "empty"})
        out = StringIO()
        with patch("shadow_pilot.os.umask"), redirect_stdout(out):
            code = pilot.main(["verify-archive", "--root", str(empty_root),
                               "--expected-count", "0", "--expected-head", "empty"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue()), {"count": 0, "head_sha256": "empty", "matches": True})
        truncated = self.root / "truncated"
        copytree(backup, truncated)
        (truncated / "observations" / "00000002").rename(truncated / "unsealed-outside-stream")
        self.assertEqual(verify_cli(truncated), (1, {"count": 1, "head_sha256": expected_heads[0], "matches": False}))

        incomplete = self.root / "incomplete"
        copytree(backup, incomplete)
        (incomplete / "observations" / "00000002" / "seal.json").unlink()
        with self.assertRaises(watch.ArchiveError):
            pilot.inspect_archive(incomplete)
        self.assertEqual(verify_error_cli(incomplete), (1, {"error": "archive verification failed"}))

        reordered = self.root / "reordered"
        copytree(backup, reordered)
        stream = reordered / "observations"
        (stream / "00000001").rename(stream / "swap")
        (stream / "00000002").rename(stream / "00000001")
        (stream / "swap").rename(stream / "00000002")
        self.assertEqual(verify_error_cli(reordered), (1, {"error": "archive verification failed"}))

        damaged = self.root / "damaged"
        copytree(backup, damaged)
        payload = damaged / "observations" / "00000002" / "body.raw.json"
        payload.unlink()
        payload.write_bytes(body(102))
        with self.assertRaises(watch.ArchiveError):
            seal_heads(damaged)
        self.assertEqual(verify_error_cli(damaged), (1, {"error": "archive verification failed"}))

        self.output.rename(self.root / "original")
        copytree(backup, self.output)
        self.assertEqual(seal_heads(self.output), expected_heads)
        self.assertEqual(report_path.read_bytes(), report_bytes)
        self.assertEqual(pilot.status(self.config)["وضعیت"], "ok")
        self.now += timedelta(seconds=30)
        result = self.report()
        self.assertEqual(result["گردآوری"]["علت"], "persistent_capture_rate_limit")
        self.assertEqual(result["مشاهدات و غربال پژوهشی"]["تعداد ثبت روز"], 2)
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(seal_heads(self.output), expected_heads)

    def test_paper_ledger_and_pilot_state_restore_together(self):
        self.enable_paper()
        self.report()
        self.sign(
            1,
            entries=[("restore-entry", 1)],
            quote_changes={"best_bid": 100},
        )
        first = self.report()
        self.assertIsNone(first["دفتر آزمایشی"]["مانع"])
        history = self.ledger.history()
        self.assertEqual(len(history), 1)
        state_path = self.output / "state.json"
        state = pilot.load_state(state_path)
        self.assertEqual((state["last_sequence"], state["last_claimed"]), (1, 1))
        self.assertEqual(state["paper_scope"][2], str(self.paths["db"].resolve()))
        batch = (self.output / "trusted-batches" / "0000000000000000001.json").read_bytes()
        archive = pilot.inspect_archive(self.output)
        self.assertGreaterEqual(archive["count"], 1)

        suffix = ("-wal", "-shm", "-journal")
        def copy_ledger(directory, name="paper.sqlite3"):
            copy2(self.paths["db"], directory / name)
            for item in suffix:
                sidecar = Path(str(self.paths["db"]) + item)
                if sidecar.exists():
                    copy2(sidecar, Path(str(directory / name) + item))

        def restore_ledger(directory, name="paper.sqlite3"):
            for item in suffix:
                Path(str(self.paths["db"]) + item).unlink(missing_ok=True)
            copy2(directory / name, self.paths["db"])
            for item in suffix:
                sidecar = directory / f"{name}{item}"
                if sidecar.exists():
                    copy2(sidecar, Path(str(self.paths["db"]) + item))

        backup = self.root / "paper-backup"
        (backup / "pilot").mkdir(mode=0o700, parents=True)
        # Hold a WAL connection open so the drill copies the sidecars too.
        with closing(sqlite3.connect(self.paths["db"])) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            db.execute("UPDATE account SET initial_equity = initial_equity")
            db.commit()
            self.assertTrue(Path(str(self.paths["db"]) + "-wal").exists())
            copytree(self.output, backup / "pilot", dirs_exist_ok=True)
            copy_ledger(backup)

        self.paths["db"].write_bytes(b"damaged ledger")
        broken = pilot.load_state(state_path)
        broken.update(last_sequence=0, last_claimed=0)
        pilot.atomic_json(state_path, broken)
        (self.output / "trusted-batches" / "0000000000000000001.json").unlink()
        (self.output / "observations" / "00000001").rename(
            self.output / "observations" / "00000042")
        self.assertEqual(pilot.load_state(state_path)["last_sequence"], 0)
        self.assertFalse((self.output / "trusted-batches" / "0000000000000000001.json").exists())
        with self.assertRaises(watch.ArchiveError):
            pilot.inspect_archive(self.output)

        self.output.rename(self.root / "pre-restore")
        copytree(backup / "pilot", self.output)
        restore_ledger(backup)
        self.assertEqual(self.ledger.history(), history)
        self.assertEqual((self.output / "trusted-batches" / "0000000000000000001.json").read_bytes(), batch)
        restored = pilot.inspect_archive(self.output, expected_count=archive["count"],
                                         expected_head=archive["head_sha256"])
        self.assertTrue(restored["matches"])
        self.assertEqual(pilot.status(self.config)["وضعیت"], "ok")
        report, generated = read_report(self.output, "2026-11-22", self.now)
        self.assertTrue(report)
        self.assertLessEqual(generated, self.now)
        self.assertIn("already processed", self.report()["دفتر آزمایشی"]["مانع"])
        self.assertEqual(self.ledger.history(), history)
        self.sign(
            2,
            entries=[("restore-entry-2", 1)],
            quote_changes={"best_bid": 100},
        )
        self.assertIsNone(self.report()["دفتر آزمایشی"]["مانع"])
        self.assertEqual(len(self.ledger.history()), 2)

    def test_unsigned_observations_cannot_open_paper_positions(self):
        self.enable_paper()
        report = self.report()
        self.assertIn("missing: feed", report["دفتر آزمایشی"]["مانع"])
        self.assertEqual(self.ledger.history(), [])
        self.sign(1, entries=[("signed-entry", 1)])
        signed = self.report()["دفتر آزمایشی"]
        self.assertIsNone(signed["مانع"])
        self.assertEqual(signed["موقعیت‌های ربات"][0]["ظرفیت فروش هر سفارش"], 1)
        self.assertEqual(signed["حدود و ظرفیت خرید"]["ظرفیت باقیماندهٔ خرید امروز"], 5000)
        self.assertIn("already processed", self.report()["دفتر آزمایشی"]["مانع"])
        self.assertEqual(len(self.ledger.history()), 1)
        self.assertTrue((self.output / "trusted-batches" / "0000000000000000001.json").is_file())

    def test_bad_signature_stale_quote_and_non_session_inputs_are_rejected(self):
        self.enable_paper()
        self.now = self.now.replace(hour=5, minute=31)
        self.sign(1, entries=[("rejected", 1)])
        envelope = pilot.private_json(self.paths["feed"])
        self.write(self.paths["feed"], dict(envelope, hmac_sha256="0" * 64))
        self.assertIn("signature", self.report()["دفتر آزمایشی"]["مانع"])
        self.sign(1, entries=[("rejected", None)], quote_changes={
            "quoted_at": (self.now - timedelta(minutes=6)).isoformat()
        })
        self.assertIn("stale quote", self.report()["دفتر آزمایشی"]["مانع"])
        self.sign(1, entries=[("rejected", 1)], quote_changes={
            "quoted_at": (self.now - timedelta(minutes=2)).isoformat()
        })
        self.assertIn("current Tehran session", self.report()["دفتر آزمایشی"]["مانع"])
        self.assertEqual(self.ledger.history(), [])
        self.now = self.now.replace(hour=12, minute=0)
        self.sign(1, entries=[("off-session", 1)])
        self.assertIn("current Tehran session", self.report()["دفتر آزمایشی"]["مانع"])

    def test_signed_entry_requires_quantity_and_rejects_non_integer_values(self):
        self.enable_paper()
        for quantity in (0, True, "auto"):
            with self.subTest(quantity=quantity):
                self.sign(1, entries=[("invalid-quantity", quantity)])
                self.assertIn("signed entry quantity", self.report()["دفتر آزمایشی"]["مانع"])

        envelope = pilot.private_json(self.paths["feed"])
        payload = envelope["payload"]
        del payload["entries"][0]["quantity"]
        envelope["hmac_sha256"] = hmac.digest(self.key, collector.json_bytes(payload), "sha256").hex()
        self.write(self.paths["feed"], envelope)
        self.assertIn("invalid signed entry instruction", self.report()["دفتر آزمایشی"]["مانع"])
        self.assertEqual(self.ledger.history(), [])

    def test_due_position_waits_for_signed_quote_and_expires_without_settlement(self):
        self.enable_paper()
        self.sign(
            1,
            entries=[("one", 1), ("two", None), ("no-capacity", None)],
            quote_changes={"best_bid": 100},
        )
        report = self.report()["دفتر آزمایشی"]
        self.assertEqual([p["تعداد باقی‌مانده"] for p in report["موقعیت‌های ربات"]], [1, 2])
        self.assertEqual(report["ورودهای ردشده"], [
            {"سفارش": "no-capacity", "علت": "no safe automatic buy quantity"},
        ])
        self.now += timedelta(days=7)
        self.paths["feed"].unlink()
        report = self.report()["دفتر آزمایشی"]
        self.assertEqual([p["وضعیت"] for p in report["موقعیت‌های ربات"]], ["EXIT_PENDING"] * 2)
        self.assertEqual(len([row for row in report["هشدارهای بحرانی دفتر"]
                              if row["incident_key"].startswith("failed_exit:")]), 2)
        self.sign(2)
        report = self.report()["دفتر آزمایشی"]
        self.assertEqual([fill["تعداد"] for fill in report["خروج‌های آزمایشی امروز"]], [1])
        one, two = self.ledger.history()
        self.assertEqual((one["status"], two["status"], two["remaining"]), ("CLOSED", "EXIT_PENDING", 2))
        self.now = datetime(2026, 12, 22, 6, tzinfo=timezone.utc)
        self.sign(3)
        self.report()
        pending = self.ledger.history()[1]
        self.assertEqual(pending["status"], "EXPIRY_REVIEW")
        self.assertIsNone(pending["realized_pnl"])

    def test_corrupt_archive_blocks_even_signed_orders_without_overwriting_evidence(self):
        self.enable_paper()
        self.report()
        archived = self.output / "observations" / "00000001" / "body.raw.json"
        archived.chmod(0o600)
        archived.write_bytes(b"corrupted input")
        self.sign(1, entries=[("must-not-execute", 1)])
        result = self.report()
        self.assertIsNone(result["مشاهدات و غربال پژوهشی"])
        self.assertIn("SHA-256", result["هشدارهای عملیاتی"][0]["علت"])
        self.assertEqual(archived.read_bytes(), b"corrupted input")
        self.assertEqual(self.ledger.history(), [])

    def test_restart_after_fill_before_watermark_does_not_duplicate_order(self):
        self.enable_paper()
        quote_changes = {"best_bid": 100}
        self.sign(2, entries=[("idempotent", None)], quote_changes=quote_changes)
        atomic = pilot.atomic_json

        def crash(path, data):
            if path.name == "state.json" and data["last_sequence"] == 2:
                raise OSError("fixture power loss")
            return atomic(path, data)

        with patch("shadow_pilot.atomic_json", side_effect=crash), self.assertRaisesRegex(OSError, "power loss"):
            self.report()
        fills = self.ledger.history()
        self.assertEqual([fill["quantity"] for fill in fills], [2])
        self.sign(1, entries=[("older", 1)])
        self.assertIn("older", self.report()["دفتر آزمایشی"]["مانع"])
        self.sign(2, entries=[("idempotent", None)], quote_changes=quote_changes)
        report = self.report()["دفتر آزمایشی"]
        self.assertEqual(report["ورودهای ردشده"], [])
        self.assertEqual(self.ledger.history(), fills)
        self.assertEqual(pilot.load_state(self.output / "state.json")["last_sequence"], 2)

    def test_paper_clock_is_rechecked_after_scan_before_a_fill(self):
        self.enable_paper()
        self.now = self.now.replace(hour=8, minute=59, second=59)
        self.sign(1, entries=[("session-crossed", 1)])
        original = pilot.PaperMonitor.cycle

        def cross_session(monitor, records):
            if records:
                self.now += timedelta(seconds=1)
            return original(monitor, records)

        with patch.object(pilot.PaperMonitor, "cycle", autospec=True, side_effect=cross_session):
            result = self.report()
        self.assertIn("session ended", result["دفتر آزمایشی"]["مانع"])
        self.assertEqual(self.ledger.history(), [])

    def test_pilot_report_and_monitor_preserve_other_strategy_positions(self):
        self.enable_paper()
        other = PaperTrading(self.paths["db"], clock=lambda: self.now,
                             catalog=load_catalog(self.contracts),
                             sessions=pilot.schedule.load_calendar(self.calendar)[0],
                             policy=replace(self.policy, strategy_id="foreign"))
        self.sign(1)
        data = pilot.private_json(self.paths["feed"])["payload"]["quotes"][0]
        other.buy(data, 1, order_id="foreign")
        before = other.history()
        self.now += timedelta(days=7)
        self.sign(2)
        report = self.report()["دفتر آزمایشی"]
        self.assertEqual(report["موقعیت‌های ربات"], [])
        self.assertEqual(report["خروج‌های آزمایشی امروز"], [])
        self.assertEqual(other.history()[0]["last_quote"], before[0]["last_quote"])
        self.assertIsNone(other.history()[0]["exit_pending_at"])

    def test_missing_state_with_prior_reports_fails_closed(self):
        self.report()
        (self.output / "state.json").unlink()
        with self.assertRaisesRegex(ValueError, "state is missing"):
            self.report()
        self.fetch.assert_called_once()

    def test_corrupt_state_and_concurrent_timer_fail_before_network(self):
        self.output.mkdir(mode=0o700)
        with collector.locked(self.output, exclusive=True), self.assertRaisesRegex(watch.ArchiveError, "busy"):
            self.report()
        self.write(self.output / "state.json", {"last_attempt": "unsafe"})
        with self.assertRaisesRegex(ValueError, "corrupt pilot state"):
            self.report()
        self.fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
