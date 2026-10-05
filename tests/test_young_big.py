"""young-big-v1: MOMENTUM BUY on tokens under 30 minutes old, 15% take."""
from __future__ import annotations

import asyncio
import json
import time

import pytest
from solana_launch_guard.hunter_shadow_strategy import (
    ShadowRecoveryPolicy,
    assess_exit,
    too_old_reason,
)
from solana_launch_guard.wide_fresh_shadow import wide_fresh_cycle
from solana_launch_guard.young_big_shadow import (
    JupiterQuotes,
    held_board_rows,
    without_mints,
    YOUNG_BIG_AGENT_ID,
    YoungBigCapitalBook,
    young_big_max_token_age_minutes,
    young_big_policy,
)

from test_hunter_shadow_strategy import candidate
from test_momentum_take import momentum, position


def _snapshot(rows):
    now = time.time()
    for row in rows:
        row["quoted_at"] = now
    return json.loads(json.dumps({"generated_at": now, "candidates": rows}))


def _row(age_minutes, **changes):
    return momentum(
        pair_created_at_ms=int((time.time() - age_minutes * 60) * 1000), **changes)


@pytest.fixture
def book(tmp_path):
    b = YoungBigCapitalBook(tmp_path / "young_big.json")
    b.initialize(40)
    return b


def _cycle(book, rows):
    async def fetch(mints):
        return {}

    return asyncio.run(wide_fresh_cycle(
        book, _snapshot(rows), policy=young_big_policy(),
        decisions=("MOMENTUM BUY",), fetch_quotes=fetch, agent_id=YOUNG_BIG_AGENT_ID,
        order_usd=10.0, max_token_age_minutes=young_big_max_token_age_minutes()))


def _exit(price, age_seconds, *, peak=None, **quote):
    now = time.time()
    pos = position(opened_at=now - age_seconds,
                   highest_price_since_entry=peak if peak is not None else max(price, 1.0))
    return assess_exit(pos, {"price": price, "liquidity_usd": 50000,
                             "price_change_m5_pct": 1, **quote},
                       young_big_policy(), now=now)


def test_the_defaults_are_the_tested_design():
    policy = young_big_policy()
    assert (policy.early_take_pct, policy.stop_loss_pct, policy.max_hold_seconds) == (
        15.0, 10.0, 600.0)
    assert policy.lock_after_gain_pct == 0 and policy.young_token_minutes == 0
    assert young_big_max_token_age_minutes() == 30.0


def test_settings_come_from_the_environment_and_are_validated(monkeypatch):
    monkeypatch.setenv("YOUNG_BIG_TAKE_PCT", "12")
    monkeypatch.setenv("YOUNG_BIG_STOP_LOSS_PCT", "8")
    monkeypatch.setenv("YOUNG_BIG_MAX_HOLD_SECONDS", "300")
    policy = young_big_policy()
    assert (policy.early_take_pct, policy.stop_loss_pct, policy.max_hold_seconds) == (
        12.0, 8.0, 300.0)
    monkeypatch.setenv("YOUNG_BIG_STOP_LOSS_PCT", "100")
    with pytest.raises(ValueError):
        young_big_policy()
    monkeypatch.setenv("YOUNG_BIG_STOP_LOSS_PCT", "10")
    monkeypatch.setenv("YOUNG_BIG_MAX_TOKEN_AGE_MINUTES", "0")
    with pytest.raises(ValueError):
        young_big_max_token_age_minutes()


def test_a_small_gain_is_held_and_the_target_sells_everything():
    assert _exit(1.05, 90)["state"] != "EXIT"            # +5%: keep going
    assert _exit(1.12, 90)["state"] != "EXIT"            # +12%: keep going
    review = _exit(1.16, 90)
    assert review["state"] == "EXIT" and "early take-profit" in " ".join(review["reasons"])


def test_a_pullback_from_a_peak_does_not_exit_before_the_stop():
    # up to +9%, back to -6%: no peak-drawdown trailing exit, even with sellers
    review = _exit(0.94, 120, peak=1.09, momentum_label="FALLING",
                   price_change_m5_pct=-12, sells_m5=40, buys_m5=10)
    assert review["state"] != "EXIT"


def test_the_stop_and_the_hold_limit_still_exit():
    review = _exit(0.89, 30)
    assert review["state"] == "EXIT" and "hard stop" in " ".join(review["reasons"])
    review = _exit(1.03, 650)
    assert review["state"] == "EXIT" and "max hold" in " ".join(review["reasons"])
    assert _exit(1.03, 590)["state"] != "EXIT"


def test_a_liquidity_collapse_still_exits_at_once():
    review = _exit(1.0, 20, liquidity_usd=100, sells_m5=40, buys_m5=5)
    assert review["state"] == "EMERGENCY_EXIT"


def test_too_old_reason():
    now = time.time()
    assert too_old_reason(_row(10), now, 0) is None                 # off
    assert too_old_reason(_row(10), now, 30) is None                # young enough
    assert "old" in too_old_reason(_row(45), now, 30)
    assert too_old_reason(momentum(), now, 30) is not None          # unknown age
    assert too_old_reason(_row(30.5), now, 30) is not None          # boundary: at the cap


def test_the_book_buys_only_young_tokens(book):
    assert _cycle(book, [_row(180)])["entry"] is None
    assert _cycle(book, [_row(45)])["entry"] is None
    entry = _cycle(book, [_row(12)])["entry"]
    assert entry is not None
    account = book.load()["agents"][YOUNG_BIG_AGENT_ID]
    assert account["positions"]["M" * 44]["allocated_usd"] == 10.0


def test_the_book_holds_through_a_two_percent_gain_and_takes_fifteen(book):
    assert _cycle(book, [_row(12)])["entry"] is not None
    held = _cycle(book, [_row(12, price=1.03, peak_price=1.03)])
    assert not any("fill" in e for e in held["exits"])
    sold = _cycle(book, [_row(12, price=1.17, peak_price=1.17)])
    assert any("fill" in e for e in sold["exits"])
    assert book.load()["agents"][YOUNG_BIG_AGENT_ID]["completed_trades"]


def test_the_chase_guard_applies_here_too(book, monkeypatch):
    monkeypatch.setenv("PAPER_CHASE_MAX_M5_PCT", "45")
    assert _cycle(book, [_row(12, price_change_m5_pct=80)])["entry"] is None
    assert _cycle(book, [_row(12, price_change_m5_pct=20)])["entry"] is not None


def test_the_book_is_in_the_shared_quote_refresher_and_the_comparison(tmp_path):
    from solana_launch_guard.book_comparison import load_books
    from solana_launch_guard.position_quotes import BOOKS

    assert any(name == "YOUNG_BIG_BOOK_PATH" for name, _ in BOOKS)
    b = YoungBigCapitalBook(tmp_path / "yb.json")
    b.initialize(40)
    books = load_books(
        swing_book=tmp_path / "s.json", trend_directory=tmp_path / "t",
        hunter_book=None, young_big_book=tmp_path / "yb.json")
    assert any(r.name == "young-big-v1" for r in books)


# --- fast Jupiter pricing ------------------------------------------------------

class _FakeFetcher:
    def __init__(self, payload=None, error=None):
        self.payload, self.error, self.calls = payload, error, []

    def fetch(self, mints):
        self.calls.append(list(mints))
        if self.error:
            raise self.error
        return self.payload


def _board_row(mint, price=1.0, liquidity=40000):
    return {"mint": mint, "price": price, "price_currency": "USD",
            "liquidity_usd": liquidity, "buys_m5": 30, "sells_m5": 10}


def test_held_board_rows_and_without_mints():
    snap = {"candidates": [_board_row("A"), _board_row("B")],
            "tracked_candidates": [_board_row("A", 2.0), _board_row("C")],
            "generated_at": 1}
    rows = held_board_rows(snap, ["A", "C", "NOPE"])
    assert set(rows) == {"A", "C"} and rows["A"]["price"] == 1.0  # candidates win
    stripped = without_mints(snap, ["A"])
    assert [r["mint"] for r in stripped["candidates"]] == ["B"]
    assert [r["mint"] for r in stripped["tracked_candidates"]] == ["C"]
    assert stripped["generated_at"] == 1 and len(snap["candidates"]) == 2  # input intact


def test_jupiter_quotes_use_its_price_and_the_board_liquidity():
    jq = JupiterQuotes(_FakeFetcher({"A": {"usdPrice": 1.07}}))
    jq.board_rows = {"A": _board_row("A", 1.0, 40000), "B": _board_row("B", 5.0)}
    out = asyncio.run(jq.quotes(["A", "B", "C"]))
    assert out["A"]["price"] == 1.07 and out["A"]["liquidity_usd"] == 40000
    assert out["A"]["buys_m5"] == 30 and out["A"]["price_currency"] == "USD"
    assert out["B"]["price"] == 5.0          # Jupiter has no price: the board row
    assert "C" not in out                    # nothing known at all


def test_jupiter_failure_falls_back_to_the_board_quote():
    jq = JupiterQuotes(_FakeFetcher(error=OSError("429")))
    jq.board_rows = {"A": _board_row("A", 1.0)}
    out = asyncio.run(jq.quotes(["A"]))
    assert out["A"]["price"] == 1.0
    assert asyncio.run(jq.entry_price("A")) is None


def test_the_entry_uses_the_fresh_price_and_keeps_the_board_price_for_the_log(book):
    async def fetch(mints):
        return {}

    async def fresh(mint):
        return 1.04

    result = asyncio.run(wide_fresh_cycle(
        book, _snapshot([_row(12)]), policy=young_big_policy(),
        decisions=("MOMENTUM BUY",), fetch_quotes=fetch, agent_id=YOUNG_BIG_AGENT_ID,
        order_usd=10.0, max_token_age_minutes=30, refresh_entry_price=fresh))
    assert result["entry"]["price"] == 1.04 and result["entry"]["board_price"] == 1.0
    held = book.load()["agents"][YOUNG_BIG_AGENT_ID]["positions"]["M" * 44]
    assert held["entry_price"] == 1.04


def test_a_bad_fresh_entry_price_keeps_the_board_price(book):
    async def fetch(mints):
        return {}

    for bad in (None, 0.0, float("nan"), -1.0):
        async def fresh(mint, bad=bad):
            return bad

        b = YoungBigCapitalBook(book.path.with_name(f"b{abs(hash(str(bad)))}.json"))
        b.initialize(40)
        result = asyncio.run(wide_fresh_cycle(
            b, _snapshot([_row(12)]), policy=young_big_policy(),
            decisions=("MOMENTUM BUY",), fetch_quotes=fetch,
            agent_id=YOUNG_BIG_AGENT_ID, order_usd=10.0, max_token_age_minutes=30,
            refresh_entry_price=fresh))
        assert result["entry"]["price"] == 1.0


def test_a_held_position_exits_on_the_jupiter_price_not_the_stale_board_price(book):
    assert _cycle(book, [_row(12)])["entry"] is not None
    jq = JupiterQuotes(_FakeFetcher({"M" * 44: {"usdPrice": 1.2}}))
    snap = _snapshot([_row(12, price=1.0, peak_price=1.0)])      # board still says +0%
    jq.board_rows.update(held_board_rows(snap, ["M" * 44]))
    result = asyncio.run(wide_fresh_cycle(
        book, without_mints(snap, ["M" * 44]), policy=young_big_policy(),
        decisions=("MOMENTUM BUY",), fetch_quotes=jq.quotes,
        agent_id=YOUNG_BIG_AGENT_ID, order_usd=10.0, max_token_age_minutes=30))
    assert any("fill" in e for e in result["exits"])              # +20% >= the 15% take
    assert book.load()["agents"][YOUNG_BIG_AGENT_ID]["completed_trades"]


def test_an_entry_far_from_the_board_price_is_skipped(book):
    async def fetch(mints):
        return {}

    def cycle(fresh_price, deviation=25.0):
        async def fresh(mint):
            return fresh_price

        return asyncio.run(wide_fresh_cycle(
            book, _snapshot([_row(12)]), policy=young_big_policy(),
            decisions=("MOMENTUM BUY",), fetch_quotes=fetch, agent_id=YOUNG_BIG_AGENT_ID,
            order_usd=10.0, max_token_age_minutes=30, refresh_entry_price=fresh,
            max_entry_deviation_pct=deviation))

    crashed = cycle(0.16)                                     # a rugged token: -84% vs the board
    assert crashed["entry"] is None and crashed["skipped_entry"]["deviation_pct"] == -84.0
    assert not book.load()["agents"][YOUNG_BIG_AGENT_ID]["positions"]
    assert cycle(1.30)["entry"] is None                      # +30%: already ran
    assert cycle(0.80)["entry"]["price"] == 0.80             # -20%: within the band


def test_the_deviation_check_is_off_without_a_refreshed_price(book):
    async def fetch(mints):
        return {}

    result = asyncio.run(wide_fresh_cycle(
        book, _snapshot([_row(12)]), policy=young_big_policy(),
        decisions=("MOMENTUM BUY",), fetch_quotes=fetch, agent_id=YOUNG_BIG_AGENT_ID,
        order_usd=10.0, max_token_age_minutes=30, max_entry_deviation_pct=25.0))
    assert result["entry"] is not None


def test_a_token_that_just_bounced_is_not_bought_but_unknown_and_flat_ones_are(book):
    async def fetch(mints):
        return {}

    def cycle(rise, limit=5.0):
        return asyncio.run(wide_fresh_cycle(
            book, _snapshot([_row(12)]), policy=young_big_policy(),
            decisions=("MOMENTUM BUY",), fetch_quotes=fetch, agent_id=YOUNG_BIG_AGENT_ID,
            order_usd=10.0, max_token_age_minutes=30,
            prior_rise_check=lambda mint: rise, max_prior_rise_pct=limit))

    assert cycle(24.3)["entry"] is None                      # +24% in the last minute
    assert not book.load()["agents"][YOUNG_BIG_AGENT_ID]["positions"]
    assert cycle(5.1)["entry"] is None                       # just over the limit
    assert cycle(-11.0)["entry"] is not None                 # a dip: bought


def test_the_rise_check_never_blocks_when_unknown_or_off(book):
    async def fetch(mints):
        return {}

    def run(b, check, limit):
        return asyncio.run(wide_fresh_cycle(
            b, _snapshot([_row(12)]), policy=young_big_policy(),
            decisions=("MOMENTUM BUY",), fetch_quotes=fetch, agent_id=YOUNG_BIG_AGENT_ID,
            order_usd=10.0, max_token_age_minutes=30,
            prior_rise_check=check, max_prior_rise_pct=limit))

    assert run(book, lambda mint: None, 5.0)["entry"] is not None     # unknown
    other = YoungBigCapitalBook(book.path.with_name("other.json"))
    other.initialize(40)
    assert run(other, lambda mint: 90.0, 0.0)["entry"] is not None    # limit 0 = off
