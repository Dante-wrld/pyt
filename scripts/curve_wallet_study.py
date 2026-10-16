#!/usr/bin/env python3
"""Do wallets that sell at a steady modest gain on the bonding curve change how far our tokens run? (read-only study)

    python3 scripts/curve_wallet_study.py [cost_pct=3.0]

From launch_guard_curve_trades.db (the curve recorder): each sell is measured against the seller's own average cost on that
token. A wallet is a "steady seller" when, before the cutoff (the middle of the recorded time span), it made 8+ sells whose
median gain is 8-60% with a spread under 15 points. Then trimlite's real entries AFTER the cutoff (so the wallets were
picked on earlier data only) are split by whether any steady seller bought the token on the curve and still held it at
graduation. For each group: how many trades, how often the price reached +5% / +10% / +15% in the 10 minutes after the
entry, the average peak, and the net at trimdump's +10% take / -2% stop at the real cost. Only entries made 5+ minutes
after the recorder began are used, because a graduate is under 60 s old and so its whole curve is on record by then.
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
sys.path.insert(0, os.path.join(ROOT, "scripts"))
COST = float(sys.argv[1]) if len(sys.argv) > 1 else 3.0
sys.argv = ["replay_real_costs", str(COST)]
import replay_real_costs as R  # noqa: E402

MIN_SELLS, GAIN_LO, GAIN_HI, MAX_SPREAD = 8, 8.0, 60.0, 15.0


def sells_with_gain(rows):
    """Every sell as (wallet, gain % vs the wallet's average cost on that token, sol, at, mint)."""
    pos = collections.defaultdict(lambda: [0.0, 0.0])
    out = []
    for wallet, mint, at, buy, sol, tokens in rows:
        p = pos[(wallet, mint)]
        if buy:
            p[0] += sol
            p[1] += tokens
        elif p[1] > 0 and tokens > 0 and p[0] > 0:
            avg = p[0] / p[1]
            out.append((wallet, (sol / tokens / avg - 1) * 100, sol, at, mint))
            used = min(tokens, p[1])
            p[0] -= avg * used
            p[1] -= used
    return out


def steady_wallets(sells, before):
    by = collections.defaultdict(list)
    for wallet, gain, _sol, at, _mint in sells:
        if at < before:
            by[wallet].append(gain)
    return {w: st.median(v) for w, v in by.items()
            if len(v) >= MIN_SELLS and GAIN_LO <= st.median(v) <= GAIN_HI and st.pstdev(v) < MAX_SPREAD}


def holders_at_graduation(rows, mints):
    """mint -> set of wallets that bought it on the curve and still held tokens when its curve trades ended."""
    held = collections.defaultdict(lambda: collections.defaultdict(float))
    for wallet, mint, _at, buy, _sol, tokens in rows:
        if mint in mints:
            held[mint][wallet] += tokens if buy else -tokens
    return {m: {w for w, t in h.items() if t > 0} for m, h in held.items()}


def main():
    db = sqlite3.connect("file:launch_guard_curve_trades.db?mode=ro", uri=True)
    rows = db.execute("SELECT wallet, mint, at, is_buy, sol, tokens FROM curve_trades ORDER BY at").fetchall()
    first, last = rows[0][2], rows[-1][2]
    cutoff = (first + last) / 2
    print(f"curve data {dt.datetime.fromtimestamp(first):%m-%d %H:%M} to {dt.datetime.fromtimestamp(last):%m-%d %H:%M} "
          f"({(last - first) / 3600:.1f} h), {len(rows)} trades; steady sellers picked before {dt.datetime.fromtimestamp(cutoff):%H:%M}")
    sells = sells_with_gain(rows)
    steady = steady_wallets(sells, cutoff)
    print(f"{len(sells)} sells; {len(steady)} steady-seller wallets (8+ sells, median gain {GAIN_LO:g}-{GAIN_HI:g}%, spread under {MAX_SPREAD:g})")
    trades = [t for t in R.load("grad_trimlite", "2026-10-12T19:03:48") if t["opened"] >= max(cutoff, first + 300)]
    held = holders_at_graduation(rows, {t["mint"] for t in trades})
    groups = {"no steady seller held it": [], "1+ steady seller held it": []}
    for t in trades:
        mine = held.get(t["mint"], set()) & set(steady)
        t["steady"] = sorted(steady[w] for w in mine)
        groups["1+ steady seller held it" if mine else "no steady seller held it"].append(t)
    print(f"{len(trades)} trimlite entries after the cutoff\n")
    for name, g in groups.items():
        if not g:
            print(f"{name:28s}    0 trades")
            continue
        peaks = [max(t["path"]) for t in g]
        net = [R.exit_net(t["path"], 10, 2) for t in g]
        reach = lambda x: sum(p >= x for p in peaks) / len(g)
        print(f"{name:28s} {len(g):4d} trades | reached +5% {reach(5):4.0%} +10% {reach(10):4.0%} +15% {reach(15):4.0%} | "
              f"median peak {st.median(peaks):+5.1f}% | big losses {sum(n <= -20 for n in net)} | net ${sum(net) / 10:+7.2f} "
              f"(${sum(net) / 10 / len(g):+.3f} a trade)")
    held_g = groups["1+ steady seller held it"]
    if held_g:
        low = [t for t in held_g if min(t["steady"]) < 12]
        print(f"\nof those, where the steadiest seller's usual gain is under 12%: {len(low)} trades"
              + (f", reached +10% {sum(max(t['path']) >= 10 for t in low) / len(low):.0%}" if low else ""))


if __name__ == "__main__":
    main()
