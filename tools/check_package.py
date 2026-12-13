"""Verify the distribution before making changes. Local file checks only."""
import hashlib
from pathlib import Path
root=Path(__file__).resolve().parents[1]
lines=(root/'SHA256SUMS').read_text().splitlines()
seen=set()
for line in lines:
    expected,rel=line.split('  ',1)
    p=(root/rel).resolve()
    if not p.is_relative_to(root) or rel in seen or not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest()!=expected:
        raise SystemExit('FAIL: missing, duplicate, changed or invalid package member')
    seen.add(rel)
if not seen:raise SystemExit('Empty package')
print('PASS: verified',len(seen),'manifest entries')
