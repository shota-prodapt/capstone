"""Convert private synthetic JSON Lines to token-only files with exclusive creation."""

import argparse
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from app.protected_intake import classify_message, protect


def stage(source, target, keyfile):
    if any(p.is_symlink() or not p.is_file() or p.stat().st_mode & 0o077 for p in (source, keyfile)):
        raise ValueError("private_input_required")
    key = keyfile.read_bytes()
    count = 0
    with source.open() as records, NamedTemporaryFile(dir=target.parent, mode="w") as output:
        for line in records:
            item = json.loads(line)
            if not isinstance(item, dict):
                raise ValueError("invalid_profile")
            data = (
                classify_message(item["channel"], item.get("body"))
                if "channel" in item
                else protect(item, key)
            )
            output.write(json.dumps(data, sort_keys=True) + "\n")
            count += 1
        if not count:
            raise ValueError("empty_input")
        output.flush()
        os.fsync(output.fileno())
        os.link(output.name, target)
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "target", "keyfile"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps({"accepted": stage(args.source, args.target, args.keyfile)}))
    except (ValueError, OSError, TypeError, RecursionError):
        raise SystemExit("intake_rejected") from None
