"""Offline exit study. Freeze the cutoff before collecting new outcomes.

python -m solana_launch_guard.holdout launch_guard_outcomes.db launch ACCEPTED \
    --cutoff 1800000000

Cutoff is Unix seconds. Use raw quotes to avoid future-dependent flip cleaning.
Compare the default LadderRules with two tighter stops and an early partial.
No wallet settings are loaded. One first decision per mint, no portfolio limits.
"""

import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from statistics import fmean

from .evaluation import (
    CostModel,
    LadderRules,
    Observation,
    TrackedDecision,
    bootstrap_mean_ci,
    entry_observation,
    simulate_ladder_trade,
)

BASE = LadderRules()
OPTIONS = {
    "default": BASE,
    "stop_12": replace(BASE, stop_loss_pct=12),
    "stop_15": replace(BASE, stop_loss_pct=15),
    "half_at_15": replace(BASE, early_take_pct=15),
}
COSTS = (CostModel(), CostModel(slippage_bps_per_side=500))


def cohorts(
    db: sqlite3.Connection, source: str, label: str, cutoff: int
) -> tuple[list[TrackedDecision], list[TrackedDecision], Counter[str]]:
    counts: Counter[str] = Counter()
    train: list[TrackedDecision] = []
    test: list[TrackedDecision] = []
    end = db.execute("SELECT MAX(observed_at) FROM observations").fetchone()[0]
    for mint, at in db.execute(
        "SELECT mint, MIN(decided_at) FROM tracked_decisions "
        "WHERE source=? AND label=? GROUP BY mint ORDER BY 2, mint",
        (source, label),
    ):
        before = at < cutoff
        # Require the entire potential holding window, even for early exits.
        deadline = at + BASE.max_entry_lag_seconds + BASE.max_hold_seconds
        if before and deadline >= cutoff:
            counts["purged"] += 1
            continue
        if end is None or deadline > end:
            counts["immature"] += 1
            continue
        rows = db.execute(
            "SELECT observed_at, price_usd, liquidity_usd, found FROM observations "
            "WHERE mint=? AND observed_at BETWEEN ? AND ? ORDER BY observed_at, id",
            (mint, at, deadline),
        )
        path = tuple(Observation(t, p, liq, bool(ok)) for t, p, liq, ok in rows)
        decision = TrackedDecision(source, mint, at, label, (), path)
        if entry_observation(decision, BASE.entry_rules()) is None:
            counts["no_entry_train" if before else "no_entry_test"] += 1
            continue
        (train if before else test).append(decision)
    return train, test, counts


def pnl(
    data: list[TrackedDecision], rules: LadderRules, cost: CostModel
) -> list[float]:
    values = []
    for decision in data:
        trade = simulate_ladder_trade(decision, rules, cost)
        assert trade is not None
        # Stress missing follow-up as a full loss, even after partial sales.
        incomplete = "DATA_END" in trade.exit_reason
        values.append(-cost.position_usd if incomplete else trade.pnl_usd)
    return values


def study(train: list[TrackedDecision], test: list[TrackedDecision]) -> dict:
    report: dict = dict(train_n=len(train), test_n=len(test), status="insufficient")
    if len(train) < 100:
        return report
    scores = {
        name: min(fmean(pnl(train, rules, c)) for c in COSTS)
        for name, rules in OPTIONS.items()
    }
    winner = max(scores, key=scores.__getitem__)
    report.update(train_worst_mean_usd=scores, selected=winner)
    if winner == "default" or scores[winner] <= 0:
        return dict(report, status="no_train_candidate")
    if len(test) < 100:
        return report
    results = []
    passed = True
    for cost in COSTS:
        base = pnl(test, BASE, cost)
        candidate = pnl(test, OPTIONS[winner], cost)
        delta = [a - b for a, b in zip(candidate, base, strict=True)]
        ci = bootstrap_mean_ci(candidate)
        improvement = bootstrap_mean_ci(delta)
        assert ci and improvement
        passed &= ci[0] > 0 and improvement[0] > 0
        results.append({
            "slippage_bps_per_side": cost.slippage_bps_per_side,
            "baseline_mean_usd": fmean(base),
            "candidate_mean_usd": fmean(candidate),
            "candidate_ci95": ci,
            "paired_gain_ci95": improvement,
        })
    return dict(report, test=results, status="paper_only" if passed else "failed")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db", type=Path)
    parser.add_argument("source")
    parser.add_argument("label")
    parser.add_argument("--cutoff", type=int, required=True)
    args = parser.parse_args()
    uri = args.db.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        train, test, counts = cohorts(db, args.source, args.label, args.cutoff)
    result = study(train, test)
    result.update(excluded=counts, cutoff=args.cutoff, source=args.source,
                  label=args.label)
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
