#!/usr/bin/env python3
"""What if each paper trade had been $50 or $100? (read-only, paper only)

Replays every book's real completed trades at larger sizes in two ways:

  1. Scaled: the real dollar results x (size / the book's size), less the extra price impact that
     size would cost in each trade's pool (0.71 x order / half the pool, each way, beyond what the
     book already charges - the leaders' own fills ran 0.71x of that above the quote).
  2. Full capital: start with 4 slots x the size in cash and no top-ups, take a trade only when a
     slot and the cash are free, and report end equity, return, max drawdown (on realized equity at
     each close), worst trade, best trade, worst day, and what was skipped.

A third section compares each variant with its parent on the same entries and gives a verdict (keep,
watch or retire) using the standing rule: retire a variant that does not beat its parent.

Usage:
  scripts/size_simulation.py                        # run now on whatever the books have
  scripts/size_simulation.py --min-trades 50        # run only once every gating book has 50 trades
  scripts/size_simulation.py --min-trades 50 --quiet-if-not-ready   # cron mode: silent until ready

Exit status 0 when it ran (and wrote the report), 3 when it was not ready.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics as st
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FACTOR = 0.71          # impact = FACTOR x order / (liquidity / 2)
SLOTS = 4

# name, capital file, the book's own trade size, counts toward the "everyone has N trades" gate
BOOKS = [
    ("momentum-take-v1", "launch_guard_momentum_take_capital.json", 10, True),
    ("young-big-v1", "launch_guard_young_big_capital.json", 10, True),
    ("young-trail-v1", "launch_guard_young_trail_capital.json", 10, True),
    ("young-dip-v1", "launch_guard_young_dip_capital.json", 10, True),
    ("young-step-v1", "launch_guard_young_step_capital.json", 10, True),
    ("young-guard-v1", "launch_guard_young_guard_capital.json", 10, True),
    ("young-rebuy-v1", "launch_guard_young_rebuy_capital.json", 10, True),
    ("young-combo-v1", "launch_guard_young_combo_capital.json", 10, False),
    ("young-aged-v1", "launch_guard_young_aged_capital.json", 10, False),
    ("old-swing-v1", "launch_guard_old_swing_capital.json", 10, False),
    ("old-swing-trail-v1", "launch_guard_old_swing_trail_capital.json", 10, False),
    ("hunter-v1", "launch_guard_agent_capital.json", 5, True),
    ("copy-v1", "launch_guard_agent_capital.json", 5, False),
    ("copy-lowliq-v1", "launch_guard_copy_lowliq_capital.json", 5, False),
    ("grad-take-v1", "launch_guard_grad_take_capital.json", 10, False),
    ("grad-solo-v1", "launch_guard_grad_solo_capital.json", 10, False),
    ("grad-shadow-v1", "launch_guard_grad_shadow_capital.json", 10, False),
    ("grad-filter-v1", "launch_guard_grad_filter_capital.json", 10, False),
    ("grad-late-v1", "launch_guard_grad_late_capital.json", 10, False),
    ("grad-combo-v1", "launch_guard_grad_combo_capital.json", 10, False),
    ("grad-trim-v1", "launch_guard_grad_trim_capital.json", 10, False),
    ("grad-trimlite-v1", "launch_guard_grad_trimlite_capital.json", 10, False),
    ("grad-trimbig-v1", "launch_guard_grad_trimbig_capital.json", 10, False),
    ("grad-runner-v1", "launch_guard_grad_runner_capital.json", 10, False),
    ("grad-latepool-v1", "launch_guard_grad_latepool_capital.json", 10, False),
    ("grad-trimcreator-v1", "launch_guard_grad_trimcreator_capital.json", 10, False),
    ("grad-trimlow-v1", "launch_guard_grad_trimlow_capital.json", 10, False),
    ("grad-trimdump-v1", "launch_guard_grad_trimdump_capital.json", 10, False),
    ("grad-trimbigwallet-v1", "launch_guard_grad_trimbigwallet_capital.json", 10, False),
    ("grad-trimquiet-v1", "launch_guard_grad_trimquiet_capital.json", 10, False),
    ("grad-trimboth-v1", "launch_guard_grad_trimboth_capital.json", 10, False),
    ("grad-trimbigpool-v1", "launch_guard_grad_trimbigpool_capital.json", 10, False),
]


def ts(text: str) -> float:
    return datetime.fromisoformat(text).timestamp()


def load_trades(name: str, path: str) -> list[dict]:
    try:
        data = json.loads((ROOT / path).read_text())
    except (OSError, ValueError):
        return []
    return [t for t in data.get("agents", {}).get(name, {}).get("completed_trades", [])
            if not (name.startswith("grad-") and t["return_pct"] > 100
                    and t.get("holding_seconds", 1e9) < 120)]   # stale-price fakes (grad books only)


def liquidity_at(db: sqlite3.Connection, mint: str, t: float) -> float | None:
    row = db.execute(
        "select liquidity_usd from board_samples where mint=? and at between ? and ? and liquidity_usd>0 "
        "order by abs(at-?) limit 1", (mint, t - 120, t + 120, t)).fetchone()
    return row[0] if row else None


def impact_pct(order: float, liquidity: float) -> float:
    return FACTOR * order / (liquidity / 2) * 100


def scaled_total(trades: list[dict], base: float, size: float, liquidities: list[float | None],
                 fallback: float) -> float:
    total = 0.0
    for x, liq in zip(trades, liquidities):
        liq = liq or fallback
        extra = 2 * impact_pct(size, liq) - 2 * impact_pct(base, liq)
        total += (x["realized_pnl_usd"] - x["entry_value_usd"] * extra / 100) * (size / base)
    return total


def full_capital(trades: list[dict], base: float, size: float, liquidities: dict[int, float | None],
                 fallback: float) -> dict:
    capital = SLOTS * size
    cash = capital
    open_pos: list[tuple[float, float, float]] = []
    marks = [capital]
    results: list[float] = []
    day_pnl: dict[str, float] = {}
    taken = skipped = 0
    deployed_peak = 0.0
    order = sorted(range(len(trades)), key=lambda i: ts(trades[i]["opened_at"]))
    for i in order:
        x = trades[i]
        o, c = ts(x["opened_at"]), ts(x["closed_at"])
        for pos in sorted(p for p in open_pos if p[0] <= o):
            open_pos.remove(pos)
            cash += pos[1] + pos[2]
            marks.append(cash + sum(p[1] for p in open_pos))
            day = datetime.fromtimestamp(pos[0]).strftime("%m-%d")
            day_pnl[day] = day_pnl.get(day, 0.0) + pos[2]
        liq = liquidities.get(i) or fallback
        cost = x["entry_value_usd"] * size / base
        extra = 2 * impact_pct(size, liq) - 2 * impact_pct(base, liq)
        result = (x["realized_pnl_usd"] - x["entry_value_usd"] * extra / 100) * (size / base)
        if len(open_pos) >= SLOTS or cash < cost:
            skipped += 1
            continue
        cash -= cost
        open_pos.append((c, cost, result))
        deployed_peak = max(deployed_peak, sum(p[1] for p in open_pos))
        taken += 1
        results.append(result)
    for pos in sorted(open_pos):
        cash += pos[1] + pos[2]
        marks.append(cash)
        day = datetime.fromtimestamp(pos[0]).strftime("%m-%d")
        day_pnl[day] = day_pnl.get(day, 0.0) + pos[2]
    peak, max_dd = marks[0], 0.0
    for e in marks:
        peak = max(peak, e)
        max_dd = max(max_dd, peak - e)
    return {"capital": capital, "end": cash, "pnl": cash - capital, "dd": max_dd,
            "worst": min(results) if results else 0.0, "best": max(results) if results else 0.0,
            "taken": taken, "skipped": skipped, "deployed": deployed_peak,
            "worst_day": min(day_pnl.values()) if day_pnl else 0.0}


# variant -> parent (compared on the same entries); the extra pair is the two runner exits head to head
PARENTS = {
    "young-trail-v1": "young-big-v1",
    "young-step-v1": "young-big-v1",
    "young-guard-v1": "young-big-v1",
    "young-dip-v1": "young-trail-v1",
    "young-rebuy-v1": "young-guard-v1",
}
HEAD_TO_HEAD = [("young-step-v1", "young-guard-v1")]
MATCH_SECONDS = 120


def created_at(name: str, path: str) -> float | None:
    try:
        return ts(json.loads((ROOT / path).read_text())["created_at"])
    except (OSError, ValueError, KeyError):
        return None


def paired_difference(variant: list[dict], parent: list[dict], since: float | None) -> list[float]:
    """One difference (variant minus parent, in dollars) per parent entry since the variant started:
    the variant's matched trade, or 0 when it skipped that entry; plus one per variant trade the
    parent never took (the variant's own extra trades, such as re-buys)."""
    used: set[int] = set()
    diffs: list[float] = []
    variant_open = [ts(x["opened_at"]) for x in variant]
    for pt in parent:
        o = ts(pt["opened_at"])
        if since is not None and o < since:
            continue
        match = None
        for i, vt in enumerate(variant):
            if i not in used and vt["mint"] == pt["mint"] and abs(variant_open[i] - o) <= MATCH_SECONDS:
                match = i
                break
        if match is None:
            diffs.append(0.0 - pt["realized_pnl_usd"])
        else:
            used.add(match)
            diffs.append(variant[match]["realized_pnl_usd"] - pt["realized_pnl_usd"])
    for i, vt in enumerate(variant):
        if i not in used and (since is None or ts(vt["opened_at"]) >= since):
            diffs.append(vt["realized_pnl_usd"])
    return diffs


def bootstrap_ci(values: list[float], draws: int = 4000) -> tuple[float, float]:
    import random

    if not values:
        return 0.0, 0.0
    rng = random.Random(7)
    sums = sorted(sum(rng.choices(values, k=len(values))) for _ in range(draws))
    return sums[int(draws * 0.025)], sums[int(draws * 0.975)]


def verdict(total: float, own_pnl: float, low: float, high: float, n: int) -> str:
    """KEEP / WATCH / NO EDGE YET / RETIRE. n is the variant's trade count (50 is the decision point)."""
    if n < 10:
        return "TOO EARLY"
    if total > 0 and low > 0 and own_pnl > 0:
        return "KEEP - beats its parent"
    if total > 0:
        return ("WATCH - ahead of its parent, not clearly" if own_pnl > 0
                else "WATCH - ahead of its parent but still negative")
    if high < 0:
        return "RETIRE - clearly behind its parent"
    if n >= 50:
        return "RETIRE - no improvement on its parent at 50 trades"
    return f"NO EDGE YET - behind its parent, not clearly (decide at 50 trades, has {n})"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sizes", type=float, nargs="+", default=[50, 100])
    parser.add_argument("--min-trades", type=int, default=0,
                        help="run only when every gating book has at least this many completed trades")
    parser.add_argument("--quiet-if-not-ready", action="store_true")
    parser.add_argument("--out", default=None, help="report file (default size_simulation_report_<date>.md)")
    args = parser.parse_args()

    books = []
    for name, path, base, gate in BOOKS:
        trades = load_trades(name, path)
        books.append((name, path, base, gate, trades))

    short = [(n, len(t)) for n, _, _, g, t in books if g and len(t) < args.min_trades]
    if short:
        if not args.quiet_if_not_ready:
            print(f"NOT READY: every book needs {args.min_trades} trades; still short:")
            for n, c in short:
                print(f"  {n}: {c}/{args.min_trades}")
        return 3

    db = sqlite3.connect(f"file:{ROOT / 'launch_guard.db'}?mode=ro", uri=True)
    lines: list[str] = []
    emit = lambda s="": lines.append(s)
    emit(f"# Paper trades at larger sizes - {datetime.now():%Y-%m-%d %H:%M}")
    emit()
    emit("Trade counts: " + ", ".join(f"{n} {len(t)}" for n, _, _, _, t in books if t))
    emit()
    prepared = []
    for name, path, base, gate, trades in books:
        if not trades:
            continue
        liqs = [liquidity_at(db, x["mint"], ts(x["opened_at"])) for x in trades]
        known = [l for l in liqs if l]
        fallback = st.median(known) if known else 20000.0
        prepared.append((name, base, trades, liqs, fallback, len(known)))

    emit("## Scaled: the real dollar results at the larger size, less the extra price impact")
    emit()
    head = "| Book | Trades | Pool known | Actual (at its own size) | " + " | ".join(f"${s:g}/trade" for s in args.sizes) + " |"
    emit(head)
    emit("|" + "---|" * (4 + len(args.sizes)))
    for name, base, trades, liqs, fallback, nknown in prepared:
        actual = sum(x["realized_pnl_usd"] for x in trades)
        cells = " | ".join(f"${scaled_total(trades, base, s, liqs, fallback):+,.2f}" for s in args.sizes)
        emit(f"| {name} | {len(trades)} | {nknown} | ${actual:+,.2f} (${base:g}) | {cells} |")
    for size in args.sizes:
        emit()
        emit(f"## Full capital at ${size:g} per trade ({SLOTS} slots, start ${SLOTS * size:,.0f}, no top-ups)")
        emit()
        emit("| Book | End equity | P&L | Return | Max drawdown | % of start | Worst trade | Best trade | Worst day | Taken / skipped | Peak deployed |")
        emit("|---|---|---|---|---|---|---|---|---|---|---|")
        for name, base, trades, liqs, fallback, _ in prepared:
            r = full_capital(trades, base, size, dict(enumerate(liqs)), fallback)
            emit(f"| {name} | ${r['end']:,.0f} | ${r['pnl']:+,.0f} | {r['pnl'] / r['capital']:+.0%} | ${r['dd']:,.0f} | "
                 f"{r['dd'] / r['capital']:.0%} | ${r['worst']:+,.0f} | ${r['best']:+,.0f} | ${r['worst_day']:+,.0f} | "
                 f"{r['taken']} / {r['skipped']} | ${r['deployed']:,.0f} |")
    emit()
    emit("## Each variant against its parent, on the same entries (dollars at each book's own size)")
    emit()
    emit("Difference = the variant's result minus the parent's, one value per parent entry since the variant "
         "started (0 when the variant skipped it) plus the variant's own extra trades. The range is a 95% bootstrap interval.")
    emit()
    emit("| Variant | Parent | Entries compared | Variant's own P&L | Parent P&L (same period) | Difference | 95% range | Verdict |")
    emit("|---|---|---|---|---|---|---|---|")
    by_name = {n: (path, t) for n, path, _, _, t in books}

    def compare(vname: str, pname: str) -> None:
        vpath, vtrades = by_name[vname]
        ppath, ptrades = by_name[pname]
        if not vtrades or not ptrades:
            return
        since = created_at(vname, vpath)
        diffs = paired_difference(vtrades, ptrades, since)
        parent_pnl = sum(x["realized_pnl_usd"] for x in ptrades if since is None or ts(x["opened_at"]) >= since)
        own = sum(x["realized_pnl_usd"] for x in vtrades)
        total = sum(diffs)
        low, high = bootstrap_ci(diffs)
        emit(f"| {vname} | {pname} | {len(diffs)} | ${own:+,.2f} | ${parent_pnl:+,.2f} | ${total:+,.2f} | "
             f"${low:+,.2f} to ${high:+,.2f} | {verdict(total, own, low, high, len(vtrades))} |")

    for vname, pname in PARENTS.items():
        compare(vname, pname)
    for vname, pname in HEAD_TO_HEAD:
        compare(vname, pname)
    emit()
    emit("Rule (standing): retire a variant that does not beat its parent after the costs the books model, or is "
         "negative with no improvement from its last two changes; keep the best two as finalists. Verdicts need "
         "at least 10 variant trades and are only a guide: the intervals are wide at these sample sizes.")
    emit()
    emit("Assumptions: the real books' trade timing; impact = 0.71 x order / half the pool each way beyond what the book "
         "already charges (momentum and young books a flat 1.2%, hunter and copy none); a trade is skipped when no slot "
         "or cash is free; the books' real entries and exits do not change with size.")
    report = "\n".join(lines)
    out = Path(args.out) if args.out else ROOT / f"size_simulation_report_{datetime.now():%Y%m%d_%H%M}.md"
    out.write_text(report + "\n")
    print(report)
    print(f"\nReport written to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
