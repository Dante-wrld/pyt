"""Offline descriptive replay: python -m solana_launch_guard.signal_audit signals.db

Use export_signals.py output. This is not a holdout verdict or wallet P&L.
First recorded signal per mint wins before entry filtering. Ties use source_id.
"""

import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from statistics import median

from .evaluation import CostModel, TrackedDecision, simulate_ladder_trade
from .holdout import BASE, COSTS, OPTIONS, cohorts, pnl


def describe(data: list[TrackedDecision]) -> dict:
    gaps = []
    stops = []
    severe: Counter[str] = Counter()
    exits: Counter[str] = Counter()
    marked = 0.0
    for d in data:
        trade = simulate_ladder_trade(d, BASE, COSTS[0])
        assert trade is not None
        marked += trade.pnl_usd
        exits[trade.exit_reason] += 1
        if trade.exit_reason == "STOP_LOSS":
            ratio = trade.exit_price / trade.entry_price
            stops.append(100 * (ratio - 1))
            if ratio <= 0.1:
                severe[d.label] += 1
        for obs in d.observations:
            if obs.observed_at > trade.entered_at and obs.usable(
                BASE.min_exit_liquidity_usd
            ):
                gaps.append(obs.observed_at - trade.entered_at)
                break
    return {
        "entries": len(data),
        "wins": sum(v > 0 for v in pnl(data, BASE, COSTS[0])),
        "exits": exits,
        "missing_usable_followup": len(data) - len(gaps),
        "median_next_usable_seconds": median(gaps) if gaps else None,
        "median_stop_move_pct": median(stops) if stops else None,
        "stop_drops_at_least_90pct": severe,
        "baseline_last_mark_usd": marked,
        "incomplete_as_full_loss_usd": {
            name: {
                scenario: sum(pnl(data, rules, cost))
                for scenario, cost in zip(
                    ("free", "300bps", "500bps"),
                    (CostModel(5, 0, 0, 0), *COSTS),
                    strict=True,
                )
            }
            for name, rules in OPTIONS.items()
        },
    }


def audit(db: sqlite3.Connection) -> dict:
    first = {}
    for mint, at, label in db.execute(
        "SELECT mint, decided_at, label FROM tracked_decisions WHERE source='signal' "
        "ORDER BY decided_at, source_id"
    ):
        first.setdefault(mint, (at, label))
    selected = []
    groups = {}
    for source, label, n in db.execute(
        "SELECT source,label,COUNT(*) FROM tracked_decisions GROUP BY source,label"
    ):
        _, data, _ = cohorts(db, source, label, 0)
        groups[f"{source}:{label}"] = dict(describe(data), decisions=n)
        if source == "signal":
            selected.extend(
                d for d in data if first[d.mint] == (d.decided_at, label)
            )
    return {
        "first_signal": dict(describe(selected), unique_mints=len(first)),
        "overlapping_groups": groups,
        "first_by_label": {
            label: describe([d for d in selected if d.label == label])
            for label in sorted({d.label for d in selected})
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db", type=Path)
    args = parser.parse_args()
    uri = args.db.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        print(json.dumps(audit(db), indent=2, allow_nan=False))
