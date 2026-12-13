"""Phase 8 probes. Single synthetic roaming day only. No application writes."""
from datetime import datetime, timezone
import csv

WIDTHS = (6,24,8,20,20,6,4,6,6,10,12)
FIELDS = "record_id subscriber_token service start_time arrival_time duration_or_volume unit cell_cluster tariff_id rated_amount_paise correlation_id".split()


def utc(t):
    dt = datetime.fromisoformat(t.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Missing offset")
    return dt.astimezone(timezone.utc)


def read_usage(path):
    with path.open(encoding="ascii") as handle:
        if path.suffix == ".fw":
            line = handle.read().rstrip("\n")
            if len(line) != sum(WIDTHS):
                raise ValueError("Invalid width")
            start, row = 0, {}
            for field, width in zip(FIELDS, WIDTHS):
                row[field] = line[start:start+width].strip()
                start += width
        else:
            row, = csv.DictReader(handle)
    if set(row) != set(FIELDS) or not all(row.values()):
        raise ValueError("Invalid schema")
    for field in ("duration_or_volume", "rated_amount_paise"):
        if not row[field].isdigit():
            raise ValueError("Invalid quantity or amount")
        row[field] = int(row[field])
    for field in ("start_time", "arrival_time"):
        row[field] = utc(row[field])
    if row["arrival_time"] < row["start_time"]:
        raise ValueError("Clock inversion")
    return row


def dedup(records, key):
    unique = {}
    for record in records:
        if unique.setdefault(record[key], record) != record:
            raise ValueError("Conflicting replay")
    return list(unique.values())


def valid_paise(amount):
    # bool subclasses int. Reject it before comparisons and deduplication.
    return type(amount) is int and 0 <= amount < 2**63


def reconcile_usage(row, source):
    if type(row["duration_or_volume"]) is not int or row["duration_or_volume"] <= 0:
        raise ValueError("Invalid quantity")
    entries = source["approved"] + source["ledger"] + [source["deployment"]]
    if not valid_paise(row["rated_amount_paise"]) or any(not valid_paise(e["paise"]) for e in entries):
        raise ValueError("Invalid monetary magnitude")
    applicable = [rate for rate in source["approved"]
                  if rate["plan"] == row["tariff_id"]
                  and utc(rate["start"]) <= row["start_time"] < utc(rate["end"])]
    contract = source["contract"]
    if (len(applicable) != 1 or row["subscriber_token"] != contract["subscriber_token"]
            or row["tariff_id"] != contract["plan"] or contract["circle"] != "C07"
            or (row["service"],row["unit"],row["duration_or_volume"]) != ("roaming","day",1)):
        return None
    signs = {"debit":1,"cancel":-1,"credit":-1,"credit_reversal":1}
    ledger = [entry for entry in dedup(source["ledger"],"posting_id") if entry["tx"] == row["record_id"]]
    # The original single-case fixture contains posted entries without a status.
    if any(entry.get("status", "posted") != "posted" for entry in ledger):
        return None
    if not any(e["kind"] == "debit" for e in ledger):
        return None
    return sum(signs[e["kind"]]*e["paise"] for e in ledger) - applicable[0]["paise"]


def check_proposal(delta, amount, approved):
    """Minimal negative guard for a proposed posting. No ledger implementation."""
    if (not valid_paise(delta) or not valid_paise(amount)
            or approved is not True or not 0 < amount <= delta):
        raise PermissionError("Hold")
    return amount
