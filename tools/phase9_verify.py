"""Run a Phase 9 Mac self-check on disposable databases and an exact simulator archive."""

import argparse
import json
import os
import shutil
import subprocess
import tempfile
from contextlib import ExitStack
from pathlib import Path
from xml.etree import ElementTree

from tools.phase9_candidate import archive
from tools.phase9_evidence import capture, digest
from tools.phase9_lab import (
    CHROMA,
    PRIVATE,
    PYTHON,
    ROOT,
    RUNTIME,
    application,
    doctor,
    environment,
    model,
    unpack,
    vector,
)


def command(args, output=None, extra=None, cwd=ROOT):
    env = {**environment(), **(extra or {})}
    if output is None:
        subprocess.run(args, cwd=cwd, env=env, check=True, stdout=subprocess.DEVNULL)
    else:
        with output.open("xb") as stream:
            subprocess.run(args, cwd=cwd, env=env, check=True, stdout=stream)


def tool(name, *args, **options):
    command([*PYTHON, "-m", "tools.phase9_" + name, *args], **options)


def regression(report, folder):
    settings = {
        "P9_TEST_DATABASE_URL": (folder / RUNTIME / "admin.dsn").read_text().strip(),
        "P9_TEST_CHROMA_URL": CHROMA,
        "P9_THRESHOLD_REPORT": str(report / "thresholds.json"),
        "P9_VALIDATION": "0",
    }
    path = report / "tests.xml"
    log = report / "pytest.log"
    command(
        [
            *PYTHON,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-o",
            "junit_family=legacy",
            "--tb=short",
            "--junitxml",
            path,
        ],
        log,
        settings,
    )
    tree = ElementTree.parse(path)
    for suite in tree.iter("testsuite"):
        suite.attrib.pop("hostname", None)
    tree.write(path, encoding="utf-8", xml_declaration=True)
    capture(report, "tests.xml", "thresholds.json")
    print(log.read_text().splitlines()[-1], flush=True)


def integration(report, workspace):
    with application(report, workspace, "http", "snapshot") as (folder, url):
        regression(report, folder)
        runtime = folder / RUNTIME
        admin = runtime / "admin.dsn"
        app = ["--url", url, "--accounts", runtime / "accounts.json"]
        tool("ledger", "--dsn-file", admin, "--output", report / "ledger.json")
        capture(report, "ledger.json")
        tool("ai_eval", *app, "--admin-dsn-file", admin, "--output", report / "ai.json")
        capture(report, "ai.json")
        tool("smoke", *app, "--admin-dsn-file", admin, output=report / "integration.json")
        capture(report, "integration.json")
        tool("kpi", "--dsn-file", runtime / "runtime.dsn", "--output", report / "kpi.json")
        capture(report, "kpi.json")
        tool(
            "fault_smoke",
            "--accounts",
            runtime / "accounts.json",
            "--admin-dsn-file",
            admin,
            "--chroma-url",
            CHROMA,
            output=report / "fault.json",
            extra={"P9_DATABASE_URL_FILE": str(runtime / "runtime.dsn")},
            cwd=folder,
        )
        capture(report, "fault.json")
        tool("load", *app, "--workers", "4", "--requests", "24", output=report / "load.json")
        capture(report, "load.json")
        replay = ROOT / "evidence/phase-09/closure/ai-live-v2.json"
        if replay.exists():
            tool("claim_replay", *app, "--report", replay, output=report / "replay.json")


def browser(report, workspace, name, mode, expected):
    with application(report, workspace, name, mode) as (folder, url):
        command(
            ["node", "tools/phase9_browser_smoke.mjs", url, folder / RUNTIME / "accounts.json"],
            extra={
                "P9_BROWSER_SCENARIO": "1",
                "P9_BROWSER_COPILOT": "1",
                "P9_BROWSER_COPILOT_EXPECT": expected,
                "P9_BROWSER_EVIDENCE": str(folder),
            },
        )
        shutil.copyfile(folder / "browser.json", report / (name + ".json"))
        capture(report, name + ".json")
        shutil.copyfile(folder / "S2-copilot-evidence.png", report / (name + ".png"))


def compare(report, workspace, cloud):
    args = []
    modes = ["rules", "local"]
    if cloud:
        modes.append("cloud")
    with ExitStack() as stack:
        for index, mode in enumerate(modes):
            folder, url = stack.enter_context(application(report, workspace, mode, mode, 55994 + index))
            args.extend(["--" + mode, url, folder / RUNTIME / "accounts.json"])
        tool("compare", *args, "--output", report / "comparison.json")
        capture(report, "comparison.json")


def local_probes(report, workspace):
    # Import clients after selecting the isolated inference endpoints.
    from tools.phase9_routes import run

    with application(report, workspace, "probe", "local") as (folder, _):
        runtime = folder / RUNTIME
        tool(
            "independent",
            "--runtime",
            runtime,
            "--chroma-url",
            CHROMA,
            "--dev-smoke",
            "--output",
            report / "independent.json",
        )
        capture(report, "independent.json")
        run(folder, report)
        tool(
            "load",
            "--scenario",
            "mixed",
            "--admin-dsn-file",
            runtime / "admin.dsn",
            "--local",
            "--chroma-url",
            CHROMA,
            "--workers",
            "2",
            "--requests",
            "4",
            "--batches",
            "2",
            "--steady-rate",
            "1",
            "--peak-rate",
            "4",
            output=report / "performance.json",
        )
        capture(report, "performance.json")


def verify(cloud):
    report = Path(tempfile.mkdtemp(prefix="verification-", dir=PRIVATE))
    print("Phase 9 reports:", report, flush=True)
    tool("candidate", report, "--profile", "mac")
    tool("models", "verify", output=report / "models.json")
    capture(report, "models.json")
    tool("scan", output=report / "dependencies.json")
    capture(report, "dependencies.json")
    command(
        ["node", "--test", "--test-reporter=tap", "tests/test_phase9_copilot_presentation.mjs"],
        report / "node.tap",
    )
    capture(report, "node.tap")
    with tempfile.TemporaryDirectory(prefix="trial-", dir=PRIVATE) as tmp:
        workspace = Path(tmp)
        unpack(report / "candidate.zip", workspace / "vector")
        with vector(workspace / "vector"):
            print("Testing the archive, all regression modules and HTTP flows", flush=True)
            integration(report, workspace)
            browser(report, workspace, "offline", "rules", "disabled")
            with model("embed"):
                browser(report, workspace, "outage", "local", "unavailable")
                with model("chat"):
                    browser(report, workspace, "local-web", "local", "local")
                    local_probes(report, workspace)
                    compare(report, workspace, cloud)
    tool("gate", report, "--seal")
    tool("gate", report, output=report / "ci.json")
    print("Mac gate passed", digest(report / "staging/phase9.zip"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("doctor", "init-lab", "verify"))
    parser.add_argument("--cloud", action="store_true", help="Spend two authorized synthetic calls in verify")
    args = parser.parse_args()
    if args.cloud and (args.action != "verify" or not os.environ.get("OPENAI_API_KEY")):
        parser.error("--cloud requires verify and a server-side key")
    if not __debug__:
        parser.error("enable assertion checks")
    os.umask(0o077)
    os.environ["P9_VALIDATION"] = "1"
    os.chdir(ROOT)
    if args.action == "init-lab":
        folder = Path(tempfile.mkdtemp(prefix="lab-", dir=PRIVATE))
        candidate = folder / "candidate.zip"
        candidate.write_bytes(archive())
        trial = folder / "simulator"
        unpack(candidate, trial)
        command(["bash", "tools/phase9_native.sh", "init"], cwd=trial)
        print("Isolated application root:", trial)
        return
    print(json.dumps(doctor()), flush=True)
    if args.action == "verify":
        verify(args.cloud)


if __name__ == "__main__":
    main()
