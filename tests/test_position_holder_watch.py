from __future__ import annotations

import json
import time
from datetime import datetime, timezone

from solana_launch_guard.position_holder_watch import due, held_positions, record, watch_list


def test_held_positions_reads_every_watched_book_and_keeps_the_earliest_entry(tmp_path):
    t = 1_800_000_000.0
    iso = lambda x: datetime.fromtimestamp(x, timezone.utc).isoformat()
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps({"agents": {"x": {"positions": {"M1": {"opened_at": iso(t + 10)}, "M2": {"opened_at": iso(t)}}}}}))
    b.write_text(json.dumps({"agents": {"y": {"positions": {"M1": {"opened_at": iso(t + 5)}}}}}))
    held = held_positions([str(a), str(b), str(tmp_path / "missing.json")])
    assert set(held) == {"M1", "M2"} and abs(held["M1"] - (t + 5)) < 1e-3


def test_a_closed_position_is_still_watched_for_the_tail_then_dropped():
    tails: dict = {}
    assert watch_list({"M1": 100.0}, tails, now=1000.0, tail_seconds=40.0) == {"M1": 100.0}
    assert watch_list({}, tails, now=1020.0, tail_seconds=40.0) == {"M1": 100.0}      # closed 20 s ago: still read, entry kept
    assert watch_list({}, tails, now=1041.0, tail_seconds=40.0) == {}                 # 41 s after: dropped


def test_reads_are_spaced_and_the_record_holds_the_timing():
    assert due("M", {}, 1000.0, 5.0) and not due("M", {"M": 998.0}, 1000.0, 5.0) and due("M", {"M": 994.0}, 1000.0, 5.0)
    r = record("M", 1100.0, 1000.0, 1080.0, {"hf_top_wallets": [["W", 13.2]], "hf_top1_pct": 13.2, "hf_wallets_pct": 14.0})
    assert r["since_grad_s"] == 100.0 and r["since_entry_s"] == 20.0 and r["top_wallets"] == [["W", 13.2]]
    assert record("M", 1100.0, None, 0.0, {})["since_grad_s"] is None
