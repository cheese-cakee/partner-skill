#!/usr/bin/env python3
"""Pull-based VOI digest reader for Partner Mode (.partner/inbox/).

Stdlib-only Python 3. Reads atomic worker drops, ranks strictly
P0-HALT -> FORK -> QUARANTINE -> PASS, reports queue backpressure (>=3 bundles),
surfaces any unreported/stalled manifest workers so none vanish silently,
and optionally archives consumed cards.
"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

PRIORITY = {"FORK": 0, "QUARANTINE": 1, "PASS": 2}


def parse_card(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8")
    meta: dict[str, str] = {"_path": str(path)}
    parts = text.split("---", 2)
    body = parts[2] if len(parts) == 3 else text
    fm = parts[1] if len(parts) == 3 else ""
    for line in (fm + "\n" + body).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip().strip('"')
    if "worker" not in meta and "id" in meta:
        meta["worker"] = meta["id"].rsplit("-", 1)[0]
    return meta


def unreported_workers(pdir: Path, inbox_parsed: list[dict[str, str]]) -> list[str]:
    manifest_path = pdir / "manifest.json"
    if not manifest_path.is_file():
        return []
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    registered = list((manifest.get("workers") or {}).keys())
    seen = {m.get("worker") for m in inbox_parsed if m.get("worker")}
    archive = pdir / "archive"
    if archive.is_dir():
        for c in archive.glob("*.md"):
            w = parse_card(c).get("worker")
            if w:
                seen.add(w)
    return [w for w in registered if w not in seen]


def main() -> int:
    parser = argparse.ArgumentParser(description="Pull VOI-ranked digest from .partner/inbox/.")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--backpressure-cap", type=int, default=3)
    parser.add_argument("--archive", action="store_true", help="Move displayed cards to .partner/archive/")
    args = parser.parse_args()

    pdir = Path(args.repo).resolve() / ".partner"
    inbox = pdir / "inbox"
    archive = pdir / "archive"
    p0 = pdir / "p0-halt.md"

    if p0.is_file():
        print("!!! P0 HALT ACTIVE (.partner/p0-halt.md) !!!")
        print(p0.read_text(encoding="utf-8").strip())
        print("-" * 50)

    cards = sorted(inbox.glob("*.md")) if inbox.is_dir() else []
    parsed = [parse_card(c) for c in cards]
    missing = unreported_workers(pdir, parsed)

    if not parsed:
        print("Inbox empty (0 unpulled bundles). Safe to fan out new oracle-backed slices.")
        if missing:
            print(f"Unreported manifest workers (still running or stalled): {', '.join(missing)}")
        return 0

    parsed.sort(key=lambda m: (PRIORITY.get(m.get("verdict", "PASS"), 9), m["_path"]))

    unpulled_pass = sum(1 for m in parsed if m.get("verdict") == "PASS")
    bp_flag = " [BACKPRESSURE: PAUSE NEW SPAWNS]" if len(parsed) >= args.backpressure_cap else ""
    print(f"Partner Inbox: {len(parsed)} unpulled ({unpulled_pass} PASS){bp_flag}")

    shown = parsed[: args.limit]
    for i, m in enumerate(shown, 1):
        verdict = m.get("verdict", "PASS")
        print(f"{i}. [{verdict}] {m.get('id', '?')} | {m.get('diff_stat', '')} | {m.get('proof_cmd', '')}")
        print(f"   summary: {m.get('summary', '')}")
        if m.get("blockers") and m["blockers"] != "none":
            print(f"   blockers: {m['blockers']}")
        if m.get("default_taken") and m["default_taken"] != "none":
            print(f"   default_taken: {m['default_taken']}")

    if len(parsed) > args.limit:
        print(f"... +{len(parsed) - args.limit} more cards in {inbox}")

    if missing:
        print(f"Unreported manifest workers (still running or stalled): {', '.join(missing)}")

    if args.archive:
        archive.mkdir(parents=True, exist_ok=True)
        for m in shown:
            src = Path(m["_path"])
            shutil.move(str(src), str(archive / src.name))
        print(f"Archived {len(shown)} card(s) to {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
