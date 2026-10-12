"""creator-watch: log the creator wallet's share of a token's supply while we hold it (research only).

Every fitting graduation (the same profile the grad books buy) is followed from CREATOR_WATCH_START_SECONDS
(20) to CREATOR_WATCH_SECONDS (600) after graduation, one reading every CREATOR_WATCH_INTERVAL_SECONDS (10):
the creator wallet's balance of the token as a percentage of supply. The creator starts near 79% on these
tokens (it bought the whole curve), so what matters is whether, and how long before a pull, that share falls.
Lines go to launch_guard_creator_watch.jsonl: {at, mint, offset_s, creator_pct}. Nothing here trades or exits.

One JSON-RPC call per reading (getTokenAccountsByOwner) plus one getTokenSupply per token, on the Helius URL
in SOLANA_RPC_HTTP_URL. Failures are skipped and never raise.
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .grad_take_shadow import CreateIndex, entry_block_reason, read_graduations
from .holder_forensics import rpc_call
from .momentum_take_shadow import _env_float

LOGGER = logging.getLogger("solana_launch_guard.creator_watch")
DEFAULT_PATH = "launch_guard_creator_watch.jsonl"


def creator_share(mint: str, creator: str, supply: float, *, call: Callable[..., Any] = rpc_call) -> float | None:
    """The creator wallet's share of supply in percent (0.0 when it holds none); None when the read failed."""
    if supply <= 0:
        return None
    try:
        accounts = call("getTokenAccountsByOwner", [creator, {"mint": mint}, {"encoding": "jsonParsed"}])["value"]
        held = sum(float(((a.get("account") or {}).get("data") or {}).get("parsed", {}).get("info", {})
                         .get("tokenAmount", {}).get("amount") or 0) for a in accounts)
        return round(held / supply * 100, 2)
    except Exception as exc:  # noqa: BLE001 - research data only
        LOGGER.info("creator share of %s failed: %s", mint[:8], exc)
        return None


def due_readings(graduated_at: float, last_offset: float | None, now: float, *, start: float, stop: float,
                 interval: float) -> bool:
    """True when this token is inside its watch window and the last reading is at least `interval` old."""
    offset = now - graduated_at
    if offset < start or offset > stop:
        return False
    return last_offset is None or offset - last_offset >= interval - 0.5


def main() -> None:
    from .eval_cli import _load_dotenv

    _load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    start = _env_float("CREATOR_WATCH_START_SECONDS", 20.0)
    stop = _env_float("CREATOR_WATCH_SECONDS", 600.0)
    interval = _env_float("CREATOR_WATCH_INTERVAL_SECONDS", 10.0)
    out_path = Path(os.getenv("CREATOR_WATCH_PATH", DEFAULT_PATH))
    grad_path = os.getenv("GRADUATIONS_PATH", "launch_guard_graduations.jsonl")
    max_age = _env_float("GRAD_TAKE_MAX_GRADUATION_AGE_SECONDS", 60.0)
    min_sol = _env_float("GRAD_TAKE_MIN_CREATOR_BUY_SOL", 10.0)
    max_launches = int(_env_float("GRAD_TAKE_MAX_CREATOR_LAUNCHES", 1))
    index = CreateIndex(days=_env_float("GRAD_TAKE_CREATOR_DAYS", 3.0))
    LOGGER.warning("creator watch (logging only): fitting graduations from +%gs to +%gs, every %gs, %d creates loaded",
                   start, stop, interval, index.refresh())
    supplies: dict[str, float] = {}
    last: dict[str, tuple[float, float]] = {}
    pending: set[str] = set()
    pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="creator-watch")

    def reading(mint: str, creator: str, graduated_at: float) -> None:
        try:
            if mint not in supplies:
                supplies[mint] = float(rpc_call("getTokenSupply", [mint])["value"]["amount"])
            now = time.time()
            share = creator_share(mint, creator, supplies[mint])
            if share is not None:
                with out_path.open("a") as handle:
                    handle.write(json.dumps({"at": round(now, 1), "mint": mint, "offset_s": round(now - graduated_at, 1),
                                             "creator_pct": share}) + "\n")
        except Exception as exc:  # noqa: BLE001
            LOGGER.info("creator watch reading for %s failed: %s", mint[:8], exc)
        finally:
            pending.discard(mint)

    while True:
        try:
            now = time.time()
            index.refresh(now)
            for graduated_at, mint in read_graduations(grad_path, now, stop):
                info = index.info(mint)
                if info is None or mint in pending:
                    continue
                if entry_block_reason(info, graduated_at, max_graduation_age_s=max_age, min_creator_sol=min_sol,
                                      max_creator_launches=max_launches) is not None:
                    continue
                offset = now - graduated_at
                last_offset = (last.get(mint) or (0.0, None))[1]
                if due_readings(graduated_at, last_offset, now, start=start, stop=stop, interval=interval):
                    last[mint] = (graduated_at, offset)
                    pending.add(mint)
                    pool.submit(reading, mint, str(info["creator"]), graduated_at)
            for mint in [m for m, (grad, _) in last.items() if now - grad > stop + 60]:
                last.pop(mint, None)
                supplies.pop(mint, None)
        except Exception as exc:  # noqa: BLE001 - keep watching
            LOGGER.warning("creator watch cycle skipped: %s", exc)
        time.sleep(2.0)


if __name__ == "__main__":
    main()
