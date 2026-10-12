from solana_launch_guard.holder_forensics import SYSTEM_PROGRAM, HolderWorker, holder_forensics

MINT = "M" * 44


def _fake(owners, shares, programs):
    """A fake RPC: token accounts T0.. hold `shares` (% of a 1000-unit supply) for `owners`."""
    def call(method, params):
        if method == "getTokenSupply":
            return {"value": {"amount": "1000"}}
        if method == "getTokenLargestAccounts":
            return {"value": [{"address": f"T{i}", "amount": str(int(s * 10))} for i, s in enumerate(shares)]}
        if method == "getMultipleAccounts" and params[0][0].startswith("T"):
            return {"value": [{"data": {"parsed": {"info": {"owner": o}}}} for o in owners]}
        if method == "getMultipleAccounts":
            return {"value": [{"owner": programs.get(a, SYSTEM_PROGRAM)} for a in params[0]]}
        raise AssertionError(method)
    return call


def test_pool_accounts_are_left_out_and_wallet_shares_are_summed():
    owners = ["POOL", "W1", "W2", "W1", "CREATOR"]
    shares = [60.0, 10.0, 8.0, 5.0, 4.0]
    out = holder_forensics(MINT, creator="CREATOR", call=_fake(owners, shares, {"POOL": "pAMMBay6"}))
    assert out["hf_pool_pct"] == 60.0
    assert out["hf_top1_pct"] == 15.0 and out["hf_top5_pct"] == 27.0           # W1 holds 10 + 5
    assert out["hf_wallets_top20"] == 3 and out["hf_creator_pct"] == 4.0 and out["hf_wallets_pct"] == 27.0


def test_failures_and_empty_tokens_give_an_empty_answer():
    def boom(method, params):
        raise ConnectionError("429")
    assert holder_forensics(MINT, call=boom) == {}
    assert holder_forensics(MINT, call=lambda m, p: {"value": {"amount": "0"}}) == {}


def test_worker_fills_results_in_the_background():
    import time
    worker = HolderWorker(call=_fake(["W1"], [50.0], {}))
    worker.request(MINT, None)
    worker.request(MINT, None)                      # a second request for the same token is ignored
    for _ in range(50):
        if worker.get(MINT):
            break
        time.sleep(0.05)
    assert worker.get(MINT)["hf_top1_pct"] == 50.0 and worker.get("other") == {}


def test_top_wallets_are_logged_with_their_shares():
    owners = ["POOL", "W1", "W2"]
    shares = [50.0, 30.0, 10.0]
    out = holder_forensics(MINT, creator="CREATOR", call=_fake(owners, shares, {"POOL": "pAMMBay6"}))
    assert out["hf_top_wallets"][0] == ["W1", 30.0] and out["hf_top_wallets"][1] == ["W2", 10.0]


def test_known_dumpers_come_from_the_autopsy_file_and_flag_their_share(tmp_path):
    import json

    from solana_launch_guard.holder_forensics import holder_log_fields, known_dumper_pct, load_known_dumpers

    path = tmp_path / "autopsy.jsonl"
    rows = [{"seller": "DUMPER", "share_of_pool_sol_pct": 62.4, "seller_is_creator": False},
            {"seller": "SMALL", "share_of_pool_sol_pct": 5.0, "seller_is_creator": False},          # not a big pull
            {"seller": "CREATOR", "share_of_pool_sol_pct": 90.0, "seller_is_creator": True}]       # the creator is not listed
    path.write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n")
    known = load_known_dumpers(str(path))
    assert known == {"DUMPER"}
    assert load_known_dumpers(str(tmp_path / "missing.jsonl")) == set()
    assert known_dumper_pct([["DUMPER", 9.5], ["OTHER", 3.0]], known) == 9.5
    fields = holder_log_fields({"hf_top_wallets": [["DUMPER", 9.5]], "hf_top1_pct": 9.5},
                               {"hf_top_wallets": [["OTHER", 4.0]], "hf_top1_pct": 4.0, "hf_wallets_pct": 6.0}, known)
    assert fields["hf_known_dumper_pct"] == 9.5 and fields["hf_late_known_dumper_pct"] == 0.0
    assert fields["hf_late_top_wallets"] == [["OTHER", 4.0]]
    assert holder_log_fields(None, None, known) == {}


def test_a_second_look_runs_under_its_own_key():
    calls = []

    class Worker(HolderWorker):
        def __init__(self):
            self.results, self._queued = {}, set()
            import queue
            self._queue = queue.Queue()

    w = Worker()
    w.request("M", "C")
    w.request("M", "C")                       # same slot: ignored
    w.request("M", "C", key="M@late")         # a separate slot
    assert w._queue.qsize() == 2
    w.results["M@late"] = {"hf_top1_pct": 4.0}
    assert w.get("M", key="M@late") == {"hf_top1_pct": 4.0} and w.get("M") == {}
    assert not calls
