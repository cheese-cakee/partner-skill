#!/usr/bin/env python3
"""Deterministic tests for skills/partner/scripts/partner.py."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PARTNER = ROOT / "skills" / "partner" / "scripts" / "partner.py"
DEFAULT_PROOF = f"{sys.executable} -m tests.test_oracle"


def _load_partner_module():
    spec = importlib.util.spec_from_file_location("partner_mod", PARTNER)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True)


def pcmd(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return run([sys.executable, str(PARTNER), *args], cwd)


def git_commit_all(repo: Path, msg: str = "update") -> str:
    r1 = run(["git", "add", "-A"], repo)
    assert r1.returncode == 0, r1.stderr
    r2 = run(["git", "commit", "-m", msg], repo)
    assert r2.returncode == 0, r2.stderr
    return run(["git", "rev-parse", "HEAD"], repo).stdout.strip()


def make_base_repo(tmp: Path) -> Path:
    run(["git", "init", "-b", "main"], tmp)
    run(["git", "config", "user.email", "test@example.com"], tmp)
    run(["git", "config", "user.name", "Test"], tmp)
    (tmp / "src").mkdir()
    (tmp / "src" / "billing").mkdir()
    (tmp / "tests").mkdir()
    (tmp / "src" / "a.py").write_text("def add(x, y):\n    return x + y\n", encoding="utf-8")
    (tmp / "src" / "a_helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp / "src" / "b.py").write_text("def mul(x, y):\n    return x * y\n", encoding="utf-8")
    (tmp / "src" / "billing" / "d.py").write_text("def fee(x):\n    return x\n", encoding="utf-8")
    (tmp / "tests" / "test_oracle.py").write_text(
        "from src.a import add\nassert add(2, 3) == 5\n", encoding="utf-8"
    )
    (tmp / "tests" / "test_extra.py").write_text(
        "from src.a import add\nassert add(1, 1) == 2\n", encoding="utf-8"
    )
    git_commit_all(tmp, "base")
    return tmp


def init_wave(repo: Path, extra_args: list[str] | None = None, proof_cmd: str = DEFAULT_PROOF) -> subprocess.CompletedProcess:
    args = [
        "init",
        "--repo", str(repo),
        "--oracle", "tests/test_oracle.py",
        "--worker", "w1=src/a*.py,tests/test_*.py",
        "--worker", "w2=src/b.py",
        "--proof-cmd", proof_cmd,
    ]
    if extra_args:
        args.extend(extra_args)
    return pcmd(repo, *args)


def read_state(repo: Path) -> dict:
    return json.loads((repo / ".partner" / "state.json").read_text(encoding="utf-8"))


class PartnerScriptsTest(unittest.TestCase):
    def test_clean_committed_pass_pull_ranking_and_archive(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as td2:
            repo = make_base_repo(Path(td))
            self.assertEqual(init_wave(repo).returncode, 0)

            (repo / "src" / "a.py").write_text("def add(x: int, y: int) -> int:\n    return x + y\n", encoding="utf-8")
            sha1 = git_commit_all(repo, "w1 types")
            r1 = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Added type hints")
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertIn("QUEUED PASS", r1.stdout)

            st = read_state(repo)
            self.assertEqual(st["cards"][0]["commit_sha"], sha1)
            self.assertFalse(st["cards"][0]["dirty"])

            # Before w2 reports, pull surfaces w2 as unreported in current wave
            rp_mid = pcmd(repo, "pull", "--repo", str(repo))
            self.assertEqual(rp_mid.returncode, 0)
            self.assertIn("Unreported workers", rp_mid.stdout)
            self.assertIn("w2", rp_mid.stdout)

            # w2 commits in an isolated worktree and marks FORK; FORK must rank before PASS
            wt2 = Path(td2) / "wt-w2"
            run(["git", "worktree", "add", "-b", "w2-branch", str(wt2), "HEAD~1"], repo)
            (wt2 / "src" / "b.py").write_text("def mul(x: int, y: int) -> int:\n    return x * y\n", encoding="utf-8")
            git_commit_all(wt2, "w2 fork")
            r2 = pcmd(
                repo, "check",
                "--coord-repo", str(repo), "--worktree", str(wt2), "--worker", "w2",
                "--fork", "--default-taken", "kept int return; flips if float needed",
                "--summary", "API return type fork on mul()",
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("QUEUED FORK", r2.stdout)

            rp = pcmd(repo, "pull", "--repo", str(repo), "--archive")
            self.assertEqual(rp.returncode, 0, rp.stderr)
            self.assertLess(rp.stdout.index("[FORK]"), rp.stdout.index("[PASS]"))
            self.assertNotIn("Unreported workers", rp.stdout)
            self.assertIn("Archived 2 card(s)", rp.stdout)

            st_after = read_state(repo)
            self.assertEqual(st_after["cards"], [])
            self.assertEqual(len(st_after["archived"]), 2)
            # Single state.json, no legacy directories or leftover .tmp files
            pdir = repo / ".partner"
            self.assertFalse((pdir / "manifest.json").exists())
            self.assertFalse((pdir / "inbox").exists())
            self.assertEqual(list(pdir.glob("*.tmp")), [])

    def test_pinned_proof_cmd_enforcement_and_no_check_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_base_repo(Path(td))
            # init rejects missing proof_cmd without --allow-no-proof
            r_no_proof = pcmd(repo, "init", "--repo", str(repo), "--worker", "w1=src/a.py")
            self.assertEqual(r_no_proof.returncode, 2)
            self.assertIn("proof_cmd", r_no_proof.stderr)

            # explicit opt-in works
            r_opt = pcmd(repo, "init", "--repo", str(repo), "--worker", "w1=src/a.py", "--allow-no-proof")
            self.assertEqual(r_opt.returncode, 0, r_opt.stderr)

            # per-worker proof override works and broken code cannot pass
            r_wp = pcmd(
                repo, "init", "--repo", str(repo),
                "--worker", "w1=src/a.py", "--worker", "w2=src/b.py",
                "--worker-proof", f"w1={DEFAULT_PROOF}",
                "--worker-proof", f"w2={sys.executable} -c \"from src.b import mul; assert mul(2, 3) == 6\"",
            )
            self.assertEqual(r_wp.returncode, 0, r_wp.stderr)

            (repo / "src" / "a.py").write_text("def add(x, y):\n    return x - y\n", encoding="utf-8")
            git_commit_all(repo, "break add")
            r_fail = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Broken")
            self.assertEqual(r_fail.returncode, 1)
            self.assertIn("STRIKE 1/2", r_fail.stderr)

            # check refuses removed self-policing override flags
            for bad_flag in [
                ["--proof-cmd", "true"],
                ["--max-files", "999"],
                ["--max-loc", "99999"],
                ["--allow-large-diff"],
                ["--verdict-override", "PASS"],
            ]:
                r_bad = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "x", *bad_flag)
                self.assertEqual(r_bad.returncode, 2, f"{bad_flag} should be rejected by argparse")

    def test_unregistered_worker_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_base_repo(Path(td))
            self.assertEqual(init_wave(repo).returncode, 0)

            r_chk = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "ghost", "--summary", "hi")
            self.assertEqual(r_chk.returncode, 2)
            self.assertIn("unregistered worker", r_chk.stderr)

            r_blk = pcmd(
                repo, "block", "--coord-repo", str(repo), "--worker", "ghost",
                "--summary", "hi", "--reason", "nope",
            )
            self.assertEqual(r_blk.returncode, 2)
            self.assertIn("unregistered worker", r_blk.stderr)

    def test_dirty_worktree_rejected_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_base_repo(Path(td))
            self.assertEqual(init_wave(repo).returncode, 0)

            # Ignored cache files alone must NOT trigger dirty rejection
            (repo / "__pycache__").mkdir()
            (repo / "__pycache__" / "junk.pyc").write_bytes(b"0")
            (repo / ".pytest_cache").mkdir()
            (repo / ".pytest_cache" / "state").write_text("ok", encoding="utf-8")
            r_clean = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "clean with caches")
            self.assertEqual(r_clean.returncode, 0, r_clean.stderr)

            # Uncommitted modification rejected by default without mutating state
            before = (repo / ".partner" / "state.json").read_text(encoding="utf-8")
            (repo / "src" / "a.py").write_text("def add(x, y):\n    return x + y  # edit\n", encoding="utf-8")
            r_dirty = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "dirty")
            self.assertEqual(r_dirty.returncode, 2)
            self.assertIn("uncommitted or untracked", r_dirty.stderr)
            self.assertEqual((repo / ".partner" / "state.json").read_text(encoding="utf-8"), before)

            # --allow-dirty allows uncommitted check
            r_allow = pcmd(
                repo, "check", "--coord-repo", str(repo), "--worker", "w1",
                "--summary", "dirty allowed", "--allow-dirty",
            )
            self.assertEqual(r_allow.returncode, 0, r_allow.stderr)
            self.assertTrue(read_state(repo)["cards"][-1]["dirty"])

            # After commit, default check passes cleanly
            git_commit_all(repo, "commit edit")
            r_committed = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "committed")
            self.assertEqual(r_committed.returncode, 0, r_committed.stderr)
            self.assertFalse(read_state(repo)["cards"][-1]["dirty"])

    def test_rename_handling_no_renames(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as td2:
            repo = make_base_repo(Path(td))
            self.assertEqual(init_wave(repo).returncode, 0)

            # Legitimate intra-worker rename (src/a_helper.py -> src/a_utils.py) passes
            run(["git", "mv", "src/a_helper.py", "src/a_utils.py"], repo)
            git_commit_all(repo, "intra-worker rename")
            r_ok = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Renamed helper")
            self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
            self.assertIn("QUEUED PASS", r_ok.stdout)

            # Illegitimate rename into another worker's path is caught as CONFLICT with clean paths
            wt = Path(td2) / "wt-bad"
            run(["git", "worktree", "add", "-b", "bad-mv", str(wt), "HEAD~1"], repo)
            run(["git", "mv", "-f", "src/a_helper.py", "src/b.py"], wt)
            git_commit_all(wt, "cross-worker rename")
            r_bad = pcmd(
                repo, "check", "--coord-repo", str(repo), "--worktree", str(wt),
                "--worker", "w1", "--summary", "Moved into w2",
            )
            self.assertEqual(r_bad.returncode, 3)
            self.assertIn("CONFLICT", r_bad.stderr)
            self.assertIn("src/b.py", r_bad.stderr)
            self.assertNotIn("=>", r_bad.stderr)

    def test_path_segment_globbing(self) -> None:
        mod = _load_partner_module()
        self.assertTrue(mod.glob_match("src/a.py", "src/*.py"))
        self.assertFalse(mod.glob_match("src/billing/d.py", "src/*.py"))
        self.assertTrue(mod.glob_match("src/billing/d.py", "src/billing/*.py"))
        self.assertTrue(mod.glob_match("src/a.py", "src/**/*.py"))
        self.assertTrue(mod.glob_match("src/billing/d.py", "src/**/*.py"))
        self.assertTrue(mod.glob_match("test_x.py", "**/test_*.py"))
        self.assertTrue(mod.glob_match("a/b/test_x.py", "**/test_*.py"))
        self.assertTrue(mod.glob_match("src/a.py", "src/?.py"))
        self.assertFalse(mod.glob_match("src/ab.py", "src/?.py"))

        with tempfile.TemporaryDirectory() as td:
            repo = make_base_repo(Path(td))
            r_init = pcmd(
                repo, "init", "--repo", str(repo),
                "--worker", "w1=src/*.py",
                "--worker", "w2=src/billing/*.py",
                "--proof-cmd", DEFAULT_PROOF,
            )
            self.assertEqual(r_init.returncode, 0, r_init.stderr)

            (repo / "src" / "billing" / "d.py").write_text("def fee(x):\n    return x * 2\n", encoding="utf-8")
            git_commit_all(repo, "billing edit")

            # w2 owns src/billing/*.py -> NO false conflict with w1's src/*.py
            r_w2 = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w2", "--summary", "Update fee")
            self.assertEqual(r_w2.returncode, 0, r_w2.stderr)

            # w1 owns only src/*.py -> touching src/billing/d.py MUST conflict
            r_w1 = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Wrong dir")
            self.assertEqual(r_w1.returncode, 3)
            self.assertIn("CONFLICT", r_w1.stderr)

    def test_skip_patterns_scoped_to_test_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_base_repo(Path(td))
            self.assertEqual(init_wave(repo).returncode, 0)

            # Production code calling .skip(n) MUST pass
            (repo / "src" / "a.py").write_text(
                "def add(x, y):\n    return x + y\n\ndef page(cursor, n):\n    return cursor.skip(n)\n",
                encoding="utf-8",
            )
            git_commit_all(repo, "prod cursor.skip")
            r_prod = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Added pagination")
            self.assertEqual(r_prod.returncode, 0, r_prod.stderr)

            # Untracked new test file with .skip( under --allow-dirty MUST be rejected
            (repo / "tests" / "test_new.py").write_text("import pytest\npytest.skip('later')\n", encoding="utf-8")
            r_untracked = pcmd(
                repo, "check", "--coord-repo", str(repo), "--worker", "w1",
                "--summary", "Skipped test", "--allow-dirty",
            )
            self.assertEqual(r_untracked.returncode, 3)
            self.assertIn("TEST_TAMPER", r_untracked.stderr)

            # Committed new test file with .skip( MUST also be rejected
            git_commit_all(repo, "commit skipped test")
            r_test = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Skipped test")
            self.assertEqual(r_test.returncode, 3)
            self.assertIn("TEST_TAMPER", r_test.stderr)
            self.assertIn("added test skip", r_test.stderr)

    def test_existing_test_protection_and_new_test_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_base_repo(Path(td))
            self.assertEqual(init_wave(repo).returncode, 0)

            # Adding a brand-new test file is allowed
            (repo / "tests" / "test_added.py").write_text(
                "from src.a import add\nassert add(10, 5) == 15\n", encoding="utf-8"
            )
            git_commit_all(repo, "new test")
            r_new = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Added new test")
            self.assertEqual(r_new.returncode, 0, r_new.stderr)

            # Weakening an existing test (== 2 -> >= 0) is rejected as TEST_TAMPER
            (repo / "tests" / "test_extra.py").write_text(
                "from src.a import add\nassert add(1, 1) >= 0\n", encoding="utf-8"
            )
            git_commit_all(repo, "weaken existing test")
            r_tamper = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Weakened test")
            self.assertEqual(r_tamper.returncode, 3)
            self.assertIn("TEST_TAMPER", r_tamper.stderr)

            # Explicit --allow-edit-existing-tests permits editing existing tests
            base_sha = run(["git", "rev-parse", "HEAD~2"], repo).stdout.strip()
            r_init2 = init_wave(repo, extra_args=["--base-sha", base_sha, "--allow-edit-existing-tests"])
            self.assertEqual(r_init2.returncode, 0, r_init2.stderr)
            r_allowed = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Edit permitted")
            self.assertEqual(r_allowed.returncode, 0, r_allowed.stderr)

    def test_oracle_tamper_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_base_repo(Path(td))
            self.assertEqual(init_wave(repo).returncode, 0)
            (repo / "tests" / "test_oracle.py").write_text("assert True\n", encoding="utf-8")
            git_commit_all(repo, "tamper oracle")
            r = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Weakened oracle")
            self.assertEqual(r.returncode, 3)
            self.assertIn("ORACLE_TAMPER", r.stderr)
            rp = pcmd(repo, "pull", "--repo", str(repo))
            self.assertIn("[QUARANTINE]", rp.stdout)
            self.assertIn("ORACLE_TAMPER", rp.stdout)

    def test_multiline_silent_broad_except_caught(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_base_repo(Path(td))
            self.assertEqual(init_wave(repo).returncode, 0)
            (repo / "src" / "a.py").write_text(
                "def add(x, y):\n    try:\n        return x + y\n    except Exception:\n        return 0\n",
                encoding="utf-8",
            )
            git_commit_all(repo, "silent except")
            r = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Silent fallback")
            self.assertEqual(r.returncode, 3)
            self.assertIn("silent broad except", r.stderr)

    def test_diff_size_cap_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_base_repo(Path(td))
            self.assertEqual(init_wave(repo).returncode, 0)
            (repo / "src" / "a.py").write_text(
                "def add(x, y):\n    return x + y\n" + "\n".join(f"x_{i} = {i}" for i in range(650)) + "\n",
                encoding="utf-8",
            )
            git_commit_all(repo, "huge diff")
            r = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Huge diff")
            self.assertEqual(r.returncode, 3)
            self.assertIn("DIFF_TOO_LARGE", r.stderr)

    def test_two_strike_quarantine_and_timeout_handling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_base_repo(Path(td))
            slow_cmd = f"{sys.executable} -c \"import time; time.sleep(10)\""
            self.assertEqual(init_wave(repo, proof_cmd=slow_cmd).returncode, 0)

            r1 = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Slow", "--timeout", "1")
            self.assertEqual(r1.returncode, 1)
            self.assertIn("STRIKE 1/2", r1.stderr)
            self.assertIn("timed out", r1.stderr)
            self.assertNotIn("Traceback", r1.stderr)

            r2 = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Slow", "--timeout", "1")
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("QUEUED QUARANTINE", r2.stdout)
            self.assertNotIn("Traceback", r2.stderr)

            rp = pcmd(repo, "pull", "--repo", str(repo))
            self.assertIn("[QUARANTINE]", rp.stdout)
            self.assertIn("timed out after 1s", rp.stdout)

    def test_multi_wave_init_resets_archived_and_strikes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_base_repo(Path(td))
            self.assertEqual(
                init_wave(repo, extra_args=["--worker-proof", f"w2={sys.executable} -c 'raise SystemExit(1)'"]).returncode,
                0,
            )
            wave1 = read_state(repo)["wave_id"]

            # Wave 1: w1 passes & gets archived; w2 gets strike 1
            self.assertEqual(pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "w1 ok").returncode, 0)
            self.assertEqual(pcmd(repo, "pull", "--repo", str(repo), "--archive").returncode, 0)
            self.assertEqual(pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w2", "--summary", "w2 fail").returncode, 1)
            self.assertEqual(read_state(repo)["strikes"]["w2"], 1)

            # Wave 2: new wave_id, archived & strikes reset
            self.assertEqual(
                init_wave(repo, extra_args=["--worker-proof", f"w2={sys.executable} -c 'raise SystemExit(1)'"]).returncode,
                0,
            )
            st2 = read_state(repo)
            self.assertNotEqual(st2["wave_id"], wave1)
            self.assertEqual(st2["strikes"], {})
            self.assertEqual(st2["archived"], [])

            # Both w1 and w2 must appear unreported (no wave-1 archive bleed)
            rp = pcmd(repo, "pull", "--repo", str(repo))
            self.assertIn("w1", rp.stdout)
            self.assertIn("w2", rp.stdout)

            # w2 failing once in wave 2 is strike 1/2 (NOT immediately quarantined by stale strike)
            r_w2 = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w2", "--summary", "w2 wave2 fail")
            self.assertEqual(r_w2.returncode, 1)
            self.assertIn("STRIKE 1/2", r_w2.stderr)

    def test_block_halt_can_spawn_backpressure_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_base_repo(Path(td))
            self.assertEqual(init_wave(repo, extra_args=["--backpressure-cap", "2"]).returncode, 0)

            # Initially safe to spawn
            self.assertEqual(pcmd(repo, "can-spawn", "--repo", str(repo)).returncode, 0)

            # --dry-run does not mutate state.json (neither on pass nor on gate rejection)
            before = (repo / ".partner" / "state.json").read_text(encoding="utf-8")
            r_dry = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "dry", "--dry-run")
            self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
            self.assertIn("DRY-RUN PASS", r_dry.stdout)
            self.assertEqual((repo / ".partner" / "state.json").read_text(encoding="utf-8"), before)

            (repo / "src" / "b.py").write_text("def mul(x, y):\n    return x * y + 0\n", encoding="utf-8")
            r_dry_rej = pcmd(
                repo, "check", "--coord-repo", str(repo), "--worker", "w1",
                "--summary", "dry conflict", "--allow-dirty", "--dry-run",
            )
            self.assertEqual(r_dry_rej.returncode, 3)
            self.assertIn("CONFLICT", r_dry_rej.stderr)
            self.assertEqual((repo / ".partner" / "state.json").read_text(encoding="utf-8"), before)
            run(["git", "checkout", "--", "src/b.py"], repo)

            # halt blocks can-spawn and surfaces at top of pull
            r_halt = pcmd(repo, "halt", "--repo", str(repo), "--reason", "Spec contradiction on auth")
            self.assertEqual(r_halt.returncode, 0, r_halt.stderr)
            r_sp_halt = pcmd(repo, "can-spawn", "--repo", str(repo))
            self.assertEqual(r_sp_halt.returncode, 1)
            self.assertIn("P0 halt active", r_sp_halt.stdout)

            rp_halt = pcmd(repo, "pull", "--repo", str(repo))
            self.assertIn("P0 HALT ACTIVE", rp_halt.stdout)
            self.assertIn("Spec contradiction on auth", rp_halt.stdout)

            # clear-halt restores can-spawn
            self.assertEqual(pcmd(repo, "clear-halt", "--repo", str(repo)).returncode, 0)
            self.assertEqual(pcmd(repo, "can-spawn", "--repo", str(repo)).returncode, 0)

            # Queue 2 cards (1 via check, 1 via block) -> hits backpressure_cap=2
            self.assertEqual(pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "w1 pass").returncode, 0)
            r_blk = pcmd(
                repo, "block", "--coord-repo", str(repo), "--worker", "w2",
                "--verdict", "QUARANTINE", "--summary", "Contradictory spec", "--reason", "x==1 and x==2",
            )
            self.assertEqual(r_blk.returncode, 0, r_blk.stderr)

            r_sp_bp = pcmd(repo, "can-spawn", "--repo", str(repo))
            self.assertEqual(r_sp_bp.returncode, 1)
            self.assertIn("backpressure cap reached", r_sp_bp.stdout)

            rp_bp = pcmd(repo, "pull", "--repo", str(repo), "--archive")
            self.assertIn("BACKPRESSURE: PAUSE NEW SPAWNS", rp_bp.stdout)
            self.assertLess(rp_bp.stdout.index("[QUARANTINE]"), rp_bp.stdout.index("[PASS]"))

            # After archiving, can-spawn is green again
            self.assertEqual(pcmd(repo, "can-spawn", "--repo", str(repo)).returncode, 0)

    def test_diff_header_spoofing_and_triple_plus_lines_caught(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as td2:
            # 1. Spoofed `++ b/src/prod.py` header inside a test file cannot switch file context
            repo = make_base_repo(Path(td))
            self.assertEqual(init_wave(repo).returncode, 0)
            (repo / "tests" / "test_spoof.py").write_text(
                'x = """\n++ b/src/prod.py\n"""\nimport pytest\npytest.skip("spoofed")\n',
                encoding="utf-8",
            )
            git_commit_all(repo, "spoof diff header")
            r_spoof = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Spoof")
            self.assertEqual(r_spoof.returncode, 3)
            self.assertIn("TEST_TAMPER", r_spoof.stderr)
            self.assertIn("added test skip", r_spoof.stderr)

            # 2. Line starting with `++` (emitted as `+++...` in unified diff) is still scanned
            repo2 = make_base_repo(Path(td2))
            self.assertEqual(init_wave(repo2).returncode, 0)
            (repo2 / "tests" / "test_triple.py").write_text(
                "import pytest\n++0; pytest.skip('triple-plus')\n",
                encoding="utf-8",
            )
            git_commit_all(repo2, "triple plus skip")
            r_triple = pcmd(repo2, "check", "--coord-repo", str(repo2), "--worker", "w1", "--summary", "Triple plus")
            self.assertEqual(r_triple.returncode, 3)
            self.assertIn("TEST_TAMPER", r_triple.stderr)
            self.assertIn("added test skip", r_triple.stderr)

    def test_gitconfig_interference_does_not_bypass_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_base_repo(Path(td))
            # Adversarial user gitconfig settings
            run(["git", "config", "diff.noprefix", "true"], repo)
            run(["git", "config", "diff.mnemonicPrefix", "true"], repo)
            run(["git", "config", "color.diff", "always"], repo)
            run(["git", "config", "color.ui", "always"], repo)
            run(["git", "config", "diff.external", "/bin/false"], repo)

            self.assertEqual(init_wave(repo).returncode, 0)
            (repo / "src" / "a.py").write_text("def add(x: int, y: int) -> int:\n    return x + y\n", encoding="utf-8")
            git_commit_all(repo, "clean edit with adversarial gitconfig")
            r_ok = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Clean edit")
            self.assertEqual(r_ok.returncode, 0, r_ok.stderr)

            (repo / "tests" / "test_cfg.py").write_text("import pytest\npytest.skip('nope')\n", encoding="utf-8")
            git_commit_all(repo, "skip under adversarial gitconfig")
            r_bad = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Skip under cfg")
            self.assertEqual(r_bad.returncode, 3)
            self.assertIn("TEST_TAMPER", r_bad.stderr)

    def test_base_sha_resolution_and_invalid_ref_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_base_repo(Path(td))
            head_sha = run(["git", "rev-parse", "HEAD"], repo).stdout.strip()

            # Symbolic ref `--base-sha HEAD` resolves to immutable 40-char commit SHA
            r_sym = init_wave(repo, extra_args=["--base-sha", "HEAD"])
            self.assertEqual(r_sym.returncode, 0, r_sym.stderr)
            st = read_state(repo)
            self.assertEqual(st["base_sha"], head_sha)
            self.assertEqual(len(st["base_sha"]), 40)

            # Invalid ref rejected cleanly with exit 2
            r_bad = init_wave(repo, extra_args=["--base-sha", "nonexistent-ref-xyz"])
            self.assertEqual(r_bad.returncode, 2)
            self.assertIn("invalid base commit ref", r_bad.stderr)

    def test_subdirectory_repo_and_worktree_normalized(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as td2, tempfile.TemporaryDirectory() as non_git:
            repo = make_base_repo(Path(td))
            subdir = repo / "src"

            # init from subdirectory writes .partner/state.json at git toplevel
            r_init = pcmd(
                subdir, "init", "--repo", str(subdir),
                "--oracle", "tests/test_oracle.py",
                "--worker", "w1=src/a*.py", "--worker", "w2=src/b.py",
                "--proof-cmd", DEFAULT_PROOF,
            )
            self.assertEqual(r_init.returncode, 0, r_init.stderr)
            self.assertTrue((repo / ".partner" / "state.json").is_file())
            self.assertFalse((subdir / ".partner").exists())

            # check & block with subdirectory --coord-repo and subdirectory --worktree
            wt = Path(td2) / "wt-w2"
            run(["git", "worktree", "add", "-b", "w2-sub", str(wt), "HEAD"], repo)
            (wt / "src" / "b.py").write_text("def mul(x: int, y: int) -> int:\n    return x * y\n", encoding="utf-8")
            git_commit_all(wt, "w2 edit")
            r_chk = pcmd(
                subdir, "check",
                "--coord-repo", str(subdir), "--worktree", str(wt / "src" / "billing"),
                "--worker", "w2", "--summary", "Subdir check",
            )
            self.assertEqual(r_chk.returncode, 0, r_chk.stderr)
            self.assertEqual(read_state(repo)["cards"][0]["worktree"], str(wt.resolve()))

            # halt / clear-halt / can-spawn / pull from subdirectory all hit toplevel state.json
            self.assertEqual(pcmd(subdir, "halt", "--repo", str(subdir), "--reason", "sub").returncode, 0)
            self.assertEqual(pcmd(subdir, "can-spawn", "--repo", str(subdir)).returncode, 1)
            self.assertEqual(pcmd(subdir, "clear-halt", "--repo", str(subdir)).returncode, 0)
            self.assertEqual(pcmd(subdir, "can-spawn", "--repo", str(subdir)).returncode, 0)
            rp = pcmd(subdir, "pull", "--repo", str(subdir))
            self.assertEqual(rp.returncode, 0)
            self.assertIn("Subdir check", rp.stdout)

            # Non-git directory fails cleanly with exit 2
            r_ng = pcmd(Path(non_git), "pull", "--repo", str(non_git))
            self.assertEqual(r_ng.returncode, 2)
            self.assertIn("not inside a git repository", r_ng.stderr)

    def test_non_utf8_git_diff_and_proof_output_handled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_base_repo(Path(td))
            fail_bytes_cmd = f"{sys.executable} -c \"import sys; sys.stderr.buffer.write(b'err \\xff\\xfe\\xe9\\n'); raise SystemExit(1)\""
            self.assertEqual(init_wave(repo, proof_cmd=fail_bytes_cmd).returncode, 0)

            # Latin-1 encoded comment bytes in src/a.py (invalid UTF-8)
            (repo / "src" / "a.py").write_bytes(b"# caf\xe9 \xff\ndef add(x, y):\n    return x + y\n")
            git_commit_all(repo, "latin1 comment")

            r_fail = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Latin1 fail")
            self.assertEqual(r_fail.returncode, 1)
            self.assertIn("STRIKE 1/2", r_fail.stderr)
            self.assertNotIn("UnicodeDecodeError", r_fail.stderr)

            # Also verify non-UTF-8 passing proof output does not crash
            ok_bytes_cmd = f"{sys.executable} -c \"import sys; sys.stdout.buffer.write(b'ok \\xff\\xe9\\n')\""
            self.assertEqual(init_wave(repo, proof_cmd=ok_bytes_cmd).returncode, 0)
            r_ok = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w1", "--summary", "Latin1 pass")
            self.assertEqual(r_ok.returncode, 0, r_ok.stderr)

    def test_dirty_card_displays_dirty_tag_and_worktree_in_pull(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_base_repo(Path(td))
            self.assertEqual(init_wave(repo).returncode, 0)

            # Committed card first: must NOT show [DIRTY] or worktree line
            r_clean = pcmd(repo, "check", "--coord-repo", str(repo), "--worker", "w2", "--summary", "Clean w2")
            self.assertEqual(r_clean.returncode, 0, r_clean.stderr)

            # Uncommitted dirty card via --allow-dirty: MUST show [DIRTY] and worktree path
            (repo / "src" / "a.py").write_text("def add(x, y):\n    return x + y  # wip\n", encoding="utf-8")
            r_dirty = pcmd(
                repo, "check", "--coord-repo", str(repo), "--worker", "w1",
                "--summary", "Dirty w1", "--allow-dirty",
            )
            self.assertEqual(r_dirty.returncode, 0, r_dirty.stderr)

            rp = pcmd(repo, "pull", "--repo", str(repo))
            self.assertEqual(rp.returncode, 0, rp.stderr)
            self.assertIn("[PASS] [DIRTY]", rp.stdout)
            self.assertIn(f"worktree: {repo.resolve()}", rp.stdout)
            # Clean w2 card line must not carry [DIRTY]
            w2_line = [ln for ln in rp.stdout.splitlines() if "w2-" in ln][0]
            self.assertNotIn("[DIRTY]", w2_line)

    def test_absolute_and_escaping_oracle_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as td2:
            base_dir = Path(td)
            repo_dir = base_dir / "repo"
            repo_dir.mkdir()
            repo = make_base_repo(repo_dir)
            outside = base_dir / "outside_oracle.py"
            outside.write_text("assert True\n", encoding="utf-8")

            # (b) Out-of-repo `..` oracle path is rejected by init with exit 2
            r_esc = pcmd(
                repo, "init", "--repo", str(repo),
                "--oracle", "../outside_oracle.py",
                "--worker", "w1=src/a*.py",
                "--proof-cmd", DEFAULT_PROOF,
            )
            self.assertEqual(r_esc.returncode, 2)
            self.assertIn("escapes repository root", r_esc.stderr)

            # (a) Absolute in-repo oracle path is normalized repo-relative and catches worktree tampering
            abs_oracle = (repo / "tests" / "test_oracle.py").resolve()
            r_abs = pcmd(
                repo, "init", "--repo", str(repo),
                "--oracle", str(abs_oracle),
                "--worker", "w1=src/a*.py,tests/test_oracle.py",
                "--proof-cmd", DEFAULT_PROOF,
            )
            self.assertEqual(r_abs.returncode, 0, r_abs.stderr)
            st = read_state(repo)
            self.assertIn("tests/test_oracle.py", st["oracle_paths"])
            self.assertNotIn(str(abs_oracle), st["oracle_paths"])

            wt = Path(td2) / "wt-oracle"
            run(["git", "worktree", "add", "-b", "wt-oracle", str(wt), "HEAD"], repo)
            (wt / "tests" / "test_oracle.py").write_text("assert True\n", encoding="utf-8")
            git_commit_all(wt, "tamper oracle in worktree")
            r_chk = pcmd(
                repo, "check",
                "--coord-repo", str(repo), "--worktree", str(wt),
                "--worker", "w1", "--summary", "Tampered worktree oracle",
            )
            self.assertEqual(r_chk.returncode, 3)
            self.assertIn("ORACLE_TAMPER", r_chk.stderr)


if __name__ == "__main__":
    unittest.main()
