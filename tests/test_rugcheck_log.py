import time

from solana_launch_guard.rugcheck_log import RugCheckWorker, summarise

REPORT = {
    "score_normalised": 12, "rugged": False, "totalHolders": 300, "graphInsidersDetected": 4,
    "creatorBalance": 0, "risks": [{"name": "Low Amount of LP Providers", "level": "warn"}],
    "markets": [{"pubkey": "POOL", "marketType": "pump_fun_amm", "lp": {"lpLockedPct": 100}}],
    "topHolders": [
        {"owner": "POOL", "pct": 70.0, "amount": 700, "uiAmount": 700.0},
        {"owner": "W1", "pct": 10.0, "amount": 100, "uiAmount": 100.0},
        {"owner": "W2", "pct": 5.0, "amount": 50, "uiAmount": 50.0},
    ],
    "insiderNetworks": [{"size": 5, "currentHolding": 120}, {"size": 3, "currentHolding": 30}],
}


def test_summary_leaves_the_pool_out_and_counts_insider_holdings():
    out = summarise(REPORT)
    assert out["rc_score"] == 12 and out["rc_risks"] == ["Low Amount of LP Providers:warn"]
    assert out["rc_top1_wallet_pct"] == 10.0 and out["rc_top10_wallets_pct"] == 15.0
    assert out["rc_insider_graph"] == 4 and out["rc_insider_networks"] == 2 and out["rc_insider_pct"] == 15.0
    assert out["rc_lp_locked_pct"] == 100.0 and out["rc_rugged"] is False
    assert summarise(None) == {} and summarise({"risks": []}) == {}


def test_worker_retries_an_empty_report_then_stores_the_summary():
    calls = []

    def fetch(mint):
        calls.append(mint)
        return None if len(calls) < 3 else REPORT

    worker = RugCheckWorker(fetch=fetch, tries=4, wait=0.01)
    worker.request("M" * 44)
    worker.request("M" * 44)
    for _ in range(100):
        if worker.get("M" * 44):
            break
        time.sleep(0.02)
    assert worker.get("M" * 44)["rc_score"] == 12 and len(calls) == 3 and worker.get("other") == {}
