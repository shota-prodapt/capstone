# capstone

## Telecom Revenue Assurance Copilot

Phase 9 implements a revenue assurance simulator for a telecom operator. All billing entries, credits and reversals stay in an isolated PostgreSQL database. The application uses synthetic transactions and aggregate distributions from public data. This repository contains the application, synthetic fixtures, local evaluation cases and verification workflow.

### Run on macOS

Use Python 3.12 and a local PostgreSQL 16 installation. Set the PostgreSQL binary directory to the folder containing `pg_ctl`, `initdb` and `postgres`.

```bash
python3.12 -m venv .venv-p9
.venv-p9/bin/python -m pip install -r requirements.lock -r tools/phase9_runtime.txt
export P9_PYTHON="$PWD/.venv-p9/bin/python"
export P9_PG_BIN="/path/to/postgresql-16/bin"
P9_LIVE_BUSINESS=0 P9_LIVE_SMOKE=0 bash tools/phase9_native.sh start
```

Open [the simulator](http://127.0.0.1:8859/). The first launch generates local credentials in `private/native-v7/accounts.json`. Keep this file on the host. Stop the web server with Ctrl+C, then run `bash tools/phase9_native.sh stop` in the same shell. Restarting preserves the demo database. Use an isolated checkout and a fresh database for another full replay.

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
.venv-p9/bin/python -B tools/check_package.py
shasum -a 256 -c eval/rc1.sha256
```

For the Mac suite install the model and Chroma files below. Use Chrome, Node 24 or later, PostgreSQL 16 and an Apple Silicon Mac. Run from the project root.

```bash
"$P9_PYTHON" -B -m tools.phase9_verify doctor
"$P9_PYTHON" -B -m tools.phase9_verify verify
```

The runner creates a new private report, fresh PostgreSQL clusters, a separate vector store and loopback listeners on 55991–55996. It checks package advisories online. Paid generation is opt-in via `verify --cloud` and a server-only API key. The default replay exercises local inference, cloud timeouts, the app without models and the app with only retrieval. The final gate checks the measured ZIP, trial, execution inputs, measurements and test results. Keep private directories on the Mac. Use the Git revision for tests and the ZIP for serving.

To create a persistent evaluation sandbox, run `"$P9_PYTHON" -B -m tools.phase9_verify init-lab`. Set RUN to the printed simulator root. The demo uses a separate database. From the original root run the following small rules-only workload, then stop the sandbox.

```bash
"$P9_PYTHON" -B -m tools.phase9_load --scenario mixed --admin-dsn-file "$RUN/private/native-v7/admin.dsn" --workers 2 --requests 4
bash "$RUN/tools/phase9_native.sh" stop
```

Use `tools.phase9_independent --help` via Python -m for synthetic questions, a separate answer key, optional versioned documents and manual A/B/C measurements. The development smoke compares rules and local AI. Extra documents use a temporary text and embedding index. S5 distinguishes event lag, queue and assessment times, and observed business milestones. Only a measured release origin can establish rollback time from deployment.

### Data and scope

[Aggregate profiles](app/public_aggregate_profile.json) include source versions, license references and checksums. The Milan sample covers two dates. IBM contributes contract and access categories. Bitext contributes intent counts. Only aggregate weights enter the generator. The tariff PDF in `fixtures/` is a synthetic test document. No training handouts, downloaded source datasets, database directories or API credentials are needed in this repository.

### Phase 9 self-checks

Use fresh synthetic databases for the UI, HTTP replay and evaluation. No external seed pack is assumed. The repository contains no customer data or external evaluation service credentials. Approval, posting and recovery use simulators.

- Run `python -m tools.phase9_dataset export private/synthetic-v4 --dsn-file private/native-v7/admin.dsn` and `python -m tools.phase9_dataset verify private/synthetic-v4`. The generated directory stays private. Counts exclude derived postings and alternate representations. Ground truth is isolated under `evaluation-only`.
- To check the read-only source snapshots, set `P9_SNAPSHOT_EXPLANATIONS=1` on a dedicated test app before starting it. Run `python -m tools.phase9_ai_eval --url http://127.0.0.1:8859 --admin-dsn-file private/native-v7/admin.dsn --accounts private/native-v7/accounts.json --output private/answers.json`. Only typed synthetic source material enters the database. The scorer reads the answer keys separately. This is a self-check, with human evaluation pending.
- Process queued usage with `python -m tools.phase9_stream_worker --database-url-file private/native-v7/runtime.dsn`. The worker and HTTP assessment share one durable checkpoint. S5 shows lag, observed costs when rates are available and linked audit records.
- Profile intake discards credentials, identity documents and coordinates. `python -m tools.phase9_protected_intake` accepts restricted synthetic JSON Lines files and a local token key. Subscriber and network keys are pseudonymous. Financial amounts are integer paise. The SQL contracts live in app/schema.sql, app/workflow.sql, app/ops.sql and app/additional_controls.py. They separate raw observations, derived matches, policy/settlement evidence, per-transaction reservations, roles, decisions, simulator entries and delivery checkpoints.

### Optional offline explanations

The command above runs the rules engine. For hybrid retrieval and local generation on an Apple Silicon Mac, use the following commands in its place. Installation requires network access. Check disk space and the model licenses before downloading. Model files are private and excluded from Git.

```bash
"$P9_PYTHON" -B tools/phase9_chroma.py install
"$P9_PYTHON" -B tools/phase9_models.py install
"$P9_PYTHON" -B tools/phase9_models.py verify
"$P9_PYTHON" -B tools/phase9_stack.py --mode local
```

When the previous demo is active, append `--side-by-side` for dedicated Qwen, BGE and Chroma ports 56001 through 56003. By default the launcher starts Chroma on 55963, BGE on 55962, Qwen on 55961 and the simulator on 8859, all on loopback. To run Chroma alone for tests, use `tools/phase9_chroma.py run --port 55963` with the same interpreter. For a missing installation, use `--mode rules`. Stop the launcher with Ctrl+C and stop PostgreSQL as above.

Cloud mode requires explicit authorization and a server-side OPENAI_API_KEY. Use `--mode cloud` only on dedicated synthetic data. Each database allows one request per supported explanation (duplicate charge and deployment change). Failed validation or a provider outage causes a retry through the local model, then a deterministic explanation. Insufficient authority or inconsistent facts block the answer. Models choose grounded wording. The server controls citations, amounts, approvals and posting.

Use `"$P9_PYTHON" -B -m tools.phase9_compare --help` for the same ten probes on independent servers with fresh databases. Supply the cloud target only when paid calls are authorized. CI uses provider contract tests. The staged simulator excludes weights, servers, credentials and grading data. The dependency scan covers Python pins and direct Chroma packages. Review transitive Rust libraries and the separate model runtime before production use.
