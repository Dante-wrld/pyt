"""old-swing-v1: scaled entries on older tokens, held until a profit and a turn down."""
from __future__ import annotations

import json

from solana_launch_guard.old_swing_shadow import (
    OLD_SWING_AGENT_ID,
    OldSwingCapitalBook,
    age_band,
    checkpoint_step,
    entry_signal,
    exit_decision,
    exit_floor,
    passes_safety,
    run_cycle,
    typical_move,
)
from solana_launch_guard.older_tokens import TickStore, tick_row

NOW = 2_000_000_000.0
M = "O" * 44


def test_age_bands():
    assert age_band(0.5) == "6h-1w" and age_band(10) == "1-4w" and age_band(100) == "1-12m"
    assert age_band(400) == "1y+" and age_band(None) == "unknown" and age_band(0.1) == "unknown"


def test_the_scale_is_the_median_hourly_move_clipped_and_needs_two_hours_of_readings():
    assert typical_move([1.0] * 50) is None
    assert typical_move([1.0, -1.0] * 100) == 1.0
    assert typical_move([0.01] * 200) == 0.3                  # a flat token still has a minimum scale
    assert typical_move([90.0] * 200) == 25.0
    assert typical_move([None] * 200) is None


def _flat_then(price_after, n_flat=200, base=100.0):
    return [base + (0.3 if i % 2 else -0.3) for i in range(n_flat)] + [price_after]


def test_breakout_needs_a_flat_range_and_a_break_above_it():
    assert entry_signal(_flat_then(102.0), 1.0, 0.0) == "breakout"       # range 0.6% <= 3u, break > 100.3 * 1.01
    assert entry_signal(_flat_then(100.4), 1.0, 0.0) is None              # inside the range
    wide = [100.0 + (6.0 if i % 2 else -6.0) for i in range(200)] + [115.0]
    assert entry_signal(wide, 1.0, 0.0) is None                           # the range was not flat
    assert entry_signal(_flat_then(102.0)[-100:], 1.0, 0.0) is None       # not enough history


def test_dip_needs_a_pullback_in_a_token_that_is_not_collapsing():
    rising = [100.0 + i * 0.1 for i in range(240)] + [116.0]              # 3u under a 123.9 high
    assert entry_signal(rising, 1.0, 5.0) == "dip"
    assert entry_signal(rising, 1.0, -20.0) is None                       # down 20% on the day: a collapse
    assert entry_signal(rising, 1.0, None) == "dip"                        # an unknown 24-hour change is allowed


def test_the_floor_ladder_never_sits_under_cost_once_a_checkpoint_is_reached():
    kw = dict(stop_pct=30.0, cost_buffer_pct=1.0)
    assert exit_floor(100.0, 103.0, 5.0, **kw) == (70.0, 0)               # no checkpoint: the disaster stop
    assert exit_floor(100.0, 106.0, 5.0, **kw) == (101.0, 1)              # checkpoint 1: entry + 1%
    assert exit_floor(100.0, 112.0, 5.0, **kw) == (105.0, 2)              # checkpoint 2: the previous checkpoint
    assert exit_floor(100.0, 131.0, 5.0, **kw) == (125.0, 6)


def _meta(**changes):
    row = {"step_pct": 5.0, "scale": 1.0, "entered_at": NOW - 3600, "peak": 100.0, "below": 0, "liquidity": 50_000.0}
    row.update(changes)
    return row


KW = dict(stop_pct=30.0, cost_buffer_pct=1.0, confirm_cycles=2, liquidity_exit_pct=50.0, max_hold_days=30.0)


def test_a_loss_is_held_until_the_disaster_stop():
    meta = _meta()
    assert exit_decision(meta, 90.0, 100.0, now=NOW, liquidity=50_000.0, **KW)[0] is None     # -10%: hold
    assert exit_decision(meta, 69.0, 100.0, now=NOW, liquidity=50_000.0, **KW)[0] == "stop"


def test_after_a_profit_it_sells_only_when_the_price_stays_under_the_floor():
    meta = _meta()
    assert exit_decision(meta, 112.0, 100.0, now=NOW, liquidity=50_000.0, **KW)[0] is None    # checkpoint 2: floor 105
    assert exit_decision(meta, 104.0, 100.0, now=NOW, liquidity=50_000.0, **KW)[0] is None    # first cycle under
    assert exit_decision(meta, 104.5, 100.0, now=NOW, liquidity=50_000.0, **KW)[0] == "floor"  # second in a row
    meta = _meta(peak=112.0)
    assert exit_decision(meta, 104.0, 100.0, now=NOW, liquidity=50_000.0, **KW)[0] is None
    assert exit_decision(meta, 106.0, 100.0, now=NOW, liquidity=50_000.0, **KW)[0] is None    # back above: the count resets
    assert meta["below"] == 0
    meta = _meta(peak=112.0)
    assert exit_decision(meta, 90.0, 100.0, now=NOW, liquidity=50_000.0, **KW)[0] == "floor"   # 5u under the floor: at once


def test_a_pool_that_loses_half_its_liquidity_or_a_30_day_hold_sells():
    assert exit_decision(_meta(), 100.0, 100.0, now=NOW, liquidity=20_000.0, **KW)[0] == "liquidity"
    assert exit_decision(_meta(entered_at=NOW - 31 * 86400), 100.0, 100.0, now=NOW, liquidity=50_000.0, **KW)[0] == "max hold"


def test_safety_filter():
    assert passes_safety(30.0, 1, 1, 70.0) and passes_safety(None, None, None, 70.0)
    assert not passes_safety(30.0, 0, 1, 70.0) and not passes_safety(30.0, 1, 0, 70.0)
    assert not passes_safety(80.0, 1, 1, 70.0)
    assert checkpoint_step(0.5) == 5.0 and checkpoint_step(2.0) == 12.0


def _db(tmp_path, prices, end=NOW, **extra):
    import sqlite3

    path = tmp_path / "older.db"
    if path.exists():
        path.unlink()
    store = TickStore(path)
    rows = []
    for i, price in enumerate(prices):
        token = {"id": M, "symbol": "OLD", "usdPrice": price, "mcap": 5e6, "liquidity": 60_000.0, "holderCount": 900,
                 "organicScore": 50.0, "stats1h": {"priceChange": 1.0}, "stats24h": {"priceChange": 4.0},
                 "audit": {"topHoldersPercentage": 30.0, "mintAuthorityDisabled": True, "freezeAuthorityDisabled": True}}
        token.update(extra)
        rows.append(tick_row(token, end - 60 * (len(prices) - 1 - i), "x"))
    store.add(rows)
    store.db.close()
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def _cycle(book, meta, tmp_path, prices, end, **extra):
    connection = _db(tmp_path, prices, end=end, **extra)
    try:
        return run_cycle(book, connection, meta, now=end, age_lookup=lambda m: 200.0, order_usd=10.0, cost_pct=0.5)
    finally:
        connection.close()


def test_a_cycle_buys_the_breakout_then_holds_through_a_dip_and_sells_after_a_profit(tmp_path):
    book = OldSwingCapitalBook(tmp_path / "book.json")
    book.initialize(100_000.0)
    meta: dict = {}
    base = _flat_then(102.0)
    result = _cycle(book, meta, tmp_path, base, NOW)
    assert [b["signal"] for b in result["bought"]] == ["breakout"] and result["bought"][0]["band"] == "1-12m"
    positions = lambda: book.load()["agents"][OLD_SWING_AGENT_ID]["positions"]       # noqa: E731
    assert M in positions() and meta[M]["mode"] == "breakout" and meta[M]["step_pct"] == 6.0    # max(5, 6 x u of 1.0)
    again = _cycle(book, meta, tmp_path, base, NOW)                                  # same data: already held
    assert not again["bought"] and not again["sold"]
    entry = positions()[M]["entry_price"]
    # a drawdown of 10% is held (the disaster stop is 30%): hold until it is in profit
    held = _cycle(book, meta, tmp_path, base + [entry * 0.90], NOW + 60)
    assert not held["sold"] and M in positions()
    # it runs to checkpoint 2 (14% >= 12%), then slips under the floor (entry + 6%) twice in a row
    ran = _cycle(book, meta, tmp_path, base + [entry * 1.14], NOW + 120)
    assert not ran["sold"] and meta[M]["peak"] >= entry * 1.14
    first = _cycle(book, meta, tmp_path, base + [entry * 1.03], NOW + 180)
    assert not first["sold"] and meta[M]["below"] == 1
    second = _cycle(book, meta, tmp_path, base + [entry * 1.035], NOW + 240)
    assert [s["reason"] for s in second["sold"]] == ["floor"] and M not in positions()
    assert second["sold"][0]["fill"]["return_pct"] > 0                                # sold in profit, after costs
    # the 24-hour cool-down: the same signal does not buy it again
    cooled = _cycle(book, meta, tmp_path, base, NOW + 300)
    assert not cooled["bought"]


def test_an_authority_still_live_blocks_the_entry(tmp_path):
    book = OldSwingCapitalBook(tmp_path / "book2.json")
    book.initialize(100_000.0)
    blocked = _cycle(book, {}, tmp_path, _flat_then(102.0), NOW,
                     audit={"topHoldersPercentage": 30.0, "mintAuthorityDisabled": False, "freezeAuthorityDisabled": True})
    assert not blocked["bought"]


def test_calm_token_entry_rule():
    from solana_launch_guard.old_swing_shadow import passes_entry_rules

    rule = dict(min_liquidity_usd=150_000, max_change_24h_pct=30)
    assert passes_entry_rules(200_000, 5.0, **rule) and passes_entry_rules(200_000, None, **rule)
    assert not passes_entry_rules(120_000, 5.0, **rule)               # pool too small
    assert not passes_entry_rules(900_000, 1423.0, **rule)            # just exploded
    assert not passes_entry_rules(900_000, 30.0, **rule)
    assert passes_entry_rules(50_000, 500.0, min_liquidity_usd=0, max_change_24h_pct=0)    # both limits off


def test_the_trailing_variant_sells_the_first_price_that_touches_a_floor_10_percent_under_the_peak():
    meta = _meta()
    assert exit_decision(meta, 120.0, 100.0, now=NOW, liquidity=50_000.0, trail_pct=10.0, **KW)[0] is None   # peak 120: floor 108
    assert exit_decision(meta, 109.0, 100.0, now=NOW, liquidity=50_000.0, trail_pct=10.0, **KW)[0] is None
    reason, text = exit_decision(meta, 108.0, 100.0, now=NOW, liquidity=50_000.0, trail_pct=10.0, **KW)
    assert reason == "trail" and "trailing floor" in text                                                   # touches it: sold at once
    meta = _meta()
    assert exit_decision(meta, 95.0, 100.0, now=NOW, liquidity=50_000.0, trail_pct=10.0, **KW)[0] is None   # before any gain: only the disaster stop
    assert exit_decision(meta, 69.0, 100.0, now=NOW, liquidity=50_000.0, trail_pct=10.0, **KW)[0] == "trail"
    # the stepped rule is untouched when trail_pct is 0
    meta = _meta(peak=112.0)
    assert exit_decision(meta, 104.0, 100.0, now=NOW, liquidity=50_000.0, **KW)[0] is None


def test_scale_cap_blocks_volatile_tokens_only_when_set():
    from solana_launch_guard.old_swing_shadow import passes_scale

    assert passes_scale(11.4, 0.0) and passes_scale(25.0, 0.0)          # no cap: everything passes
    assert passes_scale(0.3, 3.0) and passes_scale(3.0, 3.0)
    assert not passes_scale(3.1, 3.0) and not passes_scale(11.35, 3.0)


def test_the_dip_buy_can_be_switched_off_and_is_off_by_default_in_the_cycle(monkeypatch):
    rising = [100.0 + i * 0.1 for i in range(200)] + [100.0 + 200 * 0.1 - 6.0] * 60
    assert entry_signal(rising, 1.0, 5.0) == "dip"
    assert entry_signal(rising, 1.0, 5.0, allow_dip=False) is None
    import inspect

    from solana_launch_guard import old_swing_shadow

    src = inspect.getsource(old_swing_shadow.run_cycle)
    assert 'OLD_SWING_ALLOW_DIP", 0.0' in src and "allow_dip=allow_dip" in src
