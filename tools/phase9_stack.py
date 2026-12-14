"""Serve a private Phase 9 demo on one Mac. Never download models or read dotenv here."""

import argparse
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import httpx

if __package__:
    from .phase9_models import CHAT_PORT, EMBED_PORT
else:
    from phase9_models import CHAT_PORT, EMBED_PORT

ROOT = Path(__file__).resolve().parents[1]
CHROMA_PORT = 55963


def loopback(port):
    return f"http://127.0.0.1:{port}"


def check_ports(ports):
    """Do not silently reuse another local service for billing evidence."""
    if len(set(ports)) != len(ports):
        raise ValueError("Choose a separate application port.")
    for port in ports:
        if not 1024 <= port <= 65535:
            raise ValueError("Use ports in the range 1024 to 65535.")
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                raise RuntimeError(
                    f"Port {port} is occupied. Stop its owner before starting this demo."
                ) from None


def stop(child):
    if child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=15)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def ready(child, url, timeout=90):
    deadline = time.monotonic() + timeout
    with httpx.Client(timeout=1, trust_env=False, follow_redirects=False) as client:
        while child.poll() is None and time.monotonic() < deadline:
            try:
                if client.get(url).status_code == 200 and child.poll() is None:
                    return True
            except httpx.HTTPError:
                pass
            time.sleep(0.25)
    return False


def app_environment(mode, port):
    env = dict(os.environ)
    env.pop("P9_VALIDATION", None)
    for key in ("P9_SNAPSHOT_EXPLANATIONS", "P9_CHROMA_URL", "P9_DATABASE_URL", "P9_DATABASE_URL_FILE"):
        env.pop(key, None)
    env.update(
        P9_PYTHON=sys.executable,
        P9_PORT=str(port),
        P9_LIVE_SMOKE="0",
        P9_LIVE_BUSINESS=str(int(mode == "cloud")),
        P9_LOCAL_RAG=str(int(mode != "rules")),
    )
    if mode == "cloud":
        if not env.get("OPENAI_API_KEY"):
            raise ValueError("Cloud mode requires an authorized server-side API key.")
        env["OPENAI_BASE_URL"] = "https://api.openai.com/v1"
    else:
        env.pop("OPENAI_API_KEY", None)
    if mode != "rules":
        env["P9_CHROMA_URL"] = loopback(CHROMA_PORT)
    return env


def serve(mode, port):
    env = app_environment(mode, port)
    services = (
        []
        if mode == "rules"
        else [
            (
                "Chroma",
                CHROMA_PORT,
                "/api/v2/heartbeat",
                ["tools/phase9_chroma.py", "run", "--port", str(CHROMA_PORT)],
            ),
            ("Encoder", EMBED_PORT, "/health", ["tools/phase9_models.py", "embed"]),
            ("Chat", CHAT_PORT, "/health", ["tools/phase9_models.py", "chat"]),
        ]
    )
    check_ports([port, *(row[1] for row in services)])
    with ExitStack() as stack:
        for name, service_port, path, command in services:
            child = subprocess.Popen(
                [sys.executable, "-B", *command],
                cwd=ROOT,
                env={"PATH": os.defpath},
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            stack.callback(stop, child)
            if not ready(child, loopback(service_port) + path):
                stop(child)
                raise RuntimeError(
                    f"{name} failed startup. Verify the installation or start with --mode rules."
                )
            print(f"{name} ready on loopback port {service_port}", flush=True)
        app = subprocess.Popen(["bash", "tools/phase9_native.sh", "start"], cwd=ROOT, env=env)
        stack.callback(stop, app)
        if not ready(app, loopback(port) + "/health"):
            raise RuntimeError("The local application did not start.")
        print(f"Demo ready at {loopback(port)} ({mode})", flush=True)
        return app.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("local", "cloud", "rules"), default="local")
    parser.add_argument("--port", type=int, default=8859)
    args = parser.parse_args()
    os.umask(0o077)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        return serve(args.mode, args.port)
    except KeyboardInterrupt:
        return 0
    except (ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
