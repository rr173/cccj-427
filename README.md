# 虚构标牌文字校对服务 / Signage proofreading service

A demo-grade, standard-library-only reference implementation of a public
sign-text proofreading service with crypto-shredded internal annotations.

设计要点与需求逐条对应如下（括号内为对应代码位置）。

## 需求 → 实现映射

| 需求 | 实现 |
| --- | --- |
| 同一份文稿含**公开标牌文字**与**受限内部批注** | `register_manuscript` 将公开文字写入 `editing.db`，批注加密后写入独立的 `annotation.db`（`service.py`） |
| 编辑端按**公开文字 + 外观编号**定位并下载任务 | `download_task` 支持 `text_hash + appearance_no`，命中多份时拒绝猜测（`AmbiguousLookup`），必须显式指定 `manuscript_id` |
| 编辑端**离线**提交公开文字补丁 | `submit_public_patch`（仅接受 `start/end/replacement`，无批注字段） |
| 批注只能由校验端**就单个文稿**选择是否纳入纠正建议 | `decide_annotation_inclusion(manuscript_id, draft_version, ...)`；无批量接口；`create_suggestion` 只按该文稿已存的决策组稿 |
| 撤档后（含从旧进程持久备份恢复）校验端**不得再得到原批注** | 撤档销毁该文稿的 KMS 密钥 → 旧快照中密文仍在但永远无法解开（`redact_annotation`、`backup.py`） |
| 不能从**尚待确认的旧稿**导出结果中学到原批注 | 批注派生的 `suggestion_notes` 绑定了文稿 id / 稿本 / 公文字哈希 / suggestion id 的 AAD；撤档时删除并对旧快照失效；批准后一并删除 |
| 审批前校验端全部存储由服务控制 | 三个数据库 + 密钥均由服务持有；`BackupReadPort` 只能只读恢复 |
| 已**实际审批并签发冻结建议**时保留 谁/哪个稿本/通过或退回 | `approvals` 表保存 `actor`、`draft_version`、`base_text_hash`、`action`，并用 `AuditSigner` HMAC 签名（`annotation_audit.py`） |
| **不保留**能还原原文的批注正文或纠正建议文字 | 冻结时 `public_ops_json` 清空、`content_erased=1`；审批表不含任何文字；冻结建议也删除 note |
| 批注已擦后，**公开文字补丁仍可独立审定** | `verify_public_patch` / `approve_public_patch` 完全不触碰批注存储，结果带 `annotation_used: False` |
| 其他文稿有相同公开文字，**不能把其批注接到本款** | AAD 绑定 `manuscript_id` + 公文字哈希；每文稿独立密钥；跨文稿密文替换会验证失败（`test_swapping_ciphertext_between_manuscripts_fails_auth`） |
| 审批 / 批注存储 / 允许离线的编辑**不共享数据库** | `editing.db`、`annotation.db`、`approval.db` 三个独立 SQLite 文件（`stores.py`） |
| 备份为**不可改快照** | `BackupVault.snapshot` 使用 SQLite 在线备份 API + 0440 权限 + manifest SHA-256；读取时校验摘要（`backup.py`） |
| 通用密钥管理 + 模拟独立备份读口 | `LocalKeyManagementService` / `FileKeyManagementService`（`kms.py`）；`BackupReadPort`（无写入路径、`mode=ro` 恢复） |
| 撤档**不应销毁无关保密文稿** | 只删除目标文稿的 key / 批注 / 纳入决策与 note，MS-B 仍可读（`test_unrelated_manuscript_survives`） |

## 文件结构

```
signage/
  crypto.py          # RFC5869 HKDF + HMAC 流密码 + Encrypt-then-MAC（演示替换件）
  kms.py             # 内存 KMS / 文件 KMS；destroy_key 即 crypto-shred
  stores.py          # editing.db / annotation.db / approval.db
  backup.py          # 不可改快照 + 独立只读备份读口
  patch.py           # 公开文字补丁格式与应用
  annotation_audit.py# 审批审计签名（只含 8 个审计字段）
  service.py         # 角色与流程编排
  errors.py
  rotation.py         # 展区换版调度：登记/目标/签发/回执（独立 rotation.db）
  controller_sim.py   # 独立持久化的控制器模拟入口（每控制器一个状态库）
scripts/demo.py      # 端到端演示（在途建议 / 已批准建议 / 旧进程备份恢复）
scripts/rotation_demo.py      # 换版调度演示（整组换屏 / 跨控制器先后完成）
scripts/rotation_server.py    # 可运行的 HTTP 后端入口（调度端 + 独立模拟器端点）
scripts/rotation_http_demo.py # 对 HTTP 入口的端到端演练
tests/test_service.py# 28 个单元/集成测试
tests/test_rotation.py# 36 个换版调度 / 控制器 / 回执测试
```

## 运行

```bash
python3 -I -m unittest discover -s tests -v
python3 -I scripts/demo.py
python3 -I scripts/rotation_demo.py
# HTTP 后端（数据落在 workdir，可独立重开）
python3 -I scripts/rotation_server.py --workdir /tmp/museum --port 8765 &
python3 -I scripts/rotation_http_demo.py --base http://127.0.0.1:8765
```

## 演示覆盖（`scripts/demo.py`）

1. 两文稿**公开文字逐字节相同**、批注不同。
2. 按 `text_hash + appearance_no` 下载时因歧义被拒；指定 `manuscript_id` 后拿到无批注的任务。
3. 校验端组一份**在途（未批准）**建议 + 一份**已批准（冻结）**建议。
4. 对三库做不可改快照（=旧进程持久备份），随后撤档 MS-A。
5. 撤档后：原批注不可得；旧稿 note 返回 `null`；含批注的旧建议无法被批准。
6. 冻结审计仅保留 谁/稿本/通过；建议文字已清空。
7. 恢复旧快照：密文仍在，但 `KeyUnavailable` —— 无法复活。
8. MS-B 同文字但批注完好、纳入决策未受影响。
9. 公开补丁仍可校验与独立批准（`annotation_used: False`）。
10. 同文字不会把 MS-B 的批注接到 MS-A。

## 展区换版调度（`signage/rotation.py`、`signage/controller_sim.py`）

| 需求 | 实现 |
| --- | --- |
| 登记展区：入口、出口、各屏控制器、当前公开稿本与去向 | `RotationScheduler.register_exhibit`；每屏绑定已登记文稿（文字/哈希由编辑库取快照），入口必须是本区屏，去向只能是本区屏或出口，登记时校验每条入口都能到达出口，控制器上限 12（`MAX_CONTROLLERS`） |
| 发布目标：指定各屏公开稿本与去向，文字取自登记稿本 | `set_target`：必须逐屏覆盖；文字从 `EditingStore.resolve_manuscript` 读取；去向由调用者给定 |
| 工单签发后固定稿本、文字、去向 | 签发时把每屏 `manuscript_id/version/text/text_hash/destination` 物化进 `orders.screens_json`；之后改目标或重登记文稿都不改写旧工单（`test_orders_keep_text_after_target_update_and_manuscript_edit`） |
| 一张工单交给一个控制器、覆盖其所有屏 | `issue_batch` 按控制器分组；工单屏幕 = 该控制器全部屏 |
| 整组换版或整组作废并维持旧显示 | `ControllerSimulator.execute(order_id, "swapped"|"voided")`：swapped 原子更新该控制器所有屏；voided 不改任何屏 |
| 同一控制器同时只有一张未回执工单 | `rotation.db` 部分唯一索引 `orders_one_pending_per_controller` |
| 不同控制器可任意次序完成 | 回执逐控制器串行应用；`test_acks_apply_independently_and_in_any_order` |
| 独立持久化的控制器模拟入口，回执绑定工单 | `ControllerSimulator` 每控制器独立 SQLite（`controller-<hash>.db`）：本地显示 + 发件箱；回执含 `order_digest`（工单内容的 SHA-256） |
| 已换屏但回执未交；重送同工单只重取原回执 | `execute` 幂等：按 `order_id` 返回已记录的同一回执；`deliver_to` 显式交付；调度端仅凭收到的终态回执消除不确定性 |
| 两端可独立重开 | 调度端 `rotation.db` 与模拟端状态库独立持久化；`test_orders_and_display_survive_restart` / `test_controller_state_survives_restart` |
| 按请求编号 + 本批最多工单数签发 | `issue_batch(exhibit_id, request_id, capacity)` |
| 只考虑无未决工单、且与最新目标有差异的控制器 | 待决控制器跳过；逐屏比较稿本/版本/文字哈希/去向 |
| 与既有未决工单合并后，所有「全换/全不换」组合都安全 | `_all_assignments_safe` 枚举 2^k 组合（k ≤ 12），用未决工单的目标去向叠加当前显示，校验每条入口可达出口 |
| 工单数最多，同数取控制器编号排序字典序最小 | 从最大可行子集向下枚举 `itertools.combinations`（已排序），首个可行即签发；无安全批次返回空 |
| 可更新目标并继续签发，旧未决工单按原内容参与安全判断 | 未决工单的屏幕/去向直接参与组合校验 |
| 签发结果、未决工单、确认显示重开后可查 | `get_issue_result` / `list_pending` / `get_display`，均落盘 |
| 签发与回执并发等价于某个串行顺序、不发部分批次 | 进程内 `RLock` + SQLite `BEGIN IMMEDIATE` 单事务写整批；`test_concurrent_issue_and_ack_is_serializable` |
| 原编号 + 原容量重试得原批次；同编号换容量拒绝 | `issue_requests` 表记录容量与结果；容量不一致抛 `InvalidState` |
| 重复回执返回原结果；未知或冲突回执拒绝 | 同 `ack_id` 且同结果 → 原结果；结果/绑定不符或未知工单/摘要不符 → 拒绝；迟到重复不会覆盖后续显示或清掉别的工单 |
| 可运行后端入口与示例 | `scripts/rotation_server.py`（HTTP）；`scripts/rotation_http_demo.py` 演示整组换屏与跨控制器先后完成 |

安全模型说明：显示配置是「每屏恰好一个去向」的函数图；某控制器换版时其所有屏同时切到工单去向，作废时全部保持旧去向。因此只需穷举每个有待决工单的控制器的换/不换，就覆盖中途中可能出现的全部显示组合。

## 生产替换点

- `crypto.py` 的 AEAD 为演示自实现，生产应换 libsodium/OpenSSL AEAD；
  `service.py` 只依赖 `seal/open_sealed` 的语义。
- `LocalKeyManagementService` 内存版仅用于测试；生产用远程 KMS/HSM 适配器
  （接口不变：`create_key/get_key/destroy_key/has_key/list_key_refs`）。
- `AuditSigner` 为 HMAC 演示件；生产应使用 HSM 内 Ed25519 签名与可验证审计链。
- `BackupReadPort` 演示为同进程类；生产应为独立凭据、独立身份的只读通道。
- SQLite 适用于演示；生产应按库分离实例并做网络隔离与最小权限。
