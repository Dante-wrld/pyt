#!/bin/bash
# Owner-run force sell through the portfolio manager. Examples:
#   scripts/force_sell.sh list                 # owned tokens and last-seen values
#   scripts/force_sell.sh all                  # sell every token worth $1+ for USDC (one table, one confirmation)
#   scripts/force_sell.sh all 2                # ...only tokens worth $2+
#   scripts/force_sell.sh MINT                 # sell all of MINT for USDC (asks you to confirm)
#   scripts/force_sell.sh MINT 0.5             # sell half
#   scripts/force_sell.sh MINT 1 25            # allow up to 25% price impact
cd "$(dirname "$0")/.." || exit 1
PY="${PY:-.venv/bin/python3}"
if [ "$1" = "list" ] || [ -z "$1" ]; then
  exec "$PY" -m solana_launch_guard.app --force-sell-list
fi
if [ "$1" = "all" ]; then
  exec "$PY" -m solana_launch_guard.app --force-sell-all --force-sell-min-usd "${2:-1}"
fi
exec "$PY" -m solana_launch_guard.app --force-sell-mint "$1" --force-sell-fraction "${2:-1}" \
  --force-sell-max-impact "${3:-15}"
