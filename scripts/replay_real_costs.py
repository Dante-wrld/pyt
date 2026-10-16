#!/usr/bin/env python3
"""Replay the grad books' real entries under the real trading cost, with the entry screens and take rules combined.

    python3 scripts/replay_real_costs.py [cost_pct=3.0]

For every trade a book actually opened (trimlite and late, current pre-cost-change versions), it follows the Jupiter price
path the books trade on (5 s steps, the glitch guard applied: a reading 15%+ down that has reverted by the next one is
ignored) and exits with the -1% stop, a take and the 10-minute hold, paying `cost_pct` round trip. Screens use only what
was known at the buy: holder_watch's look at about +70 s, and autopsy rugs closed before the entry. Read-only.
"""
import bisect
import collections
import datetime as dt
import json
import os
import sqlite3
import statistics as st
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
COST = float(sys.argv[1]) if len(sys.argv) > 1 else 3.0
BIG = {"2w3nD9VdShyo1zTuoajtgQKKSRMQNPSHxHPwDwfB5Q3c", "5BrqtHWEmdy59MwENRXyJkmg6e15RkCDc3DxqmtcTEDm",
       "HfzLyTvZSxzG7gCASG4e98FjA1jp1pzm24guYn82EBHC"}
ts = lambda s: dt.datetime.fromisoformat(s).timestamp()

fast = sqlite3.connect("file:launch_guard_fast_prices.db?mode=ro", uri=True)
look = {}
for line in open("launch_guard_holder_watch.jsonl"):
    r = json.loads(line)
    if 55 <= r["offset_s"] <= 80 and abs(r["offset_s"] - 70) < abs(look.get(r["mint"], {"offset_s": 999})["offset_s"] - 70):
        look[r["mint"]] = r
rugs = sorted((r["closed_at"], r["seller"]) for r in map(json.loads, open("launch_guard_rug_autopsy.jsonl"))
              if r.get("seller") and not r.get("seller_is_creator"))


def price_path(mint, opened):
    q = fast.execute("SELECT at, price FROM jup_prices WHERE mint=? AND at BETWEEN ? AND ? AND price>0 ORDER BY at",
                     (mint, opened - 30, opened + 620)).fetchall()
    if not q:
        return None
    times, prices = [a for a, _ in q], [p for _, p in q]
    i = bisect.bisect_right(times, opened) - 1
    if i < 0:
        return None
    entry = prices[i]
    return [(prices[bisect.bisect_right(times, opened + k) - 1] / entry - 1) * 100 for k in range(5, 601, 5)]


def exit_net(path, take, stop=1.0):
    for k, g in enumerate(path):
        if g <= -15 and k + 1 < len(path) and path[k + 1] > -15:
            continue                                   # glitch guard: a drop that reverts on the next reading
        if g >= take:
            return take - COST
        if g <= -stop:
            return g - COST
    return path[-1] - COST


def repeat_rugger(mint, opened, min_rugs=3, hold=10.0):
    lk = look.get(mint)
    if not lk:
        return False
    known = collections.Counter(s for c, s in rugs if c < opened - 1)
    return any(known[w] >= min_rugs and p >= hold and w not in BIG for w, p in lk["top_wallets"])


def creator_gone(mint):
    lk = look.get(mint)
    return bool(lk) and lk.get("wallets_pct") is not None and lk["wallets_pct"] < 80


def big_wallet(mint):
    lk = look.get(mint)
    return bool(lk) and any(w in BIG and p >= 3 for w, p in lk["top_wallets"])


def load(book, since):
    ledger = list(json.load(open(f"launch_guard_{book}_capital.json"))["agents"].values())[0]
    out = []
    for t in ledger["completed_trades"]:
        if t["opened_at"][:19] < since:
            continue
        opened = ts(t["opened_at"])
        path = price_path(t["mint"], opened)
        if path:
            out.append({"mint": t["mint"], "opened": opened, "path": path})
    return out


RULES = {
    "as built (+5% take)": lambda t: exit_net(t["path"], 5),
    "+15% take for everyone": lambda t: exit_net(t["path"], 15),
    "+10% take for everyone": lambda t: exit_net(t["path"], 10),
    "big-take wallets +15%, rest +5%": lambda t: exit_net(t["path"], 15 if big_wallet(t["mint"]) else 5),
    "big-take wallets +15%, rest +10%": lambda t: exit_net(t["path"], 15 if big_wallet(t["mint"]) else 10),
}
SCREENS = {
    "no screen": lambda t: True,
    "skip repeat ruggers": lambda t: not repeat_rugger(t["mint"], t["opened"]),
    "skip creator-gone": lambda t: not creator_gone(t["mint"]),
    "skip both": lambda t: not repeat_rugger(t["mint"], t["opened"]) and not creator_gone(t["mint"]),
    "ONLY big-take-wallet tokens": lambda t: big_wallet(t["mint"]),
}


def main():
    print(f"real round-trip cost {COST}% | big-take wallets {sorted(w[:8] for w in BIG)}")
    for book, since in (("grad_trimlite", "2026-10-12T19:03:48"), ("grad_late", "2026-10-12T19:03:43")):
        trades = load(book, since)
        mid = sorted(t["opened"] for t in trades)[len(trades) // 2]
        print(f"\n== {book.replace('grad_', '')}: {len(trades)} trades with price paths (net $ at $10 a trade: total | 1st half | 2nd half | per trade)")
        rows = []
        for sname, keep in SCREENS.items():
            kept = [t for t in trades if keep(t)]
            for rname, rule in RULES.items():
                if sname == "ONLY big-take-wallet tokens" and not rname.startswith(("+15", "as built")):
                    continue
                net = [(t, rule(t) / 10) for t in kept]
                tot = sum(v for _, v in net)
                a = sum(v for t, v in net if t["opened"] < mid)
                b = sum(v for t, v in net if t["opened"] >= mid)
                rows.append((tot, f"  {sname:28s} {rname:34s} {len(kept):4d} trades  {tot:+7.2f} | {a:+6.2f} | {b:+6.2f} | {tot / max(1, len(kept)):+.3f}"))
        for _, line in sorted(rows, reverse=True):
            print(line)


if __name__ == "__main__":
    main()
