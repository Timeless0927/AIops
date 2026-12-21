# R4 独立 Demo：一次 readiness 故障与正式人工修复

状态：**仅本地准备，未安装、未注入、未提交业务输入或执行修复。** 应准备这个 Demo，便于下一次具名授权后真实触发；它不继承旧调查的 manual/draft，也不证明 R4 的 unknown 停止或失败关联处置已完成。

## 实际路径与最小选择

| 路径 | 用途 |
| --- | --- |
| `verification_service/`、`verification/base/` | 只读复用现有完整小应用及部署模式，不复制应用代码 |
| `verification/run/job.yaml` | 仅作参考；原 Job/客户端会重试，本 Demo **不运行**此路径 |
| `deploy/r4-demo/namespace.yaml`、`install.yaml` | 独立 namespace、Quota、无 token SA、Deployment、ClusterIP、三条 NetworkPolicy；共 8 对象，Namespace 分步创建 |
| `deploy/r4-demo/inject-once.yaml` | 同镜像单次故障 Job；替换默认 trigger 入口，POST 最多一次 |
| `deploy/r4-demo/check_offline.py` | 仅解析本地声明/校验注入器传输边界，不调用产品、服务或集群 |

候选目标为 `<实际 Cluster> / aiops-r4-demo / apps/v1 Deployment verification-api`。没有采用 `r4-demo-web`，因为原应用、日志和指标已经使用 `verification-api`，保留名称能减少改动。namespace 必须全新、无用户数据，不声明或使用 PVC/Secret/hostPath/hostNetwork，无 Ingress/NodePort/LoadBalancer；应用不访问外部依赖、不挂载 Kubernetes credential。旧版 Kubernetes 可能为 ServiceAccount 自动生成 token Secret，本文不读取它，也不把无 token 挂载宣称成集群内无自动 Secret。

复用现有固定镜像 `registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-verification@sha256:8807dae0c68c91fd1d37f2b80fb550e5bf287cc186b94940032f2b99a21bfdb0`。本轮未 pull/build/运行镜像；现场须确认批准的节点可取得该 digest、CPU 架构兼容且实际 imageID 相符。不可改成 latest 或现场偷偷换镜像。

故障只锁住进程内 readiness：`/readyz` 200→503、`/livez` 保持 200，Pod 不 Ready，available replicas 从 1 降到 0；不会 CrashLoop 或持续增加重启。stdout 发出 `verification_fault_activated`，`/metrics` 的 `aiops_verification_fault_active` 从 0→1。无业务数据、磁盘故障或负载冲击。进程意外重建也会清除锁，因此必须核原故障 Pod 身份/重启；自愈不能冒作平台修复。

修复选择**现有人工 Phase 的受控重启**，不是关闭中的策略 `k8s.deployment_restart@1` 自动执行，也不是自由 kubectl。依据 ADR-0053、`aiops/contracts/change_planning.py::validate_controlled_restart_plan`、`aiops/contracts/kubernetes_change.py` 及正式 Phase HTTP contract，模型可提出单项 annotation patch，Gateway/Connector 负责现场前置条件、dry-run、Approval、Grant 和执行。Demo 不要求开启 automation/evaluator。

## 现场放行前填齐的事实与授权

全部值由后继授权窗口取得，本文不填 UID/resourceVersion/hash/ID 占位假值。

| Owner / 范围 | 必须取得的 fresh 事实与明确授权 |
| --- | --- |
| 用户 / Cluster | 实际 context、Cluster/Connector 身份、namespace 新建无冲突、用途与风险、窗口负责人；实际 Environment 沿 owner 事实 |
| Platform Operator / 安装 | 准许只创建本 Demo 8 对象、一次注入 Job及最终具名清理；CNI/镜像/余量满足；不授权改产品 workload 或其它 namespace |
| Catalog 管理者 | 正式 discovery→新 Deployment Target→真实 Team/Service/Resource Binding；保留 target/binding ID、revision、完整 identity、采集时间；不复用 Console target |
| Connector owner | 当前 namespace_scope 原记录仅 `aiops-system`，须另批保留原范围并加入 `aiops-r4-demo`；实际 discovery/read/validate/execute 能力、在线/锁/journal/unknown；新增范围不等于新 Cluster |
| 权限 owner | 精确 Demo Deployment 的 get/patch（含 dry-run）、必要 discovery 与 Pod/ReplicaSet/events 只读；实际客户端/RBAC不足即停，不静默绑定广权限 ClusterRole。若需采用 ADR-0053 的 `aiops-change-executor`，其 cluster-wide 权限须单独明示批准，不能称为 namespace 隔离权限 |
| 平台管理员 / 观测 | 新 Demo 的 metrics/logs Integration scope、source profile/verification/revision、受信后端/ownership、实际采集覆盖；详下节 |
| 调查 User | 当前同 Team membership/SRE/资源读取与 manage_investigation 权限；新 Incident/新 Investigation/新 key，正式输入预算 |
| 真实 approver | 覆盖真实 Environment 与该对象的当前 Approval Authority、具名 user ID/authority ID；管理员身份不代替 Authority；fresh-auth/CSRF，审批和 start 分开 |
| mutation 开关 owner | 明确是否允许临时启用实际 Cluster 的 mutation_enabled，以及谁、何时恢复原值；这是 Cluster 范围开关，不能称 Demo 专属。automation 仍 False；无可用 scope/Authority/锁事实则不启用、不派发 |

若实际使用 `remote-node-110`，旧记录的 Environment 是 `prod`，namespace 隔离不把 Cluster 变成 test。本 Demo **不更改该分类**；必须按 fresh 的真实 Environment 取得授权，或由用户选另一真实非生产 Cluster。清理也不变更 Environment。

## 观测接入差额：安装并不代表可调查

既有票据中的两项 Integration（metrics `mcp-63e562a48fac45c68e10323d50262888`、logs `mcp-dc5ac73636234e5f93aa6b4c4eddb0c9`）scope 仅 `remote-node-110 / aiops-system / Deployment aiops-console`。它们及旧 Catalog binding 都不能直接覆盖新 Demo。本轮未 fresh GET，不能承诺现在的 revision/health/scope。

后继须通过正式 owner/API 给 Demo 取得精确 scope。采用独立 Integration 还是对现有 Integration 新 revision 扩 scope，应先核单后端唯一绑定约束、受信 source profile 与 verification；不复制旧 verification，不猜绑定、不直接 SQL，不在本片生成配置或修改旧绑定。需变更 Gateway/MCP 受信材料或重启时，应另列具名对象和维护预算，未完成前不得注入故障。

仓库 `deploy/k8s/observability/prometheus.yaml` 的 annotated-pods 可发现带 annotation 的 Pod，KSM 声明采集 deployments/replicasets/pods；Alloy 按节点采集 Pod stdout，并带 namespace/pod/container labels。这只是声明事实，必须确认实际采集/网络/RBAC/retention、标签和当前 source profile 包含新 namespace。manifest 只允许 `aiops-system` 中具名 `aiops-prometheus` 抓取 9090；实际采集身份不同就停，由 owner 另审网络差额。

正式 `query_metrics@1` 支持固定枚举，选 `deployment_available_replicas` 或 `pod_ready`；`aiops_verification_fault_active` 只能作受授权的运维辅助，不是这个工具支持的自定义 metric 参数。日志改用 **`query_logs@2` 候选**：用户给定现场状态为@1 disabled、@2 enabled，本修订未远程复核，不重新开启@1。候选参数为 container=`verification-api`、contains=`["verification_fault_activated"]`、errors_only=`false`、limit=`10`，避免把无 error 关键字的事件滤掉；仍须取得@2完整fresh registration/schema、capability/source、verification/revision和Demo scope并冻结实际grant，不能把共享DTO相容称为真实@2已核合。两者都需要真实 Deployment UID/created_at 锚点和 Prometheus owner 链，不能用 app label 代替。

先完成新目标正常基线的正式读授权与观测验证，保留原始 fact refs/采集时间和窗口。源采样不足就停在基线，不生成“应该能查”的 Evidence。新 Deployment 的长窗口可能超出创建时间/ownership 覆盖；按实际允许窗口等待足够采样，缺证不改 guard。原 PrometheusRule 只匹配 `aiops-verification`，本片未新增 alert/route，因此使用正式 User-created Incident/Handoff，不承诺自动告警开调查。

## 有界操作顺序（以下命令本轮均未执行）

执行者先填实际 `R4_CONTEXT`，逐步运行；本文件没有一键 driver、自动状态机或自动恢复。所有 GET/logs 也须在相应读取授权内。不运行目录级 `apply -f deploy/r4-demo/`，避免把安装与注入合并。后继操作单不带强杀、kill-after或自动恢复；预算到限/结果不清即停并留unknown，不用强杀换取收束。已经封存的只读preflight命令含timeout kill-after且未实际触发，是历史实绩，保持原字节，不复制成后继操作单。

1. **正常基线与登记。** 用户授权安装后先检查 namespace 不存在，API 不是 NotFound 以外的错误；存在即停，不收编或覆盖旧资源。单独创建 Namespace 后，其余对象先 server-side dry-run 再 create；namespace 已创建时后续失败也不自动清理或重放。

   ```sh
   kubectl --context "$R4_CONTEXT" get namespace aiops-r4-demo
   # 确认只有 NotFound 后才执行；任一非零/不确定就停，绝不整段盲跑。
   kubectl --context "$R4_CONTEXT" create --dry-run=server -f deploy/r4-demo/namespace.yaml
   kubectl --context "$R4_CONTEXT" create -f deploy/r4-demo/namespace.yaml
   kubectl --context "$R4_CONTEXT" create --dry-run=server -f deploy/r4-demo/install.yaml
   kubectl --context "$R4_CONTEXT" create -f deploy/r4-demo/install.yaml
   kubectl --context "$R4_CONTEXT" -n aiops-r4-demo rollout status deployment/verification-api --timeout=120s
   kubectl --context "$R4_CONTEXT" -n aiops-r4-demo get deployment/verification-api -o json
   kubectl --context "$R4_CONTEXT" -n aiops-r4-demo get pods -l app.kubernetes.io/name=verification-api -o json
   ```

   保留 Namespace/Deployment/Service UID、RV、generation、实际 imageID、原 Pod UID/restartCount、Ready/available=1；完成前述 Catalog、scope、读授权与正式观测基线。禁止在故障后 reapply install.yaml，以免清除平台 annotation 或制造额外 rollout。

2. **一次运维故障注入。** 明确批准该 Job 的 create、最多一个 `/trigger` POST，不是平台 mutation 权限。Service 先存在，Job 用 kubelet 的 Service IP env，既不读 API/Secret也不访问 DNS/外网；先检查 live/ready/metric，再单 POST、检查 503/metric1。`backoffLimit=0`、`restartPolicy=Never`；不使用原 `verification/run` 的重试客户端。

   ```sh
   kubectl --context "$R4_CONTEXT" create --dry-run=server -f deploy/r4-demo/inject-once.yaml
   kubectl --context "$R4_CONTEXT" create -f deploy/r4-demo/inject-once.yaml
   kubectl --context "$R4_CONTEXT" -n aiops-r4-demo wait --for=condition=complete job/r4-demo-inject --timeout=70s
   kubectl --context "$R4_CONTEXT" -n aiops-r4-demo get job/r4-demo-inject -o json
   kubectl --context "$R4_CONTEXT" -n aiops-r4-demo logs job/r4-demo-inject --timestamps --tail=20 --limit-bytes=8192
   kubectl --context "$R4_CONTEXT" -n aiops-r4-demo get deployment/verification-api -o json
   kubectl --context "$R4_CONTEXT" -n aiops-r4-demo get pods -l app.kubernetes.io/name=verification-api -o json
   ```

   run ID 取真实 Job `.metadata.uid`，与 controller label/Job 日志及服务事件相符；不是预填 UUID。最多 90 秒有界等待故障采样，Pod 同 UID/restartCount、Ready=false、available=0、live仍正常、日志/指标均可核才前进。Job 失败、回执丢失或状态不清：**停、不删建 Job、不补 POST**。这不等于平台 Connector 的 Unknown Outcome；两者分别留存事实。Job 配置 parallelism/completions=1，但 Kubernetes Job 不承诺 exactly-once；必须核实际仅一个注入 Pod/一次进程尝试，发现替代/重复 Pod立即停。服务的同 run ID latch 不会重复激活故障，仍不能把 replayed 当本次正常成功。

3. **正式调查。** 在新目标创建新的 User-created Incident/Handoff 与首轮 Investigation，提交一次新 input；不复用旧 Incident、旧轮/input/Report。先成功 K8s 身份锚点，再 metrics，等待结束后 logs。建议正常结论能指出 readiness latch、无 CrashLoop、受控重启可恢复；实际没有成功事实就如实失败。模型指令不是硬次数限制，按下节的真实工具授权预算审阅。

4. **模型规划与 dry-run。** 从新 Incident 提交一次自然语言 Change Request：恢复 `aiops-r4-demo/verification-api`，仅允许将 pod-template `aiops.dev/verification-run-id` 写为本次真实 Job UID，保持其它配置/replicas/image不变。模型产生 plan，用户不能通过提交本文 JSON/YAML充作模型输出。审查只接受一项 patch，其 draft 预期形状为：

   ```json
   {
     "target": {"api_version": "apps/v1", "kind": "Deployment", "namespace": "aiops-r4-demo", "name": "verification-api"},
     "operation": "patch",
     "payload": [{"op": "add", "path": "/spec/template/metadata/annotations/aiops.dev~1verification-run-id", "value": "<本次真实Job UID>"}],
     "post_checks": [
       {"type": "json_pointer", "path": "/spec/template/metadata/annotations/aiops.dev~1verification-run-id", "operator": "eq", "value": "<本次真实Job UID>"},
       {"type": "workload_rollout"}
     ],
     "rollback": {"status": "unavailable", "concrete_loss": "旧进程内的故障锁与原Pod身份不能恢复；删除annotation会再次rollout；无用户数据损失。"}
   }
   ```

   此片段仅是审阅标准，**不是可发送的冻结 Change 或批准请求**。Connector 必须现场冻结 UID/RV 和相关旧值、执行 API Server dry-run。canonical change/hash、diff/dry_run_hash、valid_until、target_confirmation 全部取正式 owner 结果。即使 draft 合法也不构成授权；目标/值/变更数/diff不符、过期或 stale 即停，不自动 rebase/replan。

5. **精确 Authority→fresh-auth→Approval→start→Grant→Connector。** 当前 approver 核真实 Environment/对象 Authority。在正式 phase review 逐项确认后批准 `stop_only`：重启无可用逆动作，这项风险须另获明确接受，不能选 rollback_completed。`approve` 和 `start` 是两个 HTTP 操作，不称同一原子提交；start 必须由原 approver 在当前 fresh-auth/有效期内发一次，新的单次 Grant 由 Gateway owner 产生和消费，不能手造或向 Connector 直发。真实 Connector 使用 journal/start ack/锁/Adapter/typed result 回传。

   | 正式 API（均经 Gateway） | 本次用途 |
   | --- | --- |
   | `POST /api/v1/incidents/{id}/change-requests` | 自然语言 desired_outcome/context/idempotency_key；当前 contract 不收 manifest/自由命令 |
   | `GET /api/v1/change-requests/{id}` | 新 plan/validation，不触发重试 |
   | `GET /api/v1/change-requests/{id}/phase-approval` | fresh review/真实 revision/changes/hash/target confirmations/expiry |
   | `POST .../phase-approval/approve` | revision_id、顺序匹配的 dry_run_hashes/target_confirmations、rollback_policy、reason、独立 idempotency_key；session/CSRF/fresh-auth |
   | `POST .../phase-execution/start` | phase_id、reason、独立 idempotency_key、execution_timeout_seconds=300；原 approver/session/CSRF/fresh-auth |
   | `GET .../phase-execution` | 记录 execution/step/grant/command/结果/post-check，不用刷新重发 POST |

6. **恢复验证。** 必须先有正式 owner 的 succeeded/typed post-check/Command 真实终态及精确关联；再检查 annotation=Job UID、Deployment UID保持、generation已观察、updated/ready/available=1、旧故障 Pod退场、新 Pod UID/image/restart正常。正式 metrics 观察 available恢复、logs观察 `verification_fault_recovered` 同 run ID；辅助 gauge=0。观察至少两个实际 scrape 间隔，保留时间窗口及事实引用。只有观察到恢复、没有可信终态时，只能报 observed effect/结果未证；不能据此关闭 unknown、resolve manual gate 或宣称确认成功。新调查的结案/Report另按真实授权，不修改旧 manual/draft。

## 请求批准的预算与失败停点

- 安装 8 个对象各一次 create、一次 Job create；正常一副本，滚动最多两应用 Pod 加一注入 Pod。每容器 requests=50m/64Mi、limits=200m/128Mi；峰值150m/192Mi requests、600m/384Mi limits，Quota pods3/Deployment1/Job1/PVC0。运维注入只授权一个 Pod/一次进程尝试，该进程最多6个HTTP请求（其中POST1），socket timeout=3秒、响应≤1024字节，Job总上限60秒（socket timeout不等于单请求墙钟上限）；无持续压测/后台driver。平台与采集存储的少量日志/时序不等于本 Demo PVC，按平台原保留策略处理。
- 业务提交预算候选：新调查 input1、Change Request规划1、approve1、start1、真实修复 mutation1；不申请 retry/追加input/第二次修复。读取每阶段最多6次状态快照、间隔≥5秒，总窗口≤30分钟；到限停。已列命令属于其中读取预算。工具容量候选沿源码默认：**每grant24次/900秒、每grant并发2、全局并发4**；通用grant结果默认96KiB，含观测工具时默认160KiB，显式较小generic限额仍取min。与此独立的session累计fetched字节预算为可信ready revision的 `context_window_tokens * 7 // 4`，跨grant累计；65536 tokens→114688B=112KiB**仅为候选示例**，可能先于160KiB grant耗尽，不是token计量保证。当前actual grant/实际window/manifest未核：须冻结实际次数/期限/并发/字节、是否会签新grant，以及enabled/read/匹配资源/source的自动选择工具全集；24次不是整个30分钟窗口硬总额。“K8s→metrics→logs各一次”仍只是指令和观察期望，**不是3次硬quota或三工具allowlist**。这些与运维HTTP、安装/dry-run、状态读取及内部控制面调用分开计数；未核真实授权预算不进入业务窗。
- 任一基线失败、观测scope缺失、身份漂移、意外Pod重启、预算到限、权限不足或模型失败即停；不换 key重发、不额外规划。dry-run被拒/stale/过期不执行；Grant过期/派发失败不新建启动。执行 unknown、failed、post_check_failed 或结果未证时保留全部事实，停止后续 mutation和清理，不取消/断网故意制造unknown。
- Phase cancel不证明已派发执行停止；不得用自造receipt/SQL/seed、ResourceReads的观察Command冒充原mutation回执。这个正常修复Demo不补齐 R4 的独立停止证明或 failed-execution显式关联能力。

## 清理材料（仍须具名授权，未运行）

先由 owner 核清 execution/grant/command 全部可信终态，无在途/unknown/锁；保存本次目标/Namespace/Job UID、实际镜像、各阶段时间、facts、冻结 diff/hash、批准/执行/结果及临时权限前后值。若不清楚则保留 Demo、不自动删除。

只清理本次创建且UID吻合的对象：先删除 `r4-demo-inject` Job（含其Pod），再删除 `verification-api` Deployment/Service、Demo SA/三NP/Quota，最后确认只剩 Namespace 自动生成对象、无异物后，删除本次 `aiops-r4-demo` Namespace。用 fresh UID/RV delete preconditions；每对象一次，失败停，不以整 namespace 删除掩盖残留或异物。禁止删除 `aiops-system`、原 verification namespace、原Console或产品历史。这里不提供无 precondition 的一键 delete。

Catalog target/binding按正式 owner生命周期退役；仅撤销本轮新增临时 membership/SRE/Authority、Demo scope/verification/material差额，并由对应 owner核合原值。mutation_enabled 只由其 owner在确认无别的获批执行后恢复冻结的原值，不能盲设false影响并行工作。原 Integration/Profile/其它用户授权不可顺带撤销；产品审计、Incident、Approval、执行历史与原manual/draft保留。最后记录自有session logout、ownjobs0/pending0，交主管审查及唯一Git存档。
