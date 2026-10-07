"""The books read the recorder's latest Jupiter prices before polling Jupiter themselves."""
from __future__ import annotations

import asyncio
import time

import pytest
from solana_launch_guard import jupiter_quotes
from solana_launch_guard.fast_prices import FastPriceStore, fresh_prices, next_interval
from solana_launch_guard.jupiter_quotes import JupiterQuotes, jupiter_prices

M1, M2 = "A" * 44, "B" * 44


def _store(tmp_path):
    return FastPriceStore(tmp_path / "fast.db")


def _row(mint, price, at):
    return (at, 50.0, mint, price, None)


def test_every_poll_updates_the_latest_price_even_when_nothing_changed(tmp_path):
    store = _store(tmp_path)
    now = time.time()
    store.add([_row(M1, 1.0, now - 20)], heartbeat_seconds=30)
    store.add([_row(M1, 1.0, now - 2)], heartbeat_seconds=30)       # same price, heartbeat not due: no history row
    rows = store.db.execute("SELECT COUNT(*) FROM jup_prices WHERE mint=?", (M1,)).fetchone()[0]
    assert rows == 1
    assert fresh_prices(tmp_path / "fast.db", [M1], now=now, max_age_seconds=8) == {M1: 1.0}


def test_fresh_prices_ignores_old_rows_missing_mints_and_a_missing_file(tmp_path):
    store = _store(tmp_path)
    now = time.time()
    store.add([_row(M1, 1.0, now - 3), _row(M2, 2.0, now - 40)], heartbeat_seconds=30)
    got = fresh_prices(tmp_path / "fast.db", [M1, M2, "C" * 44], now=now, max_age_seconds=8)
    assert got == {M1: 1.0}
    assert fresh_prices(tmp_path / "missing.db", [M1], now=now, max_age_seconds=8) == {}
    assert fresh_prices(tmp_path / "fast.db", [M1], now=now, max_age_seconds=0) == {}      # off


def test_the_default_window_comes_from_the_environment(tmp_path, monkeypatch):
    store = _store(tmp_path)
    now = time.time()
    store.add([_row(M1, 1.0, now - 12)], heartbeat_seconds=30)
    assert fresh_prices(tmp_path / "fast.db", [M1], now=now) == {}                        # default 8 s
    monkeypatch.setenv("SHARED_PRICE_MAX_AGE_SECONDS", "15")
    assert fresh_prices(tmp_path / "fast.db", [M1], now=now) == {M1: 1.0}


class _Fetcher:
    def __init__(self, prices):
        self.prices = prices
        self.asked = []

    def fetch(self, mints):
        self.asked.append(list(mints))
        return {m: {"usdPrice": p, "blockId": 1} for m, p in self.prices.items() if m in mints}


def test_the_books_use_the_shared_price_and_only_ask_jupiter_for_the_rest(tmp_path, monkeypatch):
    store = _store(tmp_path)
    store.add([_row(M1, 1.0, time.time() - 2)], heartbeat_seconds=30)
    monkeypatch.setenv("FAST_PRICES_DB", str(tmp_path / "fast.db"))
    fetcher = _Fetcher({M2: 2.0})
    quotes = asyncio.run(JupiterQuotes(fetcher).quotes([M1, M2]))
    assert quotes[M1]["price"] == 1.0 and quotes[M2]["price"] == 2.0
    assert fetcher.asked == [[M2]]                                   # M1 came from the recorder


def test_no_jupiter_call_at_all_when_everything_is_shared(tmp_path, monkeypatch):
    store = _store(tmp_path)
    now = time.time()
    store.add([_row(M1, 1.0, now - 1), _row(M2, 2.0, now - 1)], heartbeat_seconds=30)
    monkeypatch.setenv("FAST_PRICES_DB", str(tmp_path / "fast.db"))
    fetcher = _Fetcher({})
    quotes = asyncio.run(JupiterQuotes(fetcher).quotes([M1, M2]))
    assert set(quotes) == {M1, M2} and fetcher.asked == []


def test_the_sync_helper_does_the_same(tmp_path, monkeypatch):
    store = _store(tmp_path)
    store.add([_row(M1, 1.0, time.time() - 1)], heartbeat_seconds=30)
    monkeypatch.setenv("FAST_PRICES_DB", str(tmp_path / "fast.db"))
    fetcher = _Fetcher({M2: 2.0})
    monkeypatch.setattr(jupiter_quotes, "_SYNC_FETCHER", fetcher)
    assert jupiter_prices([M1, M2]) == {M1: 1.0, M2: 2.0}
    assert fetcher.asked == [[M2]]


def test_a_failing_jupiter_still_returns_the_shared_prices(tmp_path, monkeypatch):
    store = _store(tmp_path)
    store.add([_row(M1, 1.0, time.time() - 1)], heartbeat_seconds=30)
    monkeypatch.setenv("FAST_PRICES_DB", str(tmp_path / "fast.db"))

    class Boom:
        def fetch(self, mints):
            raise OSError("429")

    monkeypatch.setattr(jupiter_quotes, "_SYNC_FETCHER", Boom())
    assert jupiter_prices([M1, M2]) == {M1: 1.0}


def test_the_backoff_after_a_429_is_capped_at_twenty_seconds():
    interval = 5.0
    for _ in range(6):
        interval = next_interval(interval, 5.0, rate_limited=True)
    assert interval == pytest.approx(20.0)


def test_the_recorder_tracks_every_books_holdings():
    from solana_launch_guard.position_quotes import BOOKS
    names = {name for name, _ in BOOKS}
    assert {"YOUNG_GUARD_BOOK_PATH", "YOUNG_REBUY_BOOK_PATH", "COPY_LOWLIQ_BOOK_PATH",
            "AGENT_CAPITAL_PATH"} <= names
