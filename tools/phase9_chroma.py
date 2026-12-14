"""Install, verify, or run the pinned Chroma standalone release on loopback."""

import argparse
import json
import os
import platform
import ssl
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

import certifi

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = ROOT / "private"
BINARY = PRIVATE / "chroma"
STORAGE = PRIVATE / ("chroma-validation" if os.getenv("P9_VALIDATION") == "1" else "chroma-v7")
VERSION = "1.4.4"
RELEASE = f"cli-{VERSION}"
RELEASE_BASE = f"https://github.com/chroma-core/chroma/releases/download/{RELEASE}/"
RELEASE_HOSTS = frozenset(
    {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}
)


@dataclass(frozen=True)
class Asset:
    name: str
    size: int
    digest: str


# Recorded from the upstream cli-1.4.4 release asset metadata.
ASSETS = {
    ("Darwin", "arm64"): Asset(
        "chroma-macos-arm64",
        60_527_064,
        "3daa51a58f3792092e53b1a2ab574478665d07868fbd6cd6730a60a1794663e5",
    ),
    ("Linux", "x86_64"): Asset(
        "chroma-linux",
        535_681_216,
        "807e8ed0ef9e37a00905bedaa58ca540df734b7cbc51497a67bc5ea3cbd58d5d",
    ),
}


class ChromaError(RuntimeError):
    """A fixed, non-sensitive installer or integrity error."""


def asset_for_host():
    asset = ASSETS.get((platform.system(), platform.machine()))
    if asset is None:
        raise ChromaError("unsupported Chroma platform")
    return asset


def _allow_url(url, hosts):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in hosts or parsed.username or parsed.password:
        raise ChromaError("unexpected download destination")


class _SafeRedirect(HTTPRedirectHandler):
    def __init__(self, hosts):
        self.hosts = hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _allow_url(newurl, self.hosts)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def https_open(url, hosts, *, timeout=30, accept="application/json"):
    _allow_url(url, hosts)
    context = ssl.create_default_context(cafile=certifi.where())
    opener = build_opener(HTTPSHandler(context=context), _SafeRedirect(hosts))
    return opener.open(
        Request(url, headers={"User-Agent": "Telecom-RA-Phase9", "Accept": accept}), timeout=timeout
    )


def _private_dir(path, *, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    try:
        identity = path.lstat()
    except FileNotFoundError:
        raise ChromaError("private Chroma directory is missing") from None
    if (
        not stat.S_ISDIR(identity.st_mode)
        or identity.st_uid != os.getuid()
        or stat.S_IMODE(identity.st_mode) != 0o700
    ):
        raise ChromaError("private Chroma directory must be owner-only")


def _file_digest(path, size):
    try:
        desc = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise ChromaError("verified Chroma binary is missing or unreadable") from None
    with os.fdopen(desc, "rb") as file:
        identity = os.fstat(file.fileno())
        if (
            not stat.S_ISREG(identity.st_mode)
            or identity.st_uid != os.getuid()
            or stat.S_IMODE(identity.st_mode) != 0o700
        ):
            raise ChromaError("Chroma binary must be an owner-only executable")
        if identity.st_size != size:
            raise ChromaError("Chroma binary size mismatch")
        checksum = sha256()
        for block in iter(lambda: file.read(1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()


def _runtime_env():
    return {
        "PATH": os.defpath,
        "XDG_CACHE_HOME": str(STORAGE / "cache"),
        "XDG_CONFIG_HOME": str(STORAGE / "config"),
        "ANONYMIZED_TELEMETRY": "False",
        "CHROMA_TELEMETRY_ENABLED": "false",
        "RUST_LOG": "warn",
    }


def verify():
    _private_dir(PRIVATE)
    asset = asset_for_host()
    checksum = _file_digest(BINARY, asset.size)
    if checksum != asset.digest:
        raise ChromaError("Chroma binary SHA-256 mismatch")
    result = subprocess.run(
        [str(BINARY), "--version"],
        cwd=PRIVATE,
        env=_runtime_env(),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if result.returncode or result.stdout.strip() != f"chroma {VERSION}":
        raise ChromaError("Chroma binary version mismatch")
    return {
        "asset": asset.name,
        "release": RELEASE,
        "version": VERSION,
        "sha256": checksum,
        "bytes": asset.size,
    }


def install():
    _private_dir(PRIVATE, create=True)
    if os.path.lexists(BINARY):
        return verify()
    asset = asset_for_host()
    desc, temp_name = tempfile.mkstemp(prefix=".chroma-download.", dir=PRIVATE)
    temp = Path(temp_name)
    try:
        checksum = sha256()
        total = 0
        with os.fdopen(desc, "wb") as output:
            with https_open(
                RELEASE_BASE + asset.name, RELEASE_HOSTS, timeout=120, accept="application/octet-stream"
            ) as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    total += len(block)
                    if total > asset.size:
                        raise ChromaError("Chroma download size mismatch")
                    checksum.update(block)
                    output.write(block)
            output.flush()
            os.fsync(output.fileno())
            os.fchmod(output.fileno(), 0o700)
        if total != asset.size or checksum.hexdigest() != asset.digest:
            raise ChromaError("Chroma download fails the pinned asset checks")
        try:
            os.link(temp, BINARY, follow_symlinks=False)
        except FileExistsError:
            pass
    finally:
        temp.unlink(missing_ok=True)
    return verify()


def run(port):
    verify()
    _private_dir(STORAGE, create=True)
    _private_dir(STORAGE / "cache", create=True)
    _private_dir(STORAGE / "config", create=True)
    os.umask(0o077)
    os.chdir(STORAGE)
    os.execve(
        BINARY,
        [str(BINARY), "run", "--host", "127.0.0.1", "--port", str(port), "--path", str(STORAGE)],
        _runtime_env(),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "verify", "run"))
    parser.add_argument("--port", type=int, default=8810)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("--port must be between 1024 and 65535")
    try:
        if args.action == "run":
            run(args.port)
        else:
            print(json.dumps(install() if args.action == "install" else verify(), sort_keys=True))
    except ChromaError as error:
        parser.exit(1, f"Chroma operation blocked: {error}\n")
    except (OSError, subprocess.SubprocessError):
        parser.exit(1, "Chroma operation blocked: local execution or public release access failed\n")


if __name__ == "__main__":
    main()
