"""Drain the application's durable usage queue using a local PostgreSQL connection."""

import argparse
import json
import os
from pathlib import Path
from time import sleep

from psycopg import connect
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

from app.monitor import drain_one


def work(dsn, *, poll=None):
    options = conninfo_to_dict(dsn)
    host = options.get("host", "")
    if not (host.startswith("/") or host in {"localhost", "127.0.0.1", "::1"}):
        raise ValueError("local_database_required")
    if options.get("hostaddr") not in {None, "", "127.0.0.1", "::1"}:
        raise ValueError("local_database_required")
    counts = {"completed": 0, "held": 0}
    with connect(dsn, row_factory=dict_row, connect_timeout=3) as conn:
        while True:
            with conn.transaction():
                outcome = drain_one(conn)
            if outcome:
                counts[outcome["state"]] += 1
            elif poll is None:
                return counts
            else:
                sleep(poll)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database-url-file",
        type=Path,
        help="Local DSN file. Defaults to P9_DATABASE_URL_FILE or P9_DATABASE_URL.",
    )
    parser.add_argument(
        "--poll", type=float, help="Repeat after this many seconds when idle. Omit to drain and exit."
    )
    args = parser.parse_args()
    if args.poll is not None and not 0.1 <= args.poll <= 60:
        parser.error("--poll must be between 0.1 and 60 seconds")
    path = args.database_url_file or os.getenv("P9_DATABASE_URL_FILE")
    dsn = Path(path).read_text().strip() if path else os.getenv("P9_DATABASE_URL")
    if not dsn:
        parser.error("Set the local database connection")
    try:
        result = work(dsn, poll=args.poll)
    except KeyboardInterrupt:
        return
    except Exception as exc:
        # Avoid echoing DSNs or source record values to operation logs.
        parser.exit(1, f"Usage worker stopped ({type(exc).__name__}). The uncommitted item remains queued.\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
