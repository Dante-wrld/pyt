"""Does a volume surge with the price turning up pick winners among older tokens? (read-only)

Replays launch_guard_older_ticks.db (one row a minute per token) and, for every token and minute,
asks whether the last 5 minutes' volume is K times its median over the previous 3 hours while the
price has risen over the last 5 minutes. Each trigger (one per token per 24 h) is scored two ways:

  - forward price change after 1, 4 and 12 hours, next to the same for the dip and breakout signals
    old-swing-v1 already uses and for random minutes of the same tokens;
  - the old-swing exit rules replayed on the minute prices (checkpoint floors, 30% disaster stop,
    liquidity exit), marked at the last price when still open.

    python3 scripts/surge_signal_test.py [--k 5] [--rise 1.0]
"""
from __future__ import annotations

import argparse
import bisect
import random
import sqlite3
import statistics as st
from pathlib import Path

from solana_launch_guard.copy_lowliq_shadow import impact_pct
from solana_launch_guard.old_swing_shadow import (
    checkpoint_step,
    entry_signal,
    exit_decision,
    passes_safety,
    typical_move,
)

ROOT = Path(__file__).resolve().parent.parent
ORDER, COST = 10.0, 0.5
COLS = ("at, mint, price, liquidity, chg1h, chg24h, vol5m, top_holders_pct, mint_auth_off, freeze_auth_off")


def load() -> dict[str, list[tuple]]:
    connection = sqlite3.connect(f"file:{ROOT / 'launch_guard_older_ticks.db'}?mode=ro", uri=True)
    series: dict[str, list[tuple]] = {}
    for row in connection.execute(f"SELECT {COLS} FROM older_ticks WHERE price > 0 ORDER BY mint, at"):
        series.setdefault(row[1], []).append(row)
    return series


def signals(rows: list[tuple], kind: str, k: float, rise: float) -> list[int]:
    """Indices of rows where `kind` fires (cooldown 24 h from the trigger)."""
    out, last = [], -1e18
    times = [r[0] for r in rows]
    for i in range(130, len(rows) - 1):
        at = rows[i][0]
        if at - last < 86400 or (rows[i][3] or 0) < 20000:
            continue
        if not passes_safety(rows[i][7], rows[i][8], rows[i][9], 70.0):
            continue
        fire = False
        if kind == "surge":
            j = bisect.bisect_left(times, at - 300)
            vols = [r[6] for r in rows[max(0, bisect.bisect_left(times, at - 3 * 3600)):max(0, bisect.bisect_left(times, at - 600))]
                    if r[6] is not None]
            if len(vols) >= 60 and rows[i][6] is not None and j < i:
                base = st.median(vols)
                fire = base > 0 and rows[i][6] >= k * base and (rows[i][2] / rows[j][2] - 1) * 100 >= rise
        elif kind in ("dip", "breakout"):
            window = rows[max(0, i - 1440): i + 1]
            scale = typical_move([r[4] for r in window])
            if scale is not None:
                fire = entry_signal([r[2] for r in window], scale, rows[i][5]) == kind
        elif kind == "random":
            fire = random.random() < 1 / 400
        if fire:
            out.append(i)
            last = at
    return out


def forward(rows: list[tuple], i: int, hours: float) -> float | None:
    target = rows[i][0] + hours * 3600
    if rows[-1][0] < target:
        return None
    j = bisect.bisect_left([r[0] for r in rows], target)
    return (rows[min(j, len(rows) - 1)][2] / rows[i][2] - 1) * 100


def replay_exit(rows: list[tuple], i: int) -> tuple[float, bool, float]:
    """(return % after costs, closed?, hours held) under the old-swing exit rules."""
    prices = [r[2] for r in rows[max(0, i - 1440): i + 1]]
    scale = typical_move([r[4] for r in rows[max(0, i - 1440): i + 1]]) or 1.0
    liquidity = rows[i][3] or 0
    entry = rows[i][2] * (1 + impact_pct(ORDER, liquidity) / 100) if liquidity > 0 else rows[i][2]
    meta = {"peak": entry, "step_pct": checkpoint_step(scale), "scale": scale, "entered_at": rows[i][0],
            "below": 0, "liquidity": liquidity}
    for r in rows[i + 1:]:
        reason, _ = exit_decision(meta, r[2], entry, now=r[0], liquidity=r[3], stop_pct=30.0, cost_buffer_pct=1.0,
                                  confirm_cycles=2, liquidity_exit_pct=50.0, max_hold_days=30.0)
        if reason:
            slip = COST + impact_pct(ORDER, liquidity)
            return (r[2] / entry - 1) * 100 - slip, True, (r[0] - rows[i][0]) / 3600
    return (rows[-1][2] / entry - 1) * 100 - COST, False, (rows[-1][0] - rows[i][0]) / 3600


def summarise(name: str, events: list[tuple[list[tuple], int]]) -> None:
    line = f"{name:22s} n={len(events):4d}"
    for hours in (1, 4, 12):
        f = [x for x in (forward(r, i, hours) for r, i in events) if x is not None]
        line += f" | +{hours:>2}h n={len(f):3d} median {st.median(f):+6.2f}% mean {st.mean(f):+6.2f}%" if f else f" | +{hours:>2}h -"
    print(line)
    res = [replay_exit(r, i) for r, i in events]
    if res:
        closed = [x for x in res if x[1]]
        print(f"{'':22s} old-swing exits: closed {len(closed)}/{len(res)}, "
              f"mean return all {st.mean(x[0] for x in res):+.2f}% (open marked at last price), "
              f"closed mean {st.mean(x[0] for x in closed) if closed else float('nan'):+.2f}%, "
              f"wins {sum(x[0] > 0 for x in res)}/{len(res)}, worst {min(x[0] for x in res):+.0f}%")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--k", type=float, default=5.0)
    parser.add_argument("--rise", type=float, default=1.0)
    args = parser.parse_args()
    random.seed(7)
    series = load()
    span = max(r[-1][0] for r in series.values()) - min(r[0][0] for r in series.values())
    print(f"{len(series)} tokens, {sum(map(len, series.values()))} minute rows over {span / 3600:.1f} hours")
    for kind, k in (("surge", args.k), ("surge", 3.0), ("surge", 8.0), ("dip", 0), ("breakout", 0), ("random", 0)):
        ev = [(rows, i) for rows in series.values() for i in signals(rows, kind, k, args.rise)]
        summarise(f"{kind}{f' x{k:g}' if kind == 'surge' else ''}", ev)


if __name__ == "__main__":
    main()
