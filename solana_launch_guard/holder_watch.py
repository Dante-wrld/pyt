"""holder-watch: follow the top wallets of every fitting graduation through its first minutes (research only).

At HOLDER_WATCH_OFFSETS (default 30, 45, 60, 75, 90 seconds after graduation) it reads the chain for each
fitting graduation (the profile the grad books buy) and appends one line to launch_guard_holder_watch.jsonl:
the top 5 wallet addresses with their share of supply (the pool and curve accounts left out), the pool's share,
and the total wallet share. Compared with the autopsies it shows whether a sniper's balance changes in the
minute before a dump. It never trades, never exits and never touches a book.

Four JSON-RPC calls per reading on the Helius URL in SOLANA_RPC_HTTP_URL; failures are skipped.
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .grad_take_shadow import CreateIndex, entry_block_reason, read_graduations
from .holder_forensics import holder_forensics
from .momentum_take_shadow import _env_float

LOGGER = logging.getLogger("solana_launch_guard.holder_watch")
DEFAULT_PATH = "launch_guard_holder_watch.jsonl"


def due_offsets(graduated_at: float, now: float, done: Iterable[float], targets: Iterable[float], *,
                grace: float = 20.0) -> list[float]:
    """The target offsets this graduation has reached (and not passed by more than `grace` seconds, so a restart
    does not log stale readings as if they were on time) that have not been read yet."""
    age = now - graduated_at
    finished = set(done)
    return [t for t in sorted(targets) if t not in finished and t <= age <= t + grace]


def watch_record(mint: str, offset: float, actual: float, forensics: dict) -> dict:
    return {"mint": mint, "target_s": offset, "offset_s": round(actual, 1),
            "top_wallets": forensics.get("hf_top_wallets"), "top1_pct": forensics.get("hf_top1_pct"),
            "wallets_pct": forensics.get("hf_wallets_pct"), "pool_pct": forensics.get("hf_pool_pct")}


def main() -> None:
    from .eval_cli import _load_dotenv

    _load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    targets = [float(x) for x in os.getenv("HOLDER_WATCH_OFFSETS", "30,45,60,75,90").split(",") if x.strip()]
    out_path = Path(os.getenv("HOLDER_WATCH_PATH", DEFAULT_PATH))
    grad_path = os.getenv("GRADUATIONS_PATH", "launch_guard_graduations.jsonl")
    max_age = _env_float("GRAD_TAKE_MAX_GRADUATION_AGE_SECONDS", 60.0)
    min_sol = _env_float("GRAD_TAKE_MIN_CREATOR_BUY_SOL", 10.0)
    max_launches = int(_env_float("GRAD_TAKE_MAX_CREATOR_LAUNCHES", 1))
    index = CreateIndex(days=_env_float("GRAD_TAKE_CREATOR_DAYS", 3.0))
    LOGGER.warning("holder watch (logging only): fitting graduations at +%s s, %d creates loaded",
                   ",".join(f"{t:g}" for t in targets), index.refresh())
    done: dict[str, set[float]] = {}
    started: set[tuple[str, float]] = set()
    pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="holder-watch")

    def reading(mint: str, creator: str | None, graduated_at: float, target: float) -> None:
        try:
            forensics = holder_forensics(mint, creator=creator)
            if forensics:
                with out_path.open("a") as handle:
                    handle.write(json.dumps(watch_record(mint, target, time.time() - graduated_at, forensics)) + "\n")
        except Exception as exc:  # noqa: BLE001 - research data only
            LOGGER.info("holder watch reading for %s failed: %s", mint[:8], exc)

    while True:
        try:
            now = time.time()
            index.refresh(now)
            for graduated_at, mint in read_graduations(grad_path, now, max(targets) + 25):
                info = index.info(mint)
                if info is None or entry_block_reason(
                        info, graduated_at, max_graduation_age_s=max_age, min_creator_sol=min_sol,
                        max_creator_launches=max_launches) is not None:
                    continue
                for target in due_offsets(graduated_at, now, done.get(mint, set()), targets):
                    if (mint, target) in started:
                        continue
                    started.add((mint, target))
                    done.setdefault(mint, set()).add(target)
                    pool.submit(reading, mint, info.get("creator"), graduated_at, target)
            if len(started) > 5000:
                started.clear()
                done.clear()
        except Exception as exc:  # noqa: BLE001 - keep watching
            LOGGER.warning("holder watch cycle skipped: %s", exc)
        time.sleep(2.0)


if __name__ == "__main__":
    main()
