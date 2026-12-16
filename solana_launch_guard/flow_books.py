"""Six paper accounts. Run python -m solana_launch_guard.flow_books --status."""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from .agent_capital import CapitalBook
from .agents import AgentRole
from .attention_watch import TOKENS_PATH
from .config import _load_dotenv
from .flow_signals import Tick, candidates, distribution, histories, leaders, number, themes
from .jupiter_quotes import jupiter_prices
from .older_tokens import DEFAULT_DB

# Stop, profit target and maximum holding time in minutes. Paper hypotheses.
RULES = {
    "smartmoney": (10, 18, 60),
    "accumulation": (10, 20, 180),
    "breakout": (7, 15, 45),
    "distribution": (6, 12, 30),
    "narrative": (9, 18, 90),
    "maturecoin": (8, 16, 360),
}
SIDE = 0.031
FEE = 0.02
STAKE = 5.0


class FlowBook(CapitalBook):
    AGENTS = tuple((name + "-v1", AgentRole.OPPORTUNITY_HUNTER) for name in RULES)


def close_reason(name, pos, rows, now):
    stop, target, minutes = RULES[name]
    gain = pos["return_pct"]
    if gain <= -stop:
        return "STOP"
    if rows:
        liquidity = number(rows[-1], "liquidity")
        if 0 <= liquidity < 0.75 * pos["entry_liquidity_usd"]:
            return "LIQUIDITY"
        if distribution(rows):
            return "DISTRIBUTION"
    if gain >= target:
        return "TARGET"
    age = now - datetime.fromisoformat(pos["opened_at"]).timestamp()
    if age >= minutes * 60:
        return "TIME"
    return None


def cycle(book: FlowBook, data: dict[str, list[Tick]], votes: dict[str, int],
          hot: set[str], now: float, fallback=jupiter_prices) -> dict:
    accounts = book.load()["agents"]
    held = {m for a in accounts.values() for m in a["positions"]}
    data = {m: rows for m, rows in data.items()
            if rows and 0 <= now - number(rows[-1], "at") <= 120
            and number(rows[-1], "price") > 0}
    prices = {m: number(rows[-1], "price") for m, rows in data.items()}
    if held - prices.keys():
        prices.update(fallback(sorted(held - prices.keys())))
    ready = {name: [] for name in RULES}
    for mint, rows in data.items():
        for name in candidates(rows, votes.get(mint, 0), mint in hot):
            ready[name].append(mint)
    events = []
    missing = set()
    for name in RULES:
        agent = name + "-v1"
        account = accounts[agent]
        for mint, pos in account["positions"].items():
            price = prices.get(mint)
            if not price or not math.isfinite(price) or price <= 0:
                missing.add(mint)
                continue
            marked = book.mark_shadow_position(agent, mint, price)
            reason = close_reason(name, marked, data.get(mint), now)
            if reason:
                gross = marked["current_value_usd"]
                charge = 99.999999 if gross <= FEE else min(99.999999, 100 * (SIDE + FEE / gross))
                fill = book.close_shadow_position(agent, mint, fraction=1.0,
                                                  stage=reason, slippage_pct=charge)
                events.append([name, mint, reason, fill["realized_pnl_usd"]])
        account = book.load()["agents"][agent]
        if (len(account["positions"]) >= 2 or account["cash_usd"] < STAKE
                or book.daily_realized_pnl(agent) <= -3):
            continue
        # Each account gets one attempt per token, including across restarts.
        used = set(account["positions"]) | {t["mint"] for t in account.get("completed_trades", [])}
        eligible = [m for m in ready[name] if m not in used]
        if not eligible:
            continue
        mint = max(eligible, key=lambda m: (number(data[m][-1], "liquidity"), m))
        row = data[mint][-1]
        entry = prices[mint] * STAKE / ((STAKE - FEE) * (1 - SIDE))
        book.reserve_shadow_buy(
            agent_id=agent, mint=mint, symbol=str(row.get("symbol") or mint[:6]),
            entry_price=entry, amount_usd=STAKE, price_currency="USD",
            entry_liquidity_usd=number(row, "liquidity"), decision=name,
        )
        book.mark_shadow_position(agent, mint, prices[mint])
        events.append([name, mint, "BUY", prices[mint]])
    return {"at": now, "fresh_tokens": len(data), "events": events,
            "missing_marks": sorted(missing), "signals": {k: len(v) for k, v in ready.items()}}


def run_once(book, args):
    now = time.time()
    unavailable = []
    inputs = {}
    for key, read, path, empty in (
        ("tokens", histories, args.ticks, {}),
        ("leaders", leaders, args.wallets, {}),
        ("themes", themes, args.attention, set()),
    ):
        try:
            inputs[key] = read(path, now)
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            unavailable.append(f"{key}: {exc}")
            inputs[key] = empty
    result = cycle(book, inputs["tokens"], inputs["leaders"], inputs["themes"], time.time())
    result["feed_errors"] = unavailable
    result["wallet_signals"] = len(inputs["leaders"])
    result["theme_tokens"] = len(inputs["themes"])
    return result


def main(argv=None):
    _load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, default=Path("launch_guard_flow_capital.json"))
    parser.add_argument("--ticks", type=Path, default=os.getenv("OLDER_TICKS_DB", DEFAULT_DB))
    parser.add_argument("--wallets", type=Path, default=os.getenv("DATABASE_PATH", "launch_guard.db"))
    parser.add_argument("--attention", type=Path, default=Path(TOKENS_PATH))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args(argv)
    book = FlowBook(args.ledger)
    if args.status:
        if not book.load():
            parser.error("No paper ledger yet. Run --once to initialize.")
        for a in book.accounts():
            print(f"{a.agent_id}: equity ${a.equity_usd:.2f}, realized "
                  f"${a.realized_pnl_usd:+.2f}, open {a.open_positions}")
        return
    import fcntl

    args.ledger.parent.mkdir(parents=True, exist_ok=True)
    with Path(str(args.ledger) + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("Another runner owns this ledger")
        payload = book.initialize(30)
        if set(payload["agents"]) != {agent for agent, _ in book.AGENTS}:
            parser.error("Unexpected accounts in paper ledger")
        while True:
            print(json.dumps(run_once(book, args)), flush=True)
            if args.once:
                break
            time.sleep(30)


if __name__ == "__main__":
    main()
