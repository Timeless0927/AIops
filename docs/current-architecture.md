# 当前 AIOps 架构
## 架构摘要

AIOps 当前是面向 Kubernetes 告警诊断和受控运维的 source monorepo，运行时仍是 split-service control plane 与独立 Console artifact：

- `apps/aiops_k8s_gateway` 是唯一浏览器 API 与授权入口，负责 Alertmanager ingress、Incident/Investigation、认证、RBAC、显式 Approval、Notification Request outbox、Connector Command；Chat owner、附件可见性/扫描/解析/绑定与输入回执也由所属 Gateway Module 持有。公开新建 Chat 只接受 dsh；存量 diagnosis Session 仅公开 metadata，旧执行/消息交接/写回路由已退出。Investigation dispatch 保留现用 `diagnosis_requests` 表、dsh 外键、结果与指标，不因字段名含 diagnosis 恢复旧执行 owner。
- 旧 Diagnosis 进程、专属入口和部署声明已经退役。已有数据库和部署仍需单独评估迁移路径。
- `apps/aiops_dsh_runtime/` 是独立常驻接入进程，经官方本地 stdio SDK 复用模型循环、原生 Session/事件/结果/轨迹与固定存储；Model Provider、revision、凭据解密和父 `ModelTransport` 由其父进程单一持有。Gateway 经签名 HTTPS 调用它，不在 Web handler 中启动模型引擎；旧 Diagnosis 临时 consumer、角色和专属模型路由已删除。
- `notification_service/` 是独立单副本 Notification Engine，使用自己的 `notification.db` durable accept channel-neutral Notification Request，拥有加密 Notification Destination、首条匹配 Route、受限版本化 Notification Template 与异步 Delivery；进程内 Apprise 是 Feishu、DingTalk 和 SMTP/TLS 的唯一 Provider Adapter。
- `apps/cluster_connector` 运行在集群内，通过主动长轮询领取 Gateway-owned durable Connector Command，并以本地 `connector.db` journal 执行有界 Kubernetes read 或显式批准的 Deployment restart、bounded scale 与 explicit revision rollback；默认部署 profile 是 read-only。
- `apps/mcp_prometheus`、`apps/mcp_loki`、`apps/mcp_topology` 分别提供 Prometheus、Loki 和 Topology evidence 边界。
- Gateway 的独立 `MCPRegistry` Module 管理 MCP Integration endpoint、加密 credential、只读 capability policy、allowed scope、verification、health 与 revision；状态和审计归属 `gateway.db`，通过所属 Module Interface 提供能力。
- Gateway 的 `DSHPluginRegistry` Module 管理管理员添加的 HTTPS dsh plugin index、索引快照、固定 npm/Git 版本和精确版本 allow/revoke，并提供包含准入代次的 snapshot/revalidate 接口；Gateway 不安装或执行第三方插件。本阶段按 ADR-0060 使用受信部署 profile 与事实输入，取代早期给 dsh 发短期业务 capability grant 的接线设想。
- Console 管理入口为 `/admin?section=ai&tab=dsh-plugins`，管理员可添加、停用、刷新索引并按精确 revision 审查版本；索引撤回或来源变化会要求重新审查。
- Gateway 抓取索引默认关闭代理、禁止跳转并拒绝解析到非公网地址；企业内网索引必须通过 `AIOPS_DSH_PLUGIN_SOURCE_HOSTS` 显式加入主机白名单。
- `aiops/contracts`、`aiops/domain`、`aiops/k8s` 保存共享协议、领域模型和 Kubernetes envelope。
- `runtime/` 保存后端 smoke/worker；`toolsets/` 保存当前后端仍使用的本地工具实现。
- `apps/aiops_console_web` 保存 Console Web source workspace。Console 独立构建和部署，Gateway 不捆绑或提供 Console 静态资源。

Gateway 与三个 MCP 进程使用各自的 ServiceAccount 和 `aiops-internal` audience 短期 projected token，内部 HTTP 接收端通过 TokenReview 认证并按 namespace/ServiceAccount 授权；MCP ClusterIP ingress 由 NetworkPolicy 限制。DSH Runtime 不挂 ServiceAccount token，使用独立 TLS/签名边界；浏览器 Session、Alertmanager ingress 与跨 Cluster Connector 使用各自独立的外部身份机制。

Pilot 安装由 bootstrap 生成独立 `aiops-mcp-encryption` Secret，且只挂载到 Gateway。MCP credential plaintext 只在验证或调用时短暂解密，不进入 API、Console state、审计或日志；没有 credential 的内置 MCP 调用使用 Gateway Service Identity。

## 非目标

- Gateway image 不捆绑 Console source 或 build output。
- 当前部署路径不做 Helm chart。
- 浏览器不得直连 DSH Runtime、Connector、MCP、Prometheus、Loki 或 Feishu API。
- Feishu 是 notification-only channel，不能推进 approval 状态。
- 默认 Connector RBAC 只读，策略自动执行保持 `AUTOMATION_EXECUTION_AVAILABLE=False`。

## 主流程

### dsh Chat 通用消息/附件与 Deployment 只读分析

通用消息通过既有 V1 analysis input 的 `action:message` 显式发送，附件继续使用 Gateway reserve/upload 与私有下载；上传、GET、刷新或重启不触发模型。Gateway 从真实 AuthSession 校验当前 owner/session、expiry、ready、数量/总量/类型，在接受输入时原子绑定稳定 `input_id`。无 target 的通用 Chat 不要求 Deployment/SRE，也不取得资源权限或后绑定 target；已有资源会话继续重验当前读授权。相同 key 的有效同 scope 重放返回当前 binding view，不重扫、不重派发；unknown/reserved 不自动重放。

1. Console 复用现有 Chat；新建默认 dsh，`engine` 在创建时固定，dsh Chat 走 V1 `analysis` 子资源，不能通过旧消息/重试/分支接口退回 Diagnosis。存量 diagnosis 保留原 engine/owner/创建 key 的 metadata 壳；GET与PATCH重放仅返回已有metadata字段，消息内容搜索和旧执行/回执路由已删除。一次性前向migration100仅清理整个会话均确定完成、无native link/input绑定、无未决分支或附件的旧源payload，附件删除进入现有GC；failed/sending/cancelled/unknown及缺失证明原值冻结，既有Human Input/pin/审计不改；dsh 失败无旧 loop fallback。Gateway 继续拥有 Chat owner 和业务归属，不把通知里的 Session ID 当用户身份。
2. 用户显式发起 `start`，选择一个已绑定的具名 Deployment。Gateway 校验真实登录、当前同 Team 的 SRE Role Binding/membership、有效 Team/Service/精确 Resource Binding；Platform Administrator、变更 Authority 或 namespace 可见性不隐式授予查询权限。
3. Gateway 的 `ResourceReads` 通过 registered、verified 且在线的 Connector 发出有界 `get_resource`，只提取 UID/resourceVersion、generation、副本数和脱敏 conditions。原始 stdout、spec、env 和 Secret 不交给 dsh；读取前和事实交付前复查当前权限与绑定。
4. `DshChat` 保存 Chat→原生 Session 关联和幂等提交回执；`DshRuntimeClient` 通过 HTTPS、Ed25519 签名、时间/nonce/epoch 校验送入有限 facts。私钥留在 Gateway，dsh 不取得用户 cookie、内部查询服务 token、Connector 凭据或可兑换修改权限的令牌；没有模型回调自动取数路径。
5. 接入进程复用原生执行及 `sessionQuery` 历史/调用链，经 Gateway 鉴权后返回安全展示投影，不另存平台轨迹库。历史 GET 不 prompt/resume；本轮实际移除模型配置后历史仍可读，新输入被拒绝，显式重配后恢复。仅用户明确继续才重查权限并提交。Connector 离线时新查询被拒绝且不增加模型/资源请求；历史读取仍可用。原生 history 桥内部仍全读单会话，读取前路径、regular-file/no-symlink、容量及包含锁等待的总预算门禁已实现并随 stage3 部署；分页不代表底层流式读取或生产容量保证。
6. 追加取数只能由页面显式 `confirm_query` 发起，目标固定为已绑定 Deployment，Gateway 重新授权。模型建议不是 Approval。进程中断和提交结果不明不自动重放输入；本地复验已覆盖 unknown 不复用旧答案、重启保留 interrupted、旧 epoch cursor 拒绝及显式新 key 继续。Gateway 同 key 返回持久回执，不再次派发。
7. 部署使用管理员批准的固定 profile/插件准入快照，复用原生安装与加载，保留 lockfile/digest 证据；精确批准来源与实际 artifact 对应校验已复审，非空 npm 官方安装/加载及撤销代次已本地验证，Git 来源仍只有合成用例证据。digest 不等于 artifact 签名验证。Host 插件属于受信代码，共享进程不承诺隔离恶意插件；SDK 通知不能兑换平台权限。

图片沿用 PNG/JPEG/WebP 白名单及既有解析校验，不扩 GIF；真实产品链路证据为 PNG，SDK MIME 声明不等于其余格式已实测。runtime 父侧已验证的 current model revision 决定 `image_input_supported`，默认 text-only；新图和已有历史图的纯文本继续均须通过该准入，否则 `409 image_input_unsupported` 且不派发。受控 child 仅获 marker，图片经官方 content_blocks/store 与父 proxy 传输，真实 key 不进 child；原生规范化 SHA 不强等上传 SHA，附件/模型内容不构成资源读取或执行授权。

8MiB canonical JSON/base64 入口、父实际 4MiB 累计 provider body 与旧 Deployment/Alert 64KiB 各自保留。官方 offload/omission 或父响应 barrier 未完整通过，不能仅凭 native completed 判图片成功；父 barrier 通过且精确关联的安全事实先持久化，再经签名状态回到 Gateway 回执。冷读逐 operation、逐页核对 native/input/revision/profile/原 dispatch epoch/input/start/end seq 与图片数，后轮 complete 不解锁前轮缺证/failed/unknown；原 epoch 保留，外层读签名/cursor 使用当前 epoch。已证历史读取不要求当前模型在线或支持图片；同 Chat/native 的显式新 key、新 input 仍须重验当前 owner/session/附件授权、ready immutable revision、图片能力、profile 与新 cursor，旧 cursor 失效。缺证/冲突继续 unknown，不从 Gateway complete 或 native completed 猜成功，reserved/unknown 不重放。公开 history/trace 不透出原始图片块、base64 和已知内部路径；不承诺识别任意模型文本中的所有路径。

### dsh Chat → Investigation 显式交接

`POST /api/v1/chat/sessions/{id}/handoffs` 接受严格的 `native_selection[{input_id,seq,role}]`；旧message_ids契约已删除，diagnosis源拒绝engine_mismatch。Console仅选择history.handoff允许的内容，Gateway经官方native安全投影重读正文，逐回合验证唯一用户输入、完整start/end、completed、model revision与图片父证明；后轮成功不能使旧失败或缺证内容变为可交接。

交接在写事务内重验当前会话、源owner/expiry、receipt身份、资源绑定、目标权限与活动状态，原子保存Human Input、来源与附件pin。最多20项、正文UTF-8最多32KiB；同key同请求只返回已保存回执。附件仅随所选user input保留，assistant-only不带附件；源Chat清理后blob和保留引用仍存在，本轮不增加调查页下载入口或模型vision输入。

已有活动 Investigation 只按当前权限追加人工材料，terminal 拒绝新交接；材料不转交已退役的 Diagnosis 自动派发或旧消息交接入口。新建目标为真实绑定的User-created Incident及queued首轮，持久 `start_policy=explicit`、无旧Diagnosis Request；analysis显示等待显式分析。交接、GET、刷新、reconcile和重启不派发模型或ResourceRead；只有用户明确confirm_query才读取资源并开始分析。旧alert的automatic_alert策略保持，其自动首轮不消费交接材料。显式分析冻结修正/撤回后的有效Human Input，累计正文32KiB门禁在Connector前执行，facts仍仅来自Gateway快照。结果发布前重验冻结材料，已撤回/纠正则拒绝发布；发布后同根材料变化会使判断和建议失效，历史保留且不自动重放。

### Model Provider 管理与迁移

Gateway 保留现有模型管理 API 的管理员鉴权、CSRF、fresh-auth 和审计，经 Ed25519 签名 HTTPS 调用 runtime 父进程的单一配置 owner。五表、AES-GCM、不可变 revision、verification/availability 与幂等记录已整体搬迁；Gateway migration61 仅持久输入实际 `model_revision`，旧记录为 null。插件 profile/准入与模型 revision 独立。

显式 test 返回 202，单次 worker 与 save/delete/submit 共用互斥槽；probe 使用独立会话、纯本地 `readiness_probe` 工具和 nonce，不读业务数据。忙或 uncertain 时拒绝配置切换，空闲成功激活后换 epoch；在途输入保持原 revision，下一次显式输入才用新配置。官方 `llm-pi-ai` 原生 OpenAI provider 经父 `ModelTransport` 访问精确批准目标，真实 key 不进入 child；父传输结果回调和有界等待须在精确 native 输入终态后消费，HTTP 成功不等于 native 成功，不自动重放。

部署可按 [ADR-0062](adr/0062-dsh-explicit-model-connect-proxy.md) 为单一精确 approved external HTTPS target 显式装配无认证 HTTP CONNECT 代理；默认及其他目标（含内部模型）保持直连。代理地址仅支持显式数值 IP/端口，目标 DNS/出口归部署可信代理，本地不声称校验隧道远端 peer IP。CONNECT 不带模型凭据，原域名 TLS/SNI/CA/hostname 验证通过后才发送父 Key；累计 deadline、关闭、完整 HTTP 与 F3 barrier 保持，无环境/系统代理、重试或 direct fallback。

旧 `current-ready/exact-revision/call-result` consumer、`legacy_diagnosis` 角色和专属路由已随 S5 退出。现行管理入口只经 Gateway 访问 Runtime owner，不回落旧 DB。五表离线导入工具仍用于明确获准的升级，保留原 key/AAD、历史与 archive，重复导入不覆盖；合成数据库验证不等于真实用户迁移，当前远程新安装没有搬入旧本地 DB/key。

新 Alert 首轮、Chat/附件、ChangePlan、显式新轮与 native Handoff 由 dsh 路径承接，Gateway 保留 Incident/Investigation、Evidence、Approval/Execution、Report 和输入回执。S5 前向迁移只清理符合已接受条件的旧试点执行依赖；存量 metadata、未决/unknown、Human Input、附件 pin、治理历史与 dsh 外键按各 owner 约束保留。不新增旧 Job/checkpoint 对账、导出或迁移服务，不恢复旧 worker/兼容执行路径；真实用户数据迁移与现场恢复仍须独立授权验收。

Console旧Chat页面已退出历史、附件、分支、Handoff和在途取消，仅保留metadata管理。“在新对话中提问”只显式创建空白 dsh，不复制旧消息、附件或资源范围；创建未确认时保留幂等 key，等待用户再次点击核对。新对话须用户明确发送才执行；原“新建诊断会话”仍进入独立 Deployment 选择流程。

### 新 Alert 首轮 → dsh → Investigation

以下七项保留 M1 阶段的 Deployment-status 能力与验收范围；后续 S4 完整调查和 S8a 原生告警准入已按主管摘要限定接受，不能把该阶段的固定 partial 结果当成当前全部调查能力。现场配置与模型/Connector 接入仍沿当前任务票。

1. Alertmanager仍使用 `POST /webhooks/alertmanager` 的原准入规则。只有Gateway adapter完成已配置bearer/HMAC的真实验证才构造内部证明；无配置时旧入口可接收Incident，但不能自动读资源或调用模型。HTTP body、label、dsh自报身份均不能构造 `system:alert_automation` 授权。
2. 新Alert-origin首轮在创建事务内固定不可变 `dsh_alert_v1`，旧请求默认 `legacy_v1`，同请求一个执行owner。Gateway从当前可信目录冻结有效Team/Service/具名Deployment的精确binding及revision；告警关联或自报team/namespace不能扩大范围。固定首次只读由内部主体授权，人工 `continue/confirm_query` 仍要求真实AuthSession、同Team active SRE/membership及当前binding，管理员可见性不授读权。
3. Gateway经registered/verified/online Connector获取有界Deployment status，在派发前持久冻结facts、operation、实际active model revision/profile与输入回执，单向送入官方rc2原生会话。dsh不持业务凭据，不增加平台模型循环或轨迹库；继续只复用明确冻结的旧facts及原observed_at，重新取数必须显式confirm_query。
4. `GET /api/v1/investigations/{id}/analysis` 只读核对，旧调查明确 `applicable:false`；显式输入使用其 `/inputs`。reserved/unknown/uncertain重启不重放；确定终态退出后台核对，未知记录按持久顺序有界公平轮转。runtime忙时明确拒绝，确定未启动可由有权用户显式confirm_query恢复。
5. Gateway要求本次operation/model/profile及精确原生turn终态匹配，对 `investigation.v1` 严格验证字段和本轮fact_refs；未知/跨轮ref、非法建议或深层JSON失败整份落为invalid_output。Evidence事实由Gateway冻结快照生成，模型只贡献判断/建议，不能制造事实或审批字段。
6. 通过验证后在同事务发布既有judgment、Evidence Steps、Recommended Actions、events/lifecycle和通知outbox；`result_projected`只表示最新输入已原子发布。仅采集Deployment status，因此结果固定partial、Evidence Gate incomplete；后续回合保留旧事实/事件、旧建议stale，审批/执行门禁继续生效。
7. dsh lineage的旧controls/reinvestigate和旧message_ids交接入口明确409 `dsh_operation_not_supported`，不得落回旧引擎。dsh原生选择可向活动Investigation显式交接；纯Human Input按原权限作业务注释/纠正，交接本身不派发模型，后续用户显式分析才消费有效材料。S5 已删除旧执行路径；保留的历史/unknown 不得自动回放或转交旧引擎。

### Investigation 事件与业务状态 owner

Alertmanager 经 Gateway 验证后形成 Incident/Investigation，后续调查派发与结果核对由 Gateway 的 Investigation dispatch/dsh owner 承接，旧 Delivery 与 `/diagnosis/writeback` 不再装配。Evidence Gate 仍由 Gateway 按当前范围、新鲜度与动作要求确定，模型输出不构成 Evidence 或 Approval。

Workbench 读取 Gateway 的 Evidence Steps、判断、建议与持久 event cursor；Console 通过 Investigation Events 分页及 SSE 消费进展。Human Input 的 assertion/correction/retraction 只追加用户材料，影响依赖判断时使其 stale，不授予执行权。UI2 活动消费者已限定接受，真实远程 SSE 传输/授权重检及网络 abort 因果仍未由该接受覆盖。

Gateway 记录 Alert Signal 的 firing/recovered 状态，全部 Signal 恢复后以 Recovery Observation 开始稳定窗口，再按既有规则 resolve/reopen Incident；治理与事件事实保存在 `gateway.db`。这些 owner 不依赖旧 Diagnosis DB 或 Job。

### Change Request Planning

1. 有 Incident scope 和当前 Change Authority 的用户从 Workbench 提交期望结果与背景；Gateway 拒绝明文 credential、Kubernetes YAML/JSON Patch、shell 和 kubectl 输入。Secure Input仅以本次明确提供的opaque占位符传给模型，包含占位符的规划动作仅原提交者可发起。
2. Gateway在同一写事务保存Request、Phase、用户问答、幂等键和规划回执，再冻结真实用户Session、资源/环境/证据边界、模型revision及profile。每次显式提交、补充或重试创建独立native session，携带完整有界问答；dsh只产出blocking question或draft，不授予审批和执行权。
3. dsh的声明式change_plan输入经既有签名HTTPS、模型准入及单槽进入官方原生循环。Gateway通过专用change-plan-result出口读取完整单回合、实际输入摘要和精确结果；不从Chat展示文本解析Kubernetes payload。snapshot上限128KiB、native输入160KiB、结果256KiB，超限整体拒绝，不截断或自动重问。
4. 回执接受与模型完成分开。相同幂等键返回原回执；running/unknown禁止新键绕过。重启和worker仅核对原native输入，不自动submit/resume；GET、刷新和页面重挂载只读持久投影，不发布结果或首次排validation。客户端丢失响应时可显式用原payload/key重取回执。
5. 发布事务核对当前actor/原Session、Authority、资源绑定/环境/证据、问答及精确attempt/Phase/revision，验证完整结果、controlled_restart和允许的Secure Input集合。有效问题进入needs_input，回答携带所见expected_revision_id；有效draft由原Gateway owner创建revision、使旧版本失效并启动既有Kubernetes validation。并发或迟到结果不重复发布、不覆盖新规划。
6. validation、Evidence Gate、Phase Approval、单次Execution Grant和Connector执行继续由原owner负责。规划结果不是dry-run、Approval或执行授权，敏感变更、过期批准、unknown执行与后续Phase仍按原治理门禁处理。
7. 迁移前Request固定legacy规划路由：历史和原validation/approval/execution继续可访问，新模型input/retry拒绝；重新规划需用户明确创建新Request。旧已接受key可重取历史，submission为null，不补造dsh回执。Gateway旧transport和Diagnosis专属/change-plans路由、planner随唯一消费者切换删除，S5 后其余旧 Diagnosis 执行路径亦已退出。

ChangeRequest.status继续投影active Phase；独立planning对象提供真实native execution、latest_submission、error_code、allowed_actions及poll_after_ms。Workbench和变更中心detail只按服务端动作资格显示input/retry，并按提示做GET轮询；unknown和终态停止。变更中心列表的attention/pending_count沿用原审批执行行为，模型操作资格改取allowed_actions。实现和验收范围见本阶段合同，不表示已部署到保留的运行环境。

### 可观测性

- 原有 HTTP 服务通过 `/metrics` 暴露固定 service/method/status-class 标签的 RED 指标、storage available ratio 与 SQLite error counter；不使用 Incident、User、Command、Delivery 或 Connector identity 作为 metric label。新增 DSH Runtime 的健康入口为 `/internal/v1/health`，不能据此认定其已接入原有监控部署。
- Gateway 聚合最旧 Connector heartbeat age、Investigation dispatch/Notification Request、Connector Command/Command Lease/Unknown Outcome 与当前 SSE connection；Connector 和 Notification Engine 从自己的 SQLite owner 暴露持久工作与结果指标。旧 Diagnosis Job/writeback scrape 与告警已随 P5 退出，现用调查 dispatch 指标保留。
- HTTP access log 以 JSON 输出固定 service、method、status、request ID 与 correlation ID，不记录 URL query、header credential、request body、raw evidence 或 session material。Gateway、Connector 与 Notification Engine 的内部 HTTP Adapter 传播相同的 request/correlation header。
- `ServiceMonitor` 在所在 namespace 抓取六个既有 RED 服务（Gateway、Connector、Notification Engine 与三个 MCP）；DSH Runtime 不提供 `/metrics`，不能用六服务 scrape 成功代替 Runtime 业务就绪或完整 S06。PrometheusRule 覆盖 control-plane unavailable、stalled durable work、Unknown Outcome、storage pressure 与 Notification dead-letter。V1 未部署 OpenTelemetry、Collector 或 tracing backend。

### Notification Request

1. Incident、Investigation、Recommended Action/Approval、Connector mutation execution 与 Connector presence 的领域事实在原 Gateway transaction 内写入 versioned Notification Request outbox；Request 只包含 typed event、标准 severity、versioned subject、真实 scope、受限 facts 和相对 Console path。
2. Gateway worker 使用 projected Service Identity 重试 `POST /notification-requests`，直到 Notification Engine 在自己的 `notification.db` durable accept 并返回 `202 Accepted`；Engine 不可用只保留 pending handoff，不回滚或改写业务事实。
3. Notification Engine 只允许 Gateway ServiceAccount 入站，不挂载或读取 `gateway.db`，也不导入 Incident、Approval、Execution Grant 或 Connector Command owner。
4. Engine acceptance 与 provider delivery 解耦。Engine 按 priority 选择第一条 enabled exact-match Route，支持按 event、severity、Environment、Team 和 Service fan-out 或 suppress；不可修改的最终 default route 保证每个 Request 都有明确结果。
5. Platform Administrator 通过 Gateway 的 `/api/v1/admin/notification-*` 管理和测试 Destination、Route 与 simulation。Gateway 执行 Session、CSRF、fresh-auth 和 masked audit，浏览器不访问 Engine 或 Provider credential。
6. Feishu webhook token、DingTalk webhook/signing secret 与 SMTP password 以 AES-GCM ciphertext 保存在 `notification.db`；Apprise 只负责三种 transport，Route、durable state 和审计仍由 Engine/Gateway 拥有。
7. 每个 event/provider 组合有内置 Template。custom Template 只能复制内置版本并修改白名单 presentation field/variable；preview 或 compatible test delivery 成功后才可启用。SMTP body 同时生成转义后的 HTML 和 plain-text。
8. Route 未选择 custom Template 时按 event/provider 使用内置版本；选择 custom Template 时必须匹配 exact event 和全部 Destination provider。Request acceptance 在创建 Delivery 时冻结 template ID、version 和 rendered presentation，后续 edit 不改变历史或 retry。
9. Delivery worker 以到期 lease 领取工作；进程退出后未完成 lease 到期可由新 worker 恢复。network、timeout、`429`、`5xx` 和 Apprise transport failure 使用有界指数退避，`Retry-After` 在上限内优先；non-retryable failure 或重试耗尽进入 dead-letter。
10. Notification administrator 可在修复 Destination 后显式 redeliver dead-letter；原 attempt history 保留。Delivery 语义是 at least once：Provider 已接受但 response 丢失时，transport message 可能少量重复。
11. `/metrics` 只用固定 status/outcome 标签暴露 retry/dead-letter 状态，PrometheusRule 对持续 dead-letter 告警；request acceptance 与 delivery attempt 日志使用 JSON request/correlation 字段且不记录 request body、credential 或 rendered content。

Notification Engine 挂载独立 `aiops-notification-data` PVC，只拥有 `notification.db`。数据库加密 key 由独立 `aiops-notification-encryption` Secret 只读挂载到固定文件，不进入 environment、PVC 或 API。

### 数据保留

Gateway 的 Incident、Investigation、Evidence reference、Approval、Connector Command、审计与已发布 Incident Report 等治理历史不自动删除，Prometheus sample 与 Loki log 继续由观测后端保留。S5 已删除旧 Job/artifact/checkpoint 执行及导出工具，不为旧试点数据新增对账服务；既有未决/unknown、Human Input、附件 pin 与治理事实按前向迁移约束保留。

Connector 只删除超过 30 天的 acknowledged terminal journal。Notification Engine 删除超过 90 天且全部普通 Delivery 已 sent 或 suppressed 的 Request、Delivery、attempt 与冻结 presentation；每个 Destination revision 的最新 test Delivery 作为 verification record 保留，更早的 terminal test（sent 或 dead-letter）按同一 90 天规则删除。这两个 owner 启动时执行 cleanup，之后每小时执行一次，每次最多处理 1000 个 owner record，并通过同一 eligibility predicate 的 backlog metric 观察；未决业务记录、unfinished Delivery、普通 dead-letter、最新 verification test 与 Unknown Outcome 不自动删除。Unknown Outcome 的产品记录保留，但过期技术 lease 会删除，exact late result 仍可按 Command 上冻结的 lease identity reconciliation。

Gateway、Notification Engine、每个 Connector 与 DSH Runtime 各有独立持久化 owner/PVC，分别管理业务库、通知库、Connector journal 及 native/provider 数据；Topology MCP 独占自己的库/卷。保持单 active writer，不因 S5 声明删除就删除实际旧卷。产品未因此提供自动备份恢复保证，PVC 丢失和恢复仍需运维方案与独立验收。

DSH Runtime 使用独立固定目录保存原生会话，另由 Model Provider Module 管理专属配置 DB/ledger；同一 DB 的 `ImageDeliveryReceipts` Module 只持久图片投递安全事实，不存答案/轨迹/附件内容，不新增 history 或调度 store。reserve 事务先于 dispatch，可信 complete 事务先于对外展示；中断或耐久失败保留不确定，不自动重放。Gateway 只保存业务关联、输入 revision 和回执（含图片 delivery outcome），不复制原始事件/checkpoint。旧 text 行的 delivery NULL 不改变原行为；具备精确耐久父证明的图片冷读可恢复，旧缺证图片仍 unknown/无普通答案，Gateway complete ledger 不能补造父证明。Chat 删除或过期后 Gateway 拒绝访问关联历史，不物理删除原生文件；原生数据与安全凭证默认保留，不沿用旧 Diagnosis Job 清理规则，也不采用每用户 PVC。stage3 升级已验证存量原生文件完整保留、无自动执行；容量/卷余量门禁不等于严格磁盘配额、备份或生产容量保证。

### Connector Command

1. Gateway 在 `gateway.db` 中先持久化 typed `get_resource` 或受 Execution Grant 约束的 `restart_deployment`、`scale_deployment`、`rollback_deployment` Connector Command；Connector 通过带 Enrollment credential 的 HTTPS 长轮询，只能领取自身 identity 与 Cluster 的命令。
2. Gateway 在同一事务中授予短期 Command Lease。Connector 先把命令写入本地 `connector.db`，再报告 start；只有收到 acknowledgement 后才把 typed parameters 转为受 allowlist 约束的 kubectl argv 并执行。
3. Connector 在本地持久化 terminal result 后再上报。相同结果可幂等重放，冲突结果被拒绝并审计，过期 lease 的 late result 只用于 reconciliation。
4. 未 start 的过期 lease 可重新领取；已 start 的 read 最多尝试三次，已 start 的 mutation 不会自动重领，缺少可信 terminal result 时由 Gateway 标记 Unknown Outcome。Connector 重启时先重发未确认 terminal result，再继续轮询。
5. Gateway 不向 Connector 发起入站连接；Connector 独立校验 Cluster、namespace、action、Deployment、typed parameters、Execution Grant expiry 与 frozen action hash。scale 执行 Gateway 装配配置的 `AIOPS_SCALE_MIN_REPLICAS`/`AIOPS_SCALE_MAX_REPLICAS` bounds，且 Connector 保留 0..20 硬上限；rollback 必须使用 evidence 中已存在的 explicit revision；所有 mutation 固定执行 preflight、scope lock、一次 mutation 和 post-check，不接受 shell 或自由 argv。
6. Conditional Rollback Plan 必须随 Approval 冻结，只有批准的 post-check failure 与 target assumptions 同时成立才执行 exact inverse；missing、changed、unsafe 或 failed plan 停在 `rollback_required`。未终结 mutation 会阻止 Incident resolution。

Connector 使用独立 `aiops-connector-data` PVC 保存 `connector.db`。Console 的 Cluster 管理视图只投影真实 heartbeat、pending read command 数量和最后 command 结果。

### Approval

1. dsh 只产出建议，Gateway 验证并发布 Recommended Action；Gateway canonicalize 并冻结 target、typed parameters、Evidence Steps、safeguards、Rollback Plan 与 action hash。
2. Platform Administrator 通过 fresh-auth gate 创建同时覆盖 Environment 与真实资源的 Approval Authority，本身不获得隐式审批权。
3. Workbench 只向当前 Authority 覆盖目标的 User 展示 `批准并执行`。Human Input、模型输出和通知都不能进入该命令。
4. Gateway 在一个 transaction 内重新验证 Authority、Resource Binding revision、Cluster mutation policy、Evidence Gate、action hash、target、expiry 与 Connector heartbeat。
5. 验证成功后原子持久化 Approval、短期单次 Execution Grant 和唯一 Connector Command；任何前置失败都不留下这三类部分记录。Workbench 投影 Connector Command 的执行状态、Unknown Outcome 与 rollback result。

未版本化 Approval API 已退役；V1 Incident/Recommended Action 是唯一产品执行路径。

### Incident Report

1. Gateway 只在 Incident 已 resolved 且全部 Investigation terminal 后，于首次授权读取时在 `gateway.db` 创建当前 resolution cycle 的 Report draft。
2. draft 按 source Incident revision 唯一，冻结全部 included Investigation IDs、recorded facts、judgment/Recommended Action/Approval/execution history 与 evidence references；不包含模型 reasoning trace、run/session identity、raw execution output 或 HTML。
3. User 只能修改 impact、root-cause explanation、resolution summary 与 follow-up narrative。显式 publish 把 exact draft 保存为不可更新、不可删除的 immutable version。
4. Incident reopen 后旧 publication 保持不变；再次 resolved 且所有 Investigation terminal 后，新的 source revision 创建下一份 draft。

Console 的 `/incidents/:incidentId/report` 使用 Gateway OpenAPI generated types 和 TanStack Query，分别呈现 editable narrative、immutable facts 与 published version history。

## 当前风险

| 风险 | 说明 |
| --- | --- |
| 发布边界 | 安装前须验证用户数据迁移、恢复升级、容量、网络策略及审批执行。 |
| 图片与冷读 | 图片投递须有逐输入的持久凭证。图片发送、拒绝及刷新仍待页面验收。 |
| Topology runtime/data availability | Topology evidence 可能是 skipped 或 partial。 |
| K8s selector precision | 依赖当前 label convention，例如 `app.kubernetes.io/name`。 |
| Root-cause precision | 仍需要更强的 evidence-to-cause classification。 |
| Mutation execution | 只在显式 opt-in RBAC 和 Gateway approval/execution guardrail 下验证。 |
