#!/usr/bin/env python3
"""Which holder wallets go with tokens that run, and does a bigger take pay on them? (read-only study)

    python3 scripts/wallet_take_tracker.py            # prints the report and writes wallet_take_report.md

For every graduation with a late holder look (holder_watch, ~+70 s) and pool prices from the +75 s entry, simulate the
book's exit on the pool's own price path (5 s samples, -1% stop, 1.2% costs, 10-minute limit) at takes of 5% and 10%,
then group by each wallet holding 3-50% of the supply. A wallet is only worth a 'big take' rule when the gain from the
10% take shows in BOTH halves of the data and on 50+ tokens; the table says which wallets pass. Also shown: the same
numbers on the tokens trimlite actually bought, and whether the wallet is on the repeat-rug list (3+ autopsy rugs).
"""
import collections
import datetime as dt
import json
import os
import sqlite3
import statistics as st
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)
from solana_launch_guard.grad_take_shadow import repeat_rug_wallets  # noqa: E402

COST, STOP, TARGET_N = 1.2, 1.0, 50


def outcome(path, take):
    for g in path:
        if g >= take:
            return take - COST
        if g <= -STOP:
            return g - COST
    return path[-1] - COST


def load():
    grad = {}
    for line in open("launch_guard_graduations.jsonl"):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        grad.setdefault(row["mint"], row["at"])
    look = {}
    for line in open("launch_guard_holder_watch.jsonl"):
        row = json.loads(line)
        if abs(row["offset_s"] - 70) < abs(look.get(row["mint"], {"offset_s": 999})["offset_s"] - 70):
            look[row["mint"]] = row
    ledger = list(json.load(open("launch_guard_grad_trimlite_capital.json"))["agents"].values())[0]
    lite = {t["mint"] for t in ledger["completed_trades"] if t["opened_at"] >= "2026-10-12T19:03:48"}
    db = sqlite3.connect("file:launch_guard_pool_ticks.db?mode=ro", uri=True)
    rows = []
    for mint, lk in look.items():
        at = grad.get(mint)
        if not at:
            continue
        q = db.execute("SELECT at, price_sol FROM pool_ticks WHERE mint=? AND at BETWEEN ? AND ? AND price_sol>0 ORDER BY at",
                       (mint, at + 75, at + 675)).fetchall()
        if len(q) < 20 or q[0][0] > at + 85:
            continue
        entry, path, nxt = q[0][1], [], q[0][0]
        for t, p in q:
            if t >= nxt:
                path.append((p / entry - 1) * 100)
                nxt = t + 5
        rows.append({"mint": mint, "at": at, "o5": outcome(path, 5), "o10": outcome(path, 10), "lite": mint in lite,
                     "wallets": [w for w, p in lk["top_wallets"] if 3 <= p < 50]})
    rows.sort(key=lambda r: r["at"])
    return rows


def table(rows, listed, title, out):
    half = len(rows) // 2
    per = collections.defaultdict(list)
    for i, r in enumerate(rows):
        for w in r["wallets"]:
            per[w].append((i < half, r))
    out.append(f"\n### {title}\n")
    out.append(f"{len(rows)} tokens. All tokens: +5% take {st.mean(r['o5'] for r in rows):+.2f}%, "
               f"+10% take {st.mean(r['o10'] for r in rows):+.2f}% per trade.\n")
    out.append("| wallet | tokens | +5% | +10% | gain | 1st half | 2nd half | on rug list | passes |")
    out.append("|---|---|---|---|---|---|---|---|---|")
    found = []
    for w, lst in per.items():
        if len(lst) < 8:
            continue
        mean = lambda sub, k: st.mean(r[k] for _, r in sub) if sub else float("nan")
        a = [x for x in lst if x[0]]
        b = [x for x in lst if not x[0]]
        gain = mean(lst, "o10") - mean(lst, "o5")
        ga, gb = mean(a, "o10") - mean(a, "o5"), mean(b, "o10") - mean(b, "o5")
        passes = len(lst) >= TARGET_N and len(a) >= 8 and len(b) >= 8 and ga > 1 and gb > 1
        found.append((gain, w, len(lst), mean(lst, "o5"), mean(lst, "o10"), ga, len(a), gb, len(b), passes))
    for gain, w, n, o5, o10, ga, na, gb, nb, passes in sorted(found, reverse=True):
        out.append(f"| `{w[:8]}` | {n} | {o5:+.1f}% | {o10:+.1f}% | {gain:+.1f} pts | {ga:+.1f} ({na}) | {gb:+.1f} ({nb}) | "
                   f"{'yes' if w in listed else ''} | {'**YES**' if passes else ''} |")
    return sum(1 for f in found if f[-1])


def main():
    rows = load()
    listed = repeat_rug_wallets(min_rugs=3)
    out = [f"# Wallet take tracker, {dt.datetime.now():%Y-%m-%d %H:%M} local",
           f"\nRule for a 'big take' wallet: gain from the 10% take above +1 point in both halves, on {TARGET_N}+ tokens."]
    n1 = table(rows, listed, "All graduations with a late look", out)
    n2 = table([r for r in rows if r["lite"]], listed, "Only tokens trimlite bought", out)
    out.append(f"\n**Wallets passing: {n1} (all graduations), {n2} (trimlite tokens).**")
    text = "\n".join(out)
    open("wallet_take_report.md", "w").write(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
