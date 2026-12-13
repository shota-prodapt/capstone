"""Measure read-only HTTP load on a dedicated Phase 9 app."""

import argparse
import json
import math
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit

import httpx

PATHS = ("/incidents", "/incidents/INC-42", "/incidents/INC-42/alarms?limit=30")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8809")
    parser.add_argument("--accounts", type=Path, default=Path("private/accounts.json"))
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--requests", type=int, default=24)
    args = parser.parse_args()
    base = urlsplit(args.url)
    if base.scheme != "http" or base.hostname != "127.0.0.1" or base.username or base.password:
        parser.error("loopback HTTP URL required")
    if not 1 <= args.workers <= 100 or not args.workers <= args.requests <= 10000:
        parser.error("use up to 100 workers with at least one request per worker")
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
        durations = sorted(row[2] for row in fields)
        return {
            "requests": len(fields),
            "error_count": sum(row[1] != 200 for row in fields),
            "p50_ms": round(durations[math.ceil(len(fields) * 0.50) - 1], 2),
            "p95_ms": round(durations[math.ceil(len(fields) * 0.95) - 1], 2),
        }

    output = {
        **summary(rows),
        "workers": args.workers,
        "throughput_per_s": round(len(rows) / duration, 2),
        "routes": {
            path: summary([row for row in rows if row[0] == path])
            for path in PATHS
            if any(row[0] == path for row in rows)
        },
    }
    print(json.dumps(output, indent=2))
    raise SystemExit(bool(output["error_count"]))


if __name__ == "__main__":
    main()
