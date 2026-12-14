"""Local operations controls. No outbound notification service or paid probe."""

import math
import os
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from statistics import fmean
from time import perf_counter
from uuid import uuid4

from . import data, revenue
from .finance import wallet_projections
from .security import RequestError, audit, digest, verify_audit

# ID, failures to open, accountable role
RULES = {
    "llm": ("OPS-LUNA", 3, "ops"),
    "local_llm": ("OPS-LOCAL-LLM", 3, "ops"),
    "local_embedding": ("OPS-LOCAL-EMBED", 3, "ops"),
    "vector_search": ("OPS-CHROMA", 1, "ops"),
    "usage_stream": ("OPS-USAGE", 1, "ops"),
    "balance_integrity": ("OPS-BALANCE", 1, "finance"),
    "sensitive_data": ("OPS-PRIVACY", 1, "security"),
}
COLUMNS = "id,component,severity,status,version,changed_at"


# FastAPI copies the request context into its worker thread. The collector is
# unique to a single HTTP request and stores only fixed component names and times.
_timings = ContextVar("component_times", default=None)


@contextmanager
def collect_timings(enabled):
    totals = {} if enabled else None
    token = _timings.set(totals)
    try:
        yield totals
    finally:
        _timings.reset(token)


@contextmanager
def time_component(component):
    totals = _timings.get()
    if totals is None:
        yield
        return
    start = perf_counter()
    try:
        yield
    finally:
        totals[component] = totals.get(component, 0) + (perf_counter() - start) * 1000


def link(conn, correlation, *scopes):
    for scope in set(scopes) - {None}:
        conn.execute(
            "INSERT INTO operation_links VALUES (%s,%s) ON CONFLICT DO NOTHING",
            (correlation, digest("flow/" + scope)[:24]),
        )


def deliver(conn, payload):
    conn.execute(
        """
        INSERT INTO alert_delivery(alert_id,version,state,recipient)
        VALUES (%(alert_id)s,%(version)s,%(state)s,%(recipient)s) ON CONFLICT DO NOTHING
    """,
        payload,
    )


def retry_notifications(conn, boundary, *, sender=None, initial=False):
    pending = conn.execute("""
        SELECT o.alert_id,o.version,o.state,a.component FROM alert_outbox o
        JOIN service_alerts a ON a.id=o.alert_id
        LEFT JOIN alert_delivery d ON d.alert_id=o.alert_id AND d.version=o.version
        WHERE d.alert_id IS NULL ORDER BY o.created_at,o.alert_id,o.version
    """).fetchall()
    blocked = set()
    for item in pending:
        if item["alert_id"] in blocked:
            continue
        item["recipient"] = RULES[item.pop("component")][2]
        for point in ("notification",) if initial else ("retry", "notification"):
            boundary.observe(point, item, allowed_fields=("alert_id", "version", "state", "recipient"))
        try:
            if sender:
                sender(item)
            deliver(conn, item)
        except OSError:
            blocked.add(item["alert_id"])


def enqueue(conn, boundary, row):
    event = {"alert_id": row["id"], "version": row["version"], "state": row["status"]}
    boundary.observe("alert", event, allowed_fields=("alert_id", "version", "state"))
    boundary.observe("outbox", event, allowed_fields=("alert_id", "version", "state"))
    conn.execute(
        "INSERT INTO alert_outbox(alert_id,version,state) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
        (row["id"], row["version"], row["status"]),
    )
    retry_notifications(conn, boundary, initial=True)


def sample(conn, boundary, component, state, correlation=None, *, now=None):
    """Only server-side probes call this function. Ignore unattempted and budget-limited calls."""
    if component not in RULES or state not in {"unavailable", "healthy"}:
        return
    identity, threshold, owner = RULES[component]
    now = now or datetime.now(timezone.utc)
    correlation = correlation or uuid4().hex
    conn.execute("INSERT INTO dependency_health(component) VALUES (%s) ON CONFLICT DO NOTHING", (component,))
    health = conn.execute(
        "SELECT * FROM dependency_health WHERE component=%s FOR UPDATE", (component,)
    ).fetchone()
    conn.execute(
        "UPDATE dependency_health SET last_state=%s,last_observed_at=%s WHERE component=%s",
        (state, now, component),
    )
    alert = conn.execute("SELECT * FROM service_alerts WHERE id=%s FOR UPDATE", (identity,)).fetchone()
    active = alert and alert["status"] != "RESOLVED"
    if state == "unavailable":
        failures = health["failures"] + 1
        conn.execute(
            "UPDATE dependency_health SET failures=%s,successes=0,checked_at=NULL WHERE component=%s",
            (failures, component),
        )
        if failures < threshold and not active:
            return
        row = conn.execute(
            """
            INSERT INTO service_alerts(id,component,severity,status) VALUES (%s,%s,%s,'OPEN')
            ON CONFLICT (id) DO UPDATE SET occurrence_count=service_alerts.occurrence_count+1,
              status=CASE WHEN service_alerts.status='RESOLVED' THEN 'OPEN' ELSE service_alerts.status END,
              actor=CASE WHEN service_alerts.status='RESOLVED' THEN NULL ELSE service_alerts.actor END,
              version=service_alerts.version+%s,changed_at=now() RETURNING *
        """,
            (
                identity,
                component,
                "P2" if owner == "ops" else "P1",
                int(not active or bool(health["successes"])),
            ),
        ).fetchone()
        if active:
            if row["version"] != alert["version"]:
                enqueue(conn, boundary, row)
            audit(conn, "monitor", "alert.repeat", identity, "reset", correlation)
            return
    else:
        conn.execute("UPDATE dependency_health SET failures=0 WHERE component=%s", (component,))
        if (
            not active
            or health["successes"] >= 3
            or (health["checked_at"] and now - health["checked_at"] < timedelta(seconds=30))
        ):
            return
        count = health["successes"] + 1
        conn.execute(
            "UPDATE dependency_health SET successes=%s,checked_at=%s WHERE component=%s",
            (count, now, component),
        )
        audit(conn, "monitor", "alert.probe", identity, f"pass_{count}", correlation)
        if count < 3 or owner != "ops":
            return
        row = conn.execute(
            """
            UPDATE service_alerts SET status='RESOLVED',version=version+1,changed_at=now()
            WHERE id=%s RETURNING *
        """,
            (identity,),
        ).fetchone()
    audit(conn, "monitor", "alert.transition", identity, row["status"], correlation)
    enqueue(conn, boundary, row)


def blocked(conn, component):
    return bool(
        conn.execute(
            "SELECT 1 FROM service_alerts WHERE component=%s AND status<>'RESOLVED'", (component,)
        ).fetchone()
    )


def transition(conn, boundary, row, actor, resolve):
    if resolve:
        if row["severity"] != "P1" or row["status"] != "ACK" or row["actor"] == actor:
            raise RequestError(409, "review_required")
        if not conn.execute(
            "SELECT 1 FROM dependency_health WHERE component=%s AND successes=3", (row["component"],)
        ).fetchone():
            raise RequestError(409, "recovery_checks_required")
    elif row["status"] != "OPEN":
        raise RequestError(409, "invalid_transition")
    revised = conn.execute(
        f"""
        UPDATE service_alerts SET status=%s, version=version+1,actor=%s,changed_at=now() WHERE id=%s
        RETURNING {COLUMNS}
    """,
        ("RESOLVED" if resolve else "ACK", actor, row["id"]),
    ).fetchone()
    enqueue(conn, boundary, revised)
    return revised


def posting_barrier(conn):
    """All authorized posting paths and balance sweeps serialize on this transaction lock."""
    conn.execute("SELECT pg_advisory_xact_lock(910043)")


def balances_ok(conn):
    if not verify_audit(conn.execute("SELECT * FROM audit_events ORDER BY seq").fetchall()):
        return False
    wallets = conn.execute("SELECT subscriber_token,balance_paise FROM subscriber_wallets").fetchall()
    try:
        projected = wallet_projections(conn, [w["subscriber_token"] for w in wallets])
    except RequestError:
        return False
    if any(projected.get(w["subscriber_token"]) != w["balance_paise"] for w in wallets):
        return False
    for incident in conn.execute("SELECT id FROM incidents").fetchall():
        rows = revenue.assessment(conn, incident["id"])
        if not rows or any(
            r["balance_paise"] is None or r["balance_paise"] != r["simulator_balance_paise"] for r in rows
        ):
            return False
    return True


def enqueue_usage(conn, batch_id, correlation):
    """Register one durable job for each valid usage file receipt."""
    conn.execute(
        """
        INSERT INTO usage_stream_jobs(batch_id,origin_correlation)
        SELECT id,%s FROM source_batches WHERE id=%s AND source='usage'
        ON CONFLICT DO NOTHING
    """,
        (correlation, batch_id),
    )


def complete_usage(conn, batch_id, result, correlation):
    """Share completion and trace semantics across API and worker execution."""
    results = {i["incident_id"]: i for i in result["incidents"] if i is not None}
    incident_ids = sorted(results)
    if result["status"] == "completed":
        for scope in incident_ids:
            inserted = conn.execute(
                """
                INSERT INTO usage_detection_events(batch_id,incident_id,correlation,detected_at)
                SELECT batch_id,%s,%s,evaluated_at FROM assessment_runs WHERE batch_id=%s AND rule_version=%s
                ON CONFLICT DO NOTHING RETURNING incident_id
            """,
                (scope, correlation, batch_id, result["rule_version"]),
            ).fetchone()
            if inserted:
                linked_alarms = results[scope].get("alarm_count", 0)
                audit(
                    conn,
                    "usage_assessment",
                    "alarm.correlate",
                    scope,
                    "linked" if linked_alarms else "none",
                    correlation,
                )
                audit(conn, "usage_assessment", "incident.associate", scope, "verified", correlation)
    updated = conn.execute(
        """
        UPDATE usage_stream_jobs SET state=%s,finished_at=clock_timestamp(),worker_correlation=%s
        WHERE batch_id=%s AND state='queued'
        RETURNING origin_correlation
    """,
        (result["status"], correlation, batch_id),
    ).fetchone()
    if updated:
        link(conn, updated["origin_correlation"], batch_id, *incident_ids)
    link(conn, correlation, batch_id, *incident_ids)


def drain_one(conn, correlation=None):
    """Atomically assess one stored intake and advance its queue checkpoint."""
    correlation = correlation or uuid4().hex
    # All intake and assessment paths acquire this lock before queue row locks.
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (data.SEED_LOCK,))
    row = conn.execute("""
        SELECT batch_id FROM usage_stream_jobs WHERE state='queued'
        ORDER BY enqueued_at,batch_id LIMIT 1 FOR UPDATE
    """).fetchone()
    if not row:
        return None
    batch_id = row["batch_id"]
    result = data.run_source(conn, batch_id)
    complete_usage(conn, batch_id, result, correlation)
    audit(conn, "usage_worker", "assessment.run", batch_id, result["status"], correlation)
    return {"batch_id": batch_id, "state": result["status"], "correlation": correlation}


def usage_metrics(conn, now=None):
    now = now or datetime.now(timezone.utc)
    return conn.execute(
        """
        SELECT count(*) FILTER (WHERE state='queued') AS stream_pending,
               count(*) FILTER (WHERE state='completed') AS stream_completed,
               count(*) FILTER (WHERE state='held') AS stream_held,
               coalesce(max(greatest(0,extract(epoch FROM (%s-enqueued_at))))
                      FILTER (WHERE state='queued'),0)::float AS stream_lag_seconds,
               max(extract(epoch FROM (finished_at-enqueued_at)))
                      FILTER (WHERE state='completed')::float AS stream_max_wait_seconds
        FROM usage_stream_jobs
    """,
        (now,),
    ).fetchone()


def observe_usage(conn, boundary, correlation, *, now=None):
    result = usage_metrics(conn, now)
    if result["stream_pending"] or result["stream_completed"] or result["stream_held"]:
        state = "unavailable" if result["stream_lag_seconds"] > 60 else "healthy"
        sample(conn, boundary, "usage_stream", state, correlation, now=now)
    return result


def dependencies(conn):
    rows = conn.execute("SELECT component,last_state,last_observed_at FROM dependency_health").fetchall()
    observed = {row["component"]: row for row in rows}
    return [
        {
            "component": component,
            "last_state": observed.get(component, {}).get("last_state") or "unobserved",
            "last_observed_at": observed.get(component, {}).get("last_observed_at"),
        }
        for component in RULES
    ]


def _price(name, env):
    value = env.get(name)
    if value is None or len(value) > 24:
        return None
    try:
        result = Decimal(value)
    except InvalidOperation:
        return None
    return result if result.is_finite() and 0 <= result <= 100_000 else None


def ai_metrics(attempts, *, env=None):
    env = os.environ if env is None else env
    embeddings = _price("P9_EMBED_USD_PER_MTOK", env)
    luna_in = _price("P9_LUNA_INPUT_USD_PER_MTOK", env)
    luna_out = _price("P9_LUNA_OUTPUT_USD_PER_MTOK", env)
    estimate = Decimal(0)
    priced = 0
    for item in attempts:
        if item["endpoint"] == "embeddings":
            tokens = item["input_tokens"] if item["input_tokens"] is not None else item["total_tokens"]
            if embeddings is None or tokens is None:
                continue
            estimate += embeddings * tokens
        elif item["endpoint"] == "responses":
            if (
                luna_in is None
                or luna_out is None
                or item["input_tokens"] is None
                or item["output_tokens"] is None
            ):
                continue
            estimate += luna_in * item["input_tokens"] + luna_out * item["output_tokens"]
        else:
            continue
        priced += 1
    return {
        "ai_requests": len(attempts),
        "ai_tokens": sum(row["total_tokens"] or 0 for row in attempts),
        "ai_cost_usd": float(estimate / 1_000_000) if priced == len(attempts) else None,
        "ai_priced_attempts": priced,
    }


def http_metrics(current):
    def percentile(values, fraction):
        ordered = sorted(values)
        return ordered[math.ceil(len(ordered) * fraction) - 1] if ordered else None

    errors = sum(entry["status"] >= 500 for entry in current)
    all_times = [entry["duration_ms"] for entry in current]
    explain_times = [entry["duration_ms"] for entry in current if entry["route"] == "/explain"]
    return {
        "requests": len(current),
        "errors": errors,
        "server_error_rate_pct": round(100 * errors / len(current), 2) if current else None,
        "p50_ms": percentile(all_times, 0.5),
        "p95_ms": percentile(all_times, 0.95),
        "copilot_samples": len(explain_times),
        "copilot_p95_ms": percentile(explain_times, 0.95),
    }


def processing_metrics(conn):
    """Keep synthetic event lag, live queue time and monotonic processing time distinct."""
    event = conn.execute("""
        SELECT count(*) AS event_arrival_samples,
               avg(extract(epoch FROM arrival_at - occurred_at))::float AS mean_event_arrival_seconds
        FROM transactions
    """).fetchone()
    detection = conn.execute("""
        WITH first_detection AS (
            SELECT DISTINCT ON (e.incident_id) e.detected_at, j.enqueued_at
            FROM usage_detection_events e
            JOIN usage_stream_jobs j USING (batch_id)
            JOIN assessment_runs r ON r.batch_id=e.batch_id AND r.rule_version='ra-v1'
            WHERE j.state='completed' AND r.processing_ms IS NOT NULL
              AND e.detected_at BETWEEN j.enqueued_at AND j.finished_at
            ORDER BY e.incident_id, e.detected_at, e.batch_id
        )
        SELECT count(*) AS detection_samples,
               avg(extract(epoch FROM detected_at - enqueued_at))::float AS mean_detection_seconds
        FROM first_detection
    """).fetchone()
    processing = conn.execute("""
        SELECT count(*) AS assessment_samples, avg(r.processing_ms) AS mean_assessment_ms
        FROM assessment_runs r JOIN usage_stream_jobs j USING (batch_id)
        WHERE j.state='completed' AND r.processing_ms IS NOT NULL
    """).fetchone()
    return {**event, **detection, **processing}


def workflow_times(conn):
    """Read the current lifecycle of each incident from successful audit entries."""
    rows = conn.execute("""
        SELECT target,action,recorded_at FROM audit_events
        WHERE (action='alarm.correlate' AND result='linked')
           OR (action='incident.associate' AND result='verified')
           OR (action IN ('incident.confirm','incident.recover','incident.reconcile','incident.reopen')
               AND result='ok')
        ORDER BY seq
    """)
    timelines = {}
    for row in rows:
        scope, action, at = row["target"], row["action"], row["recorded_at"]
        if action == "incident.reopen":
            timelines.pop(scope, None)
            continue
        stamps = timelines.setdefault(scope, {})
        if action in ("incident.reconcile", "incident.recover"):
            stamps[action] = at
        else:
            stamps.setdefault(action, at)
    return timelines


def workflow_metrics(incidents, timelines):
    """Count only ordered pairs. A reopened or invalidated case cannot certify past relief."""
    samples = {
        "alarm_to_association": [],
        "association_to_confirm": [],
        "confirm_to_recovery": [],
        "alarm_to_rollback": [],
        "confirm_to_relief": [],
    }

    def record(key, start, end):
        if start is not None and end is not None and end >= start:
            samples[key].append((end - start).total_seconds())

    for incident in incidents:
        stamps = timelines.get(incident["id"], {})
        alarm = stamps.get("alarm.correlate")
        identified = stamps.get("incident.associate")
        confirmed = stamps.get("incident.confirm")
        recovered = stamps.get("incident.recover")
        record("alarm_to_association", alarm, identified)
        record("association_to_confirm", identified, confirmed)
        if incident["recovery_verified"]:
            record("confirm_to_recovery", confirmed, recovered)
            if incident["rollback_done"]:
                record("alarm_to_rollback", alarm, recovered)
        if (
            incident["reconciled"]
            and incident["gross_overcharge_paise"] > 0
            and not incident["outstanding_paise"]
        ):
            record("confirm_to_relief", confirmed, stamps.get("incident.reconcile"))

    totals = {}
    for name, values in samples.items():
        totals[f"{name}_samples"] = len(values)
        totals[f"mean_{name}_seconds"] = fmean(values) if values else None
    return totals


def metrics(conn, attempts):
    incidents = [revenue.summary(conn, i) for i in conn.execute("SELECT * FROM incidents").fetchall()]
    # Recovered revenue requires a late OCS debit with independent forwarding
    # evidence. Credits to customers are reported separately by the ledger.
    recovered = conn.execute("""
        SELECT coalesce(sum(least(a.expected_paise,greatest(0,p.net))),0)::bigint AS total
        FROM finance_scope_transactions f JOIN incidents i ON i.id=f.incident_id
        JOIN evidenced_source_assessment a ON a.id=f.transaction_id
        JOIN LATERAL (
            SELECT min(m.occurred_at) AS at
            FROM mediation_events m WHERE m.transaction_id=a.id
              AND m.status='forwarded' AND m.occurred_at>i.cutoff_at
        ) forwarding ON forwarding.at IS NOT NULL
        JOIN LATERAL (
            SELECT sum(CASE x.kind WHEN 'debit' THEN x.amount_paise
                         WHEN 'credit_reversal' THEN x.amount_paise ELSE -x.amount_paise END) AS net
            FROM ocs_postings x WHERE x.transaction_id=a.id AND x.posted_at>=forwarding.at
        ) p ON p.net>0
        WHERE NOT f.is_control AND a.source_status='missing_forward' AND a.expected_paise IS NOT NULL
    """).fetchone()["total"]
    in_progress = [row for row in incidents if row["status"] != "CLOSED"]
    return {
        "outstanding_paise": sum(row["outstanding_paise"] for row in incidents),
        "at_risk_revenue_paise": sum(row["leakage_paise"] for row in incidents),
        "recovered_revenue_paise": recovered,
        "open_incidents": len(in_progress),
        **conn.execute("SELECT complaint_count FROM ops_complaint_totals").fetchone(),
        **processing_metrics(conn),
        **workflow_metrics(incidents, workflow_times(conn)),
        **usage_metrics(conn),
        **ai_metrics(attempts),
    }
