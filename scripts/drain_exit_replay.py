"""Would a sub-second exit on the pool's own reserves have saved a rugged trade? (read-only)

The 5-second Jupiter polling the books use sees a pull as one reading. The pool recorder (pool_ticks.py) sees
every reserve update from +20 s after graduation. For each graduation traded early by grad-shadow/take/solo,
this replays a buy at BUY_AT seconds after graduation (skipping a token already down 3% since 30 s) with the
+5% take and -1% stop checked on every tick, and then adds a drain rule: sell once the pool's SOL is
DRAIN% under its high since the buy, filling at the first tick LATENCY seconds later. Costs 1.2%.

    python3 scripts/drain_exit_replay.py [--buy-at 75]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import statistics as st
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COST = 1.2


def load(buy_at: float):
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
    pool = sqlite3.connect(f"file:{ROOT / 'launch_guard_pool_ticks.db'}?mode=ro", uri=True)
    first = pool.execute("SELECT MIN(at) FROM pool_ticks").fetchone()[0]
    out = []
    for mint in mints:
        g = grad.get(mint)
        if not g or g < first:
            continue
        ticks = pool.execute("SELECT at, quote_reserve, price_sol FROM pool_ticks WHERE mint=? AND at BETWEEN ? AND ? "
                             "ORDER BY at", (mint, g + 15, g + 900)).fetchall()
        ref = next((t for t in ticks if t[0] >= g + 30), None)
        buy = next((t for t in ticks if t[0] >= g + buy_at), None)
        if len(ticks) < 60 or not ref or not buy or buy[2] <= 0:
            continue
        if (buy[2] / ref[2] - 1) * 100 < -3:
            continue                                    # the late screen: already down since 30 s
        out.append((g, ticks, buy))
    return sorted(out, key=lambda r: r[0])


def run(ticks, buy, drain=None, latency=0.0):
    t0, q0, p0 = buy
    hi = q0
    trigger = None
    for i, (at, q, p) in enumerate(ticks):
        if at <= t0:
            continue
        gain = (p / p0 - 1) * 100
        if gain >= 5 or gain <= -1:
            return gain - COST
        hi = max(hi, q)
        if drain is not None and trigger is None and q <= hi * (1 - drain / 100):
            trigger = at
        if trigger is not None and at >= trigger + latency:
            return (p / p0 - 1) * 100 - COST
        if at - t0 >= 600:
            return gain - COST
    return (ticks[-1][2] / p0 - 1) * 100 - COST


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--buy-at", type=float, default=75.0)
    args = parser.parse_args()
    data = load(args.buy_at)
    half = len(data) // 2
    print(f"{len(data)} graduations; buy {args.buy_at:g} s after graduation; exits checked on every pool tick\n")
    print(f"{'exit rule':42s} {'net $@10':>9s} {'earlier':>8s} {'later':>8s} {'rugs':>5s} {'avg rug loss':>12s} {'worst':>7s}")

    def row(name, **kw):
        res = [run(t, b, **kw) for g, t, b in data]
        rugs = [r for r in res if r <= -20]
        print(f"{name:42s} {sum(res) / 10:+9.2f} {sum(res[:half]) / 10:+8.2f} {sum(res[half:]) / 10:+8.2f} {len(rugs):5d} "
              f"{(st.mean(rugs) if rugs else 0):+11.1f}% {min(res):+7.1f}")

    row("take +5% / stop -1% on every tick")
    for drain in (3, 5, 8, 15):
        for latency in (0.0, 1.0, 3.0):
            row(f"+ drain {drain}% under the high, {latency:g} s delay", drain=drain, latency=latency)


if __name__ == "__main__":
    main()
