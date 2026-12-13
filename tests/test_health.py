import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class Health(unittest.TestCase):
    def test_minimal_runtime(self):
        # Only the probe module is copied into the disposable runtime.
        code = """
import os,secrets
from fastapi.testclient import TestClient
from health import app
k=secrets.token_hex(24)
with TestClient(app) as c:
    assert c.get('/health').status_code==503
    os.environ['P8_HEALTH_KEY']=k
    assert c.get('/health').status_code==401
    assert c.get('/health',headers={'Authorization':'Bearer invalid'}).status_code==401
    response=c.get('/health',headers={'Authorization':'Bearer '+k})
    assert response.status_code==200 and response.json()=={'status':'ok','correlation_id':'corr-42'}
"""
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            Path(tmp, "health.py").write_bytes((ROOT / "tools/health.py").read_bytes())
            for _ in range(2):
                p = subprocess.run(
                    [sys.executable, "-B", "-c", code],
                    cwd=tmp,
                    env={"PYTHONUTF8": "1"},
                    capture_output=True,
                    timeout=30,
                )
                self.assertEqual(p.returncode, 0, p.stderr.decode()[-300:])
