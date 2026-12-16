"""Score prospective paper warnings against closed trades, per book.

python scripts/score_pretrade_risk.py launch_guard_grad_trim*capital*.json
"""

import argparse
import json
from collections import Counter
from datetime import datetime
from pathlib import Path


def read_predictions(path):
    predictions = {}
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            try:
                row = json.loads(line)
                risk = row["pretrade_risk"]
                opened = datetime.fromisoformat(row["opened_at"]).timestamp()
                if risk["version"] != 1 or not 0 <= risk["assessed_at"] <= opened:
                    continue
                key = (row["agent"], row["mint"], row["opened_at"])
                predictions.setdefault(key, risk["state"])
            except (ValueError, TypeError, KeyError, OverflowError):
                continue
    return predictions


def score(agent, trades, predictions):
    totals = Counter()
    positions = {}
    closed = set()
    for trade in trades:
        key = (agent, trade["mint"], trade.get("opened_at"))
        cost, pnl = positions.get(key, (0, 0))
        positions[key] = (cost + trade["entry_value_usd"], pnl + trade["realized_pnl_usd"])
        if trade.get("position_closed", True):
            closed.add(key)
    for key in closed:
        cost, pnl = positions[key]
        state = predictions.get(key)
        if state not in ("flagged", "unflagged", "unknown") or cost <= 0:
            totals["unscored"] += 1
            continue
        totals[state] += 1
        if pnl <= -0.2 * cost:
            totals[state + "_loss_ge_20pct"] += 1
        if state == "flagged":
            totals["flagged_winners"] += int(pnl > 0)
            totals["flagged_net_usd"] += pnl
    return dict(totals)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledgers", nargs="+", type=Path)
    parser.add_argument("--context", type=Path, default=Path("launch_guard_entry_context.jsonl"))
    args = parser.parse_args()
    predictions = read_predictions(args.context)
    for ledger in args.ledgers:
        for name, account in json.loads(ledger.read_text())["agents"].items():
            agent = name + "-challenger" if ledger.stem.endswith("_challenger") else name
            print(agent, json.dumps(score(agent, account["completed_trades"], predictions)))
