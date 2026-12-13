"""B08 close cutoffs, independently authored replay, and frozen-seed checks."""

import os
from dataclasses import replace
from hashlib import sha256
from shutil import copyfile
from uuid import uuid4

import pytest
from psycopg import connect, sql
from psycopg.rows import dict_row

from app import data
from tools.phase9_ledger import (
    CANONICAL_NOTE,
    FROZEN,
    ROOT,
    SOURCES,
    build_report,
    original_facts,
    reconcile,
    reconstruction,
)


def facts_and_clock():
    facts = original_facts()
    return facts, reconstruction(facts)


def evaluate(facts, receipts, close):
    return reconcile(
        receipts, transaction_id=facts["record_id"], due_paise=facts["approved_paise"], cutoff=close
    )


def test_b08_preserves_oracle_and_verifies_csv_fixed_pdf_and_source_hashes():
    built = build_report()
    old = built["original_facts"]
    assert old["cdr_formats_agree"] and old["mediation_reference_matches"]
    assert old["approved_pdf_page"] == 2 and old["approved_tariff_version"] == "v3"
    assert old["approved_paise"] == 20000 and old["standalone_debit_paise"] == 25000
    expected = set(SOURCES) | ({CANONICAL_NOTE} if (ROOT / CANONICAL_NOTE).is_file() else set())
    assert set(old["source_hashes"]) == expected and set(old["frozen_hashes"]) == FROZEN
    assert old["pinned_synthetic_sources_verified"]
    assert old["cohort_separate_from_standalone"] == {"before_paise": 450000, "after_paise": 448000}
    assert not old["original_ledger_posting_times_present"]
    assert not built["official_signed_cutoff_verified"] and built["frozen_match"]
    assert built["independent_validation"] == "not_performed"


def test_late_receipt_posting_and_duplicate_at_distinct_cutoffs():
    report = build_report()
    close, pending, posted, duplicated = (
        report["checkpoints"][k]
        for k in (
            "close",
            "after_receipt_before_post",
            "after_late_credit",
            "after_late_credit_replay",
        )
    )
    assert close["included_postings"] == ["L011"] and close["pending_postings"] == []
    assert close["duplicate_deliveries"] == 1 and close["excess_paise"] == 5000
    assert pending["excess_paise"] == 5000 and pending["pending_postings"] == ["X1"]
    assert posted["included_postings"] == ["L011", "X1"] and posted["excess_paise"] == 3000
    assert duplicated["excess_paise"] == 3000 and duplicated["duplicate_deliveries"] == 2
    assert len({r["snapshot_sha256"] for r in (close, pending, posted, duplicated)}) == 4
    facts, receipts = facts_and_clock()
    assert evaluate(facts, reversed(receipts), close["cutoff"]) == close
    moved = replace(receipts[2], posting=replace(receipts[2].posting, posted_at="2026-12-10T00:37:20Z"))
    # A future posting confirmation does not change the hashed receipt facts at the cutoff.
    assert evaluate(facts, (*receipts[:2], moved), pending["cutoff"]) == pending


def test_conflicting_retry_fails_at_arrival_not_retroactively():
    facts, receipts = facts_and_clock()
    changed = replace(receipts[-1], posting=replace(receipts[-1].posting, amount_paise=1))
    replay = (*receipts[:-1], changed)
    assert evaluate(facts, replay, "2026-12-10T00:35:00Z")["excess_paise"] == 5000
    with pytest.raises(ValueError, match="conflicting_posting_replay"):
        evaluate(facts, replay, "2026-12-10T00:38:00Z")


def test_first_receipt_cannot_follow_its_ledger_posting():
    facts, receipts = facts_and_clock()
    chronologically_invalid = replace(receipts[0], received_at="2026-12-10T00:33:01Z")
    with pytest.raises(ValueError, match="posting_precedes_first_receipt"):
        evaluate(facts, (chronologically_invalid, *receipts[1:]), "2026-12-10T00:35:00Z")


def copy_ci_inputs(path):
    for name in FROZEN | set(SOURCES):
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        copyfile(ROOT / name, target)


def test_ci_layout_reproduces_and_still_rejects_raw_byte_changes(tmp_path):
    copy_ci_inputs(tmp_path)
    ci = build_report(tmp_path)
    full = build_report()
    assert not (tmp_path / "docs").exists() and not (tmp_path / "evidence").exists()
    assert ci["checkpoints"] == full["checkpoints"]
    assert ci["original_facts"]["canonical_note_status"] == "not_packaged_verified_pinned_synthetic_fixtures"
    assert ci["original_facts"]["pinned_synthetic_sources_verified"]
    # Change only the line endings: normalized CDR values still agree, pinned bytes must fail.
    usage = tmp_path / "fixtures/usage.csv"
    usage.write_bytes(usage.read_bytes().replace(b"\n", b"\r\n"))
    with pytest.raises(ValueError, match="pinned_synthetic_source_hash_mismatch"):
        original_facts(tmp_path)


def test_published_note_is_checked_when_present(tmp_path):
    copy_ci_inputs(tmp_path)
    doc = tmp_path / CANONICAL_NOTE
    doc.parent.mkdir(parents=True)
    doc.write_text("450,000。T011へ2,000の後着返金後は448,000。", encoding="utf-8")
    result = original_facts(tmp_path)
    assert result["canonical_note_status"] == "cross_checked"
    assert CANONICAL_NOTE in result["source_hashes"]
    doc.write_text("450,000。T011へ2,000の後着返金後は447,000。", encoding="utf-8")
    with pytest.raises(ValueError, match="published_cohort_total_mismatch"):
        original_facts(tmp_path)


def test_foreign_cdr_or_frozen_change_fails_closed(tmp_path):
    copy_ci_inputs(tmp_path)
    with (tmp_path / "eval/cases.tsv").open("a", encoding="ascii") as stream:
        stream.write("\n")
    with pytest.raises(ValueError, match="frozen_hash_mismatch"):
        original_facts(tmp_path)
    # Replacing a ledger and its listed checksum together must still fail the pinned freeze.
    cases = tmp_path / "eval/cases.tsv"
    manifest = tmp_path / "eval/rc1.sha256"
    manifest.write_text(
        "\n".join(
            f"{sha256(cases.read_bytes()).hexdigest()}  eval/cases.tsv"
            if line.endswith("  eval/cases.tsv")
            else line
            for line in manifest.read_text().splitlines()
        )
        + "\n",
        encoding="ascii",
    )
    with pytest.raises(ValueError, match="pinned_synthetic_source_hash_mismatch"):
        original_facts(tmp_path)
    copyfile(ROOT / "eval/rc1.sha256", manifest)
    copyfile(ROOT / "eval/cases.tsv", cases)
    fixed = tmp_path / "fixtures/usage.fw"
    fixed.write_bytes(fixed.read_bytes().replace(b"T011", b"T012"))
    with pytest.raises(ValueError, match="cdr_format_value_mismatch"):
        original_facts(tmp_path)


def test_independent_postgres_and_live_seed_agree_without_touching_main_schema():
    dsn = os.getenv("P9_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("P9_TEST_DATABASE_URL required")
    with connect(dsn, row_factory=dict_row) as conn:
        try:
            schema = sql.Identifier("test_b08_" + uuid4().hex)
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
            conn.execute(sql.SQL("SET LOCAL search_path TO {}").format(schema))
            data.install(conn)
            conn.execute((ROOT / "app/workflow.sql").read_text(encoding="utf-8"))
            assert data.seed(conn)
            run = build_report(conn=conn)["database"]
            assert run["application_cutoff_excess_paise"] == 5000
            assert run["application_posted_cutoff_entries"][0]["id"] == "DEBIT-T011"
            assert run["postgres_independent_checkpoints"]["after_receipt_before_post"]["pending"] == 1
            assert (
                run["postgres_independent_checkpoints"]["after_late_credit_replay"]["signed_difference_paise"]
                == 3000
            )
            assert (
                run["postgres_independent_checkpoints"]["after_late_credit_replay"]["duplicate_deliveries"]
                == 2
            )
            assert conn.execute("SELECT count(*) AS n FROM simulator_postings").fetchone()["n"] == 0
        finally:
            conn.rollback()
