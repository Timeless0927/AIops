# AIOps 后端用户手册

最后对齐日期：2026-07-12

## 当前系统能力

AIOps 接收 Alertmanager 告警，创建或复用 incident，触发 diagnosis service，收集 Prometheus/Loki/K8s/Topology evidence，并通过 Gateway-controlled API 暴露结构化诊断 artifact。

当前边界：

- 支持只读 diagnosis。
- 默认 Kubernetes execution 是 read-only。
- Action proposal 可以要求 approval，但默认 profile 不执行 mutation。
- Feishu 只负责通知和跳转链接。
- Approval 必须在内部 Console/Gateway API 完成，不能在 Feishu 完成。

## 部署入口

```bash
kubectl apply -k deploy/k8s/overlays/dev-bundled
kubectl apply -k deploy/k8s/overlays/dev-external
kubectl apply -k deploy/k8s/overlays/dev-disabled
kubectl apply -k deploy/k8s/overlays/rc-bundled-digest
```

完整部署、镜像、Secret、profile 切换和 smoke 命令见 [deploy/k8s/README.md](../deploy/k8s/README.md)。

## 常用 Gateway Endpoint

| Endpoint | 用途 |
| --- | --- |
| `GET /healthz` | Gateway health。 |
| `GET /readyz` | Gateway readiness 和 connector count。 |
| `POST /webhooks/alertmanager` | Gateway Alertmanager ingress。 |
| `POST /diagnosis/writeback` | 受保护的 diagnosis artifact writeback。 |
| `POST /auth/login` | Gateway auth/session 入口。 |
| `GET /api/v1/actor` | 当前 actor 和 capability。 |
| `GET /api/v1/incidents` | actor scope 内的 Incident 列表。 |
| `GET /api/v1/incidents/{id}/workbench` | Incident Workbench snapshot。 |
| `GET /api/v1/incidents/{id}/report` | Incident Report draft 与发布历史。 |
| `POST /api/v1/connectors/register` | Connector 使用 Enrollment credential 主动注册。 |
| `POST /api/v1/connectors/heartbeat` | Connector 上报 online/degraded runtime 状态。 |

## Console

当前 Console 前端源码位于 monorepo 的 `apps/aiops_console_web`。

Console 独立构建和部署；Gateway 只暴露 `/api/v1/*`、`/auth/*`、Alertmanager ingress 与运维 endpoint，不提供静态资源。浏览器不得直连 Diagnosis、Connector、MCP、观测后端、Notification Engine 或 Provider。

Platform Administrator 在 `/admin` 创建一对一 Connector Enrollment。credential 只在创建或轮换响应中显示一次；将其写入受管 Cluster 中仅 Connector 挂载的 `aiops-connector-secret`。Cluster 只在 Connector 首次认证注册后出现，mutation 默认关闭。

离线替代分支中的旧对话保留历史、附件和已有分支，也可转交事件调查或停止原先正在生成的回答。提出新问题时，点击“在新对话中提问”打开空白对话，重新选择需要的附件后明确发送；旧消息、失败和附件不会自动带入。创建未确认时可再次点击原按钮核对，不会自动发送问题。“新建诊断会话”仍用于选择 Deployment 后显式分析。以上变更尚未部署到原运行环境。

## 旧 Diagnosis 历史核验（离线工具）

退出准备期间，Job 与 Chat checkpoint 默认保留；过期 checkpoint 不能重新开始执行。`scripts/diagnosis_history_snapshot.py` 独立读取操作者提供的静态 SQLite 一致性副本，无需启动 Diagnosis。工具不连接服务、不迁移数据、不删除历史。输入必须是已关闭、无 WAL/SHM/journal 旁文件的 rollback-format 副本；不可直接指向正在运行的数据库。

```sh
python scripts/diagnosis_history_snapshot.py summary \
  --gateway-snapshot /path/to/static/gateway.sqlite \
  --diagnosis-snapshot /path/to/static/diagnosis.sqlite

python scripts/diagnosis_history_snapshot.py export \
  --diagnosis-snapshot /path/to/static/diagnosis.sqlite \
  --request-id REQUEST_ID --artifact markdown \
  --output /path/to/new-private-export.json
```

`summary` 仅输出计数与对账缺口，退出码 0 表示此次副本检查完整、1 表示存在未知或缺口、2 表示输入或命令错误；即使为 0，`retirement` 仍为 `unverified`。`export` 支持原有 `export/diagnosis/markdown/timeline/job-checkpoint/chat-checkpoint`，不重建缺失答案、不恢复执行，输出文件使用 0600 且拒绝覆盖。

停服前仍需核验部署版本和旧调用流量、在途请求与写回、外部历史读取者、共享 PVC 的 topology owner、数据副本与回滚。副本中的零积压不能替代这些现场证据。本工具只在合成数据上验收，未操作实际 DB/PVC。

## Approval 规则

- Approval state 在 Gateway/control-plane。
- Feishu notification card 可以链接到 Console，但不能 approve/reject。
- Reject 必须带 reason。
- Terminal state 只读。
- Gateway 的 RBAC/scope/status/expiry 校验是权威。

## Evidence 规则

- 缺失的 Prometheus/Loki/Topology/K8s evidence 必须显示为 unavailable、failed、empty、skipped 或 partial。
- 不得伪造 evidence ref。
- 缺失 source 明确时，partial diagnosis 是有效结果。
- Root-cause confidence 必须反映 evidence quality。
