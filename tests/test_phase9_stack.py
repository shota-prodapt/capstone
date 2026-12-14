"""The demo launcher keeps cloud access explicit and local ports private."""

import socket

import pytest

from tools.phase9_stack import app_environment, check_ports


@pytest.mark.parametrize("mode", ("local", "rules"))
def test_offline_launch_never_passes_an_inherited_cloud_key(monkeypatch, mode):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    monkeypatch.setenv("P9_SNAPSHOT_EXPLANATIONS", "1")
    monkeypatch.setenv("P9_CHROMA_URL", "https://invalid.example")
    env = app_environment(mode, 8849)
    assert env["P9_LIVE_BUSINESS"] == env["P9_LIVE_SMOKE"] == "0"
    assert "OPENAI_API_KEY" not in env and "P9_SNAPSHOT_EXPLANATIONS" not in env
    if mode == "local":
        assert env["P9_LOCAL_RAG"] == "1" and env["P9_CHROMA_URL"] == "http://127.0.0.1:55963"
    else:
        assert env["P9_LOCAL_RAG"] == "0" and "P9_CHROMA_URL" not in env


def test_cloud_uses_explicit_credentials_and_fixed_origin(monkeypatch):
    with pytest.raises(ValueError):
        app_environment("cloud", 8849)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://invalid.example")
    env = app_environment("cloud", 8849)
    assert env["OPENAI_BASE_URL"] == "https://api.openai.com/v1"
    assert env["P9_LIVE_BUSINESS"] == env["P9_LOCAL_RAG"] == "1"


def test_port_collision_cannot_reuse_another_service():
    with pytest.raises(ValueError):
        check_ports([8849, 8849])
    with socket.socket() as used:
        used.bind(("127.0.0.1", 0))
        with pytest.raises(RuntimeError):
            check_ports([used.getsockname()[1]])


def test_side_by_side_ports_are_explicit(monkeypatch):
    monkeypatch.setenv("P9_VALIDATION", "1")
    monkeypatch.setenv("P9_SIDE_BY_SIDE", "1")
    env = app_environment("local", 8859, side_by_side=True)
    assert env["P9_CHROMA_URL"] == "http://127.0.0.1:56003"
    assert "P9_VALIDATION" not in env and env["P9_SIDE_BY_SIDE"] == "1"
    assert app_environment("local", 8859)["P9_SIDE_BY_SIDE"] == "0"
