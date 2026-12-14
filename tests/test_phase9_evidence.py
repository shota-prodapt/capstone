"""Reject incomplete, substituted and stale trials before simulator staging."""

import os

import pytest

from tools import phase9_evidence as evidence
from tools.phase9_candidate import archive
from tools.phase9_lab import environment, unpack


def trial(path):
    evidence.begin(path, "ci")
    (path / "candidate.zip").write_bytes(archive())
    for name in evidence.CORE:
        (path / name).write_text("{}")
    (path / "node.tap").write_text("# pass 6\n# fail 0\n# skipped 0\n# cancelled 0\n")

    evidence.capture(path, *evidence.CORE)


def test_old_results_cannot_be_copied_between_trials(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    for directory in (first, second):
        directory.mkdir()
        trial(directory)
    marker = "integration.json.receipt"
    (second / marker).write_bytes((first / marker).read_bytes())
    with pytest.raises(ValueError, match="receipt"):
        evidence.seal(second, "ci")
    (first / "ai.json").write_text('{"replaced":true}')
    with pytest.raises(ValueError, match="changed"):
        evidence.seal(first, "ci")
    with pytest.raises(FileExistsError):
        evidence.capture(first, "ai.json")


def test_measurements_cannot_be_reused_after_change(tmp_path, monkeypatch):
    trial(tmp_path)
    evidence.seal(tmp_path, "ci")
    assert evidence.checked_inputs(tmp_path, "ci")["source"] == evidence.source_digest()
    with pytest.raises(ValueError):
        evidence.checked_inputs(tmp_path, "mac")
    with pytest.raises(ValueError):
        evidence.begin(tmp_path, "ci")
    with monkeypatch.context() as patch:
        patch.setattr(evidence, "source_digest", lambda: "another build")
        with pytest.raises(ValueError, match="source"):
            evidence.checked_inputs(tmp_path, "ci")
    (tmp_path / "ai.json").write_text('{"old":true}')
    with pytest.raises(ValueError, match="changed"):
        evidence.checked_inputs(tmp_path, "ci")


def test_stale_missing_and_incomplete_evidence(tmp_path):
    trial(tmp_path)
    report = tmp_path / "tests.xml"
    os.utime(report, (1, 1))
    with pytest.raises(ValueError, match="stale"):
        evidence.seal(tmp_path, "ci")
    report.unlink()
    with pytest.raises(ValueError, match="missing"):
        evidence.seal(tmp_path, "ci")
    report.write_text("fresh")
    (tmp_path / "node.tap").write_text("# fail 1")
    with pytest.raises(ValueError, match="incomplete"):
        evidence.seal(tmp_path, "ci")
    assert not (tmp_path / "measurements.json").exists()


def test_lab_uses_distinct_root_and_no_inherited_connections(tmp_path, monkeypatch):
    for name in (
        "P9_DATABASE_URL_FILE",
        "P9_ACCOUNTS_FILE",
        "OPENAI_API_KEY",
        "PGHOSTADDR",
        "P9_TEST_DATABASE_URL",
    ):
        monkeypatch.setenv(name, "inherited")
        assert name not in environment()
    trial(tmp_path)
    folder = tmp_path / "dedicated"
    unpack(tmp_path / "candidate.zip", folder)
    assert (folder / ".phase9-validation").is_file()
    assert not (folder / "private").exists()
    with pytest.raises(FileExistsError):
        unpack(tmp_path / "candidate.zip", folder)
