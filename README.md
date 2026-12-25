![Tidier: a friendly 3D Red Panda mascot wearing a teal scarf in a dynamic three-quarter pose sliding a glowing green merged-PR card onto an angled dark-glass git-branch organizer board](docs/assets/social-preview.jpg)

# Tidier for Orca

A shareable [Orca](https://github.com/stablyai/orca) bot package for **Tidier**, a read-only-first repository, branch, worktree, stash, and pull-request hygiene bot.

Once a day (or on demand), **Tidier** scans your local Git repositories, linked worktrees, branches, stashes, and GitHub pull requests without fetching or running untrusted Git filters — skipping active work (`<=3h` or working agents) and unchanged standing decisions — and produces a strictly validated, dated decision queue (`memory/decisions/YYYY-MM-DD.md`). When you say **"Go"**, it re-verifies each item live and walks you through merging, syncing, committing, or safely archiving one decision at a time.

> **Orca Share Link:** https://share.orca.dev/bots/share/a2628da4289c42a291bd8e25892551d8

## What is included

This repository follows Orca's bot-sharing package layout (`dev.orca.bot-sharing/bot.json`, `SOUL.md`, and `skills/<name>/SKILL.md`), plus an optional cross-platform Python 3.9+ companion toolkit (`tools/`) and package validator (`scripts/validate_bot.py`):

| Path | Purpose |
| --- | --- |
| `dev.orca.bot-sharing/bot.json` | Orca bot-sharing manifest (`schemaVersion: 1`): bot name, mascot look, purpose, agent hint, all 4 declared skills, included daily 07:00 schedule (`FREQ=DAILY;BYHOUR=7;BYMINUTE=0`), and first-run setup note |
| `SOUL.md` | Generic Tidier persona, zero-fetch read-only scan boundaries, active-work/standing-decision filtering, one-at-a-time approval workflow, and strict commit/archive/sync guardrails |
| `skills/tidier-setup/SKILL.md` | Discovers Orca CLI, registered local repos, optional extra project roots, and authenticated GitHub login/organizations, then initializes `memory/tidier-config.md` and `memory/standing-decisions.md` |
| `skills/tidy-scan/SKILL.md` | Runs the read-only local + GitHub scan (zero fetches, neutralized Git filters), skips active work and unchanged standing choices, writes `memory/decisions/YYYY-MM-DD.md`, and validates it before reporting |
| `skills/tidy-decide/SKILL.md` | Handles `"Go"` one verified decision at a time: live re-check, literal-path-only staging with staged-blob secret scan, verified `archive/<branch>` tagging before unpushed branch deletion, and postcondition verification |
| `skills/repo-sync/SKILL.md` | Verifies remote canonical identity, visibility, bidirectional ancestry (`git merge-base --is-ancestor`), and tree equality before any owner-approved fast-forward sync |
| `tools/` | Optional Python 3.9+ stdlib-only companion scripts (`scan.py`, `check_queue.py`, `_common.py`) with strict fail-closed validation and unit tests |
| `scripts/validate_bot.py` | Deterministic validator checking Orca `schemaVersion: 1`, safety patterns, privacy/PII leaks, hardcoded host/model/local-setup leakage, markdown links/anchors, git identity hygiene, and `--self-test` |

No personal memory, usernames, local paths, credentials, private organizations, fixed timezones, or hardcoded model versions are included.

## Why Tidier is safe by design

- **Zero-fetch, filter-neutralized read-only scans:** Runs Git with `GIT_OPTIONAL_LOCKS=0`, `GIT_NO_LAZY_FETCH=1`, `GIT_ALLOW_PROTOCOL=""`, `core.hooksPath=/dev/null`, `core.fsmonitor=false`, and neutralized `filter.*.clean`/`.process`/`.required` overrides so scanning an untrusted checkout never fetches or executes repo hooks/filters.
- **No silent zero-finding illusions:** Detects unborn repositories, detached HEADs, missing upstreams, hidden `skip-worktree`/`assume-unchanged` edits (`git ls-files -v`), stashes, truncated Orca/GitHub pages, and mid-scan ref changes — exiting `2` and flagging `complete: false` on any incomplete probe.
- **Strict decision-queue schema & standing-decision guard:** `tools/check_queue.py` validates consecutive numbering, canonical `Key: <repo> <branch-or-#PR> <sha-or-dash>`, 2–4 options with exactly the first marked `(Recommended)`, required `Outcome:` on closed entries, and zero collisions with unchanged rows in `memory/standing-decisions.md`.
- **Safe commits, archives & syncs:** Stages only owner-approved literal paths after `--` (never `.` or `-A`), disables `ext-diff`/`textconv` and secret-scans actual staged blobs before committing, requires a verified local `archive/<branch>` tag at the exact tip before deleting any unpushed/remote-less branch (and a verified patch/binary backup before dropping uncommitted work), and never force-deletes unverified work, force-pushes, or hard-resets.
- **Plain Markdown & concise summaries (no dashboard clutter):** Reports the validated open count, date, and top highlights; walks through decisions one at a time only when you say `"Go"`.

## Example daily summary

```text
**Tidier — 2026-12-24 (3 open decisions)**

1. [open] Merge or close `feat/retry-backoff` — PR #42 on `acme/api-client`, 4 days old, 5 files, checks passed, no conflicts.
   Key: acme/api-client #42 9f3c1ab
   Options: Merge PR #42 (Recommended) | Request changes | Defer
2. [open] Unpushed local branch `fix/cache-key` on `acme/web-app` (2 commits ahead of `main`, last edit 3 days ago, no PR).
   Key: acme/web-app fix/cache-key 4a8d2e0
   Options: Open PR (Recommended) | Archive tag & delete branch | Keep for now
3. [open] 2 uncommitted files in idle worktree `docs-tweaks` on `acme/cli` (last edit 2 days ago, 0 working agents).
   Key: acme/cli docs-tweaks 7c11e92
   Options: Review diff & commit named files (Recommended) | Archive as patch & drop | Leave untouched

Reply "Go" to walk through these one at a time.
```

## Included daily schedule

The Orca bot package (`dev.orca.bot-sharing/bot.json`) includes a read-only **Daily repository & PR tidy scan (07:00)** schedule (`FREQ=DAILY;BYHOUR=7;BYMINUTE=0`, in your host's local timezone). Orca imports packaged schedules **paused** by default so you can review and enable it in **Settings → Automations** after first-run setup.

## Install in Orca

Every skill in `skills/*/SKILL.md` is self-contained and works immediately via an Orca share link alone (without cloning this repository).

### Option 1: Install via Orca Share Link

Open Orca → **+** → **New bot** → **From a link…** and paste:

```text
https://share.orca.dev/bots/share/a2628da4289c42a291bd8e25892551d8
```

### Option 2: Import from a local clone

1. Clone this repository on your **local computer**:
   ```sh
   git clone https://github.com/rolottr/orca-tidier-bot.git
   ```
2. In Orca's sidebar **Bots** section, click **+** → **New bot** → **Import from another app…** → select your **local computer** → **From export**.
3. Choose the cloned `orca-tidier-bot` folder, name the bot `Tidier`, choose any installed agent you prefer, and approve the import plan in its first chat.

### Option 3: Copy directly into an Orca bot home

1. In Orca, create a new bot (**+** → **New bot** → **Start from scratch**) named `Tidier` and note its home folder (for example `BOT_HOME="$HOME/.orca/bots/tidier"`).
2. Clone this repository and install `SOUL.md` and `skills/` safely:
   ```sh
   git clone https://github.com/rolottr/orca-tidier-bot.git
   BOT_HOME="$HOME/.orca/bots/tidier"   # replace with your bot's actual home folder
   if [ -d "$BOT_HOME/skills" ] && [ -n "$(ls -A "$BOT_HOME/skills" 2>/dev/null)" ]; then
     echo "Refusing to overwrite non-empty $BOT_HOME/skills — back up or merge manually."
   else
     [ -f "$BOT_HOME/SOUL.md" ] && [ ! -f "$BOT_HOME/SOUL.md.bak" ] && cp "$BOT_HOME/SOUL.md" "$BOT_HOME/SOUL.md.bak"
     cp orca-tidier-bot/SOUL.md "$BOT_HOME/SOUL.md"
     mkdir -p "$BOT_HOME/skills"
     cp -R orca-tidier-bot/skills/. "$BOT_HOME/skills/"
   fi
   ```

### Optional: Pair with the companion Python toolkit

If you cloned this repository and want deterministic zero-fetch repository scanning (`scan.py`) and strict decision-queue validation (`check_queue.py`), give Tidier the absolute path to `tools/` during setup (`Toolkit path:` in `memory/tidier-config.md`):

```sh
TOOLS_DIR="/path/to/orca-tidier-bot/tools"
test -n "$TOOLS_DIR" && python3 -B "$TOOLS_DIR/scan.py" --help
test -n "$TOOLS_DIR" && python3 -B "$TOOLS_DIR/check_queue.py" --help
```

All scripts use Python 3.9+ standard library only (zero third-party pip packages required).

## Validation & Tests

Run the package validator, built-in negative self-tests, and companion toolkit unit tests locally (also enforced in GitHub Actions CI across Linux Python 3.9/3.12, Windows, `gitleaks`, plus on-demand macOS via `workflow_dispatch`):

```sh
python3 scripts/validate_bot.py
python3 scripts/validate_bot.py --self-test
python3 -B -m unittest discover -s tools/tests -p 'test_*.py' -v
```

## License

MIT License — see [LICENSE](LICENSE).
