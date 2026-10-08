#!/bin/bash
# Re-checks whether copying leaders' entries with our own exit ladder shows a
# real edge, once a few more days of wallet-tracked data have accumulated.
# Scheduled once for Tuesday 2026-09-29 7am via launchd (see
# com.launchguard.leaderedgecheck.plist). Appends to leader_edge_check.log.
set -euo pipefail
cd "$(dirname "$0")/.."
PYTHON3=/Library/Frameworks/Python.framework/Versions/3.13/bin/python3

{
  echo "===== leader edge check: $(date) ====="
  echo
  echo "--- copyfomo report (cleaned leader counts) ---"
  "$PYTHON3" -m solana_launch_guard.eval_cli copyfomo
  echo
  echo "--- ladder report, wallet:leader: grouping, measured real-cost model ---"
  "$PYTHON3" -m solana_launch_guard.eval_cli report --exit-model ladder --group wallet:leader: --slippage-bps 60 --fee-bps 0
  echo
} >> leader_edge_check.log 2>&1

# One-shot job: unload and remove itself so it doesn't silently refire on
# 2027-09-29 (the same calendar date next year).
LABEL=com.launchguard.leaderedgecheck
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
