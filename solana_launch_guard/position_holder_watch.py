"""position-holder-watch: read the top wallets of every token a book is holding, every few seconds (research only).

holder_watch (30-90 s after graduation) shows the opener holding ~13% right up to the last look, and the pull then lands
at a median +116 s, while the books are in the trade. Nothing has been watching the wallets in that window. This reads
the chain for each token a watched book currently holds, every POSITION_HOLDER_EVERY seconds (default 5) until the
position closes and for POSITION_HOLDER_TAIL seconds after it (default 40, to catch what the wallets do around a dump),
and appends one line per reading to launch_guard_position_holders.jsonl: when, seconds since graduation, seconds since
our entry, the top 5 wallets with their share of supply (pool and curve left out), and the wallets' total share.
scripts/holder_precursor_report.py then lines the readings up against each autopsied pull (rug_autopsy) and against the
tokens that did not rug, to see whether the opener's balance moves, or a new wallet appears, before the pool is dumped.

It never trades, never exits and never touches a book. Four JSON-RPC calls per reading on SOLANA_RPC_HTTP_URL; with
about 25 trades a day that is about 1,000 readings, 4,000 calls, a day.
"""
from __future__ import annotations

import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from .grad_take_shadow import CreateIndex, read_graduations
from .holder_forensics import holder_forensics
from .momentum_take_shadow import _env_float

LOGGER = logging.getLogger("solana_launch_guard.position_holder_watch")
DEFAULT_OUT = "launch_guard_position_holders.jsonl"
DEFAULT_BOOKS = ("launch_guard_grad_trimlite_capital.json", "launch_guard_grad_trimorig_capital.json",
                 "launch_guard_grad_trimwallet_capital.json")


def held_positions(paths: list[str]) -> dict[str, float]:
    """mint -> the earliest `opened_at` (epoch) of any watched book's open position in it."""
    held: dict[str, float] = {}
    for path in paths:
        try:
            agents = json.loads(Path(path).read_text()).get("agents", {})
        except (OSError, ValueError):
            continue
        for account in agents.values():
            for mint, position in (account.get("positions") or {}).items():
                try:
                    opened = datetime.fromisoformat(str(position["opened_at"])).timestamp()
                except (KeyError, ValueError):
                    continue
                held[mint] = min(opened, held.get(mint, opened))
    return held


def watch_list(held: dict[str, float], tails: dict[str, tuple[float, float]], now: float,
               tail_seconds: float) -> dict[str, float]:
    """mint -> our entry time, for the mints to read now: the ones held, plus the ones whose position closed less than
    `tail_seconds` ago. `tails` remembers (when the mint was last seen held, its entry time)."""
    for mint, opened in held.items():
        tails[mint] = (now, opened)
    for mint in [m for m, (seen, _) in tails.items() if m not in held and now - seen > tail_seconds]:
        del tails[mint]
    return {m: opened for m, (_, opened) in tails.items()}


def due(mint: str, last_read: dict[str, float], now: float, every: float) -> bool:
    return now - last_read.get(mint, 0.0) >= every


def record(mint: str, at: float, graduated_at: float | None, opened: float, forensics: dict[str, Any]) -> dict[str, Any]:
    return {"mint": mint, "at": round(at, 2), "since_grad_s": round(at - graduated_at, 1) if graduated_at else None,
            "since_entry_s": round(at - opened, 1) if opened else None, "top_wallets": forensics.get("hf_top_wallets"),
            "top1_pct": forensics.get("hf_top1_pct"), "wallets_pct": forensics.get("hf_wallets_pct"),
            "pool_pct": forensics.get("hf_pool_pct")}


def main() -> None:
    from .eval_cli import _load_dotenv

    _load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    every = _env_float("POSITION_HOLDER_EVERY", 5.0)
    tail_seconds = _env_float("POSITION_HOLDER_TAIL", 40.0)
    out_path = Path(os.getenv("POSITION_HOLDER_PATH", DEFAULT_OUT))
    books = [b for b in os.getenv("POSITION_HOLDER_BOOKS", ",".join(DEFAULT_BOOKS)).split(",") if b.strip()]
    grad_path = os.getenv("GRADUATIONS_PATH", "launch_guard_graduations.jsonl")
    index = CreateIndex(days=_env_float("GRAD_TAKE_CREATOR_DAYS", 3.0))
    LOGGER.warning("position holder watch (research only): books %s, every %gs while held and %gs after, %d creates loaded",
                   ", ".join(Path(b).stem for b in books), every, tail_seconds, index.refresh())
    pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="pos-holders")
    tails: dict[str, tuple[float, float]] = {}
    last_read: dict[str, float] = {}
    busy: set[str] = set()

    def reading(mint: str, creator: str | None, graduated_at: float | None, opened: float) -> None:
        try:
            forensics = holder_forensics(mint, creator=creator)
            if forensics:
                with out_path.open("a") as handle:
                    handle.write(json.dumps(record(mint, time.time(), graduated_at, opened, forensics)) + "\n")
        except Exception as exc:  # noqa: BLE001 - research data only
            LOGGER.info("position holder reading for %s failed: %s", mint[:8], exc)
        finally:
            busy.discard(mint)

    while True:
        try:
            now = time.time()
            index.refresh(now)
            graduated = {m: at for at, m in read_graduations(grad_path, now, 3600)}
            for mint, opened in watch_list(held_positions(books), tails, now, tail_seconds).items():
                if mint in busy or not due(mint, last_read, now, every):
                    continue
                last_read[mint] = now
                busy.add(mint)
                pool.submit(reading, mint, (index.info(mint) or {}).get("creator"), graduated.get(mint), opened)
            if len(last_read) > 2000:
                last_read = {m: t for m, t in last_read.items() if m in tails}
        except Exception as exc:  # noqa: BLE001 - keep watching
            LOGGER.warning("position holder watch cycle skipped: %s", exc)
        time.sleep(1.0)


if __name__ == "__main__":
    main()
