"""Data intake and independent simulator source regressions."""

from hashlib import sha256
from pathlib import Path
import os
from uuid import uuid4

from psycopg import connect, sql
from psycopg.rows import dict_row
import pytest

from app.data import (
    FIELDS, SOURCE_TOTALS, WIDTHS, assess_incident, coarsen_cell,
    ingest_registered, install, run_source, seed, tokenize_subscriber,
)


def test_tokenization_and_coarsening():
    raw = "SYN+910000012345"
    token = tokenize_subscriber(raw, "C07", b"a" * 32)
    assert token.startswith("p91_C07_") and raw not in token
    assert token == tokenize_subscriber(raw, "C07", b"a" * 32)
    assert token != tokenize_subscriber(raw, "C07", b"b" * 32)
    assert token != tokenize_subscriber(raw, "C08", b"a" * 32)
    assert coarsen_cell("SYN-RA-C07-00101", "C07") == "C07"
    with pytest.raises(ValueError, match="cell_circle_mismatch"):
        coarsen_cell("SYN-RA-C07-00101", "C08")
    with pytest.raises(ValueError, match="missing_token_key"):
        tokenize_subscriber(raw, "C07", b"a")


@pytest.fixture
def pg():
    dsn = os.getenv("P9_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("P9_TEST_DATABASE_URL must name a disposable PostgreSQL test database")
    conn = connect(dsn, row_factory=dict_row)
    try:
        name = sql.Identifier("test_phase9_" + uuid4().hex)
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(name))
        conn.execute(sql.SQL("SET LOCAL search_path TO {}").format(name))
        install(conn)
        yield conn
    finally:
        conn.rollback()
        conn.close()


def test_seed_assessment_and_idempotency(pg):
    assert seed(pg) and not seed(pg)
    assert sum(SOURCE_TOTALS.values()) == 100_000
    run = run_source(pg, "seed:usage")
    assert run["status"] == "completed"
    assert run_source(pg, "seed:usage")["replayed"]
    assessments = {row["incident_id"]: row for row in run["incidents"]}
    assert {scope: row["alarm_count"] for scope, row in assessments.items()} == {
        "INC-42": 120, "INC-43": 100, "INC-44": 100, "INC-45": 100, "INC-46": 100,
    }
    overcharges = assessments["INC-42"]
    assert overcharges["overcharged_subscribers"] == 100
    assert overcharges["overcharge_paise"] == 500_000
    assert overcharges["refundable_paise"] == 450_000
    assert assessments["INC-43"]["overcharge_paise"] == 19_900
    assert assessments["INC-44"]["leakage_paise"] == 8000
    assert [row["root_causes"][0]["cause"] for row in assessments.values()] == [
        "tariff_error", "duplicate_charging", "mediation_drop", "partner_gap", "fraud",
    ]
    assert pg.execute("SELECT count(*) AS n FROM alarms WHERE incident_id IS NULL").fetchone()["n"] == 40
    assert pg.execute("""
        SELECT count(*) AS n FROM recharges r JOIN transactions t
        ON t.subscriber_token=r.subscriber_token WHERE t.id='P8'
    """).fetchone()["n"] == 1
    row = pg.execute("""
        SELECT t.id FROM transactions t
        WHERE t.incident_id='INC-42' AND t.actual_paise>t.expected_paise
          AND NOT EXISTS (SELECT 1 FROM alarms a WHERE a.transaction_id=t.id)
    """).fetchone()
    assert row["id"] == "T100"
    pg.execute("UPDATE transactions SET expected_paise=1, actual_paise=60000 WHERE id='T011'")
    assert assess_incident(pg, "INC-42")["refundable_paise"] == 450_000


def test_intake_semantic_replay_conflict_and_hold(pg, tmp_path):
    row = ("T911", "98XX-CIRCLE07-SUB_911", "roaming", "2026-12-10T00:31:00Z",
           "2026-12-10T00:33:00Z", "1", "day", "C-118", "R200", "25000", "corr-42")
    csv = ",".join(FIELDS) + "\n" + ",".join(row) + "\n"
    fixed = "".join(part.ljust(width) for part, width in zip(row, WIDTHS)) + "\n"

    def import_usage(name, value):
        original = value.encode("ascii")
        Path(tmp_path, name).write_bytes(original)
        return ingest_registered(pg, tmp_path, name, "usage", sha256(original).hexdigest(),
                                 expected_rows=1)

    original = import_usage("source.csv", csv)
    assert original["accepted_rows"] == 1
    assert import_usage("source.csv", csv)["replayed"]
    assert import_usage("source.fw", fixed)["duplicate_rows"] == 1
    conflict = import_usage("changed.csv", csv.replace("25000", "26000"))
    assert conflict["quarantined_rows"] == 1
    assert run_source(pg, original["id"])["reason"] == "approved_tariff_and_ocs_sources_not_linked"
    assert run_source(pg, conflict["id"])["reason"] == "source_quarantine_unresolved"


def test_registered_physical_sources_reach_assessment(pg, tmp_path):
    import json
    from datetime import timezone

    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    def zotime(value):
        return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

    def register(source, filename, expected_rows, expected_incident, payload):
        (tmp_path / filename).write_bytes(payload)
        batch = ingest_registered(pg, tmp_path, filename, source, sha256(payload).hexdigest(),
                                  expected_rows=expected_rows)
        assert batch["accepted_rows"] == expected_rows
        result = run_source(pg, batch["id"])
        assert result["status"] == "completed"
        assert result["linked_source_facts"] == expected_rows
        assert [item["incident_id"] for item in result["incidents"]] == [expected_incident]
        return result["incidents"][0]

    assert seed(pg)
    current = pg.execute("SELECT * FROM transactions WHERE id='T011'").fetchone()
    usage = ",".join(FIELDS) + "\n" + ",".join((
        current["id"], current["subscriber_token"], current["service"],
        zotime(current["occurred_at"]), zotime(current["arrival_at"]),
        str(current["quantity"]), current["unit"], current["circle"], current["plan"],
        str(current["actual_paise"]), "corr-42",
    )) + "\n"
    usage_result = register("usage", "exact.csv", 1, "INC-42", usage.encode("ascii"))
    assert usage_result["overcharge_paise"] == 500_000
    fixed = ("".join(
        value.ljust(width) for value, width in zip(usage.splitlines()[1].split(","), WIDTHS, strict=True)
    ) + "\n").encode("ascii")
    (tmp_path / "exact.fw").write_bytes(fixed)
    fixed_batch = ingest_registered(pg, tmp_path, "exact.fw", "usage", sha256(fixed).hexdigest(), expected_rows=1)
    assert fixed_batch["accepted_rows"] == 0 and fixed_batch["duplicate_rows"] == 1
    fixed_run = run_source(pg, fixed_batch["id"])
    assert fixed_run["status"] == "completed" and fixed_run["incidents"] == [usage_result]

    recharge = pg.execute("SELECT * FROM recharges WHERE id='RCH-00001'").fetchone()
    recharge = {k: v for k, v in recharge.items() if k != "batch_id"}
    recharge["recharge_id"] = recharge.pop("id")
    recharge["timestamp"] = zotime(recharge.pop("posted_at"))
    assert register("recharge", "exact.json", 1, "INC-43", json.dumps([recharge]).encode())["overcharge_paise"] == 19_900

    mediation = pg.execute("SELECT * FROM mediation_events WHERE id='MED-00002'").fetchone()
    log = f'{zotime(mediation["occurred_at"])} M9 FORWARD_FAILED corr-44\n'
    assert register("mediation", "exact.log", 1, "INC-44", log.encode("ascii"))["leakage_paise"] == 8_000

    writer = PdfWriter()
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    for text in (
        "Synthetic tariff R200 | C07 | Effective 01 Dec 2026 IST",
        "R200 v3 | Roaming day pass | INR 200.00 per day",
    ):
        page = writer.add_blank_page(width=612, height=792)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})
        })
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 72 710 Td ({text}) Tj ET".encode("ascii"))
        page[NameObject("/Contents")] = stream
    with (tmp_path / "generated.pdf").open("wb") as file:
        writer.write(file)
    tariff_result = register("tariff", "exact.pdf", 2, "INC-42", (tmp_path / "generated.pdf").read_bytes())
    assert tariff_result["root_causes"][0]["cause"] == "tariff_error"


def test_scope_is_derived_without_fixture_labels_and_incomplete_cohort_holds(pg):
    from app.data import detect_incident_candidates

    assert seed(pg)
    pg.execute("UPDATE transactions SET incident_id=NULL WHERE id='T100'")
    pg.execute("UPDATE alarms SET incident_id=NULL WHERE id='A42-001'")
    cohort = pg.execute("""
        SELECT transaction_id,is_control FROM finance_scope_transactions WHERE incident_id='INC-42'
        """).fetchall()
    assert len(cohort) == 102
    assert {r["transaction_id"] for r in cohort if r["is_control"]} == {"T101", "T102"}
    assert assess_incident(pg, "INC-42")["overcharged_subscribers"] == 100
    assert assess_incident(pg, "INC-42")["alarm_count"] == 120
    assert pg.execute("""
        SELECT count(*) n FROM source_assessment WHERE id LIKE 'U%' AND actual_paise IS NULL
        """).fetchone()["n"] == 0
    assert pg.execute("""
        SELECT count(*) n FROM ocs_postings WHERE provenance='simulation_completion'
        """).fetchone()["n"] == 32035
    inferred = detect_incident_candidates(pg, "seed:usage")
    assert {item["reason"] for item in inferred} >= {
        "tariff_error", "duplicate_charging", "mediation_drop",
    }

    pg.execute("""
        INSERT INTO transactions
            (id,subscriber_token,circle,plan,occurred_at,arrival_at,service,quantity,unit,
             approved_version,deployed_version,expected_paise,actual_paise,opening_paise,batch_id)
        SELECT 'T-MISSING',subscriber_token,circle,plan,occurred_at,arrival_at,service,quantity,unit,
               approved_version,deployed_version,expected_paise,actual_paise,opening_paise,batch_id
        FROM transactions WHERE id='T011'
        """)
    result = run_source(pg, "seed:usage")
    assert result["status"] == "held" and result["reason"] == "source_coverage_incomplete"
    scoped = next(item for item in result["incidents"] if item["incident_id"] == "INC-42")
    assert scoped["unverified"] == 1
    assert scoped["refundable_paise"] == 450_000


def test_publisher_aggregate_profiles_are_applied_to_generated_records(pg):
    from app.public_profiles import read_aggregates

    profiles = read_aggregates()
    assert profiles["ibm"]["rows"] == 7043
    assert profiles["bitext"]["eligible_intent_rows"] == 6989
    assert seed(pg)
    joint_profiles = pg.execute("""
        SELECT contract_cadence,access_profile,count(*) AS n
        FROM subscribers GROUP BY contract_cadence,access_profile
        """).fetchall()
    assert len(joint_profiles) == 9
    assert sum(r["n"] for r in joint_profiles) == 7000
    intent = {r["intent"]: r["n"] for r in pg.execute("""
        SELECT intent,count(*) AS n FROM complaints GROUP BY intent
        """).fetchall()}
    assert 2050 < intent["refund"] < 2300
    assert sum(intent.values()) == 5000


def test_milan_distribution_matches_published_sample_and_is_not_silent_fallback(pg):
    from collections import Counter
    from app.public_profiles import read_aggregates

    profile = read_aggregates()["milan"]
    assert profile["status"] == "verified"
    assert set(profile["processed_artifacts"]) == {"2013-11-06", "2013-11-09"}
    assert seed(pg)
    observed = pg.execute("""
        SELECT circle, extract(hour FROM occurred_at AT TIME ZONE 'Asia/Kolkata')::int AS hour,
               extract(isodow FROM occurred_at AT TIME ZONE 'Asia/Kolkata') > 5 AS weekend,
               count(*) AS n
        FROM transactions WHERE plan='S010' GROUP BY 1,2,3
    """).fetchall()
    weights = profile["activity_weights"]
    assert len(weights) == 2 * 12 * 24 and sum(r["n"] for r in observed) == 49891
    for axis in range(3):
        actual, expected = Counter(), Counter()
        for row in observed:
            key = ("weekend" if row["weekend"] else "weekday", row["circle"][1:], f'{row["hour"]:02}')
            actual[key[axis]] += row["n"]
        for label, weight in weights.items():
            expected[label.split("|")[axis]] += weight
        assert set(actual) == set(expected)
        assert max(abs(actual[k] / sum(actual.values()) - expected[k] / sum(expected.values()))
                   for k in expected) < 0.015
    pg.execute("UPDATE source_batches SET sha256=repeat('0',64) WHERE source='generated:marker'")
    with pytest.raises(ValueError, match="seed_upgrade_requires_fresh_simulator"):
        seed(pg)
