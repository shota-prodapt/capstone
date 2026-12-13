"""Export or validate a private, full-volume synthetic Phase 9 dataset from a read-only snapshot."""

import csv
import json
from argparse import ArgumentParser
from datetime import timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from hashlib import file_digest
from pathlib import Path

from psycopg import connect
from psycopg.rows import dict_row
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app import data
from app.public_profiles import AGGREGATES

COMPLAINTS = {
    "billing": "Please explain this bill.",
    "payment": "Please confirm the recharge was posted.",
    "refund": "Please check whether a refund has settled.",
}
SERVICE_TEXT = {
    "day": "Roaming day pass",
    "minute": "Voice minute",
    "message": "SMS message",
    "megabyte": "Data megabyte",
    "purchase": "Plan purchase",
    "event": "Rated event",
}


def timestamp(value):
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def require(condition, code):
    if not condition:
        raise ValueError(code)


def write_csv(path, fields, rows):
    with path.open("w", encoding="ascii", newline="") as out:
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(fields)
        writer.writerows(rows)


def _usage_files(conn, out):
    rows = conn.execute("""
        SELECT id,subscriber_token,service,occurred_at,arrival_at,quantity,unit,circle,plan,actual_paise
        FROM transactions WHERE batch_id='seed:usage' ORDER BY id
        """)
    with (
        (out / "usage.csv").open("w", encoding="ascii", newline="") as csv_out,
        (out / "usage.fw").open("w", encoding="ascii", newline="") as fw_out,
    ):
        writer = csv.writer(csv_out, lineterminator="\n")
        writer.writerow(data.FIELDS)
        for index, row in enumerate(rows, 1):
            fields = (
                row["id"],
                row["subscriber_token"],
                row["service"],
                timestamp(row["occurred_at"]),
                timestamp(row["arrival_at"]),
                str(row["quantity"]),
                row["unit"],
                row["circle"],
                row["plan"],
                str(row["actual_paise"]),
                f"SRC{index:06}",
            )
            require(
                all(len(v) <= width for v, width in zip(fields, data.FULL_DATA_WIDTHS, strict=True)),
                "source_width_overflow",
            )
            writer.writerow(fields)
            fw_out.write(
                "".join(v.ljust(width) for v, width in zip(fields, data.FULL_DATA_WIDTHS, strict=True)) + "\n"
            )


def _complaint_files(conn, out):
    records = conn.execute("""
        SELECT id,subscriber_token,intent,body,received_at
        FROM complaints WHERE batch_id='seed:complaints' ORDER BY id
        """)
    with (
        (out / "complaints.txt").open("w", encoding="ascii", newline="") as text_out,
        (out / "complaints.mbox").open("w", encoding="ascii", newline="") as email_out,
    ):
        writer = csv.writer(text_out, delimiter="\t", lineterminator="\n")
        writer.writerow(("id", "subscriber_token", "intent", "received_at", "body"))
        for row in records:
            approved = COMPLAINTS.get(row["intent"])
            require(approved and approved == row["body"], "non_seed_complaint_content")
            when = timestamp(row["received_at"])
            writer.writerow((row["id"], row["subscriber_token"], row["intent"], when, approved))
            msg = EmailMessage(policy=policy.SMTP.clone(linesep="\n"))
            msg["From"] = "fixture@synthetic.invalid"
            msg["To"] = "billing@synthetic.invalid"
            msg["Subject"] = row["intent"]
            msg["X-Synthetic-Id"] = row["id"]
            msg["X-Received-At"] = when
            msg.set_content(approved)
            email_out.write(f"From fixture@synthetic.invalid {when}\n" + msg.as_string() + "\n")


def _pdf(path, lines):
    pdf = PdfWriter()
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    for line in lines:
        page = pdf.add_blank_page(width=612, height=792)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        text = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 11 Tf 65 710 Td ({text}) Tj ET".encode("ascii"))
        page[NameObject("/Contents")] = stream
    with path.open("wb") as out:
        pdf.write(out)


def _tariff_files(conn, out):
    docs = conn.execute("""
        SELECT t.id,t.page,t.plan,t.version,a.circle,a.unit,a.paise_per_unit,a.valid_from
        FROM tariff_documents t JOIN LATERAL (
            SELECT a.* FROM tariffs a WHERE a.plan=t.plan AND a.approved_version=t.version AND a.source_ref=t.id
            ORDER BY a.circle LIMIT 1
        ) a ON true
        WHERE t.batch_id='seed:tariff_documents' ORDER BY t.id
        """).fetchall()
    require(len(docs) == data.SOURCE_TOTALS["tariff_documents"], "tariff_approval_coverage")
    for row in docs:
        require(data.RECORD_ID.fullmatch(row["id"]) is not None, "invalid_tariff_document_identifier")
        amount, fraction = divmod(row["paise_per_unit"], 100)
        plan, version, unit = row["plan"], row["version"], row["unit"]
        start = row["valid_from"].astimezone(timezone.utc).strftime("%d %b %Y")
        cover = f"Synthetic tariff {plan} | {row['circle']} | Effective {start} IST"
        charge = f"{plan} {version} | {SERVICE_TEXT[unit]} | INR {amount}.{fraction:02d} per {unit}"
        _pdf(out / "tariffs" / (row["id"] + ".pdf"), [cover] * (row["page"] - 1) + [charge])


def _extra_files(conn, out):
    subs = conn.execute("""
        SELECT token,circle,contract_plan,contract_cadence,access_profile
        FROM subscribers WHERE batch_id='seed:subscribers' ORDER BY token
        """)
    write_csv(
        out / "subscribers.csv",
        (
            "subscriber_token",
            "synthetic_msisdn",
            "circle",
            "contract_plan",
            "contract_cadence",
            "access_profile",
        ),
        (
            (
                r["token"],
                f"SYN+9100000{int(r['token'].split('-')[1]):05}",
                r["circle"],
                r["contract_plan"],
                r["contract_cadence"],
                r["access_profile"],
            )
            for r in subs
        ),
    )

    recharges = conn.execute("""
        SELECT id AS recharge_id,subscriber_token,channel,amount_paise,balance_before_paise,
               balance_after_paise,posted_at FROM recharges
        WHERE batch_id='seed:recharges' ORDER BY id
        """).fetchall()
    for row in recharges:
        row["timestamp"] = timestamp(row.pop("posted_at"))
    (out / "recharges.json").write_text(json.dumps(recharges, sort_keys=True) + "\n", encoding="ascii")

    for name, provenance in (("ocs.csv", "source"), ("simulator-coverage.csv", "simulation_completion")):
        ledger = conn.execute(
            """
            SELECT id,transaction_id,kind,amount_paise,posted_at FROM ocs_postings WHERE provenance=%s ORDER BY id
            """,
            (provenance,),
        )
        write_csv(
            out / name,
            ("posting_id", "record_id", "kind", "amount_paise", "posted_at"),
            (
                (r["id"], r["transaction_id"], r["kind"], r["amount_paise"], timestamp(r["posted_at"]))
                for r in ledger
            ),
        )
    with (out / "mediation.log").open("w", encoding="ascii", newline="") as stream:
        for r in conn.execute("""
            SELECT id,transaction_id,status,occurred_at FROM mediation_events
            WHERE batch_id='seed:mediation_events' ORDER BY id
            """):
            stream.write(
                f"{timestamp(r['occurred_at'])} {r['transaction_id']} {r['status'].upper()} {r['id']}\n"
            )
    labels = conn.execute("""
        SELECT id,incident_id,transaction_id,kind FROM correlated_alarms ORDER BY incident_id,id
        """)
    write_csv(
        out / "evaluation-only" / "alarm-labels.csv",
        ("alarm_id", "gt_incident_id", "source_record_id", "kind"),
        ((r["id"], r["incident_id"], r["transaction_id"], r["kind"]) for r in labels),
    )
    affected = conn.execute("""
        SELECT a.id,f.incident_id FROM finance_scope_transactions f
        JOIN evidenced_source_assessment a ON a.id=f.transaction_id
        WHERE NOT f.is_control AND a.expected_paise IS NOT NULL AND a.actual_paise IS NOT NULL
          AND a.actual_paise<>a.expected_paise ORDER BY f.incident_id,a.id
        """)
    write_csv(
        out / "evaluation-only" / "usage-labels.csv",
        ("record_id", "gt_incident_id"),
        ((r["id"], r["incident_id"]) for r in affected),
    )


def _csv_rows(path, key):
    with path.open(encoding="ascii", newline="") as stream:
        rows = list(csv.DictReader(stream))
    require(len({row[key] for row in rows}) == len(rows), "duplicate_source_identifier")
    return rows


def verify(out):
    subjects = _csv_rows(out / "subscribers.csv", "subscriber_token")
    tokens = {r["subscriber_token"] for r in subjects}
    require(
        all(
            r["synthetic_msisdn"].startswith("SYN+9100000")
            and data.PSEUDONYM.fullmatch(r["subscriber_token"])
            for r in subjects
        ),
        "non_synthetic_subscriber",
    )
    cdrs = _csv_rows(out / "usage.csv", "record_id")
    source_ids = set()
    with (out / "usage.fw").open(encoding="ascii") as fixed:
        for row, text in zip(cdrs, fixed, strict=True):
            cdr_id, csv_row = data._usage(row)
            require(csv_row == data._usage(data._fixed_width(text.rstrip("\n")))[1], "usage_format_mismatch")
            require(csv_row["subscriber_token"] in tokens, "unknown_subscriber")
            source_ids.add(cdr_id)

    recharges = json.loads((out / "recharges.json").read_text(encoding="ascii"))
    for row in recharges:
        _, normalized = data._recharge(row)
        require(normalized["subscriber_token"] in tokens, "unknown_recharge_subscriber")
    require(len({r["recharge_id"] for r in recharges}) == len(recharges), "duplicate_recharge")
    with (out / "mediation.log").open(encoding="ascii") as source:
        mediation = [data._mediation(line)[1] for line in source]
    require(all(e["transaction_id"] in source_ids for e in mediation), "unknown_mediation_transaction")
    with (out / "complaints.txt").open(encoding="ascii", newline="") as source:
        complaints = list(csv.DictReader(source, delimiter="\t"))
    raw_email = (out / "complaints.mbox").read_bytes()
    messages = []
    for message in raw_email.split(b"From fixture@synthetic.invalid ")[1:]:
        _, body = message.split(b"\n", 1)
        messages.append(BytesParser(policy=policy.default).parsebytes(body))
    email_count = len(messages)
    require(len(complaints) == email_count, "complaint_format_mismatch")
    for text, email in zip(complaints, messages, strict=True):
        require(
            text["subscriber_token"] in tokens
            and text["body"] == COMPLAINTS.get(text["intent"])
            and email["X-Synthetic-Id"] == text["id"]
            and email["Subject"] == text["intent"]
            and email["X-Received-At"] == text["received_at"]
            and email.get_content().strip() == text["body"],
            "complaint_email_content_mismatch",
        )

    pdf_paths = sorted((out / "tariffs").glob("*.pdf"))
    for path in pdf_paths:
        statements = [data._tariff(page, i, sha(path))[1] for i, page in enumerate(PdfReader(path).pages, 1)]
        require(sum("amount_paise" in s for s in statements) == 1, "tariff_pdf_clause_missing")

    postings = _csv_rows(out / "ocs.csv", "posting_id")
    coverage = _csv_rows(out / "simulator-coverage.csv", "posting_id")
    require(
        all(p["record_id"] in source_ids and int(p["amount_paise"]) > 0 for p in postings + coverage),
        "invalid_ledger_source",
    )
    labels = _csv_rows(out / "evaluation-only" / "alarm-labels.csv", "alarm_id")
    alarm_count = {
        incident: sum(r["gt_incident_id"] == incident for r in labels)
        for incident in sorted({r["gt_incident_id"] for r in labels})
    }
    require(len(alarm_count) == 5 and min(alarm_count.values()) >= 100, "scenario_alarm_coverage")
    affected = _csv_rows(out / "evaluation-only" / "usage-labels.csv", "record_id")
    usage_labels = {
        incident: sum(r["gt_incident_id"] == incident for r in affected) for incident in alarm_count
    }
    require(
        usage_labels == {"INC-42": 100, "INC-43": 1, "INC-44": 1, "INC-45": 2, "INC-46": 3}
        and all(r["record_id"] in source_ids for r in affected),
        "scenario_label_coverage",
    )
    require(
        any(r["record_id"] == "T100" and r["gt_incident_id"] == "INC-42" for r in affected)
        and not any(r["source_record_id"] == "T100" for r in labels),
        "silent_control_label_missing",
    )
    actual = {
        "subscribers": len(subjects),
        "usage": len(cdrs),
        "recharges": len(recharges),
        "complaints": len(complaints),
        "tariff_documents": len(pdf_paths),
        "mediation_events": len(mediation),
        "ocs_postings": len(postings),
    }
    require(actual == data.SOURCE_TOTALS, "unexpected_dataset_totals")
    return {
        "nominal_source_counts": actual,
        "nominal_total": sum(actual.values()),
        "derived_simulator_postings": len(coverage),
        "evaluation_alarms": alarm_count,
        "evaluation_labeled_usage": usage_labels,
        "representation_counts": {
            "usage_csv": len(cdrs),
            "usage_fixed_width": len(cdrs),
            "complaint_text": len(complaints),
            "complaint_email": email_count,
        },
    }


def export(conn, out):
    require(not out.exists() and not out.is_symlink(), "output_directory_must_be_new")
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    source = conn.execute("SELECT id,sha256 FROM source_batches WHERE id=%s", (data.SEED_VERSION,)).fetchone()
    require(source is not None, "v4_synthetic_seed_required")
    out.mkdir(mode=0o700)
    (out / "tariffs").mkdir(mode=0o700)
    (out / "evaluation-only").mkdir(mode=0o700)
    _usage_files(conn, out)
    _complaint_files(conn, out)
    _tariff_files(conn, out)
    _extra_files(conn, out)
    profiles = json.loads(AGGREGATES.read_text(encoding="utf-8"))["sources"]
    result = {
        **verify(out),
        "seed": dict(source),
        "aggregate_sha256": sha(AGGREGATES),
        "source_profile_states": {name: row["status"] for name, row in profiles.items()},
        "artifacts": {str(p.relative_to(out)): sha(p) for p in sorted(out.rglob("*")) if p.is_file()},
    }
    (out / "manifest.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="ascii")
    return result


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("export", "verify"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("--dsn-file", type=Path)
    args = parser.parse_args()
    if args.mode == "export":
        if args.dsn_file is None:
            parser.error("--dsn-file is required for a read-only snapshot export")
        with connect(args.dsn_file.read_text(encoding="utf-8").strip(), row_factory=dict_row) as conn:
            result = export(conn, args.directory)
    else:
        result = verify(args.directory)
        manifest = json.loads((args.directory / "manifest.json").read_text())
        actual = {
            str(p.relative_to(args.directory)): sha(p)
            for p in sorted(args.directory.rglob("*"))
            if p.is_file() and p != args.directory / "manifest.json"
        }
        require(actual == manifest["artifacts"], "dataset_checksum_mismatch")
        require(all(manifest[k] == v for k, v in result.items()), "dataset_manifest_count_mismatch")
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
