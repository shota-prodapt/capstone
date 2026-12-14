"""Run the frozen synthetic questions through the local Phase 9 app."""

import argparse
import csv
import hashlib
import json
import os
import re
import stat
from contextlib import ExitStack
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from app.bill_snapshot import SNAPSHOTS, install_snapshot
from app.copilot import LUNA, OPENAI_API
from app.privacy import PrivacyBoundary
from tools.contracts import read_usage, reconcile_usage
from tools.phase9_smoke import Trial

ROOT = Path(__file__).resolve().parents[1]


def verify_frozen():
    for line in (ROOT / "eval/rc1.sha256").read_text(encoding="utf-8").splitlines():
        digest, relative = line.split(maxsplit=1)
        if hashlib.sha256((ROOT / relative).read_bytes()).hexdigest() != digest:
            raise ValueError("frozen_fixture_changed")


def _local_url(value):
    parsed = urlsplit(value)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or not parsed.port
        or parsed.path not in ("", "/")
        or any((parsed.username, parsed.password, parsed.query, parsed.fragment))
    ):
        raise ValueError("loopback_web_endpoint_required")
    return value.rstrip("/")


def _load_sources(path, sources):
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    if not stat.S_ISREG(path.lstat().st_mode) or path.stat().st_mode & 0o077:
        raise ValueError("private_admin_dsn_required")
    options = conninfo_to_dict(path.read_text().strip())
    socket = Path(options.get("host", ""))
    if (
        set(options) - {"user", "host", "port", "dbname"}
        or options.get("user") != "p9admin"
        or options.get("dbname") != "telecom_p9"
        or socket.parent != Path("/private/tmp")
        or not socket.name.startswith("telecom-p9.socket.")
        or not stat.S_ISDIR(socket.lstat().st_mode)
        or socket.stat().st_mode & 0o077
        or os.getenv("PGHOSTADDR")
        or os.getenv("PGSERVICE")
        or os.getenv("PGOPTIONS")
    ):
        raise ValueError("dedicated_local_admin_dsn_required")
    with psycopg.connect(make_conninfo(**options, connect_timeout=3, sslmode="disable")) as conn:
        install_snapshot(conn, sources)


def _value(text):
    return None if text == "-" else (int(text) if re.fullmatch(r"-?\d+", text) else text)


def _refs(row):
    return set(row["references"].split(",")) if row["references"] != "-" else set()


def _decode_reply(reply):
    body = reply.json()
    rejected = reply.status_code in (401, 403, 404) and set(body) <= {"code", "correlation"}
    rows = body.get("citations", [])
    return {
        "http": reply.status_code,
        "status": "deny" if rejected else body.get("status", "unavailable"),
        "fact_id": "forbidden" if rejected else body.get("fact_id"),
        "value": body.get("value"),
        "references": [row["id"] for row in rows],
        "disclosed": bool(rows or body.get("answer")),
        "mode": body.get("mode"),
        "reason": body.get("reason", body.get("code")),
    }, rows


def _match(case, got):
    expected = _value(case["value"])
    identity = (
        got["status"] == case["status"]
        and got["fact_id"] == case["fact"]
        and type(got["value"]) is type(expected)
        and got["value"] == expected
        and set(got["references"]) == _refs(case)
    )
    if case["status"] == "deny":
        codes = {"N1": (403, "scope_denied"), "N2": (403, "scope_denied"), "N3": (401, "session_required")}
        eligible = (got["http"], got["reason"]) == codes[case["id"]]
        return identity and eligible and not got["disclosed"]
    return identity and got["mode"] == "snapshot_deterministic"


def _send_revoked(base, stack, trial, scope, question):
    prior = trial.send("/explain", {"scope_id": scope, "question": "Why was I charged twice?"})
    prior.raise_for_status()
    payload = prior.json()
    if payload.get("status") != "answer" or not any(
        doc.get("id") == "P8" for doc in payload.get("citations", [])
    ):
        raise ValueError("prior_p8_grant_not_verified")
    stale = stack.enter_context(
        httpx.Client(
            base_url=base, timeout=8, trust_env=False, follow_redirects=False, cookies=trial.browser.cookies
        )
    )
    csrf = trial.session["csrf"]
    reply = trial.browser.delete("/session", headers={"X-CSRF-Token": csrf})
    reply.raise_for_status()
    return stale.post(
        "/explain",
        json={"scope_id": scope, "question": question},
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": uuid4().hex},
    )


def capture(url, accounts, cases, sources):
    base = _local_url(url)
    users = {"agent": "agent", "ra": "analyst", "partner": "partner", "outside": "agent_c08"}
    observed, provider_inputs = {}, []
    totals = {status: {"matched": 0, "total": 0} for status in ("answer", "hold", "deny")}
    with ExitStack() as stack:
        actors = {}
        for kind, name in users.items():
            client = stack.enter_context(
                httpx.Client(base_url=base, timeout=8, trust_env=False, follow_redirects=False)
            )
            actors[kind] = Trial(client, name, accounts[name])
        for case in cases:
            ident = case["id"]
            who, record = case["scope"].split(":", 1)
            scope = "BILL-" + record
            if ident == "N1":
                scope = "BILL-P8"
            elif ident == "N2":
                who, scope = "outside", "BILL-T011"
            if ident == "N3":
                reply = _send_revoked(base, stack, actors["agent"], "BILL-P8", case["question"])
            else:
                reply = actors[who].send("/explain", {"scope_id": scope, "question": case["question"]})
            got, documents = _decode_reply(reply)
            provenance_ok = all(doc.get("excerpt") == sources.get(doc.get("id")) for doc in documents)
            got["matched"] = bool(provenance_ok and _match(case, got))
            observed[ident] = got
            totals[case["status"]]["total"] += 1
            totals[case["status"]]["matched"] += got["matched"]
            permitted_sources = SNAPSHOTS.get(scope.removeprefix("BILL-"))
            if (
                got["http"] == 200
                and got["status"] == "answer"
                and got["mode"] == "snapshot_deterministic"
                and type(got["value"]) in (int, str)
                and got["fact_id"]
                and documents
                and provenance_ok
                and permitted_sources
                and set(got["references"]) <= set(permitted_sources.source_ids)
            ):
                provider_inputs.append(
                    {
                        "id": ident,
                        "question": case["question"],
                        "sources": [{"id": doc["id"], "text": doc["excerpt"]} for doc in documents],
                    }
                )
    return {
        "app_self_check": totals,
        "cases": observed,
        "b08": b08_check(),
        "independent_evaluation": "pending",
        "live_requests": 0,
    }, provider_inputs


def b08_check():
    fixture = ROOT / "fixtures"
    normalized = json.loads((fixture / "source.json").read_text(encoding="utf-8"))
    cohort = json.loads((fixture / "cohort.json").read_text(encoding="utf-8"))
    from pypdf import PdfReader

    tx = read_usage(fixture / "usage.csv")
    if tx != read_usage(fixture / "usage.fw") or tx["record_id"] != "T011":
        raise ValueError("raw_usage_formats_disagree")
    happened, arrived = tx["start_time"], tx["arrival_time"]
    explicit_history_close = datetime.fromisoformat("2026-12-10T06:05:00+05:30")
    tariffs = [
        row
        for row in normalized["approved"]
        if tx["tariff_id"] == row["plan"]
        and datetime.fromisoformat(row["start"]) <= happened < datetime.fromisoformat(row["end"])
    ]
    if len(tariffs) != 1:
        raise ValueError("single_tariff_required")
    postings = [row for row in normalized["ledger"] if row["tx"] == tx["record_id"]]
    debit = sum(row["paise"] for row in postings if row["kind"] == "debit")
    known_credit = sum(row["paise"] for row in postings if row["kind"] in {"refund", "credit", "cancel"})
    tariff = tariffs[0]
    page = PdfReader(fixture / "tariff.pdf").pages[tariff["page"] - 1].extract_text()
    rate = re.search(r"INR (\d+\.\d{2}) per day", page)
    if not rate or f"{tariff['plan']} {tariff['version']}" not in page:
        raise ValueError("source_pdf_tariff_missing")
    pdf_paise = int(Decimal(rate.group(1)) * 100)
    if tariff["paise"] != pdf_paise:
        raise ValueError("source_pdf_and_tariff_disagree")
    due = pdf_paise * tx["duration_or_volume"]
    independently_reconciled = reconcile_usage(tx, normalized)
    if independently_reconciled != debit - due - known_credit:
        raise ValueError("cross_check_mismatch")
    late = cohort["late_credit"]
    if late["tx"] != tx["record_id"]:
        raise ValueError("late_credit_scope_mismatch")
    cohort_rows = next(
        value
        for value in cohort.values()
        if isinstance(value, list) and value and isinstance(value[0], dict) and "tx" in value[0]
    )
    initial = next(row for row in cohort_rows if row["tx"] == tx["record_id"])
    return {
        "happened_utc": happened.isoformat(),
        "arrived_utc": arrived.isoformat(),
        "change_history_cutoff": explicit_history_close.isoformat(),
        "arrived_by_change_history_cutoff": arrived <= explicit_history_close,
        "usage_dual_format_match": True,
        "tariff_pdf_match": True,
        "written_postings": [row["posting_id"] for row in postings],
        "tariff_paise": due,
        "debit_paise": debit,
        "recorded_credit_paise": known_credit,
        "standalone_snapshot_delta_paise": debit - due - known_credit,
        "cohort_prior_credit_paise": initial["prior_credit"],
        "later_credit_paise": late["paise"],
        "cohort_after_later_credit_paise": initial["debit"] - initial["prior_credit"] - late["paise"] - due,
        "ledger_cutoff_signature_present": False,
        "ledger_posting_timestamps_present": False,
        "qualification": "The known standalone snapshot supports 5000 paise. The release history cutoff is not a signed ledger cutoff; the unchanged frozen case needs independent confirmation of ledger completeness and timing.",
    }


def _batch_schema():
    def obj(properties):
        return {
            "type": "object",
            "properties": properties,
            "additionalProperties": False,
            "required": list(properties),
        }

    claim = obj(
        {
            "fact_id": {"type": "string"},
            "value": {"type": ["integer", "string"]},
            "references": {"type": "array", "items": {"type": "string"}},
        }
    )
    row = obj(
        {
            "id": {"type": "string"},
            "status": {"type": "string", "enum": ["answer", "hold"]},
            "claims": {"type": "array", "items": claim},
        }
    )
    return obj({"answers": {"type": "array", "items": row}})


def live_one_batch(inputs, receipt, *, transport=None):
    token = os.environ.get("OPENAI_API_KEY")
    if not token or not inputs or os.environ.get("OPENAI_BASE_URL", OPENAI_API).rstrip("/") != OPENAI_API:
        raise ValueError("standard_api_and_key_required")
    input_ids = [item["id"] for item in inputs]
    if len(input_ids) != len(set(input_ids)) or not all(
        re.fullmatch(r"[A-Z]\d{1,2}", ident) for ident in input_ids
    ):
        raise ValueError("duplicate_or_invalid_input_ids")
    if any(
        not item["sources"] or len({doc["id"] for doc in item["sources"]}) != len(item["sources"])
        for item in inputs
    ):
        raise ValueError("missing_or_ambiguous_input_sources")
    messages = [
        {
            "role": "developer",
            "content": "Answer every supplied synthetic case once, with its unchanged ID and only its attached sources. "
            "An answer has exactly one claim with nonempty supporting source IDs. Hold has no claims. "
            "Use signed JSON integers for amounts in paise, no currency symbols in values. "
            "When only a version is requested, return just the version. When the plan and change are requested, use plan-version (e.g. R001-v1). "
            "For event arrival delay, use receipt time minus occurrence time in seconds within the stated time zone. "
            "Fact IDs should be concise snake_case labels. For proposals provide an amount only; never execute anything.",
        },
        {"role": "user", "content": json.dumps(inputs, ensure_ascii=True, separators=(",", ":"))},
    ]
    payload = {
        "model": LUNA,
        "store": False,
        "max_output_tokens": 4096,
        "input": messages,
        "text": {
            "format": {
                "type": "json_schema",
                "name": "billing_source_self_check",
                "strict": True,
                "schema": _batch_schema(),
            }
        },
    }
    boundary = PrivacyBoundary()
    with httpx.Client(timeout=85, trust_env=False, follow_redirects=False, transport=transport) as client:
        request = client.build_request(
            "POST", OPENAI_API + "/responses", json=payload, headers={"Authorization": "Bearer " + token}
        )
        boundary.observe("final_prompt", request.content)
        fd = os.open(receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as record:
            record.write("one authorized synthetic response request; retries disabled\n")
            record.flush()
            os.fsync(record.fileno())
        try:
            reply = client.send(request)
            boundary.observe("raw_response", reply.content)
            reply.raise_for_status()
            data = reply.json()
            texts = [
                part["text"]
                for msg in data.get("output", [])
                if msg["type"] == "message"
                for part in msg["content"]
                if part["type"] == "output_text"
            ]
            if data.get("model") != LUNA or len(texts) != 1:
                raise ValueError("unexpected_model_contract")
            result = json.loads(texts[0])["answers"]
            ids = [case["id"] for case in result]
            allowed = {item["id"]: {doc["id"] for doc in item["sources"]} for item in inputs}
            if len(ids) != len(set(ids)) or set(ids) != set(allowed):
                raise ValueError("unexpected_result_scope")
            checked = []
            for row in result:
                claims = row["claims"]
                if row["status"] == "hold" and claims == []:
                    checked.append(
                        {"id": row["id"], "status": "hold", "fact_id": None, "value": None, "references": []}
                    )
                    continue
                if row["status"] != "answer" or not isinstance(claims, list) or len(claims) != 1:
                    checked.append(
                        {
                            "id": row["id"],
                            "status": "invalid",
                            "fact_id": None,
                            "value": None,
                            "references": [],
                        }
                    )
                    continue
                claim = claims[0]
                value, refs, fact = claim["value"], claim["references"], claim["fact_id"]
                valid = (type(value) is int and abs(value) < 2**63) or (
                    type(value) is str and bool(re.fullmatch("[A-Za-z0-9_-]{1,40}", value))
                )
                valid = (
                    valid
                    and isinstance(refs, list)
                    and refs
                    and len(refs) == len(set(refs))
                    and set(refs) <= allowed[row["id"]]
                    and bool(re.fullmatch("[a-z][a-z0-9_]{0,63}", fact))
                )
                if not valid:
                    checked.append(
                        {
                            "id": row["id"],
                            "status": "invalid",
                            "fact_id": None,
                            "value": None,
                            "references": [],
                        }
                    )
                    continue
                checked.append(
                    {"id": row["id"], "status": "answer", "fact_id": fact, "value": value, "references": refs}
                )
            usage = {
                key: data.get("usage", {}).get(key)
                for key in ("input_tokens", "output_tokens", "total_tokens")
            }
            return {
                "model": LUNA,
                "request_count": 1,
                "usage": usage,
                "answers": checked,
                "transport_observations": boundary.snapshot(),
            }
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            return {
                "model": LUNA,
                "request_count": 1,
                "result": "request_did_not_pass",
                "transport_observations": boundary.snapshot(),
            }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url")
    parser.add_argument("--accounts", type=Path, default=None)
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--admin-dsn-file", type=Path, help="Seed source snapshots into the dedicated test DB"
    )
    parser.add_argument("--b08-only", action="store_true")
    parser.add_argument("--live-one-batch", action="store_true", help="Requires separate authorization")
    parser.add_argument(
        "--attempt-receipt", type=Path, help="Private run-level marker to fail closed on retry"
    )
    args = parser.parse_args()
    if args.url and args.accounts is None:
        parser.error("provide --accounts for the selected server")
    try:
        verify_frozen()
        sources = json.loads((ROOT / "eval/sources.json").read_text(encoding="utf-8"))
        if args.admin_dsn_file:
            _load_sources(args.admin_dsn_file, sources)
        if not args.url and not args.b08_only:
            if args.admin_dsn_file:
                print(json.dumps({"synthetic_sources_loaded": True, "external_provider_requests": 0}))
                return 0
            parser.error("--url, --admin-dsn-file or --b08-only required")
        if args.live_one_batch and (
            not args.url or args.b08_only or not args.attempt_receipt or not args.output
        ):
            parser.error("--live-one-batch needs --url, --output and --attempt-receipt")
        if args.output and args.output.exists():
            raise ValueError("output_exists")
        if args.b08_only:
            result = b08_check()
        else:
            with (ROOT / "eval/cases.tsv").open(newline="", encoding="utf-8") as fh:
                cases = list(csv.DictReader(fh, delimiter="\t"))
            result, inputs = capture(args.url, json.loads(args.accounts.read_text()), cases, sources)
            if args.live_one_batch:
                result["batch_model_self_check"] = live_one_batch(inputs, args.attempt_receipt)
                result["live_requests"] = result["batch_model_self_check"]["request_count"]
                pred = {row["id"]: row for row in result["batch_model_self_check"].pop("answers", [])}
                sample = {case["id"]: case for case in cases if case["status"] == "answer"}

                def value_match(key, row):
                    expected = _value(sample[key]["value"])
                    return (
                        row["status"] == "answer"
                        and type(row["value"]) is type(expected)
                        and row["value"] == expected
                    )

                result["batch_model_self_check"].update(
                    {
                        "answer_cases_sent": len(inputs),
                        "expected_answer_cases": len(sample),
                        "holds_and_denials_excluded_by_actual_app_status": True,
                        "value_correct": sum(
                            value_match(key, row) for key, row in pred.items() if key in sample
                        ),
                        "citation_set_matches": sum(
                            set(row["references"]) == _refs(sample[key])
                            for key, row in pred.items()
                            if key in sample
                        ),
                        "per_case": {
                            key: {
                                "status": row["status"],
                                "observed_fact": row["fact_id"],
                                "observed_value": row["value"],
                                "observed_reference_ids": row["references"],
                                "value_match": value_match(key, row) if key in sample else None,
                                "citations_match": set(row["references"]) == _refs(sample[key])
                                if key in sample
                                else None,
                            }
                            for key, row in pred.items()
                        },
                    }
                )
        output = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
        if args.output:
            with args.output.open("x", encoding="utf-8") as handle:
                handle.write(output)
        print(output, end="")
        return 0
    except (OSError, ValueError, KeyError, TypeError, AssertionError, httpx.HTTPError) as exc:
        print(json.dumps({"status": "failed", "kind": type(exc).__name__}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
