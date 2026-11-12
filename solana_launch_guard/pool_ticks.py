"""Pool tick recorder for the graduation books (research data, paper only).

The grad books price their positions from Jupiter every 5 seconds. Their losses are pool
drains: on 2026-10-08 every big loss went from above the -1% stop to -25..-99% between two
readings, so no stop at that cadence can act. This process watches the pools themselves over a
WebSocket (Solana accountSubscribe on the pool's token vault and SOL vault): every swap changes
a vault, so the price (SOL in the pool / tokens in the pool) arrives within a slot, about 20
updates a second on a fresh graduate, instead of one reading per 5 seconds.

It watches every graduation that fits grad-take's entry profile (the same CreateIndex and
entry_block_reason rules) from GRAD_TICKS_START_SECONDS (default 20) after it graduates for
GRAD_TICKS_WATCH_SECONDS (default 720), and anything grad-take-v1 or grad-solo-v1 holds, and
writes each update to launch_guard_pool_ticks.db:

  pool_ticks(at, mint, slot, base_reserve, quote_reserve, price_sol)

The pool comes from Jupiter's token API (graduatedPool), the vaults from one
getTokenAccountsByOwner call each. Nothing trades here: the ticks are for replaying the grad
books' exits at slot resolution (would a drain rule or a sub-second stop have got out
earlier, and at what price) before any book is switched to them.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import sqlite3
import ssl
import time
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from .grad_take_shadow import (
    DEFAULT_GRAD_SOLO_BOOK,
    DEFAULT_GRAD_TAKE_BOOK,
    JUPITER_TOKEN_URL,
    CreateIndex,
    entry_block_reason,
    read_graduations,
)
from .momentum_take_shadow import _env_float

LOGGER = logging.getLogger("solana_launch_guard.pool_ticks")

DEFAULT_TICKS_DB = "launch_guard_pool_ticks.db"
# mints whose ticks are never thinned (one per line): the wallet books add every token where a listed rug wallet holds
# 10%+, so the full trade-by-trade record before a pull stays for study (C36emcQd, 2026-10-24: matched 0.22 SOL buys and
# sells every ~2 s from our buy until the pull, a possible volume-bot tell that thinned history cannot show)
DEFAULT_FULL_KEEP = "launch_guard_full_ticks_keep.txt"


def read_keep_list(path: str | Path) -> set[str]:
    try:
        return {line.strip() for line in Path(path).read_text().splitlines() if line.strip()}
    except OSError:
        return set()
WSOL_MINT = "So11111111111111111111111111111111111111112"
PUBLIC_WS = "wss://api.mainnet-beta.solana.com"


class TickStore:
    def __init__(self, path: str | Path, *, keep_seconds: float | None = None, prune_every: float = 3600.0,
                 thin_bucket: float = 5.0, full_keep_path: str | Path | None = None) -> None:
        # Rows older than keep_seconds are THINNED, not deleted: one tick per token per thin_bucket seconds is kept (the
        # 5 s grid every study uses), at most once per prune_every from flush(). Full resolution ran ~850 MB a day and
        # was only pruned at startup (2026-10-15, 91% disk); thinning keeps the history at a small fraction of that.
        self.keep_seconds = keep_seconds
        self.prune_every = prune_every
        self.thin_bucket = thin_bucket
        self.full_keep_path = full_keep_path
        self.last_prune = 0.0
        self.full_thin_owed = True             # the first successful pass thins everything old
        self.db = sqlite3.connect(str(path), timeout=10)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS pool_ticks (at REAL NOT NULL, mint TEXT NOT NULL, "
            "slot INTEGER, base_reserve REAL, quote_reserve REAL, price_sol REAL)")
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_pool_ticks_mint ON pool_ticks(mint, at)")
        if keep_seconds:                       # the hourly thinning reads one hour of rows by time
            self.db.execute("CREATE INDEX IF NOT EXISTS idx_pool_ticks_at ON pool_ticks(at)")
        self.db.commit()
        self.pending: list[tuple[Any, ...]] = []

    def add(self, row: tuple[Any, ...]) -> None:
        self.pending.append(row)

    def flush(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        if self.keep_seconds and now - self.last_prune >= self.prune_every:
            self.last_prune = now
            cutoff = now - self.keep_seconds
            # the first pass thins everything old; later passes only the rows that crossed the cutoff since (+ margin)
            try:
                self.thin(cutoff, after=0.0 if self.full_thin_owed else cutoff - 3 * self.prune_every)
                self.full_thin_owed = False
            except sqlite3.OperationalError as exc:   # 'database is locked' while books read it: retry next time
                LOGGER.warning("pool ticks: thinning skipped (%s); next try in %gs", exc, self.prune_every)
        if not self.pending:
            return 0
        rows, self.pending = self.pending, []
        self.db.executemany("INSERT INTO pool_ticks VALUES (?, ?, ?, ?, ?, ?)", rows)
        self.db.commit()
        return len(rows)

    def prune(self, before: float) -> None:
        self.db.execute("DELETE FROM pool_ticks WHERE at < ?", (before,))
        self.db.commit()

    def thin(self, before: float, *, after: float = 0.0) -> int:
        """Keep only the last tick of each token in each thin_bucket-second slot between `after` and `before`; tokens on
        the full-keep list keep every tick."""
        bucket = self.thin_bucket
        lo, hi = math.floor(after / bucket) * bucket, math.floor(before / bucket) * bucket
        if hi <= lo:
            return 0
        keep = read_keep_list(self.full_keep_path) if self.full_keep_path else set()
        self.db.execute("CREATE TEMP TABLE IF NOT EXISTS full_keep (mint TEXT PRIMARY KEY)")
        self.db.execute("DELETE FROM full_keep")
        self.db.executemany("INSERT OR IGNORE INTO full_keep VALUES (?)", [(m,) for m in keep])
        cursor = self.db.execute(
            "DELETE FROM pool_ticks WHERE at >= ? AND at < ? AND mint NOT IN (SELECT mint FROM full_keep) AND rowid NOT IN ("
            "SELECT MAX(rowid) FROM pool_ticks WHERE at >= ? AND at < ? GROUP BY mint, CAST(at / ? AS INTEGER))",
            (lo, hi, lo, hi, bucket))
        self.db.commit()
        return cursor.rowcount


def price_sol(base_reserve: float, quote_reserve: float) -> float | None:
    """The pool's price in SOL per token: SOL in the pool over tokens in the pool."""
    if base_reserve <= 0 or quote_reserve <= 0:
        return None
    return quote_reserve / base_reserve


def vault_amount(notification: dict[str, Any]) -> tuple[int, int, float] | None:
    """(subscription id, slot, ui token amount) from an accountNotification, or None."""
    try:
        params = notification["params"]
        result = params["result"]
        amount = result["value"]["data"]["parsed"]["info"]["tokenAmount"]["uiAmount"]
        return int(params["subscription"]), int(result["context"]["slot"]), float(amount or 0)
    except (KeyError, TypeError, ValueError):
        return None


def opening_reading(rpc: Any, token_vault: str, sol_vault: str) -> tuple[int, float, float] | None:
    """(slot, tokens in the pool, SOL in the pool) read once when the watch starts. A subscription only reports
    changes, and a new pool can go ~14 s without a swap, so without this the first price would be the first swap's."""
    try:
        result, error = rpc._call("getMultipleAccounts", [[token_vault, sol_vault], {  # noqa: SLF001
            "encoding": "jsonParsed", "commitment": "confirmed"}])
        if error or not result:
            return None
        base, quote = (float(v["data"]["parsed"]["info"]["tokenAmount"]["uiAmount"] or 0) for v in result["value"])
        return int((result.get("context") or {}).get("slot") or 0), base, quote
    except Exception:  # noqa: BLE001 - the opening reading is a bonus
        return None


def held_grad_mints(paths: Iterable[str | Path]) -> list[str]:
    held: list[str] = []
    for path in paths:
        try:
            agents = json.loads(Path(path).read_text()).get("agents", {})
        except (OSError, ValueError):
            continue
        for account in agents.values():
            held.extend(m for m in (account.get("positions") or {}) if m not in held)
    return held


def watch_targets(
    now: float, graduations: list[tuple[float, str]], held: Iterable[str], fits: Callable[[str, float], bool],
    *, start_after: float, watch_for: float,
) -> dict[str, float]:
    """mint -> watch-until epoch: fitting graduations from `start_after` seconds after they
    graduate for `watch_for` seconds, and every held mint for at least another minute."""
    targets: dict[str, float] = {}
    for at, mint in graduations:
        if at + start_after <= now <= at + start_after + watch_for and fits(mint, at):
            targets[mint] = at + start_after + watch_for
    for mint in held:
        targets[mint] = max(targets.get(mint, 0.0), now + 60.0)
    return targets


def _json(url: str, ctx: ssl.SSLContext) -> Any:
    request = urllib.request.Request(url, headers={"Accept": "application/json",
                                                   "User-Agent": "launch-guard-ticks"})
    with urllib.request.urlopen(request, timeout=10, context=ctx) as response:
        return json.loads(response.read().decode("utf-8"))


def vaults_from_migration(tx: dict[str, Any], mint: str) -> tuple[str, str, str] | None:
    """(pool, token vault, SOL vault) read from the migration transaction itself: the owner that holds both the
    token and wrapped SOL after it. Works a second or two after graduation, before Jupiter lists the pool."""
    meta = tx.get("meta") or {}
    keys = [k["pubkey"] if isinstance(k, dict) else k for k in (tx.get("transaction") or {}).get("message", {}).get("accountKeys", [])]
    token_side: dict[str, str] = {}
    sol_side: dict[str, tuple[float, str]] = {}
    for balance in meta.get("postTokenBalances", []):
        owner, index = balance.get("owner"), balance.get("accountIndex")
        if not owner or index is None or index >= len(keys):
            continue
        if balance.get("mint") == mint:
            token_side.setdefault(owner, keys[index])
        elif balance.get("mint") == WSOL_MINT:
            amount = float((balance.get("uiTokenAmount") or {}).get("uiAmount") or 0)
            if owner not in sol_side or amount > sol_side[owner][0]:
                sol_side[owner] = (amount, keys[index])
    both = [(sol_side[o][0], o) for o in token_side if o in sol_side]
    if not both:
        return None
    _, pool = max(both)
    return pool, token_side[pool], sol_side[pool][1]


def migration_signature(grad_path: str, mint: str) -> str | None:
    """The migration transaction's signature from the graduation log (newest lines first)."""
    try:
        with open(grad_path, "rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - 200_000))
            lines = handle.read().decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if mint in line:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("mint") == mint and row.get("signature"):
                return str(row["signature"])
    return None


def resolve_vaults_early(mint: str, grad_path: str, rpc: Any) -> tuple[str, str, str] | None:
    """The vaults from the migration transaction at 'confirmed' commitment, or None if it is not readable yet."""
    signature = migration_signature(grad_path, mint)
    if not signature:
        return None
    try:
        result, error = rpc._call("getTransaction", [signature, {  # noqa: SLF001
            "encoding": "jsonParsed", "commitment": "confirmed", "maxSupportedTransactionVersion": 0}])
    except Exception as exc:  # noqa: BLE001 - try again next round
        LOGGER.info("pool ticks: migration of %s not readable yet: %s", mint[:8], exc)
        return None
    if error or not result:
        return None
    return vaults_from_migration(result, mint)


def resolve_vaults(mint: str, rpc: Any, ctx: ssl.SSLContext) -> tuple[str, str, str] | None:
    """(pool, token vault, SOL vault) for a graduated token, or None if not found yet."""
    try:
        rows = _json(JUPITER_TOKEN_URL + mint, ctx)
        token = next((t for t in rows or [] if isinstance(t, dict) and t.get("id") == mint), None)
        pool = (token or {}).get("graduatedPool")
        if not pool:
            return None
        vaults = []
        for owned in (mint, WSOL_MINT):
            result, error = rpc._call("getTokenAccountsByOwner", [  # noqa: SLF001
                pool, {"mint": owned}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
            accounts = (result or {}).get("value") or []
            if error or not accounts:
                return None
            vaults.append(accounts[0]["pubkey"])
        return pool, vaults[0], vaults[1]
    except Exception as exc:  # noqa: BLE001 - try again next round
        LOGGER.info("pool ticks: vaults for %s not found: %s", mint[:8], exc)
        return None


async def run(store: TickStore, *, ws_url: str, rpc: Any, index: CreateIndex, grad_path: str,
              books: list[str], start_after: float, watch_for: float, min_creator_sol: float = 10.0) -> None:
    import certifi
    import websockets

    ctx = ssl.create_default_context(cafile=certifi.where())
    vaults: dict[str, tuple[str, str, str]] = {}        # mint -> (pool, token vault, sol vault)
    next_try: dict[str, float] = {}                      # mint -> when to look for its pool again
    while True:
        try:
            async with websockets.connect(ws_url, ssl=ctx, max_size=2**22, ping_interval=20) as ws:
                LOGGER.warning("pool ticks: connected to %s", ws_url.split("?")[0])   # never log the api-key query string
                request_id = 0
                pending: dict[int, tuple[str, str]] = {}  # request id -> (mint, "base"|"quote")
                subs: dict[int, tuple[str, str]] = {}     # subscription id -> (mint, side)
                by_mint: dict[str, list[int]] = {}
                state: dict[str, dict[str, float]] = {}
                last_refresh = last_flush = 0.0
                while True:
                    now = time.time()
                    if now - last_refresh >= 2.0:
                        last_refresh = now
                        index.refresh(now)
                        targets = watch_targets(
                            now, read_graduations(grad_path, now, start_after + watch_for + 60),
                            held_grad_mints(books),
                            lambda m, at: entry_block_reason(
                                index.info(m), at, max_graduation_age_s=60, min_creator_sol=min_creator_sol,
                                max_creator_launches=1) is None,
                            start_after=start_after, watch_for=watch_for)
                        for mint in targets:
                            if mint in by_mint:
                                continue
                            if mint not in vaults:
                                if now < next_try.get(mint, 0.0):
                                    continue
                                found = await asyncio.to_thread(resolve_vaults_early, mint, grad_path, rpc)
                                if found is None:
                                    found = await asyncio.to_thread(resolve_vaults, mint, rpc, ctx)
                                if found is None:
                                    next_try[mint] = now + 2.0    # the migration or Jupiter's listing may not be ready yet
                                    continue
                                vaults[mint] = found
                            by_mint[mint] = []
                            opening = await asyncio.to_thread(opening_reading, rpc, vaults[mint][1], vaults[mint][2])
                            if opening:
                                slot0, base0, quote0 = opening
                                state.setdefault(mint, {}).update({"base": base0, "quote": quote0})
                                first_price = price_sol(base0, quote0)
                                if first_price is not None:
                                    store.add((time.time(), mint, slot0, base0, quote0, first_price))
                            for side, account in (("base", vaults[mint][1]), ("quote", vaults[mint][2])):
                                request_id += 1
                                pending[request_id] = (mint, side)
                                await ws.send(json.dumps({
                                    "jsonrpc": "2.0", "id": request_id, "method": "accountSubscribe",
                                    "params": [account, {"encoding": "jsonParsed",
                                                         "commitment": "processed"}]}))
                        for mint in [m for m in by_mint if m not in targets]:
                            for sub in by_mint.pop(mint):
                                subs.pop(sub, None)
                                request_id += 1
                                await ws.send(json.dumps({"jsonrpc": "2.0", "id": request_id,
                                                          "method": "accountUnsubscribe",
                                                          "params": [sub]}))
                            state.pop(mint, None)
                        if len(vaults) > 2000:
                            for mint in [m for m in vaults if m not in targets]:
                                vaults.pop(mint, None)
                    if now - last_flush >= 1.0:
                        last_flush = now
                        store.flush()
                    try:
                        message = json.loads(await asyncio.wait_for(ws.recv(), timeout=1.0))
                    except asyncio.TimeoutError:
                        continue
                    if "id" in message and message.get("id") in pending:
                        mint, side = pending.pop(message["id"])
                        sub = message.get("result")
                        if isinstance(sub, int):
                            if mint in by_mint:
                                subs[sub] = (mint, side)
                                by_mint[mint].append(sub)
                            else:   # the watch ended before the subscription was confirmed
                                request_id += 1
                                await ws.send(json.dumps({"jsonrpc": "2.0", "id": request_id,
                                                          "method": "accountUnsubscribe",
                                                          "params": [sub]}))
                        continue
                    parsed = vault_amount(message)
                    if parsed is None or parsed[0] not in subs:
                        continue
                    sub, slot, amount = parsed
                    mint, side = subs[sub]
                    book = state.setdefault(mint, {})
                    book[side] = amount
                    price = price_sol(book.get("base", 0.0), book.get("quote", 0.0))
                    if price is not None:
                        store.add((time.time(), mint, slot, book["base"], book["quote"], price))
        except Exception as exc:  # noqa: BLE001 - reconnect and resubscribe
            LOGGER.warning("pool ticks: connection lost (%s); reconnecting", exc)
            store.flush()
            await asyncio.sleep(2.0)


def recorder_rpc_urls(env: Any) -> tuple[str, str]:
    """(HTTP, WebSocket) RPC for the recorder. POOL_TICKS_RPC_HTTP_URL / POOL_TICKS_RPC_WS_URL point only this process
    elsewhere (the public RPC while Helius was capped on 2026-10-26); otherwise the shared SOLANA_RPC_* settings."""
    own = env.get("POOL_TICKS_RPC_HTTP_URL")
    http = own or env.get("SOLANA_RPC_HTTP_URL", "https://api.mainnet-beta.solana.com")
    ws_url = (env.get("POOL_TICKS_RPC_WS_URL") if own else env.get("SOLANA_RPC_WS_URL")) or (
        http.replace("https://", "wss://").replace("http://", "ws://"))
    return http, ws_url


def main(argv: list[str] | None = None) -> None:
    from .eval_cli import _load_dotenv
    from .wallet import SolanaRpc

    _load_dotenv()
    parser = argparse.ArgumentParser(
        prog="launch-guard-pool-ticks",
        description="record grad pools' reserves over a WebSocket (research data, paper only)")
    parser.add_argument("--db", default=os.getenv("POOL_TICKS_DB", DEFAULT_TICKS_DB))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    store = TickStore(args.db, keep_seconds=_env_float("POOL_TICKS_KEEP_DAYS", 7.0) * 86400,
                      full_keep_path=os.getenv("POOL_TICKS_FULL_KEEP_PATH", DEFAULT_FULL_KEEP))
    store.flush()                                      # thins once at startup, then hourly from the loop's flushes
    http, ws_url = recorder_rpc_urls(os.environ)
    start_after = _env_float("GRAD_TICKS_START_SECONDS", 20.0)
    watch_for = _env_float("GRAD_TICKS_WATCH_SECONDS", 720.0)
    books = [os.getenv("GRAD_TAKE_BOOK_PATH", DEFAULT_GRAD_TAKE_BOOK),
             os.getenv("GRAD_SOLO_BOOK_PATH", DEFAULT_GRAD_SOLO_BOOK),
             os.getenv("GRAD_SHADOW_BOOK_PATH", "launch_guard_grad_shadow_capital.json"),
             os.getenv("GRAD_FILTER_BOOK_PATH", "launch_guard_grad_filter_capital.json"),
             os.getenv("GRAD_LATE_BOOK_PATH", "launch_guard_grad_late_capital.json"),
             os.getenv("GRAD_COMBO_BOOK_PATH", "launch_guard_grad_combo_capital.json"),
             os.getenv("GRAD_TRIM_BOOK_PATH", "launch_guard_grad_trim_capital.json"),
             os.getenv("GRAD_TRIMLITE_BOOK_PATH", "launch_guard_grad_trimlite_capital.json"),
             os.getenv("GRAD_TRIMBIG_BOOK_PATH", "launch_guard_grad_trimbig_capital.json"),
             os.getenv("GRAD_RUNNER_BOOK_PATH", "launch_guard_grad_runner_capital.json"),
             os.getenv("GRAD_LATEPOOL_BOOK_PATH", "launch_guard_grad_latepool_capital.json"),
             os.getenv("GRAD_TRIMCREATOR_BOOK_PATH", "launch_guard_grad_trimcreator_capital.json"),
             os.getenv("GRAD_TRIMLOW_BOOK_PATH", "launch_guard_grad_trimlow_capital.json"),
             os.getenv("GRAD_TRIMDUMP_BOOK_PATH", "launch_guard_grad_trimdump_capital.json"),
             os.getenv("GRAD_TRIMBIGWALLET_BOOK_PATH", "launch_guard_grad_trimbigwallet_capital.json"),
             os.getenv("GRAD_TRIMQUIET_BOOK_PATH", "launch_guard_grad_trimquiet_capital.json"),
             os.getenv("GRAD_TRIMBOTH_BOOK_PATH", "launch_guard_grad_trimboth_capital.json"),
             os.getenv("GRAD_TRIMBIGPOOL_BOOK_PATH", "launch_guard_grad_trimbigpool_capital.json"),
             os.getenv("GRAD_TRIMORIG_BOOK_PATH", "launch_guard_grad_trimorig_capital.json"),
             os.getenv("GRAD_TRIM6_BOOK_PATH", "launch_guard_grad_trim6_capital.json"),
             os.getenv("GRAD_TRIMWALLET_BOOK_PATH", "launch_guard_grad_trimwallet_capital.json"),
             os.getenv("GRAD_TRIMRC_BOOK_PATH", "launch_guard_grad_trimrc_capital.json"),
             os.getenv("GRAD_TRIMRC10_BOOK_PATH", "launch_guard_grad_trimrc10_capital.json"),
             os.getenv("GRAD_TRIMRCWIDE_BOOK_PATH", "launch_guard_grad_trimrcwide_capital.json"),
             os.getenv("GRAD_TRIMLITE10_BOOK_PATH", "launch_guard_grad_trimlite10_capital.json"),
             os.getenv("GRAD_TRIMWALLET45_BOOK_PATH", "launch_guard_grad_trimwallet45_capital.json"),
             os.getenv("GRAD_FEWHOLDERS_BOOK_PATH", "launch_guard_grad_fewholders_capital.json"),
             os.getenv("GRAD_FEWLIST_BOOK_PATH", "launch_guard_grad_fewlist_capital.json"),
             os.getenv("GRAD_FEWWIDE_BOOK_PATH", "launch_guard_grad_fewwide_capital.json")]
    index = CreateIndex(days=_env_float("GRAD_TAKE_CREATOR_DAYS", 3.0))
    LOGGER.warning("pool ticks: %s, fitting graduations from +%gs for %gs plus grad-book holdings, "
                   "loaded %d creates", args.db, start_after, watch_for, index.refresh())
    asyncio.run(run(store, ws_url=ws_url, rpc=SolanaRpc(http), index=index,
                    grad_path=os.getenv("GRADUATIONS_PATH", "launch_guard_graduations.jsonl"),
                    books=books, start_after=start_after, watch_for=watch_for,
                    # 3 since 2026-11-11 for grad-trimrcwide-v1; the other books still need a 10 SOL creator buy
                    min_creator_sol=_env_float("POOL_TICKS_MIN_CREATOR_SOL", 10.0)))


if __name__ == "__main__":
    main()
