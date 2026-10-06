"""The wallet watcher must not lose a trade because the public RPC answered
HTTP 429: 44 of 45 getTransaction calls failed in a live test, which is how nine
$2,000 ZCAT buys by a leader never reached the database."""
from __future__ import annotations

import asyncio
import time

from solana_launch_guard.wallet import WalletWatcher

W = "W" * 44
MINT = "M" * 44


def _tx(wallet=W, mint=MINT, delta="10"):
    return {
        "meta": {
            "preBalances": [2_000_000_000], "postBalances": [1_000_000_000],
            "preTokenBalances": [],
            "postTokenBalances": [{"owner": wallet, "mint": mint, "uiTokenAmount": {
                "uiAmountString": delta, "amount": delta, "decimals": 0}}],
        },
        "transaction": {"message": {"accountKeys": [wallet]}},
    }


class FakeRpc:
    def __init__(self, fail_first=0, signatures=None, history_error=False):
        self.calls = 0
        self.fail_first = fail_first
        self.signatures = signatures or []
        self.history_error = history_error

    async def get_transaction(self, signature):
        self.calls += 1
        return None if self.calls <= self.fail_first else _tx()

    async def signatures_for_address(self, address, *, limit=100):
        if self.history_error:
            raise ConnectionError("rate limited")
        return self.signatures


def _watcher(rpc, trades):
    async def callback(trade):
        trades.append(trade)

    watcher = WalletWatcher(ws_url="wss://example.invalid", rpc=rpc, wallets=(W,),
                            callback=callback)
    watcher.MIN_FETCH_GAP_SECONDS = 0.0
    return watcher


def test_a_transaction_the_rpc_returns_is_delivered():
    trades = []
    watcher = _watcher(FakeRpc(), trades)
    assert asyncio.run(watcher._handle_signature(W, "sig1", 5)) is True
    assert [(t.mint, t.side, t.token_delta) for t in trades] == [(MINT, "BUY", 10.0)]
    assert watcher._pending == {}


def test_a_failed_lookup_is_kept_and_retried_later_instead_of_dropped():
    trades = []
    rpc = FakeRpc(fail_first=1)
    watcher = _watcher(rpc, trades)
    assert asyncio.run(watcher._handle_signature(W, "sig1", 5)) is False
    assert trades == [] and (W, "sig1") in watcher._pending
    entry = watcher._pending[(W, "sig1")]
    assert entry["attempts"] == 1 and entry["due"] > time.time()
    # not due yet: nothing happens
    assert asyncio.run(watcher.retry_due()) == 0 and rpc.calls == 1
    # once due, it is fetched and delivered, and leaves the queue
    assert asyncio.run(watcher.retry_due(now=entry["due"] + 1)) == 1
    assert len(trades) == 1 and watcher._pending == {}


def test_it_gives_up_after_the_last_retry_and_says_so(caplog):
    trades = []
    watcher = _watcher(FakeRpc(fail_first=10_000), trades)
    now = time.time()
    asyncio.run(watcher._handle_signature(W, "sig1", 5))
    for _ in range(len(WalletWatcher.RETRY_DELAYS) + 1):
        now += 1000
        asyncio.run(watcher.retry_due(now=now))
    assert watcher._pending == {} and trades == []
    assert any("Giving up" in r.message for r in caplog.records)


def test_retries_per_pass_are_limited_so_they_cannot_trigger_the_rate_limit():
    watcher = _watcher(FakeRpc(fail_first=10_000), [])
    for i in range(10):
        watcher._pending[(W, f"s{i}")] = {"slot": 1.0, "attempts": 1.0, "due": 0.0}
    rpc = watcher.rpc
    asyncio.run(watcher.retry_due(now=10.0))
    assert rpc.calls == WalletWatcher.RETRIES_PER_PASS


def test_fetches_are_spaced_out():
    trades = []
    watcher = _watcher(FakeRpc(), trades)
    watcher.MIN_FETCH_GAP_SECONDS = 0.15

    async def go():
        started = time.monotonic()
        await watcher._fetch("a")
        await watcher._fetch("b")
        return time.monotonic() - started

    assert asyncio.run(go()) >= 0.14


def test_reconcile_queues_signatures_the_websocket_missed():
    watcher = _watcher(FakeRpc(signatures=[
        {"signature": "recent", "blockTime": time.time() - 30, "slot": 7, "err": None},
        {"signature": "old", "blockTime": time.time() - 99_999, "slot": 3, "err": None},
        {"signature": "failed", "blockTime": time.time() - 10, "slot": 8, "err": {"x": 1}},
        {"signature": "known", "blockTime": time.time() - 10, "slot": 9, "err": None},
    ]), [])
    watcher._seen.add((W, "known"))
    assert asyncio.run(watcher.reconcile_once()) == 1
    assert set(watcher._pending) == {(W, "recent")}
    assert (W, "old") in watcher._seen            # marked seen so a restart does not re-fetch history
    assert asyncio.run(watcher.reconcile_once()) == 0   # nothing queued twice


def test_reconcile_survives_a_rate_limited_history_call():
    watcher = _watcher(FakeRpc(history_error=True), [])
    assert asyncio.run(watcher.reconcile_once()) == 0


def test_a_missed_signature_ends_up_delivered(monkeypatch):
    trades = []
    watcher = _watcher(FakeRpc(signatures=[
        {"signature": "s1", "blockTime": time.time() - 5, "slot": 2, "err": None}]), trades)
    asyncio.run(watcher.reconcile_once())
    asyncio.run(watcher.retry_due())
    assert len(trades) == 1 and watcher._pending == {}


# --- transaction version -----------------------------------------------------------

def test_the_node_is_asked_for_version_one_transactions_by_default():
    from solana_launch_guard.wallet import SolanaRpc

    rpc = SolanaRpc("https://example.invalid")
    sent = []

    def fake_call(method, params):
        sent.append(params[1]["maxSupportedTransactionVersion"])
        return {"meta": {}}, None

    rpc._call = fake_call  # type: ignore[method-assign]
    assert rpc._get_transaction_sync("sig") == {"meta": {}}
    assert sent == [1]


def test_a_newer_version_named_in_the_error_is_adopted_and_remembered():
    from solana_launch_guard.wallet import SolanaRpc

    rpc = SolanaRpc("https://example.invalid")
    sent = []
    message = ('Transaction version (2) is not supported by the requesting client. Please '
               'try the request again with the following configuration parameter: '
               '"maxSupportedTransactionVersion": 2')

    def fake_call(method, params):
        version = params[1]["maxSupportedTransactionVersion"]
        sent.append(version)
        return (None, message) if version < 2 else ({"ok": True}, None)

    rpc._call = fake_call  # type: ignore[method-assign]
    assert rpc._get_transaction_sync("sig") == {"ok": True}
    assert sent == [1, 2] and rpc.max_transaction_version == 2
    sent.clear()
    assert rpc._get_transaction_sync("sig2") == {"ok": True} and sent == [2]


def test_other_errors_still_return_none_without_looping():
    from solana_launch_guard.wallet import SolanaRpc

    rpc = SolanaRpc("https://example.invalid")
    calls = []

    def fake_call(method, params):
        calls.append(1)
        return None, "Transaction not found"

    rpc._call = fake_call  # type: ignore[method-assign]
    assert rpc._get_transaction_sync("sig") is None and len(calls) == 1
    rpc._call = lambda method, params: (None, None)  # type: ignore[method-assign]
    assert rpc._get_transaction_sync("sig") is None


def test_a_response_cut_off_mid_body_is_a_failed_request_not_a_crash(monkeypatch):
    import http.client
    import urllib.request

    from solana_launch_guard.wallet import SolanaRpc

    def boom(*args, **kwargs):
        raise http.client.IncompleteRead(b"partial", 100)

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    rpc = SolanaRpc("https://example.invalid")
    assert rpc._call("getTransaction", []) == (None, None)
    assert rpc._get_transaction_sync("sig") is None
    assert rpc._request("getAccountInfo", []) is None


def test_a_crashed_feed_task_is_logged_loudly(caplog):
    from solana_launch_guard.app import _log_task_failure

    async def go():
        async def broken():
            raise RuntimeError("feed blew up")

        task = asyncio.create_task(broken(), name="leader-held")
        await asyncio.gather(task, return_exceptions=True)
        _log_task_failure(task)

        async def fine():
            return 1

        ok = asyncio.create_task(fine())
        await ok
        _log_task_failure(ok)             # no error to log
        cancelled = asyncio.create_task(asyncio.sleep(10))
        cancelled.cancel()
        await asyncio.gather(cancelled, return_exceptions=True)
        _log_task_failure(cancelled)      # cancellation is not a failure

    asyncio.run(go())
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1 and "leader-held" in errors[0].message
