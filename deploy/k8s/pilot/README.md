# Pilot 安装

当前 kube context 必须指向目标非生产 Cluster，并具备创建 `aiops-system`、namespaced workload、RBAC 和 ClusterRole 的权限。Cluster 还需提供默认 RWO StorageClass、至少 32Gi 可用动态存储、可用的 NodePort `30088`，并实际执行 NetworkPolicy。所有节点必须能拉取 overlay 中按 digest 固定的公开镜像。

唯一安装入口：

```bash
kubectl apply -k deploy/k8s/pilot
```

## 构建 source-independent Release

Release Operator 从已通过验收的工作树生成确定性归档；版本必须与 Console package version 一致：

```bash
python3 scripts/build_pilot_release.py --version v0.1.0 --output-dir dist
cd dist
sha256sum -c SHA256SUMS
tar -xzf aiops-pilot-v0.1.0.tar.gz
kubectl apply -k ./aiops-pilot-v0.1.0
```

发布物只有 `aiops-pilot-v0.1.0.tar.gz` 与旁置 `SHA256SUMS`。解压目录本身是唯一安装 overlay，包含本地 manifest、verification overlays、contract/revision inventory 和安装说明；目标环境不需要仓库、Docker、Helm、Node/Python 或本地构建。当前只承诺 clean install 与同版本 reapply。

等待 Installation Ready：

```bash
kubectl wait -n aiops-system --for=condition=complete job/aiops-bootstrap --timeout=2m
kubectl wait -n aiops-system --for=jsonpath='{.status.phase}'=Bound pvc --all --timeout=10m
kubectl wait -n aiops-system --for=condition=Available deployment --all --timeout=10m
kubectl get secret -n aiops-system aiops-runtime-secret -o jsonpath='{.data.AIOPS_BOOTSTRAP_ADMIN_PASSWORD}' | base64 -d
curl --fail --show-error "http://${NODE_IP}:30088/healthz"
```

Installation Ready 包含真实 Prometheus、Alertmanager、kube-state-metrics、Loki 和 Alloy 进程 Ready，但不代表 targets、rules、日志采集、告警投递或 MCP 查询已经过真实验收，也不代表 Connector、Model Provider 或 Notification Destination 已配置并验证。

附件保留，病毒扫描缺省为 `AIOPS_CHAT_SCANNER_ENABLED=false`。pilot 与打包默认输出均无 scanner，核心 Installation Ready 不等待 ClamAV；Gateway 的数据、身份、bootstrap 与原 Guard 保持。要开启，请按 [统一 component 组合示例](../README.md#附件扫描默认关闭按需独立组合) 在 `namespace: aiops-system` 中组合本 pilot 与 `attachment-scanner`，同时得到开关 true、HOST=`aiops-chat-attachment-scanner`、PORT=3310、TIMEOUT=5 以及独立 Deployment/ClusterIP/scanner 自身隔离策略。component 不改变 Gateway 原有出站边界；已有 Gateway default-deny 时，由现有网络配置仅追加同 namespace scanner TCP3310 许可，保留原核心许可/拒绝，不放宽通用443/6443或全部出站。无原隔离时无需新增 Gateway 出站策略，自定义核心端点不需额外补放行。无需另建一套 pilot overlay。

开启组合后，原 `deployment --all` 等待会额外包含可选 scanner；核心验收应单独查看核心 Deployment，scanner Ready 独立记录。scanner 不可用只拒绝需扫描的附件，登录/管理/core readiness 不依赖它。模式切换必须先排空/停止旧 Gateway worker，不能让旧关闭模式 worker 与新开启模式并行。scanner 需要自己的批准签名库/更新出口；离线配置与历史加载 unknown 见统一说明，render 不能作为已加载或签名新鲜的证据。默认 release archive 不包含可选 component，离线发布如需扫描，应由发布 owner 另行固定交付对应 component；本改动不改变安装包文件 contract。

## O01 真实 metrics 与告警链路验收

Canonical bundle 固定使用 `pilot-cluster` 作为 Connector Cluster identity 和 Prometheus `external_labels.cluster`，并把 MCP 的 `PROMETHEUS_URL` 指向 `http://aiops-prometheus:9090`。不得用 direct backend curl 替代产品边界验收；下面的 opt-in 测试同时检查 target、rule、MCP guarded query、Alertmanager firing/resolved webhook、Gateway Incident 和 Recovery Observation：

```bash
AIOPS_RUN_KUBERNETES_INTEGRATION=1 \
  pytest -q tests/test_pilot_observability_integration.py::test_real_prometheus_alertmanager_gateway_and_mcp_path
```

测试会显式安装 version-matched `verification/base` 与 `verification/run`，以 Kubernetes Job controller UID 触发 latched readiness fault；在恢复前等待真实 Diagnosis terminal，并断言 Prometheus 有时序、Loki 有日志行、Connector 有 Kubernetes 资源 Evidence，最后在两次不同 UID、firing/resolved 和 cleanup 后删除 `aiops-verification`。测试中的 direct annotation patch 只验证 fixture mechanics，不计为 governed Approval 证据；真实 Approval/Grant/Connector recovery 由 acceptance frontier 验收。测试可能创建 `connector-pilot` / `pilot-cluster` Enrollment；已有同名已注册 Cluster 时直接复用。定位 backend 问题时可临时查看 Prometheus API：

```bash
kubectl -n aiops-system port-forward service/aiops-prometheus 9090:9090
curl --fail --show-error http://127.0.0.1:9090/api/v1/targets
curl --fail --show-error http://127.0.0.1:9090/api/v1/rules
```

## O02 真实 Pod log 链路验收

Loki 使用 TSDB v13/filesystem 与 `10Gi` RWO PVC，Alloy 以 per-node DaemonSet 通过 Kubernetes Pod log API 收集 stdout/stderr；MCP 的 `LOKI_URL` 固定为 `http://aiops-loki:3100`。下面的 opt-in 测试创建带唯一 run ID 的受限 Pod，验证 Alloy→Loki→MCP evidence，随后把 Loki scale 到 0 验证 owner unavailable error，并在恢复同一 PVC 后复查原日志：

```bash
AIOPS_RUN_KUBERNETES_INTEGRATION=1 \
  pytest -q tests/test_pilot_observability_integration.py::test_real_alloy_loki_mcp_and_owner_unavailable_path
```

测试会恢复 Loki 为 1 replica 并删除临时 Pod。直接 Loki API 只用于定位 backend，不计入产品边界验收：

```bash
kubectl -n aiops-system port-forward service/aiops-loki 3100:3100
curl --fail --show-error http://127.0.0.1:3100/ready
```

失败时先查看：

```bash
kubectl get pods,pvc,job -n aiops-system
kubectl describe pods,pvc,job -n aiops-system
```

Kubernetes 不会重跑 terminal Bootstrap Job。修复失败原因或需要显式复核 bootstrap state 后，只删除 Job 并重复 apply；不得删除已生成的 Secret：

```bash
kubectl delete job -n aiops-system aiops-bootstrap
kubectl apply -k deploy/k8s/pilot
```
