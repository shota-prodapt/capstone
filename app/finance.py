"""Finance controls shared by approval, posting, and reconciliation."""

from datetime import timezone

from psycopg.types.json import Jsonb

from .security import RequestError, fingerprint


def scope_valid(conn, scope):
    row = conn.execute(
        """
        WITH tagged AS (SELECT id FROM transactions WHERE incident_id=%s),
        derived AS (SELECT transaction_id AS id FROM finance_scope_transactions WHERE incident_id=%s)
        SELECT EXISTS(SELECT 1 FROM derived)
          AND NOT EXISTS(SELECT id FROM tagged EXCEPT SELECT id FROM derived)
          AND NOT EXISTS(SELECT id FROM derived EXCEPT SELECT id FROM tagged) AS valid
    """,
        (scope, scope),
    ).fetchone()
    return row["valid"]


def require_scope(conn, scope):
    if not scope_valid(conn, scope):
        raise RequestError(409, "scope_membership_unresolved")


def scope_digest(rows):
    """Use source facts and scope, independent of simulator postings."""
    return fingerprint(
        [
            [
                r["id"],
                r["subscriber_token"],
                r["circle"],
                r["plan"],
                r["expected_paise"],
                r["actual_paise"],
                r["approved_version"],
                r["deployed_version"],
                r["source_ref"],
                r["debit_count"],
                r["source_status"],
                r["quantity"],
                r["unit"],
                r["source_credit_paise"],
                r["occurred_at"].astimezone(timezone.utc).isoformat(),
            ]
            for r in rows
        ]
    )


def reconciliation_digest(rows):
    return fingerprint(
        [
            scope_digest(rows),
            [
                [
                    r["id"],
                    r["ledger_version"],
                    r["delta_paise"],
                    r["balance_version"],
                    r["simulator_balance_paise"],
                ]
                for r in rows
            ],
        ]
    )


def wallet_projections(conn, tokens):
    """Replay available independent sources in chronological order."""
    if not tokens:
        return {}
    rows = conn.execute(
        """
        WITH selected AS (
            SELECT id,subscriber_token,opening_paise,occurred_at
            FROM transactions WHERE subscriber_token=ANY(%s)
        )
        SELECT subscriber_token,occurred_at AS at,1 AS priority,id AS ref,
               opening_paise AS before_paise,0::numeric AS delta,NULL::bigint AS after_paise
        FROM selected
        UNION ALL
        SELECT r.subscriber_token,r.posted_at,2,r.id,r.balance_before_paise,
               r.amount_paise,r.balance_after_paise
        FROM recharges r WHERE r.subscriber_token=ANY(%s)
        UNION ALL
        SELECT t.subscriber_token,p.posted_at,3,p.id,NULL,
               CASE WHEN p.kind IN ('debit','credit_reversal') THEN -p.amount_paise ELSE p.amount_paise END,NULL
        FROM selected t JOIN ocs_postings p ON p.transaction_id=t.id
        UNION ALL
        SELECT t.subscriber_token,p.created_at,4,p.id::text,NULL,p.credit_paise,NULL
        FROM selected t JOIN simulator_postings p ON p.transaction_id=t.id
        ORDER BY subscriber_token,at,priority,ref
    """,
        (tokens, tokens),
    ).fetchall()
    projected = {}
    for row in rows:
        token = row["subscriber_token"]
        opening = row["before_paise"]
        current = projected.get(token, opening)
        if current is None or (opening is not None and current != opening):
            raise RequestError(409, "subscriber_ledger_unresolved")
        current += int(row["delta"])
        if current < 0 or (row["after_paise"] is not None and current != row["after_paise"]):
            raise RequestError(409, "subscriber_ledger_unresolved")
        projected[token] = current
    if set(projected) != set(tokens):
        raise RequestError(409, "subscriber_ledger_unresolved")
    return projected


def lock_wallets(conn, rows):
    """Lock account rows in a stable order, then verify current source balance."""
    tokens = sorted({row["subscriber_token"] for row in rows})
    if not tokens:
        return {}
    for token in tokens:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 919701))", (token,))
    existing = conn.execute(
        """
        SELECT subscriber_token FROM subscriber_wallets WHERE subscriber_token=ANY(%s)
        ORDER BY subscriber_token FOR UPDATE
    """,
        (tokens,),
    ).fetchall()
    if len(existing) != len(tokens):
        projections = wallet_projections(conn, tokens)
        for token in tokens:
            conn.execute(
                """
                INSERT INTO subscriber_wallets(subscriber_token,balance_paise)
                VALUES (%s,%s) ON CONFLICT DO NOTHING
            """,
                (token, projections[token]),
            )
    stored = conn.execute(
        """
        SELECT subscriber_token,balance_paise,version FROM subscriber_wallets
        WHERE subscriber_token=ANY(%s) ORDER BY subscriber_token FOR UPDATE
    """,
        (tokens,),
    ).fetchall()
    projected = wallet_projections(conn, tokens)
    if len(stored) != len(tokens) or any(
        r["balance_paise"] != projected[r["subscriber_token"]] for r in stored
    ):
        raise RequestError(409, "subscriber_balance_mismatch")
    return {r["subscriber_token"]: [r["balance_paise"], r["version"]] for r in stored}


def update_wallet(conn, subscriber, delta):
    stored = conn.execute(
        """
        UPDATE subscriber_wallets SET balance_paise=balance_paise+%s,version=version+1
        WHERE subscriber_token=%s AND balance_paise+%s>=0 RETURNING subscriber_token
    """,
        (delta, subscriber, delta),
    ).fetchone()
    if not stored:
        raise RequestError(409, "subscriber_balance_update_rejected")


def rollback_manifest(conn, incident, rows):
    scoped = [
        row
        for row in rows
        if row["circle"] == incident["circle"]
        and row["plan"] == incident["plan"]
        and row["expected_paise"] != row["actual_paise"]
        and row["approved_version"] != row["deployed_version"]
    ]
    targets = {(r["deployed_version"], r["approved_version"], r["source_ref"]) for r in scoped}
    if len(targets) != 1:
        raise RequestError(409, "ambiguous_rollback_target")
    deployed, approved, tariff_ref = targets.pop()
    if not deployed or not approved or not tariff_ref:
        raise RequestError(409, "rollback_evidence_unresolved")
    releases = conn.execute(
        """
        SELECT id,version,paise_per_unit,source_ref,activated_at FROM deployments
        WHERE circle=%s AND plan=%s AND activated_at<=%s
        ORDER BY activated_at DESC LIMIT 2
    """,
        (incident["circle"], incident["plan"], incident["occurred_at"]),
    ).fetchall()
    if len(releases) != 2 or releases[0]["version"] != deployed or releases[1]["version"] != approved:
        raise RequestError(409, "rollback_evidence_unresolved")
    if any(r["expected_paise"] != releases[1]["paise_per_unit"] * r["quantity"] for r in scoped):
        raise RequestError(409, "rollback_evidence_unresolved")
    return {
        "circle": incident["circle"],
        "plan": incident["plan"],
        "from": [
            releases[0]["id"],
            deployed,
            releases[0]["paise_per_unit"],
            releases[0]["source_ref"],
            releases[0]["activated_at"].astimezone(timezone.utc).isoformat(),
        ],
        "restore": [
            releases[1]["id"],
            approved,
            releases[1]["paise_per_unit"],
            tariff_ref,
            releases[1]["activated_at"].astimezone(timezone.utc).isoformat(),
        ],
        "scope": scope_digest(rows),
    }


def replay_control(conn, incident, transaction, lane, amount):
    """Retry a simulated recovery control without sending another downstream item."""
    key = (incident["id"], incident["version"], transaction, lane)
    for _ in range(2):
        conn.execute(
            """
            INSERT INTO finance_replay_postings (incident_id,incident_version,transaction_id,lane,amount_paise)
            VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
        """,
            (*key, amount),
        )
    result = conn.execute(
        """
        SELECT count(*) AS count,coalesce(sum(amount_paise),0) AS amount
        FROM finance_replay_postings
        WHERE incident_id=%s AND incident_version=%s AND transaction_id=%s AND lane=%s
    """,
        key,
    ).fetchone()
    if result["count"] != 1 or result["amount"] != amount:
        raise RequestError(409, "recovery_replay_mismatch")
    return {"transaction": transaction, "lane": lane, "observed_paise": amount, "replay_postings": 1}


def loss_manifest(rows):
    return [
        [r["id"], -r["delta_paise"], r["ledger_version"]]
        for r in rows
        if r["delta_paise"] is not None and r["delta_paise"] < 0 and r["actual_paise"] < r["expected_paise"]
    ]


def write_recovery_evidence(conn, incident, rows, checks):
    conn.execute(
        """
        INSERT INTO finance_recovery_evidence(incident_id,incident_version,checks,source_digest)
        VALUES (%s,%s,%s,%s)
    """,
        (incident["id"], incident["version"], Jsonb(checks), scope_digest(rows)),
    )
