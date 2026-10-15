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
           "stats5m": {"priceChange": 0.4, "buyVolume": 100, "sellVolume": 50, "numBuys": 12, "numSells": 5,
                       "numNetBuyers": 4, "numOrganicBuyers": 6, "numTraders": 15, "holderChange": 1.5,
                       "liquidityChange": -0.2},
           "stats1h": {"priceChange": -1.2, "buyVolume": 900, "sellVolume": 700, "numTraders": 120},
           "audit": {"topHoldersPercentage": 31.5, "mintAuthorityDisabled": True, "freezeAuthorityDisabled": False},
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
    assert row[14] == 120 and row[15] == "toptraded/1h" and len(row) == 30
    assert row[16:20] == (100, 50, 900, 700)                   # buy and sell dollar volume, 5 min and 1 h
    assert row[20:25] == (12, 5, 4, 6, 15)                      # buys, sells, net buyers, organic buyers, traders
    assert row[25:30] == (1.5, -0.2, 31.5, 1, 0)                # holder and liquidity change, top holders, authorities
    sparse = tick_row({"id": "S", "usdPrice": 2.0}, NOW, "x")
    assert sparse[8:15] == (None,) * 7 and sparse[16:] == (None,) * 14


def test_the_store_writes_and_prunes(tmp_path):
    store = TickStore(tmp_path / "o.db")
    assert store.add([tick_row(_token("A"), NOW - 100, "x"), tick_row(_token("B"), NOW, "x")]) == 2
    assert store.add([]) == 0
    store.prune(NOW - 50)
    assert sqlite3.connect(tmp_path / "o.db").execute("SELECT mint FROM older_ticks").fetchall() == [("B",)]


def test_an_old_database_gains_the_new_columns(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE older_ticks (at REAL NOT NULL, mint TEXT NOT NULL, symbol TEXT, price REAL, mcap REAL, "
                "liquidity REAL, holders INTEGER, organic REAL, chg5m REAL, chg1h REAL, chg24h REAL, vol5m REAL, "
                "vol1h REAL, vol24h REAL, traders1h INTEGER, src TEXT)")
    old.execute("INSERT INTO older_ticks VALUES (1, 'OLD', 'O', 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 'x')")
    old.commit()
    old.close()
    store = TickStore(path)                                       # migrates in place
    store.add([tick_row(_token("NEW"), NOW, "x")])
    rows = sqlite3.connect(path).execute("SELECT mint, buy_vol5m, mint_auth_off FROM older_ticks ORDER BY at").fetchall()
    assert rows == [("OLD", None, None), ("NEW", 100.0, 1)]


def test_old_rows_are_thinned_to_one_per_five_minutes_not_deleted(tmp_path):
    store = TickStore(tmp_path / "o.db")
    cols = "at, mint, price"
    for at in (0.0, 60.0, 120.0, 299.0, 300.0, 360.0, 10_000.0):
        store.db.execute(f"INSERT INTO older_ticks ({cols}) VALUES (?, ?, ?)", (at, "M", at))
    store.db.commit()
    assert store.thin(5_000.0) == 4                            # 0-300 s keeps 299 s, 300-600 s keeps 360 s
    left = [r[0] for r in store.db.execute("SELECT at FROM older_ticks ORDER BY at")]
    assert left == [299.0, 360.0, 10_000.0]                     # the newest row is untouched
    assert store.thin(5_000.0) == 0
