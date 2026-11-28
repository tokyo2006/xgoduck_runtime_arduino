#!/usr/bin/env python3
"""Merge a new upstream runtime release into this fork without losing our features.

Why this exists: this repository started from a tarball snapshot, so it has no
merge base with LuwuDynamics. A plain `git merge` cannot work and a textual
copy of upstream overwrites our product patches (wake cue, MQTT TLS, wake gain,
abort return, ...).

The safe recipe implemented here:

    3-way merge per file:  base = upstream tree at the recorded sync commit
                           ours = this working tree
                          theirs = new upstream commit

Files we never touched take upstream verbatim. Files both sides changed are
merged with git merge-file; conflicts are written with markers and reported
instead of being guessed.

After applying, the script runs tools/check-fork-guards.py and the test suite.
Nothing is committed automatically.

Usage:
    python3 tools/sync-upstream.py                     # report only
    python3 tools/sync-upstream.py --apply             # modify the working tree
    python3 tools/sync-upstream.py --apply --accept    # also record the new base
    python3 tools/sync-upstream.py --commit <sha>      # sync to a specific commit

Exit code 1 on conflicts or failed guards/tests.
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "provenance/upstream-sync.json"
BINARY_SUFFIXES = {
    ".wav", ".onnx", ".png", ".jpg", ".jpeg", ".ico", ".woff", ".woff2",
    ".zip", ".pdf", ".mp3", ".gif", ".ttf", ".so", ".a", ".bin", ".webp",
    ".pptx", ".svgz",
}


def git(*args, check=True):
    return subprocess.run(
        ["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=check
    )


def ls_tree(rev):
    out = git("ls-tree", "-r", "--name-only", rev).stdout
    return {line for line in out.splitlines() if line}


def show(rev, path):
    result = subprocess.run(
        ["git", "-C", str(ROOT), "show", f"{rev}:{path}"], capture_output=True
    )
    return result.stdout if result.returncode == 0 else None


def run_checks(skip_tests):
    print("running fork guards...")
    guards = subprocess.run([sys.executable, str(ROOT / "tools/check-fork-guards.py")])
    tests_ok = True
    if not skip_tests:
        print("running tests...")
        tests = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "tests",
             "--ignore=tests/test_blufi_dbus.py", "--ignore=tests/test_headless.py"],
            cwd=ROOT,
        )
        tests_ok = tests.returncode == 0
    return guards.returncode == 0 and tests_ok


def write_state(new_commit):
    state = json.loads(STATE.read_text(encoding="utf-8"))
    state["base_commit"] = new_commit
    state["synced_at"] = __import__("datetime").date.today().isoformat()
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    print(f"recorded new base commit {new_commit[:7]}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="modify the working tree")
    parser.add_argument("--accept", action="store_true", help="record the new base commit")
    parser.add_argument("--commit", help="sync to this upstream commit instead of the branch tip")
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument("--record", action="store_true",
                        help="run checks and record the fetched commit as the new base")
    args = parser.parse_args()

    state = json.loads(STATE.read_text(encoding="utf-8"))
    base_commit = state["base_commit"]
    remote, branch = state["upstream"], state["branch"]

    if args.apply:
        dirty = git("status", "--porcelain").stdout.strip()
        if dirty:
            print("working tree is not clean; commit or stash first", file=sys.stderr)
            return 2

    fetch = git("fetch", "--no-tags", remote, branch, check=False)
    if fetch.returncode != 0 and not args.commit:
        print(f"git fetch failed:\n{fetch.stderr.strip()}", file=sys.stderr)
        return 2
    new_commit = args.commit or git("rev-parse", "FETCH_HEAD").stdout.strip()

    if git("cat-file", "-e", f"{base_commit}^{{commit}}", check=False).returncode != 0:
        print(f"base commit {base_commit} is not available locally.", file=sys.stderr)
        print("Fetch it first, or fix provenance/upstream-sync.json.", file=sys.stderr)
        return 2

    if args.record:
        if new_commit == base_commit:
            print(f"already recorded {new_commit[:7]}; nothing to do")
            return 0
        if not run_checks(args.skip_tests):
            print("\nrecord NOT accepted: guards or tests failed", file=sys.stderr)
            return 1
        write_state(new_commit)
        return 0

    if new_commit == base_commit:
        print(f"already synced to {new_commit[:7]}; nothing to do")
        return 0

    print(f"base   {base_commit[:7]}")
    print(f"ours   working tree")
    print(f"theirs {new_commit[:7]}\n")

    base, theirs = ls_tree(base_commit), ls_tree(new_commit)
    # 只考虑 git 认识的文件，避免 __pycache__ / data / 缓存被当成"我们新增的内容"
    tracked = git("ls-files", "--cached", "--others", "--exclude-standard").stdout
    ours = {line for line in tracked.splitlines() if line}

    take_theirs, add_theirs, delete_theirs, keep_ours, keep_deleted = [], [], [], [], []
    conflicts = []

    for path in sorted(base | ours | theirs):
        ours_data = (ROOT / path).read_bytes() if path in ours else None
        base_data = show(base_commit, path) if path in base else None
        theirs_data = show(new_commit, path) if path in theirs else None

        if ours_data == theirs_data:
            continue
        if ours_data is None:
            if theirs_data is not None:
                add_theirs.append(path)
            continue
        if theirs_data is None:
            (delete_theirs if ours_data == base_data else keep_deleted).append(path)
            continue
        if base_data is None:
            conflicts.append(path)          # both sides added differently
            continue
        if ours_data == base_data:
            take_theirs.append(path)
            continue
        if theirs_data == base_data:
            keep_ours.append(path)
            continue
        if Path(path).suffix.lower() in BINARY_SUFFIXES:
            keep_deleted.append(path)
            continue
        conflicts.append(path)

    print(f"upstream additions : {len(add_theirs)}")
    print(f"upstream changes   : {len(take_theirs)}")
    print(f"upstream deletions : {len(delete_theirs)}")
    print(f"our unchanged files: {len(keep_ours)}")
    print(f"kept (ours changed, upstream deleted/binary): {len(keep_deleted)}")
    print(f"needs 3-way merge  : {len(conflicts)}")
    for path in conflicts:
        print(f"   - {path}")
    for path in keep_deleted:
        print(f"   ! kept ours: {path}")

    if not args.apply:
        print("\nreport only; rerun with --apply to write these changes")
        return 0

    for path in add_theirs + take_theirs:
        dest = ROOT / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(show(new_commit, path))
    for path in delete_theirs:
        (ROOT / path).unlink(missing_ok=True)

    unresolved = []
    tmp = Path("/tmp/upstream-merge")
    tmp.mkdir(exist_ok=True)
    for path in conflicts:
        (tmp / "base").write_bytes(show(base_commit, path))
        (tmp / "ours").write_bytes((ROOT / path).read_bytes())
        (tmp / "theirs").write_bytes(show(new_commit, path))
        result = subprocess.run(
            ["git", "merge-file", "-p", "--diff3",
             "-L", "ours", "-L", "theirs", "-L", "base",
             str(tmp / "ours"), str(tmp / "theirs"), str(tmp / "base")],
            capture_output=True,
        )
        (ROOT / path).write_bytes(result.stdout)
        if result.returncode != 0:
            unresolved.append(path)

    print("\napplied.")
    checks_ok = run_checks(args.skip_tests)

    if unresolved:
        print("\nCONFLICTS need manual resolution (files contain <<<<<<< markers):")
        for path in unresolved:
            print(f"   - {path}")
    if not checks_ok or unresolved:
        print("\nsync NOT accepted: fix the failures above, then update "
              "provenance/upstream-sync.json manually.")
        return 1

    if args.accept:
        write_state(new_commit)
    else:
        print("\nall checks passed. rerun with --accept to record the new base commit.")
    print("review the diff, then commit.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
