---
status: accepted
date: 2026-10-30
---

# ADR-0063：dsh 工具经 Gateway 代理与分级自动处理

状态：2026-10-30 用户接受，已按独立审查修订。按实施切片逐步切换，未切换部分仍按原 contract 运行；下述方案尚未实现或部署。2026-10-30 修订：capability 绑定单位由单轮 operation 改为工具会话（用户决定）。

## 背景

[ADR-0060](0060-dsh-readonly-chat-integration.md) 采用 Gateway 预取具名 Deployment 状态、单向交给 dsh 的方式完成最小闭环。当前新 Chat、Handoff、Change Plan 及新 Investigation 已逐步采用 dsh，但多源取证仍未追平旧 Diagnosis；`RuntimeService` 的业务输入与模型管理还共享全局单槽。

目标是由 dsh 原生模型循环和受信自研插件接手旧 Diagnosis，通过 Gateway 动态获取 K8s、Prometheus、Loki、Topology 事实，并按风险执行自动处理。Gateway 继续拥有真实主体授权、资源边界、Evidence Gate、审批、执行与审计；模型输出、Human Input、插件安装和原生通知均不构成授权。实施切片见 方案，当前实现与部署事实仍以[架构文档](../current-architecture.md)为准。

## 决策

### 调用链与进程边界

采用 **DSH Runtime 父进程回调 Gateway 的签名 HTTPS**，沿用现有签名请求的规范化、时效、nonce、epoch 和服务端证书验证规则，增加独立的反方向 Service Identity 与窄工具入口。不建立长连接反向隧道，也不让插件持有原 Gateway 签名私钥。

```mermaid
sequenceDiagram
    participant G as Gateway
    participant R as DSH Runtime 父进程
    participant D as dsh 与受信插件
    participant C as Connector
    participant M as MCP
    G->>R: 签名输入，绑定工具会话与 grant
    R->>D: 原生回合与本地工具适配
    D->>R: 结构化工具请求
    R->>G: 签名 HTTPS 工具调用
    G->>C: 持久化 Command，供 Connector 领取
    C-->>G: 有界读取结果
    G->>M: 按工具登记调用 exact Integration revision
    M-->>G: observation
    G-->>R: 脱敏结果或可查询回执
    R-->>D: 原生工具结果
```

图中 Connector 与 MCP 是只读工具的两种分派目标。K8s 读取复用 `ResourceReads`、`ConnectorCommands`；观测读取复用 `MCPRegistry.authorized_snapshot/invoke`。endpoint、credential 与 integration revision 由 Gateway 选择，插件不能指定 URL 或直连后端。本 ADR 的 Tool Access 只开放只读工具；变更由 Investigation 的推荐动作投影进入下述审批/执行链，不另建插件变更入口。Connector 仍主动领取 Gateway Command，Gateway 不直连集群。

回调父进程持有专用 transport 私钥，Gateway 只信任登记的验证公钥及工具入口角色；该身份本身没有 User、管理员或 Connector 权限。父进程只连接部署指定的 Gateway HTTPS 目标，禁止跳转和任意 URL 转发；每个调用还必须有下述 capability。签名覆盖原始 method、path/query、时间、nonce、runtime epoch 与完整 body 摘要；服务身份、受众/方向和工具会话/grant 绑定一并验证。

capability 仅保存在父进程受控上下文，不能进入 prompt、工具参数、原生历史或插件配置。插件使用本地适配入口，授权上下文以**工具会话**为单位，由父进程可信状态选择（单槽期间为当前持槽会话），不能按 SDK 通知、自报 Session ID 或模型参数选择；自报 Session ID 只能使请求被拒。management/probe 不取得业务 capability。S8a 并发前必须重做该选择规则，见待决问题 1。

工具入口使用有界请求、deadline、调用/数据预算和全局同时等待数上限，满载明确拒绝。callback 不等待原生回合所持的输入槽；等待 Connector/MCP 或网络响应时不得持有 SQLite transaction，避免线程耗尽和写锁阻塞。持久 Command 超出同步等待预算后返回原回执；查询回执与 GET/history 不执行工作，不增加平台自研模型循环或 Job/checkpoint 系统。

### capability：Gateway 签发，逐次重验

由拟建 Gateway **Tool Access Module** 拥有只读工具登记、短期 capability 与授权审计，状态存入 `gateway.db`。capability 使用随机不透明句柄，Gateway 保存校验摘要和绑定记录，支持在线撤销。它只允许向 Gateway 请求登记的只读能力，不能兑换 Connector/MCP 权限或 Execution Grant；持久 Command 的回执与幂等归 Command owner，不重复建立工具执行账本。

| 绑定 | 内容与权威来源 |
| --- | --- |
| 发起主体 | 真实 User ID 与 AuthSession 引用，或已认证告警接入产生的内部主体及来源证明引用；由 Gateway 构造，不能传入自报 actor |
| 资源范围 | Team、Service、Environment、Cluster、namespace、Deployment Target/具体对象及可确定的 UID；冻结有效 Resource Binding 与 revision，不把 namespace 可见性当全读权限 |
| 能力范围 | 允许的工具登记 revision 集合；工具版本、参数/预算、受信 profile 与 MCP Integration revision 由不可变登记及工具会话上下文间接固定，capability 不重复保存 |
| 执行归属 | 工具会话：Chat 或 Incident/Investigation、native Session、创建时固定的主体与资源范围；每次显式提交签发的 grant 另绑定 runtime Service Identity/实例 epoch 和可验证 profile digest。同一会话内可跨回合使用，不可跨会话、主体或执行实例使用 |
| 生命周期 | 签发/生效/到期时间、撤销状态与原因；续期重新授权，不因模型继续运行自动延长 |

用户为明确范围发起只读会话后，该工具会话内的登记只读工具可自动取数，无需每次页面确认。继续或扩围必须重新授权；未选择资源的通用 Chat 没有业务读取 capability，Chat 始终不能执行变更。告警内部主体只在接入已认证、当前资源绑定成立且自动调查准入允许时取得只读范围，上限为该 Incident 冻结的 Deployment Target 及经 Gateway 验证的直接关联对象，不扩到整个 Team。它不伪造 AuthSession，也不因告警被接受而获得写权限。

每次调用先验 transport，再重验 capability 的期限/撤销、业务归属、主体当前有效性、User membership/Role Binding 或告警自动调查准入、当前资源/绑定、工具登记及其 profile 准入、MCP revision/verification/health 和预算。参数与结果都验证 scope；I/O 前和交付数据前重验，撤权后不交付迟到结果。插件自报身份不参与授权。

Chat 删除或过期、Investigation 终止、撤权、资源绑定漂移、profile 所含插件准入撤销、Integration 变更、runtime epoch 变化均使旧 capability 失效。Gateway 的撤销状态耐久保存；重启不补发 capability 或模型输入，旧 runtime epoch 的请求不能复活。单个回合结束不使会话 capability 失效；同会话迟到请求可能记入当前 grant，这是接受的归属误差。

直接 MCP 只读调用使用 nonce 防重放、逐次审计和预算限制；丢应答可用新 tool_call_id 重新取数，两次尝试分别记录，不套用 mutation 的 Unknown Outcome 锁。K8s 读取因持久化 Command，提交幂等、摘要冲突和原回执核对归 Command owner；新一次有预算的读取可另建调用，不能把旧应答当新事实。模型输入的 uncertain 不自动重放；变更仍须耐久幂等和下述资源冻结，二者不因只读重查而放宽。

### 工具登记与事实

Gateway 登记决定工具是否确为只读；本 ADR 不登记或分派变更工具。登记内容包含工具版本、输入/输出 schema、参数与资源约束、读取 Adapter、脱敏规则及预算。未知工具、变更能力、未登记版本或插件自报的 `read_only` 声明均不授予权限；MCP schema/能力漂移必须重新验证，不能自动扩大允许集合。

登记关联可验证的受信 profile digest；profile 的安装清单仍执行 [ADR-0059](0059-dsh-plugin-governance.md) 的精确来源/版本允许清单及撤销规则。共享 Host 无法验证一次调用究竟由哪个插件发出，插件 ID 只能标为 self-reported，不能作为 capability 或授权身份。MCP 工具在登记中固定到唯一、已启用且 verified 的 Integration revision，调用时重验，不静默切换 endpoint/revision。自研插件仍按受信代码对待，不新增第三方级 Pod 隔离或制品签名要求。

K8s 读取至少追平旧 `run_k8s_read` 的 Deployment、Pod、Service、Event 取证，通过结构化参数、目录绑定与对象归属校验实现；不向 dsh 开放 kubectl argv、Secret、exec 或 namespace 任意读取。Prometheus/Loki 使用有界、可验证 scope 的查询；Topology 返回节点和边也需过滤授权范围。仅注入 namespace 或相信模型提供的 selector，均不足以证明同 namespace 内不同 Team 的隔离。无法验证范围的查询拒绝或形成明确缺口，不能冒充全能力等价。

Gateway 对真实 Adapter 返回值校验、限量、脱敏并生成可信 fact/evidence 引用。Investigation 的每次取证尝试写入 Gateway-owned Evidence Step，包括 partial/failed；模型只能引用本轮真实事实，Evidence Gate 仍按 scope、freshness、引用完整性和动作要求判断。Chat 的工具结果保持只读上下文，显式 Handoff 后也仅作为 Human Input，需重新取证后才能成为 Evidence，沿用 [ADR-0028](0028-gateway-owned-evidence-and-action-gates.md) 与 [ADR-0057](0057-governed-chat-and-investigation-handoff.md)。

### 审计与执行来源

工具会话级审计一次记录发起主体类型/ID及认证来源、业务关联、冻结资源/绑定、runtime 身份/epoch、可验证 profile digest 与准入安装清单引用。逐次调用引用该上下文，记录 request/correlation ID、tool call ID、capability 引用、工具登记 revision、脱敏参数摘要、授权结论/拒绝原因、时间/耗时、结果/错误、Command 或 fact/Evidence Step 引用；具体工具/MCP 版本由登记 revision 追溯。插件自报 ID 如保留，标为 self-reported。拒绝时未解析到工具会话的请求仅记录可验证的 transport/请求来源，不把自报 actor 记为已认证主体。登记准入、capability 签发/撤销同样审计。审计归属精确到工具会话，不声称精确到回合。

策略变更另记录 frozen action hash、Evidence Gate revision、Approval ID/source、审批人、Execution Grant、Command/lease、preflight/post-check/rollback、取消与 reconciliation 结果。Command 必须可追溯到执行实例、策略 ID/revision、不可变策略批准记录、批准人和当时/当前 Authority 校验；内部发起主体、人类审批人、实际取消/核对人分别记录，不能把模型或服务账号写成审批人。

调用前耐久记录授权审计，变更另须耐久派发意图；终态记录失败不能被报告为成功或据此重放 mutation。审计不保存 capability 明文、签名私钥、cookie、业务/模型 key、Secure Input、完整 prompt、原始日志或 Kubernetes stdout。使用脱敏摘要和受控事实引用，保留原生轨迹与业务审计各自 owner。

### 预批准策略与既有审批链

新增 Gateway-owned **Preapproved Remediation Policy**，由所属策略 Module 管理，不放入插件、Skill 或 Notification Engine。管理员通过管理 API 起草；Console 首版只读展示并提供 fresh-auth 的显式批准操作。批准人必须具备覆盖 Environment 与真实资源的当前 Approval Authority，Platform Administrator 身份本身不授予审批权。

| 字段组 | 必需内容 |
| --- | --- |
| 身份与版本 | ID、不可变 revision/hash、enabled/disabled/revoked、创建/修改者、原因；修改产生新 revision，旧批准不可沿用 |
| 匹配边界 | 已认证告警来源、alertname/受限条件、Team/Service/Environment、具体资源与 binding 约束；不能靠任意 alert label 认领资源 |
| 动作边界 | Gateway 执行链允许的单步低风险动作/版本、参数范围、独立取证条件、Evidence Gate、校验/preflight、post-check 与条件回滚模板；与只读工具登记分开 |
| 限额与期限 | 按稳定 policy_id/资源累计的最大次数、频率窗口/上限、cooldown、并发上限、失败预算、生效与到期时间；另有跨策略、跨 Incident 周期的单资源硬上限与冷却窗口，均耐久保存 |
| 人类批准 | 不可变批准记录、批准人 User ID、批准时间、Authority 引用与 scope、所批准的完整策略 revision；启用/撤销有显式操作和审计 |

告警只读调查通过 S8a 门禁并显式开启后自动运行；低风险变更仅在当前策略唯一匹配且所有门禁满足时自动执行；其余仍走人工 `批准并执行`。重启、回滚只是候选动作，不按名字自动判为低风险；首批动作、参数与适用环境须单独确定。Sensitive/Irreversible Change 不进入该低风险通道。

自动策略只走 **Recommended Action → 单个冻结低风险动作 → 单次 Approval/Execution Grant/Connector Command** 这一条链。模型/插件通过 Investigation 结果提交建议，Gateway 冻结具体对象、参数、前置状态和回滚，并以自行取证的 Evidence Step 独立复核策略触发条件与动作前置条件；告警只启动调查，不能作为满足这些条件的证据。Evidence Gate、适用的 dry-run/校验、Cluster `mutation_enabled`、Connector 状态及策略批准人当前 Authority 均须满足。通用 Change Plan/Phase 保持既有人工链，不为自动告警伪造 Change Request 或 User。

这是对 [ADR-0013](0013-manually-approved-cluster-mutations.md) “automatic approval/automatic execution outside V1”的有界扩展：人类先明确批准策略，运行时只实例化该批准范围内的具体授权。S6 为单动作批准/执行记录显式定义 `approval_source=preapproved_policy`、`policy_id`、`policy_revision`、`policy_approval_id`、`initiator_type`、`initiator_id`；`approver_id NOT NULL REFERENCES users(id)` 指向真实策略批准人。发起者另有可空 `initiator_user_id`：User 必须关联本人，告警内部主体为空，不写人类审批外键或冒充 `change_requests.actor_id`。不向现有 `kubernetes_phase_approvals` 插入策略执行或放宽其 `UNIQUE(phase_id)`，不伪装人工点击。

人工路径保留 [ADR-0020](0020-approve-and-execute-is-one-command.md) 的一个显式命令。策略路径采用相同原子性：在同一 Gateway transaction 中重验策略当前批准、期限、Authority、唯一触发键、策略额度、单资源硬上限/冷却及执行锁，保留额度并记录批准来源、执行实例、短期单次 Execution Grant 和 Connector Command；失败不留下部分批准/命令。去重和策略额度按稳定 policy_id 计，revision 只用于批准溯源；改 revision、切换重叠策略、Incident reopen 或重启均不能重置单资源硬上限与冷却。

策略停用、到期、撤销、Authority 撤销或目标漂移使未 dispatch 的执行失效，dispatch 再验。复用 Cluster `mutation_enabled` 作为变更急停，不另建并行开关；已开始的执行仍记录真实结果。任一自动执行出现 Unknown Outcome、post-check 失败或 `rollback_required`，冻结该资源上**所有策略**的新自动执行，保留已占额度，直至人工核对完成并显式解除；不能换策略、key、operation 或 Incident 周期绕过。

策略执行的取消、核对和解除冻结，允许任何当前对该 scope 有 Approval Authority 的真实 User 显式操作，并记录实际操作者；不限定为原策略批准人，原批准人离岗或撤权也不能阻断处置。解除不自动重放，失败/未知动作的后续处置仍须新的显式批准。[ADR-0022](0022-preauthorized-conditional-rollback.md) 允许本次执行中随 action hash 冻结的条件回滚按已批准失败条件继续，但它不解除资源冻结；unknown 不能触发该回滚。缺失、过期、不安全或失败则转人工，不由 dsh 临时生成恢复动作。

### 告警接入与降噪

首版只接 Alertmanager Adapter。现有 `alert_ingress` 证明是进程内单例，只证明 bearer/HMAC 校验通过，不区分来源实例或 Team，也不证明告警为真。S4 从 Gateway 管理的接入配置关联来源实例/认证 revision，并归一化事件 ID/fingerprint、状态/时间和资源提示；这些身份不取自 label。目录绑定确认存在仍不等于告警真实性，动作条件必须独立取证。未来来源只增加认证与归一化 Adapter，核心不依赖 Alertmanager payload，不先建插件工厂。

接入证明不能从 body/label 或存储的 actor 字符串反序列化。无认证的兼容接收不获得自动调查/模型/执行权限。沿用 [ADR-0024](0024-incident-correlation-by-workload-and-alert.md) 的 workload+alertname 关联、fingerprint 去重、恢复稳定窗口和 reopen 规则；fingerprint 按来源实例隔离。重复告警不能重复创建同一轮调查或执行；策略触发键绑定 policy_id、Incident 周期、稳定资源标识与登记动作，不含 policy revision，参数变化不能绕过额度；跨周期抖动继续受单资源硬上限/冷却约束。

[ADR-0038](0038-durable-notification-noise-controls.md) 的 quiet hours、digest、rate limit、Silence 继续属于独立 Notification Engine。通知抑制不等于停止调查，critical 通知放行也不授予自动执行权；核心自动处理由 Incident/策略状态驱动，不由通知投递结果驱动。

### 执行容量

S4 的告警自动调查**默认关闭**。开启前必须通过前移的 S8a 最小容量片：交互/告警两类各有独立非零实际执行名额，满载明确拒绝，同 Session 串行。capacity class 由 Gateway 决定，模型不能改；长回合不能占用另一类保留名额，不以单槽优先级标签冒充隔离。

S8a 须验证官方 rc2 并发、逐执行上下文绑定、共享原生存储和父 ModelTransport 结果关联；采用原生并发还是隔离 SDK child/存储分区仍待决，不能沿用全局「当前持槽会话」到并发。保持单一 Model Provider owner、图片完整响应证明和冷读边界。

模型 save/delete/activate/test 使用跨执行槽的管理屏障，在途或 uncertain 时拒绝切换；probe 使用独立会话/存储，历史保持有界只读。首版不建积压队列，告警待准入意图保留在既有 Investigation，忙时记录未派发并明确拒绝，不隐藏排队或自动重发模型输入；任何后续准入都须证明未派发并重新授权。Team 公平与积压调度推迟到 S8b，不作为首版门禁。

每类观测占用、拒绝和 unknown，不把 Session/User ID 作指标标签。自动执行的额度与资源冻结由 Gateway 独立持有，不因模型槽释放而解除。

### Investigation dispatch 与旧引擎退役

`diagnosis_delivery.py` 目前同时承载现用建单和旧引擎投递。S4 先以独立行为不变提交，将 `persist_diagnosis_request`、`diagnosis_requests` 的 schema/建单/状态与调查指标 owner 迁入 Investigation dispatch Module，切换 `investigation_routing.py`、`incident.py`、`user_incidents.py` 及 observability 等消费者，并删除旧位置的实现。该表及 dsh 外键、结果/事件读写保留，不因名称包含 diagnosis 删除，也不另造 Job 系统。

S5 才删除旧 `DiagnosisDelivery` 投递/写回、重试 worker 与专属历史代码；前向 migration 仅处置 `routing_version='legacy_v1'` 的试点行及其旧依赖，不删除 dsh 行、表或现用业务记录。旧 Diagnosis 历史不保留，Topology 独立存储与现有 Gateway/dsh owner 仍须完整承接。

## 对既有决策的取代范围

本 ADR 接受后按实施切片切换；未切换的实现仍按原 contract 运行，不能把草案当部署事实。

| 原决策 | 本 ADR 的替代或保留 |
| --- | --- |
| ADR-0060「追加查询必须页面明确确认」「模型回调不能自动取数」 | 替换为已授权工具会话范围内的工具逐次重验与自动读取；新范围、新回合仍重新授权 |
| ADR-0060「接入进程无 Gateway 查询回调」「不向 dsh 发短期业务 capability grant」 | 替换为父进程签名回调和 Gateway-owned 可撤销 capability；不授予插件业务系统凭据 |
| ADR-0060「禁止直达 Gateway」 | 仅放开部署指定 Gateway 的受认证工具入口；继续禁止直连 Connector、MCP、K8s、观测后端、元数据与其他业务系统，模型出口仍按 ADR-0061/0062 |
| ADR-0059 Runner 后续要求及 ADR-0060 的阶段限定 | 恢复短期 capability 和逐次策略重验；Runner 仍为独立 DSH Runtime/受信 profile，不引入每插件 Pod、第三方沙箱或制品签名；固定版本、lockfile、digest 和撤销保留 |
| ADR-0013/0020/0022 | 仅增加预批准策略这一显式人类批准来源；人工命令、Evidence Gate、Execution Grant、Connector 独立验证与冻结条件回滚保留 |
| ADR-0060/0061 的旧 Diagnosis 历史保留/替代门槛 | 旧 Diagnosis 只有试点数据，不再要求旧历史访问、导出、现场对账或归档；旧服务及历史保留代码一同退役。Gateway 治理事实、dsh 原生历史、Model Provider 与 Topology 数据 owner 不随之删除 |

常驻接入、官方原生 loop/Session/历史、Gateway 业务 owner、父模型 key/child marker、未知模型输入及 mutation 不重放等边界继续生效；有预算的只读重新取数按本 ADR 执行。接受与实施时须同步 CONTEXT、架构与直接 contract，但本次起草的可写范围不包含这些文件。

## 被否方案与影响

- **插件自持凭据直连真实系统**：无法确保每次调用都使用当前 User/资源/批准边界，凭据会进入受信但共享的 Host 环境，且无法形成 Gateway 统一审计与撤销。自研可信不改变授权归属。
- **维持 Gateway 预取全部事实**：单个固定查询可用，但多源追问和调查顺序会被搬回 Gateway，形成第二套编排，不能让 dsh 原生工具循环承担完整诊断。
- **新建反向长连接隧道**：需新增连接恢复、复用、背压与投递不确定性协议；现有部署已有可验证的 HTTPS/签名基础，窄回调足以承载有界调用与回执。

收益是 dsh 负责调查与推理，Gateway 统一管控真实系统访问；代价是新增受控回调出口、在线授权账本和策略/容量治理。受信 Host 插件仍共享运行环境，不宣称对恶意插件保密或隔离。授权、审批、自动执行和迁移切片必须严格验证并独立审查；普通展示功能只需所属 Module 与直接 contract 的定向验证。

残余风险：能修改告警规则或持有 webhook credential 的人可伪造针对已绑定目标的告警并启动调查；来源认证与目录确认不能消除该风险。冻结的单目标读取上限、Gateway 独立取证、策略批准和跨策略/周期资源硬上限限制其影响，但在真实状态也满足策略条件时，伪造信号仍可能促成策略内动作；告警规则与接入凭据的管理者因此处于自动处理的信任边界内。

残余风险：在已绑定 namespace 中能写 Pod 或 ReplicaSet 的主体，可以伪造 ownerReference，把对象挂到锚点 Deployment 名下，从而进入 S2 的取证范围。试点阶段把这类主体放在信任边界之内，与上一段的告警规则管理者并列。部署指引：已绑定 namespace 不向不受信的主体开放 Pod 或 ReplicaSet 写权限。如果以后出现不受信的部分写入者，需要另外设计更强的归属来源。Connector 按 CONTEXT 定义是受信代表，对象真实性由它保证；Gateway 的复核只拒绝真实响应中的范围混入和参数越界，不防御恶意 Connector。

## 待决问题

1. （2026-10-30 已决）rc2 工具请求只带 sessionId/callId，callId 跨回合可重复，父进程无法可靠区分回合。用户决定绑定单位为工具会话，同会话迟到请求记入当前 grant 为接受的归属误差；规则、必要条件与待运行验证项见 S1 contract 第 1 节。未验证前不开放代理工具；S8a 并发前须重做绑定规则。
2. capability TTL、每份 grant 的调用/结果预算（按显式提交轮换，是会话级近似）、全局等待调用数、callback key 轮换与证书装配的部署值；不改变在线重验、期限和等待上限必填要求。
3. 首批低风险单步动作及参数/Environment 边界、策略频率/失败预算、跨策略/Incident 周期的单资源硬上限与冷却值、重叠策略优先规则；不能唯一匹配时转人工。
4. S8a 两类实际执行名额、SDK/原生存储并发与父响应关联方案；验证后才确定是否调整 ADR-0060 存储细则。Team 公平和积压队列仅为后续 S8b，不阻塞首版。
5. Topology 当前与 Diagnosis 共用 PVC，退役时由 MCP owner 采用何种独立存储/装配。只解决仍需的 Topology 数据归属，不恢复已取消的旧 Diagnosis 历史保留或现场对账。


## 2026-11-02 增量：MCP 独立认证回查 Gateway phase 记录

用户明确选择 A：在既有 Gateway→MCP 受证明的观测读取过程中，允许 MCP 以**独立服务身份**经固定的 Gateway 内部只读控制面入口，回查由 Gateway 已有 B 授权事务产生的请求级 phase 记录。条件scope `559f29c` 已经独立静态接受／归档 `b96c219`，完整read_scope、唯一claim事务、lease／容量三澄清全部采纳。此为已选择方案的增量决策，文档已归档924f827；用户后续授权同scope完整22W关闭态离线实现。该授权不声明挂载、部署或真实来源证明已完成。

### 新方向与权限

新增方向为 `MCP → Gateway: POST /internal/observability/source-records/resolve`。Gateway→MCP的原source wire仍用于原有ownership/main只读取数；MCP回查只验证并一次性claim原B记录，不请求任意工具、资源、URL、文件或SQL，不为模型／插件／管理员创建读取权，更不取得审批／mutation权限。Gateway先有独立可信记录，才接受回查；本次read请求body/header不能注册、补造或更新授权记录。

该方向须使用独立于 DSH Runtime父进程工具callback的服务身份、受众／角色和认证profile；不借用Runtime transport私钥／capability，不把Runtime专用工具入口权限赋给MCP。Gateway认证实际MCP principal／实例peer及可见Integration，MCP认证实际Gateway peer；原source请求的已认证Gateway身份与反向回查的MCP身份分别核对。真实identity、peer观察机制、key／认证材料及允许scope由有权owner提供，默认缺失关闭。URL、IP、DTO或合法摘要本身均不构成可信身份或读取权。

### owner 与提交边界

Gateway继续拥有主体授权、资源范围、Evidence Gate、审批／执行、预算、调用账本及审计。Source Evidence拥有完整Challenge／EvidenceSet／Expected、耐久中间ownership、phase record与lookup claim；Registry拥有Integration／verification／route／credential current及lookup transaction；ToolAccess拥有真实主体／session／context／admission／调用状态；Reader保留模板渲染／投影。MCP只消费经认证的有界record快照，不读Gateway DB、不导入Gateway私有owner、不复制E状态机；不增进程、不改变Gateway／Runtime／Diagnosis／Connector／MCP／Console的进程边界。

Reader把真实完整arguments／原anchor／spec／target组成冻结read_scope，经Registry具名传给E；Registry B同事务保存phase授权记录和发送前授权audit，commit后才send。main另依赖真实E已验证且耐久关联的ownership／coverage，不能从原source permit签名推main授权。回查时E只读验证接口不commit；Registry在唯一短事务完成当前owner重验、ToolAccess固定本地gate、一次性claim／结果关联／成功audit，commit并迟到重核后才给授权响应。最终fact／receipt／payload／bytes／fetched仍受原TxB原子接受约束，中间record不冒充最终交付。

既有 A→事务外认证→新PhaseCheck→B主体与source重验／授权audit→send→C及TxB保持。新回查用相同原≤12秒预算，不跨进程传monotonic、不过期续约、不自动重试或补发；原target先与独立记录逐值相等，再以原target＋anchor摘要核Expected／permit。独立control gate满即拒绝；实际pool／线程／连接容量owner、同步I/O生命周期和fencing仍须具名装配／验证，离线内存链不证明真实强停或无死锁。

### 选择理由与保留边界

A直接消费Gateway当前B／E事实，避免在MCP维护第二份持久撤销inbox；代价是新增受限反向RPC、独立服务身份，以及预算／容量与池互等治理责任。B的认证推送inbox与ACK／撤销drain协议、C的独立签名capsule／信任根／分发协议均不在本次选择内，不实施这些替代通道。具体wire、完整read_scope、幂等／claim与不退款公式以source contract A增量为准。

本增量保留前文Runtime专用签名HTTPS callback、工具会话capability、真实主体／审批权限和原历史读取／幂等／撤销边界，不把MCP查询身份当User或Runtime身份，也不恢复Legacy Console或旧Diagnosis状态流。它只增加上述窄方向，未授权真实identity／peer／key／凭据／网络／issuer／collector／ledger／route／fencing／clock／容量retention／挂载／部署或第7/13开放。

当前Gateway main、两MCP main、共享spec/types仍R；纯离线成品不是默认生产装配。未来原21W加本ADR共22W；主管已将84正式分配S3完整phase记录能力，S4改预留后继85；已接受S6-4 migration83为实际predecessor，历史版本不改，实际碰撞停报。用户已授权完整关闭态离线产品及owned定向验证，默认装配仍缺失关闭。source read／Topology／双槽／正向Admission／reserveACK／fencedTrue／N0N1及自动调查执行保持关闭。
