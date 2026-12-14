"""Install or run the optional, pinned Apple Silicon inference services.

Only 'install' downloads files. Both servers read validated, local GGUF models
and run on loopback without inheriting API keys or the caller's home directory.
Use one terminal per server, or the Phase 9 stack launcher.
"""

import argparse
import json
import os
import platform
import signal
import stat
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass
from hashlib import file_digest
from pathlib import Path

PRIVATE = Path(__file__).resolve().parents[1] / "private"
MODELS = PRIVATE / "models"
BUILD = "b13171"
CHAT_PORT = (
    55991 if os.getenv("P9_VALIDATION") == "1" else (56001 if os.getenv("P9_SIDE_BY_SIDE") == "1" else 55961)
)
EMBED_PORT = CHAT_PORT + 1


@dataclass(frozen=True)
class Asset:
    url: str
    size: int
    sha256: str

    @property
    def filename(self):
        return self.url.rsplit("/", 1)[1]


SERVER = Asset(
    f"https://github.com/ggml-org/llama.cpp/releases/download/{BUILD}/llama-{BUILD}-bin-macos-arm64.tar.gz",
    17_281_988,
    "2aabc6be47f7287c30c734c6af2118a765b8e1db17bde84af3a34c134561d84b",
)
CHAT = Asset(
    "https://huggingface.co/unsloth/Qwen3-4B-Instruct-2507-GGUF/resolve/"
    "a06e946bb6b655725eafa393f4a9745d460374c9/Qwen3-4B-Instruct-2507-Q4_K_M.gguf",
    2_497_281_120,
    "3605803b982cb64aead44f6c1b2ae36e3acdb41d8e46c8a94c6533bc4c67e597",
)
EMBED = Asset(
    "https://huggingface.co/CompendiumLabs/bge-small-en-v1.5-gguf/resolve/"
    "d32f8c040ea3b516330eeb75b72bcc2d3a780ab7/bge-small-en-v1.5-f16.gguf",
    67_308_128,
    "f0b2fef971e8366438bfd2d9aefea1b0115919389448806d290237f638bae999",
)
ASSETS = (SERVER, EMBED, CHAT)


class ModelError(Exception):
    pass


def private_dir(path, create):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ModelError("The model directories must be private and owner-controlled.")


def check(path, asset):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_size != asset.size
            or file_digest(stream, "sha256").hexdigest() != asset.sha256
        ):
            raise ModelError("Invalid model asset or permissions: " + asset.filename)


def provision(asset, *, download=False):
    target = MODELS / asset.filename
    if download and not os.path.lexists(target):
        with tempfile.NamedTemporaryFile(dir=MODELS) as temp:
            subprocess.run(
                [
                    "/usr/bin/curl",
                    "-q",
                    "--proto",
                    "=https",
                    "--proto-redir",
                    "=https",
                    "--connect-timeout",
                    "30",
                    "--max-time",
                    "3600",
                    "--retry",
                    "2",
                    "--max-filesize",
                    str(asset.size),
                    "-fsSL",
                    asset.url,
                    "-o",
                    temp.name,
                ],
                check=True,
                env={"PATH": os.defpath},
            )
            check(temp.name, asset)
            os.link(temp.name, target)
    check(target, asset)
    return target


def server_args(role, executable, model):
    args = [
        str(executable),
        "--host",
        "127.0.0.1",
        "--offline",
        "--no-webui",
        "--no-slots",
        "--log-disable",
        "--parallel",
        "1",
        "--model",
        str(model),
    ]
    if role == "embed":
        return args + [
            "--port",
            str(EMBED_PORT),
            "--alias",
            "local-embed",
            "--embedding",
            "--pooling",
            "cls",
            "--ctx-size",
            "512",
            "--batch-size",
            "2048",
            "--ubatch-size",
            "2048",
        ]
    if role == "chat":
        return args + [
            "--port",
            str(CHAT_PORT),
            "--alias",
            "local-chat",
            "--ctx-size",
            "8192",
            "--n-gpu-layers",
            "auto",
        ]
    raise ModelError("Unknown role")


def serve(role):
    archive = provision(SERVER)
    model = provision(CHAT if role == "chat" else EMBED)
    # A fresh extraction also prevents reuse of a stale binary or dylib.
    with tempfile.TemporaryDirectory(dir=MODELS) as directory:
        with tarfile.open(archive, "r:gz") as bundle:
            bundle.extractall(directory, filter="data")
        binary = Path(directory) / ("llama-" + BUILD) / "llama-server"
        args = server_args(role, binary, model)
        env = {"HOME": directory, "TMPDIR": directory, "PATH": os.defpath}
        process = subprocess.Popen(args, cwd=directory, env=env)
        signal.signal(signal.SIGTERM, lambda *_: process.terminate())
        try:
            return process.wait()
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "verify", "chat", "embed"))
    action = parser.parse_args().action
    if (platform.system(), platform.machine()) != ("Darwin", "arm64"):
        parser.error("These binaries require an Apple Silicon Mac.")
    os.umask(0o077)
    try:
        download = action == "install"
        for path in (PRIVATE, MODELS):
            private_dir(path, download)
        if action in ("chat", "embed"):
            return serve(action)
        for asset in ASSETS:
            provision(asset, download=download)
        print(json.dumps([vars(asset) for asset in ASSETS], indent=2))
        return 0
    except ModelError as error:
        parser.exit(1, str(error) + "\n")
    except (OSError, subprocess.SubprocessError, tarfile.TarError):
        parser.exit(
            1,
            "Local model startup or verification failed. Check installation and permissions.\n",
        )


if __name__ == "__main__":
    raise SystemExit(main())
