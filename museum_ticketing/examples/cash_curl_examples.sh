#!/usr/bin/env bash
# 现金交班 / 财务结算 —— 手工 curl 走查（对 start_stack.sh 拉起的长驻栈）。
#
# 前置（另一个终端）：
#   cd /workspace/museum_ticketing && bash start_stack.sh
# 然后：
#   bash examples/cash_curl_examples.sh
#
# 建议在全新 run/ 栈上首次运行以看到完整「缺交 -> 待核 -> 已核 -> 签发」；
# 脚本用时间戳 TAG 隔离请求号/结算单编号，重复运行会在 W-Z1 班次序号之后
# 继续（中心要求该窗口从首个现金班起凭单连续）。想要自带进程/重启演练的
# 完整自动化示例，请运行：python3 examples/cash_shift_demo.py
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -f "$ROOT/run/ports.env" ]]; then
  # shellcheck disable=SC1091
  source "$ROOT/run/ports.env"
fi
CENTER_URL="${CENTER_URL:-http://127.0.0.1:18080}"
W1_URL="${W1_URL:-http://127.0.0.1:18101}"
WINDOW_ID="${WINDOW_ID:-W-Z1}"
TAG="${CASH_TAG:-$(date +%H%M%S)}"
WORK="/tmp/museum-cash-curl-$TAG"
mkdir -p "$WORK"

CURL="curl -sS --max-time 10"

jget() { # jget "['path']['to']['field']"  (reads JSON stdin)
  python3 -c 'import sys,json; d=json.load(sys.stdin); print(eval("d"+sys.argv[1]))' "$1"
}
line() { printf '\n\033[1;36m── %s ──\033[0m\n' "$*"; }
say()  { printf '  %s\n' "$*"; }
wpost() { $CURL -X POST "$W1_URL$1" -H 'Content-Type: application/json' -d "$2"; }
cpost() { $CURL -X POST "$CENTER_URL$1" -H 'Content-Type: application/json' -d "$2"; }
cget()  { $CURL "$CENTER_URL$1"; }

if ! $CURL "$CENTER_URL/health" | grep -q '"ok": true'; then
  echo "Center not reachable at $CENTER_URL. Run: bash start_stack.sh"
  exit 1
fi
if ! $CURL "$W1_URL/health" | grep -q '"ok": true'; then
  echo "Window W1 not reachable at $W1_URL. Run: bash start_stack.sh"
  exit 1
fi
say "Center $CENTER_URL；窗口 $WINDOW_ID @ $W1_URL；本次 TAG=$TAG；中间文件 $WORK"

SESSION="cash-curl-S-$TAG"
SETTLE="ST-CASH-CURL-$TAG"

# ---------------------------------------------------------------- 0. 场次
line "0. 窗口开设现金售票场次 $SESSION（容量 30，与普通票/团体共用容量）"
wpost /window/sessions "{\"session_id\":\"$SESSION\",\"capacity\":30,\"title\":\"现金curl场\"}" \
  | python3 -m json.tool

# ---------------------------------------------------------------- 1. 第一班
line "1. 开第 1 个现金班次（请求号 cash-curl-open1-$TAG）"
OPEN1=$(wpost /cash/shifts/open "{\"request_id\":\"cash-curl-open1-$TAG\",\"operator\":\"出纳·curl\"}")
echo "$OPEN1" | python3 -m json.tool
SH1=$(echo "$OPEN1" | jget "['shift']['shift_id']")
SEQ1=$(echo "$OPEN1" | jget "['shift']['seq']")
say "SH1=$SH1 seq=$SEQ1"

line "2. 第一班现金售票 A：3 张 × 5000 分（¥50.00）"
SALE_A=$(wpost /cash/sales "{\"request_id\":\"cash-curl-s1a-$TAG\",\"shift_id\":\"$SH1\","\
"\"session_id\":\"$SESSION\",\"qty\":3,\"unit_price_cents\":5000,\"buyer\":\"王女士\"}")
echo "$SALE_A" | python3 -m json.tool
TID_A=$(echo "$SALE_A" | jget "['ticket_id']")
say "TID_A=$TID_A amount=$(echo "$SALE_A" | jget "['amount_cents']") cents"

line "3. 第一班现金售票 B：2 张 × 3000 分；另有 5 张无金额普通票（占座不入现金账）"
wpost /cash/sales "{\"request_id\":\"cash-curl-s1b-$TAG\",\"shift_id\":\"$SH1\","\
"\"session_id\":\"$SESSION\",\"qty\":2,\"unit_price_cents\":3000}" | python3 -m json.tool
wpost /window/ordinary-tickets "{\"request_id\":\"cash-curl-plain-$TAG\","\
"\"session_id\":\"$SESSION\",\"qty\":5}" | python3 -m json.tool

line "4. 同请求号重送 A → 原回执；换张数 → 409 IDEMPOTENCY_CONTENT_MISMATCH"
wpost /cash/sales "{\"request_id\":\"cash-curl-s1a-$TAG\",\"shift_id\":\"$SH1\","\
"\"session_id\":\"$SESSION\",\"qty\":3,\"unit_price_cents\":5000,\"buyer\":\"王女士\"}" \
  | jget "['ticket_id']"
wpost /cash/sales "{\"request_id\":\"cash-curl-s1a-$TAG\",\"shift_id\":\"$SH1\","\
"\"session_id\":\"$SESSION\",\"qty\":4,\"unit_price_cents\":5000}" \
  | python3 -m json.tool

line "5. 交第一班：实点 21000 分（应交 21000）→ 固定凭单 V1，落盘 $WORK/v1.json"
CLOSE1=$(wpost "/cash/shifts/$SH1/close" \
  "{\"request_id\":\"cash-curl-close1-$TAG\",\"counted_net_cents\":21000}")
echo "$CLOSE1" | python3 -m json.tool
echo "$CLOSE1" > "$WORK/close1.json"
python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); json.dump(d["voucher"], open(sys.argv[2],"w"), ensure_ascii=False, indent=2)' \
  "$WORK/close1.json" "$WORK/v1.json"
VID1=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["voucher_id"])' "$WORK/v1.json")
say "V1=$VID1"

# ---------------------------------------------------------------- 2. 第二班
line "6. 开第二班，对旧票 A 按票号部分退 1 张（退款按原单价 5000，记到第二班）"
OPEN2=$(wpost /cash/shifts/open "{\"request_id\":\"cash-curl-open2-$TAG\",\"operator\":\"出纳·curl\"}")
SH2=$(echo "$OPEN2" | jget "['shift']['shift_id']")
SEQ2=$(echo "$OPEN2" | jget "['shift']['seq']")
say "SH2=$SH2 seq=$SEQ2"
REF1=$(wpost /cash/refunds "{\"request_id\":\"cash-curl-r2a-$TAG\",\"shift_id\":\"$SH2\","\
"\"ticket_id\":\"$TID_A\",\"qty\":1,\"reason\":\"部分退票 curl 演示\"}")
echo "$REF1" | python3 -m json.tool

line "7. 超量退票（再退 3 张，仅剩 2）→ 409 REFUND_QTY_EXCEEDED，席位/现金不变"
wpost /cash/refunds "{\"request_id\":\"cash-curl-r2over-$TAG\",\"shift_id\":\"$SH2\","\
"\"ticket_id\":\"$TID_A\",\"qty\":3}" | python3 -m json.tool

line "8. 第二班再售 2 张 × 4000 分，然后交班：应交 3000、实点 2980（差额 -20）"
wpost /cash/sales "{\"request_id\":\"cash-curl-s2c-$TAG\",\"shift_id\":\"$SH2\","\
"\"session_id\":\"$SESSION\",\"qty\":2,\"unit_price_cents\":4000}" | python3 -m json.tool
CLOSE2=$(wpost "/cash/shifts/$SH2/close" \
  "{\"request_id\":\"cash-curl-close2-$TAG\",\"counted_net_cents\":2980}")
echo "$CLOSE2" | python3 -m json.tool
echo "$CLOSE2" > "$WORK/close2.json"
python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); json.dump(d["voucher"], open(sys.argv[2],"w"), ensure_ascii=False, indent=2)' \
  "$WORK/close2.json" "$WORK/v2.json"
VID2=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["voucher_id"])' "$WORK/v2.json")
say "V2=$VID2"

# ---------------------------------------------------------------- 3. 中心
line "9. 【乱序】先把后班凭单 V2 交给中心 POST /cash/vouchers"
cpost /cash/vouchers "@$WORK/v2.json" | python3 -m json.tool
# 注意：curl -d @file 不会把 @ 当文件？--data @file 才是；这里用 --data-binary 语义由 -d @ 支持。

line "10. 查询两班状态：seq$SEQ1 应缺交(MISSING)，seq$SEQ2 待核(PENDING/BLOCKED)"
cpost /cash/shift-status "{\"shifts\":[{\"window_id\":\"$WINDOW_ID\",\"shift_seq\":$SEQ1},"\
"{\"window_id\":\"$WINDOW_ID\",\"shift_seq\":$SEQ2}]}" | python3 -m json.tool

line "11. 财务登记结算单 $SETTLE 覆盖这两个班次 → PENDING"
cpost /cash/settlements "{\"settlement_id\":\"$SETTLE\",\"shifts\":"\
"[{\"window_id\":\"$WINDOW_ID\",\"shift_seq\":$SEQ1},{\"window_id\":\"$WINDOW_ID\",\"shift_seq\":$SEQ2}]}" \
  | python3 -m json.tool

line "12. V2 重送 → duplicate；篡改 V2 实点同号再送 → 409 VOUCHER_CONTENT_CONFLICT"
cpost /cash/vouchers "@$WORK/v2.json" | jget "['duplicate']"
python3 - "$WORK/v2.json" "$WORK/v2-tampered.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
d["counted_net_cents"] = 12345
json.dump(d, open(sys.argv[2], "w", encoding="utf-8"), ensure_ascii=False)
PY
cpost /cash/vouchers "@$WORK/v2-tampered.json" | python3 -m json.tool

line "13. 【补齐】补交前班凭单 V1 → 连续可核，结算单自动签发"
cpost /cash/vouchers "@$WORK/v1.json" | python3 -m json.tool

line "14. 取结算单 GET /cash/settlements/$SETTLE（固定结果，逐窗应交/实点/差额/凭单）"
cget "/cash/settlements/$SETTLE" | python3 -m json.tool
cget "/cash/settlements/$SETTLE" > "$WORK/settlement.json"

line "15. 同编号同清单重取 → 同一结算单；同编号改清单 → 409 SETTLEMENT_LIST_MISMATCH"
cpost /cash/settlements "{\"settlement_id\":\"$SETTLE\",\"shifts\":"\
"[{\"window_id\":\"$WINDOW_ID\",\"shift_seq\":$SEQ1},{\"window_id\":\"$WINDOW_ID\",\"shift_seq\":$SEQ2}]}" \
  | jget "['settlement']['status']"
cpost /cash/settlements "{\"settlement_id\":\"$SETTLE\",\"shifts\":"\
"[{\"window_id\":\"$WINDOW_ID\",\"shift_seq\":$SEQ1}]}" | python3 -m json.tool

line "16. 最终班次状态（应均为 VERIFIED/已核，seq$SEQ1 带 settled_by=$SETTLE）"
cpost /cash/shift-status "{\"shifts\":[{\"window_id\":\"$WINDOW_ID\",\"shift_seq\":$SEQ1},"\
"{\"window_id\":\"$WINDOW_ID\",\"shift_seq\":$SEQ2}]}" | python3 -m json.tool

say "完成。凭单/结算单文件：$WORK/v1.json $WORK/v2.json $WORK/settlement.json"
say "中心状态：$ROOT/run/center/state.json；窗口状态：$ROOT/run/$WINDOW_ID/state.json"
say "完整进程级演练（含中心/窗口 kill -9 重启与 58 项断言）：python3 examples/cash_shift_demo.py"
