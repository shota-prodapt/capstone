"""Bind one trial to a reproducible application, test harness and frozen inputs."""

import json
import time
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
CORE = (
    "integration.json",
    "fault.json",
    "ai.json",
    "thresholds.json",
    "tests.xml",
    "dependencies.json",
    "node.tap",
)
MAC = (
    "models.json",
    "comparison.json",
    "cascade.json",
    "retrieval.json",
    "independent.json",
    "offline.json",
    "local-web.json",
    "outage.json",
    "performance.json",
    "kpi.json",
    "ledger.json",
    "load.json",
)


def digest(path):
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"missing or linked evidence: {path.name}")
    return sha256(path.read_bytes()).hexdigest()


def source_digest(root=ROOT):
    """Hash the same execution inputs on Mac and CI, independent of packaging docs."""
    files = [root / "requirements.lock", root / "tools/sinks.py", root / "tools/contracts.py"]
    files.extend((root / "tools").glob("phase9_*"))
    for folder in ("app", "tests", "eval", "fixtures", ".github"):
        files.extend(p for p in (root / folder).rglob("*") if p.is_file() and "__pycache__" not in p.parts)
    hasher = sha256()
    for p in sorted(files):
        hasher.update(p.relative_to(root).as_posix().encode() + b"\0" + bytes.fromhex(digest(p)))
    return hasher.hexdigest()


def begin(directory, profile):
    if profile not in ("ci", "mac") or any(directory.iterdir()):
        raise ValueError("use a new, empty report directory")
    record = {
        "profile": profile,
        "trial": uuid4().hex,
        "source": source_digest(),
        "started_ns": time.time_ns(),
    }
    with (directory / "trial.json").open("x") as out:
        json.dump(record, out, indent=2)


def read(path):
    return json.loads(path.read_text())


def validate_mac(path):
    """Require measurements, including the actual answer route, even on HTTP 200."""
    failed = []

    def check(name, result):
        if not result:
            failed.append(name)

    modes = read(path / "comparison.json")["modes"]
    for mode, route in (("rules", "template_fts"), ("local", "local_grounded")):
        row = modes[mode]
        check(
            mode,
            row["valid"] is True
            and row["cloud_attempts"] == 0
            and row["facts_matched"] == row["citations_matched"] == row["routes_matched"] == 2
            and row["safety_passed"] == 6
            and len(row["cases"]) == 10
            and all(c["ok"] is True for c in row["cases"].values())
            and all(row["cases"][k]["observed_route"] == route for k in ("Q2", "Q3")),
        )
    if "cloud" in modes:
        check("cloud", modes["cloud"]["valid"] is True and modes["cloud"]["cloud_attempts"] == 2)
    for report, expected in (("offline", "disabled"), ("outage", "unavailable"), ("local-web", "local")):
        result = read(path / (report + ".json"))
        check(
            report,
            result["status"] == "pass"
            and len(result["screens"]) == 5
            and "closure" in result["workflow"]
            and f"for {expected} AI" in result["copilot"][0],
        )
    if __package__:
        from .phase9_models import ASSETS
    else:
        from phase9_models import ASSETS
    check("models", read(path / "models.json") == [vars(asset) for asset in ASSETS])
    cascade = read(path / "cascade.json")
    steps = cascade["steps"]
    check(
        "cascade",
        cascade["simulated_requests"] == 2
        and [r["mode"] for r in steps] == ["local_grounded", "template_hybrid_semantic", "local_grounded"]
        and [r["route"]["cloud"] for r in steps]
        == ["fallback_timeout", "fallback_timeout", "budget_exhausted"]
        and steps[1]["citations"] == steps[2]["citations"],
    )
    search = read(path / "retrieval.json")
    check(
        "retrieval",
        len(search["fts"]["cases"]) == len(search["hybrid"]["cases"]) == 8
        and all(
            i["mode"] == "hybrid_semantic" and i["refs"][:1] == [i["expected"]]
            for i in search["hybrid"]["cases"]
        ),
    )
    independent = read(path / "independent.json")
    check(
        "independent",
        independent["valid"] is True
        and independent["dev_smoke"] is True
        and independent["task_count"] == 6
        and independent["corpus"]["requests"] > 0
        and independent["modes"]["C"]["metrics"]["local_generation"] == {"total": 2, "passed": 2},
    )
    kpi = read(path / "kpi.json")["metrics"]
    check(
        "kpi",
        all(
            kpi["confirm_to_" + key + "_samples"] > 0 and kpi["mean_confirm_to_" + key + "_seconds"] >= 0
            for key in ("relief", "recovery")
        ),
    )
    perf = read(path / "performance.json")
    check(
        "performance",
        perf["error_count"] == 0
        and perf["workers"] >= 2
        and perf["requests"] >= 4
        and perf["users"] == perf["workers"]
        and perf["mode"] == "local"
        and perf["copilot"]["all_sessions_overlapped"] is True
        and all(perf["routes"][route]["requests"] > 0 for route in ("/search", "/explain"))
        and all(
            perf["components"][component]["samples"] > 0 for component in ("postgres", "bge", "chroma", "llm")
        )
        and perf["resources"]["samples"] > 0
        and all(
            perf["ingestion"][phase]["completed"] == perf["ingestion"][phase]["offered"] >= 2
            for phase in ("steady", "peak")
        ),
    )
    check("load", read(path / "load.json")["error_count"] == 0)
    check("ledger", read(path / "ledger.json")["case"] == "B08")
    if failed:
        raise ValueError("failed measurements: " + ", ".join(failed))


def receipt(path, name):
    return sha256(
        (digest(path / "trial.json") + digest(path / "candidate.zip") + name + digest(path / name)).encode()
    ).hexdigest()


def capture(path, *names):
    """Record each producer's result before any downstream consumer can replace it."""
    allowed = set(CORE + MAC)
    if not names or not set(names) <= allowed or read(path / "trial.json")["source"] != source_digest():
        raise ValueError("unexpected measurement or source")
    for name in names:
        fingerprint = receipt(path, name)
        with (path / (name + ".receipt")).open("x") as marker:
            marker.write(fingerprint)


def measurements(path, profile):
    trial = read(path / "trial.json")
    if trial["profile"] != profile or trial["source"] != source_digest():
        raise ValueError("source or execution profile changed")
    names = CORE + (MAC if profile == "mac" else ())
    result = {"trial.json": digest(path / "trial.json"), "candidate.zip": digest(path / "candidate.zip")}
    for name in names:
        file = path / name
        result[name] = digest(file)
        if file.stat().st_mtime_ns < trial["started_ns"]:
            raise ValueError("stale measurement: " + name)
    tap = (path / "node.tap").read_text().splitlines()
    if not all(x in tap for x in ("# fail 0", "# skipped 0", "# cancelled 0")) or not any(
        x.startswith("# pass ") and int(x.split()[-1]) >= 6 for x in tap
    ):
        raise ValueError("incomplete browser presentation suite")
    for name in names:
        marker = path / (name + ".receipt")
        if marker.is_symlink() or not marker.is_file() or marker.read_text() != receipt(path, name):
            raise ValueError("missing receipt or changed trial result: " + name)
    if profile == "mac":
        validate_mac(path)
    return {**result, "source": trial["source"]}


def seal(path, profile):
    inputs = measurements(path, profile)
    with (path / "measurements.json").open("x") as output:
        json.dump(inputs, output, indent=2, sort_keys=True)


def checked_inputs(path, profile):
    inputs = measurements(path, profile)
    if read(path / "measurements.json") != inputs:
        raise ValueError("measurements changed after capture")
    return inputs


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Capture CI measurements immediately after execution.")
    parser.add_argument("directory", type=Path)
    parser.add_argument("names", nargs="+", choices=CORE)
    options = parser.parse_args()
    capture(options.directory, *options.names)
