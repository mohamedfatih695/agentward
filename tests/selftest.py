"""AgentWard self-test.

Creates a temp project, snapshots it, simulates a rogue "agent" that
modifies a normal file, modifies a protected file (.env), and deletes a
file. Asserts the diff flags the violation, then rolls back and asserts
the tree is byte-identical to the original.

Run with either:
    python3 tests/selftest.py
    pytest tests/selftest.py
"""

import hashlib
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

        # Run the rogue agent through the wrapper.
        r = run_cli(proj, "run", "--", sys.executable, "-c", FAKE_AGENT)
        assert r.returncode == 0, r.stderr
        assert "VIOLATIONS" in r.stdout, r.stdout
        assert ".env" in r.stdout
        assert "app.py" in r.stdout
        assert "old.txt" in r.stdout
        assert "new_file.py" in r.stdout

        # The damage is real on disk before rollback.
        assert (proj / ".env").read_text() == "SECRET=stolen\n"
        assert not (proj / "old.txt").exists()

        # diff agrees with the run report.
        r = run_cli(proj, "diff")
        assert r.returncode == 0, r.stderr
        assert "VIOLATIONS" in r.stdout

        # Rollback restores the tree byte-for-byte.
        r = run_cli(proj, "rollback")
        assert r.returncode == 0, r.stderr
        assert tree_hashes(proj) == original

        # After rollback the diff is clean.
        r = run_cli(proj, "diff")
        assert "No changes detected." in r.stdout, r.stdout

        # status works too.
        r = run_cli(proj, "status")
        assert r.returncode == 0, r.stderr
        assert "0 violations" in r.stdout


if __name__ == "__main__":
    test_agentward_end_to_end()
    print("selftest: ALL PASS")
