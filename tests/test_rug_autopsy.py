from __future__ import annotations

import json
import time

from solana_launch_guard.rug_autopsy import classify, owner_deltas, pending_rugs, signers, vault_delta

M, V = "MINT", "VAULT"


def _tx(pre_vault, post_vault, token=None):
    keys = [{"pubkey": "SELLER", "signer": True}, {"pubkey": V, "signer": False}, {"pubkey": "SELLERATA", "signer": False}]
    pre = [{"accountIndex": 1, "mint": "WSOL", "owner": "POOL", "uiTokenAmount": {"uiAmount": pre_vault}}]
    post = [{"accountIndex": 1, "mint": "WSOL", "owner": "POOL", "uiTokenAmount": {"uiAmount": post_vault}}]
    if token:
        pre.append({"accountIndex": 2, "mint": M, "owner": "SELLER", "uiTokenAmount": {"uiAmount": token[0]}})
        post.append({"accountIndex": 2, "mint": M, "owner": "SELLER", "uiTokenAmount": {"uiAmount": token[1]}})
    return {"transaction": {"message": {"accountKeys": keys}}, "meta": {"preTokenBalances": pre, "postTokenBalances": post}}


def test_vault_delta_and_signer_and_owner_changes():
    tx = _tx(750.0, 68.0, token=(100.0, 0.0))
    assert vault_delta(tx, V) == (-682.0, 750.0)
    assert signers(tx) == ["SELLER"]
    assert owner_deltas(tx, M)["SELLER"] == (-100.0, 100.0)
    assert vault_delta(tx, "OTHER") is None


def test_classification():
    assert classify({"seller_is_creator": True}) == "creator sold"
    assert classify({"seller_got_tokens_from_creator": True}) == "creator-linked wallet sold"
    assert classify({"share_of_pool_sol_pct": 90.8, "seller_share_of_supply_pct": 18.7}) == "large holder dumped into a thin pool"
    assert classify({"share_of_pool_sol_pct": 10, "seller_share_of_supply_pct": 1}) == "other"


def test_pending_rugs_are_new_recent_and_deep(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    now = time.time()

    def iso(age):
        return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now - age))

    trades = [{"mint": "RUG1", "closed_at": iso(300), "return_pct": -98.0},
              {"mint": "OLD", "closed_at": iso(6 * 3600), "return_pct": -90.0},      # too old for the RPC history
              {"mint": "NEW", "closed_at": iso(20), "return_pct": -90.0},            # too fresh: let the pool settle
              {"mint": "SMALL", "closed_at": iso(300), "return_pct": -8.0},          # not a rug
              {"mint": "DONE", "closed_at": iso(300), "return_pct": -97.0}]
    (tmp_path / "launch_guard_grad_x_capital.json").write_text(json.dumps({"agents": {"b": {"completed_trades": trades}}}))
    got = [r["mint"] for r in pending_rugs({"DONE"}, now)]
    assert got == ["RUG1"]


def test_the_pull_is_found_among_many_swaps_by_closeness_to_the_reserve_drop():
    from solana_launch_guard.rug_autopsy import autopsy

    def fake(method, params):
        if method == "getTokenAccountsByOwner":
            return {"value": [{"pubkey": V}]}
        if method == "getTokenSupply":
            return {"value": {"uiAmount": 1_000_000.0}}
        if method == "getSignaturesForAddress" and params[0] == V:
            return [{"signature": f"s{i}", "blockTime": 1000 + i, "err": None} for i in range(200, -1, -1)]   # newest first
        if method == "getSignaturesForAddress":
            return []
        if method == "getTransaction":
            n = int(params[0][1:])
            return _tx(750.0, 68.0, token=(100.0, 0.0)) if n == 100 else _tx(750.0, 749.9)
        raise AssertionError(method)

    out = autopsy("MINT", 1100.0, "CREATOR", call=fake, pool_of=lambda m: "POOL", max_txs=5, drop_time=lambda m, c: 1100.0)
    assert out["pull_signature"] == "s100" and out["sol_taken"] == 682.0 and out["seller"] == "SELLER"


def test_a_rate_limited_autopsy_is_retried_but_a_finished_one_is_not():
    import json as _j

    from solana_launch_guard.rug_autopsy import finished_mints

    lines = [_j.dumps({"mint": "A", "label": "other"}),
             _j.dumps({"mint": "B", "error": "HTTP Error 429: Too Many Requests"}),
             _j.dumps({"mint": "C", "error": "no graduated pool found"}), "garbage"]
    assert finished_mints(lines) == {"A", "C"}


def test_the_pull_is_the_largest_sol_outflow_not_the_largest_percentage(tmp_path):
    import sqlite3

    from solana_launch_guard.rug_autopsy import biggest_drop_time

    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE pool_ticks (at REAL, mint TEXT, slot INTEGER, base_reserve REAL, quote_reserve REAL, price_sol REAL)")
    # the pull takes 150 of 240 SOL at t=1010; later the 0.5 SOL left swings by 60%
    con.executemany("INSERT INTO pool_ticks VALUES (?,?,?,?,?,?)",
                    [(1000.0, "M", 1, 1, 240.0, 1), (1010.0, "M", 2, 1, 90.0, 1), (1500.0, "M", 3, 1, 0.5, 1),
                     (1510.0, "M", 4, 1, 0.2, 1)])
    con.commit()
    con.close()
    assert biggest_drop_time("M", 1600.0, db_path=db, opened_at=990.0) == 1010.0
