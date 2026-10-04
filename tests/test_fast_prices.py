from __future__ import annotations

import sqlite3
import time
import urllib.error

import pytest
from solana_launch_guard.fast_prices import (
    FastPriceStore,
    next_interval,
    parse_rows,
    run_cycle,
    select_mints,
)
from solana_launch_guard.pool_pin import PoolPinner

NOW = 1_800_000_000.0


def _cand(mint, age_minutes):
    return {"mint": mint, "pair_created_at_ms": (NOW - age_minutes * 60) * 1000}


def _pair(mint, price, pair="P1", liq=50000, buys=10, sells=5):
    return {"chainId": "solana", "baseToken": {"address": mint}, "pairAddress": pair,
            "priceUsd": str(price), "liquidity": {"usd": liq}, "pairCreatedAt": 1,
            "volume": {"m5": 1234.5}, "txns": {"m5": {"buys": buys, "sells": sells}},
            "priceChange": {"m5": 3.2}}


def test_select_mints_keeps_young_unique_and_capped():
    snap = {"candidates": [_cand("A", 5), _cand("OLD", 600), {"mint": "NOAGE"}],
            "tracked_candidates": [_cand("A", 5), _cand("B", 40), _cand("C", 59.9),
                                   _cand("D", 61)]}
    assert select_mints(snap, ["HELD"], NOW, max_age_minutes=60, cap=10) == [
        "HELD", "A", "B", "C"]
    assert select_mints(snap, ["HELD"], NOW, max_age_minutes=60, cap=2) == ["HELD", "A"]
    assert select_mints({}, [], NOW, max_age_minutes=60, cap=5) == []


def test_parse_rows_fields_and_pool_pinning():
    pinner = PoolPinner()
    rows = parse_rows([_pair("A", 1.5)], ["A", "MISSING"], pinner, at=NOW, latency_ms=80)
    assert set(rows) == {"A"}
    row = rows["A"]
    assert row[0] == NOW and row[1] == 80 and row[2] == "A" and row[3] == "P1"
    assert row[4] == 1.5 and row[5] == 50000 and row[6] == 1234.5
    assert row[7] == 10 and row[8] == 5 and row[9] == 3.2
    # a thin side pool at another price does not replace the pinned deep pool
    rows = parse_rows([_pair("A", 9.0, pair="SIDE", liq=100), _pair("A", 1.6)],
                      ["A"], pinner, at=NOW + 5, latency_ms=80)
    assert rows["A"][3] == "P1" and rows["A"][4] == 1.6
    # nothing usable -> no row
    assert parse_rows([{"chainId": "solana"}, "x", _pair("A", 0)], ["A"],
                      PoolPinner(), at=NOW, latency_ms=1) == {}
    assert parse_rows(None, ["A"], PoolPinner(), at=NOW, latency_ms=1) == {}


def test_store_writes_changes_and_heartbeats_only(tmp_path):
    store = FastPriceStore(tmp_path / "fast.db")
    row = lambda at, price: (at, 50.0, "A", "P1", price, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0)
    assert store.add([row(NOW, 1.0)], 30) == 1
    assert store.add([row(NOW + 5, 1.0)], 30) == 0          # unchanged, within heartbeat
    assert store.add([row(NOW + 10, 1.1)], 30) == 1         # price changed
    assert store.add([row(NOW + 45, 1.1)], 30) == 1         # heartbeat elapsed
    count = sqlite3.connect(tmp_path / "fast.db").execute(
        "select count(*) from fast_prices").fetchone()[0]
    assert count == 3
    assert store.prune(NOW + 20) == 2
    store.close()


class _Fetcher:
    def __init__(self, payloads):
        self.payloads, self.calls = list(payloads), []

    def fetch(self, mints):
        self.calls.append(list(mints))
        payload = self.payloads.pop(0)
        if isinstance(payload, Exception):
            raise payload
        return payload


def test_run_cycle_batches_by_thirty_and_records_latency(tmp_path):
    store = FastPriceStore(tmp_path / "fast.db")
    mints = [f"M{i}" for i in range(35)]
    fetcher = _Fetcher([[_pair(m, 1.0) for m in mints[:30]],
                        [_pair(m, 1.0) for m in mints[30:]]])
    ticks = iter(range(100))
    stored = run_cycle(store, fetcher, PoolPinner(), mints, heartbeat_seconds=30,
                       clock=lambda: float(next(ticks)))
    assert stored == 35 and [len(c) for c in fetcher.calls] == [30, 5]
    latency = store.db.execute("select distinct latency_ms from fast_prices").fetchall()
    assert latency == [(1000.0,)]


def test_a_429_propagates_so_the_loop_can_back_off(tmp_path):
    store = FastPriceStore(tmp_path / "fast.db")
    err = urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
    with pytest.raises(urllib.error.HTTPError):
        run_cycle(store, _Fetcher([err]), PoolPinner(), ["A"], heartbeat_seconds=30)


def test_next_interval_doubles_to_a_cap_and_resets():
    assert next_interval(5, 5, rate_limited=True) == 10
    assert next_interval(10, 5, rate_limited=True) == 20
    assert next_interval(40, 5, rate_limited=True) == 60
    assert next_interval(60, 5, rate_limited=True) == 60
    assert next_interval(60, 5, rate_limited=False) == 5
