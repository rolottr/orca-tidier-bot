#!/usr/bin/env python3
"""Read-only, zero-fetch, filter-neutralized Git + Orca + GitHub repository scanner for Tidier."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import parse_config, path_inode, path_is_under, redact_text, resolve_orca_bin, write_private

ORCA = resolve_orca_bin()
HOOKS_NULL = "NUL" if sys.platform.startswith("win") else "/dev/null"
SKIP_DIRS = {
    ".git",
    "node_modules",
    ".build",
    "build",
    "dist",
    ".venv",
    "venv",
    "vendor",
    ".cache",
    "DerivedData",
    "__pycache__",
    "target",
    ".next",
}
PR_FIELDS = "number state headRefOid headRefName baseRefName updatedAt"
CLOCK_SKEW_TOLERANCE_S = 300.0
MAX_SUBMODULE_DEPTH = 6


class Incomplete(RuntimeError):
    pass


def _clean_str(text):
    """Replace any lone UTF-16 surrogates (high or low) cleanly without raising UnicodeEncodeError."""
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _clean_utf8(obj):
    """Sanitize all strings and disambiguate colliding dict keys after replacement so no branch/path is lost."""
    if isinstance(obj, str):
        return _clean_str(obj)
    if isinstance(obj, list):
        return [_clean_utf8(x) for x in obj]
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            ck = _clean_str(k) if isinstance(k, str) else k
            if ck in out and isinstance(k, str):
                h = hashlib.sha256(k.encode("utf-8", errors="surrogatepass")).hexdigest()[:6]
                ck = f"{ck}#{h}"
            out[ck] = _clean_utf8(v)
        return out
    return obj


def gh_diagnostic(stderr_bytes):
    text = stderr_bytes.decode("utf-8", errors="replace")
    text = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", text)
    text = re.sub(r"(?i)\b(?:authorization|cookie)\s*:.*", "[redacted]", text)
    text = redact_text(text)
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())[:240]


def call(*args, **env_extra):
    """Run a read-only probe with zero fetches, disabled hooks/fsmonitor/gpg-signatures, and neutralized Git filters."""
    label = Path(args[0]).name + " " + (args[1] if len(args) > 1 else "")
    if args[0] == "git":
        label = "git " + (args[3] if len(args) > 3 else "")
        overrides = []
        if len(args) > 3 and args[3] == "status":
            keys = call("git", "-C", args[2], "config", "--name-only", "--list", "-z")
            for k in set(keys.split("\0")):
                if k.startswith("filter.") and k.endswith((".clean", ".process", ".required")):
                    if not re.fullmatch(r"filter\.[A-Za-z0-9._-]+\.[a-z]+", k):
                        raise Incomplete("unsafe Git filter name")
                    overrides.extend(("-c", k + ("=false" if k.endswith(".required") else "=")))
        args = (
            "git",
            *overrides,
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=" + HOOKS_NULL,
            "-c",
            "maintenance.auto=false",
            "-c",
            "log.showSignature=false",
            *args[1:],
        )
    environment = dict(
        os.environ,
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="",
        GH_PROMPT_DISABLED="1",
        **env_extra,
    )
    for attempt in range(3):
        try:
            p = subprocess.run(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=600 if "--paginate" in args else 90,
                env=environment,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Incomplete(label + " " + type(exc).__name__) from exc
        if p.returncode == 0:
            break
        detail = gh_diagnostic(p.stderr) if args[0] == "gh" else ""
        if attempt < 2 and re.search(r"(?i)\bHTTP(?:/[\d.]+)?\s+5\d\d\b", detail):
            time.sleep(2 ** attempt)
            continue
        raise Incomplete(f"{label} exited {p.returncode}" + (f": {detail}" if detail else ""))
    if label in {"git status", "git config", "git for-each-ref", "git ls-files"} and p.stderr:
        raise Incomplete(label + " reported warnings")
    return p.stdout.decode("utf-8", errors="surrogateescape").rstrip("\n")


def orca(*args, list_key=None):
    """Call Orca CLI and fail closed on errors, missing keys, bad totalCount, short retries, or truncation."""
    def read(*extra):
        raw = call(ORCA, *args, *extra, "--json")
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("ok") is not True:
            raise Incomplete("Orca " + args[0] + " failed")
        res = data.get("result")
        if not isinstance(res, dict):
            raise Incomplete("Orca " + args[0] + " missing result")
        if list_key is not None and not isinstance(res.get(list_key), list):
            raise Incomplete(f"Orca {args[0]} missing {list_key} list")
        return res

    result = read()
    if result.get("truncated"):
        total = result.get("totalCount")
        if type(total) is not int or total <= 0:
            raise Incomplete("truncated Orca " + args[0] + " without valid totalCount")
        result = read("--limit", str(total))
        if result.get("truncated"):
            raise Incomplete("truncated Orca " + args[0])
        if list_key is not None and len(result[list_key]) < total:
            raise Incomplete(f"Orca {args[0]} retry returned {len(result[list_key])} < {total}")
    return result


def _is_bare_git_dir(path: Path):
    return (path / "HEAD").is_file() and (path / "objects").is_dir() and (path / "refs").is_dir()


def _is_submodule_gitfile(git_entry: Path):
    """Return True when a `.git` file belongs to a submodule (normal, linked worktree, or bare repo)."""
    if not git_entry.is_file() or git_entry.is_symlink():
        return False
    try:
        txt = git_entry.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return False
    if not txt.startswith("gitdir:"):
        return False
    target = txt[len("gitdir:") :].strip().replace("\\", "/")
    if re.search(r"(?:^|/)(?:\.git(?:/worktrees/[^/]+)?|[^/]+\.git)/modules(?:/|$)", target):
        return True
    try:
        super_wt = call("git", "-C", str(git_entry.parent), "rev-parse", "--show-superproject-working-tree").strip()
        return bool(super_wt)
    except Incomplete:
        return False


def _git_common_dir_key(path: Path):
    """Return a canonical deduplication key (common-dir inode or resolved path) for a Git checkout/bare repo."""
    try:
        common = call("git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
        if not common:
            return None
        cp = Path(common)
        ino = path_inode(cp)
        return ("ino", ino) if ino else ("path", str(cp.resolve(strict=False)))
    except Incomplete:
        return None


def _repo_host_id(row):
    """Resolve host ID across Orca's repo.list (`executionHostId` / `connectionId`) and worktree rows (`hostId`)."""
    return row.get("executionHostId") or row.get("connectionId") or row.get("hostId") or "local"


def deduplicate_repos(registered_paths, disk_paths, hidden_common_keys=()):
    """Group discovered checkouts/linked worktrees by git-common-dir so each repository is scanned once.

    Excludes unregistered disk discoveries sharing a git-common-dir with a hidden Orca repo, while
    preserving any repository that has its own explicit visible Orca registration.
    """
    hidden_keys = set(hidden_common_keys or ())
    reg_inodes = {path_inode(p) for p in registered_paths if path_inode(p)}
    reg_resolved = {p.resolve(strict=False) for p in registered_paths}

    def sort_rank(p: Path):
        ino = path_inode(p)
        is_reg = (ino in reg_inodes) or (p.resolve(strict=False) in reg_resolved)
        is_main_or_bare = (p / ".git").is_dir() or _is_bare_git_dir(p)
        return (0 if is_reg else 1, 0 if is_main_or_bare else 1, len(str(p)), str(p))

    by_key = {}
    reg_keys = set()
    all_candidates = sorted(set(registered_paths) | set(disk_paths), key=sort_rank)
    for p in all_candidates:
        ino = path_inode(p)
        is_reg = (ino in reg_inodes) or (p.resolve(strict=False) in reg_resolved)
        key = _git_common_dir_key(p)
        if not is_reg and key in hidden_keys and key not in reg_keys:
            continue
        if key is None:
            key = ("raw", ino if ino else str(p.resolve(strict=False)))
        if is_reg:
            reg_keys.add(key)
        if key not in by_key:
            by_key[key] = p

    canonical = list(by_key.values())
    unregistered = sorted(str(p) for k, p in by_key.items() if k not in reg_keys)
    return canonical, unregistered


def discover(orca_repos, scan_roots=(), excluded_paths=()):
    """Union visible local Git registrations from Orca with Git checkouts under owner-approved scan_roots.

    Returns (registered_paths, disk_paths, missing_registered, skipped_remote, hidden_common_keys).
    """
    hidden_inodes = set()
    hidden_paths = set()
    hidden_common_keys = set()
    for r in orca_repos:
        if r.get("kind") == "folder" or _repo_host_id(r) != "local":
            continue
        if r.get("path") and (r.get("hiddenAt") or r.get("hidden") or "(hidden)" in r.get("displayName", "")):
            hp = Path(r["path"]).resolve(strict=False)
            hidden_paths.add(hp)
            ino = path_inode(hp)
            if ino:
                hidden_inodes.add(ino)
            if hp.exists():
                ck = _git_common_dir_key(hp)
                if ck:
                    hidden_common_keys.add(ck)

    def _is_hidden_exact(p: Path):
        ino = path_inode(p)
        return (ino in hidden_inodes) or (p.resolve(strict=False) in hidden_paths)

    registered = set()
    visible_reg_common_keys = set()
    missing_registered = []
    skipped_remote = []
    for r in orca_repos:
        if r.get("kind") == "folder":
            continue
        rpath = r.get("path")
        if not rpath:
            continue
        host = _repo_host_id(r)
        if host != "local":
            if not (r.get("hiddenAt") or r.get("hidden") or "(hidden)" in r.get("displayName", "")):
                skipped_remote.append({"hostId": host, "name": r.get("displayName") or Path(rpath).name})
            continue
        rp = Path(rpath).resolve(strict=False)
        if _is_hidden_exact(rp):
            continue
        if not rp.exists():
            missing_registered.append(str(rp))
            continue
        registered.add(rp)
        ck = _git_common_dir_key(rp)
        if ck:
            visible_reg_common_keys.add(ck)

    effective_hidden_common = hidden_common_keys - visible_reg_common_keys

    def _is_hidden_disk(p: Path):
        if _is_hidden_exact(p):
            return True
        if effective_hidden_common and p.exists():
            ck = _git_common_dir_key(p)
            if ck and ck in effective_hidden_common:
                return True
        return False

    disk = set()

    def fail(err):
        raise err

    for root_raw in scan_roots:
        root = Path(root_raw).expanduser()
        if not root.is_dir():
            raise Incomplete("configured scan root missing")
        for base, dirs, files in os.walk(root, onerror=fail):
            path = Path(base)
            resolved = path.resolve(strict=False)
            if excluded_paths and path_is_under(resolved, excluded_paths):
                dirs[:] = []
                continue
            git_entry = path / ".git"
            if ".git" in dirs and not git_entry.is_symlink():
                if not _is_hidden_disk(resolved):
                    disk.add(resolved)
            elif ".git" in files and not git_entry.is_symlink():
                # Skip submodules here (they are scanned under their parent repo via _scan_submodules)
                if not _is_submodule_gitfile(git_entry) and not _is_hidden_disk(resolved):
                    disk.add(resolved)
            elif _is_bare_git_dir(path):
                if not _is_hidden_disk(resolved):
                    disk.add(resolved)
                dirs[:] = []
                continue

            kept_dirs = []
            for d in dirs:
                child = resolved / d
                if excluded_paths and path_is_under(child, excluded_paths):
                    continue
                if d in SKIP_DIRS or d.startswith("scratch-"):
                    if (child / ".git").exists() and not (child / ".git").is_symlink():
                        kept_dirs.append(d)
                    continue
                kept_dirs.append(d)
            dirs[:] = kept_dirs

    return registered, disk, missing_registered, skipped_remote, effective_hidden_common


def parse_github_repo(url):
    """Extract canonical owner/repo from GitHub URLs without breaking on non-GitHub hosts or local paths.

    Returns (slug_or_None, warning_or_None):
    - Standard GitHub HTTPS/HTTP/SSH (including user@, :443, www., ssh.github.com) -> (slug, None)
    - Local filesystem path or known non-GitHub FQDN host (e.g. gitlab.com) -> (None, None)
    - Unparsed GitHub-like host or single-label SSH host alias (e.g. `work`, `personal`, `gh-work`) -> (None, warning)
    """
    u = url.strip()
    if not u:
        return None, None
    if u.startswith(("/", "./", "../", "~")) or re.match(r"^[A-Za-z]:[\\/]", u):
        return None, None

    if "://" in u:
        parsed = urllib.parse.urlparse(u)
        host = (parsed.hostname or "").lower()
        if host in ("github.com", "www.github.com", "ssh.github.com"):
            path_s = parsed.path.lstrip("/")
            m = re.fullmatch(r"([A-Za-z0-9-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?", path_s)
            if m and m.group(1).split("/", 1)[1] not in {".", ".."}:
                return m.group(1), None
            return None, "unrecognized GitHub remote path"
        if "github" in host:
            return None, f"unrecognized GitHub host ({host})"
        if parsed.scheme in ("ssh", "git+ssh", "ssh+git") and host and "." not in host and host != "localhost":
            return None, f"unmapped SSH host alias ({host})"
        return None, None

    m_scp = re.fullmatch(r"(?:[A-Za-z0-9._-]+@)?([A-Za-z0-9._-]+):(.+)", u)
    if m_scp:
        host = m_scp.group(1).lower()
        path_s = m_scp.group(2).lstrip("/")
        if host in ("github.com", "www.github.com", "ssh.github.com"):
            m = re.fullmatch(r"([A-Za-z0-9-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?", path_s)
            if m and m.group(1).split("/", 1)[1] not in {".", ".."}:
                return m.group(1), None
            return None, "unrecognized GitHub SSH path"
        if "github" in host or host.startswith("gh-") or ("." not in host and host != "localhost"):
            return None, f"unmapped SSH host alias ({host})"
        return None, None

    return None, None


def is_recent(timestamp, skip_hours=3.0):
    """Return True if timestamp is within the recent skip window (bounding future-dated timestamps cleanly)."""
    if timestamp is None:
        return False
    age = time.time() - timestamp
    return -CLOCK_SKEW_TOLERANCE_S <= age <= (skip_hours * 3600.0)


def activity_row(row, skip_hours=3.0):
    last = max(row.get("lastActivityAt") or 0, row.get("lastOutputAt") or 0)
    agents = [a.get("state") for a in (row.get("agents") or []) if isinstance(a, dict)]
    p = Path(row["path"]) if row.get("path") else None
    return {
        "path": str(p.resolve(strict=False)) if p else "",
        "inode": list(path_inode(p)) if p and path_inode(p) else None,
        "last": last,
        "active": bool(row.get("isActive")),
        "agents": agents,
        "recent": is_recent(last / 1000.0, skip_hours) if last else False,
        "working": "working" in agents,
    }


def _inspect_hidden_flags(here, wt):
    """Check `git ls-files -v` flagged files against index SHAs without passing huge path lists in argv."""
    ls_raw = here("ls-files", "-v", "-z")
    flagged = [
        item[2:]
        for item in ls_raw.split("\0")
        if len(item) > 2 and (item[0] == "S" or item[0].islower()) and item[1] == " "
    ]
    if not flagged:
        return 0, 0
    flagged_set = set(flagged)
    # Single zero-arg `ls-files -s -z` avoids ARG_MAX OSError on large sparse checkouts
    stage_raw = here("ls-files", "-s", "-z")
    index_oids = {}
    for rec in stage_raw.split("\0"):
        if "\t" not in rec:
            continue
        meta, rel = rec.split("\t", 1)
        if rel in flagged_set:
            parts = meta.split()
            if len(parts) >= 2:
                index_oids[rel] = parts[1]

    hidden_edits = 0
    sparse_absent = 0
    for rel in flagged:
        fpath = Path(wt) / rel
        if not fpath.exists() and not fpath.is_symlink():
            sparse_absent += 1
            continue
        if fpath.is_dir() and not fpath.is_symlink():
            # Skip gitlink/submodule directories (scanned separately via _scan_submodules)
            continue
        expected = index_oids.get(rel)
        if not expected:
            hidden_edits += 1
            continue
        if fpath.is_symlink():
            data = os.readlink(str(fpath)).encode("utf-8", errors="surrogateescape")
            actual = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
        else:
            actual = here("hash-object", "--no-filters", "--", rel).strip()
        if actual != expected:
            hidden_edits += 1
    return hidden_edits, sparse_absent


def _list_stashes(git_fn):
    """Read `refs/stash` reflog safely in both normal and bare repositories without swallowing probe failures."""
    top = git_fn("for-each-ref", "--format=%(objectname)", "refs/stash").strip()
    if not top:
        return []
    entries = git_fn("log", "-g", "--format=%gd %H", "refs/stash").splitlines()
    return entries if entries else [f"stash@{{0}} {top}"]


def _detached_head_unpushed(git_fn):
    """If a worktree/submodule is on a detached HEAD not contained in any refs/remotes, return its SHA."""
    if git_fn("branch", "--show-current").strip():
        return None
    head_sha = git_fn("rev-parse", "--verify", "HEAD").strip()
    on_remote = git_fn("for-each-ref", "--contains", head_sha, "--format=%(refname)", "refs/remotes").strip()
    return None if on_remote else head_sha


def _submodule_branches_summary(sub_git):
    """Report local unpushed branches AND detached-HEAD commits not present on any remote ref inside a submodule."""
    fmt = "%(refname)%09%(objectname)%09%(upstream)"
    lines = sub_git("for-each-ref", "--format=" + fmt, "refs/heads", "refs/remotes").splitlines()
    refs = {}
    for line in lines:
        name, oid, up = line.split("\t")
        refs[name] = (oid, up)
    unpushed = []
    for ref, (_oid, up) in refs.items():
        if not ref.startswith("refs/heads/"):
            continue
        bname = ref[len("refs/heads/") :]
        if not up or up not in refs:
            unpushed.append({"branch": bname, "ahead": None, "upstream_missing": bool(up)})
        else:
            ahead = int(sub_git("rev-list", "--count", up + ".." + ref))
            if ahead > 0:
                unpushed.append({"branch": bname, "ahead": ahead, "upstream_missing": False})

    detached_unpushed = _detached_head_unpushed(sub_git)
    return unpushed, detached_unpushed


def _scan_submodules(here, wt, visited_inodes=None, depth=0):
    """Recursively inspect populated submodules (status, stashes, unpushed/detached commits, extra worktrees)."""
    if visited_inodes is None:
        visited_inodes = set()
    stage_raw = here("ls-files", "-s", "-z")
    submodules = []
    for rec in stage_raw.split("\0"):
        if not rec.startswith("160000 ") or "\t" not in rec:
            continue
        rel = rec.split("\t", 1)[1]
        sub_path = Path(wt) / rel
        if not (sub_path / ".git").exists():
            continue
        sub_ino = path_inode(sub_path)
        if sub_ino and sub_ino in visited_inodes:
            continue
        if depth >= MAX_SUBMODULE_DEPTH:
            raise Incomplete(f"submodule nesting exceeded {MAX_SUBMODULE_DEPTH} levels")
        next_visited = set(visited_inodes)
        if sub_ino:
            next_visited.add(sub_ino)

        def sub_git(*args):
            return call("git", "-C", str(sub_path), *args)

        sub_state = worktree_status(sub_git, str(sub_path), visited_inodes=next_visited, depth=depth + 1)
        sub_stashes = _list_stashes(sub_git)
        sub_unpushed, sub_detached_unpushed = _submodule_branches_summary(sub_git)

        # Also inspect any linked worktrees created from this submodule (skipping both sub_path and its gitdir)
        sub_gitdir = Path(sub_git("rev-parse", "--path-format=absolute", "--git-dir").strip())
        sub_gitdir_ino = path_inode(sub_gitdir)
        extra_wts = []
        sub_last_edit = sub_state["last_edit"]
        extra_dirty = 0
        for wt_rec in sub_git("worktree", "list", "--porcelain", "-z").split("\0\0"):
            if not wt_rec:
                continue
            wt_fields = wt_rec.split("\0")
            if "bare" in wt_fields:
                continue
            first = wt_fields[0]
            ewt = first[len("worktree ") :] if first.startswith("worktree ") else first
            ewt_p = Path(ewt)
            ewt_ino = path_inode(ewt_p)
            if (
                (sub_ino and ewt_ino == sub_ino)
                or (sub_gitdir_ino and ewt_ino == sub_gitdir_ino)
                or ewt_p.resolve(strict=False) in (sub_path.resolve(strict=False), sub_gitdir.resolve(strict=False))
            ):
                continue
            if not ewt_p.is_dir():
                extra_wts.append({"path": ewt, "missing_worktree": True})
                continue

            def ewt_git(*args):
                return call("git", "-C", str(ewt_p), *args)

            ewt_state = worktree_status(ewt_git, str(ewt_p), visited_inodes=next_visited, depth=depth + 1)
            ewt_detached = _detached_head_unpushed(ewt_git)
            extra_dirty += ewt_state["dirty"] + ewt_state["hidden_edits"] + ewt_state["submodule_dirty"]
            if ewt_state.get("last_edit"):
                sub_last_edit = max(sub_last_edit or 0.0, ewt_state["last_edit"])
            extra_wts.append(
                {
                    "path": str(ewt_p.resolve(strict=False)),
                    "dirty": ewt_state["dirty"],
                    "hidden_edits": ewt_state["hidden_edits"],
                    "detached_head_unpushed": ewt_detached,
                    "last_edit": ewt_state["last_edit"],
                }
            )

        submodules.append(
            {
                "path": rel,
                "dirty": sub_state["dirty"],
                "hidden_edits": sub_state["hidden_edits"],
                "submodule_dirty": sub_state["submodule_dirty"] + extra_dirty,
                "stashes": sub_stashes,
                "unpushed_branches": sub_unpushed,
                "detached_head_unpushed": sub_detached_unpushed,
                "extra_worktrees": extra_wts,
                "nested_submodules": sub_state["submodules"],
                "last_edit": sub_last_edit,
            }
        )
    return submodules


def worktree_status(here, wt, visited_inodes=None, depth=0):
    """Read dirty/untracked files (`--porcelain -uall -z --ignore-submodules=dirty`), hidden edits, and submodules."""
    raw = here("status", "--porcelain", "-uall", "-z", "--ignore-submodules=dirty")
    if raw and not raw.endswith("\0"):
        raise Incomplete("truncated git status")
    entries = iter(raw.split("\0")[:-1])
    count = 0
    untracked = 0
    latest = 0.0
    digest = hashlib.sha256(raw.encode("utf-8", errors="surrogateescape"))
    for entry in entries:
        if len(entry) < 4 or entry[2] != " ":
            raise Incomplete("malformed git status")
        count += 1
        if entry.startswith("?? "):
            untracked += 1
        if set(entry[:2]) & {"R", "C"} and not next(entries, None):
            raise Incomplete("missing rename source")
        fpath = Path(wt) / entry[3:]
        try:
            st = fpath.lstat()
        except FileNotFoundError:
            if "D" not in entry[:2]:
                raise
            cur = fpath.parent
            while not cur.exists() and cur != cur.parent:
                cur = cur.parent
            st = cur.stat()
        latest = max(latest, st.st_mtime)
        digest.update(f"{st.st_mtime_ns}/{st.st_size};".encode())

    hidden_edits, sparse_absent = _inspect_hidden_flags(here, wt)
    submodules = _scan_submodules(here, wt, visited_inodes=visited_inodes, depth=depth)
    sub_dirty = sum(s["dirty"] + s["hidden_edits"] + s["submodule_dirty"] for s in submodules)
    for s in submodules:
        if s.get("last_edit"):
            latest = max(latest, s["last_edit"])
    return {
        "dirty": count,
        "untracked": untracked,
        "hidden_edits": hidden_edits,
        "sparse_absent": sparse_absent,
        "submodule_dirty": sub_dirty,
        "submodules": submodules,
        "last_edit": latest or None,
        "changes": digest.hexdigest()[:16],
    }


def choose_default_ref(refs, remotes, candidates=("main", "master")):
    choices = [refs.get(f"refs/remotes/{name}/HEAD", {}).get("symref") for name in remotes]
    prefixes = [f"refs/remotes/{name}/" for name in remotes] + ["refs/heads/"]
    for cand in candidates:
        for prefix in prefixes:
            choices.append(prefix + cand)
    return next((ref for ref in choices if ref and ref in refs), None)


def _activity_matches(wt_path: Path, wt_resolved: str, activity):
    wt_ino = list(path_inode(wt_path)) if path_inode(wt_path) else None
    for a in activity:
        if not (a["active"] or a["recent"] or a["working"]):
            continue
        if wt_ino and a.get("inode") and a["inode"] == wt_ino:
            return True
        if a["path"] == wt_resolved:
            return True
    return False


def scan_repo(path: Path, activity=(), skip_hours=3.0, default_candidates=("main", "master")):
    """Scan one local Git repository (normal or bare, all worktrees, branches, stashes, remotes) strictly read-only."""
    def git(*args):
        return call("git", "-C", str(path), *args)

    is_bare = git("rev-parse", "--is-bare-repository").strip() == "true"
    if not is_bare:
        toplevel = Path(git("rev-parse", "--show-toplevel"))
        top_ino = path_inode(toplevel)
        path_ino = path_inode(path)
        if top_ino and path_ino:
            if top_ino != path_ino:
                raise Incomplete("root mismatch")
        elif toplevel.resolve(strict=False) != path.resolve(strict=False):
            raise Incomplete("root mismatch")

    fmt = "%(refname)%09%(objectname)%09%(symref)%09%(upstream)%09%(committerdate:unix)"
    ref_lines = git("for-each-ref", "--format=" + fmt, "refs/heads", "refs/remotes").splitlines()
    refs = {}
    for line in ref_lines:
        name, oid, symref, up, stamp = line.split("\t")
        refs[name] = {
            "sha": oid,
            "symref": symref,
            "upstream": up,
            "last_commit": int(stamp),
            "recent": is_recent(int(stamp), skip_hours),
        }

    remotes = sorted(git("remote").splitlines(), key=lambda name: name != "origin")
    targets = {}
    remote_warnings = {}
    for name in remotes:
        slug, warn = parse_github_repo(git("remote", "get-url", name))
        targets[name] = slug
        if warn:
            remote_warnings[name] = warn

    default = choose_default_ref(refs, remotes, candidates=default_candidates)
    if refs and not default:
        raise Incomplete("unknown default branch")

    local = {}
    remote = {}
    for ref, row in refs.items():
        if row.pop("symref"):
            continue
        if ref.startswith("refs/heads/"):
            local[ref[11:]] = row
            up = row["upstream"]
            row["ahead"] = int(git("rev-list", "--count", up + ".." + ref)) if up in refs else None
            row["upstream_missing"] = bool(up and up not in refs)
            row["outside_default"] = int(git("rev-list", "--count", default + ".." + ref))
            row["cherry"] = git("cherry", default, ref).splitlines() if row["outside_default"] else []
        elif ref.startswith("refs/remotes/"):
            remote[ref[13:]] = row["sha"]

    fetch = Path(git("rev-parse", "--path-format=absolute", "--git-path", "FETCH_HEAD"))
    rows = []
    stale_worktrees = []
    # Always inspect worktree list (including bare repos, which can own attached linked worktrees)
    for record in git("worktree", "list", "--porcelain", "-z").split("\0\0"):
        if not record:
            continue
        fields = record.split("\0")
        if "bare" in fields:
            continue
        first_line = fields[0]
        wt = first_line[len("worktree ") :] if first_line.startswith("worktree ") else first_line
        wt_path = Path(wt)
        if not wt_path.is_dir():
            stale_worktrees.append(wt)
            rows.append({"path": wt, "missing_worktree": True, "prunable": any(f.startswith("prunable") for f in fields)})
            continue
        wt_resolved = str(wt_path.resolve(strict=False))

        def here(*args):
            return call("git", "-C", wt, *args)

        root_ino = path_inode(wt_path)
        state = worktree_status(here, wt, visited_inodes={root_ino} if root_ino else set())
        branch = here("branch", "--show-current")
        head = local.get(branch)
        if ("HEAD " + "0" * 40) in fields:
            head = {"sha": None, "last_commit": None, "recent": False}
        elif not branch:
            # Detached HEAD (even in a repo with zero branch refs)
            det_sha = here("rev-parse", "HEAD").strip()
            det_ts = int(here("log", "-1", "--format=%ct"))
            if default:
                out_def = int(here("rev-list", "--count", default + "..HEAD"))
                cherries = here("cherry", default, "HEAD").splitlines() if out_def else []
            else:
                out_def = None
                cherries = []
            head = {"sha": det_sha, "last_commit": det_ts, "outside_default": out_def, "cherry": cherries}
        if not head or (head["sha"] and ("HEAD " + head["sha"]) not in fields):
            raise Incomplete("unresolved or changing worktree HEAD")
        active = _activity_matches(wt_path, wt_resolved, activity)
        rows.append(
            {
                **head,
                **state,
                "path": wt_resolved,
                "branch": branch,
                "missing_worktree": False,
                "recent": is_recent(head["last_commit"], skip_hours)
                or is_recent(state["last_edit"], skip_hours)
                or active,
            }
        )
    if not is_bare and not rows:
        raise Incomplete("no worktrees")
    if git("for-each-ref", "--format=" + fmt, "refs/heads", "refs/remotes").splitlines() != ref_lines:
        raise Incomplete("branches changed during scan")

    def_clean = default
    if def_clean:
        if def_clean.startswith("refs/remotes/"):
            def_clean = def_clean[len("refs/remotes/") :]
        elif def_clean.startswith("refs/heads/"):
            def_clean = def_clean[len("refs/heads/") :]

    stashes = _list_stashes(git)
    return {
        "bare": is_bare,
        "default": def_clean,
        "unborn": not refs and all(w.get("sha") is None for w in rows if not w.get("missing_worktree")),
        "local": local,
        "remote": remote,
        "worktrees": rows,
        "stale_worktrees": stale_worktrees,
        "remotes": targets,
        "remote_warnings": remote_warnings,
        "repo": next((v for v in targets.values() if v), None),
        "FETCH_HEAD": datetime.fromtimestamp(fetch.stat().st_mtime, timezone.utc).isoformat()
        if fetch.exists()
        else None,
        "stashes": stashes,
    }


def _detect_gh_login():
    if not shutil.which("gh"):
        raise Incomplete("gh CLI not installed (pass --offline or install gh)")
    login = call("gh", "api", "user", "--hostname", "github.com", "--jq", ".login").strip()
    if not login:
        raise Incomplete("gh api user returned empty login")
    return login


def upstream_pulls(repo, authors):
    if not authors:
        raise Incomplete("no GitHub authors configured for upstream PR search")
    query = (
        """query($filter:String!, $cursor:String) {
      search(query:$filter, type:ISSUE, first:50, after:$cursor) {
        issueCount pageInfo { hasNextPage endCursor }
        nodes { ... on PullRequest { author { login } repository { nameWithOwner } %s } }
      }
    }"""
        % PR_FIELDS
    )
    pulls = []
    for author in authors:
        search = f"repo:{repo} is:pr author:{author}"
        cursors = set()
        extra = []
        count = 0
        while True:
            page = json.loads(
                call(
                    "gh",
                    "api",
                    "graphql",
                    "--hostname",
                    "github.com",
                    "-f",
                    "query=" + query,
                    "-f",
                    "filter=" + search,
                    *extra,
                )
            )
            if page.get("errors") or not (page.get("data") or {}).get("search"):
                raise Incomplete("gh incomplete author search")
            results = page["data"]["search"]
            for pr in results["nodes"]:
                if (
                    pr["repository"]["nameWithOwner"].lower() != repo.lower()
                    or pr["author"]["login"].lower() != author.lower()
                ):
                    raise Incomplete("gh unexpected author search result")
                if pr["state"] != "CLOSED":
                    pulls.append(pr)
                count += 1
            info = results["pageInfo"]
            if not info["hasNextPage"]:
                if count != results["issueCount"]:
                    raise Incomplete("gh incomplete author search")
                break
            cursor = info["endCursor"]
            if not cursor or cursor in cursors or not results["nodes"]:
                raise Incomplete("gh invalid search cursor")
            cursors.add(cursor)
            extra = ["-f", "cursor=" + cursor]
    return pulls


def github_state(repo, owned_owners=(), authors=(), skip_hours=3.0):
    owner, name = repo.split("/", 1)
    metadata = """query($owner:String!, $name:String!) {
      repository(owner:$owner, name:$name) {
        nameWithOwner visibility defaultBranchRef { name target { oid } }
      }
    }"""
    page = json.loads(
        call(
            "gh",
            "api",
            "graphql",
            "--hostname",
            "github.com",
            "-f",
            "query=" + metadata,
            "-f",
            "owner=" + owner,
            "-f",
            "name=" + name,
        )
    )
    if not isinstance(page, dict) or page.get("errors") or not (page.get("data") or {}).get("repository"):
        raise Incomplete("gh incomplete repository metadata")
    info = page["data"]["repository"]
    repo = info["nameWithOwner"]
    owner, name = repo.split("/", 1)
    owned = owner.lower() in {o.lower() for o in owned_owners}
    def_ref = info.get("defaultBranchRef")
    if not def_ref or not def_ref.get("name") or not (def_ref.get("target") or {}).get("oid"):
        return {
            "canonical": repo,
            "visibility": info.get("visibility"),
            "default": None,
            "scope": "empty-remote",
            "branches": {},
            "open_prs": [],
            "merged": {},
        }
    default = def_ref["name"]
    default_sha = def_ref["target"]["oid"]

    def pages(field, args_str, fields_str):
        query = (
            """query($owner:String!, $name:String!, $endCursor:String) {
          repository(owner:$owner, name:$name) {
            %s(first:100,after:$endCursor,%s) {
              totalCount pageInfo { hasNextPage endCursor } nodes { %s }
            }
          }
        }"""
            % (field, args_str, fields_str)
        )
        data = json.loads(
            call(
                "gh",
                "api",
                "graphql",
                "--hostname",
                "github.com",
                "--paginate",
                "--slurp",
                "-f",
                "query=" + query,
                "-f",
                "owner=" + owner,
                "-f",
                "name=" + name,
            )
        )
        if not isinstance(data, list) or not data:
            raise Incomplete("gh missing pages")
        nodes = []
        connection = None
        for i, pg in enumerate(data):
            if pg.get("errors") or not (pg.get("data") or {}).get("repository"):
                raise Incomplete("gh incomplete response")
            connection = pg["data"]["repository"][field]
            if connection["pageInfo"]["hasNextPage"] != (i < len(data) - 1):
                raise Incomplete("gh pagination incomplete")
            nodes.extend(connection["nodes"])
        if connection is None or len(nodes) != connection["totalCount"]:
            raise Incomplete("gh count mismatch")
        return nodes

    if owned:
        branches = pages("refs", 'refPrefix:"refs/heads/"', "name target { oid }")
        live = {b["name"]: b["target"]["oid"] for b in branches}
        if len(live) != len(branches):
            raise Incomplete("gh duplicate branch")
        if live.get(default) != default_sha:
            raise Incomplete("gh default changed")
        pulls = pages("pullRequests", "states:[OPEN,MERGED]", PR_FIELDS)
    else:
        live = {default: default_sha}
        pulls = upstream_pulls(repo, authors)

    if len({pr["number"] for pr in pulls}) != len(pulls):
        raise Incomplete("gh duplicate PR")

    opened = []
    merged = {}
    bulk = {}
    if owned and sum(pr["state"] == "OPEN" for pr in pulls) > 25:
        details = pages(
            "pullRequests",
            "states:[OPEN]",
            "number state headRefOid headRefName updatedAt isDraft reviewDecision mergeable url "
            "commits(last:1) { nodes { commit { statusCheckRollup { state } } } }",
        )
        for item in details:
            commit_nodes = (item.pop("commits") or {}).get("nodes") or []
            rollup = commit_nodes[0]["commit"]["statusCheckRollup"] if commit_nodes else None
            item["check_summary"] = rollup["state"] if rollup else None
            bulk[item["number"]] = item
        if set(bulk) != {pr["number"] for pr in pulls if pr["state"] == "OPEN"}:
            raise Incomplete("gh open PR list changed")

    for pr in pulls:
        if pr["state"] == "MERGED":
            if pr["baseRefName"] == default:
                merged.setdefault(pr["headRefOid"], []).append(pr["number"])
            continue
        if pr["state"] != "OPEN":
            raise Incomplete("gh invalid PR state")
        if bulk:
            row = bulk[pr["number"]]
        else:
            row = json.loads(
                call(
                    "gh",
                    "pr",
                    "view",
                    str(pr["number"]),
                    "-R",
                    "github.com/" + repo,
                    "--json",
                    "number,state,headRefName,headRefOid,isDraft,reviewDecision,mergeable,updatedAt,url,statusCheckRollup",
                )
            )
            row["checks"] = [
                c.get("conclusion") or c.get("state") or c.get("status")
                for c in (row.pop("statusCheckRollup") or [])
            ]
        if any(row[k] != pr[k] for k in ("headRefOid", "number", "state")):
            raise Incomplete("gh PR changed")
        row["baseRefName"] = pr["baseRefName"]
        row["recent"] = is_recent(
            datetime.fromisoformat(row["updatedAt"].replace("Z", "+00:00")).timestamp(), skip_hours
        )
        opened.append(row)

    return {
        "canonical": repo,
        "visibility": info.get("visibility"),
        "default": default,
        "scope": "full" if owned else "default-branch-and-authored-prs",
        "branches": live,
        "open_prs": opened,
        "merged": merged,
    }


def enrich(result, owned_owners=(), authors=(), skip_hours=3.0):
    result["github"] = {}
    tips = set(result["remote"].values()) | {r["sha"] for r in result["local"].values()}
    for name, repo in result["remotes"].items():
        if repo:
            state = github_state(repo, owned_owners=owned_owners, authors=authors, skip_hours=skip_hours)
            relevant = tips | set(state["branches"].values())
            state["merged"] = {sha: nums for sha, nums in state["merged"].items() if sha in relevant}
            result["github"][name] = state


def report_fingerprint(report):
    encoded = json.dumps(_clean_utf8(report), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def reason(exc):
    return redact_text(str(exc)) if isinstance(exc, Incomplete) else type(exc).__name__


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Read-only, zero-fetch Git + Orca + GitHub scanner for Tidier.")
    parser.add_argument("--config", type=Path, default=None, help="Path to memory/tidier-config.md (fails closed if passed and missing)")
    parser.add_argument("--repo", type=Path, default=None, help="Limit git checks to one checkout (marks scan partial)")
    parser.add_argument("--offline", action="store_true", help="Explicitly omit GitHub probes (marks scan partial)")
    parser.add_argument("--fingerprint", action="store_true", help="Include a SHA-256 fingerprint of the report")
    parser.add_argument("--out", type=Path, default=None, help="Optional private (0600) output JSON path (must not exist)")
    args = parser.parse_args(argv)

    results = {}
    errors = {}
    report = {"offline": args.offline, "scoped": bool(args.repo), "repos": results, "errors": errors, "skipped_remote": []}
    try:
        if args.config is not None:
            if not args.config.is_file():
                raise Incomplete("configured --config file does not exist")
            cfg = parse_config(args.config, strict=True)
        else:
            default_cfg = Path("memory/tidier-config.md")
            cfg = parse_config(default_cfg, strict=default_cfg.is_file())

        skip_hours = cfg["active_skip_hours"]
        default_candidates = tuple(cfg["default_candidates"])
        owned_owners = list(cfg["owned_owners"])
        authors = list(cfg["authors"])
        if not args.offline and not authors:
            detected = _detect_gh_login()
            authors = [detected]
            if not owned_owners:
                owned_owners = [detected.lower()]

        if args.repo:
            paths = [args.repo.resolve(strict=True)]
            report.update(registered=0, unregistered=[], expected=1)
            activity = []
        else:
            orca_repos = orca("repo", "list", "--environment", "local", list_key="repos")["repos"]
            registered, disk, missing_reg, skipped_rem, hidden_common_keys = discover(
                orca_repos, scan_roots=cfg["scan_roots"], excluded_paths=cfg["excluded_paths"]
            )
            for mp in missing_reg:
                errors[mp] = "registered repository path missing"
            report["skipped_remote"] = skipped_rem
            paths, unregistered = deduplicate_repos(registered, disk, hidden_common_keys=hidden_common_keys)
            report.update(
                registered=len(registered),
                unregistered=unregistered,
                expected=len(paths) + len(missing_reg),
            )
            if not paths and not missing_reg:
                raise Incomplete("empty repository inventory")
            ps_rows = orca("worktree", "ps", "--since", "7d", "--environment", "local", list_key="worktrees")["worktrees"]
            activity = [activity_row(r, skip_hours=skip_hours) for r in ps_rows if (r.get("hostId") or "local") == "local"]
            report["worktree_ps"] = sorted(activity, key=lambda a: a["path"])

        for path in sorted(paths):
            try:
                row = scan_repo(path, activity=activity, skip_hours=skip_hours, default_candidates=default_candidates)
                results[str(path)] = row
                if not args.offline:
                    enrich(row, owned_owners=owned_owners, authors=authors, skip_hours=skip_hours)
                    if row.get("remote_warnings"):
                        errors[str(path)] = "unparsed GitHub remote(s): " + ", ".join(sorted(row["remote_warnings"]))
            except Exception as exc:
                errors[str(path)] = reason(exc)
    except Exception as exc:
        errors["inventory"] = reason(exc)

    report.update(
        checked=len(results),
        complete=not (errors or args.offline or args.repo or report.get("skipped_remote")),
    )
    clean_report = _clean_utf8(report)
    if args.fingerprint:
        clean_report["fingerprint"] = report_fingerprint(clean_report)

    payload = json.dumps(clean_report, ensure_ascii=False, separators=(",", ":"))
    if args.out:
        write_private(args.out, payload)
        print(
            json.dumps(
                {
                    "report": str(args.out),
                    "checked": clean_report["checked"],
                    "errors": len(errors),
                    "complete": clean_report["complete"],
                    "fingerprint": clean_report.get("fingerprint"),
                }
            )
        )
    else:
        print(payload)
    return 2 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
