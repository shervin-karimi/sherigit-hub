"""Manual five-attempt research campaign on an existing observation archive.

No scheduler, verified-session claim, execution or market orders. Each day
requires an operator's explicit observation that the market is open.
"""
import argparse
from datetime import date
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

import shadow_collector as collector
import shadow_watch as watch

MAX_ATTEMPTS = 5
STREAM = Path("data/observations/tsetmc-options/manual-v1")
ATTEMPTS = Path("five-day-attempts")
BUNDLE = "five-day-observations.zip"


def read_attempts(root, baseline_head):
    directory = root / ATTEMPTS
    if not os.path.lexists(directory):
        return {}
    watch.require(directory.is_dir() and not directory.is_symlink(), "unsafe attempt directory")
    result = {}
    for p in sorted(directory.iterdir()):
        watch.require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.json", p.name) is not None,
                      "unexpected attempt marker")
        item, _ = watch.read_object(p, watch.MAX_META)
        day = date.fromisoformat(p.stem)
        at = collector.utc(item.get("request_utc"))
        watch.require(
            set(item) == {"schema_version", "tehran_date", "request_utc", "baseline_head_sha256",
                          "operator_observed_market_open"}
            and type(item["schema_version"]) is int and item["schema_version"] == 1
            and item["tehran_date"] == day.isoformat()
            and at.astimezone(collector.TEHRAN).date() == day
            and item["baseline_head_sha256"] == baseline_head
            and item["operator_observed_market_open"] is True,
            "invalid attempt marker",
        )
        result[day] = item
    watch.require(len(result) <= MAX_ATTEMPTS, "attempt budget already exceeded")
    return result


def campaign_state(root, records, baseline_head):
    watch.require(re.fullmatch(r"[0-9a-f]{64}", baseline_head) is not None,
                  "expected baseline head SHA-256 is required")
    watch.require(records and records[0]["head_sha256"] == baseline_head,
                  "original baseline capture missing or changed")
    attempts = read_attempts(root, baseline_head)
    baseline = collector.utc(records[0]["receipt_utc"]).astimezone(collector.TEHRAN).date()
    watch.require(all(day > baseline for day in attempts), "attempt overlaps baseline date")
    captured = []
    for record in records[1:]:
        request = collector.utc(record["request_utc"])
        day = request.astimezone(collector.TEHRAN).date()
        watch.require(day in attempts and day not in captured
                      and attempts[day]["request_utc"] == record["request_utc"],
                      "archive includes a capture outside this campaign")
        captured.append(day)
    return {
        "baseline_date_tehran": baseline.isoformat(),
        "baseline_head_sha256": baseline_head,
        "attempt_dates_tehran": [x.isoformat() for x in sorted(attempts)],
        "capture_dates_tehran": [x.isoformat() for x in captured],
        "attempts_used": len(attempts),
        "new_captures": len(captured),
        "attempts_remaining": MAX_ATTEMPTS - len(attempts),
        "total_archive_captures": len(records),
        "archive_head_sha256": records[-1]["head_sha256"],
        "execution_eligible": False,
        "source_verified": False,
        "applied": False,
        "official_market_open_verified": False,
    }


def reserve(root, stream, baseline_head, started):
    """Called by collector under its exclusive stream lock, BEFORE any GET."""
    records = collector.read_stream(stream)
    state = campaign_state(root, records, baseline_head)
    day = collector.utc(started.isoformat()).astimezone(collector.TEHRAN).date()
    prior_dates = [state["baseline_date_tehran"], *state["attempt_dates_tehran"]]
    watch.require(state["attempts_remaining"] > 0, "five-attempt budget exhausted")
    watch.require(day.isoformat() > max(prior_dates),
                  "one attempt per Tehran date, strictly after the baseline/last attempt")
    directory = root / ATTEMPTS
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / f"{day.isoformat()}.json"
    marker = {
        "schema_version": 1,
        "tehran_date": day.isoformat(),
        "request_utc": started.isoformat(),
        "baseline_head_sha256": baseline_head,
        "operator_observed_market_open": True,
    }
    with path.open("xb") as fd:
        os.fchmod(fd.fileno(), 0o600)
        fd.write(collector.json_bytes(marker))
        fd.flush()
        os.fsync(fd.fileno())
    dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
    # The parent entry must also be durable when the attempt directory is new.
    rootfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(rootfd)
    finally:
        os.close(rootfd)
    # A failed network call or crash does not refund this day's attempt.


def existing_stream(root):
    stream = root / STREAM
    watch.require(root.is_dir() and stream.is_dir() and not stream.is_symlink(),
                  "existing research archive required; do not create a new one")
    return stream


def status(root, baseline_head):
    stream = existing_stream(root)
    with collector.locked(stream, exclusive=False):
        return campaign_state(root, collector.read_stream(stream), baseline_head)


def bundle(root, stream, records):
    """Only the already verified observation files, never credentials or repo."""
    output = root / BUNDLE
    with TemporaryDirectory(prefix=".five-day-bundle-", dir=root) as temp:
        staging = Path(temp) / BUNDLE
        with ZipFile(staging, "x", ZIP_DEFLATED) as z:
            for record in records:
                capture = stream / f"{record['sequence']:08d}"
                for name in sorted(collector.FILES):
                    p = capture / name
                    z.write(p, p.relative_to(root))
        staging.chmod(0o600)
        os.replace(staging, output)
    return output


def capture_once(root, baseline_head):
    stream = existing_stream(root)
    # Read-only preflight; reserve() rechecks under the exclusive capture lock.
    pre = status(root, baseline_head)
    watch.require(pre["attempts_remaining"] > 0, "five-attempt budget exhausted")
    result = collector.collect(
        stream=stream, timeout=15, max_attempts=1, backoff=0,
        before_attempt=lambda started: reserve(root, stream, baseline_head, started),
    )
    with collector.locked(stream, exclusive=False):
        records = collector.read_stream(stream)
        info = campaign_state(root, records, baseline_head)
        states = watch.contract_states(records[-1]["path"], records[-1])
        try:
            out = bundle(root, stream, records)
        except OSError:
            out = None
    return {
        "status": "CAPTURE_SAVED" if out is not None else "CAPTURE_SAVED_BUNDLE_FAILED",
        **info,
        "http_status": result["http_status"],
        "receipt_tehran": result["receipt_tehran"],
        "body_sha256": result["body_sha256"],
        "contracts": len(states),
        "two_sided": sum(x["two_sided"] for x in states.values()),
        "candidates": sum(x["candidate_eligible"] for x in states.values()),
        "rank_eligible": sum(x["rank_eligible"] for x in states.values()),
        "zip": str(out) if out is not None else None,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--baseline-head", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--status", action="store_true", help="read-only; no GET")
    mode.add_argument("--market-observed", action="store_true",
                      help="operator has independently observed the market is open; one GET maximum")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        result = (status(args.root, args.baseline_head) if args.status
                  else capture_once(args.root, args.baseline_head))
    except collector.CAPTURE_ERRORS as error:
        print(json.dumps({
            "status": "NOT_COMPLETED",
            "reason": str(error),
            "execution_eligible": False,
            "note": "Check read-only --status; never retry a reserved date automatically.",
        }, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
