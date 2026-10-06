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
