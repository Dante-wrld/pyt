#!/usr/bin/env python3
"""The standard book update (read-only): per-book P&L with the rug rate and how sure we can be of it, the paired
comparisons on the same tokens, and the creator-screen scoreboard.

    python3 scripts/book_update.py [hours=1]       # the 'last N hours' column
"""
import collections
import glob
import json
import os
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)
from solana_launch_guard.rug_stats import rug_summary, verdict  # noqa: E402

HOURS = float(sys.argv[1]) if len(sys.argv) > 1 else 1.0
NOW = time.time()
ts = lambda s: datetime.fromisoformat(s).timestamp()
V = {k: v for k, v in json.load(open("scripts/book_versions.json")).items() if not k.startswith("_")}
LIVE = {k: v for k, v in V.items() if "RETIRED" not in v.get("label", "")}


def ledger(book):
    path = "launch_guard_" + book.replace("-v1", "").replace("-", "_") + "_capital.json"
    if book in ("copy-v1",):
        path = "launch_guard_agent_capital.json"
    return json.load(open(path))["agents"][book]


def current(book, d):
    return [t for t in d.get("completed_trades", []) if t["opened_at"][:19] >= V[book]["since"]
            and not (book.startswith("grad-") and t["return_pct"] > 100 and t["holding_seconds"] < 120)]


print(f"BOOKS (current versions; rug = -20% or worse; 'bound' = highest rug rate the data allows at 95%)")
total = shadow = 0.0
for book in LIVE:
    try:
        d = ledger(book)
    except (OSError, KeyError):
        continue
    t = current(book, d)
    pnl = sum(x["realized_pnl_usd"] for x in t)
    total += pnl
    if book == "grad-shadow-v1":
        shadow = pnl
    recent = [x for x in t if NOW - ts(x["closed_at"]) < HOURS * 3600]
    s = rug_summary([x["return_pct"] for x in t], [x["realized_pnl_usd"] for x in t])
    rug_text = (f"{s['rugs']} rugs {s['rate'] * 100:.1f}% (bound {s['upper'] * 100:.1f}% vs break-even "
                f"{s['break_even'] * 100:.1f}%: {verdict(s)})") if t else "-"
    print(f"  {book[:-3]:19s}{len(t):4d} trades {pnl:+8.2f} | {rug_text} | last {HOURS:g}h {sum(x['realized_pnl_usd'] for x in recent):+.2f} "
          f"({len(recent)}) | open {len(d.get('positions', {}))}")
print(f"  all live books {total:+.2f} | without the control shadow {total - shadow:+.2f} (current versions only: retired books and a fresh version start at 0)")

print("\nPAIRED (same tokens, since the newer version started)")
for a, b in (("grad-trimlite-v1", "grad-trimcreator-v1"), ("grad-late-v1", "grad-trimlite-v1"), ("grad-trimlite-v1", "grad-trim-v1"), ("grad-trimlite-v1", "grad-trimlow-v1"), ("grad-trimlite-v1", "grad-trimdump-v1"), ("grad-trimlite-v1", "grad-trimbigwallet-v1"), ("grad-trimdump-v1", "grad-trimquiet-v1"), ("grad-trimdump-v1", "grad-trimboth-v1"), ("grad-trimquiet-v1", "grad-trimboth-v1"), ("grad-trimlite-v1", "grad-trimorig-v1"), ("grad-trimlite-v1", "grad-trim6-v1")):
    if a not in LIVE or b not in LIVE:
        continue
    start = max(V[a]["since"], V[b]["since"])
    A = {t["mint"]: t for t in current(a, ledger(a)) if t["opened_at"][:19] >= start}
    B = {t["mint"]: t for t in current(b, ledger(b)) if t["opened_at"][:19] >= start}
    both = [m for m in A if m in B]
    only_a = [m for m in A if m not in B]
    print(f"  {a[5:-3]} vs {b[5:-3]}: {len(both)} same tokens {sum(A[m]['realized_pnl_usd'] for m in both):+.2f} vs "
          f"{sum(B[m]['realized_pnl_usd'] for m in both):+.2f} | rugs {sum(A[m]['return_pct'] <= -20 for m in both)} vs "
          f"{sum(B[m]['return_pct'] <= -20 for m in both)} | only {a[5:-3]} bought {len(only_a)} "
          f"({sum(A[m]['realized_pnl_usd'] for m in only_a):+.2f}, {sum(A[m]['return_pct'] <= -20 for m in only_a)} rugs)")

print("\nCREATOR SCREEN (top wallets under 80% at the late look = trimcreator skips), tokens since 16:40 local")
ctx = {}
for line in open("launch_guard_entry_context.jsonl"):
    try:
        r = json.loads(line)
    except ValueError:
        continue
    if r.get("hf_late_wallets_pct") is not None:
        ctx.setdefault(r["mint"], (r["hf_late_wallets_pct"], r["at"]))
tok = collections.defaultdict(lambda: {"worst": 0.0, "pnl": 0.0})
for f in glob.glob("launch_guard_grad_*_capital.json"):
    for b, d in json.load(open(f))["agents"].items():
        if b in ("grad-combo-v1", "grad-filter-v1", "grad-take-v1", "grad-solo-v1"):
            continue
        for t in d.get("completed_trades", []):
            if t["mint"] in ctx:
                x = tok[t["mint"]]
                x["worst"] = min(x["worst"], t["return_pct"])
                if b == "grad-late-v1":
                    x["pnl"] += t["realized_pnl_usd"]
chosen = [m for m in tok if ctx[m][1][:19] >= "2026-10-12T16:40"]
skip = [m for m in chosen if ctx[m][0] < 80]
buy = [m for m in chosen if ctx[m][0] >= 80]
rug = lambda g: sum(tok[m]["worst"] <= -50 for m in g)
print(f"  skip side: {len(skip)} tokens, {rug(skip)} rugs, late-book P&L {sum(tok[m]['pnl'] for m in skip):+.2f} | "
      f"buy side: {len(buy)} tokens, {rug(buy)} rugs, late-book P&L {sum(tok[m]['pnl'] for m in buy):+.2f}")
