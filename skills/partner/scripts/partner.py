#!/usr/bin/env python3
"""Deterministic coordinator gate & pull inbox for Partner Mode (.partner/state.json).

Stdlib-only Python 3. Single atomic coordinator state keyed by wave_id:
  init | check | block | halt | clear-halt | can-spawn | pull
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover
    msvcrt = None  # type: ignore[assignment]

PRIORITY = {"FORK": 0, "QUARANTINE": 1, "PASS": 2}
TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs"}
TEST_NAME_RE = re.compile(r"([._](test|spec))\.[a-z0-9]+$", re.IGNORECASE)
TEST_JVM_RE = re.compile(r"(Test|Tests|Spec)\.(java|kt|cs|scala|swift)$")
SKIP_PATTERNS = [
    (re.compile(r"(@pytest\.mark\.skip|pytest\.skip\(|@unittest\.skip|\.skip\()"), "added test skip"),
    (re.compile(r"(@pytest\.mark\.xfail|pytest\.xfail\(|\bxfail\b)"), "added xfail"),
]


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def norm_rel(path: str) -> str:
    p = path.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_git(repo: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        [
            "git",
            "-c", "core.quotepath=false",
            "-c", "color.diff=never",
            "-c", "color.ui=never",
            "-C", str(repo),
            *args,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout if proc.returncode == 0 else ""


def resolve_repo_root(raw_path: str) -> Path | None:
    p = Path(raw_path).resolve()
    if not p.exists():
        print(f"ERROR: path does not exist: {raw_path}", file=sys.stderr)
        return None
    target = p if p.is_dir() else p.parent
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(target), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        print(f"ERROR: not inside a git repository: {raw_path}", file=sys.stderr)
        return None
    return Path(proc.stdout.strip()).resolve()


def resolve_commit(repo: Path, ref: str) -> str | None:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(repo), "rev-parse", "--verify", f"{ref}^{{commit}}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        print(f"ERROR: invalid base commit ref '{ref}': {proc.stderr.strip()}", file=sys.stderr)
        return None
    return proc.stdout.strip()


def _is_ignored_path(rel: str) -> bool:
    rel = norm_rel(rel)
    if not rel:
        return True
    parts = Path(rel).parts
    return parts[0] == ".partner" or "__pycache__" in parts or ".pytest_cache" in parts or rel.endswith(".pyc")


def _is_test_file(rel: str) -> bool:
    p = Path(norm_rel(rel))
    low = p.name.lower()
    return (
        any(part.lower() in TEST_DIRS for part in p.parts[:-1])
        or low.startswith(("test_", "spec_"))
        or low == "conftest.py"
        or bool(TEST_NAME_RE.search(low))
        or bool(TEST_JVM_RE.search(p.name))
    )


def glob_match(path: str, pattern: str) -> bool:
    """Path-segment-aware glob: `*` -> `[^/]*`, `?` -> `[^/]`, `**` crosses `/`."""
    path, pat = norm_rel(path), norm_rel(pattern)
    out, i, n = [r"\A"], 0, len(pat)
    while i < n:
        if pat[i : i + 3] == "**/":
            out.append("(?:.*/)?")
            i += 3
        elif pat[i : i + 2] == "**":
            out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        elif pat[i] == "[":
            j = i + 1 + (1 if i + 1 < n and pat[i + 1] in "!^" else 0)
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                j += 1
            if j < n:
                cls = pat[i + 1 : j]
                out.append(f"(?!/)[{'^' + cls[1:] if cls.startswith('!') else cls}]")
                i = j + 1
            else:
                out.append(r"\[")
                i += 1
        else:
            out.append(re.escape(pat[i]))
            i += 1
    return re.match("".join(out) + r"\Z", path) is not None


@contextlib.contextmanager
def state_lock(repo: Path) -> Iterator[None]:
    pdir = repo / ".partner"
    pdir.mkdir(parents=True, exist_ok=True)
    with (pdir / ".lock").open("a+b") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        elif msvcrt is not None:  # pragma: no cover
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            elif msvcrt is not None:  # pragma: no cover
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


def state_path(repo: Path) -> Path:
    return repo / ".partner" / "state.json"


def require_state(repo: Path) -> dict | None:
    sp = state_path(repo)
    if not sp.is_file():
        print(f"ERROR: missing {sp}; run `partner.py init` first.", file=sys.stderr)
        return None
    return json.loads(sp.read_text(encoding="utf-8"))


def save_state(repo: Path, state: dict) -> Path:
    sp = state_path(repo)
    sp.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(sp.parent), prefix=".state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, sp)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return sp


def _is_broad_exception(exc: ast.expr | None) -> bool:
    if exc is None:
        return True
    if isinstance(exc, ast.Name):
        return exc.id in {"Exception", "BaseException"}
    return isinstance(exc, ast.Tuple) and any(_is_broad_exception(e) for e in exc.elts)


def _is_trivial_fallback(stmts: list[ast.stmt]) -> bool:
    for st in stmts:
        if isinstance(st, ast.Pass):
            continue
        if isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant) and st.value.value is Ellipsis:
            continue
        if isinstance(st, ast.Return):
            v = st.value
            if v is None or (isinstance(v, ast.Constant) and v.value in (None, 0, False, True, "")):
                continue
            if isinstance(v, (ast.List, ast.Dict, ast.Tuple)) and not (v.keys if isinstance(v, ast.Dict) else v.elts):
                continue
        return False
    return True


def _count_silent_excepts(src: str) -> int:
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return 0
    return sum(
        1 for n in ast.walk(tree)
        if isinstance(n, ast.ExceptHandler) and _is_broad_exception(n.type) and _is_trivial_fallback(n.body)
    )


def find_dirty_files(repo: Path) -> list[str]:
    tokens = run_git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all").split("\0")
    dirty: list[str] = []
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if not entry:
            continue
        status, path = entry[:2], entry[3:]
        if status[0] in "RC" or status[1] in "RC":
            orig = tokens[i] if i < len(tokens) else ""
            i += 1
            if orig and not _is_ignored_path(orig):
                dirty.append(orig)
        if path and not _is_ignored_path(path):
            dirty.append(path)
    return dirty


def count_diff_stats(repo: Path, base_sha: str, allow_dirty: bool) -> tuple[list[str], list[str], int, int, int]:
    diff_args = [
        "diff", "--numstat", "--no-renames", "--no-color", "--no-ext-diff", "-z", base_sha,
    ] + ([] if allow_dirty else ["HEAD"])
    files: list[str] = []
    ins = dels = max_file = 0
    for rec in run_git(repo, *diff_args).split("\0"):
        if not rec:
            continue
        parts = rec.split("\t", 2)
        if len(parts) < 3:
            continue
        rel = norm_rel(parts[2])
        if _is_ignored_path(rel):
            continue
        a = int(parts[0]) if parts[0].isdigit() else 0
        d = int(parts[1]) if parts[1].isdigit() else 0
        files.append(rel)
        ins += a
        dels += d
        max_file = max(max_file, a + d)

    untracked: list[str] = []
    if allow_dirty:
        for uf in run_git(repo, "ls-files", "--others", "--exclude-standard", "-z").split("\0"):
            rel = norm_rel(uf)
            if not rel or _is_ignored_path(rel) or rel in files:
                continue
            files.append(rel)
            untracked.append(rel)
            try:
                loc = len((repo / rel).read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError:
                loc = 0
            ins += loc
            max_file = max(max_file, loc)
    return files, untracked, ins, dels, max_file


def check_paths_disjoint(worker: str, changed: list[str], workers_cfg: dict[str, dict]) -> list[str]:
    issues: list[str] = []
    allowed = workers_cfg[worker]["globs"]
    for f in changed:
        if not any(glob_match(f, g) for g in allowed):
            issues.append(f"CONFLICT: {f} is outside {worker}'s allowed globs {allowed}")
    for other, cfg in workers_cfg.items():
        if other == worker:
            continue
        for f in changed:
            if any(glob_match(f, g) for g in cfg["globs"]):
                issues.append(f"CONFLICT: {f} overlaps active worker '{other}' globs {cfg['globs']}")
    return issues


def scan_anti_cheat(
    worktree: Path, base_sha: str, changed: list[str], untracked: list[str], allow_dirty: bool
) -> list[str]:
    findings: list[str] = []
    untracked_set = set(untracked)

    for rel in changed:
        if not _is_test_file(rel):
            continue
        if rel in untracked_set:
            try:
                added_lines = (worktree / rel).read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                added_lines = []
        else:
            diff_args = [
                "diff", "--no-renames", "--no-color", "--no-ext-diff", "-U0", base_sha,
            ] + ([] if allow_dirty else ["HEAD"]) + ["--", rel]
            diff_out = run_git(worktree, *diff_args)
            added_lines = []
            in_hunk = False
            for line in diff_out.splitlines():
                if line.startswith("@@ "):
                    in_hunk = True
                    continue
                if in_hunk and line.startswith("+"):
                    added_lines.append(line[1:])
        for added in added_lines:
            for rx, label in SKIP_PATTERNS:
                if rx.search(added):
                    findings.append(f"TEST_TAMPER: {rel}: {label} ({added.strip()[:80]})")

    for rel in changed:
        if not rel.endswith(".py"):
            continue
        cur_p = worktree / rel
        cur_src = cur_p.read_text(encoding="utf-8", errors="replace") if cur_p.is_file() else ""
        base_src = run_git(worktree, "show", f"{base_sha}:{rel}", check=False)
        delta = _count_silent_excepts(cur_src) - _count_silent_excepts(base_src)
        if delta > 0:
            findings.append(f"ANTI_CHEAT: {rel}: added silent broad except fallback (+{delta})")
    return findings


def make_card(
    wave_id: str, worker: str, commit_sha: str, worktree: Path, verdict: str,
    diff_stat: str, proof_line: str, summary: str,
    *, dirty: bool = False, oracle_hashes: list[str] | None = None,
    blockers: list[str] | None = None, default_taken: str = "",
) -> dict:
    return {
        "id": f"{worker}-{(commit_sha or '0000000')[:7]}",
        "wave_id": wave_id,
        "created_at": utc_now(),
        "worker": worker,
        "worktree": str(worktree),
        "commit_sha": commit_sha,
        "dirty": dirty,
        "verdict": verdict,
        "diff_stat": diff_stat,
        "proof_cmd": proof_line,
        "oracle_hashes": oracle_hashes or [],
        "summary": summary,
        "blockers": blockers or [],
        "default_taken": default_taken,
    }


def cmd_init(args: argparse.Namespace) -> int:
    root = resolve_repo_root(args.repo)
    if root is None:
        return 2
    base_sha = resolve_commit(root, args.base_sha or "HEAD")
    if base_sha is None:
        return 2

    oracles: dict[str, str] = {}
    for raw_oracle in args.oracle:
        p = (root / raw_oracle).resolve()
        try:
            rel = norm_rel(str(p.relative_to(root)))
        except ValueError:
            print(f"ERROR: oracle path escapes repository root: {raw_oracle}", file=sys.stderr)
            return 2
        if not p.is_file():
            print(f"ERROR: oracle file not found: {rel}", file=sys.stderr)
            return 2
        oracles[rel] = sha256_file(p)

    workers: dict[str, dict] = {}
    for spec in args.worker:
        if "=" not in spec:
            print(f"ERROR: --worker must be name=glob1,glob2 (got {spec})", file=sys.stderr)
            return 2
        wname, raw_globs = spec.split("=", 1)
        wname = wname.strip()
        globs = [norm_rel(g.strip()) for g in raw_globs.split(",") if g.strip()]
        if not wname or not globs:
            print(f"ERROR: --worker requires non-empty name and globs (got {spec})", file=sys.stderr)
            return 2
        workers[wname] = {"globs": globs, "proof_cmd": args.proof_cmd.strip()}

    for spec in args.worker_proof:
        if "=" not in spec:
            print(f"ERROR: --worker-proof must be name=cmd (got {spec})", file=sys.stderr)
            return 2
        wname, pcmd = spec.split("=", 1)
        wname = wname.strip()
        if wname not in workers:
            print(f"ERROR: --worker-proof references unregistered worker '{wname}'", file=sys.stderr)
            return 2
        workers[wname]["proof_cmd"] = pcmd.strip()

    if not args.allow_no_proof:
        missing = [w for w, cfg in workers.items() if not cfg["proof_cmd"]]
        if missing or (not workers and not args.proof_cmd.strip()):
            who = f" ({', '.join(missing)})" if missing else ""
            print(f"ERROR: missing pinned proof_cmd{who}; pass --proof-cmd / --worker-proof or --allow-no-proof", file=sys.stderr)
            return 2

    wave_id = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}"
    state = {
        "wave_id": wave_id, "base_sha": base_sha,
        "max_files": args.max_files, "max_loc": args.max_loc,
        "backpressure_cap": args.backpressure_cap,
        "protect_existing_tests": not args.allow_edit_existing_tests,
        "oracle_paths": oracles, "workers": workers,
        "p0_halt": None, "strikes": {}, "cards": [], "archived": [],
    }
    with state_lock(root):
        sp = save_state(root, state)
    print(f"Initialized {sp} (wave={wave_id}, base={base_sha[:8]}, oracles={len(oracles)}, workers={len(workers)})")
    return 0


def cmd_block(args: argparse.Namespace) -> int:
    coord = resolve_repo_root(args.coord_repo)
    wt = resolve_repo_root(args.worktree or args.coord_repo)
    if coord is None or wt is None:
        return 2
    with state_lock(coord):
        state = require_state(coord)
        if state is None:
            return 2
        if args.worker not in state["workers"]:
            print(f"ERROR: unregistered worker '{args.worker}'", file=sys.stderr)
            return 2
        sha = run_git(wt, "rev-parse", "HEAD", check=False).strip() or "0000000"
        card = make_card(
            state["wave_id"], args.worker, sha, wt, args.verdict,
            "0f +0/-0 (blocked)", "skipped -> blocked", args.summary,
            blockers=[f"P1 | {args.reason}"], default_taken=args.default_taken,
        )
        state["cards"].append(card)
        save_state(coord, state)
    print(f"QUEUED {args.verdict}: {card['id']} (wave={state['wave_id']})")
    return 0


def run_proof_cmd(cmd: str, cwd: Path, timeout: int) -> tuple[int, str]:
    proc = subprocess.Popen(
        cmd,
        shell=True,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=(os.name != "nt"),
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if hasattr(os, "killpg") and os.name != "nt":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:  # pragma: no cover
            proc.kill()
        proc.communicate()
        return 124, f"timed out after {timeout}s"
    if proc.returncode != 0:
        tail = " | ".join((stderr or stdout).strip().splitlines()[-4:])[:240]
        return proc.returncode, tail
    return 0, ""


def cmd_check(args: argparse.Namespace) -> int:
    coord = resolve_repo_root(args.coord_repo)
    wt = resolve_repo_root(args.worktree or args.coord_repo)
    if coord is None or wt is None:
        return 2
    state = require_state(coord)
    if state is None:
        return 2
    if args.worker not in state["workers"]:
        print(f"ERROR: unregistered worker '{args.worker}'", file=sys.stderr)
        return 2

    if not args.allow_dirty:
        dirty = find_dirty_files(wt)
        if dirty:
            sample = ", ".join(dirty[:5]) + (f" (+{len(dirty) - 5} more)" if len(dirty) > 5 else "")
            print(f"ERROR: worktree has uncommitted or untracked changes ({sample}); commit first or pass --allow-dirty", file=sys.stderr)
            return 2

    wave_id, base_sha = state["wave_id"], state["base_sha"]
    max_files, max_loc = state["max_files"], state["max_loc"]
    proof_cmd = state["workers"][args.worker]["proof_cmd"]
    commit_sha = run_git(wt, "rev-parse", "HEAD").strip()

    changed, untracked, ins, dels, max_file = count_diff_stats(wt, base_sha, args.allow_dirty)
    diff_stat = f"{len(changed)}f +{ins}/-{dels} (max_file:{max_file})"

    blockers = check_paths_disjoint(args.worker, changed, state["workers"])

    oracle_paths: dict[str, str] = state["oracle_paths"]
    oracle_hashes: list[str] = []
    for rel, expected in oracle_paths.items():
        op = wt / rel
        if not op.is_file():
            blockers.append(f"ORACLE_TAMPER: missing oracle file {rel}")
        else:
            actual = sha256_file(op)
            oracle_hashes.append(f"{rel}:{actual[:10]}")
            if actual != expected:
                blockers.append(f"ORACLE_TAMPER: {rel} sha256 changed ({expected[:10]} -> {actual[:10]})")

    if state["protect_existing_tests"]:
        base_files = {norm_rel(p) for p in run_git(wt, "ls-tree", "-r", "--name-only", "-z", base_sha).split("\0") if p}
        for rel in changed:
            if rel not in oracle_paths and _is_test_file(rel) and rel in base_files:
                blockers.append(f"TEST_TAMPER: modified or deleted existing test file {rel}")

    blockers.extend(scan_anti_cheat(wt, base_sha, changed, untracked, args.allow_dirty))

    if len(changed) > max_files or (ins + dels) > max_loc:
        blockers.append(f"DIFF_TOO_LARGE: {len(changed)} files / {ins + dels} LOC exceeds limit ({max_files} files / {max_loc} LOC)")

    if blockers:
        card = make_card(
            wave_id, args.worker, commit_sha, wt, "QUARANTINE", diff_stat, "blocked-by-gate -> exit 3",
            f"GATE REJECTED: {args.summary}", dirty=args.allow_dirty, oracle_hashes=oracle_hashes, blockers=blockers,
        )
        if not args.dry_run:
            with state_lock(coord):
                live = require_state(coord)
                if live and live["wave_id"] == wave_id:
                    live["cards"].append(card)
                    save_state(coord, live)
        for b in blockers:
            print(f"REJECTED: {b}", file=sys.stderr)
        return 3

    proof_exit, proof_tail = run_proof_cmd(proof_cmd, wt, args.timeout) if proof_cmd else (0, "")

    proof_line = f"{proof_cmd or 'none'} -> exit {proof_exit}"
    if proof_exit != 0:
        if args.dry_run:
            strikes = state["strikes"].get(args.worker, 0) + 1
            if strikes >= 2:
                print(f"DRY-RUN QUARANTINE: {args.worker}-{commit_sha[:7]} (strike {strikes}/2: {proof_tail})")
                return 0
            print(f"STRIKE 1/2 for {args.worker} (exit {proof_exit}) — fix locally before queueing: {proof_tail}", file=sys.stderr)
            return 1
        with state_lock(coord):
            live = require_state(coord)
            if live is None or live["wave_id"] != wave_id:
                print("ERROR: wave state changed during proof execution", file=sys.stderr)
                return 2
            strikes = live["strikes"].get(args.worker, 0) + 1
            live["strikes"][args.worker] = strikes
            if strikes >= 2:
                card = make_card(
                    wave_id, args.worker, commit_sha, wt, "QUARANTINE", diff_stat, proof_line, args.summary,
                    dirty=args.allow_dirty, oracle_hashes=oracle_hashes,
                    blockers=[f"P1 | strike {strikes}/2 | proof_cmd exited {proof_exit}: {proof_tail}"],
                    default_taken=args.default_taken,
                )
                live["cards"].append(card)
                save_state(coord, live)
                print(f"QUEUED QUARANTINE: {card['id']} (wave={wave_id})")
                return 0
            save_state(coord, live)
        print(f"STRIKE 1/2 for {args.worker} (exit {proof_exit}) — fix locally before queueing: {proof_tail}", file=sys.stderr)
        return 1

    verdict = "FORK" if args.fork else "PASS"
    card = make_card(
        wave_id, args.worker, commit_sha, wt, verdict, diff_stat, proof_line, args.summary,
        dirty=args.allow_dirty, oracle_hashes=oracle_hashes, default_taken=args.default_taken,
    )
    if args.dry_run:
        print(f"DRY-RUN {verdict}: {card['id']} | {diff_stat} | {proof_line}")
        return 0
    with state_lock(coord):
        live = require_state(coord)
        if live is None or live["wave_id"] != wave_id:
            print("ERROR: wave state changed during proof execution", file=sys.stderr)
            return 2
        live["strikes"].pop(args.worker, None)
        live["cards"].append(card)
        save_state(coord, live)
    print(f"QUEUED {verdict}: {card['id']} (wave={wave_id})")
    return 0


def cmd_halt(args: argparse.Namespace) -> int:
    root = resolve_repo_root(args.repo)
    if root is None:
        return 2
    with state_lock(root):
        state = require_state(root)
        if state is None:
            return 2
        state["p0_halt"] = {"reason": args.reason, "set_at": utc_now()}
        save_state(root, state)
    print(f"P0 HALT SET: {args.reason}")
    return 0


def cmd_clear_halt(args: argparse.Namespace) -> int:
    root = resolve_repo_root(args.repo)
    if root is None:
        return 2
    with state_lock(root):
        state = require_state(root)
        if state is None:
            return 2
        state["p0_halt"] = None
        save_state(root, state)
    print("P0 HALT CLEARED")
    return 0


def cmd_can_spawn(args: argparse.Namespace) -> int:
    root = resolve_repo_root(args.repo)
    if root is None:
        return 2
    state = require_state(root)
    if state is None:
        return 2
    if state.get("p0_halt"):
        print(f"BLOCKED: P0 halt active ({state['p0_halt']['reason']})")
        return 1
    unpulled, cap = len(state["cards"]), state["backpressure_cap"]
    if unpulled >= cap:
        print(f"BLOCKED: backpressure cap reached ({unpulled}/{cap} unpulled cards)")
        return 1
    print(f"OK: safe to spawn ({unpulled}/{cap} unpulled cards)")
    return 0


def cmd_pull(args: argparse.Namespace) -> int:
    root = resolve_repo_root(args.repo)
    if root is None:
        return 2
    with state_lock(root):
        state = require_state(root)
        if state is None:
            return 2
        wave_id, halt, cards = state["wave_id"], state.get("p0_halt"), state["cards"]
        if halt:
            print(f"!!! P0 HALT ACTIVE !!!\nreason: {halt['reason']} (since {halt['set_at']})\n" + "-" * 50)
        seen = {c["worker"] for c in (*cards, *state["archived"]) if c.get("wave_id") == wave_id}
        missing = [w for w in state["workers"] if w not in seen]

        if not cards:
            tail = "P0 halt active — do not spawn." if halt else "Safe to fan out new oracle-backed slices."
            print(f"Inbox empty (0 unpulled bundles, wave={wave_id}). {tail}")
            if missing:
                print(f"Unreported workers (wave={wave_id}): {', '.join(missing)}")
            return 0

        indexed = sorted(enumerate(cards), key=lambda p: (PRIORITY.get(p[1]["verdict"], 9), p[0]))
        unpulled_pass = sum(1 for c in cards if c["verdict"] == "PASS")
        bp = " [BACKPRESSURE: PAUSE NEW SPAWNS]" if len(cards) >= state["backpressure_cap"] else ""
        print(f"Partner Inbox (wave={wave_id}): {len(cards)} unpulled ({unpulled_pass} PASS){bp}")

        shown = indexed[: args.limit]
        for rank, (_, card) in enumerate(shown, 1):
            dirty_tag = " [DIRTY]" if card.get("dirty") else ""
            print(f"{rank}. [{card['verdict']}]{dirty_tag} {card['id']} | {card['diff_stat']} | {card['proof_cmd']}")
            if card.get("dirty"):
                print(f"   worktree: {card['worktree']}")
            print(f"   summary: {card['summary']}")
            if card.get("blockers"):
                print(f"   blockers: {'; '.join(card['blockers'])}")
            if card.get("default_taken"):
                print(f"   default_taken: {card['default_taken']}")

        if len(cards) > args.limit:
            print(f"... +{len(cards) - args.limit} more unpulled card(s)")
        if missing:
            print(f"Unreported workers (wave={wave_id}): {', '.join(missing)}")

        if args.archive:
            shown_idx = {idx for idx, _ in shown}
            state["archived"].extend(card for _, card in shown)
            state["cards"] = [c for idx, c in enumerate(cards) if idx not in shown_idx]
            save_state(root, state)
            print(f"Archived {len(shown)} card(s)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Partner Mode coordinator gate and pull inbox.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="Initialize .partner/state.json for a new wave")
    p.add_argument("--repo", default=".")
    p.add_argument("--base-sha", default=None)
    p.add_argument("--oracle", action="append", default=[])
    p.add_argument("--worker", action="append", default=[])
    p.add_argument("--proof-cmd", default="")
    p.add_argument("--worker-proof", action="append", default=[])
    p.add_argument("--allow-no-proof", action="store_true")
    p.add_argument("--max-files", type=int, default=15)
    p.add_argument("--max-loc", type=int, default=600)
    p.add_argument("--backpressure-cap", type=int, default=3)
    p.add_argument("--allow-edit-existing-tests", action="store_true")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("check", help="Gate a worker worktree against pinned invariants")
    p.add_argument("--coord-repo", default=".")
    p.add_argument("--worktree", default=None)
    p.add_argument("--worker", required=True)
    p.add_argument("--summary", required=True)
    p.add_argument("--fork", action="store_true")
    p.add_argument("--default-taken", default="")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--allow-dirty", action="store_true")
    p.add_argument("--timeout", type=int, default=120)
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("block", help="Queue an explicit QUARANTINE/FORK card")
    p.add_argument("--coord-repo", default=".")
    p.add_argument("--worktree", default=None)
    p.add_argument("--worker", required=True)
    p.add_argument("--verdict", choices=["QUARANTINE", "FORK"], default="QUARANTINE")
    p.add_argument("--summary", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--default-taken", default="")
    p.set_defaults(func=cmd_block)

    p = sub.add_parser("halt", help="Set an active P0 halt")
    p.add_argument("--repo", default=".")
    p.add_argument("--reason", required=True)
    p.set_defaults(func=cmd_halt)

    p = sub.add_parser("clear-halt", help="Clear any active P0 halt")
    p.add_argument("--repo", default=".")
    p.set_defaults(func=cmd_clear_halt)

    p = sub.add_parser("can-spawn", help="Exit 0 iff no P0 halt and below backpressure cap")
    p.add_argument("--repo", default=".")
    p.set_defaults(func=cmd_can_spawn)

    p = sub.add_parser("pull", help="Print VOI-ranked digest and optionally archive")
    p.add_argument("--repo", default=".")
    p.add_argument("--limit", type=int, default=5)
    p.add_argument("--archive", action="store_true")
    p.set_defaults(func=cmd_pull)

    return parser


def main() -> int:
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
