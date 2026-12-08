# 🛡️ AgentWard

**A seatbelt for AI coding agents.**

![Demo: a rogue agent overwrites .env, deletes a file — AgentWard flags the violation, rolls back what it stored, and says plainly that the protected .env is yours to restore](demo.gif)

AI coding agents are fast — and occasionally destructive. One bad command and
your `.env` is overwritten, a config is "cleaned up", or a file you needed is
gone.

The built-in safety nets only see part of the picture. Claude Code's
`/rewind` and Cursor's checkpoints track edits made through the agent's own
file tools — they miss changes made by Bash commands, sub-agents, and
external programs the agent shells out to. Git only protects what was
committed, and agents routinely edit files that were never committed, or
never tracked at all.

**AgentWard watches the filesystem itself, not the agent.** It snapshots
your whole working tree before the agent runs, diffs it afterwards, and
flags any touch to files your written policy says must never be touched. If
the run went wrong, one command restores every stored file byte for byte.
Protected files are never stored — they are recorded by hash only, by
design — so if one of those was touched, AgentWard reports it and you
restore that one file from your own copy:

```
agentward run -- claude            # snapshot → run → report
agentward rollback                 # restore every stored file, byte for byte
```

Works with **Claude Code, Codex, OpenCode, Aider — any CLI agent**. Zero
dependencies, pure Python 3 standard library, single file.

### What v0.1 does — and what it doesn't

v0.1 is **detect and repair**: snapshot → violation report → byte-identical
rollback of every stored file. One honest exception: protected files (`.env`, keys, …) are
recorded by hash only, so rollback restores everything *except* their
contents — a snapshot must never hold your secrets. It does not block an agent mid-run, and it cannot undo things that
aren't file changes — a secret the agent already read, or a network call it
already made. **Prevention** (blocking dangerous commands *before* they run,
via Claude Code `PreToolUse` hooks) is on the [roadmap](#roadmap) for v0.2 —
it is not in this release, and we'd rather say so plainly than oversell it.

---

## Quickstart

```bash
# Install (from source for now)
pip install .

# 1. Create a policy in your project
cd your-project
agentward init

# 2. Run your agent through AgentWard
agentward run -- claude "fix the login bug"

# 3. Don't like what it did? Roll back the run
agentward rollback
```

## Example session

```console
$ agentward run -- python agent_task.py
agentward: snapshotting project...
agentward: snapshot saved (42 files). Running agent...
agentward: note: protected files are recorded by hash only — their contents are never stored.
agentward: if one is touched, AgentWard will flag it, and you restore that file from your own copy.

AgentWard report (agent exit code: 0)
=====================================
Changes: 1 added, 2 modified, 1 deleted

Added:
  new_file.py

Modified:
  .env
  app.py

Deleted:
  old.txt

VIOLATIONS (protected / read-only paths touched):
  !! MODIFIED protected file: .env  (rule: .env)

Run `agentward rollback` to restore the stored files.

$ agentward rollback
Rolled back to snapshot 20261208-122501: 2 file(s) restored, 1 added file(s) removed.
  warning: .env: was modified but is a protected file — its contents are never stored in the snapshot, so AgentWard cannot restore it. Restore it yourself from your secret store / backup
```

## The policy file

`agentward init` creates `.agentward.json` in your project root:

```json
{
  "protected": [".env", ".env.*", "*.key", "*.pem", "id_rsa*", "secrets/**"],
  "readonly": [],
  "ignore": [".git/**", ".agentward/**", "node_modules/**", "__pycache__/**", "*.pyc", ".venv/**", "venv/**"]
}
```

| Key | Meaning |
|---|---|
| `protected` | Globs the agent must **never** modify or delete. Touches are reported as violations. |
| `readonly` | Globs the agent may read but not modify. |
| `ignore` | Globs excluded from snapshots entirely (caches, VCS, dependencies). |
| `store_protected_contents` | `false` by default: protected files are recorded by **hash only** — their contents are never copied into a snapshot. Set to `true` only if you accept that a snapshot then holds your secrets and want rollback to restore them. |

Patterns without a `/` match file names at any depth (`*.key` matches
`config/prod.key`). Files larger than 10 MB are recorded by hash only, so a
snapshot stays cheap; AgentWard will tell you if one of those can't be
restored.

## How snapshots handle your secrets

**Protected files are never copied into a snapshot.** For every file
matched by `protected` (`.env`, `*.key`, `*.pem`, …) AgentWard records only
its size and SHA-256 hash — never its contents. That is the whole point:
the snapshot can never leak a secret, even if the project folder is shared
or the snapshot directory is uploaded by mistake.

The trade-off is stated plainly:

- **Detection still works.** A changed hash means the file was touched, and
  the violation is reported exactly as before.
- **Rollback cannot restore a protected file's contents** — there is nothing
  stored to restore from. If an agent overwrites your `.env`, rollback
  restores everything else and warns you that `.env` needs restoring from
  your own secret store or backup. That is by design, not a bug.
- If you would rather have rollback restore secrets too, set
  `"store_protected_contents": true` in `.agentward.json` — knowing the
  snapshot then contains your secrets in plain files.
- `agentward init` adds `.agentward/` to your project's `.gitignore`
  automatically, so a `git add .` can never sweep snapshots into the repo.
  If you created your policy with an older version, just run `agentward
  init` again — it will add the line without touching your policy.
- Review your `protected` and `ignore` globs before the first run. Files
  matched by `ignore` are never copied at all: if a secret doesn't need
  rollback protection, ignoring it is safer than protecting it.
- Files larger than 10 MB are recorded by **hash only**: AgentWard detects
  that one changed, but cannot restore its contents, and rollback will warn
  you if one of those files was touched.
- Snapshots are plain files under your control — delete old ones at any
  time with `rm -rf .agentward/snapshots/<timestamp>`.

## Commands

| Command | What it does |
|---|---|
| `agentward init` | Create a default `.agentward.json` policy and add `.agentward/` to `.gitignore` |
| `agentward run -- <cmd>` | Snapshot, run the command, diff, flag violations |
| `agentward diff` | Show changes vs the latest snapshot |
| `agentward status` | One-line summary of changes vs the latest snapshot |
| `agentward check` | Same as `diff` — for when you ran an agent *without* the wrapper |
| `agentward check --snapshot` | Take a fresh snapshot of the current tree |
| `agentward rollback` | Restore the latest snapshot exactly: modified/deleted files restored, added files removed |

Snapshots live in `.agentward/snapshots/<timestamp>/` — they contain copies
of your files, but never the contents of protected files (hash only, by
default), and `init` keeps the whole directory out of git (see
[How snapshots handle your secrets](#how-snapshots-handle-your-secrets)).

## Why not just use git?

Git is great — for committed work. Agents routinely edit uncommitted files,
create scratch files, and rewrite things you hadn't staged yet. AgentWard
protects the *working tree as it actually is*, including the files git has
never seen, and it knows which paths should never be touched at all.

## Roadmap

- **v0.2** — Live command interception: block dangerous shell commands
  *before* they run, not just detect damage after
- **v0.2** — Claude Code hooks integration (`PreToolUse`) for per-tool-call
  policy checks
- **v0.3** — Git-based snapshots as an alternative backend (no file copies)
- **v0.3** — Per-run HTML/JSON reports and a change timeline

Ideas and PRs welcome.

## Development

```bash
python3 tests/selftest.py   # end-to-end self-test, no pytest needed
```

## License

MIT — © 2026 Mohamed Fath al-Rahman / Alzabet
