#!/usr/bin/env python3
"""Deterministic pre-inbox gate for Partner Mode (.partner/inbox/).

Stdlib-only Python 3. Enforces before any background worker can queue a result:
  1. Disjoint path globs vs .partner/manifest.json
  2. SHA-256 immutability of human-owned oracle_paths + AST-based anti-cheat scan
     (catches multiline silent `except Exception: return 0`, skip/xfail, and net
     deleted assertions without false-positiving on strengthened tests)
  3. Deterministic proof_cmd execution + 2-strike quarantine (.partner/strikes/)
  4. Diff-size ceiling (>15 files or >600 changed LOC unless overridden)
  5. Atomic per-worker card drop to .partner/inbox/<ts>-<worker>-<verdict>.md
     (including QUARANTINE visibility on gate rejections so no worker vanishes)
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

SKIP_PATTERNS = [
    (re.compile(r"^\+.*(@pytest\.mark\.skip|pytest\.skip\(|@unittest\.skip|\.skip\()"), "added test skip"),
    (re.compile(r"^\+.*(@pytest\.mark\.xfail|pytest\.xfail\()"), "added xfail"),
]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def run_git(repo: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout if proc.returncode == 0 else ""


def atomic_write(dest: Path, content: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=".tmp-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, dest)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _is_broad_exception(exc_node: ast.expr | None) -> bool:
    if exc_node is None:
        return True
    if isinstance(exc_node, ast.Name) and exc_node.id in {"Exception", "BaseException"}:
        return True
    if isinstance(exc_node, ast.Tuple):
        return any(_is_broad_exception(e) for e in exc_node.elts)
    return False


def _is_trivial_fallback_body(stmts: list[ast.stmt]) -> bool:
    if not stmts:
        return True
    for st in stmts:
        if isinstance(st, ast.Pass):
            continue
        if isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant) and st.value.value is Ellipsis:
            continue
        if isinstance(st, ast.Return):
            v = st.value
            if v is None:
                continue
            if isinstance(v, ast.Constant) and v.value in (None, 0, False, True, ""):
                continue
            if isinstance(v, (ast.List, ast.Dict, ast.Tuple)) and len(v.elts if not isinstance(v, ast.Dict) else v.keys) == 0:
                continue
        return False
    return True


def _analyze_python_source(src: str) -> tuple[int, int]:
    """Return (silent_broad_except_count, assertion_count) via stdlib AST."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return 0, 0
    silent_excepts = 0
    asserts = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            if _is_broad_exception(node.type) and _is_trivial_fallback_body(node.body):
                silent_excepts += 1
        elif isinstance(node, ast.Assert):
            asserts += 1
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Attribute) and (fn.attr.startswith("assert") or fn.attr == "raises"):
                asserts += 1
    return silent_excepts, asserts


def _is_test_file(rel: str) -> bool:
    p = Path(rel)
    return (
        p.name.startswith("test_")
        or p.name.endswith("_test.py")
        or "tests" in p.parts
    )


def scan_anti_cheat(worktree: Path, base_sha: str, changed_files: list[str], diff_text: str) -> list[str]:
    findings: list[str] = []

    # 1. Diff-hunk skip/xfail check (language-agnostic)
    cur_file = ""
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            cur_file = line[6:]
            continue
        if line.startswith("---") or line.startswith("+++"):
            continue
        for regex, label in SKIP_PATTERNS:
            if regex.search(line):
                findings.append(f"{cur_file}: {label} ({line.strip()[:80]})")

    # 2. Python AST checks: multiline silent broad except + net deleted assertions in test files
    for rel in changed_files:
        if not rel.endswith(".py"):
            continue
        cur_path = worktree / rel
        cur_src = cur_path.read_text(encoding="utf-8", errors="ignore") if cur_path.is_file() else ""
        base_src = run_git(worktree, "show", f"{base_sha}:{rel}", check=False)

        base_silent, base_asserts = _analyze_python_source(base_src)
        cur_silent, cur_asserts = _analyze_python_source(cur_src)

        if cur_silent > base_silent:
            findings.append(f"{rel}: added silent broad except fallback (+{cur_silent - base_silent})")
        if _is_test_file(rel) and cur_asserts < base_asserts:
            findings.append(f"{rel}: net deleted assertions ({base_asserts} -> {cur_asserts})")

    return findings


def count_diff_stats(repo: Path, base_sha: str) -> tuple[list[str], int, int, int]:
    numstat = run_git(repo, "diff", "--numstat", base_sha).strip()
    files: list[str] = []
    ins = dels = max_file = 0
    for row in numstat.splitlines():
        parts = row.split("\t")
        if len(parts) < 3:
            continue
        a = int(parts[0]) if parts[0].isdigit() else 0
        d = int(parts[1]) if parts[1].isdigit() else 0
        files.append(parts[2])
        ins += a
        dels += d
        max_file = max(max_file, a + d)

    untracked = run_git(repo, "ls-files", "--others", "--exclude-standard").strip().splitlines()
    for uf in untracked:
        parts = Path(uf).parts
        if (
            not uf
            or uf.startswith(".partner/")
            or "__pycache__" in parts
            or ".pytest_cache" in parts
            or uf.endswith(".pyc")
        ):
            continue
        if uf not in files:
            files.append(uf)
            try:
                loc = len((repo / uf).read_text(encoding="utf-8", errors="ignore").splitlines())
            except OSError:
                loc = 0
            ins += loc
            max_file = max(max_file, loc)
    return files, ins, dels, max_file


def check_paths_disjoint(worker: str, changed: list[str], workers_map: dict[str, list[str]]) -> list[str]:
    issues: list[str] = []
    allowed = workers_map.get(worker)
    if allowed:
        for f in changed:
            if not any(fnmatch.fnmatch(f, g) for g in allowed):
                issues.append(f"CONFLICT: {f} is outside {worker}'s allowed globs {allowed}")
    for other, other_globs in workers_map.items():
        if other == worker:
            continue
        for f in changed:
            if any(fnmatch.fnmatch(f, g) for g in other_globs):
                issues.append(f"CONFLICT: {f} overlaps active worker '{other}' globs {other_globs}")
    return issues


def write_inbox_card(
    pdir: Path,
    worker: str,
    short_sha: str,
    worktree: Path,
    verdict: str,
    diff_stat: str,
    proof_line: str,
    oracle_hashes: list[str],
    summary: str,
    blockers: list[str],
    default_taken: str,
) -> Path:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    card_path = pdir / "inbox" / f"{ts}-{worker}-{verdict}.md"
    blocker_str = "; ".join(blockers) if blockers else "none"
    card = "\n".join([
        "---",
        f"id: {worker}-{short_sha}",
        f"worker: {worker}",
        f"worktree: {worktree}",
        f"verdict: {verdict}",
        f'diff_stat: "{diff_stat}"',
        f'proof_cmd: "{proof_line}"',
        f'oracle_hash: "{", ".join(oracle_hashes) or "none"}"',
        "---",
        f"summary: {summary}",
        f"blockers: {blocker_str}",
        f"default_taken: {default_taken or 'none'}",
        "",
    ])
    atomic_write(card_path, card)
    return card_path


def cmd_init(args: argparse.Namespace) -> int:
    root = Path(args.repo).resolve()
    pdir = root / ".partner"
    (pdir / "inbox").mkdir(parents=True, exist_ok=True)
    (pdir / "archive").mkdir(parents=True, exist_ok=True)
    (pdir / "strikes").mkdir(parents=True, exist_ok=True)

    base_sha = args.base_sha or run_git(root, "rev-parse", "HEAD").strip()
    oracles = {}
    for rel in args.oracle:
        p = root / rel
        if not p.is_file():
            print(f"ERROR: oracle file not found: {rel}", file=sys.stderr)
            return 2
        oracles[rel] = sha256_file(p)

    workers = {}
    for spec in args.worker:
        if "=" not in spec:
            print(f"ERROR: --worker must be name=glob1,glob2 (got {spec})", file=sys.stderr)
            return 2
        wname, globs = spec.split("=", 1)
        workers[wname.strip()] = [g.strip() for g in globs.split(",") if g.strip()]

    manifest = {
        "base_sha": base_sha,
        "max_files": args.max_files,
        "max_loc": args.max_loc,
        "oracle_paths": oracles,
        "workers": workers,
    }
    (pdir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Initialized {pdir / 'manifest.json'} (base={base_sha[:8]}, oracles={len(oracles)}, workers={len(workers)})")
    return 0


def cmd_block(args: argparse.Namespace) -> int:
    """Drop an explicit QUARANTINE/FORK card when a worker stops early (e.g. contradictory spec)."""
    coord_root = Path(args.coord_repo).resolve()
    worktree = Path(args.worktree or args.coord_repo).resolve()
    pdir = coord_root / ".partner"
    short_sha = run_git(worktree, "rev-parse", "--short", "HEAD", check=False).strip() or "0000000"
    card_path = write_inbox_card(
        pdir=pdir,
        worker=args.worker,
        short_sha=short_sha,
        worktree=worktree,
        verdict=args.verdict,
        diff_stat="0f +0/-0 (blocked)",
        proof_line="skipped -> blocked",
        oracle_hashes=[],
        summary=args.summary,
        blockers=[f"P1 | {args.reason}"],
        default_taken=args.default_taken,
    )
    print(f"QUEUED {args.verdict}: {card_path}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    coord_root = Path(args.coord_repo).resolve()
    worktree = Path(args.worktree or args.coord_repo).resolve()
    pdir = coord_root / ".partner"
    manifest_path = pdir / "manifest.json"
    if not manifest_path.is_file():
        print(f"ERROR: missing {manifest_path}; run `partner_gate.py init` first.", file=sys.stderr)
        return 2

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    base_sha = manifest["base_sha"]
    max_files = args.max_files if args.max_files is not None else manifest.get("max_files", 15)
    max_loc = args.max_loc if args.max_loc is not None else manifest.get("max_loc", 600)

    changed_files, ins, dels, max_file_loc = count_diff_stats(worktree, base_sha)
    diff_text = run_git(worktree, "diff", "-U0", base_sha)
    short_sha = run_git(worktree, "rev-parse", "--short", "HEAD").strip()
    diff_stat = f"{len(changed_files)}f +{ins}/-{dels} (max_file:{max_file_loc})"

    blockers: list[str] = []
    verdict = args.verdict_override or "PASS"

    # 1. Disjoint path check
    blockers.extend(check_paths_disjoint(args.worker, changed_files, manifest.get("workers", {})))

    # 2. Oracle immutability + AST anti-cheat
    oracle_hashes_out: list[str] = []
    for rel, expected_hash in manifest.get("oracle_paths", {}).items():
        op = worktree / rel
        if not op.is_file():
            blockers.append(f"ORACLE_TAMPER: missing oracle file {rel}")
        else:
            actual = sha256_file(op)
            oracle_hashes_out.append(f"{rel}:{actual[:10]}")
            if actual != expected_hash:
                blockers.append(f"ORACLE_TAMPER: {rel} sha256 changed ({expected_hash[:10]} -> {actual[:10]})")

    for wf in scan_anti_cheat(worktree, base_sha, changed_files, diff_text):
        blockers.append(f"ORACLE_TAMPER: {wf}")

    # 3. Diff-size ceiling
    if not args.allow_large_diff:
        if len(changed_files) > max_files or (ins + dels) > max_loc:
            blockers.append(
                f"DIFF_TOO_LARGE: {len(changed_files)} files / {ins + dels} LOC exceeds limit ({max_files} files / {max_loc} LOC)"
            )

    # Hard gate violations: reject with exit 3 AND drop a QUARANTINE card so the human sees it on pull!
    if any(b.startswith(("ORACLE_TAMPER", "CONFLICT", "DIFF_TOO_LARGE")) for b in blockers):
        write_inbox_card(
            pdir=pdir,
            worker=args.worker,
            short_sha=short_sha,
            worktree=worktree,
            verdict="QUARANTINE",
            diff_stat=diff_stat,
            proof_line="blocked-by-gate -> exit 3",
            oracle_hashes=oracle_hashes_out,
            summary=f"GATE REJECTED: {args.summary}",
            blockers=blockers,
            default_taken="",
        )
        for b in blockers:
            print(f"REJECTED: {b}", file=sys.stderr)
        return 3

    # 4. Deterministic proof command + 2-strike quarantine
    proof_exit = 0
    strike_file = pdir / "strikes" / f"{args.worker}.json"
    strikes = json.loads(strike_file.read_text(encoding="utf-8")).get("count", 0) if strike_file.is_file() else 0

    if args.proof_cmd:
        proc = subprocess.run(
            args.proof_cmd,
            shell=True,
            cwd=str(worktree),
            capture_output=True,
            text=True,
            timeout=args.timeout,
        )
        proof_exit = proc.returncode
        if proof_exit != 0:
            strikes += 1
            strike_file.parent.mkdir(parents=True, exist_ok=True)
            strike_file.write_text(json.dumps({"worker": args.worker, "count": strikes}) + "\n", encoding="utf-8")
            combined = (proc.stderr or proc.stdout).strip().splitlines()
            proof_tail = " | ".join(combined[-4:])[:240]
            if strikes >= 2:
                verdict = "QUARANTINE"
                blockers.append(f"P1 | strike {strikes}/2 | proof_cmd exited {proof_exit}: {proof_tail}")
            else:
                print(f"STRIKE 1/2 for {args.worker} (exit {proof_exit}) — fix locally before queueing: {proof_tail}", file=sys.stderr)
                return 1
        elif strike_file.is_file():
            strike_file.unlink()

    proof_line = f"{args.proof_cmd or 'none'} -> exit {proof_exit}"
    card_path = write_inbox_card(
        pdir=pdir,
        worker=args.worker,
        short_sha=short_sha,
        worktree=worktree,
        verdict=verdict,
        diff_stat=diff_stat,
        proof_line=proof_line,
        oracle_hashes=oracle_hashes_out,
        summary=args.summary,
        blockers=blockers,
        default_taken=args.default_taken,
    )
    print(f"QUEUED {verdict}: {card_path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Partner Mode deterministic pre-inbox gate.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize .partner/manifest.json")
    p_init.add_argument("--repo", default=".")
    p_init.add_argument("--base-sha", default=None)
    p_init.add_argument("--oracle", action="append", default=[], help="Immutable oracle/test file path (repeatable)")
    p_init.add_argument("--worker", action="append", default=[], help="Worker glob mapping name=glob1,glob2 (repeatable)")
    p_init.add_argument("--max-files", type=int, default=15)
    p_init.add_argument("--max-loc", type=int, default=600)
    p_init.set_defaults(func=cmd_init)

    p_blk = sub.add_parser("block", help="Drop an explicit QUARANTINE/FORK card when a worker stops early")
    p_blk.add_argument("--coord-repo", default=".")
    p_blk.add_argument("--worktree", default=None)
    p_blk.add_argument("--worker", required=True)
    p_blk.add_argument("--verdict", choices=["QUARANTINE", "FORK"], default="QUARANTINE")
    p_blk.add_argument("--summary", required=True)
    p_blk.add_argument("--reason", required=True)
    p_blk.add_argument("--default-taken", default="")
    p_blk.set_defaults(func=cmd_block)

    p_chk = sub.add_parser("check", help="Gate a worker worktree and atomically drop an inbox card")
    p_chk.add_argument("--coord-repo", default=".")
    p_chk.add_argument("--worktree", default=None)
    p_chk.add_argument("--worker", required=True)
    p_chk.add_argument("--proof-cmd", default="")
    p_chk.add_argument("--summary", required=True)
    p_chk.add_argument("--verdict-override", choices=["PASS", "FORK", "QUARANTINE"], default=None)
    p_chk.add_argument("--default-taken", default="")
    p_chk.add_argument("--max-files", type=int, default=None)
    p_chk.add_argument("--max-loc", type=int, default=None)
    p_chk.add_argument("--allow-large-diff", action="store_true")
    p_chk.add_argument("--timeout", type=int, default=120)
    p_chk.set_defaults(func=cmd_check)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
