"""Independent Phase 9 assertions on the additional synthetic control lanes."""

import os
from uuid import uuid4

import pytest
from psycopg import connect, sql
from psycopg.rows import dict_row

from app import data
from app.public_profiles import read_aggregates


@pytest.fixture
def scratch():
    dsn = os.getenv("P9_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("P9_TEST_DATABASE_URL required")
    conn = connect(dsn, row_factory=dict_row)
    try:
        schema = sql.Identifier("extra_data_" + uuid4().hex)
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        conn.execute(sql.SQL("SET LOCAL search_path TO {}").format(schema))
        data.install(conn)
        assert data.seed(conn)
        yield conn
    finally:
        conn.rollback()
        conn.close()


def test_partner_variance_has_final_independent_matching_controls(scratch):
    outcome = data.assess_incident(scratch, "INC-45")
    assert outcome["leakage_paise"] == 12000
    assert outcome["leakage_subscribers"] == 2
    expected = {row["result"]: row for row in outcome["comparison_controls"]}
    assert expected["partner_gap"] == {
        "lane": "partner_settlement",
        "result": "partner_gap",
        "observations": 2,
        "due_paise": 12000,
        "observed_paise": 0,
        "evidence_ids": ["PS-45-01", "PS-45-02"],
    }
    assert expected["settled"]["observed_paise"] == 6000
    assert not any("PS-45-PENDING" in row["evidence_ids"] for row in expected.values())
    scratch.execute("UPDATE partner_settlement_facts SET statement_final=false WHERE reference='PS-45-01'")
    reassessed = data.assess_incident(scratch, "INC-45")
    assert reassessed["unverified"] == 1 and reassessed["leakage_paise"] == 6000
    assert data.run_source(scratch, "seed:usage")["reason"] == "source_coverage_incomplete"


def test_campaign_compares_eligible_and_paid_before_suggesting_root_cause(scratch):
    outcome = data.assess_incident(scratch, "INC-46")
    assert outcome["leakage_paise"] == 15000
    grouped = {row["result"]: row for row in outcome["comparison_controls"]}
    assert grouped["eligible_free"]["due_paise"] == grouped["eligible_free"]["observed_paise"] == 0
    assert grouped["standard_paid"]["observations"] == 2
    assert grouped["standard_paid"]["observed_paise"] == 10000
    assert grouped["campaign_misapplication"]["observations"] == 3
    assert grouped["campaign_misapplication"]["observed_paise"] == 0
    assert outcome["root_causes"][0]["evidence_id"] == "CF-46-01"
    scratch.execute("UPDATE campaign_usage_facts SET posting_final=false WHERE reference='CF-46-01'")
    reassessed = data.assess_incident(scratch, "INC-46")
    assert reassessed["unverified"] == 1
    assert reassessed["leakage_paise"] == 10000


def test_verified_public_aggregates_and_all_fee_documents_are_linked(scratch):
    profiles = read_aggregates()
    assert {k: v["status"] for k, v in profiles.items()} == dict.fromkeys(
        ("milan", "bitext", "ibm"), "verified"
    )
    assert (
        scratch.execute("""
        SELECT count(*) AS n FROM tariff_documents d WHERE EXISTS (
            SELECT 1 FROM tariffs t WHERE t.plan=d.plan AND t.approved_version=d.version AND t.source_ref=d.id
        )
        """).fetchone()["n"]
        == 30
    )
