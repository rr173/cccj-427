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
scripts/demo.py      # 端到端演示（在途建议 / 已批准建议 / 旧进程备份恢复）
tests/test_service.py# 28 个单元/集成测试
```

## 运行

```bash
python3 -I -m unittest discover -s tests -v
python3 -I scripts/demo.py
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

## 生产替换点

- `crypto.py` 的 AEAD 为演示自实现，生产应换 libsodium/OpenSSL AEAD；
  `service.py` 只依赖 `seal/open_sealed` 的语义。
- `LocalKeyManagementService` 内存版仅用于测试；生产用远程 KMS/HSM 适配器
  （接口不变：`create_key/get_key/destroy_key/has_key/list_key_refs`）。
- `AuditSigner` 为 HMAC 演示件；生产应使用 HSM 内 Ed25519 签名与可验证审计链。
- `BackupReadPort` 演示为同进程类；生产应为独立凭据、独立身份的只读通道。
- SQLite 适用于演示；生产应按库分离实例并做网络隔离与最小权限。
