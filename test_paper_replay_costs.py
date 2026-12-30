"""Research-only scenarios against the real temporary-ledger replay."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from paper_limits import BotPolicy, PaperLimits
from paper_quotes import load_catalog
from paper_replay import replay
from paper_replay_costs import cost_report, parse_scenario
from trade_manager import main


RATES = dict(buy_fee_bps=10, sell_fee_bps=10, buy_slippage_bps=5, sell_slippage_bps=5)
ZERO = {key: 0 for key in RATES}


class ReplayCostTests(unittest.TestCase):
    def setUp(self):
        self.start = datetime(2026, 11, 21, 7, tzinfo=timezone.utc)
        self.contracts = [dict(ins_code=code, symbol="نماد نمونه", option_type=kind,
                              contract_size=10, source="test-provider",
                              expires_at=(self.start + timedelta(days=30)).isoformat(),
                              first_trading_date="2026-11-15", last_trading_date="2026-12-21")
                          for code, kind in (("101", "CALL"), ("202", "PUT"), ("303", "PUT"))]
        self.sessions = {f"2026-11-{day}": [(time(9), time(10))] for day in (15, 16, 17, 18, 21)}
        self.policy = BotPolicy("test-bot", "test-strategy", PaperLimits(
            100, 100_000, 10_000, 5_000_000, 5_000, 1, 100_000, 1, 100_000))

    def quote(self, code, at, bid=99, ask=100, size=10, depth=100, **extra):
        return dict(ins_code=code, symbol="نماد نمونه", option_type="CALL" if code == "101" else "PUT",
                    contract_size=size, best_bid=bid, best_ask=ask, bid_volume=depth, ask_volume=depth,
                    quoted_at=at.isoformat(), received_at=at.isoformat(), quote_class="provider",
                    source="test-provider") | extra

    def run_replay(self, events, rates=None):
        return replay(events, equity=100_000, catalog=load_catalog(self.contracts),
                      sessions=self.sessions, policy=self.policy, input_class="synthetic_fixture",
                      cost_scenario=rates)

    def buy(self, quantity, *, size=10):
        return dict(action="buy", at=self.start.isoformat(), quote=self.quote("101", self.start, size=size),
                    quantity=quantity, order_id="buy")

    def sell(self, *, bid=110, ask=112, size=10):
        at = self.start + timedelta(seconds=10)
        return dict(action="sell", at=at.isoformat(), position_id=1, quantity=1,
                    quote=self.quote("101", at, bid=bid, ask=ask, size=size), order_id="sell")

    def lifecycle_events(self):
        def screen(code, quantity, order, trades=40, offset=timedelta()):
            at = self.start + offset
            return dict(action="screen", at=at.isoformat(), quote=self.quote(code, at, depth=20),
                        quantity=quantity, order_id=order,
                        market=dict(observed_at=at.isoformat(), strike=1000, underlying_closing_price=1000,
                                    trade_count=trades, trade_volume=100, bid_volume=20, ask_volume=20))
        events = [screen("101", 1, "before-fifth", offset=timedelta(minutes=-31)),
                  screen("101", 1, "thin", trades=1), screen("101", 2, "call"),
                  screen("202", 2, "put"), screen("303", 1, "put-awaiting"),
                  screen("101", 1, "exposure-cap")]
        day = self.start + timedelta(days=1)
        events.append(dict(action="monitor", at=day.isoformat(),
                           quotes=[self.quote("101", day, bid=94, depth=20),
                                   self.quote("202", day, bid=95, depth=20)]))
        for pid, code, bid in ((1, "101", 94), (2, "202", 95)):
            event = dict(action="sell", at=day.isoformat(), position_id=pid, quantity=1,
                         quote=self.quote(code, day, bid=bid, depth=20), order_id=f"partial-{code}")
            events.extend([event, event])
        deadline = self.start + timedelta(days=7)
        events.append(dict(action="monitor", at=deadline.isoformat(),
                           quotes=[self.quote("101", deadline, bid=105, ask=106, depth=20),
                                   self.quote("202", deadline, bid=110, ask=111, depth=20),
                                   self.quote("303", deadline, depth=20, quote_class="synthetic")]))
        events.append(dict(action="monitor", at=datetime(2026, 12, 21, 21, tzinfo=timezone.utc).isoformat(),
                           quotes=[]))
        return events

    def test_lifecycle_expected_costs_and_awaiting_settlement(self):
        events = self.lifecycle_events()
        baseline = self.run_replay(events)
        report = self.run_replay(events, RATES)
        self.assertEqual(report, self.run_replay(events, RATES))
        costs = report.pop("cost_scenario")
        self.assertEqual(report, baseline)  # opt-in report must not change a replay decision or fill
        self.assertEqual(len(baseline["رویدادهای ردشده"]), 3)
        call, put, awaiting = costs["positions"]
        self.assertEqual([r["realized_gross_pnl_rial"] for r in (call, put, awaiting)], [-10, 50, None])
        self.assertEqual([r["realized_net_pnl_rial"] for r in (call, put, awaiting)], [-18, 42, None])
        self.assertEqual([r["realized_spread_cost_rial"] for r in (call, put, awaiting)], ["45.0", "40.0", None])
        self.assertEqual(awaiting["status"], "EXPIRY_REVIEW")
        self.assertEqual(awaiting["pending_entry_costs_rial"], 2)
        summary = costs["summary"]
        self.assertEqual(summary["realized_gross_pnl_rial"], 40)
        self.assertEqual(summary["realized_costs_rial"], 16)
        self.assertEqual(summary["realized_net_pnl_rial"], 24)
        self.assertEqual(summary["all_fee_rial"], 11)
        self.assertEqual(summary["all_slippage_rial"], 7)
        self.assertEqual(summary["all_scenario_cash_costs_rial"], 18)
        self.assertEqual(summary["scenario_cash_rial"], 99022)
        self.assertEqual(summary["realized_spread_cost_rial"], "85.0")
        self.assertEqual(summary["midpoint_gross_pnl_rial"], "125.0")
        self.assertEqual(summary["remaining_principal_rial"], 1000)
        self.assertIsNone(summary["portfolio_net_pnl_rial"])
        self.assertFalse(costs["execution_eligible"])
        self.assertFalse(costs["applied"])
        self.assertFalse(costs["source_verified"])

    def test_partial_exit_allocates_entry_costs_and_rounds_once(self):
        rates = dict(buy_fee_bps=25, sell_fee_bps=20, buy_slippage_bps=10, sell_slippage_bps=10)
        sale = self.sell()
        report = self.run_replay([self.buy(3), sale, sale], rates)
        self.assertEqual(report["رویدادهای ردشده"], [])
        row = report["cost_scenario"]["positions"][0]
        self.assertEqual((row["sold_quantity"], row["remaining_quantity"]), (1, 2))
        self.assertEqual((row["buy_fee_rial"], row["buy_slippage_rial"]), (8, 3))
        self.assertEqual((row["realized_buy_fee_rial"], row["realized_buy_slippage_rial"]), (2, 1))
        self.assertEqual((row["sell_fee_rial"], row["sell_slippage_rial"]), (3, 2))
        self.assertEqual(row["pending_entry_costs_rial"], 8)
        self.assertEqual(row["realized_net_pnl_rial"], 92)
        self.assertEqual(row["realized_spread_cost_rial"], "15.0")
        self.assertEqual(row["midpoint_gross_pnl_rial"], "115.0")
        self.assertEqual(len(report["تاریخچه"][0]["exit_orders"]), 1)
        self.assertEqual(report["cost_scenario"]["summary"]["all_scenario_cash_costs_rial"], 16)

    def test_zero_costs_preserve_bid_ask_pnl_without_double_charging_spread(self):
        result = self.run_replay([self.buy(1), self.sell()], ZERO)["cost_scenario"]["summary"]
        self.assertEqual(result["realized_gross_pnl_rial"], 100)
        self.assertEqual(result["realized_net_pnl_rial"], 100)
        self.assertEqual(result["portfolio_net_pnl_rial"], 100)
        self.assertEqual(result["realized_spread_cost_rial"], "15.0")
        self.assertEqual(result["all_scenario_cash_costs_rial"], 0)

    def test_odd_spread_preserves_exact_half_rial(self):
        self.contracts[0]["contract_size"] = 1
        result = self.run_replay([self.buy(1, size=1), self.sell(bid=104, ask=106, size=1)], ZERO)
        row = result["cost_scenario"]["positions"][0]
        self.assertEqual(row["realized_spread_cost_rial"], "1.5")
        self.assertEqual(row["midpoint_gross_pnl_rial"], "5.5")

    def test_unclosed_position_entry_cost_not_realized_and_no_total_net_value(self):
        result = self.run_replay([self.buy(1)], RATES)["cost_scenario"]
        self.assertIsNone(result["positions"][0]["realized_net_pnl_rial"])
        summary = result["summary"]
        self.assertEqual(summary["realized_net_pnl_rial"], 0)
        self.assertEqual(summary["pending_entry_costs_rial"], 2)
        self.assertEqual(summary["scenario_cash_rial"], 98998)
        self.assertIsNone(summary["portfolio_net_pnl_rial"])

    def test_empty_fills_and_rejected_event_cost_zero(self):
        events = [dict(action="pause", at=self.start.isoformat()), self.buy(1)]
        report = self.run_replay(events, RATES)
        self.assertEqual(len(report["رویدادهای ردشده"]), 1)
        self.assertEqual(report["cost_scenario"]["positions"], [])
        summary = report["cost_scenario"]["summary"]
        self.assertEqual(summary["all_scenario_cash_costs_rial"], 0)
        self.assertEqual(summary["scenario_cash_rial"], 100000)

    def test_scenario_validation_and_copy(self):
        for value in (None, {}, dict(RATES, extra=1), dict(RATES, buy_fee_bps=True),
                      dict(RATES, buy_fee_bps=-1), dict(RATES, buy_fee_bps=10001),
                      dict(RATES, buy_fee_bps=1.5), dict(RATES, buy_fee_bps="10")):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    parse_scenario(value)
        result = parse_scenario(RATES)
        result["buy_fee_bps"] = 100
        self.assertEqual(RATES["buy_fee_bps"], 10)
        with self.assertRaises(ValueError):
            self.run_replay([self.buy(1)], {})

    def test_inconsistent_evidence_fails_without_fabricating_result(self):
        account = dict(initial_equity=1000, cash=1004, allocated=0, realized_pnl=4)
        fill = dict(position_id=1, order_id="x", price=104, quantity=1, filled_at="synthetic",
                    quote=json.dumps(dict(bid=104, ask=106)))
        pos = dict(id=1, quantity=1, remaining=0, contract_size=1, entry_price=100,
                   entry_quote=dict(bid=99, ask=100), status="CLOSED", realized_pnl=4,
                   exit_orders=[{key: fill[key] for key in ("order_id", "quantity", "price", "filled_at")}])
        report = cost_report([pos], account, [fill], ZERO, input_class="synthetic_fixture")
        self.assertEqual(report["summary"]["realized_net_pnl_rial"], 4)
        for p, a, f in ((pos, account, []), (pos, account, [fill, fill]),
                        (pos, account, [dict(fill, quote="null")]),
                        (pos, account, [dict(fill, quote='{"bid":103,"ask":106}')]),
                        (dict(pos, realized_pnl=None), account, [fill]),
                        (pos, dict(account, cash=1005), [fill])):
            with self.subTest(p=p, a=a, f=f):
                with self.assertRaises(ValueError):
                    cost_report([p], a, f, ZERO, input_class="synthetic_fixture")

    def test_cli_flag_is_optional_and_never_opens_requested_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = {
                "catalog": self.contracts,
                "policy": asdict(self.policy),
                "events": [self.buy(1), self.sell()],
                "calendar": {"source": "synthetic test calendar", "sessions": {
                    day: ["09:00-10:00"] for day in self.sessions}},
                "cost": RATES,
            }
            for name, data in inputs.items():
                (root / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
            db = root / "must-not-exist.db"
            args = ["paper", "--db", str(db), "--catalog", str(root / "catalog.json"),
                    "--policy", str(root / "policy.json"), "replay", "--events", str(root / "events.json"),
                    "--calendar", str(root / "calendar.json"), "--equity", "100000",
                    "--input-class", "synthetic_fixture"]

            def invoke(extra):
                with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                    status = main(args + extra)
                return status, out.getvalue(), err.getvalue()
            status, raw, err = invoke([])
            self.assertEqual(status, 0, err)
            baseline = json.loads(raw)
            self.assertNotIn("cost_scenario", baseline)
            status, raw, err = invoke(["--cost-scenario", str(root / "cost.json")])
            self.assertEqual(status, 0, err)
            report = json.loads(raw)
            self.assertIn("cost_scenario", report)
            report.pop("cost_scenario")
            self.assertEqual(report, baseline)
            (root / "cost.json").write_text("null", encoding="utf-8")
            status, output, _ = invoke(["--cost-scenario", str(root / "cost.json")])
            self.assertEqual(status, 1)
            self.assertEqual(output, "")
            self.assertFalse(db.exists())


if __name__ == "__main__":
    unittest.main()
