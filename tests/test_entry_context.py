from __future__ import annotations

import asyncio
import json
import sqlite3
import time

import pytest
from solana_launch_guard.entry_context import (
    VenueLookup,
    change_over_last_minute,
    entry_premium,
    first_seen_minutes,
    is_graduated,
    latest_volume_m5,
    pick_preferring_graduated,
    recent_volatility,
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


def _fast_db(path, rows):
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE jup_prices (at REAL, latency_ms REAL, mint TEXT, "
                       "price REAL, block_id INT)")
    connection.executemany("INSERT INTO jup_prices VALUES (?,?,?,?,NULL)",
                           [(at, 50.0, mint, price) for at, mint, price in rows])
    connection.commit()
    connection.close()


def test_change_over_the_last_minute(tmp_path):
    now = 10_000.0
    db = tmp_path / "fast.db"
    _fast_db(db, [(now - 100, "A", 1.00), (now - 62, "A", 1.00), (now - 30, "A", 1.05),
                  (now - 3, "A", 1.10), (now - 2, "STALE", 1.0), (now - 90, "STALE", 1.0)])
    assert change_over_last_minute(db, "A", now) == pytest.approx(10.0)
    assert change_over_last_minute(db, "NOPE", now) is None
    assert change_over_last_minute(tmp_path / "missing.db", "A", now) is None
    # latest reading older than 20 s: not a fresh enough reading
    assert change_over_last_minute(db, "A", now + 30) is None
    # a reading far older than the window start is not used as "a minute ago"
    _fast_db(tmp_path / "old.db", [(now - 400, "B", 1.0), (now - 3, "B", 1.2)])
    assert change_over_last_minute(tmp_path / "old.db", "B", now) is None


def test_latest_volume_m5(tmp_path):
    now = 10_000.0
    db = tmp_path / "lg.db"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE board_samples (at REAL, chain TEXT, mint TEXT, "
                       "price REAL, volume_m5_usd REAL, buys_m5 INT, sells_m5 INT, "
                       "liquidity_usd REAL)")
    connection.executemany(
        "INSERT INTO board_samples VALUES (?, 'solana', ?, 1.0, ?, 1, 1, 1000)",
        [(now - 200, "A", 111.0), (now - 40, "A", 267_000.4), (now - 500, "OLD", 5.0)])
    connection.commit()
    connection.close()
    assert latest_volume_m5(db, "A", now) == pytest.approx(267_000.4)
    assert latest_volume_m5(db, "OLD", now) is None           # sampled too long ago
    assert latest_volume_m5(db, "NOPE", now) is None
    assert latest_volume_m5(tmp_path / "missing.db", "A", now) is None


def test_record_entry_includes_the_two_new_fields(tmp_path):
    now = time.time()
    fast = tmp_path / "fast.db"
    _fast_db(fast, [(now - 61, "A", 1.0), (now - 2, "A", 1.09)])
    board = tmp_path / "lg.db"
    connection = sqlite3.connect(board)
    connection.execute("CREATE TABLE board_samples (at REAL, chain TEXT, mint TEXT, "
                       "price REAL, volume_m5_usd REAL, buys_m5 INT, sells_m5 INT, "
                       "liquidity_usd REAL)")
    connection.execute("INSERT INTO board_samples VALUES (?, 'solana', 'A', 1.0, "
                       "152000.0, 1, 1, 1000)", (now - 20,))
    connection.commit()
    connection.close()
    line = record_entry(tmp_path / "ctx.jsonl", "young-big-v1", {"mint": "A"},
                        db_path=board, fast_db_path=fast, now=now)
    assert line["chg_60s_pct"] == pytest.approx(9.0, abs=0.1)
    assert line["volume_m5_usd"] == 152000
    missing = record_entry(tmp_path / "ctx.jsonl", "x", {"mint": "B"},
                           db_path=tmp_path / "none.db", fast_db_path=tmp_path / "none2.db",
                           now=now)
    assert missing["chg_60s_pct"] is None and missing["volume_m5_usd"] is None


def test_recent_volatility(tmp_path):
    now = 10_000.0
    db = tmp_path / "fast.db"
    calm = [(now - 30 + 5 * i, "CALM", 1.0 + 0.001 * (i % 2)) for i in range(7)]
    wild = [(now - 30 + 5 * i, "WILD", p) for i, p in enumerate(
        [1.0, 1.2, 0.9, 1.25, 0.8, 1.1, 0.7])]
    few = [(now - 10, "FEW", 1.0), (now - 5, "FEW", 1.5)]
    _fast_db(db, calm + wild + few)
    assert recent_volatility(db, "CALM", now) < 0.5
    assert recent_volatility(db, "WILD", now) > 15
    assert recent_volatility(db, "FEW", now) is None             # under 5 readings: unknown
    assert recent_volatility(db, "NOPE", now) is None
    assert recent_volatility(tmp_path / "missing.db", "WILD", now) is None
    assert recent_volatility(db, "WILD", now + 600) is None       # nothing in that window


def test_record_entry_includes_the_volatility(tmp_path):
    now = time.time()
    fast = tmp_path / "fast.db"
    _fast_db(fast, [(now - 30 + 5 * i, "A", p) for i, p in enumerate(
        [1.0, 1.3, 0.9, 1.2, 0.8, 1.1, 0.7])])
    line = record_entry(tmp_path / "ctx.jsonl", "momentum-take-v1", {"mint": "A"},
                        db_path=tmp_path / "none.db", fast_db_path=fast, now=now)
    assert line["vol_30s_pct"] is not None and line["vol_30s_pct"] > 15


def test_entry_premium(tmp_path):
    now = 10_000.0
    db = tmp_path / "fast.db"
    # prior readings around 1.00 (median of all but the newest = 1.00), newest 1.30
    rows = [(now - 30 + 5 * i, "A", p) for i, p in enumerate([1.0, 0.98, 1.02, 1.0, 1.01, 1.3])]
    few = [(now - 10, "FEW", 1.0), (now - 5, "FEW", 1.2)]
    _fast_db(db, rows + few)
    assert entry_premium(db, "A", 1.30, now) == pytest.approx(30.0, abs=0.5)
    assert entry_premium(db, "A", 0.95, now) == pytest.approx(-5.0, abs=0.5)
    assert entry_premium(db, "FEW", 1.2, now) is None            # under 5 readings
    assert entry_premium(db, "NOPE", 1.0, now) is None
    assert entry_premium(tmp_path / "missing.db", "A", 1.0, now) is None
    assert entry_premium(db, "A", 0.0, now) is None


# --- exit context ---------------------------------------------------------------

def _exit_dbs(tmp_path, opened, closed, mint="X" * 44):
    board = tmp_path / "board.db"
    c = sqlite3.connect(board)
    c.execute("CREATE TABLE board_samples (at REAL, chain TEXT, mint TEXT, price REAL, "
              "volume_m5_usd REAL, buys_m5 INT, sells_m5 INT, liquidity_usd REAL)")
    c.execute("INSERT INTO board_samples VALUES (?, 'solana', ?, 1.0, 5000, 90, 70, 20000)",
              (opened + 2, mint))
    c.execute("INSERT INTO board_samples VALUES (?, 'solana', ?, 0.8, 9000, 120, 190, 15000)",
              (closed - 3, mint))
    c.commit(); c.close()
    fast = tmp_path / "fast.db"
    c = sqlite3.connect(fast)
    c.execute("CREATE TABLE jup_prices (at REAL, latency_ms REAL, mint TEXT, price REAL, block_id INT)")
    for i, price in enumerate((1.0, 1.01, 1.02, 0.82)):
        c.execute("INSERT INTO jup_prices VALUES (?, 50, ?, ?, NULL)", (opened + 5 * i, mint, price))
    c.commit(); c.close()
    return board, fast


def test_record_exit_describes_the_dump(tmp_path):
    from datetime import datetime, timezone

    from solana_launch_guard.entry_context import record_exit
    opened = time.time() - 60
    closed = opened + 20
    board, fast = _exit_dbs(tmp_path, opened, closed)
    review = {
        "mint": "X" * 44, "state": "EXIT", "reasons": ["return -18.00%", "hard stop"],
        "liquidity_usd": 15000, "post_entry_peak": 1.02,
        "fill": {"mint": "X" * 44, "return_pct": -18.0, "holding_seconds": 20,
                 "entry_price": 1.0,
                 "opened_at": datetime.fromtimestamp(opened, timezone.utc).isoformat(),
                 "closed_at": datetime.fromtimestamp(closed, timezone.utc).isoformat()},
    }
    out = tmp_path / "exits.jsonl"
    line = record_exit(out, "young-big-v1", review, db_path=board, fast_db_path=fast)
    assert line["reason"] == "hard stop" and line["return_pct"] == -18.0
    assert line["peak_gain_pct"] == 2.0
    assert (line["liquidity_entry_usd"], line["liquidity_exit_usd"]) == (20000, 15000)
    assert line["liquidity_change_pct"] == -25.0
    assert (line["buys_m5_exit"], line["sells_m5_exit"]) == (120, 190)
    assert line["path_5s"][0] == [0.0, 0.0] and line["path_5s"][-1][1] == -18.0
    assert json.loads(out.read_text())["agent"] == "young-big-v1"


def test_record_exit_never_raises_and_skips_a_review_without_a_fill(tmp_path):
    from solana_launch_guard.entry_context import record_exit
    assert record_exit(tmp_path / "e.jsonl", "a", {"mint": "M", "state": "HOLD"}) is None
    line = record_exit(tmp_path / "e.jsonl", "a", {
        "mint": "M", "state": "EXIT", "reasons": [],
        "fill": {"opened_at": "2026-10-05T10:00:00+00:00",
                 "closed_at": "2026-10-05T10:00:30+00:00", "entry_price": 1.0,
                 "return_pct": -3, "holding_seconds": 30}},
        db_path=tmp_path / "nope.db", fast_db_path=tmp_path / "nope2.db")
    assert line is not None and line["path_5s"] == [] and line["liquidity_entry_usd"] is None


def test_record_exit_prefers_the_entry_pool_the_book_passes(tmp_path):
    from solana_launch_guard.entry_context import record_exit
    line = record_exit(tmp_path / "e.jsonl", "grad-take-v1", {
        "mint": "M", "state": "EXIT", "reasons": ["take"], "entry_liquidity_usd": 52000.0,
        "fill": {"opened_at": "2026-10-05T10:00:00+00:00",
                 "closed_at": "2026-10-05T10:01:00+00:00", "entry_price": 1.0,
                 "return_pct": 4.0, "holding_seconds": 60}},
        db_path=tmp_path / "nope.db", fast_db_path=tmp_path / "nope2.db")
    assert line["liquidity_entry_usd"] == 52000


def test_a_leader_entry_records_the_buy_value_even_without_usdc(tmp_path):
    from types import SimpleNamespace

    from solana_launch_guard.entry_context import record_leader_entry
    trade = SimpleNamespace(mint="M" * 44, token_delta=1000.0)
    quote = SimpleNamespace(symbol="MMM", price_usd=0.05, pair_created_at_ms=None, liquidity_usd=9000.0,
                            market_cap_usd=50000.0, price_change_m5_pct=3.0, volume_m5_usd=100.0,
                            volume_h1_usd=1000.0, volume_h24_usd=9000.0, buys_m5=5, sells_m5=2,
                            buys_h1=40, sells_h1=30)
    out = tmp_path / "leaders.jsonl"
    line = record_leader_entry(out, "Rowdy", trade, quote, spent_usd=0.0, value_usd=50.0)
    assert line["spent_usd"] is None and line["value_usd"] == 50.0
    assert line["fill_price_usd"] is None                       # no USDC spend, so no measured fill
    assert record_leader_entry(out, "Rowdy", trade, None)["value_usd"] is None


def _gap_db(tmp_path, stored, latest):
    import sqlite3

    db = tmp_path / "fast.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jup_prices (at REAL, latency_ms REAL, mint TEXT, price REAL, block_id INTEGER)")
    con.execute("CREATE TABLE jup_latest (mint TEXT PRIMARY KEY, at REAL NOT NULL, price REAL NOT NULL)")
    con.executemany("INSERT INTO jup_prices VALUES (?, 0, 'M', ?, 0)", stored)
    if latest:
        con.execute("INSERT INTO jup_latest VALUES ('M', ?, ?)", latest)
    con.commit()
    con.close()
    return db


def test_a_calm_polled_token_reads_as_flat_not_unknown(tmp_path):
    from solana_launch_guard.entry_context import change_over_last_minute, entry_premium, recent_volatility

    now = 10_000.0
    # one stored row 70 s ago and a heartbeat 40 s ago: the price never moved; the recorder polled it 3 s ago
    db = _gap_db(tmp_path, [(now - 70, 1.0), (now - 40, 1.0)], (now - 3, 1.0))
    assert recent_volatility(db, "M", now) == 0.0
    assert change_over_last_minute(db, "M", now) == 0.0
    assert entry_premium(db, "M", 1.0, now) == 0.0
    assert round(entry_premium(db, "M", 1.05, now), 2) == 5.0                  # buying a 5% spike over a flat price


def test_a_token_the_recorder_is_not_polling_stays_unreadable(tmp_path):
    from solana_launch_guard.entry_context import change_over_last_minute, entry_premium, recent_volatility

    now = 10_000.0
    stale = _gap_db(tmp_path, [(now - 70, 1.0), (now - 40, 1.0)], (now - 60, 1.0))      # last poll a minute ago
    assert recent_volatility(stale, "M", now) is None
    assert entry_premium(stale, "M", 1.0, now) is None
    assert change_over_last_minute(stale, "M", now) is None
    (tmp_path / "empty").mkdir()
    none = _gap_db(tmp_path / "empty", [], None)
    assert recent_volatility(none, "M", now) is None


def test_a_moving_token_still_shows_its_volatility(tmp_path):
    from solana_launch_guard.entry_context import recent_volatility

    now = 10_000.0
    stored = [(now - 70, 1.00), (now - 33, 1.00), (now - 28, 1.10), (now - 23, 1.00), (now - 18, 1.12), (now - 13, 1.00),
              (now - 8, 1.10), (now - 3, 1.00)]
    db = _gap_db(tmp_path, stored, (now - 2, 1.00))
    assert recent_volatility(db, "M", now) > 5.0


def test_flow_fields_come_from_jupiters_five_minute_stats_and_never_raise(tmp_path):
    from solana_launch_guard.entry_context import jupiter_flow_fields, record_entry

    rows = [{"id": "M", "holderCount": 321, "liquidity": 54321.7,
             "stats5m": {"numTraders": 40, "numBuys": 30, "numSells": 10, "numNetBuyers": 12, "buyVolume": 4567.8}}]
    flow = jupiter_flow_fields("M", fetch=lambda url: rows)
    assert flow == {"flow_traders_5m": 40, "flow_buys_5m": 30, "flow_sells_5m": 10, "flow_net_buyers_5m": 12,
                    "flow_buy_volume_5m": 4568, "flow_buy_share": 0.75, "flow_holders": 321,
                    "flow_jup_liquidity_usd": 54322}
    assert jupiter_flow_fields("OTHER", fetch=lambda url: rows) == {}                  # not in the answer
    assert jupiter_flow_fields("M", fetch=lambda url: (_ for _ in ()).throw(OSError("down"))) == {}
    assert jupiter_flow_fields("M", fetch=lambda url: [{"id": "M"}])["flow_buy_share"] is None   # no stats yet
    path = tmp_path / "ctx.jsonl"
    line = record_entry(path, "young-big-v1", {"mint": "M", "symbol": "S"}, db_path=tmp_path / "x.db",
                        fast_db_path=tmp_path / "y.db", flow_fn=lambda mint: {"flow_buys_5m": 7})
    assert line["flow_buys_5m"] == 7 and json.loads(path.read_text())["flow_buys_5m"] == 7
    plain = record_entry(path, "young-big-v1", {"mint": "M"}, db_path=tmp_path / "x.db", fast_db_path=tmp_path / "y.db")
    assert "flow_buys_5m" not in plain                                                  # off unless a book asks for it
