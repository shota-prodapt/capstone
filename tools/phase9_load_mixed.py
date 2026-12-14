"""Concurrent authenticated Copilot clients plus paced synthetic usage and reconciliation."""

import re
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from time import monotonic, sleep

import httpx
import psycopg

from app.business_grounding import Q3, Q3_SCOPE
from app.data import FIELDS
from tools.phase9_load import percentiles
from tools.phase9_load_environment import isolated_database, provision_users, server
from tools.phase9_smoke import Trial


@dataclass
class Sample:
    route: str
    elapsed: float
    outcome: str
    stages: dict = field(default_factory=dict)


def server_timings(header):
    entries = {}
    for entry in header.split(","):
        item = re.fullmatch(r"(postgres|llm|bge|chroma);dur=(\d{1,9}(?:\.\d+)?)", entry.strip())
        if item:
            entries[item[1]] = float(item[2])
    return entries


def summary(rows):
    counts = Counter(row.outcome for row in rows)
    errors = len(rows) - counts["ok"]
    return {
        "requests": len(rows),
        "error_count": errors,
        "error_rate_pct": round(100 * errors / len(rows), 2),
        "outcomes": dict(counts),
        **percentiles(row.elapsed for row in rows),
    }


def measured(actor, route, payload, check):
    start = monotonic()
    try:
        reply = actor.send(route, payload)
    except httpx.HTTPError as exc:
        failure = "timeout" if isinstance(exc, httpx.TimeoutException) else "transport_error"
        return Sample(route, (monotonic() - start) * 1000, failure), {}
    elapsed = (monotonic() - start) * 1000
    timing = server_timings(reply.headers.get("Server-Timing", ""))
    if not reply.is_success:
        return Sample(route, elapsed, f"http_{reply.status_code}", timing), {}
    try:
        body = reply.json()
        outcome = "ok" if check(body) else "unexpected_result"
    except (ValueError, KeyError, TypeError, AttributeError):
        body = {}
        outcome = "invalid_reply"
    return Sample(route, elapsed, outcome, timing), body


def copilot(actor, index, count, local, start_line):
    modes = {
        "/search": "hybrid_semantic" if local else "fts",
        "/explain": "local_grounded" if local else "template_fts",
    }
    start_line.wait(timeout=30)
    start = monotonic()
    observations = []
    for offset in range(count):
        if (index + offset) % 2:
            route = "/explain"
            question = {"question": Q3}
        else:
            route = "/search"
            question = {"query": "Which roaming plan was rolled out last week?"}
        expected = modes[route]
        row, _ = measured(
            actor,
            route,
            {"scope_id": Q3_SCOPE, **question},
            lambda reply, mode=expected: (
                reply["status"] == "answer" and reply["mode"] == mode and bool(reply["citations"])
            ),
        )
        observations.append(row)
    return start, monotonic(), observations


def usage_files(admin, inbox, count):
    """Take each supported INC-42 usage fact once so replayed imports never inflate throughput."""
    with psycopg.connect(admin) as conn:
        rows = conn.execute(
            """
            SELECT id,subscriber_token,service,occurred_at,arrival_at,quantity,unit,circle,plan,actual_paise
            FROM transactions WHERE incident_id='INC-42' AND circle='C07' AND id BETWEEN 'T001' AND 'T100'
            ORDER BY id LIMIT %s
        """,
            (count,),
        ).fetchall()
    if len(rows) != count:
        raise ValueError("missing synthetic transaction fixtures")
    imports = []
    for key, token, service, occurred, arrival, qty, unit, circle, plan, actual in rows:
        times = [dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") for dt in (occurred, arrival)]
        line = [key, token, service, *times, str(qty), unit, circle, plan, str(actual), "load-" + key]
        content = (",".join(FIELDS) + "\n" + ",".join(line) + "\n").encode("ascii")
        filename = key + ".csv"
        (inbox / filename).write_bytes(content)
        imports.append(
            {
                "source": "usage",
                "expected_rows": 1,
                "object_ref": filename,
                "hash": sha256(content).hexdigest(),
            }
        )
    return imports


def import_and_run(actor, payload, due):
    delay = max(0, monotonic() - due) * 1000
    intake, batch = measured(
        actor,
        "/imports",
        payload,
        lambda x: x["accepted_rows"] == 1 and not x["replayed"] and x["id"] == "usage:" + payload["hash"],
    )
    if intake.outcome != "ok":
        return delay, [intake]
    run, _ = measured(
        actor,
        "/runs",
        {"batch_id": batch["id"], "rule_version": "ra-v1"},
        lambda x: (
            x["status"] == "completed"
            and not x["replayed"]
            and x["batch_id"] == batch["id"]
            and x["linked_source_facts"] == 1
        ),
    )
    return delay, [intake, run]


def ingest_stage(actor, batches, rate):
    # Submit at a fixed offered rate. Queue delay reveals when workers cannot keep up.
    tasks = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        start = monotonic()
        for index, batch in enumerate(batches):
            due = start + index / rate
            sleep(max(0, due - monotonic()))
            tasks.append(pool.submit(import_and_run, actor, batch, due))
        # Include the last record's full time slot plus any queue drain past the window.
        sleep(max(0, start + len(batches) / rate - monotonic()))
        timings = [task.result() for task in tasks]
    duration = monotonic() - start
    samples = [row for _, rows in timings for row in rows]
    completed = sum(row.route == "/runs" and row.outcome == "ok" for row in samples)
    return {
        "target_records_per_s": rate,
        "offered": len(batches),
        "completed": completed,
        "elapsed_s": round(duration, 4),
        "completed_per_s": round(completed / duration, 2),
        "dispatch_delay": percentiles(delay for delay, _ in timings),
        "routes": group_routes(samples),
        "error_count": len(batches) - completed,
    }


def group_routes(samples):
    return {
        route: summary([s for s in samples if s.route == route])
        for route in sorted({s.route for s in samples})
    }


def monitor(admin, pid, done):
    """Sample the application process and its temporary database only."""
    samples = []
    with psycopg.connect(admin, autocommit=True) as conn:
        while True:
            cpu, rss = subprocess.check_output(["ps", "-p", str(pid), "-o", "%cpu=,rss="], text=True).split()
            active, waiting = conn.execute("""
                SELECT count(*) FILTER(WHERE state='active'), count(*) FILTER(WHERE wait_event_type='Lock')
                FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()
            """).fetchone()
            (pending,) = conn.execute(
                "SELECT count(*) FROM usage_stream_jobs WHERE state='queued'"
            ).fetchone()
            samples.append((float(cpu), int(rss), active, waiting, pending))
            if done.wait(0.25):
                break
    names = ("app_cpu_pct", "app_rss_kib", "db_active", "db_lock_waiters", "queue_depth")
    return {"samples": len(samples), "sampled_max": dict(zip(names, map(max, zip(*samples)), strict=True))}


def benchmark(args, actors, batches, admin, pid):
    workers = args.workers
    barrier = Barrier(workers + 1)
    done = Event()
    with ThreadPoolExecutor(max_workers=workers + 1) as pool:
        resources = pool.submit(monitor, admin, pid, done)
        try:
            clients = [
                pool.submit(copilot, actor, i, len(range(i, args.requests, workers)), args.local, barrier)
                for i, actor in enumerate(actors[1:])
            ]
            barrier.wait(timeout=30)
            ingestion = {
                "steady": ingest_stage(actors[0], batches[: args.batches], args.steady_rate),
                "peak": ingest_stage(actors[0], batches[args.batches :], args.peak_rate),
            }
            runs = [future.result() for future in clients]
        finally:
            done.set()
    rows = [sample for _, _, observations in runs for sample in observations]
    elapsed = max(end for _, end, _ in runs) - min(begin for begin, _, _ in runs)
    components = {}
    for component in ("postgres", "bge", "chroma", "llm"):
        durations = [row.stages[component] for row in rows if component in row.stages]
        if durations:
            components[component] = {"samples": len(durations), **percentiles(durations)}
    errors = sum(stage["error_count"] for stage in ingestion.values())
    copilot_stats = summary(rows)
    return {
        "scenario": "mixed",
        "mode": "local" if args.local else "rules",
        "users": len(clients),
        "workers": workers,
        "requests": len(rows),
        "error_count": errors + copilot_stats["error_count"],
        "copilot": {
            **copilot_stats,
            "throughput_per_s": round(len(rows) / elapsed, 2),
            "all_sessions_overlapped": max(start for start, _, _ in runs) < min(end for _, end, _ in runs),
        },
        "routes": group_routes(rows),
        "ingestion": ingestion,
        "resources": resources.result(),
        "components": components,
        "highest_component_p95": max(components, key=lambda name: components[name]["p95_ms"], default=None),
    }


def run(args):
    with isolated_database(args.admin_dsn_file) as admin, TemporaryDirectory() as directory:
        inbox = Path(directory) / "inbox"
        inbox.mkdir(mode=0o700)
        accounts = provision_users(admin, Path(directory), args.workers)
        batches = usage_files(admin, inbox, 2 * args.batches)
        with server(admin, inbox, args.chroma_url) as (url, pid), ExitStack() as stack:
            actors = []
            # App allows 30 logins per 30 seconds. Respect the limit during warmup.
            for name, password in accounts.items():
                if actors and len(actors) % 30 == 0:
                    sleep(30.1)
                http = stack.enter_context(httpx.Client(base_url=url, timeout=45, trust_env=False))
                actor = Trial(http, name, password)
                if actor.session["username"] != name:
                    raise RuntimeError("unexpected load-test principal")
                actors.append(actor)
            return benchmark(args, actors, batches, admin, pid)
