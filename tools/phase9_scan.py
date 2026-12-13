"""Block release on unverified files, Python pins, or direct Chroma advisories."""

import argparse
import json
import re
import subprocess
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from importlib import metadata, util
from pathlib import Path
from urllib.parse import urlencode

if __package__:
    from .phase9_chroma import RELEASE, VERSION, ChromaError, https_open, verify
else:
    from phase9_chroma import RELEASE, VERSION, ChromaError, https_open, verify

ROOT = Path(__file__).resolve().parents[1]
CARGO_SHA = "ccc181d8494e9f5bc0ce26999384983aa63e49cfbea1a89d5c954c7529313a4a"
LOCKS = ("requirements.lock", "tools/phase9_runtime.txt")
PYPI = frozenset({"pypi.org"})
GITHUB = frozenset({"api.github.com"})
RAW = frozenset({"raw.githubusercontent.com"})
CARGO_LOCK = f"https://raw.githubusercontent.com/chroma-core/chroma/{RELEASE}/Cargo.lock"
RUSTSEC_TREE = "https://api.github.com/repos/RustSec/advisory-db/git/trees/main?recursive=1"
GITHUB_ADVISORIES = "https://api.github.com/advisories"
SECRET = re.compile(
    rb"(?i)BEGIN (?:OPENSSH|RSA|EC|DSA)? ?PRIVATE KEY|sk-[a-zA-Z0-9_-]{20,}|gh[pousr]_[a-zA-Z0-9]{30,}|github_pat_[\w]{20,}|AKIA[A-Z0-9]{16}|(?:OPENAI_API_KEY|GH_TOKEN|GITHUB_TOKEN)\s*=\s*[\w-]{10,}"
)
PIN = re.compile(r"([A-Za-z0-9._-]+)(?:\[(binary)\])?==([0-9][0-9A-Za-z.+!-]*)")
RUST_PACKAGE = re.compile(r"chroma(?:[a-z0-9_-]*)\Z")
RUST_ADVISORY_PATH = re.compile(r"crates/(chroma[a-z0-9_-]*)/(RUSTSEC-\d{4}-\d+)\.md\Z")
PUBLIC_TREES = (".github", "app", "docs", "eval", "evidence", "fixtures", "tests", "tools")
IGNORED_DIRS = {"__pycache__", ".pytest_cache"}
SENSITIVE_SUFFIXES = {".key", ".dsn", ".pem", ".sqlite", ".sqlite3", ".p12", ".pfx"}


class ScanError(ValueError):
    """An invalid local artifact or unverified public security inventory."""


def candidate_files():
    if (ROOT / ".git").exists() or (ROOT / ".git").is_symlink():
        top = Path(
            subprocess.check_output(["git", "rev-parse", "--show-toplevel"], cwd=ROOT, text=True).strip()
        ).resolve()
        if top != ROOT:
            raise ScanError("the Git root must match this project")
        names = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).split(b"\0")
        return [ROOT / Path(name.decode()) for name in names if name]
    files = [
        path
        for path in ROOT.iterdir()
        if (path.is_file() or path.is_symlink())
        and path.name != ".DS_Store"
        and (not path.name.startswith(".env") or path.name == ".env.example")
        and path.suffix.lower() not in SENSITIVE_SUFFIXES
    ]
    for name in PUBLIC_TREES:
        directory = ROOT / name
        if directory.is_symlink():
            raise ScanError("a project scan directory is a symlink")
        for dirname, directories, filenames in directory.walk(follow_symlinks=False):
            directories[:] = [name for name in directories if name not in IGNORED_DIRS]
            files.extend(dirname / item for item in filenames if item != ".DS_Store")
    return files


def check_files():
    files = candidate_files()
    if not files:
        raise ScanError("project files are missing")
    for file in files:
        if (
            file.is_symlink()
            or not file.is_file()
            or not file.resolve().is_relative_to(ROOT)
            or file.suffix.lower() in SENSITIVE_SUFFIXES
            or (file.name.startswith(".env") and file.name != ".env.example")
            or "private" in file.relative_to(ROOT).parts
        ):
            raise ScanError("project file path check failed")
        if SECRET.search(file.read_bytes()):
            raise ScanError("project content check failed")
    return len(files)


def public_json(url, hosts):
    with https_open(url, hosts) as response:
        payload = response.read(32 * 1024 * 1024 + 1)
    if len(payload) > 32 * 1024 * 1024:
        raise ScanError("public advisory response exceeds scan bounds")
    return json.loads(payload)


def check_version(pair):
    name, version = pair
    data = public_json(f"https://pypi.org/pypi/{name}/{version}/json", PYPI)
    if data["info"]["version"] != version or not isinstance(data["vulnerabilities"], list):
        raise ScanError("PyPI package metadata is incomplete")
    return [name, version, sorted(v["id"] for v in data["vulnerabilities"] if not v.get("withdrawn"))]


def check_packages():
    try:
        metadata.distribution("chromadb")
    except metadata.PackageNotFoundError:
        pass
    else:
        raise ScanError("the Python chromadb distribution is installed")
    if util.find_spec("chromadb") is not None:
        raise ScanError("the Python chromadb package is importable")
    pins = {}
    for source in LOCKS:
        source_pins = []
        for line in (ROOT / source).read_text(encoding="utf-8").splitlines():
            data = PIN.fullmatch(line.split("#", 1)[0].strip())
            if not data:
                if not line.split("#", 1)[0].strip():
                    continue
                raise ScanError("a Python package is not exactly pinned")
            raw_name, extra, version = data.groups()
            name = re.sub(r"[-_.]+", "-", raw_name.lower())
            if name == "chromadb" or (extra and name != "psycopg"):
                raise ScanError("a disallowed Python package or extra is pinned")
            for dependency in (name, "psycopg-binary") if extra else (name,):
                previous = pins.setdefault(dependency, version)
                if previous != version:
                    raise ScanError("a Python package has conflicting pins")
                source_pins.append(dependency)
        if not source_pins:
            raise ScanError("a dependency lock is empty")
    if not {"psycopg", "psycopg-binary"}.issubset(pins):
        raise ScanError("both PostgreSQL runtime packages must be pinned")
    with ThreadPoolExecutor(max_workers=5) as pool:
        return list(pool.map(check_version, sorted(pins.items())))


def chroma_crates():
    with https_open(CARGO_LOCK, RAW, accept="text/plain") as response:
        contents = response.read(3_000_000)
    if len(contents) == 3_000_000:
        raise ScanError("Chroma release crate inventory exceeds scan bounds")
    if sha256(contents).hexdigest() != CARGO_SHA:
        raise ScanError("Chroma release inventory digest mismatch")
    packages = tomllib.loads(contents.decode())["package"]
    direct = sorted({(p["name"], p["version"]) for p in packages if RUST_PACKAGE.fullmatch(p["name"])})
    if not direct or not any(version == VERSION for _, version in direct):
        raise ScanError("Chroma release crate inventory does not match the binary version")
    return direct, sha256(contents).hexdigest()


def _rustsec_candidates(direct):
    tree = public_json(RUSTSEC_TREE, GITHUB)
    entries = tree.get("tree")
    tree_sha = tree.get("sha", "")
    if (
        not re.fullmatch(r"[0-9a-f]{40}", tree_sha)
        or tree.get("truncated") is not False
        or not isinstance(entries, list)
        or not any(entry.get("path", "").startswith("crates/") for entry in entries)
    ):
        raise ScanError("RustSec tree is missing or truncated")
    crates = {name for name, _ in direct}
    candidates = sorted(
        {
            match[2]
            for entry in entries
            if entry.get("type") == "blob"
            and (match := RUST_ADVISORY_PATH.fullmatch(entry.get("path", "")))
            and match[1] in crates
        }
    )
    return candidates, tree_sha


def _github_affected(direct):
    active = set()
    for start in range(0, len(direct), 15):
        names = ",".join(f"{name}@{version}" for name, version in direct[start : start + 15])
        params = urlencode({"ecosystem": "rust", "affects": names, "per_page": 100, "type": "reviewed"})
        url = f"{GITHUB_ADVISORIES}?{params}"
        # The query targets at most 15 package/version pairs. An unexpectedly
        # large response must be checked explicitly before a release proceeds.
        with https_open(url, GITHUB) as response:
            if 'rel="next"' in response.headers.get("Link", ""):
                raise ScanError("direct Rust advisory lookup requires pagination")
            records = json.load(response)
        if not isinstance(records, list) or any(
            not isinstance(record.get("ghsa_id"), str) for record in records
        ):
            raise ScanError("direct Rust advisory response is incomplete")
        for record in records:
            if not record.get("withdrawn_at"):
                active.add(record["ghsa_id"])
    return sorted(active)


def check_rust():
    rust = verify()
    direct, source_checksum = chroma_crates()
    # Cross-check explicit RustSec package matches against GitHub's package@
    # version range evaluator. A RustSec entry absent from the filtered global
    # index is conservatively reported for review, rather than silently waived.
    candidates, tree_sha = _rustsec_candidates(direct)
    github = _github_affected(direct)
    return (
        {
            **rust,
            "direct_crates_checked": len(direct),
            "cargo_lock_sha256": source_checksum,
            "rustsec_tree_sha": tree_sha,
            "rustsec_package_candidates": candidates,
            "scope": "authenticated release binary and direct Chroma crate names, excluding transitive Rust dependencies",
        },
        sorted(set(candidates + github)),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        scanned = check_files()
        packages = check_packages()
        rust, rust_advisories = check_rust()
    except (ChromaError, ScanError) as error:
        parser.exit(1, f"Phase 9 scan blocked: {error}\n")
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        parser.exit(1, "Phase 9 scan blocked: a required artifact or advisory source could not be verified\n")
    findings = [row for row in packages if row[2]]
    if rust_advisories:
        findings.append(["rust-chroma-direct", VERSION, rust_advisories])
    print(
        json.dumps(
            {
                "tracked_files": scanned,
                "pinned_packages": len(packages),
                "active_advisories": findings,
                "rust": rust,
            },
            sort_keys=True,
        )
    )
    return int(bool(findings))


if __name__ == "__main__":
    sys.exit(main())
