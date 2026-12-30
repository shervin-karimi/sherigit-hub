"""Offline campaign tests with synthetic fixtures and no real GET."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError
from zipfile import ZipFile

import shadow_collector as c
import shadow_five_day as campaign
import shadow_watch as watch


START = datetime(2026, 11, 21, 6, tzinfo=timezone.utc)
READ, APPEND = c.read_stream, c.append


def body(price=100):
    return c.json_bytes({"instrumentOptMarketWatch": [{
        "uaInsCode": "101", "insCode_C": "202", "insCode_P": "303",
        "lVal18AFC_C": "test-call", "lVal18AFC_P": "test-put",
        "strikePrice": 1000, "contractSize": 1000, "endDate": "20270120",
        "pClosing_UA": 1000, "pDrCotVal_UA": 1000, "pMeDem_C": price,
        "pMeOf_C": price + 2, "qTitMeDem_C": 10, "qTitMeOf_C": 9,
    }]})


class CampaignTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.stream = self.root / campaign.STREAM
        self.stream.mkdir(parents=True)
        with c.locked(self.stream, exclusive=True) as fd:
            baseline = APPEND(self.stream, fd, [], body(), START, START, {}, dataset_class=c.SYNTHETIC)
        self.head = baseline["head_sha256"]
        self.mock("shadow_collector.read_stream", side_effect=lambda path: READ(path, c.SYNTHETIC))
        self.mock("shadow_collector.append", side_effect=lambda *a, **kw:
                  APPEND(*a, **kw, dataset_class=c.SYNTHETIC))
        self.mock("shadow_watch.DEFAULT_ARCHIVE", new=self.root / "absent-legacy")
        self.mock("socket.socket", side_effect=AssertionError("network forbidden"))
        self.clock = self.mock("shadow_collector.utc_now", return_value=START)
        self.fetch = self.mock("shadow_collector.fetch")
        self.sleep = self.mock("shadow_collector.retry_sleep")

    def mock(self, name, **kwargs):
        p = patch(name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def day(self, day, price):
        at = START + timedelta(days=day)
        self.clock.return_value = at
        self.fetch.return_value = (body(price), at, {})
        self.fetch.side_effect = None

    def test_status_verifies_baseline_and_does_not_write_or_fetch(self):
        s = campaign.status(self.root, self.head)
        self.assertEqual((s["attempts_used"], s["new_captures"], s["attempts_remaining"]), (0, 0, 5))
        self.assertEqual(s["total_archive_captures"], 1)
        self.assertFalse((self.root / campaign.ATTEMPTS).exists())
        self.fetch.assert_not_called()

    def test_five_distinct_dates_and_bundle_includes_baseline_only_once(self):
        for i in range(1, 6):
            self.day(i, 100 + i)
            result = campaign.capture_once(self.root, self.head)
            self.assertEqual(result["status"], "CAPTURE_SAVED")
            self.assertEqual(result["attempts_used"], i)
            self.assertEqual(result["new_captures"], i)
            self.assertEqual(result["attempts_remaining"], 5 - i)
            self.assertFalse(result["execution_eligible"])
        self.assertEqual(self.fetch.call_count, 5)
        self.sleep.assert_not_called()
        with ZipFile(self.root / campaign.BUNDLE) as z:
            self.assertIsNone(z.testzip())
            expected = {
                str(campaign.STREAM / f"{i:08d}" / name)
                for i in range(1, 7) for name in c.FILES
            }
            self.assertEqual(set(z.namelist()), expected)
        self.day(6, 106)
        with self.assertRaisesRegex(ValueError, "budget exhausted"):
            campaign.capture_once(self.root, self.head)
        self.assertEqual(self.fetch.call_count, 5)

    def test_failed_attempt_consumes_date_and_never_retries(self):
        self.day(1, 101)
        self.fetch.side_effect = URLError(ConnectionResetError("synthetic offline error"))
        with self.assertRaises(URLError):
            campaign.capture_once(self.root, self.head)
        self.assertEqual(self.fetch.call_count, 1)
        self.sleep.assert_not_called()
        result = campaign.status(self.root, self.head)
        self.assertEqual((result["attempts_used"], result["new_captures"]), (1, 0))
        self.day(1, 102)
        with self.assertRaisesRegex(ValueError, "one attempt"):
            campaign.capture_once(self.root, self.head)
        self.assertEqual(self.fetch.call_count, 1)
        self.day(2, 103)
        result = campaign.capture_once(self.root, self.head)
        self.assertEqual((result["attempts_used"], result["new_captures"]), (2, 1))

    def test_same_day_as_baseline_and_wrong_baseline_never_fetch(self):
        self.clock.return_value = START + timedelta(minutes=10)
        with self.assertRaisesRegex(ValueError, "one attempt"):
            campaign.capture_once(self.root, self.head)
        with self.assertRaisesRegex(ValueError, "missing or changed"):
            campaign.capture_once(self.root, "0" * 64)
        self.fetch.assert_not_called()

    def test_saved_day_cannot_be_repeated(self):
        self.day(1, 101)
        campaign.capture_once(self.root, self.head)
        self.clock.return_value += timedelta(minutes=5)
        with self.assertRaisesRegex(ValueError, "one attempt"):
            campaign.capture_once(self.root, self.head)
        self.assertEqual(self.fetch.call_count, 1)

    def test_foreign_observation_blocks_campaign(self):
        day = START + timedelta(days=1)
        with c.locked(self.stream, exclusive=True) as fd:
            prior = READ(self.stream, c.SYNTHETIC)
            APPEND(self.stream, fd, prior, body(102), day, day, {}, dataset_class=c.SYNTHETIC)
        with self.assertRaisesRegex(ValueError, "outside this campaign"):
            campaign.status(self.root, self.head)
        self.fetch.assert_not_called()

    def test_tampered_attempt_fails_closed(self):
        self.day(1, 101)
        self.fetch.side_effect = URLError(ConnectionResetError("synthetic offline error"))
        with self.assertRaises(URLError):
            campaign.capture_once(self.root, self.head)
        marker, = (self.root / campaign.ATTEMPTS).glob("*.json")
        marker.write_text("{}")
        self.day(2, 102)
        with self.assertRaises(ValueError):
            campaign.capture_once(self.root, self.head)
        self.assertEqual(self.fetch.call_count, 1)


if __name__ == "__main__":
    unittest.main()
