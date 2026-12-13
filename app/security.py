"""Local account authentication, scoped sessions and append-only auditing."""

import hashlib
import hmac
import json
import re
import secrets
from datetime import datetime, timezone

STAFF = {
    "analyst": ("ra", "C07"),
    "operator": ("ops", None),
    "controller": ("finance", "C07"),
    "agent": ("care", "C07"),
    "security": ("security", None),
    "partner": ("partner", None),
    "retail": ("retail", None),
    "agent_c08": ("care", "C08"),
}
SAFE_ID = re.compile(r"[a-zA-Z0-9:_-]{1,80}\Z")
SENSITIVE = re.compile(
    r"(?i)(?:\b(?:sk-[a-z0-9_-]{8,}|TESTACC\w+|TESTKYC\w+|TestName\w+|TestStreet\w+|TESTCELL\w+|fake-only-[a-z0-9_-]+)\b|(?<![A-Za-z])\d{10,}|\b[^\s@]+@[^\s@]+\.\w+)"
)
ROUNDS = 320_000


class RequestError(Exception):
    def __init__(self, status, code):
        self.status = status
        self.code = code


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fingerprint(data):
    return digest(json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True))


def password_hash(password, salt=None):
    salt = salt or secrets.token_hex(24)
    hashed = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), ROUNDS)
    return salt + ":" + hashed.hex()


def authenticate(conn, username, password, dummy_hash):
    user = conn.execute("SELECT * FROM staff WHERE username=%s AND active", (username,)).fetchone()
    stored = user["password_hash"] if user else dummy_hash
    calculated = password_hash(password, stored.split(":", 1)[0])
    if not hmac.compare_digest(calculated, stored) or not user:
        raise RequestError(401, "invalid_credentials")
    return user


def session_user(conn, token, lock=False):
    if not token or len(token) > 100:
        raise RequestError(401, "session_required")
    suffix = " FOR SHARE OF f,s" if lock else ""
    user = conn.execute(
        """
        SELECT f.username,f.role,f.circle,f.generation,s.csrf
        FROM sessions s JOIN staff f USING(username)
        WHERE s.digest=%s AND f.active AND f.generation=s.generation AND s.expires_at>now()
    """
        + suffix,
        (digest(token),),
    ).fetchone()
    if not user:
        raise RequestError(401, "session_required")
    return user


def require_role(user, *roles):
    if user["role"] not in roles:
        raise RequestError(403, "role_denied")


def validate_id(value):
    if not SAFE_ID.fullmatch(value) or SENSITIVE.search(value):
        raise RequestError(422, "invalid_identifier")
    return value


def safe_note(value):
    if not 3 <= len(value.strip()) <= 240 or SENSITIVE.search(value) or not value.isprintable():
        raise RequestError(422, "invalid_note")
    return value.strip()


def audit(conn, actor, action, target, result, correlation):
    conn.execute("SELECT pg_advisory_xact_lock(910042)")
    row = conn.execute("SELECT digest FROM audit_events ORDER BY seq DESC LIMIT 1").fetchone()
    previous = row["digest"] if row else "0" * 64
    timestamp = datetime.now(timezone.utc)
    fields = (actor, action, target, result, correlation, timestamp, previous)
    hashed = fingerprint([*fields[:5], timestamp.isoformat(), previous])
    conn.execute(
        """
        INSERT INTO audit_events(actor,action,target,result,correlation,recorded_at,previous,digest)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
    """,
        (*fields, hashed),
    )


def verify_audit(rows):
    previous = "0" * 64
    for row in rows:
        timestamp = row["recorded_at"].astimezone(timezone.utc).isoformat()
        data = [row[key] for key in ("actor", "action", "target", "result", "correlation")]
        if row["previous"] != previous or row["digest"] != fingerprint([*data, timestamp, previous]):
            return False
        previous = row["digest"]
    return True
