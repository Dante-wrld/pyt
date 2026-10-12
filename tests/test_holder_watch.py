from __future__ import annotations

from solana_launch_guard.holder_watch import due_offsets, watch_record


def test_an_offset_is_due_once_reached_and_not_after_the_grace():
    t = [30.0, 45.0, 60.0]
    assert due_offsets(1000.0, 1020.0, [], t) == []                                  # +20 s: nothing yet
    assert due_offsets(1000.0, 1031.0, [], t) == [30.0]
    assert due_offsets(1000.0, 1031.0, [30.0], t) == []                               # already read
    assert due_offsets(1000.0, 1047.0, [30.0], t) == [45.0]
    assert due_offsets(1000.0, 1100.0, [], t) == []                                   # a restart: too old, skipped


def test_the_record_keeps_the_wallets_and_the_actual_offset():
    row = watch_record("M", 45.0, 46.234, {"hf_top_wallets": [["W", 13.5]], "hf_top1_pct": 13.5,
                                          "hf_wallets_pct": 14.0, "hf_pool_pct": 6.9})
    assert row == {"mint": "M", "target_s": 45.0, "offset_s": 46.2, "top_wallets": [["W", 13.5]],
                   "top1_pct": 13.5, "wallets_pct": 14.0, "pool_pct": 6.9}
