"""Gate the exact simulator archive. Consume JUnit and actual smoke outputs. Never deploy."""

import argparse
import ast
import json
import re
from copy import deepcopy
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from xml.etree import ElementTree

if __package__:
    from .phase9_candidate import stage, verify
    from .phase9_chroma import verify as verify_binary
    from .phase9_scan import CARGO_SHA
else:
    from phase9_candidate import stage, verify
    from phase9_chroma import verify as verify_binary
    from phase9_scan import CARGO_SHA

ROOT = Path(__file__).resolve().parents[1]
GROUPS = {
    "functional": (
        "test_phase9_finance",
        "test_phase9_data",
        "test_phase9_full_data",
        "test_phase9_monitoring",
        "test_phase9_ledger",
    ),
    "privacy": (
        "test_phase9_controls",
        "test_phase9_privacy",
        "test_sinks",
        "test_phase9_recheck",
        "test_phase9_closure",
        "test_phase9_candidate",
        "test_phase9_stack",
    ),
    "ai": (
        "test_phase9_copilot",
        "test_eval",
        "test_phase9_thresholds",
        "test_phase9_bill_snapshot",
        "test_phase9_business_live",
        "test_phase9_rag",
        "test_phase9_models",
        "test_phase9_compare",
    ),
}


def local_checks():
    for module in (ROOT / "app").glob("*.py"):
        source = module.read_text()
        for node in ast.walk(ast.parse(source)):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"eval", "exec"}
            ):
                raise ValueError("unsafe dynamic execution")
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and re.search(r"sk-[a-zA-Z0-9_-]{25,}|BEGIN (?:RSA |OPENSSH )?PRIVATE KEY", node.value)
            ):
                raise ValueError("credential-shaped constant")
    for line in [
        *(ROOT / "requirements.lock").read_text().splitlines(),
        "psycopg==3.2.9",
        "psycopg-binary==3.2.9",
    ]:
        name, expected = line.split("==")
        if version(name) != expected:
            raise ValueError("dependency mismatch")
    return True


def inspect_tests(path):
    cases = ElementTree.parse(path).findall(".//testcase")
    if not cases or any(
        case.find(tag) is not None for case in cases for tag in ("failure", "error", "skipped")
    ):
        raise ValueError("incomplete or failed test suite")
    counts = {}
    for group, modules in GROUPS.items():
        counts[group] = {}
        for name in modules:
            hits = sum(c.get("classname", "").split(".").count(name) > 0 for c in cases)
            if not hits:
                raise ValueError("missing required suite " + name)
            counts[group][name] = hits
    return counts


def decide(data):
    report, fault = data["http"], data["fault"]
    bulk = report["incidents"]["INC-42"]
    billing = data["billing"]["app_self_check"]
    checks = {
        "functional": bulk["all_individual_deltas_zero"] is True
        and bulk["reconciled_tx"] == 100
        and bulk["posted_paise"] == 448000
        and report["controls"]["duplicate_postings"] == 0
        and all(report["incidents"][s]["status"] == "CLOSED" for s in ("INC-42", "INC-43", "INC-44")),
        "privacy": fault["outbound_plaintext_detected"] == 0
        and fault["synthetic_canary_cases"] >= 11
        and fault["notification_first_failure_retried_once"] is True
        and data["static_and_dependencies"]
        and fault["runtime_raw_complaints_read_denied"] is True
        and len(fault["runtime_update_denied_for"]) == 9
        and fault["untrusted_complaint"]["postings_adjustments_and_amounts_unchanged"] is True
        and fault["native_chroma_two_index_passes"]["observed"]["vector_read"] == 2
        and not fault["native_chroma_two_index_passes"]["blocked"]
        and all(
            fault["boundary_observations"]["observed"].get(p, 0) > 0
            for p in (
                "stdout",
                "stderr",
                "trace",
                "otel",
                "metric",
                "error",
                "alert",
                "outbox",
                "notification",
                "retry",
                "s5",
            )
        ),
        "ai": {"R200.p2", "C07.change", "T011"} <= set(report["controls"]["q3_citations"])
        and {"D199.p3", "P8"} <= set(report["incidents"]["INC-43"]["q2_citations"])
        and data["ai"]["cases"] == 5
        and data["ai"]["top3_hits"] * 100 >= data["ai"]["cases"] * 70
        and 0 <= data["ai"]["worst_error_pct"] <= 10
        and data["ai"]["min_alarms"] >= 100
        and billing["answer"]["total"] == 20
        and 18 <= billing["answer"]["matched"] <= 20
        and billing["hold"] == {"total": 5, "matched": 5}
        and billing["deny"] == {"total": 3, "matched": 3}
        and all(case.get("matched") for case in data["billing"]["cases"].values())
        and len(data["billing"]["cases"]) == 28,
    }
    return [
        group
        for group in GROUPS
        if not checks[group] or any(data["tests"][group].get(name, 0) < 1 for name in GROUPS[group])
    ]


def record(data, path, *, promote=False):
    failed = decide(data)
    if failed:
        return failed
    if promote:
        if path.exists():
            raise ValueError("existing record")
        stage(path.parent / "candidate.zip", data["inputs"]["candidate.zip"])
    with path.open("x") as output:
        json.dump(
            {
                "scope": "simulator staging only" if promote else "negative control recovery",
                "deployment": False,
                "inputs": data["inputs"],
            },
            output,
        )
    return []


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New directory with tests.xml and smoke evidence")
    parser.add_argument(
        "--baseline-only",
        action="store_true",
        help="Check the supplied measurements without running the internal controls.",
    )
    args = parser.parse_args()
    path = args.directory
    files = {"http": "integration.json", "fault": "fault.json", "ai": "thresholds.json", "billing": "ai.json"}
    data = {key: json.loads((path / name).read_text()) for key, name in files.items()}
    scan = json.loads((path / "dependencies.json").read_text())
    clean = (
        scan["tracked_files"] > 0
        and scan["pinned_packages"] == 29
        and scan["active_advisories"] == []
        and scan["rust"]["cargo_lock_sha256"] == CARGO_SHA
        and scan["rust"]["direct_crates_checked"] == 28
        and scan["rust"]["rustsec_package_candidates"] == []
        and all(scan["rust"].get(k) == v for k, v in verify_binary().items())
    )
    verify(path / "candidate.zip")
    if (path / "staging").exists():
        raise SystemExit("fresh staging directory required")
    data.update(
        tests=inspect_tests(path / "tests.xml"), static_and_dependencies=local_checks() and bool(clean)
    )
    data["inputs"] = {
        name: sha256((path / name).read_bytes()).hexdigest()
        for name in (*files.values(), "tests.xml", "candidate.zip", "dependencies.json")
    }
    data["inputs"]["source"] = sha256(
        b"".join(
            str(p.relative_to(ROOT)).encode() + b"\0" + sha256(p.read_bytes()).digest()
            for folder in ("app", "tests", "tools", "eval")
            for p in sorted((ROOT / folder).rglob("*"))
            if p.is_file() and "__pycache__" not in p.parts
        )
    ).hexdigest()
    if args.baseline_only:
        failed = record(data, path / "review.json", promote=True)
        if failed:
            raise SystemExit("blocked: " + ",".join(failed))
        return
    controls = {}
    for group in GROUPS:
        invalid = deepcopy(data)
        if group == "functional":
            invalid["http"]["incidents"]["INC-42"]["posted_paise"] += 1
        elif group == "privacy":
            invalid["fault"]["outbound_plaintext_detected"] = 1
        else:
            invalid["ai"]["top3_hits"] = 3
        destination = path / (group + ".rejected.json")
        if (
            record(invalid, destination, promote=True) != [group]
            or destination.exists()
            or (path / "staging").exists()
        ):
            raise SystemExit("failed negative control or invalid baseline for " + group)
        if record(data, path / (group + ".corrected.json")):
            raise SystemExit("corrected evidence did not pass")
        controls[group] = {
            "negative": "blocked",
            "candidate_on_failure": False,
            "original_measurement": "passed",
        }
    if record(data, path / "review.json", promote=True):
        raise SystemExit("review blocked")
    print(
        json.dumps(
            {
                "controls": controls,
                "tests": data["tests"],
                "ai": data["ai"],
                "billing": data["billing"]["app_self_check"],
                "inputs": data["inputs"],
                "static_and_dependency_pins": "passed",
                "scope": "simulator staging only",
                "deployed": False,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
