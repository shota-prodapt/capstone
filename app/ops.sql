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
