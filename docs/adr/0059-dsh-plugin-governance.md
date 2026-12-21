# ADR-0059：dsh 插件中心与企业治理边界

状态：Accepted（第一阶段）

2026-10-26 补充：本阶段 Runner 与制品要求由已接受的 [ADR-0060](0060-dsh-readonly-chat-integration.md) 限定；以下保留第一阶段决策历史。

## 背景

AIOps 需要使用 DeepSeek Harness（dsh）的插件生态，但第三方 dsh 插件可能包含可执行代码、安装脚本、网络访问和凭据使用。模型或普通 User 不能因为插件存在就获得这些能力。

## 决策

Gateway 增加管理员治理的 dsh Plugin Center，分为三个状态层：

1. **Trusted source**：Platform Administrator 添加 HTTPS dsh plugin index。Gateway 读取并校验 dsh `format=1` 索引，固定 npm 版本或 Git commit，只保存脱敏元数据。
2. **Catalog**：索引中的插件和精确版本进入 Gateway-owned catalog。刷新时将已经从索引撤出的插件/版本标记为 withdrawn，保留记录和审计历史。
3. **Approval**：Platform Administrator 对某个精确插件版本执行 allow/revoke，并填写 reason。只有 approved 版本才可以被后续 dsh Runner 安装或绑定到工作流；索引内容变化或版本重新出现时必须重新审查。

Gateway 不安装 npm 包、执行 Git checkout、运行 lifecycle script，也不加载第三方 JavaScript。第一阶段只完成发现、审查、允许清单和审计；后续 Runner 必须在独立进程或 Pod 中执行，并使用短期 capability grant。

## 边界

- dsh Plugin 是可执行扩展；Skill 是引用能力的版本化指导；MCP Integration 是远程工具服务连接，三者不互相冒充。
- 插件版本 approval 不等于 Kubernetes Approval，也不等于允许某个 User 执行变更。
- Plugin Runner 必须再次执行 tenant/resource/capability policy；插件不能直接绕过 Gateway、Connector 或 Execution Grant。
- 企业默认只允许 HTTPS 索引和固定版本来源。HTTP、未固定 Git ref 和未审查版本不进入允许清单；Runner 阶段还必须增加 artifact 签名校验。

## 后续工作

- dsh Runner Adapter：隔离运行时、构建脚本审查、网络/文件/Secret 限制和兼容性检查。
- 通用 Governed Action contract：将 Kubernetes Change 与其他 dsh side-effect action 统一到同一审批/执行/审计生命周期。
- 插件签名、SBOM、漏洞状态、租户级启用范围和更细粒度的紧急撤销。
