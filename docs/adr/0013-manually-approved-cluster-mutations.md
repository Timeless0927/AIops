# V1 mutations are opt-in and manually approved

Status: accepted

Every Cluster is read-only by default. An administrator may explicitly enable mutation for a Cluster, after which an Agent may produce evidence-grounded Recommended Actions but can never approve or execute them. Gateway may issue an Execution Grant only for a frozen allowlisted action that has eligible human approval, complete resource binding, sufficient evidence, and available rollback; Connector independently validates the grant, Cluster, namespace, action, and parameters before execution. Preflight, an execution lock, post-check, and rollback handling are mandatory. Automatic approval and automatic execution are outside V1.

## 有界取代：预批准策略路径（保持关闭）

本 ADR 的默认只读、Cluster 显式 mutation 开关、Gateway 授权/审批/审计和 Connector 独立验证边界继续有效；既有人工 Phase 链不变。[ADR-0063](0063-dsh-gateway-tool-proxy.md) 与 [ADR-0064](0064-generic-tool-provider-contract.md) 对“自动执行不在 V1”增加一条条件性策略路径：真实 User 先批准确切策略 revision/content_hash，Gateway 才可在未来每次触发时重验当前权限、目标、证据、期限、限额和冻结状态，并签发单次 Grant；Agent 不能批准或自行派发。

当前 `AUTOMATION_EXECUTION_AVAILABLE=False`，策略批准与关闭态 API 均不开放执行。开启必须另作独立提交，逐项引用 S8a 容量验收、S4 真实调查结论、具名真实低风险 mutation 单独验收及用户明确开启批准，四项缺一不可；具名 cluster_id/namespace/alertname、允许的 Environment 仍须在真实开启前明确。

首批重启动作的 `rollback=none/reversible=false` 是对“可用回滚”要求的待批准例外，不是已接受风险；U5 无可用回滚的重启风险尚未接受，若不接受，首条策略不能启用。删除重启注解会再 rollout，不是恢复。上述策略边界不扩大人工审批路径的豁免范围；详见 S6/S7 contract §1/§9。
