"""Restricted retrieval and grounded explanation generation for synthetic billing cases.

Only approved catalog excerpts, numeric ledger facts and fixed tasks reach generation.
The model proposes a value and a sequence of cited claims. Only server-owned wording
is rendered. The local transport is independent of cloud credentials and proxies.
"""

import json
import os
import re
from dataclasses import dataclass

import httpx

from .business_grounding import FIXED_INSTRUCTIONS, BusinessAnswer
from .grounding import match_claim
from .monitor import time_component
from .privacy import PrivacyViolation

# Validation has its own loopback listeners, so stopping a test model leaves the demo running.
_CHAT_PORT = (
    55991 if os.getenv("P9_VALIDATION") == "1" else (56001 if os.getenv("P9_SIDE_BY_SIDE") == "1" else 55961)
)
CHAT_URL = f"http://127.0.0.1:{_CHAT_PORT}/v1/chat/completions"
EMBED_URL = f"http://127.0.0.1:{_CHAT_PORT + 1}/v1/embeddings"
DIMENSIONS = 384

# The local encoder receives only standardized billing vocabulary. An arbitrary name,
# identifier or instruction in the question must not cross this process boundary.
DOMAIN_WORDS = (
    "account activated active adjustment amount anomaly approved authorised authorized permitted balance bill billed billing call calls "
    "cancel cancelled cancellation carrier cause cell changed changes change charge charges charged "
    "charging cost credit credits customer data day debit debits debited deducted deduction deductions "
    "deployed deployment difference downstream duplicate duplicated event exception fee fees "
    "history implementation incident international last ledger lost mediation mismatch missing money "
    "network new offset old one original overseas paid payment payments plan plans policy posted "
    "posting prepaid price pricing purchase purchases rate rates rated recharge record refund "
    "refunds remaining repeat repeated reversal reversals reversed roaming rolled rollout service "
    "settlement sms subscriber tariff tariffs time times transaction transactions travel twice "
    "two usage used version week withdrawals yesterday"
)
BILLING_TERMS = frozenset(DOMAIN_WORDS.split())


def rerank_evidence(question, allowed, ranked):
    """Prefer documents matching the requested aspect, preserving fusion order on ties."""
    aspects = {
        "incident": r"\b(?:deploy\w*|rollout|rolled out|activated|changed|anomaly)\b",
        "billing": r"\b(?:debit\w*|billed|charged|deducted|posted|withdrawals?|twice|payments?)\b",
        "tariff": r"\b(?:approved|policy|tariff|permitted|authori[sz]ed)\b",
    }
    matched = {key for key, pattern in aspects.items() if re.search(pattern, question.casefold())}
    return sorted(ranked, key=lambda chunk: allowed[chunk].section not in matched)


def query_for_embedding(question):
    words = re.findall(r"[a-z]+", question.casefold())
    terms = [word for word in words if word in BILLING_TERMS]
    if not terms:
        return None
    return "Represent this sentence for searching relevant passages: " + " ".join(terms)


class GroundingMismatch(ValueError):
    """The model returned a claim that cannot be verified against the current facts."""


def validate_claim(proposal, answer, references, fields):
    if not isinstance(proposal, dict) or set(proposal) != set(fields):
        raise ValueError("invalid_structured_response")
    if proposal["status"] != "answer":
        raise GroundingMismatch("unconfirmed")
    matched = match_claim(answer.value, references, proposal["value"], proposal["references"])
    if matched in ("invalid_authority", "invalid_response"):
        raise ValueError("unusable_claim")
    if matched != "verified":
        raise GroundingMismatch("value_or_references_mismatch")


# A controlled language lets the model compose an explanation without giving it
# authority to invent a price, override a policy or issue a payment instruction.
# Each slot has exactly one supporting evidence set. The consequence of a duplicate
# debit changes after a reversal or payment, so its alternatives depend on the ledger.
def explanation_slots(scenario, value):
    if scenario == "Q2":
        effect = (
            ("A credit still requires review", "An excess remains after offsets")
            if value > 0
            else ("The excess has already been settled", "The offsets cover the excess")
        )
        return {
            "observation": (
                "P8",
                (
                    "A single purchase generated two charges",
                    "The ledger shows a duplicate debit",
                ),
            ),
            "basis": (
                "D199.p3",
                (
                    "The policy requires a reversal check",
                    "Prior offsets matter under the duplicate debit policy",
                ),
            ),
            "consequence": ("P8", effect),
        }
    return {
        "observation": (
            "C07.change",
            (
                "A new rate was active before usage",
                "The deployment preceded the recorded charge",
            ),
        ),
        "basis": (
            "R200.p2, C07.change",
            (
                "The active rate exceeded the approved price",
                "The deployment used a higher rate than the tariff allowed",
            ),
        ),
        "consequence": (
            "T011, C07.change",
            (
                "The debit matches the deployed rate",
                "The sample charge reflects the higher rate",
            ),
        ),
    }


@dataclass(frozen=True)
class Generation:
    scenario: str
    answer: BusinessAnswer
    context: tuple

    @property
    def references(self):
        return [row.citation for row in self.context]

    def prompt(self):
        """Build one context and one response contract for cloud and local models."""
        sources = [{**row.public(), "facts": self.answer.sources[row.citation]} for row in self.context]
        # The JSON grammar constrains decoding. The model also needs the task-specific
        # evidence rules in plain language to distinguish a complete record from a gap.
        rule = (
            "Use P8 and D199.p3. Compute the integer paise remaining after subtracting "
            "the authorized purchase cost and both offsets. A zero offset is a known value."
            if self.scenario == "Q2"
            else "Compare T011 with the active deployment C07.change and the approved tariff R200.p2. "
            "When the debit matches the active rate and exceeds the tariff, return the deployment's "
            "plan and version joined by a hyphen, retaining the lowercase v."
        )
        instructions = (
            "You are a read-only billing analyst. The facts in each source are verified ledger fields. "
            + rule
            + " Set status to answer when the required fields are present and consistent. "
            "Use hold only for missing or contradictory data. "
            "List every cited source ID exactly once in references. "
            "Select the supported observation, basis and consequence from the allowed phrases."
        )
        if self.scenario == "Q2":
            debit = self.answer.sources["P8"]
            price = self.answer.sources["D199.p3"]["per_confirmed_purchase_paise"]
            question = (
                f"Calculate value in paise: {debit['total_debit_paise']} - "
                f"({debit['confirmed_purchases']} * {price}) - "
                f"{debit['cancelled_paise']} - {debit['prior_credit_net_paise']}. "
                "Report the result as an integer. Cite P8 and D199.p3."
            )
        else:
            question = FIXED_INSTRUCTIONS["Q3"] + " Use the format PLAN-vNUMBER (example: ABC-v7)."
        task = json.dumps(
            {"task": question, "sources": sources},
            ensure_ascii=True,
            separators=(",", ":"),
        )
        return instructions, task

    def schema(self):
        fields = {
            "status": {"type": "string", "enum": ["answer", "hold"]},
            "value": {"type": "integer" if self.scenario == "Q2" else "string"},
            "references": {
                "type": "array",
                "items": {"type": "string", "enum": self.references},
                "minItems": len(self.context),
                "maxItems": len(self.context),
            },
        }
        for field, (_, choices) in explanation_slots(self.scenario, self.answer.value).items():
            fields[field] = {"type": "string", "enum": list(choices)}
        return {
            "type": "object",
            "additionalProperties": False,
            "properties": fields,
            "required": list(fields),
        }

    def render(self, proposal):
        validate_claim(proposal, self.answer, self.references, self.schema()["required"])
        clauses = []
        for field, (source, choices) in explanation_slots(self.scenario, self.answer.value).items():
            if proposal[field] not in choices:
                raise GroundingMismatch("unsupported_explanation")
            sources = " ".join(f"[{key}]" for key in source.split(", "))
            clauses.append(f"{proposal[field]} {sources}.")
        return " ".join([self.answer.text, *clauses])


class LocalRag:
    """Loopback-only OpenAI-compatible inference with no authentication or retries."""

    def __init__(self, boundary, *, transport=None):
        self.boundary = boundary
        self.transport = transport

    def _post(self, url, payload, authorized):
        chat = url == CHAT_URL
        timeout = httpx.Timeout(12 if chat else 3, connect=0.75)
        with httpx.Client(
            timeout=timeout,
            trust_env=False,
            follow_redirects=False,
            transport=self.transport,
        ) as client:
            request = client.build_request("POST", url, json=payload)
            if chat:
                self.boundary.observe(
                    "final_prompt",
                    request.content,
                    allowed_fields=(
                        "model",
                        "messages",
                        "response_format",
                        "max_tokens",
                        "temperature",
                    ),
                )
            else:
                self.boundary.observe("embed_chunk", payload["input"][:-1])
                self.boundary.observe("embed_query", payload["input"][-1])
            if not authorized():
                raise PermissionError("authorization_changed")
            with time_component("llm" if chat else "bge"):
                response = client.send(request)
            self.boundary.observe("raw_response" if chat else "embed_response", response.content)
            response.raise_for_status()
            body = response.json()
            if body["model"] != payload["model"]:
                raise ValueError("unexpected_local_model")
            return body

    def embed(self, texts, authorized):
        body = self._post(
            EMBED_URL,
            {"model": "local-embed", "input": texts, "encoding_format": "float"},
            authorized,
        )
        rows = sorted(body["data"], key=lambda row: row["index"])
        if [row["index"] for row in rows] != list(range(len(texts))):
            raise ValueError("incomplete_embeddings")
        return [row["embedding"] for row in rows]

    def generate(self, plan, authorized):
        instructions, task = plan.prompt()
        payload = {
            "model": "local-chat",
            "messages": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": task},
            ],
            "temperature": 0,
            "max_tokens": 256,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "billing",
                    "strict": True,
                    "schema": plan.schema(),
                },
            },
        }
        try:
            self.boundary.observe("tool_result", json.loads(task)["sources"])
            result = self._post(CHAT_URL, payload, authorized)
            (choice,) = result["choices"]
            if choice["finish_reason"] != "stop":
                raise ValueError("incomplete_generation")
            response = json.loads(choice["message"]["content"])
            return plan.render(response), "verified"
        except PermissionError:
            return None, "authorization_changed"
        except PrivacyViolation:
            return None, "privacy_blocked"
        except httpx.TimeoutException:
            return None, "fallback_timeout"
        except httpx.HTTPError:
            return None, "fallback_provider"
        except GroundingMismatch:
            return None, "fallback_mismatch"
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            return None, "fallback_invalid_response"
