"""young-trail-v1 (ratchet exit) and young-dip-v1 (ratchet + dip entry)."""
from __future__ import annotations

import asyncio
import dataclasses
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


def _step(price, *, peak, age=60, confirm=1, **quote):
    # the ladder geometry tests ask for an immediate exit; the wobble guard has its own
    policy = dataclasses.replace(young_step_policy(), step_confirm_readings=confirm)
    return _exit(price, age, peak=peak, policy=policy, **quote)


def test_step_policy_defaults_and_validation(monkeypatch):
    policy = young_step_policy()
    assert (policy.step_ratchet_pct, policy.step_giveback_pct) == (7.0, 5.0)
    assert (policy.step_confirm_readings, policy.step_deep_gap_pct) == (2, 7.0)
    assert policy.early_take_pct == 0 and policy.max_hold_seconds == 900.0
    assert policy.stop_loss_pct == 10.0
    assert young_big_policy().step_ratchet_pct == 0 and young_trail_policy().step_ratchet_pct == 0
    monkeypatch.setenv("YOUNG_STEP_GIVEBACK_PCT", "100")
    with pytest.raises(ValueError):
        young_step_policy()


def test_before_the_first_level_only_the_hard_stop_protects():
    assert _step(0.97, peak=1.06)["state"] != "EXIT"          # +6% peak: no level yet
    assert _step(0.92, peak=1.06)["state"] != "EXIT"          # even well under entry: stop is -10%
    assert "hard stop" in " ".join(_step(0.89, peak=1.06)["reasons"])


def test_the_first_level_banks_a_floor_above_the_entry():
    # peak +7.5% earns level 1 (1.07); the floor 5% under it is 1.0165
    assert _step(1.02, peak=1.075)["state"] != "EXIT"
    review = _step(1.01, peak=1.075)
    assert review["state"] == "EXIT" and "step ladder" in " ".join(review["reasons"])


def test_the_ladder_compounds_and_never_moves_back():
    # level 2 = 1.1449, floor 1.0877
    assert _step(1.09, peak=1.15)["state"] != "EXIT"
    assert _step(1.08, peak=1.15)["state"] == "EXIT"
    # a runner: level 3 = 1.2250, floor 1.1637
    assert _step(1.17, peak=1.23)["state"] != "EXIT"
    assert _step(1.16, peak=1.23)["state"] == "EXIT"
    # the floor stays at the highest earned level when price retreats then rises again
    assert _step(1.05, peak=1.23)["state"] == "EXIT"


def test_a_gap_over_several_levels_earns_all_of_them():
    # peak +100% = level 10 (1.9672), floor 1.8688: a fall to 1.87 holds, 1.86 exits
    assert _step(1.87, peak=2.0)["state"] != "EXIT"
    assert _step(1.86, peak=2.0)["state"] == "EXIT"


def test_there_is_no_take_profit_and_the_hold_limit_still_ends_a_stall():
    assert _step(1.20, peak=1.20)["state"] != "EXIT"          # +20% is not sold
    assert _step(3.0, peak=3.0)["state"] != "EXIT"
    assert "max hold" in " ".join(_step(1.04, peak=1.04, age=1000)["reasons"])


def test_the_floor_exit_needs_no_sell_pressure_confirmation():
    review = _step(1.01, peak=1.075, buys_m5=50, sells_m5=1, momentum_label="RISING")
    assert review["state"] == "EXIT"


def test_a_liquidity_collapse_still_exits_the_ladder_at_once():
    review = _step(1.2, peak=1.3, liquidity_usd=100, sells_m5=40, buys_m5=5)
    assert review["state"] == "EMERGENCY_EXIT"


def test_the_step_book_is_its_own_agent(tmp_path):
    book = YoungStepCapitalBook(tmp_path / "s.json")
    book.initialize(40)
    assert set(book.load()["agents"]) == {STEP_AGENT_ID}


# --- the wobble guard ---------------------------------------------------------------

from solana_launch_guard import wide_shadow  # noqa: E402


def test_one_reading_under_the_floor_is_only_a_breach_with_the_guard_on():
    review = _step(1.01, peak=1.075, confirm=2)             # floor 1.0165: just under it
    assert review["state"] != "EXIT" and review["step_breach"] is True


def test_a_deep_gap_under_the_floor_exits_at_once_even_with_the_guard():
    review = _step(0.93, peak=1.075, confirm=2)             # floor 1.0165, 7% under = 0.945
    assert review["state"] == "EXIT" and "step ladder" in " ".join(review["reasons"])


def test_above_the_floor_there_is_no_breach():
    assert _step(1.02, peak=1.075, confirm=2)["step_breach"] is False


def _hold_cycle(book, price, peak):
    async def fetch(mints):
        return {}
    snapshot = json.loads(json.dumps({"generated_at": time.time(), "candidates": [
        momentum(pair_created_at_ms=int((time.time() - 600) * 1000), price=price,
                 peak_price=peak, quoted_at=time.time())]}))
    return asyncio.run(wide_fresh_cycle(
        book, snapshot, policy=young_step_policy(), decisions=("MOMENTUM BUY",),
        fetch_quotes=fetch, agent_id=STEP_AGENT_ID, order_usd=10.0,
        max_token_age_minutes=30))


def _open_step_position(tmp_path):
    book = YoungStepCapitalBook(tmp_path / "step_cycle.json")
    book.initialize(40)
    book.reserve_shadow_buy(agent_id=STEP_AGENT_ID, mint="M" * 44, symbol="MMM",
                            amount_usd=10.0, entry_price=1.0, price_currency="USD",
                            max_order_usd=10.0)
    book.mark_shadow_position(STEP_AGENT_ID, "M" * 44, 1.08)    # peak +8%: level 1 earned
    wide_shadow._STEP_BREACHES.clear()
    return book


def test_two_polls_in_a_row_under_the_floor_sell(tmp_path):
    book = _open_step_position(tmp_path)
    first = _hold_cycle(book, 1.01, 1.08)
    assert not any("fill" in e for e in first["exits"])
    second = _hold_cycle(book, 1.01, 1.08)
    sold = [e for e in second["exits"] if "fill" in e]
    assert sold and "polls in a row" in " ".join(sold[0]["reasons"])


def test_a_recovery_between_the_polls_resets_the_count(tmp_path):
    book = _open_step_position(tmp_path)
    assert not any("fill" in e for e in _hold_cycle(book, 1.01, 1.08)["exits"])   # breach 1
    assert not any("fill" in e for e in _hold_cycle(book, 1.04, 1.08)["exits"])   # recovered
    assert not any("fill" in e for e in _hold_cycle(book, 1.01, 1.08)["exits"])   # breach 1 again
    assert any("fill" in e for e in _hold_cycle(book, 1.01, 1.08)["exits"])       # breach 2: sold


def test_a_deep_gap_through_the_cycle_sells_on_the_first_poll(tmp_path):
    book = _open_step_position(tmp_path)
    assert any("fill" in e for e in _hold_cycle(book, 0.92, 1.08)["exits"])


# --- young-guard-v1: the entry stop's distance behind the peak, guarded ---------------

from solana_launch_guard.young_trail_shadow import (  # noqa: E402
    GUARD_AGENT_ID,
    YoungGuardCapitalBook,
    young_guard_policy,
)


def _guard(price, *, peak, age=60, **quote):
    return _exit(price, age, peak=peak, policy=young_guard_policy(), **quote)


def test_guard_policy_defaults_and_validation(monkeypatch):
    policy = young_guard_policy()
    assert policy.peak_trail_pts == 10.0 and policy.step_confirm_readings == 2
    assert policy.early_take_pct == 0 and policy.max_hold_seconds == 900.0
    assert policy.stop_loss_pct == 10.0 and policy.step_ratchet_pct == 0
    assert young_big_policy().peak_trail_pts == 0 and young_step_policy().peak_trail_pts == 0
    monkeypatch.setenv("YOUNG_GUARD_TRAIL_PCT", "0")
    with pytest.raises(ValueError):
        young_guard_policy()


def test_before_any_rise_the_floor_is_the_entry_stop_and_the_guard_applies_to_it():
    review = _guard(0.89, peak=1.0)                       # floor 0.90: a first reading under it
    assert review["state"] != "EXIT" and review["step_breach"] is True
    assert "hard stop" not in " ".join(review["reasons"])
    assert _guard(0.95, peak=1.0)["step_breach"] is False
    review = _guard(0.83, peak=1.0)                       # more than 7% under the floor: at once
    assert review["state"] == "EXIT" and "peak trail" in " ".join(review["reasons"])


def test_the_floor_follows_the_peak_by_the_entry_stop_distance():
    # peak +30%: floor = 1.30 - 0.10 = 1.20
    assert _guard(1.21, peak=1.30)["step_breach"] is False
    assert _guard(1.19, peak=1.30)["step_breach"] is True
    assert _guard(1.11, peak=1.30)["state"] == "EXIT"      # 1.20 * 0.93 = 1.116: a deep gap
    # a small rise leaves the floor at the entry stop (1.04 - 0.10 = 0.94 > 0.90)
    assert _guard(0.93, peak=1.04)["step_breach"] is True
    assert _guard(0.95, peak=1.04)["step_breach"] is False


def test_guard_has_no_take_profit_and_the_hold_limit_still_ends_a_stall():
    assert _guard(1.5, peak=1.5)["state"] != "EXIT"
    assert "max hold" in " ".join(_guard(1.0, peak=1.0, age=1000)["reasons"])


def test_guard_liquidity_collapse_still_exits_at_once():
    assert _guard(1.0, peak=1.0, liquidity_usd=100, sells_m5=40, buys_m5=5)["state"] == "EMERGENCY_EXIT"


def _guard_cycle(book, price):
    async def fetch(mints):
        return {}
    snapshot = json.loads(json.dumps({"generated_at": time.time(), "candidates": [
        momentum(pair_created_at_ms=int((time.time() - 600) * 1000), price=price,
                 peak_price=1.0, quoted_at=time.time())]}))
    return asyncio.run(wide_fresh_cycle(
        book, snapshot, policy=young_guard_policy(), decisions=("MOMENTUM BUY",),
        fetch_quotes=fetch, agent_id=GUARD_AGENT_ID, order_usd=10.0, max_token_age_minutes=30))


def _open_guard_position(tmp_path):
    book = YoungGuardCapitalBook(tmp_path / "guard_cycle.json")
    book.initialize(40)
    book.reserve_shadow_buy(agent_id=GUARD_AGENT_ID, mint="M" * 44, symbol="MMM",
                            amount_usd=10.0, entry_price=1.0, price_currency="USD",
                            max_order_usd=10.0)
    wide_shadow._STEP_BREACHES.clear()
    return book


def test_the_initial_stop_needs_two_polls_through_the_cycle(tmp_path):
    book = _open_guard_position(tmp_path)
    assert not any("fill" in e for e in _guard_cycle(book, 0.89)["exits"])
    second = [e for e in _guard_cycle(book, 0.89)["exits"] if "fill" in e]
    assert second and "polls in a row" in " ".join(second[0]["reasons"])


def test_a_wick_under_the_initial_stop_that_recovers_is_not_sold(tmp_path):
    book = _open_guard_position(tmp_path)
    assert not any("fill" in e for e in _guard_cycle(book, 0.89)["exits"])        # wick
    assert not any("fill" in e for e in _guard_cycle(book, 0.97)["exits"])        # recovered
    assert not any("fill" in e for e in _guard_cycle(book, 0.89)["exits"])        # wick again: count 1
    assert book.load()["agents"][GUARD_AGENT_ID]["positions"]


def test_a_real_dump_under_the_initial_stop_sells_on_the_first_poll(tmp_path):
    book = _open_guard_position(tmp_path)
    assert any("fill" in e for e in _guard_cycle(book, 0.80)["exits"])


def _stop_floor(price, *, peak, stop=10.0, confirm=1):
    policy = dataclasses.replace(young_step_policy(), step_floor_from_stop=True,
                                 stop_loss_pct=stop, step_confirm_readings=confirm)
    return _exit(price, 60, peak=peak, policy=policy)


def test_the_stop_distance_floor_sits_one_stop_under_each_checkpoint():
    # entry 1.00, stop -10% = 0.10 of risk. Level 1 = 1.07 -> floor 0.97; level 2 = 1.1449 -> 1.0449
    assert _stop_floor(0.98, peak=1.075)["state"] != "EXIT"
    review = _stop_floor(0.96, peak=1.075)
    assert review["state"] == "EXIT" and "stop-distance floor" in " ".join(review["reasons"])
    assert _stop_floor(1.05, peak=1.15)["state"] != "EXIT"
    assert _stop_floor(1.04, peak=1.15)["state"] == "EXIT"
    # level 3 = 1.225 -> floor 1.125: the floor only ever moves up as levels are reached
    assert _stop_floor(1.13, peak=1.23)["state"] != "EXIT"
    assert _stop_floor(1.12, peak=1.23)["state"] == "EXIT"


def test_the_stop_distance_follows_the_stop_setting():
    # a -5% stop: level 1 floor = 1.07 - 0.05 = 1.02
    assert _stop_floor(1.03, peak=1.075, stop=5.0)["state"] != "EXIT"
    assert _stop_floor(1.01, peak=1.075, stop=5.0)["state"] == "EXIT"
    # a -20% stop: level 1 floor = 0.87, still above the entry stop (0.80)
    assert _stop_floor(0.88, peak=1.075, stop=20.0)["state"] != "EXIT"
    assert _stop_floor(0.86, peak=1.075, stop=20.0)["state"] == "EXIT"


def test_the_option_is_off_by_default_and_set_by_env(monkeypatch):
    assert young_step_policy().step_floor_from_stop is False
    monkeypatch.setenv("YOUNG_STEP_FLOOR_FROM_STOP", "1")
    assert young_step_policy().step_floor_from_stop is True


def _recovered(price, *, peak, policy):
    now = time.time()
    pos = position(opened_at=now - 120, highest_price_since_entry=peak, principal_recovered=True)
    return assess_exit(pos, {"price": price, "liquidity_usd": 50000, "price_change_m5_pct": 1},
                       policy, now=now)


def test_the_ladder_keeps_protecting_after_the_stake_is_recovered():
    # peak 2.4x: level 12 of a 7% ladder; with the stop-distance floor the floor is ~2.2, far under 2.4
    on = dataclasses.replace(young_step_policy(), step_floor_from_stop=True, step_confirm_readings=1,
                             ladder_after_recovery=True)
    off = dataclasses.replace(on, ladder_after_recovery=False)
    assert _recovered(1.0, peak=2.4, policy=on)["state"] == "EXIT"          # the remainder is sold on the way down
    assert _recovered(1.0, peak=2.4, policy=off)["state"] != "EXIT"         # the old behaviour: no floor at all
    assert _recovered(2.35, peak=2.4, policy=on)["state"] != "EXIT"         # still above its floor


def test_the_peak_trail_also_keeps_running_after_recovery():
    on = dataclasses.replace(young_guard_policy(), step_confirm_readings=1, ladder_after_recovery=True)
    off = dataclasses.replace(on, ladder_after_recovery=False)
    assert _recovered(1.5, peak=2.4, policy=on)["state"] == "EXIT"          # 10 points under the 2.4 peak is 2.3
    assert _recovered(1.5, peak=2.4, policy=off)["state"] != "EXIT"


def test_the_step_and_guard_policies_enable_it_by_default_and_env_turns_it_off(monkeypatch):
    assert young_step_policy().ladder_after_recovery and young_guard_policy().ladder_after_recovery
    assert not young_big_policy().ladder_after_recovery and not young_trail_policy().ladder_after_recovery
    monkeypatch.setenv("YOUNG_LADDER_AFTER_RECOVERY", "0")
    assert not young_step_policy().ladder_after_recovery and not young_guard_policy().ladder_after_recovery


def test_the_merged_books_skip_a_token_up_more_than_2_percent_in_the_last_minute(monkeypatch):
    from solana_launch_guard.young_trail_shadow import entry_window

    monkeypatch.setenv("YOUNG_BIG_MAX_TOKEN_AGE_MINUTES", "12")
    assert entry_window("combo") == (0.0, 12.0, 2.0)
    assert entry_window("step") == (0.0, 12.0, 5.0)            # the other variants keep +5%
    assert entry_window("trail") == (0.0, 12.0, 5.0)
    monkeypatch.setenv("YOUNG_COMBO_MAX_PRIOR_RISE_PCT", "3")
    assert entry_window("combo")[2] == 3.0


def test_the_aged_book_buys_9_to_30_minute_old_tokens(monkeypatch):
    from solana_launch_guard.young_trail_shadow import entry_window

    monkeypatch.setenv("YOUNG_BIG_MAX_TOKEN_AGE_MINUTES", "12")
    assert entry_window("aged") == (9.0, 30.0, 2.0)
    monkeypatch.setenv("YOUNG_AGED_MIN_TOKEN_AGE_MINUTES", "40")
    with pytest.raises(ValueError):
        entry_window("aged")


def test_the_aged_book_is_its_own_agent_with_its_own_watch_file(tmp_path, monkeypatch):
    import json

    from solana_launch_guard import young_trail_shadow as shadow

    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps({"generated_at": time.time(), "candidates": []}))
    monkeypatch.setenv("RECOMMENDATION_SNAPSHOT_PATH", str(snapshot))
    monkeypatch.setenv("YOUNG_AGED_WATCH_PATH", str(tmp_path / "aged_watches.json"))
    monkeypatch.setenv("ENTRY_VENUE_LOOKUP", "0")
    monkeypatch.setattr("solana_launch_guard.eval_cli._load_dotenv", lambda: None)
    shadow.main(["--variant", "aged", "--once", "--book", str(tmp_path / "aged.json")])
    assert shadow.AGED_AGENT_ID in json.loads((tmp_path / "aged.json").read_text())["agents"]


def test_combo_has_its_own_stop_and_minimum_age(monkeypatch):
    from solana_launch_guard.young_trail_shadow import combo_policy, entry_window

    for key in ("YOUNG_COMBO_STOP_LOSS_PCT", "YOUNG_COMBO_MIN_TOKEN_AGE_MINUTES", "YOUNG_BIG_STOP_LOSS_PCT"):
        monkeypatch.delenv(key, raising=False)
    assert combo_policy().stop_loss_pct == 10.0 and entry_window("combo")[0] == 0.0     # defaults: young-big's
    monkeypatch.setenv("YOUNG_COMBO_STOP_LOSS_PCT", "5")
    monkeypatch.setenv("YOUNG_COMBO_MIN_TOKEN_AGE_MINUTES", "9")
    monkeypatch.setenv("YOUNG_BIG_MAX_TOKEN_AGE_MINUTES", "12")
    assert combo_policy().stop_loss_pct == 5.0 and combo_policy().early_take_pct == 15.0
    assert entry_window("combo")[:2] == (9.0, 12.0)
    assert entry_window("trail")[0] == 0.0                                                # others untouched
    monkeypatch.setenv("YOUNG_COMBO_STOP_LOSS_PCT", "0")
    import pytest
    with pytest.raises(ValueError):
        combo_policy()


def test_the_merged_books_do_not_rebuy_a_token_that_is_up_more_than_the_limit_in_the_last_minute():
    from solana_launch_guard.young_trail_shadow import rebuy_prior_rise_block

    assert "up 14% over the last minute" in rebuy_prior_rise_block(14.0, 3.0)       # like the KnightDog re-buy (+12.5%)
    assert rebuy_prior_rise_block(3.0, 3.0) is None                                   # boundary: the limit itself passes
    assert rebuy_prior_rise_block(-4.0, 3.0) is None and rebuy_prior_rise_block(0.0, 3.0) is None
    assert rebuy_prior_rise_block(None, 3.0) is None                                  # unreadable passes
    assert rebuy_prior_rise_block(50.0, 0.0) is None                                  # limit 0 = off
