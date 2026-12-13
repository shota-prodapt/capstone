CREATE TABLE IF NOT EXISTS case_access (
    case_id text REFERENCES bill_cases(id), username text REFERENCES staff(username),
    lock_marker boolean DEFAULT false, can_unmask boolean NOT NULL DEFAULT false, active boolean NOT NULL DEFAULT true,
    PRIMARY KEY(case_id,username)
);
CREATE TABLE IF NOT EXISTS dependency_health (
    component text PRIMARY KEY, failures integer NOT NULL DEFAULT 0,
    successes integer NOT NULL DEFAULT 0, checked_at timestamptz
);
CREATE TABLE IF NOT EXISTS alert_delivery (
    alert_id text, version integer, state text NOT NULL, recipient text NOT NULL,
    delivered_at timestamptz NOT NULL DEFAULT current_timestamp,
    PRIMARY KEY(alert_id, version), FOREIGN KEY(alert_id,version) REFERENCES alert_outbox
);
CREATE TABLE IF NOT EXISTS operation_links (
    correlation text, flow text, PRIMARY KEY(correlation,flow)
);
CREATE INDEX IF NOT EXISTS flow_idx ON operation_links(flow);
CREATE INDEX IF NOT EXISTS audit_correlation ON audit_events(correlation);

ALTER TABLE dependency_health ADD COLUMN IF NOT EXISTS last_state text;
ALTER TABLE dependency_health ADD COLUMN IF NOT EXISTS last_observed_at timestamptz;

CREATE TABLE IF NOT EXISTS usage_stream_jobs (
    batch_id text PRIMARY KEY REFERENCES source_batches(id),
    origin_correlation text NOT NULL,
    enqueued_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued','completed','held')),
    finished_at timestamptz,
    worker_correlation text,
    CHECK ((state='queued') = (finished_at IS NULL)),
    CHECK ((state='queued') = (worker_correlation IS NULL))
);
CREATE INDEX IF NOT EXISTS usage_stream_queue ON usage_stream_jobs(enqueued_at,batch_id) WHERE state='queued';

CREATE TABLE IF NOT EXISTS usage_detection_events (
    batch_id text NOT NULL REFERENCES source_batches(id),
    incident_id text NOT NULL REFERENCES incidents(id),
    correlation text NOT NULL,
    detected_at timestamptz NOT NULL,
    PRIMARY KEY (batch_id,incident_id)
);
CREATE INDEX IF NOT EXISTS usage_detection_incident ON usage_detection_events(incident_id,detected_at);

CREATE OR REPLACE VIEW ops_complaint_totals WITH (security_barrier=true) AS
SELECT count(*) AS complaint_count FROM complaints;
