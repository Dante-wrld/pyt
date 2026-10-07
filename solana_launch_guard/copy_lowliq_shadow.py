"""copy-lowliq-v1: copy a leader's buy into a THIN pool, with the price impact charged (paper only).

copy-v1 skips any token whose pool holds under $5,000 (the arbiter's liquidity floor). In 24
hours of leader-buy logging, 36% of the buys with known liquidity (75 of 207) went into pools
under $5,000, on six tokens, nearly all pointfarmcap's $69 clips (Si, FEELSGOOD, POLLY,
SHOEDOG...). copy-v1 made 20 BUY proposals on them and the floor blocked every one.

This book takes the same signals and the same copy rules as copy-v1 (a fresh signal, the price
no more than 10% above the leader's fill nor 15% below it, the post-exit wait, the loss-streak
block, the volatility block, take +15% / stop -10% / 120 s hold), but accepts pools down to
COPY_LOWLIQ_MIN_LIQUIDITY_USD (default 1,000). Thin pools cost real money to trade, and copy-v1
charges nothing, so every fill here pays an impact estimated from the leaders' own fills:

    impact % = COPY_LOWLIQ_IMPACT_FACTOR (default 0.71) x order / (liquidity / 2) x 100

(the leaders' fills ran a median 0.71x of that above the quote), once on the way in (the entry
price is raised by it) and once on the way out, plus COPY_LOWLIQ_COST_PCT (default 1.2) flat.

It reads launch_guard_copy_signals.json, prices from Jupiter every few seconds and keeps its own
capital file. Compare it with copy-v1 on the same signals. It never trades real money.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .agent_capital import CapitalBook
from .agents import AgentRole
from .entry_context import exit_context_path, recent_volatility, record_exit
from .hunter_shadow_strategy import (
    ShadowRecoveryPolicy,
    assess_exit,
    hunter_reentry_cooldown_minutes,
    last_exit_epoch,
    reentry_block_reason,
    reentry_cooldown_reason,
)
from .jupiter_quotes import jupiter_prices
from .momentum_take_shadow import _env_float

LOGGER = logging.getLogger("solana_launch_guard.copy_lowliq")

LOWLIQ_AGENT_ID = "copy-lowliq-v1"
DEFAULT_LOWLIQ_BOOK = "launch_guard_copy_lowliq_capital.json"
LOWLIQ_DECISION = "COPY LOWLIQ"
FAST_PRICES_DB = os.getenv("FAST_PRICES_DB", "launch_guard_fast_prices.db")
SIGNAL_MAX_AGE_SECONDS = 15.0


class CopyLowLiqCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (LOWLIQ_AGENT_ID, AgentRole.COPY_TRADER),
    )


def impact_pct(order_usd: float, liquidity_usd: float, factor: float | None = None) -> float:
    """Estimated price impact of one fill of `order_usd` in a pool of `liquidity_usd`."""
    if liquidity_usd <= 0:
        return 100.0
    factor = _env_float("COPY_LOWLIQ_IMPACT_FACTOR", 0.71) if factor is None else factor
    return factor * order_usd / (liquidity_usd / 2) * 100


def copy_policy(base: ShadowRecoveryPolicy | None = None) -> ShadowRecoveryPolicy:
    """The exit rules copy-v1 uses on its positions (take, stop, a short hold)."""
    import dataclasses

    base = base or ShadowRecoveryPolicy.from_env()
    return dataclasses.replace(
        base,
        early_take_pct=_env_float("COPY_RULE_TAKE_PCT", 15.0),
        stop_loss_pct=_env_float("COPY_RULE_STOP_PCT", 10.0),
        max_hold_seconds=_env_float("COPY_RULE_MAX_HOLD_SECONDS", 120.0),
        stagnation_window_seconds=1800.0, lock_after_gain_pct=0.0,
        trailing_stop_pct=1000.0, young_token_minutes=0.0)


def read_signals(path: str | Path, now: float | None = None) -> list[dict[str, Any]]:
    """The copy-signal snapshot's signals, or none when it is stale or unreadable."""
    now = time.time() if now is None else now
    try:
        data = json.loads(Path(path).read_text())
        age = now - float(data.get("generated_at") or 0)
    except (OSError, ValueError, TypeError):
        return []
    if not 0 <= age <= SIGNAL_MAX_AGE_SECONDS:
        return []
    signals = data.get("signals")
    return [s for s in signals if isinstance(s, dict)] if isinstance(signals, list) else []


def close_due_positions(book: CapitalBook, prices: dict[str, float], policy: ShadowRecoveryPolicy,
                        *, order_usd: float, cost_pct: float, now: float) -> list[dict[str, Any]]:
    """Mark every open position and sell the ones the copy exit rules say to; the sale pays
    the entry's liquidity impact again plus the flat cost."""
    sold = []
    account = (book.load() or {}).get("agents", {}).get(LOWLIQ_AGENT_ID, {})
    for mint, held in list(account.get("positions", {}).items()):
        price = prices.get(mint)
        if not price or price <= 0:
            continue
        marked = book.mark_shadow_position(LOWLIQ_AGENT_ID, mint, price)
        review = assess_exit(marked, {"price": price, "price_currency": "USD"}, policy, now=now)
        review["mint"] = mint
        if review["state"] in {"EXIT", "EMERGENCY_EXIT"}:
            liquidity = float(held.get("entry_liquidity_usd") or 0)
            slippage = impact_pct(order_usd, liquidity) + cost_pct
            review["fill"] = book.close_shadow_position(
                LOWLIQ_AGENT_ID, mint, fraction=1.0, stage="EXIT",
                slippage_pct=min(slippage, 99.0))
            sold.append(review)
    return sold


def open_copies(book: CapitalBook, signals: list[dict[str, Any]], prices: dict[str, float],
                model: Any, *, now: float, order_usd: float, max_open: int,
                min_liquidity_usd: float, volatility_limit: float,
                cooldown_minutes: float, volatility_of: Any = None) -> list[dict[str, Any]]:
    """Buy the signals that pass the copy rules and the (lower) liquidity floor."""
    bought = []
    for signal in signals:
        mint = str(signal.get("mint") or "")
        account = (book.load() or {}).get("agents", {}).get(LOWLIQ_AGENT_ID, {})
        positions = account.get("positions", {})
        if not mint or mint in positions or len(positions) >= max_open:
            continue
        liquidity = float(signal.get("liquidity_usd") or 0)
        price = prices.get(mint)
        if liquidity < min_liquidity_usd or not price or price <= 0:
            continue
        # The same "is the copy late or chasing" rule copy-v1 uses, on the fresh price.
        try:
            quote_price = float(signal.get("price") or 0)
            move = float(signal.get("price_move_since_entry_pct") or 0)
            leader_fill = quote_price / (1 + move / 100) if quote_price > 0 else 0.0
        except (TypeError, ValueError, ZeroDivisionError):
            continue
        fresh = dict(signal)
        if leader_fill > 0:
            fresh.update(price=price, price_move_since_entry_pct=(price / leader_fill - 1) * 100)
        proposal = model._copy_proposal({"observed_leader_trade": fresh})
        if proposal.get("action") != "BUY":
            continue
        trades = account.get("completed_trades", [])
        if reentry_cooldown_reason(last_exit_epoch(trades, mint), now, cooldown_minutes):
            continue
        if reentry_block_reason(book.sell_history(LOWLIQ_AGENT_ID, mint, price_currency="USD"),
                                price) is not None:
            continue
        vol = volatility_of(mint, now) if volatility_of else None
        if vol is not None and volatility_limit > 0 and vol >= volatility_limit:
            continue
        entry_price = price * (1 + impact_pct(order_usd, liquidity) / 100)
        try:
            position = book.reserve_shadow_buy(
                agent_id=LOWLIQ_AGENT_ID, mint=mint, symbol=str(signal.get("symbol") or mint[:8]),
                amount_usd=order_usd, entry_price=entry_price, price_currency="USD",
                entry_liquidity_usd=liquidity, max_order_usd=order_usd,
                max_open_positions=max_open, pair_address=signal.get("pair_address"),
                pair_created_at_ms=signal.get("pair_created_at_ms"), decision=LOWLIQ_DECISION)
        except ValueError as exc:
            LOGGER.info("copy-lowliq: %s not bought: %s", mint[:8], exc)
            continue
        bought.append({"mint": mint, "symbol": signal.get("symbol"), "leader": signal.get("leader"),
                       "liquidity": liquidity, "price": price, "entry_price": entry_price,
                       "position": position})
    return bought


def main(argv: Sequence[str] | None = None) -> None:
    from .agent_cli import HunterRulesModel
    from .eval_cli import _load_dotenv

    _load_dotenv()
    parser = argparse.ArgumentParser(
        prog="launch-guard-copy-lowliq",
        description="copy-lowliq-v1: paper-only copy of leader buys in thin pools, impact charged")
    parser.add_argument("--book", default=os.getenv("COPY_LOWLIQ_BOOK_PATH", DEFAULT_LOWLIQ_BOOK))
    parser.add_argument("--interval", type=float,
                        default=_env_float("COPY_LOWLIQ_INTERVAL_SECONDS", 5.0))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    book = CopyLowLiqCapitalBook(args.book)
    book.initialize(30)
    if args.status:
        payload = book.load() or {}
        print(json.dumps({**book.performance(LOWLIQ_AGENT_ID), "open": payload.get("agents", {}).get(
            LOWLIQ_AGENT_ID, {}).get("positions", {})}, indent=2))
        return
    policy = copy_policy()
    model = HunterRulesModel()
    order_usd = _env_float("COPY_LOWLIQ_ORDER_USD", 5.0)
    max_open = int(_env_float("COPY_LOWLIQ_MAX_OPEN_POSITIONS", 2))
    min_liquidity = _env_float("COPY_LOWLIQ_MIN_LIQUIDITY_USD", 1000.0)
    cost_pct = _env_float("COPY_LOWLIQ_COST_PCT", 1.2)
    vol_limit = _env_float("COPY_RULE_MAX_VOLATILITY_PCT", 10.0)
    cooldown = hunter_reentry_cooldown_minutes()
    signal_path = os.getenv("AGENT_COPY_SIGNAL_PATH", "launch_guard_copy_signals.json")
    LOGGER.warning(
        "copy-lowliq-v1 (paper only): copy leader buys in pools from $%g, $%g per copy, %d open max, "
        "impact %.2fx(order/half the pool) each way + %.1f%% flat, take +%g%% stop -%g%% hold %gs",
        min_liquidity, order_usd, max_open, _env_float("COPY_LOWLIQ_IMPACT_FACTOR", 0.71), cost_pct,
        policy.early_take_pct, policy.stop_loss_pct, policy.max_hold_seconds)
    while True:
        try:
            now = time.time()
            held = list((book.load() or {}).get("agents", {}).get(LOWLIQ_AGENT_ID, {})
                        .get("positions", {}))
            signals = read_signals(signal_path, now)
            wanted = held + [str(s.get("mint")) for s in signals if s.get("mint")]
            prices = jupiter_prices(wanted) if wanted else {}
            for review in close_due_positions(book, prices, policy, order_usd=order_usd,
                                              cost_pct=cost_pct, now=now):
                record_exit(exit_context_path(), LOWLIQ_AGENT_ID, review)
                LOGGER.info("COPY-LOWLIQ SELL %s %s %s", review["mint"][:8], review["state"],
                            review["reasons"][-1])
            for buy in open_copies(
                    book, signals, prices, model, now=now, order_usd=order_usd, max_open=max_open,
                    min_liquidity_usd=min_liquidity, volatility_limit=vol_limit,
                    cooldown_minutes=cooldown,
                    volatility_of=lambda mint, at: recent_volatility(FAST_PRICES_DB, mint, at)):
                LOGGER.info("COPY-LOWLIQ BUY %s (%s) copying %s: pool $%.0f, price %.3g, entry %.3g "
                            "(impact %.1f%%)", buy["symbol"], buy["mint"][:8], buy["leader"],
                            buy["liquidity"], buy["price"], buy["entry_price"],
                            (buy["entry_price"] / buy["price"] - 1) * 100)
        except (ValueError, OSError, RuntimeError) as exc:
            LOGGER.warning("copy-lowliq cycle skipped: %s", exc)
        if args.once:
            return
        time.sleep(max(args.interval, 3.0))


if __name__ == "__main__":
    main()
