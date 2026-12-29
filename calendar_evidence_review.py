"""Offline, non-authorizing review of explicitly scoped calendar evidence.

Input is a manually normalized research packet, not a calendar or PDF extraction.
A regular-hours claim does not establish that any particular session will occur.
No network, collector, active schedule, or execution interface is used.
"""
import argparse
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import unicodedata
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo


FLAGS = {"execution_eligible": False, "applied": False, "source_verified": False}
MAX_PACKET = 512 * 1024
MAX_ARTIFACT = 4 * 1024 * 1024
MAX_CLAIMS = 128
# A research diagnostic, not an approved source-validity or execution policy.
RETRIEVAL_WARNING_AGE = timedelta(hours=24)
SCOPES = {"venue", "instrument_type", "underlying_category", "underlying_symbol",
          "series_expiry", "trading_phase"}
PHASES = {"trading_hours", "continuous", "pre_open", "closing"}
KINDS = {"regular_rule", "dated_session", "dated_closure", "suspension",
         "reopening", "amendment"}
ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
# Permit compact Persian/Arabic or Latin symbols, not invisible controls or paths.
SYMBOL = re.compile(r"[A-Za-z0-9\u0621-\u063a\u0641-\u064a\u067e\u0686\u0698"
                    r"\u06a9\u06af\u06cc\u06f0-\u06f9_-]{1,48}")
NOTICE = re.compile(r"[A-Za-z0-9\u0621-\u063a\u0641-\u064a\u067e\u0686\u0698"
                    r"\u06a9\u06af\u06cc\u06f0-\u06f9./_-]{1,64}")
HASH = re.compile(r"[a-f0-9]{64}")
ARTIFACT = re.compile(r"notice-[0-9]{1,8}\.pdf")
CLOCK = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"
DIRECT_HOSTS = {"ifb": {"ifb.ir", "www.ifb.ir"}, "tse": {"tse.ir", "www.tse.ir"}}
CLAIM_FIELDS = {"record_id", "source_kind", "publisher_id", "origin_publisher_id",
                "notice_id", "source_url", "document_sha256", "artifact", "published_on",
                "retrieved_at", "valid_from", "valid_until", "scope", "kind", "hours",
                "weekdays", "related_record_ids"}
TEHRAN = ZoneInfo("Asia/Tehran")
IDENTIFIER_TRANSLATION = str.maketrans(
    "يكى٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "یکی01234567890123456789")


class ReviewError(ValueError):
    """Malformed evidence is rejected rather than silently interpreted."""


def require(condition, reason):
    if not condition:
        raise ReviewError(reason)


def fields(value, expected, reason):
    require(type(value) is dict and set(value) == expected, reason)


def match(pattern, value, reason):
    require(type(value) is str and pattern.fullmatch(value) is not None, reason)
    return value


def day(value):
    require(type(value) is str and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value),
            "INVALID_DATE")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ReviewError("INVALID_DATE") from exc


def timestamp(value):
    require(type(value) is str and not value.endswith("-00:00") and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value),
        "INVALID_TIMESTAMP")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
        parsed.astimezone(TEHRAN)
        return parsed
    except (ValueError, OverflowError) as exc:
        raise ReviewError("INVALID_TIMESTAMP") from exc


def normalized_identifier(value, pattern, reason):
    require(type(value) is str and len(value) <= 64, reason)
    value = unicodedata.normalize("NFC", value).translate(IDENTIFIER_TRANSLATION)
    return match(pattern, value, reason)


def scope(value, *, target=False):
    fields(value, SCOPES, "INVALID_SCOPE_FIELDS")
    require(value["venue"] in ("tse", "ifb") and value["instrument_type"] == "option"
            and value["underlying_category"] in ("stock", "fund"), "UNSUPPORTED_SCOPE")
    symbol, expiry = value["underlying_symbol"], value["series_expiry"]
    if symbol is not None:
        symbol = normalized_identifier(symbol, SYMBOL, "INVALID_UNDERLYING_SYMBOL")
    if expiry is not None:
        require(symbol is not None, "EXPIRY_WITHOUT_SYMBOL")
        day(expiry)
    phase = value["trading_phase"]
    require(type(phase) is str and (phase in PHASES or (not target and phase == "all_phases")),
            "UNSUPPORTED_PHASE")
    return {**value, "underlying_symbol": symbol}


def time_ranges(value):
    require(type(value) is list and len(value) <= 16, "INVALID_HOURS")
    for item in value:
        match(re.compile(f"{CLOCK}-{CLOCK}"), item, "INVALID_HOUR_RANGE")
        require(item[:5] < item[6:], "NON_INCREASING_HOURS")
    # Equivalent adjoining spans are merged; overlapping input is rejected.
    spans = []
    for item in sorted(value):
        if spans:
            require(spans[-1][6:] <= item[:5], "OVERLAPPING_HOURS")
            if spans[-1][6:] == item[:5]:
                spans[-1] = spans[-1][:6] + item[6:]
                continue
        spans.append(item)
    return spans


def source_url(value):
    require(type(value) is str and 0 < len(value) <= 512 and value.isascii()
            and not re.search(r"[\s\\%\x00-\x1f\x7f]", value), "INVALID_SOURCE_URL")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        require(parsed.scheme == "https" and host and parsed.netloc == host
                and re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host)
                and "." in host and re.search(r"[a-z]", host.rsplit(".", 1)[-1])
                and not parsed.fragment and re.fullmatch(r"/[A-Za-z0-9/_.-]*", parsed.path)
                and all(part not in (".", "..") for part in parsed.path.split("/")),
                "INVALID_SOURCE_URL")
        if parsed.query:
            require(re.fullmatch(r"(?:id|file|newsid|noticeid)=[0-9]{1,8}", parsed.query),
                    "UNSUPPORTED_SOURCE_QUERY")
    except ValueError as exc:
        raise ReviewError("INVALID_SOURCE_URL") from exc
    return parsed


def validate_claim(value):
    fields(value, CLAIM_FIELDS, "INVALID_CLAIM_FIELDS")
    result = dict(value)
    for key in ("record_id", "publisher_id", "origin_publisher_id"):
        match(ID, value[key], "INVALID_ID")
    result["notice_id"] = normalized_identifier(value["notice_id"], NOTICE, "INVALID_NOTICE_ID").casefold()
    result["scope"] = scope(value["scope"])
    kind = value["kind"]
    require(type(kind) is str and kind in KINDS, "INVALID_CLAIM_KIND")
    require(result["scope"]["trading_phase"] != "all_phases"
            or kind in ("dated_closure", "suspension", "reopening"), "ALL_PHASES_NOT_HOURS")
    url = source_url(value["source_url"])
    require(value["source_kind"] in ("published_document", "republication"), "INVALID_SOURCE_KIND")
    if value["source_kind"] == "published_document":
        venue = result["scope"]["venue"]
        require(value["publisher_id"] == value["origin_publisher_id"] == venue
                and url.hostname in DIRECT_HOSTS[venue], "DIRECT_SOURCE_SCOPE_MISMATCH")
        require(url.path != "/", "DIRECT_DOCUMENT_PATH_REQUIRED")
        if venue == "ifb" and url.path.casefold() == "/getfiles/getannouncmentfile.aspx":
            require(re.fullmatch(r"file=[0-9]{1,8}", url.query), "INVALID_IFB_ATTACHMENT_ID")
        match(HASH, value["document_sha256"], "MISSING_DOCUMENT_HASH")
    elif value["document_sha256"] is not None:
        match(HASH, value["document_sha256"], "INVALID_DOCUMENT_HASH")
    if value["artifact"] is not None:
        match(ARTIFACT, value["artifact"], "INVALID_ARTIFACT_NAME")
        require(value["document_sha256"] is not None, "ARTIFACT_WITHOUT_HASH")
        if (value["source_kind"] == "published_document" and result["scope"]["venue"] == "ifb"
                and url.path.casefold() == "/getfiles/getannouncmentfile.aspx"):
            require(re.fullmatch(r"file=[0-9]{1,8}", url.query)
                    and value["artifact"] == "notice-" + url.query[5:] + ".pdf",
                    "ARTIFACT_ID_MISMATCH")
    result["published_on"] = day(value["published_on"])
    result["retrieved_at"] = timestamp(value["retrieved_at"])
    result["valid_from"] = day(value["valid_from"])
    result["valid_until"] = day(value["valid_until"]) if value["valid_until"] is not None else None
    require(result["valid_until"] is None or result["valid_from"] <= result["valid_until"],
            "INVALID_VALIDITY_RANGE")
    expiry = result["scope"]["series_expiry"]
    require(expiry is None or result["valid_from"] <= day(expiry), "VALIDITY_AFTER_EXPIRY")
    if kind in ("dated_session", "dated_closure", "reopening"):
        require(result["valid_from"] == result["valid_until"], "DATED_CLAIM_REQUIRES_ONE_DAY")
    result["hours"] = time_ranges(value["hours"])
    if kind in ("regular_rule", "dated_session"):
        require(bool(result["hours"]), "HOURS_REQUIRED")
    elif kind != "amendment":
        require(not result["hours"], "HOURS_NOT_ALLOWED")
    weekdays = value["weekdays"]
    require(type(weekdays) is list and len(weekdays) <= 7
            and all(type(x) is int and 0 <= x <= 6 for x in weekdays)
            and len(set(weekdays)) == len(weekdays), "INVALID_WEEKDAYS")
    require(bool(weekdays) == (kind == "regular_rule"), "WEEKDAYS_ONLY_FOR_REGULAR_RULE")
    result["weekdays"] = sorted(weekdays)
    refs = value["related_record_ids"]
    require(type(refs) is list and len(refs) <= 16, "INVALID_RELATED_RECORDS")
    for ref in refs:
        match(ID, ref, "INVALID_RELATED_RECORD_ID")
    require(len(set(refs)) == len(refs) and value["record_id"] not in refs,
            "DUPLICATE_OR_SELF_REFERENCE")
    require(kind in ("amendment", "reopening") or not refs, "UNEXPECTED_RELATED_RECORDS")
    require(kind != "amendment" or bool(refs), "AMENDMENT_REFERENCE_REQUIRED")
    return result


def exclusions(claim, target, requested_day):
    source = claim["scope"]
    reasons = [key + "_mismatch" for key in ("venue", "instrument_type", "underlying_category")
               if source[key] != target[key]]
    for key in ("underlying_symbol", "series_expiry"):
        if source[key] is not None and source[key] != target[key]:
            reasons.append(key + "_mismatch")
    if source["trading_phase"] not in (target["trading_phase"], "all_phases"):
        reasons.append("trading_phase_mismatch")
    if requested_day < claim["valid_from"] or (claim["valid_until"] is not None
                                               and requested_day > claim["valid_until"]):
        reasons.append("outside_validity")
    if source["series_expiry"] is not None and requested_day > day(source["series_expiry"]):
        reasons.append("after_series_expiry")
    if claim["weekdays"] and requested_day.weekday() not in claim["weekdays"]:
        reasons.append("outside_claimed_weekdays_not_proof_of_closure")
    return reasons


def bounded_read(path, maximum, *, dir_fd=None):
    """Read one bounded regular file; do not follow the final symlink."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        before = os.fstat(fd)
        require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1
                and 0 < before.st_size <= maximum, "INVALID_FILE")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            body = stream.read(maximum + 1)
        after = os.fstat(fd)
        require(len(body) == before.st_size == after.st_size
                and before.st_mtime_ns == after.st_mtime_ns
                and before.st_ctime_ns == after.st_ctime_ns, "FILE_CHANGED_OR_INCOMPLETE")
        return body
    finally:
        os.close(fd)


def artifact_status(claim, evidence_dir):
    if claim["artifact"] is None:
        return "NOT_PROVIDED"
    if evidence_dir is None:
        return "NOT_CHECKED"
    try:
        fd = os.open(evidence_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            body = bounded_read(claim["artifact"], MAX_ARTIFACT, dir_fd=fd)
        finally:
            os.close(fd)
    except (OSError, ReviewError):
        return "UNREADABLE_OR_UNSAFE"
    return "HASH_MATCH" if sha256(body).hexdigest() == claim["document_sha256"] else "HASH_MISMATCH"


def freshness(claim, as_of):
    issues = []
    retrieved = claim["retrieved_at"]
    local_day = as_of.astimezone(TEHRAN).date()
    if claim["published_on"] > local_day:
        issues.append("FUTURE_PUBLICATION")
    if claim["published_on"] > retrieved.astimezone(TEHRAN).date():
        issues.append("PUBLICATION_AFTER_RETRIEVAL")
    if retrieved > as_of:
        issues.append("FUTURE_RETRIEVAL")
    elif as_of - retrieved > RETRIEVAL_WARNING_AGE:
        issues.append("RETRIEVAL_AGE_WARNING")
    if claim["valid_until"] is None:
        issues.append("OPEN_ENDED_VALIDITY")
    elif local_day > claim["valid_until"]:
        issues.append("EXPIRED_AT_REVIEW")
    return issues


def provenance(rows):
    by_digest, by_notice, by_origin, by_publisher = {}, {}, {}, {}
    for row in rows:
        rec, origin = row["record_id"], row["origin_publisher_id"]
        digest = row["document_sha256"]
        if digest:
            by_digest.setdefault(digest, []).append(rec)
        by_notice.setdefault((origin, row["notice_id"]), []).append(rec)
        by_origin.setdefault(origin, []).append(rec)
        by_publisher.setdefault(row["publisher_id"], []).append(rec)
    return {"independence": "UNVERIFIED",
            "claimed_origin_groups": sorted(sorted(v) for v in by_origin.values()),
            "claimed_publisher_groups": sorted(sorted(v) for v in by_publisher.values()),
            "shared_document_claims": sorted(sorted(v) for v in by_digest.values() if len(v) > 1),
            "shared_notice_claims": sorted(sorted(v) for v in by_notice.values() if len(v) > 1),
            "republications": sorted(row["record_id"] for row in rows
                                     if row["source_kind"] == "republication")}


def review(packet, evidence_dir=None):
    """Return bounded candidate claims for one requested day and scope; never a calendar."""
    fields(packet, {"schema_version", "as_of", "requested_day", "target", "claims"},
           "INVALID_PACKET_FIELDS")
    require(type(packet["schema_version"]) is int and packet["schema_version"] == 1,
            "UNSUPPORTED_SCHEMA")
    as_of = timestamp(packet["as_of"])
    requested_day = day(packet["requested_day"])
    target = scope(packet["target"], target=True)
    require(target["series_expiry"] is None or requested_day <= day(target["series_expiry"]),
            "TARGET_AFTER_EXPIRY")
    require(type(packet["claims"]) is list and len(packet["claims"]) <= MAX_CLAIMS,
            "INVALID_CLAIMS")
    claims = sorted(map(validate_claim, packet["claims"]), key=lambda c: c["record_id"])
    by_id = {claim["record_id"]: claim for claim in claims}
    require(len(by_id) == len(claims), "DUPLICATE_RECORD_ID")
    applicable, excluded, artifact_cache = [], [], {}
    for claim in claims:
        record_id = claim["record_id"]
        reasons = exclusions(claim, target, requested_day)
        if reasons:
            excluded.append({"record_id": record_id, "reasons": reasons})
            continue
        artifact_key = (claim["artifact"], claim["document_sha256"])
        if artifact_key not in artifact_cache:
            artifact_cache[artifact_key] = artifact_status(claim, evidence_dir)
        artifact = artifact_cache[artifact_key]
        issues = freshness(claim, as_of)
        if artifact != "HASH_MATCH":
            issues.append("ARTIFACT_" + artifact)
        if claim["source_kind"] == "republication":
            issues.append("REPUBLICATION_NOT_INDEPENDENT_PROOF")
        relation_issues = []
        for ref in claim["related_record_ids"]:
            related = by_id.get(ref)
            if related is None:
                relation_issues.append({"record_id": ref, "reason": "UNKNOWN_REFERENCE"})
            elif (related["scope"] != claim["scope"]
                  or related["origin_publisher_id"] != claim["origin_publisher_id"]):
                relation_issues.append({"record_id": ref, "reason": "REFERENCE_SCOPE_OR_ORIGIN_MISMATCH"})
            else:
                relation_issues.append({"record_id": ref, "reason": "RELATION_UNVERIFIED"})
        applicable.append({**FLAGS, "record_id": record_id, "scope": claim["scope"],
                           "kind": claim["kind"], "hours_claimed": claim["hours"],
                           "source_kind": claim["source_kind"], "publisher_id": claim["publisher_id"],
                           "origin_publisher_id": claim["origin_publisher_id"], "notice_id": claim["notice_id"],
                           "document_sha256": claim["document_sha256"], "artifact_status": artifact,
                           "published_on": claim["published_on"].isoformat(),
                           "retrieved_at": claim["retrieved_at"].isoformat(),
                           "valid_from": claim["valid_from"].isoformat(),
                           "valid_until": claim["valid_until"].isoformat() if claim["valid_until"] else None,
                           "weekdays": claim["weekdays"], "issues": issues, "relations": relation_issues})
    kinds = {row["kind"] for row in applicable}
    distinct_hours = {tuple(row["hours_claimed"]) for row in applicable if row["hours_claimed"]}
    issues = []
    if len(distinct_hours) > 1:
        issues.append("DIFFERENT_APPLICABLE_HOUR_CLAIMS")
    restriction = bool(kinds & {"dated_closure", "suspension"})
    if restriction and "dated_session" in kinds:
        issues.append("DATED_SESSION_VS_RESTRICTION")
    if restriction and "reopening" in kinds:
        issues.append("RESTRICTION_VS_REOPENING")
    if "amendment" in kinds:
        issues.append("AMENDMENT_RELATION_REQUIRES_REVIEW")
    if any(row["artifact_status"] == "HASH_MISMATCH" for row in applicable):
        issues.append("ARTIFACT_HASH_MISMATCH")
    direct_match = any(row["source_kind"] == "published_document"
                       and row["artifact_status"] == "HASH_MATCH" for row in applicable)
    if applicable and not direct_match:
        issues.append("NO_MATCHED_DIRECT_DOCUMENT")
    origins_by_digest = {}
    for row in applicable:
        digest = row["document_sha256"]
        if digest:
            origins_by_digest.setdefault(digest, set()).add(row["origin_publisher_id"])
    if any(len(origins) > 1 for origins in origins_by_digest.values()):
        issues.append("SAME_DIGEST_DIFFERENT_CLAIMED_ORIGINS")
    stale = {"FUTURE_PUBLICATION", "PUBLICATION_AFTER_RETRIEVAL", "FUTURE_RETRIEVAL",
             "RETRIEVAL_AGE_WARNING", "EXPIRED_AT_REVIEW"}
    if not applicable:
        status = "UNKNOWN"
    elif set(issues) & {"DIFFERENT_APPLICABLE_HOUR_CLAIMS", "DATED_SESSION_VS_RESTRICTION",
                       "RESTRICTION_VS_REOPENING"}:
        status = "CONFLICTING_EVIDENCE"
    elif restriction:
        status = "RESTRICTION_REQUIRES_REVIEW"
    elif "amendment" in kinds:
        status = "AMENDMENT_REQUIRES_REVIEW"
    elif "reopening" in kinds:
        status = "REOPENING_REQUIRES_REVIEW"
    elif any(stale.intersection(row["issues"]) for row in applicable):
        status = "STALE_OR_INCONSISTENT_EVIDENCE"
    elif set(issues) & {"ARTIFACT_HASH_MISMATCH", "NO_MATCHED_DIRECT_DOCUMENT",
                        "SAME_DIGEST_DIFFERENT_CLAIMED_ORIGINS"}:
        status = "INSUFFICIENT_EVIDENCE"
    elif kinds == {"regular_rule"}:
        status = "REGULAR_RULE_ONLY"
    else:
        status = "DATED_CLAIMS_REVIEW_REQUIRED"
    return {**FLAGS, "schema_version": 1, "as_of": as_of.isoformat(),
            "requested_day": requested_day.isoformat(), "target": target, "status": status,
            "issues": issues, "retrieval_warning_seconds": int(RETRIEVAL_WARNING_AGE.total_seconds()),
            "applicable": applicable, "excluded": excluded,
            "provenance": provenance(applicable), "manual_review": True}


def unique_pairs(items):
    result = {}
    for key, value in items:
        require(key not in result, "DUPLICATE_JSON_KEY")
        result[key] = value
    return result


def reject_constant(_):
    raise ReviewError("NONFINITE_JSON")


def load_packet(path):
    try:
        return json.loads(bounded_read(path, MAX_PACKET).decode("utf-8"),
                          object_pairs_hook=unique_pairs, parse_constant=reject_constant)
    except (ValueError, RecursionError, OSError) as exc:
        raise ReviewError("INVALID_OR_UNREADABLE_PACKET") from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--input", type=Path, required=True, help="offline research packet JSON")
    parser.add_argument("--evidence-dir", type=Path, help="optional directory of raw notice-ID.pdf files")
    args = parser.parse_args(argv)
    try:
        report = review(load_packet(args.input), args.evidence_dir)
    except (ReviewError, TypeError, OverflowError):
        # Do not echo untrusted input or local paths on failure.
        print(json.dumps({**FLAGS, "status": "INVALID_INPUT", "manual_review": True}))
        return 2
    print(json.dumps(report, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
