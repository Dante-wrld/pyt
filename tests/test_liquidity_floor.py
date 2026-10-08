"""A minimum pool size for the momentum and young books' entries."""
from __future__ import annotations

import asyncio
import json
import time

import pytest
from solana_launch_guard.entry_context import FloorSkipLog
from solana_launch_guard.wide_fresh_shadow import wide_fresh_cycle
from solana_launch_guard.young_big_shadow import (
    YOUNG_BIG_AGENT_ID,
    YoungBigCapitalBook,
    young_big_policy,
)

from test_momentum_take import momentum


def _snapshot(rows):
    now = time.time()
    for row in rows:
        row["quoted_at"] = now
    return json.loads(json.dumps({"generated_at": now, "candidates": rows}))


def _row(liquidity):
    return momentum(pair_created_at_ms=int((time.time() - 600) * 1000), liquidity_usd=liquidity)


def _cycle(tmp_path, liquidity, floor, skip=None, name="floor"):
    book = YoungBigCapitalBook(tmp_path / f"{name}.json")
    book.initialize(40)

    async def fetch(mints):
        return {}

    return asyncio.run(wide_fresh_cycle(
        book, _snapshot([_row(liquidity)]), policy=young_big_policy(), decisions=("MOMENTUM BUY",),
        fetch_quotes=fetch, agent_id=YOUNG_BIG_AGENT_ID, order_usd=10.0, max_token_age_minutes=30,
        min_entry_liquidity_usd=floor, liquidity_skip=skip))["entry"]


def test_a_pool_under_the_floor_is_not_bought(tmp_path):
    assert _cycle(tmp_path, 19_000, 20_000) is None


def test_a_pool_at_or_over_the_floor_is_bought(tmp_path):
    assert _cycle(tmp_path, 20_000, 20_000, name="a") is not None
    assert _cycle(tmp_path, 45_000, 20_000, name="b") is not None


def test_a_zero_floor_is_off(tmp_path):
    assert _cycle(tmp_path, 19_000, 0) is not None


def test_the_skip_callback_gets_the_candidate_and_the_floor(tmp_path):
    seen = []
    assert _cycle(tmp_path, 12_000, 20_000, skip=lambda c, f: seen.append((c["liquidity_usd"], f))) is None
    assert seen == [(12_000, 20_000)]
    seen.clear()
    assert _cycle(tmp_path, 30_000, 20_000, skip=lambda c, f: seen.append(1), name="ok") is not None
    assert seen == []                                          # nothing skipped, nothing logged


def test_the_skip_log_writes_one_line_per_token_per_cooldown(tmp_path):
    log = FloorSkipLog("young-big-v1", tmp_path / "skips.jsonl", cooldown_seconds=900)
    cand = {"mint": "M" * 44, "symbol": "MMM", "decision": "MOMENTUM BUY", "price": 1.5, "liquidity_usd": 12_000}
    log(cand, 20_000, now=1000.0)
    log(cand, 20_000, now=1100.0)                              # within 15 min: not repeated
    log(dict(cand, mint="N" * 44), 20_000, now=1100.0)         # another token
    log(cand, 20_000, now=2000.0)                              # past the cooldown
    lines = [json.loads(line) for line in (tmp_path / "skips.jsonl").read_text().splitlines()]
    assert [(r["mint"][0], r["ts"]) for r in lines] == [("M", 1000.0), ("N", 1100.0), ("M", 2000.0)]
    assert lines[0]["agent"] == "young-big-v1" and lines[0]["liquidity_usd"] == 12_000 and lines[0]["floor_usd"] == 20_000


def test_the_skip_log_never_raises_on_a_bad_path(tmp_path):
    log = FloorSkipLog("a", tmp_path / "no_such_dir" / "x.jsonl")
    log({"mint": "M" * 44}, 20_000)                            # must not raise
