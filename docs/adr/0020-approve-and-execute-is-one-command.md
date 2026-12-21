# Approval and execution submission are one explicit command

Status: accepted

Console presents one consequence-labelled `批准并执行` action rather than separate approve and execute controls. Gateway handles it as one idempotent command: it revalidates Approval Authority, binding, policy, evidence, and Connector availability, then atomically records the Approval, creates a single-use Execution Grant, and persists the Connector command. If preconditions or command persistence fail, none of those records is committed. Subsequent preflight or execution failure remains an audited result of the submitted command rather than silently undoing the Approval.

## 有界扩展：策略批准与单动作提交

既有人工 Phase 的 `批准并执行` 仍是一条显式、幂等命令，原原子性与失败审计规则不变。[ADR-0063](0063-dsh-gateway-tool-proxy.md) / [ADR-0064](0064-generic-tool-provider-contract.md) 的 Policy Approval 仅批准冻结策略 revision，不是逐次人工点击，不创建人工 Phase Approval，也不因批准立即提交 Command。

未来策略执行按 S6/S7 contract §5.3/§5.5 分为两次 Gateway-owned 原子事务：reserve 重验后同事务写执行、策略来源 Approval、Grant、派发意图事件和审计；dispatch 再重验当前授权，CAS 消费 Grant，并经 Command owner 同事务写 lease/Command、事件和审计。reserve 不写 Command；任一事务失败均不部分提交。当前关闭阶段不实现这些执行写入路径，不启动 evaluator/reconciler；`AUTOMATION_EXECUTION_AVAILABLE=False`。
