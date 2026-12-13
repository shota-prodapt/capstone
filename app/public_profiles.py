"""Apply publisher aggregate distributions to generated records only."""

import json
import random
from datetime import datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

AGGREGATES = Path(__file__).with_name("public_aggregate_profile.json")
SEED = 42
CONTRACTS = {"monthly", "annual", "biennial"}
ACCESS = {"dsl", "fiber", "no_internet"}
INTENTS = {"billing", "payment", "refund"}


def _counts(record, expected_keys=None):
    if not isinstance(record, dict) or not record:
        raise ValueError("invalid_profile_weights")
    if expected_keys is not None and set(record) != expected_keys:
        raise ValueError("invalid_profile_keys")
    if any(type(n) is not int or n < 0 for n in record.values()) or sum(record.values()) == 0:
        raise ValueError("invalid_profile_weights")
    return record


def read_aggregates():
    payload = json.loads(AGGREGATES.read_text(encoding="utf-8"))
    if payload["profile_version"] != 1:
        raise ValueError("unexpected_profile_version")
    sources = payload["sources"]
    if set(sources) != {"ibm", "bitext", "milan"}:
        raise ValueError("unexpected_profile_sources")
    customer_counts = _counts(
        sources["ibm"]["contract_access_counts"], {f"{a}|{b}" for a in CONTRACTS for b in ACCESS}
    )
    complaint_counts = _counts(sources["bitext"]["intent_counts"], INTENTS)
    if (
        sources["ibm"]["status"] != "verified"
        or sum(customer_counts.values()) != sources["ibm"]["rows"]
        or sources["bitext"]["status"] != "verified"
        or sum(complaint_counts.values()) != sources["bitext"]["eligible_intent_rows"]
    ):
        raise ValueError("inconsistent_public_profile_provenance")
    if sources["milan"]["status"] not in {"verified", "blocked_required_guestbook"}:
        raise ValueError("unknown_milan_provenance")
    return sources


def _samples(rng, counts, count):
    choices = sorted(counts)
    return rng.choices(choices, weights=[counts[k] for k in choices], k=count)


def _traffic_rows(milan):
    if milan["status"] != "verified":
        return
    counts = _counts(
        milan["activity_weights"],
        {
            f"{day}|{area:02}|{hour:02}"
            for day in ("weekday", "weekend")
            for area in range(1, 13)
            for hour in range(24)
        },
    )
    rng = random.Random(SEED + 2)
    dates = [datetime(2026, 12, i).date() for i in range(2, 30)]
    days = {
        day_type: [d for d in dates if (d.weekday() < 5) == (day_type == "weekday")]
        for day_type in ("weekday", "weekend")
    }
    subscribers = {area: [i for i in range(110, 7001) if i % 12 + 1 == area] for area in range(1, 13)}
    for index, item in enumerate(_samples(rng, counts, 49_891), 1):
        day_type, region, hour = item.split("|")
        local = datetime.combine(
            rng.choice(days[day_type]), time(int(hour), rng.randrange(60)), ZoneInfo("Asia/Kolkata")
        )
        yield (index, rng.choice(subscribers[int(region)]), local.astimezone(timezone.utc))


def stage_profiles(conn):
    """Create transaction-local seed choices. Only sampled labels enter permanent tables."""
    sources = read_aggregates()
    conn.execute("""
        CREATE TEMP TABLE seed_customer_profiles(profile_index integer PRIMARY KEY,cadence text,access text) ON COMMIT DROP;
        CREATE TEMP TABLE seed_complaint_profiles(profile_index integer PRIMARY KEY,intent text) ON COMMIT DROP;
        CREATE TEMP TABLE seed_usage_profiles(profile_index integer PRIMARY KEY,subscriber int,event_time timestamptz) ON COMMIT DROP
        """)
    contracts = _samples(random.Random(SEED), sources["ibm"]["contract_access_counts"], 7000)
    intents = _samples(random.Random(SEED + 1), sources["bitext"]["intent_counts"], 5000)
    with conn.cursor() as cur:
        with cur.copy("COPY seed_customer_profiles FROM STDIN") as copy:
            for i, pair in enumerate(contracts, 1):
                copy.write_row((i, *pair.split("|")))
        with cur.copy("COPY seed_complaint_profiles FROM STDIN") as copy:
            for i, intent in enumerate(intents, 1):
                copy.write_row((i, intent))
        with cur.copy("COPY seed_usage_profiles FROM STDIN") as copy:
            for row in _traffic_rows(sources["milan"]):
                copy.write_row(row)
    return {name: source["status"] for name, source in sources.items()}
