"""Deterministic assessment and simulator posting. All amounts are integer paise."""

from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from .additional_controls import comparison
from .data import assess_incident
from .finance import (
    lock_wallets,
    loss_manifest,
    reconciliation_digest,
    replay_control,
    require_scope,
    rollback_manifest,
    scope_digest,
    scope_valid,
    update_wallet,
    write_recovery_evidence,
)
from .security import RequestError, fingerprint, require_role, safe_note

ACTIVE = ("PENDING_OPS", "PENDING_FINANCE", "APPROVED")
RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}

ASSESS = """
SELECT t.id,t.subscriber_token,f.approved_version,t.deployed_version,t.occurred_at,
       f.source_ref,f.debit_count,f.prior_credit_paise::bigint AS source_credit_paise,
       f.expected_paise::bigint,f.actual_paise::bigint,t.source_status,t.opening_paise,t.circle,t.plan,t.quantity,t.unit,
       (f.prior_credit_paise + COALESCE(p.credit,0))::bigint AS credit_paise,
       (f.actual_paise-f.expected_paise-f.prior_credit_paise-COALESCE(p.credit,0))::bigint AS delta_paise,
       (t.opening_paise-f.actual_paise+f.prior_credit_paise+COALESCE(p.credit,0))::bigint AS balance_paise,
       COALESCE(p.version,0)::bigint AS ledger_version,
       b.balance_paise AS simulator_balance_paise, b.version AS balance_version,
       EXISTS(SELECT 1 FROM correlated_alarms a WHERE a.transaction_id=t.id AND a.incident_id=s.incident_id) AS alarmed
FROM finance_scope_transactions s JOIN transactions t ON t.id=s.transaction_id
JOIN evidenced_source_assessment f ON f.id=t.id LEFT JOIN LATERAL (
    SELECT sum(credit_paise) credit, max(id) version FROM simulator_postings WHERE transaction_id=t.id
) p ON true
LEFT JOIN simulator_balances b ON b.transaction_id=t.id
WHERE s.incident_id=%s ORDER BY t.id
"""


def regions(user):
    if not user["circle"]:
        return None
    # Demo teams have an explicit multi-circle assignment. Other identities keep
    # their assigned single circle even when a browser changes its filter.
    return (
        {
            "analyst": ["C07", "C08", "C09", "C10", "C11"],
            "controller": ["C07", "C08", "C09"],
            "agent": ["C07", "C08", "C09"],
        }.get(user["username"], [user["circle"]])
        if user["circle"] == "C07"
        else [user["circle"]]
    )


def in_region(user, circle):
    allowed = regions(user)
    return allowed is None or circle in allowed


def verified(rows):
    return [row for row in rows if row["delta_paise"] is not None]


def read_incident(conn, scope, user, lock=False):
    if user["role"] not in {"ra", "care", "ops", "finance", "security"}:
        raise RequestError(403, "role_denied")
    row = conn.execute(
        "SELECT * FROM incidents WHERE id=%s" + (" FOR UPDATE" if lock else ""), (scope,)
    ).fetchone()
    if not row or not in_region(user, row["circle"]):
        raise RequestError(404, "scope_not_found")
    return row


def assessment(conn, scope):
    return conn.execute(ASSESS, (scope,)).fetchall()


def work_state(conn, scope):
    return conn.execute("SELECT * FROM incident_work WHERE incident_id=%s", (scope,)).fetchone() or {}


def candidates(conn, scope):
    result = assess_incident(conn, scope)
    return [{"code": row["cause"], **row} for row in result["root_causes"]] if result else []


def active_rollback(conn, incident, rows):
    recent = conn.execute(
        """
        SELECT r.*,a.finance_manifest FROM simulator_releases r
        JOIN adjustments a ON a.id=r.adjustment_id
        WHERE r.incident_id=%s ORDER BY r.incident_version DESC LIMIT 1
    """,
        (incident["id"],),
    ).fetchone()
    if not recent or not recent["finance_manifest"]:
        return None
    try:
        current = rollback_manifest(conn, incident, rows)
    except RequestError:
        return None
    if all(
        recent["finance_manifest"].get(key) == current[key] for key in ("circle", "plan", "from", "restore")
    ):
        return recent
    return None


def summary(conn, incident, rows=None):
    scope = incident["id"]
    rows = assessment(conn, scope) if rows is None else rows
    affected = [row for row in verified(rows) if row["actual_paise"] != row["expected_paise"]]
    alarm_count = conn.execute(
        "SELECT count(*) AS n FROM correlated_alarms WHERE incident_id=%s", (scope,)
    ).fetchone()["n"]
    state = work_state(conn, scope)
    membership = scope_valid(conn, scope)
    recovered = (
        membership and bool(state.get("recovered")) and state.get("recovery_digest") == scope_digest(rows)
    )
    reconciled = (
        recovered
        and bool(state.get("reconciled"))
        and state.get("reconciliation_digest") == reconciliation_digest(rows)
    )
    acknowledged = membership and bool(state.get("loss_acknowledged")) and current_loss(conn, incident, rows)
    return {
        **incident,
        "status": incident["status"].upper(),
        "cause": incident["cause"]
        if incident["status"].upper() != "INVESTIGATING"
        else "pending confirmation",
        "alarm_count": alarm_count,
        "affected_count": len({row["subscriber_token"] for row in affected}),
        "comparison_controls": comparison(conn, scope) if scope in {"INC-45", "INC-46"} else [],
        "silent_count": sum(not row["alarmed"] for row in affected),
        "unverified_count": sum(row["delta_paise"] is None for row in rows),
        "outstanding_paise": sum(max(0, row["delta_paise"]) for row in verified(rows)),
        "leakage_paise": sum(
            max(0, -row["delta_paise"])
            for row in verified(rows)
            if row["actual_paise"] < row["expected_paise"]
        ),
        "gross_overcharge_paise": sum(
            max(0, row["actual_paise"] - row["expected_paise"]) for row in verified(rows)
        ),
        "scope_confirmed": membership,
        "recovered": recovered,
        "recovery_verified": recovered,
        "rollback_done": membership
        and bool(state.get("rollback_done"))
        and bool(active_rollback(conn, incident, rows)),
        "reconciled": reconciled,
        "loss_acknowledged": acknowledged,
        "closure_mode": "acknowledged_unrecovered_loss" if acknowledged else "balanced",
        "posting_status": "RECONCILED"
        if reconciled
        else ("RECONCILIATION_REQUIRED" if any(row["ledger_version"] for row in rows) else "UNPOSTED"),
    }


def set_work(
    conn,
    scope,
    *,
    recovered=False,
    rolled_back=False,
    reconciled=False,
    acknowledge_loss=False,
    recovery_digest=None,
    verified_reconciliation=None,
):
    conn.execute(
        """
        INSERT INTO incident_work(incident_id,recovered,rollback_done,reconciled,loss_acknowledged,recovery_at,
                                  recovery_digest,reconciliation_digest)
        VALUES (%s,%s,%s,%s,%s,CASE WHEN %s THEN now() END,%s,%s)
        ON CONFLICT (incident_id) DO UPDATE SET
          recovered=incident_work.recovered OR excluded.recovered,
          rollback_done=incident_work.rollback_done OR excluded.rollback_done,
          reconciled=excluded.reconciled,
          loss_acknowledged=incident_work.loss_acknowledged OR excluded.loss_acknowledged,
          recovery_at=COALESCE(excluded.recovery_at,incident_work.recovery_at),
          recovery_digest=COALESCE(excluded.recovery_digest,incident_work.recovery_digest),
          reconciliation_digest=excluded.reconciliation_digest
    """,
        (
            scope,
            recovered,
            rolled_back,
            reconciled,
            acknowledge_loss,
            recovered,
            recovery_digest,
            verified_reconciliation,
        ),
    )


def current_loss(conn, incident, rows):
    decision_version = incident["version"] - int(incident["status"].upper() == "CLOSED")
    decision = conn.execute(
        """
        SELECT source_digest,losses FROM finance_loss_decisions WHERE incident_id=%s AND incident_version=%s
    """,
        (incident["id"], decision_version),
    ).fetchone()
    return bool(
        decision
        and decision["source_digest"] == scope_digest(rows)
        and decision["losses"] == loss_manifest(rows)
    )


def replace_version(conn, incident, status=None):
    conn.execute(
        """
        UPDATE incidents SET version=version+1,status=COALESCE(%s,status) WHERE id=%s
    """,
        (status, incident["id"]),
    )
    conn.execute(
        """
        UPDATE adjustments SET status='STALE',version=version+1
        WHERE incident_id=%s AND status=ANY(%s)
    """,
        (incident["id"], list(ACTIVE)),
    )


def change_incident(conn, incident, user, body):
    action = body["action"]
    scope = incident["id"]
    status = incident["status"].upper()
    reason = safe_note(body["reason"])
    if action != "reopen":
        require_scope(conn, scope)
    rows = assessment(conn, scope)
    work = work_state(conn, scope)
    if action == "confirm":
        require_role(user, "ra")
        if status != "INVESTIGATING":
            raise RequestError(409, "invalid_transition")
        ranked = candidates(conn, scope)
        if not ranked or (
            len(ranked) > 1
            and (ranked[0]["score"], ranked[0]["direct_matches"])
            == (ranked[1]["score"], ranked[1]["direct_matches"])
        ):
            raise RequestError(409, "root_cause_pending")
        conn.execute("UPDATE incidents SET cause=%s WHERE id=%s", (ranked[0]["code"], scope))
        replace_version(conn, incident, "CONFIRMED")
    elif action == "recover":
        require_role(user, "ops")
        if status != "CONFIRMED" or (
            work.get("recovered") and work.get("recovery_digest") == scope_digest(rows)
        ):
            raise RequestError(409, "invalid_transition")
        if len(verified(rows)) != len(rows):
            raise RequestError(409, "recovery_evidence_required")
        checks = []
        if incident["cause"] == "tariff_error":
            controls = [r for r in verified(rows) if r["actual_paise"] == r["expected_paise"]]
            restored = active_rollback(conn, incident, rows)
            if (
                not work.get("rollback_done")
                or not restored
                or {r["id"] for r in controls} != {"T101", "T102"}
            ):
                raise RequestError(409, "rollback_and_controls_required")
            for control in controls:
                inside = control["circle"] == restored["circle"] and control["plan"] == restored["plan"]
                version = restored["restored_version"] if inside else control["deployed_version"]
                rate = conn.execute(
                    """
                    SELECT paise_per_unit FROM tariffs WHERE plan=%s AND circle=%s AND approved_version=%s AND unit=%s
                """,
                    (control["plan"], control["circle"], version, control["unit"]),
                ).fetchone()
                actual = rate["paise_per_unit"] * control["quantity"] if rate else None
                if actual != control["expected_paise"] or control["actual_paise"] != actual:
                    raise RequestError(409, "rollback_control_mismatch")
                conn.execute(
                    """
                    INSERT INTO recovery_checks(incident_id,transaction_id,test_scope,expected_paise,observed_paise)
                    VALUES (%s,%s,%s,%s,%s)
                    ON CONFLICT DO NOTHING
                """,
                    (
                        scope,
                        control["id"],
                        "inside" if inside else "outside",
                        control["expected_paise"],
                        actual,
                    ),
                )
                checks.append(
                    {
                        "transaction": control["id"],
                        "scope": "inside" if inside else "outside",
                        "expected_paise": control["expected_paise"],
                        "observed_paise": actual,
                    }
                )
        elif incident["cause"] == "duplicate_charging":
            duplicates = [
                r for r in rows if r["debit_count"] > 1 and r["actual_paise"] > r["expected_paise"] > 0
            ]
            if not duplicates:
                raise RequestError(409, "recovery_evidence_required")
            for row in duplicates:
                checks.append(
                    replay_control(conn, incident, row["id"], "single_debit", row["expected_paise"])
                )
        elif incident["cause"] == "mediation_drop":
            failures = [
                r
                for r in rows
                if r["source_status"] == "missing_forward"
                and r["actual_paise"] < r["expected_paise"]
                and r["occurred_at"] < incident["cutoff_at"]
            ]
            for row in failures:
                events = conn.execute(
                    """
                    SELECT id,status,occurred_at FROM mediation_events WHERE transaction_id=%s ORDER BY occurred_at,id
                """,
                    (row["id"],),
                ).fetchall()
                received = [event["occurred_at"] for event in events if event["status"] == "received"]
                failed = [event["occurred_at"] for event in events if event["status"] == "forward_failed"]
                if (
                    not received
                    or not failed
                    or min(failed) < min(received)
                    or min(failed) > incident["cutoff_at"]
                ):
                    raise RequestError(409, "recovery_evidence_required")
                control = replay_control(
                    conn, incident, row["id"], "mediation_forward", row["expected_paise"]
                )
                checks.append(
                    {
                        **control,
                        "source_events": [event["id"] for event in events],
                        "cutoff": incident["cutoff_at"].isoformat(),
                        "recovers_revenue": False,
                    }
                )
            if not checks:
                raise RequestError(409, "recovery_evidence_required")
        else:
            raise RequestError(409, "recovery_evidence_required")
        write_recovery_evidence(conn, incident, rows, checks)
        set_work(conn, scope, recovered=True, recovery_digest=scope_digest(rows))
    elif action == "record_prior_refund":
        require_role(user, "ops")
        row = next((row for row in rows if row["id"] == body.get("transaction_id")), None)
        # This fixture simulates the pre-authored late ₹20 OCS event. It is not an
        # adjustment endpoint and cannot be used to request arbitrary credits.
        if (
            status != "CONFIRMED"
            or scope != "INC-42"
            or not row
            or row["id"] != "T011"
            or body.get("amount_paise") != 2000
        ):
            raise RequestError(409, "fixture_event_not_applicable")
        if (
            not conn.execute(
                """
            SELECT 1 FROM adjustments WHERE incident_id=%s AND kind='bulk' AND status='APPROVED'
        """,
                (scope,),
            ).fetchone()
            or row["delta_paise"] is None
            or row["delta_paise"] < 2000
        ):
            raise RequestError(409, "approved_bulk_required")
        lock_wallets(conn, [row])
        inserted = conn.execute(
            """
            INSERT INTO simulator_postings(transaction_id,kind,credit_paise) VALUES (%s,'prior_credit',2000)
            ON CONFLICT DO NOTHING RETURNING id
        """,
            (row["id"],),
        ).fetchone()
        if not inserted:
            raise RequestError(409, "fixture_event_already_recorded")
        add_simulator_balance(conn, row["id"], 2000)
        update_wallet(conn, row["subscriber_token"], 2000)
        set_work(conn, scope)
        replace_version(conn, incident)
    elif action == "acknowledge_loss":
        require_role(user, "finance")
        if (
            status != "CONFIRMED"
            or incident["cause"] != "mediation_drop"
            or not work.get("recovered")
            or work.get("recovery_digest") != scope_digest(rows)
        ):
            raise RequestError(409, "unresolved_mediation")
        losses = loss_manifest(rows)
        if not losses:
            raise RequestError(409, "no_loss")
        inserted = conn.execute(
            """
            INSERT INTO finance_loss_decisions(incident_id,incident_version,approver,reason,source_digest,losses)
            VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING incident_id
        """,
            (scope, incident["version"], user["username"], reason, scope_digest(rows), Jsonb(losses)),
        ).fetchone()
        if not inserted:
            raise RequestError(409, "loss_decision_already_recorded")
        set_work(conn, scope, acknowledge_loss=True)
    elif action == "reconcile":
        require_role(user, "ops")
        if status != "CONFIRMED" or not work.get("recovered"):
            raise RequestError(409, "recovery_required")
        check_reconciliation(conn, incident, rows, work)
        set_work(conn, scope, reconciled=True, verified_reconciliation=reconciliation_digest(rows))
    elif action == "close":
        require_role(user, "ra")
        if (
            status != "CONFIRMED"
            or not work.get("recovered")
            or not work.get("reconciled")
            or work.get("reconciliation_digest") != reconciliation_digest(rows)
        ):
            raise RequestError(409, "reconciliation_required")
        check_reconciliation(conn, incident, rows, work)
        replace_version(conn, incident, "CLOSED")
    elif action == "reopen":
        require_role(user, "ra")
        if status != "CLOSED":
            raise RequestError(409, "invalid_transition")
        conn.execute(
            """
            UPDATE incident_work SET recovered=false,reconciled=false,loss_acknowledged=false,
                recovery_at=NULL,recovery_digest=NULL,reconciliation_digest=NULL
            WHERE incident_id=%s
        """,
            (scope,),
        )
        replace_version(conn, incident, "INVESTIGATING")
    else:
        raise RequestError(422, "invalid_action")
    return summary(conn, read_incident(conn, scope, user))


def add_simulator_balance(conn, transaction, credit):
    applied = conn.execute(
        """
        UPDATE simulator_balances SET balance_paise=balance_paise+%s,version=version+1
        WHERE transaction_id=%s AND balance_paise+%s>=0 RETURNING transaction_id
    """,
        (credit, transaction, credit),
    ).fetchone()
    if not applied:
        raise RequestError(409, "balance_update_rejected")


def check_reconciliation(conn, incident, rows, work):
    scope = incident["id"]
    if work.get("recovery_digest") != scope_digest(rows):
        raise RequestError(409, "recovery_evidence_required")
    exception = work.get("loss_acknowledged") and current_loss(conn, incident, rows)
    if not rows or any(
        row["delta_paise"] is None
        or row["balance_paise"] < 0
        or row["simulator_balance_paise"] != row["balance_paise"]
        or row["delta_paise"] != 0
        and not (exception and row["actual_paise"] < row["expected_paise"] and row["delta_paise"] < 0)
        for row in rows
    ):
        raise RequestError(409, "unresolved_transaction")
    if conn.execute(
        "SELECT 1 FROM adjustments WHERE incident_id=%s AND status=ANY(%s)", (scope, list(ACTIVE))
    ).fetchone():
        raise RequestError(409, "open_adjustment")
    lock_wallets(conn, rows)


def adjustment_id(value):
    try:
        return UUID(value)
    except (ValueError, TypeError, AttributeError):
        raise RequestError(422, "invalid_adjustment_id") from None


def read_adjustment(conn, identity, user, lock=False):
    hint = conn.execute("SELECT incident_id FROM adjustments WHERE id=%s", (identity,)).fetchone()
    if not hint:
        raise RequestError(404, "adjustment_not_found")
    incident = read_incident(conn, hint["incident_id"], user, lock=lock)
    row = conn.execute(
        "SELECT * FROM adjustments WHERE id=%s" + (" FOR UPDATE" if lock else ""), (identity,)
    ).fetchone()
    if user["role"] not in ("ops", "finance") and row["requestor"] != user["username"]:
        raise RequestError(404, "adjustment_not_found")
    return row, incident


def as_adjustment(conn, row, detailed=False):
    items = conn.execute(
        """
        SELECT transaction_id, amount_paise FROM adjustment_items WHERE adjustment_id=%s ORDER BY transaction_id
    """,
        (row["id"],),
    ).fetchall()
    role = {"PENDING_OPS": "ops", "PENDING_FINANCE": "finance", "APPROVED": "ops"}.get(row["status"])
    payload = {
        **{
            key: row[key]
            for key in (
                "id",
                "incident_id",
                "incident_version",
                "kind",
                "requestor",
                "prior_id",
                "amount_paise",
                "status",
                "version",
                "reason",
                "plan",
                "created_at",
            )
        },
        "hash": row["snapshot"],
        "next_role": role,
        "item_count": len(items),
    }
    if row["case_id"]:
        payload["case_id"] = row["case_id"]
    if row["kind"] == "rollback" and row["finance_manifest"]:
        target = row["finance_manifest"]
        payload["rollback_target"] = {key: target[key] for key in ("circle", "plan", "from", "restore")}
    posted = conn.execute(
        """
        SELECT count(*) AS count FROM simulator_postings WHERE adjustment_id=%s
    """,
        (row["id"],),
    ).fetchone()["count"]
    payload.update(posted_item_count=posted, remaining_item_count=len(items) - posted)
    if detailed:
        payload["items"] = items
        payload["decisions"] = conn.execute(
            """
            SELECT role,decision,decided_at FROM decisions WHERE adjustment_id=%s ORDER BY decided_at
        """,
            (row["id"],),
        ).fetchall()
    return payload


def cohort(conn, incident, kind, selected, prior_id, rows=None):
    require_scope(conn, incident["id"])
    rows = assessment(conn, incident["id"]) if rows is None else rows
    if any(
        row["delta_paise"] is None or row["simulator_balance_paise"] != row["balance_paise"] for row in rows
    ):
        raise RequestError(409, "scope_evidence_unresolved")
    if kind == "rollback":
        if (
            incident["cause"] != "tariff_error"
            or active_rollback(conn, incident, rows)
            or not candidates(conn, incident["id"])
        ):
            raise RequestError(409, "rollback_not_applicable")
        return []
    if kind == "reverse":
        prior = conn.execute(
            "SELECT * FROM adjustments WHERE id=%s AND incident_id=%s AND status='POSTED' AND kind IN ('single','bulk')",
            (prior_id, incident["id"]),
        ).fetchone()
        if (
            not prior
            or conn.execute(
                "SELECT 1 FROM adjustments WHERE prior_id=%s AND kind='reverse' AND status='POSTED'",
                (prior_id,),
            ).fetchone()
        ):
            raise RequestError(409, "reversal_not_applicable")
        postings = conn.execute(
            "SELECT transaction_id,credit_paise FROM simulator_postings WHERE adjustment_id=%s AND kind='credit' ORDER BY transaction_id",
            (prior_id,),
        ).fetchall()
        by_transaction = {row["id"]: row for row in rows}
        if any(by_transaction[p["transaction_id"]]["balance_paise"] < p["credit_paise"] for p in postings):
            raise RequestError(409, "insufficient_simulator_balance")
        return [
            (p["transaction_id"], p["credit_paise"], by_transaction[p["transaction_id"]]["ledger_version"])
            for p in postings
        ]
    return [
        (r["id"], r["delta_paise"], r["ledger_version"])
        for r in verified(rows)
        if r["delta_paise"] > 0 and (kind != "single" or r["id"] == selected)
    ]


def snapshot(incident, kind, items, reason, plan, prior_id, manifest=None):
    return fingerprint(
        [
            incident["id"],
            incident["version"],
            incident["circle"],
            incident["plan"],
            kind,
            items,
            reason,
            plan,
            str(prior_id),
            manifest,
        ]
    )


def check_credit_limits(conn, incident, kind, items, exclude=None):
    if kind == "rollback":
        return
    incoming = {item[0]: item[1] for item in items}
    if kind == "single" and (len(incoming) != 1 or sum(incoming.values()) > 50_000):
        raise RequestError(409, "simulator_limit")
    if kind == "reverse":
        return
    existing = conn.execute(
        """
        WITH others AS (
            SELECT id,status FROM adjustments
            WHERE incident_id=%s AND kind IN ('single','bulk')
              AND (%s::uuid IS NULL OR id<>%s::uuid)
        ), committed_or_reserved AS (
            SELECT p.transaction_id,p.credit_paise AS amount_paise
            FROM simulator_postings p JOIN others a ON p.adjustment_id=a.id WHERE p.kind='credit'
            UNION ALL
            SELECT i.transaction_id,i.amount_paise FROM adjustment_items i
            JOIN others a ON i.adjustment_id=a.id WHERE a.status=ANY(%s)
                AND NOT EXISTS (SELECT 1 FROM simulator_postings p
                                WHERE p.adjustment_id=a.id AND p.transaction_id=i.transaction_id)
        )
        SELECT t.subscriber_token,c.amount_paise FROM committed_or_reserved c
        JOIN transactions t ON t.id=c.transaction_id
    """,
        (incident["id"], exclude, exclude, list(ACTIVE)),
    ).fetchall()
    subscribers = set(r["subscriber_token"] for r in existing)
    total = sum(r["amount_paise"] for r in existing) + sum(incoming.values())
    names = conn.execute(
        "SELECT subscriber_token FROM transactions WHERE id=ANY(%s)", (list(incoming),)
    ).fetchall()
    subscribers.update(r["subscriber_token"] for r in names)
    if len(subscribers) > 100 or total > 500_000:
        raise RequestError(409, "cumulative_simulator_limit")


def finance_manifest(conn, incident, kind, items, rows=None, own_postings=()):
    rows = assessment(conn, incident["id"]) if rows is None else rows
    if kind == "rollback":
        return rollback_manifest(conn, incident, rows)
    targets = {r["id"]: r for r in rows}
    wallets = lock_wallets(conn, [targets[i[0]] for i in items])
    for posting in own_postings:
        wallet = wallets[targets[posting["transaction_id"]]["subscriber_token"]]
        wallet[0] -= posting["credit_paise"]
        wallet[1] -= 1
    if kind == "reverse":
        total_by_subscriber = {}
        for transaction, amount, _ in items:
            subscriber = targets[transaction]["subscriber_token"]
            total_by_subscriber[subscriber] = total_by_subscriber.get(subscriber, 0) + amount
        if any(wallets[subscriber][0] < amount for subscriber, amount in total_by_subscriber.items()):
            raise RequestError(409, "insufficient_subscriber_balance")
    return {
        "scope": scope_digest(rows),
        "wallets": wallets,
        "ledger": [
            [item[0], targets[item[0]]["balance_version"], targets[item[0]]["simulator_balance_paise"]]
            for item in items
        ],
    }


def propose(conn, incident, user, body):
    kind = body["kind"]
    require_role(user, "care" if kind == "single" else "ra")
    if incident["status"].upper() != "CONFIRMED":
        raise RequestError(409, "confirmed_incident_required")
    reason, plan = safe_note(body["reason"]), safe_note(body["plan"])
    prior_id = adjustment_id(body["prior_id"]) if body.get("prior_id") else None
    selected = body.get("transaction_id")
    case_id = body.get("scope_id") if kind == "single" else None
    if kind == "single":
        case = conn.execute(
            "SELECT incident_id,transaction_id FROM bill_cases WHERE id=%s", (case_id,)
        ).fetchone()
        if not case or case["incident_id"] != incident["id"] or case["transaction_id"] != selected:
            raise RequestError(404, "case_not_found")
    items = cohort(conn, incident, kind, selected, prior_id)
    amount = sum(item[1] for item in items)
    if kind != "rollback" and not items:
        raise RequestError(409, "no_eligible_transactions")
    check_credit_limits(conn, incident, kind, items)
    existing = conn.execute(
        """
        SELECT a.kind,i.transaction_id FROM adjustments a LEFT JOIN adjustment_items i ON i.adjustment_id=a.id
        WHERE a.incident_id=%s AND a.status=ANY(%s)
    """,
        (incident["id"], list(ACTIVE)),
    ).fetchall()
    if (kind == "rollback" and any(e["kind"] == "rollback" for e in existing)) or set(
        i[0] for i in items
    ).intersection(e["transaction_id"] for e in existing):
        raise RequestError(409, "target_reserved")
    manifest = finance_manifest(conn, incident, kind, items)
    if case_id:
        manifest["case_id"] = case_id
    identity = uuid4()
    conn.execute(
        """
        INSERT INTO adjustments(id,incident_id,kind,requestor,requestor_generation,prior_id,incident_version,
                                snapshot,reason,plan,amount_paise,status,finance_manifest,case_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'PENDING_OPS',%s,%s)
    """,
        (
            identity,
            incident["id"],
            kind,
            user["username"],
            user["generation"],
            prior_id,
            incident["version"],
            snapshot(incident, kind, items, reason, plan, prior_id, manifest),
            reason,
            plan,
            amount,
            Jsonb(manifest),
            case_id,
        ),
    )
    for tx, part, _ in items:
        conn.execute("INSERT INTO adjustment_items VALUES (%s,%s,%s)", (identity, tx, part))
    return as_adjustment(conn, read_adjustment(conn, identity, user)[0], True)


def signed_baseline(conn, row, incident):
    """Undo only this approval's confirmed postings in the validation projection."""
    current = assessment(conn, incident["id"])
    own = conn.execute(
        """
        SELECT p.transaction_id,p.kind,p.credit_paise,
          (SELECT coalesce(max(other.id),0) FROM simulator_postings other
           WHERE other.transaction_id=p.transaction_id AND other.adjustment_id IS DISTINCT FROM p.adjustment_id) AS earlier
        FROM simulator_postings p WHERE p.adjustment_id=%s ORDER BY p.transaction_id
    """,
        (row["id"],),
    ).fetchall()
    if not own:
        return current, own
    approved = {
        r["transaction_id"]: r["amount_paise"]
        for r in conn.execute(
            """
        SELECT transaction_id,amount_paise FROM adjustment_items WHERE adjustment_id=%s
    """,
            (row["id"],),
        ).fetchall()
    }
    expected_kind = "reversal" if row["kind"] == "reverse" else "credit"
    sign = -1 if expected_kind == "reversal" else 1
    posted = {p["transaction_id"]: p for p in own}
    if (
        row["kind"] == "rollback"
        or any(
            p["kind"] != expected_kind or p["credit_paise"] != sign * approved.get(p["transaction_id"], 0)
            for p in own
        )
        or not set(posted).issubset({r["id"] for r in current})
    ):
        raise RequestError(409, "posting_history_mismatch")
    for item in current:
        posting = posted.get(item["id"])
        if not posting:
            continue
        if item["delta_paise"] is None or item["simulator_balance_paise"] is None:
            raise RequestError(409, "posting_history_unresolved")
        credit = posting["credit_paise"]
        item["balance_paise"] -= credit
        item["simulator_balance_paise"] -= credit
        item["balance_version"] -= 1
        item["delta_paise"] += credit
        item["ledger_version"] = posting["earlier"]
    return current, own


def assess_current(conn, row, incident):
    selected = None
    if row["kind"] == "single":
        selected = conn.execute(
            "SELECT transaction_id FROM adjustment_items WHERE adjustment_id=%s", (row["id"],)
        ).fetchone()["transaction_id"]
    rows, own = signed_baseline(conn, row, incident)
    items = cohort(conn, incident, row["kind"], selected, row["prior_id"], rows)
    manifest = finance_manifest(conn, incident, row["kind"], items, rows, own)
    if row["kind"] == "single":
        manifest["case_id"] = row["case_id"]
    if row["finance_manifest"] != manifest or row["snapshot"] != snapshot(
        incident, row["kind"], items, row["reason"], row["plan"], row["prior_id"], manifest
    ):
        raise RequestError(409, "stale_approval")
    return items, {p["transaction_id"] for p in own}


def decide(conn, row, incident, user, body):
    require_role(user, "ops", "finance")
    role = user["role"]
    if row["requestor"] == user["username"]:
        raise RequestError(403, "self_approval")
    expected = {"PENDING_OPS": "ops", "PENDING_FINANCE": "finance"}.get(row["status"])
    if row["status"] == "STALE" or row["snapshot"] != body["hash"]:
        raise RequestError(409, "stale_approval")
    if expected is None:
        raise RequestError(409, "invalid_transition")
    if role != expected:
        raise RequestError(403, "wrong_approver")
    reason = safe_note(body["reason"])
    decision = body["decision"]
    if decision == "approve":
        assess_current(conn, row, incident)
    conn.execute(
        "INSERT INTO decisions(adjustment_id,username,generation,role,decision,reason) VALUES (%s,%s,%s,%s,%s,%s)",
        (row["id"], user["username"], user["generation"], role, decision, reason),
    )
    status = (
        "REJECTED"
        if decision == "reject"
        else ("PENDING_FINANCE" if role == "ops" and row["kind"] != "single" else "APPROVED")
    )
    updated = conn.execute(
        "UPDATE adjustments SET status=%s,version=version+1 WHERE id=%s RETURNING *", (status, row["id"])
    ).fetchone()
    return as_adjustment(conn, updated, True)


def execute(conn, row, incident, user, body, *, batch_size=None):
    require_role(user, "ops")
    safe_note(body["reason"])
    if row["status"] == "STALE" or incident["version"] != row["incident_version"]:
        raise RequestError(409, "stale_approval")
    if row["status"] != "APPROVED" or incident["status"].upper() != "CONFIRMED":
        raise RequestError(409, "approval_required")
    approvals = conn.execute(
        """
        SELECT d.username,d.generation,d.role,s.active,s.role current_role,s.generation current_generation,s.circle
        FROM decisions d JOIN staff s USING(username) WHERE d.adjustment_id=%s AND d.decision='approve'
        ORDER BY s.username FOR SHARE OF s
    """,
        (row["id"],),
    ).fetchall()
    author = conn.execute("SELECT * FROM staff WHERE username=%s FOR SHARE", (row["requestor"],)).fetchone()
    required_roles = {"ops"} if row["kind"] == "single" else {"ops", "finance"}
    if (
        {a["role"] for a in approvals} != required_roles
        or not author["active"]
        or author["role"] != ("care" if row["kind"] == "single" else "ra")
        or author["generation"] != row["requestor_generation"]
        or not in_region(author, incident["circle"])
        or any(
            not a["active"]
            or a["role"] != a["current_role"]
            or a["generation"] != a["current_generation"]
            or not in_region(a, incident["circle"])
            or a["username"] == row["requestor"]
            for a in approvals
        )
    ):
        raise RequestError(409, "approval_authority_changed")
    if batch_size is not None and (type(batch_size) is not int or not 1 <= batch_size <= 100):
        raise RequestError(422, "invalid_posting_batch")
    items, posted = assess_current(conn, row, incident)
    check_credit_limits(conn, incident, row["kind"], items, exclude=row["id"])
    final_status = "POSTED"
    if row["kind"] == "rollback":
        target = row["finance_manifest"]
        conn.execute(
            """
            INSERT INTO simulator_releases(incident_id,incident_version,adjustment_id,circle,plan,original_version,restored_version)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
        """,
            (
                incident["id"],
                incident["version"],
                row["id"],
                target["circle"],
                target["plan"],
                target["from"][1],
                target["restore"][1],
            ),
        )
        set_work(conn, incident["id"], rolled_back=True)
    else:
        rows = assessment(conn, incident["id"])
        if incident["cause"] == "tariff_error":
            work = work_state(conn, incident["id"])
            if not work.get("recovered") or work.get("recovery_digest") != scope_digest(rows):
                raise RequestError(409, "recovery_required")
        subscribers = {r["id"]: r["subscriber_token"] for r in rows}
        sign = -1 if row["kind"] == "reverse" else 1
        remaining = [item for item in items if item[0] not in posted]
        if not remaining:
            raise RequestError(409, "posting_history_mismatch")
        batch = remaining[:batch_size]
        for tx, amount, _ in batch:
            add_simulator_balance(conn, tx, sign * amount)
            update_wallet(conn, subscribers[tx], sign * amount)
            conn.execute(
                "INSERT INTO simulator_postings(transaction_id,adjustment_id,kind,credit_paise) VALUES (%s,%s,%s,%s)",
                (tx, row["id"], "reversal" if sign < 0 else "credit", sign * amount),
            )
        set_work(conn, incident["id"])
        final_status = "APPROVED" if len(batch) < len(remaining) else "POSTED"
    updated = conn.execute(
        "UPDATE adjustments SET status=%s,version=version+1 WHERE id=%s RETURNING *",
        (final_status, row["id"]),
    ).fetchone()
    return as_adjustment(conn, updated, True)
