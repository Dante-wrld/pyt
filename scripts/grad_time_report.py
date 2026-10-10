"""Does the time of day change how the graduation trade does? (read-only)

Reads grad-shadow-v1's closed trades (every fitting graduation, no cash or slot limit, +5% take
and -1% stop) and the entry log that carries each one's burst count, and prints, by local hour
and by part of the day: trades, wins, win rate, net P&L at $10 and big losses (-20% or worse),
for all entries and for the ones grad-solo would have taken (no other fitting graduation in the
2 minutes before). The graduation rate per hour is printed alongside, so a bad hour can be told
apart from a busy one.

    python3 scripts/grad_time_report.py [--since 2026-10-09T00:00]
"""
from __future__ import annotations

import argparse
import collections
import json
import statistics as st
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PH = timezone(timedelta(hours=-7))
PARTS = (("night 00-06", 0, 6), ("morning 06-11", 6, 11), ("midday 11-15", 11, 15),
         ("afternoon 15-19", 15, 19), ("evening 19-24", 19, 24))


def load(since: float) -> list[dict]:
    book = json.loads((ROOT / "launch_guard_grad_shadow_capital.json").read_text())
    trades = [t for t in book["agents"]["grad-shadow-v1"]["completed_trades"]
              if not (t["return_pct"] > 100 and t.get("holding_seconds", 1e9) < 120)]   # stale-price fakes
    bursts: dict[tuple[str, int], int] = {}
    try:
        for line in (ROOT / "launch_guard_entry_context.jsonl").read_text().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("agent") == "grad-shadow-v1":
                bursts[(row["mint"], int(datetime.fromisoformat(row["at"]).timestamp() // 120))] = int(
                    row.get("fit_graduations_prior_2min") or 0)
    except OSError:
        pass
    rows = []
    for trade in trades:
        opened = datetime.fromisoformat(trade["opened_at"]).astimezone(PH)
        if opened.timestamp() < since:
            continue
        prior = bursts.get((trade["mint"], int(opened.timestamp() // 120)))
        rows.append({"at": opened, "ret": trade["return_pct"], "pnl": trade["realized_pnl_usd"], "burst": prior})
    return sorted(rows, key=lambda r: r["at"])


def graduations_per_hour(since: float) -> dict[str, int]:
    counts: collections.Counter[str] = collections.Counter()
    try:
        for line in (ROOT / "launch_guard_graduations.jsonl").read_text().splitlines():
            try:
                at = float(json.loads(line)["at"])
            except (ValueError, KeyError):
                continue
            if at >= since:
                counts[datetime.fromtimestamp(at, PH).strftime("%m-%d %H")] += 1
    except OSError:
        pass
    return counts


def line(label: str, group: list[dict]) -> str:
    if not group:
        return f"  {label:18s} no trades"
    wins = sum(r["ret"] > 0 for r in group)
    return (f"  {label:18s} trades {len(group):3d} | wins {wins:3d} ({wins / len(group):4.0%}) | net ${sum(r['pnl'] for r in group):+7.2f}"
            f" | avg {st.mean(r['ret'] for r in group):+6.2f}% | big losses {sum(r['ret'] <= -20 for r in group)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--since", default=None, help="only trades opened after this local ISO time, e.g. 2026-10-09T00:00")
    args = parser.parse_args()
    since = datetime.fromisoformat(args.since).replace(tzinfo=PH).timestamp() if args.since else 0.0
    rows = load(since)
    if not rows:
        print("no grad-shadow trades yet")
        return
    solo = [r for r in rows if r["burst"] == 0]
    days = (rows[-1]["at"] - rows[0]["at"]).total_seconds() / 3600
    print(f"grad-shadow-v1: {len(rows)} trades over {days:.1f} h ({rows[0]['at']:%a %m-%d %H:%M} to {rows[-1]['at']:%a %m-%d %H:%M}); "
          f"{len(solo)} would have passed grad-solo's burst rule\n")
    grads = graduations_per_hour(rows[0]["at"].timestamp() - 3600)
    print("by local hour (all entries | grad-solo's entries only):")
    for hour in range(24):
        group = [r for r in rows if r["at"].hour == hour]
        if not group:
            continue
        sub = [r for r in group if r["burst"] == 0]
        per_hour = [v for k, v in grads.items() if int(k[6:]) == hour]
        rate = f"{st.mean(per_hour):.0f} graduations/h" if per_hour else ""
        print(f"{hour:02d}:00 {line('all', group)[2:]}\n      {line('solo-type', sub)[2:]}  [{rate}]")
    print("\nby part of the day:")
    for name, lo, hi in PARTS:
        group = [r for r in rows if lo <= r["at"].hour < hi]
        print(line(name + " (all)", group))
        print(line(name + " (solo)", [r for r in group if r["burst"] == 0]))
    print("\nall hours: " + line("all", rows).strip())
    print("           " + line("solo-type", solo).strip())


if __name__ == "__main__":
    main()
