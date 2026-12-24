---
name: tidier-setup
description: First-run dynamic discovery of Orca CLI, local repositories, extra project folders, GitHub owners/orgs, skip window, and optional toolkit path for Tidier.
---

# Tidier Setup

Run this skill on the first session when `memory/tidier-config.md` does not exist yet, or whenever your owner asks to update scan roots, owned GitHub organizations, repo aliases, or skip thresholds. Never hardcode personal paths, usernames, private orgs, timezones, or model versions.

## Step 1: Discover Local Environment, Repos & GitHub Identity (Read-Only)

Resolve the Orca CLI binary cleanly across macOS, Linux (`orca-ide` or `orca`), and Windows (`orca.cmd`):

```sh
orca_bin="${ORCA_CLI_COMMAND:-$(command -v orca-ide || command -v orca || echo orca)}"
"$orca_bin" repo list --json 2>/dev/null || true
git --version
gh auth status 2>/dev/null || true
gh api user --hostname github.com --jq .login 2>/dev/null || true
gh api user/orgs --hostname github.com --jq '.[].login' 2>/dev/null || true
```

Never fetch, push, or modify any Git or GitHub config during discovery.

## Step 2: Confirm Scope & Defaults With Owner

Present what was detected and ask your owner to confirm (via a `needs-you` item on a scheduled run, or a concise reply in chat):

1. **Local scan roots:** Registered Orca repos are always included; ask which extra local project folders (if any) Tidier should walk for unregistered Git repositories (saved as clean absolute or `~/` paths under `## Scan Roots`).
2. **Owned GitHub owners/orgs:** Confirm which GitHub usernames or organizations belong to the owner (for full branch + PR pagination; external upstream repos are scoped to default branch + owner-authored PRs only).
3. **Excluded / scratch paths:** Any demo, sandbox, or archive folders to skip during disk walks (saved under `## Excluded Paths`; wrap paths containing parentheses or ` - ` in backticks).
4. **Repo aliases (optional):** Any renamed repositories whose old/new slugs should share standing-decision keys (`old-slug -> canonical-owner/repo` under `## Repo Aliases`).
5. **Active-work skip window:** Default `3` hours (`Active skip hours: 3`) — edits, commits, PR updates, or Orca worktree activity within this window are skipped so active work is never interrupted.
6. **Companion Python toolkit (optional):** If the owner cloned `https://github.com/rolottr/orca-tidier-bot`, ask for the absolute path to its `tools/` directory (or leave as `none` to run standalone without cloning).

## Step 3: Initialize Private Config & Standing Decisions (`0600`)

Once confirmed, create `memory/` and `memory/decisions/` with owner-only permissions (`umask 077`) and save `memory/tidier-config.md`:

```markdown
# Tidier Config

Active skip hours: 3
Unpushed risk alert hours: 48
Default branch candidates: main, master
Toolkit path: none

## Scan Roots
- (none)

## Owned GitHub Owners
- (none)

## GitHub Authors
- (none)

## Excluded Paths
- (none)

## Repo Aliases
- (none)
```

If `memory/standing-decisions.md` does not exist yet, initialize it with the exact table schema validated by `check_queue.py`:

```markdown
# Standing Decisions

| Repository | Branch or PR | Tip SHA | Decision | Date | Re-ask Condition |
| --- | --- | --- | --- | --- | --- |
```

Remind your owner that the packaged **Daily repository & PR tidy scan (07:00)** schedule arrives paused in Orca so they can review and enable it in **Settings → Automations** whenever ready. Then run the first read-only scan per `skills/tidy-scan/SKILL.md`.
