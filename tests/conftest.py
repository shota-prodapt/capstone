"""Phase 9 tests use disposable schemas and never inherit live model access."""

import json
import os
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from app.bootstrap import initialize
from app.data import install
from app.main import create_app
from tools.phase9_smoke import Trial


@pytest.fixture(autouse=True)
def disable_external_models(monkeypatch):
    for variable in ("OPENAI_API_KEY", "P9_LIVE_BUSINESS", "P9_LIVE_SMOKE", "P9_LOCAL_RAG"):
        monkeypatch.delenv(variable, raising=False)


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    base = os.getenv("P9_TEST_DATABASE_URL")
    if not base:
        pytest.skip("P9_TEST_DATABASE_URL required")
    name = "controls_" + uuid4().hex
    dsn = make_conninfo(base, options=f"-c search_path={name}")
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
        try:
            path = tmp_path / "accounts.json"
            initialize(dsn, path)
            accounts = json.loads(path.read_text())
            monkeypatch.delenv("P9_DATABASE_URL_FILE", raising=False)
            monkeypatch.delenv("P9_CHROMA_URL", raising=False)
            monkeypatch.setenv("P9_DATABASE_URL", dsn)
            monkeypatch.setenv("P9_LIVE_SMOKE", "0")
            app = create_app()

            def login(user):
                return Trial(TestClient(app), user, accounts[user])

            with psycopg.connect(dsn, row_factory=dict_row, autocommit=True) as db:
                yield app, db, login
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))


@pytest.fixture
def pg():
    dsn = os.getenv("P9_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("P9_TEST_DATABASE_URL must name a disposable PostgreSQL test database")
    conn = psycopg.connect(dsn, row_factory=dict_row)
    try:
        name = sql.Identifier("test_phase9_" + uuid4().hex)
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(name))
        conn.execute(sql.SQL("SET LOCAL search_path TO {}").format(name))
        install(conn)
        yield conn
    finally:
        conn.rollback()
        conn.close()
