"""Local operations controls. No outbound notification service or paid probe."""
from datetime import datetime, timezone, timedelta
from uuid import uuid4

from . import revenue
from .finance import wallet_projections
from .security import RequestError, audit, verify_audit, digest

# ID, failures to open, accountable role
RULES = {
    "llm": ("OPS-LUNA", 3, "ops"),
    "vector_search": ("OPS-CHROMA", 1, "ops"),
    "balance_integrity": ("OPS-BALANCE", 1, "finance"),
    "sensitive_data": ("OPS-PRIVACY", 1, "security"),
}
COLUMNS = "id,component,severity,status,version,changed_at"


def link(conn, correlation, *scopes):
    for scope in set(scopes) - {None}:
        conn.execute("INSERT INTO operation_links VALUES (%s,%s) ON CONFLICT DO NOTHING",
                     (correlation, digest("flow/" + scope)[:24]))


def deliver(conn, payload):
    conn.execute("""
        INSERT INTO alert_delivery(alert_id,version,state,recipient)
        VALUES (%(alert_id)s,%(version)s,%(state)s,%(recipient)s) ON CONFLICT DO NOTHING
    """, payload)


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
        for point in (("notification",) if initial else ("retry", "notification")):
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
    conn.execute("INSERT INTO alert_outbox(alert_id,version,state) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                 (row["id"], row["version"], row["status"]))
    retry_notifications(conn, boundary, initial=True)


def sample(conn, boundary, component, state, correlation=None, *, now=None):
    """Only server-side probes call this function. Ignore unattempted and budget-limited calls."""
    if component not in RULES or state not in {"unavailable", "healthy"}:
        return
    identity, threshold, owner = RULES[component]
    now = now or datetime.now(timezone.utc)
    correlation = correlation or uuid4().hex
    conn.execute("INSERT INTO dependency_health(component) VALUES (%s) ON CONFLICT DO NOTHING", (component,))
    health = conn.execute("SELECT * FROM dependency_health WHERE component=%s FOR UPDATE", (component,)).fetchone()
    alert = conn.execute("SELECT * FROM service_alerts WHERE id=%s FOR UPDATE", (identity,)).fetchone()
    active = alert and alert["status"] != "RESOLVED"
    if state == "unavailable":
        failures = health["failures"] + 1
        conn.execute("UPDATE dependency_health SET failures=%s,successes=0,checked_at=NULL WHERE component=%s",
                     (failures, component))
        if failures < threshold and not active:
            return
        row = conn.execute("""
            INSERT INTO service_alerts(id,component,severity,status) VALUES (%s,%s,%s,'OPEN')
            ON CONFLICT (id) DO UPDATE SET occurrence_count=service_alerts.occurrence_count+1,
              status=CASE WHEN service_alerts.status='RESOLVED' THEN 'OPEN' ELSE service_alerts.status END,
              actor=CASE WHEN service_alerts.status='RESOLVED' THEN NULL ELSE service_alerts.actor END,
              version=service_alerts.version+%s,changed_at=now() RETURNING *
        """, (identity, component, "P2" if owner == "ops" else "P1", int(not active or bool(health["successes"])))).fetchone()
        if active:
            if row["version"] != alert["version"]:
                enqueue(conn, boundary, row)
            audit(conn, "monitor", "alert.repeat", identity, "reset", correlation)
            return
    else:
        conn.execute("UPDATE dependency_health SET failures=0 WHERE component=%s", (component,))
        if not active or health["successes"] >= 3 or (
                health["checked_at"] and now - health["checked_at"] < timedelta(seconds=30)):
            return
        count = health["successes"] + 1
        conn.execute("UPDATE dependency_health SET successes=%s,checked_at=%s WHERE component=%s", (count, now, component))
        audit(conn, "monitor", "alert.probe", identity, f"pass_{count}", correlation)
        if count < 3 or owner != "ops":
            return
        row = conn.execute("""
            UPDATE service_alerts SET status='RESOLVED',version=version+1,changed_at=now()
            WHERE id=%s RETURNING *
        """, (identity,)).fetchone()
    audit(conn, "monitor", "alert.transition", identity, row["status"], correlation)
    enqueue(conn, boundary, row)


def blocked(conn, component):
    return bool(conn.execute("SELECT 1 FROM service_alerts WHERE component=%s AND status<>'RESOLVED'",
                             (component,)).fetchone())


def transition(conn, boundary, row, actor, resolve):
    if resolve:
        if row["severity"] != "P1" or row["status"] != "ACK" or row["actor"] == actor:
            raise RequestError(409, "review_required")
        if not conn.execute("SELECT 1 FROM dependency_health WHERE component=%s AND successes=3",
                            (row["component"],)).fetchone():
            raise RequestError(409, "recovery_checks_required")
    elif row["status"] != "OPEN":
        raise RequestError(409, "invalid_transition")
    revised = conn.execute(f"""
        UPDATE service_alerts SET status=%s, version=version+1,actor=%s,changed_at=now() WHERE id=%s
        RETURNING {COLUMNS}
    """, ("RESOLVED" if resolve else "ACK", actor, row["id"])).fetchone()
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
        if not rows or any(r["balance_paise"] is None or r["balance_paise"] != r["simulator_balance_paise"] for r in rows):
            return False
    return True
