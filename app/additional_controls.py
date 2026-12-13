"""Independent synthetic partner and campaign controls. These facts never authorize postings."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS partner_settlement_facts (
    reference text PRIMARY KEY,
    transaction_id text UNIQUE REFERENCES transactions(id),
    circle text NOT NULL,
    plan text NOT NULL,
    statement_at timestamptz NOT NULL,
    presented_paise bigint NOT NULL CHECK (presented_paise > 0),
    settled_paise bigint NOT NULL CHECK (settled_paise >= 0),
    statement_final boolean NOT NULL
);

CREATE TABLE IF NOT EXISTS campaign_policies (
    id text PRIMARY KEY,
    circle text NOT NULL,
    plan text NOT NULL,
    valid_from timestamptz NOT NULL,
    valid_to timestamptz NOT NULL CHECK (valid_to > valid_from),
    eligible_segment text NOT NULL,
    standard_paise bigint NOT NULL CHECK (standard_paise > 0)
);

CREATE TABLE IF NOT EXISTS campaign_usage_facts (
    reference text PRIMARY KEY,
    transaction_id text UNIQUE REFERENCES transactions(id),
    policy_id text NOT NULL REFERENCES campaign_policies(id),
    occurred_at timestamptz NOT NULL,
    member_segment text NOT NULL,
    posted_paise bigint NOT NULL CHECK (posted_paise >= 0),
    posting_final boolean NOT NULL
);

CREATE OR REPLACE VIEW additional_control_results AS
SELECT i.id AS incident_id,f.reference,f.transaction_id,'partner_settlement'::text AS lane,
       f.presented_paise AS due_paise,f.settled_paise AS observed_paise,
       CASE WHEN f.presented_paise=f.settled_paise THEN 'settled'
            WHEN f.presented_paise>f.settled_paise THEN 'partner_gap'
            ELSE 'partner_over_settlement' END AS result
FROM partner_settlement_facts f
JOIN incidents i ON i.circle=f.circle AND i.plan=f.plan
 AND f.statement_at=i.cutoff_at
WHERE f.statement_final
UNION ALL
SELECT i.id,f.reference,f.transaction_id,'campaign_rating',
       CASE WHEN eligibility.applies THEN 0 ELSE p.standard_paise END, f.posted_paise,
       CASE WHEN eligibility.applies AND f.posted_paise=0 THEN 'eligible_free'
            WHEN NOT eligibility.applies AND f.posted_paise=p.standard_paise THEN 'standard_paid'
            WHEN NOT eligibility.applies AND f.posted_paise=0 THEN 'campaign_misapplication'
            ELSE 'campaign_other_difference' END
FROM campaign_usage_facts f
JOIN campaign_policies p ON p.id=f.policy_id
JOIN incidents i ON i.circle=p.circle AND i.plan=p.plan
 AND f.occurred_at>=i.occurred_at AND f.occurred_at<i.cutoff_at
CROSS JOIN LATERAL (
    SELECT f.member_segment=p.eligible_segment
       AND f.occurred_at>=p.valid_from AND f.occurred_at<p.valid_to AS applies
) eligibility
WHERE f.posting_final;

CREATE OR REPLACE VIEW evidenced_source_assessment AS
SELECT a.id,a.incident_id,a.subscriber_token,a.circle,a.plan,a.occurred_at,
       a.deployed_version,a.source_status,a.expected_paise,
       CASE WHEN a.source_status IN ('partner_missing','ineligible_free')
               THEN CASE WHEN f.due_paise=a.expected_paise THEN f.observed_paise END
            ELSE a.actual_paise END AS actual_paise,
       a.prior_credit_paise,a.debit_count,a.approved_version,a.source_ref
FROM source_assessment a
LEFT JOIN LATERAL (
    SELECT min(due_paise) AS due_paise,min(observed_paise) AS observed_paise
    FROM additional_control_results c JOIN finance_scope_transactions s
      ON s.incident_id=c.incident_id AND s.transaction_id=c.transaction_id
    WHERE c.transaction_id=a.id AND NOT s.is_control
    HAVING count(*)=1
) f ON a.source_status IN ('partner_missing','ineligible_free');
"""

SEED = """
INSERT INTO partner_settlement_facts VALUES
    ('PS-45-01','PARTNER1','C10','P060','2026-12-12 00:35:00+00',6000,0,true),
    ('PS-45-02','PARTNER2','C10','P060','2026-12-12 00:35:00+00',6000,0,true),
    ('PS-45-OK',NULL,'C10','P060','2026-12-12 00:35:00+00',6000,6000,true),
    ('PS-45-PENDING',NULL,'C10','P060','2026-12-12 00:35:00+00',6000,0,false);
INSERT INTO campaign_policies VALUES
    ('CMP-46','C11','F050','2026-12-13 00:30:00+00','2026-12-13 00:34:00+00','eligible',5000);
INSERT INTO campaign_usage_facts VALUES
    ('CF-46-01','CAMPAIGN1','CMP-46','2026-12-13 00:31:00+00','standard',0,true),
    ('CF-46-02','CAMPAIGN2','CMP-46','2026-12-13 00:31:00+00','standard',0,true),
    ('CF-46-03','CAMPAIGN3','CMP-46','2026-12-13 00:31:00+00','standard',0,true),
    ('CF-46-ELIGIBLE',NULL,'CMP-46','2026-12-13 00:31:00+00','eligible',0,true),
    ('CF-46-PAID',NULL,'CMP-46','2026-12-13 00:31:00+00','standard',5000,true),
    ('CF-46-EXPIRED',NULL,'CMP-46','2026-12-13 00:34:00+00','eligible',5000,true);
"""


def comparison(conn, incident_id):
    """Return only aggregate, typed facts and non-subscriber reference IDs."""
    return conn.execute(
        """
        SELECT lane,result,count(*) AS observations,sum(due_paise)::bigint AS due_paise,
               sum(observed_paise)::bigint AS observed_paise,
               array_agg(reference ORDER BY reference) AS evidence_ids
        FROM additional_control_results WHERE incident_id=%s
        GROUP BY lane,result ORDER BY lane,result
        """,
        (incident_id,),
    ).fetchall()
