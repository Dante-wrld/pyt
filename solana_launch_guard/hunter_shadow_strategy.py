"""Deterministic, shadow-only recovery and position reviews.

These decisions never construct or broadcast a transaction. The existing
RiskArbiter remains the final authority for an entry proposal.
"""
from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .price_volume import PriceVolumeConfig
from .price_volume import entry_block_reason as pv_entry_block_reason


def _number(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


def _epoch(value: Any) -> float:
    """Accept either a numeric epoch (live_trial) or an ISO-8601 string
    (shadow's CapitalBook.mark_shadow_position uses datetime.isoformat())."""
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            return 0.0
    return 0.0


# Re-entry after repeated losses (live trial and shadow share this).
# A mint whose last REENTRY_LOSS_STREAK sells all lost money is blocked -
# until it "graduates": its price reclaims the entry price of the first
# trade in that losing streak, i.e. where we first judged it worth buying.
# A token that bled -23% after our entries and has since climbed back to
# that level is showing new strength, so it may be bought again (every
# other entry rule still applies). No time limit: it stays blocked until
# it proves itself.
REENTRY_LOSS_STREAK = 2


@dataclass(frozen=True)
class SellRecord:
    """One confirmed sell of a mint, oldest first: what it realized and the
    entry price of the position it came from (None when not recorded)."""

    realized_usd: float
    entry_price: float | None


def paper_min_token_age_minutes() -> float:
    """PAPER_MIN_TOKEN_AGE_MINUTES (default 0 = off): paper books and the
    hunter shadow loop ignore tokens younger than this. Minutes-old launches
    from the PumpPortal feed rugged paper positions -98% inside a minute;
    this skips that window while still allowing recent graduates."""
    raw = os.getenv("PAPER_MIN_TOKEN_AGE_MINUTES")
    if not raw:
        return 0.0
    amount = float(raw)
    if not math.isfinite(amount) or amount < 0:
        raise ValueError("PAPER_MIN_TOKEN_AGE_MINUTES must be zero or positive")
    return amount


def paper_rug_block_hours() -> float:
    """PAPER_RUG_BLOCK_HOURS (default 0 = off): after a paper position closes
    down PAPER_RUG_LOSS_PCT or more, that token cannot be bought again by the
    same book for this long. A token that just fell ~90% in one check and then
    pumped to a "new high" was bought twice and fell ~90% both times
    (-$8.87, -$9.08); a new-high rule cannot tell that from a recovery."""
    raw = os.getenv("PAPER_RUG_BLOCK_HOURS")
    if not raw:
        return 0.0
    hours = float(raw)
    if not math.isfinite(hours) or hours < 0:
        raise ValueError("PAPER_RUG_BLOCK_HOURS must be zero or positive")
    return hours


def paper_rug_loss_pct() -> float:
    """PAPER_RUG_LOSS_PCT (default 30): the closing loss that counts as a rug."""
    raw = os.getenv("PAPER_RUG_LOSS_PCT")
    pct = float(raw) if raw else 30.0
    if not math.isfinite(pct) or not 0 < pct < 100:
        raise ValueError("PAPER_RUG_LOSS_PCT must be between 0 and 100")
    return pct


def paper_young_buy_minutes() -> float:
    """PAPER_YOUNG_BUY_MINUTES (default 0 = off): a paper buy of a token
    younger than this counts as a "young" buy for PAPER_YOUNG_REBUY_AFTER_
    MINUTES."""
    raw = os.getenv("PAPER_YOUNG_BUY_MINUTES")
    minutes = float(raw) if raw else 0.0
    if not math.isfinite(minutes) or minutes < 0:
        raise ValueError("PAPER_YOUNG_BUY_MINUTES must be zero or positive")
    return minutes


def paper_young_rebuy_after_minutes() -> float:
    """PAPER_YOUNG_REBUY_AFTER_MINUTES (default 120): once a book has bought a
    token while it was under PAPER_YOUNG_BUY_MINUTES old, it will not buy that
    token again until the token itself is at least this old."""
    raw = os.getenv("PAPER_YOUNG_REBUY_AFTER_MINUTES")
    minutes = float(raw) if raw else 120.0
    if not math.isfinite(minutes) or minutes < 0:
        raise ValueError("PAPER_YOUNG_REBUY_AFTER_MINUTES must be zero or positive")
    return minutes


def hunter_reentry_cooldown_minutes() -> float:
    """HUNTER_REENTRY_COOLDOWN_MINUTES (default 0 = off): hunter-v1's paper loop
    will not buy a mint again until this long after its last exit on it. Its
    repeat entries made minutes after an exit lost $0.31-$1.22 a trade (34 trades,
    -$15 of its -$29.8) while repeats an hour or more apart made +$0.11 a
    trade. Separate from reentry_block_reason, which the live trial shares."""
    raw = os.getenv("HUNTER_REENTRY_COOLDOWN_MINUTES")
    minutes = float(raw) if raw else 0.0
    if not math.isfinite(minutes) or minutes < 0:
        raise ValueError("HUNTER_REENTRY_COOLDOWN_MINUTES must be zero or positive")
    return minutes


def last_exit_epoch(trades: list[dict[str, Any]], mint: str) -> float | None:
    """When the latest completed trade of this mint closed, if there is one."""
    latest: float | None = None
    for trade in trades:
        if trade.get("mint") != mint:
            continue
        try:
            closed = datetime.fromisoformat(str(trade["closed_at"])).timestamp()
        except (KeyError, ValueError):
            continue
        if latest is None or closed > latest:
            latest = closed
    return latest


def reentry_cooldown_reason(
    last_exit: float | None, now: float, cooldown_minutes: float
) -> str | None:
    """Why a buy of a recently sold mint waits, or None."""
    if cooldown_minutes <= 0 or last_exit is None:
        return None
    waited = (now - last_exit) / 60
    if waited >= cooldown_minutes:
        return None
    return (f"sold this mint {waited:.0f} min ago; waits {cooldown_minutes:g} min "
            f"after an exit (HUNTER_REENTRY_COOLDOWN_MINUTES)")


def too_young_reason(
    candidate: dict[str, Any], now: float, min_age_minutes: float
) -> str | None:
    """Why this candidate is too new for a paper entry, or None. An unknown
    age is blocked once the guard is on: it can't be shown to be old enough."""
    if min_age_minutes <= 0:
        return None
    created = _number(candidate.get("pair_created_at_ms"))
    if created <= 0:
        return "token age is unknown and PAPER_MIN_TOKEN_AGE_MINUTES is set"
    age_minutes = (now * 1000 - created) / 60_000
    if age_minutes < min_age_minutes:
        return (f"token is {age_minutes:.0f} min old, below "
                f"PAPER_MIN_TOKEN_AGE_MINUTES={min_age_minutes:g}")
    return None


def too_old_reason(
    candidate: dict[str, Any], now: float, max_age_minutes: float
) -> str | None:
    """Why this candidate is too old for a young-only paper book, or None
    (max_age_minutes <= 0 is off). An unknown age is blocked once the cap is
    on: it can't be shown to be young enough."""
    if max_age_minutes <= 0:
        return None
    created = _number(candidate.get("pair_created_at_ms"))
    if created <= 0:
        return "token age is unknown and a maximum token age is set"
    age_minutes = (now * 1000 - created) / 60_000
    if age_minutes >= max_age_minutes:
        return (f"token is {age_minutes:.0f} min old, at or above the "
                f"{max_age_minutes:g} min maximum")
    return None


def chase_block_reason(candidate: dict[str, Any], now: float) -> str | None:
    """Why a paper buy of a young token that has just run up is refused, or
    None. PAPER_CHASE_MAX_M5_PCT (default 0 = off): skip a token whose price
    rose at least this much over the last five minutes while it is younger than
    PAPER_CHASE_YOUNG_MINUTES (default 60). Chasing those was where the
    momentum-take book lost almost everything: tokens under 30 minutes old that
    had already run up 47% or more lost 35% on average (18% win rate), while
    the same run-up on an older token did no harm. An unknown run-up or age is
    not blocked: neither shows it chased a pump."""
    limit = _env_nonneg("PAPER_CHASE_MAX_M5_PCT")
    if limit <= 0:
        return None
    young_minutes = _env_nonneg("PAPER_CHASE_YOUNG_MINUTES", 60.0)
    change = candidate.get("price_change_m5_pct")
    created = _number(candidate.get("pair_created_at_ms"))
    if change is None or created <= 0:
        return None
    age_minutes = (now * 1000 - created) / 60_000
    if age_minutes >= young_minutes or _number(change) < limit:
        return None
    return (f"chasing a pump: up {_number(change):.0f}% in 5 min on a "
            f"{age_minutes:.0f} min old token (limit {limit:g}%)")


def _env_nonneg(name: str, default: float = 0.0) -> float:
    raw = os.getenv(name)
    value = float(raw) if raw else default
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be zero or positive")
    return value


def reentry_block_reason(
    sells: list[SellRecord], current_price: float,
    *, streak_needed: int = REENTRY_LOSS_STREAK,
) -> str | None:
    """Why a fresh buy of this mint is refused, or None if it may be bought."""
    streak = 0
    for sell in reversed(sells):
        if sell.realized_usd < 0:
            streak += 1
        else:
            break
    if streak < streak_needed:
        return None
    lost = sum(s.realized_usd for s in sells[-streak:])
    reclaim = sells[-streak].entry_price
    head = f"{streak} consecutive losing sells on this mint ({lost:+.2f} USD)"
    if reclaim is None or reclaim <= 0 or not math.isfinite(reclaim):
        return head + "; no entry price recorded to measure a recovery against"
    if current_price >= reclaim:
        return None  # graduated: back to where the losing streak began
    return (
        f"{head}; re-entry once price reclaims {reclaim:.6g} (first entry of "
        f"the streak), now {(current_price / reclaim - 1) * 100:+.1f}%"
    )


@dataclass(frozen=True)
class ShadowRecoveryPolicy:
    pullback_pct: float = 4.0
    confirmations: int = 3
    min_liquidity_usd: float = 5_000.0
    min_liquidity_retention_pct: float = 80.0
    min_score: int = 65
    buy_sell_ratio: float = 1.2
    momentum_buy_min_ratio: float = 1.5
    momentum_buy_min_trades: int = 50
    momentum_buy_min_liquidity_growth_pct: float = 20.0
    early_buy_min_ratio: float = 1.1
    early_buy_min_trades: int = 15
    trailing_activation_pct: float = 20.0
    trailing_stop_pct: float = 12.0
    # Once principal is recovered, the remainder is house money, not
    # original capital - a gradual, unconfirmed pullback (no real momentum
    # or selling-pressure evidence) earns more room before it's treated as
    # a trailing-stop exit, so a choppy consolidation isn't cut short right
    # before a much bigger continuation. This does NOT relax trend_break
    # (momentum + confirmed selling pressure) below - a fast, violent drop
    # is far more likely to be a rug heading toward zero than ordinary
    # volatility, and keeps exiting on the unchanged, tight threshold
    # regardless of principal_recovered.
    principal_recovered_trailing_stop_pct: float = 25.0
    # Unconditional price stop while the principal is still at risk. Every
    # other exit below needs corroborating flow evidence (heavy selling, a
    # collapsed pool, a prior +20% peak, or five quiet minutes), so a fast
    # drop absorbed by dip-buyers - buys >= sells, m5 only mildly negative -
    # could sit at -30%, -60%, -97% as HOLD with nothing bounding the loss.
    # Live 2026-09-23: single losses of -$4.87 and -$3.45 on $5 positions.
    # The evaluator's LadderRules has always simulated this stop
    # (stop_loss_pct=20), so without it here every backtest was more
    # protected than the bot it claimed to model. Same STOP_LOSS_PCT the
    # paper trader uses; ignored once principal is recovered (house money
    # is bounded by the widened trailing stop instead, as in the simulator).
    stop_loss_pct: float = 20.0
    # Lock-in rule, the live twin of evaluation.LadderRules.lock_after_gain_pct
    # so a setting the sweep validates can be switched on without a code
    # change. Off (0) by default: nothing is protected between break-even and
    # the +20% trailing activation, so a +12% move can still round-trip to
    # the hard stop. Once the post-entry peak gain reaches lock_after_gain_pct
    # the stop rises to lock_stop_pct above entry (8 ~ break-even at the
    # default cost model) and, like the hard stop, applies only while
    # principal is outstanding. Enable only after `launch-guard-eval sweep
    # --locks ...` holds up on the test split for more than one signal type.
    lock_after_gain_pct: float = 0.0
    lock_stop_pct: float = 8.0
    # Early take-profit, the live twin of evaluation.LadderRules.early_take_pct
    # with early_take_fraction=1.0: sell the whole position once the gain
    # reaches this, while principal is still at risk. Most signals reach
    # break-even and stall, and the stagnation exit then closes them at a
    # small loss; on 2026-09-25..10-01 replays a +4% full take lifted
    # MOMENTUM BUY's win rate from 17% to 41% (62% with a 30-minute
    # stagnation window). Off (0) by default; momentum-take-v1 paper-tests it.
    early_take_pct: float = 0.0
    momentum_exit_pct: float = -8.0
    sell_pressure_ratio: float = 1.5
    liquidity_drop_pct: float = 30.0
    principal_multiple: float = 2.0
    half_profit_multiple: float = 3.0
    second_stage_fraction: float = 0.5
    min_sell_usd: float = 2.0
    # Hard time limit: sell whatever is left this long after entry, whatever
    # momentum says (0 = off). Unlike the stagnation exit it does not wait for
    # momentum to turn non-positive, so a flat coin that still shows a little
    # upward momentum cannot be held until it dies. Not read from the
    # environment: only momentum-take-v1 sets it, via dataclasses.replace.
    max_hold_seconds: float = 0.0
    # Young-token exit (momentum-take-v1 only; off while young_token_minutes is
    # 0; set via dataclasses.replace, never from the shared env). A position
    # opened on a token younger than young_token_minutes does not sell at the
    # flat early_take_pct. Once its peak gain reaches young_take_pct it rides
    # the move and sells as soon as the price falls young_trail_pct below that
    # peak - a pullback from the high, not a return to the entry price - or, for
    # a small peak, when the gain slips to young_floor_pct (about the round-trip
    # cost), so a reversal is sold before it turns into a loss. Armed
    # positions may be held up to young_max_hold_seconds (others keep
    # max_hold_seconds). The hard stop is unchanged.
    young_token_minutes: float = 0.0
    young_take_pct: float = 2.0
    young_trail_pct: float = 2.5
    young_floor_pct: float = 1.2
    young_max_hold_seconds: float = 600.0
    # Ratchet (young-trail-v1 / young-dip-v1 only; off while ratchet_arm_pct is 0;
    # set via dataclasses.replace, never from the shared env). Once the peak gain
    # reaches ratchet_arm_pct, sell as soon as the gain falls ratchet_trail_pct
    # percentage points below that peak - the take-profit and hard stop stay as
    # they are, so it only turns a winner that gives its gain back into a smaller
    # loss or a small win. Measured in points of the entry price, as the replay was.
    ratchet_arm_pct: float = 0.0
    ratchet_trail_pct: float = 0.0
    # Step ladder (young-step-v1 only; off while step_ratchet_pct is 0; set via
    # dataclasses.replace). Every time the peak climbs another step_ratchet_pct
    # above the LAST earned level (compounding: 1.15, 1.32, 1.52 ... of the entry
    # price for 15), that level becomes the base and the exit floor is the base less
    # step_giveback_pct. The base never moves back, entry_price is untouched, and a
    # price at or under the floor exits at once with no flow confirmation. Before the
    # first level the hard stop is the only protection. There is no take-profit, so a
    # runner keeps climbing the ladder.
    step_ratchet_pct: float = 0.0
    step_giveback_pct: float = 0.0
    # With step_floor_from_stop on, the floor under each level is the level's price less the
    # entry stop's own distance in dollars (entry x stop_loss_pct: $1 on a $10 entry at -10%),
    # so always above the entry stop; step_giveback_pct is then unused. The stop's dollar risk
    # travels up the ladder, so reaching a level only ever moves the floor up.
    step_floor_from_stop: bool = False
    # Keep the step ladder and the peak trail running after the stake has been recovered (the
    # shared 2x / 3x partial sells). Off, they switched themselves off with the first partial
    # sale, so the rest of a big winner had no floor at all: FVNccdHg sold parts at +111% and
    # +220% and the remainder rode to a -96.7% liquidity collapse (2026-10-08).
    ladder_after_recovery: bool = False
    # Wobble guard (step ladder only): with step_confirm_readings above 1 a price
    # under the floor must stay there for that many polls in a row before the exit
    # (the caller counts them, assess_exit reports step_breach); a price more than
    # step_deep_gap_pct below the floor exits at once, so a real dump never waits.
    step_confirm_readings: int = 1
    step_deep_gap_pct: float = 7.0
    # Peak trail (young-guard-v1 only; off while peak_trail_pts is 0; set via
    # dataclasses.replace). The exit floor is the higher of the entry stop
    # (entry less stop_loss_pct) and the peak less peak_trail_pts points of the entry
    # price, so the entry stop's distance follows the peak. The same wobble guard
    # (step_confirm_readings, step_deep_gap_pct) applies to the whole floor, the
    # initial stop included, and it replaces the instant hard stop.
    peak_trail_pts: float = 0.0
    stagnation_window_seconds: float = 300.0
    stagnation_min_gain_pct: float = 3.0
    require_medium_risk: bool = True
    # Volume-confirmed dip, for pullback entries (BUY ZONE / BUY NOW) only:
    # refuse when the dip's heaviest five-minute volume reached this multiple
    # of the rally's (a dip trading as heavily as the move up reads as
    # distribution, not a pause). An unmeasured ratio fails too - missing
    # data is never treated as favorable. Off (0) by default: switch it on
    # only after `launch-guard-eval report` shows BUY ZONE's LIGHT bucket
    # beating HEAVY on test data with non-overlapping intervals.
    max_pullback_volume_ratio: float = 0.0
    # Price-volume confirmation engine gate (price_volume.py). Off unless
    # PV_ENABLED; reads the board's pv_* fields from the candidate row.
    price_volume: PriceVolumeConfig = field(default_factory=PriceVolumeConfig)

    @classmethod
    def from_env(cls) -> ShadowRecoveryPolicy:
        get = lambda name, default: float(os.getenv(name, str(default)))
        get_bool = lambda name, default: os.getenv(name, str(default)).strip().lower() in {"true", "1", "yes", "on"}
        policy = cls(
            pullback_pct=get("PULLBACK_ZONE_MIN_PCT", 4),
            confirmations=int(get("ENTRY_CONFIRMATION_POLLS", 3)),
            min_liquidity_usd=get("INTELLIGENCE_MIN_LIQUIDITY_USD", 5_000),
            min_liquidity_retention_pct=get("ENTRY_MIN_LIQUIDITY_RETENTION_PCT", 80),
            min_score=int(get("ENTRY_MIN_SIGNAL_SCORE", 65)),
            buy_sell_ratio=get("BUY_NOW_MIN_RATIO", 1.2),
            momentum_buy_min_ratio=get("MOMENTUM_BUY_MIN_RATIO", 1.5),
            momentum_buy_min_trades=int(get("MOMENTUM_BUY_MIN_TRADES", 50)),
            momentum_buy_min_liquidity_growth_pct=get(
                "MOMENTUM_BUY_MIN_LIQUIDITY_GROWTH_PCT", 20.0
            ),
            early_buy_min_ratio=get("EARLY_BUY_MIN_RATIO", 1.1),
            early_buy_min_trades=int(get("EARLY_BUY_MIN_TRADES", 15)),
            trailing_activation_pct=get("TRAILING_ACTIVATION_PCT", 20),
            trailing_stop_pct=get("TRAILING_STOP_PCT", 12),
            principal_recovered_trailing_stop_pct=get(
                "PRINCIPAL_RECOVERED_TRAILING_STOP_PCT", 25
            ),
            stop_loss_pct=get("STOP_LOSS_PCT", 20),
            lock_after_gain_pct=get("LOCK_AFTER_GAIN_PCT", 0),
            lock_stop_pct=get("LOCK_STOP_PCT", 8),
            early_take_pct=get("EARLY_TAKE_PCT", 0),
            momentum_exit_pct=get("MOMENTUM_EXIT_PCT", -8),
            sell_pressure_ratio=get("SELL_PRESSURE_RATIO", 1.5),
            liquidity_drop_pct=get("LIQUIDITY_DROP_PCT", 30),
            principal_multiple=get("AUTO_SELL_PRINCIPAL_MULTIPLE", 2),
            half_profit_multiple=get("AUTO_SELL_HALF_PROFIT_MULTIPLE", 3),
            stagnation_window_seconds=get("STAGNATION_WINDOW_SECONDS", 300),
            stagnation_min_gain_pct=get("STAGNATION_MIN_GAIN_PCT", 3),
            second_stage_fraction=get("AUTO_SELL_SECOND_STAGE_FRACTION", 0.5),
            min_sell_usd=get("PORTFOLIO_MIN_SELL_VALUE_USD", 2),
            require_medium_risk=get_bool("ENTRY_REQUIRE_MEDIUM_RISK", True),
            max_pullback_volume_ratio=get("BUY_ZONE_MAX_PULLBACK_VOLUME_RATIO", 0),
            price_volume=PriceVolumeConfig.from_env(),
        )
        # policy.confirmations itself has no independent floor here: its one
        # use (assess_entry's `required`, below) always clamps it inside
        # max(3, policy.confirmations, ...), so the effective minimum is
        # already 3 regardless of what this field holds - a separate check
        # on it here would just duplicate that clamp, and would wrongly
        # couple this module's own floor to ENTRY_CONFIRMATION_POLLS
        # (confirmed live 2026-09-23: lowering that setting to 2 for the
        # general entry path raised this validation error every cycle and
        # halted the trial, even though nothing here actually needed it
        # to be >= 3 - only the general recommendation-engine path did).
        if (policy.pullback_pct <= 0
                or not 0 < policy.trailing_stop_pct < 100
                or not policy.trailing_stop_pct < policy.principal_recovered_trailing_stop_pct < 100
                or not 0 < policy.stop_loss_pct < 100
                or policy.lock_after_gain_pct < 0
                or (policy.lock_after_gain_pct > 0
                    and not 0 <= policy.lock_stop_pct < policy.lock_after_gain_pct)
                or policy.stagnation_window_seconds <= 0
                or not policy.max_pullback_volume_ratio >= 0
                or not policy.early_take_pct >= 0):
            raise ValueError("invalid shadow recovery configuration: pullback, "
                             "trailing stop (with the principal-recovered variant exceeding it), "
                             "a hard stop loss between 0 and 100 percent, a lock stop below "
                             "its activation gain when enabled, a stagnation window, "
                             "and non-negative pullback volume ratio and early take "
                             "are required")
        return policy


def assess_entry(candidate: dict[str, Any], policy: ShadowRecoveryPolicy) -> dict[str, Any]:
    """Explain all missing evidence; never infer missing market data as favorable."""
    price = _number(candidate.get("price"))
    peak = _number(candidate.get("peak_price"))
    pullback = _number(candidate.get("pullback_from_peak_pct"))
    # Peak is persisted by the recommendation engine and may be absent from
    # its public snapshot; its computed pullback is the authoritative field.
    if peak > price > 0:
        pullback = max(pullback, (peak - price) / peak * 100)
    liquidity = _number(candidate.get("liquidity_usd"))
    baseline = _number(candidate.get("initial_liquidity_usd"))
    count = int(_number(candidate.get("entry_confirmation_count")))
    is_momentum_buy = candidate.get("decision") == "MOMENTUM BUY"
    # A momentum candidate's own confirmation threshold is deliberately
    # lower (see RecommendationBook.momentum_buy_confirmation_polls) - the
    # general max(3, ...) floor below exists for the pullback/BUY NOW/BUY
    # ZONE paths, which have no other timing pressure, but re-imposing it
    # here would silently erase the whole point of that lower threshold by
    # forcing hunter-v1 to wait through the same 3 polls regardless.
    required = (
        max(1, int(_number(candidate.get("entry_confirmation_required"))))
        if is_momentum_buy
        else max(3, policy.confirmations, int(_number(candidate.get("entry_confirmation_required"))))
    )
    momentum = str(candidate.get("momentum_label") or "UNKNOWN").upper()
    volume = str(candidate.get("volume_label") or "UNKNOWN").upper()
    risk = str(candidate.get("risk_label") or "UNKNOWN").upper()
    # A momentum-continuation candidate is, by definition, still extending
    # rather than pulling back - the pullback requirement below would always
    # fail it. It carries its own, stricter buy-pressure bar instead (a
    # higher buy/sell ratio) since it has no dip-and-reclaim confirmation to
    # lean on. Volume just needs to not be actively falling - same bar the
    # pullback path uses - not necessarily accelerating.
    #
    # An early-buy candidate is still close to its starting price by design
    # - it has neither a pullback to measure nor (usually) any upward
    # momentum yet, since the whole point is buying before a move has
    # happened. It carries its own, deliberately weaker buy-pressure and
    # trade-count bar in exchange for accepting that lack of evidence.
    is_early_buy = candidate.get("decision") == "EARLY BUY"
    failures = []
    codes = []
    if price <= 0:
        failures.append("no usable price")
        codes.append("pullback")
    elif not is_momentum_buy and not is_early_buy and pullback < policy.pullback_pct:
        failures.append(f"meaningful pullback missing ({pullback:.1f}%/{policy.pullback_pct:.1f}%)")
        codes.append("pullback")
    if not is_early_buy and (
        momentum not in {"RISING", "STRONG"}
        or _number(candidate.get("price_change_m5_pct"), -1) <= 0
    ):
        failures.append("short-term momentum has not turned upward")
        codes.append("momentum")
    if liquidity < policy.min_liquidity_usd or (baseline > 0 and liquidity / baseline * 100 < policy.min_liquidity_retention_pct):
        failures.append("liquidity below floor or retention requirement")
        codes.append("liquidity")
    if volume not in {"STEADY", "RISING"} or _number(candidate.get("buys_m5")) <= 0:
        failures.append("volume/trading activity does not support recovery")
        codes.append("volume")
    if policy.max_pullback_volume_ratio > 0 and not is_momentum_buy and not is_early_buy:
        dip_ratio = candidate.get("pullback_volume_ratio")
        if (not isinstance(dip_ratio, (int, float)) or isinstance(dip_ratio, bool)
                or not math.isfinite(dip_ratio)):
            failures.append("dip volume vs rally volume not measured")
            codes.append("pullback_volume")
        elif dip_ratio >= policy.max_pullback_volume_ratio:
            failures.append(
                f"dip traded {dip_ratio:.2f}x the rally's volume "
                f"(max {policy.max_pullback_volume_ratio:.2f}x): selling, not a pause"
            )
            codes.append("pullback_volume")
    required_ratio = (
        policy.momentum_buy_min_ratio if is_momentum_buy
        else policy.early_buy_min_ratio if is_early_buy
        else policy.buy_sell_ratio
    )
    ratio_confirmed = _number(candidate.get("buy_sell_ratio")) >= required_ratio
    if is_momentum_buy:
        # A near-even transaction count can still mask a genuine pump if
        # buyers are moving meaningfully more size than sellers; liquidity
        # growth is direct evidence of real new capital that a count ratio
        # alone can't see, so it's accepted as an alternative confirmation.
        liquidity_growth_pct = (liquidity / baseline - 1) * 100 if baseline > 0 else None
        liquidity_confirmed = (
            liquidity_growth_pct is not None
            and liquidity_growth_pct >= policy.momentum_buy_min_liquidity_growth_pct
        )
        if not (ratio_confirmed or liquidity_confirmed):
            failures.append("buyer-to-seller ratio below minimum and liquidity is not growing enough")
            codes.append("buy_sell_ratio")
    elif not ratio_confirmed:
        failures.append("buyer-to-seller ratio below early-buy minimum" if is_early_buy
                        else "buyer-to-seller ratio below recovery minimum")
        codes.append("buy_sell_ratio")
    if is_momentum_buy:
        trade_count = _number(candidate.get("buys_m5")) + _number(candidate.get("sells_m5"))
        if trade_count < policy.momentum_buy_min_trades:
            failures.append(f"only {trade_count:.0f} five-minute trades, below momentum minimum {policy.momentum_buy_min_trades}")
            codes.append("trade_count")
    if is_early_buy:
        trade_count = _number(candidate.get("buys_m5")) + _number(candidate.get("sells_m5"))
        if trade_count < policy.early_buy_min_trades:
            failures.append(f"only {trade_count:.0f} five-minute trades, below early-buy minimum {policy.early_buy_min_trades}")
            codes.append("trade_count")
    if policy.require_medium_risk and risk not in {"MEDIUM", "MODERATE"}:
        failures.append("risk is outside permitted recovery band")
        codes.append("risk")
    if candidate.get("decision") == "AVOID":
        failures.append("recommendation decision is AVOID")
        codes.append("avoid_decision")
    pv_block = pv_entry_block_reason(
        str(candidate.get("decision") or ""), candidate, policy.price_volume
    )
    if pv_block is not None:
        failures.append(pv_block)
        codes.append("price_volume")
    if _number(candidate.get("signal_score")) < policy.min_score:
        failures.append("signal score below minimum")
        codes.append("signal_score")
    if count < required:
        failures.append(f"entry confirmations {count}/{required}")
        codes.append("confirmations")
    if candidate.get("decision") not in {"BUY ZONE", "BUY NOW", "MOMENTUM BUY", "EARLY BUY"}:
        failures.append("recommendation has no final buy decision")
        codes.append("no_decision")
    if not failures:
        state = "BUY_READY"
    elif pullback < policy.pullback_pct:
        state = "WATCH"
    elif momentum == "FALLING":
        state = "PULLBACK_STARTED"
    elif momentum in {"RISING", "STRONG"}:
        state = "RECOVERY_CONFIRMING"
    else:
        state = "STABILIZING"
    return {
        "state": state, "decision": "BUY" if not failures else "WATCH",
        "pullback_from_peak_pct": round(pullback, 4), "momentum": momentum,
        "risk": risk, "liquidity": "ACCEPTABLE" if liquidity >= policy.min_liquidity_usd else "LOW",
        "volume": volume, "entry_confirmations": f"{count}/{required}",
        "reasons": failures or ["pullback confirmed; momentum and activity support recovery; confirmations complete"],
        "failure_codes": codes,
    }


def assess_exit(
    position: dict[str, Any], quote: dict[str, Any], policy: ShadowRecoveryPolicy,
    *, now: float | None = None,
) -> dict[str, Any]:
    price = _number(quote.get("price"))
    peak = max(_number(position.get("highest_price_since_entry")), _number(position.get("entry_price")), price)
    entry = _number(position.get("entry_price"))
    if price <= 0 or entry <= 0:
        return {"state": "HOLD", "reasons": ["no usable price; position not marked"]}
    gain = (price / entry - 1) * 100
    peak_gain = (peak / entry - 1) * 100
    drawdown = (peak - price) / peak * 100
    liquidity = _number(quote.get("liquidity_usd"))
    baseline = _number(position.get("entry_liquidity_usd"))
    momentum_known = quote.get("price_change_m5_pct") is not None
    momentum = _number(quote.get("price_change_m5_pct"))
    sells = _number(quote.get("sells_m5"))
    buys = _number(quote.get("buys_m5"))
    volume_label = str(quote.get("volume_label") or "UNKNOWN").upper()
    opened_at = _epoch(position.get("opened_at"))
    # opened_at missing/invalid -> age 0, so the stagnation check below never
    # fires on data we don't actually have (never infer missing data as
    # grounds for an exit, same principle as the rest of this module).
    age_seconds = ((now if now is not None else time.time()) - opened_at) if opened_at > 0 else 0.0
    # --- young-token exit: armed once its peak reaches young_take_pct
    created_ms = _number(position.get("pair_created_at_ms"))
    young = (
        policy.young_token_minutes > 0 and created_ms > 0 and opened_at > 0
        and (opened_at * 1000 - created_ms) / 60_000 < policy.young_token_minutes
    )
    young_armed = young and peak_gain >= policy.young_take_pct
    max_hold = policy.young_max_hold_seconds if young_armed else policy.max_hold_seconds
    liquidity_failure = liquidity > 0 and (liquidity < policy.min_liquidity_usd or baseline > 0 and liquidity < baseline * (1 - policy.liquidity_drop_pct / 100))
    # Protections (hard stop, lock, stagnation, the tighter trailing stop)
    # stay on until the stake is actually back. principal_secured says so
    # from proceeds; principal_recovered only says the PRINCIPAL stage sale
    # ran, and a short fill leaves money at risk. Callers that do not track
    # proceeds fall back to the stage flag. The ladder's stage choice below
    # still reads principal_recovered.
    principal_recovered = bool(
        position.get("principal_secured", position.get("principal_recovered"))
    )
    # trend_break (momentum + confirmed selling pressure) deliberately keeps
    # the unchanged, tight trailing_stop_pct wherever it's referenced below -
    # a fast, violent drop is far more likely to be a rug heading toward
    # zero than ordinary volatility, so it still exits quickly regardless of
    # principal_recovered. Only the pure-drawdown trailing_break gets more
    # room once principal is recovered, for a gradual, unconfirmed pullback.
    trend_break = momentum <= policy.momentum_exit_pct and sells >= 5 and sells / max(1, buys) >= policy.sell_pressure_ratio
    effective_trailing_stop_pct = (
        policy.principal_recovered_trailing_stop_pct if principal_recovered
        else policy.trailing_stop_pct
    )
    trailing_break = peak_gain >= policy.trailing_activation_pct and drawdown >= effective_trailing_stop_pct
    # Price-only, no corroboration required: see ShadowRecoveryPolicy.stop_loss_pct.
    hard_stop = (not principal_recovered and gain <= -policy.stop_loss_pct
                 and policy.peak_trail_pts <= 0)
    # See ShadowRecoveryPolicy.lock_after_gain_pct; peak is the persisted
    # post-entry high, so the lock survives the poll that triggered it.
    locked = (
        policy.lock_after_gain_pct > 0
        and not principal_recovered
        and peak_gain >= policy.lock_after_gain_pct
        and gain <= policy.lock_stop_pct
    )
    # Bought expecting a bounce; gave it the configured grace window, and
    # there's still no rise (gain below the bar) and no sign of one forming
    # (momentum non-positive) - exit proactively rather than wait for a
    # confirmed reversal that trend_break/trailing_break would eventually
    # catch anyway, likely at a worse price. volume_label isn't included
    # here: live_trial.py's cycle() doesn't currently populate it on the
    # quote passed in (it's always "UNKNOWN" there), so a volume-rising
    # requirement would be vacuous rather than a real gate.
    # Once principal is recovered the remainder is house money, so a quiet
    # period isn't itself a reason to force an exit - the widened
    # trailing_break and the unchanged trend_break/liquidity checks above
    # still catch a real decline; a stall alone should not.
    stagnant = (
        not principal_recovered
        and age_seconds >= policy.stagnation_window_seconds
        and gain < policy.stagnation_min_gain_pct
        and momentum_known
        and momentum <= 0
    )
    step_level = 0
    step_floor = 0.0
    step_under = False
    step_exit = False
    ladder_on = policy.ladder_after_recovery or not principal_recovered
    if (policy.step_ratchet_pct > 0 and ladder_on and peak > entry
            and peak / entry >= 1 + policy.step_ratchet_pct / 100):
        step_level = math.floor(
            math.log(peak / entry) / math.log(1 + policy.step_ratchet_pct / 100) + 1e-12)
        if policy.step_floor_from_stop:
            # level >= entry x (1 + step), so this is always above the entry stop itself
            step_floor = (entry * (1 + policy.step_ratchet_pct / 100) ** step_level
                          - entry * policy.stop_loss_pct / 100)
        else:
            step_floor = (entry * (1 + policy.step_ratchet_pct / 100) ** step_level
                          * (1 - policy.step_giveback_pct / 100))
        step_under = price <= step_floor
        step_deep = price <= step_floor * (1 - policy.step_deep_gap_pct / 100)
        step_exit = step_under and (policy.step_confirm_readings <= 1 or step_deep)
    trail_floor = 0.0
    trail_under = False
    trail_exit = False
    if policy.peak_trail_pts > 0 and ladder_on:
        trail_floor = max(entry * (1 - policy.stop_loss_pct / 100),
                          peak - entry * policy.peak_trail_pts / 100)
        trail_under = price <= trail_floor
        trail_deep = price <= trail_floor * (1 - policy.step_deep_gap_pct / 100)
        trail_exit = trail_under and (policy.step_confirm_readings <= 1 or trail_deep)
    reasons = [f"return {gain:+.2f}%", f"post-entry peak drawdown {drawdown:.2f}%", f"momentum {momentum:+.2f}%"]
    if liquidity_failure and sells > buys:
        state = "EMERGENCY_EXIT"
        reasons.append("liquidity collapse with net selling")
    elif hard_stop:
        state = "EXIT"
        reasons.append(
            f"hard stop: {gain:+.2f}% breaches the -{policy.stop_loss_pct:.0f}% "
            "loss limit; no flow confirmation required"
        )
    elif step_exit:
        base = entry * (1 + policy.step_ratchet_pct / 100) ** step_level
        state = "EXIT"
        floor_label = (f"{policy.stop_loss_pct:g}%-of-entry stop-distance floor"
                       if policy.step_floor_from_stop else f"{policy.step_giveback_pct:g}% floor")
        reasons.append(
            f"step ladder: peak {peak_gain:+.2f}% earned level {step_level} "
            f"({(base / entry - 1) * 100:+.1f}%); now {gain:+.2f}% is under its "
            f"{floor_label} ({(step_floor / entry - 1) * 100:+.1f}%)"
        )
    elif trail_exit:
        state = "EXIT"
        reasons.append(
            f"peak trail: peak {peak_gain:+.2f}%, now {gain:+.2f}% is under the "
            f"{(trail_floor / entry - 1) * 100:+.1f}% floor "
            f"(the entry stop's {policy.peak_trail_pts:g} points behind the peak)"
        )
    elif young_armed and not principal_recovered and (
        drawdown >= policy.young_trail_pct or gain <= policy.young_floor_pct
    ):
        state = "EXIT"
        reasons.append(
            f"young-token pullback: peak {peak_gain:+.2f}%, now {gain:+.2f}% "
            f"({drawdown:.1f}% below the peak; sells at {policy.young_trail_pct:g}% "
            f"below it or at {policy.young_floor_pct:g}% gain)"
        )
    elif (
        policy.early_take_pct > 0
        and not principal_recovered
        and not young
        and gain >= policy.early_take_pct
    ):
        state = "EXIT"
        reasons.append(
            f"early take-profit: {gain:+.2f}% reached the "
            f"+{policy.early_take_pct:g}% target"
        )
    elif (
        policy.ratchet_arm_pct > 0
        and not principal_recovered
        and peak_gain >= policy.ratchet_arm_pct
        and gain <= peak_gain - policy.ratchet_trail_pct
    ):
        state = "EXIT"
        reasons.append(
            f"ratchet: peak {peak_gain:+.2f}%, now {gain:+.2f}% "
            f"(sells {policy.ratchet_trail_pct:g} points below the peak once it "
            f"passed +{policy.ratchet_arm_pct:g}%)"
        )
    elif max_hold > 0 and age_seconds >= max_hold:
        state = "EXIT"
        reasons.append(
            f"max hold: {age_seconds / 60:.0f} min since entry "
            f"(limit {max_hold / 60:g} min), selling at {gain:+.2f}%"
        )
    elif locked:
        state = "EXIT"
        reasons.append(
            f"locked stop: peaked {peak_gain:+.2f}% "
            f"(>= +{policy.lock_after_gain_pct:.0f}%), now {gain:+.2f}% "
            f"at or below the +{policy.lock_stop_pct:.0f}% lock"
        )
    elif trend_break and (trailing_break or drawdown >= policy.trailing_stop_pct or quote.get("decision") == "EXIT WARNING"):
        state = "EXIT"
        reasons.append("confirmed reversal: momentum, selling and peak/structure evidence")
    elif trailing_break and (sells > buys or volume_label == "FALLING"):
        # A >=20% rise that has already pulled back >=12% from its peak,
        # corroborated by real sell pressure (sells_m5/buys_m5 are populated
        # by both live_trial.py and agent_cli.py's callers even when
        # volume_label itself is "UNKNOWN") or a falling volume label.
        state = "EXIT"
        reasons.append("trailing stop: price pulled back from a considerable peak, confirmed by selling pressure")
    elif (
        policy.price_volume.exit_enabled
        and not principal_recovered
        and quote.get("pv_exit_action") == "EXIT_REVIEW"
    ):
        # Opt-in (PV_EXIT_ENABLED): the price-volume engine's most severe
        # reading - breakdown with drained liquidity or sellers dominating.
        # Ranked below every existing stop so it can only add an exit.
        state = "EXIT"
        reasons.append(
            f"price-volume breakdown ({quote.get('pv_state', 'UNKNOWN')}): "
            f"{quote.get('pv_reason') or 'falling price confirmed by selling'}"
        )
    elif stagnant:
        state = "EXIT"
        reasons.append(
            f"no sign of a rise {age_seconds / 60:.0f} min after entry "
            f"(gain {gain:+.2f}%, momentum {momentum:+.2f}%, volume {volume_label})"
        )
    elif trend_break or trailing_break:
        # One reversal condition without corroboration from the other -
        # await confirmation rather than exit on a single noisy signal.
        state = "REVERSAL_WARNING"
        reasons.append("one reversal condition; awaiting corroboration")
    elif gain > 0:
        state = "PROFIT_RUNNING"
    else:
        state = "HOLD"
    if state == "PROFIT_RUNNING":
        if price / entry >= policy.principal_multiple and not position.get("principal_recovered"):
            state = "TAKE_PARTIAL"
            reasons.append("configured principal recovery multiple reached")
        elif price / entry >= policy.half_profit_multiple and not position.get("second_stage_taken"):
            state = "TAKE_PARTIAL"
            reasons.append("configured second profit stage reached")
    return {"state": state, "reasons": reasons, "momentum": quote.get("momentum_label", "UNKNOWN"),
            "liquidity_usd": liquidity, "post_entry_peak": peak, "return_pct": round(gain, 4),
            "step_breach": bool((step_under and not step_exit) or (trail_under and not trail_exit)),
            "drawdown_from_post_entry_peak_pct": round(drawdown, 4)}
