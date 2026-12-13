"""Billing intents, deterministic ledger calculations and displayable facts."""

import re
from dataclasses import dataclass

from .copilot_catalog import (
    CHARGE,
    DEPLOYMENT,
    DUPLICATE_POLICY,
    DUPLICATE_POSTING,
    TARIFF,
    Evidence,
)

Q2 = "Why was INR 199 taken twice yesterday? Recommend a resolution."
Q3 = "Which plans changed in seven days and match the roaming anomaly?"
Q2_SCOPE = "CASE-43"
Q3_SCOPE = "INC-42"
FIXED_INSTRUCTIONS = {
    "Q2": (
        "Calculate the positive refund still due for the duplicate debit. Return a JSON integer in paise. "
        "Subtract (confirmed_purchases * per_confirmed_purchase_paise), cancelled_paise and "
        "prior_credit_net_paise from total_debit_paise. The total already includes all debits. "
        "Use both the price policy and the transaction as references, with the exact source IDs."
    ),
    "Q3": "What candidate plan-version matches the synthetic roaming anomaly before the cutoff?",
}


@dataclass(frozen=True)
class BusinessAnswer:
    text: str
    value: int | str
    # Fixed safe fields from the authorized rule and ledger. Raw question text is never used.
    sources: dict


def intent(scope, question):
    """Require both a business subject and a signal, in the assigned scope.

    This is a dispatch policy, not a prompt. No user text is forwarded to either
    generator. A combined billing/deployment query cannot select a source group.
    """
    text = question.casefold()
    repeat = re.search(r"\b(?:twice|doubled?|duplicat(?:e|ed|ion)|repeat(?:ed)?|two|2)\b", text)
    debit = re.search(
        r"\b(?:charged?|charges|debited|debits?|deducted|deductions?|billed|payments?|taken|withdrawals?)\b",
        text,
    )
    change = re.search(
        r"\b(?:changes?|changed|deploy(?:ment|ed)?|rollout|rolled out|activated|updated|released|switched)\b",
        text,
    )
    tariff = re.search(r"\b(?:roaming|tariffs?|plans?|prices?|rates?|versions?|deployment)\b", text)
    if scope == Q2_SCOPE and repeat and debit and not change and not tariff:
        return "Q2"
    if scope == Q3_SCOPE and tariff and change and not (repeat and debit):
        return "Q3"
    return None


def _facts(scope, question):
    """Select explicit evidence for the recurring questions the simulator can verify."""
    text = question.casefold().strip()
    business = intent(scope, question)
    if scope in {"INC-42", "CASE-42"}:
        if re.search(r"\b(?:refund|credit|balance|outstanding|remaining)\b", text):
            return (), None
        if business == "Q3" or (
            scope == "INC-42"
            and re.search(
                r"\b(?:change|changed|deployment|deployed|cause|anomaly|mismatch|incident)\b",
                text,
            )
        ):
            return ("R200.p2", "C07.change", "T011"), (
                "The approved v3 tariff was INR 200 per roaming day. "
                "C07 deployed v4 at INR 250 and the sample posted INR 250. "
                "The original excess was INR 50."
            )
        if re.search(
            r"\b(?:charge[ds]?|debit(?:ed)?|posted|cost|tariff|price|roaming|version)\b",
            text,
        ):
            if re.search(r"\b(?:actual|charged|debit(?:ed)?|posted)\b", text):
                return ("T011",), "The original charge for the sample roaming day was INR 250."
            return ("R200.p2",), "The approved v3 tariff was INR 200 per roaming day."
    if business == "Q2" or (
        scope in {"INC-43", "CASE-43"}
        and re.search(r"\b(?:199|debits?)\b", text)
        and not re.search(r"\b(?:roaming|tariffs?|plans?|deployment)\b", text)
    ):
        return ("D199.p3", "P8"), (
            "The original ledger records two INR 199 debits for one purchase. "
            "Check subsequent reversals before proposing a credit for approval."
        )
    if scope in {"INC-44", "CASE-44"} and re.search(r"\b(?:mediation|missing|posting|usage|cause)\b", text):
        return ("M9",), "The evidence shows a rated event without a confirmed downstream posting."
    if scope == "INC-45" and re.search(r"\b(?:settlement|partner|reconciliation)\b", text):
        return (
            ("SETTLEMENT",),
            "The available synthetic reconciliation shows a partner settlement difference.",
        )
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
            20_000,
            25_000,
            "v3",
            "v4",
            20_000,
            25_000,
        ):
            return None
        if intent(scope, question) == "Q3" or (
            scope == "INC-42" and re.search(r"\b(?:changed|seven days|7 days)\b", lowered)
        ):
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
                return BusinessAnswer(
                    text,
                    plan + "-" + version,
                    {
                        DEPLOYMENT.citation: {
                            "plan": plan,
                            "version": version,
                            "paise_per_day": deployed_amount,
                            "activated_before_event_and_within_cutoff": True,
                        },
                        TARIFF.citation: {
                            "plan": plan,
                            "approved_version": expected_v,
                            "paise_per_day": approved_amount,
                        },
                        CHARGE.citation: {
                            "roaming_days": 1,
                            "posted_debit_paise": posted,
                        },
                    },
                )
            return text
    if scope in {"INC-43", "CASE-43"}:
        facts = _duplicate_facts(cursor)
        if facts is None:
            return None
        (
            expected,
            debits,
            opening_credit,
            opening_balance,
            copies,
            cancelled,
            simulator_credit,
            recharge,
        ) = facts
        if (
            expected is None
            or opening_credit is None
            or expected <= 0
            or debits != 2 * expected
            or copies != 2
            or recharge != opening_balance
        ):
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
        return BusinessAnswer(
            text,
            int(outstanding),
            {
                DUPLICATE_POLICY.citation: {"per_confirmed_purchase_paise": expected},
                DUPLICATE_POSTING.citation: {
                    "confirmed_purchases": 1,
                    "debit_count": copies,
                    "total_debit_paise": debits,
                    "cancelled_paise": int(cancelled),
                    "prior_credit_net_paise": int(opening_credit + simulator_credit),
                },
            },
        )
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
