# capstone

## Telecom Revenue Assurance Copilot

Phase 9 implements a revenue assurance simulator for a telecom operator. All billing entries, credits and reversals stay in an isolated PostgreSQL database. The application uses synthetic transactions and aggregate distributions from public data. This repository contains the application, synthetic fixtures, local evaluation cases and verification workflow.

### Run on macOS

Use Python 3.12 and a local PostgreSQL 16 installation. Set the PostgreSQL binary directory to the folder containing `pg_ctl`, `initdb` and `postgres`.

```bash
python3.12 -m venv .venv312
.venv312/bin/python -m pip install -r requirements.lock 'psycopg[binary]==3.2.9'
export P9_PG_BIN="/path/to/postgresql-16/bin"
P9_LIVE_SMOKE=0 bash tools/phase9_native.sh start
```

Open [the simulator](http://127.0.0.1:8829/). The first launch generates local credentials in `private/native-v4/accounts.json`. Keep this file on the host. Stop the web server with Ctrl+C, then run `bash tools/phase9_native.sh stop` in the same shell. Restarting preserves the demo database. Use an isolated checkout and a fresh database for another full replay.

| Role | Account | First task |
|---|---|---|
| Revenue Assurance | analyst | Inspect INC-42, confirm its cause and propose a rollback. |
| Operations | operator | Review the proposal, execute approved actions and verify recovery. |
| Finance | controller | Provide independent approval and review unresolved revenue loss. |
| Customer Support | agent | Open CASE-43 and ask why the customer was charged twice. |
| Security | security | Review privacy alerts and approve verified recovery. |
| Partner | partner | Access the scoped settlement example through the API. |

For INC-42, review all 100 affected transactions including the one with no alarm. After the two approvals for ₹4,500, apply the simulated late credit of ₹20. Verify that the old approval expires, then approve and post ₹4,480. Reconcile the 100 transactions before closure.

### Verify a change

The [Phase 9 workflow](.github/workflows/phase9.yml) runs with PostgreSQL 16 and an isolated Chroma service. It checks the distribution manifest and frozen evaluation inputs, runs the regression suite, then exercises HTTP integration and dependency failures. Live model calls are disabled. Provider contracts use mock responses. The independent grading material in `eval/` must stay outside the application index.

Three checks run the same gate on copies of the measurements. Each changes just one result and verifies that the gate rejects it without creating a review record. The original results must pass before GitHub Actions can save an aggregate review artifact. This workflow performs no deployment. A successful run does not provide independent human sign-off.

```bash
.venv312/bin/python -B tools/check_package.py
shasum -a 256 -c eval/rc1.sha256
```

For the full macOS test suite, start the local database and a dedicated Chroma instance in a separate environment. Use the pinned Chroma version in `requirements-db.txt` and disable its telemetry. The browser replay requires Node.js 24 and Chrome on macOS.

```bash
export P9_TEST_DATABASE_URL="$(cat private/native-v4/admin.dsn)"
export P9_TEST_CHROMA_URL=http://127.0.0.1:8810
P9_LIVE_SMOKE=0 .venv312/bin/python -B -m pytest -q -p no:cacheprovider
```

### Data and scope

[Aggregate profiles](app/public_aggregate_profile.json) include source versions, license references and checksums. The Milan sample covers two dates. IBM contributes contract and access categories. Bitext contributes intent counts. Only aggregate weights enter the generator. The tariff PDF in `fixtures/` is a synthetic test document. No training handouts, downloaded source datasets, database directories or API credentials are needed in this repository.

### Phase 9 self-checks

Use fresh synthetic databases for the UI, HTTP replay and evaluation. No external seed pack is assumed. The repository contains no customer data or external evaluation service credentials. Approval, posting and recovery use simulators.

- Run `python -m tools.phase9_dataset export private/synthetic-v4 --dsn-file private/native-v4/admin.dsn` and `python -m tools.phase9_dataset verify private/synthetic-v4`. The generated directory stays private. Counts exclude derived postings and alternate representations. Ground truth is isolated under `evaluation-only`.
- To check the read-only source snapshots, set `P9_SNAPSHOT_EXPLANATIONS=1` on a dedicated test app before starting it. Run `python -m tools.phase9_ai_eval --url http://127.0.0.1:8829 --admin-dsn-file private/native-v4/admin.dsn --accounts private/native-v4/accounts.json --output private/answers.json`. Only typed synthetic source material enters the database. The scorer reads the answer keys separately. This is a self-check, with human evaluation pending.
- Process queued usage with `python -m tools.phase9_stream_worker --database-url-file private/native-v4/runtime.dsn`. The worker and HTTP assessment share one durable checkpoint. S5 shows lag, observed costs when rates are available and linked audit records.
- Profile intake discards credentials, identity documents and coordinates. `python -m tools.phase9_protected_intake` accepts restricted synthetic JSON Lines files and a local token key. Subscriber and network keys are pseudonymous. Financial amounts are integer paise. The SQL contracts live in app/schema.sql, app/workflow.sql, app/ops.sql and app/additional_controls.py. They separate raw observations, derived matches, policy/settlement evidence, per-transaction reservations, roles, decisions, simulator entries and delivery checkpoints.
- CI pins the application dependencies separately from the optional vector test service. `python tools/phase9_scan.py` checks tracked files and PyPI advisories for all pins. Full-stack release stays blocked for open advisories. Keep Chroma isolated on loopback for synthetic testing only. The normal app uses local keyword search by default. No deployment or external promotion is part of this workflow.
