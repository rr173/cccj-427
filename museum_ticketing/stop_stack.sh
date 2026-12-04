#!/usr/bin/env bash
# Stop the stack started by start_stack.sh (pid files under run/pids).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN="$ROOT/run"

for name in center w-z1 w-z2 w-z3; do
  pidfile="$RUN/pids/$name.pid"
  if [[ -f "$pidfile" ]]; then
    pid="$(cat "$pidfile" 2>/dev/null || true)"
    if [[ -n "${pid:-}" ]] && kill -0 "$pid" 2>/dev/null; then
      kill -TERM "$pid" 2>/dev/null || true
      for _ in $(seq 1 20); do
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.1
      done
      kill -KILL "$pid" 2>/dev/null || true
      echo "[stop] $name (pid $pid)"
    fi
    rm -f "$pidfile"
  fi
done

echo "Stack stopped. Durable state remains in $RUN/*/state.json"
echo "To start fresh: rm -rf \"$RUN\" && bash start_stack.sh"
