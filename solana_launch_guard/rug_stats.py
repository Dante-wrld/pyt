"""How sure we can be about a book's rug rate (reporting only).

One rug costs about 25 ordinary trades, so a book is only as good as its rug rate. With a handful of rugs the
observed rate says little; `upper_bound` is the highest rate the data is still consistent with (one-sided
Clopper-Pearson), to be read against the book's break-even rate."""
from __future__ import annotations

import math
from collections.abc import Sequence

RUG_PCT = -20.0
DEFAULT_RUG_LOSS_USD = 8.5


def upper_bound(rugs: int, trades: int, confidence: float = 0.95) -> float:
    """Highest rug rate not rejected at `confidence` after seeing `rugs` in `trades` (1.0 when there are no trades)."""
    if trades <= 0:
        return 1.0
    if rugs >= trades:
        return 1.0
    lo, hi = rugs / trades, 1.0
    for _ in range(60):
        mid = (lo + hi) / 2
        cdf = sum(math.comb(trades, i) * mid ** i * (1 - mid) ** (trades - i) for i in range(rugs + 1))
        lo, hi = (mid, hi) if cdf > 1 - confidence else (lo, mid)
    return (lo + hi) / 2


def break_even_rate(avg_other_usd: float, avg_rug_loss_usd: float) -> float:
    """The rug rate at which the average non-rug gain just pays for the average rug."""
    if avg_other_usd <= 0:
        return 0.0
    return avg_other_usd / (avg_other_usd + max(avg_rug_loss_usd, 0.01))


def rug_summary(returns_pct: Sequence[float], pnl_usd: Sequence[float]) -> dict[str, float]:
    """rugs, trades, observed rate, break-even rate, 95% upper bound for one book's trades."""
    trades = len(returns_pct)
    rug_pnl = [p for r, p in zip(returns_pct, pnl_usd) if r <= RUG_PCT]
    other = [p for r, p in zip(returns_pct, pnl_usd) if r > RUG_PCT]
    avg_other = sum(other) / len(other) if other else 0.0
    avg_loss = -sum(rug_pnl) / len(rug_pnl) if rug_pnl else DEFAULT_RUG_LOSS_USD
    return {"rugs": len(rug_pnl), "trades": trades, "rate": len(rug_pnl) / trades if trades else 0.0,
            "break_even": break_even_rate(avg_other, avg_loss), "upper": upper_bound(len(rug_pnl), trades),
            "rug_loss": avg_loss}


def verdict(summary: dict[str, float]) -> str:
    """'proven' when even the upper bound is under break-even, 'unproven' when the data cannot tell yet."""
    if summary["trades"] == 0:
        return "no trades"
    if summary["upper"] < summary["break_even"]:
        return "under break-even"
    return "unproven"
