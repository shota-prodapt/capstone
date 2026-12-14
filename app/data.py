"""PostgreSQL migrations, deterministic synthetic sources, and registered source intake."""

import csv
import json
import logging
import os
import re
import stat
from argparse import ArgumentParser
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path
from time import perf_counter
from zlib import error as CompressionError

from psycopg import connect
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from . import additional_controls
from .public_profiles import AGGREGATES, stage_profiles

# Parser diagnostics may quote untrusted document text. The intake owns fixed error codes.
logging.getLogger("pypdf").setLevel(logging.CRITICAL + 1)


SCHEMA = Path(__file__).with_name("schema.sql")
SEED_VERSION = "phase9-synthetic-v4"
SEED_LOCK = 8926409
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
WIDTHS = (6, 24, 8, 20, 20, 6, 4, 6, 6, 10, 12)
FULL_DATA_WIDTHS = (18, 24, 8, 20, 20, 8, 8, 12, 6, 14, 12)
FORMATS = {
    "usage": {".csv", ".fw"},
    "recharge": {".json"},
    "tariff": {".pdf"},
    "mediation": {".log"},
}
FILE_LIMIT = 32 * 1024 * 1024
RECORD_ID = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,47}")
PSEUDONYM = re.compile(
    r"(?i)(?:98XX-CIRCLE[0-9]{2}-SUB_[0-9]{3,6}|syn-[A-Z][A-Z0-9-]{0,20}|tok_[A-Za-z0-9_-]{8,36}|SUB-[0-9]{3,6}|91~[a-z0-9]{12,32}|p91_C[0-9]{2}_[a-f0-9]{24})"
)
COARSE_CELL = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,11}")
SOURCE_TOTALS = {
    "subscribers": 7000,
    "usage": 50000,
    "recharges": 10000,
    "complaints": 5000,
    "tariff_documents": 30,
    "mediation_events": 10000,
    "ocs_postings": 17970,
}


def install(conn):
    conn.execute(SCHEMA.read_text(encoding="utf-8"))
    conn.execute(additional_controls.SCHEMA)


def seed(conn):
    """Populate a disposable demonstration database without touching imported batches."""
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (SEED_LOCK,))
    profile_digest = sha256(AGGREGATES.read_bytes()).hexdigest()
    marker = conn.execute("SELECT sha256 FROM source_batches WHERE id = %s", (SEED_VERSION,)).fetchone()
    if marker:
        expected = sha256(f"{SEED_VERSION}|marker|0|{profile_digest}".encode()).hexdigest()
        if marker["sha256"] != expected:
            raise ValueError("seed_upgrade_requires_fresh_simulator")
        return False
    if conn.execute(
        "SELECT 1 FROM source_batches WHERE id IN ('phase9-synthetic-v1','phase9-synthetic-v2','phase9-synthetic-v3')"
    ).fetchone():
        raise ValueError("seed_upgrade_requires_fresh_simulator")
    stage_profiles(conn)
    generated = {"marker": 0, **SOURCE_TOTALS}
    with conn.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO source_batches
                (id, source, sha256, source_version, expected_rows, accepted_rows)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            [
                (
                    SEED_VERSION if source == "marker" else "seed:" + source,
                    "generated:" + source,
                    sha256(f"{SEED_VERSION}|{source}|{count}|{profile_digest}".encode()).hexdigest(),
                    SEED_VERSION,
                    count,
                    count,
                )
                for source, count in generated.items()
            ],
        )
    conn.execute(
        """
        INSERT INTO incidents (id,title,circle,plan,cause,severity,status,occurred_at,cutoff_at) VALUES
        ('INC-42','Roaming tariff deployment mismatch','C07','R200','tariff_error','critical','investigating',
            '2026-12-10 00:30:00+00','2026-12-10 00:35:00+00'),
        ('INC-43','Duplicate plan purchase debit','C08','D199','duplicate_charging','high','investigating',
            '2026-12-09 00:30:00+00','2026-12-09 00:35:00+00'),
        ('INC-44','Mediation forwarding gap','C09','M080','mediation_drop','high','investigating',
            '2026-12-11 00:30:00+00','2026-12-11 00:35:00+00'),
        ('INC-45','Partner settlement discrepancy','C10','P060','partner_gap','medium','investigating',
            '2026-12-12 00:30:00+00','2026-12-12 00:35:00+00'),
        ('INC-46','Campaign eligibility review','C11','F050','fraud','medium','investigating',
            '2026-12-13 00:30:00+00','2026-12-13 00:35:00+00');

        INSERT INTO subscribers (token,circle,contract_plan,batch_id,contract_cadence,access_profile)
        SELECT 'SUB-' || lpad(i::text,5,'0'),
            CASE WHEN i <= 101 THEN 'C07' WHEN i = 102 THEN 'C08'
                 WHEN i = 103 THEN 'C08' WHEN i = 104 THEN 'C09'
                 WHEN i <= 106 THEN 'C10' WHEN i <= 109 THEN 'C11'
                 ELSE 'C' || lpad((1+i%12)::text,2,'0') END,
            CASE WHEN i <= 102 THEN 'R200' WHEN i = 103 THEN 'D199'
                 WHEN i = 104 THEN 'M080' WHEN i <= 106 THEN 'P060'
                 WHEN i <= 109 THEN 'F050' ELSE 'S010' END,
            'seed:subscribers',p.cadence,p.access
        FROM generate_series(1,7000) AS i JOIN seed_customer_profiles p ON p.profile_index=i;

        INSERT INTO tariffs (plan,circle,approved_version,paise_per_unit,unit,valid_from,valid_to,source_ref)
        SELECT plan,circle,version,price,unit,
            '2026-12-01 00:00:00+00','2027-01-01 00:00:00+00',ref
        FROM (VALUES
            ('R200','C07','v3',20000,'day','R200.p2'),
            ('R200','C08','v3',20000,'day','R200.p2'),
            ('D199','C08','v1',19900,'purchase','D199.p3'),
            ('M080','C09','v1',8000,'event','M080.p1'),
            ('P060','C10','v1',6000,'event','P060.p1'),
            ('F050','C11','v1',5000,'event','F050.p1')
        ) AS t(plan,circle,version,price,unit,ref);
        INSERT INTO tariffs
        SELECT 'S010','C' || lpad(i::text,2,'0'),'v1',100,'message',
            '2026-12-01 00:00:00+00','2027-01-01 00:00:00+00','S010.p1'
        FROM generate_series(1,12) AS i;
        INSERT INTO deployments VALUES
        ('DEP-R200-C07-v3','C07','R200','v3',20000,'2026-12-01 00:00:00+00','R200.p2'),
        ('DEP-R200-C07-v4','C07','R200','v4',25000,'2026-12-10 00:30:00+00','C07.change'),
        ('DEP-R200-C08-v3','C08','R200','v3',20000,'2026-12-01 00:00:00+00','R200.p2');
        INSERT INTO deployments
        SELECT 'DEP-S010-C'||lpad(i::text,2,'0')||'-v1','C'||lpad(i::text,2,'0'),'S010','v1',
            100,'2026-12-01 00:00:00+00','S010.deploy.v1'
        FROM generate_series(1,12) AS i;

        INSERT INTO transactions
            (id,incident_id,subscriber_token,circle,plan,occurred_at,arrival_at,service,
             quantity,unit,approved_version,deployed_version,expected_paise,actual_paise,
             initial_credit_paise,opening_paise,batch_id)
        SELECT 'T' || lpad(i::text,3,'0'),'INC-42','SUB-' || lpad(i::text,5,'0'),
            CASE WHEN i = 102 THEN 'C08' ELSE 'C07' END,'R200',
            CASE WHEN i <= 100 THEN '2026-12-10 00:31:00+00'::timestamptz
                ELSE '2026-12-10 00:40:00+00'::timestamptz END,
            CASE WHEN i <= 100 THEN '2026-12-10 00:33:00+00'::timestamptz
                ELSE '2026-12-10 00:42:00+00'::timestamptz END,
            'roaming',1,'day','v3',CASE WHEN i <= 100 THEN 'v4' ELSE 'v3' END,
            20000,CASE WHEN i <= 100 THEN 25000 ELSE 20000 END,
            CASE WHEN i <= 10 THEN 5000 ELSE 0 END,50000,'seed:usage'
        FROM generate_series(1,102) AS i;

        INSERT INTO transactions
            (id,incident_id,subscriber_token,circle,plan,occurred_at,arrival_at,service,
             quantity,unit,approved_version,deployed_version,expected_paise,actual_paise,
             opening_paise,source_status,batch_id)
        SELECT s.id, i.id,s.token,i.circle,i.plan,i.occurred_at+interval '1 minute',
            i.occurred_at+interval '2 minutes',s.service,1,s.unit,'v1','v1',
            s.expected,s.actual,s.opening,s.source_status,'seed:usage'
        FROM (VALUES
            ('P8','INC-43','SUB-00103','purchase','purchase',19900,39800,50000,'posted'),
            ('M9','INC-44','SUB-00104','voice','event',8000,0,50000,'missing_forward'),
            ('PARTNER1','INC-45','SUB-00105','data','event',6000,0,50000,'partner_missing'),
            ('PARTNER2','INC-45','SUB-00106','data','event',6000,0,50000,'partner_missing'),
            ('CAMPAIGN1','INC-46','SUB-00107','data','event',5000,0,50000,'ineligible_free'),
            ('CAMPAIGN2','INC-46','SUB-00108','data','event',5000,0,50000,'ineligible_free'),
            ('CAMPAIGN3','INC-46','SUB-00109','data','event',5000,0,50000,'ineligible_free')
        ) AS s(id,incident_id,token,service,unit,expected,actual,opening,source_status)
        JOIN incidents i ON i.id=s.incident_id;

        INSERT INTO transactions
            (id,subscriber_token,circle,plan,occurred_at,arrival_at,service,quantity,unit,
             approved_version,deployed_version,expected_paise,actual_paise,opening_paise,
             source_status,batch_id)
        SELECT 'U' || lpad(i::text,5,'0'),s.token,s.circle,'S010',t.event_time,
            t.event_time + (1+i%5)*interval '1 minute','sms',1+i%12,'message',
            'v1','v1',(1+i%12)*100,(1+i%12)*100,50000,
            CASE WHEN i > 17856 THEN 'simulation_completion' ELSE 'posted' END, 'seed:usage'
        FROM generate_series(1,49891) AS i
        LEFT JOIN seed_usage_profiles p ON p.profile_index=i
        JOIN subscribers s ON s.token='SUB-' || lpad(coalesce(p.subscriber,110+i%6891)::text,5,'0')
        CROSS JOIN LATERAL (
            SELECT coalesce(p.event_time,'2026-12-01 00:00:00+00'::timestamptz+(i%6000)*interval '7 minutes') AS event_time
        ) t;

        INSERT INTO ocs_postings
        SELECT 'DEBIT-' || id,id,'debit',
            CASE WHEN id='P8' THEN 19900 ELSE actual_paise END,arrival_at
        FROM transactions WHERE (incident_id IS NOT NULL OR source_status='posted') AND actual_paise > 0;
        INSERT INTO ocs_postings (id,transaction_id,kind,amount_paise,posted_at)
        VALUES ('DEBIT-P8-2','P8','debit',19900,'2026-12-09 00:32:00+00');
        INSERT INTO ocs_postings
        SELECT 'CREDIT-' || id,id,'credit',initial_credit_paise,arrival_at+interval '1 minute'
        FROM transactions WHERE initial_credit_paise > 0;

        -- Additional OCS outputs cover otherwise unposted background rows.
        -- Derived simulator postings are counted separately from source inputs.
        INSERT INTO ocs_postings (id,transaction_id,kind,amount_paise,posted_at,provenance)
        SELECT 'SIM-DEBIT-'||t.id,t.id,'debit',applied.paise_per_unit*t.quantity,
            t.arrival_at,'simulation_completion'
        FROM transactions t
        JOIN LATERAL (
            SELECT d.paise_per_unit FROM deployments d
            WHERE d.plan=t.plan AND d.circle=t.circle AND d.activated_at<=t.occurred_at
            ORDER BY d.activated_at DESC,d.id
            LIMIT 1
        ) applied ON true
        WHERE t.incident_id IS NULL AND t.source_status='simulation_completion'
            AND applied.paise_per_unit>0;

        INSERT INTO alarms
        SELECT 'A42-'||lpad(i::text,3,'0'),'INC-42',
            CASE WHEN i <= 99 THEN 'T'||lpad(i::text,3,'0')
                ELSE 'T'||lpad((i-99)::text,3,'0') END,
            'C07',CASE WHEN i <= 99 THEN 'rating_delta' ELSE 'deployment_check' END,
            '2026-12-10 00:31:00+00'::timestamptz+i*interval '1 second',
            CASE WHEN i <= 99 THEN 'R200.p2' ELSE 'C07.change' END,'R200'
        FROM generate_series(1,120) AS i;
        INSERT INTO alarms
        SELECT 'CONTROL42-' || lpad(i::text,3,'0'),NULL,
            NULL,'C'||lpad((8+i%3)::text,2,'0'),
            'background_operational','2026-12-10 00:31:00+00'::timestamptz+i*interval '1 second',
            'OPERATION-'||i,'S010'
        FROM generate_series(1,40) AS i;
        INSERT INTO alarms
        SELECT 'A'||right(inc.id,2)||'-'||lpad(i::text,3,'0'),inc.id,
            CASE WHEN i=1 AND inc.id='INC-43' THEN 'P8'
                WHEN i=1 AND inc.id='INC-44' THEN 'M9'
                WHEN i<=2 AND inc.id='INC-45' THEN 'PARTNER'||i
                WHEN i<=3 AND inc.id='INC-46' THEN 'CAMPAIGN'||i
                ELSE NULL END,
            inc.circle,
            CASE WHEN (inc.id='INC-43' AND i=1) OR (inc.id='INC-44' AND i=1)
                    OR (inc.id='INC-45' AND i<=2) OR (inc.id='INC-46' AND i<=3)
                THEN inc.cause ELSE 'operational_control' END,
            inc.occurred_at+i*interval '2 seconds',inc.id||'.event.'||i,inc.plan
        FROM incidents inc CROSS JOIN generate_series(1,100) AS i
        WHERE inc.id<>'INC-42';

        INSERT INTO recharges
        SELECT 'RCH-'||lpad(i::text,5,'0'),
            CASE WHEN i=1 THEN 'SUB-00103' ELSE 'SUB-'||lpad((110+i%6891)::text,5,'0') END,
            (ARRAY['retail','wallet','partner'])[1+i%3],
            50000,CASE WHEN i=1 THEN 0 ELSE 10000 END,
            CASE WHEN i=1 THEN 50000 ELSE 60000 END,
            '2026-12-08 00:00:00+00'::timestamptz+i*interval '1 minute','seed:recharges'
        FROM generate_series(1,10000) AS i;
        INSERT INTO complaints
        SELECT 'COM-'||lpad(i::text,5,'0'),'SUB-'||lpad(i::text,5,'0'),
            p.intent,
            CASE p.intent WHEN 'billing' THEN 'Please explain this bill.'
                WHEN 'payment' THEN 'Please confirm the recharge was posted.'
                ELSE 'Please check whether a refund has settled.' END,
            '2026-12-01 00:00:00+00'::timestamptz+i*interval '5 minutes','seed:complaints'
        FROM generate_series(1,5000) AS i JOIN seed_complaint_profiles p ON p.profile_index=i;
        INSERT INTO mediation_events
        SELECT 'MED-'||lpad(i::text,5,'0'),
            CASE WHEN i<=2 THEN 'M9' ELSE 'U'||lpad(i::text,5,'0') END,
            CASE WHEN i=1 THEN 'received' WHEN i=2 THEN 'forward_failed' ELSE 'forwarded' END,
            CASE WHEN i<=2 THEN t.arrival_at+(i-1)*interval '1 minute'
                ELSE t.arrival_at+i%2*interval '1 minute' END,'seed:mediation_events'
        FROM generate_series(1,10000) AS i
        JOIN transactions t ON t.id=CASE WHEN i<=2 THEN 'M9' ELSE 'U'||lpad(i::text,5,'0') END;
        INSERT INTO tariff_documents VALUES
        ('R200.p2','Approved roaming day rate',2,'The approved roaming rate is INR 200 per day.',
            'R200','v3','seed:tariff_documents'),
        ('D199.p3','Confirmed purchase charge',3,'Each confirmed purchase costs INR 199 exactly once.',
            'D199','v1','seed:tariff_documents'),
        ('M080.p1','Mediation event rate',1,'The approved event rate is INR 80.',
            'M080','v1','seed:tariff_documents'),
        ('P060.p1','Partner settlement rate',1,'Approved transaction settlement rate is INR 60.',
            'P060','v1','seed:tariff_documents'),
        ('F050.p1','Campaign eligibility',1,'The standard rate is INR 50 when free eligibility is absent.',
            'F050','v1','seed:tariff_documents'),
        ('S010.p1','Standard messaging rate',1,'The approved standard messaging rate is INR 1 per message.',
            'S010','v1','seed:tariff_documents');
        INSERT INTO tariff_documents
        SELECT 'TARIFF-'||i,'Synthetic plan '||i,1,
            'Synthetic tariff reference for plan X'||i||'.','X'||i,'v1','seed:tariff_documents'
        FROM generate_series(7,30) AS i;

        INSERT INTO tariffs
        SELECT 'X'||i,'C01','v1',100+i,'message','2026-12-01 00:00:00+00',
            '2027-01-01 00:00:00+00','TARIFF-'||i
        FROM generate_series(7,30) AS i;

        INSERT INTO bill_cases VALUES ('CASE-42','INC-42','T011','care'),
            ('CASE-43','INC-43','P8','care'),('CASE-44','INC-44','M9','care')
        """
    )
    conn.execute(additional_controls.SEED)
    actual = conn.execute(
        """
        SELECT (SELECT count(*) FROM subscribers) AS subscribers,
            (SELECT count(*) FROM transactions) AS usage,
            (SELECT count(*) FROM recharges) AS recharges,
            (SELECT count(*) FROM complaints) AS complaints,
            (SELECT count(*) FROM tariff_documents) AS tariff_documents,
            (SELECT count(*) FROM mediation_events) AS mediation_events,
            (SELECT count(*) FROM ocs_postings WHERE provenance='source') AS ocs_postings
        """
    ).fetchone()
    if dict(actual) != SOURCE_TOTALS:
        raise RuntimeError(f"Synthetic source count mismatch: {actual}")
    return True


def _identifier(value, pattern=RECORD_ID):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError("invalid_identifier")
    return value


def _utc(value):
    if not isinstance(value, str):
        raise ValueError("invalid_timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("missing_timezone")
    return parsed.astimezone(timezone.utc).isoformat()


def _integer(value, *, maximum=2**63 - 1):
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError("invalid_integer")
    return value


def tokenize_subscriber(value, circle, key):
    """Transform an assigned synthetic Indian number before leaving intake."""
    import hmac

    if not isinstance(value, str) or not re.fullmatch(r"SYN\+91[0-9]{10}", value):
        raise ValueError("invalid_synthetic_number")
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("missing_token_key")
    if not isinstance(circle, str) or not re.fullmatch(r"C[0-9]{2}", circle):
        raise ValueError("invalid_circle")
    digest = hmac.new(key, f"subscriber/v1:{value}".encode("ascii"), sha256).hexdigest()
    return f"p91_{circle}_{digest[:24]}"


def coarsen_cell(value, circle):
    """Use a synthetic cell's operator and circle; omit the site/sector."""
    if not isinstance(value, str) or not re.fullmatch(r"SYN-[A-Z]{2}-C[0-9]{2}-[0-9]{5}", value):
        raise ValueError("invalid_synthetic_cell")
    if value.split("-")[2] != circle:
        raise ValueError("cell_circle_mismatch")
    return circle


def _usage(row, *, circle=None, token_key=None):
    if set(row) != set(FIELDS) or any(not isinstance(v, str) or not v for v in row.values()):
        raise ValueError("invalid_usage_schema")
    raw = dict(row)
    for field in ("record_id", "tariff_id", "correlation_id"):
        _identifier(raw[field])
    if raw["subscriber_token"].startswith("SYN+"):
        raw["subscriber_token"] = tokenize_subscriber(raw["subscriber_token"], circle or "", token_key)
    else:
        _identifier(raw["subscriber_token"], PSEUDONYM)
    if raw["cell_cluster"].startswith("SYN-"):
        raw["cell_cluster"] = coarsen_cell(raw["cell_cluster"], circle or "")
    else:
        _identifier(raw["cell_cluster"], COARSE_CELL)
    units = {
        "voice": {"sec", "min", "event"},
        "sms": {"msg", "message"},
        "data": {"kb", "mb", "event"},
        "roaming": {"day"},
        "purchase": {"purchase"},
    }
    if raw["unit"] not in units.get(raw["service"], set()):
        raise ValueError("invalid_service_unit")
    for field in ("start_time", "arrival_time"):
        raw[field] = _utc(raw[field])
    if raw["arrival_time"] < raw["start_time"]:
        raise ValueError("clock_inversion")
    for field, maximum in (("duration_or_volume", 2**31 - 1), ("rated_amount_paise", 2**63 - 1)):
        if not re.fullmatch(r"[0-9]{1,19}", raw[field]):
            raise ValueError("invalid_decimal_integer")
        raw[field] = _integer(int(raw[field]), maximum=maximum)
    if raw["duration_or_volume"] == 0:
        raise ValueError("invalid_quantity")
    return raw["record_id"], raw


def _recharge(row, *, circle=None, token_key=None):
    fields = {
        "recharge_id",
        "subscriber_token",
        "channel",
        "amount_paise",
        "balance_before_paise",
        "balance_after_paise",
        "timestamp",
    }
    if type(row) is not dict or set(row) != fields:
        raise ValueError("invalid_recharge_schema")
    raw = dict(row)
    _identifier(raw["recharge_id"])
    if isinstance(raw["subscriber_token"], str) and raw["subscriber_token"].startswith("SYN+"):
        raw["subscriber_token"] = tokenize_subscriber(raw["subscriber_token"], circle or "", token_key)
    else:
        _identifier(raw["subscriber_token"], PSEUDONYM)
    if raw["channel"] not in ("retail", "wallet", "partner"):
        raise ValueError("invalid_recharge_channel")
    for field in ("amount_paise", "balance_before_paise", "balance_after_paise"):
        _integer(raw[field])
    if raw["amount_paise"] == 0:
        raise ValueError("zero_recharge")
    raw["timestamp"] = _utc(raw["timestamp"])
    # Defer unmatched before/after snapshots to reconciliation. Other postings can exist.
    return raw["recharge_id"], raw


def _mediation(line):
    fields = line.split()
    if len(fields) != 4:
        raise ValueError("invalid_log_schema")
    timestamp, transaction, status, correlation = fields
    timestamp = _utc(timestamp)
    _identifier(transaction)
    _identifier(correlation)
    status = status.lower()
    if status not in {"received", "forwarded", "forward_failed"}:
        raise ValueError("invalid_forward_state")
    identifier = sha256(f"{timestamp}|{transaction}|{status}|{correlation}".encode()).hexdigest()
    return identifier, {
        "timestamp": timestamp,
        "transaction_id": transaction,
        "status": status,
        "correlation_id": correlation,
    }


def _tariff(page, number, file_hash):
    try:
        text = page.extract_text().strip()
    except (PyPdfError, CompressionError, AttributeError, IndexError):
        raise ValueError("invalid_tariff_page") from None
    # Project only typed tariff facts. Arbitrary PDF prose never enters staging.
    clause = re.fullmatch(
        r"([A-Z][A-Z0-9]{1,5}) (v[0-9]{1,4}) \| (Roaming day pass|Voice minute|SMS message|Data megabyte|Plan purchase|Rated event)"
        r" \| INR ([0-9]{1,8})\.([0-9]{2}) per (day|minute|message|megabyte|purchase|event)",
        text,
    )
    cover = re.fullmatch(
        r"Synthetic tariff ([A-Z][A-Z0-9]{1,5}) \| (C[0-9]{2}) \| Effective ([0-9]{2} [A-Z][a-z]{2} [0-9]{4}) IST",
        text,
    )
    if clause:
        plan, version, service, rupees, paise, unit = clause.groups()
        body = {
            "plan": plan,
            "version": version,
            "service": service,
            "unit": unit,
            "amount_paise": 100 * int(rupees) + int(paise),
        }
    elif cover:
        plan, circle, effective = cover.groups()
        body = {
            "plan": plan,
            "circle": circle,
            "effective": datetime.strptime(effective, "%d %b %Y").date().isoformat(),
        }
    else:
        raise ValueError("unrecognized_tariff_page")
    return f"{file_hash}:{number}", {"page": number, **body}


def _source_rows(source, extension, content):
    if source == "tariff":
        try:
            reader = PdfReader(BytesIO(content), strict=True)
            if reader.is_encrypted:
                raise ValueError("encrypted_tariff")
            return list(reader.pages)
        except (PyPdfError, CompressionError, AttributeError, IndexError, KeyError, TypeError):
            raise ValueError("invalid_tariff_document") from None
    if source == "recharge":
        entries = json.loads(content)
        if type(entries) is not list:
            raise ValueError("expected_recharge_array")
        return entries
    lines = content.decode("ascii", errors="strict")
    if extension == ".csv":
        reader = csv.DictReader(StringIO(lines), strict=True)
        if len(reader.fieldnames or []) != len(FIELDS) or set(reader.fieldnames) != set(FIELDS):
            raise ValueError("invalid_csv_header")
        try:
            return list(reader)
        except csv.Error:
            raise ValueError("invalid_csv_source") from None
    return lines.splitlines()


def _fixed_width(line):
    widths = {sum(WIDTHS): WIDTHS, sum(FULL_DATA_WIDTHS): FULL_DATA_WIDTHS}.get(len(line))
    if widths is None:
        raise ValueError("invalid_fixed_width")
    fields = {}
    offset = 0
    for field, width in zip(FIELDS, widths, strict=True):
        fields[field] = line[offset : offset + width].strip()
        offset += width
    return fields


def ingest_registered(
    conn, inbox, filename, source, expected_sha256, *, expected_rows=None, circle=None, token_key=None
):
    """Stage permitted synthetic input. It cannot change source postings or balances."""
    if source not in FORMATS or not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", filename):
        raise ValueError("invalid_registered_source")
    root = Path(inbox).resolve(strict=True)
    original = root / filename
    path = original.resolve(strict=True)
    if (
        path.parent != root
        or original.is_symlink()
        or path.suffix not in FORMATS[source]
        or not path.is_file()
    ):
        raise ValueError("invalid_source_path")
    descriptor = os.open(original, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError("invalid_source_path")
        content = file.read(FILE_LIMIT + 1)
    if len(content) > FILE_LIMIT:
        raise ValueError("source_too_large")
    checksum = sha256(content).hexdigest()
    if checksum != expected_sha256:
        raise ValueError("source_hash_mismatch")
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (SEED_LOCK,))
    batch_id = f"{source}:{checksum}"
    prior = conn.execute(
        """
        SELECT id, expected_rows, accepted_rows, duplicate_rows, quarantined_rows
        FROM source_batches WHERE id=%s
        """,
        (batch_id,),
    ).fetchone()
    if prior:
        if expected_rows is not None and prior["expected_rows"] != expected_rows:
            raise ValueError("source_count_mismatch")
        return {**prior, "replayed": True}
    rows = _source_rows(source, path.suffix, content)
    if not rows or (expected_rows is not None and expected_rows != len(rows)):
        raise ValueError("source_count_mismatch")
    with conn.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO source_batches (id,source,sha256,source_version,expected_rows,accepted_rows)
            VALUES (%s,%s,%s,%s,%s,%s)
            """,
            (batch_id, source, checksum, "intake-v1", len(rows), len(rows)),
        )
        accepted = duplicate = rejected = 0
        for number, raw in enumerate(rows, 1):
            try:
                if source == "usage":
                    normalized = _fixed_width(raw) if path.suffix == ".fw" else raw
                    identifier, payload = _usage(normalized, circle=circle, token_key=token_key)
                elif source == "recharge":
                    identifier, payload = _recharge(raw, circle=circle, token_key=token_key)
                elif source == "mediation":
                    identifier, payload = _mediation(raw)
                else:
                    identifier, payload = _tariff(raw, number, checksum)
            except (TypeError, ValueError, KeyError, UnicodeError):
                reason = "invalid_source_record"
            else:
                existing = cursor.execute(
                    "SELECT payload FROM staged_source_records WHERE source=%s AND record_id=%s",
                    (source, identifier),
                ).fetchone()
                if existing is None:
                    cursor.execute(
                        "INSERT INTO staged_source_records VALUES (%s,%s,%s,%s)",
                        (source, identifier, Jsonb(payload), batch_id),
                    )
                    cursor.execute(
                        "INSERT INTO source_batch_records (batch_id,source,record_id,line_no) VALUES (%s,%s,%s,%s)",
                        (batch_id, source, identifier, number),
                    )
                    accepted += 1
                    continue
                if existing["payload"] == payload:
                    cursor.execute(
                        "INSERT INTO source_batch_records (batch_id,source,record_id,line_no) VALUES (%s,%s,%s,%s)",
                        (batch_id, source, identifier, number),
                    )
                    duplicate += 1
                    continue
                reason = "conflicting_source_record"
            rejected += 1
            cursor.execute(
                "INSERT INTO source_quarantine VALUES (%s,%s,%s)",
                (batch_id, number, reason),
            )
        cursor.execute(
            """
            UPDATE source_batches SET accepted_rows=%s, duplicate_rows=%s, quarantined_rows=%s
            WHERE id=%s
            """,
            (accepted, duplicate, rejected, batch_id),
        )
    return {
        "id": batch_id,
        "expected_rows": len(rows),
        "accepted_rows": accepted,
        "duplicate_rows": duplicate,
        "quarantined_rows": rejected,
        "replayed": False,
    }


def assess_incident(conn, incident_id):
    """Recalculate exposure from approved prices and independent simulator postings."""
    incident = conn.execute(
        "SELECT id, circle, plan, occurred_at, cutoff_at FROM incidents WHERE id=%s",
        (incident_id,),
    ).fetchone()
    if incident is None:
        return None
    counts = conn.execute(
        """
        SELECT count(*) AS transaction_count,
            count(DISTINCT subscriber_token) FILTER(WHERE actual_paise > expected_paise)
                AS overcharged_subscribers,
            count(DISTINCT subscriber_token) FILTER(WHERE actual_paise < expected_paise)
                AS leakage_subscribers,
            coalesce(sum(greatest(actual_paise-expected_paise,0))
                FILTER(WHERE actual_paise IS NOT NULL AND expected_paise IS NOT NULL),0) AS overcharge_paise,
            coalesce(sum(greatest(expected_paise-actual_paise,0))
                FILTER(WHERE actual_paise IS NOT NULL AND expected_paise IS NOT NULL),0) AS leakage_paise,
            coalesce(sum(greatest(actual_paise-expected_paise-prior_credit_paise,0))
                FILTER(WHERE actual_paise IS NOT NULL AND expected_paise IS NOT NULL),0) AS refundable_paise,
            count(*) FILTER(WHERE actual_paise IS NULL OR expected_paise IS NULL) AS unverified
        FROM evidenced_source_assessment a JOIN finance_scope_transactions f ON f.transaction_id=a.id
        WHERE f.incident_id=%s AND NOT f.is_control
        """,
        (incident_id,),
    ).fetchone()
    signals = conn.execute(
        """
        SELECT
            count(*) FILTER(WHERE a.actual_paise > a.expected_paise AND a.approved_version <> a.deployed_version)
                AS tariff_error,
            count(*) FILTER(WHERE a.actual_paise > a.expected_paise AND a.debit_count > 1)
                AS duplicate_charging,
            count(*) FILTER(WHERE a.actual_paise < a.expected_paise
                  AND a.source_status='missing_forward'
                  AND EXISTS (SELECT 1 FROM mediation_events m WHERE m.transaction_id=a.id
                              AND m.status='forward_failed')
                  AND NOT EXISTS (SELECT 1 FROM mediation_events m WHERE m.transaction_id=a.id
                                  AND m.status='forwarded'))
                AS mediation_drop,
            count(*) FILTER(WHERE a.actual_paise < a.expected_paise AND a.source_status='partner_missing')
                AS partner_gap,
            count(*) FILTER(WHERE a.actual_paise < a.expected_paise AND a.source_status='ineligible_free')
                AS fraud
        FROM evidenced_source_assessment a JOIN finance_scope_transactions f ON f.transaction_id=a.id
        WHERE f.incident_id=%s AND NOT f.is_control
        """,
        (incident_id,),
    ).fetchone()
    alarm_evidence = conn.execute(
        "SELECT count(*) AS total, min(evidence_id) AS example FROM correlated_alarms WHERE incident_id=%s",
        (incident_id,),
    ).fetchone()
    non_affected = conn.execute(
        """
        SELECT count(*) AS count FROM evidenced_source_assessment
        WHERE incident_id=%s AND actual_paise=expected_paise
        """,
        (incident_id,),
    ).fetchone()["count"]
    controls = additional_controls.comparison(conn, incident_id)
    control_refs = {
        "partner_gap": next((r["evidence_ids"] for r in controls if r["result"] == "partner_gap"), []),
        "fraud": next((r["evidence_ids"] for r in controls if r["result"] == "campaign_misapplication"), []),
    }
    ranked = sorted(
        (
            {
                "cause": cause,
                "direct_matches": count,
                "score": 2 + int(alarm_evidence["total"] > 0) + int(non_affected > 0),
                "supported_by_imported_signal": False,
                "evidence_id": next(iter(control_refs.get(cause, [])), alarm_evidence["example"]),
            }
            for cause, count in signals.items()
            if count
        ),
        key=lambda candidate: (-candidate["score"], -candidate["direct_matches"], candidate["cause"]),
    )[:3]
    return {
        "incident_id": incident_id,
        **{name: int(value) for name, value in counts.items()},
        "alarm_count": alarm_evidence["total"],
        "root_causes": ranked,
        "comparison_controls": controls,
    }


def _link_usage(conn, row):
    return conn.execute(
        """
        SELECT f.incident_id AS scope
        FROM transactions t JOIN evidenced_source_assessment a ON a.id=t.id
        JOIN finance_scope_transactions f ON f.transaction_id=t.id AND NOT f.is_control
        WHERE t.id=%s AND t.subscriber_token=%s AND t.service=%s
          AND t.occurred_at=%s::timestamptz AND t.arrival_at=%s::timestamptz
          AND t.quantity=%s AND t.unit=%s AND t.plan=%s AND t.circle=%s AND a.actual_paise=%s
          AND a.expected_paise IS NOT NULL
        """,
        (
            row["record_id"],
            row["subscriber_token"],
            row["service"],
            row["start_time"],
            row["arrival_time"],
            row["duration_or_volume"],
            row["unit"],
            row["tariff_id"],
            row["cell_cluster"],
            row["rated_amount_paise"],
        ),
    ).fetchall()


def _link_recharge(conn, row):
    return conn.execute(
        """
        SELECT DISTINCT f.incident_id AS scope
        FROM recharges r JOIN transactions t ON t.subscriber_token=r.subscriber_token
        JOIN finance_scope_transactions f ON f.transaction_id=t.id AND NOT f.is_control
        WHERE r.id=%s AND r.subscriber_token=%s AND r.channel=%s AND r.amount_paise=%s
          AND r.balance_before_paise=%s AND r.balance_after_paise=%s AND r.posted_at=%s::timestamptz
        """,
        (
            row["recharge_id"],
            row["subscriber_token"],
            row["channel"],
            row["amount_paise"],
            row["balance_before_paise"],
            row["balance_after_paise"],
            row["timestamp"],
        ),
    ).fetchall()


def _link_mediation(conn, row):
    return conn.execute(
        """
        SELECT DISTINCT f.incident_id AS scope
        FROM mediation_events m JOIN transactions t ON t.id=m.transaction_id
        JOIN finance_scope_transactions f ON f.transaction_id=t.id AND NOT f.is_control
        WHERE m.transaction_id=%s AND m.status=%s AND m.occurred_at=%s::timestamptz
        """,
        (row["transaction_id"], row["status"], row["timestamp"]),
    ).fetchall()


def _link_tariff(conn, row):
    if "circle" in row:
        return conn.execute(
            """
            SELECT DISTINCT i.id AS scope
            FROM tariffs t JOIN incidents i ON i.plan=t.plan AND i.circle=t.circle
            WHERE t.plan=%s AND t.circle=%s
              AND (t.valid_from AT TIME ZONE 'Asia/Kolkata')::date=%s::date
              AND i.occurred_at>=t.valid_from AND i.occurred_at<t.valid_to
            """,
            (row["plan"], row["circle"], row["effective"]),
        ).fetchall()
    return conn.execute(
        """
        SELECT DISTINCT i.id AS scope
        FROM tariffs t JOIN incidents i ON i.plan=t.plan AND i.circle=t.circle
        WHERE t.plan=%s AND t.approved_version=%s AND t.paise_per_unit=%s AND t.unit=%s
          AND i.occurred_at>=t.valid_from AND i.occurred_at<t.valid_to
        """,
        (row["plan"], row["version"], row["amount_paise"], row["unit"]),
    ).fetchall()


def _linked_incidents(conn, batch_id, source, expected_rows):
    """Corroborate registered facts. Intake content cannot supply amounts or posting instructions."""
    rows = conn.execute(
        """
        SELECT r.payload FROM source_batch_records m
        JOIN staged_source_records r ON r.source=m.source AND r.record_id=m.record_id
        WHERE m.batch_id=%s ORDER BY m.line_no
        """,
        (batch_id,),
    ).fetchall()
    if not rows or len(rows) != expected_rows:
        return [], 0
    link = {
        "usage": _link_usage,
        "recharge": _link_recharge,
        "mediation": _link_mediation,
        "tariff": _link_tariff,
    }[source]
    scoped = [set(item["scope"] for item in link(conn, row["payload"])) for row in rows]
    if any(len(matches) != 1 for matches in scoped):
        return [], 0
    scopes = sorted(set.union(*scoped))
    if source == "tariff" and len(scopes) != 1:
        return [], 0
    return scopes, len(rows)


def detect_incident_candidates(conn, batch_id):
    """Group observed anomalies by source dimensions. Candidate IDs never authorize a posting."""
    rows = conn.execute(
        """
        WITH source_delta AS (
            SELECT a.circle,a.plan,a.id,a.subscriber_token,a.expected_paise,a.actual_paise,
                   date_bin(interval '5 minutes',a.occurred_at,'2026-01-01 00:00:00+00'::timestamptz) AS bucket,
                   CASE
                    WHEN a.debit_count>1 AND a.actual_paise>a.expected_paise THEN 'duplicate_charging'
                    WHEN a.deployed_version<>a.approved_version AND a.actual_paise>a.expected_paise THEN 'tariff_error'
                    WHEN a.source_status='missing_forward' AND a.actual_paise<a.expected_paise THEN 'mediation_drop'
                    WHEN a.source_status='partner_missing' AND a.actual_paise<a.expected_paise THEN 'partner_gap'
                    WHEN a.source_status='ineligible_free' AND a.actual_paise<a.expected_paise THEN 'campaign_misapplication'
                    ELSE 'reconciliation_difference'
                   END AS reason
            FROM evidenced_source_assessment a JOIN transactions t ON t.id=a.id
            WHERE t.batch_id=%s AND a.actual_paise IS DISTINCT FROM a.expected_paise
                  AND a.actual_paise IS NOT NULL AND a.expected_paise IS NOT NULL
        )
        SELECT circle,plan,bucket,reason,count(*) AS transaction_count,
               count(DISTINCT subscriber_token) AS subscribers,
               sum(greatest(actual_paise-expected_paise,0)) AS excess_paise,
               sum(greatest(expected_paise-actual_paise,0)) AS missing_paise
        FROM source_delta GROUP BY circle,plan,bucket,reason ORDER BY bucket,circle,plan,reason
        """,
        (batch_id,),
    ).fetchall()
    return [
        {
            **r,
            "bucket": r["bucket"].isoformat(),
            "excess_paise": int(r["excess_paise"]),
            "missing_paise": int(r["missing_paise"]),
        }
        for r in rows
    ]


def _evaluated(conn, result, scopes):
    evaluated = [assess_incident(conn, scope) for scope in scopes]
    if not evaluated or any(
        scope is None or scope["unverified"] or not scope["transaction_count"] for scope in evaluated
    ):
        result.update(status="held", reason="source_coverage_incomplete", incidents=evaluated)
    else:
        result.update(status="completed", incidents=evaluated)


def run_source(conn, batch_id, rule_version="ra-v1"):
    """Snapshot a named assessment, with a hold for staged-only input."""
    started = perf_counter()
    if rule_version != "ra-v1":
        raise ValueError("unsupported_rule_version")
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (SEED_LOCK,))
    batch = conn.execute(
        "SELECT source, expected_rows, quarantined_rows FROM source_batches WHERE id=%s",
        (batch_id,),
    ).fetchone()
    if not batch:
        raise ValueError("source_batch_not_found")
    prior = conn.execute(
        "SELECT result FROM assessment_runs WHERE batch_id=%s AND rule_version=%s",
        (batch_id, rule_version),
    ).fetchone()
    if prior:
        return {**prior["result"], "replayed": True}
    result = {"batch_id": batch_id, "rule_version": rule_version, "incidents": []}
    if batch["quarantined_rows"]:
        result.update(status="held", reason="source_quarantine_unresolved")
    elif batch["source"] == "generated:usage":
        incidents = conn.execute(
            """SELECT DISTINCT f.incident_id FROM finance_scope_transactions f
            JOIN transactions t ON t.id=f.transaction_id
            WHERE t.batch_id=%s AND NOT f.is_control ORDER BY f.incident_id""",
            (batch_id,),
        ).fetchall()
        _evaluated(conn, result, [row["incident_id"] for row in incidents])
        result["detected_clusters"] = detect_incident_candidates(conn, batch_id)
    elif batch["source"] in FORMATS:
        scopes, facts = _linked_incidents(conn, batch_id, batch["source"], batch["expected_rows"])
        if scopes:
            _evaluated(conn, result, scopes)
            result["linked_source_facts"] = facts
        else:
            result.update(status="held", reason="approved_tariff_and_ocs_sources_not_linked")
    else:
        result.update(status="held", reason="approved_tariff_and_ocs_sources_not_linked")
    conn.execute(
        "INSERT INTO assessment_runs (batch_id,rule_version,result,processing_ms) VALUES (%s,%s,%s,%s)",
        (batch_id, rule_version, Jsonb(result), (perf_counter() - started) * 1000),
    )
    return {**result, "replayed": False}


def main():
    parser = ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("seed")
    subcommands.add_parser("migrate")
    run = subcommands.add_parser("run")
    run.add_argument("--batch", default="seed:usage")
    ingest = subcommands.add_parser("ingest")
    ingest.add_argument("--inbox", type=Path, required=True)
    ingest.add_argument("--file", required=True)
    ingest.add_argument("--source", choices=FORMATS, required=True)
    ingest.add_argument("--sha256", required=True)
    ingest.add_argument("--rows", type=int)
    dsn = os.getenv("RA_DATABASE_URL") or os.getenv("DATABASE_URL")
    args = parser.parse_args()
    if not dsn:
        parser.error("RA_DATABASE_URL is required")
    with connect(dsn, row_factory=dict_row) as conn:
        if args.command == "migrate":
            install(conn)
            result = {"migrated": True}
        elif args.command == "seed":
            install(conn)
            result = {"seeded": seed(conn), "version": SEED_VERSION, "source_totals": SOURCE_TOTALS}
        elif args.command == "run":
            result = run_source(conn, args.batch)
        else:
            result = ingest_registered(
                conn, args.inbox, args.file, args.source, args.sha256, expected_rows=args.rows
            )
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except ValueError as error:
        if RECORD_ID.fullmatch(str(error)):
            raise SystemExit(str(error)) from None
        raise SystemExit("invalid_source") from None
