"""Log which discovery source each candidate on the board came from (read-only, temporary).

Every few seconds it reads launch_guard_recommendations.json and appends a line to
launch_guard_source_log.jsonl whenever a mint appears or its sources or decision change:
{at, mint, symbol, sources, decision, age_min}. The snapshot is overwritten every cycle, so
without this the books' trades cannot be traced back to Bitquery (LaunchLab), GeckoTerminal
(solana-momentum), the pump.fun board or a leader afterwards. It exits after --seconds.

    python3 scripts/source_log.py --seconds 3900
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seconds", type=float, default=3900.0)
    parser.add_argument("--every", type=float, default=5.0)
    args = parser.parse_args()
    snapshot, out = ROOT / "launch_guard_recommendations.json", ROOT / "launch_guard_source_log.jsonl"
    seen: dict[str, tuple] = {}
    end = time.time() + args.seconds
    while time.time() < end:
        try:
            data = json.loads(snapshot.read_text())
            now = time.time()
            lines = []
            for key in ("candidates", "tracked_candidates"):
                for row in data.get(key) or []:
                    mint = row.get("mint")
                    sources = tuple(row.get("sources") or ())
                    state = (sources, row.get("decision"))
                    if mint and seen.get(mint) != state:
                        seen[mint] = state
                        created = row.get("pair_created_at_ms")
                        lines.append(json.dumps({
                            "at": now, "mint": mint, "symbol": row.get("symbol"),
                            "sources": list(sources), "decision": row.get("decision"),
                            "age_min": round((now * 1000 - float(created)) / 60000, 1) if created else None}))
            if lines:
                with out.open("a", encoding="utf-8") as handle:
                    handle.write("\n".join(lines) + "\n")
        except (OSError, ValueError, TypeError):
            pass
        time.sleep(args.every)


if __name__ == "__main__":
    main()
