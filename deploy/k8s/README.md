# AIOps Native Kubernetes YAML

本目录提供 AIOps 独立进程的原生 Kubernetes YAML，不使用 Helm。2026-11-09 状态对齐：S5 P4 源码与 P5 制品/声明/验收工具分片已限定接受，旧 Diagnosis 服务、镜像 target、专属入口与临时模型 consumer 已退出。

当前 dsh 安装声明入口为 [dsh-closed overlay](overlays/dsh-closed/kustomization.yaml)，组合 pilot 与独立 Runtime。准备和安装安全门禁见 [dsh 部署说明](../dsh/README.md)。

## Services

- `aiops-gateway`: Gateway HTTP service on port `8080`; Console source lives in `apps/aiops_console_web`, builds as an independent artifact, and talks to Gateway `/api/v1/*` and `/auth/*`.
- `aiops-connector`: cluster connector on port `8081` with a scoped ServiceAccount and Role.
- `aiops-dsh-runtime`：由 dsh-closed 组合的独立 DSH Runtime，HTTPS `8086`、独占 `aiops-dsh-data`，不挂 ServiceAccount token；Model Provider 由父进程单一持有。
- `aiops-notification`: internal Notification Engine on port `8086` with `notification.db` on `aiops-notification-data`; only Gateway may call its acceptance and administration APIs, and Destination credentials use a separately mounted encryption key.
- `aiops-mcp-prometheus`: Prometheus MCP HTTP service on port `8083`.
- `aiops-mcp-loki`: Loki MCP HTTP service on port `8084`.
- `aiops-mcp-topology`: Topology MCP HTTP service on port `8085`.

Topology MCP 独占 RWO、1Gi 的 `aiops-topology-data` PVC，挂载到 `/data`；`AIOPS_TOPOLOGY_DB_PATH` 显式配置为 `/data/aiops/topology.db`，也是未配置时的默认值。它不再读取 `AIOPS_DATA_DIR`，不挂载 Diagnosis 的 `aiops-diagnosis-data`；旧 Diagnosis 专属 PVC 声明已退出；既有现场卷若存在则保留，不因声明变化删除。本变更不迁移旧数据，也不提供 Topology writer 或 dsh 工具入口；Gateway 不直接打开该库。

Base manifests live in `deploy/k8s/base/`; `deploy/k8s/kustomization.yaml` composes the base with `namespace.yaml`. Kustomize overlays provide the dev profiles:

- `overlays/dev-bundled`: deploys AIOps plus API-compatible bundled dev Prometheus/Loki backends, `payment-api`, and a synthetic Loki log Job. The dev backends run from the same registry as the AIOps images so the development cluster does not depend on Docker Hub pulls.
The `dev-external` profile points MCP services at existing Prometheus/Loki backends and opens the connector to the namespaces you actually want to diagnose. Before applying `dev-external`, edit `AIOPS_NAMESPACE_SCOPE` in `overlays/dev-external/kustomization.yaml` to the comma-separated list of business namespaces to diagnose — it defaults to `default,prod` as a placeholder, not `aiops-dev` (the AIOps platform namespace is usually not a diagnosis target, and pinning the scope there makes K8s evidence collection a no-op). Also confirm `PROMETHEUS_URL` and `LOKI_URL` point at backends that carry real data for those namespaces; the in-file comments mark the lines to edit.
- `overlays/dev-disabled`: deploys AIOps with `PROMETHEUS_URL` and `LOKI_URL` empty; MCP query calls should degrade with `backend_unavailable`.
- `overlays/rc-bundled-digest`: release-candidate bundled profile pinned to immutable CI image digests. It renders head-scoped Job `aiops-loki-synthetic-log-rc-454bd0c` instead of reusing the default or previous RC fixed-name Jobs, so retained Jobs with older immutable pod templates do not block apply. It includes Topology MCP with a pinned split-image digest; it is not the current dsh installation entry.
- `overlays/dev-remediation-rbac`: opt-in RBAC extension for `pods/exec`, `pods/attach`, and workload `patch/update`. Do not apply it for the default health/validate profiles.

## Image Tags And Digests

### 附件扫描：默认关闭，按需独立组合

附件上传和使用保留。所有核心默认 root（base、aggregate、pilot、rc、dsh-closed 及继承的 dev/console）均设置 `AIOPS_CHAT_SCANNER_ENABLED=false`，不包含 scanner Deployment/Service，不拉取其镜像或等待签名库。Gateway 保留数据、身份、原有 Guard 与核心 probes；登录、管理和核心 Ready 不依赖 scanner。关闭扫描仍执行鉴权、CSRF、大小、格式、解析、敏感内容、审计和模型输入限制，`ready` 不等于真实扫描 clean。

唯一开关为 `AIOPS_CHAT_SCANNER_ENABLED`；沿用 `AIOPS_CHAT_SCANNER_HOST`、`AIOPS_CHAT_SCANNER_PORT=3310`、`AIOPS_CHAT_SCANNER_TIMEOUT=5`（秒）。显式开启只使需扫描的附件 fail closed：不可达/超时为 `scanner_unavailable`，非法配置/异常沿既有 `scanner_error`，不使核心登录、管理或 readiness 失败。不开管理页/配置中心；完整生命周期以 [ADR-0058](../../docs/adr/0058-gateway-owned-chat-attachments.md) 为准。

复用 [attachment-scanner component](attachment-scanner/kustomization.yaml)，在一个本地组合目录同时设置 namespace、核心资源和 component。例如在仓库根新建操作者自有的 `scanner-enabled/kustomization.yaml`：

```yaml
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: aiops-system
resources:
  - ../deploy/k8s/pilot
components:
  - ../deploy/k8s/attachment-scanner
```

`kubectl kustomize scanner-enabled` 仅做本地 render。component 同时加入独立 scanner、开关 true 和同 namespace Service 端点；不用为每个 root 复制 overlay。替换 resources 可选 base/aggregate、rc、dsh-closed 或 dev/console；namespace 必须匹配该 root（`aiops`、`aiops-dev`、`aiops-system` 或 `aiops-console-next-mvp`）。`dev-remediation-rbac` 只有 RBAC，须与 base 等核心资源共同组合，不能单独部署 Gateway。

scanner 固定复用已有 ClamAV digest `4de20bd9ab45a4b763c5412b769217ef5082572ebc8a63aff1a77943419e5dd8`，独占有界 emptyDir 签名库，不挂 Gateway 数据、身份或用户凭据，不新建业务 PVC。只有 ClusterIP TCP3310，无公网 Service/Ingress，浏览器仍只访问 Gateway。component 只加入 scanner 自身的隔离策略，入站仅允许同 namespace Gateway TCP3310；其余 Pod/namespace 不获此访问权。连接回复由已建立连接规则允许，不放开 scanner 主动访问 Gateway。

启用扫描不改变 Gateway 原有出站隔离。没有 Gateway Egress 隔离的部署无需新增 Gateway 出站策略，自定义核心端点无需因扫描另补放行。已有 default-deny 的部署，由现有网络配置仅追加 Gateway 到同 namespace scanner 的 TCP3310 许可，保留原核心许可与拒绝边界；不新增 all-egress 或通用443/6443许可。以下片段只供既有隔离配置按需纳入，不属于通用 component，namespace 随现有网络配置设定：

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: aiops-gateway-scanner-egress
  namespace: aiops
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/name: aiops-gateway
  policyTypes: [Egress]
  egress:
    - to:
        - podSelector:
            matchLabels:
              app.kubernetes.io/name: aiops-chat-attachment-scanner
      ports:
        - {protocol: TCP, port: 3310}
```

scanner 签名更新出口由自身策略管理，仅可访问 kube-dns 与公网 HTTP80/HTTPS443；标准 NetworkPolicy 无法按 CDN 域名过滤，因此公网 CIDR 排除私网、loopback 和 link-local，企业需更窄出口时使用批准更新镜像站/代理并同步收窄 scanner 规则。CNI 必须实际执行 NetworkPolicy；本地 render 不证明现场 enforcement。

默认 scanner 的空签名卷会触发固定镜像 `/init` 的首次 FreshClam 下载，随后由 FreshClam 更新；需要网络、时间与容量预算。`FailIfCvdOlderThan=7` 拒绝用过期库启动；startup/readiness/liveness 要求数值 loopback 的 PING/PONG，属于 scanner 自己的依赖链。600 秒 startup 预算与资源限制只是声明值，未证明足以加载；PING/PONG 也不证明长驻签名持续新鲜或恶意检测通过。

离线环境可用操作者 patch 把 `signatures` 替换为 scanner 专用批准签名卷，并覆盖 command 直接执行 `/usr/sbin/clamd --foreground=true --config-file=<批准配置路径>`，跳过会首次联网的 `/init`，删除 scanner 更新出口。批准配置须保留 TCP3310/`TCPAddr 0.0.0.0`、签名库路径及有效期拒绝，不得关闭 clamd 或放松扫描语义；只设 `CLAMAV_NO_FRESHCLAMD=true` 无法保证无首次下载。离线包须先核固定文件 SHA、官方签名、版本/构建时间、最大年龄/窗口截止，并验证加载及截止前拒绝机制；不能直接复用过期镜像种子宣称新鲜。已有本地声明和历史加载失败/unknown 独立保留，本次没有运行镜像、验证签名库加载或证明现场通过。

启闭切换由部署配置和 Gateway 重启完成：先停止/排空旧 worker，再启动新配置，避免新旧模式并行。开启后旧未扫描附件需用户显式 retry；历史/回执不自动扫描或投递，已拒绝恶意附件不能因关闭扫描洗白。关闭时移除 component 并恢复开关 false；Kustomize 不自动删除此前部署的独立对象，清理由部署 owner 精确处理，不涉及 Gateway 数据卷。

The split images are built from repository Dockerfile path `Dockerfile.aiops`.

Service build targets:

| Service image | Docker target | Runtime copy scope |
| --- | --- | --- |
| `aiops-gateway` | `gateway` | `apps/aiops_k8s_gateway/`, `apps/service_http.py`, `aiops/`, `runtime/service_image_smoke.py`, `deploy/entrypoint-gateway.sh` |
| `aiops-verification` | `verification` | `verification_service/` 与 `runtime/service_image_smoke.py`；不包含产品 process、kubectl 或 credential client |
| `aiops-connectors` | `connectors` | `apps/cluster_connector/`, `apps/service_http.py`, `aiops/`, `runtime/service_image_smoke.py`, `deploy/entrypoint-connector.sh` |
| `aiops-notification` | `notification` | `notification_service/`, `apps/internal_auth.py`, `apps/service_http.py`, `aiops/contracts/`, `deploy/entrypoint-notification.sh` |
| `aiops-mcp-prometheus` | `mcp-prometheus` | `apps/mcp_prometheus/`, `apps/observability_http.py`, `apps/service_http.py`, `aiops/`, Prometheus/query/audit `toolsets` files, `runtime/service_image_smoke.py`, `deploy/entrypoint-mcp-prometheus.sh` |
| `aiops-mcp-loki` | `mcp-loki` | `apps/mcp_loki/`, `apps/observability_http.py`, `apps/service_http.py`, `aiops/`, Loki/query/audit `toolsets` files, `runtime/service_image_smoke.py`, `deploy/entrypoint-mcp-loki.sh` |
| `aiops-mcp-topology` | `mcp-topology` | `apps/mcp_topology/`, `apps/observability_http.py`, `apps/service_http.py`, `aiops/`, `runtime/service_image_smoke.py`, `deploy/entrypoint-mcp-topology.sh` |

DSH Runtime 使用独立 [Dockerfile.dsh](../Dockerfile.dsh) 与 [entrypoint-dsh.sh](../entrypoint-dsh.sh)，不恢复旧 `diagnosis` target；Console 也使用自己的独立 artifact。

`.dockerignore` excludes non-runtime build-context content such as `.git`, `.github`, `.agents`, caches, `tests/`, `docs/`, `deploy/k8s/`, root docs, logs, and compose files. The Dockerfile must not use `COPY . /app`; each target should copy only the runtime files it needs.

Build examples:

```bash
docker build -f Dockerfile.aiops --target gateway -t registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-gateway:dev .
docker build -f Dockerfile.aiops --target verification -t registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-verification:dev .
docker build -f Dockerfile.aiops --target connectors -t registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-connectors:dev .
docker build -f Dockerfile.aiops --target notification -t registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-notification:dev .
docker build -f Dockerfile.aiops --target mcp-prometheus -t registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-mcp-prometheus:dev .
docker build -f Dockerfile.aiops --target mcp-loki -t registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-mcp-loki:dev .
docker build -f Dockerfile.aiops --target mcp-topology -t registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-mcp-topology:dev .
```

Local images are only a platform smoke precheck. QA and release verification must use candidate image digests produced by GitHub Actions.

GitHub Actions publishes each production split service to its own repository so rendered Kubernetes YAML remains auditable from `kubectl get deployments -o yaml`:

```text
registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-gateway
registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-verification
registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-connectors
registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-notification
registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-mcp-prometheus
registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-mcp-loki
registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-mcp-topology
```

开发分支 push 不触发镜像工作流，草稿 PR 跳过构建。转为正式评审后，服务镜像执行构建和 smoke 检查，Console 按变更路径执行检查，PR 均不发布镜像。

合入 `main` 后，服务镜像自动发布 `latest` 和 `<short-sha>`，发布脚本 `scripts/release_local_images.py` 仅接受 `main`。Console 仍支持按路径自动构建和手动触发，部署需单独审批。

```text
registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-gateway:latest
registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-gateway:<short-sha>
```

For digest pinning, replace each Deployment `image:` value with the published digest form:

```yaml
image: registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-gateway@sha256:<gateway-digest>
```

Use one digest per split service Deployment.

Bundled dev/test observability components intentionally reuse the corresponding MCP service images: `aiops-dev-prometheus` and the synthetic `payment-api` use `aiops-mcp-prometheus`, while `aiops-dev-loki`, Loki smoke helpers, and synthetic Loki Jobs use `aiops-mcp-loki`. They run inline Python compatibility handlers from the manifest, not separate production Prometheus or Loki server binaries.

## Runtime Config

Runtime non-secret values are in `base/configmap.yaml` under `aiops-runtime-config`.

Important profile values:

- `AIOPS_CONNECTOR_URL`: Gateway to connector URL.
- `AIOPS_CONNECTOR_GATEWAY_URL`: Connector 使用的外部 HTTPS Gateway URL；只有 Docker Compose 等显式 development smoke 才设置 `AIOPS_CONNECTOR_ALLOW_INSECURE_GATEWAY=true`。
- `AIOPS_CONNECTOR_CREDENTIAL`: `/admin` 创建 Connector Enrollment 时一次性返回的独立 credential；只保存在受管 Cluster 的 Secret 中。
- `AIOPS_CONNECTOR_HEARTBEAT_SECONDS`: Connector 主动注册和 heartbeat 周期，默认 `30` 秒。
- `AIOPS_CONSOLE_BASE_URL`: internal Console base URL used by Feishu notification-only buttons.
- `AIOPS_NOTIFICATION_CHANNELS_JSON`: service/team to Feishu chat mapping for Gateway Notification Center.
- `AIOPS_NOTIFICATION_MAX_ATTEMPTS`: Notification Engine 每轮 Delivery 在 dead-letter 前的最大尝试次数。
- `AIOPS_NOTIFICATION_RETRY_DELAY_SECONDS`: Notification Engine bounded exponential backoff 的初始秒数；Provider `Retry-After` 在上限内优先。
- `PROMETHEUS_URL`: Prometheus backend for `aiops-mcp-prometheus`.
- `LOKI_URL`: Loki backend for `aiops-mcp-loki`.
- `AIOPS_NAMESPACE_SCOPE`: connector namespace scope — comma-separated list of namespaces to collect Kubernetes evidence from. Must cover the real diagnosis targets; `aiops-dev` (the AIOps platform namespace) is usually not a diagnosis target.
- `AIOPS_ALERTMANAGER_WEBHOOK_TOKEN`: bearer token accepted only by Gateway `/webhooks/alertmanager` for Alertmanager automatic routing.
- `AIOPS_INTERNAL_TOKEN_FILE`: Kubernetes 注入的 `aiops-internal` audience projected token 路径；进程会在每次内部请求前重新读取，以支持短期 token 轮换。
- `AIOPS_POD_NAMESPACE`: 由 Downward API 注入，用于将 TokenReview 返回的 ServiceAccount identity 限制在当前 namespace。

Console 首次登录使用 `aiops-runtime-secret` 中的 `AIOPS_BOOTSTRAP_ADMIN_PASSWORD`，用户名默认为 `admin`。Gateway 只把 Argon2id hash 写入 `gateway.db`；不要在 ConfigMap 中保存明文密码。

`base/secret.example.yaml` is an example file only. It is not part of the default base or dev profile kustomizations because applying a placeholder Secret would overwrite real credentials with `replace-me` values.

Notification Engine 启动前必须在目标 namespace 创建独立数据库加密 key。该 Secret 只读挂载为 `/var/run/secrets/aiops-notification/key`，没有 environment variable fallback，也不得与 `aiops-notification-data` PVC 一起保存：

```bash
kubectl -n aiops-dev create secret generic aiops-notification-encryption \
  --from-literal=key="$(openssl rand -base64 32)" \
  --dry-run=client -o yaml | kubectl apply -f -
```

不要在已有 Destination 时直接轮换或删除该 key；丢失 key 后现有 ciphertext 无法恢复，必须重新录入 Destination credential。

Create or update the real Secret in the same namespace as the selected profile before running real Feishu/model flows. Default dev namespace:

```bash
kubectl -n aiops-dev create secret generic aiops-runtime-secret \
  --from-literal=AIOPS_BOOTSTRAP_ADMIN_PASSWORD='<strong-bootstrap-password>' \
  --from-literal=FEISHU_APP_ID='<real-feishu-app-id>' \
  --from-literal=FEISHU_APP_SECRET='<real-feishu-app-secret>' \
  --from-literal=FEISHU_VERIFICATION_TOKEN='' \
  --from-literal=FEISHU_ENCRYPT_KEY='' \
  --from-literal=AIOPS_MODEL_API_KEY='<real-model-api-key>' \
  --from-literal=AIOPS_ALERTMANAGER_WEBHOOK_TOKEN='<opaque-alertmanager-webhook-token>' \
  --dry-run=client -o yaml | kubectl apply -f -
```

If you change the overlay `namespace:` value, use that same namespace in `kubectl -n <namespace> create secret ...`. The Deployments mark `aiops-runtime-secret` optional so health and profile smoke can run with placeholders, but production-like Feishu/model flows require the namespace-local real Secret.

Do not apply `base/secret.example.yaml` directly to a namespace that already has real credentials unless you intentionally want to overwrite `aiops-runtime-secret` with placeholder values. If a dev-only placeholder Secret is needed for a future smoke profile, keep it in a clearly named opt-in overlay and delete it before using real credentials.

Before RC or product-like validation, verify the retained dev Secret is not still using the placeholder values:

```bash
kubectl -n aiops-dev get secret aiops-runtime-secret \
  -o jsonpath='{.data.FEISHU_APP_ID}' | base64 -d
kubectl -n aiops-dev get secret aiops-runtime-secret \
  -o jsonpath='{.data.AIOPS_MODEL_API_KEY}' | base64 -d
```

If either command prints `replace-me`, update the real Secret in `aiops-dev` with the namespace-local `kubectl create secret ... --dry-run=client -o yaml | kubectl apply -f -` command above before validating Feishu/model flows. A retained placeholder Secret is not a valid real configuration and a reality/product-like validation must not pass Feishu/model checks while it remains in that state. Applying any default or RC kustomize profile will not create or overwrite this Secret.

## RBAC Boundary

Gateway 和三个 MCP 进程分别使用独立 ServiceAccount。每个 Pod 挂载 audience 为 `aiops-internal`、有效期一小时的 projected token；接收端通过 Kubernetes TokenReview 认证，并按调用链中的 ServiceAccount 名称授权。`aiops-token-reviewer` ClusterRole 只授予 `tokenreviews.create`，不分发内部静态 secret。

三个 MCP Service 的内部调用身份与 ingress 按现用 Gateway 调用链约束，Service 保持 ClusterIP，不向浏览器公开。旧 Diagnosis peer 与专属写回/读取路由已删除；Gateway 同时承载 Console、Alertmanager 与 Connector 外部身份边界，NetworkPolicy 不能代替应用层按路由鉴权。Console session、Alertmanager token 和 Connector Enrollment 不使用该 Service Identity。DSH Runtime 单独使用 TLS/签名身份；工具回调须另有精确接线和授权，不沿用旧 Diagnosis token 或放宽策略。

Gateway 的 TLS Ingress 只转发 `/auth`、`/api`、`/webhooks/alertmanager` 和 `/connectors`；它不转发 `/diagnosis`、`/incidents` 或 `/k8s/read`。部署前将 `aiops.example.com` 和 `aiops-gateway-tls` 替换为真实 host 与 TLS Secret。缺少 TLS Secret 或 Ingress controller 时，外部入口应保持不可用，不得改回 NodePort 绕过。

Docker Compose 只用于镜像、健康检查和本地连通性 smoke；受保护的内部业务 route 只在 Kubernetes 部署中受支持。

The default `aiops-connector` Role is read-only and supports observation/validation only:

- core resources `pods`, `pods/log`, `events`, `services`, `configmaps`: `get`, `list`, `watch`
- apps resources `deployments`, `statefulsets`, `daemonsets`, `replicasets`: `get`, `list`, `watch`

Mutation-capable permissions are not part of the default bundled/external/disabled profiles. To inspect the opt-in Generic Change execution RBAC:

```bash
kubectl kustomize deploy/k8s/overlays/dev-remediation-rbac
```

Apply it only for a controlled Generic Change test with the required Gateway authorization, Phase Approval, API Server dry-run, audit, execution lock, post-check, and reconciliation guardrails:

```bash
kubectl apply -k deploy/k8s/overlays/dev-remediation-rbac
```

When the test ends, remove the scoped execution permission:

```bash
kubectl delete -k deploy/k8s/overlays/dev-remediation-rbac
```

## Deploy

Default development namespace is `aiops-dev`.

Bundled profile:

```bash
kubectl apply -k deploy/k8s/overlays/dev-bundled
```

External observability profile:

```bash
kubectl apply -k deploy/k8s/overlays/dev-external
```

Before applying `dev-external`, set `AIOPS_NAMESPACE_SCOPE` to the namespaces you want to diagnose and point `PROMETHEUS_URL`/`LOKI_URL` at backends that actually have data for them. See the in-file comments in `overlays/dev-external/kustomization.yaml`.

配置变化后，应由部署 owner 在维护窗口更新对应现用进程并核对实际生效配置；不能只凭render认定运行配置已更新。旧Diagnosis rollout/env检查已退出，不为沿用旧smoke恢复它。dsh正向接线、模型出口和S3配置分别按dsh部署说明验收，保持鉴权、scope、超时及失败关闭要求。

Disabled observability profile:

```bash
kubectl apply -k deploy/k8s/overlays/dev-disabled
```

RC digest-pinned bundled profile:

```bash
kubectl apply -k deploy/k8s/overlays/rc-bundled-digest
```

To use a different namespace, change the `namespace:` field in the selected overlay.

## Profile Switching And Deletion

The dev profiles share namespace `aiops-dev`. `kubectl apply -k` updates or creates resources but does not delete resources that are no longer part of the newly selected profile.

To switch from bundled to external or disabled without retaining bundled-only resources, delete the old profile first:

```bash
kubectl delete -k deploy/k8s/overlays/dev-bundled
kubectl apply -k deploy/k8s/overlays/dev-external
```

To switch back to bundled:

```bash
kubectl delete -k deploy/k8s/overlays/dev-external
kubectl apply -k deploy/k8s/overlays/dev-bundled
```

If remediation RBAC was applied, remove it independently when the controlled test ends:

```bash
kubectl delete -k deploy/k8s/overlays/dev-remediation-rbac
```

For AIO-71 development validation, keep `dev-bundled` resources after smoke unless explicitly asked to clean them up.

When switching from `dev-bundled` to `rc-bundled-digest`, existing Deployments and Services are updated in place. Kubernetes Job pod templates are immutable, so the RC overlay does not mutate retained default or previous RC Jobs. It creates a head-scoped Job `aiops-loki-synthetic-log-rc-454bd0c` with the pinned Loki digest. If the old default Job is no longer needed, delete it explicitly:

```bash
kubectl -n aiops-dev delete job aiops-loki-synthetic-log
```

## Verify

Wait for the core split services:

```bash
kubectl -n aiops-dev rollout status deploy/aiops-gateway --timeout=180s
kubectl -n aiops-dev rollout status deploy/aiops-connector --timeout=180s
kubectl -n aiops-dev rollout status deploy/aiops-mcp-prometheus --timeout=180s
kubectl -n aiops-dev rollout status deploy/aiops-mcp-loki --timeout=180s
kubectl -n aiops-dev rollout status deploy/aiops-mcp-topology --timeout=180s
```

健康/就绪检查应从所选profile允许的调用方进行，浏览器只经Gateway；不再从已退役Diagnosis Pod发起查询。dsh-closed还须核Runtime listener与Gateway签名业务状态，Pod Ready不等于模型ready或取证已接通。当前远程已接受的检查沿原票，不重复初始化。

在 Console `/admin` 的 Connector tab 中使用 ConfigMap 已声明的 `AIOPS_CONNECTOR_ID` 与 `AIOPS_CLUSTER_ID` 创建 Enrollment，把一次性返回的 credential 写入 Connector 独占的 Secret 后重启 Connector：

```bash
kubectl -n aiops-dev create secret generic aiops-connector-secret \
  --from-literal=AIOPS_CONNECTOR_CREDENTIAL='<credential-returned-by-connector-enrollment>' \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl -n aiops-dev rollout restart deploy/aiops-connector
```

Enrollment 本身不会创建 Cluster；Connector 首次成功注册后，Cluster tab 才会出现该 Cluster。

Check Gateway/Connector registration:

```bash
kubectl -n aiops-dev get deploy/aiops-connector
kubectl -n aiops-dev get pods -l app.kubernetes.io/name=aiops-connector
```

观测查询验证须使用现用Gateway身份和已授权工具/Integration，不使用旧Diagnosis Pod或旧内部路由。Prometheus/Loki需分别核实际数据、受控失败与拒绝路径；Topology缺数据仍应结构化返回，不造Evidence ref。关闭profile仍须失败关闭；不能为恢复旧smoke放宽TokenReview、凭据或网络策略。具名查询与验收范围见 S5 P5 telemetry记录 和 [dsh接线说明](../dsh/README.md#安装顺序-3正向接线s3-观测与模型出口)。这些代码/隔离证据不表示当前远程企业源已接入。

## Retained Resources

历史AIO-71开发验证要求在smoke后保留资源，以下清单仅描述当时环境，不是当前活跃声明。历史保留要求不因S5源码删除而授权删除实际卷或namespace；当前远程七Retain PV/PVC及服务由部署owner保管，不执行下面的开发清理示例。

- namespace `aiops-dev`
- core Deployments and Services for Gateway, Connector, Diagnosis, MCP Prometheus, MCP Loki
- Topology MCP Deployment and Service
- PVC `aiops-diagnosis-data`
- bundled profile Deployments and Services for Prometheus, Loki, and `payment-api`
- Job `aiops-loki-synthetic-log`
- RC digest overlay Job `aiops-loki-synthetic-log-rc-454bd0c` when `overlays/rc-bundled-digest` has been applied

Manual cleanup, when explicitly requested:

```bash
kubectl delete -k deploy/k8s/overlays/dev-bundled
```

## Alertmanager Target

Alertmanager must target the split Gateway through an external HTTPS endpoint. Replace the example host in `alertmanager/aiops-alertmanager-route.yaml` with the deployed Gateway host before applying it:

```text
https://aiops.example.com/webhooks/alertmanager
```

Gateway validates `AIOPS_ALERTMANAGER_WEBHOOK_TOKEN` when it is configured. Alertmanager can send this with native bearer auth from a Secret reference. Gateway still supports the older optional `ALERTMANAGER_WEBHOOK_SECRET` / `AIOPS_ALERTMANAGER_WEBHOOK_SECRET` HMAC path for manual callers that can sign request bodies, but automatic Alertmanager routing uses bearer auth because Alertmanager generic webhooks cannot compute a body-bound HMAC signature.

Create the matching token in the monitoring namespace where the `AlertmanagerConfig` lives:

```bash
kubectl -n loki create secret generic aiops-alertmanager-webhook \
  --from-literal=token='<opaque-alertmanager-webhook-token>' \
  --dry-run=client -o yaml | kubectl apply -f -
```

Enable the low-noise automatic route:

```bash
kubectl apply -f deploy/k8s/alertmanager/aiops-alertmanager-route.yaml
```

The example route only forwards alerts labeled `aiops_route="gateway"`. Add that label to a test alerting rule, or remove/adjust the matcher when you intentionally want broader automatic routing. Disable automatic routing with:

```bash
kubectl delete -f deploy/k8s/alertmanager/aiops-alertmanager-route.yaml
```

Gateway验证告警、创建或复用Incident并记录事件，Investigation dispatch/dsh owner通过现行dsh路径推进调查与结果投影；旧AIOPS_DIAGNOSIS_URL/PATH及旧Delivery/写回链已退出。自动调查仍取决于当前授权、模型/Connector、profile及容量门禁，告警和模型输出不构成执行授权；策略自动执行保持False。

HTTPS ingress smoke after applying a dev or RC overlay and configuring the external endpoint:

```bash
kubectl -n aiops-dev run aiops-alertmanager-smoke --rm -i --restart=Never \
  --image=registry.cn-hangzhou.aliyuncs.com/timelessmao/aiops-mcp-loki:latest \
  --env=AIOPS_ALERTMANAGER_WEBHOOK_TOKEN='<opaque-alertmanager-webhook-token>' \
  --command -- python3 -c "import json, os, urllib.request; payload={'alerts':[{'status':'firing','labels':{'alertname':'PodCrashLooping','severity':'critical','namespace':'default','cluster':'dev-cluster','aiops_route':'gateway'},'annotations':{'description':'pod restart count is increasing'}}]}; headers={'Content-Type':'application/json'}; token=os.environ.get('AIOPS_ALERTMANAGER_WEBHOOK_TOKEN','').strip(); headers.update({'Authorization':'Bearer '+token} if token else {}); req=urllib.request.Request('https://aiops.example.com/webhooks/alertmanager', data=json.dumps(payload).encode(), headers=headers, method='POST'); print(urllib.request.urlopen(req, timeout=10).read().decode())"
```
