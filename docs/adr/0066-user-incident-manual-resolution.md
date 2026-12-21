---
status: accepted
date: 2026-11-10
---

# ADR-0066：User-created Incident 人工解决与 Report 依据

2026-11-10 独立设计审查无阻断，主管接受；本文不是实现、部署或现场解决授权。

## 问题与适用范围

ADR-0025 的解决依据是 signal 全恢复并稳定；正常 User-created Incident 没有 signal，因而无法满足现有 Report gate。
新增人工依据只适用于 `origin='user' AND NOT EXISTS(该 Incident 的任何 alert_signals)`。
曾有 signal 即拒绝，不论 firing/recovered；alert-origin 仍沿 ADR-0024/0025，不伪造 Recovery Observation。
这是业务 outcome 确认，不是 Kubernetes mutation、AI 结论认证或企业数据完整性证明。

## 决策

1. **唯一业务 owner。** Gateway Incident Module 提供显式 `resolve_user_incident` 命令；
   HTTP Adapter 提供 `POST /api/v1/incidents/{id}/manual-resolution`，仅输入验证、认证/CSRF、调用与序列化。
   不将业务放到 main、总 Store、Console 状态机或 migration；活跃 Investigation 可继续完成。
2. **当前授权。** 同一 Gateway transaction 内验证真实 AuthSession 当前有效、User active、fresh-auth ≤5 分钟，
   复用 `GatewaySessions.is_current_in` / `fresh_auth_reference_in`。
   `ResourceTargets.read_in` 读取实际有效 binding/identity，与 Incident 的 target、binding id/revision、
   Team/Service、Cluster、namespace、workload 身份逐项匹配；无法解析或已漂移即拒绝，不靠历史可见性授权。
   使用当前 Environment、真实 Cluster 和非空精确 Kubernetes targets 调用
   `KubernetesChangeAuthorities.matching_ids_in`，结果必须非空且覆盖每个目标。
   不改成 namespace 范围，不以 Platform Administrator、SRE、模型或服务身份推导权限（ADR-0014/0015）。
3. **命令输入。** `reason` 必填非空、≤2000 字符；`expected_revision`、`idempotency_key` 必填；
   可选 `evidence_refs` 仅引用本 Incident 已存 Step/Fact，校验归属、去重并 canonical 化；不创建证据。
   actor、source/resolved revision、解决记录 id 和时间均由 Gateway 产生，不能接受 body 自报。
4. **单事务严格顺序。** `BEGIN IMMEDIATE` 后：
   当前 session/User/fresh-auth/资源/Authority → 查幂等 → 仅新写核 expected_revision、active status、origin/无 signal、
   所有阻塞能力 → append manual resolution → 更新 Incident status/lifecycle/revision/resolved_at/精确记录链接 →
   stale 未执行 actions/pending approvals → 同事务成功 audit → commit。
   不跨事务缓存授权或在此访问 K8s/模型；任一写失败全回滚，不返回成功。
5. **幂等先于新写冲突。** key 按 actor+Incident+命令唯一，canonical body 含 reason、expected_revision、refs。
   当前授权仍通过后，同 key 同 body 返回耐久旧 result；不再次核旧 expected_revision 或已 resolved 状态。
   同 key 异 body 返回409；不同 key 对已解决 Incident 返回409。撤权后的重放也须拒绝。
6. **解决记录只追加。** `manual_resolutions` 保存 id、incident_id、actor_id、reason、evidence_refs、
   source_revision、resolved_revision（本次 source+1）、idempotency_key、request_hash、原 response 和 created_at。
   禁 UPDATE/DELETE/REPLACE；约束幂等唯一及 `(incident_id,resolved_revision)` 唯一，关联真实 User/Incident。
   Incident 保存 `manual_resolution_id` + `resolution_revision`；有可信 cycle 时同存 cycle，不能猜补历史 unknown cycle。
   链接必须指向同 Incident、同次解决记录；不能以当前 Incident revision 后续增长或近似时间替代该链接。
7. **阻塞检查是能力门。** 由当前 Phase 与 Governed Action owner 各提供 caller-transaction 只读 Interface，
   检查非终态 execution、forward/rollback steps、post-check、Unknown Outcome/未核对结果、
   未关闭 manual gate、未释放 freeze 及其必要 disposition；unknown/缺 owner/缺必需表一律阻塞。
   不能只查 `incident_recovery._incident_has_blocking_change`，也不能因自动执行关闭就跳过 governed 路径。
   失败但仍需人工处置或回滚/检查未完成的对象不能仅因 execution 写成 terminal 就放行。
8. **stale 归各 owner。** 复用 `stale_incident_actions`；pending Approval 的有效性由所属 owner 作废。
   现有 Phase Approval 无 pending/stale 列，不改写 immutable approval：以 Phase 的失效投影和事件阻止后续 start，
   复用 `ChangePlanPhases.record_expired_in(reason='incident_manual_resolution')`，已开始执行须先被阻塞门拒绝。
   解决后迟到 Investigation 仍可存 findings，但不得让新/旧 action 恢复 approvable；执行 gate 须读当前解决状态。
9. **错误与审计。** 400 输入非法；401 session 无效；403 fresh-auth/当前 Authority 不足；404 不可见/不存在；
   409 revision/status/origin/signal/阻塞或 key 冲突。owner 不可用明确返回503并关闭写入，不当作“无阻塞”。
   audit 记录 actor、scope/Authority/fresh-auth 引用、reason、前后值、resolution id、request id 和结果，不含秘密。
   拒绝/失败另按现有 audit Adapter 耐久记录，不提交任何部分业务写入。

## Report：冻结事实与人工叙述

Report 仍属于 `IncidentReports`，须 resolved、至少一条 Investigation 且全为 completed/failed/terminated。
有效依据二选一：原稳定 signal recovery；或 exact manual resolution id + resolved revision/可信 cycle 关联的记录。
manual 不能用 `resolved_at≈created_at` 匹配；依据缺失、错 Incident、错 revision/cycle 或 unknown 时 draft 未就绪。
运行中 Investigation 完成可能推进 Incident revision，Report 以单独保存的解决 revision 校验依据，以当前 revision 冻结汇总。
新 draft 的 `resolution_basis_json` 冻结 type/record_id/source及resolved revision/可信cycle，写后不可改；
发布结构输出 `resolution_basis=signal_recovery|manual_confirmation` 及精确 source record 引用；
manual 的 actor、reason、refs、source/resolved revision 是 immutable facts，与 narrative 字段分开。
全部 Investigations failed 仍可 draft，明确“AI 调查未产出有效结论”；人仅编辑 impact/root_cause/resolution_summary/follow_up。
发布必须显式人工操作；已发布版本原字节保留，不补写人工依据，不把 GET draft 创建变成调查/工具派发。

## 迁移与非目标

一个 forward schema migration 建记录/约束、Incident 精确链接和 Report 存储；业务资格与阻塞逻辑留领域 Module。
保留原 signal recovery 资格，不推断历史人工解决；未知历史继续未就绪，不回填成功。
不新增 manual reopen，不新发调查，不执行 K8s mutation；后续 reopen 另票并遵守 ADR-0024/0032 的新周期与不可变发布。
