#!/usr/bin/env bash
# Start the museum ticketing stack as four independent long-running processes:
#   center (127.0.0.1:18080) + one window per zone Z1/Z2/Z3 (18101/18102/18103)
# Each node keeps its own durable state under run/.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
RUN="$ROOT/run"
mkdir -p "$RUN/pids" "$RUN/logs"

SECRET="${MUSEUM_SECRET:-local-demo-secret}"
CENTER_PORT="${CENTER_PORT:-18080}"
Z1_PORT="${Z1_PORT:-18101}"
Z2_PORT="${Z2_PORT:-18102}"
Z3_PORT="${Z3_PORT:-18103}"

export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONIOENCODING="utf-8"

start_node() {
  local name="$1"; shift
  local pidfile="$RUN/pids/$name.pid"
  if [[ -f "$pidfile" ]] && kill -0 "$(cat "$pidfile" 2>/dev/null)" 2>/dev/null; then
    echo "[skip] $name already running (pid $(cat "$pidfile"))"
    return 0
  fi
  nohup "$@" >"$RUN/logs/$name.log" 2>&1 &
  echo $! >"$pidfile"
  echo "[start] $name pid=$! log=$RUN/logs/$name.log"
}

wait_health() {
  local url="$1" n
  for n in $(seq 1 60); do
    if curl -sf --max-time 2 "$url/health" >/dev/null 2>&1; then return 0; fi
    sleep 0.25
  done
  echo "[error] health check failed for $url" >&2
  return 1
}

start_node center python3 -u -m museum.center_server \
  --data-dir "$RUN/center" --host 127.0.0.1 --port "$CENTER_PORT" --secret "$SECRET"
wait_health "http://127.0.0.1:$CENTER_PORT"

# Zones must exist before windows self-register (registration retries anyway).
for z in "Z1:青铜展区" "Z2:陶瓷展区" "Z3:书画展区"; do
  zid="${z%%:*}"; zname="${z#*:}"
  curl -s -X POST "http://127.0.0.1:$CENTER_PORT/admin/zones" \
    -H 'Content-Type: application/json' \
    -d "{\"zone_id\":\"$zid\",\"name\":\"$zname\"}" >/dev/null
done

start_node w-z1 python3 -u -m museum.window_server \
  --data-dir "$RUN/W-Z1" --window-id W-Z1 --zone Z1 \
  --host 127.0.0.1 --port "$Z1_PORT" \
  --center-url "http://127.0.0.1:$CENTER_PORT" --secret "$SECRET"
start_node w-z2 python3 -u -m museum.window_server \
  --data-dir "$RUN/W-Z2" --window-id W-Z2 --zone Z2 \
  --host 127.0.0.1 --port "$Z2_PORT" \
  --center-url "http://127.0.0.1:$CENTER_PORT" --secret "$SECRET"
start_node w-z3 python3 -u -m museum.window_server \
  --data-dir "$RUN/W-Z3" --window-id W-Z3 --zone Z3 \
  --host 127.0.0.1 --port "$Z3_PORT" \
  --center-url "http://127.0.0.1:$CENTER_PORT" --secret "$SECRET"

for p in "$Z1_PORT" "$Z2_PORT" "$Z3_PORT"; do
  wait_health "http://127.0.0.1:$p"
done

cat > "$RUN/ports.env" <<EOF
# Source this in your shell:  source run/ports.env
CENTER_URL=http://127.0.0.1:$CENTER_PORT
W1_URL=http://127.0.0.1:$Z1_PORT
W2_URL=http://127.0.0.1:$Z2_PORT
W3_URL=http://127.0.0.1:$Z3_PORT
MUSEUM_SECRET=$SECRET
EOF

echo
echo "Stack is up:"
echo "  center : http://127.0.0.1:$CENTER_PORT  (state: $RUN/center/state.json)"
echo "  window Z1: http://127.0.0.1:$Z1_PORT   (state: $RUN/W-Z1/state.json)"
echo "  window Z2: http://127.0.0.1:$Z2_PORT   (state: $RUN/W-Z2/state.json)"
echo "  window Z3: http://127.0.0.1:$Z3_PORT   (state: $RUN/W-Z3/state.json)"
echo "Try:  bash examples/curl_examples.sh"
echo "Stop: bash stop_stack.sh"
