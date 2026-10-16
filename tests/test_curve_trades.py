from __future__ import annotations

import base64
import struct

from solana_launch_guard.curve_trades import (
    CurveStore, Recorder, TRADE_EVENT, b58, parse_trade, trades_in)

MINT, WALLET = bytes(range(1, 33)), bytes(range(40, 72))


def _event(sol=0.5, tokens=2_000_000.0, buy=True, rsol=12.0, extra=b""):
    return (TRADE_EVENT + MINT + struct.pack("<QQ", int(sol * 1e9), int(tokens * 1e6)) + bytes([1 if buy else 0]) + WALLET
            + struct.pack("<qQQQQ", 1_800_000_000, int((30 + rsol) * 1e9), int(1e15), int(rsol * 1e9), int(7e14)) + extra)


def _message(data: bytes, err=None, slot=77):
    return {"params": {"result": {"context": {"slot": slot}, "value": {
        "err": err, "logs": ["Program log: x", "Program data: " + base64.b64encode(data).decode()]}}}}


def test_parse_trade_reads_the_fields_and_ignores_other_events():
    t = parse_trade(_event(sol=0.25, tokens=1_000_000.0, buy=False, rsol=40.0, extra=b"\0" * 80))
    assert t["mint"] == b58(MINT) and t["wallet"] == b58(WALLET) and t["is_buy"] == 0
    assert t["sol"] == 0.25 and t["tokens"] == 1_000_000.0 and t["rsol"] == 40.0 and t["vsol"] == 70.0 and t["ts"] == 1_800_000_000
    assert parse_trade(b"\x01" * 8 + _event()[8:]) is None          # some other event's tag
    assert parse_trade(_event()[:100]) is None                      # truncated


def test_trades_in_skips_failed_transactions():
    assert len(trades_in(_message(_event()), 5.0)) == 1 and trades_in(_message(_event()), 5.0)[0]["slot"] == 77
    assert trades_in(_message(_event(), err={"InstructionError": [0, "x"]}), 5.0) == []
    assert trades_in({"params": {"result": {"value": {"err": None, "logs": ["Program data: !!notbase64"]}}}}, 5.0) == []


def test_recorder_keeps_a_token_only_after_its_curve_passes_the_floor(tmp_path):
    store = CurveStore(str(tmp_path / "c.db"))
    rec = Recorder(store, min_sol=10.0, quiet_seconds=60.0, min_trade_sol=0.05)

    def trade(mint, at, rsol, buy=True, wallet="w"):
        return {"at": at, "slot": 1, "ts": 1, "mint": mint, "wallet": wallet, "is_buy": int(buy), "sol": 0.1,
                "tokens": 1.0, "vsol": 30 + rsol, "vtok": 1.0, "rsol": rsol}

    for i in range(3):
        rec.handle(trade("dies", 100.0 + i, 0.5, wallet=f"d{i}"))
    rec.handle(trade("runs", 100.0, 2.0, wallet="early"))
    rec.handle(trade("runs", 101.0, 11.0, wallet="late"))           # passes the floor: the early buy is kept too
    rec.handle(trade("runs", 102.0, 12.0, buy=False, wallet="late"))
    rec.handle({**trade("runs", 103.0, 12.5, wallet="dust"), "sol": 0.001})    # counted, not stored
    rec.flush(110.0)
    rows = store.db.execute("SELECT mint, wallet FROM curve_trades ORDER BY at").fetchall()
    assert rows == [("runs", "early"), ("runs", "late"), ("runs", "late")]
    rec.flush(300.0)                                                 # both tokens are quiet: summaries written
    summary = {r[0]: r[1:] for r in store.db.execute(
        "SELECT mint, trades, buys, sells, buyers, max_rsol, persisted FROM curve_tokens")}
    assert summary["dies"] == (3, 3, 0, 3, 0.5, 0) and summary["runs"] == (4, 3, 1, 3, 12.5, 1)
    assert rec.tokens == {}
