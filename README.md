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

Open [the simulator](http://127.0.0.1:8819/). The first launch generates local credentials in `private/accounts.json`. Keep this file on the host. Stop the web server with Ctrl+C, then run `bash tools/phase9_native.sh stop` in the same shell. Restarting preserves the demo database. Use an isolated checkout and a fresh database for another full replay.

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
export P9_TEST_DATABASE_URL="$(cat private/native-v3/admin.dsn)"
export P9_TEST_CHROMA_URL=http://127.0.0.1:8810
P9_LIVE_SMOKE=0 .venv312/bin/python -B -m pytest -q -p no:cacheprovider
```

### Data and scope

[Aggregate profiles](app/public_aggregate_profile.json) include source versions, license references and checksums. The Milan sample covers two dates. IBM contributes contract and access categories. Bitext contributes intent counts. Only aggregate weights enter the generator. The tariff PDF in `fixtures/` is a synthetic test document. No training handouts, downloaded source datasets, database directories or API credentials are needed in this repository.
