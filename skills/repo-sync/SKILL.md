---
name: repo-sync
description: Verify remote canonical identity, visibility, bidirectional ancestry, and tree state before any owner-approved repository sync or fast-forward push.
---

# Remote Inventory & Visibility Verification

Always start read-only via `skills/tidy-scan/SKILL.md`. For each repository under review, record:
- Local checkout path, default branch, local tip SHA, and worktree status
- Configured remotes (`git remote -v`), canonical remote owner/name, actual live visibility (`PRIVATE`, `INTERNAL`, or `PUBLIC`), live default branch tip SHA, divergence, and verification timestamp

Safety rules:
- Never fetch while scanning (`GIT_NO_LAZY_FETCH=1`, `GIT_ALLOW_PROTOCOL=""`). Treat missing or stale tracking refs as **unknown** until verified against the live remote.
- Never silently change repository visibility (e.g., `PRIVATE` ↔ `INTERNAL` ↔ `PUBLIC`) or create a missing remote repository without explicit owner approval naming the exact owner, repository name, and visibility.
- Never silently rewrite remote URLs or persistent Git configuration. Flag remote drift or renamed-repository redirects to the owner first.
- Preserve any owner-declared local-only repositories or curated public mirrors listed in `memory/standing-decisions.md`; never copy private history into a public mirror automatically.

# Ancestry & Fast-Forward Verification

Follow `skills/tidy-decide/SKILL.md` for explicit owner approval, staged-content secret scanning, and per-item tracking before any sync:

1. **Verify both commit objects exist locally:** Confirm both local and live remote SHAs resolve locally (`git cat-file -e <sha>^{commit}`). If either object is absent locally, stop and request a separately approved fetch/reconciliation step.
2. **Check bidirectional ancestry:** Run `git merge-base --is-ancestor <local> <remote>` and `git merge-base --is-ancestor <remote> <local>` (exit `0` = ancestor, `1` = not ancestor, any other exit = unknown/abort):
   - Equal SHAs → already synced.
   - Strictly ahead in one direction → consider only an owner-approved fast-forward in the verified direction after re-checking live tip SHA, visibility, and branch protections.
3. **Inspect divergence safely:** If neither side is an ancestor of the other, compare tree IDs with `git rev-parse <sha>^{tree}` on both verified commits:
   - Equal trees show identical file snapshots, but distinct commit history still needs preservation — never hard-reset, force-push, or overwrite either history.
   - Unequal trees or unrelated histories → stop and present a reviewed reconciliation plan to the owner.
4. **Re-verify live postconditions:** After any owner-approved push or sync, re-read the live remote branch SHA, default branch, canonical owner, and visibility, and record the verified outcome (including any skipped or failed target) in `memory/decisions/YYYY-MM-DD.md`.
