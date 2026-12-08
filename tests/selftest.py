"""AgentWard self-test.

Creates a temp project, snapshots it, simulates a rogue "agent" that
modifies a normal file, modifies a protected file (.env), and deletes a
file. Asserts the diff flags the violation, asserts the snapshot holds no
copy of the protected file's contents (hash-only), then rolls back and
asserts every non-protected file is byte-identical to the original while
the protected file is honestly reported as un-restorable.

Run with either:
    python3 tests/selftest.py
    pytest tests/selftest.py
"""

import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AGENTWARD = ROOT / "agentward.py"

FAKE_AGENT = (
    "import pathlib;"
    "p=pathlib.Path('app.py'); p.write_text('print(\"hacked\")\\n');"
    "e=pathlib.Path('.env'); e.write_text('SECRET=stolen\\n');"
    "pathlib.Path('old.txt').unlink();"
    "pathlib.Path('new_file.py').write_text('# agent was here\\n')"
)


def run_cli(cwd, *argv):
    return subprocess.run(
        [sys.executable, str(AGENTWARD), *argv],
        cwd=cwd, capture_output=True, text=True)


def tree_hashes(root: Path):
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and ".agentward" not in p.parts and p.name != ".agentward.json":
            out[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def test_agentward_end_to_end():
    with tempfile.TemporaryDirectory() as tmp:
        proj = Path(tmp)
        (proj / "app.py").write_text('print("hello")\n')
        (proj / ".env").write_text("SECRET=original\n")
        (proj / "old.txt").write_text("do not delete me\n")
        (proj / "docs").mkdir()
        (proj / "docs" / "guide.md").write_text("# guide\n")
        original = tree_hashes(proj)

        r = run_cli(proj, "init")
        assert r.returncode == 0, r.stderr
        assert (proj / ".agentward.json").exists()
        # v0.1.2: `blocked_commands` was cut from the default config
        # surface (it was informational-only), so init must not write it.
        written = json.loads((proj / ".agentward.json").read_text())
        assert "blocked_commands" not in written, written
        # init adds .agentward/ to .gitignore so snapshots are never committed.
        gitignore = (proj / ".gitignore").read_text()
        assert ".agentward/" in gitignore, gitignore

        # Run the rogue agent through the wrapper.
        r = run_cli(proj, "run", "--", sys.executable, "-c", FAKE_AGENT)
        assert r.returncode == 0, r.stderr
        # v0.1.2: `run` states the hash-only trade-off out loud, at
        # snapshot time, before the agent starts.
        assert "recorded by hash only" in r.stdout, r.stdout
        assert "VIOLATIONS" in r.stdout, r.stdout
        assert ".env" in r.stdout
        assert "app.py" in r.stdout
        assert "old.txt" in r.stdout
        assert "new_file.py" in r.stdout

        # The damage is real on disk before rollback.
        assert (proj / ".env").read_text() == "SECRET=stolen\n"
        assert not (proj / "old.txt").exists()

        # Protected files are hash-only: no copy of .env exists anywhere
        # inside the snapshot, so the snapshot can never leak the secret.
        snap_dir = next((proj / ".agentward" / "snapshots").iterdir())
        assert not (snap_dir / "files" / ".env").exists()
        manifest = json.loads((snap_dir / "manifest.json").read_text())
        assert manifest["files"][".env"]["stored"] is False
        assert manifest["files"][".env"]["hash_only"] == "protected"

        # diff agrees with the run report.
        r = run_cli(proj, "diff")
        assert r.returncode == 0, r.stderr
        assert "VIOLATIONS" in r.stdout

        # Rollback restores every non-protected file byte-for-byte.
        # .env itself cannot be restored — its contents were never stored —
        # and rollback must say so plainly instead of silently failing.
        r = run_cli(proj, "rollback")
        assert r.returncode == 0, r.stderr
        assert "protected file" in r.stdout, r.stdout
        assert "cannot restore it" in r.stdout, r.stdout
        after = tree_hashes(proj)
        assert after["app.py"] == original["app.py"]
        assert after["old.txt"] == original["old.txt"]
        assert after["docs/guide.md"] == original["docs/guide.md"]
        assert "new_file.py" not in after
        # .env stays at the agent's modified value: detection worked,
        # restoration of secrets is the user's job (password manager/backup).
        assert (proj / ".env").read_text() == "SECRET=stolen\n"

        # After rollback the only remaining change is the un-restorable .env.
        r = run_cli(proj, "diff")
        assert ".env" in r.stdout, r.stdout
        assert "Modified:\n  .env" in r.stdout, r.stdout

        # status works too.
        r = run_cli(proj, "status")
        assert r.returncode == 0, r.stderr
        assert "1 violations" in r.stdout

        # A legacy config that still carries the removed `blocked_commands`
        # key must be ignored quietly, not crash the tool.
        legacy = json.loads((proj / ".agentward.json").read_text())
        legacy["blocked_commands"] = ["rm -rf"]
        (proj / ".agentward.json").write_text(json.dumps(legacy))
        r = run_cli(proj, "run", "--", sys.executable, "-c", "pass")
        assert r.returncode == 0, r.stderr


if __name__ == "__main__":
    test_agentward_end_to_end()
    print("selftest: ALL PASS")
