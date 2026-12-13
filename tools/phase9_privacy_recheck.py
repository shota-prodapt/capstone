"""Recheck the synthetic local privacy sinks and submit one internal recovery sample."""

import argparse
import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from app import monitor
from app.bootstrap import initialize
from app.copilot import (
    DEPLOYMENT,
    EMBEDDING,
    LIVE_QUESTION,
    LUNA,
    TARIFF,
    Chroma,
    OpenAILive,
    _chunk_id,
    local_embedding,
)
from app.privacy import PrivacyBoundary
from tools.phase9_fault_smoke import capture_local_sinks, capture_native_vectors
from tools.sinks import markers

COMPONENT = "sensitive_data"
IDENTITY = "OPS-PRIVACY"


class ProbeFailure(ValueError):
    pass


def _require(valid, code):
    if not valid:
        raise ProbeFailure(code)


def _state(conn, *, lock=False):
    tail = " FOR UPDATE" if lock else ""
    # Same lock order as monitor.sample.
    health = conn.execute(
        """
        SELECT failures,successes,checked_at FROM dependency_health WHERE component=%s
    """
        + tail,
        (COMPONENT,),
    ).fetchone()
    alert = conn.execute(
        """
        SELECT version,status,actor FROM service_alerts WHERE id=%s AND component=%s
    """
        + tail,
        (IDENTITY, COMPONENT),
    ).fetchone()
    if not alert or alert["status"] not in ("OPEN", "ACK"):
        return None
    return alert, health


def recheck(connect, run_checks, *, now=None):
    """Record checks server-side after checking alert version and health for concurrent changes."""
    with connect() as conn:
        before = _state(conn)
    if before is None:
        return {"verdict": "no_active_alert", "applied": False}
    evidence = None
    health = "unavailable"
    try:
        evidence = run_checks()
        health = "healthy"
    except Exception:
        # Verification failure resets the active streak without exposing exception messages or bodies.
        pass
    with connect() as conn:
        after = _state(conn, lock=True)
        if after is None:
            return {"verdict": "alert_no_longer_active", "applied": False}
        if health == "healthy" and after != before:
            return {"verdict": "alert_changed_during_probe", "applied": False}
        monitor.sample(conn, PrivacyBoundary(), COMPONENT, health, now=now)
        current = _state(conn)
    return {
        "verdict": "passed" if health == "healthy" else "failed",
        "applied": current != after,
        "successes": (current[1] or {}).get("successes", 0),
        "checks": evidence,
    }


def _approved_native_dsn(path):
    info = path.lstat()
    _require(
        stat.S_ISREG(info.st_mode) and info.st_mode & 0o077 == 0 and info.st_uid == os.getuid(),
        "private_dsn_required",
    )
    allowed = {"host", "port", "user", "dbname"}
    fields = conninfo_to_dict(path.read_text().strip())
    _require(
        set(fields) <= allowed
        and fields.get("port") == "55439"
        and fields.get("user") == "p9admin"
        and fields.get("dbname") == "telecom_p9",
        "dedicated_native_dsn_required",
    )
    host = Path(fields.get("host", ""))
    _require(
        host.parent == Path("/private/tmp") and host.name.startswith("telecom-p9.socket."),
        "dedicated_native_socket_required",
    )
    directory = host.lstat()
    _require(
        stat.S_ISDIR(directory.st_mode)
        and directory.st_mode & 0o077 == 0
        and directory.st_uid == os.getuid(),
        "private_socket_required",
    )
    # Use explicit connection fields to avoid unrelated libpq environment settings.
    return make_conninfo(
        host=str(host),
        port="55439",
        user="p9admin",
        dbname="telecom_p9",
        connect_timeout=3,
        sslmode="disable",
    )


@contextmanager
def _isolated_schema(dsn):
    schema = "privacy_recheck_" + uuid4().hex
    scoped_dsn = make_conninfo(dsn, options=f"-c search_path={schema}")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            with TemporaryDirectory(prefix="phase9-recheck-") as folder:
                path = Path(folder) / "accounts.json"
                initialize(scoped_dsn, path)
                yield scoped_dsn, json.loads(path.read_text())
        finally:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def _probe_mock_provider(dsn, markers_by_point):
    boundary = PrivacyBoundary(canaries=tuple(markers_by_point.values()))
    calls = []

    def request_handler(request):
        _require(request.url.host == "api.openai.com", "mock_endpoint")
        body = json.loads(request.content)
        calls.append(request.url.path)
        if request.url.path == "/v1/embeddings":
            _require(
                body == {"model": EMBEDDING, "input": [TARIFF.excerpt, DEPLOYMENT.excerpt, LIVE_QUESTION]},
                "mock_embed_contract",
            )
            return httpx.Response(
                200,
                json={
                    "model": EMBEDDING,
                    "data": [{"index": index, "embedding": [0.05] * 1536} for index in range(3)],
                    "usage": {"total_tokens": 9},
                },
            )
        _require(
            request.url.path == "/v1/responses"
            and body.get("model") == LUNA
            and body.get("store") is False
            and body.get("max_output_tokens") == 256,
            "mock_luna_contract",
        )
        content = {
            "status": "answer",
            "fact_id": "approved_tariff",
            "citation": TARIFF.citation,
        }
        return httpx.Response(
            200,
            json={
                "model": LUNA,
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": json.dumps(content)}],
                    }
                ],
                "usage": {"total_tokens": 12},
            },
        )

    mock = OpenAILive(
        lambda: psycopg.connect(dsn),
        "local-mock-placeholder",
        transport=httpx.MockTransport(request_handler),
        boundary=boundary,
    )
    _require(mock.embed([TARIFF.excerpt, DEPLOYMENT.excerpt, LIVE_QUESTION]) is not None, "mock_embed")
    _require(mock.explain_tariff(), "mock_luna")
    saw = boundary.snapshot()
    points = ("tool_result", "final_prompt", "raw_response", "embed_chunk", "embed_query", "embed_response")
    _require(
        calls == ["/v1/embeddings", "/v1/responses"]
        and not saw["blocked"]
        and all(saw["observed"].get(point) == 1 for point in points),
        "mock_boundary_observation",
    )
    return saw


def _probe_vector_scope(url):
    boundary = PrivacyBoundary()
    chroma = Chroma(url, boundary=boundary)
    text = TARIFF.title + " " + TARIFF.excerpt
    vector = local_embedding(text)
    first = _chunk_id("INC-42", TARIFF)
    other = _chunk_id("CASE-42", TARIFF)
    _require(first != other, "vector_scope_fixture")
    # Idempotently use only the two approved synthetic vectors in the local index.
    for key in (other, first):
        ids, found = chroma.rank([(key, TARIFF.version, vector)], vector)
        _require(found and ids == [key], "vector_scope_filter")
    result = boundary.snapshot()
    for point in ("reindex", "vector_read", "vector_write", "vector_query", "vector_result"):
        _require(result["observed"].get(point) == 2, "vector_scope_observation")
    _require(not result["blocked"], "vector_scope_boundary")
    return result


def probe_suite(dsn, chroma_url):
    """Run local checks isolated from the target P1 alert, returning counts only."""
    _require(__debug__, "assertions_required")
    Chroma(chroma_url)
    seeds = markers()
    with _isolated_schema(dsn) as (probe_dsn, accounts):
        with patch.dict(os.environ, {"P9_DATABASE_URL": probe_dsn, "P9_LIVE_SMOKE": "0"}):
            os.environ.pop("P9_DATABASE_URL_FILE", None)
            os.environ.pop("P9_TOKEN_KEY_FILE", None)
            mock_provider = _probe_mock_provider(probe_dsn, seeds)
            values = tuple(seeds.values())
            _, telemetry = capture_local_sinks(accounts, PrivacyBoundary(canaries=values), values)
            native_vectors = capture_native_vectors(accounts, chroma_url)
            scoped_vectors = _probe_vector_scope(chroma_url)
    return {
        "mock_provider": mock_provider,
        "native_chroma": native_vectors,
        "native_chroma_scoped_ids": scoped_vectors,
        "local_telemetry_and_notifications": telemetry,
        "external_provider_requests": 0,
        "live_external_notifications": 0,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--admin-dsn-file", type=Path, required=True)
    parser.add_argument("--chroma-url", required=True, help="Dedicated local Chroma HTTP URL")
    args = parser.parse_args()
    try:
        with patch.dict(os.environ):
            for key in tuple(os.environ):
                if key.startswith("PG"):
                    os.environ.pop(key)
            dsn = _approved_native_dsn(args.admin_dsn_file)
            result = recheck(
                lambda: psycopg.connect(dsn, row_factory=dict_row),
                lambda: probe_suite(dsn, args.chroma_url),
            )
    except Exception:
        result = {"verdict": "probe_unavailable", "applied": False}
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return 0 if result["verdict"] in {"passed", "no_active_alert"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
