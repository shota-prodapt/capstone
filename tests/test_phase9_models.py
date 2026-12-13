"""Portable integrity and network boundary checks for the optional Mac backend."""

import os
from hashlib import sha256
from pathlib import Path

import pytest

from tools import phase9_models as models


def sample(content=b"weight"):
    return models.Asset("https://example.com/test.gguf", len(content), sha256(content).hexdigest())


def test_local_servers_are_distinct_loopback_offline_services():
    for role, alias, port in (
        ("chat", "local-chat", 55961),
        ("embed", "local-embed", 55962),
    ):
        args = models.server_args(role, Path("/llama-server"), Path("/local-model"))
        assert args[args.index("--host") + 1] == "127.0.0.1"
        assert args[args.index("--alias") + 1] == alias
        assert args[args.index("--port") + 1] == str(port)
        assert {"--no-webui", "--offline", "--no-slots", "--log-disable"} <= set(args)
        assert ("--embedding" in args) == (role == "embed")
    with pytest.raises(models.ModelError):
        models.server_args("invalid", "server", "model")


def test_verification_rejects_corruption_permissions_and_links(tmp_path, monkeypatch):
    monkeypatch.setattr(models, "MODELS", tmp_path)
    asset = sample()
    model = tmp_path / asset.filename
    with pytest.raises(FileNotFoundError):
        models.provision(asset)
    model.write_bytes(b"weight")
    model.chmod(0o600)
    assert models.provision(asset) == model
    model.chmod(0o644)
    with pytest.raises(models.ModelError):
        models.provision(asset)
    model.chmod(0o600)
    for contents in (b"broken", b"x"):
        model.write_bytes(contents)
        with pytest.raises(models.ModelError):
            models.provision(asset, download=True)
        assert model.read_bytes() == contents
    link = tmp_path / "link"
    link.symlink_to(model)
    with pytest.raises(OSError):
        models.check(link, sample(b"x"))
    with pytest.raises(models.ModelError):
        models.private_dir(link, create=False)


def test_install_publishes_only_verified_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(models, "MODELS", tmp_path)
    monkeypatch.setenv("PRIVATE_DEMO_SECRET", "must-not-be-forwarded")
    asset = sample()
    target = tmp_path / asset.filename
    payloads = iter((b"broken", b"weight"))

    def fake_download(args, *, check, env):
        assert check and env == {"PATH": os.defpath}
        assert "=https" == args[args.index("--proto-redir") + 1]
        Path(args[-1]).write_bytes(next(payloads))

    monkeypatch.setattr(models.subprocess, "run", fake_download)
    with pytest.raises(models.ModelError):
        models.provision(asset, download=True)
    assert not list(tmp_path.iterdir())
    assert models.provision(asset, download=True) == target
    assert models.provision(asset, download=True) == target
    assert list(tmp_path.iterdir()) == [target]
