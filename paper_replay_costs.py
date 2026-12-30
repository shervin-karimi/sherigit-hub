"""Read-only, hypothetical costs on accepted fills of a disposable replay.

Neither rates nor price-impact assumptions are market evidence. The ledger's
ask/bid fills already include spread. Never use this as an execution gate.
"""

import json

BPS = 10_000
SCENARIO_FIELDS = frozenset({
    "buy_fee_bps", "sell_fee_bps", "buy_slippage_bps", "sell_slippage_bps",
})


def parse_scenario(value):
    if not isinstance(value, dict) or set(value) != SCENARIO_FIELDS:
        raise ValueError("cost scenario requires exactly four fee/slippage bps fields")
    if any(type(v) is not int or not 0 <= v <= BPS for v in value.values()):
        raise ValueError("cost scenario bps must be integers from 0 to 10000")
    # A copy prevents accidental changes to the caller's assumptions.
    return dict(value)


def charge(notional, bps):
    """Hypothetical whole-rial cost, rounded up once per accepted order."""
    return (notional * bps + BPS - 1) // BPS


def half_rial(value):
    """Exact string in rials from integer half-rial units (no floats)."""
    sign = "-" if value < 0 else ""
    return f"{sign}{abs(value) // 2}.{5 if abs(value) % 2 else 0}"


def spread_units(quote, side, price, units):
    if not isinstance(quote, dict):
        raise ValueError("cost report requires original quote evidence for each fill")
    bid, ask = quote.get("bid"), quote.get("ask")
    if (type(bid) is not int or type(ask) is not int
            or not 0 < bid <= ask or price != (ask if side == "buy" else bid)):
        raise ValueError("cost report fill price/quote mismatch")
    # For execution vs quoted midpoint, this is twice the rial spread cost.
    return (ask - bid) * units


def position_costs(position, fills, rates):
    quantity, remaining = position["quantity"], position["remaining"]
    size, price = position["contract_size"], position["entry_price"]
    if (any(type(v) is not int for v in (quantity, remaining, size, price))
            or not 0 <= remaining <= quantity or min(quantity, size, price) <= 0):
        raise ValueError("cost report invalid replay position quantities")
    sold = quantity - remaining
    if sum(fill["quantity"] for fill in fills) != sold:
        raise ValueError("cost report missing or inconsistent exit fills")
    expected = [{key: fill[key] for key in ("order_id", "quantity", "price", "filled_at")}
                for fill in fills]
    if expected != position["exit_orders"]:
        raise ValueError("cost report exit fills do not match replay history")

    entry_notional = quantity * size * price
    buy_fee = charge(entry_notional, rates["buy_fee_bps"])
    buy_slippage = charge(entry_notional, rates["buy_slippage_bps"])
    # Realized entry charges are allocated by sold quantity; whole-rial
    # remainder stays with open units. Full closure allocates the entire charge.
    realized_buy_fee = buy_fee * sold // quantity
    realized_buy_slippage = buy_slippage * sold // quantity
    pending_buy_cost = buy_fee + buy_slippage - realized_buy_fee - realized_buy_slippage
    entry_spread = spread_units(position["entry_quote"], "buy", price, quantity * size)
    realized_spread = entry_spread * sold // quantity

    sell_notional = sell_fee = sell_slippage = 0
    for fill in fills:
        fill_qty, fill_price = fill["quantity"], fill["price"]
        if type(fill_qty) is not int or type(fill_price) is not int or min(fill_qty, fill_price) <= 0:
            raise ValueError("cost report invalid exit fill")
        units = fill_qty * size
        notional = fill_price * units
        sell_notional += notional
        sell_fee += charge(notional, rates["sell_fee_bps"])
        sell_slippage += charge(notional, rates["sell_slippage_bps"])
        realized_spread += spread_units(json.loads(fill["quote"]), "sell", fill_price, units)

    gross = sell_notional - sold * size * price
    # Preserve unknown settlement or unavailable execution evidence. A position
    # with no sold units has no realized result, not a zero-priced exit.
    if sold and (type(position["realized_pnl"]) is not int or position["realized_pnl"] != gross):
        raise ValueError("cost report realized PnL cannot be reconciled")
    realized_cost = realized_buy_fee + realized_buy_slippage + sell_fee + sell_slippage
    return {
        "position_id": position["id"],
        "status": position["status"],
        "sold_quantity": sold,
        "remaining_quantity": remaining,
        "entry_notional_rial": entry_notional,
        "exit_notional_rial": sell_notional,
        "remaining_principal_rial": price * remaining * size,
        "buy_fee_rial": buy_fee,
        "sell_fee_rial": sell_fee,
        "buy_slippage_rial": buy_slippage,
        "sell_slippage_rial": sell_slippage,
        "realized_buy_fee_rial": realized_buy_fee,
        "realized_buy_slippage_rial": realized_buy_slippage,
        "pending_entry_costs_rial": pending_buy_cost,
        "realized_gross_pnl_rial": gross if sold else None,
        "realized_costs_rial": realized_cost,
        "realized_net_pnl_rial": gross - realized_cost if sold else None,
        "realized_spread_cost_rial": half_rial(realized_spread) if sold else None,
        "midpoint_gross_pnl_rial": half_rial(2 * gross + realized_spread) if sold else None,
        "pending_entry_spread_rial": half_rial(entry_spread * remaining // quantity),
    }, realized_spread


def cost_report(history, account, fills, scenario, *, input_class):
    """Calculate on accepted fills, not on quotes, rejected events or retries."""
    rates = parse_scenario(scenario)
    by_position = {}
    seen = set()
    for fill in fills:
        key = fill["order_id"]
        if key in seen:
            raise ValueError("cost report duplicate exit fill")
        seen.add(key)
        by_position.setdefault(fill["position_id"], []).append(fill)

    rows, spread = [], 0
    ids = set()
    for position in history:
        pid = position["id"]
        if pid in ids:
            raise ValueError("cost report duplicate position")
        ids.add(pid)
        row, row_spread = position_costs(position, by_position.pop(pid, []), rates)
        rows.append(row)
        spread += row_spread
    if by_position:
        raise ValueError("cost report orphan exit fill")

    def total(field):
        return sum(row[field] for row in rows if row[field] is not None)

    gross = total("realized_gross_pnl_rial")
    realized_cost = total("realized_costs_rial")
    pending_cost = total("pending_entry_costs_rial")
    cash_cost = sum(total(k) for k in (
        "buy_fee_rial", "sell_fee_rial", "buy_slippage_rial", "sell_slippage_rial"))
    if (account["realized_pnl"] != gross
            or account["allocated"] != total("remaining_principal_rial")
            or account["cash"] != account["initial_equity"] - total("entry_notional_rial") + total("exit_notional_rial")
            or cash_cost != realized_cost + pending_cost):
        raise ValueError("cost report cannot reconcile with replay account")
    scenario_cash = account["cash"] - cash_cost
    return {
        "classification": "RESEARCH_ONLY_COST_SCENARIO",
        "execution_eligible": False,
        "applied": False,
        "source_verified": False,
        "input_class": input_class,
        "assumptions_bps": rates,
        "assumptions_note": (
            "Illustrative charges on accepted bid/ask notionals, individually rounded up per order; "
            "not official tariffs, not a liquidity/price-impact forecast. "
            "Spread is already in gross PnL and is not charged again. "
            "Fees/slippage do not change replay fills, sizing or risk limits. "
            "No settlement estimate; no additional taxes or other charges modeled."
        ),
        "positions": rows,
        "summary": {
            "realized_gross_pnl_rial": gross,
            "realized_costs_rial": realized_cost,
            "realized_net_pnl_rial": gross - realized_cost,
            "realized_spread_cost_rial": half_rial(spread),
            "midpoint_gross_pnl_rial": half_rial(2 * gross + spread),
            "pending_entry_costs_rial": pending_cost,
            "all_fee_rial": total("buy_fee_rial") + total("sell_fee_rial"),
            "all_slippage_rial": total("buy_slippage_rial") + total("sell_slippage_rial"),
            "all_scenario_cash_costs_rial": cash_cost,
            "gross_replay_cash_rial": account["cash"],
            "scenario_cash_rial": scenario_cash,
            "scenario_cash_shortfall": scenario_cash < 0,
            "remaining_principal_rial": account["allocated"],
            "unclosed_position_count": sum(row["remaining_quantity"] > 0 for row in rows),
            "expiry_review_position_count": sum(row["status"] == "EXPIRY_REVIEW" for row in rows),
            "portfolio_net_pnl_rial": None if any(row["remaining_quantity"] for row in rows) else gross - realized_cost,
        },
    }


def from_replay_ledger(ledger, report, scenario):
    """Called only before the replay's private temporary ledger is disposed."""
    with ledger.transaction(write=False) as db:
        fills = [dict(row) for row in db.execute(
            "SELECT position_id, order_id, quantity, price, filled_at, quote "
            "FROM paper_exits ORDER BY rowid"
        )]
    return cost_report(report["تاریخچه"], report["حساب"], fills, scenario,
                       input_class=report["ردهٔ ورودی"])
