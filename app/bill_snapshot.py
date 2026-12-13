"""Read-only synthetic source snapshots for application self-checks.

Raw case facts are an explicit normalization of source statements. Evaluation
questions, expected results and scoring policies are never used by this module.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .grounding import match_claim
from .privacy import QUESTION_MAX_LENGTH, PrivacyBoundary, PrivacyViolation

SNAPSHOT_SCHEMA = """
CREATE TABLE IF NOT EXISTS bill_snapshot_cases (
    scope_id text PRIMARY KEY,
    role text NOT NULL,
    circle text NOT NULL,
    owner text NOT NULL,
    kind text NOT NULL,
    raw jsonb NOT NULL,
    source_ids text[] NOT NULL
);
CREATE TABLE IF NOT EXISTS bill_snapshot_sources (
    id text PRIMARY KEY,
    excerpt text NOT NULL,
    version text NOT NULL
);
"""


@dataclass(frozen=True)
class Snapshot:
    kind: str
    raw: dict
    source_ids: tuple
    circle: str = "C07"
    role: str = "care"
    owner: str = "agent"


T011_RAW = {
    "plan": "R200",
    "unit_count": 1,
    "unit_rate_paise": 20_000,
    "debits": [25_000],
    "known_credits": [],
    "reversals": [],
    "occurred_at": "2026-12-10T06:01:00+05:30",
    "arrived_at": "2026-12-10T06:03:00+05:30",
}
D199_RAW = {"price_paise": 19_900}


def _purchase(purchases, debits, *, cancellations=(), recharge=None, opening=None):
    return dict(
        D199_RAW,
        purchases=purchases,
        debits=debits,
        cancellations=cancellations,
        recharge=recharge,
        opening=opening,
    )


def _roaming(ident, credits):
    return Snapshot("roaming", {**T011_RAW, "known_credits": credits}, ("R200.p2", ident))


SNAPSHOTS = {
    "P8": Snapshot(
        "purchase",
        _purchase(("P8",), [("D1", "P8", 19_900), ("D2", "P8", 19_900)], recharge=50_000, opening=0),
        ("D199.p3", "P8"),
        "C08",
    ),
    "C07": Snapshot(
        "change",
        {
            "changes": [
                {
                    "plan": "R200",
                    "version": "v4",
                    "circle": "C07",
                    "activated_at": "2026-12-10T06:00:00+05:30",
                    "price_paise": 25_000,
                }
            ],
            "closed_at": "2026-12-10T06:05:00+05:30",
            "approved_version": "v3",
            "usage": T011_RAW,
        },
        ("C07.change", "R200.p2", "T011"),
        "C07",
        "ra",
        "analyst",
    ),
    "T011": _roaming("T011", []),
    "T012": _roaming("T012", [2_000]),
    "T013": _roaming("T013", [5_000]),
    "T014": _roaming("T014", [6_000]),
    "P9": Snapshot(
        "purchase",
        _purchase(("P9",), [("D1", "P9", 19_900), ("D2", "P9", 19_900)], cancellations=("D2",)),
        ("D199.p3", "P9"),
        "C08",
    ),
    "P10": Snapshot(
        "purchase",
        _purchase(("P10-A", "P10-B"), [("D1", "P10-A", 19_900), ("D2", "P10-B", 19_900)]),
        ("D199.p3", "P10"),
        "C08",
    ),
    "R1": Snapshot(
        "recharge", {"opening": 10_000, "recharge": 50_000, "debits": [3_000], "closing": 57_000}, ("R1",)
    ),
    "R2": Snapshot(
        "recharge", {"opening": 10_000, "recharge": 50_000, "debits": [], "closing": 55_000}, ("R2",)
    ),
    "S1": Snapshot(
        "sms", {"sent": 14, "free": 10, "rate_paise": 50, "debits": [300]}, ("S1.p1", "S1.log"), "C08"
    ),
    "X1": Snapshot("roaming", {"unit_rate_paise": None}, ("X1",)),
    "X2": Snapshot("tariff", {"approved_rates": [19_900, 20_000]}, ("X2",)),
    "X3": Snapshot("purchase", {"purchases": None}, ("X3",)),
    "X4": Snapshot("recharge", {"closing": None}, ("X4",)),
    "X5": Snapshot(
        "stream", {"missing_sequence": [38], "cutoff_complete": False}, ("X5",), "C07", "ra", "analyst"
    ),
}
SOURCE_SHA256 = {
    "C07.change": "7947bb72083c549e6cf340d51ef3b598df19568e86e540f6d6c311da127fc46c",
    "D199.p3": "a9fb9da234d8d5a276e21ff49287e0a791485a8073b9418fbec6127968319983",
    "P10": "e29fe82a3c60430e5504b620748ee6f6a2247f7fe01f281eb554ec71ce3556ae",
    "P8": "54a0eabc31dd1d73ab7d665607b16dfedadd174b822b97e5ac1ba78e860c1dc5",
    "P9": "910c6077bcf11c57f45636152f7b22b207a88a1536796cdb33702978174e8b3a",
    "R1": "730d98279e375b162d57cbad4151ddbf3b27fd51e400cf2c9e3f6da5eecdcb04",
    "R2": "d5acc1c1a341f750034a8fc32321cf00aef4a1af2a9721a7ccd191a89304e9b6",
    "R200.p2": "5b0d7259f697c44caf00d629ed05459dd67b3eb5db6dac510dbf60f3ecade5d4",
    "S1.log": "36776bcbff43044ec66b849a622d48dab83b475830af94438ae4db050b07946b",
    "S1.p1": "e53468beb65e8fb42810314ff51611a73403d7dbb8b11d621a00ecd33ccb6307",
    "T011": "aa83cf4401c9ceffb44bf03d9ea89df19e1163466b0aa9d9bd407cd1f30b905c",
    "T012": "7ff962ea85a2bc6ec77f0461c81eeb69ccfd2d56741e7a0a1420ceb3a31fdfbc",
    "T013": "8c5602cc397db09d5fca01b2fccec5a6d9d3da4f8dd67eba078e4fe833d75091",
    "T014": "c74eba85ec0c6963bb50fad3961be44524a9b5473628a2063b4a817838d9375e",
    "X1": "4ae43f3f0a16364f2ef20533f0af0639cdfd8185bed07f9e2e7718c8d9da8d50",
    "X2": "2cf7b48261ea88a3ec40e3405291766e159b82bad277620af9725af526fe2689",
    "X3": "10c08e80d43f51e66dcc36c95a4ef89014ba06309f5b59c47bf58db61b8bcf0b",
    "X4": "e07702d646a0a3e48c509fd3219785324a6b2421f82e5fb07ba68598cb8ad42e",
    "X5": "b3f95bfc9bf20ea96ea3d6813f58ca21631db8e93eb508ad5b645992f4803b0a",
}
SOURCE_VERSION = "snapshot-v1"

HOLD_TEXT = {
    "missing_tariff": "No approved tariff supports a charge.",
    "overlap": "The approved rates overlap at the usage timestamp.",
    "missing_link": "The source purchase links are missing. The same amount does not establish a duplicate.",
    "missing_balance": "The closing balance snapshot is missing.",
    "incomplete": "The usage stream has an unresolved sequence gap and the cutoff is pending.",
}


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _valid_source(ident, excerpt, version):
    return (
        type(excerpt) is str
        and version == SOURCE_VERSION
        and hashlib.sha256(excerpt.encode()).hexdigest() == SOURCE_SHA256.get(ident)
    )


def install_snapshot(conn, sources):
    """Load only selected synthetic source excerpts and typed raw inputs."""
    conn.execute(SNAPSHOT_SCHEMA)
    if sources is None:
        return
    boundary = PrivacyBoundary()
    for ident in sorted({ident for case in SNAPSHOTS.values() for ident in case.source_ids}):
        excerpt = sources[ident]
        if not _valid_source(ident, excerpt, SOURCE_VERSION):
            raise ValueError("synthetic_source_digest_mismatch")
        boundary.observe("tool_result", {"id": ident, "excerpt": excerpt})
        conn.execute(
            """
            INSERT INTO bill_snapshot_sources VALUES (%s,%s,%s)
            ON CONFLICT (id) DO UPDATE SET excerpt=excluded.excerpt, version=excluded.version
        """,
            (ident, excerpt, SOURCE_VERSION),
        )
    for ident, case in SNAPSHOTS.items():
        conn.execute(
            """
            INSERT INTO bill_snapshot_cases VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (scope_id) DO UPDATE SET role=excluded.role,circle=excluded.circle,
              owner=excluded.owner,kind=excluded.kind,raw=excluded.raw,source_ids=excluded.source_ids
        """,
            (
                "BILL-" + ident,
                case.role,
                case.circle,
                case.owner,
                case.kind,
                Jsonb(case.raw),
                list(case.source_ids),
            ),
        )


def snapshot_scope(conn, scope):
    return conn.execute(
        """
        SELECT scope_id AS scope,role,circle,owner FROM bill_snapshot_cases WHERE scope_id=%s
    """,
        (scope,),
    ).fetchone()


def _hold(fact, refs):
    return "hold", fact, None, HOLD_TEXT[fact], refs


def _answer(fact, value, label, refs):
    return "answer", fact, value, f"{label}: {value}.", refs


def _purchase_answer(data, question, refs):
    if data["purchases"] is None:
        return _hold("missing_link", refs)
    by_purchase = dict.fromkeys(data["purchases"], 0)
    count = dict.fromkeys(data["purchases"], 0)
    for ledger_id, purchase, amount in data["debits"]:
        if ledger_id not in data["cancellations"]:
            by_purchase[purchase] += amount
            count[purchase] += 1
    outstanding = sum(max(0, debit - data["price_paise"]) for debit in by_purchase.values())
    detail_refs = refs[1:]
    if "recharge" in question and data["recharge"] is not None:
        return _answer("recharge_paise", data["recharge"], "Recharge in paise", detail_refs)
    if "balance" in question and data["recharge"] is not None and data["opening"] is not None:
        return _answer(
            "balance_paise",
            data["opening"] + data["recharge"] - sum(by_purchase.values()),
            "Observed balance in paise",
            detail_refs,
        )
    if "after" in question and "approved credit" in question and data["opening"] is not None:
        return _answer(
            "projected_paise",
            data["opening"] + data["recharge"] - sum(by_purchase.values()) + outstanding,
            "Projected balance if approved and posted, in paise",
            refs,
        )
    if "how many" in question and "duplicate" in question:
        return _answer(
            "duplicates", sum(max(0, copies - 1) for copies in count.values()), "Duplicate debits", refs
        )
    if "cancellation" in question or "excess" in question:
        return _answer("excess_paise", outstanding, "Remaining excess in paise", refs)
    if re.search(r"\b(?:twice|duplicate|resolution)\b", question):
        return _answer(
            "request_duplicate_credit_paise",
            outstanding,
            "Credit proposal in paise, subject to approval",
            refs,
        )
    return None


def _interpret(case, question):
    kind, data, refs = (case[key] for key in ("kind", "raw", "source_ids"))
    if kind == "purchase":
        return _purchase_answer(data, question, refs)
    if kind == "roaming":
        if data["unit_rate_paise"] is None:
            return _hold("missing_tariff", refs)
        due = data["unit_rate_paise"] * data["unit_count"]
        debit = sum(data["debits"])
        difference = debit - sum(data["known_credits"]) - sum(data["reversals"]) - due
        if "signed" in question:
            return _answer("signed_paise", difference, "Signed difference in paise", refs)
        if re.search(r"\b(?:credit|excess|outstanding|settlement)\b", question):
            return _answer("excess_paise", max(0, difference), "Outstanding excess in paise", refs)
        if "debited" in question:
            return _answer("debit_paise", debit, "Posted debit in paise", refs[1:])
        if "cost" in question or "due" in question:
            return _answer("due_paise", due, "Approved charge in paise", refs)
    if kind == "change":
        changes = data["changes"]
        usage = data["usage"]
        start = datetime.fromisoformat(usage["occurred_at"])
        ready = datetime.fromisoformat(usage["arrived_at"])
        cutoff = datetime.fromisoformat(data["closed_at"])
        if "approved" in question and "version" in question:
            return _answer("version", data["approved_version"], "Approved version", refs[1:2])
        if "seconds" in question and "late" in question and ready <= cutoff:
            return _answer(
                "delay_seconds", int((ready - start).total_seconds()), "Arrival lag in seconds", refs[2:]
            )
        if "circle" in question and len({change["circle"] for change in changes}) == 1:
            return _answer("circle", changes[0]["circle"], "Changed circle", refs[:1])
        matching = [
            change
            for change in changes
            if change["plan"] == usage["plan"]
            and 0 <= (cutoff - datetime.fromisoformat(change["activated_at"])).days < 7
            and datetime.fromisoformat(change["activated_at"]) <= start
            and sum(usage["debits"]) == change["price_paise"]
            and change["price_paise"] != usage["unit_rate_paise"]
        ]
        if "change" in question and len(matching) == 1:
            change = matching[0]
            return _answer("plan_version", change["plan"] + "-" + change["version"], "Candidate change", refs)
    if kind == "recharge":
        if data["closing"] is None:
            return _hold("missing_balance", refs)
        expected = data["opening"] + data["recharge"] - sum(data["debits"])
        return _answer(
            "shortfall_paise", max(0, expected - data["closing"]), "Recharge shortfall in paise", refs
        )
    if kind == "sms":
        charge = max(0, data["sent"] - data["free"]) * data["rate_paise"]
        if "overcharg" in question:
            return _answer("excess_paise", max(0, sum(data["debits"]) - charge), "SMS excess in paise", refs)
        if "due" in question:
            return _answer("due_paise", charge, "Approved SMS charge in paise", refs)
    if kind == "tariff" and len(set(data["approved_rates"])) > 1:
        return _hold("overlap", refs)
    if kind == "stream" and (data["missing_sequence"] or not data["cutoff_complete"]):
        return _hold("incomplete", refs)
    return None


def explain_snapshot(connect, scope, question, *, authorized, boundary):
    from .copilot import _filter_question

    result = dict(
        status="denied",
        answer=None,
        citations=[],
        fact_id=None,
        value=None,
        mode="snapshot_deterministic",
        reason="scope_denied",
        dependencies={},
    )
    if not authorized():
        return result
    if not isinstance(question, str) or len(question) > QUESTION_MAX_LENGTH or _filter_question(question):
        result["reason"] = "question_not_allowed"
        return result
    with connect() as conn, conn.cursor(row_factory=dict_row) as cur:
        case = cur.execute(
            "SELECT kind,raw,source_ids FROM bill_snapshot_cases WHERE scope_id=%s", (scope,)
        ).fetchone()
        known = SNAPSHOTS.get(scope.removeprefix("BILL-"))
        if not case or not known:
            return result
        if (
            case["kind"] != known.kind
            or tuple(case["source_ids"]) != known.source_ids
            or _canonical(case["raw"]) != _canonical(known.raw)
        ):
            return {**result, "status": "hold", "reason": "snapshot_integrity_mismatch"}
        rows = cur.execute(
            """
            SELECT id,excerpt,version FROM bill_snapshot_sources WHERE id=ANY(%s)
        """,
            (list(known.source_ids),),
        ).fetchall()
        by_id = {row["id"]: row for row in rows}
        if set(by_id) != set(known.source_ids) or any(
            not _valid_source(row["id"], row["excerpt"], row["version"]) for row in rows
        ):
            return {**result, "status": "hold", "reason": "source_integrity_mismatch"}
        finding = _interpret(case, question.casefold().strip())
        if finding is None:
            return {**result, "status": "hold", "reason": "unsupported_question"}
        status, fact, value, answer, refs = finding
    if not authorized():
        return result
    safe = {
        **result,
        "status": status,
        "reason": fact if status == "hold" else None,
        "fact_id": fact,
        "value": value,
        "answer": answer,
        "citations": [{**by_id[ref], "title": ref} for ref in refs],
    }
    try:
        boundary.observe("tool_result", safe["citations"])
        boundary.observe("final_ui", safe)
    except PrivacyViolation:
        return {
            **result,
            "status": "hold",
            "reason": "privacy_boundary_blocked",
            "dependencies": {"sensitive_data": "unavailable"},
        }
    return safe


def check_proposal(snapshot, proposal):
    """Validate a model result against a freshly authorized snapshot, never echo model text."""
    if snapshot.get("status") != "answer" or not snapshot.get("citations"):
        return "no_answer"
    if not proposal or proposal.get("status") != "answer":
        return "deterministic_fallback"
    verdict = match_claim(
        snapshot.get("value"),
        [row["id"] for row in snapshot["citations"]],
        proposal.get("observed_value"),
        proposal.get("observed_reference_ids"),
    )
    return "verified_value_and_references" if verdict == "verified" else "deterministic_fallback"
