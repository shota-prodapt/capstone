"""Verify publisher source bytes and write aggregate-only local training inputs."""
from argparse import ArgumentParser
from collections import Counter
import csv
from datetime import datetime, timezone
from hashlib import file_digest
import json
from pathlib import Path
from zoneinfo import ZoneInfo

IBM_REVISION = "1fd6fd70906479be1712e64cfc0ea89f58466629"
IBM_DIGEST = "16320c9c1ec72448db59aa0a26a0b95401046bef5d02fd3aeb906448e3055e91"
IBM_SOURCE = "https://github.com/IBM/telco-customer-churn-on-icp4d"
BITEXT_REVISION = "430d1a89bd93bd1fa23c16f29dd53e73f0087443"
BITEXT_DIGEST = "6f81102b0100b97b8468eb04368033a23206bf1fde9d53500d5806ec1001a434"
BITEXT_SOURCE = "https://huggingface.co/datasets/bitext/Bitext-customer-support-llm-chatbot-training-dataset"
MILAN_SOURCE = "https://doi.org/10.7910/DVN/EGZHFV"
MILAN = (
    ("milan-wednesday.tsv", "2013-11-06", 2674283, "1c4e7de6a559357560927796b5c63c06"),
    ("milan-saturday.tsv", "2013-11-09", 2674268, "ceee41ef748750475d57f16770b0abe0"),
)
CONTRACT = {"Month-to-month": "monthly", "One year": "annual", "Two year": "biennial"}
ACCESS = {"Fiber optic": "fiber", "DSL": "dsl", "No": "no_internet"}
INTENTS = {
    "check_invoice": "billing", "get_invoice": "billing",
    "check_payment_methods": "payment", "payment_issue": "payment",
    "check_refund_policy": "refund", "get_refund": "refund", "track_refund": "refund",
}


def digest(path, algorithm="sha256"):
    with path.open("rb") as stream:
        return file_digest(stream, algorithm).hexdigest()


def ibm(path):
    if digest(path) != IBM_DIGEST:
        raise ValueError("IBM source checksum mismatch")
    with path.open(encoding="utf-8-sig", newline="") as source:
        rows = csv.DictReader(source)
        if not {"Contract", "InternetService"}.issubset(rows.fieldnames or ()):
            raise ValueError("IBM source columns missing")
        groups = Counter(
            f"{CONTRACT[row['Contract']]}|{ACCESS[row['InternetService']]}" for row in rows
        )
    total = sum(groups.values())
    if total != 7043 or min(groups.values()) < 20:
        raise ValueError("IBM source totals unexpected")
    return {
        "status": "verified", "source": IBM_SOURCE, "revision": IBM_REVISION,
        "artifact": "data/Telco-Customer-Churn.csv", "sha256": IBM_DIGEST,
        "terms_ref": f"{IBM_SOURCE}/blob/{IBM_REVISION}/LICENSE",
        "terms_note": "IBM publisher repository carries Apache-2.0. Local profile contains only coarse joint aggregate counts.",
        "rows": total, "contract_access_counts": dict(groups),
    }


def bitext(path):
    if digest(path) != BITEXT_DIGEST:
        raise ValueError("Bitext source checksum mismatch")
    with path.open(encoding="utf-8-sig", newline="") as source:
        rows = csv.DictReader(source)
        if "intent" not in (rows.fieldnames or ()):
            raise ValueError("Bitext source intent column missing")
        group = Counter()
        total = 0
        for row in rows:
            total += 1
            if row["intent"] in INTENTS:
                group[INTENTS[row["intent"]]] += 1
    if total != 26872 or len(group) != 3 or min(group.values()) < 20:
        raise ValueError("Bitext source totals unexpected")
    return {
        "status": "verified", "source": BITEXT_SOURCE, "revision": BITEXT_REVISION,
        "sha256": BITEXT_DIGEST, "license": "CDLA-Sharing-1.0",
        "terms_ref": "https://cdla.dev/sharing-1-0/",
        "rows": total, "eligible_intent_rows": sum(group.values()), "intent_counts": dict(group),
        "terms_note": "Only category counts are persisted. No source instructions or answers are copied.",
    }


def milan(raw):
    manifest = {"source": MILAN_SOURCE, "revision": "1.3", "license": "ODbL-1.0",
                "terms_ref": "https://opendatacommons.org/licenses/odbl/1-0/",
                "published_artifacts": [{"date": date, "file_id": fid, "publisher_md5": md5}
                                        for _, date, fid, md5 in MILAN]}
    if not all((raw / name).is_file() for name, *_ in MILAN):
        return {**manifest, "status": "blocked_required_guestbook",
                "fallback": "Generated usage schedule until publisher-verified inputs are available"}
    weighted = Counter()
    rows_by_date = {}
    time_cache = {}
    clock = ZoneInfo("Europe/Rome")
    for name, date, fid, expected in MILAN:
        path = raw / name
        if digest(path, "md5") != expected:
            raise ValueError("Milan original fails publisher checksum")
        file_rows = 0
        with path.open(encoding="utf-8", newline="") as source:
            for row in csv.reader(source, delimiter="\t"):
                if len(row) != 8:
                    raise ValueError("Milan original row length invalid")
                cell = int(row[0]) - 1
                if not 0 <= cell < 10000:
                    raise ValueError("Milan source grid ID invalid")
                stamp = row[1]
                if stamp not in time_cache:
                    time_cache[stamp] = datetime.fromtimestamp(int(stamp) / 1000, timezone.utc).astimezone(clock)
                when = time_cache[stamp]
                if when.date().isoformat() != date:
                    continue
                # Convert the publisher 100x100 activity grid into 12 coarse
                # bins mapped to fictional regions by the synthetic generator.
                x, y = divmod(cell, 100)
                area = 1 + min(2, x * 3 // 100) * 4 + min(3, y * 4 // 100)
                sms = sum(float(part or 0) for part in row[3:5])
                if not 0 <= sms < 1_000_000:
                    raise ValueError("Milan original activity value invalid")
                weighted[f"{'weekday' if when.weekday()<5 else 'weekend'}|{area:02}|{when.hour:02}"] += sms
                file_rows += 1
        rows_by_date[date] = {"local_date_rows": file_rows, "sha256": digest(path)}
        if file_rows < 100_000:
            raise ValueError("Milan original has too few in-date observations")
    return {**manifest, "status": "verified", "processed_artifacts": rows_by_date,
            "activity_weights": {k: round(v / sum(weighted.values()) * 1_000_000) for k, v in weighted.items()},
            "aggregation": "Hourly SMS in+out volume by 12 coarse spatial bins, Europe/Rome, sample days only"}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--raw-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    sources = {
        "ibm": ibm(args.raw_dir / "ibm.csv"),
        "bitext": bitext(args.raw_dir / "bitext.csv"),
        "milan": milan(args.raw_dir),
    }
    args.output.write_text(json.dumps({"profile_version": 1, "sources": sources},
                                     sort_keys=True, indent=2) + "\n", encoding="utf-8")
    print(" ".join(f"{name}={info['status']}" for name, info in sources.items()))


if __name__ == "__main__":
    main()
