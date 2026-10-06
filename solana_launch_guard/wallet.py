from __future__ import annotations

import asyncio
import http.client
import json
import logging
import re
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import certifi
import websockets

LOGGER = logging.getLogger("solana_launch_guard")
LAMPORTS_PER_SOL = Decimal("1000000000")


class TransactionSimulationFailed(RuntimeError):
    """A signed transaction reverted during on-chain simulation - most
    often the AMM's own slippage-tolerance check (e.g. Solana program
    error 6001), a routine, market-condition-dependent failure rather
    than an infrastructure or logic problem. Broadcast never happened
    (this is simulation-only), so callers on the live-trial buy/sell
    preflight path treat it the same as any other pre-reservation
    ValueError: skip this attempt, retry next cycle, never halt the
    trial over it."""

USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
IGNORED_MINTS = {
    "So11111111111111111111111111111111111111112",  # wrapped SOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYDg1QhVg2u4NfrJkGg7QZp",   # USDT
}
TOKEN_PROGRAM_IDS = (
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
)


@dataclass(frozen=True, slots=True)
class WalletTrade:
    wallet: str
    signature: str
    slot: int
    mint: str
    side: str
    token_delta: float
    native_sol_delta: float | None
    # Net USDC the wallet gained (+) or spent (-) in the same transaction.
    # CopyFomo trades in USDC, so this - not SOL - is its cost and proceeds.
    # None when the wallet's USDC balance entry could not be read.
    usdc_delta: float | None = None


@dataclass(frozen=True, slots=True)
class SolanaTokenHolding:
    mint: str
    amount: float
    raw_amount: int = 0
    decimals: int = 0


class SolanaRpc:
    def __init__(self, http_url: str) -> None:
        self.http_url = http_url
        self._ssl = ssl.create_default_context(cafile=certifi.where())
        self._request_id = 0

    async def get_transaction(self, signature: str) -> dict[str, Any] | None:
        for delay in (0.25, 0.5, 1.0, 2.0):
            result = await asyncio.to_thread(self._get_transaction_sync, signature)
            if result is not None:
                return result
            await asyncio.sleep(delay)
        return None

    async def signatures_for_address(
        self, address: str, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        if not address or not 1 <= limit <= 1_000:
            raise ValueError("address history requires a valid limit")
        result = await asyncio.to_thread(
            self._request,
            "getSignaturesForAddress",
            [address, {"limit": limit, "commitment": "confirmed"}],
        )
        if not isinstance(result, list):
            raise ConnectionError("Solana signature history is unavailable")
        return [item for item in result if isinstance(item, dict)]

    async def token_holdings(self, owner: str) -> tuple[SolanaTokenHolding, ...]:
        responses = await asyncio.gather(
            *(
                asyncio.to_thread(
                    self._request,
                    "getTokenAccountsByOwner",
                    [
                        owner,
                        {"programId": program_id},
                        {"encoding": "jsonParsed", "commitment": "confirmed"},
                    ],
                )
                for program_id in TOKEN_PROGRAM_IDS
            )
        )
        totals: dict[str, Decimal] = {}
        raw_totals: dict[str, int] = {}
        decimals_by_mint: dict[str, int] = {}
        successful = False
        for response in responses:
            if not isinstance(response, dict):
                continue
            successful = True
            for item in response.get("value") or []:
                try:
                    info = item["account"]["data"]["parsed"]["info"]
                    mint = str(info["mint"])
                    token_amount = info["tokenAmount"]
                    amount = Decimal(str(token_amount["uiAmountString"]))
                    raw_value = token_amount.get("amount")
                    decimals_value = token_amount.get("decimals")
                    raw_amount = int(raw_value) if raw_value is not None else 0
                    decimals = (
                        int(decimals_value)
                        if decimals_value is not None
                        else 0
                    )
                except (KeyError, TypeError, ValueError):
                    continue
                if mint in IGNORED_MINTS or amount <= 0:
                    continue
                totals[mint] = totals.get(mint, Decimal(0)) + amount
                raw_totals[mint] = raw_totals.get(mint, 0) + raw_amount
                decimals_by_mint[mint] = decimals
        if not successful:
            raise ConnectionError("Solana token balances are unavailable")
        return tuple(
            SolanaTokenHolding(
                mint=mint,
                amount=float(amount),
                raw_amount=raw_totals[mint],
                decimals=decimals_by_mint[mint],
            )
            for mint, amount in sorted(totals.items())
        )

    async def token_balance(
        self, owner: str, mint: str
    ) -> SolanaTokenHolding:
        result = await asyncio.to_thread(
            self._request,
            "getTokenAccountsByOwner",
            [
                owner,
                {"mint": mint},
                {"encoding": "jsonParsed", "commitment": "confirmed"},
            ],
        )
        if not isinstance(result, dict):
            raise ConnectionError("Solana token balance is unavailable")
        raw_total = 0
        decimals: int | None = None
        for item in result.get("value") or []:
            try:
                token_amount = item["account"]["data"]["parsed"]["info"][
                    "tokenAmount"
                ]
                raw_total += int(token_amount["amount"])
                decimals = int(token_amount["decimals"])
            except (KeyError, TypeError, ValueError):
                continue
        if decimals is None:
            decimals = 6 if mint in IGNORED_MINTS else 0
        return SolanaTokenHolding(
            mint=mint,
            amount=float(
                Decimal(raw_total) / (Decimal(10) ** decimals)
            ),
            raw_amount=raw_total,
            decimals=decimals,
        )

    async def mint_decimals(self, mint: str) -> int:
        result = await asyncio.to_thread(
            self._request,
            "getTokenSupply",
            [mint, {"commitment": "confirmed"}],
        )
        if not isinstance(result, dict):
            raise ConnectionError("Solana token supply is unavailable")
        try:
            decimals = int(result["value"]["decimals"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ConnectionError("Solana returned invalid mint decimals") from exc
        if decimals < 0:
            raise ConnectionError("Solana returned invalid mint decimals")
        return decimals

    async def simulate_transaction(
        self, signed_transaction_b64: str
    ) -> dict[str, Any]:
        """Simulate a signed transaction through RPC without broadcasting it."""
        result = await asyncio.to_thread(
            self._request,
            "simulateTransaction",
            [
                signed_transaction_b64,
                {
                    "encoding": "base64",
                    "sigVerify": True,
                    "replaceRecentBlockhash": False,
                    "commitment": "confirmed",
                },
            ],
        )
        if not isinstance(result, dict):
            raise ConnectionError("Solana transaction simulation is unavailable")
        value = result.get("value")
        if not isinstance(value, dict):
            raise ConnectionError("Solana returned an invalid simulation response")
        error = value.get("err")
        if error is not None:
            detail = json.dumps(error, sort_keys=True, separators=(",", ":"))
            raise TransactionSimulationFailed(f"Solana transaction simulation failed: {detail}")
        return value

    # The highest transaction version we ask the node to return. It used to be a
    # fixed 0, and a node answers a version-1 transaction with the error
    # "Transaction version (1) is not supported by the requesting client", which
    # looked like "not found" and dropped the trade for good (14 of 16 recent
    # transactions of one leader). The error names the version it wants, so a
    # newer version is picked up automatically and remembered.
    max_transaction_version = 1

    def _get_transaction_sync(self, signature: str) -> dict[str, Any] | None:
        for _ in range(3):
            result, error = self._call(
                "getTransaction",
                [
                    signature,
                    {
                        "encoding": "jsonParsed",
                        "commitment": "confirmed",
                        "maxSupportedTransactionVersion": self.max_transaction_version,
                    },
                ],
            )
            if isinstance(result, dict):
                return result
            wanted = _version_from_error(error)
            if wanted is None or wanted <= self.max_transaction_version:
                return None
            self.max_transaction_version = wanted
        return None

    def _request(self, method: str, params: list[Any]) -> Any:
        return self._call(method, params)[0]

    def _call(self, method: str, params: list[Any]) -> tuple[Any, str | None]:
        """(result, error message): the message is None unless the node answered
        with a JSON-RPC error."""
        self._request_id += 1
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": self._request_id,
                "method": method,
                "params": params,
            }
        ).encode()
        request = urllib.request.Request(
            self.http_url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "solana-launch-guard/0.2",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=15, context=self._ssl
            ) as response:
                payload = json.load(response)
        except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
            # includes IncompleteRead (a response cut off mid-body), which is not an
            # OSError and used to escape up to the app and crash it
            return None, None
        if not isinstance(payload, dict):
            return None, None
        error = payload.get("error")
        if error:
            message = error.get("message") if isinstance(error, dict) else str(error)
            return None, str(message)
        return payload.get("result"), None


def _version_from_error(error: str | None) -> int | None:
    """The maxSupportedTransactionVersion a node asks for in its error message."""
    if not error or "version" not in error.lower():
        return None
    match = re.search(r'maxSupportedTransactionVersion"?\s*:\s*(\d+)', error)
    return int(match.group(1)) if match else None


def _token_amount(item: dict[str, Any]) -> Decimal | None:
    """A balance, or None when the RPC entry cannot be read. Never 0 for an
    unreadable entry: a post-balance of 0 would read as selling everything."""
    ui = item.get("uiTokenAmount") or {}
    raw = ui.get("uiAmountString")
    if raw is not None:
        try:
            return Decimal(str(raw))
        except (ArithmeticError, ValueError):
            pass  # fall back to the raw integer amount below
    try:
        amount = Decimal(str(ui.get("amount") or 0))
        decimals = int(ui.get("decimals") or 0)
        return amount / (Decimal(10) ** decimals)
    except (ArithmeticError, ValueError, TypeError):
        return None


def parse_wallet_trades(
    transaction: dict[str, Any], wallet: str, signature: str, slot: int
) -> list[WalletTrade]:
    meta = transaction.get("meta") or {}
    message = ((transaction.get("transaction") or {}).get("message") or {})
    account_keys = message.get("accountKeys") or []
    normalized_keys = [
        str(item.get("pubkey")) if isinstance(item, dict) else str(item)
        for item in account_keys
    ]

    native_delta: float | None = None
    if wallet in normalized_keys:
        index = normalized_keys.index(wallet)
        pre_balances = meta.get("preBalances") or []
        post_balances = meta.get("postBalances") or []
        if index < len(pre_balances) and index < len(post_balances):
            native_delta = float(
                (Decimal(post_balances[index]) - Decimal(pre_balances[index]))
                / LAMPORTS_PER_SOL
            )

    before: dict[str, Decimal] = {}
    after: dict[str, Decimal] = {}
    unreadable: set[str] = set()
    for key, balances in (("preTokenBalances", before), ("postTokenBalances", after)):
        for item in meta.get(key) or []:
            if item.get("owner") != wallet:
                continue
            mint = str(item.get("mint"))
            amount = _token_amount(item)
            if amount is None:
                unreadable.add(mint)
                continue
            balances[mint] = balances.get(mint, Decimal(0)) + amount

    usdc_delta: float | None = (
        None if USDC_MINT in unreadable
        else float(after.get(USDC_MINT, Decimal(0)) - before.get(USDC_MINT, Decimal(0)))
    )

    trades: list[WalletTrade] = []
    for mint in sorted(set(before) | set(after)):
        if mint in IGNORED_MINTS or mint in unreadable:
            continue
        delta = after.get(mint, Decimal(0)) - before.get(mint, Decimal(0))
        if delta == 0:
            continue
        trades.append(
            WalletTrade(
                wallet=wallet,
                signature=signature,
                slot=slot,
                mint=mint,
                side="BUY" if delta > 0 else "SELL",
                token_delta=float(abs(delta)),
                native_sol_delta=native_delta,
                usdc_delta=usdc_delta,
            )
        )
    return trades


class WalletWatcher:
    def __init__(
        self,
        *,
        ws_url: str,
        rpc: SolanaRpc,
        wallets: tuple[str, ...],
        callback: Callable[[WalletTrade], Awaitable[None]],
    ) -> None:
        self.ws_url = ws_url
        self.rpc = rpc
        self.wallets = wallets
        self.callback = callback
        self._seen: set[tuple[str, str]] = set()
        self._ssl = ssl.create_default_context(cafile=certifi.where())
        # Transactions the RPC would not return yet. The public Solana node
        # answers most getTransaction calls with HTTP 429 once several wallets
        # are busy, and a lookup that failed after a few quick retries used to be
        # dropped for good (44 of 45 recent lookups failed in one test, so most of a
        # leader's trades - 9 ZCAT buys of $2,000 among them - never reached the
        # database). They now wait here and are retried on a slower schedule.
        self._pending: dict[tuple[str, str], dict[str, float]] = {}
        self._started = time.time()
        self._last_fetch = 0.0
        self._fetch_lock = asyncio.Lock()

    RETRY_DELAYS = (5.0, 15.0, 30.0, 60.0, 120.0, 240.0)
    MIN_FETCH_GAP_SECONDS = 0.6
    RECONCILE_SECONDS = 90.0
    RECONCILE_LIMIT = 25
    RETRIES_PER_PASS = 3

    async def _fetch(self, signature: str) -> dict[str, Any] | None:
        async with self._fetch_lock:
            wait = self.MIN_FETCH_GAP_SECONDS - (time.monotonic() - self._last_fetch)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                return await self.rpc.get_transaction(signature)
            finally:
                self._last_fetch = time.monotonic()

    async def _handle_signature(
        self, wallet: str, signature: str, slot: int, *, attempts: int = 0
    ) -> bool:
        """Fetch and parse one transaction; if the RPC will not return it, keep it
        for a later retry. True once its trades were delivered."""
        key = (wallet, signature)
        transaction = await self._fetch(signature)
        if transaction is None:
            if attempts < len(self.RETRY_DELAYS):
                self._pending[key] = {
                    "slot": float(slot), "attempts": float(attempts + 1),
                    "due": time.time() + self.RETRY_DELAYS[attempts]}
            else:
                self._pending.pop(key, None)
                LOGGER.warning("Giving up on transaction %s of wallet %s after %d tries",
                               signature[:12], wallet[:8], attempts + 1)
            return False
        self._pending.pop(key, None)
        for trade in parse_wallet_trades(transaction, wallet, signature, slot):
            await self.callback(trade)
        return True

    async def retry_due(self, now: float | None = None) -> int:
        """Retry the oldest due lookups (a few per pass, so the retries cannot
        themselves trigger the rate limit). Returns how many succeeded."""
        at = time.time() if now is None else now
        due = sorted((k for k, v in self._pending.items() if v["due"] <= at),
                     key=lambda k: self._pending[k]["due"])
        done = 0
        for wallet, signature in due[: self.RETRIES_PER_PASS]:
            entry = self._pending[(wallet, signature)]
            if await self._handle_signature(
                wallet, signature, int(entry["slot"]), attempts=int(entry["attempts"])
            ):
                done += 1
        return done

    async def reconcile_once(self, now: float | None = None) -> int:
        """Safety net: list each wallet's latest signatures and queue any the
        websocket never delivered (a disconnect, a dropped log). Signatures older
        than this watcher's start are only marked seen, so a restart does not
        re-fetch history. Returns how many were queued."""
        at = time.time() if now is None else now
        queued = 0
        for wallet in self.wallets:
            try:
                signatures = await self.rpc.signatures_for_address(
                    wallet, limit=self.RECONCILE_LIMIT)
            except (ConnectionError, ValueError):
                continue
            for item in signatures:
                signature = str(item.get("signature") or "")
                key = (wallet, signature)
                if not signature or item.get("err") is not None or key in self._seen:
                    continue
                self._seen.add(key)
                block_time = item.get("blockTime")
                if isinstance(block_time, (int, float)) and block_time < self._started - 120:
                    continue
                self._pending[key] = {"slot": float(item.get("slot") or 0),
                                      "attempts": 0.0, "due": at}
                queued += 1
        return queued

    async def _background(self) -> None:
        last_reconcile = time.time()
        while True:
            await asyncio.sleep(3.0)
            try:
                await self.retry_due()
                if time.time() - last_reconcile >= self.RECONCILE_SECONDS:
                    last_reconcile = time.time()
                    await self.reconcile_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the safety net must not die
                LOGGER.warning("Wallet watcher background pass failed: %s", exc)

    async def run_forever(self) -> None:
        background = asyncio.create_task(self._background())
        try:
            await self._run_forever()
        finally:
            background.cancel()

    async def _run_forever(self) -> None:
        backoff = 1
        while True:
            try:
                LOGGER.info("Connecting to Solana RPC wallet feed")
                async with websockets.connect(
                    self.ws_url,
                    ssl=self._ssl,
                    ping_interval=20,
                    ping_timeout=20,
                    max_size=4_000_000,
                ) as websocket:
                    request_wallet: dict[int, str] = {}
                    subscription_wallet: dict[int, str] = {}
                    for request_id, wallet in enumerate(self.wallets, start=1):
                        request_wallet[request_id] = wallet
                        await websocket.send(
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "id": request_id,
                                    "method": "logsSubscribe",
                                    "params": [
                                        {"mentions": [wallet]},
                                        {"commitment": "confirmed"},
                                    ],
                                }
                            )
                        )

                    async for raw in websocket:
                        payload = json.loads(raw)
                        if "id" in payload and "result" in payload:
                            requested_wallet = request_wallet.get(
                                int(payload["id"])
                            )
                            if requested_wallet:
                                subscription_wallet[int(payload["result"])] = (
                                    requested_wallet
                                )
                                LOGGER.info(
                                    "Watching trader wallet %s", requested_wallet
                                )
                            continue

                        params = payload.get("params") or {}
                        result = params.get("result") or {}
                        context = result.get("context") or {}
                        value = result.get("value") or {}
                        subscription = int(params.get("subscription") or 0)
                        matched_wallet = subscription_wallet.get(subscription)
                        signature = str(value.get("signature") or "")
                        if (
                            not matched_wallet
                            or not signature
                            or value.get("err") is not None
                        ):
                            continue
                        key = (matched_wallet, signature)
                        if key in self._seen:
                            continue
                        self._seen.add(key)
                        if len(self._seen) > 10_000:
                            self._seen.clear()
                            self._seen.add(key)

                        await self._handle_signature(
                            matched_wallet, signature, int(context.get("slot") or 0))
                    backoff = 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOGGER.warning(
                    "Wallet feed disconnected (%s). Reconnecting in %d seconds",
                    exc,
                    backoff,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)
