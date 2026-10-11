"""Replay of the late-entry screen: price check against a pool-SOL check (read-only).

grad-late-v1 buys 75 s after graduation and skips a token whose price is more than 3% under its price at
the 30 s mark. Rug pulls drain the pool, so the pool's SOL reserve is another signal measured at the same
two moments. For every graduation we traded early (grad-shadow/take/solo), this replays a 75 s buy with the
plain +5%/-1%/10-minute exit under: no screen, the price screen, a pool-SOL screen (skip if the pool's SOL is
down X% since ~30 s) and both, with the halves of the sample shown. Costs: 1.2% flat per round trip.

    python3 scripts/late_screen_replay.py
"""
from __future__ import annotations

import json
import sqlite3
import statistics as st
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COST = 1.2
ts = lambda s: datetime.fromisoformat(s).timestamp()   # noqa: E731


def load():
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
    pool = sqlite3.connect(f"file:{ROOT / 'launch_guard_pool_ticks.db'}?mode=ro", uri=True)
    first_tick = pool.execute("SELECT MIN(at) FROM pool_ticks").fetchone()[0]
    out = []
    for mint in mints:
        g = grad.get(mint)
        if not g or g < first_tick:
            continue
        prices = [(a - g, p) for a, p in fast.execute(
            "SELECT at, price FROM jup_prices WHERE mint=? AND at BETWEEN ? AND ? ORDER BY at", (mint, g + 10, g + 1500))]
        a30 = pool.execute("SELECT quote_reserve FROM pool_ticks WHERE mint=? AND at BETWEEN ? AND ? ORDER BY at LIMIT 1",
                           (mint, g + 18, g + 40)).fetchone()
        a75 = pool.execute("SELECT quote_reserve FROM pool_ticks WHERE mint=? AND at BETWEEN ? AND ? ORDER BY at DESC LIMIT 1",
                           (mint, g + 55, g + 75)).fetchone()
        if len(prices) < 40 or not a30 or not a75 or not a30[0]:
            continue
        out.append({"g": g, "prices": prices, "pool_chg": (a75[0] / a30[0] - 1) * 100})
    return sorted(out, key=lambda r: r["g"])


def at_or_after(prices, t):
    return next(((a, p) for a, p in prices if a >= t), None)


def buy_at_75(token, price_drop_pct=None, pool_drop_pct=None):
    """Return % result after costs for a 75 s buy, 'skip', or None when there is no price."""
    prices = token["prices"]
    ref, entry = at_or_after(prices, 30), at_or_after(prices, 75)
    if not ref or not entry:
        return None
    if price_drop_pct is not None and (entry[1] / ref[1] - 1) * 100 < -price_drop_pct:
        return "skip"
    if pool_drop_pct is not None and token["pool_chg"] < -pool_drop_pct:
        return "skip"
    t0, p0 = entry
    for a, p in prices:
        if a <= t0:
            continue
        gain = (p / p0 - 1) * 100
        if gain >= 5.0 or gain <= -1.0 or a - t0 >= 600:
            return gain - COST
    return (prices[-1][1] / p0 - 1) * 100 - COST


def main() -> None:
    tokens = load()
    half = len(tokens) // 2
    print(f"{len(tokens)} graduations with prices and pool data from the recorder\n")
    print(f"{'screen at the 75 s buy':44s} {'bought':>6s} {'skipped':>7s} {'net $@10':>9s} {'earlier half':>12s} {'later half':>10s} {'rugs':>5s} {'winners skipped':>15s}")
    base = [buy_at_75(t) for t in tokens]

    def row(name, **kw):
        res = [buy_at_75(t, **kw) for t in tokens]
        bought = [r for r in res if r not in (None, "skip")]
        net = lambda sel: sum(r for r in sel if r not in (None, "skip")) / 10   # noqa: E731
        skipped_wins = sum(1 for r, b in zip(res, base) if r == "skip" and b not in (None, "skip") and b > 0)
        print(f"{name:44s} {len(bought):6d} {sum(r == 'skip' for r in res):7d} {net(res):+9.2f} {net(res[:half]):+12.2f} "
              f"{net(res[half:]):+10.2f} {sum(r <= -20 for r in bought):5d} {skipped_wins:15d}")

    row("no screen")
    row("price screen (down 3% since 30 s) - current", price_drop_pct=3)
    for x in (0.25, 0.5, 1.0, 2.0):
        row(f"pool-SOL screen (down {x:g}% since 30 s)", pool_drop_pct=x)
    for x in (0.5, 1.0):
        row(f"price 3% + pool-SOL {x:g}% (both)", price_drop_pct=3, pool_drop_pct=x)
    rugs = [t for t, b in zip(tokens, base) if b not in (None, "skip") and b <= -20]
    caught = sum(1 for t in rugs if buy_at_75(t, price_drop_pct=3) == "skip")
    caught_pool = sum(1 for t in rugs if buy_at_75(t, pool_drop_pct=0.5) == "skip")
    both = sum(1 for t in rugs if buy_at_75(t, price_drop_pct=3, pool_drop_pct=0.5) == "skip")
    print(f"\nof the {len(rugs)} rugs a 75 s buy would still hit with no screen: price screen skips {caught}, "
          f"pool-SOL screen (0.5%) skips {caught_pool}, both skip {both}")
    print(f"median pool-SOL change +30 s to +75 s across all tokens: {st.median(t['pool_chg'] for t in tokens):+.2f}%")


if __name__ == "__main__":
    main()
