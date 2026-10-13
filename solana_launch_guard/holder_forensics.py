"""Who holds a token's supply, with the pool left out (research only).

Pros judge a launch by the supply held by insiders: snipers and bundled wallets that buy in the first
blocks and dump later (a top 10 under 25% reads as green and over 50% as red; 20%+ held by snipers
and bundlers as a red flag). The grad books log only Jupiter's top-holder share, which counts the pool
itself. This reads the chain directly: the largest token accounts, who owns each, and whether the owner
is a plain wallet (System Program) or a program account (the pool or the bonding curve). It returns the
wallet shares of supply, so each entry can be compared with how the token ended.

Four JSON-RPC calls per token; failures give an empty answer and never raise.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import ssl
import threading
import urllib.request
from collections.abc import Callable
from typing import Any

LOGGER = logging.getLogger("solana_launch_guard.holder_forensics")

SYSTEM_PROGRAM = "11111111111111111111111111111111"


def rpc_call(method: str, params: list[Any], *, url: str | None = None, timeout: float = 8.0) -> Any:
    import certifi

    endpoint = url or os.getenv("SOLANA_RPC_HTTP_URL", "https://api.mainnet-beta.solana.com")
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    request = urllib.request.Request(endpoint, data=body, headers={
        "Content-Type": "application/json", "User-Agent": "launch-guard-holders"})
    with urllib.request.urlopen(request, timeout=timeout, context=ssl.create_default_context(
            cafile=certifi.where())) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if payload.get("error"):
        raise ConnectionError(str(payload["error"])[:120])
    return payload.get("result")


def holder_forensics(mint: str, *, creator: str | None = None,
                     call: Callable[..., Any] = rpc_call) -> dict[str, Any]:
    """hf_* fields: wallet shares of total supply (pool and curve accounts excluded)."""
    try:
        supply = float(call("getTokenSupply", [mint])["value"]["amount"])
        largest = call("getTokenLargestAccounts", [mint])["value"]
        if supply <= 0 or not largest:
            return {}
        addresses = [row["address"] for row in largest]
        accounts = call("getMultipleAccounts", [addresses, {"encoding": "jsonParsed"}])["value"]
        owners = [((acc or {}).get("data") or {}).get("parsed", {}).get("info", {}).get("owner") for acc in accounts]
        uniq = sorted({o for o in owners if o})
        infos = call("getMultipleAccounts", [uniq, {"encoding": "base64", "dataSlice": {"offset": 0, "length": 0}}])["value"]
        is_wallet = {o: bool(i) and i.get("owner") == SYSTEM_PROGRAM for o, i in zip(uniq, infos)}
        by_owner: dict[str, float] = {}
        pool = 0.0
        for row, owner in zip(largest, owners):
            share = float(row["amount"]) / supply * 100
            if owner and is_wallet.get(owner):
                by_owner[owner] = by_owner.get(owner, 0.0) + share
            else:
                pool += share
        wallets = sorted(by_owner.values(), reverse=True)
        out = {
            "hf_pool_pct": round(pool, 1), "hf_wallets_top20": len(wallets),
            "hf_top1_pct": round(wallets[0], 1) if wallets else 0.0,
            "hf_top5_pct": round(sum(wallets[:5]), 1), "hf_top10_pct": round(sum(wallets[:10]), 1),
            "hf_wallets_pct": round(sum(wallets), 1),
            "hf_top_wallets": [[owner, round(share, 1)] for owner, share in
                               sorted(by_owner.items(), key=lambda kv: -kv[1])[:5]],
        }
        if creator:
            out["hf_creator_pct"] = round(by_owner.get(creator, 0.0), 1)
        return out
    except Exception as exc:  # noqa: BLE001 - research data only
        LOGGER.info("holder forensics for %s failed: %s", mint[:8], exc)
        return {}


def load_known_dumpers(path: str = "launch_guard_rug_autopsy.jsonl", min_pool_share_pct: float = 30.0) -> set[str]:
    """Wallets that emptied at least `min_pool_share_pct` of a pool in a rug the autopsy classified (never the
    creator). Research flag only: nothing is blocked because a wallet is on this list."""
    out: set[str] = set()
    try:
        with open(path) as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if (row.get("seller") and not row.get("seller_is_creator")
                        and float(row.get("share_of_pool_sol_pct") or 0) >= min_pool_share_pct):
                    out.add(row["seller"])
    except OSError:
        pass
    return out


def known_dumper_pct(top_wallets: list[list[Any]] | None, known: set[str]) -> float:
    """Share of supply held by wallets on the known-dumper list among the top wallets (0 when none)."""
    return round(sum(float(share) for owner, share in (top_wallets or []) if owner in known), 1)


def holder_log_fields(early: dict[str, Any] | None, late: dict[str, Any] | None, known: set[str]) -> dict[str, Any]:
    """The hf_* fields for an entry-log line: the early look as it is, its known-dumper share, and the late look
    (taken just before the buy) with its top wallets and known-dumper share."""
    out = dict(early or {})
    if early:
        out["hf_known_dumper_pct"] = known_dumper_pct(early.get("hf_top_wallets"), known)
    if late:
        out["hf_late_top_wallets"] = late.get("hf_top_wallets")
        out["hf_late_top1_pct"] = late.get("hf_top1_pct")
        out["hf_late_wallets_pct"] = late.get("hf_wallets_pct")
        out["hf_late_known_dumper_pct"] = known_dumper_pct(late.get("hf_top_wallets"), known)
    return out


class HolderWorker:
    """Runs holder_forensics on a background thread so slow RPC calls never delay a book's exits."""

    def __init__(self, call: Callable[..., Any] = rpc_call) -> None:
        self.results: dict[str, dict[str, Any]] = {}
        self._queue: queue.Queue[tuple[str, str, str | None]] = queue.Queue()
        self._queued: set[str] = set()
        self._call = call
        threading.Thread(target=self._run, daemon=True, name="holder-forensics").start()

    def request(self, mint: str, creator: str | None = None, key: str | None = None) -> None:
        """Queue a lookup; `key` (default the mint) lets a second, later look at the same token run too."""
        slot = key or mint
        if slot not in self._queued:
            self._queued.add(slot)
            self._queue.put((slot, mint, creator))

    def get(self, mint: str, key: str | None = None) -> dict[str, Any]:
        return self.results.get(key or mint, {})

    def _run(self) -> None:
        while True:
            slot, mint, creator = self._queue.get()
            found = holder_forensics(mint, creator=creator, call=self._call)
            if found:
                self.results[slot] = found
            else:
                # a failed read (rate limit, timeout) is not remembered: the next request() queues it again
                self._queued.discard(slot)
            if len(self.results) > 2000:
                for old in list(self.results)[:500]:
                    self.results.pop(old, None)
                    self._queued.discard(old)
