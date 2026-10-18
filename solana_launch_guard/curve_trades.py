"""pump.fun bonding-curve trade recorder (research only: reads the chain's public log feed, never trades).

Before a token graduates it trades on pump.fun's bonding curve, and every curve buy and sell is public. This records who
bought and sold which token, at what price and how far along the curve, so a replay can ask: do some wallets' curve buys
pick tokens that graduate or run, and could a follower with a few seconds' lag still profit after costs?

Source: Solana's free public websocket (logsSubscribe on the pump.fun program). Each successful trade emits a TradeEvent in
the transaction logs, which carries the mint, wallet, side, SOL, tokens and the curve reserves, so no extra RPC call is
needed. The default is the public endpoint, NOT the private Helius URL, so the app's rate limit is not used up
(CURVE_TRADES_WS_URL overrides it). About 45 trades a second arrive, and most messages are failed bot transactions.

Storage: a 3-minute test showed ~40 trades a second reach rows even at a 10 SOL floor (about 3.5 million rows, 400 MB a
day), so a token's trades are held in memory and written out only once its curve passes CURVE_TRADES_MIN_SOL (default 30 SOL
of real reserves, about 35% of the way to graduation), together with the trades that came before, so the early buyers of
every token that got that far are kept. Trades under CURVE_TRADES_MIN_TRADE_SOL (default 0.05 SOL, about $7) are counted
but not stored. Every token leaves one summary line in `curve_tokens` (counts, peak, buyers), which is the negative side of
any comparison. Nothing is deleted. Graduation is not in the event: join `curve_tokens.mint` to launch_guard_graduations.jsonl.

Tables in launch_guard_curve_trades.db:
  curve_trades(at, slot, ts, mint, wallet, is_buy, sol, tokens, vsol, vtok, rsol)
      at = when we received it, ts = the chain's own time (at - ts is the feed lag), sol and rsol in SOL, vsol/vtok the
      virtual reserves (price in SOL = vsol / vtok, adjusted for 6 token decimals), rsol = real SOL on the curve.
  curve_tokens(mint, first_at, last_at, trades, buys, sells, buyers, max_rsol, persisted)
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import os
import sqlite3
import ssl
import struct
import time
from collections.abc import Iterable
from typing import Any

from .momentum_take_shadow import _env_float

LOGGER = logging.getLogger("solana_launch_guard.curve_trades")

PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUBLIC_WS = "wss://api.mainnet-beta.solana.com"
DEFAULT_DB = "launch_guard_curve_trades.db"
TRADE_EVENT = bytes.fromhex("bddb7fd34ee661ee")      # sha256("event:TradeEvent")[:8], Anchor's event tag
TRADE_LEN = 129                                      # tag + mint + sol + tokens + side + wallet + ts + 4 reserves
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
COLUMNS = ("at", "slot", "ts", "mint", "wallet", "is_buy", "sol", "tokens", "vsol", "vtok", "rsol")


def b58(raw: bytes) -> str:
    number, out = int.from_bytes(raw, "big"), ""
    while number:
        number, rem = divmod(number, 58)
        out = B58[rem] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + out


def parse_trade(data: bytes) -> dict[str, Any] | None:
    """One TradeEvent payload as a flat dict, or None when it is a different event or too short."""
    if len(data) < TRADE_LEN or data[:8] != TRADE_EVENT:
        return None
    sol, tokens = struct.unpack("<QQ", data[40:56])
    ts, vsol, vtok, rsol, _rtok = struct.unpack("<qQQQQ", data[89:129])
    return {"ts": ts, "mint": b58(data[8:40]), "wallet": b58(data[57:89]), "is_buy": 1 if data[56] else 0,
            "sol": sol / 1e9, "tokens": tokens / 1e6, "vsol": vsol / 1e9, "vtok": vtok / 1e6, "rsol": rsol / 1e9}


def trades_in(message: dict[str, Any], now: float) -> list[dict[str, Any]]:
    """Every successful trade a logsSubscribe notification carries (failed transactions carry none that happened)."""
    value = ((message.get("params") or {}).get("result") or {}).get("value") or {}
    if value.get("err") or not value.get("logs"):
        return []
    slot = ((message.get("params") or {}).get("result") or {}).get("context", {}).get("slot")
    out = []
    for line in value["logs"]:
        if not line.startswith("Program data: "):
            continue
        try:
            trade = parse_trade(base64.b64decode(line[14:]))
        except Exception:  # noqa: BLE001 - one odd log line must not stop the feed
            continue
        if trade:
            out.append({"at": now, "slot": slot, **trade})
    return out


class CurveStore:
    def __init__(self, path: str) -> None:
        self.db = sqlite3.connect(path, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS curve_trades (at REAL, slot INTEGER, ts INTEGER, mint TEXT, wallet TEXT, "
                        "is_buy INTEGER, sol REAL, tokens REAL, vsol REAL, vtok REAL, rsol REAL)")
        self.db.execute("CREATE INDEX IF NOT EXISTS curve_trades_mint ON curve_trades (mint, at)")
        self.db.execute("CREATE INDEX IF NOT EXISTS curve_trades_wallet ON curve_trades (wallet, at)")
        self.db.execute("CREATE TABLE IF NOT EXISTS curve_tokens (mint TEXT PRIMARY KEY, first_at REAL, last_at REAL, "
                        "trades INTEGER, buys INTEGER, sells INTEGER, buyers INTEGER, max_rsol REAL, persisted INTEGER)")
        self.db.commit()

    def add_trades(self, rows: Iterable[dict[str, Any]]) -> None:
        self.db.executemany(f"INSERT INTO curve_trades VALUES ({','.join('?' * len(COLUMNS))})",
                            [tuple(r[c] for c in COLUMNS) for r in rows])
        self.db.commit()

    def add_tokens(self, tokens: Iterable[tuple[str, "Token"]]) -> None:
        self.db.executemany("INSERT OR REPLACE INTO curve_tokens VALUES (?,?,?,?,?,?,?,?,?)",
                            [(mint, t.first_at, t.last_at, t.trades, t.buys, t.sells, len(t.buyers), t.max_rsol,
                              int(t.persisted)) for mint, t in tokens])
        self.db.commit()


class Token:
    __slots__ = ("first_at", "last_at", "trades", "buys", "sells", "buyers", "max_rsol", "persisted", "buffer")

    def __init__(self, at: float) -> None:
        self.first_at = self.last_at = at
        self.trades = self.buys = self.sells = 0
        self.buyers: set[str] = set()
        self.max_rsol = 0.0
        self.persisted = False
        self.buffer: list[dict[str, Any]] = []


class Recorder:
    """Holds each live token's trades; writes them once its curve passes `min_sol`, and a summary when it goes quiet."""

    def __init__(self, store: CurveStore, min_sol: float = 30.0, quiet_seconds: float = 600.0,
                 min_trade_sol: float = 0.05) -> None:
        self.store, self.min_sol, self.quiet_seconds, self.min_trade_sol = store, min_sol, quiet_seconds, min_trade_sol
        self.tokens: dict[str, Token] = {}
        self.pending: list[dict[str, Any]] = []
        self.seen = self.written = 0

    def handle(self, trade: dict[str, Any]) -> None:
        self.seen += 1
        token = self.tokens.get(trade["mint"])
        if token is None:
            token = self.tokens[trade["mint"]] = Token(trade["at"])
        token.last_at = trade["at"]
        token.trades += 1
        token.max_rsol = max(token.max_rsol, trade["rsol"])
        if trade["is_buy"]:
            token.buys += 1
            token.buyers.add(trade["wallet"])
        else:
            token.sells += 1
        if token.persisted:
            if trade["sol"] >= self.min_trade_sol:
                self.pending.append(trade)
        else:
            if trade["sol"] >= self.min_trade_sol:
                token.buffer.append(trade)
            if token.max_rsol >= self.min_sol:
                token.persisted = True
                self.pending.extend(token.buffer)
                token.buffer = []

    def flush(self, now: float) -> None:
        """Write the pending trades and retire the tokens that have been quiet for `quiet_seconds`."""
        if self.pending:
            self.store.add_trades(self.pending)
            self.written += len(self.pending)
            self.pending = []
        quiet = [m for m, t in self.tokens.items() if now - t.last_at >= self.quiet_seconds]
        if quiet:
            self.store.add_tokens([(m, self.tokens[m]) for m in quiet])
            for m in quiet:
                del self.tokens[m]


async def run(recorder: Recorder, ws_url: str, stall_seconds: float = 45.0) -> None:
    import certifi
    import websockets

    context = ssl.create_default_context(cafile=certifi.where())
    backoff = 1.0
    while True:
        try:
            async with websockets.connect(ws_url, ssl=context, ping_interval=20, ping_timeout=20, max_size=4_000_000) as ws:
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "logsSubscribe",
                                          "params": [{"mentions": [PUMP_PROGRAM]}, {"commitment": "confirmed"}]}))
                LOGGER.warning("curve trades: subscribed to the pump.fun program logs")
                backoff, last_flush, last_report, report_seen = 1.0, time.time(), time.time(), recorder.seen
                while True:
                    message = json.loads(await asyncio.wait_for(ws.recv(), stall_seconds))
                    now = time.time()
                    for trade in trades_in(message, now):
                        recorder.handle(trade)
                    if now - last_flush >= 2.0:
                        recorder.flush(now)
                        last_flush = now
                    if now - last_report >= 300.0:
                        LOGGER.warning("curve trades: %.1f trades/s, %d live tokens, %d rows written",
                                       (recorder.seen - report_seen) / (now - last_report), len(recorder.tokens), recorder.written)
                        last_report, report_seen = now, recorder.seen
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - reconnect; the open tokens stay in memory
            LOGGER.warning("curve trades: connection lost (%s); reconnecting in %gs", str(exc)[:120], backoff)
            try:
                recorder.flush(time.time())
            except sqlite3.Error as db_exc:          # a locked or full database must not end the recorder
                LOGGER.warning("curve trades: flush failed (%s); rows stay pending", db_exc)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)


def main(argv: list[str] | None = None) -> None:
    from .eval_cli import _load_dotenv

    _load_dotenv()
    parser = argparse.ArgumentParser(prog="launch-guard-curve-trades", description=__doc__)
    parser.add_argument("--db", default=os.getenv("CURVE_TRADES_DB", DEFAULT_DB))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    min_sol = _env_float("CURVE_TRADES_MIN_SOL", 30.0)
    ws_url = os.getenv("CURVE_TRADES_WS_URL", PUBLIC_WS)
    LOGGER.warning("curve trades (research only, never trades): %s, keep a token's trades once its curve passes %g SOL",
                   args.db, min_sol)
    asyncio.run(run(Recorder(CurveStore(args.db), min_sol=min_sol,
                             min_trade_sol=_env_float("CURVE_TRADES_MIN_TRADE_SOL", 0.05)), ws_url))


if __name__ == "__main__":
    main()
