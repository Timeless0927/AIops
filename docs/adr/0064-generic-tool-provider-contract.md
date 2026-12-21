---
status: accepted
date: 2026-10-30
---

# ADR-0064：通用 Tool Provider 合约与平台插件模型

状态：2026-10-30 用户接受（v3）。v2 依据 dsh 官方插件机制调研 修订，v3 采纳 GPT 审查 的后续项。按切片逐步切换：尚未切换的部分仍按 ADR-0063 和各切片 contract 运行，本 ADR 的方案目前未实现、未部署。

## 背景

S1 已经实现了工具会话、grant、三阶段重验和审计，但领域知识写死在代码里，主要有以下几处：

- `tool_registrations.adapter` 的 CHECK 只允许一个 adapter；`ToolAccess.invoke` 要求 `arguments == {}`，也只认 `DshReadFact`。
- `ResourceReads`、`DshChat` 的签发与预取、Chat contract 和 Skill scope 只认 K8s Deployment 或 `cluster_id/namespace`。
- `MCPRegistry.verify` 要求 capability 出现在 `governed_tools.py` 的代码表里。
- `tool_proxy.js` 写死 `k8s_deployment_status@1`。
- Console 用 `cluster/namespace/workload` 拼出显示字符串，事实只显示 ID。

目标：以后新增一类技能（比如网络设备），只需提供数据和受信代码包，**Gateway、Runtime（含 `tool_proxy.js`）和 Console 的代码都不改**。Gateway 仍然是唯一门卫：它只认登记，目标由它填写。平台建在 dsh 官方插件机制上，只补官方没有的部分。

## 决策

下文的节号与任务文件的问题编号一致。文档统一称「资源目标」；字段名 `deployment_target_id` 和原有 ID 保持不变，另加显式的资源类型 revision。

### 技能包的组成

| 部分 | 内容 | 审批与存放 |
| --- | --- | --- |
| Provider | **MCP Provider**：MCP Integration 声明的 capability，用于通用扩展。**内置 Provider**：写在 Gateway 代码里的 Adapter，只承载 K8s 这类需要 Gateway 校验内容的能力；没有第二个真实需求之前，不做通用 Connector Provider | Integration 由管理员配置并 verify；内置 Adapter 随 Gateway 发版 |
| 工具登记 | 第 1 节，含显示说明（第 12、13 节） | `gateway.db`，管理员批准 |
| 资源类型登记 | 第 2 节，含显示说明（第 11 节） | Resource Catalog，管理员批准 |
| dsh 技能插件 | 官方格式的 npm bundle：`cordis.patch.yml`、Cordis 插件，可选 `SKILL.md`。只提供指导和本地处理，不访问真实系统，不注册代理工具 | Plugin Center 按精确版本的允许清单准入（ADR-0059），启动前预装 |
| 策略模板（可选） | Preapproved Remediation Policy 草稿，引用动作登记的 revision | 只是草稿；启用仍需 ADR-0063 的人工批准 |

首版的登记数据由管理员通过管理 API 录入。以后如果支持从技能包导入，导入只生成草稿，仍要逐项校验并显式批准；安装技能包不会自动启用任何登记。

### 与 dsh 官方机制的分工

| 关注点 | dsh 官方提供（直接使用） | 平台补齐（都经过 Gateway） |
| --- | --- | --- |
| 打包与安装 | npm bundle、cordis patch、profile、`engines.dsh` | 精确版本允许清单与撤销；`parse_index` 对齐官方 `format=1` validator，保留 icon 和 metadata |
| 工具 | `ctx.tools.register`（原始 JSON Schema，返回 disposer）、`agent.ctx` scope、注册时检查 schema 是否在支持范围内 | 工具登记及其审批、grant；Gateway 在 Tx A 完整校验实参 |
| 调用门禁 | `tools/pre-execute`、`tools.guard()` | 唯一判定是 Gateway 的三阶段重验；Runtime 只做快速失败 |
| 主体与目标 | 只有 dsh session（`exec.agent`） | User 与告警主体、Team、资源目标、授权基线 |
| 变更审批 | `ctx.approval` 只能单次允许或拒绝；rc2 SDK 没有客户端审批往返 | Approval Authority、Execution Grant、Unknown Outcome、预批准策略 |
| 审计与凭据 | `approval/*` 事件、`tools/result` 观察；MCP header 静态配置在 child 进程 | 权威审计在 Gateway；凭据只放在 Gateway 和 Provider |
| Skill | `ctx.skills` provider、`SKILL.md`、`skill` 工具 | Skill Registry 的版本、scope、MCP 依赖，由 Gateway 选定后下发 |
| 页面 | dsh Web Client 的 slot 和工具卡片，插件要自带浏览器代码 | **不采用**；Console 按 Gateway 审核过的显示说明通用渲染 |
| 回调传输 | rc2 SDK JSON-RPC 没有服务端到客户端的 request | 保留 S1 的 stdout 通知、文件应答和签名回调 |
### 1. 工具登记

`tool_registrations` 的每一行是一个 revision，主键是规范名 `<tool_id>@<version>`。grant、调用、拒绝审计和门禁一律按规范名比较，不使用裸的 `tool_id`。

| 字段组 | 内容 |
| --- | --- |
| 身份 | `tool_id`（`^[a-z][a-z0-9_]{0,63}$`，全局唯一，也是模型看到的工具名）、`version`（正整数） |
| Provider 引用 | `provider_kind ∈ {builtin, mcp}`。`provider_ref_json`：builtin 为 `{adapter, adapter_version}`，mcp 为 `{capability, capability_version}`；不在这里保存 Integration ID |
| Schema | `input_schema` 下发给 dsh，只能使用 dsh 强制执行的子集 `type/oneOf/properties/required/additionalProperties/items/enum/const` 及注解（rc2 `docs/subsystems/tools.zh.md:432-470`）。dsh 只检查 schema 是否在这个子集内，原始 schema 工具要自己校验参数（rc2 `docs/cookbook/adding-a-tool.zh.md:42`）。`input_limits` 只给 Gateway 用，表达子集写不出的 pattern、长度和数值范围。Tx A 用这两者**完整校验**实参，不能以「dsh 注册成功」代替。`output_schema` 使用同一子集 |
| 风险 | `risk ∈ {read, mutate}`。Tool Access 只签发、调用 `read`；`mutate` 只能经第 7 节调用 |
| 范围与预算 | `resource_types_json`（精确的资源类型 revision 集合，不能为空）、`max_result_bytes` ≤ 64 KiB、`timeout_seconds` ≤ 12 |
| 显示 | `description`（管理员确认的纯文本）、`display`（第 12 节）；`mutate` 工具另有 `label`、`argument_fields` 和影响模板（第 13 节） |

**生命周期**：起草时冻结配置内容。要改内容就发新 version，旧版本不能删除。状态只能按 `draft → approved → enabled ⇄ disabled` 迁移，任何状态都可以转为 `revoked`，`revoked` 不能复活。每次迁移写一条不可变事件，记录操作者、fresh-auth 引用、时间和原因。任何状态操作都不会让旧 grant 换用另一个 revision。

首版允许同一个 Platform Administrator 起草，再用另一次 fresh-auth 显式批准；以后用户要求时再加双人审批。登记批准只是能力准入。执行具体的 `mutate` 动作，仍需要覆盖真实 Environment 和资源的 Approval Authority，管理员身份不能代替。

**批准时**，Gateway 校验 schema 子集、`input_limits`、`display` 和 Provider 引用：
- builtin 必须出现在代码里的 Adapter 表中，且 `risk` 一致。
- mcp 要求某个 verified Integration 的观测快照中，有 capability 的名字、版本、`read_only`、`mutation` 与登记一致。这只是在「Provider 受信、统一信封、Gateway 校验实参」这些前提下的准入依据，不能独立证明业务实现是只读的。

**MCP verify 通用化**：
- 删除 `governed_tools.py` 代码表。
- 每次 verify 生成一条不可变的 verification 记录，内容包括完整观测快照（名字、版本、`read_only`、`mutation`、path，以后观测到的输入/输出 schema 也算在内）和它的摘要。快照有实质变化，就产生新的 verification 标识，旧绑定随之失效。grant 冻结这个摘要，三个阶段和调用审计都引用同一份快照。
- `adapter` 的 CHECK 枚举改为 `provider_kind` 的两值 CHECK。
- 旧 Diagnosis 入口（`governed_tools.py`、`mcp_registry_http.py` 的旧服务身份路由）保持现有的只读边界，不随通用 registry 扩大，S5 时删除。

### 2. 资源类型

Resource Catalog 新增 `resource_types` 表。每一行是一个 revision（如 `k8s.deployment@1`），生命周期与第 1 节相同。

| 字段 | 内容 |
| --- | --- |
| `identity_schema` | 标量身份字段与有序 `identity_key` |
| `location` | `cluster`（需要已登记的 Cluster 和 Connector）或 `provider`（由某个 MCP Integration 的 `allowed_scope` 覆盖） |
| `discovery` | `connector`、`provider`（经已批准的只读发现工具，结果只进候选）或 `manual`。确认与绑定都由人完成（[ADR-0016](0016-aiops-owned-resource-catalog.md)） |
| `environment_source` | `cluster` 或 `binding`（受治理绑定写入时填写），取值为 `prod/staging/dev/test`；不取 Provider 结果或告警 label |
| `fingerprint_fields`、`instance_anchor`、`display` | 补充的指纹字段；可选的实例锚点字段（如 Deployment UID）；显示说明（第 11 节） |

**授权基线由平台强制**，资源类型配置只能往上加，不能删减。基线包括：目标 ID、精确的资源类型 revision、完整身份、Team 与 Service、Binding ID 与 revision、Environment。其中资源类型 revision 和 Environment 在 `tool_sessions` 里单独冻结、逐次比较，其余几项进入 `binding_fingerprint`。任何一项漂移都按 `scope_changed` 处理。目标、工具适用类型和会话之间按精确 revision 比较，旧 grant 不会自动解析到新的类型版本。

**实例锚点**：资源类型声明了锚点，Provider 就必须返回；锚点缺失或无效时拒绝结果，不能当作「尚未固定」。会话里第一个被接受的值在同一事务中原子固定；之后值发生变化，就撤销会话，新对象需要开新会话。没有声明锚点的类型，不对实例连续性做任何保证。

**scope matcher 通用化**：Skill 的 `applicable_scope` 和 MCP 的 `allowed_scope` 都改成 `{resource_type, match}`，共用同一个 matcher。matcher 必须核对资源类型和已知身份键，遇到未知或缺失的字段一律失败关闭。新形状不能交给旧的 `_scope_covers` 处理，否则缺失字段会因为 `None == None` 被判为匹配。旧 scope 迁移后，原来按 cluster 与 namespace（包括显式通配）覆盖的范围要保持不变。

**K8s Deployment 的过渡**（G1）：
1. 种子写入 `k8s.deployment@1`，`environment_source=cluster`，`instance_anchor=metadata.uid`。
2. 今天 `read_target_in` 的 K8s 投影及其 canonical JSON（字段、值类型和值）**原样冻结**，`resource_type` 等新字段不进入这个投影。这个投影已覆盖类型 revision 和 Environment 以外的全部基线，这两项改用冻结列比较。
3. 用升级前的 `dsh_chat_links`、告警 `target_snapshot_json` 和 `binding_fingerprint` 做固定 fixture，经真实的新 owner 证明比较结果不变。告警按整个字典比较（`resource_reads.py:145-152`、`dsh_investigations.py:329-332`），所以只核对字段列表是不够的。
4. 现有行按原 ID 迁入通用表，保留所有引用外键。身份只存一处：K8s 专用列和 `identity_json` 二选一。
5. 先用一个行为不变的提交，把与类型无关的授权逻辑迁入 Resource Catalog 的授权 Interface。迁移之后，`ResourceReads` 只负责 K8s 内置 Provider 的 I/O。
6. Resource Catalog 已有表的变更，用它自己的前向 migration。
### 3. 通用代理路径

Gateway 与 Provider 之间用一个不区分 Provider 种类的信封：

```json
请求  {"request_id", "tool", "tool_version",
       "target": {"target_id", "resource_type", "identity": {…}, "anchor"?: {…}},
       "arguments": {…}, "limits": {"max_result_bytes", "deadline"}}
结果  {"target_id", "anchor"?: {…}, "observed_at", "data": {…}, "gaps": ["<code>"]}
```

`target` 只由 Gateway 按工具会话冻结的资源目标填写，模型只能提供 `arguments`。登记时，`input_schema` 不得含有与 `identity_schema` 同名的属性（纵深防御）。

代理工具产出的事实统一为 **`DshToolFact`**：`{fact_id, tool_revision, resource_type, target_id, binding_fingerprint, observed_at, source, gaps, data}`。其中 `source` 是 Provider 引用加上 verification 摘要；`data` 按登记的 `output_schema` 校验。新增工具不需要新的 contract schema 名。`DshReadFact` 继续作为 K8s 的预取事实（ADR-0060），非 K8s 目标不得伪造它。交给原生回合的结果包仍是 S1 的 `aiops_tool_result_v1`；平台不使用 dsh 的 `presentationMeta`。

每次调用沿用 S1 的三阶段协议，只有 I/O 那一步随 Provider 种类不同：

| 阶段 | 通用规则 |
| --- | --- |
| Tx A | S1 `_authorized_in` 的全部条件；登记为 `enabled` 且 `risk=read`；规范名在 grant 内；会话的资源类型 revision 在 `resource_types_json` 内；grant 冻结的 Provider 绑定和 verification 摘要仍有效；`arguments` 符合 `input_schema` 与 `input_limits`；调用预算未耗尽 |
| 发送前 | I/O 前用短事务重验 Tx A 的授权条件，协议同 S1 的 hook。builtin 用 owner 的 hook；mcp 由 Tool Access 自己开事务，提交后才发请求 |
| I/O 与交付前 | 不持有事务。builtin 调用 Adapter；mcp 调用 `MCPRegistry.invoke(...)`，绑定冻结的 Integration revision 和 verification 摘要。结果在事务外做纯校验：大小、`target_id` 等于注入值、`data` 符合 `output_schema`、`gaps` 为合法码、实例锚点符合第 2 节 |
| Tx B | 重验授权和 Provider 绑定；固定或比对实例锚点；检查字节预算。在**同一个事务里**写入 `fetched`、fact 的规范 payload、当时使用的登记 revision 和审计。mcp 没有 `pending`，超时写 `failed/integration_unavailable` |

**Provider 绑定**：签发前在事务外调用 `MCPRegistry.authorized_snapshot`。签发事务内用 `binding_denial_in` 重验 owner 唯一，再把 `{integration_id, integration_revision, verification_id, verification_digest}` 冻结进 grant 的 `provider_bindings_json`。同一份 grant 内不会切换 Integration 或 verification。

**事实读取**：新增公开 Interface `accepted_facts_in(conn, *, context, fact_ids, principal)`：
- 按调用方当前的读权限重验，只返回属于该工具会话、状态为 `fetched` 的事实。
- 返回内容为持久化的规范 payload，以及当时登记 revision 对应的显示说明。
- Console 和报告只经这个 Interface 读取事实。只核对 fact_id 不等于核对了 payload，页面不得解析 native result。

**审计**：沿用 S1 的 `tool_sessions → tool_grants → tool_calls` 与 `admin_audit`，粒度为工具会话。

### 4. 内置 Provider 的附加校验

授权语义只有一种：通用规则全部通过，并且该 Provider 的附加校验也通过。内置 Adapter 实现固定的 Interface：

- `dispatch(target, arguments, *, pre_dispatch_in, record_in)`
- 可选的 `verify(target, raw) -> accept | gap(code) | scope_drift`

附加校验只能拒绝调用、形成缺口，或报告范围漂移（`scope_drift` 映射到 `scope_changed`），不能放宽通用规则。附加校验绑定在 Adapter 版本上：登记数据不能把它挂到 MCP 工具上，也不能把它关掉。S2 的 UID 归属链复核和 Service selector 检查，都是 K8s Adapter 的 `verify`。

### 5. Runtime 动态注册与 Skill 下发

**清单**。`DshToolGrant.tools[]` 扩为 `{name, version, description, input_schema}`，内容取自已批准的登记，随签名 submit 送达。`input_limits` 和 `display` 不下发，`tool_proxy.js` 不再写死任何工具。

dsh 侧的 `timeoutMs` 删除，因为 rc2 profile 没有挂载执行它的插件。时限仍由 Gateway deadline、父进程回调超时和插件轮询上限这条链保证，G2 需要核对整条链；以后确有需要，再挂载官方的 `dsh-tool-call-timeout-policy`。

**注册**。父进程在调用 `session/prompt` 之前，把被绑定会话的清单和一个递增的 generation 写到插件可读的受控位置。插件用 `ctx.agents.get(native_id)?.ctx.tools.register(…)` 把工具注册到该会话的 `agent.ctx`，`inject` 要加上 `agents`。generation 变化时，先 dispose 旧注册再注册新的；`unbind`/`clear` 时全部 dispose。

- **首轮**：在串行的 `agent/created` 监听器里完成注册；监听器失败时，agent 创建整体回滚。
- **已存在的 agent**：插件注册完成后，经 stdout 通知报告确切的 generation，父进程确认之后才调用 `session/prompt`。超时或 generation 不符时，这次提交失败关闭，不回退到全局注册，也不沿用旧清单。

工具清单在每一步开始、`agent/pre-step` 之前装配（rc2 `packages/core/agent-loop/src/agent.ts:272-275`），所以注册必须早于本回合的第一次装配。这个顺序和上面的确认握手都要用真实 rc2 child 回归验证。

**可见性与调用身份**。scoped 注册对没有继承关系的 agent 不可见（rc2 `packages/core/tools/tests/scoped.spec.ts:70-85`），但子 scope 会继承祖先的工具（同文件 `:215-230`），所以不能只靠可见性：

- 插件在 `tools/pre-execute` 校验 `exec.agent` 就是注册时绑定的 agent，不是就返回 `deny`。注册时捕获的值只用于比较；回调发出的 `native_id` 始终取真实执行的 `exec.agent.id`。
- `exec.parent` 是 PTC 外层工具执行的 token，不能证明调用者是子 agent，不再用它判断。子 agent 不是绑定的那个 agent，会被上一条检查拒绝。
- 工具不在 grant 内，或预算已在 Gateway 处耗尽（S2 的快速拒绝）时，也在 `pre-execute` 返回 `deny`。

授权仍以 Gateway Tx A 为准。S1 的父进程绑定和 N3（单槽持槽会话）保留到 S8a。首版不给技能插件提供可以自选会话的代理入口，`aiopsToolProxy` 只接受平台捕获并核对过的执行上下文。

**与其他机制的关系**：
- 插件准入（ADR-0059）只决定哪些代码能进 Host，不授予工具。
- profile digest 只覆盖代码和 patch，新增工具不会改变 digest。
- 会话级绑定（S1 v3）不变。
- 技能插件不能注册代理工具、声明权限或扩大清单。
- `native_history_query.js` 改为按结果包标记识别 tool fact，`verified_fact_refs_in` 照旧做二次核对。

**Skill 下发**：
- Gateway 从 Skill Registry 选定版本，按 `applicable_scope` 过滤，签发时核对 `required_mcp`。
- 选定的 Skill 渲染成 dsh skill，随 grant 写到受控位置。`name` 由稳定的 Skill ID 加 version 生成，满足 kebab-case；任意显示名只作 label。另有 `description`、`whenToUse` 和正文。
- `tool_proxy.js` 通过 `ctx.skills.registerProvider` 注册 provider，按真实 agent scope 过滤；grant 换代时清理缓存，旧内容随之失效。
- profile 启用 `dsh-skill` 与 `dsh-tool-skill`。Skill 只是指导文本，不授予工具或权限。
### 6. 信任边界

| 保证 | 通用 MCP Provider | K8s 内置 Provider |
| --- | --- | --- |
| 谁能对哪个目标用哪个工具；目标身份 | Gateway 决定并注入 | Gateway 决定并注入 |
| 结果形状、大小、`target_id`、实例锚点 | Gateway 校验 | Gateway 校验 |
| 结果内容确实只来自该目标 | **只由 Provider 保证** | Gateway 对原始 bundle 重跑归属链；对象真实性由 Connector 保证 |

本 ADR 接受「受信 Provider」这条内容边界：新增领域时，不需要再为它加 Gateway 专用 Adapter。

残余风险：Provider 有缺陷或被攻破时，可以借合法目标的名义返回别的 Team 的数据，只要形状正确就能通过校验。能用的缓解手段只有：受信代码、登记批准、`allowed_scope`、`output_schema` 和审计。

其他约定：
- 跨 Provider 的依赖由 Provider 负责，沿用 Gateway 注入的冻结目标和归属快照。例如 Loki 要用 Prometheus 推出的 Pod 集合。
- Provider 的前提无法确认时（例如仓库外 Prometheus 的 `honor_labels`），拒绝相关能力，或者返回明确的缺口。
- Provider 凭据权限过宽时，泄露的影响以该凭据为界，与 ADR-0053 的 Connector 同类。

### 7. 变更类操作的接入点

新增 Gateway **Governed Actions** Module（S6/S7 实现），与只读的 Tool Access 分开，承接 ADR-0059 提出的通用 Governed Action。本节只定接口位置：

| 要素 | 骨架 |
| --- | --- |
| 动作登记 | `risk=mutate` 的工具登记，另外必须提供幂等键和 `outcome_query`。`outcome_query` 是已批准的只读工具，按执行关联标识查询，能区分耐久的执行回执和当前看到的 observed effect；没有它就不能登记变更工具。可选的 preflight、post-check、rollback 和 `reversible` 都不代表可以省略 ADR-0063 的门禁 |
| 冻结动作 | `{action_revision, resource_type_revision, target_id, binding_fingerprint, environment, Provider 绑定与 verification 摘要, arguments, preconditions}` 及其 hash |
| 策略引用 | 动作 revision、资源类型、目标选择、参数约束。不写成固定的动作名；登记换 version 后要重新批准 |
| 审批与执行 | 人工审批走 `批准并执行`（ADR-0020），自动审批的来源为 `preapproved_policy`（ADR-0063）。Approval Authority 必须显式覆盖目标的 Environment 和资源，非 Cluster 资源也一样，未覆盖就不能批准。批准、单次 Execution Grant 和派发意图在同一事务里写入，派发前再检查一次撤权。builtin 走 Connector Command。**MCP 执行入口在 S6/S7 定稿前保持关闭**；开放前要先定好：Gateway 的签发与派发、Provider 校验 Gateway 身份和单次 Grant、精确 hash 与 Provider 绑定、耐久幂等与重放冲突、结果核对 |
| 未知结果 | 没有可信终态即为 Unknown Outcome，不自动重试。`outcome_query` 只认本次执行的证据，证据不足就保持 Unknown，普通只读重查不能解除冻结。该目标上所有策略的新自动执行都冻结，人工核对和显式解冻沿用 ADR-0063 |

ADR-0053 的 Kubernetes Change 链路保持不变。首批只做 builtin 的 Governed Action，不为了统一命名去搬动 Change Plan/Phase。

### 11–14. 显示说明

页面用我们自己的 Console，不用 dsh Web Client，插件也不带前端代码。显示说明是登记数据：Gateway 批准登记时审核它，Console 按它通用渲染。借鉴 dsh 的几条原则：展示数据与模型结果分开，用中性的卡片类型，渲染是纯投影，遇到未知或格式错误的数据退回通用卡片。渲染所需的数据只从第 3 节的 `accepted_facts_in` 读取。

**11. 资源类型**的 `display` 包括：
- `label`、`icon`（Console 内置图标名的枚举）、`category`。
- `title`、`subtitle` 模板，只能引用身份字段和 Environment、Team、Service、Cluster 名。
- `list_fields`、`detail_fields`，每项是 `{field, label, format}`。

资源页的列表和筛选、对话页的目标选择、调查页的「范围」列、建议和报告里的目标，都按它渲染。`k8s.deployment@1` 的显示说明要能再现今天的 `cluster / namespace / Deployment / name`。

**12. 事实**。工具名与版本、目标、来源、观测时间、gaps 和 fact_id 由 Console 固定显示，显示说明不能覆盖。显示说明包括：
- `title`、`summary`：路径插值模板。
- `sections[]`：卡片类型只有 `kv`、`table`、`series`、`list`、`text`。
- `severity[]`：规则形如 `{when: {path, op ∈ eq/ne/gt/lt/in, value}, level ∈ info/warning/critical}`。

路径分两种上下文：
- fact 级路径，形如 `data.a.b`，用于 `title`、`summary`、`kv` 卡片和 fact 级 severity。
- 行级路径：`table`、`list` 先用 `rows: data.items[]` 声明数据行，其中的列路径和行级 severity 都相对当前行，例如 `status.phase`。

批准登记时，Gateway 对照 `output_schema` 检查每条路径。运行时遇到未知卡片类型或错误路径就退回文本显示；行数、嵌套深度和展开后的体积都有上限。`series` 首版用表格显示样本数、首值、末值、时间和 gaps。

S2 的 K8s 事实是第一批实例：`k8s_pods@1` 用 Pod 表格，逐行标出未就绪的 Pod；`k8s_events@1` 用 Event 表格，逐行标出 `type == Warning`；`k8s_service@1` 用键值卡片。

**13. 建议与审批**。冻结动作统一显示五项，建议卡片和审批页共用：
- 目标：按第 11 节显示。
- 操作：登记的 `label` 和 `description`。
- 参数：按 `argument_fields` 显示；未声明的参数用通用键值显示，不隐藏。
- 风险：`risk`、`reversible`、Environment，以及有无回滚。
- 预期影响：登记的影响模板，加上 post-check 说明。

模型写的解释单独显示，标为「模型说明」。审批页另外显示 action hash 和审批来源。ADR-0053 的审批页不变。

**14. 安全约束**：
- 显示说明是数据，不是代码。卡片类型、`format`（`text/mono/badge/number/bytes/duration/timestamp/boolean`）、图标和运算符都是白名单。
- 模板只做路径插值，不支持表达式。显示说明的总长、卡片数和字段数都有上限。
- Console 只用 React 文本节点渲染：不渲染 HTML 和 Markdown，不用 `dangerouslySetInnerHTML`（全仓库目前为零），不生成外部链接。字段默认截断，可以展开查看全文。
- 组件只用 shadcn/ui 的 Table、Badge、Card，不引入图表库。表格可以横向滚动，移动端不溢出；严重程度同时用文字和图标表示，不只靠颜色；表头使用语义元素。
## 8. 对现有切片的影响

切片顺序为 G1 → G2 → S2 第 7 步。每个切片先提交行为不变的迁移，再提交新行为。

| 切片 | 要改什么 |
| --- | --- |
| G1 资源类型与通用目标 | 按第 2 节实施。直接 contract 消费方：`aiops/contracts/dsh.py` 中的目标与预取定义，以及对应的 OpenAPI；`DshChat` 的目标选择和非 K8s 的 start（不再固定做 K8s 预取，也不伪造 `DshReadFact`）；`skill_registry.py` 与 MCP `allowed_scope` 改用通用 matcher；告警主体的授权迁入 Resource Catalog。旧 Diagnosis 的消费方行为不变，S5 删除 |
| G2 通用登记与代理 | 按第 1、3、5 节实施。签发的工具清单改为按登记和资源类型选择，替换 `dsh_chat.py` 里固定的 K8s 工具。同步修改 `dsh_tool_proxy.py`、`accepted_facts_in`、OpenAPI 与 Console 生成类型，加上 Skill 下发，并完成第 10 节的后端验收 |
| S1 Gateway | **直接改写 migration 69**。主管已核实：运行中的 Gateway 是原树 `c692755`，69 只在本地 `3becab8` 之后存在，除测试用的临时库外没有库跑过 69。`tool_access.py` 里写死的分派改为在 G2 按登记分派 |
| S1 Runtime | 按第 5 节修改：grant 清单注册到 `agent.ctx` 并确认 generation；`pre-execute` 校验绑定的 agent 与 grant；删除 `timeoutMs`。`tool_proxy.js` 改动后要按 ADR-0059 重新准入 profile |
| S1 运行验证 | **等 S1 Runtime 改完再执行。** 在原清单之外追加：`agent/created` 注册及失败回滚；generation 确认与超时后失败关闭；无继承关系的 agent 看不到工具；继承 scope 的子 agent 被 `pre-execute` 拒绝；unbind 后工具消失 |
| S2 | 第 5 步：事实改为 `DshToolFact` 加显示说明，不新增 `DshK8sToolFact`。第 6 步照常。第 7 步：登记为 `builtin`，`pod_name` 的 pattern 和 `limit` 的范围放入 `input_limits`，使用强制实例锚点，UID 链放进 `verify`。第 8 步：改为动态注册 |
| S3 | v3 走通用路径：登记为 `mcp`；渲染、KSM 归属快照、核对和截断都移到 Prometheus/Loki Provider（第 6 节）；`provider_bindings_json` 冻结 verification 摘要。**Topology 门禁**：删除 `WRITER_GATED_TOOLS`；未登记或未启用的规范名，在签发和三个阶段都按 `tool_not_allowed` 拒绝，审计原因写 `unregistered`，旧 grant 在遇到的第一个阶段撤销。**快照完整性**：依赖归属快照的事实固定带 `owner_coverage_limited` 缺口，附上抓取间隔；这个缺口只说明采样不完整，不能代替归属证明 |
| S4 / S5 | S4：告警映射首版只支持 `k8s.deployment`。S5：删除 `governed_tools.py` 以及旧的 MCP、Diagnosis 入口 |
| S6/S7 | 按第 7、13 节设计。首批动作是 `k8s.deployment@1` 上 `builtin`、`mutate` 的工具；定义非 Cluster scope 的 Authority Interface；MCP 执行入口保持关闭 |
| S8a | 按 agent scope 注册和执行上下文的清单重做绑定，并决定是否去掉 N3 |
| Plugin Center | `parse_index` 对齐官方 validator，保留 icon 和 metadata，单独开票 |

**16. Console**：由 Opus 实现。通用渲染器（目标标签、事实卡片、动作摘要）放在同一个领域 Module 里，用单元测试覆盖白名单格式和异常回退。显示说明的 DTO 写进 OpenAPI（ADR-0051）。切片顺序：

| 切片 | 依赖 | 范围 |
| --- | --- | --- |
| UI1 资源显示 | G1 | `resource-workspace-page.tsx`、`dsh-analysis.tsx:88-96`、`investigation-analysis-panel.tsx:92`、`recommendations-section.tsx:52`、`report-page.tsx:183` |
| UI2 事实显示 | G2、S2 第 5 步 | 经 `accepted_facts_in` 渲染 `workbench-page.tsx` 证据表的范围列与结果列（`:453-455`），以及 dsh 分析页、调查页的 fact 卡片（目前只显示 ID） |
| UI3 管理页 | G1/G2 | 两类登记的起草、批准、状态事件与预览（预览使用同一个渲染器）；Plugin Center 显示 icon 和 metadata |
| UI4 建议与审批 | S6/S7 | Governed Action 审批页与建议卡片；报告页新增动作显示，`report-page.tsx:281,339` 的 Kubernetes Change 显示不变 |

## 9. 被否方案

- **每个领域都在 Gateway 写 Adapter**：每增加一类技能，都要改 Gateway、重新发版并审查授权代码。只有需要内容校验的 K8s 保留这种做法。
- **Provider 自己做授权**：Provider 不掌握 User、Team、Binding、撤权和预算的状态，撤销和审计无法统一。
- **插件自己声明权限**：与 ADR-0063「自报 `read_only` 不授予权限」矛盾。dsh manifest 也没有权限字段，共享 Host 无法证明某次调用来自哪个插件。
- **由模型指定目标，Gateway 再校验**：目标成为攻击面，模型可以借拒绝结果的差异探测别人的资源。
- **dsh 用官方 `dsh-mcp-client` 直连 Gateway**：child 进程要持有凭据并有出网能力；header 按实例固定，`callTool` 不带会话身份，S1 的会话绑定因此失效。
- **采用 dsh Web Client，或让插件带前端代码**：违反「插件不带前端代码」的要求，插件代码会进入受信页面，审查面变大。
## 10. 验收方式

G2 与各 UI 切片共同交付一套**虚构网络技能**的离线端到端验收。数据全部合成，Gateway、Runtime、Console 三端都不改代码。

**合成数据**：
- 资源类型 `synthetic.netdevice@1`：`location=provider`、`discovery=manual`、`environment_source=binding`，声明实例锚点。
- 一个 loopback 上的合成 MCP Provider。
- 只读工具 `netdev_interfaces@1`：逐行显示接口表格，`down` 标为 critical。
- 一个只含 `SKILL.md` 的技能 bundle。
- 变更工具 `netdev_bounce_interface@1`：`outcome_query` 指向按执行 ID 查询回执的只读工具 `netdev_bounce_receipt@1`；只做到审批页显示，不执行。

**后端**（`tests/test_gateway_generic_tool_provider.py`，拟新增）：只经管理 Interface 完成登记、状态事件、批准和绑定，再经签名回调调用。断言 Provider 收到的 `target` 来自 Gateway，`accepted_facts_in` 返回 payload 和显示说明。以下反例必须被拒绝：
- 参数带目标字段，或超出 `input_limits`；
- 返回的 `target_id` 不符、违反 `output_schema`、超出大小上限；
- 锚点缺失或无效；
- 资源类型 revision 不匹配；
- 登记中途被停用或撤销；
- Integration revision 或 verification 快照发生变化；
- 存在重复的 capability owner；
- 使用裸名或未登记的规范名；
- `mutate` 工具进入签发；
- scope matcher 遇到未知或缺失字段；
- 显示说明不合法却被批准。

**Runtime**（`tests/test_dsh_runtime_tool_proxy.py -k native`）：
- 真实 rc2 child 只凭 grant 注册合成工具，并完成 generation 确认；
- 没有继承关系的会话看不到这些工具；
- 继承 scope 的子 agent 调用时被拒绝；
- 换 grant 后旧工具消失。

**Console**（Playwright，使用合成 API fixture）：依次走完登记与预览、选目标、证据表（逐行 critical、gaps、来源）、建议、审批页五项。另外检查：格式错误的显示说明回退为通用卡片；超长字段被截断；390 px 宽度下没有横向溢出。

**守门**：测试只使用公开 Interface。另加一个静态检查：通用分派、`tool_proxy.js` 和 Console 通用渲染器里不得出现领域工具名或 `Deployment`。

**对既有决策的影响**：ADR-0064 接受后按 G1/G2 切换。
- 细化 ADR-0063 的工具登记和读取 Adapter；授权、capability、审计、预批准策略和执行容量不变。
- 把 ADR-0016 的目录推广为多资源类型。
- 插件准入仍按 ADR-0059；ADR-0059 提出的通用 Governed Action 由第 7 节定位。
- 接受时同步更新 CONTEXT（资源目标、Tool Provider、Tool Registration、Resource Type、显示说明）和直接相关的 contract。

代价是 Gateway、Runtime、Console 各要泛化一次，并接受第 6 节的残余风险。涉及授权、migration、Runtime 注册和显示说明安全的改动，都须独立审查。

## 已决与待决

v2 的 14 个待决问题已按审查建议和主管裁定定稿，写入正文的位置如下：

- 第 1 项（术语）：决策节导言。
- 第 2 项（批准人）：第 1 节。首版允许起草人自己批准，用户要求时再加双人审批。
- 第 3 项（Connector）、第 12 项（登记来源）：技能包组成。
- 第 4 项（注册时序）、第 5 项（`timeoutMs`，已删除）、第 6 项（Skill）：第 5 节。
- 第 7 项（S3 校验）：第 6、8 节。
- 第 8 项（实例锚点）：第 2 节。
- 第 9 项（Kubernetes Change）、第 11 项（MCP 执行，入口保持关闭）：第 7 节。
- 第 10 项（Environment）：第 2、7 节。
- 第 13 项（`series`）：第 12 节。
- 第 14 项（migration 69，已核实）：第 8 节。

**推迟，不阻塞首版**：通用 Connector、Provider 自动发现、技能包与策略模板导入、图表库、Kubernetes Change 迁入 Governed Actions、MCP mutation 传输。

**不能推迟**：目标注入、精确 revision 与 Provider 绑定、三阶段重验、拒绝审计、通用显示的安全约束。

**新待决问题**：
1. **（2026-10-30 已决）事实 payload 的保留期**：跟随所属的 Chat 或 Investigation，沿用 ADR-0049 的保留层级。所属记录删除或过期时，一并删除 payload；显示说明是登记数据，不跟着删除。原问题：：第 3 节新增的持久化 payload 属于 ADR-0049 的哪一档保留层级；Chat 或 Investigation 删除、过期后，payload 和显示说明怎样处置。
2. **运行验证**：以下三项要等 S1 Runtime 改完，用真实 rc2 child 回归证实：`agent/created` 的注册顺序、已存在 agent 的 generation 确认、继承 scope 下的 `pre-execute` 拒绝。任何一项不成立，第 5 节都回到主管重新决定。
