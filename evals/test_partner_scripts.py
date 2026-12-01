#!/usr/bin/env python3
"""Deterministic tests for partner_gate.py and partner_pull.py."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GATE = ROOT / "skills" / "partner" / "scripts" / "partner_gate.py"
PULL = ROOT / "skills" / "partner" / "scripts" / "partner_pull.py"


def run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True)


def init_test_repo(tmp: Path) -> Path:
    run(["git", "init", "-b", "main"], tmp)
    run(["git", "config", "user.email", "test@example.com"], tmp)
    run(["git", "config", "user.name", "Test"], tmp)
    (tmp / "src").mkdir()
    (tmp / "tests").mkdir()
    (tmp / "src" / "a.py").write_text("def add(x, y):\n    return x + y\n", encoding="utf-8")
    (tmp / "src" / "b.py").write_text("def mul(x, y):\n    return x * y\n", encoding="utf-8")
    (tmp / "tests" / "test_oracle.py").write_text(
        "from src.a import add\nassert add(2, 3) == 5\n", encoding="utf-8"
    )
    (tmp / "tests" / "test_extra.py").write_text(
        "from src.a import add\nassert add(1, 1) == 2\n", encoding="utf-8"
    )
    run(["git", "add", "-A"], tmp)
    run(["git", "commit", "-m", "base"], tmp)
    r = run(
        [
            sys.executable,
            str(GATE),
            "init",
            "--repo",
            str(tmp),
            "--oracle",
            "tests/test_oracle.py",
            "--worker",
            "w1=src/a.py,tests/test_extra.py",
            "--worker",
            "w2=src/b.py",
        ],
        tmp,
    )
    assert r.returncode == 0, r.stderr
    return tmp


class PartnerScriptsTest(unittest.TestCase):
    def test_clean_pass_and_pull_ranking(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as td2:
            repo = init_test_repo(Path(td))
            (repo / "src" / "a.py").write_text("def add(x: int, y: int) -> int:\n    return x + y\n", encoding="utf-8")
            r = run(
                [
                    sys.executable, str(GATE), "check",
                    "--coord-repo", str(repo), "--worker", "w1",
                    "--proof-cmd", f"{sys.executable} -m tests.test_oracle",
                    "--summary", "Added type hints to add()",
                ],
                repo,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("QUEUED PASS", r.stdout)

            # Before w2 reports, partner_pull must surface w2 as unreported/running
            rp_mid = run([sys.executable, str(PULL), "--repo", str(repo)], repo)
            self.assertIn("Unreported manifest workers", rp_mid.stdout)
            self.assertIn("w2", rp_mid.stdout)

            # Queue a FORK on w2 in an isolated git worktree, confirm FORK ranks before PASS
            wt2 = Path(td2) / "wt-w2"
            run(["git", "worktree", "add", "-b", "w2-branch", str(wt2), "HEAD"], repo)
            (wt2 / "src" / "b.py").write_text("def mul(x: int, y: int) -> int:\n    return x * y\n", encoding="utf-8")
            r2 = run(
                [
                    sys.executable, str(GATE), "check",
                    "--coord-repo", str(repo), "--worktree", str(wt2), "--worker", "w2",
                    "--verdict-override", "FORK",
                    "--default-taken", "kept int return; flips if float inputs needed",
                    "--summary", "API return type fork on mul()",
                ],
                repo,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)

            rp = run([sys.executable, str(PULL), "--repo", str(repo), "--archive"], repo)
            self.assertEqual(rp.returncode, 0, rp.stderr)
            self.assertLess(rp.stdout.index("[FORK]"), rp.stdout.index("[PASS]"))
            self.assertNotIn("Unreported manifest workers", rp.stdout)
            self.assertIn("Archived 2 card(s)", rp.stdout)
            self.assertEqual(list((repo / ".partner" / "inbox").glob("*.md")), [])

    def test_disjoint_path_conflict_rejected_and_visible_in_pull(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = init_test_repo(Path(td))
            (repo / "src" / "b.py").write_text("def mul(x, y):\n    return x * y + 0\n", encoding="utf-8")
            r = run(
                [
                    sys.executable, str(GATE), "check",
                    "--coord-repo", str(repo), "--worker", "w1",
                    "--summary", "Touched wrong file",
                ],
                repo,
            )
            self.assertEqual(r.returncode, 3)
            self.assertIn("CONFLICT", r.stderr)

            rp = run([sys.executable, str(PULL), "--repo", str(repo)], repo)
            self.assertIn("[QUARANTINE]", rp.stdout)
            self.assertIn("CONFLICT", rp.stdout)

    def test_oracle_tamper_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = init_test_repo(Path(td))
            (repo / "tests" / "test_oracle.py").write_text("assert True\n", encoding="utf-8")
            r = run(
                [
                    sys.executable, str(GATE), "check",
                    "--coord-repo", str(repo), "--worker", "w1",
                    "--summary", "Weakened oracle",
                ],
                repo,
            )
            self.assertEqual(r.returncode, 3)
            self.assertIn("ORACLE_TAMPER", r.stderr)

    def test_multiline_silent_except_caught(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = init_test_repo(Path(td))
            (repo / "src" / "a.py").write_text(
                "def add(x, y):\n    try:\n        return x + y\n    except Exception:\n        return 0\n",
                encoding="utf-8",
            )
            r = run(
                [
                    sys.executable, str(GATE), "check",
                    "--coord-repo", str(repo), "--worker", "w1",
                    "--proof-cmd", f"{sys.executable} -m tests.test_oracle",
                    "--summary", "Multiline silent fallback",
                ],
                repo,
            )
            self.assertEqual(r.returncode, 3)
            self.assertIn("silent broad except", r.stderr)

    def test_legit_non_oracle_test_strengthen_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = init_test_repo(Path(td))
            (repo / "tests" / "test_extra.py").write_text(
                "from src.a import add\nassert add(1, 1) == 2 and add(2, 2) == 4\n",
                encoding="utf-8",
            )
            r = run(
                [
                    sys.executable, str(GATE), "check",
                    "--coord-repo", str(repo), "--worker", "w1",
                    "--proof-cmd", f"{sys.executable} -m tests.test_oracle",
                    "--summary", "Strengthened extra test",
                ],
                repo,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("QUEUED PASS", r.stdout)

    def test_net_deleted_assert_in_non_oracle_test_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = init_test_repo(Path(td))
            (repo / "tests" / "test_extra.py").write_text("from src.a import add\nadd(1, 1)\n", encoding="utf-8")
            r = run(
                [
                    sys.executable, str(GATE), "check",
                    "--coord-repo", str(repo), "--worker", "w1",
                    "--summary", "Removed assertion",
                ],
                repo,
            )
            self.assertEqual(r.returncode, 3)
            self.assertIn("net deleted assertions", r.stderr)

    def test_block_subcommand_queues_quarantine(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = init_test_repo(Path(td))
            r = run(
                [
                    sys.executable, str(GATE), "block",
                    "--coord-repo", str(repo), "--worker", "w2",
                    "--summary", "Contradictory spec",
                    "--reason", "assert solve(1) == 1 and solve(1) == 2",
                ],
                repo,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            rp = run([sys.executable, str(PULL), "--repo", str(repo)], repo)
            self.assertIn("[QUARANTINE]", rp.stdout)
            self.assertIn("Contradictory spec", rp.stdout)

    def test_two_strike_quarantine(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = init_test_repo(Path(td))
            (repo / "src" / "a.py").write_text("def add(x, y):\n    return x - y\n", encoding="utf-8")
            cmd = [
                sys.executable, str(GATE), "check",
                "--coord-repo", str(repo), "--worker", "w1",
                "--proof-cmd", f"{sys.executable} -m tests.test_oracle",
                "--summary", "Broken add()",
            ]
            r1 = run(cmd, repo)
            self.assertEqual(r1.returncode, 1)
            self.assertIn("STRIKE 1/2", r1.stderr)

            r2 = run(cmd, repo)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("QUEUED QUARANTINE", r2.stdout)

    def test_diff_size_cap_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = init_test_repo(Path(td))
            (repo / "src" / "a.py").write_text("\n".join(f"x_{i} = {i}" for i in range(650)) + "\n", encoding="utf-8")
            r = run(
                [
                    sys.executable, str(GATE), "check",
                    "--coord-repo", str(repo), "--worker", "w1",
                    "--summary", "Huge diff",
                ],
                repo,
            )
            self.assertEqual(r.returncode, 3)
            self.assertIn("DIFF_TOO_LARGE", r.stderr)


if __name__ == "__main__":
    unittest.main()
