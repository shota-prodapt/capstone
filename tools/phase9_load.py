"""Measure the read-only app or run an isolated Copilot and ingestion workload."""

import argparse
import json
import math
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit

import httpx

PATHS = ("/incidents", "/incidents/INC-42", "/incidents/INC-42/alarms?limit=30")


def loopback(value):
    base = urlsplit(value)
    if (
        base.scheme != "http"
        or base.hostname != "127.0.0.1"
        or not base.port
        or base.path not in ("", "/")
        or base.username is not None
        or base.password is not None
        or base.query
        or base.fragment
    ):
        raise argparse.ArgumentTypeError("loopback HTTP URL required")
    return value.rstrip("/")


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=("read", "mixed"), default="read")
    parser.add_argument("--url", type=loopback)
    parser.add_argument("--accounts", type=Path)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--requests", type=int)
    mixed = parser.add_argument_group("mixed workload (run with -m tools.phase9_load)")
    mixed.add_argument("--admin-dsn-file", type=Path)
    mixed.add_argument("--batches", type=int, default=2, help="distinct one-record imports per stage")
    mixed.add_argument("--steady-rate", type=float, default=1, help="offered imports/sec")
    mixed.add_argument("--peak-rate", type=float, default=4, help="offered imports/sec")
    mixed.add_argument("--local", action="store_true")
    mixed.add_argument("--chroma-url", type=loopback)
    args = parser.parse_args(argv)
    if args.requests is None:
        args.requests = max(24, 2 * args.workers)
    if not 1 <= args.workers <= 100 or not args.workers <= args.requests <= 10000:
        parser.error("use up to 100 workers with at least one request per worker")
    if args.scenario == "read":
        if not args.url or not args.accounts or args.admin_dsn_file or args.local or args.chroma_url:
            parser.error("read needs explicit --url and --accounts only")
    else:
        if args.url or args.accounts or not args.admin_dsn_file:
            parser.error("mixed needs --admin-dsn-file and creates its own server and users")
        if args.local != bool(args.chroma_url):
            parser.error("local inference needs both --local and --chroma-url")
        if not 2 <= args.batches <= 50 or not 0.1 <= args.steady_rate < args.peak_rate <= 1000:
            parser.error("require 2 to 50 batches per stage and 0.1 <= steady rate < peak rate <= 1000")
        if args.requests < 2 * args.workers:
            parser.error("each user needs at least one search and one explanation")
    return args


def percentiles(values):
    ordered = sorted(values)
    return {f"p{p}_ms": round(ordered[math.ceil(len(ordered) * p / 100) - 1], 2) for p in (50, 95)}


def read_load(args):
    accounts = json.loads(args.accounts.read_text())
    limits = httpx.Limits(max_connections=args.workers, max_keepalive_connections=args.workers)
    with httpx.Client(base_url=args.url, limits=limits, timeout=15, trust_env=False) as http:
        login = http.post("/session", json={"username": "analyst", "password": accounts["analyst"]})
        if login.status_code != 200:
            raise SystemExit("authentication failed")

        def request(index):
            path = PATHS[index % len(PATHS)]
            start = perf_counter()
            try:
                status = http.get(path).status_code
            except httpx.HTTPError:
                status = 0
            return path, status, (perf_counter() - start) * 1000

        start = perf_counter()
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            rows = list(pool.map(request, range(args.requests)))
        duration = perf_counter() - start

    def summary(fields):
        return {
            "requests": len(fields),
            "error_count": sum(row[1] != 200 for row in fields),
            **percentiles(row[2] for row in fields),
        }

    return {
        **summary(rows),
        "workers": args.workers,
        "throughput_per_s": round(len(rows) / duration, 2),
        "routes": {
            path: summary([row for row in rows if row[0] == path])
            for path in PATHS
            if any(row[0] == path for row in rows)
        },
    }


def main():
    args = arguments()
    if args.scenario == "mixed":
        if not __package__:
            raise SystemExit("run mixed with python -B -m tools.phase9_load")
        from tools.phase9_load_mixed import run

        output = run(args)
    else:
        output = read_load(args)
    print(json.dumps(output, indent=2))
    raise SystemExit(bool(output["error_count"]))


if __name__ == "__main__":
    main()
