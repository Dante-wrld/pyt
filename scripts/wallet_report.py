#!/usr/bin/env python3
"""Each real-wallet holding's best moment and what changed since (reads launch_guard_wallet_watch.jsonl; read-only).

For every token wallet_watch has logged: its best reading (highest price), the latest one, and how the market around it
moved in between: 24-hour volume, buys against sells, liquidity. The pattern to look for: a peak comes with high volume
and more buyers than sellers; a slide comes as volume dries up and sellers outnumber buyers, or as liquidity is pulled.

    python3 scripts/wallet_report.py [--days 30]
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Best and latest reading of one token (rows oldest first) and how its market changed between them."""
    if not rows:
        return None
    best = max(rows, key=lambda r: r["price_usd"])
    last = rows[-1]
    ratio = lambda a, b: (a / b) if b else None  # noqa: E731
    return {
        "symbol": last["symbol"], "value_now": last["value_usd"], "first_at": rows[0]["at"], "best_at": best["at"],
        "from_best_pct": (last["price_usd"] / best["price_usd"] - 1) * 100 if best["price_usd"] else 0.0,
        "since_first_pct": (last["price_usd"] / rows[0]["price_usd"] - 1) * 100 if rows[0]["price_usd"] else 0.0,
        "vol_best": best["vol_h24"], "vol_now": last["vol_h24"], "vol_ratio": ratio(last["vol_h24"], best["vol_h24"]),
        "buy_sell_best": ratio(best["buys_h24"], best["sells_h24"]), "buy_sell_now": ratio(last["buys_h24"], last["sells_h24"]),
        "liq_best": best["liquidity_usd"], "liq_now": last["liquidity_usd"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--days", type=float, default=30.0)
    parser.add_argument("--path", type=Path, default=ROOT / "launch_guard_wallet_watch.jsonl")
    args = parser.parse_args()
    since = time.time() - args.days * 86400
    by: dict[str, list[dict[str, Any]]] = {}
    for line in args.path.read_text().splitlines() if args.path.exists() else []:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("at", 0) >= since:
            by.setdefault(row["mint"], []).append(row)
    if not by:
        print("No wallet-watch readings yet (is solana_launch_guard.wallet_watch running?).")
        return
    day = lambda t: datetime.fromtimestamp(t).strftime("%b %d %H:%M")  # noqa: E731
    fmt = lambda x: "-" if x is None else f"{x:.2f}"  # noqa: E731
    out = [s for s in (summarize(sorted(rows, key=lambda r: r["at"])) for rows in by.values()) if s]
    print(f"Wallet holdings tracked: {len(out)}, worth ${sum(s['value_now'] for s in out):.2f} now\n")
    for s in sorted(out, key=lambda s: -s["value_now"]):
        print(f"{s['symbol']}: ${s['value_now']:.2f} now, {s['from_best_pct']:+.0f}% from its best ({day(s['best_at'])}), "
              f"{s['since_first_pct']:+.0f}% since tracking began ({day(s['first_at'])})")
        print(f"   24h volume ${s['vol_best']:,.0f} at its best -> ${s['vol_now']:,.0f} now | buys per sell "
              f"{fmt(s['buy_sell_best'])} -> {fmt(s['buy_sell_now'])} | liquidity ${s['liq_best']:,.0f} -> ${s['liq_now']:,.0f}")


if __name__ == "__main__":
    main()
