"""Catch pump.fun graduations the launch feed missed (research only).

On 2026-10-09 21:49 the launch feed never delivered the migration of HOTBOT (7idgxmBR...), which
went up 43,590% in six hours, so no book ever saw it. Jupiter's token API lists the tokens that
are trending or heavily traded, each with the time it graduated. Every GRAD_CROSSCHECK_INTERVAL_SECONDS
this reads three of those lists and appends any pump.fun token that graduated within
GRAD_CROSSCHECK_MAX_AGE_MINUTES and is missing from launch_guard_graduations.jsonl, marked
"source": "jupiter-crosscheck" and stamped with its real graduation time. Books that need a creation
event or a graduation within a minute of it still skip those; the price and pool recorders watch them.

    python3 -m solana_launch_guard.graduation_crosscheck [--once]
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import ssl
import time
import urllib.request
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("solana_launch_guard.graduation_crosscheck")

DEFAULT_PATH = "launch_guard_graduations.jsonl"
LISTS = ("toptrending/5m", "toptraded/5m", "toptrending/1h")
URL = "https://lite-api.jup.ag/tokens/v2/{path}?limit=100"


def fetch_list(path: str) -> list[dict[str, Any]]:
    import certifi

    request = urllib.request.Request(URL.format(path=path), headers={
        "Accept": "application/json", "User-Agent": "launch-guard-crosscheck"})
    with urllib.request.urlopen(request, timeout=15, context=ssl.create_default_context(
            cafile=certifi.where())) as response:
        rows = json.loads(response.read().decode("utf-8"))
    return rows if isinstance(rows, list) else []


def known_mints(path: str | Path, max_bytes: int = 2_000_000) -> set[str]:
    """Mints in the tail of the graduation log (about the last day)."""
    try:
        with Path(path).open("rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - max_bytes))
            lines = handle.read().decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return set()
    found = set()
    for line in lines:
        try:
            found.add(str(json.loads(line)["mint"]))
        except (ValueError, KeyError, TypeError):
            continue
    return found


def graduated_at(token: dict[str, Any]) -> float | None:
    stamp = token.get("graduatedAt")
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def find_missed(tokens: list[dict[str, Any]], known: set[str], now: float, max_age_s: float) -> list[dict[str, Any]]:
    """pump.fun tokens that graduated within max_age_s and are not in `known`, oldest first."""
    seen, missed = set(), []
    for token in tokens:
        mint, at = str(token.get("id") or ""), graduated_at(token)
        if not mint or at is None or mint in known or mint in seen:
            continue
        if str(token.get("launchpad") or "") != "pump.fun" or not 0 <= now - at <= max_age_s:
            continue
        seen.add(mint)
        missed.append({"at": at, "mint": mint, "signature": None, "pool": "pump-amm",
                       "source": "jupiter-crosscheck",
                       "raw": {"symbol": token.get("symbol"), "name": token.get("name"),
                               "graduatedPool": token.get("graduatedPool"), "mcap": token.get("mcap"),
                               "liquidity": token.get("liquidity"), "holderCount": token.get("holderCount")}})
    return sorted(missed, key=lambda row: row["at"])


def run_once(path: str | Path, now: float, max_age_s: float,
             fetch: Callable[[str], list[dict[str, Any]]] = fetch_list) -> list[dict[str, Any]]:
    tokens: list[dict[str, Any]] = []
    for name in LISTS:
        try:
            tokens.extend(fetch(name))
        except Exception as exc:  # noqa: BLE001 - research only; try again next round
            LOGGER.info("graduation cross-check: %s failed: %s", name, exc)
    missed = find_missed(tokens, known_mints(path), now, max_age_s)
    if missed:
        with Path(path).open("a", encoding="utf-8") as handle:
            for row in missed:
                handle.write(json.dumps(row) + "\n")
    return missed


def main(argv: list[str] | None = None) -> None:
    from .eval_cli import _load_dotenv

    _load_dotenv()
    parser = argparse.ArgumentParser(prog="launch-guard-graduation-crosscheck")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    path = os.getenv("GRADUATION_LOG_PATH", DEFAULT_PATH)
    interval = float(os.getenv("GRAD_CROSSCHECK_INTERVAL_SECONDS", "60"))
    max_age = float(os.getenv("GRAD_CROSSCHECK_MAX_AGE_MINUTES", "360")) * 60
    LOGGER.warning("graduation cross-check: Jupiter %s every %gs, graduations up to %g min old, into %s",
                   ", ".join(LISTS), interval, max_age / 60, path)
    total = 0
    while True:
        try:
            now = time.time()
            for row in run_once(path, now, max_age):
                total += 1
                LOGGER.warning("feed MISSED graduation of %s (%s), %.0f min after it happened; %d missed so far",
                               row["mint"][:8], (row["raw"] or {}).get("symbol"), (now - row["at"]) / 60, total)
        except Exception as exc:  # noqa: BLE001 - never die
            LOGGER.warning("graduation cross-check round skipped: %s", exc)
        if args.once:
            return
        time.sleep(max(interval, 20.0))


if __name__ == "__main__":
    main()
