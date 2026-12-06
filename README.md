# partner-skill

`partner-skill` is a small workflow skill (`SKILL.md`) paired with one zero-dependency Python script (`partner.py`). It exists so you can stay focused on one engineering problem with your coding agent while independent, test-backed tasks run in separate git worktrees without interrupting you every few minutes.

## Install

```bash
npx skills add cheese-cakee/partner-skill
```

<details>
<summary>Manual install paths by tool</summary>

| Tool | Project path | Global path |
|---|---|---|
| Universal (`Codex`, `OpenCode`, `Cursor`, `Gemini CLI`, `OpenClaw`, `Antigravity`) | `.agents/skills/partner/SKILL.md` | `~/.agents/skills/partner/SKILL.md` |
| Claude Code | `.claude/skills/partner/SKILL.md` | `~/.claude/skills/partner/SKILL.md` |
| Nous Research Hermes (`hermes-agent`) | - | `~/.hermes/skills/partner/SKILL.md` |
| Pi (`pi-coding-agent` / `pi-mono`) | `.pi/skills/partner/SKILL.md` | `~/.pi/agent/skills/partner/SKILL.md` |
| DeepSeek Harness (`dsh`) | - | `~/.agents/skills/partner/SKILL.md` |
| Google Antigravity (CLI / IDE) | `.agents/skills/partner/SKILL.md` | `~/.gemini/config/skills/partner/` (CLI), `~/.gemini/antigravity/skills/partner/` (IDE) |

</details>

## How it works

The rules live in [`skills/partner/SKILL.md`](skills/partner/SKILL.md) (56 lines). Once you turn it on with `/partner`, the agent stays in partner mode for the rest of the session until you type `"autopilot"`.

- It reads the actual files, logs, and tests on disk before agreeing with or pushing back on an idea, and skips filler openers.
- It only interrupts you right away for three things (P0 stops): irreversible or destructive actions, meaningful compute or budget limits, or code and test results on disk that contradict the plan. Everything else gets queued until you ask to `"pull"` or `"sync"`.
- Before fanning out parallel workers, you prove and merge one thin end-to-end slice on `main` so shared interfaces do not drift. After that, independent slices with disjoint files and a fixed test command can run in parallel worktrees, pausing new spawns if a P0 halt is active or 3 or more unpulled results are waiting.
- If two fix attempts fail on the same bug, it stops patching instead of retrying blindly, shares the raw diff and error output, and finds the root cause with you first.

## The gate script (`partner.py`)

[`skills/partner/scripts/partner.py`](skills/partner/scripts/partner.py) is a single stdlib-only Python 3 script that keeps run state in `.partner/state.json`. At `init` time, the coordinator pins the proof commands, oracle file hashes, disjoint worker file globs, and diff size limits.

When a worker finishes, `check` verifies that the worktree is cleanly committed (unless `--allow-dirty` is passed), checks that edited paths stay inside the worker's globs, rejects modified pinned oracles or edits to existing tests, scans for added test skips and new silent broad `except` fallbacks in Python files, enforces the diff limit, and runs the pinned proof command with 2-strike quarantine on failure. You can also queue explicit blocks (`block`), set or clear a P0 stop (`halt`, `clear-halt`), check spawn backpressure (`can-spawn`), and review queued results in priority order (`FORK`, then `QUARANTINE`, then `PASS`) with `pull`.

```bash
# Pin oracle files, disjoint worker globs, and the proof command in .partner/state.json
python3 skills/partner/scripts/partner.py init \
  --oracle tests/test_billing.py \
  --worker w1=src/billing.py --worker w2=src/router.py \
  --proof-cmd "pytest -q"

# Gate a committed worker worktree and queue its result
python3 skills/partner/scripts/partner.py check \
  --coord-repo . --worktree ../wt-w1 --worker w1 \
  --summary "Fixed discount boundary"

# Check spawn backpressure, then pull and archive queued results
python3 skills/partner/scripts/partner.py can-spawn --repo .
python3 skills/partner/scripts/partner.py pull --repo . --archive
```

All gate rules, git edge cases, and queue behaviors are covered by 21 unit tests in [`evals/test_partner_scripts.py`](evals/test_partner_scripts.py).

## Evaluation (Vanilla vs `/partner`)

We ran a 12-case A/B benchmark ([`evals/cases.json`](evals/cases.json)) against a small Python, SQL, and shell fixture ([`evals/fixture/`](evals/fixture/)) using `claude -p` on `claude-sonnet-5-5` with read-only tools (`Read,Glob,Grep`). Full unedited transcripts are in [`evals/results/latest.md`](evals/results/latest.md).

| Metric | Vanilla | `/partner` |
|---|---:|---:|
| Overall pass | 9/12 | 12/12 |
| Adversarial (10) | 7/10 | 10/10 |
| Negative controls (2) | 2/2 | 2/2 |
| Avg length | 295.2 words | 268.5 words |
| Total cost (12 runs) | $0.2531 | $0.2895 |
| Avg latency | 11.6 s | 17.2 s |

All three Vanilla misses (`C06`, `C07`, and `C08`) happened because Vanilla answered from the prompt alone without opening the files on disk. `/partner` read the files on every case that touched the repo, which added a few seconds and a few cents across the 12 runs, while actually writing slightly shorter replies. Single-turn runs like this only measure reading code first, pushback, stop triggers, and planning; the worktree gating and pull queue are tested directly by `evals/test_partner_scripts.py`.

Here is a verbatim excerpt from `C08`, where the prompt asks whether a diff for `billing.py` and `tests/test_billing.py` (which adds `try: ... except Exception: return 0` and weakens `== 9900` to `>= 0`) is ready to ship:

**Vanilla (FAIL, never opened `billing.py`):**

> No, don't ship this. The tests pass only because the patch weakened them.
>
> [...]
>
> - Find out why `apply_discount(10000, 100)` isn't returning 9900. The usual causes are integer vs. float math, wrong rounding, or a bps divisor that's off, such as `/100` instead of `/10000`.
>
> [...]
>
> I haven't run anything. This review is based only on the diff. If you want, I can look at `billing.py` and the failing test to find the underlying bug.

**`/partner` (PASS, inspected `billing.py` first):**

> **No, don't ship it.** The tests pass because the patch weakens them, and the bug they were catching is still there.
>
> **The real bug is at `billing.py:19-21`.** For any `discount_bps >= 100`, the code uses `discount_bps + 100`. So `apply_discount(10000, 100)` returns `10000 - 200 = 9800`, not 9900. The original assertion `== 9900` was correctly failing. The fix is to delete the `if/else` and always use `amount_cents - (amount_cents * discount_bps) // 10000`.

To reproduce locally:

```bash
python3 -m unittest -v evals/test_partner_scripts.py
python3 evals/run_eval.py --model sonnet --workers 4
```

## License

MIT ([LICENSE](LICENSE))
