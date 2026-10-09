"""young-rebuy-v1: buy a token back after its stop-out pullback ends (paper only).

young-guard-v1's entries and exits, plus one rule: when one of its own positions is
stopped out for a loss, watch that token for a while. The pullback after a stop-out
often runs on (rugs) or whipsaws, but sometimes the token turns and runs far past where
we sold (FAopSovS went +309% after a -11.7% stop, J9qzFhTL +168% after a -11.8% one). So
this waits for the pullback to end and re-buys once the price has bounced off its low:

  - the stop-out must be a loss of at least YOUNG_REBUY_MIN_LOSS_PCT (default 9) and no more than
    YOUNG_REBUY_MAX_LOSS_PCT (default 40: a sale at -96% after a liquidity collapse is a wreck, not a
    pullback, and is never re-bought);
  - watch for YOUNG_REBUY_WINDOW_MINUTES (default 60) after the exit;
  - the price must have fallen at least YOUNG_REBUY_MIN_PULLBACK_PCT (default 5) under the
    exit price, and never more than YOUNG_REBUY_MAX_PULLBACK_PCT (default 60: past that it
    is treated as a rug and the watch is dropped);
  - buy when the price is YOUNG_REBUY_BOUNCE_PCT (default 10) above the lowest price seen
    since the exit;
  - one re-buy per stop-out, and a re-bought position that is stopped out is not
    re-bought again.

The re-buy uses the same exit as young-guard-v1 (the entry stop's distance behind the
peak, a 2-poll guard, no take). Replay on 74 recorded stop-outs (2026-10-07): +$42 over 51
re-entries with that exit, but three tokens made +$74 and the other 48 lost $32, so it is a
paper test of a lottery-shaped rule. Watches are kept in a small JSON file so a restart
does not forget them.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .momentum_take_shadow import _env_float

LOGGER = logging.getLogger("solana_launch_guard.young_rebuy")

REBUY_DECISION = "REBUY PULLBACK"
DEFAULT_WATCH_PATH = "launch_guard_young_rebuy_watches.json"


@dataclass(frozen=True, slots=True)
class RebuyConfig:
    window_minutes: float = 60.0
    min_pullback_pct: float = 5.0
    max_pullback_pct: float = 60.0
    bounce_pct: float = 10.0
    min_loss_pct: float = 9.0
    max_loss_pct: float = 40.0
    # young-combo-v1: watch after a winning exit too (min_loss_pct is then ignored), but only
    # tokens whose peak while held was in [min_peak_pct, max_peak_pct): it ran, but not a big
    # pump. Replay 2026-10-08 (126 young exits, re-buy on a 10% pullback + 10% bounce, +15%
    # take on the re-buy): after a win with a +10..30% peak +5.3% a re-buy (34), after a loss
    # with a +10..30% peak +6.0% (11), after a loss that never reached +10% -5.5% (26).
    watch_wins: bool = False
    min_peak_pct: float | None = None
    max_peak_pct: float | None = None

    @classmethod
    def from_env(cls) -> RebuyConfig:
        config = cls(
            window_minutes=_env_float("YOUNG_REBUY_WINDOW_MINUTES", 60.0),
            min_pullback_pct=_env_float("YOUNG_REBUY_MIN_PULLBACK_PCT", 5.0),
            max_pullback_pct=_env_float("YOUNG_REBUY_MAX_PULLBACK_PCT", 60.0),
            bounce_pct=_env_float("YOUNG_REBUY_BOUNCE_PCT", 10.0),
            min_loss_pct=_env_float("YOUNG_REBUY_MIN_LOSS_PCT", 9.0),
            max_loss_pct=_env_float("YOUNG_REBUY_MAX_LOSS_PCT", 40.0),
        )
        if (config.window_minutes <= 0 or config.bounce_pct <= 0
                or config.min_pullback_pct < 0 or config.min_loss_pct < 0
                or config.max_loss_pct <= config.min_loss_pct or config.max_loss_pct > 100
                or config.max_pullback_pct <= config.min_pullback_pct
                or config.max_pullback_pct >= 100):
            raise ValueError(
                "YOUNG_REBUY_*: window and bounce must be positive, the pullback limits "
                "0 <= min < max < 100 and the loss threshold not negative")
        return config

    @classmethod
    def combo_from_env(cls) -> RebuyConfig:
        """young-combo-v1's re-buy rules (YOUNG_COMBO_REBUY_*): watch after any exit whose peak
        was +10% to +30%, re-buy on a 10% pullback under the sale price and a 10% bounce off the
        low within 60 minutes; never after a sale worse than -40% (a collapse)."""
        config = cls(
            window_minutes=_env_float("YOUNG_COMBO_REBUY_WINDOW_MINUTES", 60.0),
            min_pullback_pct=_env_float("YOUNG_COMBO_REBUY_MIN_PULLBACK_PCT", 10.0),
            max_pullback_pct=_env_float("YOUNG_COMBO_REBUY_MAX_PULLBACK_PCT", 60.0),
            bounce_pct=_env_float("YOUNG_COMBO_REBUY_BOUNCE_PCT", 10.0),
            min_loss_pct=0.0,
            max_loss_pct=_env_float("YOUNG_COMBO_REBUY_MAX_LOSS_PCT", 40.0),
            watch_wins=True,
            min_peak_pct=_env_float("YOUNG_COMBO_REBUY_MIN_PEAK_PCT", 10.0),
            max_peak_pct=_env_float("YOUNG_COMBO_REBUY_MAX_PEAK_PCT", 30.0),
        )
        if (config.window_minutes <= 0 or config.bounce_pct <= 0 or config.min_pullback_pct < 0
                or not 0 < config.max_loss_pct <= 100
                or config.max_pullback_pct <= config.min_pullback_pct or config.max_pullback_pct >= 100
                or config.min_peak_pct is None or config.max_peak_pct is None
                or config.max_peak_pct <= config.min_peak_pct):
            raise ValueError(
                "YOUNG_COMBO_REBUY_*: window and bounce must be positive, the pullback limits "
                "0 <= min < max < 100, the max loss in (0, 100] and the peak band min < max")
        return config


class RebuyWatcher:
    """Tracks stopped-out tokens and says when one has bounced enough to re-buy."""

    def __init__(self, config: RebuyConfig, path: str | Path | None = None) -> None:
        self.config = config
        self.path = Path(path) if path else None
        self.watches: dict[str, dict[str, Any]] = {}
        self._load()

    # -- persistence ---------------------------------------------------------------
    def _load(self) -> None:
        if self.path is None:
            return
        try:
            data = json.loads(self.path.read_text())
            if isinstance(data, dict):
                self.watches = {k: v for k, v in data.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            self.watches = {}

    def _save(self) -> None:
        if self.path is None:
            return
        tmp = Path(str(self.path) + ".tmp")
        try:
            tmp.write_text(json.dumps(self.watches))
            tmp.replace(self.path)
        except OSError as exc:
            LOGGER.warning("rebuy watches not saved: %s", exc)

    # -- the rules ------------------------------------------------------------------
    @property
    def active(self) -> bool:
        return bool(self.watches)

    def mints(self) -> list[str]:
        return list(self.watches)

    def on_exit(self, *, mint: str, symbol: str, exit_price: float, exit_at: float,
                return_pct: float, was_rebuy: bool, peak_pct: float | None = None,
                now: float | None = None) -> bool:
        """Start watching a token that was just sold: a stop-out for a loss, or (watch_wins)
        any exit, limited to the configured band of peaks while it was held."""
        if was_rebuy or mint in self.watches or exit_price <= 0:
            return False
        if not self.config.watch_wins and return_pct > -self.config.min_loss_pct:
            return False
        if self.config.min_peak_pct is not None and (
                peak_pct is None or peak_pct < self.config.min_peak_pct):
            return False
        if self.config.max_peak_pct is not None and peak_pct is not None and (
                peak_pct >= self.config.max_peak_pct):
            return False
        if return_pct < -self.config.max_loss_pct:
            # The sale itself was the collapse (a rug or liquidity pull gaps -90% in seconds): the
            # exit price is already the wreck, so the pullback measure below would never call it a rug.
            return False
        self.watches[mint] = {"symbol": symbol, "exit_price": exit_price,
                              "exit_at": exit_at, "low": None, "exit_return_pct": return_pct,
                              "peak_pct": peak_pct}
        self._save()
        return True

    def step(self, prices: dict[str, float], now: float | None = None) -> list[dict[str, Any]]:
        """Update every watch with the latest prices; return the ones to re-buy now."""
        now = time.time() if now is None else now
        triggers: list[dict[str, Any]] = []
        changed = False
        for mint, watch in list(self.watches.items()):
            if now - float(watch["exit_at"]) > self.config.window_minutes * 60:
                del self.watches[mint]
                changed = True
                continue
            price = prices.get(mint)
            if not price or price <= 0:
                continue
            low = price if watch.get("low") is None else min(float(watch["low"]), price)
            if low != watch.get("low"):
                watch["low"] = low
                changed = True
            exit_price = float(watch["exit_price"])
            pullback = (1 - low / exit_price) * 100
            if pullback > self.config.max_pullback_pct:
                LOGGER.info("young-rebuy: dropped %s: pulled back %.0f%% (a rug)",
                            mint[:8], pullback)
                del self.watches[mint]
                changed = True
                continue
            if (pullback >= self.config.min_pullback_pct
                    and price >= low * (1 + self.config.bounce_pct / 100) * (1 - 1e-9)):
                triggers.append({"mint": mint, "symbol": watch.get("symbol") or mint[:8],
                                 "price": price, "low": low, "pullback_pct": pullback,
                                 "vs_exit_pct": (price / exit_price - 1) * 100,
                                 "waited_s": now - float(watch["exit_at"])})
                del self.watches[mint]
                changed = True
        if changed:
            self._save()
        return triggers


def execute_rebuy(book: Any, agent_id: str, trigger: dict[str, Any], *,
                  order_usd: float, max_open: int) -> dict[str, Any] | None:
    """Open the paper position for a trigger; None when it is not allowed (already
    held, no free slot, not enough cash)."""
    payload = book.load() or {}
    account = payload.get("agents", {}).get(agent_id, {})
    positions = account.get("positions", {})
    if trigger["mint"] in positions or len(positions) >= max_open:
        return None
    try:
        return book.reserve_shadow_buy(
            agent_id=agent_id, mint=trigger["mint"], symbol=str(trigger["symbol"]),
            amount_usd=order_usd, entry_price=float(trigger["price"]),
            price_currency="USD", max_order_usd=order_usd, max_open_positions=max_open,
            decision=REBUY_DECISION)
    except ValueError as exc:
        LOGGER.info("young-rebuy: %s not bought: %s", str(trigger["mint"])[:8], exc)
        return None
