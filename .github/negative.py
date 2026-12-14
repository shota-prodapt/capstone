"""Run the actual gate on a private copy of the measurements with one known defect."""

import json
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

choices = {
    "functional": ("integration.json", ("incidents", "INC-42", "posted_paise"), 448001),
    "privacy": ("fault.json", ("outbound_plaintext_detected",), 1),
    "ai": ("thresholds.json", ("top3_hits",), 3),
}
group = sys.argv[1]
name, keys, value = choices[group]
with TemporaryDirectory() as directory:
    path = Path(directory)
    for file in (
        "trial.json",
        "node.tap",
        "candidate.zip",
        "dependencies.json",
        "tests.xml",
        "ai.json",
        "integration.json",
        "fault.json",
        "thresholds.json",
    ):
        shutil.copyfile(Path("private/report") / file, path / file)
    target = path / name
    data = json.loads(target.read_text())
    node = data
    for key in keys[:-1]:
        node = node[key]
    if node[keys[-1]] == value:
        raise SystemExit("Baseline already contains the injected condition")
    node[keys[-1]] = value
    target.write_text(json.dumps(data))
    subprocess.run(
        [
            sys.executable,
            "-B",
            "tools/phase9_evidence.py",
            str(path),
            "node.tap",
            "tests.xml",
            "integration.json",
            "thresholds.json",
            "fault.json",
            "ai.json",
            "dependencies.json",
        ],
        check=True,
    )
    command = [sys.executable, "-B", "tools/phase9_gate.py", "--profile", "ci", str(path)]
    subprocess.run([*command, "--seal"], check=True)
    run = subprocess.run(
        [*command, "--baseline-only"],
        text=True,
        capture_output=True,
    )
    # A missing input, crash or dependency problem must fail this control.
    if run.returncode != 1 or run.stderr.strip() != "blocked: " + group:
        raise SystemExit("Unexpected gate result for " + group)
    if (path / "review.json").exists() or (path / "staging").exists():
        raise SystemExit("Unexpected review record for " + group)
    print(group, "injected condition blocked, no staged archive or review record created")
