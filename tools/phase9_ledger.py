"""Independent T011 synthetic close reconstruction and read-only database comparison."""

import csv
import json
import os
import re
import stat
from argparse import ArgumentParser
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import file_digest, sha256
from pathlib import Path

from psycopg import connect
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parents[1]
FIELDS = (
    "record_id",
    "subscriber_token",
    "service",
    "start_time",
    "arrival_time",
    "duration_or_volume",
    "unit",
    "cell_cluster",
    "tariff_id",
    "rated_amount_paise",
    "correlation_id",
)
LEGACY_WIDTHS = (6, 24, 8, 20, 20, 6, 4, 6, 6, 10, 12)
DIRECTIONS = {"debit": 1, "cancel": -1, "credit": -1, "refund": -1, "credit_reversal": 1}
FROZEN = {
    "eval/cases.tsv",
    "eval/supplementary.tsv",
    "eval/sources.json",
    "eval/incidents.json",
    "eval/policy.json",
    "eval/score.py",
}
# Pin the authoritative synthetic bytes that ship both locally and in CI.
SOURCE_PINS = {
    "fixtures/usage.csv": "10b9f492829bf1456f8be4585138dd056d901a76f4fb8b19eb75eb310fbf50ed",
    "fixtures/usage.fw": "526097998d0f210e1f1dc6fc82526862b1f08a443701eab46bb1fb9020a377d1",
    "fixtures/source.json": "cb1aada6ec66d571a30af73d4ff0cc955aa33c5617025bdd433e1bbb1a25e05c",
    "fixtures/tariff.pdf": "ce92735dcec2d1c502e50f56e6eb4c29b3a44791ea1048da09e19e2e8366109a",
    "fixtures/cohort.json": "09928a79086a3fa1b2c254e217d40cc359b0c1d7c0ae012b81f9bd0d4d1ba766",
    "fixtures/mediation.log": "78bc2b158d8b8cd1441cfc65d1affc270db89e217b85443ec7b4ab9494fb0658",
    "eval/rc1.sha256": "d786a6ba6be9d14732eb6b614912cafb2c88f60b398bbbe674e9f9862303cad7",
}
SOURCES = tuple(SOURCE_PINS)
CANONICAL_NOTE = "docs/phase-08/Data_Contracts_JA.md"


def require(condition, code):
    if not condition:
        raise ValueError(code)


def utc(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    require(
        isinstance(stamp, datetime) and stamp.tzinfo is not None and stamp.utcoffset() is not None,
        "timestamp_requires_timezone",
    )
    return stamp.astimezone(timezone.utc)


def iso(value):
    return utc(value).isoformat(timespec="seconds")


def serial(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def digest(value):
    return sha256(serial(value)).hexdigest()


def filehash(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _frozen(root):
    seen = set()
    hashes = {}
    for line in (root / "eval/rc1.sha256").read_text(encoding="ascii").splitlines():
        expected, name = line.split()
        require(
            name in FROZEN and name not in seen and re.fullmatch("[a-f0-9]{64}", expected),
            "invalid_frozen_manifest",
        )
        hashes[name] = filehash(root / name)
        require(hashes[name] == expected, "frozen_hash_mismatch")
        seen.add(name)
    require(seen == FROZEN, "incomplete_frozen_manifest")
    return hashes


def _usage_values(fixture):
    with (fixture / "usage.csv").open(encoding="ascii", newline="") as stream:
        reader = csv.DictReader(stream)
        require(tuple(reader.fieldnames or ()) == FIELDS, "csv_schema_mismatch")
        csv_rows = list(reader)
    fixed = (fixture / "usage.fw").read_text(encoding="ascii").splitlines()
    require(
        len(fixed) == len(csv_rows) == 1 and len(fixed[0]) == sum(LEGACY_WIDTHS),
        "fixed_width_schema_mismatch",
    )
    values = []
    start = 0
    for width in LEGACY_WIDTHS:
        values.append(fixed[0][start : start + width].strip())
        start += width
    row = csv_rows[0]
    require(row == dict(zip(FIELDS, values, strict=True)), "cdr_format_value_mismatch")
    happened, arrived = utc(row["start_time"]), utc(row["arrival_time"])
    require(
        happened <= arrived
        and row["record_id"] == "T011"
        and row["service"] == "roaming"
        and row["unit"] == "day"
        and int(row["duration_or_volume"]) > 0,
        "invalid_ledger_cdr",
    )
    return row, happened, arrived


def original_facts(root=ROOT):
    """Verify inputs without using application calculations or reading an expected value as input."""
    frozen = _frozen(root)
    fixture = root / "fixtures"
    row, happened, arrived = _usage_values(fixture)
    source = json.loads((fixture / "source.json").read_text())
    cohort = json.loads((fixture / "cohort.json").read_text())
    contract = source["contract"]
    require(
        contract["subscriber_token"] == row["subscriber_token"]
        and contract["circle"] == "C07"
        and contract["plan"] == row["tariff_id"],
        "contract_does_not_match_cdr",
    )
    tariff_rows = [
        rule
        for rule in source["approved"]
        if rule["plan"] == row["tariff_id"] and utc(rule["start"]) <= happened < utc(rule["end"])
    ]
    require(len(tariff_rows) == 1, "approved_tariff_ambiguous")
    tariff = tariff_rows[0]
    page = PdfReader(fixture / "tariff.pdf").pages[tariff["page"] - 1].extract_text()
    parsed = re.search(
        r"(?P<plan>[A-Z0-9]+) (?P<version>v[0-9]+) \| Roaming day pass \| INR (?P<rate>[0-9]+\.[0-9]{2}) per day",
        page,
    )
    require(
        parsed is not None
        and parsed["plan"] == tariff["plan"]
        and parsed["version"] == tariff["version"]
        and int(Decimal(parsed["rate"]) * 100) == tariff["paise"],
        "approved_pdf_tariff_mismatch",
    )
    postings = [p for p in source["ledger"] if p["tx"] == row["record_id"]]
    require(
        len(postings) == 1
        and postings[0]["kind"] == "debit"
        and postings[0]["paise"] == int(row["rated_amount_paise"]),
        "standalone_posting_mismatch",
    )
    require(
        not (set(postings[0]) & {"posted_at", "received_at", "event_at"}),
        "unexpected_original_ledger_timestamp",
    )
    deploy = source["deployment"]
    require(
        deploy["plan"] == tariff["plan"]
        and deploy["circle"] == contract["circle"]
        and utc(deploy["start"]) <= happened < utc(deploy["end"])
        and deploy["paise"] == postings[0]["paise"],
        "deployment_source_mismatch",
    )
    history = json.loads((root / "eval/sources.json").read_text())
    require(
        "ending 10 Dec 2026 06:05 IST" in history["C07.change"] and "No reversal." in history["T011"],
        "original_context_mismatch",
    )
    forwarded = (fixture / "mediation.log").read_text().splitlines()
    require(
        any(
            utc(parts[0]) == arrived and parts[1:] == [row["record_id"], "FORWARDED", row["correlation_id"]]
            for parts in (line.split() for line in forwarded)
        ),
        "mediation_arrival_mismatch",
    )
    snapshot = [r for r in cohort["rows"] if r["tx"] == row["record_id"]]
    late = cohort["late_credit"]
    require(
        len(snapshot) == 1
        and snapshot[0]["debit"] == postings[0]["paise"]
        and snapshot[0]["prior_credit"] == 0
        and late["tx"] == row["record_id"]
        and late["paise"] > 0,
        "cohort_not_comparable",
    )
    due = tariff["paise"] * int(row["duration_or_volume"])
    cohort_deltas = [r["debit"] - r["prior_credit"] - due for r in cohort["rows"]]
    cohort_before = sum(max(0, amount) for amount in cohort_deltas)
    cohort_after = cohort_before - late["paise"]
    # Check the same independent fixture facts even when CI omits docs and evidence.
    require(
        len(cohort["rows"]) == 101
        and sum(delta > 0 for delta in cohort_deltas) == 90
        and cohort_before - cohort_after == late["paise"],
        "synthetic_cohort_invariants_failed",
    )
    source_hashes = {name: filehash(root / name) for name in SOURCES}
    require(source_hashes == SOURCE_PINS, "pinned_synthetic_source_hash_mismatch")
    document = root / CANONICAL_NOTE
    if document.exists() or document.is_symlink():
        require(document.is_file() and not document.is_symlink(), "invalid_canonical_note")
        published = document.read_text(encoding="utf-8")
        require(
            f"{cohort_before:,}" in published
            and f"T011へ{late['paise']:,}" in published
            and f"{cohort_after:,}" in published,
            "published_cohort_total_mismatch",
        )
        source_hashes[CANONICAL_NOTE] = filehash(document)
        document_status = "cross_checked"
    else:
        document_status = "not_packaged_verified_pinned_synthetic_fixtures"
    return {
        "record_id": row["record_id"],
        "event_at": iso(happened),
        "arrival_at": iso(arrived),
        "cdr_formats_agree": True,
        "mediation_reference_matches": True,
        "correlation_id": row["correlation_id"],
        "approved_paise": tariff["paise"] * int(row["duration_or_volume"]),
        "approved_tariff_version": tariff["version"],
        "deployed_tariff_version": deploy["version"],
        "approved_pdf_page": tariff["page"],
        "standalone_entry_id": postings[0]["posting_id"],
        "standalone_debit_paise": postings[0]["paise"],
        "standalone_recorded_credit_paise": 0,
        "release_history_cutoff": iso("2026-12-10T06:05:00+05:30"),
        "original_ledger_posting_times_present": False,
        "original_ledger_cutoff_signature_present": False,
        "late_credit_paise": late["paise"],
        "late_credit_reference": late["posting_id"],
        "cohort_separate_from_standalone": {"before_paise": cohort_before, "after_paise": cohort_after},
        "source_hashes": source_hashes,
        "frozen_hashes": frozen,
        "canonical_note_status": document_status,
        "pinned_synthetic_sources_verified": True,
    }


@dataclass(frozen=True)
class Posting:
    posting_id: str
    transaction_id: str
    kind: str
    amount_paise: int
    business_event_at: str
    posted_at: str


@dataclass(frozen=True)
class Receipt:
    receipt_id: str
    received_at: str
    posting: Posting


def reconstruction(facts):
    """Author a synthetic clock; values absent from the original are explicitly assumptions."""
    event, arrival = utc(facts["event_at"]), utc(facts["arrival_at"])
    close = utc(facts["release_history_cutoff"])
    entry = Posting(
        facts["standalone_entry_id"],
        facts["record_id"],
        "debit",
        facts["standalone_debit_paise"],
        iso(event),
        iso(arrival),
    )
    refund = Posting(
        facts["late_credit_reference"],
        facts["record_id"],
        "credit",
        facts["late_credit_paise"],
        iso(close - timedelta(seconds=30)),
        iso(close + timedelta(minutes=2)),
    )
    return (
        Receipt("delivery-01", iso(arrival), entry),
        Receipt("delivery-02", iso(arrival + timedelta(minutes=1)), entry),
        Receipt("delivery-03", iso(close + timedelta(minutes=1)), refund),
        Receipt("delivery-04", iso(close + timedelta(minutes=3)), refund),
    )


def reconcile(receipts, *, transaction_id, due_paise, cutoff):
    """Use received-and-posted time at an inclusive UTC cutoff. Fail on conflicting replays."""
    require(type(due_paise) is int and due_paise >= 0, "invalid_due")
    asof = utc(cutoff)
    prior = {}
    received_ids = set()
    replay_count = 0
    chain = "0" * 64
    for receipt in sorted(receipts, key=lambda r: (utc(r.received_at), r.receipt_id)):
        received_at = utc(receipt.received_at)
        if received_at > asof:
            break
        entry = receipt.posting
        occurred, posted = utc(entry.business_event_at), utc(entry.posted_at)
        require(receipt.receipt_id not in received_ids, "duplicate_transport_receipt_id")
        received_ids.add(receipt.receipt_id)
        require(
            entry.transaction_id == transaction_id
            and entry.kind in DIRECTIONS
            and type(entry.amount_paise) is int
            and entry.amount_paise > 0
            and occurred <= received_at
            and occurred <= posted,
            "invalid_ledger_receipt",
        )
        previous = prior.get(entry.posting_id)
        if previous is not None:
            require(previous == entry, "conflicting_posting_replay")
            replay_count += 1
        else:
            require(received_at <= posted, "posting_precedes_first_receipt")
            prior[entry.posting_id] = entry
        observed_receipt = asdict(receipt)
        # Receipt evidence should not assert the future posting time.
        observed_receipt["posting"].pop("posted_at")
        chain = digest({"previous": chain, "receipt": observed_receipt})
    included = sorted((p for p in prior.values() if utc(p.posted_at) <= asof), key=lambda p: p.posting_id)
    pending = sorted(set(prior) - {p.posting_id for p in included})
    amounts = {kind: sum(p.amount_paise for p in included if p.kind == kind) for kind in DIRECTIONS}
    net = sum(amounts[kind] * side for kind, side in DIRECTIONS.items())
    out = {
        "cutoff": iso(asof),
        "due_paise": due_paise,
        "net_paise": net,
        "signed_difference_paise": net - due_paise,
        "excess_paise": max(0, net - due_paise),
        "included_postings": [p.posting_id for p in included],
        "pending_postings": pending,
        "duplicate_deliveries": replay_count,
        "receipt_chain_sha256": chain,
        "posted_entries_sha256": digest([asdict(entry) for entry in included]),
    }
    out["snapshot_sha256"] = digest(out)
    return out


def _sql_compare(conn, records, expected, due):
    inputs = [{**asdict(r.posting), "received_at": r.received_at} for r in records]
    row = conn.execute(
        """
        WITH known AS (
            SELECT *
            FROM jsonb_to_recordset(%s::jsonb) AS r(
                posting_id text,transaction_id text,kind text,amount_paise bigint,
                received_at timestamptz,business_event_at timestamptz,posted_at timestamptz)
            WHERE transaction_id='T011' AND received_at<=%s::timestamptz
        ), unique_events AS (
            SELECT DISTINCT posting_id,kind,amount_paise,business_event_at,posted_at FROM known
        )
        SELECT coalesce(sum(CASE WHEN kind IN ('debit','credit_reversal')
                            THEN amount_paise ELSE -amount_paise END)
                 FILTER (WHERE posted_at<=%s::timestamptz),0)::bigint AS net,
               ((SELECT count(*) FROM known)-count(*)) AS duplicate_deliveries,
               count(*) FILTER (WHERE posted_at>%s::timestamptz) AS pending,
               count(*)-count(DISTINCT posting_id) AS conflicts
        FROM unique_events
        """,
        (Jsonb(inputs), expected["cutoff"], expected["cutoff"], expected["cutoff"]),
    ).fetchone()
    require(
        not row["conflicts"]
        and row["net"] == expected["net_paise"]
        and row["duplicate_deliveries"] == expected["duplicate_deliveries"]
        and row["pending"] == len(expected["pending_postings"]),
        "sql_reconstruction_mismatch",
    )
    return {**row, "signed_difference_paise": row["net"] - due, "cutoff": expected["cutoff"]}


def database_compare(conn, facts, records, snapshots):
    tx = conn.execute("""
        SELECT id,circle,plan,occurred_at,arrival_at,quantity,unit,deployed_version
        FROM transactions WHERE id='T011' AND batch_id='seed:usage'
        """).fetchone()
    require(
        tx is not None
        and tx["circle"] == "C07"
        and tx["plan"] == "R200"
        and tx["unit"] == "day"
        and tx["quantity"] == 1
        and iso(tx["occurred_at"]) == facts["event_at"]
        and iso(tx["arrival_at"]) == facts["arrival_at"]
        and tx["deployed_version"] == facts["deployed_tariff_version"],
        "db_cdr_mismatch",
    )
    rate = conn.execute(
        """
        SELECT approved_version,paise_per_unit,source_ref FROM tariffs
        WHERE circle=%s AND plan=%s AND valid_from<=%s AND valid_to>%s AND unit=%s
        """,
        (tx["circle"], tx["plan"], tx["occurred_at"], tx["occurred_at"], tx["unit"]),
    ).fetchall()
    require(
        len(rate) == 1
        and rate[0]["approved_version"] == facts["approved_tariff_version"]
        and rate[0]["paise_per_unit"] * tx["quantity"] == facts["approved_paise"]
        and rate[0]["source_ref"] == "R200.p2",
        "db_approved_tariff_mismatch",
    )
    postings = conn.execute(
        """
        SELECT id,kind,amount_paise,posted_at
        FROM ocs_postings WHERE transaction_id='T011' AND posted_at<=%s::timestamptz
        ORDER BY posted_at,id
        """,
        (snapshots["close"]["cutoff"],),
    ).fetchall()
    require(
        len(postings) == 1
        and postings[0]["kind"] == "debit"
        and postings[0]["amount_paise"] == facts["standalone_debit_paise"]
        and iso(postings[0]["posted_at"]) == iso(records[0].posting.posted_at),
        "db_closed_postings_mismatch",
    )
    current = conn.execute("""
        SELECT count(*) FILTER(WHERE kind='prior_credit') AS prior_refund_rows,
               coalesce(sum(credit_paise) FILTER(WHERE kind='prior_credit'),0)::bigint AS prior_refund_paise,
               coalesce(sum(credit_paise) FILTER(WHERE kind<>'prior_credit'),0)::bigint AS workflow_delta_paise
        FROM simulator_postings WHERE transaction_id='T011'
        """).fetchone()
    require(
        0 <= current["prior_refund_rows"] <= 1
        and current["prior_refund_paise"] in (0, facts["late_credit_paise"]),
        "unexpected_simulator_prior_refund",
    )
    return {
        "read_only_synthetic_db": True,
        "application_usage_matches": True,
        "application_tariff_matches": True,
        "application_posted_cutoff_entries": [{**p, "posted_at": iso(p["posted_at"])} for p in postings],
        "application_cutoff_excess_paise": postings[0]["amount_paise"] - facts["approved_paise"],
        "application_current_workflow": current,
        "postgres_independent_checkpoints": {
            name: _sql_compare(conn, records, expected, facts["approved_paise"])
            for name, expected in snapshots.items()
        },
    }


def build_report(root=ROOT, conn=None):
    facts = original_facts(root)
    records = reconstruction(facts)
    close = utc(facts["release_history_cutoff"])
    scheduled = {
        "close": close,
        "after_receipt_before_post": close + timedelta(minutes=1),
        "after_late_credit": close + timedelta(minutes=2),
        "after_late_credit_replay": close + timedelta(minutes=3),
    }
    snapshots = {
        name: reconcile(
            records, transaction_id=facts["record_id"], due_paise=facts["approved_paise"], cutoff=cutoff
        )
        for name, cutoff in scheduled.items()
    }
    with (root / "eval/cases.tsv").open(encoding="utf-8", newline="") as stream:
        matches = [r for r in csv.DictReader(stream, delimiter="\t") if r["id"] == "B08"]
    require(
        len(matches) == 1
        and matches[0]["fact"] == "excess_paise"
        and int(matches[0]["value"]) == snapshots["close"]["excess_paise"],
        "frozen_b08_comparison_mismatch",
    )
    return {
        "case": "B08",
        "original_facts": facts,
        "close_inputs_are_synthetic_assumptions": {
            "close": "Uses the release-history cutoff as a rehearsal watermark. The original does not assert a ledger close.",
            "debit": "Synthetic debit receipt and posting equal the known CDR arrival time; the original has no posting times.",
            "refund": "Synthetic business event precedes the watermark but receipt and posting are later. Amount and reference are backed by the separate cohort fixture.",
            "delivery": "Duplicate transmissions are synthetic; only one posting per logical ID enters the ledger.",
        },
        "receipts": [asdict(r) for r in records],
        "checkpoints": snapshots,
        "database": database_compare(conn, facts, records, snapshots) if conn is not None else None,
        "frozen_match": True,
        "official_signed_cutoff_verified": False,
        "independent_validation": "not_performed",
        "hash_limitation": "Hashes identify these input and rehearsal bytes. They are not third-party signatures.",
    }


def local_dsn(path):
    require(
        path.is_file() and not path.is_symlink() and stat.S_IMODE(path.stat().st_mode) & 0o077 == 0,
        "private_connection_file_required",
    )
    allowed_files = {"admin.dsn", "runtime.dsn"}
    require(
        path.name in allowed_files and path.resolve().is_relative_to((ROOT / "private").resolve()),
        "private_connection_file_required",
    )
    info = conninfo_to_dict(path.read_text().strip())
    marker = path.parent / "socket.path"
    require(
        marker.is_file() and not marker.is_symlink() and stat.S_IMODE(marker.stat().st_mode) & 0o077 == 0,
        "dedicated_socket_marker_required",
    )
    host = Path(info.get("host", ""))
    require(
        set(info) == {"host", "port", "user", "dbname"}
        and info["dbname"] == "telecom_p9"
        and info["user"] in {"p9admin", "telecom_app"}
        and host.is_absolute()
        and not host.is_symlink()
        and host.is_dir()
        and host == Path(marker.read_text().strip())
        and host.parent.resolve() == Path("/private/tmp")
        and host.name.startswith("telecom-p9.socket.")
        and stat.S_IMODE(host.stat().st_mode) & 0o077 == 0
        and host.stat().st_uid == os.getuid()
        and not any(os.environ.get(key) for key in ("PGHOSTADDR", "PGSERVICE", "PGOPTIONS")),
        "dedicated_local_database_required",
    )
    return make_conninfo(**info, connect_timeout=3, sslmode="disable")


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--dsn-file", type=Path)
    parser.add_argument(
        "--output", type=Path, required=True, help="New report filename; existing files never overwritten"
    )
    args = parser.parse_args()
    if args.dsn_file:
        with connect(local_dsn(args.dsn_file), row_factory=dict_row) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            report = build_report(conn=conn)
    else:
        report = build_report()
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, sort_keys=True)
        stream.write("\n")


if __name__ == "__main__":
    main()
