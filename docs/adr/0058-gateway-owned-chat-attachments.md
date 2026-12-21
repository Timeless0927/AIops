---
status: accepted
---

# Gateway 拥有 Chat Attachment；病毒扫描为默认关闭的独立可选能力

原 Gateway owner 决策保持接受。2026-11-06 的可选扫描修订已按阶段 1 独审 B0/N1 接受；本文不表示实现或部署已通过，也不回填此前 scanner 加载失败与 unknown。

## 归属与不变边界

附件上传和使用保留。Chat Session 的业务归属与 Chat Attachment 状态由 Gateway 管理；附件字节留在 Gateway 既有持久卷，metadata 留在 `gateway.db`。dsh 原生历史继续由 Runtime 管理，不建立第二个 Chat 或附件存储 owner。浏览器只访问经认证的 Gateway 端点，不直连 scanner、对象存储或 Runtime，不接 assistant-ui Cloud。

扫描开关不改变 owner/session/expiry 鉴权、CSRF、幂等、操作审计、隐私、retention 和 Handoff 保留引用。大小、数量、后缀/MIME/真实格式、解析、敏感内容检查和模型输入容量限制持续生效：单文件 20MiB、每消息 5 个/50MiB、每附件提取文本 1MiB、图片 20M pixels；现有 native/provider 容量门保持。附件始终是非可信用户上下文；Handoff 只保留为 Human Input，不成为 Evidence、Approval 或执行授权。扫描通过也不授予访问企业系统或改变 Kubernetes 状态的权限。

## 最小部署配置

仅新增一个开关 `AIOPS_CHAT_SCANNER_ENABLED=false`；缺省或显式 `false` 关闭，显式 `true` 开启，通过部署配置及 Gateway 重启切换，不新增管理页、配置中心、插件层或通用策略框架。

沿用 `AIOPS_CHAT_SCANNER_HOST`、`AIOPS_CHAT_SCANNER_PORT`（缺省 `3310`）、`AIOPS_CHAT_SCANNER_TIMEOUT`（缺省 `5` 秒）的端点配置。关闭时不连接 scanner、不要求端点或 scanner 对象存在；开启时仅附件操作使用指定内部 ClamAV INSTREAM 端点。开关值非法，或开启时端点/端口/超时非法，附件处理按 `scanner_error` 拒绝，不能默认为关闭；这不使登录、管理或核心 readiness 失败。环境读取与网络 I/O 在装配/Adapter，`ChatAttachments` 接收当前模式及 scanner callable；`main.py` 只读取配置、装配和分发。

## 扫描、ready 与重试

只新增内部可空字段 `scan_sha256`：仅真实 scanner 返回 clean 时写入本次字节摘要；关闭、超时、异常和恶意结果均不得写入。既有行缺少此事实时保持 NULL，不从历史 `ready`、幂等回执或 blob 去重推断 clean，不批量补造扫描通过。沿用现有 lifecycle 与失败/重试端点，不新增公开状态枚举或扫描管理 API。

| 情况 | 附件结果与使用门禁 |
| --- | --- |
| 关闭，新上传通过全部既有非扫描检查 | 可 `ready`，`scan_sha256=NULL`，不产生 `scanning` 或 clean 记录。 |
| 开启，真实扫描 clean，且非扫描检查通过 | 可 `ready`，必须有 `scan_sha256 == sha256`。同摘要已持有的真实 clean 事实可复用，不为每次使用额外探测 scanner。 |
| 开启，scanner 不可用/超时或响应异常 | 沿用 `failed` 与 `scanner_unavailable` / `scanner_error`；保留可重试字节，只暂停需要扫描的附件处理，不降级为未扫描放行。 |
| 发现恶意文件 | 沿用 `rejected / malware_detected`，清除暂存；该 attachment 的拒绝为终态，PUT、retry、幂等快返和切换关闭均不能洗白。 |
| 格式、解析、敏感内容等拒绝 | 维持原错误及限制；关闭扫描不能直接转 `ready`。 |

公开 `ready` 只表示附件在**当前配置**下通过使用门，不等同于 clean。关闭切开启后，持久化为 `ready` 但没有匹配扫描摘要的附件，GET/list 只读投影为 `failed / scan_required`，不扫描、不改历史回执；下载、新绑定、投递和新 Handoff 同样拒绝。用户显式调用既有 retry，以新幂等 key 对保留字节扫描；需要从 blob 取字节时先核对大小/摘要，再处理。retry 不改变既有 `input_id`、`message_id` 或已投递事实，不重发模型输入。已无字节则沿用 `attachment_unavailable`，不伪造恢复。

所有使用入口共用附件 Module 的当前门禁。尤其 `upload` 的同摘要 `ready` 快返必须验当前扫描摘要；同 key 重放只返回当前授权投影，不能重扫、放行或重派发。开启转关闭后，之前只因 scanner 失败的附件可显式 retry，但仍须完成原非扫描检查；既有恶意拒绝不得清除。切换通过旧 Gateway worker 停止/排空后启动新配置完成，不能让关闭模式的旧 worker 并行接受开启后的新处理。

原生会话继续输入会复用旧附件上下文，因此投递前除本次附件外，还须检查该 Chat 已绑定的附件，不能用空 `attachment_ids` 绕过开启门。只读历史、原回执和已保留 Human Input 不自动扫描或重放；新 Handoff 引用附件时经同一门禁。已执行/已投递的历史事实不因切换改写。

## 独立部署与验收边界

Gateway Deployment 删除 scanner sidecar、scanner seed/init、签名库卷和 scanner 探针依赖；Gateway 数据卷、身份与核心健康检查保持。scanner 使用独立 Deployment/ClusterIP Service，仅接收 Gateway 所需 TCP 3310；必要 NetworkPolicy 限同 namespace Gateway 访问，scanner 自有启动、签名库和健康探针不进入 Gateway 的启动或 readiness 链。默认部署不包含 scanner，也不等待其镜像/签名加载。显式开启但 scanner 未部署或不可用时，仅附件 fail closed，登录、管理、无附件核心功能照常按自身条件工作。

后续必须核对 base、pilot、rc-bundled-digest、dsh-closed 及其继承消费者，删除 Gateway 上按容器下标固定 scanner 的 patch；不能只验证一个 render。独立 scanner 清单由操作者按需组合，开关仍只有上述一个。实施文件、owner、selector 与体量门禁见本任务票。本阶段不启动产品服务、不做 VM/网络/数据库/秘密操作，不改变四关闭态、旧 Plugin revoked/gen3、现存数据/凭据/PVC 或外部未提交文件。
