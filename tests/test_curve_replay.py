import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "curve_replay", Path(__file__).resolve().parent.parent / "scripts" / "curve_replay.py")
cr = importlib.util.module_from_spec(SPEC)
sys.modules["curve_replay"] = cr
SPEC.loader.exec_module(cr)


def test_entry_waits_for_the_threshold_and_the_lag():
    path = [(0, 1.0, 10), (5, 1.1, 49), (6, 1.2, 51), (7, 1.25, 52), (10, 1.3, 55)]
    assert cr.entry_point(path, 50, 3) == 4      # first at 51 SOL is t=6, fill at least 3 s later is t=10
    assert cr.entry_point(path, 60, 3) is None   # never got there
    assert cr.entry_point(path[:3], 50, 3) is None  # no trade after the lag


def test_take_half_then_graduation_exit():
    path = [(0, 1.0, 50), (10, 1.6, 60), (20, 2.0, 80), (30, 0.5, 85)]   # the last trade comes after graduation
    got = cr.simulate(path, 0, cr.Rule(50, 0, 24), graduated_at=25, cost_pct=0)
    assert got == pytest.approx((0.5 * 1.6 + 0.5 * 2.0) / 1.0 * 100 - 100)


def test_stop_and_time_exit_and_costs():
    path = [(0, 1.0, 50), (100, 0.9, 48), (200, 0.6, 40), (8000, 0.2, 30)]
    assert cr.simulate(path, 0, cr.Rule(0, 35, 24), None, 0) == pytest.approx(-40.0)   # stop fills at the next price
    assert cr.simulate(path, 0, cr.Rule(0, 0, 1), None, 0) == pytest.approx(-40.0)     # out by 1 h at the last price
    assert cr.simulate([(0, 1.0, 50), (10, 1.0, 50)], 0, cr.Rule(0, 0, 1), None, 2.0) == pytest.approx(
        0.99 / 1.01 * 100 - 100)


def test_run_end_to_end_on_a_small_db(tmp_path):
    db = sqlite3.connect(tmp_path / "c.db")
    db.execute("CREATE TABLE curve_trades (at REAL, slot INTEGER, ts INTEGER, mint TEXT, wallet TEXT, is_buy INTEGER, "
               "sol REAL, tokens REAL, vsol REAL, vtok REAL, rsol REAL)")
    db.execute("CREATE TABLE curve_tokens (mint TEXT, first_at REAL, last_at REAL, trades INTEGER, buys INTEGER, "
               "sells INTEGER, buyers INTEGER, max_rsol REAL, persisted INTEGER)")
    for i, (mint, prices) in enumerate({"WIN": [1.0, 1.1, 1.3, 2.0], "DUD": [1.0, 1.0, 0.7, 0.3]}.items()):
        for k, p in enumerate(prices):
            db.execute("INSERT INTO curve_trades VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (1000 * i + 10 * k, k, 0, mint, "w", 1, 1, 1, p * 100, 100, 50 + k))
        db.execute("INSERT INTO curve_tokens VALUES (?,?,?,?,?,?,?,?,?)", (mint, 1000 * i, 0, 4, 4, 0, 1, 53, 1))
    db.commit()
    (tmp_path / "g.jsonl").write_text(json.dumps({"mint": "WIN", "at": 35}) + "\n")
    grads = cr.load_graduations(tmp_path / "g.jsonl")
    mints = cr.universe(db, None, None, 1)
    out, stats = cr.run(db, mints, grads, entry_sol=50, lag=3, cost_pct=0, rules=[cr.Rule(0, 0, 24)], progress=False)
    assert stats == {"tokens": 2, "entered": 2, "graduated": 1}
    rets = sorted(r for _, r in out[cr.Rule(0, 0, 24)])
    assert rets[0] == pytest.approx(-70.0) and rets[1] == pytest.approx(2.0 / 1.1 * 100 - 100)
    assert "entered 2" in cr.report(out, stats, entry_sol=50, cost_pct=0)
    assert set(cr.universe(db, None, 5, 1)) == {"WIN", "DUD"}
