#!/usr/bin/env python3
"""Strict validator for dated Tidier decision queues (`memory/decisions/YYYY-MM-DD.md`) and standing decisions."""

from __future__ import annotations

import argparse
from datetime import date
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import parse_config, redact_text

SHA_RE = r"(?:[a-f0-9]{7,40}|-)"
ENTRY_RE = re.compile(r"(\d+)\. \[(open|decided|handed-off|resolved|deferred|carried)\] (\S.*)")
KEY_RE = re.compile(r"Key: ([\w.-]+(?:/[\w.-]+)?) (\S+) (" + SHA_RE + r")")
PR_REF_RE = re.compile(
    r"^(?:"
    r"(?:#|(?:pr|gh)[#-]?|pull/)0*([1-9]\d*)(?:/(?:head|merge))?"
    r"|refs/pull/0*([1-9]\d*)(?:/(?:head|merge))?"
    r"|https?://(?:www\.)?github\.com/[\w.-]+/[\w.-]+/pull/0*([1-9]\d*)(?:/.*)?$"
    r")$",
    re.I,
)
SEP_CELL_RE = re.compile(r"^:?-{3,}:?$")
COVERAGE_FORBIDDEN_RE = re.compile(
    r"^(?:\d+[.)]\s+|\[(?:open|decided|handed-off|resolved|deferred|carried)\]|Key:|Options:|Outcome:)"
)
COVERAGE_STATUS_TOKEN_RE = re.compile(r"\[(?:open|decided|handed-off|resolved|deferred|carried)\]")


def _resolve_exact_alias(repo, aliases):
    cur = repo
    seen = set()
    while cur in aliases:
        if cur in seen:
            raise ValueError(f"cyclic repo alias involving {cur}")
        seen.add(cur)
        cur = aliases[cur]
    return cur


def resolve_alias(repo, aliases):
    """Resolve repo aliases transitively with cycle detection without overriding a different explicit owner."""
    if not aliases:
        return repo
    cur = _resolve_exact_alias(repo, aliases)
    if "/" in cur:
        owner, tail = cur.split("/", 1)
        if tail in aliases:
            tail_target = _resolve_exact_alias(tail, aliases)
            if "/" in tail_target and tail_target.split("/", 1)[0] == owner:
                return _resolve_exact_alias(tail_target, aliases)
    return cur


def canonical_key(repo, ref, aliases=None):
    """Normalize (repo, ref) using transitive repo aliases, canonical PR numbers, branch refs, and 'sync'."""
    r = repo.strip().lower()
    if r.endswith(".git"):
        r = r[:-4]
    r = resolve_alias(r, aliases or {})

    ref_s = ref.strip()
    m_pr = PR_REF_RE.fullmatch(ref_s)
    if m_pr:
        num = m_pr.group(1) or m_pr.group(2) or m_pr.group(3)
        return r, f"#{int(num)}"

    if ref_s.lower() == "sync":
        return r, "sync"

    if ref_s.startswith("refs/heads/"):
        ref_s = ref_s[len("refs/heads/") :]
    elif ref_s.startswith("heads/"):
        ref_s = ref_s[len("heads/") :]
    elif ref_s.startswith("refs/remotes/"):
        parts = ref_s[len("refs/remotes/") :].split("/", 1)
        if len(parts) == 2 and parts[1]:
            ref_s = parts[1]
    elif ref_s.startswith("remotes/"):
        parts = ref_s[len("remotes/") :].split("/", 1)
        if len(parts) == 2 and parts[1]:
            ref_s = parts[1]
    elif ref_s.startswith("origin/"):
        ref_s = ref_s[len("origin/") :]

    return r, ref_s


def _same_repo(repo_a, repo_b):
    """Treat exact canonical match OR bare-repo-name suffix match (e.g. 'web' vs 'acme/web') as matching."""
    if repo_a == repo_b:
        return True
    if "/" not in repo_a and "/" in repo_b and repo_b.rsplit("/", 1)[1] == repo_a:
        return True
    if "/" not in repo_b and "/" in repo_a and repo_a.rsplit("/", 1)[1] == repo_b:
        return True
    return False


def _matching_standing_baselines(target, rules):
    """Return ALL standing baselines matching target (handles bare repo names matching multiple owners)."""
    t_repo, t_ref = target
    return [sha for (r_repo, r_ref), sha in rules.items() if r_ref == t_ref and _same_repo(t_repo, r_repo)]


def _sha_matches(tip, baseline):
    return "-" in (tip, baseline) or tip.startswith(baseline) or baseline.startswith(tip)


def load_standing(path, aliases=None):
    """Parse memory/standing-decisions.md; fails closed on missing header/separator, stray lines, or malformed rows."""
    p = Path(path)
    if not p.is_file():
        raise ValueError("missing standing-decisions.md")
    rules = {}
    table_rows = []
    for raw in p.read_text(encoding="utf-8").splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        if not s.startswith("|"):
            raise ValueError(f"unrecognized non-table line in standing-decisions.md: {redact_text(s)[:80]}")
        table_rows.append(s)

    if len(table_rows) < 2 or not table_rows[0].startswith("| Repository | Branch or PR | Tip SHA |"):
        raise ValueError("missing or malformed standing decisions table header")

    sep_cells = [c.strip() for c in table_rows[1].strip("|").split("|")]
    if len(sep_cells) != 6 or not all(SEP_CELL_RE.fullmatch(c) for c in sep_cells):
        raise ValueError("missing or malformed markdown table separator row in standing-decisions.md")

    for row in table_rows[2:]:
        cells = [v.strip() for v in row.strip("|").split("|")]
        if len(cells) != 6 or not all(cells) or not re.fullmatch(SHA_RE, cells[2]):
            raise ValueError(f"invalid standing decision row: {redact_text(row)[:80]}")
        date.fromisoformat(cells[4])
        target = canonical_key(cells[0], cells[1], aliases=aliases)
        if target in rules:
            raise ValueError(f"duplicate standing decision for {target[0]} {target[1]}")
        rules[target] = cells[2]
    return rules


def _validate_coverage(lines):
    for s in lines:
        cleaned = s.strip()
        if COVERAGE_STATUS_TOKEN_RE.search(cleaned):
            raise ValueError(f"unexpected decision status token under ## Coverage: {redact_text(s)[:80]}")
        while True:
            prev = cleaned
            cleaned = re.sub(r"^(?:[>#|]\s*|[-*+]\s+|\[[ xX]\]\s+)", "", cleaned).strip()
            cleaned = cleaned.lstrip("*_~`")
            if cleaned == prev:
                break
        if COVERAGE_FORBIDDEN_RE.match(cleaned):
            raise ValueError(f"unexpected decision-like entry under ## Coverage: {redact_text(s)[:80]}")


def validate_queue(queue_path, standing_path=None, config_path=None):
    """Validate one dated Tidier decision queue; returns count of [open] decisions or raises ValueError."""
    qp = Path(queue_path)
    day = date.fromisoformat(qp.stem)
    if qp.name != day.isoformat() + ".md":
        raise ValueError("expected YYYY-MM-DD.md filename")

    aliases = {}
    if config_path is not None:
        cp = Path(config_path)
        if not cp.is_file():
            raise ValueError(f"configured --config file does not exist: {redact_text(str(cp))[:80]}")
        aliases = parse_config(cp, strict=True).get("aliases") or {}

    sp = Path(standing_path) if standing_path else (qp.parent.parent / "standing-decisions.md")
    rules = load_standing(sp, aliases=aliases)

    lines = [line.strip() for line in qp.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines or lines.pop(0) != "# Tidy decisions " + day.isoformat():
        raise ValueError("missing or mismatched queue title")
    if not lines:
        raise ValueError("empty queue without explicit 'No open decisions.'")
    if lines[0] == "No open decisions.":
        lines.pop(0)
        if not lines:
            return 0
        if lines[0] == "## Coverage":
            _validate_coverage(lines[1:])
            return 0
        raise ValueError("unexpected content after 'No open decisions.' (only ## Coverage allowed)")

    seen_open = []
    seen_closed = []
    number = 0
    while lines:
        if lines[0] == "## Coverage":
            if not number:
                raise ValueError("unexpected ## Coverage without decisions or 'No open decisions.'")
            _validate_coverage(lines[1:])
            break
        number += 1
        entry = ENTRY_RE.fullmatch(lines.pop(0))
        if not entry or int(entry.group(1)) != number or len(lines) < 2:
            raise ValueError(f"{number}: invalid status, numbering, or incomplete entry")
        meta = KEY_RE.fullmatch(lines.pop(0))
        if not meta:
            raise ValueError(f"{number}: expected 'Key: <repo> <branch-or-#PR> <sha-or-dash>'")
        target = canonical_key(meta.group(1), meta.group(2), aliases=aliases)
        tip = meta.group(3)

        options = lines.pop(0)
        if not options.startswith("Options: "):
            raise ValueError(f"{number}: missing 'Options: ' line")
        choices = [s.strip() for s in options[len("Options: ") :].split("|")]
        if (
            not (2 <= len(choices) <= 4)
            or not all(re.sub(r"\s*\(Recommended\)$", "", c).strip() for c in choices)
            or not choices[0].endswith(" (Recommended)")
            or options.lower().count("(recommended)") != 1
        ):
            raise ValueError(f"{number}: need 2-4 pipe-separated options with only the first marked (Recommended)")

        status = entry.group(2)
        if status == "open":
            if any(r_ref == target[1] and _same_repo(r_repo, target[0]) for r_repo, r_ref in seen_open):
                raise ValueError(f"{number}: duplicate open key ({target[0]} {target[1]})")
            if any(
                r_ref == target[1] and _same_repo(r_repo, target[0]) and _sha_matches(tip, c_sha)
                for (r_repo, r_ref), c_sha in seen_closed
            ):
                raise ValueError(f"{number}: re-opened already-closed entry at same SHA ({target[0]} {target[1]})")
            seen_open.append(target)

        if status in ("open", "carried"):
            for baseline in _matching_standing_baselines(target, rules):
                if _sha_matches(tip, baseline):
                    raise ValueError(f"{number}: standing decision collision ({target[0]} {target[1]})")

        if lines and lines[0].startswith("Outcome: "):
            if status == "open":
                raise ValueError(f"{number}: [open] entry must not have an Outcome line")
            outcome_val = lines.pop(0)[len("Outcome: ") :].strip()
            if not outcome_val:
                raise ValueError(f"{number}: empty Outcome line")
        elif status != "open":
            raise ValueError(f"{number}: missing Outcome line for [{status}] entry")

        if status != "open":
            if any(r_ref == target[1] and _same_repo(r_repo, target[0]) for r_repo, r_ref in seen_open):
                raise ValueError(f"{number}: conflicts with earlier open entry ({target[0]} {target[1]})")
            seen_closed.append((target, tip))

    return len(seen_open)


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Validate one dated Tidier decision queue (YYYY-MM-DD.md).")
    parser.add_argument("queue", type=Path, help="Path to memory/decisions/YYYY-MM-DD.md")
    parser.add_argument("--config", type=Path, default=None, help="Optional memory/tidier-config.md path for repo aliases")
    parser.add_argument("--standing", type=Path, default=None, help="Optional memory/standing-decisions.md path")
    args = parser.parse_args(argv)
    try:
        count = validate_queue(args.queue, standing_path=args.standing, config_path=args.config)
    except (ValueError, OSError) as exc:
        print(f"Invalid queue: {redact_text(str(exc))}", file=sys.stderr)
        return 2
    print(f"{args.queue.name}: {count} open")
    return 0


if __name__ == "__main__":
    sys.exit(main())
