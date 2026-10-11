"""Ways to make each win bigger or each rug smaller, on a 75 s buy (read-only replay).

A rug costs about $5 and a +5% win earns about $0.45 net, so one rug takes ~11 wins to recover. This replays the
late book's entry (buy 75 s after graduation, skipping a token already down 3% since 30 s) on 5-second Jupiter
prices with variations on the exit and the position, and prints per variation: net P&L at $10, the average
win and average rug in dollars, and how many average wins one average rug costs. 1.2% round trip, charged on the
part of the position sold.

    python3 scripts/profit_ideas_replay.py
"""
from __future__ import annotations

import sqlite3
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from late_screen_replay import ROOT   # noqa: E402

COST = 1.2


def paths():
    import json
    grad = {}
    for line in open(ROOT / "launch_guard_graduations.jsonl"):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("source") != "jupiter-crosscheck":
            grad.setdefault(row["mint"], row["at"])
    mints = set()
    for path, agent in ((".book_backups/launch_guard_grad_shadow_capital.json.20261010_reset", "grad-shadow-v1"),
                        ("launch_guard_grad_shadow_capital.json", "grad-shadow-v1"),
                        ("launch_guard_grad_take_capital.json", "grad-take-v1"),
                        ("launch_guard_grad_solo_capital.json", "grad-solo-v1")):
        for t in json.load(open(ROOT / path))["agents"][agent]["completed_trades"]:
            if not (t["return_pct"] > 100 and t["holding_seconds"] < 120):
                mints.add(t["mint"])
    fast = sqlite3.connect(f"file:{ROOT / 'launch_guard_fast_prices.db'}?mode=ro", uri=True)
    out = []
    for mint in mints:
        g = grad.get(mint)
        if not g:
            continue
        r = [(a - g, p) for a, p in fast.execute(
            "SELECT at, price FROM jup_prices WHERE mint=? AND at BETWEEN ? AND ? ORDER BY at", (mint, g + 10, g + 1500))]
        ref = next((x for x in r if x[0] >= 30), None)
        ent = next((x for x in r if x[0] >= 75), None)
        if len(r) < 40 or not ref or not ent or ent[1] / ref[1] - 1 < -0.03:
            continue
        out.append((g, r, ent))
    return sorted(out, key=lambda x: x[0])


def plain(r, ent, take, stop, hold=600):
    t0, p0 = ent
    for a, p in r:
        if a <= t0:
            continue
        gain = (p / p0 - 1) * 100
        if gain >= take or gain <= -stop or a - t0 >= hold:
            return gain - COST
    return (r[-1][1] / p0 - 1) * 100 - COST


def ladder(r, ent, first, take2, stop2, stop=1.0, hold=600, share=0.5):
    """Sell `share` at +first, the rest at +take2 or on a fall to stop2 (relative to entry)."""
    t0, p0 = ent
    done = None
    for a, p in r:
        if a <= t0:
            continue
        gain = (p / p0 - 1) * 100
        if done is None:
            if gain <= -stop or a - t0 >= hold:
                return gain - COST
            if gain >= first:
                done = gain
        else:
            if gain >= take2 or gain <= stop2 or a - t0 >= hold * 2:
                return share * (done - COST) + (1 - share) * (gain - COST)
    last = (r[-1][1] / p0 - 1) * 100
    return (share * (done - COST) + (1 - share) * (last - COST)) if done is not None else last - COST


def scale_in(r, ent, wait=20.0, confirm=0.3, take=5.0, stop=1.0, hold=600):
    """Buy half at the 75 s price; buy the other half `wait` s later only if the price is at least +confirm% over the first
    half. Result is % of the full intended position (an unfilled half earns nothing and risks nothing)."""
    t0, p0 = ent
    added = None
    for a, p in r:
        if a <= t0:
            continue
        gain = (p / p0 - 1) * 100
        if added is None and a >= t0 + wait:
            if gain >= confirm:
                added = p
            else:
                added = 0.0                      # no confirmation: skip the second half
        base = p0 if not added else (p0 + added) / 2
        frac = 0.5 if not added else 1.0
        g = (p / base - 1) * 100
        if g >= take or g <= -stop or a - t0 >= hold:
            return frac * (g - COST)
    return 0.5 * ((r[-1][1] / p0 - 1) * 100 - COST)


def main() -> None:
    data = paths()
    half = len(data) // 2
    print(f"{len(data)} tokens bought 75 s after graduation (screened); $10 position\n")
    print(f"{'variation':50s} {'net $':>8s} {'earlier':>8s} {'later':>8s} {'avg win':>8s} {'avg rug':>8s} {'wins per rug':>12s}")

    def row(name, fn):
        res = [fn(r, e) for g, r, e in data]
        dollars = [x / 10 for x in res]
        wins = [d for d in dollars if d > 0]
        rugs = [d for d in dollars if d <= -2]
        aw, ar = (st.mean(wins) if wins else 0), (st.mean(rugs) if rugs else 0)
        print(f"{name:50s} {sum(dollars):+8.2f} {sum(dollars[:half]):+8.2f} {sum(dollars[half:]):+8.2f} "
              f"{aw:+8.2f} {ar:+8.2f} {(abs(ar) / aw if aw else 0):12.1f}")

    row("current: +5% take, -1% stop", lambda r, e: plain(r, e, 5, 1))
    for take in (7, 10, 15, 20):
        row(f"higher take +{take}%, -1% stop", lambda r, e, t=take: plain(r, e, t, 1))
    for take in (10, 15):
        row(f"higher take +{take}%, -3% stop", lambda r, e, t=take: plain(r, e, t, 3))
    for t2 in (10, 15, 25):
        for s2 in (0, 2):
            row(f"half at +5%, rest to +{t2}% or {s2:+d}%", lambda r, e, a=t2, b=s2: ladder(r, e, 5, a, b))
    row("scale in: half now, half after 20 s if +0.3%", lambda r, e: scale_in(r, e))
    row("scale in: half now, half after 20 s if +1%", lambda r, e: scale_in(r, e, confirm=1.0))
    row("scale in + half at +5%, rest to +15% or +2%", lambda r, e: 0.5 * scale_in(r, e) + 0.5 * ladder(r, e, 5, 15, 2))


if __name__ == "__main__":
    main()
