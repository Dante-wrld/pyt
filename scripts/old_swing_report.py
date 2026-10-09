"""How is old-swing-v1 doing, by entry signal and by the token's age? (read-only)

Reads the old-swing-v1 book and its meta file (signal, age band, scale, checkpoint step per entry)
and prints, for every signal x age band and for each overall: entries, how many are closed and
open, closed wins and win rate, mean closed return, average days held, the open positions' mean
unrealized return (marked at their last price in the book), and the closed net P&L at $10.

    python3 scripts/old_swing_report.py
"""
from __future__ import annotations

import collections
import json
import statistics as st
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    book = json.loads((ROOT / "launch_guard_old_swing_capital.json").read_text())["agents"]["old-swing-v1"]
    try:
        meta = json.loads((ROOT / "launch_guard_old_swing_meta.json").read_text())
    except (OSError, ValueError):
        meta = {}
    closed = book.get("completed_trades", [])
    open_positions = book.get("positions", {})
    rows = []
    for trade in closed:
        info = meta.get(trade["mint"], {})
        held = (datetime.fromisoformat(trade["closed_at"]) - datetime.fromisoformat(trade["opened_at"])).total_seconds() / 86400
        rows.append({"mode": info.get("mode", "?"), "band": info.get("band", "?"), "ret": trade["return_pct"],
                     "pnl": trade["realized_pnl_usd"], "days": held, "open": False})
    for mint, position in open_positions.items():
        info = meta.get(mint, {})
        rows.append({"mode": info.get("mode", "?"), "band": info.get("band", "?"),
                     "ret": float(position.get("return_pct") or 0), "pnl": 0.0, "days": 0.0, "open": True})
    if not rows:
        print("old-swing-v1: no entries yet")
        return
    print(f"old-swing-v1: {len(closed)} closed, {len(open_positions)} open\n")
    groups: dict[tuple[str, str], list[dict]] = collections.defaultdict(list)
    for row in rows:
        groups[(row["mode"], row["band"])].append(row)
        groups[(row["mode"], "ALL")].append(row)
        groups[("ALL", row["band"])].append(row)
        groups[("ALL", "ALL")].append(row)
    print(f"{'signal':9s} {'age':7s} {'entries':>7s} {'closed':>6s} {'wins':>8s} {'mean closed':>11s} {'avg days':>8s} {'open':>5s} {'open mean':>9s} {'closed $':>9s}")
    for key in sorted(groups, key=lambda k: (k[0] != "ALL", k[0], k[1] != "ALL", k[1])):
        group = groups[key]
        done = [r for r in group if not r["open"]]
        still = [r for r in group if r["open"]]
        wins = sum(r["ret"] > 0 for r in done)
        print(f"{key[0]:9s} {key[1]:7s} {len(group):7d} {len(done):6d} {f'{wins}/{len(done)}':>8s} "
              f"{(f'{st.mean(r['ret'] for r in done):+.2f}%' if done else '-'):>11s} "
              f"{(f'{st.mean(r['days'] for r in done):.1f}' if done else '-'):>8s} {len(still):5d} "
              f"{(f'{st.mean(r['ret'] for r in still):+.2f}%' if still else '-'):>9s} {sum(r['pnl'] for r in done):+9.2f}")


if __name__ == "__main__":
    main()
