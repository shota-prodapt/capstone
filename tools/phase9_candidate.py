"""Produce a byte-reproducible synthetic app archive, excluding local state and scorers."""

import argparse
import os
import tempfile
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
MEMBERS = (
    "requirements.lock",
    "tools/phase9_runtime.txt",
    "tools/phase9_native.sh",
    "tools/phase9_chroma.py",
    "tools/phase9_models.py",
    "tools/phase9_stack.py",
    "tools/phase9_stream_worker.py",
    *(
        "app/" + name
        for name in (
            "__init__.py",
            "additional_controls.py",
            "bill_snapshot.py",
            "bootstrap.py",
            "business_grounding.py",
            "cloud_verifier.py",
            "vector_search.py",
            "copilot_catalog.py",
            "copilot.py",
            "data.py",
            "finance.py",
            "grounding.py",
            "main.py",
            "monitor.py",
            "ops.sql",
            "privacy.py",
            "protected_intake.py",
            "provision.py",
            "public_aggregate_profile.json",
            "public_profiles.py",
            "rag.py",
            "revenue.py",
            "schema.sql",
            "security.py",
            "workflow.sql",
            "web/app.css",
            "web/app.js",
            "web/copilot-presentation.js",
            "web/index.html",
        )
    ),
)


def archive(root=ROOT):
    output = BytesIO()
    with ZipFile(output, "w") as bundle:
        for name in sorted(MEMBERS):
            path = root / name
            if not path.is_file() or path.resolve() != path:
                raise ValueError("invalid package member")
            bundle.writestr(ZipInfo(name), path.read_bytes())
    return output.getvalue()


def verify(path):
    if path.is_symlink() or not path.is_file() or path.read_bytes() != (current := archive()):
        raise ValueError("missing or changed application build")
    return current


def stage(path, expected):
    payload = verify(path)
    if sha256(payload).hexdigest() != expected:
        raise ValueError("unmeasured application build")
    dest = path.parent / "staging"
    dest.mkdir(mode=0o700, exist_ok=False)
    with tempfile.NamedTemporaryFile(dir=dest) as scratch:
        scratch.write(payload)
        scratch.flush()
        os.link(scratch.name, dest / "phase9.zip")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--profile", choices=("mac", "ci"), default="mac")
    args = parser.parse_args()
    if __package__:
        from .phase9_evidence import begin
    else:
        from phase9_evidence import begin
    begin(args.directory, args.profile)
    location = args.directory / "candidate.zip"
    with location.open("xb") as target:
        target.write(archive())
    print(sha256(verify(location)).hexdigest())
