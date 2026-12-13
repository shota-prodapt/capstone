"""Approved evidence, scoped synthetic cases and their immutable catalog identities."""

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass

DEFAULT_SECTIONS = ("tariff", "incident", "billing")

COPILOT_SCHEMA = """
CREATE TABLE IF NOT EXISTS copilot_chunks (
    chunk_id text PRIMARY KEY,
    scope_id text NOT NULL,
    citation text NOT NULL,
    title text NOT NULL,
    excerpt text NOT NULL,
    version text NOT NULL,
    section text NOT NULL,
    active boolean NOT NULL DEFAULT true,
    UNIQUE (scope_id, citation)
);
CREATE INDEX IF NOT EXISTS copilot_scope ON copilot_chunks(scope_id, section) WHERE active;
CREATE INDEX IF NOT EXISTS copilot_fts ON copilot_chunks USING gin (
    to_tsvector('english', title || ' ' || excerpt)
) WHERE active;
CREATE TABLE IF NOT EXISTS copilot_live_attempts (
    endpoint text PRIMARY KEY CHECK (endpoint IN ('embeddings', 'responses')),
    attempted_at timestamptz NOT NULL DEFAULT now(),
    outcome text NOT NULL DEFAULT 'attempted',
    input_tokens integer,
    output_tokens integer,
    total_tokens integer,
    status_code integer
);
CREATE TABLE IF NOT EXISTS copilot_business_attempts (
    scenario text PRIMARY KEY CHECK (scenario IN ('Q2', 'Q3')),
    endpoint text NOT NULL DEFAULT 'responses' CHECK (endpoint = 'responses'),
    attempted_at timestamptz NOT NULL DEFAULT now(),
    outcome text NOT NULL DEFAULT 'attempted',
    input_tokens integer,
    output_tokens integer,
    total_tokens integer,
    status_code integer
);
CREATE OR REPLACE VIEW copilot_complaint_intents WITH (security_barrier=true) AS
SELECT bc.id AS case_id, c.intent, count(*) AS total
FROM bill_cases bc JOIN transactions t ON t.id=bc.transaction_id
JOIN complaints c ON c.subscriber_token=t.subscriber_token AND c.received_at<=t.occurred_at
WHERE (c.intent, lower(btrim(c.body))) IN (
    ('billing', 'please explain this bill.'),
    ('payment', 'please confirm the recharge was posted.'),
    ('refund', 'please check whether a refund has settled.')
)
GROUP BY bc.id, c.intent;
"""


@dataclass(frozen=True)
class Evidence:
    citation: str
    title: str
    excerpt: str
    version: str
    section: str

    def public(self):
        return {
            "id": self.citation,
            "title": self.title,
            "excerpt": self.excerpt,
            "version": self.version,
        }


TARIFF = Evidence(
    "R200.p2",
    "Approved roaming tariff",
    "The approved sample roaming day tariff is INR 200.",
    "v3",
    "tariff",
)
DEPLOYMENT = Evidence(
    "C07.change",
    "Roaming deployment record",
    "The sample roaming deployment in C07 used INR 250.",
    "v4",
    "incident",
)
CHARGE = Evidence(
    "T011",
    "Posted roaming charge",
    "The synthetic roaming day originally posted INR 250.",
    "original",
    "billing",
)
DUPLICATE_POLICY = Evidence(
    "D199.p3",
    "Duplicate debit policy",
    "Verify purchase, ledger and reversals before proposing a credit.",
    "v1",
    "tariff",
)
DUPLICATE_POSTING = Evidence(
    "P8",
    "Duplicate debit record",
    "One synthetic purchase produced two original INR 199 debits.",
    "original",
    "billing",
)
MEDIATION = Evidence(
    "M9",
    "Mediation exception",
    "A synthetic rated event has no confirmed downstream posting.",
    "source",
    "incident",
)
# The fixed source catalog describes these exact transaction assignments.
CASE_EVIDENCE_BINDING = {
    "CASE-42": ("INC-42", "T011"),
    "CASE-43": ("INC-43", "P8"),
    "CASE-44": ("INC-44", "M9"),
}
CATALOG = {
    "INC-42": (TARIFF, DEPLOYMENT, CHARGE),
    "CASE-42": (TARIFF, CHARGE),
    "INC-43": (DUPLICATE_POLICY, DUPLICATE_POSTING),
    "CASE-43": (DUPLICATE_POLICY, DUPLICATE_POSTING),
    "INC-44": (MEDIATION,),
    "CASE-44": (MEDIATION,),
    "INC-45": (
        Evidence(
            "SETTLEMENT",
            "Partner settlement exception",
            "Synthetic reconciliation found a partner settlement difference.",
            "v1",
            "settlement",
        ),
    ),
    "INC-46": (
        Evidence(
            "RESTRICTED",
            "Restricted risk review",
            "The investigation notes are visible only to the assigned investigator.",
            "v1",
            "fraud",
        ),
    ),
}
CATALOG_CHUNKS = {(scope, item.citation): item for scope, items in CATALOG.items() for item in items}


def _chunk_id(scope, item):
    encoded = json.dumps(
        [scope, item.citation, item.title, item.excerpt, item.version, item.section],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def seed_copilot(conn):
    """DB initialization and source-version reconciliation in the caller's transaction."""
    conn.execute(COPILOT_SCHEMA)
    for (scope, citation), item in CATALOG_CHUNKS.items():
        if _unsafe(item.title + " " + item.excerpt):
            raise ValueError("evidence_boundary")
        conn.execute(
            """
            INSERT INTO copilot_chunks(chunk_id,scope_id,citation,title,excerpt,version,section)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (scope_id,citation) DO UPDATE SET chunk_id=excluded.chunk_id,
                title=excluded.title,excerpt=excluded.excerpt,version=excluded.version,
                section=excluded.section
            """,
            (
                _chunk_id(scope, item),
                scope,
                citation,
                item.title,
                item.excerpt,
                item.version,
                item.section,
            ),
        )


def _unsafe(value):
    normalized = unicodedata.normalize("NFKC", value)
    return bool(
        re.search(
            r"[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?<![\w])(?:[0-9][ .()+-]*){8,}|"
            r"https?://|\b(?:api[ _-]?key|password|secret|msisdn|imsi|imei|aadhaar)\b|"
            r"\b(?:testacc|testcell|testname|teststreet|testkyc|fake-only|sk-[a-z])",
            normalized,
            re.IGNORECASE,
        )
    )
