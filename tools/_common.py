#!/usr/bin/env python3
"""Shared cross-platform helpers, strict config parser, linear-time redaction, and private I/O for Tidier."""

from __future__ import annotations

import math
import os
from pathlib import Path
import re
import shutil
import sys

# Strictly linear-time O(N) secret, credential-URL, email, JWT, and home-path redaction
PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----|[\s\S]*)"
)
TOKEN_BOUNDARY_RE_STR = r"(^|[^A-Za-z0-9_]|\\[nrt])"
REAL_SECRET_RE = re.compile(
    TOKEN_BOUNDARY_RE_STR
    + r"("
    r"github_pat_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_\-]{16,}|sk-ant-[A-Za-z0-9_\-]{16,}|"
    r"sk_live_[A-Za-z0-9_\-]{16,}|sk_test_[A-Za-z0-9_\-]{16,}|rk_live_[A-Za-z0-9_\-]{16,}|"
    r"rk_test_[A-Za-z0-9_\-]{16,}|xox[abprse]-[A-Za-z0-9\-]{12,}|xapp-[A-Za-z0-9\-]{12,}|"
    r"pypi-[A-Za-z0-9_\-]{16,}|SG\.[A-Za-z0-9_\-]{12,}\.[A-Za-z0-9_\-]{12,}|"
    r"gh[posur]_[A-Za-z0-9]{20,}|npm_[A-Za-z0-9]{20,}|hf_[A-Za-z0-9]{20,}|"
    r"sk-(?:proj-|live-|test-)?[A-Za-z0-9_\-]{20,}|AIza[0-9A-Za-z_\-]{20,}|"
    r"(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])"
    r")"
)
AUTH_HEADER_RE = re.compile(r"(?i)\b((?:Bearer|Basic)\s+)[A-Za-z0-9._\-+/=]{12,}")
URL_CRED_RE = re.compile(r"://[^\s/@:]*:[^\s/@]+@")
EMAIL_RE = re.compile(r"""(?<![^\s<>|@:/\\",;()])[^\s<>|@:/\\",;()]+?@([\w.-]+\.[A-Za-z]{2,})\b""")
VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:-[\w-]+(?:\.[\w-]+)*)?(?:\+[\w.-]+)?")
ENV_SECRET_RE = re.compile(
    r"""(?i)(?<![A-Za-z0-9_])["']?(?:--)?[A-Za-z0-9_.-]{0,36}(?:password|passwd|passphrase|pwd|secret|api[_-]?key|access[_-]?key|private[_-]?key|token(?!s\b))[A-Za-z0-9_.-]{0,36}["']?\s*[:=]\s*(?:"[^"\r\n]+"?|'[^'\r\n]+'?|[^\s,"'}\]]+)"""
)
CLI_FLAG_SECRET_RE = re.compile(
    r"""(?i)(?<![A-Za-z0-9_-])(--(?:[A-Za-z0-9][A-Za-z0-9_-]{0,40})?(?:password|passwd|passphrase|pwd|secret|api[_-]?key|token(?!s\b))[A-Za-z0-9_-]{0,40})\s+(?:"[^"\r\n]+"?|'[^'\r\n]+'?|[^\s"']+)"""
)
QUOTED_HOME_RE = re.compile(
    r"""(?P<q>["'])(?:(?:/(?:Users|home)/[^"'\r\n]+|/root(?:/[^"'\r\n]*)?(?=$|["'/]))|[A-Za-z]:\\{1,2}Users\\{1,2}[^"'\r\n]+)(?P=q)"""
)
POSIX_HOME_RE = re.compile(
    r"(?<![A-Za-z0-9._/])(?:/(?:Users|home)/[^\s\"'<>|,;)\]]+(?: [^\s\"'<>|,;)\]/\\]+/[^\s\"'<>|,;)\]]*)*|/root(?:/[^\s\"'<>|,;)\]]*|\b))"
)
WIN_HOME_RE = re.compile(
    r"(?<![A-Za-z0-9._\\-])([A-Za-z]:\\{1,2}Users\\{1,2}[^\s\"'<>|,;)\]]+(?: [^\s\"'<>|,;)\]/\\]+\\{1,2}[^\s\"'<>|,;)\]]*)*)"
)
_B64URL = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")


def _redact_jwts(text):
    """Strictly O(N) linear-time JWT redactor supporting arbitrary payload lengths."""
    if ".eyJ" not in text:
        return text
    out = []
    n = len(text)
    last = 0
    pos = 0
    while True:
        dot1 = text.find(".eyJ", pos)
        if dot1 == -1:
            break
        run_start = dot1
        while run_start > last and text[run_start - 1] in _B64URL:
            run_start -= 1
        h_start = text.find("eyJ", run_start, dot1)
        p_end = dot1 + 4
        while p_end < n and text[p_end] in _B64URL:
            p_end += 1
        if (
            h_start != -1
            and dot1 - h_start >= 13
            and p_end - (dot1 + 1) >= 13
            and p_end < n
            and text[p_end] == "."
        ):
            s_end = p_end + 1
            while s_end < n and text[s_end] in _B64URL:
                s_end += 1
            if s_end - (p_end + 1) >= 8:
                out.append(text[last:h_start])
                out.append("[redacted-secret]")
                last = s_end
                pos = s_end
                continue
        pos = dot1 + 4
    if last == 0:
        return text
    out.append(text[last:])
    return "".join(out)


def redact_text(text):
    if not text or not isinstance(text, str):
        return text

    def _sub_email(m):
        if m.group(0).startswith("[redacted-") or VERSION_RE.fullmatch(m.group(1)):
            return m.group(0)
        return "[redacted-email]"

    out = URL_CRED_RE.sub("://[redacted-creds]@", text)
    out = EMAIL_RE.sub(_sub_email, out)
    out = QUOTED_HOME_RE.sub(lambda m: f"{m.group('q')}[redacted-path]{m.group('q')}", out)
    out = POSIX_HOME_RE.sub("[redacted-path]", out)
    out = WIN_HOME_RE.sub("[redacted-path]", out)
    if "PRIVATE KEY-----" in out:
        out = PEM_BLOCK_RE.sub("[redacted-private-key]", out)
    out = REAL_SECRET_RE.sub(lambda m: f"{m.group(1)}[redacted-secret]", out)
    out = _redact_jwts(out)
    out = AUTH_HEADER_RE.sub(r"\1[redacted-auth]", out)
    out = ENV_SECRET_RE.sub("[redacted-secret]", out)
    out = CLI_FLAG_SECRET_RE.sub(r"\1 [redacted-secret]", out)
    return out


def resolve_orca_bin():
    """Resolve Orca CLI across macOS, Linux (`orca-ide` or `orca`), and Windows (`orca.cmd`)."""
    override = os.environ.get("ORCA_CLI_COMMAND")
    if override:
        return override
    names = ("orca.cmd", "orca.exe", "orca") if sys.platform.startswith("win") else ("orca-ide", "orca")
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return "orca"


def path_inode(path: Path):
    try:
        st = path.resolve(strict=True).lstat()
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def ancestor_inodes(path: Path):
    inodes = set()
    try:
        cur = path.resolve(strict=True)
    except OSError:
        return inodes
    for p in (cur, *cur.parents):
        try:
            st = p.lstat()
            inodes.add((st.st_dev, st.st_ino))
        except OSError:
            break
    return inodes


def path_is_under(candidate: Path, base_paths):
    """Return True if candidate equals or sits inside any path in base_paths (case- & symlink-safe)."""
    if not base_paths:
        return False
    cand_anc = ancestor_inodes(candidate)
    cand_res = candidate.resolve(strict=False)
    case_ins = sys.platform in ("darwin", "win32")
    cand_cf = Path(str(cand_res).casefold()) if case_ins else cand_res
    for raw in base_paths:
        bp = Path(raw).resolve(strict=False)
        bp_ino = path_inode(bp)
        if bp_ino and bp_ino in cand_anc:
            return True
        if cand_res == bp or cand_res.is_relative_to(bp):
            return True
        if case_ins:
            bp_cf = Path(str(bp).casefold())
            if cand_cf == bp_cf or cand_cf.is_relative_to(bp_cf):
                return True
    return False


def _strip_item_note(raw_val):
    val = raw_val.strip()
    val = re.sub(r"^\[[ xX]\]\s+", "", val).strip()
    # If the entire token is wrapped in matching quotes/backticks (e.g. `/data/Client (old)`),
    # preserve everything inside the quotes intact and do NOT strip inner parentheticals.
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("`", '"', "'"):
        return val[1:-1].strip()
    # Otherwise strip trailing notes outside quotes (e.g. `/data/Client` (old) or foo (note))
    while True:
        m = re.match(r"^(.+?)(?:\s+\([^()]+\)|\s+\[[^\[\]]+\]|\s+[-—–]\s+.+)$", val)
        if not m:
            break
        nxt = m.group(1).strip()
        if len(nxt) >= 2 and nxt[0] == nxt[-1] and nxt[0] in ("`", '"', "'"):
            return nxt[1:-1].strip()
        if nxt == val:
            break
        val = nxt
    return val


def _normalize_path_entry(raw_val, strict=False, must_exist=False):
    raw_stripped = raw_val.strip()
    raw_stripped = re.sub(r"^\[[ xX]\]\s+", "", raw_stripped).strip()
    if len(raw_stripped) >= 2 and raw_stripped[0] == raw_stripped[-1] and raw_stripped[0] in ("`", '"', "'"):
        val = raw_stripped[1:-1].strip()
    elif Path(os.path.expanduser(raw_stripped)).exists():
        # Preserve unquoted existing directories whose names contain '(old)' or ' - archive'
        val = raw_stripped
    else:
        val = _strip_item_note(raw_stripped)
    expanded = os.path.expanduser(val)
    p = Path(expanded)
    if not p.is_absolute():
        if strict:
            raise ValueError(f"configured path must be absolute: {redact_text(val)[:80]}")
        return None
    if must_exist and not p.exists():
        if strict:
            raise ValueError(f"configured path does not exist: {redact_text(val)[:80]}")
        return str(p)
    try:
        return str(p.resolve(strict=True)) if p.exists() else str(p)
    except OSError:
        return str(p)


def parse_config(path, strict=False):
    """Parse memory/tidier-config.md cleanly.

    When strict=True, rejects malformed headings, stray lines, relative paths, non-finite/negative
    numbers, duplicate settings, and conflicting aliases so owner rules never vanish silently.
    """
    cfg = {
        "active_skip_hours": 3.0,
        "unpushed_alert_hours": 48.0,
        "default_candidates": ["main", "master"],
        "toolkit_path": "",
        "scan_roots": [],
        "owned_owners": [],
        "authors": [],
        "excluded_paths": [],
        "aliases": {},
    }
    p = Path(path) if path else None
    if not p or not p.is_file():
        if strict:
            raise ValueError("tidier-config.md is required in strict mode")
        return cfg

    section = ""
    section_level = 0
    seen_keys = set()
    heading_re = re.compile(r"^(#{1,6})\s+(.+)$")
    bullet_re = re.compile(r"^(?:[-*+]|\d+[.)])\s+(.+)$")
    forbidden_heading_re = re.compile(r"[/\\~$:]")
    alias_re = re.compile(r"^([\w.-]+(?:/[\w.-]+)?)\s*(?:->|=>|→)\s*([\w.-]+(?:/[\w.-]+)?)$")
    owner_re = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
    known_keys = {
        "active skip hours",
        "unpushed risk alert hours",
        "default branch candidates",
        "toolkit path",
    }

    for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        mh = heading_re.match(line)
        if mh:
            level = len(mh.group(1))
            htxt = mh.group(2).strip()
            hl = htxt.lower()
            if strict and forbidden_heading_re.search(htxt):
                raise ValueError(f"path or inline value not allowed in config heading: {redact_text(htxt)[:80]}")
            # Check 'excluded' BEFORE 'scan root' so '## Excluded Scan Roots' never becomes scan_roots!
            if "excluded" in hl:
                section, section_level = "excluded", level
            elif "scan root" in hl:
                section, section_level = "roots", level
            elif "owned github" in hl or "github owner" in hl:
                section, section_level = "owners", level
            elif "github author" in hl:
                section, section_level = "authors", level
            elif "repo alias" in hl:
                section, section_level = "aliases", level
            elif section and level > section_level:
                continue
            else:
                section, section_level = "", 0
            continue

        if section:
            mb = bullet_re.match(line)
            if not mb:
                if line.lower() in {"(none)", "none"}:
                    continue
                if strict:
                    raise ValueError(f"unrecognized entry in {section} section: {redact_text(line)[:80]}")
                continue
            val = mb.group(1).strip()
            if not val or val.lower() in {"(none)", "none"}:
                continue
            if section == "roots":
                entry = _normalize_path_entry(val, strict=strict, must_exist=False)
                if entry and entry not in cfg["scan_roots"]:
                    cfg["scan_roots"].append(entry)
            elif section == "excluded":
                entry = _normalize_path_entry(val, strict=strict, must_exist=False)
                if entry and entry not in cfg["excluded_paths"]:
                    cfg["excluded_paths"].append(entry)
            elif section == "owners":
                tok = _strip_item_note(val).lstrip("@").lower()
                if not owner_re.fullmatch(tok):
                    if strict:
                        raise ValueError(f"invalid GitHub owner name: {redact_text(val)[:60]}")
                    continue
                if tok not in cfg["owned_owners"]:
                    cfg["owned_owners"].append(tok)
            elif section == "authors":
                tok = _strip_item_note(val).lstrip("@")
                if not owner_re.fullmatch(tok):
                    if strict:
                        raise ValueError(f"invalid GitHub author login: {redact_text(val)[:60]}")
                    continue
                if tok.lower() not in {a.lower() for a in cfg["authors"]}:
                    cfg["authors"].append(tok)
            elif section == "aliases":
                cleaned = _strip_item_note(val)
                ma = alias_re.fullmatch(cleaned)
                if not ma:
                    if strict:
                        raise ValueError(f"invalid repo alias (expected 'old -> canonical'): {redact_text(val)[:80]}")
                    continue
                src = ma.group(1).lower()
                if src.endswith(".git"):
                    src = src[:-4]
                dst = ma.group(2).lower()
                if dst.endswith(".git"):
                    dst = dst[:-4]
                if src in cfg["aliases"] and cfg["aliases"][src] != dst:
                    if strict:
                        raise ValueError(f"conflicting repo alias for {src}")
                cfg["aliases"][src] = dst
            continue

        if bullet_re.match(line):
            if strict:
                raise ValueError(f"list item outside known section: {redact_text(line)[:80]}")
            continue

        if ":" in line:
            k, v = line.split(":", 1)
            kl = k.strip().lower()
            val = v.strip()
            if kl in known_keys:
                if kl in seen_keys and strict:
                    raise ValueError(f"duplicate config setting: {kl}")
                seen_keys.add(kl)
                try:
                    if kl == "active skip hours":
                        num = float(val)
                        if not math.isfinite(num) or num < 0:
                            raise ValueError("must be finite and >= 0")
                        cfg["active_skip_hours"] = num
                    elif kl == "unpushed risk alert hours":
                        num = float(val)
                        if not math.isfinite(num) or num < 0:
                            raise ValueError("must be finite and >= 0")
                        cfg["unpushed_alert_hours"] = num
                    elif kl == "default branch candidates":
                        cands = [c.strip() for c in val.split(",") if c.strip()]
                        if not cands:
                            raise ValueError("empty branch candidates")
                        cfg["default_candidates"] = cands
                    elif kl == "toolkit path" and val.lower() != "none":
                        cfg["toolkit_path"] = val
                except ValueError:
                    if strict:
                        raise ValueError(f"invalid config value for {kl}") from None
                continue
        if strict:
            raise ValueError(f"unrecognized line outside sections: {redact_text(line)[:80]}")

    return cfg


def write_private(path, text, overwrite=False):
    """Write an owner-only (0600) file exclusively (or atomically when overwrite=True)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if overwrite:
        tmp = p.with_name(f".{p.name}.tmp.{os.getpid()}")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        if not sys.platform.startswith("win"):
            try:
                os.chmod(str(tmp), 0o600)
            except OSError:
                pass
        os.replace(str(tmp), str(p))
        return
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    if not sys.platform.startswith("win"):
        try:
            os.chmod(str(p), 0o600)
        except OSError:
            pass
