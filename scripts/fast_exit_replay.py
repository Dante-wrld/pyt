"""Would sub-second exits have saved the grad books' losses? (read-only)

For every grad-take-v1 / grad-solo-v1 trade opened while the pool tick recorder was running
(launch_guard_pool_ticks.db), replays the exit on the pool's own reserve changes instead of the
5-second Jupiter readings the books use, and prints it next to what the book really got:

  - same rules, fast: take +5% / stop -1% / 10 min, checked on every tick;
  - drain rule: also sell the moment the pool's SOL falls DRAIN% (default 8) below its high
    since entry, the start of a pull.

Returns are measured on the pool price from the first tick at or after the book's entry (the
book's fill came from Jupiter, which can differ by a few %), less the same 1.2% cost. A tick is
already the state after a swap, so a drain done in one transaction still shows as one jump:
this measures what a faster watcher could catch, not what it could prevent.

    python3 scripts/fast_exit_replay.py [--drain 8] [--since 2026-10-08T13:17]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import statistics as st
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COST = 1.2
BOOKS = (("grad-take-v1", "launch_guard_grad_take_capital.json"),
         ("grad-solo-v1", "launch_guard_grad_solo_capital.json"))


def ts(text: str) -> float:
    return datetime.fromisoformat(text).timestamp()


def replay(ticks: list[tuple[float, float, float]], start: float, *, take: float = 5.0,
           stop: float = 1.0, hold: float = 600.0, drain: float | None = None) -> tuple[float, float, str] | None:
    """(return %, seconds held, reason) on ticks [(at, price, quote_reserve)] from `start`."""
    path = [t for t in ticks if t[0] >= start]
    if len(path) < 2:
        return None
    _, p0, q0 = path[0]
    high_q = q0
    for at, price, quote in path[1:]:
        gain = (price / p0 - 1) * 100
        high_q = max(high_q, quote)
        if gain >= take:
            return gain - COST, at - start, "take"
        if gain <= -stop:
            return gain - COST, at - start, "stop"
        if drain is not None and quote <= high_q * (1 - drain / 100):
            return gain - COST, at - start, "drain"
        if at - start >= hold:
            return gain - COST, at - start, "hold"
    at, price, _ = path[-1]
    return (price / p0 - 1) * 100 - COST, at - start, "end of data"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--drain", type=float, default=8.0)
    parser.add_argument("--since", default=None, help="only trades opened after this ISO time")
    args = parser.parse_args()
    db = sqlite3.connect(f"file:{ROOT / 'launch_guard_pool_ticks.db'}?mode=ro", uri=True)
    first = db.execute("SELECT MIN(at) FROM pool_ticks").fetchone()[0] or 0
    since = ts(args.since) if args.since else first
    rows = []
    for agent, path in BOOKS:
        trades = json.loads((ROOT / path).read_text())["agents"][agent]["completed_trades"]
        for trade in trades:
            opened = ts(trade["opened_at"])
            if opened < since:
                continue
            ticks = db.execute(
                "SELECT at, price_sol, quote_reserve FROM pool_ticks WHERE mint = ? AND at BETWEEN ? "
                "AND ? ORDER BY at", (trade["mint"], opened - 2, opened + 700)).fetchall()
            fast = replay(ticks, opened)
            drained = replay(ticks, opened, drain=args.drain)
            rows.append((agent, trade, fast, drained, len(ticks)))
    covered = [r for r in rows if r[2] is not None]
    print(f"grad trades since {datetime.fromtimestamp(since):%m-%d %H:%M}: {len(rows)}, "
          f"with pool ticks: {len(covered)}\n")
    print(f"{'book':13s} {'token':9s} {'actual':>8s} | {'fast +5/-1':>16s} | {'fast + drain':>18s} | ticks")
    for agent, trade, fast, drained, n in covered:
        print(f"{agent:13s} {trade['mint'][:8]:9s} {trade['return_pct']:+7.1f}% | "
              f"{fast[0]:+6.1f}% {fast[2]:>5s} {fast[1]:4.0f}s | "
              f"{drained[0]:+6.1f}% {drained[2]:>5s} {drained[1]:4.0f}s | {n}")
    if covered:
        for agent in sorted({r[0] for r in covered}):
            mine = [r for r in covered if r[0] == agent]
            actual = [r[1]["return_pct"] for r in mine]
            print(f"\n{agent}: {len(mine)} trades | actual mean {st.mean(actual):+.2f}% (${sum(actual) / 10:+.2f} at $10)"
                  f" | fast {st.mean(r[2][0] for r in mine):+.2f}% (${sum(r[2][0] for r in mine) / 10:+.2f})"
                  f" | fast + drain {st.mean(r[3][0] for r in mine):+.2f}% (${sum(r[3][0] for r in mine) / 10:+.2f})"
                  f" | big losses actual {sum(a <= -20 for a in actual)}, fast {sum(r[2][0] <= -20 for r in mine)},"
                  f" drain {sum(r[3][0] <= -20 for r in mine)}")


if __name__ == "__main__":
    main()
