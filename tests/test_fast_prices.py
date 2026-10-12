from __future__ import annotations

import sqlite3
import urllib.error

import pytest
from solana_launch_guard.fast_prices import (
    FastPriceStore,
    next_interval,
    parse_rows,
    recent_graduated_mints,
    recent_leader_mints,
    recently_traded_mints,
    run_cycle,
    select_mints,
)

NOW = 1_800_000_000.0


def _cand(mint, age_minutes):
    return {"mint": mint, "pair_created_at_ms": (NOW - age_minutes * 60) * 1000}


def _price(mint, price, block=111):
    return {mint: {"usdPrice": price, "blockId": block, "decimals": 6}}


def test_select_mints_keeps_young_unique_and_capped():
    snap = {"candidates": [_cand("A", 5), _cand("OLD", 600), {"mint": "NOAGE"}],
            "tracked_candidates": [_cand("A", 5), _cand("B", 40), _cand("C", 59.9),
                                   _cand("D", 61)]}
    assert select_mints(snap, ["HELD"], NOW, max_age_minutes=60, cap=10) == [
        "HELD", "A", "B", "C"]
    assert select_mints(snap, ["HELD"], NOW, max_age_minutes=60, cap=2) == ["HELD", "A"]
    assert select_mints({}, [], NOW, max_age_minutes=60, cap=5) == []


def test_parse_rows_fields_and_unpriced_mints():
    payload = {**_price("A", 1.5, 42), "NULLED": None, "BAD": {"usdPrice": "x"},
               "ZERO": {"usdPrice": 0}, "NAN": {"usdPrice": float("nan")}}
    rows = parse_rows(payload, ["A", "MISSING", "NULLED", "BAD", "ZERO", "NAN"],
                      at=NOW, latency_ms=80)
    assert rows == {"A": (NOW, 80, "A", 1.5, 42)}
    assert parse_rows({"A": {"usdPrice": 2}}, ["A"], at=NOW, latency_ms=1)["A"][4] is None
    assert parse_rows(None, ["A"], at=NOW, latency_ms=1) == {}
    assert parse_rows([], ["A"], at=NOW, latency_ms=1) == {}


def test_store_writes_changes_and_heartbeats_only(tmp_path):
    store = FastPriceStore(tmp_path / "fast.db")
    row = lambda at, price: (at, 50.0, "A", price, 7)
    assert store.add([row(NOW, 1.0)], 30) == 1
    assert store.add([row(NOW + 5, 1.0)], 30) == 0          # unchanged, within heartbeat
    assert store.add([row(NOW + 10, 1.1)], 30) == 1         # price changed
    assert store.add([row(NOW + 45, 1.1)], 30) == 1         # heartbeat elapsed
    count = sqlite3.connect(tmp_path / "fast.db").execute(
        "select count(*) from jup_prices").fetchone()[0]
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


def test_run_cycle_batches_by_fifty_and_records_latency(tmp_path):
    store = FastPriceStore(tmp_path / "fast.db")
    mints = [f"M{i}" for i in range(55)]
    fetcher = _Fetcher([{m: {"usdPrice": 1.0} for m in mints[:50]},
                        {m: {"usdPrice": 1.0} for m in mints[50:]}])
    ticks = iter(range(100))
    stored = run_cycle(store, fetcher, mints, heartbeat_seconds=30,
                       clock=lambda: float(next(ticks)))
    assert stored == 55 and [len(c) for c in fetcher.calls] == [50, 5]
    latency = store.db.execute("select distinct latency_ms from jup_prices").fetchall()
    assert latency == [(1000.0,)]


def test_a_429_propagates_so_the_loop_can_back_off(tmp_path):
    store = FastPriceStore(tmp_path / "fast.db")
    err = urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
    with pytest.raises(urllib.error.HTTPError):
        run_cycle(store, _Fetcher([err]), ["A"], heartbeat_seconds=30)


def test_next_interval_doubles_to_a_cap_and_resets():
    assert next_interval(5, 5, rate_limited=True) == 10
    assert next_interval(10, 5, rate_limited=True) == 20
    assert next_interval(20, 5, rate_limited=True) == 20      # capped at 20 s (it was 60)
    assert next_interval(40, 5, rate_limited=True) == 20
    assert next_interval(20, 5, rate_limited=False) == 5


def test_recently_traded_mints(tmp_path):
    import json as _json
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 10, 5, 12, 0, tzinfo=UTC)
    iso = lambda ago: (now - timedelta(minutes=ago)).isoformat()
    book = tmp_path / "book.json"
    book.write_text(_json.dumps({"agents": {
        "a": {"completed_trades": [
            {"mint": "OLD", "closed_at": iso(600)},
            {"mint": "RECENT", "closed_at": iso(30)},
            {"mint": "NEWEST", "closed_at": iso(5)},
            {"mint": "RECENT", "closed_at": iso(200)},
            {"mint": "BADTIME", "closed_at": "garbage"}, {"closed_at": iso(1)}]},
        "b": {"completed_trades": [{"mint": "OTHER", "closed_at": iso(100)}]}}}))
    got = recently_traded_mints([book, tmp_path / "missing.json"], now.timestamp(), 6)
    assert got == ["NEWEST", "RECENT", "OTHER"]            # most recent first, no duplicates
    assert recently_traded_mints([book], now.timestamp(), 0.1) == ["NEWEST"]
    assert recently_traded_mints([book], now.timestamp(), 0) == []   # off


def test_recent_graduated_mints_reads_the_log_within_the_window(tmp_path):
    import json
    log = tmp_path / "grad.jsonl"
    rows = [{"at": NOW - 3000, "mint": "OLD"}, {"at": NOW - 600, "mint": "MID"},
            {"at": NOW - 60, "mint": "NEW"}, {"at": NOW - 30, "mint": "NEW"}]
    log.write_text("\n".join([json.dumps(r) for r in rows] + ["not json", ""]) + "\n")
    assert recent_graduated_mints(log, NOW, 30) == ["NEW", "MID"]          # newest first, deduped
    assert recent_graduated_mints(log, NOW, 5) == ["NEW"]
    assert recent_graduated_mints(log, NOW, 0) == []                        # off
    assert recent_graduated_mints(tmp_path / "missing.jsonl", NOW, 30) == []


def test_recent_graduated_mints_ignores_malformed_rows(tmp_path):
    import json
    log = tmp_path / "grad.jsonl"
    log.write_text("\n".join([json.dumps({"at": NOW - 10}), json.dumps({"mint": "X"}),
                              json.dumps({"at": "x", "mint": "Y"}),
                              json.dumps({"at": NOW - 20, "mint": "OK"})]) + "\n")
    assert recent_graduated_mints(log, NOW, 30) == ["OK"]


def test_recent_leader_mints_reads_the_leader_log(tmp_path):
    import json
    from datetime import datetime
    log = tmp_path / "leaders.jsonl"
    def row(minutes_ago, mint):
        return json.dumps({"at": datetime.fromtimestamp(NOW - minutes_ago * 60).astimezone().isoformat(),
                           "mint": mint})
    log.write_text("\n".join([row(300, "OLD"), row(40, "MID"), row(5, "NEW"), row(1, "NEW"), "junk"]) + "\n")
    assert recent_leader_mints(log, NOW, 60) == ["NEW", "MID"]
    assert recent_leader_mints(log, NOW, 10) == ["NEW"]
    assert recent_leader_mints(log, NOW, 0) == []
    assert recent_leader_mints(tmp_path / "none.jsonl", NOW, 60) == []


def test_history_never_crowds_out_the_board_or_new_graduations():
    snap = {"candidates": [{"mint": "BOARD", "pair_created_at_ms": (NOW - 300) * 1000}]}
    sold = [f"SOLD{i}" for i in range(90)]                        # grad-take's recently traded tokens
    chosen = select_mints(snap, ["HELD", "NEWGRAD"], NOW, max_age_minutes=60, cap=60, after=sold)
    assert chosen[:3] == ["HELD", "NEWGRAD", "BOARD"]
    assert len(chosen) == 60 and chosen[3:] == sold[:57]
    assert select_mints({}, ["A"], NOW, max_age_minutes=60, cap=5, after=["A", "B"]) == ["A", "B"]


def test_the_recorder_fetcher_uses_the_keyed_endpoint_only_when_asked(monkeypatch):
    from solana_launch_guard import fast_prices as fp

    monkeypatch.setenv("JUPITER_API_KEY", "SECRET")
    seen = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"{}"

    def fake_open(request, timeout, context):
        seen["url"], seen["key"] = request.full_url, request.headers.get("X-api-key")
        return Resp()

    monkeypatch.setattr(fp.urllib.request, "urlopen", fake_open)
    fp.BatchFetcher().fetch(["M"])
    assert seen["url"].startswith("https://lite-api.jup.ag/") and seen["key"] is None          # books and the default: keyless
    fp.BatchFetcher(use_key=True).fetch(["M"])
    assert seen["url"].startswith("https://api.jup.ag/") and seen["key"] == "SECRET"
