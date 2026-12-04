#!/usr/bin/env bash
# Run the self-contained end-to-end demonstration (starts/stops its own
# processes under runtime/, including kill -9 / restart scenarios).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
exec python3 examples/demo.py "$@"
