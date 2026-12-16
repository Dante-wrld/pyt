"""grad-take-v1: buy a high-start token just after it graduates, take a small gain fast (paper only).

2026-10-07 replay of 405 recorded graduations (5-second Jupiter paths, 1.2% cost): tokens whose
creator bought 10 SOL or more and that graduated within a minute of creation reached +15% 67% of
the time (median 3.6 minutes in) - and 65% of those then fell below -50% inside 15 minutes, in
one gap between readings. A trailing exit (young-step, young-guard) lost 22% per trade on them;
holding for a runner is the mistake. A small take and a tight stop were the best of the grid:

    take +5% / stop -5% / 10 min hold: 88% wins, +0.53% per trade (+$21.6 per 405 trades at $10)

That is break-even-sized and one day of data (372 of the 405 are Oct 7), so this is a paper test.

Entry, in order (each rule is a replay finding; the pool floor is the one it did not test):

  - the token graduated GRAD_TAKE_ENTRY_DELAY_SECONDS (default 30) to +GRAD_TAKE_ENTRY_WINDOW_SECONDS
    (default 90) ago, so it is bought 30 s after graduation when a fresh price exists;
  - it graduated within GRAD_TAKE_MAX_GRADUATION_AGE_SECONDS (default 60) of being created;
  - its creator bought at least GRAD_TAKE_MIN_CREATOR_BUY_SOL (default 10) in the create;
  - its creator launched no other token in the last GRAD_TAKE_CREATOR_DAYS (default 3) days
    (GRAD_TAKE_MAX_CREATOR_LAUNCHES, default 1: this one);
  - its pool holds at least GRAD_TAKE_MIN_LIQUIDITY_USD (default 20,000, 0 = off; DEX Screener,
    unknown means wait, then skip). Skips are logged to launch_guard_floor_skips.jsonl.

Exit: +GRAD_TAKE_TAKE_PCT (5), -GRAD_TAKE_STOP_PCT (5), GRAD_TAKE_MAX_HOLD_SECONDS (600).
Every fill pays 1.2% flat plus the price impact estimated from the pool
(copy-lowliq's model). $10 a trade, 4 open at once. Prices come from the shared 5-second
recorder first. It never trades real money.

`--variant shadow` runs grad-shadow-v1: grad-take's rules with no cash or slot limit (every fitting
graduation is taken, $10 each, bursts included) and the burst count logged on every entry, to be
read by hour of day (scripts/grad_time_report.py). It replaced grad-solo-v1 on 2026-10-08 night.

`--variant solo` runs grad-solo-v1: the same rules plus one, skip a graduation when another one
that fits the profile graduated in the BURST_WINDOW_SECONDS (120) before it
(GRAD_SOLO_MAX_PRIOR_FITS, default 0). Bursts lost in both the replay (first or isolated entries
+1.72% a trade against -0.70% for the rest, 405 graduations) and grad-take's first 73 logged
entries (+$11.64 on 42 against -$7.72 on 31, 1 big loss against 3). Its own book and process, next
to grad-take-v1 as the control.
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging
import os
import sqlite3
import statistics
import time
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from .book_challengers import POOL_WINDOWS, challenger_path, pool_rejection
from .agent_capital import CapitalBook
from .agents import AgentRole
from .copy_lowliq_shadow import impact_pct
from .entry_context import (
    FloorSkipLog,
    change_over_last_minute,
    context_path,
    exit_context_path,
    recent_volatility,
    record_exit,
)
from .hunter_shadow_strategy import ShadowRecoveryPolicy, assess_exit
from .jupiter_quotes import jupiter_prices
from .holder_forensics import holder_log_fields, load_known_dumpers
from .momentum_take_shadow import _env_float
from .rugcheck_log import pretrade_risk

LOGGER = logging.getLogger("solana_launch_guard.grad_take")

GRAD_TAKE_AGENT_ID = "grad-take-v1"
DEFAULT_GRAD_TAKE_BOOK = "launch_guard_grad_take_capital.json"
GRAD_TAKE_DECISION = "GRADUATE BUY"
DEFAULT_GRADUATIONS_PATH = "launch_guard_graduations.jsonl"
EVENTS_DB = os.getenv("LAUNCH_GUARD_DB", "launch_guard.db")
FAST_PRICES_DB = os.getenv("FAST_PRICES_DB", "launch_guard_fast_prices.db")
BURST_WINDOW_SECONDS = 120.0
JUPITER_TOKEN_URL = "https://lite-api.jup.ag/tokens/v2/search?query="


GRAD_SOLO_AGENT_ID = "grad-solo-v1"
DEFAULT_GRAD_SOLO_BOOK = "launch_guard_grad_solo_capital.json"


class GradTakeCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TAKE_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


class GradSoloCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_SOLO_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


GRAD_SHADOW_AGENT_ID = "grad-shadow-v1"
DEFAULT_GRAD_SHADOW_BOOK = "launch_guard_grad_shadow_capital.json"


class GradShadowCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_SHADOW_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


GRAD_FILTER_AGENT_ID = "grad-filter-v1"
DEFAULT_GRAD_FILTER_BOOK = "launch_guard_grad_filter_capital.json"


class GradFilterCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_FILTER_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


GRAD_LATE_AGENT_ID = "grad-late-v1"
DEFAULT_GRAD_LATE_BOOK = "launch_guard_grad_late_capital.json"


class GradLateCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_LATE_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


GRAD_COMBO_AGENT_ID = "grad-combo-v1"
DEFAULT_GRAD_COMBO_BOOK = "launch_guard_grad_combo_capital.json"


class GradComboCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_COMBO_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


GRAD_TRIM_AGENT_ID = "grad-trim-v1"
DEFAULT_GRAD_TRIM_BOOK = "launch_guard_grad_trim_capital.json"


class GradTrimCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TRIM_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


GRAD_TRIMLITE_AGENT_ID = "grad-trimlite-v1"
DEFAULT_GRAD_TRIMLITE_BOOK = "launch_guard_grad_trimlite_capital.json"


class GradTrimLiteCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TRIMLITE_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


GRAD_TRIMBIG_AGENT_ID = "grad-trimbig-v1"
DEFAULT_GRAD_TRIMBIG_BOOK = "launch_guard_grad_trimbig_capital.json"


class GradTrimBigCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TRIMBIG_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


GRAD_LATEPOOL_AGENT_ID = "grad-latepool-v1"
DEFAULT_GRAD_LATEPOOL_BOOK = "launch_guard_grad_latepool_capital.json"


class GradLatePoolCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_LATEPOOL_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


GRAD_TRIMCREATOR_AGENT_ID = "grad-trimcreator-v1"
DEFAULT_GRAD_TRIMCREATOR_BOOK = "launch_guard_grad_trimcreator_capital.json"


class GradTrimCreatorCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TRIMCREATOR_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


GRAD_TRIMLOW_AGENT_ID = "grad-trimlow-v1"
DEFAULT_GRAD_TRIMLOW_BOOK = "launch_guard_grad_trimlow_capital.json"


class GradTrimLowCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TRIMLOW_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


GRAD_TRIMDUMP_AGENT_ID = "grad-trimdump-v1"
DEFAULT_GRAD_TRIMDUMP_BOOK = "launch_guard_grad_trimdump_capital.json"


class GradTrimDumpCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TRIMDUMP_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


GRAD_TRIMBIGWALLET_AGENT_ID = "grad-trimbigwallet-v1"
DEFAULT_GRAD_TRIMBIGWALLET_BOOK = "launch_guard_grad_trimbigwallet_capital.json"


class GradTrimBigWalletCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TRIMBIGWALLET_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


# Wallets whose tokens run past +5% often enough that a bigger take pays (scripts/wallet_take_tracker.py, 2026-10-15):
# 2w3nD9Vd passed the 10%-take test in both halves on 66 graduations; on the 53 trimlite bought a +15% take replayed
# +9.3% a trade against +2.2% at +5%. It also has 4+ autopsy rugs, so the repeat-rug screens leave it out (its tokens
# were profitable even with those rugs). GRAD_BIG_TAKE_WALLETS overrides the list (comma separated, '' = none).
DEFAULT_BIG_TAKE_WALLETS = "2w3nD9VdShyo1zTuoajtgQKKSRMQNPSHxHPwDwfB5Q3c"


def big_take_wallets() -> set[str]:
    return {w.strip() for w in os.getenv("GRAD_BIG_TAKE_WALLETS", DEFAULT_BIG_TAKE_WALLETS).split(",") if w.strip()}


GRAD_TRIMQUIET_AGENT_ID = "grad-trimquiet-v1"
DEFAULT_GRAD_TRIMQUIET_BOOK = "launch_guard_grad_trimquiet_capital.json"


class GradTrimQuietCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TRIMQUIET_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


GRAD_TRIMBOTH_AGENT_ID = "grad-trimboth-v1"
DEFAULT_GRAD_TRIMBOTH_BOOK = "launch_guard_grad_trimboth_capital.json"


class GradTrimBothCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TRIMBOTH_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


GRAD_TRIMBIGPOOL_AGENT_ID = "grad-trimbigpool-v1"
DEFAULT_GRAD_TRIMBIGPOOL_BOOK = "launch_guard_grad_trimbigpool_capital.json"


class GradTrimBigPoolCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TRIMBIGPOOL_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


GRAD_TRIMORIG_AGENT_ID = "grad-trimorig-v1"
DEFAULT_GRAD_TRIMORIG_BOOK = "launch_guard_grad_trimorig_capital.json"


class GradTrimOrigCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TRIMORIG_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


GRAD_TRIM6_AGENT_ID = "grad-trim6-v1"
DEFAULT_GRAD_TRIM6_BOOK = "launch_guard_grad_trim6_capital.json"


class GradTrim6CapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TRIM6_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


GRAD_TRIMWALLET_AGENT_ID = "grad-trimwallet-v1"
DEFAULT_GRAD_TRIMWALLET_BOOK = "launch_guard_grad_trimwallet_capital.json"


class GradTrimWalletCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TRIMWALLET_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


# the "few holders" family (2026-10-20): trimlite's entries, but only tokens with few holders at the buy
GRAD_FEWHOLDERS_AGENT_ID = "grad-fewholders-v1"
DEFAULT_GRAD_FEWHOLDERS_BOOK = "launch_guard_grad_fewholders_capital.json"
GRAD_FEWLIST_AGENT_ID = "grad-fewlist-v1"
DEFAULT_GRAD_FEWLIST_BOOK = "launch_guard_grad_fewlist_capital.json"
GRAD_FEWWIDE_AGENT_ID = "grad-fewwide-v1"
DEFAULT_GRAD_FEWWIDE_BOOK = "launch_guard_grad_fewwide_capital.json"
FEW_VARIANTS = ("fewholders", "fewlist", "fewwide")


class GradFewHoldersCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_FEWHOLDERS_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


class GradFewListCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_FEWLIST_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


class GradFewWideCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_FEWWIDE_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


# trimwallet at +45 s (2026-10-23): the same wallet plan, the buy five seconds later. Replay of the trimwallet rule over
# all fitting graduations: buy +35 s -$21.25 (12 big losses), +40 s +$4.28 (7), +45 s +$33.86 (1 big loss, both halves and
# all 8 days positive); trimlite's own fills at 85 s or later also beat the earlier ones. Runs beside grad-trimwallet-v1.
GRAD_TRIMWALLET45_AGENT_ID = "grad-trimwallet45-v1"
DEFAULT_GRAD_TRIMWALLET45_BOOK = "launch_guard_grad_trimwallet45_capital.json"
WALLET_VARIANTS = ("trimwallet", "trimwallet45")


class GradTrimWallet45CapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TRIMWALLET45_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


# trimlite with a +10% take and a -3% stop (2026-10-25): on trimlite's last 1,000 trades (723 with price paths) this was
# the only setting positive in both halves at the measured ~2.6% round trip (+$10.03; -$18.89 at 3%, against -$46.84 /
# -$75.76 for trimlite's +5%/-1%), with about twice the big losses. Same entries as trimlite.
GRAD_TRIMLITE10_AGENT_ID = "grad-trimlite10-v1"
DEFAULT_GRAD_TRIMLITE10_BOOK = "launch_guard_grad_trimlite10_capital.json"


class GradTrimLite10CapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TRIMLITE10_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


# trimlite's entries minus tokens RugCheck flags "High market cap per holder" (2026-10-26): on trimlite's 1,083 live trades
# the flagged ones (score 65) rugged 3.7% / 4.9% (older 60% / newest 40%) and lost -$33.90 / -$63.88; the rest rugged 2.4% /
# 2.0% and made +$0.62 / +$5.62 at the 3% cost. trimrc keeps trimlite's +5%/-1% exit, trimrc10 trimlite10's +10%/-3%.
GRAD_TRIMRC_AGENT_ID = "grad-trimrc-v1"
DEFAULT_GRAD_TRIMRC_BOOK = "launch_guard_grad_trimrc_capital.json"
GRAD_TRIMRC10_AGENT_ID = "grad-trimrc10-v1"
DEFAULT_GRAD_TRIMRC10_BOOK = "launch_guard_grad_trimrc10_capital.json"
# trimrcwide (2026-11-11): trimrc10 on a wider set, to get its forward test past ~1 trade every 2 days: creator buy 3+ SOL
# (was 10) and pool $12k+ (was $20k). Not replayable (RugCheck results were only saved for tokens the books bought).
GRAD_TRIMRCWIDE_AGENT_ID = "grad-trimrcwide-v1"
DEFAULT_GRAD_TRIMRCWIDE_BOOK = "launch_guard_grad_trimrcwide_capital.json"
RC_VARIANTS = ("trimrc", "trimrc10", "trimrcwide")
RC_BLOCK_RISKS = ("High market cap per holder",)


class GradTrimRcCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TRIMRC_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


class GradTrimRc10CapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TRIMRC10_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


class GradTrimRcWideCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_TRIMRCWIDE_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


GRAD_RUNNER_AGENT_ID = "grad-runner-v1"
DEFAULT_GRAD_RUNNER_BOOK = "launch_guard_grad_runner_capital.json"


class GradRunnerCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (GRAD_RUNNER_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


# variant -> (agent id, capital book class, book path env, default book path)
VARIANTS: dict[str, tuple[str, type[CapitalBook], str, str]] = {
    "take": (GRAD_TAKE_AGENT_ID, GradTakeCapitalBook, "GRAD_TAKE_BOOK_PATH", DEFAULT_GRAD_TAKE_BOOK),
    "solo": (GRAD_SOLO_AGENT_ID, GradSoloCapitalBook, "GRAD_SOLO_BOOK_PATH", DEFAULT_GRAD_SOLO_BOOK),
    "shadow": (GRAD_SHADOW_AGENT_ID, GradShadowCapitalBook, "GRAD_SHADOW_BOOK_PATH", DEFAULT_GRAD_SHADOW_BOOK),
    "filter": (GRAD_FILTER_AGENT_ID, GradFilterCapitalBook, "GRAD_FILTER_BOOK_PATH", DEFAULT_GRAD_FILTER_BOOK),
    "late": (GRAD_LATE_AGENT_ID, GradLateCapitalBook, "GRAD_LATE_BOOK_PATH", DEFAULT_GRAD_LATE_BOOK),
    "combo": (GRAD_COMBO_AGENT_ID, GradComboCapitalBook, "GRAD_COMBO_BOOK_PATH", DEFAULT_GRAD_COMBO_BOOK),
    "trim": (GRAD_TRIM_AGENT_ID, GradTrimCapitalBook, "GRAD_TRIM_BOOK_PATH", DEFAULT_GRAD_TRIM_BOOK),
    "trimlite": (GRAD_TRIMLITE_AGENT_ID, GradTrimLiteCapitalBook, "GRAD_TRIMLITE_BOOK_PATH", DEFAULT_GRAD_TRIMLITE_BOOK),
    "trimbig": (GRAD_TRIMBIG_AGENT_ID, GradTrimBigCapitalBook, "GRAD_TRIMBIG_BOOK_PATH", DEFAULT_GRAD_TRIMBIG_BOOK),
    "runner": (GRAD_RUNNER_AGENT_ID, GradRunnerCapitalBook, "GRAD_RUNNER_BOOK_PATH", DEFAULT_GRAD_RUNNER_BOOK),
    "latepool": (GRAD_LATEPOOL_AGENT_ID, GradLatePoolCapitalBook, "GRAD_LATEPOOL_BOOK_PATH", DEFAULT_GRAD_LATEPOOL_BOOK),
    "trimcreator": (GRAD_TRIMCREATOR_AGENT_ID, GradTrimCreatorCapitalBook, "GRAD_TRIMCREATOR_BOOK_PATH",
                    DEFAULT_GRAD_TRIMCREATOR_BOOK),
    "trimlow": (GRAD_TRIMLOW_AGENT_ID, GradTrimLowCapitalBook, "GRAD_TRIMLOW_BOOK_PATH", DEFAULT_GRAD_TRIMLOW_BOOK),
    "trimdump": (GRAD_TRIMDUMP_AGENT_ID, GradTrimDumpCapitalBook, "GRAD_TRIMDUMP_BOOK_PATH", DEFAULT_GRAD_TRIMDUMP_BOOK),
    "trimbigwallet": (GRAD_TRIMBIGWALLET_AGENT_ID, GradTrimBigWalletCapitalBook, "GRAD_TRIMBIGWALLET_BOOK_PATH",
                      DEFAULT_GRAD_TRIMBIGWALLET_BOOK),
    "trimquiet": (GRAD_TRIMQUIET_AGENT_ID, GradTrimQuietCapitalBook, "GRAD_TRIMQUIET_BOOK_PATH", DEFAULT_GRAD_TRIMQUIET_BOOK),
    "trimboth": (GRAD_TRIMBOTH_AGENT_ID, GradTrimBothCapitalBook, "GRAD_TRIMBOTH_BOOK_PATH", DEFAULT_GRAD_TRIMBOTH_BOOK),
    "trimbigpool": (GRAD_TRIMBIGPOOL_AGENT_ID, GradTrimBigPoolCapitalBook, "GRAD_TRIMBIGPOOL_BOOK_PATH",
                    DEFAULT_GRAD_TRIMBIGPOOL_BOOK),
    "trimorig": (GRAD_TRIMORIG_AGENT_ID, GradTrimOrigCapitalBook, "GRAD_TRIMORIG_BOOK_PATH", DEFAULT_GRAD_TRIMORIG_BOOK),
    "trim6": (GRAD_TRIM6_AGENT_ID, GradTrim6CapitalBook, "GRAD_TRIM6_BOOK_PATH", DEFAULT_GRAD_TRIM6_BOOK),
    "trimwallet": (GRAD_TRIMWALLET_AGENT_ID, GradTrimWalletCapitalBook, "GRAD_TRIMWALLET_BOOK_PATH",
                   DEFAULT_GRAD_TRIMWALLET_BOOK),
    "trimrc": (GRAD_TRIMRC_AGENT_ID, GradTrimRcCapitalBook, "GRAD_TRIMRC_BOOK_PATH", DEFAULT_GRAD_TRIMRC_BOOK),
    "trimrc10": (GRAD_TRIMRC10_AGENT_ID, GradTrimRc10CapitalBook, "GRAD_TRIMRC10_BOOK_PATH", DEFAULT_GRAD_TRIMRC10_BOOK),
    "trimrcwide": (GRAD_TRIMRCWIDE_AGENT_ID, GradTrimRcWideCapitalBook, "GRAD_TRIMRCWIDE_BOOK_PATH", DEFAULT_GRAD_TRIMRCWIDE_BOOK),
    "trimlite10": (GRAD_TRIMLITE10_AGENT_ID, GradTrimLite10CapitalBook, "GRAD_TRIMLITE10_BOOK_PATH",
                   DEFAULT_GRAD_TRIMLITE10_BOOK),
    "trimwallet45": (GRAD_TRIMWALLET45_AGENT_ID, GradTrimWallet45CapitalBook, "GRAD_TRIMWALLET45_BOOK_PATH",
                     DEFAULT_GRAD_TRIMWALLET45_BOOK),
    "fewholders": (GRAD_FEWHOLDERS_AGENT_ID, GradFewHoldersCapitalBook, "GRAD_FEWHOLDERS_BOOK_PATH",
                   DEFAULT_GRAD_FEWHOLDERS_BOOK),
    "fewlist": (GRAD_FEWLIST_AGENT_ID, GradFewListCapitalBook, "GRAD_FEWLIST_BOOK_PATH", DEFAULT_GRAD_FEWLIST_BOOK),
    "fewwide": (GRAD_FEWWIDE_AGENT_ID, GradFewWideCapitalBook, "GRAD_FEWWIDE_BOOK_PATH", DEFAULT_GRAD_FEWWIDE_BOOK),
}
UNLIMITED_VARIANTS = ("shadow", "filter", "late", "combo", "trim", "trimlite", "trimbig", "runner", "latepool", "trimcreator", "trimlow", "trimdump", "trimbigwallet", "trimquiet", "trimboth", "trimbigpool", "trimorig", "trim6", "trimwallet") + FEW_VARIANTS + ("trimwallet45", "trimlite10") + RC_VARIANTS   # no cash or slot limit, so only the rules differ
SHADOW_CASH_USD = 100_000.0       # never the limit: the shadow takes every fitting graduation
SHADOW_MAX_OPEN = 60


def variant_exit_policy(variant: str, policy: ShadowRecoveryPolicy) -> ShadowRecoveryPolicy:
    """Per-book take and stop overrides: GRAD_<VARIANT>_TAKE_PCT / GRAD_<VARIANT>_STOP_PCT, used by grad-trimdump-v1 (+10% take,
    -2% stop in .env since 2026-10-16). At the real 3% round trip, trimlite's entries with the repeat-rugger skip replayed
    +$49.46 at +10% / -2% against +$31.32 at +10% / -1% and -$8.93 at the old +5% / -1% (all Mon-Wed positive; Thursday
    negative at every setting). Unset, a variant keeps the shared GRAD_TAKE_TAKE_PCT / GRAD_TAKE_STOP_PCT."""
    take = _env_float(f"GRAD_{variant.upper()}_TAKE_PCT", 0.0)
    stop = _env_float(f"GRAD_{variant.upper()}_STOP_PCT", 0.0)
    hold = _env_float(f"GRAD_{variant.upper()}_HOLD_SECONDS", 0.0)      # grad-trimbigpool-v1: 30 minutes
    if take <= 0 and stop <= 0 and hold <= 0:
        return policy
    policy = dataclasses.replace(policy, early_take_pct=take if take > 0 else policy.early_take_pct,
                                 stop_loss_pct=stop if 0 < stop < 100 else policy.stop_loss_pct)
    if hold > 0:
        policy = dataclasses.replace(policy, max_hold_seconds=hold,
                                     stagnation_window_seconds=max(hold * 2, policy.stagnation_window_seconds))
    return policy


def grad_take_policy(base: ShadowRecoveryPolicy | None = None) -> ShadowRecoveryPolicy:
    """The shared policy with only the take, the stop and the hold limit able to exit."""
    base = base or ShadowRecoveryPolicy.from_env()
    take = _env_float("GRAD_TAKE_TAKE_PCT", 5.0)
    stop = _env_float("GRAD_TAKE_STOP_PCT", 5.0)
    hold = _env_float("GRAD_TAKE_MAX_HOLD_SECONDS", 600.0)
    if take <= 0 or not 0 < stop < 100 or hold <= 0:
        raise ValueError("GRAD_TAKE_TAKE_PCT and GRAD_TAKE_MAX_HOLD_SECONDS must be positive "
                         "and GRAD_TAKE_STOP_PCT between 0 and 100")
    return dataclasses.replace(
        base, early_take_pct=take, stop_loss_pct=stop, max_hold_seconds=hold,
        stagnation_window_seconds=max(hold * 2, 1800.0), lock_after_gain_pct=0.0,
        trailing_stop_pct=1000.0, young_token_minutes=0.0)


def grad_runner_policy(base: ShadowRecoveryPolicy | None = None) -> ShadowRecoveryPolicy:
    """grad-runner-v1: no take. A -stop% stop, then once the gain passes `arm` the position sells when it falls
    `trail` points under its peak, or after the hold limit. For graduations that took longer than the fast profile
    allows (older or slow tokens), where the winners were the occasional big runs a flat +5% would cut short."""
    stop = _env_float("GRAD_RUNNER_STOP_PCT", 5.0)
    arm = _env_float("GRAD_RUNNER_ARM_PCT", 20.0)
    trail = _env_float("GRAD_RUNNER_TRAIL_PCT", 12.0)
    hold = _env_float("GRAD_RUNNER_MAX_HOLD_SECONDS", 1200.0)
    if not 0 < stop < 100 or arm <= 0 or trail <= 0 or hold <= 0:
        raise ValueError("GRAD_RUNNER_* stop must be between 0 and 100, arm, trail and hold positive")
    return dataclasses.replace(
        grad_take_policy(base), early_take_pct=0.0, stop_loss_pct=stop, ratchet_arm_pct=arm,
        ratchet_trail_pct=trail, max_hold_seconds=hold, stagnation_window_seconds=max(hold * 2, 1800.0))


def runner_block_reason(reason: str | None) -> str | None:
    """None (go ahead) only for a graduation the fast profile turned away because it was slow or has no create
    record; everything else, including a token that fits the fast profile (the other books buy it), is blocked."""
    if reason is None:
        return "fits the fast profile (the other grad books take it)"
    if reason.startswith("no create event") or (reason.startswith("graduated") and not reason.startswith("graduated -")):
        return None
    return reason


def _last_id_before(connection: sqlite3.Connection, cutoff: float) -> int:
    """The highest events id received before `cutoff` (epoch seconds), found by binary search
    on the id (ids grow with time; received_at has no index), so the launch window is
    read exactly however fast tokens are being created. 0 when nothing is older."""
    low, high = connection.execute(
        "SELECT COALESCE(MIN(id), 0), COALESCE(MAX(id), 0) FROM events").fetchone()
    best = 0
    while low <= high:
        middle = (low + high) // 2
        row = connection.execute(
            "SELECT id, received_at FROM events WHERE id >= ? ORDER BY id LIMIT 1",
            (middle,)).fetchone()
        if row is None:
            high = middle - 1
            continue
        try:
            at = datetime.fromisoformat(row[1]).timestamp()
        except (TypeError, ValueError):
            at = cutoff   # unreadable stamp: treat as the boundary, keep searching lower
        if at < cutoff:
            best = int(row[0])
            low = int(row[0]) + 1
        else:
            high = middle - 1
    return best


class CreateIndex:
    """What the launch feed saw when each recent token was created, read from the events
    table by id (it has no index on the mint, so a lookup by mint scans ~10 s): when, the
    creator's buy in SOL and the creator's wallet, plus how many tokens each creator made."""

    def __init__(self, db_path: str | Path = EVENTS_DB, *, days: float = 3.0,
                 keep_seconds: float = 6 * 3600) -> None:
        self.db_path = str(db_path)
        self.days = days
        self.keep_seconds = keep_seconds
        self.by_mint: dict[str, tuple[float, float, str]] = {}
        self.launches: Counter[str] = Counter()
        self._created: list[tuple[float, str]] = []   # (ts, creator) for the launch window
        self.last_id = 0
        self.loaded = False

    def refresh(self, now: float | None = None) -> int:
        """Read the CREATE events added since the last call; the first call reads the window."""
        now = time.time() if now is None else now
        try:
            connection = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=10)
        except sqlite3.Error as exc:
            LOGGER.warning("grad-take: events db unreadable: %s", exc)
            return 0
        added = 0
        try:
            if not self.loaded:
                self.last_id = _last_id_before(connection, now - self.days * 86400)
            while True:
                rows = connection.execute(
                    "SELECT id, received_at, mint, payload_json FROM events "
                    "WHERE id > ? AND event_kind = 'CREATE' ORDER BY id LIMIT 20000",
                    (self.last_id,)).fetchall()
                if not rows:
                    break
                for row_id, received, mint, payload in rows:
                    self.last_id = row_id
                    try:
                        data = json.loads(payload)
                        ts = datetime.fromisoformat(received).timestamp()
                        creator = str(data.get("traderPublicKey") or "")
                        sol = float(data.get("solAmount") or 0)
                    except (ValueError, TypeError):
                        continue
                    if now - ts > self.days * 86400:
                        continue
                    self.launches[creator] += 1
                    self._created.append((ts, creator))
                    if now - ts <= self.keep_seconds:
                        self.by_mint[str(mint)] = (ts, sol, creator)
                    added += 1
                if len(rows) < 20000:
                    break
        except sqlite3.Error as exc:
            LOGGER.warning("grad-take: events read failed: %s", exc)
        finally:
            connection.close()
        self.loaded = True
        self._prune(now)
        return added

    def _prune(self, now: float) -> None:
        for mint in [m for m, v in self.by_mint.items() if now - v[0] > self.keep_seconds]:
            del self.by_mint[mint]
        cutoff = now - self.days * 86400
        drop = 0
        while drop < len(self._created) and self._created[drop][0] < cutoff:
            self.launches[self._created[drop][1]] -= 1
            drop += 1
        if drop:
            del self._created[:drop]

    def info(self, mint: str) -> dict[str, Any] | None:
        row = self.by_mint.get(mint)
        if row is None:
            return None
        ts, sol, creator = row
        return {"created_at": ts, "creator_sol": sol, "creator": creator,
                "creator_launches": self.launches.get(creator, 0)}


def entry_block_reason(
    info: dict[str, Any] | None, graduated_at: float, *, max_graduation_age_s: float,
    min_creator_sol: float, max_creator_launches: int,
) -> str | None:
    """None if the token fits the high-start profile, otherwise why not."""
    if info is None:
        return "no create event seen for it"
    age = graduated_at - float(info["created_at"])
    if age < 0 or age > max_graduation_age_s:
        return f"graduated {age:.0f}s after creation (limit {max_graduation_age_s:g}s)"
    if float(info["creator_sol"]) < min_creator_sol:
        return f"creator bought {float(info['creator_sol']):.2f} SOL (needs {min_creator_sol:g})"
    if max_creator_launches > 0 and int(info["creator_launches"]) > max_creator_launches:
        return f"creator launched {info['creator_launches']} tokens recently (limit {max_creator_launches})"
    return None


def read_graduations(path: str | Path, now: float, max_age_s: float) -> list[tuple[float, str]]:
    """(graduated_at, mint) for graduations within max_age_s, oldest first."""
    try:
        with Path(path).open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - 60_000))
            lines = handle.read().decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    found: dict[str, float] = {}
    for line in lines:
        try:
            row = json.loads(line)
            at, mint = float(row["at"]), str(row["mint"])
        except (ValueError, KeyError, TypeError):
            continue
        if 0 <= now - at <= max_age_s:
            found.setdefault(mint, at)
    return sorted((at, mint) for mint, at in found.items())


@dataclasses.dataclass(frozen=True)
class TwoPeak:
    """grad-filter-v1's two-peak exit. A first reading at +`take`..`band`% is sold at once, as
    always. A reading that jumps past `band`% is held for `target`% (the policy's take) with a floor
    that keeps `keep` of the peak gain (0.8: the 1:5 ratio of the -1% stop under the +5% take).
    Replayed on 288 grad trades: +$19.57 against +$13.55, better in both halves; a trailing floor
    before the take was reached only lost money."""
    take: float = 5.0
    band: float = 5.5
    target: float = 8.0
    keep: float = 0.8


def two_peak_exit(held: dict[str, Any], rule: TwoPeak) -> str | None:
    """The reason to sell now under the two-peak rule, or None (the plain policy still applies).
    No state is stored: a held position whose peak is past the band was, by construction, rushed
    (a first reading inside the band would have been sold)."""
    entry = float(held["entry_price"])
    price = float(held["current_price"])
    high = max(float(held.get("highest_price_since_entry", entry)), price)
    gain, peak = (price / entry - 1) * 100, (high / entry - 1) * 100
    if peak <= rule.band and rule.take <= gain <= rule.band:
        return f"two-peak take: {gain:+.2f}% is inside +{rule.take:g}..{rule.band:g}%"
    if peak > rule.band and gain < rule.target and gain <= peak * rule.keep:
        return (f"two-peak floor: rushed to {peak:+.2f}% (aiming for +{rule.target:g}%), now {gain:+.2f}% "
                f"is under {rule.keep:.0%} of the peak")
    return None


def two_peak_enabled(variant: str) -> bool:
    """Whether a variant uses the two-peak exit. grad-filter-v1 has it on unless GRAD_FILTER_TWO_PEAK=0;
    grad-combo-v1 has it off unless GRAD_COMBO_TWO_PEAK=1, so by default the combo exits exactly like
    grad-late-v1 and the churn cap is the only difference between them; the other variants never use it."""
    if variant == "filter":
        return _env_float("GRAD_FILTER_TWO_PEAK", 1.0) > 0
    if variant == "combo":
        return _env_float("GRAD_COMBO_TWO_PEAK", 0.0) > 0
    return False


def close_due_positions(book: CapitalBook, prices: dict[str, float], policy: ShadowRecoveryPolicy,
                        *, order_usd: float, cost_pct: float, now: float,
                        agent_id: str = GRAD_TAKE_AGENT_ID,
                        two_peak: TwoPeak | None = None,
                        policy_for: Callable[[str], ShadowRecoveryPolicy] | None = None) -> list[dict[str, Any]]:
    """Mark every open position and sell those the take, stop or hold limit says to; the sale
    pays the pool's impact again plus the flat cost. With `two_peak`, the policy's take is the high
    target and the rule sells earlier inside the band or on the peak floor."""
    sold = []
    account = (book.load() or {}).get("agents", {}).get(agent_id, {})
    for mint, held in list(account.get("positions", {}).items()):
        price = prices.get(mint)
        if not price or price <= 0:
            continue
        marked = book.mark_shadow_position(agent_id, mint, price)
        review = assess_exit(marked, {"price": price, "price_currency": "USD"},
                             policy_for(mint) if policy_for is not None else policy, now=now)
        review["mint"] = mint
        if two_peak is not None and review["state"] not in {"EXIT", "EMERGENCY_EXIT"}:
            reason = two_peak_exit(marked, two_peak)
            if reason:
                review["state"] = "EXIT"
                review["reasons"] = [*review.get("reasons", []), reason]
        if review["state"] in {"EXIT", "EMERGENCY_EXIT"}:
            liquidity = float(held.get("entry_liquidity_usd") or 0)
            review["entry_liquidity_usd"] = liquidity or None   # the exit log's pool at entry
            # an unknown pool size (0) is no impact estimate, not 100%: impact_pct(order, 0) is 100, which booked a +4%
            # win as -99% on 2026-10-20 (the cost_pct round trip still applies)
            slippage = (impact_pct(order_usd, liquidity) if liquidity > 0 else 0.0) + cost_pct
            review["fill"] = book.close_shadow_position(
                agent_id, mint, fraction=1.0, stage="EXIT",
                slippage_pct=min(slippage, 99.0))
            sold.append(review)
    return sold


def try_entry(
    book: CapitalBook, mint: str, graduated_at: float, *, index: CreateIndex,
    prices: dict[str, float], liquidity_of: Callable[[str], dict[str, Any] | None],
    skip_log: Callable[[dict[str, Any], float], None] | None, now: float, order_usd: float,
    max_open: int, min_liquidity_usd: float, max_graduation_age_s: float,
    min_creator_sol: float, max_creator_launches: int, final: bool,
    agent_id: str = GRAD_TAKE_AGENT_ID, prior_fits: int = 0, max_prior_fits: int | None = None,
    min_pool_ticks: int | None = None, pool_ticks_of: Callable[[str, float], int | None] | None = None,
    max_pool_ticks: int | None = None, require_pool_data: bool = False,
    window_label: str = "in the 12 s before the buy", entry_gate: Callable[[str], str | None] | None = None,
    price_check: Callable[[str, float, float], str | None] | None = None,
    ref_price_of: Callable[[str], float | None] | None = None, max_drop_since_ref_pct: float = 3.0,
    slow_only: bool = False, move_since_ref_of: Callable[[str], float | None] | None = None,
    max_liquidity_usd: float | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Decide on one graduation. Returns ("bought" | "skip" | "wait", detail); "wait" means a
    price or the pool size is not known yet and the next cycle may try again (unless `final`).
    `prior_fits` is how many other fitting graduations came in the 2 minutes before this one;
    with `max_prior_fits` set (grad-solo-v1: 0), more than that skips it. With `min_pool_ticks` set
    (grad-filter-v1), a token whose pool showed fewer reserve updates than that in the 12 seconds
    before the buy (`pool_ticks_of(mint, now)`; None = recorder down, no skip) is skipped: on 262
    grad trades, under 10 updates rugged 8.5% against 2.4% (3 of 41 and 5 of 53 in the two halves)."""
    reason = entry_block_reason(
        index.info(mint), graduated_at, max_graduation_age_s=max_graduation_age_s,
        min_creator_sol=min_creator_sol, max_creator_launches=max_creator_launches)
    if slow_only:
        reason = runner_block_reason(reason)
    if reason is not None:
        return "skip", {"reason": reason, "quiet": True}
    if max_prior_fits is not None and prior_fits > max_prior_fits:
        return "skip", {"reason": f"burst: {prior_fits} other fitting graduation(s) in the "
                                  f"previous {BURST_WINDOW_SECONDS:g} s", "quiet": False}
    account = (book.load() or {}).get("agents", {}).get(agent_id, {})
    positions = account.get("positions", {})
    if mint in positions:
        return "skip", {"reason": "already held", "quiet": True}
    if len(positions) >= max_open or float(account.get("cash_usd", 0)) < order_usd:
        return "skip", {"reason": "no free slot", "quiet": False}
    price = prices.get(mint)
    if not price or price <= 0:
        return ("skip", {"reason": "no price", "quiet": False}) if final else ("wait", {"reason": "no price yet"})
    pool_move = move_since_ref_of(mint) if move_since_ref_of is not None else None
    if pool_move is not None:
        # the same screen read from the pool's own updates (exact at +30 s; the recorder reads a token only every
        # ~15 s, so the Jupiter reference was missing for about a quarter of the candidates)
        if pool_move < -max_drop_since_ref_pct:
            return "skip", {"reason": f"already {pool_move:+.1f}% since the normal entry time (pool feed)",
                            "quiet": False}
    elif ref_price_of is not None:
        # a late buy (grad-late-v1) skips a token already down since the normal entry time: most rugs have
        # happened by then (replay of 467 paths: skip if under -3%)
        ref = ref_price_of(mint)
        if ref is None:
            return ("skip", {"reason": "no price from the normal entry time", "quiet": False}) if final else (
                "wait", {"reason": "no price from the normal entry time yet"})
        if (price / ref - 1) * 100 < -max_drop_since_ref_pct:
            return "skip", {"reason": f"already {(price / ref - 1) * 100:+.1f}% since the normal entry time",
                            "quiet": False}
    if price_check is not None:
        disagreement = price_check(mint, price, now)
        if disagreement:
            return ("skip", {"reason": disagreement, "quiet": False}) if final else ("wait", {"reason": disagreement})
    pool = liquidity_of(mint) if min_liquidity_usd > 0 else {"liquidity_usd": 0.0}
    liquidity = float((pool or {}).get("liquidity_usd") or 0)
    if min_liquidity_usd > 0 and liquidity <= 0:
        return ("skip", {"reason": "pool size unknown", "quiet": False}) if final else (
            "wait", {"reason": "pool size unknown yet"})
    if liquidity < min_liquidity_usd:
        if skip_log is not None:
            skip_log({"mint": mint, "symbol": (pool or {}).get("symbol") or mint[:8],
                      "decision": GRAD_TAKE_DECISION, "price": price, "liquidity_usd": liquidity,
                      "pair_created_at_ms": (pool or {}).get("pair_created_at_ms")},
                     min_liquidity_usd)
        return "skip", {"reason": f"pool ${liquidity:,.0f} under the ${min_liquidity_usd:,.0f} floor",
                        "quiet": False}
    if max_liquidity_usd is not None and liquidity > max_liquidity_usd:
        # trimdump v6: on 409 replayed entries the pools over $100k hit +10% in 10 minutes 3% of the time (100 of 107
        # timed out, median peak +3.4%) against 89% for the ~$50k pools; they are grad-trimbigpool-v1's to test
        return "skip", {"reason": f"pool ${liquidity:,.0f} over the ${max_liquidity_usd:,.0f} cap (big pools rarely move "
                                  f"10% in time)", "quiet": False}
    if entry_gate is not None:
        gated = entry_gate(mint)
        if gated:
            if gated.startswith("wait: "):
                return ("skip", {"reason": gated[6:] + " by the last attempt", "quiet": False}) if final else (
                    "wait", {"reason": gated[6:]})
            return "skip", {"reason": gated, "quiet": False}
    if (min_pool_ticks is not None or max_pool_ticks is not None) and pool_ticks_of is not None:
        ticks = pool_ticks_of(mint, now)
        if require_pool_data and not ticks:
            # None = the recorder is down; 0 = a quiet token or one the recorder never resolved: either way
            # there is no measurement, so a churn cap cannot clear it (1.5% of 671 trades had 0)
            return "skip", {"reason": "no pool data to measure the churn (recorder down or token not watched)",
                            "quiet": False}
        if ticks is not None and min_pool_ticks is not None and ticks < min_pool_ticks:
            return "skip", {"reason": f"only {ticks} pool updates {window_label} "
                                      f"(under {min_pool_ticks})", "quiet": False}
        if ticks is not None and max_pool_ticks is not None and ticks >= max_pool_ticks:
            # heavy churn: all 3 rugs of grad-late-v1 had 79-97 updates between +20 s and +32 s after
            # graduation (median 19); on 650 graduation trades 60+ rugged 7.7% (10.8% in the later half),
            # 10-59 only 2.4%
            return "skip", {"reason": f"{ticks} pool updates {window_label} (limit {max_pool_ticks})",
                            "quiet": False}
    entry_price = price * (1 + impact_pct(order_usd, liquidity) / 100) if liquidity > 0 else price
    info = index.info(mint) or {}
    try:
        position = book.reserve_shadow_buy(
            agent_id=agent_id, mint=mint,
            symbol=str((pool or {}).get("symbol") or mint[:8]), amount_usd=order_usd,
            entry_price=entry_price, price_currency="USD", entry_liquidity_usd=liquidity,
            max_order_usd=order_usd, max_open_positions=max_open,
            pair_address=(pool or {}).get("pair_address"),
            pair_created_at_ms=(pool or {}).get("pair_created_at_ms"),
            decision=GRAD_TAKE_DECISION)
    except ValueError as exc:
        return "skip", {"reason": str(exc), "quiet": False}
    created = info.get("created_at")
    return "bought", {"mint": mint, "opened_at": position.get("opened_at"),
                      "symbol": position.get("symbol"), "price": price,
                      "entry_price": entry_price, "liquidity": liquidity,
                      "creator_sol": info.get("creator_sol"),
                      "creator_launches": info.get("creator_launches"),
                      "graduation_age_s": None if created is None else graduated_at - float(created),
                      "seconds_after_graduation": now - graduated_at, "position": position}


class FitGraduations:
    """When each graduation that fit the entry profile graduated, to count the others that
    came close before it (a burst: several fitting tokens within BURST_WINDOW_SECONDS)."""

    def __init__(self) -> None:
        self.at: dict[str, float] = {}

    def add(self, mint: str, graduated_at: float) -> None:
        self.at.setdefault(mint, graduated_at)

    def prior(self, mint: str, graduated_at: float, window: float = BURST_WINDOW_SECONDS) -> int:
        return sum(1 for m, t in self.at.items()
                   if m != mint and graduated_at - window <= t <= graduated_at)

    def prune(self, now: float, keep: float = 3600.0) -> None:
        for mint in [m for m, t in self.at.items() if now - t > keep]:
            del self.at[mint]


def price_updates(fast_db: str | Path, mint: str, since: float, until: float) -> int | None:
    """How many recorded Jupiter prices the token had in [since, until] (the recorder writes a
    row when the price changes, so it counts activity). None when the database is unreadable."""
    try:
        connection = sqlite3.connect(f"file:{fast_db}?mode=ro", uri=True, timeout=5)
        try:
            return int(connection.execute(
                "SELECT COUNT(*) FROM jup_prices WHERE mint = ? AND at BETWEEN ? AND ?",
                (mint, since, until)).fetchone()[0])
        finally:
            connection.close()
    except sqlite3.Error:
        return None


POOL_TICKS_DB = os.getenv("POOL_TICKS_DB", "launch_guard_pool_ticks.db")


def pool_tick_count(mint: str, now: float, *, window: float = 12.0, db_path: str | Path | None = None,
                    max_stale_seconds: float = 90.0) -> int | None:
    """How many pool reserve updates the websocket recorder (pool_ticks.py) saw for the mint in the
    `window` seconds before `now`. None when the recorder looks down (its db was not written in
    `max_stale_seconds`) or cannot be read, so a dead recorder never blocks a buy."""
    path = Path(db_path or POOL_TICKS_DB)
    try:
        written = max((f.stat().st_mtime for f in (path, Path(f"{path}-wal")) if f.exists()), default=0.0)
        if time.time() - written > max_stale_seconds:
            return None
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            return int(connection.execute(
                "SELECT COUNT(*) FROM pool_ticks WHERE mint=? AND at BETWEEN ? AND ?",
                (mint, now - window, now)).fetchone()[0])
        finally:
            connection.close()
    except (OSError, sqlite3.Error):
        return None


_REFERENCE: list[float] = [0.0, 0.0]      # [computed at, median Jupiter USD price / pool SOL price]


def pool_tick_price(mint: str, *, now: float, max_age: float | None = None, at_or_before: float | None = None,
                    db: str | Path | None = None) -> float | None:
    """The pool's own SOL price from its newest recorded reserve update (or the newest one at or before
    `at_or_before`); None when there is none, or it is older than `max_age` seconds. Never raises."""
    try:
        con = sqlite3.connect(f"file:{db or POOL_TICKS_DB}?mode=ro", uri=True, timeout=5)
        try:
            if at_or_before is None:
                row = con.execute("SELECT at, price_sol FROM pool_ticks WHERE mint=? ORDER BY at DESC LIMIT 1",
                                  (mint,)).fetchone()
            else:
                row = con.execute("SELECT at, price_sol FROM pool_ticks WHERE mint=? AND at<=? ORDER BY at DESC LIMIT 1",
                                  (mint, at_or_before)).fetchone()
        finally:
            con.close()
    except (OSError, sqlite3.Error):
        return None
    if not row or not row[1] or row[1] <= 0:
        return None
    if max_age is not None and now - float(row[0]) > max_age:
        return None
    return float(row[1])


def entry_runup_fields(mint: str, graduated_at: float, now: float, *, db: str | Path | None = None) -> dict[str, Any]:
    """How far the pool's own price had risen between its first recorded update after graduation (within 40 s)
    and the moment of the buy, for the entry log: sniper wallets that bought in the graduation block seem to
    sell once the price is about 3-5% up, which is where the late books buy. Empty when the recorder has no tick."""
    try:
        con = sqlite3.connect(f"file:{db or POOL_TICKS_DB}?mode=ro", uri=True, timeout=5)
        try:
            first = con.execute("SELECT at, price_sol FROM pool_ticks WHERE mint=? AND at BETWEEN ? AND ? ORDER BY at LIMIT 1",
                                (mint, graduated_at, graduated_at + 40)).fetchone()
            last = con.execute("SELECT at, price_sol FROM pool_ticks WHERE mint=? AND at<=? ORDER BY at DESC LIMIT 1",
                               (mint, now)).fetchone()
        finally:
            con.close()
    except (OSError, sqlite3.Error):
        return {}
    if not first or not last or not first[1] or first[1] <= 0 or not last[1]:
        return {}
    return {"pool_runup_since_grad_pct": round((float(last[1]) / float(first[1]) - 1) * 100, 2),
            "pool_first_tick_s": round(float(first[0]) - graduated_at, 1)}


def pool_move_since(mint: str, ref_at: float, now: float, *, db: str | Path | None = None,
                    within: float = 5.0, max_age: float | None = None) -> float | None:
    """Percent move of the pool's own price from its update nearest `ref_at` (within `within` s) to its newest
    update at or before `now`. None when the pool recorder has no update near `ref_at` or none since, or (with
    `max_age`) when the newest update is older than that many seconds."""
    try:
        con = sqlite3.connect(f"file:{db or POOL_TICKS_DB}?mode=ro", uri=True, timeout=5)
        try:
            ref = con.execute("SELECT price_sol FROM pool_ticks WHERE mint=? AND at BETWEEN ? AND ? "
                              "ORDER BY ABS(at - ?) LIMIT 1", (mint, ref_at - within, ref_at + within, ref_at)).fetchone()
            last = con.execute("SELECT at, price_sol FROM pool_ticks WHERE mint=? AND at<=? ORDER BY at DESC LIMIT 1",
                               (mint, now)).fetchone()
        finally:
            con.close()
    except (OSError, sqlite3.Error):
        return None
    if not ref or not last or not ref[0] or ref[0] <= 0 or not last[1] or float(last[0]) < ref_at:
        return None
    if max_age is not None and now - float(last[0]) > max_age:
        return None
    return (float(last[1]) / float(ref[0]) - 1) * 100


def drop_price_glitches(prices: dict[str, float], positions: dict[str, dict[str, Any]], *, now: float,
                        pool_move_of: Callable[[str, float], float | None], skips: dict[str, int],
                        drop_pct: float = 15.0, agree_pct: float = 7.5, max_skips: int = 1) -> tuple[dict[str, float], list[str]]:
    """Prices with the one-reading glitches left out. Jupiter's price feed sometimes gives a single reading far under
    the market (2026-10-15: KLV3dFbi read -37% for one 5 s poll while the pool's SOL never moved, then +2% again; the
    books sold it and booked -$3.79; 3HU9JAyG the same, -21%). A reading that puts an open position `drop_pct`% or
    more under its entry is held back for `max_skips` cycle (the next reading is 3-5 s later) unless the pool's own
    price (`pool_move_of(mint, opened_at)`, % since the buy, from a fresh reserve update) already shows a drop of
    `agree_pct`% or more. A glitch has reverted by the next reading; a rug has not (replayed on every past loss of
    -15% or worse: it holds back exactly KLV3dFbi and 3HU9JAyG in trimlite and late, 4 of 141 in the control, and no
    real rug, whose price stays down). A held-back position is neither marked nor sold that cycle. Returns
    (prices, the mints held back this cycle)."""
    out = dict(prices)
    skipped: list[str] = []
    for mint, held in positions.items():
        price, entry = out.get(mint), float(held.get("entry_price") or 0)
        if not price or entry <= 0 or (price / entry - 1) * 100 > -drop_pct:
            skips.pop(mint, None)
            continue
        try:
            opened = datetime.fromisoformat(str(held["opened_at"])).timestamp()
        except (KeyError, ValueError):
            continue
        pool_move = pool_move_of(mint, opened)
        confirmed = pool_move is not None and pool_move <= -agree_pct      # the pool already shows the drop
        if not confirmed and skips.get(mint, 0) < max_skips:
            skips[mint] = skips.get(mint, 0) + 1
            out.pop(mint)
            skipped.append(mint)
        else:
            skips.pop(mint, None)
    for mint in [m for m in skips if m not in positions]:
        skips.pop(mint)
    return out, skipped


def creator_stack_reason(late_look: dict[str, Any] | None, min_stack_pct: float) -> str | None:
    """grad-trimcreator-v1's extra screen. At the late holder look (about +64 s) the top wallets (pool left out) of a
    token whose creator still holds its ~79% from the curve hold 90%+ of supply. Under `min_stack_pct` the creator has
    already sold: of 123 tokens (2026-10-12) those rugged 4 in 50 against 2 in 73, and the books' P&L on them was
    -$10 to -$21 against +$5 to +$18. A missing look returns a 'wait: ' reason (the caller retries until its final
    attempt, then skips)."""
    if not late_look or late_look.get("hf_wallets_pct") is None:
        return "wait: the late holder look is not ready"
    share = float(late_look["hf_wallets_pct"])
    if share < min_stack_pct:
        return f"creator already sold: the top wallets hold {share:.0f}% at the late look (needs {min_stack_pct:g}%)"
    return None


MIN_PULL_SOL = 20.0       # an autopsy 'seller' that took less than this was a bystander, not the pull (7 of 133 by 2026-10-20)


def is_real_pull(row: dict[str, Any]) -> bool:
    """An autopsy row whose named seller really pulled: not the creator, not marked invalid, and took MIN_PULL_SOL+ SOL
    (or 20%+ of the pool). Rows naming a wallet that sold 0.1-3 SOL put bystanders on the rug lists."""
    if not row.get("seller") or row.get("seller_is_creator") or row.get("invalid"):
        return False
    return float(row.get("sol_taken") or 0) >= MIN_PULL_SOL or float(row.get("share_of_pool_sol_pct") or 0) >= 20.0


def repeat_rug_wallets(path: str = "launch_guard_rug_autopsy.jsonl", min_rugs: int = 3,
                       before: float | None = None) -> set[str]:
    """The wallets that sold in at least `min_rugs` autopsied rugs (never the creator). With `before`, only rugs that
    closed before that time count, so a replay knows only what was known at the entry. A missing file is an empty set."""
    counts: dict[str, int] = {}
    try:
        with open(path) as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                seller = row.get("seller")
                if not is_real_pull(row):
                    continue
                if before is not None and float(row.get("closed_at") or 0) >= before:
                    continue
                counts[seller] = counts.get(seller, 0) + 1
    except OSError:
        return set()
    return {wallet for wallet, n in counts.items() if n >= min_rugs}


_RATE_CACHE: dict[str, Any] = {}


def rug_rate_wallets(min_rate: float, *, autopsy_path: str = "launch_guard_rug_autopsy.jsonl",
                     holder_path: str = "launch_guard_holder_watch.jsonl", min_rugs: int = 1,
                     cache_seconds: float = 60.0) -> set[str]:
    """trimdump v7's list: wallets with `min_rugs`+ autopsied rugs (never the creator) whose rug RATE - rugs / tokens the
    wallet held 9-25% of at the +75 s holder look (holder_watch) - is `min_rate` or more. A wallet with rugs but no look
    on record counts as 100%. Replayed on 726 trimlite entries at +10% / -2% and the 3% cost (2026-10-18, time-aware):
    1+ rug +$22.07 (420 trades, 21 big losses); rate >= 2% +$30.66 (434, 21); 3% +$32.06 (436, 21); 4% -$9.75 (456, 27).
    At 2% only 7Ud5vgBF (1 rug in 83 tokens) comes back. Recomputed at most once a `cache_seconds`."""
    now = time.time()
    key = f"{min_rate}:{min_rugs}:{autopsy_path}:{holder_path}"
    hit = _RATE_CACHE.get(key)
    if hit and now - hit[0] < cache_seconds:
        return hit[1]
    rugs: dict[str, int] = {}
    try:
        with open(autopsy_path) as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if is_real_pull(row):
                    rugs[row["seller"]] = rugs.get(row["seller"], 0) + 1
    except OSError:
        return set()
    held: dict[str, set[str]] = {}
    try:
        with open(holder_path) as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if float(row.get("target_s") or 0) != 75.0:
                    continue
                for wallet, share in row.get("top_wallets") or []:
                    if wallet in rugs and 9.0 <= float(share) <= 25.0:
                        held.setdefault(wallet, set()).add(row.get("mint"))
    except OSError:
        pass
    out = {w for w, n in rugs.items() if n >= min_rugs and n / max(len(held.get(w, ())), 1) >= min_rate}
    _RATE_CACHE[key] = (now, out)
    return out


_PULL_CACHE: dict[str, Any] = {}


def wallet_pull_gains(*, autopsy_path: str = "launch_guard_rug_autopsy.jsonl",
                      grad_path: str = "launch_guard_graduations.jsonl", db_path: str | Path | None = None,
                      max_pool_sol: float = 400.0, cache_seconds: float = 600.0) -> tuple[dict[str, list[float]],
                                                                                         dict[str, list[tuple[float, float]]]]:
    """(rug times by wallet, [(pull time, gain %)] by wallet). The gain is how far the pool's price had risen over its
    FIRST price (where the opener bought) when the wallet pulled: grad-trimwallet-v1 sells below that. Normal pools only
    (under `max_pool_sol` at the pull) for the gains; every non-creator seller counts for the rug times. Cached."""
    now = time.time()
    rows = []
    try:
        with open(autopsy_path) as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if is_real_pull(row):
                    rows.append(row)
    except OSError:
        return {}, {}
    times: dict[str, list[float]] = {}
    for row in rows:                          # rug times are read fresh every call: a new rug counts at once
        times.setdefault(row["seller"], []).append(float(row["closed_at"]))
    hit = _PULL_CACHE.get("v")
    if hit and now - hit[0] < cache_seconds:  # the gains need pool lookups, so they are cached
        return times, hit[2]
    wanted = {r["mint"] for r in rows}
    graduated: dict[str, float] = {}
    try:
        with open(grad_path) as handle:
            for line in handle:
                if '"mint"' in line:
                    try:
                        g = json.loads(line)
                    except ValueError:
                        continue
                    if g.get("mint") in wanted and g["mint"] not in graduated:
                        graduated[g["mint"]] = float(g["at"])
    except OSError:
        pass
    gains: dict[str, list[tuple[float, float]]] = {}
    try:
        con = sqlite3.connect(f"file:{db_path or POOL_TICKS_DB}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        con = None
    for row in rows:
        seller, closed = row["seller"], float(row["closed_at"])
        g = graduated.get(row["mint"])
        if (con is None or g is None or row.get("seconds_from_exit") is None
                or float(row.get("pool_sol_before") or 0) > max_pool_sol):
            continue
        pull = closed + float(row["seconds_from_exit"])
        try:
            ticks = con.execute("SELECT price_sol FROM pool_ticks WHERE mint=? AND at BETWEEN ? AND ? ORDER BY at",
                                (row["mint"], g + 1, pull - 0.5)).fetchall()
        except sqlite3.Error:
            continue
        if len(ticks) >= 4 and ticks[0][0]:
            gains.setdefault(seller, []).append((closed, (float(ticks[-1][0]) / float(ticks[0][0]) - 1) * 100))
    if con is not None:
        con.close()
    _PULL_CACHE["v"] = (now, times, gains)
    return times, gains


def pool_first_and_now(mint: str, graduated_at: float, now: float, *, db_path: str | Path | None = None,
                       first_within: float = 8.0, max_age: float = 20.0) -> tuple[float, float, float] | None:
    """(the pool's first price, its SOL then, its price now) from the pool recorder, or None."""
    try:
        con = sqlite3.connect(f"file:{db_path or POOL_TICKS_DB}?mode=ro", uri=True, timeout=5)
        try:
            first = con.execute("SELECT price_sol, quote_reserve FROM pool_ticks WHERE mint=? AND at BETWEEN ? AND ? "
                                "ORDER BY at LIMIT 1", (mint, graduated_at + 1, graduated_at + first_within)).fetchone()
            last = con.execute("SELECT at, price_sol FROM pool_ticks WHERE mint=? AND at<=? ORDER BY at DESC LIMIT 1",
                               (mint, now)).fetchone()
        finally:
            con.close()
    except (OSError, sqlite3.Error):
        return None
    if not first or not last or not first[0] or not last[1] or now - float(last[0]) > max_age:
        return None
    return float(first[0]), float(first[1] or 0), float(last[1])


def sol_pool_floor_usd(min_pool_sol: float, usd_floor: float, now: float,
                       reference: Callable[[float], float | None] | None = None) -> float:
    """The pool floor in dollars for this moment. With `min_pool_sol` > 0 the floor is set in SOL (the pool's SOL
    side, so 2 x SOL x price in dollars) and follows SOL's price; 0 keeps the fixed dollar floor `usd_floor`.

    Why (2026-12-06): a whole-curve graduation always opens its pool with about the same SOL, so a dollar floor
    moves with SOL's price. The $20k floor sat ~16% above an untouched pool in October (median floor-skip $17.3k)
    and twice it in December ($9.5k after SOL fell ~45%), so the books stopped buying. 85 SOL = $20k at the
    $117.5 SOL the books ran on. When SOL's price is unknown (recorder just started) the dollar floor is used."""
    if min_pool_sol <= 0:
        return usd_floor
    sol_usd = (reference or usd_per_sol_reference)(now)
    if not (sol_usd and sol_usd > 0) and reference is None:
        # 2026-12-16: on the public RPC the pool recorder saw 5 pools in 4 h, too few for the reference (8), so
        # after a restart the floor sat at the dollar floor and every ~70 SOL pool ($8.9k) was skipped for 21 h.
        sol_usd = jupiter_sol_usd(now)
    return 2.0 * min_pool_sol * sol_usd if sol_usd and sol_usd > 0 else usd_floor


SOL_MINT = "So11111111111111111111111111111111111111112"
_SOL_USD: list[float] = [0.0, 0.0]      # [fetched at, Jupiter's USD price of SOL]


def jupiter_sol_usd(now: float, *, max_age: float = 300.0,
                    fetch: Callable[[list[str]], dict[str, float]] | None = None) -> float | None:
    """Jupiter's USD price of SOL, cached `max_age` s, keeping the last good value on a failed fetch: the stand-in
    when usd_per_sol_reference has too few recent pools to compare."""
    if _SOL_USD[1] > 0 and now - _SOL_USD[0] < max_age:
        return _SOL_USD[1]
    price = (fetch or jupiter_prices)([SOL_MINT]).get(SOL_MINT)
    if price and price > 0:
        _SOL_USD[0], _SOL_USD[1] = now, float(price)
    return _SOL_USD[1] or None


def pool_recorder_liquidity(mint: str, now: float, *, db_path: str | Path | None = None, max_age: float = 20.0,
                            reference: Callable[[float], float | None] | None = None,
                            default_sol_usd: float | None = None) -> dict[str, Any] | None:
    """A pool size for a token DexScreener has not priced yet (grad-trimwallet-v1 buys at +40 s): twice the SOL in the pool
    (the pool recorder's newest reserve) at Jupiter's USD per SOL, as {"liquidity_usd": ...}. None when either is missing.
    Without a real size the paper book's exit impact is 100% (impact_pct of a zero-size pool), which booked a +4% win as a
    -99% loss on 2026-10-20.

    `default_sol_usd` stands in when the SOL reference cannot be computed (on 2026-10-24 trimwallet skipped 23 tokens as
    "pool size unknown" that had passed its wallet plan: DexScreener had not listed them at +40 s and this fallback
    came back empty). Only the size estimate uses it (the $20k floor and the exit impact), so a few % off is harmless."""
    try:
        con = sqlite3.connect(f"file:{db_path or POOL_TICKS_DB}?mode=ro", uri=True, timeout=5)
        try:
            row = con.execute("SELECT at, quote_reserve FROM pool_ticks WHERE mint=? AND at<=? ORDER BY at DESC LIMIT 1",
                              (mint, now)).fetchone()
        finally:
            con.close()
    except (OSError, sqlite3.Error):
        return None
    sol_usd = (reference or usd_per_sol_reference)(now) or default_sol_usd
    if not row or not row[1] or not sol_usd or now - float(row[0]) > max_age:
        return None
    return {"liquidity_usd": 2.0 * float(row[1]) * float(sol_usd), "symbol": None, "pair_address": None,
            "pair_created_at_ms": None}


def wallet_exit_plan(look_wallets: list | None, rug_times: dict[str, list[float]],
                     pull_gains: dict[str, list[tuple[float, float]]], now: float, first_price: float, now_price: float, *,
                     fraction: float = 0.8, min_prior: int = 3, min_room: float = 3.5, min_hold_pct: float = 10.0,
                     exempt: set[str] | None = None, known_after: float = 700.0,
                     max_room: float = 15.0) -> tuple[float | None, str | None, str]:
    """grad-trimwallet-v1's buy-and-exit plan for a token a repeat-rug wallet is holding: (take % above OUR entry, wallet,
    why). The take is `fraction` of that wallet's median gain-at-pull from its earlier pulls (known at least `known_after`
    s before now, at least `min_prior` of them), measured above the pool's first price and converted to our entry; the
    token is bought only if that leaves `min_room`% above our entry (the 3% round trip). Retest 2026-10-20 on every
    fitting graduation with a +30 s holder look, nothing after +40 s used: buy at +40 s, 80% of the median, stop -2%:
    298 trades, 98% hit, 4 big losses, +$46.21 at $10, both halves positive and every day positive; the same rule at
    +35 s or 100% of the median lost money, so it is a fragile forward test.

    v4 (2026-10-22): a token whose pool price is already well BELOW its first price at the buy was planned as if the
    gap were room to run (take +626% on EomVYw3j, +930% on 97LzNhSK): the opener had dumped already. EomVYw3j then
    lost 97% (-$9.69) and 97LzNhSK 14%. Rooms over `max_room`% are skipped; the real plans sit at 3.5-12%."""
    exempt = exempt or set()
    holders = sorted(((float(p), w) for w, p in (look_wallets or []) if float(p) >= min_hold_pct and w not in exempt),
                     reverse=True)
    listed = [w for _, w in holders if any(t < now - 1 for t in rug_times.get(w, []))]
    if not listed:
        return None, None, "no repeat-rug wallet holds 10%+ at the holder look"
    # every listed holder could pull: plan around the one that usually pulls lowest, and skip if any has too little history
    plans = []
    for w in listed:
        prior = sorted(g for t, g in pull_gains.get(w, []) if t < now - known_after)
        if len(prior) < min_prior:
            return None, w, f"{w[:8]} has {len(prior)} earlier pulls with prices (needs {min_prior})"
        plans.append((statistics.median(prior), w))
    usual, wallet = min(plans)
    level = 1 + fraction * usual / 100
    room = (level / (now_price / first_price) - 1) * 100
    if room < min_room:
        return None, wallet, (f"{wallet[:8]} usually pulls at +{usual:.1f}%; only {room:+.1f}% left above "
                              f"our entry (needs {min_room:g}%)")
    if room > max_room:
        return None, wallet, (f"pool price is {(now_price / first_price - 1) * 100:+.1f}% against its first price: "
                              f"already dumped (a take of +{room:.0f}% is not a plan)")
    return room, wallet, f"{wallet[:8]} usually pulls at +{usual:.1f}% over the first price: take +{room:.1f}%"


def listed_wallet_take(late_look: dict[str, Any] | None, listed: set[str], *, small: float = 5.0, low: float = 3.0,
                       min_hold_pct: float = 10.0) -> tuple[float, str | None]:
    """(take %, the wallet that triggered it) for grad-trimlow-v1. A token where a listed repeat-rug wallet holds at
    least `min_hold_pct` of the supply at the late holder look (~+64 s) takes profit at `low` (+3%) instead of
    `small` (+5%): on trimlite's 47 such trades that went from about -$9.7 to about -$0.5 and sold 2 of 3 rugs before
    the pull (they drift up 3-4% for a minute first). +2.5% and +2% did worse. No look, or no listed wallet, keeps
    `small`, so the book is trimlite everywhere else."""
    for wallet, share in (late_look or {}).get("hf_top_wallets") or []:
        if wallet in listed and float(share) >= min_hold_pct:
            return low, wallet
    return small, None


def crowd_reason(early: dict[str, Any] | None, max_buys: float, max_look_s: float = 20.0) -> str | None:
    """grad-trimboth-v1's extra screen (grad-trimquiet v1-v3 before it moved to the inflow screen): skip a token that already had more than `max_buys` buys in Jupiter's 5-minute window
    at the early look (about +10 s after graduation). Replayed on trimlite's 357 entries (after the repeat-rugger skip,
    +10% take, -2% stop, real 3% cost): 12 of the 18 big losses sat in the 118 trades above 24 buys; skipping them gave
    +$54.50 against +$41.60, positive in both halves (+$34.89 / +$19.61); cutoffs of 20 and 24 were both positive in both
    halves, 30 and above were not. One feature picked from about 35, so this is a forward test. A token with no early look
    (the API failed) is not skipped.

    v2: a look taken after `max_look_s` (the API answered 429 and the look was retried, or the book restarted) is not used.
    Jupiter's count jumps around +20 s (71XvuqJL: 21 buys at +11-20 s, 126 at +24-29 s, 232 at +34 s), so a late look
    skipped a token the other books bought and sold at +10%. In the replay the 9 late-look trades had no big losses."""
    early = early or {}
    buys, look_s = early.get("buys_5m"), early.get("_at_offset")
    if isinstance(look_s, (int, float)) and look_s > max_look_s:
        return None
    if isinstance(buys, (int, float)) and buys > max_buys:
        return f"crowded: {buys:g} buys in the 5 minutes at the early look (limit {max_buys:g})"
    return None


def repeat_rugger_reason(look: dict[str, Any] | None, listed: set[str], *, min_hold_pct: float = 10.0,
                         waited_out: bool = True) -> str | None:
    """grad-trimdump-v1's extra screen: skip a token where a wallet that has already rugged us (3+ autopsied rugs,
    repeat_rug_wallets) holds `min_hold_pct`% or more of the supply at the holder look before the buy. Replayed on
    trimlite's 354 trades (2026-10-15, holder_watch looks, only rugs known before each entry): skipped 98 trades, 5 of
    the 9 rugs (5 of the 6 full pulls) and +$6.03. No look yet returns a 'wait: ' reason until `waited_out`; after that
    the token is bought without the check (a missing look must not cost the trade)."""
    if not look or look.get("hf_top_wallets") is None:
        return None if waited_out else "wait: the holder look is not ready"
    for wallet, share in look.get("hf_top_wallets") or []:
        if wallet in listed and float(share) >= min_hold_pct:
            return f"repeat rugger {wallet[:8]} holds {float(share):.1f}% at the holder look"
    return None


def pool_inflow_sol(mint: str, graduated_at: float, now: float, *, db_path: str | Path | None = None,
                    first_within: float = 30.0, max_stale_seconds: float = 90.0) -> float | None:
    """SOL that outside buyers have added to the pool since its first reserve update after graduation (the newest
    update at or before `now` minus the first). The first update already includes the opener's buy in the pool's first
    second, so this is the money that came in after it. None when the recorder (pool_ticks.py) looks down or has no
    update in the first `first_within` s, so missing data never blocks a buy."""
    path = Path(db_path or POOL_TICKS_DB)
    try:
        written = max((f.stat().st_mtime for f in (path, Path(f"{path}-wal")) if f.exists()), default=0.0)
        if time.time() - written > max_stale_seconds:
            return None
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            first = con.execute("SELECT quote_reserve FROM pool_ticks WHERE mint=? AND at BETWEEN ? AND ? ORDER BY at LIMIT 1",
                                (mint, graduated_at - 2.0, graduated_at + first_within)).fetchone()
            last = con.execute("SELECT quote_reserve FROM pool_ticks WHERE mint=? AND at<=? ORDER BY at DESC LIMIT 1",
                               (mint, now)).fetchone()
        finally:
            con.close()
    except (OSError, sqlite3.Error):
        return None
    if not first or not last or first[0] is None or last[0] is None:
        return None
    return float(last[0]) - float(first[0])


def holder_count_reason(snapshot: dict[str, Any] | None, max_holders: float, *, inflow_sol: float | None = None,
                        max_unknown_inflow_sol: float | None = None) -> str | None:
    """The "few holders" screen (grad-fewholders-v1 and its two siblings): buy only when Jupiter counts at most
    `max_holders` holders at the buy. Replayed on 742 trimlite entries (10-13 to 10-20, 3% cost, +8% / -2%): the 238 with
    250 or fewer made +$43.73 with 5 big losses (2.1%), positive on 7 of 8 days and in both halves (+$19.8 / +$24.0),
    against -$90.97 and 27 (3.6%) for all 742; at a 4% cost still +$19.93. Rug tokens carry a holder spike (median 1,170
    holders at the buy against 446), the bot crowd that baits buyers before the opener dumps. 160-300 all worked; 400+
    failed in the later half. Without a count the book waits for one ("wait: "), unless `max_unknown_inflow_sol` is set
    (grad-fewwide-v1): then it buys when outside buyers have added at most that much SOL to the pool."""
    count = (snapshot or {}).get("holder_count")
    if count is None:
        if max_unknown_inflow_sol is None:
            return "wait: no Jupiter holder count yet"
        if inflow_sol is None:
            return "no holder count and no pool inflow reading"
        if inflow_sol > max_unknown_inflow_sol:
            return (f"no holder count and {inflow_sol:.1f} SOL of buyer money in the pool "
                    f"(limit {max_unknown_inflow_sol:g} without a count)")
        return None
    if count > max_holders:
        return f"{count:g} holders at the buy (limit {max_holders:g}): the rug tokens' holder spike"
    return None


def keep_full_ticks(mint: str, path: str | Path | None = None) -> None:
    """Put a mint on the pool recorder's full-keep list (its ticks are never thinned); once per mint."""
    path = Path(path or os.getenv("POOL_TICKS_FULL_KEEP_PATH", "launch_guard_full_ticks_keep.txt"))
    if mint in _FULL_KEEP_SEEN:
        return
    _FULL_KEEP_SEEN.add(mint)
    try:
        if mint not in path.read_text().split():
            with path.open("a") as handle:
                handle.write(mint + "\n")
    except FileNotFoundError:
        path.write_text(mint + "\n")
    except OSError as exc:
        LOGGER.info("full-tick keep list not updated for %s: %s", mint[:8], exc)


_FULL_KEEP_SEEN: set[str] = set()


def rugcheck_risk_reason(report: dict[str, Any] | None, block: tuple[str, ...] = RC_BLOCK_RISKS) -> str | None:
    """grad-trimrc*: skip a token whose RugCheck report lists one of `block` (by risk name, any level). No report yet is a
    'wait: ' (the lookup runs from about +10 s); still none by the last attempt is a skip: the 48 trimlite trades with no
    report rugged 6%."""
    risks = (report or {}).get("rc_risks")
    if report and report.get("rc_rugged") is True:
        return "RugCheck already marks this token rugged"
    if not report or not isinstance(risks, list) or any(
        not isinstance(risk, str) or not risk.strip() for risk in risks
    ):
        return "wait: no RugCheck report yet"
    for risk in risks:
        name = str(risk).split(":")[0]
        if name.strip().casefold() in {item.casefold() for item in block}:
            return f"RugCheck flags '{risk}' (score {report.get('rc_score')})"
    return None


def dumped_pool_reason(pool: tuple[float, float, float] | None, min_ratio: float) -> str | None:
    """Skip a token whose pool price is already far below its first price at the buy: the opener has dumped and
    Jupiter's price has not caught up (the bot buys a corpse at the stale price). `pool` is `pool_first_and_now`'s
    (first price, SOL then, price now). Seven of trimlite's 39 rugs were pulled before our fill (-$56): the recorder
    showed the pool price at 0.10-0.22 of its first price (SOL 237 -> 70-98) 0.2-4 s before the buy on five of them.
    On trimlite's 694 fills since the real-cost version, a 0.5 cut-off skips 3 trades, all rugs (-$25.98), and no winner.
    min_ratio <= 0 is off; no pool reading is no reason to skip."""
    if min_ratio <= 0 or not pool or not pool[0]:
        return None
    ratio = pool[2] / pool[0]
    if ratio < min_ratio:
        return f"pool price is {ratio:.2f}x its first price: already dumped"
    return None


def inflow_reason(inflow_sol: float | None, max_sol: float) -> str | None:
    """grad-trimquiet v4 / grad-trimboth-v1 screen: skip a token when outside buyers already added more than `max_sol`
    SOL to the pool before the buy. The rugs are a two-wallet pattern (one wallet buys the whole curve for 85 SOL, an
    'opener' buys ~150 SOL into the pool in its first second, then dumps it once outside money arrives: median 9 SOL
    in on the 72 autopsied pulls). Replayed on trimlite's 356 entries with the 1-rug skip, +10%/-2%, 3% cost: +$71.06 at
    12 SOL against +$19.69 without, both halves positive (+$59.2 / +$11.8); the 34 trades over 10 SOL had 21% big
    losses. No reading (None) is not skipped."""
    if inflow_sol is not None and inflow_sol > max_sol:
        return f"inflow: {inflow_sol:.1f} SOL of buyer money already in the pool (limit {max_sol:g})"
    return None


def holder_watch_look(mint: str, graduated_at: float, now: float, *, path: str = "launch_guard_holder_watch.jsonl",
                      min_offset: float = 45.0, tail_bytes: int = 400_000) -> dict[str, Any] | None:
    """The newest look holder_watch (its own process, its own RPC calls) took of `mint` at least `min_offset` s after
    graduation and before `now`, as {'hf_top_wallets': ...}; None when there is none. A fallback for the books' own
    holder looks, which miss ~5% of buys when the RPC answers 429. Reads only the end of the file."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - tail_bytes))
            lines = handle.read().decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return None
    best = None
    for line in lines:
        if mint not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        offset = float(row.get("offset_s") or 0)
        if row.get("mint") == mint and offset >= min_offset and graduated_at + offset <= now + 1:
            if best is None or offset > float(best.get("offset_s") or 0):
                best = row
    if best is None:
        return None
    return {"hf_top_wallets": best.get("top_wallets"), "hf_wallets_pct": best.get("wallets_pct"),
            "hf_look_source": "holder_watch", "hf_look_offset_s": best.get("offset_s")}


def newest_holder_look(holders: Any, mint: str, graduated_at: float, now: float, delay: float, *,
                       patience: float = 8.0) -> dict[str, Any] | None:
    """The holder look trimcreator's screen should use: the one taken just before the buy when it is ready; while
    it is not, None (the screen waits) for up to `patience` seconds past the buy time, then the late look (~+64 s)."""
    buy = holders.get(mint, key=mint + "@buy")
    if buy:
        return buy
    if now - graduated_at < delay + patience:
        return None
    return holders.get(mint, key=mint + "@late") or None


def pool_exit_prices(positions: dict[str, dict[str, Any]], refs: dict[str, float], *, now: float,
                     max_age: float = 4.0, price_of: Callable[..., float | None] = pool_tick_price) -> dict[str, float]:
    """grad-latepool-v1 marks each open position by the pool's own price: the entry price times how far the pool's
    SOL price has moved since the buy (`refs[mint]` = the pool price at the buy). That keeps the entry and the
    marks in the same frame whatever Jupiter's USD rate is. A position with no reference or no fresh tick is
    left out, and the caller falls back to Jupiter for it."""
    out: dict[str, float] = {}
    for mint, held in positions.items():
        ref = refs.get(mint)
        tick = price_of(mint, now=now, max_age=max_age) if ref else None
        if ref and tick and float(held.get("entry_price") or 0) > 0:
            out[mint] = float(held["entry_price"]) * tick / ref
    return out


def usd_per_sol_reference(now: float, *, max_age: float = 300.0, ticks_db: str | Path | None = None,
                          fast_db: str | Path | None = None, minutes: float = 240.0) -> float | None:
    """The median of (Jupiter's USD price / the pool's SOL price) over the tokens the pool recorder
    watched in the last `minutes`: what one SOL is worth in Jupiter's prices, whatever Jupiter uses for
    SOL (it held at 117.5 +-1 for 20 hours here). A token's two prices should differ from it only by
    noise. None when fewer than 8 tokens can be compared; cached for `max_age` seconds."""
    if _REFERENCE[1] > 0 and now - _REFERENCE[0] < max_age:
        return _REFERENCE[1]
    ratios: list[float] = []
    try:
        ticks = sqlite3.connect(f"file:{ticks_db or POOL_TICKS_DB}?mode=ro", uri=True, timeout=5)
        fast = sqlite3.connect(f"file:{fast_db or FAST_PRICES_DB}?mode=ro", uri=True, timeout=5)
        try:
            # for each token the pool recorder watched lately, one of its ticks against the nearest
            # Jupiter price (the recorder prices a token for a few minutes after it graduates)
            for mint, first, last in ticks.execute(
                    "SELECT mint, MIN(at), MAX(at) FROM pool_ticks WHERE at > ? GROUP BY mint LIMIT 300",
                    (now - minutes * 60,)):
                at = (first + last) / 2
                tick = ticks.execute(
                    "SELECT at, price_sol FROM pool_ticks WHERE mint=? AND at >= ? ORDER BY at LIMIT 1",
                    (mint, at)).fetchone()
                if not tick or not tick[1] or tick[1] <= 0:
                    continue
                row = fast.execute(
                    "SELECT price FROM jup_prices WHERE mint=? AND at BETWEEN ? AND ? "
                    "ORDER BY ABS(at - ?) LIMIT 1", (mint, tick[0] - 6, tick[0] + 6, tick[0])).fetchone()
                if row and row[0] and row[0] > 0:
                    ratios.append(float(row[0]) / float(tick[1]))
        finally:
            ticks.close()
            fast.close()
    except (OSError, sqlite3.Error):
        return _REFERENCE[1] or None
    if len(ratios) < 8:
        return _REFERENCE[1] or None            # keep the last good value: the ratio barely moves
    _REFERENCE[0], _REFERENCE[1] = now, statistics.median(ratios)
    return _REFERENCE[1]


def price_disagreement(mint: str, price: float, now: float, *, max_pct: float,
                       reference: Callable[[float], float | None] = usd_per_sol_reference,
                       db_path: str | Path | None = None, max_age: float = 15.0) -> str | None:
    """A reason to skip when Jupiter's USD price for the mint is more than `max_pct` away from the
    pool's own price (the recorder's latest reserve ratio x the reference USD per SOL), else None. Jupiter's price
    for a brand-new token can lag by seconds: 851Hy9az was bought at 0.000134 against the pool's
    0.000395, booked as +192% five seconds later and was +$19 of paper profit that never existed;
    on 302 entries the two prices agreed within 10% for 98%, and the four that were 22-50% apart in
    the other direction (a stale high price over a pool already dumping) all lost 16-28%.
    Nothing to compare (recorder down, no tick yet, no reference) is no reason to skip."""
    path = Path(db_path or POOL_TICKS_DB)
    try:
        written = max((f.stat().st_mtime for f in (path, Path(f"{path}-wal")) if f.exists()), default=0.0)
        if time.time() - written > 90.0:
            return None
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            row = connection.execute(
                "SELECT price_sol FROM pool_ticks WHERE mint=? AND at BETWEEN ? AND ? "
                "ORDER BY at DESC LIMIT 1", (mint, now - max_age, now + 1)).fetchone()
        finally:
            connection.close()
        sol = reference(now)
    except (OSError, sqlite3.Error):
        return None
    if not row or not row[0] or not sol or price <= 0:
        return None
    implied = float(row[0]) * sol
    gap = (price / implied - 1) * 100
    if abs(gap) > max_pct:
        return f"Jupiter's price is {gap:+.0f}% from the pool's own price (limit {max_pct:g}%)"
    return None


def price_near(fast_db: str | Path, mint: str, at: float, within: float = 8.0) -> float | None:
    """The recorder's Jupiter price closest to `at` (within `within` seconds), or None."""
    try:
        connection = sqlite3.connect(f"file:{fast_db}?mode=ro", uri=True, timeout=5)
        try:
            row = connection.execute(
                "SELECT price FROM jup_prices WHERE mint=? AND at BETWEEN ? AND ? ORDER BY ABS(at - ?) LIMIT 1",
                (mint, at - within, at + within, at)).fetchone()
        finally:
            connection.close()
    except (OSError, sqlite3.Error):
        return None
    return float(row[0]) if row and row[0] and row[0] > 0 else None


def pool_activity(mint: str, graduated_at: float, *, db_path: str | Path | None = None,
                  max_stale_seconds: float = 90.0) -> dict[str, float] | None:
    """Swap counts and SOL volume from the pool recorder's reserve updates: buys and sells (a reserve step of
    +/-0.05 SOL or more) between +32 s and +75 s after graduation, and the SOL traded in +20..+32 s and +32..+75 s.
    None when the recorder looks down or saw fewer than 10 updates for the token in +20..+75 s."""
    path = Path(db_path or POOL_TICKS_DB)
    try:
        written = max((f.stat().st_mtime for f in (path, Path(f"{path}-wal")) if f.exists()), default=0.0)
        if time.time() - written > max_stale_seconds:
            return None
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            ticks = connection.execute(
                "SELECT at, quote_reserve FROM pool_ticks WHERE mint=? AND at BETWEEN ? AND ? ORDER BY at",
                (mint, graduated_at + 20, graduated_at + 75)).fetchall()
        finally:
            connection.close()
    except (OSError, sqlite3.Error):
        return None
    if len(ticks) < 10:
        return None

    def window(a: float, b: float) -> tuple[int, int, float]:
        points = [t for t in ticks if graduated_at + a <= t[0] <= graduated_at + b]
        buys = sells = 0
        volume = 0.0
        for (_, q0), (_, q1) in zip(points, points[1:]):
            step = q1 - q0
            if step > 0.05:
                buys += 1
                volume += step
            elif step < -0.05:
                sells += 1
                volume -= step
        return buys, sells, volume

    _, _, early = window(20, 32)
    buys, sells, late = window(32, 75)
    growth = (ticks[-1][1] / ticks[0][1] - 1) * 100 if ticks[0][1] else 0.0
    return {"buys_32_75": float(buys), "sells_32_75": float(sells), "vol_20_32": early, "vol_32_75": late,
            "pool_growth_pct": growth}


class SnapshotWorker:
    """Takes Jupiter's token snapshot (holders, 5-minute buys, sells and traders) on a background thread, so a slow
    answer never delays a book's exits; the result is read later with get()."""

    def __init__(self, fetch: Callable[[str], dict[str, Any]] | None = None) -> None:
        import queue
        import threading

        self.results: dict[str, dict[str, Any]] = {}
        self._queue: queue.Queue[str] = queue.Queue()
        self._seen: set[str] = set()
        self._fetch = fetch or token_snapshot
        threading.Thread(target=self._run, daemon=True, name="grad-snapshot").start()

    def request(self, mint: str) -> None:
        if mint not in self._seen:
            self._seen.add(mint)
            self._queue.put(mint)

    def get(self, mint: str) -> dict[str, Any]:
        return self.results.get(mint, {})

    def _run(self) -> None:
        while True:
            mint = self._queue.get()
            self.results[mint] = self._fetch(mint) or {}
            if len(self.results) > 2000:
                for old in list(self.results)[:500]:
                    self.results.pop(old, None)
                    self._seen.discard(old)


def select_take(activity: dict[str, float] | None, snapshot: dict[str, Any] | None, *, small: float = 5.0,
                big: float = 10.0, min_pool_growth: float = 1.4, min_sells_5m: float = 50,
                flat: bool = False) -> tuple[float, bool]:
    """(take %, flagged) for grad-trimbig-v1: the big take only for a token with the high-mover signature, i.e. the pool's
    SOL up at least `min_pool_growth`% between +20 s and +75 s and at least `min_sells_5m` sells in 5 minutes (two-way
    trading). On 415 trim-approved graduations +10% for those and +5% for the rest made +$83.54 against +$57.78 at +5% for
    all, ahead in both halves, with 14 rugs against 13; +10% for everyone made 27 rugs. A token missing either number is
    not flagged. `flat` skips the signature and gives every token `big` (GRAD_TRIMBIG_FLAT=1)."""
    if flat:
        return big, False
    if not activity or not snapshot or snapshot.get("sells_5m") is None:
        return small, False
    flagged = activity.get("pool_growth_pct", -99.0) >= min_pool_growth and float(snapshot["sells_5m"]) >= min_sells_5m
    return (big if flagged else small), bool(flagged)


def load_take_map(path: str | Path) -> dict[str, float]:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return {str(k): float(v) for k, v in data.items()} if isinstance(data, dict) else {}


def save_take_map(path: str | Path, takes: dict[str, float]) -> None:
    try:
        Path(path).write_text(json.dumps(takes))
    except OSError as exc:
        LOGGER.warning("take map not saved: %s", exc)


def trim_reason(activity: dict[str, float] | None, *, max_buys: float = 21, max_sells: float = 6,
                min_volume_ratio: float = 0.75, snapshot: dict[str, Any] | None = None,
                require_snapshot: bool = False, min_buys_5m: float = 17, min_traders_5m: float = 15,
                min_sells_5m: float = 3) -> str | None:
    """grad-trim-v1's entry trims on the late window's pool activity, or None to buy. Found on 646 graduations
    (train 60% / validate 40%): skipping a token with more than 21 buys or 6 sells in +32..+75 s gained +$6.72 / +$22.32
    (2 and 5 rugs skipped); after that, skipping a token whose SOL volume per second in +32..+75 s fell under
    0.75x its +20..+32 s rate gained +$7.66 / +$8.45 (4 and 5 rugs skipped)."""
    if activity is None:
        return "no pool data to measure the late window"
    if activity["buys_32_75"] > max_buys:
        return f"busy: {activity['buys_32_75']:.0f} buys between 32 s and 75 s (limit {max_buys:g})"
    if activity["sells_32_75"] > max_sells:
        return f"busy: {activity['sells_32_75']:.0f} sells between 32 s and 75 s (limit {max_sells:g})"
    ratio = (activity["vol_32_75"] / 43.0) / (activity["vol_20_32"] / 12.0 + 0.01)
    if ratio < min_volume_ratio:
        return f"volume falling: {ratio:.2f}x its first-window rate (limit {min_volume_ratio:g}x)"
    if require_snapshot:
        # 5-minute floors from Jupiter's snapshot at about +30 s: on 516 graduations that passed the checks above,
        # skipping a token with under 17 buys, 15 traders or 3 sells took 87 tokens (6 rugs, 70 winners) and gained +$6.92
        # (-$2.58 / -$4.35 of skipped P&L in the earlier / later part); winners per day fell from 151 to 127
        if not snapshot or any(snapshot.get(k) is None for k in ("buys_5m", "traders_5m", "sells_5m")):
            return "no Jupiter 5-minute data for the token"
        if snapshot["buys_5m"] < min_buys_5m:
            return f"thin trading: {snapshot['buys_5m']:g} buys in 5 min (under {min_buys_5m:g})"
        if snapshot["traders_5m"] < min_traders_5m:
            return f"thin trading: {snapshot['traders_5m']:g} traders in 5 min (under {min_traders_5m:g})"
        if snapshot["sells_5m"] < min_sells_5m:
            return f"thin trading: {snapshot['sells_5m']:g} sells in 5 min (under {min_sells_5m:g})"
    return None


def _ratio(part: Any, whole: Any) -> float | None:
    try:
        return round(float(part) / float(whole), 3) if whole and float(whole) > 0 else None
    except (TypeError, ValueError):
        return None


def token_snapshot(mint: str, *, fetch: Callable[[str], Any] | None = None) -> dict[str, Any]:
    """What Jupiter's token API says about the token at the moment we buy: holder count, the
    top holders' share of supply (Fomo's "large holdings from insiders" warning), the dev's
    mint/migration counts, Jupiter's organic score and the last 5 minutes' traders, buys, sells
    and the organic share of buy volume. The 2026-10-08 rugs (brand clones from one operator,
    drained to the same floor) could not be told apart afterwards; this records the state
    before the pull. Empty when the API fails; never raises."""
    def default_fetch(url: str) -> Any:
        import ssl
        import urllib.request

        import certifi

        request = urllib.request.Request(url, headers={"Accept": "application/json",
                                                       "User-Agent": "launch-guard-grad"})
        with urllib.request.urlopen(request, timeout=8, context=ssl.create_default_context(
                cafile=certifi.where())) as response:
            return json.loads(response.read().decode("utf-8"))

    try:
        rows = (fetch or default_fetch)(JUPITER_TOKEN_URL + mint)
        token = next((t for t in rows or [] if isinstance(t, dict) and t.get("id") == mint), None)
    except Exception as exc:  # noqa: BLE001 - research data only; the buy stands
        LOGGER.info("grad-take: token snapshot for %s failed: %s", mint[:8], exc)
        return {}
    if token is None:
        return {}
    audit = token.get("audit") or {}
    m5 = token.get("stats5m") or {}

    def rounded(value: Any, digits: int = 1) -> Any:
        try:
            return None if value is None else round(float(value), digits)
        except (TypeError, ValueError):
            return None

    return {
        "holder_count": token.get("holderCount"),
        "top_holders_pct": rounded(audit.get("topHoldersPercentage")),
        "dev_mints": audit.get("devMints"), "dev_migrations": audit.get("devMigrations"),
        "organic_score": rounded(token.get("organicScore")),
        "organic_label": token.get("organicScoreLabel"),
        "traders_5m": m5.get("numTraders"), "buys_5m": m5.get("numBuys"),
        "sells_5m": m5.get("numSells"), "net_buyers_5m": m5.get("numNetBuyers"),
        "buy_volume_5m": rounded(m5.get("buyVolume"), 0),
        "organic_buy_share_5m": _ratio(m5.get("buyOrganicVolume"), m5.get("buyVolume")),
        "jup_liquidity_usd": rounded(token.get("liquidity"), 0),
    }


def early_fields(early: dict[str, Any] | None, now_snapshot: dict[str, Any]) -> dict[str, Any]:
    """The snapshot taken GRAD_EARLY_SNAPSHOT_SECONDS after graduation, next to the one at the buy:
    the holders and the trading then (early_*) and what changed in between."""
    if not early:
        return {}
    out: dict[str, Any] = {"early_seconds": early.get("_at_offset")}
    for key in ("holder_count", "traders_5m", "buys_5m", "sells_5m", "net_buyers_5m", "top_holders_pct"):
        out[f"early_{key}"] = early.get(key)
        before, after = early.get(key), now_snapshot.get(key)
        if isinstance(before, (int, float)) and isinstance(after, (int, float)):
            out[f"{key}_change"] = round(after - before, 1)
    return out


def record_graduate_entry(path: str | Path, detail: dict[str, Any], *, graduated_at: float,
                          fit_before: int, fast_db: str | Path = FAST_PRICES_DB,
                          now: float | None = None,
                          agent_id: str = GRAD_TAKE_AGENT_ID,
                          snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    """Append one line to the entry-context log for a grad-take buy: the profile it matched
    (creator buy and launches, graduation age, pool), how late it was bought, how many other
    fitting graduations came in the 2 minutes before (bursts lost more in the replay), and the
    price activity and moves before the buy. Reads only the indexed price table. Never raises."""
    at = time.time() if now is None else now
    mint = str(detail.get("mint"))

    def rounded(value: Any, digits: int = 1) -> Any:
        return None if value is None else round(float(value), digits)

    line = {
        "at": datetime.fromtimestamp(at).astimezone().isoformat(timespec="seconds"),
        "agent": agent_id, "mint": mint, "symbol": detail.get("symbol"),
        "decision": GRAD_TAKE_DECISION, "price": detail.get("price"),
        "entry_price": detail.get("entry_price"), "venue": "graduated", "graduated": True,
        "pool_usd": rounded(detail.get("liquidity"), 0),
        "creator_sol": rounded(detail.get("creator_sol"), 2),
        "creator_launches": detail.get("creator_launches"),
        "graduation_age_s": rounded(detail.get("graduation_age_s")),
        "seconds_after_graduation": rounded(detail.get("seconds_after_graduation")),
        "fit_graduations_prior_2min": fit_before,
        "price_updates_since_graduation": price_updates(fast_db, mint, graduated_at, at),
        "chg_60s_pct": rounded(change_over_last_minute(fast_db, mint, at)),
        "vol_30s_pct": rounded(recent_volatility(fast_db, mint, at)),
        "pool_inflow_sol": rounded(pool_inflow_sol(mint, graduated_at, at)),
        **(snapshot or {}),
    }
    try:
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line) + "\n")
    except OSError as exc:
        LOGGER.warning("grad-take: entry context not written: %s", exc)
    return line


def _dexscreener_pool(mint: str) -> dict[str, Any] | None:
    from .market import DexScreenerOracle

    try:
        quote = asyncio.run(DexScreenerOracle().quote_many([mint], chain="solana")).get(mint)
    except Exception as exc:  # noqa: BLE001 - an outage just means "unknown, wait"
        LOGGER.info("grad-take: pool lookup for %s failed: %s", mint[:8], exc)
        return None
    if quote is None:
        return None
    return {"liquidity_usd": quote.liquidity_usd, "symbol": getattr(quote, "symbol", None),
            "pair_address": getattr(quote, "pair_address", None),
            "pair_created_at_ms": quote.pair_created_at_ms}


def main(argv: Sequence[str] | None = None) -> None:
    from .eval_cli import _load_dotenv

    _load_dotenv()
    parser = argparse.ArgumentParser(
        prog="launch-guard-grad-take",
        description="grad-take-v1: paper-only buy of high-start tokens just after graduation "
        "with a +5%% take and -5%% stop (never trades real money)")
    parser.add_argument("--variant", choices=sorted(VARIANTS), default="take",
                        help="take: grad-take-v1; solo: grad-solo-v1 (skips bursts); "
                        "shadow: grad-shadow-v1 (no cash or slot limit, for time-of-day study); "
                        "filter: grad-filter-v1 (the shadow's rules, skipping tokens with few pool updates before the buy)")
    parser.add_argument("--challenger", action="store_true", help="run the paired pool-confirmation strategy")
    parser.add_argument("--book", default=None)
    parser.add_argument("--interval", type=float, default=_env_float("GRAD_TAKE_INTERVAL_SECONDS", 5.0))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    agent_id, book_class, book_env, default_book = VARIANTS[args.variant]
    if args.challenger and args.variant not in POOL_WINDOWS:
        parser.error("--challenger requires an active graduation variant")
    ledger_path = args.book or os.getenv(book_env, default_book)
    book = book_class(challenger_path(ledger_path) if args.challenger else ledger_path)
    report_id = agent_id + "-challenger" if args.challenger else agent_id
    book.initialize(SHADOW_CASH_USD if args.variant in UNLIMITED_VARIANTS else 40)
    if args.status:
        payload = book.load() or {}
        print(json.dumps({**book.performance(agent_id), "open": payload.get("agents", {}).get(
            agent_id, {}).get("positions", {})}, indent=2))
        return
    max_prior_fits = (int(_env_float("GRAD_SOLO_MAX_PRIOR_FITS", 0))
                      if args.variant == "solo" else None)
    # grad-combo-v1 stacks every grad filter: the late buy with its health screen, the pool-updates rule
    # (counted over the same 12 s as at the normal entry time) and the two-peak exit
    min_pool_ticks = (int(_env_float("GRAD_FILTER_MIN_POOL_TICKS", 10)) if args.variant == "filter"
                      else (int(_env_float("GRAD_COMBO_MIN_POOL_TICKS", 0)) or None) if args.variant == "combo"
                      else None)
    max_pool_ticks = (int(_env_float("GRAD_COMBO_MAX_POOL_TICKS", 60)) or None) if args.variant == "combo" else None
    late_entry = args.variant in ("late", "combo", "trim", "trimlite", "trimbig", "runner", "latepool", "trimcreator", "trimlow", "trimdump", "trimbigwallet", "trimquiet", "trimboth", "trimbigpool", "trimorig", "trim6", "trimlite10") or args.variant in FEW_VARIANTS + RC_VARIANTS
    log_waits = _env_float("GRAD_LOG_WAITS", 0.0) > 0
    tag = {"solo": "GRAD-SOLO", "shadow": "GRAD-SHADOW", "filter": "GRAD-FILTER",
           "late": "GRAD-LATE", "combo": "GRAD-COMBO", "trim": "GRAD-TRIM",
           "trimlite": "GRAD-TRIMLITE", "trimbig": "GRAD-TRIMBIG", "runner": "GRAD-RUNNER", "latepool": "GRAD-LATEPOOL", "trimcreator": "GRAD-TRIMCREATOR",
           "trimlow": "GRAD-TRIMLOW", "trimdump": "GRAD-TRIMDUMP", "trimbigwallet": "GRAD-TRIMBIGWALLET", "trimquiet": "GRAD-TRIMQUIET",
           "trimboth": "GRAD-TRIMBOTH", "trimbigpool": "GRAD-TRIMBIGPOOL", "trimorig": "GRAD-TRIMORIG", "trim6": "GRAD-TRIM6",
           "trimwallet": "GRAD-TRIMWALLET", "trimwallet45": "GRAD-TRIMWALLET45", "trimlite10": "GRAD-TRIMLITE10", "trimrc": "GRAD-TRIMRC", "trimrc10": "GRAD-TRIMRC10", "trimrcwide": "GRAD-TRIMRCWIDE", "fewholders": "GRAD-FEWHOLDERS", "fewlist": "GRAD-FEWLIST",
           "fewwide": "GRAD-FEWWIDE"}.get(args.variant, "GRAD-TAKE")
    policy = variant_exit_policy(args.variant, grad_runner_policy() if args.variant == "runner" else grad_take_policy())
    pool_exit = args.variant == "latepool"
    pool_reference = _env_float("GRAD_LATE_POOL_REFERENCE", 1.0) > 0    # +30 s screen from the pool feed first
    ref_path = "launch_guard_grad_latepool_refs.json"
    pool_refs = load_take_map(ref_path) if pool_exit else {}
    last_jupiter_call = 0.0
    jupiter_gap = _env_float("GRAD_LATEPOOL_JUPITER_GAP_SECONDS", 4.0)
    if pool_exit:
        args.interval = _env_float("GRAD_LATEPOOL_INTERVAL_SECONDS", 1.0)
    take_map_path = ("launch_guard_grad_trimlow_takes.json" if args.variant == "trimlow"
                     else "launch_guard_grad_trimbigwallet_takes.json" if args.variant == "trimbigwallet"
                     else f"launch_guard_grad_{args.variant}_takes.json" if args.variant in WALLET_VARIANTS
                     else "launch_guard_grad_trimbig_takes.json")
    if args.challenger:
        take_map_path = str(challenger_path(take_map_path))
    take_map = load_take_map(take_map_path) if args.variant in ("trimbig", "trimlow", "trimbigwallet") + WALLET_VARIANTS else {}
    wallet_plans: dict[str, tuple[float, str, str]] = {}

    def trimwallet_gate(mint: str, graduated_at: float) -> str | None:
        """None to buy (the plan is kept in wallet_plans), a 'wait: ' reason while data is missing, else a skip reason."""
        now_ = time.time()
        look = holder_watch_look(mint, graduated_at, now_, min_offset=25.0)
        if not look:
            return "wait: no holder look yet"
        pool = pool_first_and_now(mint, graduated_at, now_)
        if not pool:
            return "wait: no pool prices yet"
        first_price, first_sol, now_price = pool
        if first_sol > _env_float("GRAD_TRIMWALLET_MAX_POOL_SOL", 400.0):
            return f"big pool ({first_sol:.0f} SOL at the start)"
        times, gains = wallet_pull_gains()
        take, wallet, why = wallet_exit_plan(
            look.get("hf_top_wallets"), times, gains, now_, first_price, now_price,
            fraction=_env_float("GRAD_TRIMWALLET_EXIT_FRACTION", 0.8),
            min_prior=int(_env_float("GRAD_TRIMWALLET_MIN_PRIOR_PULLS", 3)),
            min_room=_env_float("GRAD_TRIMWALLET_MIN_ROOM_PCT", 3.5), exempt=big_take_wallets())
        if wallet:              # a listed rug wallet holds 10%+: keep this token's full tick record (pool_ticks)
            keep_full_ticks(mint)
        if take is None:
            return why
        wallet_plans[mint] = (take, wallet or "", why)
        return None
    big_take = _env_float("GRAD_TRIMBIG_TAKE_PCT", 10.0)
    low_take = _env_float("GRAD_TRIMLOW_TAKE_PCT", 3.0)
    policies: dict[float, ShadowRecoveryPolicy] = {}

    def policy_for_mint(mint: str) -> ShadowRecoveryPolicy:
        take = take_map.get(mint, policy.early_take_pct)
        if take not in policies:
            policies[take] = dataclasses.replace(policy, early_take_pct=take)
        return policies[take]

    two_peak = None
    if two_peak_enabled(args.variant):
        two_peak = TwoPeak(take=policy.early_take_pct, band=_env_float("GRAD_FILTER_BAND_PCT", 5.5),
                           target=_env_float("GRAD_FILTER_TARGET_PCT", 8.0),
                           keep=_env_float("GRAD_FILTER_KEEP_PEAK", 0.8))
        if not two_peak.take <= two_peak.band < two_peak.target or not 0 < two_peak.keep < 1:
            raise ValueError("GRAD_FILTER band/target must satisfy take <= band < target and keep be in (0, 1)")
        policy = dataclasses.replace(policy, early_take_pct=two_peak.target)
    order_usd = _env_float(f"GRAD_{args.variant.upper()}_ORDER_USD", 0.0) or _env_float("GRAD_TAKE_ORDER_USD", 10.0)   # per-book size: grad-trim6-v1
    max_open = (int(_env_float("GRAD_SHADOW_MAX_OPEN_POSITIONS", SHADOW_MAX_OPEN)) if args.variant in UNLIMITED_VARIANTS
                else int(_env_float("GRAD_TAKE_MAX_OPEN_POSITIONS", 4)))
    # per-book overrides, used by grad-trimorig-v1 (trimlite as first built: 1.2% cost, no glitch guard)
    cost_pct = _env_float(f"GRAD_{args.variant.upper()}_COST_PCT", 0.0) or _env_float("GRAD_TAKE_COST_PCT", 1.2)
    glitch_guard = _env_float(f"GRAD_{args.variant.upper()}_GLITCH_GUARD", _env_float("GRAD_GLITCH_GUARD", 1.0)) > 0
    glitch_skips: dict[str, int] = {}
    delay = _env_float("GRAD_TAKE_ENTRY_DELAY_SECONDS", 30.0)
    window = _env_float("GRAD_TAKE_ENTRY_WINDOW_SECONDS", 90.0)
    normal_delay = delay
    if late_entry:
        delay = _env_float("GRAD_LATE_ENTRY_DELAY_SECONDS", 90.0)
        window = _env_float("GRAD_LATE_ENTRY_WINDOW_SECONDS", 60.0)
    if args.variant in WALLET_VARIANTS:  # buys at +40 s (trimwallet45: +45 s), after the +30 s holder look
        delay = _env_float(f"GRAD_{args.variant.upper()}_ENTRY_DELAY_SECONDS", 45.0 if args.variant == "trimwallet45" else 40.0)
        window = _env_float(f"GRAD_{args.variant.upper()}_ENTRY_WINDOW_SECONDS", 15.0)
    min_liquidity = _env_float("GRAD_TAKE_MIN_LIQUIDITY_USD", 20000.0)
    # trimdump v6 skips pools over GRAD_TRIMDUMP_MAX_POOL_USD, and so do the books built on its rules (trimquiet v5,
    # trimboth v2) so their comparisons with it differ only by their own screen; grad-trimbigpool-v1 trades only those
    max_liquidity = ((_env_float("GRAD_TRIMDUMP_MAX_POOL_USD", 100000.0) or None)
                     if args.variant in ("trimdump", "trimquiet", "trimboth", "trim6") else None)
    if args.variant == "trimbigpool":
        min_liquidity = _env_float("GRAD_TRIMBIGPOOL_MIN_POOL_USD", 100000.0)
    pool_lookup = _dexscreener_pool
    if args.variant in WALLET_VARIANTS:  # DexScreener often has no pool size yet at +40 s: fall back to the recorder's SOL
        def pool_lookup(m: str) -> dict[str, Any] | None:
            listed = _dexscreener_pool(m)
            if listed and (listed.get("liquidity_usd") or 0) > 0:
                return listed
            fallback = pool_recorder_liquidity(m, time.time(), default_sol_usd=_env_float("GRAD_SOL_USD_FALLBACK", 100.0))
            if fallback is None:
                LOGGER.info("%s: no pool size for %s from DexScreener or the pool recorder", tag, m[:8])
            return fallback or listed
    max_grad_age = _env_float("GRAD_TAKE_MAX_GRADUATION_AGE_SECONDS", 60.0)
    min_creator_sol = _env_float("GRAD_TAKE_MIN_CREATOR_BUY_SOL", 10.0)
    if args.variant == "trimrcwide":  # needs POOL_TICKS_MIN_CREATOR_SOL at or under this, or the recorder has no activity
        min_liquidity = _env_float("GRAD_TRIMRCWIDE_MIN_POOL_USD", 12000.0)
        min_creator_sol = _env_float("GRAD_TRIMRCWIDE_MIN_CREATOR_BUY_SOL", 3.0)
    # pool floor in SOL, so SOL's price does not move it (sol_pool_floor_usd): GRAD_<VARIANT>_MIN_POOL_SOL, else
    # GRAD_TAKE_MIN_POOL_SOL; 0 = the dollar floor above
    min_pool_sol = 0.0 if args.variant == "trimbigpool" else _env_float(
        f"GRAD_{args.variant.upper()}_MIN_POOL_SOL", _env_float("GRAD_TAKE_MIN_POOL_SOL", 0.0))
    if min_pool_sol > 0:
        LOGGER.warning("%s: pool floor %g SOL (2 x SOL x price; the $%g floor applies only while SOL's price is unknown)",
                       tag, min_pool_sol, min_liquidity)
    max_launches = int(_env_float("GRAD_TAKE_MAX_CREATOR_LAUNCHES", 1))
    grad_path = os.getenv("GRADUATIONS_PATH", DEFAULT_GRADUATIONS_PATH)
    index = CreateIndex(days=_env_float("GRAD_TAKE_CREATOR_DAYS", 3.0))
    max_price_gap = _env_float("GRAD_PRICE_CHECK_PCT", 20.0)
    price_check = ((lambda mint, price, now: price_disagreement(mint, price, now, max_pct=max_price_gap))
                   if max_price_gap > 0 else None)
    skip_log = FloorSkipLog(report_id)
    LOGGER.warning(
        "%s (paper only): buy %gs after graduation tokens graduating within %gs of "
        "creation whose creator bought >=%g SOL (and launched <=%d tokens in %g days), pool >= $%g, "
        "$%g a trade, %d open max, take +%g%% stop -%g%% hold %gs, cost %.1f%% + impact%s",
        agent_id, delay, max_grad_age, min_creator_sol, max_launches, index.days, min_liquidity, order_usd,
        max_open, policy.early_take_pct, policy.stop_loss_pct, policy.max_hold_seconds, cost_pct,
        "" if max_prior_fits is None else
        f"; skip when more than {max_prior_fits} other fitting graduation(s) came in the previous "
        f"{BURST_WINDOW_SECONDS:g} s")
    if two_peak is not None:
        LOGGER.warning("two-peak exit: sell at +%g..%g%%; past %g%% hold for +%g%% with a floor at %.0f%% of the peak",
                       two_peak.take, two_peak.band, two_peak.band, two_peak.target, two_peak.keep * 100)
    LOGGER.warning("grad-take: loaded %d creates", index.refresh())
    decided: set[str] = set()
    early_snaps: dict[str, dict[str, Any]] = {}
    early_after = _env_float("GRAD_EARLY_SNAPSHOT_SECONDS", 10.0)
    # who holds the supply, pool left out (needs a private Solana RPC: the public one answers 429 to
    # getTokenLargestAccounts); off unless GRAD_HOLDER_FORENSICS=1
    rugcheck = None
    if _env_float("GRAD_RUGCHECK", 1.0) > 0:
        from .rugcheck_log import RugCheckWorker

        rugcheck = RugCheckWorker()
    holders = None
    if _env_float("GRAD_HOLDER_FORENSICS", 0.0) > 0:
        from .holder_forensics import HolderWorker

        holders = HolderWorker()
    fits = FitGraduations()
    buy_snaps: dict[str, dict[str, Any]] = {}
    snap_worker = SnapshotWorker() if args.variant in ("trim", "trimbig") else None

    def snapshot_at_buy(mint: str) -> dict[str, Any]:
        """One Jupiter look per token at the buy, kept for the entry log (empty answers are retried)."""
        if mint not in buy_snaps:
            snap = token_snapshot(mint)
            if not snap:
                return {}
            buy_snaps[mint] = snap
        return buy_snaps[mint]

    snap_tries: dict[str, float] = {}

    def rc_gate(mint: str, graduated_at: float, report: dict[str, Any]) -> str | None:
        """grad-trimrc*: trimlite's screens, then skip a token RugCheck flags "High market cap per holder"."""
        reason = trim_reason(
            pool_activity(mint, graduated_at), max_buys=_env_float("GRAD_TRIM_MAX_BUYS", 21),
            max_sells=_env_float("GRAD_TRIM_MAX_SELLS", 6),
            min_volume_ratio=_env_float("GRAD_TRIM_MIN_VOLUME_RATIO", 0.75), snapshot=None, require_snapshot=False)
        if reason:
            return reason
        if rugcheck is None:
            return "RugCheck lookups are off (GRAD_RUGCHECK=0)"
        rugcheck.request(mint)
        return rugcheck_risk_reason(report)

    def few_gate(mint: str, graduated_at: float) -> str | None:
        """grad-few* books: trimlite's screens, then (fewlist) trim6's rug-rate wallet list, then the holder count."""
        now_ = time.time()
        reason = trim_reason(
            pool_activity(mint, graduated_at), max_buys=_env_float("GRAD_TRIM_MAX_BUYS", 21),
            max_sells=_env_float("GRAD_TRIM_MAX_SELLS", 6),
            min_volume_ratio=_env_float("GRAD_TRIM_MIN_VOLUME_RATIO", 0.75), snapshot=None, require_snapshot=False)
        if reason:
            return reason
        if args.variant == "fewlist":
            reason = repeat_rugger_reason(
                (newest_holder_look(holders, mint, graduated_at, now_, delay) if holders is not None else None)
                or holder_watch_look(mint, graduated_at, now_),
                rug_rate_wallets(_env_float("GRAD_FEWLIST_MIN_RUG_RATE", 0.02)) - big_take_wallets(),
                min_hold_pct=_env_float("GRAD_TRIMDUMP_MIN_HOLD_PCT", 10.0), waited_out=now_ - graduated_at >= delay + 8.0)
            if reason:
                return reason
        snap = buy_snaps.get(mint)
        if snap is None and now_ - snap_tries.get(mint, 0.0) >= 3.0:    # Jupiter answers 429 when asked too often
            snap_tries[mint] = now_
            snap = snapshot_at_buy(mint) or None
        wide = args.variant == "fewwide" and (snap or {}).get("holder_count") is None
        return holder_count_reason(
            snap, _env_float("GRAD_FEW_MAX_HOLDERS", 250.0),
            inflow_sol=pool_inflow_sol(mint, graduated_at, now_) if wide else None,
            max_unknown_inflow_sol=_env_float("GRAD_FEWWIDE_MAX_UNKNOWN_INFLOW_SOL", 7.0) if wide else None)

    while True:
        try:
            now = time.time()
            index.refresh(now)
            positions_now = (book.load() or {}).get("agents", {}).get(agent_id, {}).get("positions", {})
            held = list(positions_now)
            due = [(at, m) for at, m in read_graduations(grad_path, now, delay + window)
                   if m not in decided and now - at >= delay]
            wanted = held + [m for _, m in due]
            exit_prices: dict[str, float] = {}
            if pool_exit and held:
                exit_prices = pool_exit_prices(positions_now, pool_refs, now=now)
                wanted = [m for m in wanted if m not in exit_prices]     # Jupiter only for what the pool feed lacks
            if pool_exit and now - last_jupiter_call < jupiter_gap:
                prices = {}          # the 1 s loop must not hit Jupiter every second (429s): at most one call per gap
            else:
                prices = jupiter_prices(wanted) if wanted else {}
                if wanted:
                    last_jupiter_call = now
            exit_prices = {**prices, **exit_prices} if pool_exit else prices
            if glitch_guard and held:
                exit_prices, ignored = drop_price_glitches(
                    exit_prices, positions_now, now=now,
                    pool_move_of=lambda m, opened: pool_move_since(m, opened, now, max_age=15.0),
                    skips=glitch_skips, drop_pct=_env_float("GRAD_GLITCH_DROP_PCT", 15.0),
                    agree_pct=_env_float("GRAD_GLITCH_POOL_AGREE_PCT", 7.5),
                    max_skips=int(_env_float("GRAD_GLITCH_MAX_SKIPS", 1)))
                for m in ignored:
                    LOGGER.info("%s ignored a price reading for %s that the pool does not confirm (skip %d)", tag, m[:8],
                                glitch_skips.get(m, 0))
            for review in close_due_positions(book, exit_prices, policy, order_usd=order_usd,
                                              cost_pct=cost_pct, now=now, agent_id=agent_id,
                                              two_peak=two_peak,
                                              policy_for=policy_for_mint if args.variant in ("trimbig", "trimlow", "trimbigwallet") + WALLET_VARIANTS else None):
                record_exit(exit_context_path(), report_id, review)
                LOGGER.info("%s SELL %s %s %s", tag, review["mint"][:8], review["state"],
                            review["reasons"][-1])
            if snap_worker is not None:
                # Jupiter's 5-minute figures at about +30 s, the moment the trim floors were measured at
                for at_, mint_ in read_graduations(grad_path, now, delay + window):
                    if now - at_ >= 30:
                        snap_worker.request(mint_)
            # an early look (holders and trading) at about +10 s on the graduations that fit the profile,
            # so each entry can log how they moved between then and the buy
            if holders is not None and late_entry:
                # a second look at the holders about 12 s before the buy, so the log shows who held then
                for at_, mint_ in read_graduations(grad_path, now, delay + 5):
                    if delay - 12 <= now - at_ and entry_block_reason(
                            index.info(mint_), at_, max_graduation_age_s=max_grad_age, min_creator_sol=min_creator_sol,
                            max_creator_launches=max_launches) is None:
                        holders.request(mint_, (index.info(mint_) or {}).get("creator"), key=mint_ + "@late")
                        if args.variant in ("trimcreator", "trimdump", "trimquiet", "trimboth", "trimbigpool", "trim6",
                                            "fewlist") and now - at_ >= delay - 3:
                            # trimcreator's screen also looks again just before the buy (a creator can sell in
                            # the ~10 s between the late look and the buy)
                            holders.request(mint_, (index.info(mint_) or {}).get("creator"), key=mint_ + "@buy")
            for at, mint in read_graduations(grad_path, now, delay):
                if (mint in early_snaps or not early_after <= now - at < delay
                        or entry_block_reason(index.info(mint), at, max_graduation_age_s=max_grad_age,
                                              min_creator_sol=min_creator_sol,
                                              max_creator_launches=max_launches) is not None):
                    continue
                if rugcheck is not None:
                    rugcheck.request(mint)
                if holders is not None:
                    holders.request(mint, (index.info(mint) or {}).get("creator"))
                snap = token_snapshot(mint)
                if snap:
                    snap["_at_offset"] = round(now - at, 1)
                    early_snaps[mint] = snap
            if len(early_snaps) > 2000:
                early_snaps = dict(list(early_snaps.items())[-500:])
            for at, mint in due:
                if entry_block_reason(index.info(mint), at, max_graduation_age_s=max_grad_age,
                                      min_creator_sol=min_creator_sol,
                                      max_creator_launches=max_launches) is None:
                    fits.add(mint, at)
                final = now - at >= delay + window - args.interval
                if args.challenger:
                    seconds = POOL_WINDOWS[args.variant][0]
                    move = pool_move_since(mint, now - seconds, now, within=2, max_age=3)
                    rejection = pool_rejection(args.variant, move)
                    if rejection:
                        if final or move is not None:
                            decided.add(mint)
                            LOGGER.info("%s challenger skipped %s: %s", tag, mint[:8], rejection)
                        continue
                # Freeze the worker result before the paper fill, including misses.
                report = dict(rugcheck.get(mint)) if rugcheck is not None else {}
                prediction = pretrade_risk(report, time.time())
                outcome, detail = try_entry(
                    book, mint, at, index=index, prices=prices, liquidity_of=pool_lookup,
                    skip_log=skip_log if args.variant != "trimbigpool" else None, now=now, order_usd=order_usd,
                    max_open=max_open, max_liquidity_usd=max_liquidity,
                    min_liquidity_usd=sol_pool_floor_usd(min_pool_sol, min_liquidity, now),
                    max_graduation_age_s=max_grad_age,
                    min_creator_sol=min_creator_sol, max_creator_launches=max_launches, final=final,
                    agent_id=agent_id, prior_fits=fits.prior(mint, at), max_prior_fits=max_prior_fits,
                    min_pool_ticks=min_pool_ticks, max_pool_ticks=max_pool_ticks,
                    entry_gate=((lambda m, at=at: trim_reason(
                        pool_activity(m, at), max_buys=_env_float("GRAD_TRIM_MAX_BUYS", 21),
                        max_sells=_env_float("GRAD_TRIM_MAX_SELLS", 6),
                        min_volume_ratio=_env_float("GRAD_TRIM_MIN_VOLUME_RATIO", 0.75),
                        snapshot=snap_worker.get(m) if snap_worker is not None else None,
                        require_snapshot=args.variant == "trim",
                        min_buys_5m=_env_float("GRAD_TRIM_MIN_BUYS_5M", 17),
                        min_traders_5m=_env_float("GRAD_TRIM_MIN_TRADERS_5M", 15),
                        min_sells_5m=_env_float("GRAD_TRIM_MIN_SELLS_5M", 3)))
                                 if args.variant in ("trim", "trimlite", "trimbig", "trimlow", "trimbigwallet", "trimorig", "trimlite10") else
                                 (lambda m, at=at: (trim_reason(
                                     pool_activity(m, at), max_buys=_env_float("GRAD_TRIM_MAX_BUYS", 21),
                                     max_sells=_env_float("GRAD_TRIM_MAX_SELLS", 6),
                                     min_volume_ratio=_env_float("GRAD_TRIM_MIN_VOLUME_RATIO", 0.75),
                                     snapshot=None, require_snapshot=False,
                                     min_buys_5m=_env_float("GRAD_TRIM_MIN_BUYS_5M", 17),
                                     min_traders_5m=_env_float("GRAD_TRIM_MIN_TRADERS_5M", 15),
                                     min_sells_5m=_env_float("GRAD_TRIM_MIN_SELLS_5M", 3))
                                     or creator_stack_reason(
                                         newest_holder_look(holders, m, at, time.time(), delay) if holders is not None
                                         else None, _env_float("GRAD_CREATOR_MIN_STACK_PCT", 80.0))))
                                  if args.variant == "trimcreator" else
                                  (lambda m, at=at: (trim_reason(
                                      pool_activity(m, at), max_buys=_env_float("GRAD_TRIM_MAX_BUYS", 21),
                                      max_sells=_env_float("GRAD_TRIM_MAX_SELLS", 6),
                                      min_volume_ratio=_env_float("GRAD_TRIM_MIN_VOLUME_RATIO", 0.75),
                                      snapshot=None, require_snapshot=False,
                                      min_buys_5m=_env_float("GRAD_TRIM_MIN_BUYS_5M", 17),
                                      min_traders_5m=_env_float("GRAD_TRIM_MIN_TRADERS_5M", 15),
                                      min_sells_5m=_env_float("GRAD_TRIM_MIN_SELLS_5M", 3))
                                      or repeat_rugger_reason(
                                          (newest_holder_look(holders, m, at, time.time(), delay) if holders is not None
                                           else None) or holder_watch_look(m, at, time.time()),
                                          (rug_rate_wallets(_env_float("GRAD_TRIMDUMP_MIN_RUG_RATE", 0.0))
                                           if _env_float("GRAD_TRIMDUMP_MIN_RUG_RATE", 0.0) > 0 else
                                           repeat_rug_wallets(min_rugs=int(_env_float("GRAD_TRIMDUMP_MIN_RUGS", 3))))
                                          - big_take_wallets(),
                                          min_hold_pct=_env_float("GRAD_TRIMDUMP_MIN_HOLD_PCT", 10.0),
                                          waited_out=time.time() - at >= delay + 8.0)
                                      or (crowd_reason(early_snaps.get(m), _env_float("GRAD_TRIMQUIET_MAX_EARLY_BUYS", 24.0),
                                                       _env_float("GRAD_TRIMQUIET_MAX_LOOK_SECONDS", 20.0))
                                          if args.variant == "trimboth" else None)
                                      or (inflow_reason(pool_inflow_sol(m, at, time.time()),
                                                        _env_float("GRAD_MAX_POOL_INFLOW_SOL", 12.0))
                                          if args.variant in ("trimquiet", "trimboth") else None)
                                      or dumped_pool_reason(pool_first_and_now(m, at, time.time()),
                                                            _env_float(f"GRAD_{args.variant.upper()}_MIN_POOL_RATIO", 0.0))))
                                  if args.variant in ("trimdump", "trimquiet", "trimboth", "trimbigpool", "trim6") else
                                  (lambda m, at=at: trimwallet_gate(m, at)) if args.variant in WALLET_VARIANTS else
                                  (lambda m, at=at: few_gate(m, at)) if args.variant in FEW_VARIANTS else
                                  (lambda m, at=at, rc=report: rc_gate(m, at, rc)) if args.variant in RC_VARIANTS else None),
                    require_pool_data=args.variant == "combo",
                    window_label=("between 20 s and 32 s after graduation" if args.variant == "combo"
                                  else "in the 12 s before the buy"),
                    pool_ticks_of=((lambda m, _now, at=at: pool_tick_count(m, at + normal_delay + 2))
                                   if args.variant == "combo" else pool_tick_count),
                    price_check=price_check, slow_only=args.variant == "runner",
                    move_since_ref_of=((lambda m, at=at: pool_move_since(m, at + normal_delay, time.time()))
                                       if late_entry and pool_reference else None),
                    ref_price_of=((lambda m, at=at: price_near(FAST_PRICES_DB, m, at + normal_delay))
                                  if late_entry else None),
                    max_drop_since_ref_pct=_env_float("GRAD_LATE_MAX_DROP_PCT", 3.0))
                if outcome == "wait":
                    if log_waits:
                        LOGGER.info("%s waiting on %s %.0fs after graduation: %s", tag, mint[:8], now - at,
                                    (detail or {}).get("reason"))
                    continue
                decided.add(mint)
                if outcome != "bought":
                    wallet_plans.pop(mint, None)
                if outcome == "bought":
                    LOGGER.info("%s BUY %s %.0fs after graduation: creator %.1f SOL, pool $%.0f, "
                                "price %.3g, entry %.3g", tag, mint[:8], detail["seconds_after_graduation"],
                                detail["creator_sol"] or 0, detail["liquidity"], detail["price"],
                                detail["entry_price"])
                    now_snap = snapshot_at_buy(mint)
                    if pool_exit:
                        ref_price = pool_tick_price(mint, now=now, max_age=10.0)
                        if ref_price:
                            pool_refs[mint] = ref_price
                            save_take_map(ref_path, pool_refs)
                        LOGGER.info("%s pool reference for %s: %s", tag, mint[:8],
                                    "none (Jupiter marks it)" if not ref_price else f"{ref_price:.6g} SOL")
                    if args.variant == "trimbig":
                        take, flagged = select_take(
                            pool_activity(mint, at), snap_worker.get(mint) if snap_worker is not None else None,
                            small=policy.early_take_pct, big=big_take,
                            min_pool_growth=_env_float("GRAD_TRIMBIG_MIN_POOL_GROWTH", 1.4),
                            min_sells_5m=_env_float("GRAD_TRIMBIG_MIN_SELLS_5M", 50),
                            flat=_env_float("GRAD_TRIMBIG_FLAT", 0) > 0)
                        take_map[mint] = take
                        save_take_map(take_map_path, take_map)
                        now_snap = {**now_snap, "take_pct": take, "high_mover_flag": flagged}
                        LOGGER.info("%s take for %s: +%g%% (%s)", tag, mint[:8], take,
                                    "high-mover signature" if flagged else "normal")
                    if args.variant == "trimlow":
                        # trimlite's exact entry; only the take changes, and only when a wallet with 3+ earlier
                        # autopsy rugs holds 10%+ of the supply at the late holder look
                        take, listed_hit = listed_wallet_take(
                            holders.get(mint, key=mint + "@late") if holders is not None else None,
                            repeat_rug_wallets(min_rugs=int(_env_float("GRAD_TRIMLOW_MIN_RUGS", 3))) - big_take_wallets(),
                            small=policy.early_take_pct, low=low_take,
                            min_hold_pct=_env_float("GRAD_TRIMLOW_MIN_HOLD_PCT", 10.0))
                        take_map[mint] = take
                        save_take_map(take_map_path, take_map)
                        now_snap = {**now_snap, "take_pct": take, "listed_wallet": listed_hit}
                        LOGGER.info("%s take for %s: +%g%% (%s)", tag, mint[:8], take,
                                    "a repeat-rug wallet holds it: " + listed_hit if listed_hit else "normal")
                    if args.variant in WALLET_VARIANTS and mint in wallet_plans:
                        take, wallet, why = wallet_plans.pop(mint)
                        take_map[mint] = round(take, 2)
                        held_now = set((book.load() or {}).get("agents", {}).get(agent_id, {}).get("positions", {}))
                        for old in [m for m in take_map if m not in held_now and m != mint]:
                            del take_map[old]           # only open positions need a take
                        save_take_map(take_map_path, take_map)
                        now_snap = {**now_snap, "take_pct": round(take, 2), "rug_wallet": wallet}
                        LOGGER.info("%s take for %s: %s", tag, mint[:8], why)
                    if args.variant == "trimbigwallet":
                        # trimlite's exact entry; a +15% take when a big-take wallet holds 3%+ at the holder look
                        look = ((holders.get(mint, key=mint + "@late") if holders is not None else None)
                                or holder_watch_look(mint, at, now))
                        take, big_hit = listed_wallet_take(
                            look, big_take_wallets(), small=policy.early_take_pct,
                            low=_env_float("GRAD_BIG_TAKE_PCT", 15.0),
                            min_hold_pct=_env_float("GRAD_BIG_TAKE_MIN_HOLD_PCT", 3.0))
                        take_map[mint] = take
                        save_take_map(take_map_path, take_map)
                        now_snap = {**now_snap, "take_pct": take, "big_take_wallet": big_hit}
                        LOGGER.info("%s take for %s: +%g%% (%s)", tag, mint[:8], take,
                                    "big-take wallet holds it: " + big_hit if big_hit
                                    else "normal" if look else "normal (no holder look)")
                    record_graduate_entry(context_path(), detail, graduated_at=at,
                                          fit_before=fits.prior(mint, at), now=now, agent_id=report_id,
                                          snapshot={**now_snap, **entry_runup_fields(mint, at, now),
                                                    **early_fields(early_snaps.get(mint), now_snap),
                                                    **(holder_log_fields(
                                                        holders.get(mint), holders.get(mint, key=mint + "@late"),
                                                        load_known_dumpers()) if holders is not None else {}),
                                                    **({"hf_buy_wallets_pct": (holders.get(mint, key=mint + "@buy") or {}).get(
                                                        "hf_wallets_pct")} if args.variant == "trimcreator"
                                                       and holders is not None else {}),
                                                    **report, "pretrade_risk": prediction,
                                                    "opened_at": detail.get("opened_at")})
                elif not detail.get("quiet"):
                    LOGGER.info("%s skipped %s: %s", tag, mint[:8], detail["reason"])
            fits.prune(now)
            if len(buy_snaps) > 2000:
                buy_snaps.clear()
            if len(decided) > 5000:
                decided = {m for _, m in read_graduations(grad_path, now, 600)} & decided
        except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
            LOGGER.warning("grad-take cycle skipped: %s", exc)
        if args.once:
            return
        time.sleep(max(args.interval, 1.0 if pool_exit else 3.0))


if __name__ == "__main__":
    main()
