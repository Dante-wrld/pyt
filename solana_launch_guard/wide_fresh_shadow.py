"""wide-fresh-v1: wide-v1 with a fresh-setup re-entry gate.

wide-v1 (wide_shadow.py) re-bought the same token on the same signal type as
soon as it re-qualified. For a token chopping sideways in a tight range,
"re-qualifies" can mean "reclaims a nearby exit price within minutes" - the
existing shared re-entry rule (reentry_block_reason) only requires price to
reclaim the entry of a losing streak, which is a low bar inside a narrow
range. Found 2026-09-28: wide-v1 bought and stagnation-exited the same token
(HYPE) 28 times in 30 closed trades, each a small loss, because its price
never actually left an ~1.5%-wide band all day.

This variant keeps every other wide-v1 rule (entry review, cost, size, open
positions, daily loss limit) and adds one restriction: after a position on a
mint closes, that mint may not be re-bought on the *same* decision type
until it makes a new high above the peak reached during the closed position,
then pulls back into the entry review's zone again. Chopping back into the
old range does not count as a new setup. The reason a mint is currently
gated is recorded (`fresh_setup_reason`) so it can be read back, not just
enforced silently.

wide-v1's own book and results are untouched by this file - it is a
separate agent, separate capital book, run as its own process, so the two
can be compared afterwards (by trade and by distinct token; see
launch-guard-eval books).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from .agent_capital import CapitalBook
from .agents import AgentRole
from .entry_context import pick_preferring_graduated
from .hunter_shadow_strategy import (
    ShadowRecoveryPolicy,
    assess_entry,
    assess_exit,
    chase_block_reason,
    last_exit_epoch,
    paper_min_token_age_minutes,
    paper_rug_block_hours,
    paper_rug_loss_pct,
    paper_young_buy_minutes,
    paper_young_rebuy_after_minutes,
    reentry_block_reason,
    reentry_cooldown_reason,
    too_old_reason,
    too_young_reason,
)
from .live_trial_ledger import principal_sale_fraction
from .swing_strategy import (
    QuoteFetcher,
    _fresh_board,
    _read_snapshot,
    dexscreener_quotes,
)
from .wide_shadow import (
    DEFAULT_WIDE_DECISIONS,
    _confirm_step_breach,
    paper_daily_loss_usd,
    paper_order_usd,
    wide_decisions,
)

LOGGER = logging.getLogger("solana_launch_guard.wide_fresh")

WIDE_FRESH_AGENT_ID = "wide-fresh-v1"
DEFAULT_WIDE_FRESH_BOOK = "launch_guard_wide_fresh_capital.json"


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


class WideFreshCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (WIDE_FRESH_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


def fresh_setup_reason(
    gate: dict[str, dict[str, Any]], mint: str, decision: str,
    candidate: dict[str, Any], *, now: float | None = None,
) -> str | None:
    """None if this mint may be bought on this decision now; otherwise why
    not. Gated only by a mint's own last close on the *same* decision type -
    a different signal type, or a mint never closed before, is unrestricted.
    "Fresh" means a new high above the peak reached during that last
    position, which the entry review's own pullback check must then confirm
    (this only gates whether that check is allowed to run again)."""
    state = gate.get(mint)
    rugged_until = float((state or {}).get("rugged_until") or 0)
    if rugged_until > (time.time() if now is None else now):
        # Any signal type: a token that just collapsed is dead for this book.
        return (f"rugged: last close was a collapse, blocked until "
                f"{datetime.fromtimestamp(rugged_until, UTC):%Y-%m-%d %H:%M} UTC")
    wait_until_age = float((state or {}).get("rebuy_min_age_minutes") or 0)
    if wait_until_age > 0:
        at = time.time() if now is None else now
        created = float(candidate.get("pair_created_at_ms") or 0)
        age = (at * 1000 - created) / 60_000 if created > 0 else None
        if age is None or age < wait_until_age:
            seen = "unknown" if age is None else f"{age:.0f} min"
            return (f"bought while the token was young: not again until it is "
                    f"{wait_until_age:g} min old (now {seen})")
    if state is None or state.get("decision") != decision:
        return None
    prior_peak = float(state.get("peak_price") or 0)
    if prior_peak <= 0:
        return None
    current_peak = float(candidate.get("peak_price") or candidate.get("price") or 0)
    if current_peak > prior_peak:
        return None
    return (
        f"same {decision} setup: no new high above {prior_peak:.6g} "
        f"since the last exit (peak since then {current_peak:.6g})"
    )


def _record_gate(
    book: CapitalBook, agent_id: str, mint: str, position: dict[str, Any],
    quote: dict[str, Any], *, rug_block_hours: float = 0.0,
    rug_loss_pct: float = 30.0, young_buy_minutes: float = 0.0,
    young_rebuy_after_minutes: float = 120.0,
) -> None:
    """After closing a position, remember its decision and the peak to clear
    before it can be bought again.

    Prefers the board's own peak tracker (quote["peak_price"], the same
    longer-window high assess_entry measures pullbacks from) over this
    position's own highest_price_since_entry: a quick stop-out can close
    with a peak no higher than its own entry price, which would make any
    later candidate near that price read as a "new high" and defeat the
    gate - exactly the HYPE case this exists to catch. Falls back to the
    position's own high only when no board quote is available (off-board).
    """
    payload = book.load()
    if payload is None:
        raise ValueError("initialize agent capital first")
    account = payload["agents"][agent_id]
    gate = account.setdefault("fresh_gate", {})
    board_peak = float(quote.get("peak_price") or 0)
    peak = board_peak if board_peak > 0 else float(
        position.get("highest_price_since_entry") or 0)
    gate[mint] = {
        "decision": position.get("decision"),
        "peak_price": peak,
        "closed_at": datetime.now(UTC).isoformat(),
    }
    entry = float(position.get("entry_price") or 0)
    price = float(quote.get("price") or 0)
    if young_buy_minutes > 0:
        created = float(position.get("pair_created_at_ms") or 0)
        try:
            opened = datetime.fromisoformat(str(position.get("opened_at"))).timestamp()
        except ValueError:
            opened = 0.0
        if created > 0 and opened > 0 and (
                (opened * 1000 - created) / 60_000 < young_buy_minutes):
            gate[mint]["rebuy_min_age_minutes"] = young_rebuy_after_minutes
    if rug_block_hours > 0 and entry > 0 and price > 0:
        if (1 - price / entry) * 100 >= rug_loss_pct:
            gate[mint]["rugged_until"] = time.time() + rug_block_hours * 3600
    book._write(payload)  # noqa: SLF001 - same-package persistence helper


async def wide_fresh_cycle(
    book: CapitalBook, snapshot: dict[str, Any], *,
    policy: ShadowRecoveryPolicy,
    decisions: Sequence[str] = DEFAULT_WIDE_DECISIONS,
    max_open_positions: int = 4,
    order_usd: float = 5.0,
    max_daily_loss_usd: float = 3.0,
    round_trip_cost_pct: float | None = None,     # None: YOUNG_ROUND_TRIP_COST_PCT (default 1.2)
    fetch_quotes: QuoteFetcher = dexscreener_quotes,
    now: float | None = None,
    agent_id: str = WIDE_FRESH_AGENT_ID,
    min_token_age_minutes: float = 0.0,
    max_token_age_minutes: float = 0.0,
    rug_block_hours: float = 0.0,
    rug_loss_pct: float = 30.0,
    young_buy_minutes: float = 0.0,
    young_rebuy_after_minutes: float = 120.0,
    refresh_entry_price: Callable[[str], Awaitable[float | None]] | None = None,
    venue_lookup: Callable[[str], Awaitable[str | None]] | None = None,
    max_entry_deviation_pct: float = 0.0,
    prior_rise_check: Callable[[str], float | None] | None = None,
    max_prior_rise_pct: float = 0.0,
    max_prior_change_pct: float | None = None,
    volatility_check: Callable[[str], float | None] | None = None,
    max_volatility_pct: float = 0.0,
    entry_premium_check: Callable[[str, float], float | None] | None = None,
    max_entry_premium_pct: float = 0.0,
    reentry_cooldown_minutes: float = 0.0,
    min_entry_liquidity_usd: float = 0.0,
    liquidity_skip: Callable[[dict[str, Any], float], None] | None = None,
    require_readings: bool | None = None,
) -> dict[str, Any]:
    """Same as wide_shadow.wide_cycle, plus the fresh-setup re-entry gate on
    top of the shared re-entry rule. `agent_id` lets another paper book
    (momentum-take-v1) reuse it under its own name. `refresh_entry_price`,
    when given, replaces the board's (up to 30 s old) price for the bought
    candidate with a fresher one; None or a bad price keeps the board price.
    `venue_lookup`, when given, looks up the venue (pump.fun curve or a
    graduated pool) of the three best-scoring ready candidates, buys a graduated
    one in preference to one still on the curve, and records the venue."""
    from .live_trial_runner import live_entry_gate
    from .strategy_profile import StrategyProfile

    at = time.time() if now is None else now
    # With FRESH_REQUIRE_READINGS=1 (or require_readings=True) an entry whose last-minute change, 30-second
    # volatility or entry premium could not be read is skipped instead of passed. Of 479 young/momentum
    # entries (2026-10-10), the 185 with a missing reading rugged 5.4% (avg -4.06%, -$75.04) against 2.0%
    # (avg -1.13%, -$33.31) for the 294 with all three.
    if require_readings is None:
        require_readings = os.getenv("FRESH_REQUIRE_READINGS", "0").strip().lower() in {"1", "true", "yes"}
    fresh, observed = _fresh_board(snapshot, at)
    payload = book.load() or {}
    positions = dict(payload.get("agents", {}).get(agent_id, {})
                     .get("positions", {}))
    off_board = [m for m in positions if m not in fresh]
    fetched: dict[str, dict[str, Any]] = {}
    if off_board:
        try:
            fetched = await fetch_quotes(off_board)
        except Exception as exc:  # noqa: BLE001 - a quote outage must not stop the loop
            LOGGER.warning("wide-fresh: off-board quotes failed: %s", exc)
    exits: list[dict[str, Any]] = []
    for mint, position in positions.items():
        quote = fresh.get(mint) or fetched.get(mint)
        if quote is None or str(quote.get("price_currency") or "USD") != str(
                position.get("price_currency") or "USD"):
            exits.append({"mint": mint, "state": "HOLD",
                          "reasons": ["no comparable quote"]})
            continue
        price = float(quote.get("price") or 0)
        if not math.isfinite(price) or price <= 0:
            continue
        marked = book.mark_shadow_position(agent_id, mint, price)
        review = assess_exit(marked, quote, policy, now=at)
        review["mint"] = mint
        _confirm_step_breach(agent_id, mint, review, policy)
        state = review["state"]
        if state in {"EXIT", "EMERGENCY_EXIT"}:
            fraction, stage = 1.0, "EXIT"
        elif state == "TAKE_PARTIAL":
            if not marked.get("principal_recovered"):
                fraction = principal_sale_fraction(
                    float(marked["allocated_usd"]), float(marked["current_value_usd"]))
                stage = "PRINCIPAL_RECOVERY"
            else:
                fraction, stage = policy.second_stage_fraction, "SECOND_STAGE"
        else:
            exits.append(review)
            continue
        review["fill"] = book.close_shadow_position(
            agent_id, mint, fraction=fraction, stage=stage,
            slippage_pct=(round_trip_cost_pct if round_trip_cost_pct is not None
                          else _env_float("YOUNG_ROUND_TRIP_COST_PCT", 1.2)))
        if fraction >= 1.0:
            _record_gate(book, agent_id, mint, marked, quote,
                         rug_block_hours=rug_block_hours,
                         rug_loss_pct=rug_loss_pct,
                         young_buy_minutes=young_buy_minutes,
                         young_rebuy_after_minutes=young_rebuy_after_minutes)
        exits.append(review)

    entry: dict[str, Any] | None = None
    payload = book.load() or {}
    account = payload.get("agents", {}).get(agent_id, {})
    held = set(account.get("positions", {}))
    gate = account.get("fresh_gate", {})
    completed_trades = account.get("completed_trades", [])
    daily = book.daily_realized_pnl(agent_id)
    if (len(held) < max_open_positions
            and float(account.get("cash_usd", 0)) >= order_usd
            and daily > -max_daily_loss_usd):
        profile = StrategyProfile.from_env()
        ready: list[tuple[dict[str, Any], str | None]] = []
        for candidate in observed:
            mint = candidate["mint"]
            decision = str(candidate.get("decision"))
            if mint in held or decision not in decisions:
                continue
            if too_young_reason(candidate, at, min_token_age_minutes) is not None:
                continue
            if too_old_reason(candidate, at, max_token_age_minutes) is not None:
                continue
            if chase_block_reason(candidate, at) is not None:
                continue
            blocked_fresh = fresh_setup_reason(
                gate, mint, decision, candidate, now=at)
            if blocked_fresh is not None:
                continue
            if min_entry_liquidity_usd > 0:
                pool = float(candidate.get("liquidity_usd") or 0)
                if pool < min_entry_liquidity_usd:
                    if liquidity_skip is not None:
                        liquidity_skip(candidate, min_entry_liquidity_usd)
                    continue
            if reentry_cooldown_minutes > 0 and reentry_cooldown_reason(
                    last_exit_epoch(completed_trades, mint), at,
                    reentry_cooldown_minutes) is not None:
                continue
            review = assess_entry(candidate, policy)
            if review["state"] != "BUY_READY":
                continue
            currency = str(candidate.get("price_currency") or "")
            if reentry_block_reason(
                book.sell_history(agent_id, mint, price_currency=currency),
                float(candidate.get("price") or 0),
            ) is not None:
                continue
            gated = live_entry_gate(candidate, review, now=at, profile=profile)
            live_blocked = (None if gated["state"] == "BUY_READY"
                            else "; ".join(gated["reasons"]))
            ready.append((candidate, live_blocked))
        if ready and prior_rise_check is not None and max_prior_rise_pct > 0:
            kept = []
            for item in ready:
                rise = prior_rise_check(str(item[0]["mint"]))
                if rise is None and require_readings:
                    LOGGER.info("wide-fresh: skipped %s: last-minute change unreadable",
                                str(item[0]["mint"])[:8])
                    continue
                if rise is not None and rise > max_prior_rise_pct:
                    LOGGER.info(
                        "wide-fresh: skipped %s: up %.0f%% over the last minute "
                        "(limit %g%%)", str(item[0]["mint"])[:8], rise,
                        max_prior_rise_pct)
                    continue
                kept.append(item)
            ready = kept
        if ready and prior_rise_check is not None and max_prior_change_pct is not None:
            # Dip entry (young-dip-v1): only buy a token that fell over the last
            # minute; with no minute of price history there is no evidence, so skip.
            dipped = []
            for item in ready:
                change = prior_rise_check(str(item[0]["mint"]))
                if change is None or change > max_prior_change_pct:
                    LOGGER.info(
                        "wide-fresh: skipped %s: last-minute change %s (needs <= %g%%)",
                        str(item[0]["mint"])[:8],
                        "unknown" if change is None else f"{change:+.1f}%",
                        max_prior_change_pct)
                    continue
                dipped.append(item)
            ready = dipped
        if ready and volatility_check is not None and max_volatility_pct > 0:
            calm = []
            for item in ready:
                vol = volatility_check(str(item[0]["mint"]))
                if vol is None and require_readings:
                    LOGGER.info("wide-fresh: skipped %s: 30-second volatility unreadable",
                                str(item[0]["mint"])[:8])
                    continue
                if vol is not None and vol >= max_volatility_pct:
                    LOGGER.info(
                        "wide-fresh: skipped %s: 30-second volatility %.1f%% "
                        "(limit %g%%)", str(item[0]["mint"])[:8], vol, max_volatility_pct)
                    continue
                calm.append(item)
            ready = calm
        if ready:
            ready.sort(key=lambda item: -float(item[0].get("signal_score") or 0))
            venues: dict[str, str | None] = {}
            if venue_lookup is not None:
                for candidate, _ in ready[:3]:
                    venues[str(candidate["mint"])] = await venue_lookup(
                        str(candidate["mint"]))
                pick, live_blocked = pick_preferring_graduated(ready[:3], venues)
            else:
                pick, live_blocked = ready[0]
            entry_price = float(pick["price"])
            if refresh_entry_price is not None:
                try:
                    fresher = await refresh_entry_price(pick["mint"])
                except Exception as exc:  # noqa: BLE001 - keep the board price
                    LOGGER.warning("wide-fresh: entry price refresh failed: %s", exc)
                    fresher = None
                if fresher is not None and math.isfinite(fresher) and fresher > 0:
                    entry_price = fresher
                    deviation = (fresher / float(pick["price"]) - 1) * 100
                    if (max_entry_deviation_pct > 0
                            and abs(deviation) > max_entry_deviation_pct):
                        LOGGER.warning(
                            "wide-fresh: skipped %s: fresh price %.6g is %+.0f%% from "
                            "the board price %.6g the signal used", pick["mint"][:8],
                            fresher, deviation, float(pick["price"]))
                        return {"agent_id": agent_id, "mode": "shadow",
                                "live_execution": False, "exits": exits, "entry": None,
                                "skipped_entry": {"mint": pick["mint"],
                                                  "deviation_pct": round(deviation, 1)},
                                "daily_realized_pnl_usd": daily,
                                "at": datetime.fromtimestamp(at, UTC).isoformat()}
            if entry_premium_check is not None and max_entry_premium_pct > 0:
                premium = entry_premium_check(str(pick["mint"]), entry_price)
                if premium is None and require_readings:
                    LOGGER.info("wide-fresh: skipped %s: entry premium unreadable", str(pick["mint"])[:8])
                    return {"agent_id": agent_id, "mode": "shadow",
                            "live_execution": False, "exits": exits, "entry": None,
                            "skipped_entry": {"mint": pick["mint"], "premium_pct": None},
                            "daily_realized_pnl_usd": daily,
                            "at": datetime.fromtimestamp(at, UTC).isoformat()}
                if premium is not None and premium > max_entry_premium_pct:
                    LOGGER.info(
                        "wide-fresh: skipped %s: entry price is %.1f%% above its "
                        "recent median (limit %g%%)", str(pick["mint"])[:8], premium,
                        max_entry_premium_pct)
                    return {"agent_id": agent_id, "mode": "shadow",
                            "live_execution": False, "exits": exits, "entry": None,
                            "skipped_entry": {"mint": pick["mint"],
                                              "premium_pct": round(premium, 1)},
                            "daily_realized_pnl_usd": daily,
                            "at": datetime.fromtimestamp(at, UTC).isoformat()}
            book.reserve_shadow_buy(
                agent_id=agent_id, mint=pick["mint"],
                symbol=str(pick.get("symbol") or pick["mint"][:6]),
                amount_usd=order_usd, entry_price=entry_price,
                price_currency=str(pick.get("price_currency") or "UNKNOWN"),
                entry_liquidity_usd=float(pick.get("liquidity_usd") or 0),
                max_open_positions=max_open_positions,
                max_order_usd=order_usd,
                pair_address=pick.get("pair_address"),
                pair_created_at_ms=pick.get("pair_created_at_ms"),
                decision=str(pick.get("decision")),
                live_blocked=live_blocked,
            )
            entry = {"mint": pick["mint"], "symbol": pick.get("symbol"),
                     "decision": pick.get("decision"), "price": entry_price,
                     "board_price": pick["price"], "live_blocked": live_blocked,
                     "venue": venues.get(str(pick["mint"])),
                     "pair_created_at_ms": pick.get("pair_created_at_ms")}
    return {"agent_id": agent_id, "mode": "shadow", "live_execution": False,
            "exits": exits, "entry": entry, "daily_realized_pnl_usd": daily,
            "at": datetime.fromtimestamp(at, UTC).isoformat()}


def main(argv: Sequence[str] | None = None) -> None:
    from .eval_cli import _load_dotenv

    _load_dotenv()
    parser = argparse.ArgumentParser(
        prog="launch-guard-wide-fresh",
        description="wide-fresh-v1: wide-v1 plus a fresh-setup re-entry gate "
        "(paper only, never trades real money)")
    parser.add_argument(
        "--book", default=os.getenv("WIDE_FRESH_BOOK_PATH", DEFAULT_WIDE_FRESH_BOOK))
    parser.add_argument("--interval", type=float, default=60.0)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    book = WideFreshCapitalBook(args.book)
    book.initialize(30)
    if args.status:
        payload = book.load() or {}
        account = payload.get("agents", {}).get(WIDE_FRESH_AGENT_ID, {})
        print(json.dumps({**book.performance(WIDE_FRESH_AGENT_ID),
                          "open": account.get("positions", {}),
                          "fresh_gate": account.get("fresh_gate", {})}, indent=2))
        return
    policy = ShadowRecoveryPolicy.from_env()
    order_usd = paper_order_usd()
    decisions = wide_decisions()
    max_open = int(_env_float("WIDE_MAX_OPEN_POSITIONS", 4))
    snapshot_path = os.getenv("RECOMMENDATION_SNAPSHOT_PATH",
                              "launch_guard_recommendations.json")
    LOGGER.warning("wide-fresh-v1 (paper only): %s, %d open positions max",
                   ", ".join(decisions), max_open)
    while True:
        try:
            result = asyncio.run(wide_fresh_cycle(
                book, _read_snapshot(snapshot_path), policy=policy,
                decisions=decisions, max_open_positions=max_open,
                order_usd=order_usd,
                max_daily_loss_usd=paper_daily_loss_usd(order_usd),
                min_token_age_minutes=paper_min_token_age_minutes(),
                rug_block_hours=paper_rug_block_hours(),
                rug_loss_pct=paper_rug_loss_pct(),
                young_buy_minutes=paper_young_buy_minutes(),
                young_rebuy_after_minutes=paper_young_rebuy_after_minutes()))
            for review in result["exits"]:
                if "fill" in review:
                    LOGGER.info("WIDE-FRESH SELL %s %s %s", review["mint"][:8],
                                review["state"], review["reasons"][-1])
            if result["entry"]:
                entry = result["entry"]
                LOGGER.info("WIDE-FRESH BUY %s %s @ %s%s", entry["symbol"],
                            entry["decision"], entry["price"],
                            " (live would skip)" if entry["live_blocked"] else "")
        except (ValueError, OSError, RuntimeError) as exc:
            LOGGER.warning("wide-fresh cycle skipped: %s", exc)
        if args.once:
            return
        time.sleep(max(args.interval, 30.0))


if __name__ == "__main__":
    main()
