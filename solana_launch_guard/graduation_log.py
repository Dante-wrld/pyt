"""Log pump.fun graduations seen on the launch feed (research only).

The launch feed already holds one PumpPortal websocket for new-token events.
PumpPortal also publishes token-migration events (a token leaving its bonding
curve for a PumpSwap pool) on `subscribeMigration`; this module subscribes on
that same socket (PumpPortal asks for a single connection) and writes each
migration to launch_guard_graduations.jsonl, so graduations can be counted and
compared with what reaches the board. Nothing here touches the board, the
databases or any order path, and a failure here must never disturb the feed:
every entry point swallows its own errors.

Event shapes beyond `txType == "migrate"` are not documented well, so the first
GRADUATION_LOG_RAW_SAMPLES messages that are neither creations nor migrations
are kept in launch_guard_graduations_raw.jsonl to show what else arrives.
GRADUATION_LOG=0 turns the subscription and the logging off.
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("solana_launch_guard.graduation_log")

DEFAULT_PATH = "launch_guard_graduations.jsonl"
DEFAULT_RAW_PATH = "launch_guard_graduations_raw.jsonl"


def enabled() -> bool:
    return os.getenv("GRADUATION_LOG", "1").strip().lower() not in {"0", "false", "no"}


def classify(payload: dict[str, Any]) -> str | None:
    """"create", "migrate", or None for anything else."""
    tx_type = str(payload.get("txType") or "").strip().lower()
    if tx_type == "create":
        return "create"
    if tx_type.startswith("migrat"):
        return "migrate"
    return None


class GraduationLogger:
    def __init__(self, path: str | Path | None = None, raw_path: str | Path | None = None,
                 raw_budget: int | None = None) -> None:
        self.path = Path(path if path is not None
                         else os.getenv("GRADUATION_LOG_PATH", DEFAULT_PATH))
        self.raw_path = Path(raw_path if raw_path is not None else DEFAULT_RAW_PATH)
        self.raw_budget = (raw_budget if raw_budget is not None
                           else int(os.getenv("GRADUATION_LOG_RAW_SAMPLES", "20")))
        self.logged = 0

    def _append(self, path: Path, line: dict[str, Any]) -> None:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line) + "\n")

    def handle(self, payload: dict[str, Any], *, now: float | None = None) -> bool:
        """Record a non-creation message. True if it was a migration."""
        try:
            kind = classify(payload)
            if kind == "create":
                return False
            at = time.time() if now is None else now
            if kind == "migrate":
                mint = str(payload.get("mint") or "")
                if not mint:
                    return False
                self._append(self.path, {
                    "at": at, "mint": mint, "signature": payload.get("signature"),
                    "pool": payload.get("pool"), "raw": payload})
                self.logged += 1
                return True
            if self.raw_budget > 0:
                self.raw_budget -= 1
                self._append(self.raw_path, {"at": at, "raw": payload})
        except Exception as exc:  # noqa: BLE001 - research logging must never break the feed
            LOGGER.warning("graduation log failed: %s", exc)
        return False
