"""Offline expanding-window prediction of a 20% net loss on first signals.

Run python -m solana_launch_guard.loss_forecast FILE.db [FILE.db ...].
Each file trains independently. Scores use only earlier complete holding
windows. Retrospective comparisons are exploratory, not fraud classifications.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from statistics import fmean, pstdev

from .evaluation import entry_observation, simulate_ladder_trade
from .holdout import BASE, COSTS, cohorts

FLOW = re.compile(r"([0-9]+) five-minute trades and a ([0-9]+(?:\.[0-9]+)?) buy/sell ratio")
WINDOW = BASE.max_hold_seconds + BASE.max_entry_lag_seconds
MIN_HISTORY = 30


@dataclass(frozen=True)
class Example:
    at: float
    liquidity: float
    lag: float
    flow: tuple[float, float] | None
    net: float
    stress: float

    @property
    def loss(self) -> bool:
        return self.net <= -0.2 * COSTS[0].position_usd

    def features(self, use_flow: bool) -> list[float]:
        values = [math.log(self.liquidity), math.log1p(self.lag)]
        if use_flow and self.flow is not None:
            values.extend(math.log1p(x) for x in self.flow)
        return values


def examples(db: sqlite3.Connection) -> tuple[list[Example], Counter]:
    first = {}
    for mint, at, label, reasons in db.execute(
        "SELECT mint, decided_at, label, reasons_json FROM tracked_decisions "
        "WHERE source='signal' ORDER BY decided_at, source_id"
    ):
        first.setdefault(mint, (at, label, reasons))
    stats = Counter(unique_tokens=len(first))
    rows = []
    for label in sorted({v[1] for v in first.values()}):
        _, decisions, _ = cohorts(db, "signal", label, 0)
        for d in decisions:
            at, original, reasons = first[d.mint]
            if (at, original) != (d.decided_at, d.label):
                continue
            entry = entry_observation(d, BASE.entry_rules())
            assert entry is not None
            quote = entry[1]
            trade = simulate_ladder_trade(d, BASE, COSTS[0])
            stress = simulate_ladder_trade(d, BASE, COSTS[1])
            assert trade and stress
            if "DATA_END" in trade.exit_reason or "DATA_END" in stress.exit_reason:
                stats["incomplete"] += 1
                continue
            match = FLOW.search(reasons or "")
            flow = (float(match[1]), float(match[2])) if match else None
            rows.append(Example(at, float(quote.liquidity_usd or 0),
                                quote.observed_at - at, flow,
                                trade.pnl_usd, stress.pnl_usd))
    stats["complete"] = len(rows)
    stats["no_mature_entry"] = len(first) - len(rows) - stats["incomplete"]
    return sorted(rows, key=lambda r: r.at), stats


def logistic(history: list[Example], current: Example) -> float:
    """L2-regularized logistic model with training-only scaling."""
    use_flow = current.flow is not None and all(x.flow for x in history)
    matrix = [x.features(use_flow) for x in history]
    centers = [fmean(col) for col in zip(*matrix)]
    scales = [pstdev(col) or 1 for col in zip(*matrix)]

    def scale(row):
        return [1.0] + [max(-5, min(5, (v - m) / s))
                        for v, m, s in zip(row, centers, scales, strict=True)]

    weights = [0.0] * (1 + len(centers))

    def predict(row):
        score = sum(a * b for a, b in zip(row, weights, strict=True))
        return 1 / (1 + math.exp(-max(-40, min(40, score))))

    inputs = [scale(row) for row in matrix]
    for _ in range(80):
        errors = [predict(row) - obs.loss for row, obs in zip(inputs, history, strict=True)]
        for j, column in enumerate(zip(*inputs)):
            gradient = fmean(x * e for x, e in zip(column, errors, strict=True))
            weights[j] -= 0.3 * (gradient + (0.1 * weights[j] if j else 0))
    return predict(scale(current.features(use_flow)))


def walk(rows: list[Example]):
    for current in rows:
        history = [r for r in rows if r.at + WINDOW < current.at]
        if len(history) >= MIN_HISTORY and len({r.loss for r in history}) == 2:
            yield current, logistic(history, current), fmean(r.loss for r in history)


def metrics(pairs):
    flagged = [r for r, flag in pairs if flag]
    kept = [r for r, flag in pairs if not flag]
    return {
        "flagged": len(flagged),
        "severe_flagged": sum(r.loss for r in flagged),
        "winners_skipped": sum(r.net > 0 for r in flagged),
        "kept": len(kept),
        "severe_kept": sum(r.loss for r in kept),
        "net_usd": round(sum(r.net for r in kept), 4),
        "stress_usd": round(sum(r.stress for r in kept), 4),
    }


def evaluate(path: Path) -> dict:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        rows, counts = examples(db)
    predictions = list(walk(rows))
    result = {"file": path.name, "coverage": dict(counts), "tested": len(predictions)}
    if not predictions:
        return result
    result.update(
        with_flow=sum(r.flow is not None for r, _, _ in predictions),
        baseline=metrics([(r, False) for r, _, _ in predictions]),
        model=metrics([(r, p >= 0.5) for r, p, _ in predictions]),
        liquidity=metrics([(r, r.liquidity < 20000) for r, _, _ in predictions]),
        brier=fmean((p - r.loss) ** 2 for r, p, _ in predictions),
        historical_rate_brier=fmean((prior - r.loss) ** 2 for r, _, prior in predictions),
    )
    if any(row.flow is not None for row in rows):
        simple = walk([replace(row, flow=None) for row in rows])
        result["without_flow"] = metrics([(r, p >= 0.5) for r, p, _ in simple])
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", type=Path, nargs="+")
    args = parser.parse_args()
    print(json.dumps([evaluate(path) for path in args.files], indent=2))
