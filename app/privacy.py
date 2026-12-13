"""Fail-closed boundary checks with aggregate-only evidence for the synthetic pilot."""

import json
import math
import re
import unicodedata
from collections import Counter
from threading import Lock

QUESTION_MAX_LENGTH = 350
POINTS = frozenset(
    {
        "final_prompt",
        "raw_response",
        "tool_result",
        "session_history",
        "embed_chunk",
        "embed_query",
        "embed_response",
        "vector_write",
        "vector_read",
        "vector_query",
        "vector_result",
        "reindex",
        "stdout",
        "stderr",
        "trace",
        "error",
        "otel",
        "metric",
        "alert",
        "outbox",
        "notification",
        "retry",
        "s5",
        "final_ui",
        "complaint_summary",
        "question_input",
    }
)
TEXT_POINTS = frozenset(
    {
        "final_prompt",
        "raw_response",
        "tool_result",
        "session_history",
        "embed_chunk",
        "embed_query",
        "embed_response",
        "vector_write",
        "vector_read",
        "vector_query",
        "vector_result",
        "reindex",
        "final_ui",
        "complaint_summary",
        "question_input",
    }
)
CREDENTIALS = re.compile(
    r"(?:\bsk-[a-z0-9_-]{8,}|\bbearer\s+[a-z0-9._-]{8,}|"
    r"\b(?:api[ _-]?key|password|secret)\s*[:=]\s*\S+)",
    re.I,
)
PII = re.compile(
    r"[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?<![\w])(?:[0-9][ .()+-]*){8,}|"
    r"\b(?:msisdn|imsi|imei|aadhaar)\b|"
    r"\b(?:testacc|testcell|testname|teststreet|testkyc|fake-only)",
    re.I,
)
TIMESTAMP = re.compile(r"\b\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2}| UTC)?\b")
EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[a-z]{2,}", re.I)
ID_FIELDS = {
    "id",
    "ids",
    "correlation",
    "correlation_id",
    "recorded_at",
    "changed_at",
    "attempted_at",
    "created_at",
    "occurred_at",
    "posted_at",
}


class PrivacyViolation(ValueError):
    """Exception details deliberately omit the original value and its classification."""

    def __init__(self):
        super().__init__("privacy_boundary_blocked")


def _normalize(value):
    return re.sub(r"[\W_]", "", unicodedata.normalize("NFKC", value).casefold())


def _decode(value):
    if isinstance(value, bytes):
        if len(value) > 2_000_000:
            raise PrivacyViolation()
        value = value.decode("utf-8", "strict")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _strings(value, key=None, depth=0):
    if depth > 32:
        raise PrivacyViolation()
    if isinstance(value, str):
        if len(value) > 200_000:
            raise PrivacyViolation()
        yield value, key
        if value.lstrip().startswith(("{", "[")):
            try:
                structured = json.loads(value)
            except (ValueError, RecursionError):
                return
            if isinstance(structured, (dict, list)):
                yield from _strings(structured, key, depth + 1)
    elif isinstance(value, dict):
        for field, current in value.items():
            if not isinstance(field, str):
                raise PrivacyViolation()
            yield field, None
            yield from _strings(current, field, depth + 1)
    elif isinstance(value, (tuple, list)):
        for current in value:
            yield from _strings(current, key, depth + 1)
    elif value is not None and not isinstance(value, (int, float, bool)):
        raise PrivacyViolation()
    elif isinstance(value, float) and not math.isfinite(value):
        raise PrivacyViolation()


class PrivacyBoundary:
    """Validate decoded objects without retaining content, headers, or detected markers."""

    def __init__(self, *, canaries=()):
        self._canaries = tuple(_normalize(value) for value in canaries)
        if any(len(value) < 8 for value in self._canaries):
            raise ValueError("privacy_canary_length")
        self._observed = Counter()
        self._blocked = Counter()
        self._lock = Lock()

    def observe(self, point, payload, *, allowed_fields=None):
        if point not in POINTS:
            raise PrivacyViolation()
        with self._lock:
            self._observed[point] += 1
        try:
            value = _decode(payload)
            if not isinstance(value, (str, dict, tuple, list)):
                raise PrivacyViolation()
            if allowed_fields is not None:
                if not isinstance(value, dict) or set(value) - set(allowed_fields):
                    raise PrivacyViolation()
            for item, field in _strings(value):
                normalized = unicodedata.normalize("NFKC", item)
                if self._canaries and any(token in _normalize(normalized) for token in self._canaries):
                    raise PrivacyViolation()
                if CREDENTIALS.search(normalized) or EMAIL.search(normalized):
                    raise PrivacyViolation()
                if (
                    point in TEXT_POINTS
                    and field not in ID_FIELDS
                    and PII.search(TIMESTAMP.sub("", normalized))
                ):
                    raise PrivacyViolation()
        except (PrivacyViolation, UnicodeError, RecursionError, ValueError):
            with self._lock:
                self._blocked[point] += 1
            raise PrivacyViolation() from None

    def snapshot(self):
        with self._lock:
            return {
                "observed": dict(sorted(self._observed.items())),
                "blocked": dict(sorted(self._blocked.items())),
            }
