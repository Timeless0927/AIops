# AIOps 平台架构概览

**状态**：2026-11-02，补充基础架构视图\
**目的**：为设计者和审查者提供组件关系、数据流向和职责边界的快速参考

---

## 1. 产品定位

**AIOps 智能化运维平台**：
- 接入企业已有监控/日志/集群管理系统（Prometheus、Kubernetes、Loki 等）
- 用 AI 分析这些数据，自动发现问题、根因分析
- 提供智能化运维建议，支持低风险操作的自动执行

**不做的事情**：
- ❌ 不验证企业已有系统的数据可信度（TSDB lineage、历史完整性证明等）
- ❌ 不替代企业的监控系统（Prometheus 是数据源，不是我们管理的）
- ❌ 不重建企业的基础设施（K8s 集群、日志系统等）

**类比**：类似 Datadog、Dynatrace 等商业 AIOps 平台的定位。

---

## 2. 组件与进程边界

```mermaid
graph TB
    subgraph "用户界面"
        Console[Console<br/>React 前端<br/>端口 4189]
    end

    subgraph "核心平台（自研）"
        Gateway[Gateway<br/>授权/审批/审计/工具代理<br/>Python FastAPI<br/>端口 28280<br/>gateway.db]
        Runtime[DSH Runtime<br/>模型执行/父进程<br/>deepseek-harness]
        NotifEngine[Notification Engine<br/>通知发送<br/>notification.db]
    end

    subgraph "后端代理（自研）"
        Connector[Connector<br/>K8s 访问代理<br/>主动领取 Command<br/>connector.db]
        MCP[MCP<br/>Prometheus/Loki 查询<br/>mcp.db]
    end

    subgraph "企业已有系统（外部）"
        K8s[Kubernetes 集群<br/>企业运维团队管理]
        Prom[Prometheus<br/>企业监控系统]
        Loki[Loki<br/>企业日志系统]
        Alert[Alertmanager<br/>企业告警系统]
    end

    Console -->|HTTPS| Gateway
    Gateway -->|签名 callback| Runtime
    Runtime -->|HTTPS 工具调用| Gateway
    Gateway -->|持久化 Command| Connector
    Gateway -->|授权查询| MCP
    Gateway -->|发送通知| NotifEngine
    Connector -->|kubectl/K8s API| K8s
    MCP -->|HTTP query_range| Prom
    MCP -->|HTTP query| Loki
    Alert -->|webhook| Gateway

    style K8s fill:#e1f5ff
    style Prom fill:#e1f5ff
    style Loki fill:#e1f5ff
    style Alert fill:#e1f5ff
```

### 关键原则

1. **Gateway 是唯一授权点**：所有对企业系统的访问必须经过 Gateway 授权
2. **Runtime 不持有凭据**：Runtime 通过 Gateway 代理访问后端，不直连
3. **Connector 主动领取**：Connector 向 Gateway 领取 Command，Gateway 不直连 K8s
4. **数据可信度归后端**：Gateway 不验证 Prometheus/K8s 的数据完整性，信任企业已有系统

---

## 3. 核心数据流

### 3.1 告警自动调查流程

```mermaid
sequenceDiagram
    participant Alert as Alertmanager
    participant GW as Gateway
    participant RT as DSH Runtime
    participant MCP as MCP
    participant Prom as Prometheus
    participant Conn as Connector
    participant K8s as Kubernetes

    Alert->>GW: webhook 告警
    GW->>GW: 创建 Incident<br/>检查自动调查开关
    GW->>RT: 启动 Investigation<br/>绑定资源范围
    RT->>GW: 工具调用: query_metrics
    GW->>GW: 授权检查<br/>记录审计日志
    GW->>MCP: 代理查询
    MCP->>Prom: HTTP /api/v1/query_range
    Prom-->>MCP: 返回指标数据
    MCP-->>GW: 返回结果
    GW-->>RT: 返回数据
    RT->>RT: AI 分析
    RT->>GW: 提交 Recommended Action
    GW->>GW: 检查预批准策略<br/>验证频率/范围限制
    GW->>Conn: 持久化 Command
    Conn->>GW: 领取 Command
    Conn->>K8s: kubectl apply（重启）
    K8s-->>Conn: 执行结果
    Conn-->>GW: 上报结果
    GW->>NotifEngine: 发送通知
```

**关键点**：
- Gateway 做**授权**（检查权限）和**审计**（记录操作），不验证数据可信度
- Runtime 不能自选 Prometheus URL，只能调用 Gateway 登记的 Integration
- 自动执行通过**预批准策略**控制风险（频率限制、范围限制、人工批准策略）

### 3.2 人工调查流程

```mermaid
sequenceDiagram
    participant User as 用户
    participant Console as Console
    participant GW as Gateway
    participant RT as DSH Runtime
    participant MCP as MCP/Connector

    User->>Console: 创建 Investigation<br/>选择 Deployment
    Console->>GW: 提交范围
    GW->>GW: 授权检查<br/>签发 capability
    GW->>RT: 启动 dsh session
    RT->>GW: 工具调用（查指标/Pod）
    GW->>GW: 重验权限<br/>记录审计
    GW->>MCP: 代理调用
    MCP-->>GW: 返回数据
    GW-->>RT: 返回结果
    RT-->>Console: 显示分析结果
    User->>Console: 审批并执行
    Console->>GW: 提交审批
    GW->>GW: 验证 Approval Authority
    GW->>Connector: 执行变更
```

**关键点**：
- 用户显式选择资源范围，Gateway 绑定 capability
- 每次工具调用都重新验证权限（支持在线撤销）
- 变更操作需要人工审批，审批人记录到审计日志

---

## 4. 数据归属与职责

### 4.1 数据库 owner

| 数据库 | 拥有者 | 主要职责 | 典型表 |
|--------|-------|---------|--------|
| `gateway.db` | Gateway | 用户/授权/审批/审计/工具登记/Integration 管理 | `users`, `incidents`, `investigations`, `approvals`, `tool_registrations`, `integrations`, `audit_log` |
| `connector.db` | Connector | K8s Command 持久化/资源缓存 | `commands`, `resources` |
| `mcp.db` | MCP | Integration 状态/查询历史 | `integrations`, `query_cache` |
| `notification.db` | Notification Engine | 通知发送/静默规则 | `messages`, `silences`, `rate_limits` |

### 4.2 模块职责边界

| 模块 | 拥有的状态 | 不拥有的状态 |
|------|-----------|-------------|
| **Gateway** | 授权记录、审批决策、审计日志、Integration 登记、capability 生命周期 | 不拥有 Prometheus 的数据、不拥有 K8s 的 Pod 状态（这些是外部系统的） |
| **Runtime** | 模型上下文、原生历史、工具调用序列 | 不拥有授权决策、不持有后端凭据、不能绕过 Gateway |
| **Connector** | Command 执行状态、资源发现缓存 | 不拥有授权决策（只执行 Gateway 批准的 Command） |
| **MCP** | Integration 健康状态、查询缓存 | 不拥有授权决策、不决定能查什么数据 |

### 4.3 审计与授权原则

**Gateway 负责的"审计"是指**：
- ✅ **操作审计**：记录"谁在什么时候调用了什么工具、传了什么参数"
- ✅ **授权审计**：记录"授权通过/拒绝的原因"
- ✅ **执行审计**：记录"谁批准了什么操作、执行结果是什么"

**不是指**：
- ❌ **数据审计**：证明 Prometheus 的数据没有被篡改、TSDB 历史完整
- ❌ **来源证明**：验证 Prometheus 的配置、WAL 操作日志
- ❌ **生命周期证明**：证明 K8s 资源历史无遗漏、短命 Pod 都被抓到

**数据质量由企业已有系统负责**，Gateway 信任这些系统。

---

## 5. 关键设计决策（ADR 速查）

| ADR | 标题 | 核心决策 |
|-----|------|---------|
| [ADR-0063](adr/0063-dsh-gateway-tool-proxy.md) | dsh 工具经 Gateway 代理 | Runtime 通过签名 HTTPS 回调 Gateway；capability 绑定工具会话；逐次重验授权 |
| [ADR-0064](adr/0064-generic-tool-provider-contract.md) | 通用工具 Provider 契约 | 插件通过 Gateway 注册工具；不直连后端；不持有凭据 |
| [ADR-0013](adr/0013-manually-approved-cluster-mutations.md) | K8s 变更需人工审批 | 默认禁止变更；需显式审批；记录审批人 |
| [ADR-0020](adr/0020-approve-and-execute-is-one-command.md) | 审批与执行是一个命令 | 审批和执行在同一事务；避免 TOCTOU |
| [ADR-0028](adr/0028-gateway-owned-evidence-and-action-gates.md) | Gateway 拥有 Evidence Gate | 只有 Gateway 取证的数据才能作为 Evidence；模型输出不构成授权 |

---

## 6. 重要边界与约束

### 6.1 进程边界

- **Gateway 不直连企业系统**：通过 Connector（K8s）或 MCP（Prometheus/Loki）代理
- **Connector 不直连外网**：只连接配置的 K8s 集群
- **Runtime 不持有业务凭据**：通过 Gateway 代理，使用 capability 授权
- **Console 不直连后端**：只访问 Gateway API

### 6.2 授权边界

- **模型输出不构成授权**：模型可以建议操作，但需要 Gateway 授权才能执行
- **Human Input 不构成授权**：用户的消息不能直接触发变更，需要走审批流程
- **告警不构成授权**：告警只能启动调查，不能直接执行变更（除非匹配预批准策略）
- **插件不能自选后端**：只能调用 Gateway 登记的 Integration

### 6.3 信任边界

**平台信任的主体**（可以执行敏感操作）：
- ✅ 真实用户（经过认证的 User）
- ✅ 自研代码（Gateway、Connector、MCP、Runtime）
- ✅ 批准的告警来源（经过认证的 Alertmanager）

**不信任的主体**（需要严格隔离）：
- ❌ 模型输出（可能被注入攻击）
- ❌ 插件自报的 ID（共享 Host 无法验证）
- ❌ 外部 HTTP 请求（需要验证签名）

**平台信任的数据源**（直接使用其数据）：
- ✅ 企业已有 Prometheus（监控数据）
- ✅ 企业已有 Kubernetes（资源状态）
- ✅ 企业已有 Loki（日志）

**平台不验证这些系统的内部完整性**（TSDB lineage、WAL、资源历史完整性等）。

---

## 7. 典型误解澄清

### 误解 1："Gateway 审计"是指验证数据可信度

**正确理解**：
- Gateway 审计是记录**操作**（谁调用了什么工具）
- 不是验证**数据**（Prometheus 的数据是否被篡改）
- 类比：银行记录"张三在 10:00 查询了余额"，不验证"余额数据库是否被改过"

### 误解 2：需要证明"所有短命 Pod 都被监控抓到"

**正确理解**：
- 尽力匹配 Pod 和指标，匹配不上就标注 `owner_unresolved`
- 这是正常的运维现实（短命 Pod 可能在采样间隔内就结束了）
- 模型看到 `owner_unresolved` 会知道"归属不明确"，这不是系统缺陷

### 误解 3：自动执行需要端到端数据可信证明

**正确理解**：
- 自动执行的风险通过**策略**控制（频率限制、范围限制、人工批准策略）
- 不是通过验证数据可信度控制
- 类比：其他 AIOps 平台（Datadog 自动扩容）也不验证监控数据的 TSDB lineage

### 误解 4：需要为企业已有系统加"防篡改包装"

**正确理解**：
- 这是 AIOps 平台，不是"区块链式审计系统"
- 企业如果不信任自己的 Prometheus，不应该把它登记为 Integration
- 如果未来有合规需求（金融、医疗），可以作为**可选的增强模式**，不是首版必需

---

## 8. 后续设计指南

### 设计新功能时的检查清单

1. **这个功能属于哪个组件？**
   - 参考上面的"模块职责边界"表
   - 如果跨多个组件，画个序列图

2. **是否需要授权？**
   - 如果访问企业系统，必须经过 Gateway 授权
   - 如果是变更操作，必须有审批

3. **是否需要审计？**
   - 记录操作日志（谁、什么时候、做了什么）
   - 不需要验证数据可信度

4. **是否信任外部输入？**
   - 模型输出、插件自报、HTTP body 都不可信
   - 只信任 Gateway 的授权决策

5. **数据归属是否清晰？**
   - 每个状态都有明确的 owner
   - 不跨进程共享可变状态

### 审查设计时的红旗信号

🚩 **出现这些词要警惕**：
- "验证 Prometheus 配置"
- "证明 TSDB 历史完整性"
- "证明 K8s 资源无遗漏"
- "source proof"、"lineage"、"coverage proof"
- "防篡改"、"可信证明"、"端到端签名"

→ 这些可能意味着设计偏离了 AIOps 平台定位，走向了"区块链式审计系统"。

🚩 **出现这些依赖要警惕**：
- MCP 读取 Gateway 内部状态（反向依赖）
- Runtime 直连 Prometheus（绕过授权）
- Connector 创建新的授权决策（职责混乱）

→ 这些可能意味着进程边界被破坏。

---

## 9. 当前架构的已知限制

### 9.1 试点阶段的简化

- **单 Prometheus Integration**：首版只支持一个 Prometheus 实例
- **单 Deployment 查询**：暂不支持同时查询多个 Deployment
- **封闭历史窗口**：不支持实时查询（`end=now`）
- **稳定服务优先**：短命批处理任务（生命周期 <15 秒）可能归属不完整

### 9.2 未来扩展方向

- **多 Prometheus 支持**：允许登记多个 Prometheus Integration
- **实时查询**：支持 `end=now` 的查询（需要处理"正在写入"的数据）
- **更多数据源**：Loki、Topology、CMDB、APM 等
- **更细粒度的归属**：支持 Pod → Container → Process 的多级归属

### 9.3 不打算做的事情（明确排除）

- ❌ 验证企业已有系统的数据完整性（TSDB lineage、资源历史完整性）
- ❌ 成为通用的"可信证明平台"
- ❌ 支持任意外部 Prometheus（不受平台控制的）
- ❌ 保留旧 Diagnosis 的历史数据（只有试点数据，不迁移）

---

## 10. 参考文档

- **架构决策**：[docs/adr/](adr/) 目录
- **当前实现状态**：[docs/current-architecture.md](current-architecture.md)

---

**最后更新**：2026-11-02\
**维护者**：主管负责保持此文档与实际架构一致
