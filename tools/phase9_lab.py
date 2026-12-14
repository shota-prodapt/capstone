"""Diagnose and provision isolated macOS trials from the current simulator ZIP."""

import os
import platform
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from zipfile import ZipFile

from tools.phase9_candidate import verify
from tools.phase9_chroma import verify as verify_chroma
from tools.phase9_models import ASSETS, provision
from tools.phase9_stack import check_ports, loopback, ready, stop

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = ROOT / "private"
RUNTIME = Path("private/native-v7")
CHAT, EMBED, VECTOR = 55991, 55992, 55993
CHROMA = loopback(VECTOR)
PYTHON = [sys.executable, "-B"]


def environment():
    # Allow only explicit simulator controls. No inherited DSN, cloud credential or grading mode.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PG", "P9_", "OPENAI_", "PYTHON"))}
    pg = Path(os.getenv("P9_PG_BIN") or PRIVATE / "pg16/bin").resolve()
    env.update(
        P9_PG_BIN=str(pg),
        P9_PYTHON=sys.executable,
        P9_VALIDATION="1",
        P9_LIVE_SMOKE="0",
        P9_LIVE_BUSINESS="0",
        P9_LOCAL_RAG="0",
        PYTHONDONTWRITEBYTECODE="1",
    )
    return env


def doctor():
    pg = Path(environment()["P9_PG_BIN"])
    if platform.machine() != "arm64" or sys.platform != "darwin" or sys.version_info[:2] != (3, 12):
        raise RuntimeError("Mac verification needs Apple Silicon and Python 3.12")
    if PRIVATE.is_symlink() or PRIVATE.stat().st_mode & 0o077:
        raise RuntimeError("Use an owner-only private directory")
    for name in ("pg_ctl", "postgres", "initdb"):
        if " 16." not in subprocess.check_output([pg / name, "--version"], text=True):
            raise RuntimeError("PostgreSQL 16 required")
    if not os.access("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", os.X_OK):
        raise RuntimeError("Google Chrome is required")
    node = subprocess.check_output(["node", "--version"], text=True).strip()
    if int(node.lstrip("v").split(".")[0]) < 24:
        raise RuntimeError("Use Node 24 or later")
    subprocess.run([*PYTHON, "-m", "pip", "check"], env=environment(), check=True, stdout=subprocess.DEVNULL)
    for asset in ASSETS:
        provision(asset)
    check_ports([CHAT, EMBED, VECTOR, 55994, 55995, 55996])
    return {
        "node": node,
        "postgres": 16,
        "python": platform.python_version(),
        "chroma": verify_chroma(),
        "model_assets": [asset.sha256 for asset in ASSETS],
        "ports": "available",
    }


def unpack(candidate, folder):
    verify(candidate)
    folder.mkdir(mode=0o700)
    (folder / ".phase9-validation").touch(mode=0o600)
    with ZipFile(candidate) as package:
        package.extractall(folder)
    # Copy testing support outside the distribution without replacing any archive members.
    for tree in ("eval", "fixtures", "tools"):
        for src in (ROOT / tree).rglob("*"):
            if src.is_file() and "__pycache__" not in src.parts:
                target = folder / src.relative_to(ROOT)
                if not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, target)


@contextmanager
def process(command, cwd, env, health):
    child = subprocess.Popen(command, cwd=cwd, env=env, stdout=subprocess.DEVNULL)
    try:
        if not ready(child, health):
            raise RuntimeError("Service failed readiness check: " + health)
        yield
    finally:
        stop(child)


def model(role):
    port = CHAT if role == "chat" else EMBED
    return process(
        [*PYTHON, "tools/phase9_models.py", role],
        ROOT,
        {"PATH": os.defpath, "P9_VALIDATION": "1"},
        loopback(port) + "/health",
    )


def vector(folder):
    (folder / "private").mkdir(mode=0o700)
    shutil.copy2(PRIVATE / "chroma", folder / "private/chroma")
    return process(
        [*PYTHON, "tools/phase9_chroma.py", "run", "--port", str(VECTOR)],
        folder,
        {"PATH": os.defpath, "P9_VALIDATION": "1"},
        CHROMA + "/api/v2/heartbeat",
    )


@contextmanager
def application(report, workspace, name, mode, port=55994):
    folder = workspace / name
    unpack(report / "candidate.zip", folder)
    env = environment()
    env.update(P9_PORT=str(port), P9_SNAPSHOT_EXPLANATIONS=str(int(mode == "snapshot")))
    if mode in ("local", "cloud"):
        env.update(P9_LOCAL_RAG="1", P9_CHROMA_URL=CHROMA)
    if mode == "cloud":
        env.update(
            P9_LIVE_BUSINESS="1",
            OPENAI_API_KEY=os.environ["OPENAI_API_KEY"],
            OPENAI_BASE_URL="https://api.openai.com/v1",
        )
    url = loopback(port)
    script = ["bash", "tools/phase9_native.sh"]
    check_ports([port])
    try:
        with process([*script, "start"], folder, env, url + "/health"):
            yield folder, url
    finally:
        subprocess.run(
            [*script, "stop"], env=environment(), cwd=folder, check=True, stdout=subprocess.DEVNULL
        )
        marker = folder / RUNTIME / "socket.path"
        if marker.exists():
            directory = Path(marker.read_text().strip())
            if directory.parent == Path("/private/tmp") and directory.name.startswith("telecom-p9.socket."):
                directory.rmdir()
