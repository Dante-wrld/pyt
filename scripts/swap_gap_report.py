#!/usr/bin/env python3
"""Live-vs-paper gap from launch_guard_swap_quotes.jsonl (read-only; quotes from solana_launch_guard/swap_quote_watch.py).

    python3 scripts/swap_gap_report.py [path]

Per trimlite trade: the entry gap (what a $10 buy quoted by Jupiter costs per token against the paper entry price, which
already includes the modeled impact) and live-minus-paper dollars (quote P&L against the paper P&L that already deducts the
flat 1.2% and the modeled impact). Jupiter's own 0.1% fee each way is inside the 1.2% allowance and is not in the quotes.
Trades the paper book closed at -15% or worse (rugs, and price-feed glitches that reverted) are listed apart and left out of
the averages: a quote taken a moment after a pull is not a valid price for a live sell.
"""
import json
import statistics as st
import sys

path = sys.argv[1] if len(sys.argv) > 1 else "launch_guard_swap_quotes.jsonl"
rows = [json.loads(line) for line in open(path)]
entries = {r["mint"]: r for r in rows if r["kind"] == "entry"}
exits = [r for r in rows if r["kind"] == "exit" and r.get("live_pnl_usd") is not None]
big = [r for r in exits if (r.get("paper_return_pct") or 0) <= -15]      # rugs and price glitches
use = [r for r in exits if r not in big]
gaps = [e["entry_gap_pct"] for e in entries.values() if e.get("entry_gap_pct") is not None]
print(f"{len(entries)} entries and {len(exits)} exits quoted; {len(big)} losses of 15%+ left out of the cost averages "
      f"{[(r['mint'][:8], round(r['paper_return_pct'])) for r in big]}")
print("  (a quote taken a second or two after a pull can still show the pre-pull pool, so it says nothing about what a live sell "
      "would get in a rug; a live sell would fail or fill after the pull)")
if gaps:
    print(f"entry gap: median {st.median(gaps):+.2f}% mean {st.mean(gaps):+.2f}% worst {max(gaps):+.2f}%")
if use:
    d = [r["live_minus_paper_usd"] for r in use]
    print(f"live minus paper per trade ($10): median {st.median(d):+.3f} mean {st.mean(d):+.3f} over {len(use)} trades; "
          f"better than paper in {sum(x > 0 for x in d)}")
    print("by Jupiter's quoted impact on the buy:")
    for lo, hi in ((0, 1.0), (1.0, 2.0), (2.0, 99)):
        g = [r["live_minus_paper_usd"] for r in use if lo <= entries.get(r["mint"], {}).get("impact_pct", -1) < hi]
        if g:
            print(f"  impact {lo:g}-{hi:g}%: {len(g)} trades, mean {st.mean(g):+.3f}")
    print("trimlite's paper P&L would shift by about that mean on each of its trades; compare with its paper average of about +$0.17.")
