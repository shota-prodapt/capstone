"""Phase 9 local application entry point."""

import hmac
import logging
import os
import secrets
import time
from collections import deque
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal
from uuid import uuid4

import psycopg
from fastapi import FastAPI, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import data, monitor, revenue
from .copilot import CASE_EVIDENCE_BINDING, Copilot
from .privacy import QUESTION_MAX_LENGTH, PrivacyBoundary, PrivacyViolation
from .security import (
    SAFE_ID,
    RequestError,
    audit,
    authenticate,
    digest,
    fingerprint,
    password_hash,
    require_role,
    safe_note,
    session_user,
    validate_id,
)

COOKIE = "telecom_ra_session"
RESOURCE = Path(__file__).resolve().parent
LOGGER = logging.getLogger("telecom_ra")


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


Note = Annotated[str, Field(min_length=3, max_length=240)]
Identifier = Annotated[str, Field(min_length=1, max_length=80)]


class Login(Payload):
    username: Annotated[str, Field(min_length=1, max_length=30)]
    password: Annotated[str, Field(min_length=1, max_length=150)]


class IncidentAction(Payload):
    action: Literal[
        "confirm", "recover", "reconcile", "close", "reopen", "record_prior_refund", "acknowledge_loss"
    ]
    reason: Note
    transaction_id: Identifier | None = None
    amount_paise: Annotated[int, Field(ge=1, le=500_000)] | None = None


class Proposal(Payload):
    kind: Literal["bulk", "single", "rollback", "reverse"]
    scope_id: Identifier
    reason: Note
    plan: Note
    transaction_id: Identifier | None = None
    prior_id: Identifier | None = None


class Decision(Payload):
    decision: Literal["approve", "reject"]
    hash: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    reason: Note


class Reason(Payload):
    reason: Note


class Execution(Reason):
    batch_size: Annotated[int, Field(ge=1, le=100)] | None = None


class Explain(Payload):
    scope_id: Identifier
    question: Annotated[str, Field(min_length=1, max_length=QUESTION_MAX_LENGTH)]
    session_id: Identifier | None = None


class Search(Payload):
    scope_id: Identifier
    query: Annotated[str, Field(min_length=1, max_length=QUESTION_MAX_LENGTH)]


class Unmask(Payload):
    case_id: Identifier
    purpose: Note


class Import(Payload):
    source: Literal["usage", "recharge", "tariff", "mediation"]
    object_ref: Annotated[str, Field(min_length=1, max_length=120)]
    hash: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    expected_rows: Annotated[int, Field(ge=1, le=100_000)]
    circle: Annotated[str, Field(pattern=r"^C[0-9]{2}$")] | None = None


class Run(Payload):
    batch_id: Annotated[str, Field(min_length=1, max_length=100)]
    rule_version: Literal["ra-v1"]


class TimedCursor(psycopg.Cursor):
    def execute(self, *args, **kwargs):
        with monitor.time_component("postgres"):
            return super().execute(*args, **kwargs)


def create_app(*, boundary=None):
    dsn_file = os.getenv("P9_DATABASE_URL_FILE")
    dsn = Path(dsn_file).read_text().strip() if dsn_file else os.getenv("P9_DATABASE_URL")
    if not dsn:
        raise RuntimeError("P9_DATABASE_URL_FILE or P9_DATABASE_URL required")

    options = conninfo_to_dict(dsn).get("options", "")

    timing_enabled = os.getenv("P9_TIMING") == "1"

    def connect():
        with monitor.time_component("postgres"):
            return psycopg.connect(
                dsn,
                row_factory=dict_row,
                connect_timeout=3,
                cursor_factory=TimedCursor if timing_enabled else psycopg.Cursor,
                options=options + " -c statement_timeout=12000 -c lock_timeout=6000 -c timezone=UTC",
            )

    app = FastAPI(title="Telecom Revenue Assurance Copilot", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
    boundary = boundary or PrivacyBoundary()
    copilot = Copilot.from_env(connect, boundary=boundary)
    app.state.copilot = copilot
    app.state.boundary = boundary
    app.state.connect = connect
    tracer_provider = TracerProvider()
    trace_export = InMemorySpanExporter()
    tracer_provider.add_span_processor(SimpleSpanProcessor(trace_export))
    tracer = tracer_provider.get_tracer("telecom_ra")
    observations = deque(maxlen=2000)
    observe_lock = Lock()
    login_attempts = deque(maxlen=50)
    login_lock = Lock()
    dummy_hash = password_hash(secrets.token_urlsafe(32))
    inbox = Path(os.getenv("P9_INBOX", "private/inbox"))
    token_key_file = os.getenv("P9_TOKEN_KEY_FILE")
    token_key = Path(token_key_file).read_bytes() if token_key_file else None
    secure_cookie = os.getenv("P9_SECURE_COOKIE") == "1"
    app.state.traces = trace_export

    @app.middleware("http")
    async def observe(request, call_next):
        request.state.correlation = uuid4().hex
        request.state.actor = "anonymous"
        start = time.perf_counter()
        with tracer.start_as_current_span(
            "http.request", record_exception=False, set_status_on_exception=False
        ) as span:
            try:
                capture = timing_enabled and request.url.path in {"/search", "/explain", "/imports", "/runs"}
                with monitor.collect_timings(capture) as timings:
                    response = await call_next(request)
                if timings and response.status_code < 400:
                    response.headers["Server-Timing"] = ", ".join(
                        f"{name};dur={duration:.2f}" for name, duration in sorted(timings.items())
                    )
            except Exception as exc:
                boundary.observe(
                    "stderr",
                    {"kind": type(exc).__name__, "correlation": request.state.correlation},
                    allowed_fields=("kind", "correlation"),
                )
                LOGGER.error(
                    "application_error kind=%s correlation=%s", type(exc).__name__, request.state.correlation
                )
                response = error_response(request, 503, "service_unavailable")
            route = getattr(request.scope.get("route"), "path", "unmatched")
            elapsed = round((time.perf_counter() - start) * 1000, 2)
            attrs = {
                "route": route,
                "http.status_code": response.status_code,
                "correlation_id": request.state.correlation,
                "elapsed_ms": elapsed,
            }
            for point in ("trace", "otel"):
                boundary.observe(
                    point, attrs, allowed_fields=("route", "http.status_code", "correlation_id", "elapsed_ms")
                )
            span.set_attributes(attrs)
        if len(trace_export.get_finished_spans()) > 2000:
            trace_export.clear()
        row = {
            "route": route,
            "status": response.status_code,
            "duration_ms": elapsed,
            "correlation": request.state.correlation,
        }
        boundary.observe("metric", row, allowed_fields=("route", "status", "duration_ms", "correlation"))
        with observe_lock:
            observations.append(row)
        if route not in ("/", "/assets"):
            boundary.observe("stdout", row, allowed_fields=("route", "status", "duration_ms", "correlation"))
            LOGGER.info(
                "route=%s status=%d duration_ms=%.2f correlation=%s",
                route,
                response.status_code,
                elapsed,
                request.state.correlation,
            )
        response.headers["X-Correlation-ID"] = request.state.correlation
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self'; script-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    def error_response(request, status, code):
        error = {"code": code, "correlation": request.state.correlation}
        boundary.observe("error", error, allowed_fields=("code", "correlation"))
        return JSONResponse(error, status_code=status)

    @app.exception_handler(PrivacyViolation)
    def privacy_failure(request, _exc):
        with connect() as conn:
            monitor.sample(conn, boundary, "sensitive_data", "unavailable", request.state.correlation)
        return error_response(request, 503, "privacy_boundary_blocked")

    @app.exception_handler(RequestError)
    def request_error(request, exc):
        if exc.status in (401, 403, 404, 409, 422) and request.url.path != "/health":
            try:
                with connect() as conn:
                    route = getattr(request.scope.get("route"), "path", "unmatched")
                    if exc.code in {
                        "subscriber_balance_mismatch",
                        "subscriber_ledger_unresolved",
                        "balance_update_rejected",
                        "subscriber_balance_update_rejected",
                    }:
                        monitor.sample(
                            conn, boundary, "balance_integrity", "unavailable", request.state.correlation
                        )
                    audit(conn, request.state.actor, route, "request", exc.code, request.state.correlation)
            except psycopg.Error:
                return error_response(request, 503, "audit_unavailable")
        return error_response(request, exc.status, exc.code)

    @app.exception_handler(RequestValidationError)
    def validation_error(request, _exc):
        return request_error(request, RequestError(422, "invalid_request"))

    @app.exception_handler(psycopg.Error)
    def database_error(request, _exc):
        return error_response(request, 503, "database_unavailable")

    def user_for(conn, request, *, lock=False):
        user = session_user(conn, request.cookies.get(COOKIE), lock)
        request.state.actor = user["username"]
        return user

    def origin(request):
        given = request.headers.get("origin")
        if given and given != f"{request.url.scheme}://{request.headers.get('host')}":
            raise RequestError(403, "origin_denied")

    def csrf(request, user):
        origin(request)
        value = request.headers.get("x-csrf-token", "")
        if not value or not hmac.compare_digest(value.encode(), user["csrf"].encode()):
            raise RequestError(403, "csrf_required")

    def required_version(request, current):
        supplied = request.headers.get("if-match", "").strip('"')
        if not supplied or not supplied.isascii() or not supplied.isdecimal() or len(supplied) > 10:
            raise RequestError(422, "version_required")
        if int(supplied) != current:
            raise RequestError(409, "version_conflict")

    def visible_result(conn, user, action, result):
        if action != "assessment.run" or revenue.regions(user) is None:
            return result
        allowed = {
            r["id"]
            for r in conn.execute(
                "SELECT id FROM incidents WHERE circle=ANY(%s)", (revenue.regions(user),)
            ).fetchall()
        }
        return {
            **{
                k: result[k]
                for k in ("batch_id", "rule_version", "status", "reason", "replayed")
                if k in result
            },
            "incidents": [i for i in result["incidents"] if i and i["incident_id"] in allowed],
            "detected_clusters": [
                c for c in result.get("detected_clusters", ()) if revenue.in_region(user, c["circle"])
            ],
        }

    def mutate(request, action, body, access, change, *, status=200):
        key = request.headers.get("idempotency-key", "")
        if not SAFE_ID.fullmatch(key):
            raise RequestError(422, "idempotency_key_required")
        route = request.url.path
        fields = body.model_dump()
        req_hash = fingerprint(fields)
        with connect() as conn:
            user = user_for(conn, request, lock=True)
            csrf(request, user)
            scope, state = access(conn, user, fields)
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,917009))",
                (fingerprint([user["username"], route, key]),),
            )
            existing = conn.execute(
                "SELECT fingerprint,response,code FROM action_receipts WHERE username=%s AND route=%s AND key=%s",
                (user["username"], route, key),
            ).fetchone()
            if existing:
                if existing["fingerprint"] != req_hash:
                    raise RequestError(409, "idempotency_key_conflict")
                return JSONResponse(
                    visible_result(conn, user, action, existing["response"]), status_code=existing["code"]
                )
            if action in {"adjustment.execute", "incident.record_prior_refund"}:
                monitor.posting_barrier(conn)
                if monitor.blocked(conn, "balance_integrity"):
                    raise RequestError(409, "posting_suspended")
                if not monitor.balances_ok(conn):
                    raise RequestError(409, "subscriber_balance_mismatch")
            result = jsonable_encoder(change(conn, user, fields, state))
            if action == "assessment.run":
                monitor.complete_usage(conn, fields["batch_id"], result, request.state.correlation)
                monitor.link(
                    conn,
                    request.state.correlation,
                    fields["batch_id"],
                    *(i["incident_id"] for i in result["incidents"] if i),
                )
            elif action == "source.intake":
                monitor.enqueue_usage(conn, result["id"], request.state.correlation)
                monitor.link(conn, request.state.correlation, result["id"])
            elif action.startswith("adjustment.") and isinstance(state, tuple):
                monitor.link(conn, request.state.correlation, state[0]["incident_id"])
            else:
                monitor.link(conn, request.state.correlation, scope)
            audit(conn, user["username"], action, scope, "ok", request.state.correlation)
            if action == "adjustment.execute" and result.get("kind") == "reverse":
                audit(
                    conn,
                    user["username"],
                    "adjustment.reverse",
                    scope,
                    result["status"],
                    request.state.correlation,
                )
            conn.execute(
                "INSERT INTO action_receipts VALUES (%s,%s,%s,%s,%s,%s)",
                (user["username"], route, key, req_hash, Jsonb(result), status),
            )
            return JSONResponse(visible_result(conn, user, action, result), status_code=status)

    @app.get("/", include_in_schema=False)
    def home():
        return FileResponse(RESOURCE / "web/index.html")

    app.mount("/assets", StaticFiles(directory=RESOURCE / "web", check_dir=False), name="assets")

    @app.get("/health")
    def health():
        with connect() as conn:
            ready = bool(conn.execute("SELECT EXISTS (SELECT 1 FROM incidents) AS ready").fetchone()["ready"])
        return JSONResponse(
            {"status": "ready" if ready else "initializing", "ledger": "simulator"},
            status_code=200 if ready else 503,
        )

    # Authentication and session lifecycle
    @app.post("/session")
    def login(request: Request, form: Login):
        origin(request)
        with login_lock:
            now = time.monotonic()
            while login_attempts and now - login_attempts[0] > 30:
                login_attempts.popleft()
            if len(login_attempts) >= 30:
                raise RequestError(429, "login_rate_limited")
            login_attempts.append(now)
        with connect() as conn:
            user = authenticate(conn, form.username, form.password, dummy_hash)
            raw, token = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
            conn.execute("DELETE FROM sessions WHERE expires_at<=now()")
            conn.execute(
                "INSERT INTO sessions VALUES (%s,%s,%s,%s,now()+interval '30 minutes')",
                (digest(raw), user["username"], user["generation"], token),
            )
            audit(conn, user["username"], "login", "session", "ok", request.state.correlation)
        resp = JSONResponse({"username": user["username"], "role": user["role"], "csrf": token})
        resp.set_cookie(COOKIE, raw, max_age=1800, httponly=True, secure=secure_cookie, samesite="strict")
        return resp

    @app.get("/session")
    def whoami(request: Request):
        with connect() as conn:
            user = user_for(conn, request)
            return {key: user[key] for key in ("username", "role", "csrf")}

    @app.delete("/session")
    def logout(request: Request):
        with connect() as conn:
            user = user_for(conn, request)
            csrf(request, user)
            conn.execute("DELETE FROM sessions WHERE digest=%s", (digest(request.cookies[COOKIE]),))
            audit(conn, user["username"], "logout", "session", "ok", request.state.correlation)
        resp = JSONResponse({"status": "signed_out"})
        resp.delete_cookie(COOKIE, httponly=True, secure=secure_cookie, samesite="strict")
        return resp

    # Incidents and assigned customer cases
    def window_count(conn, user, window, circle=None):
        allowed = revenue.regions(user)
        return conn.execute(
            """
            SELECT count(*) n FROM alarms a JOIN incidents i ON i.id=%s
            WHERE a.occurred_at >= i.occurred_at AND a.occurred_at < i.cutoff_at
             AND (%s::text[] IS NULL OR a.circle=ANY(%s::text[]))
             AND (%s::text IS NULL OR a.circle=%s)
        """,
            (window, allowed, allowed, circle, circle),
        ).fetchone()["n"]

    @app.get("/incidents")
    def incident_list(request: Request, circle: str | None = None):
        with connect() as conn:
            user = user_for(conn, request)
            require_role(user, "ra", "ops", "finance")
            regions = revenue.regions(user)
            params = (regions, regions, circle, circle)
            rows = conn.execute(
                """
                SELECT * FROM incidents WHERE (%s::text[] IS NULL OR circle=ANY(%s::text[]))
                    AND (%s::text IS NULL OR circle=%s)
            """,
                params,
            ).fetchall()
            summaries = [revenue.summary(conn, row) for row in rows]
            summaries.sort(
                key=lambda row: (
                    row["recovered"],
                    revenue.RANK.get(row["severity"], 4),
                    -row["outstanding_paise"],
                    row["occurred_at"],
                    row["id"],
                )
            )
            total = window_count(conn, user, "INC-42", circle)
            return {"items": summaries, "alarm_count": total}

    @app.get("/incidents/{scope}")
    def incident_detail(
        request: Request,
        scope: str,
        limit: int = Query(30, ge=1, le=100),
        offset: int = Query(0, ge=0, le=10000),
    ):
        with connect() as conn:
            user = user_for(conn, request)
            require_role(user, "ra", "ops", "finance")
            row = revenue.read_incident(conn, validate_id(scope), user)
            rows = revenue.assessment(conn, scope)
            result = revenue.summary(conn, row, rows)
            visible = [item for item in rows if item["actual_paise"] != item["expected_paise"]]
            basis = visible[0] if visible else {}
            result.update(
                items=visible[offset : offset + limit],
                total=len(visible),
                approved_version=basis.get("approved_version"),
                deployed_version=basis.get("deployed_version"),
                root_candidates=revenue.candidates(conn, scope),
                window_alarm_count=window_count(conn, user, scope),
            )
            return result

    @app.get("/incidents/{scope}/alarms")
    def incident_alarms(
        request: Request,
        scope: str,
        limit: int = Query(120, ge=1, le=200),
        offset: int = Query(0, ge=0, le=10000),
    ):
        with connect() as conn:
            user = user_for(conn, request)
            require_role(user, "ra", "ops", "finance")
            revenue.read_incident(conn, validate_id(scope), user)
            rows = conn.execute(
                "SELECT * FROM correlated_alarms WHERE incident_id=%s ORDER BY occurred_at,id LIMIT %s OFFSET %s",
                (scope, limit, offset),
            ).fetchall()
            return {"items": rows}

    @app.post("/incidents/{scope}/actions")
    def incident_action(request: Request, scope: str, body: IncidentAction):
        def access(conn, user, fields):
            role = {"confirm": "ra", "close": "ra", "reopen": "ra", "acknowledge_loss": "finance"}.get(
                fields["action"], "ops"
            )
            require_role(user, role)
            return scope, revenue.read_incident(conn, validate_id(scope), user, lock=True)

        def change(conn, user, fields, incident):
            required_version(request, incident["version"])
            return revenue.change_incident(conn, incident, user, fields)

        return mutate(request, "incident." + body.action, body, access, change)

    def scoped_case(conn, scope, user):
        require_role(user, "care", "ra", "ops")
        row = conn.execute(
            """
            SELECT b.*,g.can_unmask FROM bill_cases b JOIN case_access g ON g.case_id=b.id
            JOIN finance_scope_transactions f ON f.incident_id=b.incident_id
              AND f.transaction_id=b.transaction_id AND NOT f.is_control
            WHERE b.id=%s AND g.username=%s AND g.active FOR SHARE OF g
        """,
            (scope, user["username"]),
        ).fetchone()
        if not row:
            raise RequestError(404, "scope_not_found")
        revenue.read_incident(conn, row["incident_id"], user)
        return row

    @app.get("/cases/{scope}")
    def case_detail(request: Request, scope: str):
        with connect() as conn:
            user = user_for(conn, request)
            row = scoped_case(conn, validate_id(scope), user)
            incident = revenue.read_incident(conn, row["incident_id"], user)
            selected = next(
                (
                    item
                    for item in revenue.assessment(conn, row["incident_id"])
                    if item["id"] == row["transaction_id"]
                ),
                None,
            )
            if not selected:
                raise RequestError(404, "scope_not_found")
            postings = conn.execute(
                """
                SELECT id,kind,amount_paise,posted_at FROM ocs_postings WHERE transaction_id=%s ORDER BY posted_at,id
            """,
                (row["transaction_id"],),
            ).fetchall()
            recharges = conn.execute(
                """
                SELECT id,channel,amount_paise,posted_at FROM recharges WHERE subscriber_token=%s
                ORDER BY posted_at DESC LIMIT 5
            """,
                (selected["subscriber_token"],),
            ).fetchall()
            audit(conn, user["username"], "case.read", scope, "ok", request.state.correlation)
            monitor.link(conn, request.state.correlation, scope, row["incident_id"])
            return {
                **row,
                **selected,
                "id": scope,
                "transaction_id": row["transaction_id"],
                "title": incident["title"],
                "circle": incident["circle"],
                "plan": incident["plan"],
                "status": incident["status"].upper(),
                "version": incident["version"],
                "postings": postings,
                "recharges": recharges,
            }

    # Proposals, two-person decisions and simulator posting
    @app.get("/adjustments")
    def adjustments(request: Request, limit: int = Query(100, ge=1, le=100)):
        with connect() as conn:
            user = user_for(conn, request)
            require_role(user, "ra", "care", "ops", "finance")
            regions = revenue.regions(user)
            rows = conn.execute(
                """
                SELECT a.* FROM adjustments a JOIN incidents i ON a.incident_id=i.id
                WHERE (%s::text[] IS NULL OR i.circle=ANY(%s::text[]))
                    AND (%s IN ('ops','finance') OR (a.requestor=%s AND
                         (a.kind<>'single' OR EXISTS(SELECT 1 FROM case_access g WHERE g.case_id=a.case_id
                             AND g.username=a.requestor AND g.active))))
                ORDER BY a.created_at DESC LIMIT %s
            """,
                (regions, regions, user["role"], user["username"], limit),
            ).fetchall()
            return {"items": [revenue.as_adjustment(conn, row, True) for row in rows]}

    @app.post("/adjustments")
    def proposal(request: Request, body: Proposal):
        def access(conn, user, fields):
            scope = validate_id(fields["scope_id"])
            require_role(user, "care" if fields["kind"] == "single" else "ra")
            if fields["kind"] == "single":
                case = scoped_case(conn, scope, user)
                if fields.get("transaction_id") != case["transaction_id"]:
                    raise RequestError(404, "scope_not_found")
                scope = case["incident_id"]
            return scope, revenue.read_incident(conn, scope, user, lock=True)

        def change(conn, user, fields, incident):
            required_version(request, incident["version"])
            return revenue.propose(conn, incident, user, fields)

        return mutate(request, "adjustment.propose", body, access, change, status=201)

    def authorized_adjustment(conn, user, identity):
        state = revenue.read_adjustment(conn, revenue.adjustment_id(identity), user, lock=True)
        item = state[0]
        if item["kind"] == "single":
            owner = conn.execute(
                "SELECT * FROM staff WHERE username=%s AND active FOR SHARE", (item["requestor"],)
            ).fetchone()
            if not owner or owner["role"] != "care" or owner["generation"] != item["requestor_generation"]:
                raise RequestError(409, "approval_authority_changed")
            case = scoped_case(conn, item["case_id"], owner)
            if (
                case["incident_id"] != item["incident_id"]
                or not conn.execute(
                    "SELECT 1 FROM adjustment_items WHERE adjustment_id=%s AND transaction_id=%s",
                    (identity, case["transaction_id"]),
                ).fetchone()
            ):
                raise RequestError(409, "case_changed")
        return identity, state

    @app.post("/adjustments/{identity}/decisions")
    def decision(request: Request, identity: str, body: Decision):
        def access(conn, user, _fields):
            require_role(user, "ops", "finance")
            return authorized_adjustment(conn, user, identity)

        def change(conn, user, fields, state):
            row, incident = state
            if row["status"] != "STALE":
                required_version(request, row["version"])
            return revenue.decide(conn, row, incident, user, fields)

        return mutate(request, "adjustment." + body.decision, body, access, change)

    @app.post("/adjustments/{identity}/execute")
    def posting(request: Request, identity: str, body: Execution):
        def access(conn, user, _fields):
            require_role(user, "ops")
            return authorized_adjustment(conn, user, identity)

        def change(conn, user, fields, state):
            row, incident = state
            if row["status"] != "STALE":
                required_version(request, row["version"])
            return revenue.execute(conn, row, incident, user, fields, batch_size=fields.get("batch_size"))

        return mutate(request, "adjustment.execute", body, access, change)

    snapshot_mode = os.getenv("P9_SNAPSHOT_EXPLANATIONS") == "1"

    # Read-only search, explanation and time-limited identity access
    def copilot_scope(conn, scope, user):
        if scope.startswith("BILL-"):
            if not snapshot_mode:
                raise RequestError(404, "scope_not_found")
            from .bill_snapshot import snapshot_scope

            grant = snapshot_scope(conn, scope)
            if (
                not grant
                or grant["owner"] != user["username"]
                or grant["role"] != user["role"]
                or not revenue.in_region(user, grant["circle"])
            ):
                raise RequestError(403, "scope_denied")
            return ("bill_snapshot",)
        role = user["role"]
        if role == "partner":
            if scope != "INC-45":
                raise RequestError(404, "scope_not_found")
            return ("settlement",)
        if role == "security":
            if scope != "INC-46":
                raise RequestError(404, "scope_not_found")
            return ("fraud",)
        if scope.startswith("CASE-"):
            current_case = scoped_case(conn, scope, user)
            catalog_binding = CASE_EVIDENCE_BINDING.get(scope)
            if catalog_binding and catalog_binding != (
                current_case["incident_id"],
                current_case["transaction_id"],
            ):
                # A reused case identifier cannot authorize the previous transaction or its citations.
                raise RequestError(404, "scope_not_found")
        else:
            require_role(user, "ra", "ops", "finance")
            revenue.read_incident(conn, scope, user)
        return ("tariff", "incident", "billing", "settlement")

    def ask(request, scope, query, method):
        scope = validate_id(scope)
        with connect() as conn:
            user = user_for(conn, request)
            csrf(request, user)
            if not SAFE_ID.fullmatch(request.headers.get("idempotency-key", "")):
                raise RequestError(422, "idempotency_key_required")
            sections = copilot_scope(conn, scope, user)
            if sections == ("bill_snapshot",) and method != "explain":
                raise RequestError(403, "scope_denied")
            if monitor.blocked(conn, "sensitive_data"):
                raise RequestError(403, "copilot_suspended")
            if scope.startswith("CASE-"):
                monitor.link(
                    conn, request.state.correlation, scope, scoped_case(conn, scope, user)["incident_id"]
                )
            else:
                monitor.link(conn, request.state.correlation, scope)
            audit(conn, user["username"], "copilot." + method, scope, "started", request.state.correlation)

        def authorized():
            try:
                with connect() as conn:
                    current = user_for(conn, request)
                    return (
                        current["generation"] == user["generation"]
                        and not monitor.blocked(conn, "sensitive_data")
                        and copilot_scope(conn, scope, current) == sections
                    )
            except (RequestError, psycopg.Error):
                return False

        if sections == ("bill_snapshot",):
            from .bill_snapshot import explain_snapshot

            result = explain_snapshot(connect, scope, query, authorized=authorized, boundary=boundary)
        else:
            handler = copilot.search if method == "search" else copilot.explain
            result = handler(scope, query, authorized=authorized, use_sections=sections)
        with connect() as conn:
            current = user_for(conn, request, lock=True)
            if current["generation"] != user["generation"] or copilot_scope(conn, scope, current) != sections:
                raise RequestError(403, "scope_denied")
            if monitor.blocked(conn, "sensitive_data"):
                raise RequestError(403, "copilot_suspended")
            # Serialize multi-component updates before taking any alert or audit locks.
            conn.execute("SELECT pg_advisory_xact_lock(910044)")
            for component, health in sorted(result.get("dependencies", {}).items()):
                monitor.sample(conn, boundary, component, health, request.state.correlation)
            if result["status"] == "answer" and monitor.blocked(conn, "sensitive_data"):
                result = {"status": "hold", "reason": "copilot_suspended", "answer": None, "citations": []}
            audit(
                conn,
                user["username"],
                "copilot." + method,
                scope,
                result["status"],
                request.state.correlation,
            )
        # Keep all denial output to fixed codes without echoed user input.
        return result

    @app.post("/search")
    def search(request: Request, body: Search):
        return ask(request, body.scope_id, body.query, "search")

    @app.post("/explain")
    def explain(request: Request, body: Explain):
        if body.session_id and body.session_id != body.scope_id:
            raise RequestError(403, "conversation_scope_denied")
        return ask(request, body.scope_id, body.question, "explain")

    @app.post("/unmask")
    def unmask(request: Request, body: Unmask):
        with connect() as conn:
            user = user_for(conn, request, lock=True)
            csrf(request, user)
            require_role(user, "care")
            case = scoped_case(conn, validate_id(body.case_id), user)
            if not case["can_unmask"] or body.purpose != "verify_billing_identity":
                raise RequestError(403, "no_vault_permission")
            token = conn.execute(
                "SELECT subscriber_token FROM transactions WHERE id=%s", (case["transaction_id"],)
            ).fetchone()["subscriber_token"]
            # The synthetic vault has one deliberately non-dialable test identity.
            if token != "SUB-00103" or monitor.blocked(conn, "sensitive_data"):
                raise RequestError(403, "no_vault_permission")
            audit(
                conn,
                user["username"],
                "unmask.verify_billing_identity",
                token,
                "ok",
                request.state.correlation,
            )
            monitor.link(conn, request.state.correlation, body.case_id)
            return {"display": "SYN+00000000103", "expires_in": 15}

    @app.post("/imports")
    def import_source(request: Request, body: Import):
        def access(_conn, user, fields):
            require_role(user, "ops")
            return fields["source"], None

        def change(conn, _user, fields, _state):
            try:
                return data.ingest_registered(
                    conn,
                    inbox,
                    fields["object_ref"],
                    fields["source"],
                    fields["hash"],
                    expected_rows=fields["expected_rows"],
                    circle=fields["circle"],
                    token_key=token_key,
                )
            except (OSError, ValueError):
                raise RequestError(422, "source_intake_rejected") from None

        return mutate(request, "source.intake", body, access, change, status=202)

    @app.post("/runs")
    def start_run(request: Request, body: Run):
        def access(_conn, user, _fields):
            require_role(user, "ops", "ra")
            return "assessment", None

        def change(conn, _user, fields, _state):
            try:
                return data.run_source(conn, fields["batch_id"], fields["rule_version"])
            except (LookupError, ValueError):
                raise RequestError(409, "assessment_not_ready") from None

        return mutate(request, "assessment.run", body, access, change, status=202)

    @app.post("/ops/alerts/{identity}/{operation}")
    def alert_action(request: Request, identity: str, operation: Literal["ack", "resolve"], body: Reason):
        resolve = operation == "resolve"

        def access(conn, user, _fields):
            row = conn.execute(
                "SELECT * FROM service_alerts WHERE id=%s FOR UPDATE", (validate_id(identity),)
            ).fetchone()
            if not row:
                raise RequestError(404, "alert_not_found")
            require_role(user, monitor.RULES[row["component"]][2] if resolve else "ops")
            return identity, row

        def change(conn, user, fields, row):
            safe_note(fields["reason"])
            required_version(request, row["version"])
            return monitor.transition(conn, boundary, row, user["username"], resolve)

        return mutate(request, "alert." + operation, body, access, change)

    # Role-scoped measurements, dependency probes and audit trail
    @app.get("/ops")
    def operations(request: Request):
        with connect() as conn:
            user = user_for(conn, request)
            require_role(user, "ops", "finance", "security")
            role = user["role"]
            if role == "ops":
                monitor.observe_usage(conn, boundary, request.state.correlation)
                monitor.retry_notifications(conn, boundary)
                monitor.posting_barrier(conn)
                ok = monitor.balances_ok(conn)
                monitor.sample(
                    conn,
                    boundary,
                    "balance_integrity",
                    "healthy" if ok else "unavailable",
                    request.state.correlation,
                )
            component = {"security": "sensitive_data", "finance": "balance_integrity"}.get(role)
            alerts = conn.execute(
                """
                SELECT a.id,a.component,a.severity,a.status,a.version,a.changed_at,coalesce(h.successes,0) AS successes,
                       d.delivered_at IS NOT NULL AS delivered
                FROM service_alerts a LEFT JOIN dependency_health h USING(component)
                LEFT JOIN alert_delivery d ON d.alert_id=a.id AND d.version=a.version
                WHERE (%s::text IS NULL OR (a.severity='P1' AND a.component=%s))
                ORDER BY a.changed_at DESC
            """,
                (component, component),
            ).fetchall()
            if role != "ops":
                return guarded_ops({"metrics": {}, "audit": [], "alerts": alerts})
            events = conn.execute("""
                SELECT seq,actor,action,target,result,correlation,recorded_at,
                    ARRAY(SELECT flow FROM operation_links l WHERE l.correlation=e.correlation ORDER BY flow) AS flows
                FROM audit_events e ORDER BY seq DESC LIMIT 60
            """).fetchall()
            attempts = conn.execute("""
                SELECT endpoint,outcome,input_tokens,output_tokens,total_tokens FROM copilot_live_attempts
                UNION ALL
                SELECT endpoint,outcome,input_tokens,output_tokens,total_tokens FROM copilot_business_attempts
            """).fetchall()
            extra = monitor.metrics(conn, attempts)
            dependencies = monitor.dependencies(conn)
        with observe_lock:
            current = list(observations)
        return guarded_ops(
            {
                "metrics": {**extra, **monitor.http_metrics(current)},
                "dependencies": dependencies,
                "audit": events,
                "alerts": alerts,
            }
        )

    def guarded_ops(payload):
        boundary.observe(
            "s5", jsonable_encoder(payload), allowed_fields=("metrics", "audit", "alerts", "dependencies")
        )
        return payload

    return app
