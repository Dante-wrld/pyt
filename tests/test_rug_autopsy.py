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
