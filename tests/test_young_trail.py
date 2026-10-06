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
