from __future__ import annotations

import asyncio
import json
import sqlite3
import time

import pytest
from solana_launch_guard.entry_context import (
    VenueLookup,
    first_seen_minutes,
    is_graduated,
    pick_preferring_graduated,
    record_entry,
    venue_rank,
)
from solana_launch_guard.wide_fresh_shadow import wide_fresh_cycle
from solana_launch_guard.young_big_shadow import (
    YOUNG_BIG_AGENT_ID,
    YoungBigCapitalBook,
    young_big_policy,
)

from test_momentum_take import momentum


def _pair(mint, dex, liq, chain="solana"):
    return {"chainId": chain, "baseToken": {"address": mint}, "dexId": dex,
            "liquidity": {"usd": liq}}


def test_graduated_means_off_the_bonding_curve():
    assert is_graduated("pumpswap") is True and is_graduated("raydium") is True
    assert is_graduated("PumpFun") is False
    assert is_graduated(None) is None and is_graduated("") is None
    assert [venue_rank(v) for v in ("pumpswap", None, "pumpfun")] == [2, 1, 0]


def test_venue_comes_from_the_deepest_pair_of_that_mint():
    payload = [_pair("A", "pumpfun", 100), _pair("A", "pumpswap", 9000),
               _pair("OTHER", "raydium", 1e9), _pair("A", "meteora", 50, chain="eth")]
    assert VenueLookup.venue_from(payload, "A") == "pumpswap"
    assert VenueLookup.venue_from(payload, "NOPE") is None
    assert VenueLookup.venue_from(None, "A") is None
    assert VenueLookup.venue_from([{"chainId": "solana"}, "x"], "A") is None


def test_lookup_caches_and_never_raises():
    calls = []

    def fetch(mint):
        calls.append(mint)
        return [_pair(mint, "pumpswap", 10)]

    lookup = VenueLookup(fetch, ttl_seconds=60)
    assert asyncio.run(lookup("A")) == "pumpswap"
    assert asyncio.run(lookup("A")) == "pumpswap"
    assert calls == ["A"]

    def boom(mint):
        raise OSError("429")

    assert asyncio.run(VenueLookup(boom)("B")) is None


def test_the_pick_prefers_graduated_then_score():
    low = ({"mint": "G", "signal_score": 50}, None)
    high_curve = ({"mint": "C", "signal_score": 90}, None)
    unknown = ({"mint": "U", "signal_score": 95}, None)
    venues = {"G": "pumpswap", "C": "pumpfun", "U": None}
    assert pick_preferring_graduated([high_curve, low, unknown], venues)[0]["mint"] == "G"
    assert pick_preferring_graduated([high_curve, unknown], venues)[0]["mint"] == "U"
    assert pick_preferring_graduated([high_curve], venues)[0]["mint"] == "C"  # still buys
    assert pick_preferring_graduated(
        [({"mint": "A", "signal_score": 60}, None), ({"mint": "B", "signal_score": 70}, None)],
        {"A": "pumpswap", "B": "raydium"})[0]["mint"] == "B"


def test_first_seen_minutes_reads_the_launch_feed(tmp_path):
    db = tmp_path / "lg.db"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE decisions (id INTEGER PRIMARY KEY, decided_at TEXT, "
                       "mint TEXT, symbol TEXT, accepted INT, score INT, reasons_json TEXT)")
    now = time.time()
    stamp = lambda ago: time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now - ago))
    connection.executemany("INSERT INTO decisions(decided_at, mint) VALUES (?, ?)",
                           [(stamp(600), "A"), (stamp(60), "A"), (stamp(30), "B")])
    connection.commit()
    connection.close()
    assert first_seen_minutes(db, "A", now) == pytest.approx(10, abs=0.1)
    assert first_seen_minutes(db, "NOPE", now) is None
    assert first_seen_minutes(tmp_path / "missing.db", "A", now) is None


def test_record_entry_writes_one_json_line(tmp_path):
    now = time.time()
    entry = {"mint": "A", "symbol": "AAA", "decision": "MOMENTUM BUY", "price": 1.0,
             "board_price": 1.1, "venue": "pumpswap",
             "pair_created_at_ms": (now - 5 * 60) * 1000}
    out = tmp_path / "ctx.jsonl"
    line = record_entry(out, "young-big-v1", entry, db_path=tmp_path / "none.db", now=now)
    saved = json.loads(out.read_text().splitlines()[0])
    assert saved == line
    assert saved["agent"] == "young-big-v1" and saved["venue"] == "pumpswap"
    assert saved["graduated"] is True and saved["pair_age_min"] == pytest.approx(5, abs=0.1)
    assert saved["first_seen_min"] is None
    unknown = record_entry(out, "x", {"mint": "B"}, db_path=tmp_path / "none.db", now=now)
    assert unknown["graduated"] is None and unknown["pair_age_min"] is None
    assert len(out.read_text().splitlines()) == 2


def _snapshot(rows):
    now = time.time()
    for row in rows:
        row["quoted_at"] = now
    return json.loads(json.dumps({"generated_at": now, "candidates": rows}))


def _young(mint, score, **changes):
    return momentum(mint=mint, signal_score=score,
                    pair_created_at_ms=int((time.time() - 600) * 1000), **changes)


def test_the_cycle_buys_the_graduated_candidate_and_reports_its_venue(tmp_path):
    book = YoungBigCapitalBook(tmp_path / "yb.json")
    book.initialize(40)

    async def fetch(mints):
        return {}

    async def venue(mint):
        return {"C" * 44: "pumpfun", "G" * 44: "pumpswap"}[mint]

    result = asyncio.run(wide_fresh_cycle(
        book, _snapshot([_young("C" * 44, 95), _young("G" * 44, 80)]),
        policy=young_big_policy(), decisions=("MOMENTUM BUY",), fetch_quotes=fetch,
        agent_id=YOUNG_BIG_AGENT_ID, order_usd=10.0, max_token_age_minutes=30,
        venue_lookup=venue))
    assert result["entry"]["mint"] == "G" * 44
    assert result["entry"]["venue"] == "pumpswap"
    assert result["entry"]["pair_created_at_ms"] > 0


def test_without_a_lookup_the_highest_score_is_bought_as_before(tmp_path):
    book = YoungBigCapitalBook(tmp_path / "yb.json")
    book.initialize(40)

    async def fetch(mints):
        return {}

    result = asyncio.run(wide_fresh_cycle(
        book, _snapshot([_young("C" * 44, 95), _young("G" * 44, 80)]),
        policy=young_big_policy(), decisions=("MOMENTUM BUY",), fetch_quotes=fetch,
        agent_id=YOUNG_BIG_AGENT_ID, order_usd=10.0, max_token_age_minutes=30))
    assert result["entry"]["mint"] == "C" * 44 and result["entry"]["venue"] is None
