"""Offline Phase 8 canary checker. Never emits captured content or marker values."""
import json
import secrets
import unicodedata
import re

VERSION = "8.1"
POINTS = {
    "EVD-047": ("final_prompt", "raw_response", "tool_result", "session_history"),
    "EVD-048": ("embed_chunk", "embed_query", "vector_write", "vector_read", "reindex"),
    "EVD-049": ("stdout", "stderr", "trace", "error", "otel", "metric", "alert",
                "outbox", "notification", "retry", "s5"),
}
EXPECTED = frozenset(p for group in POINTS.values() for p in group)


def markers():
    """Generate ephemeral non-customer test values; use only in an isolated test."""
    def number(n):
        return "".join(secrets.choice("0123456789") for _ in range(n))
    return {
        "msisdn": "000" + number(9),
        "imsi": "000" + number(12),
        "imei": "00" + number(13),
        "account": "TESTACC" + number(12),
        "cell": "TESTCELL" + number(10),
        "location": "00." + number(8),
        "name": "TestName" + secrets.token_hex(8),
        "address": "TestStreet" + secrets.token_hex(8),
        "kyc_id": "TESTKYC" + number(12),
        "network": "test-" + secrets.token_hex(8) + ".invalid",
        "credential": "fake-only-" + secrets.token_hex(16),
    }


def normalize(text):
    return re.sub(r"[\W_]", "", unicodedata.normalize("NFKC", text).casefold())


def scan(captures, seeds):
    """Use decoded JSON objects or complete UTF-8 captures, assembled per observation.
    Empty, missing, unexpected, or unreadable samples must never produce a clean result.
    """
    blocked = not seeds or set(seeds) != set(markers())
    tokens = [normalize(s) for s in seeds.values() if isinstance(s, str)]
    blocked = blocked or len(tokens) != len(seeds) or any(len(s) < 8 for s in tokens)
    counts = dict.fromkeys(EXPECTED, 0)
    hits = 0
    for point, value in captures:
        if point not in EXPECTED:
            blocked = True
            continue
        try:
            if isinstance(value, bytes):
                value = value.decode("utf-8", "strict")
            if not isinstance(value, (str, list, dict)) or not value:
                blocked = True
                continue
            if isinstance(value, str):
                try:
                    parsed = json.loads(value)
                except json.JSONDecodeError:
                    parsed = value
                value = parsed
            if value is None or value == [] or value == {}:
                blocked = True
                continue
            text = normalize(json.dumps(value, ensure_ascii=False, allow_nan=False))
            if not text:
                blocked = True
                continue
        except (UnicodeError, TypeError, ValueError, RecursionError):
            blocked = True
            continue
        counts[point] += 1
        hits += int(any(t in text for t in tokens))
    missing = sorted(p for p in EXPECTED if counts[p] == 0)
    return {
        "version": VERSION,
        "result": "DETECTED" if hits else ("UNVERIFIED" if blocked or missing else "NO_MATCH"),
        "observations": sum(counts.values()), "hits": hits, "missing": missing,
        "counts": counts, "invalid": bool(blocked),
    }
