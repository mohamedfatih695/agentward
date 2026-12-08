#!/usr/bin/env python3
"""AgentWard — a seatbelt for AI coding agents.

Wraps any CLI agent command (Claude Code, Codex, OpenCode, ...), snapshots
your project first, reports exactly what the agent changed afterwards, flags
touches to protected / read-only paths, and can roll back the stored files
with one command.

Zero dependencies. Python 3 standard library only.
"""

import argparse
import fnmatch
import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

VERSION = "0.1.2"

POLICY_FILE = ".agentward.json"
STATE_DIR = ".agentward"
SNAPSHOTS_DIR = "snapshots"
LATEST_FILE = "latest"
SIZE_CAP = 10 * 1024 * 1024  # files larger than this are hashed, not copied

DEFAULT_POLICY = {
    "protected": [".env", ".env.*", "*.key", "*.pem", "id_rsa*", "secrets/**"],
    "readonly": [],
    "ignore": [
        ".git/**",
        ".agentward/**",
        "node_modules/**",
        "__pycache__/**",
        "*.pyc",
        ".venv/**",
        "venv/**",
    ],
    # Protected files are recorded by hash only: their contents are never
    # copied into the snapshot, so a snapshot can never leak a secret.
    # Set to true only if you accept that trade-off and want protected
    # files restorable by rollback.
    "store_protected_contents": False,
}


# --------------------------------------------------------------------------
# Policy
# --------------------------------------------------------------------------

def load_policy(root: Path) -> dict:
    """Load .agentward.json if present, else fall back to defaults."""
    policy = dict(DEFAULT_POLICY)
    path = root / POLICY_FILE
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key, default in DEFAULT_POLICY.items():
                    if key not in data:
                        continue
                    if isinstance(default, list) and isinstance(data[key], list):
                        policy[key] = [str(x) for x in data[key]]
                    elif isinstance(default, bool) and isinstance(data[key], bool):
                        policy[key] = data[key]
        except (json.JSONDecodeError, OSError) as exc:
            print(f"agentward: warning: could not read {POLICY_FILE} ({exc}); "
                  "using default policy", file=sys.stderr)
    return policy


def match_any(rel_path: str, patterns) -> str | None:
    """Return the first pattern matching rel_path (POSIX style), else None."""
    base = rel_path.rsplit("/", 1)[-1]
    for pat in patterns:
        if fnmatch.fnmatch(rel_path, pat):
            return pat
        if pat.endswith("/**"):
            prefix = pat[:-3]
            if rel_path == prefix or rel_path.startswith(prefix + "/"):
                return pat
        if "/" not in pat and fnmatch.fnmatch(base, pat):
            return pat
    return None


# --------------------------------------------------------------------------
# Scanning & snapshots
# --------------------------------------------------------------------------

def hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def scan_tree(root: Path, ignore_patterns) -> dict:
    """Return {rel_posix_path: {"size": int, "sha256": str}} for the tree."""
    result = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = Path(dirpath).relative_to(root)
        # Prune ignored directories in-place for speed.
        kept = []
        for d in dirnames:
            rel = (rel_dir / d).as_posix() if rel_dir != Path(".") else d
            if match_any(rel, ignore_patterns) or match_any(rel + "/x", ignore_patterns):
                continue
            kept.append(d)
        dirnames[:] = kept
        for name in filenames:
            full = Path(dirpath) / name
            rel = full.relative_to(root).as_posix()
            if match_any(rel, ignore_patterns):
                continue
            try:
                size = full.stat().st_size
                digest = hash_file(full)
            except OSError:
                continue  # unreadable / vanished mid-scan: skip
            result[rel] = {"size": size, "sha256": digest}
    return result


def snapshot_dir(root: Path) -> Path:
    return root / STATE_DIR / SNAPSHOTS_DIR


def latest_snapshot(root: Path) -> Path | None:
    pointer = root / STATE_DIR / LATEST_FILE
    if pointer.exists():
        name = pointer.read_text(encoding="utf-8").strip()
        snap = snapshot_dir(root) / name
        if snap.is_dir():
            return snap
    # Fall back to the newest directory on disk.
    base = snapshot_dir(root)
    if base.is_dir():
        dirs = sorted(d for d in base.iterdir() if d.is_dir())
        if dirs:
            return dirs[-1]
    return None


def create_snapshot(root: Path, policy: dict) -> Path:
    """Scan the tree and store a snapshot; returns the snapshot path."""
    manifest = scan_tree(root, policy["ignore"])
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = stamp
    base = snapshot_dir(root)
    base.mkdir(parents=True, exist_ok=True)
    counter = 1
    while (base / name).exists():
        counter += 1
        name = f"{stamp}-{counter}"
    snap = base / name
    files_dir = snap / "files"
    files_dir.mkdir(parents=True)

    stored = {}
    for rel, meta in manifest.items():
        entry = dict(meta)
        # Protected files are hash-only by default: copying their contents
        # into the snapshot would store the very secrets the tool exists
        # to guard. Detection still works (the hash changes), but rollback
        # cannot restore their contents — see cmd_rollback.
        if match_any(rel, policy["protected"]) and not policy.get(
                "store_protected_contents", False):
            entry["stored"] = False
            entry["hash_only"] = "protected"
        elif meta["size"] <= SIZE_CAP:
            dest = files_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(root / rel, dest)
                entry["stored"] = True
            except OSError:
                entry["stored"] = False
        else:
            entry["stored"] = False  # hash-only record for oversized files
            entry["hash_only"] = "oversize"
        stored[rel] = entry

    (snap / "manifest.json").write_text(
        json.dumps({"created": name, "files": stored}, indent=1), encoding="utf-8")
    (root / STATE_DIR / LATEST_FILE).write_text(name, encoding="utf-8")
    return snap


def load_manifest(snap: Path) -> dict:
    data = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    return data["files"]


# --------------------------------------------------------------------------
# Diffing
# --------------------------------------------------------------------------

def diff_trees(before: dict, after: dict):
    added = sorted(set(after) - set(before))
    deleted = sorted(set(before) - set(after))
    modified = sorted(
        p for p in set(before) & set(after)
        if before[p]["sha256"] != after[p]["sha256"]
    )
    return added, modified, deleted


def find_violations(changes, policy: dict):
    """changes = (added, modified, deleted). Returns [(path, action, kind, pattern)]."""
    added, modified, deleted = changes
    violations = []
    for action, paths in (("added", added), ("modified", modified), ("deleted", deleted)):
        for p in paths:
            pat = match_any(p, policy["protected"])
            if pat:
                violations.append((p, action, "protected", pat))
                continue
            pat = match_any(p, policy["readonly"])
            if pat:
                violations.append((p, action, "readonly", pat))
    return violations


def print_report(changes, violations, title="AgentWard report"):
    added, modified, deleted = changes
    print(f"\n{title}")
    print("=" * len(title))
    print(f"Changes: {len(added)} added, {len(modified)} modified, "
          f"{len(deleted)} deleted")
    for label, paths in (("Added", added), ("Modified", modified), ("Deleted", deleted)):
        if paths:
            print(f"\n{label}:")
            for p in paths:
                print(f"  {p}")
    if violations:
        print("\nVIOLATIONS (protected / read-only paths touched):")
        for path, action, kind, pat in violations:
            print(f"  !! {action.upper()} {kind} file: {path}  (rule: {pat})")
        print("\nRun `agentward rollback` to restore the stored files.")
    elif added or modified or deleted:
        print("\nNo policy violations.")
    else:
        print("No changes detected.")


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def cmd_init(args) -> int:
    root = Path.cwd()
    path = root / POLICY_FILE
    if path.exists() and not args.force:
        print(f"{POLICY_FILE} already exists (use --force to overwrite).")
        ensure_gitignore(root)
        return 0
    path.write_text(json.dumps(DEFAULT_POLICY, indent=2) + "\n", encoding="utf-8")
    print(f"Created {POLICY_FILE} with the default policy.")
    print("Protected files are recorded by hash only — their contents are "
          "never stored.")
    ensure_gitignore(root)
    print("Edit it to protect your secrets, then run:")
    print("  agentward run -- <your agent command>")
    return 0


def ensure_gitignore(root: Path) -> None:
    """Make sure `.agentward/` is ignored, so snapshots are never committed.

    Snapshots live inside the project folder; without this line a `git add .`
    would sweep them — secrets included — into the repo.
    """
    ignore_path = root / ".gitignore"
    entry = ".agentward/"
    try:
        existing = ignore_path.read_text(encoding="utf-8") if ignore_path.exists() else ""
    except OSError:
        existing = ""
    lines = [line.strip() for line in existing.splitlines()]
    if entry in lines or ".agentward" in lines:
        print("`.agentward/` is already in .gitignore.")
        return
    with open(ignore_path, "a", encoding="utf-8") as fh:
        if existing and not existing.endswith("\n"):
            fh.write("\n")
        fh.write(entry + "\n")
    print("Added `.agentward/` to .gitignore (snapshots are never committed).")


def cmd_run(args) -> int:
    root = Path.cwd()
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print("agentward: no command given. Usage: agentward run -- <command...>",
              file=sys.stderr)
        return 2

    policy = load_policy(root)

    print("agentward: snapshotting project...")
    snap = create_snapshot(root, policy)
    before = load_manifest(snap)
    print(f"agentward: snapshot saved ({len(before)} files). Running agent...")
    if policy["protected"] and not policy.get("store_protected_contents", False):
        # State the trade-off out loud, at the one moment the user can
        # still act on it: protected files are watched by hash, never
        # copied, so rollback cannot restore their contents.
        print("agentward: note: protected files are recorded by hash only — "
              "their contents are never stored.")
        print("agentward: if one is touched, AgentWard will flag it, and you "
              "restore that file from your own copy.")
    print()

    try:
        proc = subprocess.run(command)
        exit_code = proc.returncode
    except FileNotFoundError:
        print(f"agentward: command not found: {command[0]}", file=sys.stderr)
        return 127
    except KeyboardInterrupt:
        exit_code = 130

    after = scan_tree(root, policy["ignore"])
    changes = diff_trees(before, after)
    violations = find_violations(changes, policy)
    print_report(changes, violations,
                 title=f"AgentWard report (agent exit code: {exit_code})")
    return exit_code


def _compare_current(root: Path):
    policy = load_policy(root)
    snap = latest_snapshot(root)
    if snap is None:
        print("agentward: no snapshot found. Run `agentward run` first, or "
              "create one with `agentward check --snapshot`.", file=sys.stderr)
        return None
    before = load_manifest(snap)
    after = scan_tree(root, policy["ignore"])
    changes = diff_trees(before, after)
    violations = find_violations(changes, policy)
    return snap, changes, violations


def cmd_diff(args) -> int:
    result = _compare_current(Path.cwd())
    if result is None:
        return 1
    snap, changes, violations = result
    print_report(changes, violations,
                 title=f"AgentWard diff vs snapshot {snap.name}")
    return 0


def cmd_status(args) -> int:
    root = Path.cwd()
    snap = latest_snapshot(root)
    if snap is None:
        print("agentward: no snapshot yet. Run `agentward run -- <agent>` to "
              "create one.")
        return 0
    result = _compare_current(root)
    _, changes, violations = result
    added, modified, deleted = changes
    print(f"Latest snapshot: {snap.name}")
    print(f"Changes since snapshot: {len(added)} added, {len(modified)} "
          f"modified, {len(deleted)} deleted, {len(violations)} violations")
    if violations:
        print("Run `agentward diff` for details, `agentward rollback` to "
              "restore the stored files.")
    return 0


def cmd_check(args) -> int:
    root = Path.cwd()
    if args.snapshot:
        policy = load_policy(root)
        snap = create_snapshot(root, policy)
        print(f"Snapshot saved: {snap.name} "
              f"({len(load_manifest(snap))} files).")
        return 0
    return cmd_diff(args)


def cmd_rollback(args) -> int:
    root = Path.cwd()
    policy = load_policy(root)
    snap = latest_snapshot(root)
    if snap is None:
        print("agentward: no snapshot found, nothing to roll back to.",
              file=sys.stderr)
        return 1
    manifest = load_manifest(snap)
    files_dir = snap / "files"
    current = scan_tree(root, policy["ignore"])

    restored, removed, warnings = 0, 0, []

    # Remove files the agent added.
    for rel in sorted(set(current) - set(manifest)):
        try:
            (root / rel).unlink()
            removed += 1
        except OSError as exc:
            warnings.append(f"could not remove added file {rel}: {exc}")

    # Restore modified / deleted files.
    for rel, meta in manifest.items():
        cur = current.get(rel)
        if cur is not None and cur["sha256"] == meta["sha256"]:
            continue  # untouched
        stored = files_dir / rel
        if meta.get("stored") and stored.exists():
            dest = root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(stored, dest)
            restored += 1
        elif meta.get("hash_only") == "protected":
            warnings.append(
                f"{rel}: was {'modified' if cur else 'deleted'} but is a "
                "protected file — its contents are never stored in the "
                "snapshot, so AgentWard cannot restore it. Restore it "
                "yourself from your secret store / backup")
        else:
            warnings.append(
                f"{rel}: was {'modified' if cur else 'deleted'} but is "
                "hash-only in the snapshot (over size cap) — cannot restore "
                "its contents")

    # Prune directories left empty by removals (best effort).
    for rel in sorted(set(current) - set(manifest), reverse=True):
        parent = (root / rel).parent
        while parent != root and parent.exists():
            try:
                parent.rmdir()  # only succeeds when empty
                parent = parent.parent
            except OSError:
                break

    print(f"Rolled back to snapshot {snap.name}: "
          f"{restored} file(s) restored, {removed} added file(s) removed.")
    for w in warnings:
        print(f"  warning: {w}")
    return 0


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentward",
        description="AgentWard — a seatbelt for AI coding agents. Snapshot "
                    "your project, see exactly what an agent changed, and "
                    "restore the stored files in one command.")
    parser.add_argument("--version", action="version",
                        version=f"agentward {VERSION}")
    sub = parser.add_subparsers(dest="command_name")

    p_init = sub.add_parser("init", help="create a default .agentward.json policy")
    p_init.add_argument("--force", action="store_true",
                        help="overwrite an existing policy file")
    p_init.set_defaults(func=cmd_init)

    p_run = sub.add_parser("run", help="snapshot, run an agent command, then diff")
    p_run.add_argument("command", nargs=argparse.REMAINDER,
                       help="the agent command, after --")
    p_run.set_defaults(func=cmd_run)

    p_diff = sub.add_parser("diff", help="show changes vs the latest snapshot")
    p_diff.set_defaults(func=cmd_diff)

    p_status = sub.add_parser("status", help="summarise changes vs the latest snapshot")
    p_status.set_defaults(func=cmd_status)

    p_check = sub.add_parser(
        "check", help="diff the current tree vs the latest snapshot "
                      "(--snapshot to take a fresh snapshot instead)")
    p_check.add_argument("--snapshot", action="store_true",
                         help="take a new snapshot of the current tree")
    p_check.set_defaults(func=cmd_check)

    p_rb = sub.add_parser("rollback", help="restore the stored files from "
                                           "the latest snapshot")
    p_rb.set_defaults(func=cmd_rollback)

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
