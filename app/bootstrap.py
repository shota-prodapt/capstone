"""Initialize a dedicated demo database and write disposable local account secrets."""

import argparse
import json
import os
import secrets
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from .copilot import seed_copilot
from .data import install, seed
from .security import STAFF, password_hash

ROOT = Path(__file__).resolve().parent


def initialize(dsn, accounts_file):
    accounts_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if accounts_file.exists():
        if accounts_file.is_symlink() or accounts_file.stat().st_mode & 0o077:
            raise ValueError("account_file_permissions")
        accounts = json.loads(accounts_file.read_text())
    else:
        accounts = {username: secrets.token_urlsafe(16) for username in STAFF}
        fd = os.open(accounts_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(accounts, handle)
    if set(accounts) != set(STAFF):
        raise ValueError("account_file_contents")
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        install(conn)
        conn.execute((ROOT / "workflow.sql").read_text())
        conn.execute((ROOT / "ops.sql").read_text())
        from .bill_snapshot import install_snapshot

        install_snapshot(conn, None)
        stats = seed(conn)
        conn.execute("""
            INSERT INTO simulator_balances(transaction_id,balance_paise)
            SELECT t.id,(t.opening_paise-a.actual_paise+a.prior_credit_paise)::bigint
            FROM transactions t JOIN source_assessment a ON a.id=t.id WHERE t.incident_id IS NOT NULL
              AND a.actual_paise IS NOT NULL AND t.opening_paise-a.actual_paise+a.prior_credit_paise>=0
            ON CONFLICT DO NOTHING
        """)
        seed_copilot(conn)
        for username, (role, circle) in STAFF.items():
            conn.execute(
                """
                INSERT INTO staff(username,role,circle,password_hash) VALUES (%s,%s,%s,%s)
                ON CONFLICT (username) DO NOTHING
            """,
                (username, role, circle, password_hash(accounts[username])),
            )
        if stats:
            conn.execute("""
                INSERT INTO case_access(case_id,username,can_unmask)
                SELECT id,'agent',id='CASE-43' FROM bill_cases WHERE id IN ('CASE-42','CASE-43','CASE-44')
                ON CONFLICT DO NOTHING
            """)
    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accounts", type=Path, default=Path("private/accounts.json"))
    args = parser.parse_args()
    admin_file = os.getenv("P9_ADMIN_DATABASE_URL_FILE")
    url = Path(admin_file).read_text().strip() if admin_file else os.environ["P9_DATABASE_URL"]
    print(json.dumps(initialize(url, args.accounts), default=str))
