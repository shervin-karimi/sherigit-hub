"""Offline tests for quote depth validation."""

from datetime import datetime, timedelta, timezone

import pytest

from paper_quotes import (
    Quote, load_catalog, MAX_SQLITE_INT
)


@pytest.fixture
def inputs():
    now = datetime(
        2026, 11, 21, 7, tzinfo=timezone.utc
    )
    contract = {
        "ins_code": "101",
        "symbol": "TEST",
        "option_type": "CALL",
        "contract_size": 10,
        "source": "test-provider",
        "expires_at": (
            now + timedelta(days=30)
        ).isoformat(),
        "first_trading_date": "2026-11-15",
        "last_trading_date": "2026-12-21",
    }
    data = {
        **contract,
        "best_bid": 99,
        "best_ask": 100,
        "quoted_at": now.isoformat(),
        "received_at": now.isoformat(),
        "quote_class": "provider",
    }
    return now, load_catalog([contract]), data


@pytest.mark.parametrize("bid,ask", [
    (0, 0),
    (0, 100),
    (100, 0),
    (1, 1),
    (100, 200),
    (MAX_SQLITE_INT, MAX_SQLITE_INT),
])
def test_valid_depth(inputs, bid, ask):
    now, catalog, data = inputs
    quote = Quote.parse(
        dict(data, bid_volume=bid, ask_volume=ask),
        now, catalog,
    )
    assert quote.has_depth
    quote.require_depth()
    assert quote.bid_volume == bid
    assert quote.ask_volume == ask
    audit = quote.audit(now)
    assert audit["bid_volume"] == bid
    assert audit["ask_volume"] == ask


@pytest.mark.parametrize("value", [
    -1, True, False, 1.5, "100", None,
    MAX_SQLITE_INT + 1,
])
@pytest.mark.parametrize("field", [
    "bid_volume", "ask_volume",
])
def test_invalid_depth(inputs, value, field):
    now, catalog, data = inputs
    data.update(bid_volume=100, ask_volume=100)
    data[field] = value
    with pytest.raises(ValueError, match="depth"):
        Quote.parse(data, now, catalog)


@pytest.mark.parametrize("field", [
    "bid_volume", "ask_volume",
])
def test_incomplete_depth(inputs, field):
    now, catalog, data = inputs
    data[field] = 100
    with pytest.raises(ValueError, match="depth"):
        Quote.parse(data, now, catalog)


def test_legacy_quote(inputs):
    now, catalog, data = inputs
    quote = Quote.parse(data, now, catalog)
    assert not quote.has_depth
    with pytest.raises(ValueError, match="depth"):
        quote.require_depth()
    audit = quote.audit(now)
    assert "bid_volume" not in audit
    assert "ask_volume" not in audit


def test_depth_cannot_bypass_staleness(inputs):
    now, catalog, data = inputs
    data.update(
        bid_volume=100,
        ask_volume=100,
        quoted_at=(
            now - timedelta(minutes=6)
        ).isoformat(),
    )
    with pytest.raises(ValueError, match="stale"):
        Quote.parse(data, now, catalog)


def test_depth_cannot_bypass_source(inputs):
    now, catalog, data = inputs
    data.update(
        bid_volume=100,
        ask_volume=100,
        source="untrusted-provider",
    )
    with pytest.raises(ValueError, match="source"):
        Quote.parse(data, now, catalog)
