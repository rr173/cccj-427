# 博物馆跨展区团体订票与改签后端

为博物馆团体参观提供「中心售票 + 展区窗口」的订票、改签、检票与普通售票后端。
纯 Python 标准库实现（Python 3.10+），无需安装依赖、无需数据库或支付/实体设备。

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

# 2) 自动化协议测试（进程内真实 HTTP 服务，8 个用例）
python3 -m unittest tests.test_flow -v

# 3) 手工长驻栈 + curl 走查
bash start_stack.sh                   # 中心 :18080，窗口 Z1/Z2/Z3 :18101-18103
bash examples/curl_examples.sh
bash stop_stack.sh
```

`run_demo.sh` 会把每次运行的状态放在 `runtime/`（运行前清空），节点日志在
`runtime/logs/*.log`。`start_stack.sh` 使用独立的 `run/` 目录与 `run/pids/*.pid`，
便于单独 kill/重启某个节点。

演示结束时打印 `校验合计：N/N 通过`；当前版本为 **75 项检查全部通过**，
退出码 0 表示全部通过（断言数随场景微调，以实际输出为准）。

## 进程与目录

```
museum_ticketing/
├── museum/
│   ├── common.py            # 原子 JSON Store、HMAC 票据、HTTP 客户端、微型框架
│   ├── center_server.py     # 售票中心：展区/窗口/场次索引、团体票、订票&改签阶段机、恢复扫描
│   └── window_server.py     # 展区窗口：场次容量、普通票、团体核销、认领/提交仲裁、持久 outbox
├── examples/
│   ├── demo.py              # 端到端演示（子进程管理 + 4 大场景 + 70+ 项断言）
│   └── curl_examples.sh     # 手工 API 走查（含争用裁决与中断演练指令）
├── tests/
│   └── test_flow.py        # 8 个集成测试：幂等、满场保留、两种争用次序、满员回滚、并发、窗口宕机恢复
├── start_stack.sh / stop_stack.sh / run_demo.sh
└── runtime/ (demo)  run/ (手工栈)     # 各节点 state.json + 日志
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
- 不包含退票/退款/换票之外的票种变更；普通票售出后不做退订（题目未要求）。
