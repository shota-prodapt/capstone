"""Quota-bound cloud verification with explicit authorization checks and no retries."""

import json

import httpx

from .business_grounding import FIXED_INSTRUCTIONS
from .copilot_catalog import DEPLOYMENT, TARIFF, _unsafe
from .privacy import PrivacyBoundary, PrivacyViolation
from .rag import GroundingMismatch, validate_claim
from .vector_search import _vector_ok

LUNA = "gpt-6-luna"
EMBEDDING = "text-embedding-3-small"
LIVE_QUESTION = "What tariff applies to INC-42?"
OPENAI_API = "https://api.openai.com/v1"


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
        counters = tuple(
            value if type(value) is int and 0 <= value < 1_000_000 else None for value in counters
        )
        with self.connect() as conn:
            if scenario is None:
                conn.execute(
                    """
                    UPDATE copilot_live_attempts SET outcome=%s,status_code=%s,
                        input_tokens=%s,output_tokens=%s,total_tokens=%s WHERE endpoint=%s
                """,
                    (outcome, status, *counters, endpoint),
                )
            else:
                conn.execute(
                    """
                    UPDATE copilot_business_attempts SET outcome=%s,status_code=%s,
                        input_tokens=%s,output_tokens=%s,total_tokens=%s WHERE scenario=%s
                """,
                    (outcome, status, *counters, scenario),
                )

    def _reserve(self, endpoint, scenario):
        with self.connect() as conn:
            if scenario is None:
                return conn.execute(
                    """
                    INSERT INTO copilot_live_attempts(endpoint) VALUES (%s)
                    ON CONFLICT DO NOTHING RETURNING endpoint
                """,
                    (endpoint,),
                ).fetchone()
            return conn.execute(
                """
                INSERT INTO copilot_business_attempts(scenario) VALUES (%s)
                ON CONFLICT DO NOTHING RETURNING scenario
            """,
                (scenario,),
            ).fetchone()

    def _call(
        self,
        endpoint,
        payload,
        validate,
        report,
        *,
        scenario=None,
        detail=lambda _: None,
        authorized=lambda: True,
    ):
        status = None
        response_data = None
        reserved = False
        try:
            with httpx.Client(
                timeout=8.0,
                trust_env=False,
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                request = client.build_request(
                    "POST",
                    OPENAI_API + "/" + endpoint,
                    json=payload,
                    headers={"Authorization": "Bearer " + self.key},
                )
                if endpoint == "responses":
                    self.boundary.observe(
                        "final_prompt",
                        request.content,
                        allowed_fields=(
                            "model",
                            "store",
                            "max_output_tokens",
                            "input",
                            "text",
                        ),
                    )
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
        except (
            httpx.HTTPError,
            KeyError,
            TypeError,
            ValueError,
            IndexError,
            AttributeError,
        ) as exc:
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
                self._record(
                    endpoint,
                    reason if scenario else "failed",
                    status,
                    usage,
                    scenario=scenario,
                )
            report("unavailable")
            detail(reason)
            return None
        self._record(endpoint, "passed", status, response_data.get("usage"), scenario=scenario)
        report("healthy")
        detail("verified")
        return result

    def embed(self, texts, *, report=lambda _: None):
        if not 2 <= len(texts) <= 4 or any(
            not isinstance(text, str) or not text or len(text) > 200 for text in texts
        ):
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
        expected = {
            "status": "answer",
            "fact_id": "approved_tariff",
            "citation": TARIFF.citation,
        }
        try:
            self.boundary.observe("tool_result", [TARIFF.public(), DEPLOYMENT.public()])
        except PrivacyViolation:
            report("blocked")
            return None
        payload = {
            "model": LUNA,
            "store": False,
            "max_output_tokens": 256,
            "input": [
                {
                    "role": "developer",
                    "content": "Answer using only the synthetic evidence. Return the grounded fact and citation.",
                },
                {
                    "role": "user",
                    "content": (
                        f"{LIVE_QUESTION} Select the approved tariff for this question. "
                        f"Evidence {TARIFF.citation}: {TARIFF.excerpt} "
                        f"Evidence {DEPLOYMENT.citation}: {DEPLOYMENT.excerpt}"
                    ),
                },
            ],
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "tariff_evidence",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "status": {"type": "string", "enum": ["answer", "hold"]},
                            "fact_id": {
                                "type": "string",
                                "enum": [
                                    "approved_tariff",
                                    "deployed_tariff",
                                    "unknown",
                                ],
                            },
                            "citation": {
                                "type": "string",
                                "enum": [TARIFF.citation, DEPLOYMENT.citation, "none"],
                            },
                        },
                        "required": list(expected),
                    },
                }
            },
        }

        def validate(body):
            outputs = [
                part["text"]
                for item in body["output"]
                if item["type"] == "message"
                for part in item["content"]
                if part["type"] == "output_text"
            ]
            if len(outputs) != 1 or _unsafe(outputs[0]) or json.loads(outputs[0]) != expected:
                raise ValueError("luna_grounding")
            return True

        return self._call("responses", payload, validate, report)

    def explain_business(self, scenario, answer, required, *, report, detail, authorized, plan=None):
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
        if plan:
            developer, task = plan.prompt()
            schema = plan.schema()
        else:
            developer = (
                "Verify the single read-only billing fact from the supplied synthetic source facts. "
                "For a credit amount return a signed integer in paise, zero when no credit remains. "
                "For a tariff deployment return its plan code followed by a hyphen and its version. "
                "Cite every supplied source exactly once when answering. Use hold if insufficient. "
                "Do not return prose or propose or execute any operation."
            )
            task = json.dumps(
                {"task": FIXED_INSTRUCTIONS[scenario], "sources": evidence},
                ensure_ascii=True,
                separators=(",", ":"),
            )
            schema = {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "status": {"type": "string", "enum": ["answer", "hold"]},
                    "value": {"type": ["integer", "string", "null"]},
                    "references": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["status", "value", "references"],
            }
        payload = {
            "model": LUNA,
            "store": False,
            "max_output_tokens": 512,
            "input": [
                {"role": "developer", "content": developer},
                {"role": "user", "content": task},
            ],
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "synthetic_business_verification",
                    "strict": True,
                    "schema": schema,
                }
            },
        }

        def validate(body):
            output = [
                part["text"]
                for item in body["output"]
                if item["type"] == "message"
                for part in item["content"]
                if part["type"] == "output_text"
            ]
            if len(output) != 1:
                raise ValueError("missing_structured_model_response")
            proposal = json.loads(output[0])
            if plan:
                return plan.render(proposal)
            validate_claim(proposal, answer, required, schema["required"])
            return True

        return self._call(
            "responses",
            payload,
            validate,
            report,
            scenario=scenario,
            detail=detail,
            authorized=authorized,
        )
