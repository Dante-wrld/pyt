"""Pool tick recorder: pure parts (price, notification parsing, targets, store)."""
from __future__ import annotations

import json
import sqlite3

from solana_launch_guard.pool_ticks import (
    TickStore,
    held_grad_mints,
    price_sol,
    vault_amount,
    watch_targets,
)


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
