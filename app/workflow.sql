CREATE TABLE IF NOT EXISTS staff (
    username text PRIMARY KEY,
    role text NOT NULL CHECK (role IN ('ra','ops','finance','care','security','partner','retail')),
    circle text,
    active boolean NOT NULL DEFAULT true,
    generation integer NOT NULL DEFAULT 1,
    password_hash text NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    digest text PRIMARY KEY,
    username text NOT NULL REFERENCES staff,
    generation integer NOT NULL,
    csrf text NOT NULL,
    expires_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS incident_work (
    incident_id text PRIMARY KEY REFERENCES incidents(id),
    recovered boolean NOT NULL DEFAULT false,
    rollback_done boolean NOT NULL DEFAULT false,
    reconciled boolean NOT NULL DEFAULT false,
    loss_acknowledged boolean NOT NULL DEFAULT false,
    recovery_at timestamptz
);
CREATE TABLE IF NOT EXISTS adjustments (
    id uuid PRIMARY KEY,
    incident_id text NOT NULL REFERENCES incidents(id),
    kind text NOT NULL CHECK (kind IN ('single','bulk','rollback','reverse')),
    requestor text NOT NULL REFERENCES staff,
    requestor_generation integer NOT NULL,
    prior_id uuid REFERENCES adjustments,
    incident_version integer NOT NULL,
    snapshot text NOT NULL,
    reason text NOT NULL,
    plan text NOT NULL,
    amount_paise bigint NOT NULL CHECK (amount_paise >= 0),
    status text NOT NULL CHECK (status IN ('PENDING_OPS','PENDING_FINANCE','APPROVED','POSTED','REJECTED','STALE')),
    version int NOT NULL DEFAULT 1,
    created_at timestamptz NOT NULL DEFAULT current_timestamp
);
CREATE INDEX IF NOT EXISTS adjustments_scope ON adjustments(incident_id, status);
CREATE TABLE IF NOT EXISTS adjustment_items (
    adjustment_id uuid NOT NULL REFERENCES adjustments,
    transaction_id text NOT NULL REFERENCES transactions(id),
    amount_paise bigint NOT NULL CHECK (amount_paise > 0),
    PRIMARY KEY (adjustment_id, transaction_id)
);
CREATE TABLE IF NOT EXISTS decisions (
    adjustment_id uuid NOT NULL REFERENCES adjustments,
    username text NOT NULL REFERENCES staff,
    generation integer NOT NULL,
    role text NOT NULL CHECK (role IN ('ops','finance')),
    decision text NOT NULL CHECK (decision IN ('approve','reject')),
    reason text NOT NULL,
    decided_at timestamptz NOT NULL DEFAULT current_timestamp,
    PRIMARY KEY (adjustment_id, role),
    UNIQUE (adjustment_id, username)
);
CREATE TABLE IF NOT EXISTS simulator_postings (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transaction_id text NOT NULL REFERENCES transactions(id),
    adjustment_id uuid REFERENCES adjustments,
    kind text NOT NULL CHECK (kind IN ('credit','prior_credit','reversal')),
    credit_paise bigint NOT NULL,
    created_at timestamptz NOT NULL DEFAULT current_timestamp,
    UNIQUE (adjustment_id, transaction_id),
    CHECK ((kind = 'prior_credit' AND adjustment_id IS NULL AND credit_paise > 0) OR
           (kind = 'credit' AND adjustment_id IS NOT NULL AND credit_paise > 0) OR
           (kind = 'reversal' AND adjustment_id IS NOT NULL AND credit_paise < 0))
);
CREATE INDEX IF NOT EXISTS simulator_posting_by_transaction ON simulator_postings(transaction_id);
CREATE UNIQUE INDEX IF NOT EXISTS prior_credit_once ON simulator_postings(transaction_id) WHERE kind='prior_credit';
CREATE UNIQUE INDEX IF NOT EXISTS executed_reversal_once ON adjustments(prior_id) WHERE kind='reverse' AND status='POSTED';
CREATE TABLE IF NOT EXISTS action_receipts (
    username text NOT NULL REFERENCES staff,
    route text NOT NULL,
    key text NOT NULL,
    fingerprint text NOT NULL,
    response jsonb NOT NULL,
    code int NOT NULL,
    PRIMARY KEY (username, route, key)
);
CREATE TABLE IF NOT EXISTS audit_events (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    actor text NOT NULL,
    action text NOT NULL,
    target text NOT NULL,
    result text NOT NULL,
    correlation text NOT NULL,
    recorded_at timestamptz NOT NULL,
    previous text NOT NULL,
    digest text UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS service_alerts (
    id text PRIMARY KEY,
    component text NOT NULL,
    severity text NOT NULL,
    status text NOT NULL CHECK (status IN ('OPEN','ACK','RESOLVED')),
    version int NOT NULL DEFAULT 1,
    actor text,
    occurrence_count bigint NOT NULL DEFAULT 1,
    changed_at timestamptz NOT NULL DEFAULT current_timestamp
);
CREATE TABLE IF NOT EXISTS alert_outbox (
    alert_id text NOT NULL REFERENCES service_alerts,
    version int NOT NULL,
    state text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT current_timestamp,
    PRIMARY KEY(alert_id,version)
);
CREATE OR REPLACE FUNCTION deny_event_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'Append-only records cannot be changed';
END;
$$;
DROP TRIGGER IF EXISTS audit_append_only ON audit_events;
CREATE TRIGGER audit_append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON audit_events
FOR EACH STATEMENT EXECUTE FUNCTION deny_event_change();
DROP TRIGGER IF EXISTS postings_append_only ON simulator_postings;
CREATE TRIGGER postings_append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON simulator_postings
FOR EACH STATEMENT EXECUTE FUNCTION deny_event_change();

CREATE TABLE IF NOT EXISTS simulator_releases (
    incident_id text NOT NULL REFERENCES incidents(id),
    incident_version integer NOT NULL,
    adjustment_id uuid UNIQUE NOT NULL REFERENCES adjustments,
    circle text NOT NULL,
    plan text NOT NULL,
    original_version text NOT NULL,
    restored_version text NOT NULL,
    activated_at timestamptz NOT NULL DEFAULT current_timestamp,
    CHECK (original_version <> restored_version),
    PRIMARY KEY (incident_id, incident_version)
);
ALTER TABLE simulator_releases ADD COLUMN IF NOT EXISTS incident_version integer NOT NULL DEFAULT 1;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_constraint
               WHERE conrelid='simulator_releases'::regclass AND contype='p' AND cardinality(conkey)=1) THEN
        ALTER TABLE simulator_releases DROP CONSTRAINT simulator_releases_pkey;
        ALTER TABLE simulator_releases ADD PRIMARY KEY (incident_id, incident_version);
    END IF;
END
$$;
CREATE TABLE IF NOT EXISTS recovery_checks (
    incident_id text NOT NULL REFERENCES incidents(id),
    transaction_id text NOT NULL REFERENCES transactions(id),
    test_scope text NOT NULL CHECK (test_scope IN ('inside','outside','control')),
    expected_paise bigint NOT NULL,
    observed_paise bigint NOT NULL,
    observed_at timestamptz NOT NULL DEFAULT current_timestamp,
    PRIMARY KEY (incident_id, transaction_id)
);

CREATE TABLE IF NOT EXISTS simulator_balances (
    transaction_id text PRIMARY KEY REFERENCES transactions(id),
    balance_paise bigint NOT NULL CHECK (balance_paise >= 0),
    version bigint NOT NULL DEFAULT 1 CHECK(version > 0)
);

ALTER TABLE incident_work ADD COLUMN IF NOT EXISTS recovery_digest text;
ALTER TABLE incident_work ADD COLUMN IF NOT EXISTS reconciliation_digest text;
ALTER TABLE adjustments ADD COLUMN IF NOT EXISTS finance_manifest jsonb;
ALTER TABLE adjustments ADD COLUMN IF NOT EXISTS case_id text REFERENCES bill_cases(id);

CREATE TABLE IF NOT EXISTS subscriber_wallets (
    subscriber_token text PRIMARY KEY REFERENCES subscribers(token),
    balance_paise bigint NOT NULL CHECK (balance_paise >= 0),
    version bigint NOT NULL DEFAULT 1 CHECK(version > 0)
);

CREATE TABLE IF NOT EXISTS finance_recovery_evidence (
    incident_id text NOT NULL REFERENCES incidents(id),
    incident_version integer NOT NULL,
    checks jsonb NOT NULL,
    source_digest text NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT current_timestamp,
    PRIMARY KEY (incident_id, incident_version)
);

CREATE TABLE IF NOT EXISTS finance_replay_postings (
    incident_id text NOT NULL REFERENCES incidents(id),
    incident_version integer NOT NULL,
    transaction_id text NOT NULL REFERENCES transactions(id),
    lane text NOT NULL CHECK (lane IN ('single_debit','mediation_forward')),
    amount_paise bigint NOT NULL CHECK (amount_paise > 0),
    PRIMARY KEY (incident_id, incident_version, transaction_id, lane)
);

CREATE TABLE IF NOT EXISTS finance_loss_decisions (
    incident_id text NOT NULL REFERENCES incidents(id),
    incident_version integer NOT NULL,
    approver text NOT NULL REFERENCES staff(username),
    reason text NOT NULL,
    source_digest text NOT NULL,
    losses jsonb NOT NULL,
    PRIMARY KEY (incident_id, incident_version)
);
