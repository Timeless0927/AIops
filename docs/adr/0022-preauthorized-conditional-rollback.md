# Approval may preauthorize one conditional rollback

Status: accepted

`批准并执行` may authorize both a primary mutation and one frozen Rollback Plan displayed on the approval surface. Gateway may trigger that rollback without another click only when the predefined post-check failure condition occurs and the target state still matches the approved assumptions. The rollback must be an allowlisted structured action included in the action hash; an Agent cannot invent or alter it after approval. Missing, stale, unsafe, or failed rollback stops execution in `rollback_required`, and every subsequent action requires a new explicit approval.

## 有界说明：无回滚重启与未知结果

既有人工 Phase 的冻结条件 Rollback Plan 及 `rollback_required` 规则保持不变。按 [ADR-0063](0063-dsh-gateway-tool-proxy.md) / [ADR-0064](0064-generic-tool-provider-contract.md) 规划的首批策略重启明确为 `rollback=none/reversible=false`，没有冻结逆操作；不能套用本 ADR 的预授权回滚，也不能由模型临时生成恢复动作。U5 无可用回滚的重启风险尚未接受；此说明不构成风险接受或开启授权。

策略路径的 failed/rejected/post-check 失败均冻结资源并转人工；unknown_outcome 不自动重试、不自动回滚、不自动解除冻结。只读核对、迟到成功回执或观察到效果不自动解冻，后续处置须当前具备 Authority 的真实 User 显式操作并留审计；详见 S6/S7 contract §5.6/§9。当前 `AUTOMATION_EXECUTION_AVAILABLE=False`，以上是后续执行的约束，不声称 S7 已交付。
