"""Pool tick recorder: pure parts (price, notification parsing, targets, store)."""
from __future__ import annotations

import json
import sqlite3

from solana_launch_guard.pool_ticks import (
    TickStore,
    held_grad_mints,
    price_sol,
    recorder_rpc_urls,
    vault_amount,
    watch_targets,
)


def test_the_recorder_can_use_its_own_rpc():
    shared = {"SOLANA_RPC_HTTP_URL": "https://shared.example", "SOLANA_RPC_WS_URL": "wss://shared.example/ws"}
    assert recorder_rpc_urls(shared) == ("https://shared.example", "wss://shared.example/ws")
    own = dict(shared, POOL_TICKS_RPC_HTTP_URL="https://public.example")
    assert recorder_rpc_urls(own) == ("https://public.example", "wss://public.example")   # never the shared socket
    own["POOL_TICKS_RPC_WS_URL"] = "wss://public.example/ws"
    assert recorder_rpc_urls(own) == ("https://public.example", "wss://public.example/ws")
    assert recorder_rpc_urls({}) == ("https://api.mainnet-beta.solana.com", "wss://api.mainnet-beta.solana.com")


def test_price_is_sol_over_tokens():
    assert price_sol(200_000_000, 80.0) == 80.0 / 200_000_000
    assert price_sol(0, 80.0) is None and price_sol(100.0, 0) is None


def test_a_vault_notification_is_parsed():
    note = {"jsonrpc": "2.0", "method": "accountNotification", "params": {
        "subscription": 7, "result": {"context": {"slot": 454648762}, "value": {"data": {"parsed": {
            "info": {"tokenAmount": {"uiAmount": 79.8}}}}}}}}
    assert vault_amount(note) == (7, 454648762, 79.8)
    assert vault_amount({"id": 1, "result": 7}) is None
    assert vault_amount({"params": {"subscription": "x", "result": {}}}) is None


def test_targets_cover_fitting_graduations_in_their_window_and_held_mints():
    grads = [(1000.0, "OLD"), (1900.0, "FIT"), (1900.0, "MISFIT"), (1990.0, "TOO_NEW")]
    fits = lambda mint, at: mint != "MISFIT"                      # noqa: E731
    targets = watch_targets(2000.0, grads, ["HELD"], fits, start_after=20, watch_for=720)
    assert targets == {"FIT": 1900 + 20 + 720, "HELD": 2060.0}   # OLD ended at 1740, TOO_NEW starts at 2010


def test_held_mints_come_from_both_books(tmp_path):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps({"agents": {"grad-take-v1": {"positions": {"M1": {}}}}}))
    b.write_text(json.dumps({"agents": {"grad-solo-v1": {"positions": {"M1": {}, "M2": {}}}}}))
    assert held_grad_mints([a, b, tmp_path / "missing.json"]) == ["M1", "M2"]


def test_the_store_batches_and_prunes(tmp_path):
    store = TickStore(tmp_path / "t.db")
    store.add((100.0, "M", 1, 2e8, 80.0, 4e-7))
    store.add((200.0, "M", 2, 2e8, 81.0, 4.05e-7))
    assert store.flush() == 2 and store.flush() == 0
    store.prune(150.0)
    rows = sqlite3.connect(tmp_path / "t.db").execute("SELECT at FROM pool_ticks").fetchall()
    assert rows == [(200.0,)]


def test_the_replay_sees_take_stop_and_drain():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "fast_exit_replay", Path(__file__).resolve().parent.parent / "scripts" / "fast_exit_replay.py")
    replay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(replay)
    up = [(0.0, 1.0, 80.0), (0.5, 1.02, 81.0), (1.0, 1.06, 83.0)]
    assert replay.replay(up, 0.0)[2] == "take"
    down = [(0.0, 1.0, 80.0), (0.5, 0.995, 79.8), (1.0, 0.98, 79.0)]
    assert replay.replay(down, 0.0)[2] == "stop"
    pull = [(0.0, 1.0, 80.0), (0.5, 1.0, 85.0), (1.0, 1.001, 77.0)]       # SOL out, price flat
    assert replay.replay(pull, 0.0)[2] != "drain" and replay.replay(pull, 0.0, drain=8)[2] == "drain"
    assert replay.replay([(0.0, 1.0, 80.0)], 0.0) is None


def test_vaults_come_from_the_migration_transaction():
    from solana_launch_guard.pool_ticks import WSOL_MINT, vaults_from_migration

    tx = {"transaction": {"message": {"accountKeys": [{"pubkey": "CREATOR", "signer": True}, "TOKENVAULT", "SOLVAULT", "OTHERATA"]}},
          "meta": {"postTokenBalances": [
              {"accountIndex": 1, "mint": "M", "owner": "POOL", "uiTokenAmount": {"uiAmount": 207_000_000}},
              {"accountIndex": 2, "mint": WSOL_MINT, "owner": "POOL", "uiTokenAmount": {"uiAmount": 85.0}},
              {"accountIndex": 3, "mint": "M", "owner": "CREATOR", "uiTokenAmount": {"uiAmount": 793_000_000}}]}}
    assert vaults_from_migration(tx, "M") == ("POOL", "TOKENVAULT", "SOLVAULT")
    assert vaults_from_migration(tx, "OTHER") is None                       # not this token
    assert vaults_from_migration({}, "M") is None


def test_the_migration_signature_is_read_from_the_graduation_log(tmp_path):
    import json

    from solana_launch_guard.pool_ticks import migration_signature

    log = tmp_path / "g.jsonl"
    log.write_text(json.dumps({"mint": "A", "signature": "sigA"}) + "\n" + json.dumps({"mint": "B", "signature": "sigB"}) + "\n")
    assert migration_signature(str(log), "B") == "sigB" and migration_signature(str(log), "C") is None
    assert migration_signature(str(tmp_path / "missing"), "A") is None


def test_the_opening_reading_gives_tokens_and_sol_in_the_pool():
    from solana_launch_guard.pool_ticks import opening_reading, price_sol

    class Rpc:
        def _call(self, method, params):
            assert method == "getMultipleAccounts" and params[0] == ["TV", "SV"]
            acct = lambda v: {"data": {"parsed": {"info": {"tokenAmount": {"uiAmount": v}}}}}
            return {"context": {"slot": 77}, "value": [acct(200_000_000.0), acct(240.0)]}, None

    slot, base, quote = opening_reading(Rpc(), "TV", "SV")
    assert (slot, base, quote) == (77, 200_000_000.0, 240.0) and price_sol(base, quote) == 240.0 / 200_000_000.0

    class Broken:
        def _call(self, method, params):
            return None, {"code": 429}

    assert opening_reading(Broken(), "TV", "SV") is None


def test_the_tick_store_thins_old_rows_hourly_instead_of_deleting_them(tmp_path):
    from solana_launch_guard.pool_ticks import TickStore

    store = TickStore(tmp_path / "t.db", keep_seconds=100.0, prune_every=3600.0)
    for at in (10.0, 11.0, 12.5, 14.9, 15.0, 16.0, 950.0, 951.0):    # slots 10-15 s: 4 ticks, 15-20 s: 2, 950 s: 2
        store.add((at, "M", 1, 1.0, 1.0, at))
    store.add((11.0, "N", 1, 1.0, 1.0, 11.0))
    assert store.flush(now=1000.0) == 9                       # first flush: thins what is old (nothing yet), then writes
    rows = lambda: store.db.execute("SELECT mint, at FROM pool_ticks ORDER BY mint, at").fetchall()
    assert len(rows()) == 9
    store.flush(now=2000.0)                                   # under an hour later: untouched
    assert len(rows()) == 9
    store.flush(now=1000.0 + 3600.0)                          # an hour later: rows older than 100 s keep 1 per 5 s slot
    assert rows() == [("M", 14.9), ("M", 16.0), ("M", 951.0), ("N", 11.0)]
    store.flush(now=1000.0 + 7200.0)                          # thinning again changes nothing
    assert len(rows()) == 4
    plain = TickStore(tmp_path / "p.db")                      # no keep_seconds: never thins on its own
    plain.add((1.0, "M", 1, 1.0, 1.0, 1.0))
    plain.add((2.0, "M", 1, 1.0, 1.0, 1.0))
    plain.flush(now=1e9)
    assert plain.db.execute("SELECT COUNT(*) FROM pool_ticks").fetchone()[0] == 2


def test_flush_survives_a_locked_database_and_owes_the_full_thin(tmp_path, monkeypatch):
    import sqlite3

    from solana_launch_guard.pool_ticks import TickStore

    store = TickStore(tmp_path / "t.db", keep_seconds=60.0, prune_every=10.0)
    calls = []

    def locked(before, *, after=0.0):
        calls.append(after)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "thin", locked)
    store.add((1.0, "M", 1, 1.0, 2.0, 2.0))
    assert store.flush(now=1000.0) == 1             # the pending row is still written
    assert store.full_thin_owed and calls == [0.0]
    monkeypatch.setattr(store, "thin", lambda before, *, after=0.0: calls.append(after) or 0)
    store.flush(now=1005.0)                         # not due yet: no retry every second
    assert calls == [0.0]
    store.flush(now=1011.0)
    assert calls == [0.0, 0.0] and not store.full_thin_owed     # the owed full pass ran


def test_tokens_on_the_full_keep_list_are_never_thinned(tmp_path):
    from solana_launch_guard.pool_ticks import TickStore

    keep = tmp_path / "keep.txt"
    keep.write_text("K\n")
    store = TickStore(tmp_path / "t.db", keep_seconds=100.0, prune_every=3600.0, full_keep_path=keep)
    for at in (10.0, 11.0, 12.5, 14.9):                      # one 5 s slot: 4 ticks each
        store.add((at, "M", 1, 1.0, 1.0, at))
        store.add((at, "K", 1, 1.0, 1.0, at))
    store.flush(now=1000.0)
    store.flush(now=1000.0 + 3600.0)
    rows = store.db.execute("SELECT mint, COUNT(*) FROM pool_ticks GROUP BY mint ORDER BY mint").fetchall()
    assert rows == [("K", 4), ("M", 1)]                      # the kept token has every trade, the other is thinned
    store2 = TickStore(tmp_path / "u.db", keep_seconds=100.0, full_keep_path=tmp_path / "missing.txt")
    store2.add((10.0, "K", 1, 1.0, 1.0, 1.0)); store2.add((11.0, "K", 1, 1.0, 1.0, 1.0))
    store2.flush(now=1000.0); store2.flush(now=1000.0 + 3600.0)
    assert store2.db.execute("SELECT COUNT(*) FROM pool_ticks").fetchone()[0] == 1   # no list file: thins as before
