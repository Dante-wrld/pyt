#!/usr/bin/env python3
"""Where memecoin attention is moving: launchpad revenue shares and the themes new promoted tokens share (read-only).

Reads what solana_launch_guard.attention_watch logged. Launchpads: the latest reading, each venue's share of Solana
launchpad revenue today against its 30-day share (a venue well above its usual share is taking off). Themes: words used
by several different new promoted tokens in the last --hours, most tokens first, with an X link for each.

    python3 scripts/attention_report.py [--hours 24]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from solana_launch_guard.attention_watch import (  # noqa: E402
    LP_PATH,
    TOKENS_PATH,
    _read,
    hot_themes,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--hours", type=float, default=24.0)
    parser.add_argument("--min-tokens", type=int, default=3)
    args = parser.parse_args()
    now = time.time()
    pads = _read(ROOT / LP_PATH, now - 3 * 3600)
    if pads:
        latest = max(r["at"] for r in pads)
        print("Solana launchpads (share of launchpad revenue: today vs 30 days)")
        for r in sorted((r for r in pads if r["at"] == latest), key=lambda r: -r["rev_24h"])[:10]:
            flag = "  << rising" if r["share_24h"] >= 2 * max(r["share_30d"], 0.01) and r["share_24h"] >= 5 else ""
            print(f"  {r['name']:<32} ${r['rev_24h']:>10,.0f}/day  {r['share_24h']:5.1f}% vs {r['share_30d']:5.1f}%{flag}")
    else:
        print("No launchpad readings yet.")
    rows = _read(ROOT / TOKENS_PATH, now - args.hours * 3600)
    themes = hot_themes(rows, now=now, hours=args.hours, min_tokens=args.min_tokens)
    by_mint = {r["mint"]: r for r in rows}
    print(f"\n{len(rows)} new promoted tokens in {args.hours:g} h; themes shared by {args.min_tokens}+ of them:")
    for word, mints in sorted(themes.items(), key=lambda kv: -len(kv[1]))[:15]:
        examples = ", ".join((by_mint[m].get("name") or m[:6]) for m in mints[:4])
        x = next((by_mint[m]["x"] for m in mints if by_mint[m].get("x")), "")
        print(f"  {word}: {len(mints)} tokens ({examples}) {x}")
    if not themes:
        print("  none yet")
    print(json.dumps({"tokens": len(rows), "themes": len(themes)}))


if __name__ == "__main__":
    main()
