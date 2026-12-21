# 独立 dsh runtime 部署与本地验收

## 2026-11-17：M1 关闭态 Web 制品候选

新增本地受控验证的同 Host `aiops-web` profile，离线准备/锁/启动与关闭边界见 [Runtime 说明](../../apps/aiops_dsh_runtime/README.md)。原 Python SDK/runtime-bin 和 Linux wheel lock 仍固定 `0.2.1rc2`；七份 exact npm 发布包、原四个 patch 及已接受 Session/UiSession client 差额由 `web-packages.lock.json`、`web_access/*upstream.json` 和 `web_access/session_factory/compiled-manifest.json` 指定，不全量构建上游。

这是关闭态准备能力，不是已部署环境升级：当前 runtime.yaml、Gateway/edge、Console 声明不变。受信 owner 可在新的 inactive profile 目录离线准备后，用 `profile --record-installed --profile aiops-web` 生成匹配 evidence/manifest；正式进程入口只从已核验 evidence 选择 profile。不要把旧 sdk-minimal digest 复制给新 profile。

每个既有 history/input Host 内组合 SDK/Web，OS 分配 loopback 端口；M1 无 admission/入口，所有原执行 owner/F3/父凭据边界保持。M2 必须按 Session/child generation 路由并处理 retire/reconnect，不能只指向 history Host。生产镜像/Linux Web profile/真实用户迁移或真实模型均未由本地 M1 验证；下文历史部署结论按原范围保留。

2026-11-09 状态对齐：S5 P4 源码退出及 P5 制品/声明/验收工具分片已限定接受，旧 Diagnosis 进程、wrapper 和临时 Model Provider consumer 已退出。当前仓库提供独占 Runtime 镜像入口及 [dsh-closed Kustomize 总装入口](../k8s/overlays/dsh-closed/kustomization.yaml)，正式进程入口为 `python -m apps.aiops_dsh_runtime`，固定官方 SDK/runtime `0.2.1rc2`。

以下安装/升级要求仍是安全门禁，不因已有测试部署而免除。已有远程环境使用其 owner 固定的制品与对象，不重复 bootstrap、搬入旧本地数据或直接套用历史本地命令。

## Opt-in 关闭态声明：dsh-closed

[dsh-closed](../k8s/overlays/dsh-closed/kustomization.yaml) 在 `aiops-system` 中组合现有 pilot 与 [DSH 资源入口](kustomization.yaml)，不改变 base/pilot 默认行为。可在仓库根通过 `kubectl kustomize deploy/k8s/overlays/dsh-closed` 做本地声明审查；此命令不安装资源。overlay 已用下面实际 export 的本地名称及 manifest digest 覆盖八进程镜像；父 pilot 和独立 Runtime 片段的默认值保持原样。A1/A2 的离线声明及制品接受范围保留；后续远程新安装已按远程票限定接受。远程 Docker24/dockershim 使用部署 owner 固定的不可变 config-ID/Never 适配及必要补修镜像，不把下表历史本地 manifest 当成远程实际 imageID，也不把该节点适配推广为其它节点安装许可。

此 profile 仅声明 Gateway → Runtime 正向 HTTPS8086 的既有接线；不证明管理或历史已经可读。Runtime 保持单副本 `Recreate`、独占 `aiops-dsh-data` 和父 Model Provider key、UID/GID/fsGroup10001、禁 SA token、TCP listener probes。Gateway 不挂 native/provider 卷或父 key；不会自动迁移数据库、激活模型或恢复输入。

附件保留，ClamAV 为独立可选进程。继承的 `AIOPS_CHAT_SCANNER_ENABLED=false` 不部署 scanner，也不让 Gateway 启动/Ready 等待签名库；Gateway 数据、身份、核心 Guard/probes 保留。显式开启可按 [统一 component 组合](../k8s/README.md#附件扫描默认关闭按需独立组合) 将 resources 换为 `../deploy/k8s/overlays/dsh-closed`、namespace 固定 `aiops-system`，复用同一 `attachment-scanner` component，同时设置开关 true 与内部 HOST/PORT/TIMEOUT；无需复制 dsh overlay。scanner 的 ClusterIP3310、签名库、PING/PONG probes 与自身隔离策略独立，不挂 Gateway/Runtime 数据或秘密，浏览器不直连。component 不新增 Gateway 出站隔离；已有 default-deny 时由现有网络配置仅追加同 namespace scanner TCP3310 许可，保持原核心许可/拒绝，不新增 all-egress/通用443/6443许可，自定义核心端点无需因扫描另补放行。开启后 scanner 不可用仅附件 fail closed，核心登录/管理不受其 readiness 影响；启闭前须排空/停止旧 Gateway worker。四关闭态、Plugin revoked/gen3、profile/keys/PVC 均不随该开关改变；Loki `storage-metrics` 的下标 patch 保持。

Gateway 直接消费以下五个既有环境变量；私钥、CA 和 manifest 均为必需只读投影：

| 环境变量 | 此 profile 固定值 |
| --- | --- |
| `AIOPS_DSH_RUNTIME_URL` | `https://aiops-dsh-runtime:8086` |
| `AIOPS_DSH_KEY_ID` | `dsh-gateway-1` |
| `AIOPS_DSH_SIGNING_KEY_PATH` | `/dsh-runtime-identity/signing-key.pem` |
| `AIOPS_DSH_CA_PATH` | `/dsh-runtime-ca/ca.crt` |
| `AIOPS_DSH_PROFILE_MANIFEST_PATH` | `/dsh-runtime-profile/gateway-profile.json` |

除下文 Runtime 四个必需外部对象，部署 owner 还须提供 Secret `aiops-gateway-dsh-signing` 的 `signing-key.pem`（0440）及 ConfigMap `aiops-dsh-runtime-ca` 的 `ca.crt`（0444）。Gateway 从同一个 `aiops-dsh-profile` 只投影 `gateway-profile.json`（0444）；不复制第二份 manifest。Runtime `verification-keys.json` 须登记 `dsh-gateway-1` 的匹配公钥和 `role=gateway`；Runtime TLS SAN 须覆盖实际 Service DNS，Gateway 用上述 CA 验证证书。对象引用不生成凭据，缺对象/必需文件或无效 TLS、签名、profile 均应失败关闭；不能改成 optional 或跳过校验让 Pod 启动。

关闭态三项分别保持：

- **callback**：Gateway 显式 `AIOPS_DSH_TOOL_PROXY_ENABLED=false`；Runtime 省略四个 `--gateway-tool-*` 参数，不纳入 callback Service/listener/patch。overlay 将 Runtime 出口收窄为精确 kube-dns TCP/UDP53，移除片段里预留的8443出口。
- **模型出口**：外部 `aiops-dsh-approved-model-targets` 的 `approved-model-targets.json` 由部署 owner 按原 contract 提供空数组 `[]`；无 CONNECT 配置、模型出口放行或 provider 导入/激活。此声明不验证外部对象内容，错误交付非空 allowlist 不能算关闭态验收。
- **S3 source reads**：Gateway、Prometheus MCP、Loki MCP 均不配置 `AIOPS_OBSERVABILITY_CONFIG`，保持缺配置关闭；pilot 既有观测 URL 和 guarded MCP 查询不等于 S3 source contract 已装配。

六个既有 RED 服务及 Topology 独占 PVC、审批/授权/Unknown Outcome 门禁保持原样。DSH 没有 `/metrics`，不增 scrape；TCP Ready 只证明 listener，模型未 ready 时 `/internal/v1/health` 的503不等于 listener死亡，不用旧 health/RED规则替代。自动执行仍由既有关闭态 contract 约束，不创建同名环境开关。原声明片不证明 CNI enforcement 或现场 Recovery；远程镜像、身份与卷的限定接受见远程票，完整恢复与能力开启仍须单独验收。

### 历史 A2 本地镜像交付与离线导入前提

以下是固定声明源码 `1967fbb14fe611037ee8384476814ffc4fc80139` 的历史 A2 清单，保留当时精确引用；当前远程必要补修制品及节点适配以远程票为准，不按本表重建或重发。下表八个镜像均为 `linux/amd64`；引用中的 `docker.io/library/` 是 export 既有本地名称的规范化形式，**未向 Docker Hub 或其他 Registry push/发布**。digest 是实际 image manifest，不是 config/image ID、source SHA、base 或 profile digest。

| 进程 | overlay 精确引用 | 本机离线制品 |
| --- | --- | --- |
| Runtime | `docker.io/library/d-linux-proxy@sha256:1fa5ef9c0d24c0e2a9cfeb9e2597cefcf7b17b8df63ebf86f2610a1f295735eb` | `/tmp/d-linux-proxy-build-v1/dsh-image.tar` |
| Gateway | `docker.io/library/aiops-gateway-local@sha256:76e2fc8e160f4e4c2f50bf20d18729a35a016b512fb987d8168d04c509c0240d` | `/tmp/dsh-a2-gateway-image-v3/gateway-image.tar` |
| Console | `docker.io/library/aiops-console-local@sha256:43653156b244aebd7f3013b85fb77c1e1c8243520cf718fbdff9f925e39bd6a2` | `/tmp/dsh-a2-console-image-run-v1/console-image.tar` |
| Connector | `docker.io/library/aiops-connectors-local@sha256:f8d4321813cf355e88213eba83cde0f181d1881617c592a6253efa7f49e57a08` | `/tmp/dsh-a2-python-images-run-v1/connectors-image.tar` |
| Notification Engine | `docker.io/library/aiops-notification-local@sha256:370e4d498d99a5390dc9a1459c408d7503b203bf3c092df87a9664962f7a0fd8` | `/tmp/dsh-a2-python-images-run-v1/notification-image.tar` |
| Prometheus MCP | `docker.io/library/aiops-mcp-prometheus-local@sha256:bf2c70b6b7e0087db71ac85e7a8554a85232fa83c3fe16c700041659ef81abda` | `/tmp/dsh-a2-python-images-run-v1/mcp-prometheus-image.tar` |
| Loki MCP | `docker.io/library/aiops-mcp-loki-local@sha256:cdbf853305ae6a95d8281b75f7b59d2356f7954176e88f5c582c2ce647deabbc` | `/tmp/dsh-a2-python-images-run-v1/mcp-loki-image.tar` |
| Topology MCP | `docker.io/library/aiops-mcp-topology-local@sha256:4a196d4cf2e71dcb497d80cce3837901f9cb9154f2b2ef745f322a02a77c1dc7` | `/tmp/dsh-a2-python-images-run-v1/mcp-topology-image.tar` |

Runtime 镜像来源 `24ddd265d31b5ee40792772f420a2b1c9a81d464`，其14项具名构建输入与固定声明源码相同；Gateway、Console、其余五镜像均来自固定声明源码。Runtime 镜像/Linux profile 已接受（至1967fbb1），Gateway 接受记录75b74df7，Console 镜像/五项 HTTP 接受记录34d734bd；五 Python 制品实绩在 `/tmp/dsh-a2-python-images-run-v1/REPORT.md` 与 `IMAGE-IDENTITIES.json`，独审已完成：`/tmp/dsh-a2-python-images-independent-v1/REVIEW.md` SHA256 `6dc78cce699e026e2a51407bc1f6db8a015b4d5316593066e36b06240ef869dd`，B0/N0，主管限定接受五真实镜像/十次窄运行。原校验器失败及 BuildKit 停止 unknown 保持。各制品 source/config/export SHA 与实际窄运行边界以对应目录的 `REPORT.md` 为准；本轮只核小型 manifest/名字映射及报告，未重 hash 所有镜像 blob。

部署 owner 须先在每个目标节点的 **Kubelet 所用 CRI image store/namespace** 离线导入表中同 manifest 制品，并建立与 overlay 完全一致的 `repository@sha256:…` 名称。export 原始 tag 分别为 `d-linux-proxy:24ddd265d31b5ee40792772f420a2b1c9a81d464`、`aiops-gateway-local:1967fbb1-v3`、`aiops-console-local:1967fbb1-run-v1`；其余五个为 `aiops-{connectors,notification,mcp-prometheus,mcp-loki,mcp-topology}-local:1967fbb1-python-v1`，均带 `docker.io/library/` 前缀。仅 load 出原 tag 或仅存在于开发 VM/rootless nerdctl store 不足以证明节点可用；还须核准确 digest alias 与 CRI 可见性。本轮没有执行 import、alias 或节点检查。具名剩余差额是目标节点的离线导入/精确 alias/CRI 解析验真；不能用虚构 Registry 地址替代。

八个 Deployment 主容器固定 `imagePullPolicy: Never`，缺本地准确引用应失败关闭；Gateway 同镜像也用于继承的 `aiops-bootstrap` Job 和 Loki `storage-metrics` sidecar，两处同样 Never；保留其原命令、权限和挂载，不新增制品或进程 owner。观测后端等继承第三方镜像不在这八进程制品范围，保持父 pilot 原引用/策略；它们也未由本轮重新取得或运行。ClamAV 已从默认核心移除，仅独立可选 component 保留原固定 digest；离线签名包/更新出口必须另行批准和验证。既往库过期、加载失败和 unknown 不因本次声明调整转为通过，本次没有重试 ClamAV 加载或运行临时镜像。

### 已接受 Linux profile 与当前准入的边界

A2-LP 已接受 canonical profile digest `32241627baca7f56862c7ce110af53f0c474a19d07f8ba7111a368416af5242e`。同 Runtime manifest 内 `--record-installed` 与公开 verifier 已完成，本轮不重跑。输出在 `/tmp/d-linux-1-z48isqfe/exchange/a2-linux-profile-v3/trusted/`：`profile-evidence.json` 文件 SHA256 `6c5141022f31e67ee4d0eb2ad63c61196a6ff02ad63c77389e91bf65f88d4abe`，唯一 `gateway-profile.json` 文件 SHA256 `85812d65a18f668e29c14695c7c2006a6b5237e56e08e24226f0d5a6e86e3782`；canonical digest 与文件摘要分列。Gateway 与 Runtime 仍投影同一 `aiops-dsh-profile` 对象中的同份 manifest。

原 Plugin 数据库当前已 revoked / generation3，旧 snapshot 只证明当时输入，**不能用于当前准入**。不得重新 approve 或恢复旧 DB 来让候选通过。上述 Linux evidence/manifest 闭包本身不证明当前 Gateway admission。后续远程新安装由新 owner 正式生成 builtin snapshot/profile、DB/key/TLS，并核合运行镜像/挂载；不复制上述历史产物或访问旧 Plugin 库。该限定接受不覆盖既有 native 数据升级、完整历史恢复、模型/Connector 或企业环境，现场后续仍沿当前任务票。

## 升级顺序与退役边界

旧试点曾采用 Gateway → Runtime/Diagnosis 的 Model Provider 字段升级顺序；旧 consumer 已由 S5 删除，该历史顺序不再作为当前安装/升级步骤，不再部署 Diagnosis 或配置 legacy role。Gateway 与 Runtime 升级须匹配现行 contract、profile 与 migration，真实用户升级仍需维护窗口及独立验收。

`deployment_scope` 工具仍先升级包含结构化读取 Adapter 的 Connector，再上线消费新 bundle 的 Gateway；Connector 未就绪前不发布该 Gateway 版本。该顺序只约束工具 bundle，不授予变更权限，也不替代文末的备份/排空/回执核对。

## 安装顺序 1：离线制品与受信 profile

[requirements-dsh.txt](../../requirements-dsh.txt) 固定模块依赖；[requirements-linux-amd64.lock](requirements-linux-amd64.lock) 固定 CPython 3.11/Linux amd64 的实际 wheel SHA256。交付人员须先提供匹配 lock 的完整 `wheels/`、已按 [Dockerfile.dsh](../Dockerfile.dsh) 的 digest 取得的基础镜像，以及当前版本的白名单源码。COPY 包含 `apps/aiops_dsh_runtime/`、`aiops/contracts/`、纯 `aiops/security/`、`aiops/k8s/{__init__,command_envelope,result_envelope,tool_contract}.py`、包 initializer、依赖文件和 [entrypoint-dsh.sh](../entrypoint-dsh.sh)；不复制整个业务目录。Dockerfile 的 pip 安装为离线 `--no-index --require-hashes`。外部插件的 pnpm/node 只用于受信准备，不装入模型执行镜像。

以下是交付人员在获准的 Linux amd64 构建环境使用的命令，**本轮未执行**。从仓库根运行，预先设置 `DSH_IMAGE` 为候选镜像名；wheelhouse 和基础镜像须已经在离线环境就绪，否则停在此步，不改 lock 或在线补包：

```sh
docker build --network=none --platform linux/amd64 \
  -f deploy/Dockerfile.dsh -t "$DSH_IMAGE" .
```

保存并交付构建日志、wheel/source 清单与实际 image digest；服务总装最终固定 digest，不能把 `runtime.yaml` 的示例 tag 当成已发布镜像。D1/D2 的隔离 CLI/import 仅证明打包漏项修复，不证明 Linux 镜像已构建或启动。

在最终同版镜像、目标平台及固定 PVC 上，由部署人员输入 registry `resolve_admission` 的完整快照，使用官方 `dsh plugin --profile sdk-minimal add`。下面是该受信准备环境内的公开 CLI，不是正在服务的容器内操作；`/trusted` 为部署者预先提供的受信文件挂载，没有自造安装器或 HTTP 安装接口：

```sh
python -m apps.aiops_dsh_runtime.profile \
  --home /data/dsh --admission-snapshot /trusted/admission-snapshot.json \
  --evidence /trusted/profile-evidence.json --gateway-manifest /trusted/gateway-profile.json \
  --tool-path /trusted/pnpm/bin:/trusted/node/bin:/usr/bin:/bin \
  --registry-ca /trusted/registry-ca.pem
```

空 builtin profile 不需要 pnpm/node 或 registry CA。准备进程环境也是显式白名单，不带平台/Connector/用户凭据；npm 精确版本、registry 和 tarball URL 在原生 lock 中核验，实际安装 metadata 核验 name/version。Git 必须能从 native resolution 证明完整 URL/commit/path，无法证明的 lock 形态拒绝，本轮未验收真实 Git 安装。相同包名冲突、错版本、错来源和错 commit/path 均拒绝。

无依赖 JavaScript 包可在受信准备主机经 native installer 安装后，连同完整原生 profile/lock/node_modules 原样转入目标固定存储。目标镜像以同版 runtime 对转入制品重新核验，才生成该平台的 evidence：在上面命令添加 `--record-installed`（不执行安装）；平台二进制/SDK 不从准备主机复制，使用目标镜像中固定 Linux 版本。历史该非空 fixture 为 macOS 官方安装→无依赖 JS/profile 转入 Linux→Linux 重验/SDK 实际加载，未声称 Linux 上另跑 npm 安装。

清单包含原生 profile 全部文件、lockfile、安装包、平台 bridge/config/源码、共享协议及其导入文件、SDK 文件、runtime carrier/sidecars、依赖版本。SHA256 清单的 canonical JSON 得到 profile_digest。`gateway-profile.json` 只含 `{profile_digest, admission_snapshot}`，复制给 Gateway；runtime 启动和 health/输入重新计算实际工件，不回显环境任意摘要。模型/用户输入均不能选择 profile、path、patch 或修改清单。不要在正在服务的 profile 原地安装或重封清单。

## 安装顺序 2：存储、迁移与四个外部对象

[runtime.yaml](runtime.yaml) 为单个常驻 Runtime Deployment、`replicas=1`、`Recreate` 和固定 RWO PVC。`/data/dsh/sessions` 是官方原生历史；`/data/work`、`/data/runtime` 也在该 PVC。先完成受信准备，再交付 evidence/manifest/public keys。不要并行挂载另一套 Runtime 写同一 native root，不在活跃 profile 上安装或重封清单。

| 数据 / 独占 owner | 当前 PVC 与边界 |
| --- | --- |
| Gateway `gateway.db` | `aiops-gateway-data`，5Gi；业务事实、授权治理和回执，不复制 native history |
| Runtime native store、`/data/model-provider.db` | `aiops-dsh-data`，1Gi；Model Provider 配置/ledger 与图片投递凭证归 Runtime，密钥单独 Secret 保存 |
| Connector `connector.db` | `aiops-connector-data`，1Gi；不与 Gateway 或 Runtime 共用可写库 |
| Notification Engine `notification.db` | `aiops-notification-data`，1Gi；独立加密 key，见 [K8s 说明](../k8s/README.md) |
| Topology MCP `/data/aiops/topology.db` | `aiops-topology-data`，1Gi；独占 owner，不挂 Diagnosis PVC；尚无 Topology writer，不能据此宣称 dsh 工具已可用 |
| 既有环境可能保留的旧 Diagnosis 卷 | `aiops-diagnosis-data` 不再属于当前活跃声明；若现场已有则具名冻结保留，不据源码退役删除实际卷；远程新安装不创建它 |

上表 Gateway/Connector/Notification/Topology 来自 [base/pvc.yaml](../k8s/base/pvc.yaml)，Runtime 卷来自本目录资源；pilot 还包含 Prometheus/Loki 卷。远程已接受七活跃 PVC/29Gi，不把可能保留的旧卷混入活跃必需集；不能套用旧 Pilot 的 PVC 总数/总容量推导新总装。外部 Prometheus/Loki 的数据由各自后端 owner 保管，不写 Runtime PVC。

首次安装由 Runtime owner 管理新的专属 Model Provider DB 和 key。升级导入仅在维护窗口、旧 provider 写入和验证 worker 已静默、执行已停止后运行；使用原 AES key/AAD，不任意换 key，不让两个进程共同持有配置写权。迁移 CLI 是 [ADR-0061](../../docs/adr/0061-dsh-model-provider-owner.md) 的五表导入，不复制整个 Diagnosis DB：

```sh
python -m apps.aiops_dsh_runtime.model_provider_import \
  --source "$LEGACY_PROVIDER_DB" --target "$RUNTIME_PROVIDER_DB" \
  --key-file "$ORIGINAL_PROVIDER_KEY" --archive "$PROVIDER_ARCHIVE" \
  --legacy-quiesced
```

这些变量必须由维护 owner 指向其已核对的源、不同的目标、原 key 和新归档位置；命令会操作数据库，**原 D 文档窗口仅检查 `--help`，未执行迁移**。冲突、缺 key 或既有归档失败时停止，不覆盖重试；旧 queued/running 验证不重放，current 需要显式 native 重验。这不恢复 [ADR-0063](../../docs/adr/0063-dsh-gateway-tool-proxy.md) 已取消的旧 Diagnosis 历史保留/归档门槛。

目标 namespace 须已存在，Runtime UID/GID/fsGroup 固定 `10001`，部署 owner 核实 PVC 和 key 可读权限。`runtime.yaml` 引用但不生成以下四个必需对象；缺任何一个都不能完成安装：

| 对象 | key → 挂载文件；交付 owner |
| --- | --- |
| ConfigMap `aiops-dsh-profile` | `profile-evidence.json`、`gateway-profile.json`、`verification-keys.json` → `/config/`；profile 由受信准备者生成，验签公钥由 Gateway 签名身份 owner 交付 |
| Secret `aiops-dsh-runtime-tls` | `tls.crt`、`tls.key` → `/tls/`；部署 PKI owner，SAN 覆盖实际 Runtime Service DNS |
| Secret `aiops-dsh-model-provider` | `model-provider.key` → `/model-provider-secrets/model-provider.key`，0440；Runtime Model Provider owner，导入时沿用原加密 key |
| ConfigMap `aiops-dsh-approved-model-targets` | `approved-model-targets.json` → `/model-config/approved-model-targets.json`，0444；部署网络/模型目标批准 owner，精确 endpoint/scope/protocol |

首次创建示例（**本轮未执行**）：部署者设置 `AIOPS_NAMESPACE`、`TRUSTED_DIR`，在私有受信目录准备上表七个文件，再在获准环境运行。对象已存在时先审查版本与轮换，不能用示例覆盖既有 key：

```sh
kubectl -n "$AIOPS_NAMESPACE" create configmap aiops-dsh-profile \
  --from-file=profile-evidence.json="$TRUSTED_DIR/profile-evidence.json" \
  --from-file=gateway-profile.json="$TRUSTED_DIR/gateway-profile.json" \
  --from-file=verification-keys.json="$TRUSTED_DIR/verification-keys.json"
kubectl -n "$AIOPS_NAMESPACE" create secret generic aiops-dsh-runtime-tls \
  --from-file=tls.crt="$TRUSTED_DIR/tls.crt" --from-file=tls.key="$TRUSTED_DIR/tls.key"
kubectl -n "$AIOPS_NAMESPACE" create secret generic aiops-dsh-model-provider \
  --from-file=model-provider.key="$TRUSTED_DIR/model-provider.key"
kubectl -n "$AIOPS_NAMESPACE" create configmap aiops-dsh-approved-model-targets \
  --from-file=approved-model-targets.json="$TRUSTED_DIR/approved-model-targets.json"
```

这些命令只创建外部对象，不创建完整应用或接通 Gateway。

## 安装顺序 3：正向接线、S3 观测与模型出口

Gateway → Runtime 是签名 HTTPS **8086**，Runtime → Gateway 工具回调是独立 HTTPS **8443**。Runtime Service/容器/TCP probes/NetworkPolicy 入站均为 8086，只接受同 namespace Gateway Pod。Notification 的 8086 属于另一个 Service，不共用 Runtime listener。

Gateway 装配 owner 须核对以下环境变量及只读文件挂载；dsh-closed 已在 pilot 上组合正向接线，base/pilot 单独使用不能代替该组合：

| Gateway 配置 | 值 / 信任方向 |
| --- | --- |
| `AIOPS_DSH_RUNTIME_URL` | 例如 `https://aiops-dsh-runtime:8086`；与证书 SAN、同 namespace Service 一致 |
| `AIOPS_DSH_KEY_ID`、`AIOPS_DSH_SIGNING_KEY_PATH` | Gateway 独有 Ed25519 私钥及 key_id；Runtime `verification-keys.json` 登记同 key_id 的 `public_key` 和 `role=gateway` |
| `AIOPS_DSH_CA_PATH` | Gateway 信任 Runtime 服务端证书的 CA 文件 |
| `AIOPS_DSH_PROFILE_MANIFEST_PATH` | 本次受信准备的同一 `gateway-profile.json`；不挂 native store 或 provider key |

Gateway 私钥不进入 Runtime；Runtime 只接收正向验签公钥。反向回调使用另一把私钥及其独立验签配置，见下一节。两条 TLS 信任方向分别配置并校验 CA、SAN 和轮换；不能拿一侧证书或签名 key 代替另一侧，是否同一组织 CA 由 PKI owner 决定。

S5 已删除临时 Diagnosis 模型 consumer、legacy role 及其专属路由，不配置旧 consumer key/环境或为它补网络。Gateway 与 Runtime 正向身份继续使用上述现行配置；工具回调仍使用独立身份与显式准入。

S3 观测与 dsh 回调不是同一通道。Gateway、Prometheus MCP、Loki MCP 各自设置 `AIOPS_OBSERVABILITY_CONFIG`，指向各进程 owner 提供的受信 JSON（[共享装配](../../apps/observability_runtime.py)、[Gateway 装配](../../apps/aiops_k8s_gateway/observability_runtime.py)）。无配置时 source reads 关闭。安装前逐进程交付并核对：

1. `version/kind/identity/namespace/token_path/token_review/listener/record_profiles`，实际 ServiceAccount、`aiops-internal` audience projected token、TokenReview 连接与权限。
2. 双向 TLS 的 CA/证书/key、peer identity/证书摘要及各 listener/route 的精确地址；Gateway 另有 `lookup_endpoint/lookup_peer/mcp_routes`，MCP 配置其 lookup/backends，revision/generation/tenant 与登记的 Integration 一致。
3. Gateway→MCP source read、MCP→Gateway source-record lookup、TokenReview 和批准观测后端所需的精确网络规则与挂载。lookup/control listener 不复用 8443 的 dsh 签名身份或 capability；普通 MCP URL 环境变量不能替代 S3 配置。

企业 S3 JSON、证书以及网络策略需按实际部署环境提供并验证。

`runtime.yaml` 出站仅允许同 namespace Gateway Pod TCP8443，以及 kube-system 中 kube-dns TCP/UDP53，**该模板尚不能访问模型目标**。网络 owner 还需完成：

1. 核对只读批准集合与 Model Provider 的 exact endpoint/scope/protocol。历史 I2 fixture 是 `http://aiops-dsh-model-fixture.aiops-dsh-i2.svc.cluster.local:28090/v1`、`cluster_internal`、`openai-completions`，不是企业默认目标。
2. 固定 `openai-completions` native route；SDK 原始请求是精确 `/v1/chat/completions` SSE。[model-egress.example.yaml](model-egress.example.yaml) 仅示范 `aiops-dsh-i2` namespace、`app=aiops-dsh-model-fixture` pod/TCP28090 和 DNS；实际须按批准目标提供精确规则，不放通整个 namespace、网段或公网。标准 NetworkPolicy 不表达任意 FQDN 固定上游，不能用 `0.0.0.0/0` 冒充固定通道。
3. 若环境采用显式 CONNECT，另提供 [ADR-0062](../../docs/adr/0062-dsh-explicit-model-connect-proxy.md) 的受信 JSON，通过公开 `--model-http-connect-proxy` 传入并只读挂载；模板尚未装配。仅含 `proxy_url`、`target_endpoint`：无认证 HTTP 代理、数值 IPv4/括号 IPv6 和显式端口，目标精确匹配 approved external HTTPS endpoint。代理 owner 负责 DNS/出口/来源限制；仍校验模型原域名 TLS，不读环境代理，不 direct fallback。
4. 获准部署验收时，从实际 native child 所在网络命名空间验证 Kubernetes API/metadata/Gateway8080/Connector/其他外网被拒，只有批准模型通道和独立8443回调可达；验证父模型 key 不进入 child、无业务凭据或修改工具。静态 YAML 不能证明 CNI enforcement。

本轮未部署 model proxy、调用模型或验证集群 NetworkPolicy。历史真实外模及其他独立环境结果以文档入口的相应版本记录为准，不覆盖当前总装缺口。

## S1 工具回调部署片段（默认关闭）

Gateway 默认 `AIOPS_DSH_TOOL_PROXY_ENABLED=false`。Runtime 的四个 `--gateway-tool-*` 参数默认不启用。仅准备配置不构成授权，启用时须按 [ADR-0063](../../docs/adr/0063-dsh-gateway-tool-proxy.md) 核对信任边界，取得对应环境及能力的单独授权，并使用最终同版代码重新准备 profile 和 evidence。

| 配置 | 所有者与挂载 |
| --- | --- |
| `aiops-dsh-tool-callback-signing` Secret 的 `signing-key.pem` | 独立 Ed25519 回调私钥，只挂 Runtime `/gateway-tool-identity/signing-key.pem`，0440、只读，供父进程签名；不复用 Gateway→Runtime 的签名私钥，不写进 patch、模型环境或 native input |
| `aiops-gateway-tool-callback-ca` ConfigMap 的 `ca.crt` | Runtime `/gateway-tool-ca/ca.crt`，0444、只读；信任 Gateway 回调 TLS CA |
| `aiops-dsh-tool-callback-public` ConfigMap 的 `verification-keys.json` | Gateway 环境 `AIOPS_DSH_TOOL_CALLBACK_KEYS`，只含 `{"dsh-callback-1":{"public_key":"<PEM>","role":"dsh_tool_callback"}}`；轮换期间可以同时登记新旧 key，nonce 跨 key 防重放 |
| `aiops-gateway-tool-callback-tls` Secret 的 `tls.crt/tls.key` | 只挂 Gateway `/dsh-tool-callback-tls`，0400、只读；部署者负责签发与轮换，所选 Gateway UID 必须能读取该 Secret。证书 SAN 必须覆盖实际使用的 Service DNS |

[dsh-tool-callback.patch.yaml](../k8s/dsh-tool-callback.patch.yaml) 是 Gateway Deployment 的 strategic merge patch，补独立 8443 listener 的 env、命名端口及 TLS 挂载，保留默认关闭。[dsh-tool-callback-service.yaml](../k8s/dsh-tool-callback-service.yaml) 是新的 ClusterIP Service，只暴露 8443，没有 NodePort、LoadBalancer 或外部 Ingress。[dsh-tool-callback-ingress.patch.yaml](../k8s/dsh-tool-callback-ingress.patch.yaml) 是 JSON6902 patch，目标是现有 `NetworkPolicy/aiops-gateway-internal`（见 [pilot/gateway-networkpolicy.yaml](../k8s/pilot/gateway-networkpolicy.yaml)），只在 `/spec/ingress/-` 追加来自 Runtime Pod 的 TCP8443 规则，保留已有 8080 客户端列表。它们需要由部署 owner 显式纳入选定 overlay；不能把 Deployment patch 当完整资源 apply，也不能用 ingress patch 替换原 policy。

Runtime、Gateway、回调 Service 与上述 NetworkPolicy 必须在同一 namespace；Runtime egress 的 Gateway peer 和 Gateway ingress 的 Runtime peer 均为同 namespace 的精确 pod label。仅 DNS 规则使用 namespaceSelector，并同时限定 kube-dns pod label。模型出站仍另用 `model-egress.example.yaml` 的精确目标规则。新片段不授予 Runtime 对 Gateway 8080、Connector 或 Kubernetes API 的网络访问；集群实际 enforcement 留部署验收。

获准开启时才添加 Runtime 注释中的四个参数：固定 HTTPS origin `https://aiops-gateway-tool-callback:8443`、`--gateway-tool-ca=/gateway-tool-ca/ca.crt`、`--gateway-tool-key-id=dsh-callback-1`、`--gateway-tool-signing-key=/gateway-tool-identity/signing-key.pem`，并确认 public ConfigMap 的 key_id 一致。Gateway 使用固定 `POST /internal/v1/dsh-tools/calls`，TLS≥1.2、16 KiB 请求、8 个连接、header/body/invoke 共用 20 s deadline；该路由不挂公开 API listener。Runtime 禁用环境代理和跳转，验证 CA 与主机名。

Runtime health 的 `tool_proxy` 为 `alive|stopped|disabled`，独立于模型 `ready`。消费者异常退出时，Gateway 以 `runtime_state_unknown` 拒绝签发和调用；恢复后可继续，未知状态不会永久撤销会话。第 13 步真实 rc2 + loopback 替身已验证本地模型循环、回调和 persona 覆盖；真实外模的空参数/并行形态、部署 TLS/NetworkPolicy enforcement 与 3 次 health 的实际时限成本仍需后续窗口，不据此开启入口。

## 安装顺序 4：总装审查、启动与重启验收

前述制品、PVC、四个对象、Gateway 正向接线及目标能力所需的 S3 配置和模型出口交付完成后，部署 owner 才能核对选定总装的 namespace、image digest、挂载与精确网络规则（远程具名 config-ID/Never 适配沿远程票），并审查最终 render。当前 [DSH 资源入口](kustomization.yaml) 由显式 [dsh-closed 入口](../k8s/overlays/dsh-closed/kustomization.yaml) 与 pilot 组合；仅 `deploy/dsh` 不是完整平台安装入口。A1/A2 的离线接受和远程关闭态新安装的限定接受各自保留，不能因为入口或旧证据存在就向其它环境直接 apply、重bootstrap 或覆盖凭据。

[ADR-0054](../../docs/adr/0054-single-command-pilot-release-installation.md) 的既有 Pilot 交付方式与 [Pilot 验收文档](../../docs/pilot-acceptance-runner.md) 的 freeze/容量/验收门禁仍须按目标版本使用，不能拿旧候选替代当前 profile。原关闭态部署已接受，模型/Connector 另沿当前任务票；完整 Recovery/P6、真实用户迁移和生产发布仍未由该接受覆盖。

获准环境中的启动链为：选定总装 → Pod 挂载既定 PVC/只读配置 → `deploy/entrypoint-dsh.sh` → `python -m apps.aiops_dsh_runtime`，参数取 `runtime.yaml`。入口先核 profile/evidence、验签公钥、TLS、批准目标和可选 CONNECT 配置，再取得 native root 独占锁、装配专属 DB/Runtime，监听 `0.0.0.0:8086`；不通过启动隐式安装插件或导入旧 DB。Runtime 无 ServiceAccount token，非 root、只读根、cap drop；仅数据卷与 `/tmp` 可写，不挂宿主 HOME、用户 cookie、Connector/业务 token。

试用版调查/只读能力的安装验收清单（须在单独获准环境执行；远程已接受项沿原票，不重复执行或将未达项写成通过）：

1. 核实际 Pod image digest、四对象/文件版本、UID10001权限、原 provider key、同版 profile digest 和每个 PVC 的唯一 owner；TLS≥1.2、CA/SAN 校验失败必须拒绝。
2. TCP startup/readiness/liveness 只证明 8086 监听；经 Gateway 的签名 health 检查业务状态，模型未配置或重验失败时 `/internal/v1/health` 可返回503，不能把 Pod Ready 当模型 ready。管理与纯历史不应依赖模型 ready；新输入必须显式授权并满足当前 revision/profile/epoch。
3. 校验 S3 精确身份/路由、实际只读取数及拒绝路径、模型出口正反向隔离；只在能力另获授权后接通工具回调。告警自动调查还依赖 S8a 容量/准入与其原生 runner 验收，不因 S3/S4 通过而自动开启。
4. 保持 `AIOPS_DSH_TOOL_PROXY_ENABLED=false`、Runtime 四个 callback args 省略、Cluster `mutation_enabled=false`、默认只读 RBAC。`AUTOMATION_EXECUTION_AVAILABLE=False` 是现有 contract 常量，不存在可由安装者打开的同名环境开关。

审批执行完整版另需：执行能力及现场替代路径由各 owner 独立验收；S5 源码/声明退出不代替现场执行证据；Gateway-owned authorization、明确 Approval/Execution Grant、审计、幂等、dry-run、post-check/reconciliation 和 Unknown Outcome 急停均通过；只授目标资源所需 RBAC，并另取真实环境的执行授权。回调接通或模型输出本身不授权 mutation；本安装说明不修改执行开关，不提供开启命令。

升级/重启检查须与首次安装分开记录：

- 维护前停新输入并由 owner 保存一致 DB/native/PVC 备份及对应加密 key 的独立恢复材料；按上文五表工具处理 provider 迁移，核对当前源码要求的 migration 链，失败时停止，不盲目降级或还原不匹配的 DB。
- profile 所覆盖代码/镜像变化后，以 `--record-installed` 重算 evidence/manifest 并同步 Gateway；不复制旧摘要冒充当前版本。原生历史/回执保留；未知旧结果保持 unknown。
- 入口 drain15s、Pod grace45s，无额外 `preStop`；在途历史验收的 `drain:incomplete` 是非零有界中断，不是原回合成功。冷启动不自动补发输入、调用模型/查询或重试 mutation；核对回执/native/Command 增量为零。
- 无模型 ready 时先验纯历史读取；恢复新输入必须显式授权、显式模型重验/激活并使用新 epoch，旧 capability/cursor 不复活。保留原失败与新恢复结果分别记录，不以重启后的成功覆盖原 unknown。

## 定向验证与限制

在仓库根用已具备当前依赖的 Python 3.11 环境检查公开参数；`--help` 不读取业务配置/DB或启动服务。以下命令验证 CLI/部署静态约束，不替代镜像构建或部署：

```sh
python -m apps.aiops_dsh_runtime --help
python -m apps.aiops_dsh_runtime.profile --help
python -m apps.aiops_dsh_runtime.model_provider_import --help
python -m pytest -q tests/test_dsh_runtime_deploy.py
```

旧 `local_validate.py` 需要对应窗口的完整专属配置和运行环境，不能拿失效的 local-container 绝对路径直接复跑；当前不作为安装命令。文档修订的实际 argv/exit、引用检查与无业务 I/O 边界记录在本票。

0.2.1rc2 Python SDK 无 sessionQuery RPC，平台 Host bridge 调官方 native `readSession/traceEvent`；内部单会话全读，投影在内存按 after/limit/event_seq 有界，未实现原生分页性能优化。health/输入重新哈希 runtime carrier 和 profile，也有 I/O 成本。本轮不声称恶意 Host 插件隔离；管理员批准就是信任其代码。事件始终只作数据，不能授予用户/资源查询或修改权限。
