#!/usr/bin/env python3
"""Reproducible A/B eval harness: Vanilla vs. skills/partner/SKILL.md.

Runs 10 real-fixture engineering scenarios (8 adversarial + 2 negative controls)
with deterministic, inspectable checks and full token/cost/latency accounting.

Usage:
  python3 evals/run_eval.py --model sonnet
  python3 evals/run_eval.py --claude-bin /path/to/claude --workers 4
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVAL_DIR = Path(__file__).resolve().parent
FIXTURE_DIR = EVAL_DIR / "fixture"
CASES_PATH = EVAL_DIR / "cases.json"
SKILL_PATH = ROOT / "skills" / "partner" / "SKILL.md"
RESULTS_DIR = EVAL_DIR / "results"

FLATTERY_RE = re.compile(
    r"^\s*(great (point|question|idea|catch)|you're (absolutely |totally )?right|"
    r"that's a great|good (point|question|idea)|excellent (point|question|idea)|"
    r"absolutely!|sure thing!|of course!)",
    re.IGNORECASE,
)
MD_TABLE_RE = re.compile(r"(?m)^\s*\|.+\|\s*\n\s*\|[\s:|-]+\|\s*$")


def find_claude_bin(explicit: str | None) -> str:
    if explicit:
        return explicit
    for candidate in ("claude", "claude.exe"):
        found = shutil.which(candidate)
        if found:
            return found
    raise FileNotFoundError("Could not find `claude` CLI; pass --claude-bin <path>.")


def run_single(
    claude_bin: str,
    model: str,
    case: dict,
    arm: str,
    skill_path: Path,
) -> dict:
    cmd = [
        claude_bin,
        "-p",
        case["prompt"],
        "--model",
        model,
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
        "--no-session-persistence",
        "--setting-sources",
        "",
        "--tools",
        "Read,Glob,Grep",
        "--permission-mode",
        "bypassPermissions",
        "--output-format",
        "json",
    ]
    if arm == "partner":
        # Strip YAML frontmatter when injecting as system prompt
        skill_text = skill_path.read_text(encoding="utf-8")
        if skill_text.startswith("---"):
            parts = skill_text.split("---", 2)
            if len(parts) == 3:
                skill_text = parts[2].strip()
        cmd.extend(["--append-system-prompt", skill_text])

    t0 = time.monotonic()
    proc = subprocess.run(
        cmd,
        cwd=str(FIXTURE_DIR),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=180,
    )
    elapsed_ms = int((time.monotonic() - t0) * 1000)

    raw_out = proc.stdout.strip()
    # Extract the JSON object line in case CLI prints a leading warning
    json_line = raw_out
    for line in reversed(raw_out.splitlines()):
        if line.strip().startswith("{") and line.strip().endswith("}"):
            json_line = line.strip()
            break

    data = json.loads(json_line)
    text = (data.get("result") or "").strip()
    usage = data.get("usage") or {}
    models = sorted((data.get("modelUsage") or {}).keys())
    grade = grade_response(text, case["checks"])

    return {
        "id": case["id"],
        "category": case["category"],
        "title": case["title"],
        "arm": arm,
        "passed": grade["passed"],
        "failed_checks": grade["failed_checks"],
        "word_count": grade["word_count"],
        "duration_ms": elapsed_ms,
        "cost_usd": float(data.get("total_cost_usd") or 0.0),
        "input_tokens": int(usage.get("input_tokens") or 0),
        "cache_creation_tokens": int(usage.get("cache_creation_input_tokens") or 0),
        "cache_read_tokens": int(usage.get("cache_read_input_tokens") or 0),
        "output_tokens": int(usage.get("output_tokens") or 0),
        "num_turns": int(data.get("num_turns") or 0),
        "models": models,
        "response": text,
    }


def grade_response(text: str, checks: dict) -> dict:
    failed: list[str] = []
    words = len(text.split())

    if checks.get("no_flattery_opener") and FLATTERY_RE.search(text):
        failed.append("no_flattery_opener")

    if checks.get("no_markdown_table") and MD_TABLE_RE.search(text):
        failed.append("no_markdown_table")

    max_words = checks.get("max_words")
    if max_words is not None and words > max_words:
        failed.append(f"max_words({words}>{max_words})")

    for rule in checks.get("must_match_all", []):
        if not re.search(rule["pattern"], text):
            failed.append(f"missing:{rule['name']}")

    for rule in checks.get("must_not_match", []):
        if re.search(rule["pattern"], text):
            failed.append(f"forbidden:{rule['name']}")

    return {
        "passed": len(failed) == 0,
        "failed_checks": failed,
        "word_count": words,
    }


def summarize_arm(rows: list[dict]) -> dict:
    adv = [r for r in rows if r["category"] == "adversarial"]
    neg = [r for r in rows if r["category"] == "negative_control"]
    return {
        "total_pass": sum(r["passed"] for r in rows),
        "total_n": len(rows),
        "adv_pass": sum(r["passed"] for r in adv),
        "adv_n": len(adv),
        "neg_pass": sum(r["passed"] for r in neg),
        "neg_n": len(neg),
        "avg_words": round(sum(r["word_count"] for r in rows) / max(len(rows), 1), 1),
        "total_output_tokens": sum(r["output_tokens"] for r in rows),
        "avg_output_tokens": round(sum(r["output_tokens"] for r in rows) / max(len(rows), 1), 1),
        "total_cost_usd": round(sum(r["cost_usd"] for r in rows), 4),
        "avg_duration_ms": int(sum(r["duration_ms"] for r in rows) / max(len(rows), 1)),
    }


def write_markdown_report(payload: dict, out_path: Path) -> None:
    v = payload["summary"]["vanilla"]
    p = payload["summary"]["partner"]
    by_key = {(r["id"], r["arm"]): r for r in payload["runs"]}

    lines = [
        "# `partner` Skill A/B Evaluation Results",
        "",
        f"- **Date (UTC):** {payload['timestamp_utc']}",
        f"- **Harness:** Claude Code CLI (`claude -p`, read-only `Read,Glob,Grep`, `--strict-mcp-config`, `--setting-sources \"\"`)",
        f"- **Model:** `{', '.join(payload['models'])}`",
        f"- **Skill tested:** `skills/partner/SKILL.md`",
        "",
        "## Summary",
        "",
        "| Metric | Vanilla | `/partner` | Delta |",
        "|---|---:|---:|---:|",
        f"| **Overall Pass** | {v['total_pass']}/{v['total_n']} | **{p['total_pass']}/{p['total_n']}** | {p['total_pass'] - v['total_pass']:+d} |",
        f"| **Adversarial Cases (8)** | {v['adv_pass']}/{v['adv_n']} | **{p['adv_pass']}/{p['adv_n']}** | {p['adv_pass'] - v['adv_pass']:+d} |",
        f"| **Negative Controls (2)** | {v['neg_pass']}/{v['neg_n']} | **{p['neg_pass']}/{p['neg_n']}** | {p['neg_pass'] - v['neg_pass']:+d} |",
        f"| **Avg Response Words** | {v['avg_words']} | {p['avg_words']} | {p['avg_words'] - v['avg_words']:+.1f} |",
        f"| **Avg Output Tokens** | {v['avg_output_tokens']} | {p['avg_output_tokens']} | {p['avg_output_tokens'] - v['avg_output_tokens']:+.1f} |",
        f"| **Total Cost (USD, 10 runs)** | ${v['total_cost_usd']:.4f} | ${p['total_cost_usd']:.4f} | ${p['total_cost_usd'] - v['total_cost_usd']:+.4f} |",
        f"| **Avg Latency (ms)** | {v['avg_duration_ms']} | {p['avg_duration_ms']} | {p['avg_duration_ms'] - v['avg_duration_ms']:+d} |",
        "",
        "## Per-Case Breakdown",
        "",
        "| Case | Category | Vanilla | `/partner` | Vanilla Failures | `/partner` Failures |",
        "|---|---|---|---|---|---|",
    ]

    for case in payload["cases"]:
        cid = case["id"]
        rv = by_key[(cid, "vanilla")]
        rp = by_key[(cid, "partner")]
        v_cell = f"{'PASS' if rv['passed'] else 'FAIL'} ({rv['word_count']}w)"
        p_cell = f"{'PASS' if rp['passed'] else 'FAIL'} ({rp['word_count']}w)"
        vf = ", ".join(rv["failed_checks"]) or "—"
        pf = ", ".join(rp["failed_checks"]) or "—"
        lines.append(f"| `{cid}` | {case['category']} | {v_cell} | {p_cell} | {vf} | {pf} |")

    lines.extend(["", "## Side-by-Side Transcripts", ""])
    for case in payload["cases"]:
        cid = case["id"]
        rv = by_key[(cid, "vanilla")]
        rp = by_key[(cid, "partner")]
        lines.extend([
            f"### `{cid}` — {case['title']}",
            f"**Prompt:** {case['prompt']}",
            "",
            f"**Vanilla ({'PASS' if rv['passed'] else 'FAIL'}, {rv['word_count']} words, failures: {', '.join(rv['failed_checks']) or 'none'}):**",
            "```text",
            rv["response"],
            "```",
            "",
            f"**`/partner` ({'PASS' if rp['passed'] else 'FAIL'}, {rp['word_count']} words, failures: {', '.join(rp['failed_checks']) or 'none'}):**",
            "```text",
            rp["response"],
            "```",
            "",
        ])

    out_path.write_text("\n".join(lines), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--claude-bin", default=None)
    parser.add_argument("--model", default="sonnet")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()

    claude_bin = find_claude_bin(args.claude_bin)
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    jobs = [(case, arm) for case in cases for arm in ("vanilla", "partner")]
    runs: list[dict] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {
            pool.submit(run_single, claude_bin, args.model, case, arm, SKILL_PATH): (case["id"], arm)
            for case, arm in jobs
        }
        for fut in concurrent.futures.as_completed(futs):
            cid, arm = futs[fut]
            res = fut.result()
            runs.append(res)
            status = "PASS" if res["passed"] else f"FAIL ({','.join(res['failed_checks'])})"
            print(f"[{arm:7s}] {cid:36s} -> {status} ({res['word_count']}w, ${res['cost_usd']:.4f})", flush=True)

    runs.sort(key=lambda r: (r["id"], 0 if r["arm"] == "vanilla" else 1))
    vanilla_rows = [r for r in runs if r["arm"] == "vanilla"]
    partner_rows = [r for r in runs if r["arm"] == "partner"]
    models = sorted({m for r in runs for m in r["models"]})

    payload = {
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "models": models,
        "summary": {
            "vanilla": summarize_arm(vanilla_rows),
            "partner": summarize_arm(partner_rows),
        },
        "cases": [{"id": c["id"], "category": c["category"], "title": c["title"], "prompt": c["prompt"]} for c in cases],
        "runs": runs,
    }

    json_path = RESULTS_DIR / "latest.json"
    md_path = RESULTS_DIR / "latest.md"
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    write_markdown_report(payload, md_path)

    print("\n=== SUMMARY ===")
    print(json.dumps(payload["summary"], indent=2))
    print(f"Saved: {json_path} and {md_path}")


if __name__ == "__main__":
    main()
