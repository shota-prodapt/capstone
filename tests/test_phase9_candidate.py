from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

import pytest

from tools.phase9_candidate import archive, stage, verify


def test_reproducible_app_only_and_single_promotion(tmp_path):
    path = tmp_path / "candidate.zip"
    data = archive()
    assert data == archive()
    path.write_bytes(data)
    with ZipFile(BytesIO(data)) as packed:
        names = set(packed.namelist())
        assert {"app/main.py", "app/web/copilot-presentation.js", "tools/phase9_runtime.txt"} <= names
        assert all(
            name.startswith(("app/", "tools/phase9_")) or name == "requirements.lock" for name in names
        )
    digest = sha256(data).hexdigest()
    stage(path, digest)
    assert verify(tmp_path / "staging/phase9.zip") == data
    with pytest.raises(FileExistsError):
        stage(path, digest)


def test_missing_tampered_or_unmeasured_build_never_staged(tmp_path):
    path = tmp_path / "candidate.zip"
    data = archive()
    digest = sha256(data).hexdigest()
    for payload, expected in [(None, digest), (data + b"!", digest), (data, "0" * 64)]:
        if payload is not None:
            path.write_bytes(payload)
        with pytest.raises(ValueError):
            stage(path, expected)
        assert not (tmp_path / "staging").exists()
