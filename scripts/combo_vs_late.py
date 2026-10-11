"""grad-combo-v1 against grad-late-v1 on the same tokens (read-only).

Since 2026-10-10 23:02:07 local the two books have the same entry time (75 s after graduation), the
same 'already down since the 30 s mark' screen and the same plain +5%/-1% exit; the combo adds a cap of
60 pool updates in the +20 s to +32 s window and skips a token with no pool measurement. Earlier combo
trades ran under other exits and are left out. For every token the late book traded in that period this
prints the late result, the combo's result or the reason it skipped, so the winners the filter rejects
are counted next to the rugs it avoids.

    python3 scripts/combo_vs_late.py [--since 2026-10-11T06:02:07]    # UTC, as the books store it
"""
from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCAL_OFFSET_H = -7


def trades(path: str, agent: str, since: str) -> dict[str, dict]:
    book = json.loads((ROOT / path).read_text())["agents"][agent]
    return {t["mint"][:8]: t for t in book.get("completed_trades", []) if t["opened_at"][:19] >= since}


def combo_skips(since_epoch: float) -> dict[str, str]:
    out = {}
    for line in (ROOT / "grad_combo_shadow.log").read_text(errors="ignore").splitlines():
        m = re.match(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ GRAD-COMBO skipped (\w{8}): (.*)", line)
        if m and datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timestamp() >= since_epoch:
            out[m.group(2)] = m.group(3)
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--since", default="2026-10-11T06:02:07")
    args = parser.parse_args()
    since = args.since
    since_epoch = datetime.fromisoformat(since).replace(tzinfo=timezone.utc).timestamp()
    late = trades("launch_guard_grad_late_capital.json", "grad-late-v1", since)
    combo = trades("launch_guard_grad_combo_capital.json", "grad-combo-v1", since)
    skips = combo_skips(since_epoch)
    rug = lambda t: t["return_pct"] <= -20          # noqa: E731
    pnl = lambda ts: sum(t["realized_pnl_usd"] for t in ts)   # noqa: E731
    both = [m for m in late if m in combo]
    only_late = [m for m in late if m not in combo]
    print(f"since {since}Z: late traded {len(late)} tokens, combo traded {len(combo)}")
    print(f"  both traded     {len(both):3d}  late ${pnl([late[m] for m in both]):+7.2f}  combo ${pnl([combo[m] for m in both]):+7.2f}"
          f"  (same entry and exit, so these should match)")
    print(f"  combo skipped   {len(only_late):3d}  late's P&L on them ${pnl([late[m] for m in only_late]):+7.2f}, "
          f"rugs among them {sum(rug(late[m]) for m in only_late)}, winners {sum(late[m]['realized_pnl_usd'] > 0 for m in only_late)}")
    for m in only_late:
        t = late[m]
        print(f"      {m} late {t['return_pct']:+6.1f}% ${t['realized_pnl_usd']:+.2f}  <- {skips.get(m, 'not seen in the combo log')}")
    extra = [m for m in combo if m not in late]
    if extra:
        print(f"  combo-only trades {len(extra)}: ${pnl([combo[m] for m in extra]):+.2f}")
    print(f"  totals: late ${pnl(late.values()):+.2f} ({sum(map(rug, late.values()))} rugs)  "
          f"combo ${pnl(combo.values()):+.2f} ({sum(map(rug, combo.values()))} rugs)")


if __name__ == "__main__":
    main()
