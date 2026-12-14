"""Ephemeral native database and loopback server for the mixed workload."""

import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from app.bootstrap import initialize
from app.provision import grant_runtime
from app.security import password_hash


def native_options(path):
    """Restrict admin access to the private v7 Unix socket used for disposable databases."""
    path = path.absolute()
    if (
        len(path.parents) < 3
        or not (path.parents[2] / ".phase9-validation").is_file()
        or (path.parents[2] / ".phase9-validation").is_symlink()
        or path.parts[-3:] != ("private", "native-v7", "admin.dsn")
        or path.resolve() != path
        or not stat.S_ISREG(path.lstat().st_mode)
        or path.stat().st_mode & 0o077
    ):
        raise ValueError("private v7 admin file required")
    options = conninfo_to_dict(path.read_text().strip())
    directory = Path(options.get("host", ""))
    if (
        set(options) != {"host", "port", "user", "dbname"}
        or options["user"] != "p9admin"
        or options["dbname"] != "telecom_p9"
        or options["port"] != "55439"
        or not re.fullmatch(r"/private/tmp/telecom-p9\.socket\.[A-Za-z0-9]{8}", str(directory))
        or directory.resolve() != directory
        or not directory.is_dir()
        or directory.stat().st_uid != os.getuid()
        or directory.stat().st_mode & 0o077
        or any(os.getenv(k) for k in ("PGHOSTADDR", "PGSERVICE", "PGOPTIONS"))
        or path.with_name("socket.path").read_text().strip() != str(directory)
    ):
        raise ValueError("dedicated Phase 9 native cluster required")
    return options


@contextmanager
def isolated_database(path):
    options = native_options(path)
    name = "p9_load_" + uuid4().hex
    identifier = sql.Identifier(name)
    # The only lifecycle operations target the database this call creates.
    with psycopg.connect(**{**options, "dbname": "postgres"}, autocommit=True, connect_timeout=3) as control:
        control.execute(sql.SQL("CREATE DATABASE {}").format(identifier))
        try:
            yield make_conninfo(**{**options, "dbname": name})
        finally:
            control.execute(sql.SQL("DROP DATABASE {}").format(identifier))


def provision_users(admin, folder, workers):
    accounts = folder / "accounts.json"
    initialize(admin, accounts)
    passwords = {f"probe_{index:03}": secrets.token_urlsafe(20) for index in range(workers)}
    with psycopg.connect(admin) as conn:
        grant_runtime(conn)
        with conn.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO staff(username,role,circle,password_hash) VALUES (%s,'ra','C07',%s)",
                [(user, password_hash(password)) for user, password in passwords.items()],
            )
    return {"operator": json.loads(accounts.read_text())["operator"], **passwords}


def server_environment(admin, inbox, chroma):
    env = {
        "PATH": os.defpath,
        "P9_DATABASE_URL": make_conninfo(admin, user="telecom_app"),
        "P9_INBOX": str(inbox),
        "P9_LIVE_BUSINESS": "0",
        "P9_LIVE_SMOKE": "0",
        "P9_LOCAL_RAG": str(int(bool(chroma))),
        "P9_TIMING": "1",
        "P9_VALIDATION": os.getenv("P9_VALIDATION", "0"),
    }
    if chroma:
        env["P9_CHROMA_URL"] = chroma
    return env


@contextmanager
def server(admin, inbox, chroma):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        fd = listener.fileno()
        command = [sys.executable, "-B", "-m", "tools.phase9_load_environment", str(fd)]
        with subprocess.Popen(command, env=server_environment(admin, inbox, chroma), pass_fds=(fd,)) as child:
            try:
                deadline = monotonic() + 30
                with httpx.Client(base_url=url, timeout=1, trust_env=False) as probe:
                    while child.poll() is None and monotonic() < deadline:
                        try:
                            if probe.get("/health").status_code == 200:
                                break
                        except httpx.HTTPError:
                            pass
                        sleep(0.1)
                    else:
                        raise RuntimeError("isolated load app failed startup")
                yield url, child.pid
            finally:
                child.terminate()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


if __name__ == "__main__":
    import uvicorn

    with socket.socket(fileno=int(sys.argv[1])) as bound:
        if bound.getsockname()[0] != "127.0.0.1":
            raise SystemExit("expected private loopback listener")
        config = uvicorn.Config("app.main:create_app", factory=True, access_log=False, log_level="warning")
        uvicorn.Server(config).run(sockets=[bound])
