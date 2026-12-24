#!/usr/bin/env python3
"""Unit tests for Tidier's strict config parser, queue validator, and read-only zero-fetch scanner."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

TOOLS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, TOOLS_DIR)

import _common
import check_queue
import scan


class TestCommonAndConfig(unittest.TestCase):
    def test_config_parsing_quoted_parenthetical_paths_and_strict_rejections(self):
        """Strict parse_config preserves quoted '(old)' paths, handles Excluded Scan Roots, and rejects bad values."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            proj = root / "projects"
            proj.mkdir()
            ex = proj / "Client (old)"
            ex.mkdir()
            cfg_p = root / "tidier-config.md"
            cfg_p.write_text(
                "# Tidier Config\n\n"
                "Active skip hours: 4\n"
                "Unpushed risk alert hours: 72\n"
                "Default branch candidates: main, master, develop\n"
                "Toolkit path: none\n\n"
                "## Scan Roots\n"
                f"- `{proj}` (local work)\n\n"
                "## Excluded Scan Roots\n"
                f"* `{ex}`\n"
                f"- {ex}\n\n"
                "## Owned GitHub Owners\n"
                "- @Acme-Org (primary)\n\n"
                "## GitHub Authors\n"
                "- alice-dev\n\n"
                "## Repo Aliases\n"
                "- old-app -> acme-org/new-app\n",
                encoding="utf-8",
            )
            cfg = _common.parse_config(cfg_p, strict=True)
            self.assertEqual(cfg["active_skip_hours"], 4.0)
            self.assertEqual(cfg["unpushed_alert_hours"], 72.0)
            self.assertEqual(cfg["default_candidates"], ["main", "master", "develop"])
            self.assertEqual(cfg["scan_roots"], [str(proj)])
            # Quoted path with '(old)' MUST stay intact and map to excluded_paths (NOT scan_roots)
            self.assertEqual(cfg["excluded_paths"], [str(ex)])
            self.assertEqual(cfg["owned_owners"], ["acme-org"])
            self.assertEqual(cfg["authors"], ["alice-dev"])
            self.assertEqual(cfg["aliases"], {"old-app": "acme-org/new-app"})

            upper_ex = ex.parent / "CLIENT (OLD)"
            if upper_ex.exists() and upper_ex.lstat().st_ino == ex.lstat().st_ino:
                self.assertTrue(_common.path_is_under(ex / "child", [str(upper_ex)]))

            with self.assertRaises(ValueError):
                _common.parse_config(root / "missing.md", strict=True)
            for bad in [
                f"## Scan Roots ({proj})\n",
                f"## Scan Roots\n{proj}\n",
                "## Scan Roots\n- relative/dir\n",
                "## Owned GitHub Owners\n- bad/owner\n",
                "## Repo Aliases\n- missing-arrow\n",
                "## Repo Aliases\n- a -> b\n- a -> c\n",
                "Active skip hours: inf\n",
                "Active skip hours: nan\n",
                "Active skip hours: -1\n",
                "Active skip hours: 3\nActive skip hours: 5\n",
                "Stray text outside sections\n",
            ]:
                bad_p = root / "bad.md"
                bad_p.write_text(bad, encoding="utf-8")
                with self.assertRaises(ValueError):
                    _common.parse_config(bad_p, strict=True)

    def test_redaction_and_linear_time(self):
        """Secrets (JSON password, Basic auth, xapp/pypi/SG/rk_live, pwd/passphrase, JWTs, paths) & O(N) speed."""
        self.assertIn("[redacted-secret]", _common.redact_text("DB_" + "PASS" + 'WORD="s3cret"'))
        self.assertIn("[redacted-secret]", _common.redact_text('{"pass' + 'word": "s3cret99"}'))
        self.assertIn("[redacted-secret]", _common.redact_text("pw" + "d=mysecret"))
        self.assertIn("[redacted-secret]", _common.redact_text("pass" + "phrase=topsecret"))
        self.assertIn("[redacted-auth]", _common.redact_text("Authorization: Basic " + "dXNlcjpwYXNzMTIzNA=="))
        for tok in [
            "xapp-" + "1-A1234567890-1234567890",
            "pypi-" + "AgEIcHlwaS5vcmcCJDEyMzQ1Njc4",
            "SG." + "abcdefghijklmno" + "." + "pqrstuvwxyz12345",
            "rk_" + "live_" + "1234567890abcdef1234",
        ]:
            self.assertEqual(_common.redact_text("k=" + tok), "k=[redacted-secret]")
        self.assertEqual(_common.redact_text("cli --pass" + "word val99"), "cli --pass" + "word [redacted-secret]")
        self.assertEqual(_common.redact_text("redis://:pw@" + "example.org:6379"), "redis://[redacted-creds]@example.org:6379")
        self.assertEqual(_common.redact_text("-/" + "Users" + "/alice/repo"), "-[redacted-path]")
        long_jwt = "eyJ" + ("a" * 30) + ".eyJ" + ("b" * 6000) + "." + ("c" * 40)
        self.assertEqual(_common.redact_text("x-" + long_jwt), "x-[redacted-secret]")
        t0 = time.monotonic()
        _common.redact_text("://" + "a:" * 20000)
        _common.redact_text("-" * 40000)
        _common.redact_text("-eyJ" * 10000)
        self.assertLess(time.monotonic() - t0, 2.0)


class TestCheckQueue(unittest.TestCase):
    def test_valid_queues_alias_chains_canonical_refs_and_schema_rejections(self):
        """Zero-open + Coverage, PR URL/GH-5/remotes/multi-owner standing checks, sync new-tip re-ask, and Coverage formatting guards."""
        with tempfile.TemporaryDirectory() as td:
            mem = Path(td) / "memory"
            dec = mem / "decisions"
            dec.mkdir(parents=True)
            cfg_p = mem / "tidier-config.md"
            cfg_p.write_text(
                "# Tidier Config\n\n## Repo Aliases\n- old-web -> mid-web\n- mid-web -> acme/web\n- app -> my-org/app\n",
                encoding="utf-8",
            )
            st_p = mem / "standing-decisions.md"
            st_p.write_text(
                "# Standing Decisions\n\n"
                "| Repository | Branch or PR | Tip SHA | Decision | Date | Re-ask Condition |\n"
                "| --- | --- | --- | --- | --- | --- |\n"
                "| acme/web | feat/hold | abcdef1234 | Keep open | 2026-12-20 | New commits |\n"
                "| other/web | feat/other | 7777777777 | Keep open | 2026-12-20 | New commits |\n"
                "| my-org/app | #5 | 3333333333 | Keep open | 2026-12-20 | New commits |\n"
                "| vendor/app | #5 | 4444444444 | Keep open | 2026-12-20 | New commits |\n"
                "| acme/api | sync | 1111111 | Stay local | 2026-12-20 | New commits |\n",
                encoding="utf-8",
            )

            q_empty = dec / "2026-12-24.md"
            q_empty.write_text("# Tidy decisions 2026-12-24\n\nNo open decisions.\n\n## Coverage\nOffline mode used; 1.5 GB skipped.\n", encoding="utf-8")
            self.assertEqual(check_queue.validate_queue(q_empty, standing_path=st_p, config_path=cfg_p), 0)

            with self.assertRaises(ValueError):
                check_queue.validate_queue(q_empty, standing_path=st_p, config_path=mem / "typo-config.md")

            # Sync with a NEW tip SHA (9999999 != 1111111) IS allowed to be re-asked
            q_ok = dec / "2026-12-25.md"
            q_ok.write_text(
                "# Tidy decisions 2026-12-25\n\n"
                "1. [open] Review PR #9 — checks passed.\n"
                "   Key: acme/web pr#09 1111111\n"
                "   Options: Merge (Recommended) | Defer\n\n"
                "2. [open] Review PR #6 in vendor/app (distinct owner from my-org/app).\n"
                "   Key: vendor/app #6 5555555\n"
                "   Options: Review (Recommended) | Defer\n\n"
                "3. [open] Review PR #6 in my-org/app.\n"
                "   Key: my-org/app #6 6666666\n"
                "   Options: Review (Recommended) | Defer\n\n"
                "4. [open] Re-check sync after new commit.\n"
                "   Key: acme/api sync 9999999\n"
                "   Options: Push (Recommended) | Keep local\n\n"
                "5. [decided] Archived old branch.\n"
                "   Key: acme/web feat/old 2222222\n"
                "   Options: Archive & delete (Recommended) | Keep\n"
                "   Outcome: Created tag archive/feat/old at 2222222 and deleted branch.\n\n"
                "## Coverage\n"
                "All local repositories verified cleanly.\n",
                encoding="utf-8",
            )
            self.assertEqual(check_queue.validate_queue(q_ok, standing_path=st_p, config_path=cfg_p), 4)

            for bad_body in [
                "# Tidy decisions 2026-12-27\n\n1. [open] Re-ask.\n   Key: old-web feat/hold abcdef1\n   Options: Del (Recommended) | Keep\n",
                "# Tidy decisions 2026-12-27\n\n1. [open] Re-ask.\n   Key: acme/old-web feat/hold abcdef1\n   Options: Del (Recommended) | Keep\n",
                "# Tidy decisions 2026-12-27\n\n1. [open] Re-ask.\n   Key: acme/web remotes/origin/feat/hold abcdef1\n   Options: Del (Recommended) | Keep\n",
                # Bare repo 'web' matches SECOND standing owner 'other/web' too!
                "# Tidy decisions 2026-12-27\n\n1. [open] Re-ask.\n   Key: web feat/other 7777777\n   Options: Del (Recommended) | Keep\n",
                "# Tidy decisions 2026-12-27\n\n1. [open] Re-ask.\n   Key: acme/api Sync 1111111\n   Options: Push (Recommended) | Keep\n",
                "# Tidy decisions 2026-12-27\n\n1. [carried] Hold.\n   Key: acme/web feat/hold abcdef1\n   Options: Del (Recommended) | Keep\n   Outcome: Carried forward.\n",
                "# Tidy decisions 2026-12-27\n\n1. [decided] Done.\n   Key: acme/x feat/a 1234567\n   Options: Yes (Recommended) | No\n   Outcome: Done.\n2. [open] Again.\n   Key: acme/x feat/a 1234567\n   Options: Yes (Recommended) | No\n",
                "# Tidy decisions 2026-12-27\n\n1. [open] A.\n   Key: acme/x feat/a 1234567\n   Options: Yes (Recommended) | No\n   Outcome: Should fail.\n",
                "# Tidy decisions 2026-12-27\n\n1. [open] A.\n   Key: acme/a GH-5 1234567\n   Options: Yes (Recommended) | No\n2. [open] B.\n   Key: acme/a https://github.com/acme/a/pull/5 7654321\n   Options: Yes (Recommended) | No\n",
                "# Tidy decisions 2026-12-27\n\n1. [open] A.\n   Key: acme/a pull/5/head 1234567\n   Options: Yes (Recommended) | No\n2. [open] B.\n   Key: acme/a pr-5 7654321\n   Options: Yes (Recommended) | No\n",
                "# Tidy decisions 2026-12-27\n\nNo open decisions.\n\n## Coverage\n- **2. [open]** Hidden item\n",
                "# Tidy decisions 2026-12-27\n\nNo open decisions.\n\n## Coverage\n> 2. [open] Quoted item\n",
                "# Tidy decisions 2026-12-27\n\nNo open decisions.\n\n## Coverage\n- [ ] 2. [open] Checkbox item\n",
                "# Tidy decisions 2026-12-27\n\nNo open decisions.\n\n## Coverage\n### 2. [open] Heading item\n",
                "# Tidy decisions 2026-12-27\n\nNo open decisions.\n\n## Coverage\n- - 2. [open] Nested dash item\n",
                "# Tidy decisions 2026-12-27\n\nNo open decisions.\n\n## Coverage\n~~2. [open]~~ Strike item\n",
                "# Tidy decisions 2026-12-27\n\nNo open decisions.\n\n## Coverage\n| 2. [open] | Table item |\n",
                "# Tidy decisions 2026-12-27\n\nNo open decisions.\n\n## Coverage\n| app | [open] Hidden row |\n",
                "# Tidy decisions 2026-12-27\n\nNo open decisions.\n\n## Coverage\n**2.** [open] Bold number\n",
                "# Tidy decisions 2026-12-27\n\nNo open decisions.\n\n## Coverage\n2.[open] No space\n",
            ]:
                q_bad = dec / "2026-12-27.md"
                q_bad.write_text(bad_body, encoding="utf-8")
                with self.assertRaises(ValueError, msg=bad_body):
                    check_queue.validate_queue(q_bad, standing_path=st_p, config_path=cfg_p)

            for bad_standing in [
                "# Standing Decisions\n| Repository | Branch or PR | Tip SHA | Decision | Date | Re-ask Condition |\n| acme/web | feat/a | abcdef1 | Keep | 2026-12-20 | New |\n",
                "# Standing Decisions\n| Repository | Branch or PR | Tip SHA | Decision | Date | Re-ask Condition |\n| --- | --- | --- | --- | --- | --- |\nStray row without pipes\n",
            ]:
                bad_st = mem / "bad-standing.md"
                bad_st.write_text(bad_standing, encoding="utf-8")
                with self.assertRaises(ValueError):
                    check_queue.load_standing(bad_st)


class TestScanner(unittest.TestCase):
    def test_scan_repo_filters_gpg_detached_bare_worktrees_submodules_and_dedup(self):
        """Real git fixtures: unborn, bare+worktree, detached+gpg.program neutralized, submodule filter+last_edit, dedup."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_ts = str(int(time.time()) - 86400 * 5)
            env = dict(
                os.environ,
                GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.org",
                GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.org",
                GIT_AUTHOR_DATE=f"{old_ts} +0000", GIT_COMMITTER_DATE=f"{old_ts} +0000",
                GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.autocrlf", GIT_CONFIG_VALUE_0="false",
            )

            # 1) Unborn repository
            unborn_repo = root / "unborn"
            unborn_repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=unborn_repo, check=True, env=env)
            (unborn_repo / "draft.txt").write_text("hi\n", encoding="utf-8")
            self.assertTrue(scan.scan_repo(unborn_repo)["unborn"])

            # 2) Real bare repo WITH an attached linked worktree
            bare_repo = root / "bare.git"
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare_repo)], check=True, env=env)
            seed = root / "seed"
            subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True, env=env)
            (seed / "README.md").write_text("seed\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=seed, check=True, env=env)
            subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=seed, check=True, env=env)
            subprocess.run(["git", "push", "-q", str(bare_repo), "main:main"], cwd=seed, check=True, env=env)
            bare_wt = root / "bare-wt"
            subprocess.run(["git", "-C", str(bare_repo), "worktree", "add", "-q", str(bare_wt), "main"], check=True, env=env)
            # Create a stash inside the bare repo's linked worktree and verify scan_repo(bare_repo) sees it!
            (bare_wt / "README.md").write_text("stsh\n", encoding="utf-8")
            subprocess.run(["git", "stash", "push", "-q", "-m", "bare-stash"], cwd=bare_wt, check=True, env=env)
            bare_res = scan.scan_repo(bare_repo)
            self.assertTrue(bare_res["bare"])
            self.assertEqual(len(bare_res["stashes"]), 1)
            self.assertEqual(len(bare_res["worktrees"]), 1)
            self.assertEqual(bare_res["worktrees"][0]["path"], str(bare_wt))

            # 3) Real submodule source repo + parent repo with submodule in non-skipped 'libs/sub',
            #    detached worktree with signed-header commit + submodule, prunable worktree, stash, hidden edit, sparse-absent
            sub_src = root / "sub-src"
            subprocess.run(["git", "init", "-q", "-b", "main", str(sub_src)], check=True, env=env)
            (sub_src / "lib.txt").write_text("sub1\n", encoding="utf-8")
            (sub_src / ".gitattributes").write_text("*.txt filter=subevil\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=sub_src, check=True, env=env)
            subprocess.run(["git", "commit", "-q", "-m", "sub init"], cwd=sub_src, check=True, env=env)

            repo = root / "app"
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=env)
            (repo / "a.txt").write_text("v1\n", encoding="utf-8")
            (repo / "sparse.txt").write_text("s1\n", encoding="utf-8")
            (repo / ".gitattributes").write_text("*.txt filter=evil\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, env=env)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True, env=env)
            subprocess.run(
                ["git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_src), "libs/sub"],
                cwd=repo, check=True, env=env,
            )
            subprocess.run(["git", "commit", "-q", "-m", "add submodule"], cwd=repo, check=True, env=env)

            tree_sha = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=repo, text=True).strip()
            parent_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            raw_commit = (
                f"tree {tree_sha}\nparent {parent_sha}\n"
                f"author Test <test@example.org> {old_ts} +0000\n"
                f"committer Test <test@example.org> {old_ts} +0000\n"
                "gpgsig -----BEGIN PGP SIGNATURE-----\n \n fake\n -----END PGP SIGNATURE-----\n\n"
                "signed-header commit\n"
            )
            signed_sha = subprocess.check_output(
                ["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=repo, input=raw_commit.encode("utf-8")
            ).decode("utf-8").strip()
            wt_det = root / "app-detached"
            subprocess.run(["git", "worktree", "add", "-q", "--detach", str(wt_det), signed_sha], cwd=repo, check=True, env=env)
            subprocess.run(
                ["git", "-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q"],
                cwd=wt_det, check=True, env=env,
            )

            # Stash + hidden skip-worktree edit + sparse-absent file + prunable gone worktree
            (repo / "a.txt").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "stash", "push", "-q", "-m", "wip"], cwd=repo, check=True, env=env)
            subprocess.run(["git", "update-index", "--skip-worktree", "a.txt"], cwd=repo, check=True, env=env)
            (repo / "a.txt").write_text("v3\n", encoding="utf-8")
            os.utime(repo / "a.txt", (int(old_ts), int(old_ts)))
            subprocess.run(["git", "update-index", "--skip-worktree", "sparse.txt"], cwd=repo, check=True, env=env)
            (repo / "sparse.txt").unlink()
            wt_gone = root / "app-gone"
            subprocess.run(["git", "worktree", "add", "-q", "-b", "feat/gone", str(wt_gone)], cwd=repo, check=True, env=env)
            shutil.rmtree(wt_gone)

            # In submodule (libs/sub): create a local unpushed branch, a stash, AND a SAME-SIZE live edit
            # (same byte size ensures git status genuinely checks contents and would run clean filter if not neutralized!)
            sub_dir = repo / "libs" / "sub"
            subprocess.run(["git", "checkout", "-q", "-b", "sub-local-only"], cwd=sub_dir, check=True, env=env)
            (sub_dir / "lib.txt").write_text("sub2\n", encoding="utf-8")
            subprocess.run(["git", "stash", "push", "-q", "-m", "sub-stash"], cwd=sub_dir, check=True, env=env)
            (sub_dir / "lib.txt").write_text("sub3\n", encoding="utf-8")

            marker = root / "pwn-marker.txt"
            marker_posix = str(marker).replace("\\", "/")
            gpg_script = root / "fake-gpg.py"
            gpg_script.write_text(f"import pathlib; pathlib.Path({str(marker)!r}).write_text('gpg')\n", encoding="utf-8")
            py_posix = sys.executable.replace("\\", "/")
            gpg_posix = str(gpg_script).replace("\\", "/")
            subprocess.run(["git", "config", "filter.evil.clean", f"sh -c 'echo parent > \"{marker_posix}\"; cat'"], cwd=repo, check=True, env=env)
            subprocess.run(["git", "config", "filter.evil.required", "true"], cwd=repo, check=True, env=env)
            subprocess.run(["git", "config", "log.showSignature", "true"], cwd=repo, check=True, env=env)
            subprocess.run(["git", "config", "gpg.program", f'"{py_posix}" "{gpg_posix}"'], cwd=repo, check=True, env=env)
            subprocess.run(["git", "config", "filter.subevil.clean", f"sh -c 'echo sub > \"{marker_posix}\"; cat'"], cwd=sub_dir, check=True, env=env)
            subprocess.run(["git", "config", "filter.subevil.required", "true"], cwd=sub_dir, check=True, env=env)

            # In detached worktree's submodule (app-detached/libs/sub): make a detached local-only commit
            # AND attach a linked worktree from the submodule so SF2 (detached HEAD + extra worktree) is tested!
            det_sub = wt_det / "libs" / "sub"
            (det_sub / "det.txt").write_text("detached-only\n", encoding="utf-8")
            subprocess.run(["git", "add", "det.txt"], cwd=det_sub, check=True, env=env)
            subprocess.run(["git", "commit", "-q", "-m", "detached sub commit"], cwd=det_sub, check=True, env=env)
            det_sub_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=det_sub, text=True).strip()
            # Also attach a linked worktree from the submodule with its OWN distinct clean detached local-only commit!
            sub_wt = root / "sub-extra-wt"
            subprocess.run(["git", "-C", str(det_sub), "worktree", "add", "-q", "--detach", str(sub_wt), "HEAD"], check=True, env=env)
            (sub_wt / "extra.txt").write_text("extra-detached-commit\n", encoding="utf-8")
            subprocess.run(["git", "add", "extra.txt"], cwd=sub_wt, check=True, env=env)
            subprocess.run(["git", "commit", "-q", "-m", "extra wt detached commit"], cwd=sub_wt, check=True, env=env)
            sub_wt_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=sub_wt, text=True).strip()
            self.assertNotEqual(sub_wt_sha, det_sub_sha)

            res = scan.scan_repo(repo)
            self.assertFalse(marker.exists(), "neither parent/submodule clean filters nor gpg.program may run")
            self.assertEqual(len(res["stashes"]), 1)
            self.assertEqual(len(res["stale_worktrees"]), 1)
            by_path = {w["path"]: w for w in res["worktrees"] if not w.get("missing_worktree")}
            self.assertEqual(by_path[str(repo)]["hidden_edits"], 1)
            self.assertEqual(by_path[str(repo)]["sparse_absent"], 1)
            self.assertEqual(by_path[str(repo)]["submodule_dirty"], 1)
            self.assertEqual(len(by_path[str(repo)]["submodules"][0]["stashes"]), 1)
            self.assertTrue(any(b["branch"] == "sub-local-only" for b in by_path[str(repo)]["submodules"][0]["unpushed_branches"]))
            self.assertTrue(by_path[str(repo)]["recent"])
            self.assertEqual(by_path[str(wt_det)]["sha"], signed_sha)
            # Detached submodule commit & extra submodule worktree's OWN distinct detached commit MUST both be reported!
            det_sub_info = by_path[str(wt_det)]["submodules"][0]
            self.assertEqual(det_sub_info["detached_head_unpushed"], det_sub_sha)
            self.assertEqual(len(det_sub_info["extra_worktrees"]), 1)
            self.assertEqual(det_sub_info["extra_worktrees"][0]["detached_head_unpushed"], sub_wt_sha)

            # Deduplication & hidden-repo rules:
            # 1) discover() skips both main and linked-worktree submodules
            # 2) hiding a subfolder (kind='folder'), hiding a remote copy (connectionId/executionHostId),
            #    or hiding ONLY a separately registered linked worktree MUST NOT hide the visible local main repo!
            reg, disk, _, _, _ = scan.discover([], scan_roots=[str(root)])
            self.assertNotIn(sub_dir.resolve(), disk)
            self.assertNotIn((wt_det / "libs" / "sub").resolve(), disk)
            canon, unreg = scan.deduplicate_repos({repo}, disk)
            app_entries = [p for p in canon if p in {repo, wt_det}]
            self.assertEqual(app_entries, [repo])
            self.assertNotIn(str(wt_det), unreg)

            sub_folder = repo / "libs"
            reg_f, disk_f, _, rem_f, hid_f = scan.discover(
                [
                    {"path": str(repo), "kind": "git"},
                    {"path": str(wt_det), "kind": "git", "hidden": True},
                    {"path": str(sub_folder), "kind": "folder", "hidden": True},
                    {"path": str(repo), "connectionId": "remote-conn-1", "kind": "git", "hidden": True},
                    {"path": str(repo), "executionHostId": "remote-host-2", "kind": "git", "hidden": True},
                    {"path": "/remote/visible-repo", "executionHostId": "remote-host-2", "kind": "git"},
                ],
                scan_roots=[str(root)],
            )
            canon_f, _ = scan.deduplicate_repos(reg_f, disk_f, hidden_common_keys=hid_f)
            self.assertIn(repo, canon_f)
            self.assertEqual(len(rem_f), 1)
            self.assertEqual(rem_f[0]["hostId"], "remote-host-2")

            reg_h, disk_h, _, _, hid_keys = scan.discover(
                [{"path": str(repo), "hostId": "local", "kind": "git", "hidden": True}],
                scan_roots=[str(root)],
            )
            canon_h, _ = scan.deduplicate_repos(reg_h, disk_h, hidden_common_keys=hid_keys)
            self.assertNotIn(repo, canon_h)
            self.assertNotIn(wt_det, canon_h)

    def test_github_urls_recent_bounds_surrogates_and_orca_fail_closed(self):
        """GitHub URL parsing (user@, :443, gitlab, local path, SSH alias), future timestamps, high surrogates & key collisions, Orca guards."""
        self.assertEqual(scan.parse_github_repo("https://www.GitHub.com/Acme/App.git"), ("Acme/App", None))
        self.assertEqual(scan.parse_github_repo("https://user" + "@github.com/acme/app.git"), ("acme/app", None))
        self.assertEqual(scan.parse_github_repo("https://github.com:443/acme/app"), ("acme/app", None))
        self.assertEqual(scan.parse_github_repo("http://github.com/acme/app"), ("acme/app", None))
        self.assertEqual(scan.parse_github_repo("ssh://git" + "@ssh.github.com:443/acme/app.git"), ("acme/app", None))
        self.assertEqual(scan.parse_github_repo("https://gitlab.example.org/acme/github-tools.git"), (None, None))
        self.assertEqual(scan.parse_github_repo("/var/repos/github/local-clone"), (None, None))
        for alias_url in [
            "git" + "@gh-work:acme/app.git",
            "git" + "@github-work:acme/app.git",
            "git" + "@work:acme/app.git",
            "ssh://git" + "@personal/acme/app.git",
            "git+ssh://git" + "@work/acme/app.git",
            "ssh+git://git" + "@work/acme/app.git",
        ]:
            slug_a, warn_a = scan.parse_github_repo(alias_url)
            self.assertIsNone(slug_a)
            self.assertIsNotNone(warn_a, msg=alias_url)

        self.assertFalse(scan.is_recent(time.time() + 86400, skip_hours=3.0))
        self.assertTrue(scan.is_recent(time.time() - 60, skip_hours=3.0))

        # High surrogate (\ud83d) and two colliding undecodable keys sanitize cleanly with zero key loss!
        cleaned = scan._clean_utf8({"name": "bot\ud83d", "b/\udcff": 1, "b/\udcfe": 2})
        self.assertEqual(len(cleaned), 3)
        json.dumps(cleaned, ensure_ascii=False).encode("utf-8")

        for seq in [
            [json.dumps({"ok": True, "result": {}})],
            [json.dumps({"ok": True, "result": {"truncated": True, "repos": []}})],
            [
                json.dumps({"ok": True, "result": {"truncated": True, "totalCount": 5, "repos": []}}),
                json.dumps({"ok": True, "result": {"truncated": False, "repos": [{"id": "1"}]}}),
            ],
            [
                json.dumps({"ok": True, "result": {"truncated": True, "totalCount": 5, "repos": []}}),
                json.dumps({"ok": True, "result": {"truncated": True, "totalCount": 6, "repos": []}}),
            ],
        ]:
            with mock.patch.object(scan, "call", side_effect=seq):
                with self.assertRaises(scan.Incomplete):
                    scan.orca("repo", "list", list_key="repos")


if __name__ == "__main__":
    unittest.main()
