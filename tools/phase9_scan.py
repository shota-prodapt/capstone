"""CI checks on the simulator tree. Emit counts and public package IDs only."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import subprocess
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
SECRET = re.compile(rb"(?i)BEGIN (?:OPENSSH|RSA|EC|DSA)? ?PRIVATE KEY|sk-[a-zA-Z0-9_-]{20,}|gh[pousr]_[a-zA-Z0-9]{30,}|github_pat_[\w]{20,}|AKIA[A-Z0-9]{16}|(?:OPENAI_API_KEY|GH_TOKEN|GITHUB_TOKEN)\s*=\s*[\w-]{10,}")


def check_files():
    files = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
    checked = 0
    for name in filter(None, files):
        file = ROOT / name
        if (file.is_symlink() or not file.is_file() or not file.resolve().is_relative_to(ROOT)
                or file.suffix in {".key", ".dsn", ".pem", ".sqlite"}
                or file.name == ".env" or "private" in file.parts or SECRET.search(file.read_bytes())):
            raise SystemExit("tracked content check failed")
        checked += 1
    if not checked:
        raise SystemExit("tracked files required")
    return checked


def check_version(pair):
    name, version = pair
    with urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=20) as response:
        data = json.load(response)
    if data["info"]["version"] != version:
        raise ValueError("version mismatch")
    return [name, version, sorted(v["id"] for v in data["vulnerabilities"] if not v.get("withdrawn"))]


def check_packages():
    pinned = set()
    for source in ("requirements.lock", "requirements-db.txt"):
        for line in (ROOT / source).read_text().splitlines():
            match = re.fullmatch(r"([A-Za-z0-9._-]+)(?:\[binary\])?==([0-9a-z.]+)", line)
            if not match:
                raise ValueError("pin required")
            pinned.add(match.groups())
            if "[binary]" in line:
                pinned.add(("psycopg-binary", match[2]))
    with ThreadPoolExecutor(5) as pool:
        return list(pool.map(check_version, sorted(pinned)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packages-only", action="store_true")
    parser.add_argument("--app-only", action="store_true",
                        help="Require a clean app environment and no vector server in the app process")
    args = parser.parse_args()
    scanned = None if args.packages_only else check_files()
    rows = check_packages()
    findings = [row for row in rows if row[2]]
    print(json.dumps(dict(tracked_files=scanned, pinned_packages=len(rows), active_advisories=findings)))
    if args.app_only:
        from importlib.util import find_spec
        import os
        if find_spec("chromadb") is not None or os.environ.get("P9_CHROMA_URL"):
            raise SystemExit("separate vector service required")
        # The optional test service never goes into the application artifact.
        # The default full-stack scan remains blocking for all advisories.
        raise SystemExit(any(row[0] != "chromadb" for row in findings))
    raise SystemExit(bool(findings))
