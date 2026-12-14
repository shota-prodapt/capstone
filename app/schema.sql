CREATE TABLE IF NOT EXISTS source_batches (
    id text PRIMARY KEY,
    source text NOT NULL,
    sha256 text NOT NULL CHECK (length(sha256) = 64),
    source_version text NOT NULL,
    expected_rows integer NOT NULL CHECK (expected_rows >= 0),
    accepted_rows integer NOT NULL CHECK (accepted_rows >= 0),
    duplicate_rows integer NOT NULL DEFAULT 0 CHECK (duplicate_rows >= 0),
    quarantined_rows integer NOT NULL DEFAULT 0 CHECK (quarantined_rows >= 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source, sha256),
    CHECK (expected_rows = accepted_rows + duplicate_rows + quarantined_rows)
);

CREATE TABLE IF NOT EXISTS incidents (
    id text PRIMARY KEY,
    title text NOT NULL,
    circle text NOT NULL,
    plan text NOT NULL,
    cause text NOT NULL,
    severity text NOT NULL CHECK (severity IN ('critical','high','medium','low')),
    status text NOT NULL DEFAULT 'investigating',
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    occurred_at timestamptz NOT NULL,
    cutoff_at timestamptz NOT NULL CHECK (cutoff_at >= occurred_at)
);

CREATE TABLE IF NOT EXISTS subscribers (
    token text PRIMARY KEY,
    circle text NOT NULL,
    contract_plan text NOT NULL,
    batch_id text NOT NULL REFERENCES source_batches(id)
);

ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS contract_cadence text
    CHECK (contract_cadence IN ('monthly','annual','biennial'));
ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS access_profile text
    CHECK (access_profile IN ('dsl','fiber','no_internet'));

CREATE TABLE IF NOT EXISTS tariffs (
    plan text NOT NULL,
    circle text NOT NULL,
    approved_version text NOT NULL,
    paise_per_unit bigint NOT NULL CHECK (paise_per_unit >= 0),
    unit text NOT NULL,
    valid_from timestamptz NOT NULL,
    valid_to timestamptz NOT NULL CHECK (valid_to > valid_from),
    source_ref text NOT NULL,
    PRIMARY KEY (plan, circle, approved_version)
);

CREATE TABLE IF NOT EXISTS deployments (
    id text PRIMARY KEY,
    circle text NOT NULL,
    plan text NOT NULL,
    version text NOT NULL,
    paise_per_unit bigint NOT NULL CHECK (paise_per_unit >= 0),
    activated_at timestamptz NOT NULL,
    source_ref text NOT NULL
);

CREATE TABLE IF NOT EXISTS transactions (
    id text PRIMARY KEY,
    incident_id text REFERENCES incidents(id),
    subscriber_token text NOT NULL REFERENCES subscribers(token),
    circle text NOT NULL,
    plan text NOT NULL,
    occurred_at timestamptz NOT NULL,
    arrival_at timestamptz NOT NULL CHECK (arrival_at >= occurred_at),
    service text NOT NULL,
    quantity integer NOT NULL CHECK (quantity > 0),
    unit text NOT NULL,
    approved_version text NOT NULL,
    deployed_version text NOT NULL,
    expected_paise bigint NOT NULL CHECK (expected_paise >= 0),
    actual_paise bigint NOT NULL CHECK (actual_paise >= 0),
    initial_credit_paise bigint NOT NULL DEFAULT 0 CHECK (initial_credit_paise >= 0),
    opening_paise bigint NOT NULL DEFAULT 0 CHECK (opening_paise >= 0),
    source_status text NOT NULL DEFAULT 'posted',
    batch_id text REFERENCES source_batches(id),
    CHECK (initial_credit_paise <= actual_paise)
);
CREATE INDEX IF NOT EXISTS transactions_incident_idx ON transactions (incident_id, id);
CREATE INDEX IF NOT EXISTS transactions_scope_idx ON transactions (circle, plan, occurred_at);
CREATE INDEX IF NOT EXISTS transactions_subscriber_idx ON transactions (subscriber_token, occurred_at);

CREATE TABLE IF NOT EXISTS ocs_postings (
    id text PRIMARY KEY,
    transaction_id text NOT NULL REFERENCES transactions(id),
    kind text NOT NULL CHECK (kind IN ('debit','cancel','credit','credit_reversal')),
    amount_paise bigint NOT NULL CHECK (amount_paise > 0),
    posted_at timestamptz NOT NULL
);
ALTER TABLE ocs_postings ADD COLUMN IF NOT EXISTS provenance text NOT NULL DEFAULT 'source'
    CHECK (provenance IN ('source','simulation_completion'));
CREATE INDEX IF NOT EXISTS ocs_postings_tx_idx ON ocs_postings (transaction_id, posted_at);

CREATE TABLE IF NOT EXISTS alarms (
    id text PRIMARY KEY,
    incident_id text REFERENCES incidents(id),
    transaction_id text REFERENCES transactions(id),
    circle text NOT NULL,
    kind text NOT NULL,
    occurred_at timestamptz NOT NULL,
    evidence_id text NOT NULL
);
ALTER TABLE alarms ADD COLUMN IF NOT EXISTS plan text;
CREATE INDEX IF NOT EXISTS alarms_incident_idx ON alarms (incident_id, occurred_at);
CREATE INDEX IF NOT EXISTS alarms_window_idx ON alarms (occurred_at, circle);

CREATE TABLE IF NOT EXISTS recharges (
    id text PRIMARY KEY,
    subscriber_token text NOT NULL REFERENCES subscribers(token),
    channel text NOT NULL CHECK (channel IN ('retail','wallet','partner')),
    amount_paise bigint NOT NULL CHECK (amount_paise > 0),
    balance_before_paise bigint NOT NULL CHECK (balance_before_paise >= 0),
    balance_after_paise bigint NOT NULL CHECK (balance_after_paise >= 0),
    posted_at timestamptz NOT NULL,
    batch_id text NOT NULL REFERENCES source_batches(id)
);
CREATE TABLE IF NOT EXISTS complaints (
    id text PRIMARY KEY,
    subscriber_token text NOT NULL REFERENCES subscribers(token),
    intent text NOT NULL,
    body text NOT NULL,
    received_at timestamptz NOT NULL,
    batch_id text NOT NULL REFERENCES source_batches(id)
);
CREATE TABLE IF NOT EXISTS mediation_events (
    id text PRIMARY KEY,
    transaction_id text NOT NULL REFERENCES transactions(id),
    status text NOT NULL CHECK (status IN ('forwarded','received','forward_failed')),
    occurred_at timestamptz NOT NULL,
    batch_id text NOT NULL REFERENCES source_batches(id)
);
CREATE TABLE IF NOT EXISTS tariff_documents (
    id text PRIMARY KEY,
    title text NOT NULL,
    page integer NOT NULL CHECK (page >= 1),
    content text NOT NULL,
    plan text NOT NULL,
    version text NOT NULL,
    batch_id text NOT NULL REFERENCES source_batches(id)
);
CREATE TABLE IF NOT EXISTS bill_cases (
    id text PRIMARY KEY,
    incident_id text NOT NULL REFERENCES incidents(id),
    transaction_id text NOT NULL REFERENCES transactions(id),
    assigned_role text NOT NULL
);

CREATE OR REPLACE FUNCTION prevent_ocs_posting_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'OCS source postings are append-only';
END
$$;
DROP TRIGGER IF EXISTS ocs_postings_append_only ON ocs_postings;
CREATE TRIGGER ocs_postings_append_only
BEFORE UPDATE OR DELETE ON ocs_postings
FOR EACH ROW EXECUTE FUNCTION prevent_ocs_posting_mutation();

CREATE TABLE IF NOT EXISTS staged_source_records (
    source text NOT NULL,
    record_id text NOT NULL,
    payload jsonb NOT NULL,
    batch_id text NOT NULL REFERENCES source_batches(id),
    PRIMARY KEY (source, record_id)
);
CREATE TABLE IF NOT EXISTS source_batch_records (
    batch_id text NOT NULL REFERENCES source_batches(id),
    source text NOT NULL,
    record_id text NOT NULL,
    line_no integer NOT NULL CHECK (line_no > 0),
    PRIMARY KEY (batch_id,line_no),
    FOREIGN KEY (source,record_id) REFERENCES staged_source_records(source,record_id)
);
CREATE TABLE IF NOT EXISTS source_quarantine (
    batch_id text NOT NULL REFERENCES source_batches(id),
    line_no integer NOT NULL CHECK (line_no > 0),
    reason text NOT NULL,
    PRIMARY KEY (batch_id,line_no)
);

CREATE TABLE IF NOT EXISTS assessment_runs (
    batch_id text NOT NULL REFERENCES source_batches(id),
    rule_version text NOT NULL,
    result jsonb NOT NULL,
    evaluated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (batch_id, rule_version)
);

-- Old runs used transaction start time. Only new observations carry a measured duration.
ALTER TABLE assessment_runs ADD COLUMN IF NOT EXISTS processing_ms double precision CHECK (processing_ms >= 0);
ALTER TABLE assessment_runs ALTER COLUMN evaluated_at SET DEFAULT clock_timestamp();

-- Source incident_id is a fixture hint. The active cohort is defined by the
-- server-side incident window and the immutable source event dimensions.
CREATE OR REPLACE VIEW finance_scope_transactions AS
SELECT i.id AS incident_id, t.id AS transaction_id, false AS is_control
FROM incidents i JOIN transactions t
  ON t.circle=i.circle AND t.plan=i.plan
 AND t.occurred_at >= i.occurred_at AND t.occurred_at < i.cutoff_at
UNION ALL
SELECT i.id, t.id, true
FROM incidents i JOIN transactions t
  ON i.id='INC-42' AND t.plan=i.plan
 AND (t.id='T101' AND t.circle=i.circle OR t.id='T102' AND t.circle<>i.circle)
 AND t.occurred_at >= i.cutoff_at AND t.occurred_at < i.cutoff_at+interval '15 minutes';

CREATE OR REPLACE VIEW correlated_alarms AS
SELECT a.id, i.id AS incident_id, a.transaction_id, a.circle, a.kind, a.occurred_at, a.evidence_id
FROM alarms a
LEFT JOIN transactions t ON t.id=a.transaction_id
JOIN incidents i ON i.circle=a.circle AND i.plan=COALESCE(a.plan,t.plan)
 AND a.occurred_at >= i.occurred_at AND a.occurred_at < i.cutoff_at
WHERE t.id IS NULL OR
      (t.circle=i.circle AND t.plan=i.plan AND t.occurred_at>=i.occurred_at AND t.occurred_at<i.cutoff_at);

CREATE OR REPLACE VIEW source_assessment AS
SELECT t.id, t.incident_id, t.subscriber_token, t.circle, t.plan, t.occurred_at,
       t.deployed_version, t.source_status,
       CASE WHEN approved.matches = 1 AND i.memberships <= 1 THEN approved.rate_total END AS expected_paise,
       CASE
           WHEN source_oc.debit_count > 0 THEN source_oc.actual
           WHEN t.source_status='missing_forward' AND i.cutoff_at IS NOT NULL
             AND EXISTS (
                 SELECT 1 FROM mediation_events received JOIN mediation_events failed
                   ON failed.transaction_id=received.transaction_id AND failed.status='forward_failed'
                  AND failed.occurred_at>=received.occurred_at AND failed.occurred_at<=i.cutoff_at
                 WHERE received.transaction_id=t.id AND received.status='received'
                   AND received.occurred_at BETWEEN t.occurred_at AND i.cutoff_at
             )
             AND NOT EXISTS (SELECT 1 FROM mediation_events e WHERE e.transaction_id=t.id
                             AND e.status='forwarded' AND e.occurred_at <= i.cutoff_at) THEN 0
           WHEN t.source_status IN ('partner_missing','ineligible_free')
               AND i.cutoff_at IS NOT NULL THEN 0
       END AS actual_paise,
       COALESCE(source_oc.credited, 0) AS prior_credit_paise,
       COALESCE(source_oc.debit_count, 0) AS debit_count,
       CASE WHEN approved.matches = 1 THEN approved.version END AS approved_version,
       CASE WHEN approved.matches = 1 THEN approved.ref END AS source_ref
FROM transactions t
LEFT JOIN LATERAL (
    SELECT count(*) AS memberships, CASE WHEN count(*)=1 THEN max(incident_window.cutoff_at) END AS cutoff_at
    FROM finance_scope_transactions f JOIN incidents incident_window ON incident_window.id=f.incident_id
    WHERE f.transaction_id=t.id AND NOT f.is_control
) i ON true
CROSS JOIN LATERAL (
    SELECT count(*) AS matches, min(a.paise_per_unit::numeric * t.quantity) AS rate_total,
           min(a.approved_version) AS version, min(a.source_ref) AS ref
    FROM tariffs a
    WHERE a.plan = t.plan AND a.circle = t.circle AND a.unit = t.unit
      AND t.occurred_at >= a.valid_from AND t.occurred_at < a.valid_to
) approved
CROSS JOIN LATERAL (
    SELECT sum(CASE WHEN p.kind='debit' THEN p.amount_paise
                    WHEN p.kind='cancel' THEN -p.amount_paise ELSE 0 END) AS actual,
           sum(CASE WHEN p.kind='credit' THEN p.amount_paise
                    WHEN p.kind='credit_reversal' THEN -p.amount_paise ELSE 0 END) AS credited,
           count(*) FILTER(WHERE p.kind='debit') AS debit_count
    FROM ocs_postings p WHERE p.transaction_id=t.id
) source_oc;
