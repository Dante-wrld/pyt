import json
import time

from solana_launch_guard.graduation_crosscheck import find_missed, graduated_at, known_mints, run_once

NOW = time.time()


def _iso(age_s):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - age_s))


def _token(mint, age_s, launchpad="pump.fun", **kw):
    return {"id": mint, "symbol": mint[:4], "launchpad": launchpad, "graduatedAt": _iso(age_s), **kw}


def test_only_recent_pump_fun_graduations_missing_from_the_log_are_flagged():
    tokens = [_token("A" * 44, 600), _token("B" * 44, 600, launchpad="meteora"), _token("C" * 44, 90000),
              _token("D" * 44, 300), {"id": "E" * 44, "launchpad": "pump.fun", "graduatedAt": None},
              _token("A" * 44, 600)]
    missed = find_missed(tokens, {"D" * 44}, NOW, 6 * 3600)
    assert [m["mint"] for m in missed] == ["A" * 44]                      # once, not twice
    assert missed[0]["source"] == "jupiter-crosscheck" and abs(NOW - 600 - missed[0]["at"]) < 2
    assert graduated_at({"graduatedAt": "not a date"}) is None


def test_run_once_appends_the_missed_row_and_a_second_round_adds_nothing(tmp_path):
    log = tmp_path / "grads.jsonl"
    log.write_text(json.dumps({"at": NOW - 100, "mint": "K" * 44}) + "\nnot json\n")
    fetch = lambda name: [_token("K" * 44, 100), _token("M" * 44, 400)] if name == "toptrending/5m" else []   # noqa: E731
    assert known_mints(log) == {"K" * 44}
    rows = run_once(log, NOW, 3600, fetch=fetch)
    assert [r["mint"] for r in rows] == ["M" * 44]
    assert run_once(log, NOW, 3600, fetch=fetch) == []
    last = json.loads(log.read_text().splitlines()[-1])
    assert last["mint"] == "M" * 44 and last["pool"] == "pump-amm"
    boom = lambda name: (_ for _ in ()).throw(RuntimeError("down"))                                          # noqa: E731
    assert run_once(log, NOW, 3600, fetch=boom) == []                      # a failing list never raises
