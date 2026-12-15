"""Candidate rules for the seven active paper books."""

import math
from pathlib import Path
from statistics import fmean

# Trailing interval in seconds and allowed percentage move of the same pool.
# Wallet targets have little remaining room after a run-up. The wider RC
# universe asks for a positive move before admitting smaller pools.
POOL_WINDOWS = {
    "trimlite10": (15, 0.0, 5.0),
    "trimrc10": (15, -0.5, 5.0),
    "trimrcwide": (20, 0.5, 4.0),
    "trimwallet": (10, -0.5, 2.0),
    "trimwallet45": (15, 0.0, 2.0),
}


def challenger_path(path: str | Path) -> Path:
    p = Path(path)
    return p.with_name(f"{p.stem}_challenger{p.suffix}")


def pool_rejection(variant: str, move: float | None) -> str | None:
    seconds, low, high = POOL_WINDOWS[variant]
    if move is None or not math.isfinite(move):
        return "fresh pool observations unavailable"
    if not low <= move <= high:
        return f"pool moved {move:+.2f}% over {seconds}s (range {low:g} to {high:g}%)"
    return None


def stock_entry(rule: str, price: float, hours: list[tuple[float, float]], now: float,
                period: int) -> bool:
    """Compare distinct completed hourly bars, excluding the current hour."""
    if period < 2 or not math.isfinite(price) or price <= 0:
        return False
    bars = {int(t // 3600): p for t, p in hours
            if math.isfinite(t) and t // 3600 < now // 3600
            and math.isfinite(p) and p > 0}
    keys = sorted(bars)
    if len(keys) < period + 1 or now // 3600 - keys[-1] > 1:
        return False
    prices = [bars[k] for k in keys[-period - 1:]]
    average = fmean(prices[1:])
    if average <= fmean(prices[:-1]):
        return False
    if rule == "hold":
        # Stage the first allocation on a dip within a rising trend.
        return average <= price <= fmean(prices[-min(20, period):])
    # A guard re-entry needs a completed close and current price above trend.
    return prices[-1] > average and price > average
