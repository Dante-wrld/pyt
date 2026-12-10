#!/usr/bin/env python3
"""Export the paper books for an outside review desk, e.g. Grok Bots (read-only; never touches a process or a key).

    python3 scripts/desk_export.py [--hours 24] [--out desk_export]

Reads each running book's ledger (books in scripts/book_versions.json whose label is not RETIRED) and keeps only
the trades of its CURRENT version, like book_update.py. Writes, next to each other:

  <out>/desk_trades.csv   one row per closed paper trade: book, times, token mint, $ in / out, P&L, return, hold, rug
  <out>/desk_summary.md   per book: trades, P&L, win rate, rugs with the 95% bound vs break-even, last N hours, open
                          positions; plus the rules a reviewer must follow (paper only, suggestions only)

What goes in: only what the ledgers already hold (public token mints, paper amounts). Nothing from .env, no RPC
URLs, no wallet keys, no live-trial data. Upload these two files to the desk; never give the desk account access.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from solana_launch_guard.rug_stats import RUG_PCT, rug_summary, verdict  # noqa: E402

COLUMNS = ["book", "opened_at", "closed_at", "mint", "symbol", "entry_usd", "exit_usd", "pnl_usd", "return_pct",
           "hold_seconds", "rug", "exit_reason"]

DESK_RULES = """## Rules for the reviewer
* Everything here is **paper trading**. No real money moved.
* You may **only suggest**. Launch Guard alone places trades, and its owner decides every change.
* Never ask for exchange, wallet or API keys. If a job seems to need them, the job is wrong.
* Judge a book by its rug bound against break-even, not by P&L: one rug costs about 25 ordinary trades.
* A book is only "under break-even" when its 95% rug bound is below its break-even rate.
* Say how many trades a claim rests on. Under about 50 trades, call it a hint, not a finding.
"""


def ledger_path(book: str) -> Path:
    if book == "copy-v1":
        return ROOT / "launch_guard_agent_capital.json"
    return ROOT / ("launch_guard_" + book.replace("-v1", "").replace("-", "_") + "_capital.json")


def live_books(versions: dict) -> dict[str, dict]:
    return {k: v for k, v in versions.items() if not k.startswith("_") and "RETIRED" not in v.get("label", "")}


def current_trades(book: str, account: dict, since: str) -> list[dict]:
    """The current version's closed trades, minus the >100% in under 2 minutes price glitches (as book_update.py)."""
    out = []
    for t in account.get("completed_trades", []):
        if str(t.get("opened_at", ""))[:19] < since:
            continue
        if book.startswith("grad-") and t.get("return_pct", 0) > 100 and t.get("holding_seconds", 1e9) < 120:
            continue
        out.append(t)
    return out


def _ts(text: str) -> float:
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _reason(t: dict) -> str:
    if isinstance(t.get("reason"), str):
        return t["reason"]
    decision = t.get("decision")
    if isinstance(decision, dict):
        for key in ("exit_reason", "reason", "action"):
            if isinstance(decision.get(key), str):
                return decision[key]
    return str(t.get("stage", ""))


def trade_row(book: str, t: dict) -> list:
    hold = t.get("holding_seconds")
    if hold is None and t.get("opened_at") and t.get("closed_at"):
        hold = _ts(t["closed_at"]) - _ts(t["opened_at"])
    return [book, t.get("opened_at", ""), t.get("closed_at", ""), t.get("mint", ""), t.get("symbol", ""),
            f"{float(t.get('entry_value_usd', 0)):.4f}", f"{float(t.get('exit_value_usd', 0)):.4f}",
            f"{float(t.get('realized_pnl_usd', 0)):.4f}", f"{float(t.get('return_pct', 0)):.2f}",
            "" if hold is None else f"{float(hold):.0f}", "yes" if t.get("return_pct", 0) <= RUG_PCT else "no",
            _reason(t)]


def book_summary(book: str, label: str, trades: list[dict], open_positions: int, hours: float, now: float) -> dict:
    pnl = [float(t.get("realized_pnl_usd", 0)) for t in trades]
    returns = [float(t.get("return_pct", 0)) for t in trades]
    recent = [t for t in trades if t.get("closed_at") and now - _ts(t["closed_at"]) < hours * 3600]
    s = rug_summary(returns, pnl)
    return {"book": book, "label": label, "trades": len(trades), "pnl": sum(pnl),
            "wins": sum(p > 0 for p in pnl), "rugs": s["rugs"], "rate": s["rate"], "upper": s["upper"],
            "break_even": s["break_even"], "verdict": verdict(s), "recent_trades": len(recent),
            "recent_pnl": sum(float(t.get("realized_pnl_usd", 0)) for t in recent), "open": open_positions}


def summary_markdown(rows: list[dict], hours: float, now: float) -> str:
    stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"# Launch Guard paper books — desk export ({stamp})", "",
             "Current version of each running book only. Rug = a trade at -20% or worse.", "",
             f"| Book | Trades | P&L $ | Win % | Rugs | Rug % (95% bound) | Break-even | Verdict | Last {hours:g}h | Open |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        win = f"{r['wins'] / r['trades'] * 100:.0f}" if r["trades"] else "-"
        lines.append(f"| {r['book']} | {r['trades']} | {r['pnl']:+.2f} | {win} | {r['rugs']} | "
                     f"{r['rate'] * 100:.1f} ({r['upper'] * 100:.1f}) | {r['break_even'] * 100:.1f}% | {r['verdict']} | "
                     f"{r['recent_pnl']:+.2f} ({r['recent_trades']}) | {r['open']} |")
    lines += ["", "## What each book is (from book_versions.json)", ""]
    lines += [f"* **{r['book']}**: {r['label']}" for r in rows]
    lines += ["", DESK_RULES]
    return "\n".join(lines)


def export(versions: dict, out_dir: Path, hours: float, now: float, load=None) -> tuple[int, list[dict]]:
    load = load or (lambda book: json.loads(ledger_path(book).read_text())["agents"][book])
    out_dir.mkdir(parents=True, exist_ok=True)
    summaries, count = [], 0
    with open(out_dir / "desk_trades.csv", "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(COLUMNS)
        for book, info in live_books(versions).items():
            try:
                account = load(book)
            except (OSError, KeyError, ValueError):
                continue
            trades = current_trades(book, account, info["since"])
            for t in sorted(trades, key=lambda x: str(x.get("closed_at", ""))):
                writer.writerow(trade_row(book, t))
                count += 1
            summaries.append(book_summary(book, info.get("label", ""), trades, len(account.get("positions", {})),
                                          hours, now))
    (out_dir / "desk_summary.md").write_text(summary_markdown(summaries, hours, now))
    return count, summaries


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--hours", type=float, default=24.0, help="the 'last N hours' column (default 24)")
    parser.add_argument("--out", default="desk_export", help="output folder (default desk_export, git-ignored)")
    args = parser.parse_args()
    os.chdir(ROOT)
    versions = json.loads((ROOT / "scripts" / "book_versions.json").read_text())
    count, summaries = export(versions, ROOT / args.out, args.hours, time.time())
    print(f"{count} trades from {len(summaries)} books -> {args.out}/desk_trades.csv and {args.out}/desk_summary.md")


if __name__ == "__main__":
    main()
