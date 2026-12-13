"""Fixed synthetic verification intents for two regular Copilot routes."""

from dataclasses import dataclass


Q2 = "Why was INR 199 taken twice yesterday? Recommend a resolution."
Q3 = "Which plans changed in seven days and match the roaming anomaly?"
Q2_SCOPE = "CASE-43"
Q3_SCOPE = "INC-42"
CASES = {
    "Q2": (Q2_SCOPE, frozenset((Q2.casefold(), "why was i charged twice?", "why was i charged twice"))),
    "Q3": (Q3_SCOPE, frozenset((Q3.casefold(), "what changed in the deployment?", "what changed in the deployment"))),
}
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
    normalized = question.strip().casefold()
    for name, (expected_scope, questions) in CASES.items():
        if scope == expected_scope and normalized in questions:
            return name
    return None
