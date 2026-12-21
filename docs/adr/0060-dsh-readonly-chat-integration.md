---
status: accepted
---

# ADR-0060：dsh 常驻执行底座与 Gateway 可信只读接入

状态：Accepted。2026-10-26，主管按本轮用户授权完成架构决策验收，新服务装配已获授权。

## 背景与依据

用户确认以 DeepSeek Harness（dsh）作为 AI 执行底座，复用原生模型循环、Session、事件、结果与轨迹。
Console/Gateway 保留企业入口与治理职责，最终整体替换并清理旧 Diagnosis 自研执行服务。
本阶段先交付一条真实只读产品闭环，整体替换和删除在其验收后的独立阶段实施。

- 既有决策：[ADR-0057](0057-governed-chat-and-investigation-handoff.md)、[ADR-0059](0059-dsh-plugin-governance.md)。

官方 SDK/runtime `0.2.1rc2` 已完成本地执行、持久化、显式继续和原生历史查询验证。
实际 Python SDK 使用本地 stdio 子进程；原生历史验证使用 `sessionQuery`，不是已存在的远程 SDK 服务。
真实 Host 插件已能伪造 SDK 会话通知；未证明 Gateway 越权或原生日志被修改。
因此 Session ID、任务编号和模型回调不能构成用户授权来源。

## 决策

### 独立接入进程与原生执行

新增独立常驻接入进程，通过本地 SDK/stdin/stdout 驱动 dsh；Gateway 经明确的内部 HTTP contract 访问它。
单 active replica 使用一个固定持久目录；共享 dsh 会话存储，不采用每用户 PVC 或每任务容器。
接入进程只负责 transport、原生 SDK 适配、受限展示投影与运行环境，不重写模型循环、事件存储或任务调度。
Gateway 不挂载 dsh 存储；接入进程不读取 `gateway.db`，不新增另一套业务 Job/checkpoint 数据库。

复用现有 Chat Session 的业务 ID 和 owner，新增不可变 `engine`，同一 Chat 不混用两套引擎。
dsh Chat 的输入、状态、历史、轨迹与继续走新的 V1 analysis 子资源，禁止退回旧 Diagnosis 消息执行路径。
Gateway 只持久化业务关联、读授权审计、最小提交回执；原生执行状态从 dsh 投影，避免双份真相。
Chat 分析不是 Investigation Evidence、Approval 或执行授权，不在本阶段自动推进事故治理。

### 用户读授权与事实输入

首版仅允许 `k8s.deployment_status.v1`：查询一个 Resource Catalog 中精确绑定的具名 Deployment。
复用有效 Team、同 Team 的 active SRE Role Binding 和 membership，再检查有效 Service/Resource Binding。
namespace 可见不代表 namespace 全读；Platform Administrator 和变更 Authority 不隐式授予该读权限。
不新建独立读授权管理系统或页面；实际读取还要求 Connector 已 registered、verified 且在线。

Gateway 从真实登录身份授权并解析目标，通过现有 Connector Command 查询。
Gateway 只把脱敏状态白名单作为 facts 交给 dsh，不发送完整 Kubernetes stdout、spec、env 或 Secret。
发出读命令前和交付事实前重查当前权限/绑定；历史访问与用户显式继续也重新鉴权。
追加查询必须在用户页面明确确认固定目标和固定查询类型；模型自报回调、ID 或参数不能自动取数。
只读确认不新增 Approval 对象；写操作继续归 Gateway/审批/Connector，本阶段不接入。

### 单向 transport 与凭据边界

Gateway 单向发出已授权输入；接入进程没有回调 Gateway 查询真实系统的接口。
内部使用 HTTPS 并验证服务端证书；请求以 Ed25519 签名，覆盖 method、path/query、时间、nonce、epoch 与 body 摘要。
Gateway 持签名私钥，接入进程只持验证公钥；接收端校验时效、nonce 重放和 runtime epoch，细节以 Contract v0 为准。
签名仅认证该接入入口，不能在 Gateway 或 Connector 兑换读写权限。
dsh 不接收平台用户 cookie、内部查询服务 token、Connector 凭据或可兑换修改权限的令牌。
不自动挂载 Kubernetes ServiceAccount token；子进程只继承明确允许的环境，不继承平台凭据。

### M1增量：已认证新Alert首轮

主管已确认将固定首次Deployment只读诊断用于新Alert-origin首轮Investigation；这一路径的主体由Gateway在真实bearer/HMAC验证后内部构造，不伪造用户AuthSession。无配置的旧webhook接收行为不授予自动读取或模型权限；payload/label/native通知不能自报授权。
Gateway从可信目录冻结有效Team/Service/精确Deployment binding与revision，读取前后/派发前复查；后续继续和取新数据仍使用真实用户同Team active SRE/membership及当前binding。该增量不改变上述Chat人工读授权规则，也不授予审批或写权限。

Gateway持久化唯一 `dsh_alert_v1` 路由、冻结输入/facts/model/profile与幂等回执，dsh持原生会话/历史。当前operation与原生终态匹配后，严格结果按本轮fact_refs校验，原子投影回已有Investigation/Evidence/Recommendation接口；模型不制造fact或审批字段。GET仅核对既有结果；重启/unknown不重放，已处理终态退出，未明结果有界公平只读轮转。

### 原生历史、失败与显式继续

鉴权后的历史/轨迹 GET 复用原生查询能力，不提交任务、不调用 resume/prompt，也不另建轨迹采集库。
运行进程死亡后可以重启基础服务，但不自动重发业务输入、恢复模型回合或追加查询。
用户显式继续时重新授权并校验当前 cursor；resume 对中断回合的原生修复只发生在该执行路径。
Gateway 与接入进程按 contract 保留幂等回执；发送后结果不明标 uncertain，核对历史，不自动重放。
不承诺分布式恰好一次，也不把读取已完成会话等同于任意中断点的恢复保证。

### profile、插件准入与出网

仅运行管理员批准的可信部署 profile 与精确插件准入快照；原生安装/加载发生在受控准备阶段。
锁定发行包、配置、lockfile 和 artifact digest；运行中不从聊天指令安装插件或改变 profile。
部署层默认拒绝出网，只允许固定模型目的端或不能转发任意 URL 的受控模型代理。
禁止直达 Gateway、Connector、Kubernetes API、元数据地址和其他真实业务系统；禁用不需的 shell/网络工具及日志外送。
缺少业务凭据和工具配置都不能代替上述网络边界，必须有拒绝访问的实际验收证据。
管理员批准 Host 代码即信任其运行时代码；不承诺共享进程隔离恶意 Host 插件，通知只用于展示而非授权。

本 ADR 对 ADR-0059 的后续 Runner 约束作本阶段限定：不向 dsh 发短期业务 capability grant。
ADR-0059 的未来 artifact 签名要求，本阶段收敛为受信部署固定制品、lockfile 与 digest 证据。
这些证据不等同于签名校验；当前不声称已实现 artifact 签名验证，扩大制品分发范围前须另行决策并补齐。

## 迁移退出与影响

本阶段仅冻结旧 Diagnosis 新功能，保留其未迁移路径；不在本次只读接入中执行生产删除或双写。
首条真实闭环验收后，进入独立的整体替换阶段，列清原有业务 contract、历史数据去向和替代验收。
替代验收通过的同一切换变更，删除旧执行服务及专属模型循环、Job/checkpoint/轨迹、启动部署配置和失效测试。
不得把旧 Diagnosis wrapper 留作默认终态；确需滚动兼容时必须写明截止条件、期限和删除票，禁止长期双引擎。
Gateway 企业身份、资源、审批、审计、Connector 与 Incident/Investigation 不属于旧引擎，不能按名称无差别删除。
产品仍可使用“诊断”词汇；最终切换同步正式架构与领域文档，本决策不把 `current-architecture` 改成整体替代已完成状态；这里只同步本节点本地真实验收与环境已停的事实。

验收须覆盖真实双用户读授权、真实受控资源 facts、原生执行/历史、撤权、手动追加/继续、幂等不重放和出网拒绝。
共享存储不提供用户间文件保密承诺；平台权限仍由真实用户入口校验，Host 通知不可提升权限。
代价是新增常驻服务、持久目录与窄 transport 的运维责任；收益是复用原生执行能力且不向运行时交出业务权限。
