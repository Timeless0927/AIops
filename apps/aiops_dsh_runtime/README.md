# DSH Runtime 与关闭态原版 Web profile

离线 `aiops-web` profile 使用 [固定清单](web-packages.lock.json) 中的 10 个官方包和 5 个本地包。准备前需核对制品及补丁摘要。通过 `AIOPS_TEST_DSH_WEB_ARCHIVES` 指定本地官方包目录后，可运行 `tests/test_dsh_web_boot_profile.py` 和 `tests/test_dsh_web_profile.py`。

本进程继续拥有 Model Provider、父 ModelTransport、原生存储与每 input child 的生命周期；Gateway 是唯一浏览器入口、业务授权与审批/审计/幂等 owner。现有 Console 保留。

M1 新增受信部署选择的 `aiops-web` profile；SDK 默认配置仍为 `sdk-minimal`。启动入口从已核验 evidence 读取 profile，不允许 HTTP/model 选择。每个既有 history/input Host 内同时装配原版 Web 与 SDK，单一 sdkAppStartup，沿用 sessions/storage/history/readonly/model-route。无模型 history Host 与 per-input child 不是一个全局 Host；probe 显式使用独立 sdk-minimal。生命周期、父凭据/child marker、F3 和 retire 顺序保持。

## 固定制品与离线准备

固定 Python SDK/runtime-bin `0.2.1rc2`（requirements-dsh.txt/Linux wheel lock 不变），官方 Web release `0.2.1-rc.2 / 332895e`。carrier 提供 dsh-base、web-app、原版 client/dist；七个 npm 发布 tarball 的名称和 SHA 在 `web-packages.lock.json`；四个 patch 的输入/输出 SHA 复用 `web_access/*upstream.json`，Gateway 必须含 R1 home 清空和 narrow status guard。M2a1 在原六包四 patch 基础上新增 UiSession exact rc2 tarball，Session/UiSession client 差额与最终逐文件 SHA 只取已接受的 web_access/session_factory/compiled-manifest.json；该 metadata 本身及 patch hash 由正式锁固定。

部署准备者先取得这七个 exact 发布 tarball，统一放到一个 archives 目录；本模块不联网、不跑 pnpm、不源码构建、不改 venv 或 VFS。以下参数由本次部署指定，不依赖任何 spike 目录：

    python -m apps.aiops_dsh_runtime.web_profile --home "$DSH_HOME" --archives "$DSH_WEB_ARCHIVES"
    python -m apps.aiops_dsh_runtime.profile --home "$DSH_HOME" --profile aiops-web --record-installed --admission-snapshot "$SNAPSHOT" --evidence "$EVIDENCE" --gateway-manifest "$GATEWAY_MANIFEST"

目标 aiops-web 目录必须不存在且不在服务。preparer 校验 tarball，保留各包完整 LICENSE/发布内容，对原四份编译模块重放原 patch，再为 Session/UiSession 组合已接受 client patch，完整输出必须匹配接受 manifest；调用固定 carrier 的 dump-default-config 在封存前生成原生根配置，避免首启重写 seal。失败目录保留，改用新的受信准备目录，不在活跃 profile 上补包或重封。当前接受 builtin 空插件 snapshot；用户插件仍由原来源/版本/lock 校验，不将 builtin 伪装为插件授权。

record-installed 将整个 selected tree、七包各文件、Web overlay、Web lock、web_access 身份/投影/client/patch 源码、平台/协议、SDK/carrier/sidecars 与依赖版本纳入 evidence。tarball provenance 是部署准备记录，digest 是实际制品身份，不是上游供应链证明。native sessions 不在 profile tree，不迁移或复制。

## 关闭边界与下一阶段

Host 只监听 `127.0.0.1:0`，由 OS 分配；这是仅供同 runtime 容器内部使用的监听例外。每个 endpoint 随原 SDK Host 退出，M1 无固定 Web URL。patched Connection 未安装 external admission 时拒绝 index、owner launch token、connect、API 和 WS；printUrl/openBrowser 均 false，stdout 专属 SDK。M1 不挂 aiops-web-access/grants、runtime tunnel、Gateway/edge 入口，不提供 DeepSeek 账号登录。

fileUploads/settings 只为原组件依赖保留，原版危险工具及 terminal/files/account/plugin/model/jobs UI 均关闭，实际非 owner 方法权限依赖 M2 完整授权装配。不要为本地验收加 owner fallback。

M2 开放前必须按 `web-m1-design-review.md` 的 Session scope/child generation 路由：shell/static 可走 history，live follow 必须命中实际 child，retire/continue 自动失效旧 generation 并重连；不能将全部流量指向 history Host，不能 pin child 阻止 F3，也不能刷新重投。

回退 sdk-minimal 须先沿原 drain/NativeRoot 停旧 owner，并按实际回退制品重做匹配 seal/manifest；未证 quiesced 保持 unknown，原 journal/receipt/revision/profile/epoch/父证明不改。完整用户升级、真实模型/F3、M2/附件/Handoff/业务面板/部署不由本地 M1 证明。

受影响 Module selectors：`tests/test_dsh_web_profile.py`、`tests/test_dsh_runtime_profile.py`、`tests/test_dsh_probe_resource_lifecycle.py`、`tests/test_dsh_probe_diagnostics.py`。
