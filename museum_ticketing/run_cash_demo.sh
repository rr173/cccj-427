#!/usr/bin/env bash
# Run the cash-shift / finance-settlement end-to-end walkthrough.
# Starts/stops its own center + one cash window under runtime-cash/,
# including real kill -9 restarts and the exact finance narrative:
#   center offline -> close shift 1 -> partial old-ticket refund in shift 2
#   -> submit the later voucher first -> missing voucher arrives -> settlement
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
exec python3 examples/cash_shift_demo.py "$@"
