#!/usr/bin/env python3
"""Verify that our fork features survived an upstream sync.

Reads provenance/fork-guards.json and checks every entry. Exit code 1 when any
guard fails, so it can gate a merge in CI or a pre-commit hook.

Usage:
    python3 tools/check-fork-guards.py [--json]
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GUARDS = ROOT / "provenance/fork-guards.json"


def check(entry):
    if "exists" in entry:
        path = ROOT / entry["exists"]
        if not path.exists():
            return False, f"missing file: {entry['exists']}"
        return True, "present"
    path = ROOT / entry["file"]
    if not path.exists():
        return False, f"missing file: {entry['file']}"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, f"unreadable: {exc}"
    missing = [needle for needle in entry.get("contains", []) if needle not in text]
    if missing:
        return False, "missing marker(s): " + ", ".join(repr(m) for m in missing)
    return True, "ok"


def main():
    entries = json.loads(GUARDS.read_text(encoding="utf-8"))["guards"]
    failures = []
    for entry in entries:
        ok, detail = check(entry)
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] {entry['name']:28s} {detail}")
        if not ok:
            failures.append((entry, detail))
    print()
    if failures:
        print(f"{len(failures)} guard(s) failed - upstream sync would break fork features:")
        for entry, detail in failures:
            print(f"  - {entry['name']}: {entry['reason']}")
            print(f"    {detail}")
        return 1
    print(f"all {len(entries)} fork guards pass")
    return 0


if __name__ == "__main__":
    sys.exit(main())
