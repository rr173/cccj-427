# 博物馆跨展区团体订票与改签后端

为博物馆团体参观提供「中心售票 + 展区窗口」的订票、改签、检票与普通售票后端；
并在同一套持久化/容量/幂等机制上新增**窗口现金交班与馆级结算**：断网时窗口
照常收现金、办散客部分退票，财务凭固定交班凭单逐笔核对、补齐后签发馆级结算单。
纯 Python 标准库实现（Python 3.10+），无需安装依赖、无需数据库或支付/实体设备。

> 现金模块金额一律为**整数分**，只模拟馆内现金，不接任何支付系统。

## 一句话对照题目

| 题目要求 | 本实现 |
| --- | --- |
| 窗口为已登记展区开设场次、设定容量 | 每个展区一个独立窗口进程，`POST /window/sessions` 建场；展区先在中心登记 |
| 中心按人数与场次清单出票，每展区恰好一场、每场占全团人数 | `POST /group-bookings`，校验展区唯一，逐场向窗口幂等预留 `size` 席 |
| 按场次核销整团，每场只核销一次 | 窗口对每张团体票×场次只有一条 allocation 核销记录；重复提交返回原结果 |
| 窗口卖本场普通票，与团体共用容量 | 容量台账 = 普通票 qty + `HELD/CONFIRMED` 团体占用；售票与预留共用同一判定 |
| 中心/窗口分别停机重启、各自持久状态、服务入口交换信息 | 4 个独立进程，各自 `state.json` 原子落盘；全部经 HTTP/JSON 入口调用 |
| 中心不可用时窗口仍可售票、处理能确定效力的团体票 | 普通票本地提交；团体票用 HMAC 签名令牌 + 本地 allocation 离线验真核销 |
| 改签：同展区清单、人数不变、至少换一场；任一场已核销不可换 | 中心四项校验；认领阶段逐窗口原子检查核销 |
| 成功后旧票整张失效、新票覆盖全部场次 | 中心旧票 `REPLACED` + 各窗口 tombstone；新票含全部场次 |
| 不变场次保留同一批席位，满场也保留 | `carry` 模式直接把同一 allocation 改挂新票，不做释放/重占、不查容量 |
| 旧未用场席位在新票确定后释放 | `replace` 模式在窗口同一原子提交里确认新占用并释放旧占用 |
| 新场满员/核销抢先 → 失败，旧票与核销仍有效，临时席位回库存 | 阶段机 `ABORTING` 幂等释放全部预留与认领，再置 `REJECTED` |
| 无法确认旧票效力时窗口可要求稍后再验 | 认领进行中核销返回 `409 RETRY_LATER`（`retryable:true`） |
| 窗口一旦接受旧票核销，中心不能办成改签 | 核销与认领在窗口同一把存储锁上做 CAS，先落盘者赢 |
| 新票中心签出后窗口即可核销，即使中心离线/未收到后续消息 | 签出前新 allocation 已在窗口持久化为 CONFIRMED；票据为 HMAC 令牌 |
| 断线/回执丢失返回处理中，恢复后完成或明确拒绝 | 请求持久化阶段机 + 中心恢复扫描；窗口操作全部 `op_id` 幂等 |
| 同请求编号同内容查到同一结果，换内容拒绝 | 请求记录存内容哈希；同 id 同内容重放，异内容 `409 IDEMPOTENCY_CONTENT_MISMATCH` |
| 重复核销只取回原结果；迟到消息不改结果/不增减席位 | 核销天然幂等 + `checkin_keys`；中心事件按 `event_id` 去重；outbox 持久重发 |

## 快速开始

```bash
cd /workspace/museum_ticketing

# 1) 一键端到端演示（自动拉起/清理 中心+3窗口，含 kill -9、重启、并发争用）
bash run_demo.sh                      # 或 python3 examples/demo.py

# 1b) 现金交班/财务结算专属演练（自带 中心+1现金窗口，58 项断言）
#     中心离线交完第一班 → 第二班退部分旧票 → 后班凭单先交中心
#     → 补齐前班凭单 → 查到自动签发的馆级结算单（含中心/窗口 kill 重启）
bash run_cash_demo.sh                 # 或 python3 examples/cash_shift_demo.py

# 2) 自动化协议测试（进程内真实 HTTP 服务，8 个团体流程 + 10 个现金流程）
python3 -m unittest discover -s tests -v

# 3) 手工长驻栈 + curl 走查
bash start_stack.sh                   # 中心 :18080，窗口 Z1/Z2/Z3 :18101-18103
bash examples/curl_examples.sh        # 团体订票/改签/核销
bash examples/cash_curl_examples.sh   # 现金开班/售票/退票/交班/凭单/结算
bash stop_stack.sh
```

`run_demo.sh` 会把每次运行的状态放在 `runtime/`（运行前清空），节点日志在
`runtime/logs/*.log`；现金演练使用独立的 `runtime-cash/`（凭单与结算单 JSON
落盘在该目录）。`start_stack.sh` 使用独立的 `run/` 目录与 `run/pids/*.pid`，
便于单独 kill/重启某个节点。

团体演示结束时打印 `校验合计：N/N 通过`；现金演练打印 `校验合计：58/58 通过`，
退出码 0 表示全部通过（断言数随场景微调，以实际输出为准）。

## 进程与目录

```
museum_ticketing/
├── museum/
│   ├── common.py            # 原子 JSON Store、HMAC 票据、HTTP 客户端、微型框架
│   ├── cash.py              # 现金交班领域：班次/现金售退/凭单、中心核验链/结算单
│   ├── center_server.py     # 售票中心：展区/窗口/场次索引、团体票、订票&改签阶段机、
│   │                        #   现金凭单收件核验、班次状态查询、馆级结算单
│   └── window_server.py     # 展区窗口：场次容量、普通票、现金班次/售退/交班凭单、
│                            #   团体核销、认领/提交仲裁、持久 outbox
├── examples/
│   ├── demo.py              # 团体订票/改签端到端演示（子进程管理 + 4 大场景 + 75 项断言）
│   ├── cash_shift_demo.py   # 现金交班财务演练（离线交首班→新班退旧票→乱序交凭单
│   │                        #   →补齐签发结算单；真实 kill -9 重启；58 项断言）
│   └── curl_examples.sh     # 团体 API 手工走查
│   └── cash_curl_examples.sh# 现金/结算 API 手工 curl 走查（对 start_stack 长驻栈）
├── tests/
│   ├── test_flow.py         # 8 个团体集成测试：幂等、满场保留、两种争用次序、
│   │                        #   满员回滚、并发、窗口宕机恢复
│   └── test_cash.py         # 10 个现金集成测试：班次规则、容量共用、幂等/冲突、
│                            #   跨班部分退票与累计上限、并发线性化、凭单乱序/重复/
│                            #   冲突、中心逐笔核验、结算冻结/占用、两端重启恢复
├── start_stack.sh / stop_stack.sh / run_demo.sh / run_cash_demo.sh
└── runtime/ (团体 demo)  runtime-cash/ (现金 demo，含凭单/结算单 JSON)  run/ (手工栈)
```

进程拓扑（每个窗口绑定一个已登记展区；demo 中 Z1 青铜 / Z2 陶瓷 / Z3 书画）：

```
                         调用方(老师/售票台/demo)
                                   │  HTTP/JSON
                                   ▼
                     ┌─────────────────────────┐
                     │   Center 售票中心 :18080 │  持久: run/center/state.json
                     │  请求编号幂等/阶段机/恢复 │
                     └───┬───────┬───────┬─────┘
            内部 op_id 幂等调用 │       │       │
            reserve/confirm/   ▼       ▼       ▼
            claim/commit/   ┌────────┐┌────────┐┌────────┐
            release        │ W-Z1   ││ W-Z2   ││ W-Z3   │  各自持久 state.json
                           │ 青铜厅  ││ 陶瓷厅  ││ 书画厅  │  容量/普通票/占用/核销/
                           │ :18101  ││ :18102  ││ :18103  │  认领/墓碑/命令表/outbox
                           └────────┘└────────┘└────────┘
                                   ▲ 核销/普通票直接打窗口（中心可离线）
                                   └── 调用方持 HMAC 签名团体票
```

## HTTP 接口

### 中心（默认 `http://127.0.0.1:18080`）

| 方法路径 | 说明 |
| --- | --- |
| `GET /health` | 存活探针 |
| `POST /admin/zones` | 登记展区 `{zone_id, name}` |
| `POST /windows/register` | 窗口启动/重启注册 `{window_id, zone_id, base_url}`（窗口自动重试） |
| `POST /sessions/upsert` | 窗口上报/同步场次（幂等） |
| `GET /zones` `GET /windows` `GET /sessions` | 注册表与场次索引 |
| `POST /group-bookings` | 团体订票，body 必带 `request_id`（或 `Idempotency-Key`）、`size`、`items[{zone_id,session_id}]` |
| `POST /group-reschedules` | 改签，body `{request_id, old_ticket_id, size?, items[...]}` |
| `GET /group-requests/{rid}` | 查询办理状态/阶段/结果（断线后轮询或同编号重送） |
| `GET /tickets/{tid}` | 中心票档与已送达的核销事件 |
| `POST /checkin-events` | 窗口 outbox 送达的核销事件，按 `event_id` 去重 |
| `POST /admin/delay` | 测试用：给中心…（中心无内部路由；该端点保留） |
| `GET /admin/state` | 完整持久状态（排障/校验） |

订票/改签首次调用若编排被传输故障打断，请求记录保持 `PROCESSING`，HTTP 返回
`202 {status:"PROCESSING", phase:...}`；中心后台恢复线程每 0.8s 扫描续跑。
业务性终态（满员、已核销、校验失败）返回 `200` 且 body `status=REJECTED`；
幂等冲突返回 `409`。

### 窗口（每个展区一个，默认 18101/18102/18103）

| 方法路径 | 说明 |
| --- | --- |
| `GET /health` | 存活探针（含 window_id/zone_id/pid） |
| `POST /window/sessions` | 开设本场次 `{session_id?, capacity, title?, start_at?}`；只能开本窗口展区 |
| `GET /window/sessions` `/window/sessions/{sid}` | 场次列表/详情（含实时占用） |
| `POST /window/ordinary-tickets` | 普通票 `{request_id, session_id, qty, buyer?}`，按 request_id 幂等，满员 `409 SESSION_FULL` |
| `POST /window/checkins` | 团体核销 `{request_id?, session_id, ticket_token}`（也接受 `ticket_id` 的模拟通道）；冲突码 `RETRY_LATER(409)` / `TICKET_VOID(410)` / `TICKET_NOT_ON_HAND(404)` |
| `GET /admin/reconcile` | 每场次容量台账、违规、活动认领、待发 outbox |
| `GET /admin/state` | 窗口完整持久状态 |
| `POST /admin/delay` | 测试注入：对 `/internal/*` 增加延迟（毫秒），用于制造编排中途杀进程 |

### 窗口内部服务入口（仅中心编排调用，全部以 `op_id` 幂等）

| 路径 | 语义 |
| --- | --- |
| `POST /internal/allocations/reserve` | 容量检查通过则建 `HELD` 占用；满员返回 `{ok:false,reason:"FULL"}` 且不建占用 |
| `POST /internal/allocations/confirm` | `HELD → CONFIRMED`（中心签票前确认） |
| `POST /internal/allocations/release` | 占用 → `RELEASED`，席位立即回到可售台账 |
| `POST /internal/reschedule/claim` | 对旧票×旧场做原子认领 CAS：有核销→`CHECKED_IN`；已有同 R 认领→幂等成功；异 R 认领→`TICKET_BUSY`；否则置 `claim=CLAIMED` |
| `POST /internal/reschedule/release-claim` | 改签失败/中止时清除认领（幂等） |
| `POST /internal/reschedule/commit` | 窗口侧原子提交：写旧票 tombstone；`carry` 把旧 allocation 改挂新票并确认；`replace` 确认新 allocation 并释放旧 allocation |

同一 `op_id` 的重放直接返回首次响应（窗口 `commands` 表持久化），因此中心在
回执丢失、超时重试、进程重启恢复时重复调用都不会重复占座或重复转移。

### 现金交班接口（窗口，本地权威，中心离线可用）

金额字段全部为整数分（`*_cents`，正整数表示收/单价；实点净额与差额可为负）。
每笔现金交易必带 `request_id`；同号同内容恒取回原回执，同号异内容 `409
IDEMPOTENCY_CONTENT_MISMATCH`，且回执永久绑定首次记账的班次——班次切换后重放
也不会重新记账。

| 方法路径 | 说明 |
| --- | --- |
| `POST /cash/shifts/open` | 开班 `{request_id?, operator?}`；seq 按窗口单调递增；已有 OPEN 班 → `409 SHIFT_ALREADY_OPEN`；同 request_id 重放原班 |
| `GET /cash/current-shift` | 当前 OPEN 班次（无则 `null`） |
| `GET /cash/shifts` `/cash/shifts/{shift_id}` | 班次列表 / 单班含逐笔分录与凭单；重启可查 |
| `POST /cash/shifts/{shift_id}/close` | 交班 `{counted_net_cents, request_id?}`（实点净额，可为负）→ 返回**固定凭单** `voucher`；对已 CLOSED 班重复交班只返回原凭单 |
| `POST /cash/sales` | 现金售票 `{request_id, shift_id, session_id, qty, unit_price_cents, buyer?}`；单价/张数必须正整数；复用场次容量（满员 `409 SESSION_FULL`）；在 `ordinary_tickets` 落 `kind:"CASH"` 票档 |
| `POST /cash/refunds` | 散客退票 `{request_id, shift_id(实际办理班), ticket_id(原现金票), qty, reason?}`；只能在**原出票窗口**办理；累计退票 ≤ 原售张数（`409 REFUND_QTY_EXCEEDED`）；退款单价取原票 `unit_price_cents`；成功即调减 `refunded_qty` 释放席位，负向分录记入指定的当前 OPEN 班 |
| `GET /cash/vouchers/{voucher_id}` | 查回固定交班凭单（重启后仍在） |
| `GET /cash/receipts/{request_id}` | 查回任意现金交易（开班/售票/退票/交班）的原回执 |
| `GET /cash/tickets/{ticket_id}` | 现金票档与全部退票记录（逐张票据核对） |

凭单 `voucher` 关键字段：`voucher_id = VCH-<window_id>-<seq:04d>`、
`window_id/zone_id/shift_id/shift_seq/operator/opened_at/closed_at`、
`entries[]`（每笔 `SALE` 为正金额、`REFUND` 为负金额，退款带
`original_ticket_id/original_sale_request_id/original_shift_id/unit_price_cents`）、
`expected_net_cents`（逐笔重算的应交净额）、`counted_net_cents`（财务实点）、
`difference_cents = counted - expected`、`summary` 与 `voucher_hash`。

无金额的旧普通票（`/window/ordinary-tickets`，无 `kind:"CASH"`）与团体票
照常占容量，但**不产生现金分录、不进任何凭单**；对其调用现金退票返回
`409 NOT_CASH_TICKET`。`GET /admin/reconcile` 新增 `cash` 摘要与每场的
`cash_seats/refunded_seats`。

**交班与并发交易的线性化**：开班/售票/退票/交班都在窗口同一个 `Store`
锁临界区内完成「全部校验 → 提交 → 落盘」。因此与交班并发的交易只有两种
确定结局：交易先提交 → 其分录进入本次凭单；交班先提交 → 交易看到班次
`CLOSED` 得到 `409 SHIFT_NOT_OPEN`，由调用方在新开的班次用新请求号办理。
不存在跨班暗记（`tests/test_cash.py::test_04` 用 16 线程 + 屏障实测）。

### 现金结算接口（中心，服务入口）

| 方法路径 | 说明 |
| --- | --- |
| `POST /cash/vouchers` | 接收凭单（body 即凭单对象，也接受 `{voucher:{...}}` 信封）。按 `voucher_id` 去重：同号同内容返回 `duplicate:true` 只认一份；同号异内容 `409 VOUCHER_CONTENT_CONFLICT` 不覆盖；同一 `window_id+shift_seq` 被不同凭单占用 → `409 SHIFT_VOUCHER_CONFLICT`。受理后立即跑连续核验链并尝试签发待结结算单 |
| `GET /cash/vouchers` `/cash/vouchers/{voucher_id}` | 凭单收件箱与核验状态/原因 |
| `POST /cash/shift-status` | `{shifts:[{window_id, shift_seq}]}`（也接受 `shift_id`，限凭单已到）→ 每班次 `MISSING 缺交 / PENDING 待核 / VERIFIED 已核` + 核验明细 + `settled_by` |
| `GET /cash/shift-status?window_id=W-Z1&seqs=1,2` | 同上的 GET 形式，便于 curl |
| `GET /cash/windows/{window_id}/shifts` | 该窗口中心已收凭单的序号与状态总览 |
| `POST /cash/settlements` | 财务指定 `{settlement_id, shifts:[{window_id, shift_seq}, ...]}`；编号即幂等键，清单规范化排序后哈希：同号同清单重取同一结果（未齐为 `PENDING` 带 blockers，齐了自动 `ISSUED`）；同号改清单 `409 SETTLEMENT_LIST_MISMATCH` |
| `GET /cash/settlements` `/cash/settlements/{id}` | 结算单列表 / 固定结算单文档 |
| `POST /cash/settlements/{id}/issue` | 手动重跑签发判定（凭单补齐后通常在提交时已自动签发） |

中心核验规则（`museum/cash.py::verify_voucher`，全部可由凭单自证 + 同窗口
已收凭单交叉完成，不依赖中心在线时连窗口）：

1. 结构与整数分类型；`voucher_hash` 与固定内容一致；
2. **逐笔金额**：`SALE amount = qty×unit_price_cents`，`REFUND amount =
   −qty×unit_price_cents`；重算 `expected_net_cents`；校验
   `difference = counted − expected` 与 `summary`；
3. **退款追原票**：每张退款分录的 `original_ticket_id` 必须能在同窗口某张
   凭单的售票分录中找到，且退款单价/场次与原票一致；原售票凭单未到 →
   `BLOCKED`（乱序待补，不是篡改）；
4. **累计退票张数**：按原票汇总该窗口全部已收凭单中的退款 `qty`，
   `Σ退款 ≤ 原售 qty`，否则 `INVALID REFUND_QTY_EXCEEDED`；
5. **连续可核前缀**：每窗口从 `shift_seq=1` 起逐张核验，第一张缺失/
   未通过即停；只有序号落在连续 `VERIFIED` 前缀内的班次才算「已核」。

结算单签发条件：清单内每个班次都 `VERIFIED`（天然保证从首班连续）且未被
其他结算单占用（`cash.settled_shifts` 索引）。签发时冻结文档：逐班列出
`window_id/shift_seq/shift_id/voucher_id/应交/实点/差额`，再**逐窗汇总**
应交、实点、差额与关联凭单清单，给出馆级合计与内容哈希。签发后：同编号
同清单永远重取同一文档；改清单 409；清单中任一已结算班次导致新单永久
`PENDING` 且 blocker `ALREADY_SETTLED`。中心重启（同一 `state.json`）与
窗口续交凭单都不改变这些结果；中心后台恢复扫描还会为重试待签结算单。

### 财务调用示例（题目指定剧情）

```bash
python3 examples/cash_shift_demo.py     # 自带进程栈，58 项断言，退出码即结果
# 或对长驻栈手工走查：
bash start_stack.sh && bash examples/cash_curl_examples.sh
```

示例数字（整数分）：窗口 W-CASH 场次容量 30；第 1 班售 3×¥50 + 2×¥30
（另有 5 张无金额普通票占座不入账），实点 ¥210.00 与应交一致，交 V1；
窗口 kill -9 重启后凭单/回执可查；第 2 班对旧票 A 退 1/3（−¥50，记新班，
席位立即释放）并新售 2×¥40（+¥80），应交 ¥30.00、实点 ¥29.80、差额
−¥0.20（短款如实列示），交 V2；中心恢复后**先交 V2** → seq1 缺交、seq2
待核；登记结算单 `ST-FIN-20261204-001` 覆盖 seq1+2 → PENDING；**补交 V1**
→ 链连续可核、结算单自动签发：逐窗应交 ¥240.00 / 实点 ¥239.80 /
差额 −¥0.20，关联 `VCH-W-CASH-0001/0002`；随后验证重复凭单一份、冲突
409、改清单 409、已结算班次不可再入单、中心 kill -9 重启结果不变。
凭单与结算单 JSON 落盘在 `runtime-cash/voucher-seq1.json`、
`voucher-seq2.json`、`finance-settlement.json`。

## 核心协议与一致性要点

### 容量台账（窗口本地、权威）

```
occupied(session) = Σ 普通票 qty
                  + Σ allocation.size  where state in (HELD, CONFIRMED)
```

`CHECKED_IN` 不是 allocation 状态：核销只在 allocation 上挂 `checkin` 记录，
占用状态不变（人已入场，席位仍被团体使用）。`RELEASED` 不计占用。
普通售票与团体预留/确认都走同一个 `occupied + qty <= capacity` 判定，
所以「未占用或未留给在途操作的席位」才可卖给散客。

### 订票阶段机（中心请求记录持久化）

```
CREATED → RESERVING(逐场 reserve, 每步落盘 steps)
        → CONFIRMING(逐场 confirm)
        → FINALIZING(中心单文件原子写票 + 请求 ISSUED)
```

任一场 reserve 返回 `FULL`：进入 `ABORTING`，对所有已成功预留逐场 release，
全部清理成功后置 `REJECTED`。传输故障不终态化，留 `PROCESSING` 由恢复扫描续跑。

### 改签阶段机与争用裁决

```
校验(旧票ISSUED/人数一致/展区集合一致/至少一场变更)
 → CLAIMING   对每个旧场 claim（窗口原子 CAS）
 → RESERVE_NEW 仅对变更场在同窗口 reserve 新场 HELD
 → COMMITTING 每窗口 commit（carry 改挂 / replace 确认新+释放旧+旧票墓碑）
 → FINALIZING 中心原子写新票 ISSUED、旧票 REPLACED、请求 SUCCEEDED
失败 → ABORTING：先 release 新预留，再 release-claim 全部旧认领 → REJECTED
```

**竞态裁决发生在窗口的一次存储锁临界区内**，两个候选原子转移：

- 核销先提交（`alloc.checkin` 落盘）→ claim 返回 `CHECKED_IN` → 改签 `OLD_CHECKED_IN`
  失败；旧票、核销记录原样有效。
- 认领先提交（`alloc.claim=CLAIMED` 落盘）→ 并发/随后的核销看到活动认领，返回
  `409 RETRY_LATER`；改签继续完成 commit；之后旧票核销得到 `410 TICKET_VOID`，
  新票核销在改挂/新确认的 allocation 上成功。

demo 场景 3 用三种方式展示：`3a` 先核销再改签（确定性失败）、`3b` 先打内部认领
再核销得到「稍后再验」再完成改签（确定性认领胜出）、`3c` 屏障同时放行真实并发
并按实际落盘顺序断言两个分支之一。

### 满场保留

不变展区走 `mode=carry`：不调用 reserve/release，commit 时把**同一个 allocation
记录**的 `ticket_id` 改为新票、状态置 `CONFIRMED`、清认领。容量计算前后完全不变，
因此该场即使 `occupied == capacity` 也原样保留；demo 场景 2 中 S1 为
「团体 6 + 普通 6 = 12/12」，改签后仍 12/12，且新普通票继续被拒。

### 断线、幂等与恢复

- 调用方幂等键：请求体 `request_id`（或 `Idempotency-Key`）。中心对业务内容做
  规范化哈希：同 id 同内容 → 返回记录的同一结果；同 id 异内容 → `409`。
- 服务间幂等键：`{request_id}:reserve:{zone}`、`:claim:{zone}`、`:commit:{zone}`
  等确定性 `op_id`；窗口持久化每个 op 的首次响应。
- 每个节点的状态是单个 `state.json`，每次变更在进程内锁内修改、临时文件 +
  `fsync` + `os.replace` 原子替换并 fsync 目录；kill -9 / 掉电不会留下半写文件。
- 中心重启后恢复线程扫描所有 `PROCESSING` 请求，按已持久化的 phase/steps/plan
  续跑；POST 重试与恢复扫描之间用进程内 inflight 集合去重（窗口侧 op 幂等是兜底）。
- 窗口重启后从同一 `state.json` 恢复场次、容量、allocation、核销、墓碑；
  启动时重新注册中心并把全部场次重新 upsert。
- 窗口→中心的核销/同步消息进入持久 `outbox`，后台线程发送、失败重试、成功删除；
  中心停机期间消息不丢，恢复后按 `event_id` 去重送达，重复/迟到消息不改变结果。

### 离线验票

中心与窗口共享运行密钥（demo/脚本中为配置值；生产应换成 KMS/配置中心下发）。
中心签票时生成 `HMAC-SHA256` 签名令牌，载荷含 `ticket_id/size/items[{zone,session}]`。
窗口核销时验签并在本地按 `(ticket_id, session_id)` 找 allocation：只要编排阶段
reserve/commit 已把占用持久化（这发生在中心向调用方返回签票成功**之前**），
中心随后离线或尚未广播后续消息都不影响核销。

## 演示输出怎么看

`python3 examples/demo.py` 的四个场景对应题目三个展示点 + 可靠性：

1. **场景 1**：出票/幂等/换内容拒绝/普通票共用容量至满员。
2. **场景 2（满场保留）**：S1 12/12 下改签保留 S1；新票三场核销；旧票 410；
   旧场 S2/S3 归零；改签重放同票。
3. **场景 3（争用裁决）**：3a 核销抢先 → `OLD_CHECKED_IN`；3b 认领抢先 →
   `RETRY_LATER` → 改签成功 → 旧票 `TICKET_VOID`、新票可核销；3c 真实并发。
4. **场景 4（中断续办）**：
   - 4a 订票编排到 `RESERVING` 时 `kill -9` 中心 → 调用方见断线 → 同目录重启 →
     恢复扫描完成 → 同编号重放得到同一票号 → 三窗口各恰好一笔 5 人占用；
   - 4b 中心再停机：Z2 离线普通售票（含越界拒绝）、Z1 凭签名票离线核销、
     Z3 窗口自身 kill/重启后核销成功；中心重启后 outbox 核销事件送达去重；
   - 4c 改签编排中途杀中心 → 重启续办成 `SUCCEEDED` → 再停中心用**改签新票**
     离线核销 → 台账校验保留场/释放场/新场占用全部正确。

测试 `tests/test_flow.py` 还覆盖了 demo 未逐一展开的：新场满员回滚后库存还原、
窗口进程内宕机时订票返回 `202 PROCESSING` 且窗口重启后完成、全部校验规则。

## 故障模型与边界说明

- 模拟的是「可信馆内网络 + 演示密钥」：没有鉴权/多租户/支付；内部端点与客户端
  端点在同一 HTTP 平面，生产部署应加 mTLS/内部令牌、鉴权与审计。
- 每个节点同一时刻只运行一个进程持有其 `state.json`（start 脚本用 pid 文件防止
  重复启动）；这是单写者模型，配合原子快照满足崩溃恢复。
- 时钟仅用于记录时间戳；裁决不依赖时钟，只依赖窗口本地原子状态转移顺序。
- 现金模块只模拟馆内现金与整数分台账，不接支付/找零硬件；现金退票仅限
  `kind:"CASH"` 的现金票（按原实收单价、按票号张数部分退）；无金额普通票与
  团体票的退订/改签仍由各自既有流程处理（团体走改签阶段机，普通票历史上不做
  退订）。中心对凭单的核验基于凭单自包含明细与同窗口已收凭单交叉核对，
  不回连窗口重新取数；生产可在此基础上增加凭单签名与中心-窗口对账通道。
