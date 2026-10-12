"""rug-autopsy: classify every grad-book rug from the chain, minutes after it happens (research only).

A "rug" here is a closed grad-book trade at -50% or worse. For each new one (once per token) it reads the pool's
SOL vault transactions around our exit and records who emptied it:
  * the transaction that took the most SOL out (SOL taken, share of the pool's SOL, signer, tokens sold, share of
    supply sold, the signer's balance before it);
  * whether the signer is the token's creator, received tokens from the creator, or is a fresh wallet (age);
  * whether the creator built the pool themselves (deposited their tokens into it) and how big the pool was;
  * how many distinct wallets sold in the 60 s before the pull.
Lines go to launch_guard_rug_autopsy.jsonl. It never trades and never touches a book; failures are written as
{"error": ...} for that token and the loop carries on.

Calls: Jupiter's token API (graduatedPool) and Helius JSON-RPC (SOLANA_RPC_HTTP_URL), roughly 20-120 per rug.
"""
from __future__ import annotations

import glob
import json
import logging
import os
import ssl
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from .grad_take_shadow import CreateIndex
from .holder_forensics import rpc_call
from .momentum_take_shadow import _env_float

LOGGER = logging.getLogger("solana_launch_guard.rug_autopsy")
DEFAULT_PATH = "launch_guard_rug_autopsy.jsonl"
WSOL = "So11111111111111111111111111111111111111112"
RUG_PCT = -50.0


def _keys(tx: dict[str, Any]) -> list[str]:
    return [k["pubkey"] if isinstance(k, dict) else k for k in tx["transaction"]["message"]["accountKeys"]]


def signers(tx: dict[str, Any]) -> list[str]:
    return [k["pubkey"] for k in tx["transaction"]["message"]["accountKeys"] if isinstance(k, dict) and k.get("signer")]


def _ui(balance: dict[str, Any]) -> float:
    return float((balance.get("uiTokenAmount") or {}).get("uiAmount") or 0)


def vault_delta(tx: dict[str, Any], vault: str) -> tuple[float, float] | None:
    """(change, balance before) of a token account (the pool's SOL vault) in one transaction, or None if untouched."""
    meta, keys = tx.get("meta") or {}, _keys(tx)
    pre = [b for b in meta.get("preTokenBalances", []) if keys[b["accountIndex"]] == vault]
    post = [b for b in meta.get("postTokenBalances", []) if keys[b["accountIndex"]] == vault]
    if not (pre and post):
        return None
    return _ui(post[0]) - _ui(pre[0]), _ui(pre[0])


def owner_deltas(tx: dict[str, Any], mint: str) -> dict[str, tuple[float, float]]:
    """owner -> (token change, balance before) for one mint in one transaction."""
    meta = tx.get("meta") or {}
    out: dict[str, list[float]] = {}
    for key, sign in (("preTokenBalances", -1), ("postTokenBalances", 1)):
        for b in meta.get(key, []):
            if b.get("mint") == mint and b.get("owner"):
                row = out.setdefault(b["owner"], [0.0, 0.0])
                row[0] += sign * _ui(b)
                if sign < 0:
                    row[1] += _ui(b)
    return {o: (v[0], v[1]) for o, v in out.items()}


def classify(pull: dict[str, Any]) -> str:
    """One label for the pull, from the facts gathered."""
    if pull.get("seller_is_creator"):
        return "creator sold"
    if pull.get("seller_got_tokens_from_creator"):
        return "creator-linked wallet sold"
    if pull.get("share_of_pool_sol_pct", 0) >= 50 and pull.get("seller_share_of_supply_pct", 0) >= 5:
        return "large holder dumped into a thin pool"
    return "other"


def rpc_tx(signature: str, call: Callable[..., Any]) -> dict[str, Any] | None:
    for version in (1, 0):
        try:
            tx = call("getTransaction", [signature, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": version}])
        except Exception:  # noqa: BLE001 - the next version may work
            continue
        if tx:
            return tx
    return None


def window_signatures(vault: str, start: float, end: float, call: Callable[..., Any], pages: int = 8) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    before = None
    for _ in range(pages):
        cfg: dict[str, Any] = {"limit": 1000}
        if before:
            cfg["before"] = before
        rows = call("getSignaturesForAddress", [vault, cfg]) or []
        if not rows:
            break
        out += [r for r in rows if r.get("blockTime") and start <= r["blockTime"] <= end and not r.get("err")]
        if rows[-1].get("blockTime") and rows[-1]["blockTime"] < start:
            break
        before = rows[-1]["signature"]
    return out


def biggest_drop_time(mint: str, closed_at: float, db_path: str | Path = "launch_guard_pool_ticks.db",
                      opened_at: float | None = None) -> float | None:
    """When the pool's SOL reserve fell furthest between two consecutive recorded updates near our exit (epoch
    seconds), so the pull can be found among hundreds of swaps. None when the recorder has no ticks for it."""
    import sqlite3

    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        rows = con.execute("SELECT at, quote_reserve FROM pool_ticks WHERE mint=? AND at BETWEEN ? AND ? ORDER BY at",
                           (mint, min(closed_at - 200, opened_at if opened_at is not None else closed_at),
                            closed_at + 40)).fetchall()
        con.close()
    except Exception:  # noqa: BLE001 - the recorder is optional
        return None
    # the largest SOL outflow in one step (at least 5% of the pool): a percentage alone would pick the noise of a
    # pool that is already nearly empty after the pull
    best, when = 0.0, None
    for (a0, q0), (a1, q1) in zip(rows, rows[1:]):
        if q0 and (q1 - q0) / q0 <= -0.05 and q0 - q1 > best:
            best, when = q0 - q1, a1
    return when


def autopsy(mint: str, closed_at: float, creator: str | None, *, call: Callable[..., Any] = rpc_call,
            pool_of: Callable[[str], str | None], max_txs: int = 60,
            drop_time: Callable[..., float | None] = biggest_drop_time, opened_at: float | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {"mint": mint, "closed_at": closed_at, "creator": creator}
    pool = pool_of(mint)
    if not pool:
        return {**result, "error": "no graduated pool found"}
    accounts = call("getTokenAccountsByOwner", [pool, {"mint": WSOL}, {"encoding": "jsonParsed"}])["value"]
    if not accounts:
        return {**result, "error": "no SOL vault"}
    vault = accounts[0]["pubkey"]
    supply = float(call("getTokenSupply", [mint])["value"]["uiAmount"] or 0)
    when = drop_time(mint, closed_at, opened_at=opened_at) if opened_at is not None else drop_time(mint, closed_at)
    start, end = (when - 20, when + 20) if when is not None else (closed_at - 200, closed_at + 40)
    sigs = window_signatures(vault, start, end, call)
    result.update(pool=pool, sol_vault=vault, signatures_in_window=len(sigs))
    if when is not None:        # narrow hundreds of swaps to the few around the biggest reserve drop
        sigs = sorted((s for s in sigs if abs(s["blockTime"] - when) <= 6), key=lambda s: abs(s["blockTime"] - when))
        result["pull_located_from_pool_ticks"] = True
    txs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for sig in sigs[:max_txs]:
        tx = rpc_tx(sig["signature"], call)
        if tx and not (tx.get("meta") or {}).get("err"):
            txs.append((sig, tx))
    best = None
    sellers: set[str] = set()
    for sig, tx in txs:
        flow = vault_delta(tx, vault)
        if not flow:
            continue
        if flow[0] < 0 and sig["blockTime"] >= closed_at - 60:
            sellers.update(signers(tx)[:1])
        if best is None or flow[0] < best[0][0]:
            best = (flow, sig, tx)
    if best is None:
        return {**result, "error": "no pool transaction found in the window (history too old or too thin)"}
    (delta, before), sig, tx = best
    seller = (signers(tx) or [None])[0]
    deltas = owner_deltas(tx, mint)
    sold, held_before = deltas.get(seller, (0.0, 0.0)) if seller else (0.0, 0.0)
    pull = {"pull_signature": sig["signature"], "seconds_from_exit": sig["blockTime"] - closed_at,
            "pool_sol_before": round(before, 1), "sol_taken": round(-delta, 1),
            "share_of_pool_sol_pct": round(-delta / before * 100, 1) if before else None,
            "seller": seller, "tokens_sold": round(-sold), "seller_balance_before": round(held_before),
            "seller_share_of_supply_pct": round(-sold / supply * 100, 1) if supply else None,
            "seller_is_creator": bool(seller and seller == creator),
            "distinct_sellers_60s_before": len(sellers)}
    if creator:
        created = call("getSignaturesForAddress", [creator, {"limit": 60}]) or []
        got: set[str] = set()
        built_pool = False
        for s in created:
            ctx_tx = rpc_tx(s["signature"], call)
            if not ctx_tx:
                continue
            d = owner_deltas(ctx_tx, mint)
            if d.get(creator, (0, 0))[0] < 0:
                for owner, (change, _) in d.items():
                    if change > 0:
                        got.add(owner)
                        if owner == pool:
                            built_pool = True
        pull["seller_got_tokens_from_creator"] = bool(seller and seller in got)
        pull["creator_deposited_tokens_into_pool"] = built_pool
    if seller:
        age = call("getSignaturesForAddress", [seller, {"limit": 1000}]) or []
        if age and len(age) < 1000 and age[-1].get("blockTime"):
            pull["seller_wallet_age_hours"] = round((sig["blockTime"] - age[-1]["blockTime"]) / 3600, 1)
        pull["seller_recent_transactions"] = len(age)
    pull["label"] = classify(pull)
    return {**result, **pull}


TRANSIENT = ("429", "timed out", "Temporary", "URLError", "Connection")


def finished_mints(lines: list[str]) -> set[str]:
    """Mints with a usable autopsy. A record that failed for a passing reason (rate limit, timeout) is not
    finished, so the loop tries that rug again while it is still recent enough to read."""
    done: set[str] = set()
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not any(word in str(row.get("error") or "") for word in TRANSIENT):
            done.add(row.get("mint"))
    return done


def pending_rugs(done: set[str], now: float, *, min_age: float = 90.0, max_age: float = 4 * 3600.0) -> list[dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for path in glob.glob("launch_guard_grad_*_capital.json"):
        try:
            data = json.loads(Path(path).read_text())
        except (OSError, ValueError):
            continue
        for _, account in (data.get("agents") or {}).items():
            for t in account.get("completed_trades", []):
                try:
                    closed = datetime.fromisoformat(t["closed_at"]).timestamp()
                except (KeyError, ValueError):
                    continue
                if (t.get("return_pct", 0) <= RUG_PCT and t["mint"] not in done and t["mint"] not in out
                        and min_age <= now - closed <= max_age):
                    try:
                        opened = datetime.fromisoformat(t["opened_at"]).timestamp()
                    except (KeyError, ValueError):
                        opened = None
                    out[t["mint"]] = {"mint": t["mint"], "closed_at": closed, "opened_at": opened,
                                      "return_pct": t["return_pct"]}
    return sorted(out.values(), key=lambda r: r["closed_at"])


def main() -> None:
    import certifi

    from .eval_cli import _load_dotenv
    from .pool_ticks import JUPITER_TOKEN_URL, _json

    _load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    out_path = Path(os.getenv("RUG_AUTOPSY_PATH", DEFAULT_PATH))
    interval = _env_float("RUG_AUTOPSY_INTERVAL_SECONDS", 60.0)
    ctx = ssl.create_default_context(cafile=certifi.where())
    index = CreateIndex(days=_env_float("GRAD_TAKE_CREATOR_DAYS", 3.0), keep_seconds=3 * 86400)
    LOGGER.warning("rug autopsy (research only): grad-book trades at %g%% or worse, %d creates loaded", RUG_PCT, index.refresh())

    def pool_of(mint: str) -> str | None:
        rows = _json(JUPITER_TOKEN_URL + mint, ctx)
        token = next((t for t in rows or [] if isinstance(t, dict) and t.get("id") == mint), None)
        return (token or {}).get("graduatedPool")

    while True:
        try:
            now = time.time()
            done = set()
            if out_path.exists():
                done = finished_mints([line for line in out_path.read_text().splitlines() if line.strip()])
            index.refresh(now)
            for rug in pending_rugs(done, now)[:3]:
                creator = (index.info(rug["mint"]) or {}).get("creator")
                try:
                    record = autopsy(rug["mint"], rug["closed_at"], creator, pool_of=pool_of, opened_at=rug.get("opened_at"))
                except Exception as exc:  # noqa: BLE001 - one bad token must not stop the loop
                    record = {"mint": rug["mint"], "closed_at": rug["closed_at"], "error": str(exc)[:160]}
                record["return_pct"] = round(rug["return_pct"], 1)
                with out_path.open("a") as handle:
                    handle.write(json.dumps(record) + "\n")
                LOGGER.info("autopsy %s %+.0f%%: %s", rug["mint"][:8], rug["return_pct"],
                            record.get("label") or record.get("error"))
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("rug autopsy cycle skipped: %s", exc)
        time.sleep(interval)


if __name__ == "__main__":
    main()
