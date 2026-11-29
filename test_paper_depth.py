"""Offline transactional depth regression tests."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Barrier
from types import SimpleNamespace

import pytest

from paper_quotes import Quote
from paper_depth import initialize_depth, reserve_depth


@pytest.fixture
def quote():
    now = datetime(
        2026, 11, 21, 7, tzinfo=timezone.utc
    )
    instrument = SimpleNamespace(
        source="synthetic-provider",
        ins_code="101",
    )
    return Quote(
        instrument, 99, 100,
        now, now, 80, 100,
    )


@pytest.fixture
def db():
    connection = sqlite3.connect(":memory:")
    initialize_depth(connection)
    connection.execute("BEGIN IMMEDIATE")
    yield connection
    connection.rollback()
    connection.close()


def usage(db):
    return db.execute(
        "SELECT bid_used, ask_used "
        "FROM paper_quote_depth"
    ).fetchone()


def test_shared_capacity(db, quote):
    reserve_depth(db, quote, "buy", 60)
    reserve_depth(db, quote, "buy", 40)
    with pytest.raises(ValueError, match="remaining"):
        reserve_depth(db, quote, "buy", 1)
    assert usage(db) == (0, 100)


def test_independent_sides(db, quote):
    reserve_depth(db, quote, "buy", 100)
    reserve_depth(db, quote, "sell", 80)
    assert usage(db) == (80, 100)


def test_receipt_does_not_reset_capacity(db, quote):
    reserve_depth(db, quote, "buy", 100)
    later = replace(
        quote,
        received_at=quote.received_at + timedelta(seconds=1),
    )
    with pytest.raises(ValueError, match="remaining"):
        reserve_depth(db, later, "buy", 1)


@pytest.mark.parametrize("changes", [
    {"bid": 98},
    {"ask": 101},
    {"bid_volume": 81},
    {"ask_volume": 101},
])
def test_conflicting_snapshot(db, quote, changes):
    reserve_depth(db, quote, "buy", 10)
    with pytest.raises(ValueError, match="conflicting"):
        reserve_depth(
            db, replace(quote, **changes), "buy", 10
        )
    assert usage(db) == (0, 10)


def test_older_snapshot(db, quote):
    reserve_depth(db, quote, "buy", 10)
    older = replace(
        quote,
        quoted_at=quote.quoted_at - timedelta(seconds=1),
    )
    with pytest.raises(ValueError, match="older"):
        reserve_depth(db, older, "buy", 1)


def test_missing_depth(db, quote):
    legacy = replace(
        quote, bid_volume=None, ask_volume=None
    )
    with pytest.raises(ValueError, match="depth"):
        reserve_depth(db, legacy, "buy", 1)
    assert usage(db) is None


def test_zero_capacity(db, quote):
    empty = replace(quote, ask_volume=0)
    with pytest.raises(ValueError, match="remaining"):
        reserve_depth(db, empty, "buy", 1)
    assert usage(db) is None


@pytest.mark.parametrize("quantity", [
    0, -1, True, 1.5, "10"
])
def test_invalid_quantity(db, quote, quantity):
    with pytest.raises(ValueError):
        reserve_depth(db, quote, "buy", quantity)
    assert usage(db) is None


def test_invalid_side(db, quote):
    with pytest.raises(ValueError, match="side"):
        reserve_depth(db, quote, "invalid", 1)


def test_transaction_required(db, quote):
    db.rollback()
    with pytest.raises(RuntimeError, match="transaction"):
        reserve_depth(db, quote, "buy", 1)


def test_outer_rollback(db, quote):
    reserve_depth(db, quote, "buy", 100)
    db.rollback()
    assert usage(db) is None


def test_persistence(tmp_path, quote):
    path = tmp_path / "depth.db"

    first = sqlite3.connect(path)
    initialize_depth(first)
    first.execute("BEGIN IMMEDIATE")
    reserve_depth(first, quote, "buy", 90)
    first.commit()
    first.close()

    second = sqlite3.connect(path)
    try:
        second.execute("BEGIN IMMEDIATE")
        with pytest.raises(ValueError, match="remaining"):
            reserve_depth(second, quote, "buy", 11)
        reserve_depth(second, quote, "buy", 10)
        second.commit()
        assert usage(second) == (0, 100)
    finally:
        second.close()


def test_concurrent_orders(tmp_path, quote):
    path = tmp_path / "concurrent.db"

    connection = sqlite3.connect(path)
    initialize_depth(connection)
    connection.commit()
    connection.close()

    barrier = Barrier(2)

    def worker():
        db = sqlite3.connect(path, timeout=10)
        try:
            barrier.wait(timeout=10)
            db.execute("BEGIN IMMEDIATE")
            try:
                reserve_depth(db, quote, "buy", 60)
            except ValueError as error:
                db.rollback()
                assert str(error) == (
                    "insufficient remaining depth"
                )
                return "rejected"
            db.commit()
            return "accepted"
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda _: worker(), range(2)
        ))

    assert sorted(results) == [
        "accepted", "rejected"
    ]

    connection = sqlite3.connect(path)
    try:
        assert usage(connection) == (0, 60)
    finally:
        connection.close()
