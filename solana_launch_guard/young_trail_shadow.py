"""young-trail-v1 and young-dip-v1: paper-only variants of young-big-v1.

young-big-v1 (+15% take, -10% stop, 10-minute hold on tokens under 12 minutes
old) loses mostly on fast stop-outs. A replay of its 56 entries with 5-second
prices (2026-10-05) found two leads, both small samples:

  - Of its 30 losers, 12 first rose 3% or more and 7 rose 8% or more before
    falling. Trailing 5 points behind the peak once the gain passed +5% (take
    and stop unchanged) cut the replay's loss from -$23 to -$9 on 56 trades
    (95% range of the gain about -$4 to +$40).
  - Winners had dropped a median 9.7% in the minute before entry, losers were up
    1.3% (8 and 12 trades with the field logged).

Each variant runs the same entry signals and filters as young-big-v1 (the
YOUNG_BIG_* settings are shared, so the three books differ only where stated) and
keeps its own capital book:

  young-trail-v1   the ratchet exit: once the peak gain reaches YOUNG_TRAIL_ARM_PCT
                   (default 5), sell when the gain falls YOUNG_TRAIL_PCT points
                   (default 5) below the peak. Take, stop and hold as young-big.
  young-dip-v1     the ratchet plus a dip entry: buy only a token whose price fell
                   at least YOUNG_DIP_MIN_DROP_PCT (default 3) over the last
                   minute; no price history for that minute means skip.

Run with `python -m solana_launch_guard.young_trail_shadow --variant trail|dip`.
Paper only, never touches real money, never calls the model.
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
from datetime import datetime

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
from .jupiter_quotes import JupiterQuotes, held_board_rows, jupiter_prices, without_mints
from .momentum_take_shadow import _env_float, momentum_take_decisions
from .position_quotes import held_mints
from .swing_strategy import _read_snapshot
from .wide_fresh_shadow import wide_fresh_cycle
from .wide_shadow import paper_daily_loss_usd, paper_order_usd
from .young_big_shadow import young_big_max_token_age_minutes, young_big_policy
from .young_rebuy import (
    DEFAULT_WATCH_PATH,
    REBUY_DECISION,
    RebuyConfig,
    RebuyWatcher,
    execute_rebuy,
)

LOGGER = logging.getLogger("solana_launch_guard.young_trail")

TRAIL_AGENT_ID = "young-trail-v1"
DIP_AGENT_ID = "young-dip-v1"
STEP_AGENT_ID = "young-step-v1"
GUARD_AGENT_ID = "young-guard-v1"
REBUY_AGENT_ID = "young-rebuy-v1"
COMBO_AGENT_ID = "young-combo-v1"
AGED_AGENT_ID = "young-aged-v1"
DEFAULT_TRAIL_BOOK = "launch_guard_young_trail_capital.json"
DEFAULT_DIP_BOOK = "launch_guard_young_dip_capital.json"
DEFAULT_STEP_BOOK = "launch_guard_young_step_capital.json"
DEFAULT_GUARD_BOOK = "launch_guard_young_guard_capital.json"
DEFAULT_REBUY_BOOK = "launch_guard_young_rebuy_capital.json"
DEFAULT_COMBO_BOOK = "launch_guard_young_combo_capital.json"
DEFAULT_COMBO_WATCH_PATH = "launch_guard_young_combo_watches.json"
DEFAULT_AGED_BOOK = "launch_guard_young_aged_capital.json"
DEFAULT_AGED_WATCH_PATH = "launch_guard_young_aged_watches.json"
FAST_PRICES_DB = os.getenv("FAST_PRICES_DB", "launch_guard_fast_prices.db")


class YoungTrailCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (TRAIL_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


class YoungDipCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (DIP_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


class YoungStepCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (STEP_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


def young_step_policy(base: ShadowRecoveryPolicy | None = None) -> ShadowRecoveryPolicy:
    """young-big's entries with no take-profit and the step ladder instead: every
    YOUNG_STEP_PCT (default 7) the peak climbs above the last earned level, that level
    is banked and the exit floor is it less YOUNG_STEP_GIVEBACK_PCT (default 5). The
    hard stop still guards the trade before the first level. YOUNG_STEP_MAX_HOLD_SECONDS
    (default 900, the 15 minutes the replay covered) ends a stalled trade. 5%/8% was the
    best no-take setting in the 2026-10-06 replay (56 young-big entries: -$8.3 against
    young-trail's -$9.1, with 6 wins over +30% against 2)."""
    step = _env_float("YOUNG_STEP_PCT", 7.0)
    giveback = _env_float("YOUNG_STEP_GIVEBACK_PCT", 5.0)
    hold = _env_float("YOUNG_STEP_MAX_HOLD_SECONDS", 900.0)
    if step <= 0 or not 0 < giveback < 100 or hold <= 0:
        raise ValueError(
            "YOUNG_STEP_PCT must be positive, YOUNG_STEP_GIVEBACK_PCT between 0 and 100 "
            "and YOUNG_STEP_MAX_HOLD_SECONDS positive")
    confirm = int(_env_float("YOUNG_STEP_CONFIRM_READINGS", 2.0))
    deep = _env_float("YOUNG_STEP_DEEP_GAP_PCT", 7.0)
    if confirm < 1 or deep < 0:
        raise ValueError(
            "YOUNG_STEP_CONFIRM_READINGS must be at least 1 and YOUNG_STEP_DEEP_GAP_PCT "
            "must not be negative")
    # YOUNG_STEP_FLOOR_FROM_STOP=1: the floor under each level is the level less the entry
    # stop's own dollar distance (see ShadowRecoveryPolicy.step_floor_from_stop); the giveback
    # setting is then unused.
    return dataclasses.replace(
        young_big_policy(base), early_take_pct=0.0, max_hold_seconds=hold,
        stagnation_window_seconds=max(hold * 2, 1800.0),
        step_ratchet_pct=step, step_giveback_pct=giveback,
        step_floor_from_stop=_env_float("YOUNG_STEP_FLOOR_FROM_STOP", 0.0) > 0,
        ladder_after_recovery=_env_float("YOUNG_LADDER_AFTER_RECOVERY", 1.0) > 0,
        step_confirm_readings=confirm, step_deep_gap_pct=deep)


class YoungGuardCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GUARD_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


class YoungRebuyCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (REBUY_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


class YoungAgedCapitalBook(CapitalBook):
    """young-aged-v1: young-combo-v1's rules on tokens YOUNG_AGED_MIN..MAX_TOKEN_AGE_MINUTES old
    (default 9 to 30) instead of under 12. Of young-big's 94 logged entries, the 22 made at 9-12
    minutes won 73% for +$16.32; the 70 younger ones lost $12.57 (2026-10-09). Tokens past 12
    minutes were never bought (the age cap), so this also finds out how they do."""
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (AGED_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


class YoungComboCapitalBook(CapitalBook):
    """young-combo-v1, the first of the merged young agents: young-big's entries and exit
    (+15% take, -10% stop, 10 min) with a re-buy watcher after every exit whose peak was
    +10% to +30% (RebuyConfig.combo_from_env), the re-buy using the same exit."""
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (COMBO_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


def young_guard_policy(base: ShadowRecoveryPolicy | None = None) -> ShadowRecoveryPolicy:
    """young-big's entries with no take-profit and one floor: the entry stop's distance
    (YOUNG_GUARD_TRAIL_PCT points, default 10) behind the peak, never under the entry
    stop. A price under the floor must stay there YOUNG_GUARD_CONFIRM_READINGS polls
    (default 2, about 10 s) before it sells, and that includes the initial stop; a price
    more than YOUNG_STEP_DEEP_GAP_PCT (default 7) under the floor sells at once. Replay
    (2026-10-06, 187 recorded entries): +$5.4 against -$58.1 without the guard on the
    initial stop and -$61.8 for young-step; on 56 young-big entries +$40.0. One replay with
    a wide range, so this is a paper test."""
    trail = _env_float("YOUNG_GUARD_TRAIL_PCT", 10.0)
    confirm = int(_env_float("YOUNG_GUARD_CONFIRM_READINGS", 2.0))
    hold = _env_float("YOUNG_GUARD_MAX_HOLD_SECONDS", 900.0)
    deep = _env_float("YOUNG_STEP_DEEP_GAP_PCT", 7.0)
    if trail <= 0 or confirm < 1 or hold <= 0 or deep < 0:
        raise ValueError(
            "YOUNG_GUARD_TRAIL_PCT and YOUNG_GUARD_MAX_HOLD_SECONDS must be positive, "
            "YOUNG_GUARD_CONFIRM_READINGS at least 1 and YOUNG_STEP_DEEP_GAP_PCT not negative")
    return dataclasses.replace(
        young_big_policy(base), early_take_pct=0.0, max_hold_seconds=hold,
        stagnation_window_seconds=max(hold * 2, 1800.0),
        peak_trail_pts=trail, step_confirm_readings=confirm, step_deep_gap_pct=deep,
        ladder_after_recovery=_env_float("YOUNG_LADDER_AFTER_RECOVERY", 1.0) > 0)


def young_trail_policy(base: ShadowRecoveryPolicy | None = None) -> ShadowRecoveryPolicy:
    """young-big's policy (take, stop, hold) plus the ratchet."""
    arm = _env_float("YOUNG_TRAIL_ARM_PCT", 5.0)
    trail = _env_float("YOUNG_TRAIL_PCT", 5.0)
    if arm <= 0 or trail <= 0:
        raise ValueError("YOUNG_TRAIL_ARM_PCT and YOUNG_TRAIL_PCT must be positive")
    return dataclasses.replace(
        young_big_policy(base), ratchet_arm_pct=arm, ratchet_trail_pct=trail)


def combo_policy() -> ShadowRecoveryPolicy:
    """young-big's policy with the combo's own stop (YOUNG_COMBO_STOP_LOSS_PCT, default: young-big's).
    young-big's 104 replayed trades did far better on a 3-5% stop than on 10% (fewer deep fills)."""
    policy = young_big_policy()
    stop = _env_float("YOUNG_COMBO_STOP_LOSS_PCT", policy.stop_loss_pct)
    if not 0 < stop < 100:
        raise ValueError("YOUNG_COMBO_STOP_LOSS_PCT must be between 0 and 100")
    return dataclasses.replace(policy, stop_loss_pct=stop)


def rebuy_prior_rise_block(rise: float | None, limit: float) -> str | None:
    """Why young-combo-v1 / young-aged-v1 must not re-buy now, or None. The same rule as their normal entry: a token up
    more than `limit` % over the last minute is skipped. An unreadable change passes (a re-buy only exists because the
    token was being polled). All 6 of young-combo's re-buys to 2026-10-15 made -$11.82 (1 rug, -97%) against +$9.54 for
    its 15 normal entries; the one rug was a re-buy at +12.5% in 60 s."""
    if limit > 0 and rise is not None and rise > limit:
        return f"up {rise:.0f}% over the last minute (limit {limit:g}%)"
    return None


def entry_window(variant: str) -> tuple[float, float, float]:
    """(minimum token age, maximum token age in minutes, maximum rise over the last minute in %)
    for a young variant. young-combo-v1 and young-aged-v1 skip a token up more than
    YOUNG_COMBO_MAX_PRIOR_RISE_PCT (default 2) in the last minute: of young-big's logged entries
    the 11 bought after a rise over 2% lost $13 (7 at 2-5% -$4.71, 4 over 5% -$8.32), the rest
    made money. The other variants keep YOUNG_BIG_MAX_PRIOR_RISE_PCT (default 5)."""
    merged = variant in ("combo", "aged")
    rise = (_env_float("YOUNG_COMBO_MAX_PRIOR_RISE_PCT", 2.0) if merged
            else _env_float("YOUNG_BIG_MAX_PRIOR_RISE_PCT", 5.0))
    if variant == "aged":
        low = _env_float("YOUNG_AGED_MIN_TOKEN_AGE_MINUTES", 9.0)
        high = _env_float("YOUNG_AGED_MAX_TOKEN_AGE_MINUTES", 30.0)
    elif variant == "combo":
        low, high = _env_float("YOUNG_COMBO_MIN_TOKEN_AGE_MINUTES", 0.0), young_big_max_token_age_minutes()
    else:
        low, high = 0.0, young_big_max_token_age_minutes()
    if low < 0 or high <= low or rise < 0:
        raise ValueError("token age window must be 0 <= min < max and the rise limit not negative")
    return low, high, rise


def young_dip_max_prior_change_pct() -> float:
    """The last-minute change at or below which young-dip-v1 will buy (negative)."""
    drop = _env_float("YOUNG_DIP_MIN_DROP_PCT", 3.0)
    if drop < 0:
        raise ValueError("YOUNG_DIP_MIN_DROP_PCT must not be negative")
    return -drop


def main(argv: Sequence[str] | None = None) -> None:
    from .eval_cli import _load_dotenv

    _load_dotenv()
    parser = argparse.ArgumentParser(
        prog="launch-guard-young-trail",
        description="young-trail-v1 / young-dip-v1: paper-only young-big variants "
        "(never trades real money)")
    parser.add_argument("--variant", choices=("trail", "dip", "step", "guard", "rebuy", "combo", "aged"), required=True)
    parser.add_argument("--book", default=None)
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
    dip = args.variant == "dip"
    step = args.variant == "step"
    guard = args.variant in ("guard", "rebuy")      # young-rebuy-v1 runs young-guard's rules
    rebuy = args.variant == "rebuy"
    aged = args.variant == "aged"       # young-aged-v1: young-combo-v1 on 9-30 minute old tokens
    combo = args.variant in ("combo", "aged")   # young-big's rules plus the re-buy watcher
    agent_id = (DIP_AGENT_ID if dip else STEP_AGENT_ID if step else REBUY_AGENT_ID if rebuy
                else AGED_AGENT_ID if aged else COMBO_AGENT_ID if combo
                else GUARD_AGENT_ID if guard else TRAIL_AGENT_ID)
    book_path = args.book or (
        os.getenv("YOUNG_AGED_BOOK_PATH", DEFAULT_AGED_BOOK) if aged
        else os.getenv("YOUNG_COMBO_BOOK_PATH", DEFAULT_COMBO_BOOK) if combo
        else os.getenv("YOUNG_DIP_BOOK_PATH", DEFAULT_DIP_BOOK) if dip
        else os.getenv("YOUNG_STEP_BOOK_PATH", DEFAULT_STEP_BOOK) if step
        else os.getenv("YOUNG_REBUY_BOOK_PATH", DEFAULT_REBUY_BOOK) if rebuy
        else os.getenv("YOUNG_GUARD_BOOK_PATH", DEFAULT_GUARD_BOOK) if guard
        else os.getenv("YOUNG_TRAIL_BOOK_PATH", DEFAULT_TRAIL_BOOK))
    book = (YoungAgedCapitalBook if aged else YoungComboCapitalBook if combo else YoungDipCapitalBook if dip else YoungStepCapitalBook if step
            else YoungRebuyCapitalBook if rebuy else YoungGuardCapitalBook if guard
            else YoungTrailCapitalBook)(book_path)
    book.initialize(40)  # four $10 positions, as young-big-v1
    if args.status:
        payload = book.load() or {}
        open_positions = payload.get("agents", {}).get(agent_id, {}).get("positions", {})
        print(json.dumps({**book.performance(agent_id), "open": open_positions}, indent=2))
        return
    policy = (combo_policy() if combo else young_step_policy() if step
              else young_guard_policy() if guard else young_trail_policy())
    min_age, max_age, max_rise = entry_window(args.variant)
    order_usd = paper_order_usd()
    jupiter = JupiterQuotes()
    venue_lookup = VenueLookup() if lookups_enabled() else None
    floor_skips = FloorSkipLog(agent_id)
    fast_interval = max(args.fast_interval, 3.0)
    decisions = momentum_take_decisions()
    max_open = int(_env_float("YOUNG_BIG_MAX_OPEN_POSITIONS", 4))
    max_change = young_dip_max_prior_change_pct() if dip else None
    watcher = (RebuyWatcher(RebuyConfig.from_env(),
                            os.getenv("YOUNG_REBUY_WATCH_PATH", DEFAULT_WATCH_PATH)) if rebuy
               else RebuyWatcher(RebuyConfig.combo_from_env(),
                                 os.getenv("YOUNG_AGED_WATCH_PATH", DEFAULT_AGED_WATCH_PATH)) if aged
               else RebuyWatcher(RebuyConfig.combo_from_env(),
                                 os.getenv("YOUNG_COMBO_WATCH_PATH", DEFAULT_COMBO_WATCH_PATH)) if combo
               else None)
    snapshot_path = os.getenv(
        "RECOMMENDATION_SNAPSHOT_PATH", "launch_guard_recommendations.json")
    exit_text = (
        f"take +{policy.early_take_pct:g}% (young-big's exit), plus a re-buy after any exit "
        f"that peaked +{watcher.config.min_peak_pct:g}..{watcher.config.max_peak_pct:g}%: "
        f"{watcher.config.min_pullback_pct:g}% under the sale, {watcher.config.bounce_pct:g}% "
        f"bounce, within {watcher.config.window_minutes:g} min" if combo and watcher is not None else
        ("young-guard rules plus a re-buy after the pullback: " if rebuy else "") +
        f"peak trail {policy.peak_trail_pts:g} points behind the peak with a "
        f"{policy.step_confirm_readings}-poll guard on the whole floor (no take)" if guard else
        f"step ladder every +{policy.step_ratchet_pct:g}% with a {policy.step_giveback_pct:g}% "
        f"floor (no take)" if step else
        f"take +{policy.early_take_pct:g}%, ratchet {policy.ratchet_trail_pct:g} points behind "
        f"the peak once +{policy.ratchet_arm_pct:g}%")
    LOGGER.warning(
        "%s (paper only): %s on tokens %g to %g min old, skip if up more than %g%% in the last "
        "minute, stop -%g%%, hold %gs, %s%s, %d open positions max",
        agent_id, ", ".join(decisions), min_age, max_age, max_rise, policy.stop_loss_pct,
        policy.max_hold_seconds, exit_text,
        f", dip entry (last minute <= {max_change:g}%)" if max_change is not None else "",
        max_open)
    while True:
        try:
            snapshot = _read_snapshot(snapshot_path)
            symbols = {m: str(p.get("symbol") or m[:8]) for m, p in (
                (book.load() or {}).get("agents", {}).get(agent_id, {})
                .get("positions", {})).items()}
            held = held_mints([book_path])
            jupiter.board_rows.update(held_board_rows(snapshot, held))
            snapshot = without_mints(snapshot, held)
            result = asyncio.run(wide_fresh_cycle(
                book, snapshot, policy=policy,
                decisions=decisions, max_open_positions=max_open,
                agent_id=agent_id, order_usd=order_usd,
                max_daily_loss_usd=paper_daily_loss_usd(order_usd),
                min_token_age_minutes=min_age, max_token_age_minutes=max_age,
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
                max_prior_rise_pct=max_rise,
                max_prior_change_pct=max_change,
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
                    record_exit(exit_context_path(), agent_id, review)
                    # only a full sale starts a watch: a partial one (the 2x / 3x stake recovery)
                    # leaves the position open
                    if watcher is not None and review["fill"].get("position_closed", True):
                        fill = review["fill"]
                        entry_price = float(fill.get("entry_price") or 0)
                        try:
                            exit_at = datetime.fromisoformat(str(fill["closed_at"])).timestamp()
                        except (KeyError, ValueError):
                            exit_at = time.time()
                        peak = float(review.get("post_entry_peak") or 0)
                        peak_pct = (peak / entry_price - 1) * 100 if peak > 0 and entry_price > 0 else None
                        if watcher.on_exit(
                                mint=review["mint"],
                                symbol=symbols.get(review["mint"], review["mint"][:8]),
                                exit_price=entry_price * (1 + float(review.get("return_pct") or 0) / 100),
                                exit_at=exit_at, return_pct=float(fill.get("return_pct") or 0),
                                was_rebuy=fill.get("decision") == REBUY_DECISION,
                                peak_pct=peak_pct):
                            LOGGER.info("YOUNG-REBUY WATCH %s sold at %+.1f%% (peak %s)",
                                        review["mint"][:8], float(fill.get("return_pct") or 0),
                                        "?" if peak_pct is None else f"{peak_pct:+.0f}%")
                    LOGGER.info("%s SELL %s %s %s", agent_id.upper(), review["mint"][:8],
                                review["state"], review["reasons"][-1])
            if watcher is not None and watcher.active:
                for trigger in watcher.step(jupiter_prices(watcher.mints())):
                    if combo:
                        # young-combo's normal entry skips a token up more than max_rise in the last minute; the
                        # re-buy used to bypass that (its KnightDog re-buy, +12.5% in 60 s, was a -97% rug)
                        blocked = rebuy_prior_rise_block(change_over_last_minute(
                            FAST_PRICES_DB, trigger["mint"], time.time()), max_rise)
                        if blocked:
                            LOGGER.info("YOUNG-REBUY skipped %s: %s", str(trigger["mint"])[:8], blocked)
                            continue
                    opened = execute_rebuy(book, agent_id, trigger, order_usd=order_usd,
                                           max_open=max_open)
                    if opened is not None:
                        if venue_lookup is not None:
                            record_entry(context_path(), agent_id, {
                                "mint": trigger["mint"], "symbol": trigger["symbol"],
                                "decision": REBUY_DECISION, "price": trigger["price"],
                                "board_price": trigger["price"], "venue": None,
                                "pair_created_at_ms": None})
                        LOGGER.info(
                            "YOUNG-REBUY BUY %s @ %s: %.0f%% pullback, now %+.1f%% vs the stop, "
                            "bounced %.0f%% off the low, %.0f s after the exit",
                            trigger["symbol"], trigger["price"], trigger["pullback_pct"],
                            trigger["vs_exit_pct"],
                            (trigger["price"] / trigger["low"] - 1) * 100, trigger["waited_s"])
            if result["entry"]:
                entry = result["entry"]
                if venue_lookup is not None:
                    record_entry(context_path(), agent_id, entry, flow_fn=jupiter_flow_fields)
                LOGGER.info("%s BUY %s %s @ %s (board %s, venue %s)", agent_id.upper(),
                            entry["symbol"], entry["decision"], entry["price"],
                            entry["board_price"], entry.get("venue"))
        except (ValueError, OSError, RuntimeError) as exc:
            LOGGER.warning("%s cycle skipped: %s", agent_id, exc)
        if args.once:
            return
        flat = not held_mints([book_path]) and not (watcher is not None and watcher.active)
        time.sleep(max(args.interval, 15.0) if flat else fast_interval)


if __name__ == "__main__":
    main()
