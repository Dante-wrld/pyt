"""copy-lowliq-v1: copy leader buys into thin pools, impact charged."""
from __future__ import annotations

import json
import time

import pytest
from solana_launch_guard.agent_cli import HunterRulesModel
from solana_launch_guard.copy_lowliq_shadow import (
    LOWLIQ_AGENT_ID,
    LOWLIQ_DECISION,
    CopyLowLiqCapitalBook,
    close_due_positions,
    copy_policy,
    impact_pct,
    open_copies,
    read_signals,
)

MINT = "L" * 44
NOW = time.time()


def _book(tmp_path):
    book = CopyLowLiqCapitalBook(tmp_path / "lowliq.json")
    book.initialize(30)
    return book


def _signal(**changes):
    row = {"leader": "pointfarmcap", "leader_wallet": "W", "mint": MINT, "symbol": "LLL",
           "price": 1.0, "price_currency": "USD", "liquidity_usd": 1500,
           "price_move_since_entry_pct": 2.0, "quoted_at": NOW, "detected_at": NOW - 20}
    row.update(changes)
    return row


def _open(book, signals, prices, **kw):
    args = dict(now=NOW, order_usd=5.0, max_open=2, min_liquidity_usd=1000.0,
                volatility_limit=10.0, cooldown_minutes=60.0)
    args.update(kw)
    return open_copies(book, signals, prices, HunterRulesModel(), **args)


def test_the_impact_estimate_grows_as_the_pool_shrinks():
    assert impact_pct(5, 1000) == pytest.approx(0.71)
    assert impact_pct(5, 2000) == pytest.approx(0.355)
    assert impact_pct(5, 0) == 100.0
    assert impact_pct(10, 5000, factor=1.0) == pytest.approx(0.4)


def test_a_thin_pool_above_the_floor_is_copied_at_an_impact_raised_price(tmp_path):
    book = _book(tmp_path)
    (bought,) = _open(book, [_signal()], {MINT: 1.0})
    held = book.load()["agents"][LOWLIQ_AGENT_ID]["positions"][MINT]
    assert held["decision"] == LOWLIQ_DECISION and held["allocated_usd"] == 5.0
    assert held["entry_price"] == pytest.approx(1.0 * (1 + impact_pct(5, 1500) / 100))
    assert held["entry_liquidity_usd"] == 1500
    assert bought["leader"] == "pointfarmcap"


def test_a_pool_under_the_new_floor_is_still_refused(tmp_path):
    book = _book(tmp_path)
    assert _open(book, [_signal(liquidity_usd=800)], {MINT: 1.0}) == []
    assert _open(book, [_signal()], {MINT: 1.0}, min_liquidity_usd=2000.0) == []


def test_the_copy_rules_still_apply(tmp_path):
    book = _book(tmp_path)
    assert _open(book, [_signal(detected_at=NOW - 900)], {MINT: 1.0}) == []          # too late
    assert _open(book, [_signal()], {MINT: 1.12}) == []                               # chased: +12% over the fill
    assert _open(book, [_signal(price_move_since_entry_pct=-30)], {MINT: 0.7}) == [] # underwater
    assert _open(book, [_signal()], {}) == []                                         # no fresh price
    assert not book.load()["agents"][LOWLIQ_AGENT_ID]["positions"]


def test_the_slot_limit_and_one_position_per_token(tmp_path):
    book = _book(tmp_path)
    signals = [_signal(mint=chr(65 + i) * 44) for i in range(3)]
    prices = {s["mint"]: 1.0 for s in signals}
    assert len(_open(book, signals, prices)) == 2                                      # max_open 2
    assert _open(book, [signals[0]], prices) == []                                     # already held


def test_a_volatile_moment_blocks_the_copy(tmp_path):
    book = _book(tmp_path)
    assert _open(book, [_signal()], {MINT: 1.0}, volatility_of=lambda m, t: 25.0) == []
    assert _open(book, [_signal()], {MINT: 1.0}, volatility_of=lambda m, t: None)      # unknown never blocks


def test_a_sold_token_waits_out_the_cooldown(tmp_path):
    book = _book(tmp_path)
    _open(book, [_signal()], {MINT: 1.0})
    close_due_positions(book, {MINT: 1.2}, copy_policy(), order_usd=5.0, cost_pct=1.2, now=NOW)
    assert not book.load()["agents"][LOWLIQ_AGENT_ID]["positions"]
    assert _open(book, [_signal()], {MINT: 1.0}) == []                                 # sold a moment ago


def test_a_take_profit_pays_the_impact_and_the_flat_cost_on_the_way_out(tmp_path):
    book = _book(tmp_path)
    _open(book, [_signal()], {MINT: 1.0})
    entry = 1.0 * (1 + impact_pct(5, 1500) / 100)
    sold = close_due_positions(book, {MINT: 1.2}, copy_policy(), order_usd=5.0, cost_pct=1.2, now=NOW)
    (review,) = sold
    assert review["state"] == "EXIT" and "take-profit" in " ".join(review["reasons"])
    gross = (1.2 / entry - 1) * 100
    expected = (1 + gross / 100) * (1 - (impact_pct(5, 1500) + 1.2) / 100) - 1
    assert review["fill"]["return_pct"] == pytest.approx(expected * 100, rel=0.02)
    assert review["fill"]["return_pct"] < gross                                        # costs came off


def test_a_stop_loss_sells_and_a_quiet_position_is_held(tmp_path):
    book = _book(tmp_path)
    _open(book, [_signal()], {MINT: 1.0})
    assert close_due_positions(book, {MINT: 1.01}, copy_policy(), order_usd=5.0, cost_pct=1.2, now=NOW) == []
    (review,) = close_due_positions(book, {MINT: 0.85}, copy_policy(), order_usd=5.0, cost_pct=1.2, now=NOW)
    assert "hard stop" in " ".join(review["reasons"])


def test_a_position_without_a_price_is_left_alone(tmp_path):
    book = _book(tmp_path)
    _open(book, [_signal()], {MINT: 1.0})
    assert close_due_positions(book, {}, copy_policy(), order_usd=5.0, cost_pct=1.2, now=NOW) == []
    assert book.load()["agents"][LOWLIQ_AGENT_ID]["positions"]


def test_read_signals_ignores_a_stale_or_missing_snapshot(tmp_path):
    path = tmp_path / "signals.json"
    path.write_text(json.dumps({"generated_at": time.time(), "signals": [_signal()]}))
    assert len(read_signals(path)) == 1
    path.write_text(json.dumps({"generated_at": time.time() - 60, "signals": [_signal()]}))
    assert read_signals(path) == []
    assert read_signals(tmp_path / "missing.json") == []
