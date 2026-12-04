#!/usr/bin/env bash
# Manual API walkthrough for the museum ticketing backend.
#
# Prerequisite (in another terminal):  bash start_stack.sh
# Then:                                  bash examples/curl_examples.sh
#
# Every call is a plain HTTP/JSON service entry; the script extracts ids with
# python3 (no jq dependency).  The fuller automated showcase with kill -9 /
# restart and live concurrency is:  python3 examples/demo.py
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -f "$ROOT/run/ports.env" ]]; then
  # shellcheck disable=SC1091
  source "$ROOT/run/ports.env"
fi
CENTER_URL="${CENTER_URL:-http://127.0.0.1:18080}"
W1_URL="${W1_URL:-http://127.0.0.1:18101}"
W2_URL="${W2_URL:-http://127.0.0.1:18102}"
W3_URL="${W3_URL:-http://127.0.0.1:18103}"

CURL="curl -sS --max-time 10"

jget() { # jget "['path']['to']['field']"  (reads JSON stdin)
  python3 -c 'import sys,json; d=json.load(sys.stdin); print(eval("d"+sys.argv[1]))' "$1"
}

line() { printf '\n\033[1;36m── %s ──\033[0m\n' "$*"; }
say()  { printf '  %s\n' "$*"; }
post() { $CURL -X POST "$1" -H 'Content-Type: application/json' -d "$2"; }
get()  { $CURL "$1"; }

if ! $CURL "$CENTER_URL/health" | grep -q '"ok": true'; then
  echo "Center not reachable at $CENTER_URL. Run: bash start_stack.sh"
  exit 1
fi
say "Center $CENTER_URL healthy; windows $W1_URL / $W2_URL / $W3_URL"

# ---------------------------------------------------------------- 1. sessions
line "1. 窗口为已登记展区开设场次（容量由窗口持有，与中心索引同步）"
post "$W1_URL/window/sessions" '{"session_id":"curl-S1","capacity":12,"title":"青铜厅·上午"}' | python3 -m json.tool
post "$W2_URL/window/sessions" '{"session_id":"curl-S2","capacity":10,"title":"陶瓷厅·上午"}' >/dev/null
post "$W3_URL/window/sessions" '{"session_id":"curl-S3","capacity":8,"title":"书画厅·上午"}'  >/dev/null
post "$W2_URL/window/sessions" '{"session_id":"curl-S2-PM","capacity":20,"title":"陶瓷厅·下午"}' >/dev/null
post "$W3_URL/window/sessions" '{"session_id":"curl-S3-PM","capacity":20,"title":"书画厅·下午"}' >/dev/null
say "sessions created: curl-S1(12) curl-S2(10) curl-S3(8) curl-S2-PM(20) curl-S3-PM(20)"
sleep 1

# ---------------------------------------------------------------- 2. booking
line "2. 中心按 6 人团体 + 场次清单出票（每展区恰好一场，每场占全团 6 席）"
BOOK=$(post "$CENTER_URL/group-bookings" '{
  "request_id":"curl-book-1",
  "group_name":"curl 示例中学·一班",
  "size":6,
  "items":[
    {"zone_id":"Z1","session_id":"curl-S1"},
    {"zone_id":"Z2","session_id":"curl-S2"},
    {"zone_id":"Z3","session_id":"curl-S3"}
  ]}')
echo "$BOOK" | python3 -m json.tool
TID=$(echo "$BOOK" | jget "['response']['ticket']['ticket_id']")
TOKEN=$(echo "$BOOK" | jget "['response']['ticket']['token']")
say "TID=$TID"

line "3. 同一请求编号重放同样内容 -> 同一票号（不重复占座）"
post "$CENTER_URL/group-bookings" '{
  "request_id":"curl-book-1","group_name":"curl 示例中学·一班","size":6,
  "items":[{"zone_id":"Z1","session_id":"curl-S1"},
           {"zone_id":"Z2","session_id":"curl-S2"},
           {"zone_id":"Z3","session_id":"curl-S3"}]}' \
  | jget "['response']['ticket']['ticket_id']"
say "（上面应与 TID=$TID 相同）"

line "4. 同一请求编号换内容（人数 7）-> 409 IDEMPOTENCY_CONTENT_MISMATCH"
post "$CENTER_URL/group-bookings" '{
  "request_id":"curl-book-1","group_name":"curl 示例中学·一班","size":7,
  "items":[{"zone_id":"Z1","session_id":"curl-S1"},
           {"zone_id":"Z2","session_id":"curl-S2"},
           {"zone_id":"Z3","session_id":"curl-S3"}]}' | python3 -m json.tool

# ------------------------------------------------- 5. ordinary shares capacity
line "5. 窗口卖普通票，与团体共用容量：S1 团体 6 + 普通 6 = 12 满"
post "$W1_URL/window/ordinary-tickets" '{"request_id":"curl-ord-1","session_id":"curl-S1","qty":4}' | jget "['ticket']['ticket_id']"
post "$W1_URL/window/ordinary-tickets" '{"request_id":"curl-ord-2","session_id":"curl-S1","qty":2}' | jget "['ticket']['ticket_id']"
say "满场后再卖 1 张 -> 预期 409 SESSION_FULL："
post "$W1_URL/window/ordinary-tickets" '{"request_id":"curl-ord-3","session_id":"curl-S1","qty":1}' | python3 -m json.tool

# ---------------------------------------------------------------- 6. reschedule
line "6. 改签：Z1 保留已满的 curl-S1；Z2/Z3 换到下午场；人数不变、换了两场"
RS=$(post "$CENTER_URL/group-reschedules" '{
  "request_id":"curl-rs-1",
  "old_ticket_id":"'"$TID"'",
  "items":[
    {"zone_id":"Z1","session_id":"curl-S1"},
    {"zone_id":"Z2","session_id":"curl-S2-PM"},
    {"zone_id":"Z3","session_id":"curl-S3-PM"}
  ]}')
echo "$RS" | python3 -m json.tool
NTID=$(echo "$RS" | jget "['response']['ticket']['ticket_id']")
NTOKEN=$(echo "$RS" | jget "['response']['ticket']['token']")
say "NEW_TID=$NTID"

line "7. 满场保留校验：Z1/curl-S1 台账仍为 12/12（普通6 + 团体6，同一批席位）"
$CURL "$W1_URL/admin/reconcile" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(json.dumps([s for s in d["sessions"] if s["session_id"]=="curl-S1"], ensure_ascii=False, indent=2))'

line "8. 凭新票按场次核销整团；重复提交只取回原结果"
post "$W1_URL/window/checkins" "{\"request_id\":\"curl-chk-z1\",\"session_id\":\"curl-S1\",\"ticket_token\":\"$NTOKEN\"}" | python3 -m json.tool
say "重复核销（同 request_id）-> duplicate=true 且 checkin_id 不变："
post "$W1_URL/window/checkins" "{\"request_id\":\"curl-chk-z1\",\"session_id\":\"curl-S1\",\"ticket_token\":\"$NTOKEN\"}" | python3 -m json.tool
post "$W2_URL/window/checkins" "{\"request_id\":\"curl-chk-z2\",\"session_id\":\"curl-S2-PM\",\"ticket_token\":\"$NTOKEN\"}" | jget "['status']"
post "$W3_URL/window/checkins" "{\"request_id\":\"curl-chk-z3\",\"session_id\":\"curl-S3-PM\",\"ticket_token\":\"$NTOKEN\"}" | jget "['status']"

line "9. 旧票已整张失效：旧令牌核销 -> 410 TICKET_VOID"
post "$W1_URL/window/checkins" "{\"session_id\":\"curl-S1\",\"ticket_token\":\"$TOKEN\"}" | python3 -m json.tool
post "$W2_URL/window/checkins" "{\"session_id\":\"curl-S2\",\"ticket_token\":\"$TOKEN\"}" | python3 -m json.tool

line "10. 旧变更场次席位已释放：curl-S2 / curl-S3 occupied=0"
$CURL "$W2_URL/admin/reconcile" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(json.dumps([{k:s[k] for k in ("session_id","capacity","occupied","available")} for s in d["sessions"] if s["session_id"] in ("curl-S2","curl-S2-PM")], ensure_ascii=False))'
$CURL "$W3_URL/admin/reconcile" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(json.dumps([{k:s[k] for k in ("session_id","capacity","occupied","available")} for s in d["sessions"] if s["session_id"] in ("curl-S3","curl-S3-PM")], ensure_ascii=False))'

# --------------------------------------------- 11. race arbitration (claim first)
line "11. 争用裁决演示（认领先落盘）：直接走窗口服务入口认领 -> 核销收到 RETRY_LATER"
post "$W1_URL/window/sessions" '{"session_id":"curl-R1","capacity":30}' >/dev/null
post "$W2_URL/window/sessions" '{"session_id":"curl-R2","capacity":30}' >/dev/null
post "$W3_URL/window/sessions" '{"session_id":"curl-R3","capacity":30}' >/dev/null
post "$W2_URL/window/sessions" '{"session_id":"curl-R2N","capacity":30}' >/dev/null
post "$W3_URL/window/sessions" '{"session_id":"curl-R3N","capacity":30}' >/dev/null
sleep 1
RB=$(post "$CENTER_URL/group-bookings" '{
  "request_id":"curl-race-book","size":3,"group_name":"争用示例班",
  "items":[{"zone_id":"Z1","session_id":"curl-R1"},
           {"zone_id":"Z2","session_id":"curl-R2"},
           {"zone_id":"Z3","session_id":"curl-R3"}]}')
RTID=$(echo "$RB" | jget "['response']['ticket']['ticket_id']")
RTOKEN=$(echo "$RB" | jget "['response']['ticket']['token']")
RALLOC=$(echo "$RB" | jget "['response']['ticket']['items'][0]['alloc_id']")
say "race ticket=$RTID alloc(Z1/curl-R1)=$RALLOC"
post "$W1_URL/internal/reschedule/claim" "{
  \"op_id\":\"curl-preclaim\",\"reschedule_id\":\"curl-race-rs\",
  \"ticket_id\":\"$RTID\",\"session_id\":\"curl-R1\",\"alloc_id\":\"$RALLOC\"}" | python3 -m json.tool
say "窗口认领已落盘；此时核销旧票 -> 409 RETRY_LATER（稍后再验）："
post "$W1_URL/window/checkins" "{\"request_id\":\"curl-race-wait\",\"session_id\":\"curl-R1\",\"ticket_token\":\"$RTOKEN\"}" | python3 -m json.tool
say "中心用同一请求编号 curl-race-rs 完成改签（认领幂等）："
post "$CENTER_URL/group-reschedules" "{
  \"request_id\":\"curl-race-rs\",\"old_ticket_id\":\"$RTID\",
  \"items\":[{\"zone_id\":\"Z1\",\"session_id\":\"curl-R1\"},
            {\"zone_id\":\"Z2\",\"session_id\":\"curl-R2N\"},
            {\"zone_id\":\"Z3\",\"session_id\":\"curl-R3N\"}]}" | jget "['status']"
say "改签后旧票核销 -> 410 TICKET_VOID；新票在 curl-R1 核销 -> CHECKED_IN："
post "$W1_URL/window/checkins" "{\"session_id\":\"curl-R1\",\"ticket_token\":\"$RTOKEN\"}" | jget "['code']"
NRT=$(get "$CENTER_URL/group-requests/curl-race-rs" | jget "['request']['response']['ticket']['token']")
post "$W1_URL/window/checkins" "{\"request_id\":\"curl-race-new\",\"session_id\":\"curl-R1\",\"ticket_token\":\"$NRT\"}" | jget "['status']"

cat <<'EOF'

── 12. 中心中断后接着办（手动演练，在项目根目录执行）──────────────────────
  # 1) 杀掉中心（窗口保持运行，状态都在各自 run/ 目录）：
  kill -9 "$(cat run/pids/center.pid)"
  # 2) 此时窗口仍可卖普通票、用签名令牌核销手头团体票：
  curl -s -X POST http://127.0.0.1:18102/window/ordinary-tickets \
    -H 'Content-Type: application/json' \
    -d '{"request_id":"offline-ord-1","session_id":"curl-S2-PM","qty":1}'
  # 3) 重启中心（同一数据目录/端口；恢复扫描自动续办 PROCESSING 请求）：
  bash start_stack.sh          # 已存活的窗口会被 skip，中心重新拉起
  # 4) 用原请求编号重送即可查到同一结果：
  curl -s http://127.0.0.1:18080/group-requests/curl-book-1 | python3 -m json.tool

  自动化版本（含 kill -9 订票/改签编排中途、窗口重启、并发争用）：
      python3 examples/demo.py
EOF

echo
echo "curl walkthrough finished."
