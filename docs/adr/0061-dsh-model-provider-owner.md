---
status: accepted
date: 2026-10-27
---

# ADR-0061：dsh Model Provider 单 owner 与原生模型接入

状态：Accepted。主管按本轮用户授权接受决策；本地阶段验收已完成，验收环境已停。
接受决策不等于生产发布、真实数据迁移或旧 Diagnosis 全部替换完成。

## 背景与依据

Model Provider 原由 Diagnosis 持有五表、加密凭据、revision、验证和 availability；
Gateway 已有管理鉴权和审计，而上阶段 dsh 仅消费部署时的模型配置。
继续复制配置会形成两个 owner，因此本阶段整体搬迁该 Module，保留现有业务入口。

- 继承 [ADR-0060](0060-dsh-readonly-chat-integration.md) 的常驻 stdio 接入、可信事实和原生历史边界。
- 细化 [ADR-0056](0056-revision-bound-integration-readiness.md) 的模型 owner 与 revision 消费位置。

## 决策

1. **单一配置 owner。** 完整 Model Provider Module 属于独立 dsh 接入父进程，使用专属 DB/ledger。
   Gateway 保留管理员鉴权、CSRF、fresh-auth、审计与签名 HTTPS 代理，不拥有第二份配置或解密 key。
   Gateway migration61 仅新增 nullable 输入 `model_revision`，旧记录为 null；不另建模型调度或轨迹库。
2. **复用原生模型能力。** 固定 SDK/runtime-bin `0.2.1rc2`，使用官方 `llm-pi-ai` 的 OpenAI provider。
   原生 initialize 选择 route/model，resume 不自动输入；不转换模型协议、不复制模型循环。
   管理 test 返回 202，由单次 worker 持有与 save/delete/submit 相同的槽，无排队或自动重试。
   独立 probe 会话仅使用纯本地 `readiness_probe` 工具及 nonce 最终 JSON，不含业务数据或用户轨迹。
3. **精确 revision 与切换。** 新输入绑定 verified+available 且实际 active 的 revision，在途保持不变。
   busy/uncertain 拒绝配置切换；空闲受控重建成功后换 epoch，下一次用户显式输入才使用新配置。
   失败不回落旧配置；配置、verification/availability、插件 profile 和 runtime epoch 各自独立。
4. **父凭据与受限传输。** SDK child 只获得父 loopback `ModelTransport` 的随机 marker。
   真实 model key 留在父进程；每实例绑定单一部署批准目标，逐请求执行 DNS/IP 范围、TLS 原主机名和禁重定向校验。
   只转发 OpenAI 字节；`on_result`/有界 `wait_for_results` 提供父侧可信结果，在精确 native 输入终态后消费。
   完整 HTTP 响应不是 native 成功，SSE `[DONE]` 不是 HTTP EOF；未决结果不得自动重放。
   child 不得获得 Gateway/Connector/业务凭据；Host 仍须受信，loopback marker 不构成恶意插件沙箱，直接出网另由部署策略约束。
5. **限时旧 consumer。** 独立 Diagnosis 服务身份仅允许 current-ready、exact-revision、call-result；管理及 dsh 输入仅允许 Gateway。
   旧 `/chat`、`/change-plans` 每次冻结一次 ready 配置，新 Job 冻结 revision、旧 Job 按原 revision 消费。
   该受信 consumer 仍可接收精确 revision 的 model-only key；不与 SDK child 混淆，不新增业务 capability 或 Job 绑定体系。
6. **完整迁移与历史保留。** 同一维护升级停旧写/验证 worker 后导入五表、原 key/AAD、不可变 revision 和幂等历史。
   源 DB 一致归档；复跑不覆盖 archive/新 owner，冲突或缺 key 拒绝，旧 queued/running 验证不自动重跑。
   current 需显式 native 重验；旧 Diagnosis 不再装配配置 writer 或数据库解密 key，尚存 Job/checkpoint DB 仍可写。
   原生 history 默认保留，Gateway 鉴权后纯查询且不依赖模型 ready；内部全读须有路径/容量/时间门禁，不能以分页代替。
7. **M1 整体退出。** 本阶段不牺牲旧业务；后续补齐 Alert/Investigation、旧 Chat/附件/Handoff、Change Plan 等替代与历史访问。
   替代验收通过的同一切换删除旧 Diagnosis 服务、重复循环/Job/checkpoint/轨迹、入口/部署配置、失效测试及临时 consumer/身份。
   不长期保留 wrapper 或双引擎；企业治理及业务 Incident/Investigation 等 owner 保留。

## 权衡与验收边界

管理入口依赖接入父进程，SDK/模型未 ready 时管理和纯历史仍须可用。
选择空闲重建和用户显式继续，以有限控制流程避免热更新调度、半回合换模型及隐式重放。
单 owner 的代码搬迁已完成；导入工具的合成数据库验证不代表真实用户数据已迁移。

本轮独立 K8s 已取得真实 Connector/具名 Deployment 主流程、忙时拒绝/切换、撤权、
模型服务 503 和实际 Service 无可用 endpoint 的证据。模型为确定性 OpenAI fixture；
同集群 NetworkPolicy 探针的先通→拒绝→批准目标通，仅证明该探针范围。

stage2 Console 真实页面已通过；stage3 容量锁修复已部署并保留存量原生文件，升级未自动调用模型。
实际 runtime 同 Pod 网络命名空间内，批准模型可达，未批准存活目标在移除临时放行后被拒绝；额外外网仅为 blocked observation。
在途 PID1 SIGTERM 为有界中断、非零退出并记录 `drain:incomplete`，不是原回合成功完成；重启不自动调用模型。
旧 turn 显示 failed，用户显式 continue 后新回合完成且不新取数；未配置模型时历史仍可读，输入被拒绝，显式重配可恢复。
真实外模、真实用户 DB 迁移、Kustomize 总装和生产发布未验证，旧 Diagnosis 剩余路径未替代。
