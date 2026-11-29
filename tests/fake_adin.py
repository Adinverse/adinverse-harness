#!/usr/bin/env python3
"""Stand-in for `adin` driven by a JSON script (env FAKE_ADIN_SCRIPT)."""
import json
import os
import sys
from pathlib import Path


def main() -> int:
    script_path = os.environ["FAKE_ADIN_SCRIPT"]
    script = json.loads(Path(script_path).read_text())
    pos_path = Path(script_path + ".pos")
    pos = int(pos_path.read_text()) if pos_path.exists() else 0
    with open(script_path + ".calls", "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\n")
    if pos >= len(script):
        print("fake_adin: script exhausted", file=sys.stderr)
        return 98
    pos_path.write_text(str(pos + 1))
    entry = script[pos]
    if len(sys.argv) < 2 or entry["cmd"] != sys.argv[1]:
        got = sys.argv[1] if len(sys.argv) > 1 else None
        print(f"fake_adin: expected cmd {entry['cmd']!r}, got {got!r}", file=sys.stderr)
        return 99
    for rel, content in entry.get("write", {}).items():
        p = Path(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    if entry.get("raw") is not None:
        sys.stdout.write(entry["raw"])
    else:
        print(json.dumps(entry["json"]))
    return entry["exit"]


if __name__ == "__main__":
    sys.exit(main())
