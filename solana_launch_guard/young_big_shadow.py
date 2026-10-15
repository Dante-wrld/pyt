"""young-big-v1: a paper-only book testing a big target on very young tokens.

momentum-take-v1's flat +2% take caps a trade that is mostly wrong in the
other direction: stopped trades average -19% while wins average +2%, so it
would need an ~86% hit rate to beat the 1.2% round-trip cost. A replay of 149
of its real entries (price paths from board_samples) found one lead: on
tokens under 30 minutes old, a 15% target with a 10% stop and a 10-minute
hold returned +8.7% per trade (47 trades, standard error 4.2) - and about
+1.5% per trade across all ages, which was not significant. Tokens over two
hours old were negative either way. Cutting losers early or using tighter
early stops made it worse (many dumps recover), so none is used here.

This book is that exit on the same MOMENTUM BUY signals, young tokens only,
next to momentum-take-v1 as the control (same entries, flat +2%, all ages):

  - YOUNG_BIG_MAX_TOKEN_AGE_MINUTES (default 30): skip tokens at or above it.
  - YOUNG_BIG_TAKE_PCT (default 15): sell everything at this gain.
  - YOUNG_BIG_STOP_LOSS_PCT (default 10): hard stop.
  - YOUNG_BIG_MAX_HOLD_SECONDS (default 600): sell whatever is left then.
  - YOUNG_BIG_MAX_ENTRY_DEVIATION_PCT (default 25, 0 = off): skip an entry whose fresh
    Jupiter price is further than this from the board price the signal used.
  - YOUNG_BIG_MAX_PRIOR_RISE_PCT (default 5, 0 = off): skip a token whose price rose more
    than this over the last minute (the dead trades were bought after a bounce; unknown
    never blocks).
  - YOUNG_BIG_MAX_VOLATILITY_PCT (default 10, 0 = off): skip a token whose last ~30 s
    were violent (std dev of its 5-second moves at or above this %); unknown never blocks.
  - YOUNG_BIG_MAX_ENTRY_PREMIUM_PCT (default 1, 0 = off): skip an entry whose price is more
    than this % above the median of the token's prior ~35 s (buying a one-tick spike).
  - YOUNG_BIG_INTERVAL_SECONDS (default 15, minimum 15): poll cadence while flat.
  - YOUNG_BIG_FAST_INTERVAL_SECONDS (default 5, minimum 3): cadence while holding.

Prices: the board (DEX Screener) only moves every ~30 s, so while a position is
open this book prices it from Jupiter every YOUNG_BIG_FAST_INTERVAL_SECONDS
(default 5, the minimum 3; Jupiter updates every ~5 s) instead of every
YOUNG_BIG_INTERVAL_SECONDS (default 15, used while flat), keeping the board's
liquidity and flow fields, and the entry fill uses a fresh Jupiter price too.
If Jupiter fails, the last board quote is used. Early replay trades showed stops
gapping to -15% and -23% on the old 15 s / 30 s-old prices.

The take, stop and hold are the only exits that can act on a position: the
lock stop and the peak-drawdown trailing stop are switched off so the live
result matches the replay (a liquidity collapse still exits at once). The
shared entry rules apply: the chase guard (PAPER_CHASE_MAX_M5_PCT), the rug
block and the young-buy re-entry rule. It never touches real money and never
calls the model. Compare it in `launch-guard-eval books`.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging
import os
import time
from collections.abc import Sequence

from .agent_capital import CapitalBook
from .agents import AgentRole
from .entry_context import (
    FloorSkipLog,
    VenueLookup,
    change_over_last_minute,
    context_path,
    entry_premium,
    exit_context_path,
    jupiter_flow_fields,
    lookups_enabled,
    recent_volatility,
    record_entry,
    record_exit,
)
from .hunter_shadow_strategy import (
    ShadowRecoveryPolicy,
    paper_rug_block_hours,
    paper_rug_loss_pct,
    paper_young_buy_minutes,
    paper_young_rebuy_after_minutes,
)
from .jupiter_quotes import JupiterQuotes, held_board_rows, without_mints
from .momentum_take_shadow import _env_float, momentum_take_decisions
from .position_quotes import held_mints
from .swing_strategy import _read_snapshot
from .wide_fresh_shadow import wide_fresh_cycle
from .wide_shadow import paper_daily_loss_usd, paper_order_usd

LOGGER = logging.getLogger("solana_launch_guard.young_big")

YOUNG_BIG_AGENT_ID = "young-big-v1"
DEFAULT_YOUNG_BIG_BOOK = "launch_guard_young_big_capital.json"
FAST_PRICES_DB = os.getenv("FAST_PRICES_DB", "launch_guard_fast_prices.db")


class YoungBigCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (YOUNG_BIG_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


def young_big_max_token_age_minutes() -> float:
    amount = _env_float("YOUNG_BIG_MAX_TOKEN_AGE_MINUTES", 30.0)
    if amount <= 0:
        raise ValueError("YOUNG_BIG_MAX_TOKEN_AGE_MINUTES must be positive")
    return amount


def young_big_policy(
    base: ShadowRecoveryPolicy | None = None,
) -> ShadowRecoveryPolicy:
    """The shared policy with only the take, stop and hold limit able to exit."""
    base = base or ShadowRecoveryPolicy.from_env()
    take = _env_float("YOUNG_BIG_TAKE_PCT", 15.0)
    stop = _env_float("YOUNG_BIG_STOP_LOSS_PCT", 10.0)
    max_hold = _env_float("YOUNG_BIG_MAX_HOLD_SECONDS", 600.0)
    if take <= 0 or not 0 < stop < 100 or max_hold <= 0:
        raise ValueError(
            "YOUNG_BIG_TAKE_PCT and YOUNG_BIG_MAX_HOLD_SECONDS must be positive "
            "and YOUNG_BIG_STOP_LOSS_PCT between 0 and 100"
        )
    return dataclasses.replace(
        base, early_take_pct=take, stop_loss_pct=stop, max_hold_seconds=max_hold,
        stagnation_window_seconds=max(max_hold * 2, 1800.0),
        lock_after_gain_pct=0.0, trailing_stop_pct=1000.0,
        young_token_minutes=0.0,
    )


def main(argv: Sequence[str] | None = None) -> None:
    from .eval_cli import _load_dotenv

    _load_dotenv()
    parser = argparse.ArgumentParser(
        prog="launch-guard-young-big",
        description="young-big-v1: paper-only book for MOMENTUM BUY on tokens "
        "under 30 minutes old with a 15%% take, 10%% stop and 10-minute hold "
        "(never trades real money)",
    )
    parser.add_argument(
        "--book", default=os.getenv("YOUNG_BIG_BOOK_PATH", DEFAULT_YOUNG_BIG_BOOK))
    parser.add_argument(
        "--interval", type=float,
        default=_env_float("YOUNG_BIG_INTERVAL_SECONDS", 15.0))
    parser.add_argument(
        "--fast-interval", type=float,
        default=_env_float("YOUNG_BIG_FAST_INTERVAL_SECONDS", 5.0))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    book = YoungBigCapitalBook(args.book)
    book.initialize(40)  # four $10 positions
    if args.status:
        payload = book.load() or {}
        open_positions = (
            payload.get("agents", {}).get(YOUNG_BIG_AGENT_ID, {}).get("positions", {}))
        print(json.dumps(
            {**book.performance(YOUNG_BIG_AGENT_ID), "open": open_positions}, indent=2))
        return
    policy = young_big_policy()
    max_age = young_big_max_token_age_minutes()
    order_usd = paper_order_usd()
    jupiter = JupiterQuotes()
    venue_lookup = VenueLookup() if lookups_enabled() else None
    floor_skips = FloorSkipLog(YOUNG_BIG_AGENT_ID)
    fast_interval = max(args.fast_interval, 3.0)
    decisions = momentum_take_decisions()
    max_open = int(_env_float("YOUNG_BIG_MAX_OPEN_POSITIONS", 4))
    snapshot_path = os.getenv(
        "RECOMMENDATION_SNAPSHOT_PATH", "launch_guard_recommendations.json")
    LOGGER.warning(
        "young-big-v1 (paper only): %s on tokens under %g min, take +%g%%, stop "
        "-%g%%, hold %gs, %d open positions max",
        ", ".join(decisions), max_age, policy.early_take_pct, policy.stop_loss_pct,
        policy.max_hold_seconds, max_open)
    while True:
        try:
            snapshot = _read_snapshot(snapshot_path)
            held = held_mints([args.book])
            jupiter.board_rows.update(held_board_rows(snapshot, held))
            snapshot = without_mints(snapshot, held)
            result = asyncio.run(wide_fresh_cycle(
                book, snapshot, policy=policy,
                decisions=decisions, max_open_positions=max_open,
                agent_id=YOUNG_BIG_AGENT_ID, order_usd=order_usd,
                max_daily_loss_usd=paper_daily_loss_usd(order_usd),
                min_token_age_minutes=0.0, max_token_age_minutes=max_age,
                rug_block_hours=paper_rug_block_hours(),
                rug_loss_pct=paper_rug_loss_pct(),
                young_buy_minutes=paper_young_buy_minutes(),
                young_rebuy_after_minutes=paper_young_rebuy_after_minutes(),
                fetch_quotes=jupiter.quotes,
                refresh_entry_price=jupiter.entry_price,
                venue_lookup=venue_lookup,
                max_entry_deviation_pct=_env_float(
                    "YOUNG_BIG_MAX_ENTRY_DEVIATION_PCT", 25.0),
                prior_rise_check=lambda mint: change_over_last_minute(
                    FAST_PRICES_DB, mint, time.time()),
                max_prior_rise_pct=_env_float("YOUNG_BIG_MAX_PRIOR_RISE_PCT", 5.0),
                volatility_check=lambda mint: recent_volatility(
                    FAST_PRICES_DB, mint, time.time()),
                max_volatility_pct=_env_float("YOUNG_BIG_MAX_VOLATILITY_PCT", 10.0),
                entry_premium_check=lambda mint, price: entry_premium(
                    FAST_PRICES_DB, mint, price, time.time()),
                max_entry_premium_pct=_env_float("YOUNG_BIG_MAX_ENTRY_PREMIUM_PCT", 1.0),
                min_entry_liquidity_usd=_env_float("YOUNG_BIG_MIN_ENTRY_LIQUIDITY_USD", 20000.0),
                liquidity_skip=floor_skips,
            ))
            for review in result["exits"]:
                if "fill" in review:
                    record_exit(exit_context_path(), YOUNG_BIG_AGENT_ID, review)
                    LOGGER.info("YOUNG-BIG SELL %s %s %s", review["mint"][:8],
                                review["state"], review["reasons"][-1])
            if result["entry"]:
                entry = result["entry"]
                if venue_lookup is not None:
                    record_entry(context_path(), YOUNG_BIG_AGENT_ID, entry, flow_fn=jupiter_flow_fields)
                LOGGER.info("YOUNG-BIG BUY %s %s @ %s (board %s, venue %s)%s",
                            entry["symbol"], entry["decision"], entry["price"],
                            entry["board_price"], entry.get("venue"),
                            " (live would skip)" if entry["live_blocked"] else "")
        except (ValueError, OSError, RuntimeError) as exc:
            LOGGER.warning("young-big cycle skipped: %s", exc)
        if args.once:
            return
        flat = not held_mints([args.book])
        time.sleep(max(args.interval, 15.0) if flat else fast_interval)


if __name__ == "__main__":
    main()
