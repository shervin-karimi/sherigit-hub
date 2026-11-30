"""Transactional depth accounting for paper execution."""

from paper_quotes import positive_int, timestamp

SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_quote_depth (
    source TEXT NOT NULL,
    ins_code TEXT NOT NULL,
    quoted_at TEXT NOT NULL,
    bid_price INTEGER NOT NULL CHECK (bid_price > 0),
    ask_price INTEGER NOT NULL CHECK (ask_price >= bid_price),
    bid_volume INTEGER NOT NULL CHECK (bid_volume >= 0),
    ask_volume INTEGER NOT NULL CHECK (ask_volume >= 0),
    bid_used INTEGER NOT NULL DEFAULT 0,
    ask_used INTEGER NOT NULL DEFAULT 0,
    CHECK (bid_used BETWEEN 0 AND bid_volume),
    CHECK (ask_used BETWEEN 0 AND ask_volume),
    PRIMARY KEY (source, ins_code, quoted_at)
)
"""


def initialize_depth(db):
    db.execute(SCHEMA)


def validate_price_only(db, quote):
    """Validate a legacy mark against the latest recorded depth."""
    if not db.in_transaction:
        raise RuntimeError("write transaction required")

    at = timestamp(quote.quoted_at).isoformat(
        timespec="microseconds"
    )

    latest = db.execute(
        """
        SELECT quoted_at, bid_price, ask_price
        FROM paper_quote_depth
        WHERE source = ? AND ins_code = ?
        ORDER BY quoted_at DESC
        LIMIT 1
        """,
        (quote.instrument.source, quote.instrument.ins_code),
    ).fetchone()

    if latest is None:
        return

    if at < latest[0]:
        raise ValueError("older depth snapshot")

    if at == latest[0] and (
        quote.bid, quote.ask
    ) != (latest[1], latest[2]):
        raise ValueError("conflicting prices at depth timestamp")


def observe_depth(db, quote):
    """Record a validated snapshot without consuming liquidity.

    The caller owns the write transaction and its commit.
    """
    if not db.in_transaction:
        raise RuntimeError("write transaction required")

    quote.require_depth()

    source = quote.instrument.source
    code = quote.instrument.ins_code
    at = timestamp(quote.quoted_at).isoformat(
        timespec="microseconds"
    )
    key = (source, code, at)

    snapshot = (
        quote.bid,
        quote.ask,
        quote.bid_volume,
        quote.ask_volume,
    )

    latest = db.execute(
        """
        SELECT MAX(quoted_at)
        FROM paper_quote_depth
        WHERE source = ? AND ins_code = ?
        """,
        (source, code),
    ).fetchone()[0]

    if latest is not None and at < latest:
        raise ValueError("older depth snapshot")

    db.execute(
        """
        INSERT INTO paper_quote_depth (
            source, ins_code, quoted_at,
            bid_price, ask_price,
            bid_volume, ask_volume
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (
            source, ins_code, quoted_at
        ) DO NOTHING
        """,
        (*key, *snapshot),
    )

    row = db.execute(
        """
        SELECT bid_price, ask_price,
               bid_volume, ask_volume
        FROM paper_quote_depth
        WHERE source = ? AND ins_code = ?
          AND quoted_at = ?
        """,
        key,
    ).fetchone()

    if tuple(row) != snapshot:
        raise ValueError("conflicting depth snapshot")

    return key


def remaining_depth(db, quote, side):
    """Return validated remaining depth without consuming it."""

    if not db.in_transaction:
        raise RuntimeError("write transaction required")

    if side not in ("buy", "sell"):
        raise ValueError("invalid execution side")

    key = observe_depth(db, quote)

    row = db.execute(
        """
        SELECT bid_volume, ask_volume,
               bid_used, ask_used
        FROM paper_quote_depth
        WHERE source = ? AND ins_code = ?
          AND quoted_at = ?
        """,
        key,
    ).fetchone()

    if side == "buy":
        return row[1] - row[3]

    return row[0] - row[2]


# Maximum spread in basis points, minimum bid/ask
# depth ratio in percent, participation in percent.
PARTICIPATION_TIERS = (
    (50, 80, 30),
    (100, 60, 20),
    (200, 40, 10),
    (300, 20, 5),
)


def participation_percent(quote):
    """Select a deterministic participation tier."""

    quote.require_depth()

    bid = quote.bid
    ask = quote.ask
    bid_volume = quote.bid_volume
    ask_volume = quote.ask_volume

    if (
        type(bid) is not int
        or type(ask) is not int
        or bid <= 0
        or ask < bid
        or bid_volume <= 0
        or ask_volume <= 0
    ):
        return 0

    # Midpoint spread in basis points, without floats.
    spread_numerator = 20000 * (ask - bid)
    spread_denominator = ask + bid

    for max_spread, min_ratio, percent in PARTICIPATION_TIERS:
        if (
            spread_numerator
            <= max_spread * spread_denominator
            and 100 * bid_volume
            >= min_ratio * ask_volume
        ):
            return percent

    return 0


def participation_buy_cap(db, quote):
    """Return remaining cumulative participation capacity."""

    remaining = remaining_depth(db, quote, "buy")
    percent = participation_percent(quote)

    used = quote.ask_volume - remaining
    budget = quote.ask_volume * percent // 100

    return max(0, min(remaining, budget - used))


def reserve_depth(db, quote, side, quantity):
    """Reserve depth inside the caller's write transaction."""

    if not db.in_transaction:
        raise RuntimeError("write transaction required")

    if side not in ("buy", "sell"):
        raise ValueError("invalid execution side")

    quantity = positive_int(quantity, "quantity")
    quote.require_depth()

    db.execute("SAVEPOINT reserve_quote_depth")

    try:
        key = observe_depth(db, quote)

        used, volume = (
            ("ask_used", "ask_volume")
            if side == "buy"
            else ("bid_used", "bid_volume")
        )

        result = db.execute(
            f"""
            UPDATE paper_quote_depth
            SET {used} = {used} + ?
            WHERE source = ? AND ins_code = ?
              AND quoted_at = ?
              AND {volume} - {used} >= ?
            """,
            (quantity, *key, quantity),
        )

        if result.rowcount != 1:
            raise ValueError("insufficient remaining depth")

    except BaseException:
        db.execute(
            "ROLLBACK TO SAVEPOINT reserve_quote_depth"
        )
        db.execute(
            "RELEASE SAVEPOINT reserve_quote_depth"
        )
        raise

    db.execute(
        "RELEASE SAVEPOINT reserve_quote_depth"
    )
