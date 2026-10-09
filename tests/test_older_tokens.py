"""Older-token recorder: universe selection, row shape and the store."""
from __future__ import annotations

import sqlite3
import time
from calendar import timegm

from solana_launch_guard.older_tokens import TickStore, created_epoch, select_older, tick_row

NOW = 2_000_000_000.0


def _iso(seconds_ago):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - seconds_ago))


def _token(mint="M", age_hours=48, liquidity=80_000, price=1.5, **extra):
    row = {"id": mint, "symbol": mint, "usdPrice": price, "mcap": 5e6, "liquidity": liquidity,
           "holderCount": 900, "organicScore": 55.0, "firstPool": {"createdAt": _iso(age_hours * 3600)},
           "stats5m": {"priceChange": 0.4, "buyVolume": 100, "sellVolume": 50},
           "stats1h": {"priceChange": -1.2, "buyVolume": 900, "sellVolume": 700, "numTraders": 120},
           "stats24h": {"priceChange": 6.0, "buyVolume": 9000, "sellVolume": 8000}}
    row.update(extra)
    return row


def test_created_epoch_reads_the_iso_timestamp():
    assert created_epoch({"firstPool": {"createdAt": "2026-10-08T12:00:00Z"}}) == timegm((2026, 10, 8, 12, 0, 0))
    assert created_epoch({"createdAt": "2026-10-08T12:00:00.123Z"}) == timegm((2026, 10, 8, 12, 0, 0))
    assert created_epoch({}) is None and created_epoch({"createdAt": "nonsense"}) is None


def test_the_universe_keeps_old_liquid_tokens_and_drops_the_rest():
    lists = {"toptraded/1h": [_token("OLD"), _token("YOUNG", age_hours=2), _token("THIN", liquidity=9_000),
                              _token("USDC", **{"id": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"}),
                              _token("WSOL", **{"id": "So11111111111111111111111111111111111111112"}),
                              _token("NOPRICE", price=0),
                              _token("STABLE", price=0.9996, stats24h={"priceChange": 0.02}),
                              _token("MOVER", price=1.0, stats24h={"priceChange": 8.0}), {"id": "NOAGE", "usdPrice": 1, "liquidity": 1e6}],
             "toptrending/1h": [_token("OLD"), _token("OTHER")]}
    chosen = select_older(lists, NOW, min_age_hours=6, min_liquidity=50_000)
    assert set(chosen) == {"OLD", "OTHER", "MOVER", "So11111111111111111111111111111111111111112"}          # a $1 token that moves is kept, a flat one is a stablecoin
    assert chosen["OLD"][1] == "toptraded/1h,toptrending/1h" and chosen["OTHER"][1] == "toptrending/1h"


def test_a_row_carries_price_stats_and_the_lists():
    row = tick_row(_token("OLD"), NOW, "toptraded/1h")
    assert row[1:4] == ("OLD", "OLD", 1.5) and row[6:8] == (900, 55.0)
    assert row[8:11] == (0.4, -1.2, 6.0) and row[11:14] == (150.0, 1600.0, 17000.0)
    assert row[14] == 120 and row[15] == "toptraded/1h" and len(row) == 16
    sparse = tick_row({"id": "S", "usdPrice": 2.0}, NOW, "x")
    assert sparse[8:15] == (None,) * 7


def test_the_store_writes_and_prunes(tmp_path):
    store = TickStore(tmp_path / "o.db")
    assert store.add([tick_row(_token("A"), NOW - 100, "x"), tick_row(_token("B"), NOW, "x")]) == 2
    assert store.add([]) == 0
    store.prune(NOW - 50)
    assert sqlite3.connect(tmp_path / "o.db").execute("SELECT mint FROM older_ticks").fetchall() == [("B",)]
