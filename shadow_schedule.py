"""Optional one-shot Tehran-time gate for the public Shadow Watch collector."""

import argparse
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import shadow_collector as collector
import shadow_watch as watch


def interval(value):
    pattern = r"([01][0-9]|2[0-3]):[0-5][0-9]"
    watch.require(isinstance(value, str) and re.fullmatch(f"{pattern}-{pattern}", value),
                  "interval must be HH:MM-HH:MM in Tehran time")
    start, end = map(time.fromisoformat, value.split("-"))
    watch.require(start < end, "interval must be increasing within one Tehran date")
    return start, end


def intervals(values):
    watch.require(isinstance(values, list) and values, "at least one interval is required")
    result = sorted(map(interval, values))
    watch.require(all(left[1] <= right[0] for left, right in zip(result, result[1:])),
                  "intervals must not overlap")
    return result


def _calendar_details(path, *, review=False):
    data, raw = watch.read_object(path, watch.MAX_META)
    source, sessions = data.get("source"), data.get("sessions")
    watch.require(isinstance(source, str) and source.strip()
                  and isinstance(sessions, dict) and sessions,
                  "schedule calendar requires source and non-empty dated sessions")
    hours = {}
    for day, values in sessions.items():
        watch.require(date.fromisoformat(day).isoformat() == day,
                      "session date must be canonical YYYY-MM-DD")
        hours[day] = [] if review and values == [] else intervals(values)
    return hours, watch.digest(raw), source.strip().casefold(), data


def load_calendar(path):
    hours, digest, _, _ = _calendar_details(path)
    return hours, digest


IDENTITY = ("source_id", "publisher_id", "origin_publisher_id", "origin_document_id", "notice_id")
FRESHNESS = ("published_at", "retrieved_at", "effective_date", "valid_until", "notice_id")
SCOPE = ("venue", "instrument_type", "market", "underlying_category", "trading_phase")
REVIEW_FLAGS = {"execution_eligible": False, "applied": False, "source_verified": False}


def _metadata(data):
    fields = set(data) - {"source", "sessions"}
    watch.require(fields <= set(IDENTITY + FRESHNESS + SCOPE), "unsupported review metadata")
    meta = {}
    for key in fields:
        value = data[key]
        watch.require(isinstance(value, str) and 1 <= len(value) <= 128, "invalid metadata")
        if key in ("published_at", "retrieved_at"):
            pattern = (r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                       r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")
            watch.require(re.fullmatch(pattern, value) and not value.endswith("-00:00"),
                          "explicit time offset required")
            meta[key] = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
        elif key in ("effective_date", "valid_until"):
            parsed = date.fromisoformat(value)
            watch.require(parsed.isoformat() == value, "invalid validity date")
            meta[key] = parsed
        else:
            watch.require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", value), "invalid identifier")
            meta[key] = value.casefold()
    return meta


def _independence(a, b):
    issues = []
    if not all(k in m for m in (a, b) for k in IDENTITY):
        issues.append("missing_provenance")
    for key, reason in (("source_id", "same_identity"), ("origin_document_id", "shared_document"),
                        ("notice_id", "shared_notice")):
        if key in a and a[key] == b.get(key):
            issues.append(reason)
    publishers = [{m[k] for k in ("publisher_id", "origin_publisher_id") if k in m}
                  for m in (a, b)]
    if publishers[0] & publishers[1]:
        issues.append("same_publisher")
    if any("origin_publisher_id" in m and "publisher_id" in m
           and m["origin_publisher_id"] != m["publisher_id"] for m in (a, b)):
        issues.append("republication")
    return issues or ["unverified"]


def _scope(a, b):
    issues = [key + "_mismatch" for key in SCOPE if key in a and key in b and a[key] != b[key]]
    if not all(k in m for m in (a, b) for k in SCOPE):
        issues.append("unspecified")
    supported = {"venue": ("tse", "ifb"), "instrument_type": ("option",),
                 "market": ("options",), "trading_phase": ("continuous",)}
    if any(k in m and m[k] not in allowed for m in (a, b) for k, allowed in supported.items()):
        issues.append("unsupported_scope")
    return issues or ["compatible_claims"]


def _freshness(meta, local, day):
    issues = []
    if not all(k in meta for k in FRESHNESS):
        issues.append("missing_freshness")
    published, retrieved = meta.get("published_at"), meta.get("retrieved_at")
    start, end = meta.get("effective_date"), meta.get("valid_until")
    if published and published > local:
        issues.append("future_publication")
    if retrieved and retrieved > local:
        issues.append("future_retrieval")
    if published and retrieved and published > retrieved:
        issues.append("publication_after_retrieval")
    if start and end and start > end:
        issues.append("invalid_range")
    if end and local.date() > end:
        issues.append("expired")
    if (start and day < start) or (end and day > end):
        issues.append("outside_validity")
    return issues


def _compare(left, right):
    if left is None or right is None:
        return "unknown"
    return "match" if left == right else "conflict"


def _remaining(earliest, *groups):
    """Intersect sorted, half-open spans without materializing any sessions."""
    if any(group is None for group in groups):
        return None
    streams = [iter(group) for group in groups]
    spans = [next(stream, None) for stream in streams]
    while all(spans):
        index = min(range(len(spans)), key=lambda i: spans[i][1])
        if max(earliest, *(start for start, _ in spans)) < spans[index][1]:
            return True
        spans[index] = next(streams[index], None)
    return False


def review_calendars(active, windows, paths, at):
    """Compare claims offline. Neither agreement nor metadata establishes authenticity."""
    watch.require(at.utcoffset() is not None, "aware review time required")
    local = at.astimezone(ZoneInfo("Asia/Tehran"))
    left, right = paths
    watch.require(isinstance(left, Path) and isinstance(right, Path), "invalid calendar paths")
    watch.require(not left.samefile(right), "identical calendar input")
    a, ah, source_a, raw_a = _calendar_details(left, review=True)
    b, bh, source_b, raw_b = _calendar_details(right, review=True)
    watch.require(ah != bh and source_a != source_b, "duplicate calendar source")
    ma, mb = _metadata(raw_a), _metadata(raw_b)
    scope, independence = _scope(ma, mb), _independence(ma, mb)
    result = {**REVIEW_FLAGS, "input_sha256": [ah, bh], "days": {},
              "scope": scope, "independence": independence}
    for offset in range(14):
        current = local.date() + timedelta(days=offset)
        day = current.isoformat()
        existing, first, second = active.get(day), a.get(day), b.get(day)
        earliest = time.min if offset else local.time()
        overlap = {name: _remaining(earliest, spans, windows)
                   for name, spans in (("a", first), ("b", second), ("active", existing))}
        overlap["both_sources"] = _remaining(earliest, first, second, windows)
        freshness = {"a": _freshness(ma, local, current), "b": _freshness(mb, local, current)}
        if first is None or second is None:
            status = "missing_evidence" if first is second else "one_source_only"
        elif first != second:
            status = "disagreement"
        elif existing and existing != first:
            status = "active_conflict"
        elif not first:
            status = "closed"
        elif not overlap["a"]:
            status = "no_overlap"
        elif existing:
            status = "matches_active"
        elif (ma or mb) and (scope != ["compatible_claims"] or independence != ["unverified"]
                             or any(freshness.values())):
            status = "insufficient_evidence"
        else:
            status = "review_only"
        row = {"status": status, "listed": bool(existing), "freshness": freshness,
               "a_vs_active": _compare(first, existing), "b_vs_active": _compare(second, existing),
               "a_vs_b": _compare(first, second), "remaining_overlap": overlap,
               "availability": {key: "unknown" if spans is None else "hours" if spans else "closed"
                                for key, spans in (("a", first), ("b", second))}}
        if status == "review_only":
            row["proposed_hours"] = [f"{start:%H:%M}-{end:%H:%M}" for start, end in first]
        result["days"][day] = row
    return result


def containing(spans, at):
    return next((span for span in spans if span[0] <= at < span[1]), None)


def calendar_coverage(sessions, windows, at):
    """Describe configured overlaps only. Never infer exchange sessions."""
    local = at.astimezone(ZoneInfo("Asia/Tehran"))
    today = local.date().isoformat()
    first = last = None
    remaining = False
    for day in sorted(sessions):
        if day < today:
            continue
        i = 0
        for start, end in sessions[day]:
            if day == today and end <= local.time():
                continue
            remaining = True
            while i < len(windows) and windows[i][1] <= start:
                i += 1
            j = i
            while j < len(windows) and windows[j][0] < end:
                left, right = max(start, windows[j][0]), min(end, windows[j][1])
                if day > today or right > local.time():
                    if first is None:
                        first = f"{day} {left:%H:%M}"
                    last = f"{day} {right:%H:%M}"
                j += 1
    if first is None:
        status = "no_overlap" if remaining else "exhausted"
    elif last[:10] == today:
        status = "last_day"
    else:
        status = "scheduled"
    return {"status": status, "first_start_tehran": first, "last_end_tehran": last,
            "last_listed_date": max(sessions)}


def schedule_slot(sessions, windows, at):
    local = at.astimezone(ZoneInfo("Asia/Tehran"))
    day = local.date().isoformat()
    if day not in sessions:
        return None, "no_listed_session"
    session = containing(sessions[day], local.time())
    if session is None:
        return None, "outside_session_hours"
    window = containing(windows, local.time())
    if window is None:
        return None, "outside_collection_window"
    return (day, session, window), None


def scheduled_capture(calendar, windows, *, dry_run=False, **network):
    sessions, digest = load_calendar(calendar)
    windows = intervals(windows)
    try:
        ZoneInfo("Asia/Tehran")
    except ZoneInfoNotFoundError as error:
        raise watch.ArchiveError("Asia/Tehran timezone data is required") from error

    def active(at):
        slot, reason = schedule_slot(sessions, windows, at)
        fields = {"at_tehran": at.astimezone(ZoneInfo("Asia/Tehran")).isoformat(),
                  "calendar_sha256": digest}
        if reason is not None:
            raise collector.CaptureSkipped(reason, **fields)
        return slot, fields

    initial = collector.checked_clock(collector.utc_now())
    slot, fields = active(initial)
    if dry_run:
        raise collector.CaptureSkipped("dry_run", **fields)

    def gate(at):
        collector.checked_clock(at, initial)
        current, fields = active(at)
        if current != slot:
            raise collector.CaptureSkipped("collection_slot_changed", **fields)

    return collector.collect(gate=gate, **network)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calendar", required=True, type=Path,
                        help="operator-supplied JSON calendar with dated session hours")
    parser.add_argument("--window", required=True, action="append", metavar="HH:MM-HH:MM",
                        help="Tehran collection window, start inclusive and end exclusive; repeatable")
    parser.add_argument("--dry-run", action="store_true", help="check the gate without any HTTP request")
    collector.add_network_options(parser)
    args = parser.parse_args(argv)
    return collector.run_capture(lambda: scheduled_capture(
        args.calendar, args.window, dry_run=args.dry_run, timeout=args.timeout, backoff=args.backoff))


if __name__ == "__main__":
    raise SystemExit(main())
