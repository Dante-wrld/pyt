"""young-trail-v1 (ratchet exit) and young-dip-v1 (ratchet + dip entry)."""
from __future__ import annotations

import asyncio
import json
import time

import pytest
from solana_launch_guard.hunter_shadow_strategy import ShadowRecoveryPolicy, assess_exit
from solana_launch_guard.wide_fresh_shadow import wide_fresh_cycle
from solana_launch_guard.young_big_shadow import young_big_policy
from solana_launch_guard.young_trail_shadow import (
    DIP_AGENT_ID,
    TRAIL_AGENT_ID,
    YoungDipCapitalBook,
    YoungTrailCapitalBook,
    young_dip_max_prior_change_pct,
    young_trail_policy,
)

from test_hunter_shadow_strategy import candidate
from test_momentum_take import momentum, position


def _exit(price, age_seconds, *, peak, policy=None, **quote):
    now = time.time()
    pos = position(opened_at=now - age_seconds, highest_price_since_entry=peak)
    return assess_exit(pos, {"price": price, "liquidity_usd": 50000,
                             "price_change_m5_pct": 1, **quote},
                       policy or young_trail_policy(), now=now)


def test_defaults_and_validation(monkeypatch):
    policy = young_trail_policy()
    assert (policy.ratchet_arm_pct, policy.ratchet_trail_pct) == (5.0, 5.0)
    assert (policy.early_take_pct, policy.stop_loss_pct, policy.max_hold_seconds) == (
        15.0, 10.0, 600.0)
    assert young_big_policy().ratchet_arm_pct == 0           # young-big itself is untouched
    assert young_dip_max_prior_change_pct() == -3.0
    monkeypatch.setenv("YOUNG_TRAIL_PCT", "0")
    with pytest.raises(ValueError):
        young_trail_policy()
    monkeypatch.setenv("YOUNG_DIP_MIN_DROP_PCT", "-1")
    with pytest.raises(ValueError):
        young_dip_max_prior_change_pct()


def test_the_ratchet_sells_a_winner_that_gives_back_five_points():
    # up to +9%, down to +3.9%: more than 5 points under the peak
    review = _exit(1.039, 60, peak=1.09)
    assert review["state"] == "EXIT" and "ratchet" in " ".join(review["reasons"])
    assert _exit(1.05, 60, peak=1.09)["state"] != "EXIT"      # only 4 points back
    # peak never reached the +5% arm: no ratchet, ordinary stop applies
    assert _exit(0.97, 60, peak=1.04)["state"] != "EXIT"


def test_the_ratchet_leaves_take_stop_and_hold_alone():
    assert "early take-profit" in " ".join(_exit(1.16, 60, peak=1.16)["reasons"])
    assert "hard stop" in " ".join(_exit(0.89, 30, peak=1.0)["reasons"])
    assert "max hold" in " ".join(_exit(1.03, 650, peak=1.03)["reasons"])


def test_young_big_does_not_ratchet():
    review = _exit(1.039, 60, peak=1.09, policy=young_big_policy())
    assert review["state"] != "EXIT"


def test_a_ratchet_can_exit_below_entry_after_a_gap():
    # the price gapped from a +6% peak to -2%: the ratchet sells at the gapped price
    review = _exit(0.98, 60, peak=1.06)
    assert review["state"] == "EXIT" and review["reasons"][0].startswith("return -2")


# --- the dip entry --------------------------------------------------------------

def _snapshot(rows):
    now = time.time()
    for row in rows:
        row["quoted_at"] = now
    return json.loads(json.dumps({"generated_at": now, "candidates": rows}))


def _row():
    return momentum(pair_created_at_ms=int((time.time() - 12 * 60) * 1000))


def _enter(tmp_path, change, limit):
    book = YoungDipCapitalBook(tmp_path / f"dip_{abs(hash((change, limit)))}.json")
    book.initialize(40)

    async def fetch(mints):
        return {}

    return asyncio.run(wide_fresh_cycle(
        book, _snapshot([_row()]), policy=young_trail_policy(),
        decisions=("MOMENTUM BUY",), fetch_quotes=fetch, agent_id=DIP_AGENT_ID,
        order_usd=10.0, max_token_age_minutes=30,
        prior_rise_check=lambda mint: change, max_prior_change_pct=limit))["entry"]


def test_the_dip_entry_buys_only_a_token_that_fell(tmp_path):
    assert _enter(tmp_path, -9.0, -3.0) is not None          # fell 9%: bought
    assert _enter(tmp_path, -3.0, -3.0) is not None          # exactly at the limit
    assert _enter(tmp_path, -1.0, -3.0) is None              # barely down: skipped
    assert _enter(tmp_path, 2.0, -3.0) is None               # up: skipped


def test_the_dip_entry_skips_when_the_last_minute_is_unknown(tmp_path):
    assert _enter(tmp_path, None, -3.0) is None


def test_no_dip_limit_means_no_dip_requirement(tmp_path):
    assert _enter(tmp_path, 4.0, None) is not None
    assert _enter(tmp_path, None, None) is not None


def test_the_two_books_are_separate_agents(tmp_path):
    trail = YoungTrailCapitalBook(tmp_path / "t.json")
    trail.initialize(40)
    dip = YoungDipCapitalBook(tmp_path / "d.json")
    dip.initialize(40)
    assert set(trail.load()["agents"]) == {TRAIL_AGENT_ID}
    assert set(dip.load()["agents"]) == {DIP_AGENT_ID}


# --- young-step-v1: the step ladder ------------------------------------------------

from solana_launch_guard.young_trail_shadow import (  # noqa: E402
    STEP_AGENT_ID,
    YoungStepCapitalBook,
    young_step_policy,
)


def _step(price, *, peak, age=60, **quote):
    return _exit(price, age, peak=peak, policy=young_step_policy(), **quote)


def test_step_policy_defaults_and_validation(monkeypatch):
    policy = young_step_policy()
    assert (policy.step_ratchet_pct, policy.step_giveback_pct) == (15.0, 10.0)
    assert policy.early_take_pct == 0 and policy.max_hold_seconds == 900.0
    assert policy.stop_loss_pct == 10.0
    assert young_big_policy().step_ratchet_pct == 0 and young_trail_policy().step_ratchet_pct == 0
    monkeypatch.setenv("YOUNG_STEP_GIVEBACK_PCT", "100")
    with pytest.raises(ValueError):
        young_step_policy()


def test_before_the_first_level_only_the_hard_stop_protects():
    assert _step(1.05, peak=1.12)["state"] != "EXIT"          # +12% peak, back to +5%: no level yet
    assert _step(0.95, peak=1.12)["state"] != "EXIT"          # even under entry: stop is -10%
    assert "hard stop" in " ".join(_step(0.89, peak=1.1)["reasons"])


def test_the_first_level_banks_a_floor_below_the_base():
    # peak +16% earns level 1 (1.15); floor 10% under it = 1.035
    assert _step(1.04, peak=1.16)["state"] != "EXIT"
    review = _step(1.03, peak=1.16)
    assert review["state"] == "EXIT" and "step ladder" in " ".join(review["reasons"])


def test_the_ladder_compounds_and_never_moves_back():
    assert _step(1.195, peak=1.33)["state"] != "EXIT"         # level 2 = 1.3225, floor 1.19025
    assert _step(1.18, peak=1.33)["state"] == "EXIT"
    # a runner: level 3 = 1.5209, floor 1.3688; a pullback to 1.55 holds, 1.36 exits
    assert _step(1.55, peak=1.60)["state"] != "EXIT"
    assert _step(1.36, peak=1.60)["state"] == "EXIT"
    # the floor stays at the highest earned level when price retreats then rises again
    assert _step(1.20, peak=1.60)["state"] == "EXIT"


def test_a_gap_over_several_levels_earns_all_of_them():
    # peak +100% = level 5 (2.011), floor 1.810: a fall to 1.85 holds, 1.80 exits
    assert _step(1.85, peak=2.0)["state"] != "EXIT"
    assert _step(1.80, peak=2.02)["state"] == "EXIT"


def test_there_is_no_take_profit_and_the_hold_limit_still_ends_a_stall():
    assert _step(1.20, peak=1.20)["state"] != "EXIT"          # +20% is not sold
    assert _step(3.0, peak=3.0)["state"] != "EXIT"
    assert "max hold" in " ".join(_step(1.04, peak=1.10, age=1000)["reasons"])


def test_the_floor_exit_needs_no_sell_pressure_confirmation():
    review = _step(1.03, peak=1.16, buys_m5=50, sells_m5=1, momentum_label="RISING")
    assert review["state"] == "EXIT"


def test_a_liquidity_collapse_still_exits_the_ladder_at_once():
    review = _step(1.2, peak=1.3, liquidity_usd=100, sells_m5=40, buys_m5=5)
    assert review["state"] == "EMERGENCY_EXIT"


def test_the_step_book_is_its_own_agent(tmp_path):
    book = YoungStepCapitalBook(tmp_path / "s.json")
    book.initialize(40)
    assert set(book.load()["agents"]) == {STEP_AGENT_ID}
