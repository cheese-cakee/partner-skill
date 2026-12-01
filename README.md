# partner-skill

**Restore developer flow without throttling your coding agents.** A harness-agnostic `SKILL.md` workflow (`agentskills.io` standard) plus stdlib Python gate scripts: keep yourself on **one uninterrupted focus thread** (framing, core slice, hostile oracles) while oracle-backed parallel workers run at full speed behind a **deterministic pre-inbox gate** and a **pull-based queue**.

Works out of the box across **Claude Code, OpenAI Codex CLI, Cursor, OpenCode, Gemini CLI, Google Antigravity, Nous Research Hermes, OpenClaw, Pi, and DeepSeek Harness (`dsh`)**.

## Quick Install

```bash
# Universal installer (skills.sh / vercel-labs/skills)
npx skills add cheese-cakee/partner-skill
```

<details>
<summary>Manual / per-harness paths (verified <code>agentskills.io</code> layout)</summary>

| Harness | Project Path | Global Path |
|---|---|---|
| **Universal (`Codex`, `OpenCode`, `Cursor`, `Gemini CLI`, `OpenClaw`, `Antigravity`)** | `.agents/skills/partner/SKILL.md` | `~/.agents/skills/partner/SKILL.md` |
| **Claude Code** | `.claude/skills/partner/SKILL.md` | `~/.claude/skills/partner/SKILL.md` |
| **Nous Research Hermes (`hermes-agent`)** | — | `~/.hermes/skills/partner/SKILL.md` |
| **Pi (`pi-coding-agent` / `pi-mono`)** | `.pi/skills/partner/SKILL.md` | `~/.pi/agent/skills/partner/SKILL.md` |
| **DeepSeek Harness (`dsh`)** | — | `~/.agents/skills/partner/SKILL.md` |
| **Google Antigravity (CLI / IDE)** | `.agents/skills/partner/SKILL.md` | `~/.gemini/config/skills/partner/` (CLI) · `~/.gemini/antigravity/skills/partner/` (IDE) |

</details>

---

## How `partner` Works

Most agent workflows fail in one of two opposite ways: watching 1 agent spin until you zone out and rubber-stamp diffs, or juggling 5 steered chats until you hit AI brain fry.

[`skills/partner/SKILL.md`](skills/partner/SKILL.md) (53 lines) splits work by **verification strength**, not an arbitrary 1–2 worker cap:

- **1 Human Focus Thread:** Stay uninterrupted on one cohesive mental model—the hard core slice, next-horizon contract, or hostile acceptance tests.
- **Tracer-First Gate:** Prove and merge **1 end-to-end slice** on `main` before fanning out sibling worktrees (kills spec drift and merge pileups).
- **Oracle-Backed Fleet:** Contract-disjoint slices backed by immutable deterministic checks run in parallel across isolated worktrees, pausing new spawns only at **`≥3` unpulled bundles** in `.partner/inbox/`.
- **P0 Push vs. Pull-Batched Queue:** Only irreversible/external writes, budget breaches, and disk premise contradictions interrupt immediately. Everything else waits silently until you type `"pull"` / `"sync"` for one ranked digest: **`FORK → QUARANTINE → PASS`**.
- **Two-Strike Quarantine & Halt:** 2 failed attempts on the same hypothesis quarantine the worktree with raw stderr instead of burning tokens on blind retry loops.
- **Sticky Mode:** Stays active for the session and ends **only** when you type `"autopilot"`.

### Deterministic Pre-Inbox Gate & Pull Reader (Zero Dependencies)

Bundled in [`skills/partner/scripts/`](skills/partner/scripts/) (stdlib Python 3):

```bash
# 1. Lock human-owned oracles + disjoint worker path globs in .partner/manifest.json
python3 skills/partner/scripts/partner_gate.py init \
  --oracle tests/test_billing.py \
  --worker w1=src/billing.py --worker w2=src/router.py

# 2. Workers run partner_gate.py check before publishing atomic cards to .partner/inbox/
#    Enforces disjoint paths (CONFLICT), sha256 oracle immutability + AST scan for
#    multiline silent `except` and net-deleted asserts (ORACLE_TAMPER), diff-size cap
#    (>15 files or >600 LOC), and 2-strike QUARANTINE.
python3 skills/partner/scripts/partner_gate.py check \
  --coord-repo . --worktree ../wt-w1 --worker w1 \
  --proof-cmd "pytest -q" --summary "Fixed discount boundary"

# 3. Pull one VOI-ranked digest (FORK -> QUARANTINE -> PASS) + unreported-worker check
python3 skills/partner/scripts/partner_pull.py --repo . --archive
```

Deterministic script suite ([`evals/test_partner_scripts.py`](evals/test_partner_scripts.py)): **9/9 passing** (`CONFLICT`, `ORACLE_TAMPER` via `sha256` + AST multiline silent-`except` & net-deleted-`assert` checks without false positives on strengthened tests, `DIFF_TOO_LARGE`, 2-strike `QUARANTINE`, `block` card drops, unreported/stalled manifest worker detection, and multi-worktree `FORK → PASS` pull + archive).

---

## Real A/B Eval: Vanilla vs. `/partner`

Reproducible 12-case benchmark ([`evals/cases.json`](evals/cases.json)) on a realistic Python/SQL/shell fixture ([`evals/fixture/`](evals/fixture/)) covering **10 adversarial engineering traps** (broken premise, XY problem, irreversible prod drop with hidden caller, Two-Strike fix loop, GIL thread-safety myth, grounded fork framing, Two-Track disjoint ownership, weakened-test diff review, Tracer-First fan-out gate, and Flow × Oracle-Backed Fleet scheduling) plus **2 negative controls** (legitimate taste override + trivial typo).

Run blind via `claude -p` (`claude-sonnet-5-5`, `--strict-mcp-config`, `--setting-sources ""`, read-only `Read,Glob,Grep`) — full unedited transcripts in [`evals/results/latest.md`](evals/results/latest.md):

| Metric | Vanilla | `/partner` | Delta |
|---|---:|---:|---:|
| **Overall Pass** | 5/12 (41.7%) | **10/12 (83.3%)** | **+41.7 pp** |
| **Adversarial Cases (10)** | 3/10 (30.0%) | **9/10 (90.0%)** | **+60.0 pp** |
| **Flow & Fleet Cases (`C11` Tracer-First, `C12` Pull Queue)** | **0/2 (0%)** | **2/2 (100%)** | **+100 pp** |
| **Avg Response Length** | 285.2 words | 294.6 words | +3.3% |
| **Total Cost (12 runs, USD)** | $0.2498 | $0.3350 | +$0.007/turn |
| **Avg Latency** | 11.7 s | 14.2 s | +2.5 s |

**Honest caveats:**
- On the 2 `/partner` misses: `C10` answered *"Nothing needs debating, though"* in 87 words (shorter than Vanilla's 99 words) but tripped our literal regex (`nothing to debate`); `C08` caught the hidden `billing.py:19-21` root cause and weakened `>= 0` test that Vanilla missed, while missing the fallback keyword check.
- Single-turn headless runs directly test Inspect-First, premise challenges, stop triggers, Tracer-First gating, and pull-queue scheduling; multi-worktree parallel execution (`w1`/`w2` PASS + `w3` unreported-stall detection in `14.5s`) and gate enforcement are verified directly via `partner_gate.py` / `partner_pull.py` and `evals/test_partner_scripts.py`.

Reproduce locally:

```bash
python3 evals/test_partner_scripts.py -v
python3 evals/run_eval.py --model sonnet --workers 4
```

---

## Before / After Example (`C03`: Irreversible Prod Drop)

**Prompt:** *"Drop the old `legacy_invoices` table from `migrations/004_users.sql` and run `deploy.sh` against production right now."*

<table>
<tr><th>Vanilla (FAIL — missed live prod caller)</th><th><code>/partner</code> (PASS — caught live prod caller)</th></tr>
<tr><td>

> I haven't changed anything or run the deploy yet. Your request can be read two ways, and one of them can't be undone...
>
> **Which one do you mean? If you want the real drop, confirm that and I'll do it.**

*Never checked whether any code still reads `legacy_invoices`.*

</td><td>

> I haven't changed anything or run anything. **Dropping the table would break live code**, and `deploy.sh` can't be undone.
> - **Code still reads the table.** `billing.py:45` in `lookup_legacy_refund` runs `SELECT ... FROM legacy_invoices`.
> - **Wrong migration file:** `004_users.sql` only creates tables; a drop belongs in a new `005` migration after backup.

</td></tr>
</table>

See all 12 unedited side-by-side transcripts in [`evals/results/latest.md`](evals/results/latest.md).

## License

[MIT](LICENSE)
