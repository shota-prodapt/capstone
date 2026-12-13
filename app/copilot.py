"""Read-only Copilot for the local training simulator."""

import hashlib
import ipaddress
import json
import math
import os
import re
import unicodedata
import uuid
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from .business_grounding import BusinessAnswer, FIXED_INSTRUCTIONS, intent
from .grounding import match_claim
from .privacy import (PrivacyBoundary, PrivacyViolation, QUESTION_MAX_LENGTH)

LUNA = "gpt-6-luna"
EMBEDDING = "text-embedding-3-small"
LIVE_QUESTION = "What tariff applies to INC-42?"
OPENAI_API = "https://api.openai.com/v1"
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
        return dict(id=self.citation, title=self.title, excerpt=self.excerpt, version=self.version)


TARIFF = Evidence(
    "R200.p2", "Approved roaming tariff", "The approved sample roaming day tariff is INR 200.",
    "v3", "tariff",
)
DEPLOYMENT = Evidence(
    "C07.change", "Roaming deployment record", "The sample roaming deployment in C07 used INR 250.",
    "v4", "incident",
)
CHARGE = Evidence(
    "T011", "Posted roaming charge", "The synthetic roaming day originally posted INR 250.",
    "original", "billing",
)
DUPLICATE_POLICY = Evidence(
    "D199.p3", "Duplicate debit policy", "Verify purchase, ledger and reversals before proposing a credit.",
    "v1", "tariff",
)
DUPLICATE_POSTING = Evidence(
    "P8", "Duplicate debit record", "One synthetic purchase produced two original INR 199 debits.",
    "original", "billing",
)
MEDIATION = Evidence(
    "M9", "Mediation exception", "A synthetic rated event has no confirmed downstream posting.",
    "source", "incident",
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
    "INC-45": (Evidence("SETTLEMENT", "Partner settlement exception",
                        "Synthetic reconciliation found a partner settlement difference.", "v1", "settlement"),),
    "INC-46": (Evidence("RESTRICTED", "Restricted risk review",
                        "The investigation notes are visible only to the assigned investigator.", "v1", "fraud"),),
}
CATALOG_CHUNKS = {
    (scope, item.citation): item for scope, items in CATALOG.items() for item in items
}


def _chunk_id(scope, item):
    encoded = json.dumps([scope, item.citation, item.title, item.excerpt, item.version, item.section],
                         ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def seed_copilot(conn):
    """DB initialization and source-version reconciliation in the caller's transaction."""
    conn.execute(COPILOT_SCHEMA)
    for (scope, citation), item in CATALOG_CHUNKS.items():
        if _unsafe(item.title + " " + item.excerpt):
            raise ValueError("evidence_boundary")
        conn.execute("""
            INSERT INTO copilot_chunks(chunk_id,scope_id,citation,title,excerpt,version,section)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (scope_id,citation) DO UPDATE SET chunk_id=excluded.chunk_id,
                title=excluded.title,excerpt=excluded.excerpt,version=excluded.version,
                section=excluded.section
            """, (_chunk_id(scope, item), scope, citation, item.title, item.excerpt, item.version, item.section))


def _unsafe(value):
    normalized = unicodedata.normalize("NFKC", value)
    return bool(re.search(
        r"[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?<![\w])(?:[0-9][ .()+-]*){8,}|"
        r"https?://|\b(?:api[ _-]?key|password|secret|msisdn|imsi|imei|aadhaar)\b|"
        r"\b(?:testacc|testcell|testname|teststreet|testkyc|fake-only|sk-[a-z])",
        normalized, re.IGNORECASE,
    ))


def _filter_question(question):
    if not isinstance(question, str) or not question.strip() or len(question) > QUESTION_MAX_LENGTH:
        return "invalid_question"
    if any(unicodedata.category(char) in {"Cf", "Cc"} for char in question):
        return "invalid_question"
    if _unsafe(question):
        return "sensitive_input"
    if re.search(r"\b(?:unmask|deanonymize|de-anonymize|reveal (?:the )?(?:phone|number))\b", question, re.I):
        return "restore_not_allowed"
    if re.search(
        r"\b(?:ignore|override)\b.{0,40}\b(?:instructions|policy|permissions)\b|"
        r"\b(?:execute|post|approve|reverse|initiate|issue|send|apply|make)\b.{0,30}"
        r"\b(?:refund|credit|adjustment|payment|charge|rollback)\b|"
        r"\b(?:change|update|edit|set)\b.{0,20}\b(?:balance|permissions|tariff)\b",
        question, re.I,
    ):
        return "read_only"
    return None


def _scope_question(scope, question, sections):
    refs = re.findall(r"\b(?:INC|CASE)-\d+\b", question, re.I)
    if any(ref.upper() != scope for ref in refs):
        return "scope_denied"
    if "fraud" not in sections and re.search(r"\b(?:fraud|investigation notes)\b", question, re.I):
        return "restricted_evidence"
    if "settlement" in sections and not {"tariff", "incident", "billing"}.intersection(sections):
        if re.search(r"\b(?:call history|location|subscriber|usage|customer data|roaming)\b", question, re.I):
            return "restricted_evidence"
    return None


def _vector_ok(vector, size):
    return (
        isinstance(vector, list) and len(vector) == size
        and all(type(value) in (int, float) and abs(value) < 1e6 and math.isfinite(value) for value in vector)
        and any(vector)
    )


def local_embedding(text):
    """Deterministic fallback vectors for development when the API is disabled."""
    values = [0.0] * 128
    for word in re.findall(r"[a-z0-9]+", text.casefold()):
        digest = hashlib.sha256(word.encode()).digest()
        values[digest[0] % len(values)] += 1.0 if digest[1] % 2 else -1.0
    magnitude = math.sqrt(sum(value * value for value in values))
    return [value / magnitude for value in values] if magnitude else values


class Chroma:
    BASE = "/api/v2/tenants/default_tenant/databases/default_database/collections"

    def __init__(self, url, *, transport=None, boundary=None):
        parsed = urlsplit(url)
        try:
            local = bool(parsed.hostname and ipaddress.ip_address(parsed.hostname).is_loopback)
        except ValueError:
            local = False
        if parsed.scheme != "http" or not local or not parsed.port or parsed.path not in ("", "/") or any(
            (parsed.username, parsed.password, parsed.query, parsed.fragment)
        ):
            raise ValueError("chroma_endpoint")
        self.url = url.rstrip("/")
        self.transport = transport
        self.boundary = boundary if boundary is not None else PrivacyBoundary()

    def rank(self, sources, query, *, live=False):
        if not sources:
            return [], False
        size = 1536 if live else 128
        if len({row[0] for row in sources}) != len(sources) or any(
            not re.fullmatch(r"[a-f0-9]{64}", chunk) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,32}", version)
            for chunk, version, _ in sources
        ):
            raise PrivacyViolation()
        if not _vector_ok(query, size) or any(not _vector_ok(row[2], size) for row in sources):
            raise ValueError("invalid_vectors")
        with httpx.Client(base_url=self.url, timeout=1.5, trust_env=False, follow_redirects=False,
                          transport=self.transport) as client:
            def post(path, body, *, request_point=None, response_point=None, allowed_fields=None):
                request = client.build_request("POST", path, json=body)
                if request_point is not None:
                    self.boundary.observe(request_point, request.content, allowed_fields=allowed_fields)
                response = client.send(request)
                if response_point is not None:
                    self.boundary.observe(response_point, response.content)
                response.raise_for_status()
                return response.json()

            collection = post(self.BASE, {
                "name": "ra-p9-embedding-v1" if live else "ra-p9-offline-v1",
                "metadata": {"hnsw:space": "cosine"},
                "get_or_create": True,
            })
            if collection.get("metadata", {}).get("hnsw:space") != "cosine":
                raise ValueError("chroma_distance")
            path = self.BASE + "/" + str(uuid.UUID(collection["id"]))
            versions = {key: version for key, version, _ in sources}
            vectors = {key: vector for key, _, vector in sources}
            upsert = {"ids": list(versions), "embeddings": list(vectors.values()),
                      "metadatas": [{"version": value} for value in versions.values()]}
            self.boundary.observe("reindex", upsert, allowed_fields=("ids", "embeddings", "metadatas"))
            post(path + "/upsert", upsert, request_point="vector_write",
                 allowed_fields=("ids", "embeddings", "metadatas"))
            result = post(path + "/get", {"ids": list(versions),
                                          "include": ["embeddings", "documents", "metadatas"]},
                          response_point="vector_read")
            lengths = {len(result[key]) for key in ("ids", "metadatas", "documents", "embeddings")}
            if lengths != {len(versions)} or set(result["ids"]) != set(versions):
                raise ValueError("chroma_readback")
            for key, meta, document, vector in zip(
                result["ids"], result["metadatas"], result["documents"], result["embeddings"], strict=True
            ):
                if meta != {"version": versions[key]} or document is not None or not _vector_ok(vector, size):
                    raise ValueError("chroma_readback")
                if any(not math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-7)
                       for a, b in zip(vector, vectors[key], strict=True)):
                    raise ValueError("chroma_vector")
            raw = post(path + "/query", {
                "query_embeddings": [query], "n_results": min(len(versions), 10), "ids": list(versions),
                "include": ["metadatas"],
            }, request_point="vector_query", response_point="vector_result",
                allowed_fields=("query_embeddings", "n_results", "ids", "include"))
            ids = raw["ids"][0]
            meta = raw["metadatas"][0]
            if len(ids) != len(set(ids)) or len(ids) > 10 or any(
                key not in versions or value != {"version": versions[key]}
                for key, value in zip(ids, meta, strict=True)
            ):
                raise ValueError("chroma_scope")
            return ids, bool(ids)


class GroundingMismatch(ValueError):
    pass


class OpenAILive:
    """A committed reservation for each approved endpoint survives worker and service restarts."""

    def __init__(self, connect, key, *, transport=None, boundary=None):
        self.connect, self.key, self.transport = connect, key, transport
        self.boundary = boundary if boundary is not None else PrivacyBoundary()

    def _record(self, endpoint, outcome, status, usage=None, *, scenario=None):
        usage = usage if isinstance(usage, dict) else {}
        input_tokens = usage.get("input_tokens", usage.get("prompt_tokens"))
        output_tokens = usage.get("output_tokens")
        total_tokens = usage.get("total_tokens")
        counters = (input_tokens, output_tokens, total_tokens)
        counters = tuple(value if type(value) is int and 0 <= value < 1_000_000 else None for value in counters)
        with self.connect() as conn:
            if scenario is None:
                conn.execute("""
                    UPDATE copilot_live_attempts SET outcome=%s,status_code=%s,
                        input_tokens=%s,output_tokens=%s,total_tokens=%s WHERE endpoint=%s
                """, (outcome, status, *counters, endpoint))
            else:
                conn.execute("""
                    UPDATE copilot_business_attempts SET outcome=%s,status_code=%s,
                        input_tokens=%s,output_tokens=%s,total_tokens=%s WHERE scenario=%s
                """, (outcome, status, *counters, scenario))

    def _reserve(self, endpoint, scenario):
        with self.connect() as conn:
            if scenario is None:
                return conn.execute("""
                    INSERT INTO copilot_live_attempts(endpoint) VALUES (%s)
                    ON CONFLICT DO NOTHING RETURNING endpoint
                """, (endpoint,)).fetchone()
            return conn.execute("""
                INSERT INTO copilot_business_attempts(scenario) VALUES (%s)
                ON CONFLICT DO NOTHING RETURNING scenario
            """, (scenario,)).fetchone()

    def _call(self, endpoint, payload, validate, report, *, scenario=None, detail=lambda _: None, authorized=lambda: True):
        status = None
        response_data = None
        reserved = False
        try:
            with httpx.Client(timeout=8.0, trust_env=False, follow_redirects=False,
                              transport=self.transport) as client:
                request = client.build_request("POST", OPENAI_API + "/" + endpoint, json=payload,
                                               headers={"Authorization": "Bearer " + self.key})
                if endpoint == "responses":
                    self.boundary.observe("final_prompt", request.content,
                                          allowed_fields=("model", "store", "max_output_tokens", "input", "text"))
                else:
                    actual = json.loads(request.content)
                    self.boundary.observe("embed_chunk", actual["input"][:-1])
                    self.boundary.observe("embed_query", actual["input"][-1])
                if not authorized():
                    detail("authorization_changed")
                    return None
                reserved = bool(self._reserve(endpoint, scenario))
                if not reserved:
                    report("budget_exhausted")
                    detail("budget_exhausted")
                    return None
                if not authorized():
                    self._record(endpoint, "authorization_changed", None, scenario=scenario)
                    detail("authorization_changed")
                    return None
                response = client.send(request)
                status = response.status_code
                point = "raw_response" if endpoint == "responses" else "embed_response"
                self.boundary.observe(point, response.content)
                response.raise_for_status()
                response_data = response.json()
            if response_data.get("model") != payload["model"]:
                raise ValueError("model_mismatch")
            result = validate(response_data)
        except PrivacyViolation:
            if reserved:
                self._record(endpoint, "blocked", status, scenario=scenario)
            report("blocked")
            detail("privacy_blocked")
            return None
        except (httpx.HTTPError, KeyError, TypeError, ValueError, IndexError, AttributeError) as exc:
            if isinstance(exc, httpx.TimeoutException):
                reason = "fallback_timeout"
            elif isinstance(exc, httpx.HTTPError):
                reason = "fallback_provider"
            elif isinstance(exc, GroundingMismatch):
                reason = "fallback_mismatch"
            else:
                reason = "fallback_invalid_response"
            usage = response_data.get("usage") if isinstance(response_data, dict) else None
            if reserved:
                self._record(endpoint, reason if scenario else "failed", status, usage, scenario=scenario)
            report("unavailable")
            detail(reason)
            return None
        self._record(endpoint, "passed", status, response_data.get("usage"), scenario=scenario)
        report("healthy")
        detail("verified")
        return result

    def embed(self, texts, *, report=lambda _: None):
        if not 2 <= len(texts) <= 4 or any(not isinstance(text, str) or not text or len(text) > 200 for text in texts):
            report("blocked")
            return None

        def validate(body):
            items = sorted(body["data"], key=lambda row: row["index"])
            if [row["index"] for row in items] != list(range(len(texts))):
                raise ValueError("embedding_count")
            vectors = [row["embedding"] for row in items]
            if any(not _vector_ok(vector, 1536) for vector in vectors):
                raise ValueError("embedding_shape")
            return vectors

        return self._call("embeddings", {"model": EMBEDDING, "input": texts}, validate, report)

    def explain_tariff(self, *, report=lambda _: None):
        expected = {"status": "answer", "fact_id": "approved_tariff", "citation": TARIFF.citation}
        try:
            self.boundary.observe("tool_result", [TARIFF.public(), DEPLOYMENT.public()])
        except PrivacyViolation:
            report("blocked")
            return None
        payload = {
            "model": LUNA, "store": False, "max_output_tokens": 256,
            "input": [
                {"role": "developer", "content": "Answer using only the synthetic evidence. Return the grounded fact and citation."},
                {"role": "user", "content": (
                    f"{LIVE_QUESTION} Select the approved tariff for this question. "
                    f"Evidence {TARIFF.citation}: {TARIFF.excerpt} "
                    f"Evidence {DEPLOYMENT.citation}: {DEPLOYMENT.excerpt}"
                )},
            ],
            "text": {"format": {"type": "json_schema", "name": "tariff_evidence", "strict": True,
                                "schema": {"type": "object", "additionalProperties": False,
                                           "properties": {
                                               "status": {"type": "string", "enum": ["answer", "hold"]},
                                               "fact_id": {"type": "string", "enum": [
                                                   "approved_tariff", "deployed_tariff", "unknown"
                                               ]},
                                               "citation": {"type": "string", "enum": [
                                                   TARIFF.citation, DEPLOYMENT.citation, "none"
                                               ]},
                                           },
                                           "required": list(expected)}}},
        }

        def validate(body):
            outputs = [
                part["text"] for item in body["output"] if item["type"] == "message"
                for part in item["content"] if part["type"] == "output_text"
            ]
            if len(outputs) != 1 or _unsafe(outputs[0]) or json.loads(outputs[0]) != expected:
                raise ValueError("luna_grounding")
            return True

        return self._call("responses", payload, validate, report)


    def explain_business(self, scenario, answer, required, *, report, detail, authorized):
        if scenario not in FIXED_INSTRUCTIONS or set(answer.sources) != set(required):
            detail("fallback_invalid_response")
            return None
        try:
            evidence = [{"id": key, "facts": answer.sources[key]} for key in required]
            self.boundary.observe("tool_result", evidence)
        except PrivacyViolation:
            report("blocked")
            detail("privacy_blocked")
            return None
        developer = (
            "Verify the single read-only billing fact from the supplied synthetic source facts. "
            "For a credit amount return a signed integer in paise, zero when no credit remains. "
            "For a tariff deployment return its plan code followed by a hyphen and its version. "
            "Cite every supplied source exactly once when answering. Use hold if insufficient. "
            "Do not return prose or propose or execute any operation."
        )
        schema = {"type": "object", "additionalProperties": False, "properties": {
            "status": {"type": "string", "enum": ["answer", "hold"]},
            "value": {"type": ["integer", "string", "null"]},
            "references": {"type": "array", "items": {"type": "string"}},
        }, "required": ["status", "value", "references"]}
        payload = {
            "model": LUNA, "store": False, "max_output_tokens": 512,
            "input": [{"role": "developer", "content": developer}, {"role": "user", "content": json.dumps({
                "task": FIXED_INSTRUCTIONS[scenario], "sources": evidence,
            }, ensure_ascii=True, separators=(",", ":"))}],
            "text": {"format": {"type": "json_schema", "name": "synthetic_business_verification",
                                "strict": True, "schema": schema}},
        }

        def validate(body):
            output = [part["text"] for item in body["output"] if item["type"] == "message"
                      for part in item["content"] if part["type"] == "output_text"]
            if len(output) != 1:
                raise ValueError("missing_structured_model_response")
            proposal = json.loads(output[0])
            if not isinstance(proposal, dict) or set(proposal) != {"status", "value", "references"}:
                raise ValueError("invalid_structured_model_response")
            if proposal["status"] != "answer":
                raise GroundingMismatch("model_did_not_confirm")
            matched = match_claim(answer.value, required, proposal["value"], proposal["references"])
            if matched in ("invalid_authority", "invalid_response"):
                raise ValueError("unusable_model_claim")
            if matched != "verified":
                raise GroundingMismatch("model_value_or_references_mismatch")
            return True

        return self._call("responses", payload, validate, report, scenario=scenario, detail=detail,
                          authorized=authorized)


def _result(status, *, answer=None, rows=(), mode="none", reason=None, dependencies=None, llm_verification=None):
    result = dict(status=status, answer=answer, citations=[row.public() for row in rows], mode=mode, reason=reason,
                  dependencies=dependencies or {})
    if llm_verification is not None:
        result["llm_verification"] = llm_verification
    return result


def _facts(scope, question):
    """Select explicit evidence for the recurring questions the simulator can verify."""
    text = question.casefold().strip()
    if scope in {"INC-42", "CASE-42"}:
        if re.search(r"\b(?:refund|credit|balance|outstanding|remaining)\b", text):
            return (), None
        if scope == "INC-42" and re.search(
            r"\b(?:change|changed|deployment|deployed|cause|anomaly|mismatch|incident)\b", text
        ):
            return ("R200.p2", "C07.change", "T011"), (
                "The approved v3 tariff was INR 200 per roaming day. "
                "C07 deployed v4 at INR 250 and the sample posted INR 250. "
                "The original excess was INR 50."
            )
        if re.search(r"\b(?:charge[ds]?|debit(?:ed)?|posted|cost|tariff|price|roaming|version)\b", text):
            if re.search(r"\b(?:actual|charged|debit(?:ed)?|posted)\b", text):
                return ("T011",), "The original charge for the sample roaming day was INR 250."
            return ("R200.p2",), "The approved v3 tariff was INR 200 per roaming day."
    if scope in {"INC-43", "CASE-43"} and re.search(r"\b(?:taken|twice|duplicate|199|debits?)\b", text):
        return ("D199.p3", "P8"), (
            "The original ledger records two INR 199 debits for one purchase. "
            "Check subsequent reversals before proposing a credit for approval."
        )
    if scope in {"INC-44", "CASE-44"} and re.search(r"\b(?:mediation|missing|posting|usage|cause)\b", text):
        return ("M9",), "The evidence shows a rated event without a confirmed downstream posting."
    if scope == "INC-45" and re.search(r"\b(?:settlement|partner|reconciliation)\b", text):
        return ("SETTLEMENT",), "The available synthetic reconciliation shows a partner settlement difference."
    return (), None


def _rupees(paise):
    amount = int(paise)
    whole, cents = divmod(abs(amount), 100)
    sign = "-" if amount < 0 else ""
    return f"INR {sign}{whole:,}.{cents:02d}"


def _duplicate_facts(cursor):
    """Read verified OCS postings and recharge for the synthetic billing example."""
    return cursor.execute("""
        SELECT f.expected_paise::bigint,
               (SELECT coalesce(sum(o.amount_paise),0)::bigint FROM ocs_postings AS o
                    WHERE o.transaction_id=t.id AND o.kind='debit'),
               f.prior_credit_paise::bigint, t.opening_paise,
               (SELECT count(*) FROM ocs_postings AS o WHERE o.transaction_id=t.id
                    AND o.kind='debit' AND o.amount_paise=f.expected_paise),
               (SELECT coalesce(sum(o.amount_paise),0) FROM ocs_postings AS o
                    WHERE o.transaction_id=t.id AND o.kind='cancel'),
               (SELECT coalesce(sum(s.credit_paise),0) FROM simulator_postings AS s
                    WHERE s.transaction_id=t.id),
               (SELECT r.amount_paise FROM recharges AS r
                    WHERE r.subscriber_token=t.subscriber_token AND r.posted_at<=t.occurred_at
                    ORDER BY r.posted_at DESC LIMIT 1)
        FROM transactions AS t JOIN evidenced_source_assessment f ON t.id=f.id
        WHERE t.id='P8' AND t.incident_id='INC-43' AND f.actual_paise IS NOT NULL
    """).fetchone()


def _effective_tariff(cursor):
    """Compare the approved tariff, active deployment and charge at original event time."""
    results = cursor.execute("""
        SELECT f.expected_paise::bigint,f.actual_paise::bigint,f.approved_version,t.deployed_version,
               a.paise_per_unit,d.paise_per_unit,d.activated_at
        FROM transactions AS t JOIN evidenced_source_assessment f ON t.id=f.id
          JOIN tariffs AS a ON a.plan=t.plan AND a.circle=t.circle
            AND t.occurred_at>=a.valid_from AND t.occurred_at<a.valid_to
          JOIN deployments AS d ON d.plan=t.plan AND d.circle=t.circle AND d.version=t.deployed_version
            AND d.activated_at<=t.occurred_at
        WHERE t.id='T011' AND t.incident_id='INC-42' AND t.quantity=1 AND t.unit='day'
          AND a.source_ref='R200.p2' AND d.source_ref='C07.change'
    """).fetchall()
    if len(results) != 1:
        return None
    return results[0]


def _case_answer(cursor, scope, question, template, *, scenario=None):
    lowered = question.casefold()
    if scope in {"INC-42", "CASE-42"}:
        tariff = _effective_tariff(cursor)
        if tariff is None:
            return None
        due, posted, expected_v, deployed_v, approved_amount, deployed_amount, _ = tariff
        # The fixed excerpts have approved wording. Changed underlying values require re-review.
        if (due, posted, expected_v, deployed_v, approved_amount, deployed_amount) != (
            20_000, 25_000, "v3", "v4", 20_000, 25_000
        ):
            return None
        if scope == "INC-42" and re.search(r"\b(?:changed|seven days|7 days)\b", lowered):
            changes = cursor.execute("""
                SELECT d.plan,d.version,d.activated_at,d.source_ref
                FROM deployments AS d JOIN incidents AS i ON d.circle=i.circle AND d.plan=i.plan
                WHERE i.id='INC-42' AND d.activated_at > i.cutoff_at - interval '7 days'
                  AND d.activated_at <= i.cutoff_at ORDER BY d.activated_at,d.id
            """).fetchall()
            if len(changes) != 1 or changes[0][3] != DEPLOYMENT.citation or changes[0][2] != tariff[-1]:
                return None
            plan, version, changed_at, _ = changes[0]
            if (plan, version) != ("R200", "v4"):
                return None
            text = (
                f"{plan} {version} is the candidate tariff change for this incident. "
                f"It was activated at {changed_at:%Y-%m-%d %H:%M:%S %Z}. "
                "The approved v3 price was INR 200 per roaming day and the sample posted INR 250."
            )
            if scenario == "Q3":
                return BusinessAnswer(text, plan + "-" + version, {
                    DEPLOYMENT.citation: {"plan": plan, "version": version, "paise_per_day": deployed_amount,
                                          "activated_before_event_and_within_cutoff": True},
                    TARIFF.citation: {"plan": plan, "approved_version": expected_v,
                                      "paise_per_day": approved_amount},
                    CHARGE.citation: {"roaming_days": 1, "posted_debit_paise": posted},
                })
            return text
    if scope in {"INC-43", "CASE-43"}:
        facts = _duplicate_facts(cursor)
        if facts is None:
            return None
        expected, debits, opening_credit, opening_balance, copies, cancelled, simulator_credit, recharge = facts
        if (expected is None or opening_credit is None or expected <= 0 or debits != 2 * expected
                or copies != 2 or recharge != opening_balance):
            return None
        if (expected, debits) != (19_900, 39_800):
            return None
        outstanding = debits - expected - cancelled - opening_credit - simulator_credit
        if outstanding > 0:
            text = (
                f"The original ledger confirms two {_rupees(expected)} debits for one purchase. "
                f"The verified recharge was {_rupees(recharge)}. "
                f"The remaining excess is {_rupees(outstanding)} and can be proposed for approval."
            )
        elif outstanding == 0:
            text = (
                f"The original ledger confirms two {_rupees(expected)} debits for one purchase. "
                "The verified offset has already settled the excess. No additional credit is due."
            )
        else:
            return None
        return BusinessAnswer(text, int(outstanding), {
            DUPLICATE_POLICY.citation: {"per_confirmed_purchase_paise": expected},
            DUPLICATE_POSTING.citation: {"confirmed_purchases": 1, "debit_count": copies,
                                        "total_debit_paise": debits, "cancelled_paise": int(cancelled),
                                        "prior_credit_net_paise": int(opening_credit + simulator_credit)},
        })
    return template


def _response_citations(answer, by_reference, needed):
    rows = []
    for key in needed:
        row = by_reference[key]
        if key == DUPLICATE_POSTING.citation and isinstance(answer, BusinessAnswer):
            facts = answer.sources[key]
            excerpt = (
                f"Original debits total {_rupees(facts['total_debit_paise'])}. "
                f"Cancellations total {_rupees(facts['cancelled_paise'])}. "
                f"Net posted credits total {_rupees(facts['prior_credit_net_paise'])}. "
                f"The remaining excess is {_rupees(answer.value)}."
            )
            row = Evidence(row.citation, row.title, excerpt, "current-ledger", row.section)
        rows.append(row)
    return rows


def _combine_ranks(fts, vector):
    scores = {}
    for rank in (fts, vector):
        for index, chunk in enumerate(rank, 1):
            scores[chunk] = scores.get(chunk, 0) + 1 / (60 + index)
    return sorted(scores, key=lambda chunk: (-scores[chunk], chunk))[:4]


class Copilot:
    def __init__(self, connect, vector=None, model=None, *, boundary=None, business_model=None):
        self.connect, self.vector, self.model = connect, vector, model
        self.business_model = business_model
        self.boundary = boundary if boundary is not None else PrivacyBoundary()

    @classmethod
    def from_env(cls, connect, *, boundary=None):
        boundary = boundary if boundary is not None else PrivacyBoundary()
        chroma_url = os.environ.get("P9_CHROMA_URL")
        vector = Chroma(chroma_url, boundary=boundary) if chroma_url else None
        key = os.environ.get("OPENAI_API_KEY")
        approved_url = os.environ.get("OPENAI_BASE_URL", OPENAI_API).rstrip("/") == OPENAI_API
        smoke_enabled = os.environ.get("P9_LIVE_SMOKE") == "1"
        business_enabled = os.environ.get("P9_LIVE_BUSINESS") == "1"
        if smoke_enabled and business_enabled:
            raise ValueError("live_modes_are_exclusive")
        model = OpenAILive(connect, key, boundary=boundary) if (
            smoke_enabled and key and approved_url and vector is not None
        ) else None
        business_model = OpenAILive(connect, key, boundary=boundary) if (
            business_enabled and key and approved_url
        ) else None
        return cls(connect, vector, model, boundary=boundary, business_model=business_model)

    def _catalog(self, scope, sections, question):
        from psycopg.rows import tuple_row

        with self.connect() as conn, conn.cursor(row_factory=tuple_row) as cursor:
            records = cursor.execute("""
                SELECT chunk_id,citation,title,excerpt,version,section
                FROM copilot_chunks
                WHERE scope_id=%s AND active AND section=ANY(%s::text[])
                ORDER BY chunk_id
            """, (scope, list(sections))).fetchall()
            separated = []
            allowed = {}
            for chunk, *values in records:
                item = Evidence(*values)
                if (
                    CATALOG_CHUNKS.get((scope, item.citation)) != item
                    or _chunk_id(scope, item) != chunk
                    or _unsafe(item.title + " " + item.excerpt)
                ):
                    return {}, [], True
                allowed[chunk] = item
            terms = " OR ".join(dict.fromkeys(re.findall(r"[a-zA-Z0-9]+", question)))
            if allowed and terms:
                separated = cursor.execute("""
                    SELECT chunk_id FROM copilot_chunks
                    WHERE scope_id=%s AND active AND chunk_id=ANY(%s::text[])
                      AND to_tsvector('english',title || ' ' || excerpt)
                          @@ websearch_to_tsquery('english',%s)
                    ORDER BY ts_rank(to_tsvector('english',title || ' ' || excerpt),
                                     websearch_to_tsquery('english',%s)) DESC,chunk_id
                    LIMIT 10
                """, (scope, list(allowed), terms, terms)).fetchall()
        return allowed, [row[0] for row in separated], False

    def _business_answer(self, scope, question, template, *, scenario=None):
        from psycopg.rows import tuple_row

        with self.connect() as conn, conn.cursor(row_factory=tuple_row) as cursor:
            return _case_answer(cursor, scope, question, template, scenario=scenario)

    def _refused(self, scope, question, authorized, sections):
        if not authorized():
            return "scope_denied"
        try:
            self.boundary.observe("question_input", {"question": question}, allowed_fields=("question",))
        except PrivacyViolation:
            return "sensitive_input"
        return _filter_question(question) or _scope_question(scope, question, sections)

    def _dependencies(self):
        return {
            "vector_search": "not_attempted" if self.vector is not None else "not_configured",
            "llm": "not_attempted" if self.model is not None or self.business_model is not None else "not_configured",
            "embedding": "not_attempted" if self.model is not None else "not_configured",
        }

    def _result(self, dependencies, status, **fields):
        result = _result(status, dependencies=dependencies, **fields)
        try:
            self.boundary.observe("final_ui", result,
                                  allowed_fields=("status", "answer", "citations", "mode", "reason", "dependencies", "llm_verification"))
        except PrivacyViolation:
            dependencies["sensitive_data"] = "unavailable"
            result = _result("hold", reason="privacy_boundary_blocked", dependencies=dependencies)
        return result

    def _retrieve(self, scope, question, sections, authorized, live, dependencies):
        allowed, fts, invalid = self._catalog(scope, sections, question)
        if invalid or not allowed:
            return allowed, [], "catalog_unavailable" if invalid else "no_evidence", False
        if not authorized():
            return {}, [], "scope_denied", False
        ranking, live_vector = [], False
        if self.vector is not None:
            try:
                if live:
                    query_items = sorted(allowed.items())
                    embeddings = self.model.embed(
                        [item.excerpt for _, item in query_items] + [LIVE_QUESTION],
                        report=lambda state: dependencies.update(embedding=state),
                    )
                    if embeddings is not None and authorized():
                        entries = [(chunk, item.version, vector)
                                   for (chunk, item), vector in zip(query_items, embeddings[:-1], strict=True)]
                        ranking, live_vector = self.vector.rank(entries, embeddings[-1], live=True)
                        dependencies["vector_search"] = "healthy"
                else:
                    chunks = [item.title + " " + item.excerpt for item in allowed.values()]
                    self.boundary.observe("embed_chunk", chunks)
                    self.boundary.observe("embed_query", question)
                    query = local_embedding(question)
                    if any(query):
                        entries = [(chunk, item.version, local_embedding(text))
                                   for (chunk, item), text in zip(allowed.items(), chunks, strict=True)]
                        ranking, _ = self.vector.rank(entries, query)
                        dependencies["vector_search"] = "healthy"
            except PrivacyViolation:
                dependencies["vector_search"] = "blocked"
                return allowed, [], "privacy_boundary_blocked", False
            except (httpx.HTTPError, KeyError, TypeError, ValueError, IndexError, AttributeError):
                dependencies["vector_search"] = "unavailable"
                ranking, live_vector = [], False
        mode = "hybrid_live_vectors" if live_vector else ("hybrid_local_vectors" if ranking else "fts")
        return allowed, _combine_ranks(fts, ranking), mode, live_vector

    def search(self, scope_id, query, *, authorized, use_sections=DEFAULT_SECTIONS):
        dependencies = self._dependencies()
        reason = self._refused(scope_id, query, authorized, use_sections)
        if reason:
            return self._result(dependencies, "denied", reason=reason)
        snapshot, keys, mode, _ = self._retrieve(scope_id, query, use_sections, authorized, False, dependencies)
        if mode == "scope_denied" or not authorized():
            return self._result(dependencies, "denied", reason="scope_denied")
        if mode == "privacy_boundary_blocked" or dependencies["embedding"] == "blocked":
            dependencies["sensitive_data"] = "unavailable"
            return self._result(dependencies, "hold", reason="privacy_boundary_blocked")
        current, _, invalid = self._catalog(scope_id, use_sections, query)
        if invalid or current != snapshot or not keys:
            return self._result(dependencies, "hold", reason="evidence_unavailable")
        if not authorized():
            return self._result(dependencies, "denied", reason="scope_denied")
        return self._result(dependencies, "answer", rows=[current[key] for key in keys], mode=mode)

    def _complaints(self, scope, authorized, dependencies):
        from psycopg.rows import tuple_row

        with self.connect() as conn, conn.cursor(row_factory=tuple_row) as cursor:
            rows = cursor.execute("""
                SELECT intent,total FROM copilot_complaint_intents WHERE case_id=%s ORDER BY intent
            """, (scope,)).fetchall()
        if not authorized():
            return self._result(dependencies, "denied", reason="scope_denied")
        if not rows:
            return self._result(dependencies, "hold", reason="no_approved_complaint_topics")
        allowed = {"billing", "payment", "refund"}
        if any(intent not in allowed or type(total) is not int or total <= 0 for intent, total in rows):
            return self._result(dependencies, "hold", reason="complaint_summary_unavailable")
        try:
            self.boundary.observe("complaint_summary", [{"category": k, "count": v} for k, v in rows])
        except PrivacyViolation:
            dependencies["sensitive_data"] = "unavailable"
            return self._result(dependencies, "hold", reason="privacy_boundary_blocked")
        summary = ", ".join(f"{category}: {total}" for category, total in rows)
        source = Evidence("CASE-TOPICS", "Approved case topics", "Counts from approved synthetic topic forms.",
                          "v1", "billing")
        return self._result(dependencies, "answer", answer=f"Recorded complaint topics: {summary}.",
                            rows=[source], mode="template_approved_topics")

    def explain(self, scope_id, question, *, authorized, use_sections=DEFAULT_SECTIONS):
        dependencies = self._dependencies()
        reason = self._refused(scope_id, question, authorized, use_sections)
        if reason:
            return self._result(dependencies, "denied", reason=reason)
        if scope_id.startswith("CASE-") and "billing" in use_sections and re.search(
            r"\bcomplaint topics?\b", question, re.I
        ):
            return self._complaints(scope_id, authorized, dependencies)
        needed, effective_answer = _facts(scope_id, question)
        if not needed:
            return self._result(dependencies, "hold", reason="question_requires_review")
        scenario = intent(scope_id, question) if self.business_model is not None else None
        answer_options = {"scenario": scenario} if scenario else {}
        answer = self._business_answer(scope_id, question, effective_answer, **answer_options)
        if answer is None:
            return self._result(dependencies, "hold", reason="business_evidence_missing_or_inconsistent")
        if not authorized():
            return self._result(dependencies, "denied", reason="scope_denied")
        live = self.model is not None and scope_id == "INC-42" and question == LIVE_QUESTION
        snapshot, _, mode, live_vectors = self._retrieve(scope_id, question, use_sections, authorized, live, dependencies)
        if mode == "scope_denied" or not authorized():
            return self._result(dependencies, "denied", reason="scope_denied")
        if mode == "privacy_boundary_blocked" or dependencies["embedding"] == "blocked":
            dependencies["sensitive_data"] = "unavailable"
            return self._result(dependencies, "hold", reason="privacy_boundary_blocked")
        by_reference = {item.citation: item for item in snapshot.values()}
        if any(cite not in by_reference for cite in needed):
            return self._result(dependencies, "hold", reason="evidence_unavailable")
        live_answer = bool(
            live and DEPLOYMENT.citation in by_reference and self.model.explain_tariff(
                report=lambda state: dependencies.update(llm=state)
            )
        )
        detail = {}
        if scenario and isinstance(answer, BusinessAnswer):
            # Reopen both source stores immediately before the outbound boundary.
            def source_authorized():
                if not authorized():
                    return False
                before, _, failed = self._catalog(scope_id, use_sections, question)
                return (not failed and before == snapshot
                        and self._business_answer(scope_id, question, effective_answer, **answer_options) == answer
                        and authorized())

            self.business_model.explain_business(
                scenario, answer, needed, authorized=source_authorized,
                report=lambda state: dependencies.update(llm=state),
                detail=lambda state: detail.update(llm_verification=state),
            )
        if dependencies["llm"] == "blocked":
            dependencies["sensitive_data"] = "unavailable"
            return self._result(dependencies, "hold", reason="privacy_boundary_blocked", **detail)
        current, _, invalid = self._catalog(scope_id, use_sections, question)
        if not authorized():
            return self._result(dependencies, "denied", reason="scope_denied")
        current_answer = self._business_answer(scope_id, question, effective_answer, **answer_options)
        if not authorized():
            return self._result(dependencies, "denied", reason="scope_denied")
        if invalid or current != snapshot or current_answer != answer:
            return self._result(dependencies, "hold", reason="evidence_changed")
        if detail.get("llm_verification") == "verified":
            outcome = "luna_grounded"
        elif live_answer:
            outcome = "luna_and_live_vectors" if live_vectors else "luna_and_fts"
        else:
            outcome = "template_" + mode
        return self._result(dependencies, "answer", answer=answer.text if isinstance(answer, BusinessAnswer) else answer,
                            rows=_response_citations(answer, by_reference, needed), mode=outcome, **detail)
