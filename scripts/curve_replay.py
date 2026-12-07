#!/usr/bin/env python3
"""Replay of the owner's July pattern on the curve-trade recorder: buy on the pump.fun curve, take profit early (read-only).

Why (2026-12-06): the owner's own wallet (969 swaps, Jul-Dec) made money on coins bought on the launch curve, before
graduation (111 coins, 59% won, +$242), first sold 1-24 h after buying, sold in parts (+$508), and lost on coins it never
sold (44 coins, -$481) and on averaging down (-$260). The books buy only after graduation. This asks whether the curve
pattern still works now, on every token the recorder saw.

No hindsight: the recorder stores a token only once its curve passes CURVE_TRADES_MIN_SOL (30 SOL at first, 50 since),
so the entry is the first trade at or over --entry-sol (default 50) and every token that got there is in the data.
The fill is the first trade at least --lag seconds later (default 3). On the curve a holder can always sell at the
curve's price, so every exit below has a price.

Exits (each variant is a combination):
  take: sell half at +TAKE% (0 = off)            stop: sell all at -STOP% from the entry (0 = off)
  graduation: sell what is left at the curve's last price (the pool opens there)
  time: sell what is left after HOURS at the price then (a token that stops trading exits at its last price)
Costs: --cost round trip (default 2.5%: the curve's fee each side plus a little slippage at $10), half on each side.
Scored at $10 a trade, on the earlier 60% and the later 40% of entries (by time) separately.

    python3 scripts/curve_replay.py                      # every token since the recorder started (a few minutes)
    python3 scripts/curve_replay.py --sample 3000        # a random 3,000
    python3 scripts/curve_replay.py --recent-rows 20000  # quick check: tokens in the last 20,000 stored trades
"""
from __future__ import annotations

import argparse
import itertools
import json
import random
import sqlite3
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ORDER_USD = 10.0


@dataclass(frozen=True)
class Rule:
    take: float     # sell half at +take% (0 = off)
    stop: float     # sell all at -stop% (0 = off)
    hours: float    # sell what is left after this long

    def label(self) -> str:
        return (f"half at +{self.take:g}%" if self.take else "no early take") + \
            (f", stop -{self.stop:g}%" if self.stop else ", no stop") + f", out by {self.hours:g} h or graduation"


RULES = [Rule(t, s, h) for t, s, h in itertools.product((0, 25, 50, 100), (0, 20, 35), (1, 6, 24))]


def entry_point(path: Sequence[tuple[float, float, float]], entry_sol: float, lag: float) -> int | None:
    """Index of the fill: the first trade at least `lag` s after the first one at or over `entry_sol` real SOL.
    `path` is (at, price, rsol) in time order."""
    for i, (at, _price, rsol) in enumerate(path):
        if rsol >= entry_sol:
            for j in range(i + 1, len(path)):
                if path[j][0] - at >= lag:
                    return j
            return None
    return None


def simulate(path: Sequence[tuple[float, float, float]], start: int, rule: Rule, graduated_at: float | None,
             cost_pct: float) -> float:
    """Return % after costs of one trade bought at path[start], under `rule`. The curve ends at graduation."""
    t0, p0, _ = path[start]
    half = cost_pct / 2 / 100
    entry = p0 * (1 + half)
    left, got = 1.0, 0.0
    end_at = t0 + rule.hours * 3600
    last_price = p0
    for at, price, _ in path[start + 1:]:
        if graduated_at is not None and at > graduated_at:
            break
        if at > end_at:
            break
        last_price = price
        move = (price / p0 - 1) * 100
        if rule.stop and move <= -rule.stop:
            return (got + left * price * (1 - half)) / entry * 100 - 100
        if rule.take and left == 1.0 and move >= rule.take:
            got += 0.5 * price * (1 - half)
            left = 0.5
    return (got + left * last_price * (1 - half)) / entry * 100 - 100


def load_graduations(path: Path) -> dict[str, float]:
    out: dict[str, float] = {}
    if not path.exists():
        return out
    for line in path.open():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        mint, at = row.get("mint"), row.get("at")
        if mint and at and (mint not in out or at < out[mint]):
            out[mint] = float(at)
    return out


def token_path(db: sqlite3.Connection, mint: str) -> list[tuple[float, float, float]]:
    rows = db.execute("SELECT at, vsol, vtok, rsol FROM curve_trades WHERE mint = ? ORDER BY slot, at", (mint,)).fetchall()
    return [(at, vsol / vtok, rsol) for at, vsol, vtok, rsol in rows if vtok and vsol]


def universe(db: sqlite3.Connection, sample: int | None, recent_rows: int | None, seed: int) -> list[str]:
    if recent_rows:
        top = db.execute("SELECT MAX(rowid) FROM curve_trades").fetchone()[0] or 0
        rows = db.execute("SELECT DISTINCT mint FROM curve_trades WHERE rowid > ?", (top - recent_rows,)).fetchall()
        return [r[0] for r in rows]
    mints = [r[0] for r in db.execute("SELECT mint FROM curve_tokens WHERE persisted = 1 ORDER BY first_at")]
    if sample and sample < len(mints):
        random.Random(seed).shuffle(mints)
        mints = mints[:sample]
    return mints


def score(results: Iterable[tuple[float, float]]) -> dict[str, float]:
    """results: (entry time, return %) -> trades, win rate, average %, P&L at $10, big losses (-50% or worse)."""
    rets = [r for _, r in results]
    n = len(rets)
    return {"n": n, "win": sum(r > 0 for r in rets) / n * 100 if n else 0.0, "avg": sum(rets) / n if n else 0.0,
            "pnl": sum(rets) / 100 * ORDER_USD, "big_losses": sum(r <= -50 for r in rets)}


def run(db: sqlite3.Connection, mints: list[str], grads: dict[str, float], *, entry_sol: float, lag: float,
        cost_pct: float, rules: list[Rule], progress: bool = True) -> tuple[dict[Rule, list[tuple[float, float]]], dict[str, int]]:
    out: dict[Rule, list[tuple[float, float]]] = {r: [] for r in rules}
    stats = {"tokens": 0, "entered": 0, "graduated": 0}
    started = time.time()
    for k, mint in enumerate(mints, 1):
        path = token_path(db, mint)
        stats["tokens"] += 1
        start = entry_point(path, entry_sol, lag)
        if start is None:
            continue
        stats["entered"] += 1
        grad = grads.get(mint)
        if grad is not None and grad >= path[start][0]:
            stats["graduated"] += 1
        else:
            grad = None
        for rule in rules:
            out[rule].append((path[start][0], simulate(path, start, rule, grad, cost_pct)))
        if progress and k % 500 == 0:
            print(f"  {k}/{len(mints)} tokens, {time.time() - started:.0f}s", flush=True)
    return out, stats


def report(out: dict[Rule, list[tuple[float, float]]], stats: dict[str, int], *, entry_sol: float, cost_pct: float) -> str:
    lines = [f"# Curve replay: buy at {entry_sol:g} SOL on the curve, {cost_pct:g}% round trip, ${ORDER_USD:g} a trade", "",
             f"Tokens read {stats['tokens']}, entered {stats['entered']}, graduated after the entry {stats['graduated']} "
             f"({stats['graduated'] / max(stats['entered'], 1) * 100:.0f}%).", ""]
    if not stats["entered"]:
        return "\n".join(lines + ["No entries."])
    rows = []
    for rule, res in out.items():
        res = sorted(res)
        cut = int(len(res) * 0.6)
        a, b, s = score(res[:cut]), score(res[cut:]), score(res)
        rows.append((rule, s, a, b))
    rows.sort(key=lambda x: (not (x[2]["pnl"] > 0 and x[3]["pnl"] > 0), -x[1]["pnl"]))
    good = sum(1 for _, _, a, b in rows if a["pnl"] > 0 and b["pnl"] > 0)
    lines.append(f"{len(rows)} exit rules tried; {good} made money in both the earlier 60% and the later 40%.")
    lines.append("")
    for rule, s, a, b in rows[:10]:
        lines.append(f"- {rule.label()}: P&L ${s['pnl']:+.2f} on {s['n']} trades, win {s['win']:.0f}%, avg {s['avg']:+.1f}%, "
                     f"{s['big_losses']} lost half or more | earlier ${a['pnl']:+.2f}, later ${b['pnl']:+.2f}"
                     + ("" if a["pnl"] > 0 and b["pnl"] > 0 else "  (NOT both halves)"))
    base = next((x for x in rows if x[0] == Rule(0, 0, 24)), None)
    if base:
        lines += ["", f"Plain hold (no take, no stop, out by 24 h or graduation): P&L ${base[1]['pnl']:+.2f}, "
                      f"win {base[1]['win']:.0f}%"]
    lines += ["", "Read it like the books: a rule counts only if it makes money in both halves after costs. Many rules "
              "are tried, so the best one is flattered; a paper book is the real test."]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--entry-sol", type=float, default=50.0)
    parser.add_argument("--lag", type=float, default=3.0)
    parser.add_argument("--cost", type=float, default=2.5)
    parser.add_argument("--sample", type=int)
    parser.add_argument("--recent-rows", type=int)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    db = sqlite3.connect(f"file:{args.root / 'launch_guard_curve_trades.db'}?mode=ro", uri=True, timeout=30)
    grads = load_graduations(args.root / "launch_guard_graduations.jsonl")
    mints = universe(db, args.sample, args.recent_rows, args.seed)
    print(f"{len(mints)} tokens to read, {len(grads)} graduations known", flush=True)
    out, stats = run(db, mints, grads, entry_sol=args.entry_sol, lag=args.lag, cost_pct=args.cost, rules=RULES)
    text = report(out, stats, entry_sol=args.entry_sol, cost_pct=args.cost)
    print("\n" + text)
    if args.out:
        args.out.write_text(text + "\n")


if __name__ == "__main__":
    main()
