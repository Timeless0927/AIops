# DSH 外部 admission 与 viewer projection（M0c-2 第一分片）

此 Module 为固定 rc.2 Host 提供请求绑定的非 owner admission、只读 RemoteAccessPolicy 和短时 grant 失效处理。生产 Gateway 入口未挂载；当前交付是自有 Module、精确 patch 和可复现的本地 npm 替换装配，不是生产 carrier/image。

- Gateway `DshWebAccess` 复用现有 cookie 登录会话与 `DshChat.readable_native`；后者复用 history 的当前用户、角色、资源 binding、附件和图片 delivery 判定。有精确delivery边界的未完成图片回合作为withheld，不能关联边界的仍整会话拒绝。当前只许合成数据；完整动态grant/实时刷新验收留M0c-2第二分片。
- Gateway→runtime 保持现有 Ed25519 服务认证。可选 `web_grants` 开启后，runtime 接受已签名的 `/internal/v1/dsh-web/grants`，并允许传递恰好一组可信 principal 头。默认装配继续剥离这些头。
- `WebGrants(clock, publish)` 校验短时 grant；文件 publication 由装配层注入。`index.mjs` 是 Host 的文件/时钟/Peer Adapter，读取 runtime-owned key/grants 文件并装配 `ExternalAdmission`。
- `ExternalAdmission` 的公开操作为 `admit`、`bindings`、`sweep`、`close`，时钟、grant 查询、Peer 创建/失效及观察均注入。只给 global list/control/access 和已授权 Session 的 read actions；不提供 owner fallback 或 interaction。
- HMAC-SHA256 输入是 `method + '\n' + Host实际path/query + '\n' + base64url(principal) + '\n' + sha256(body)`。principal 含 `actor/gsid/grantsRev/exp/nonce`，最长60秒；grant最长15秒。nonce只接受一次；实际POST buffered body再由Connection patch核验。Cookie、客户端principal头和token query不能产生owner身份。
- `connection-rc2.patch` 仅针对 `upstream.json` 固定官方 `@deepseek-ai/dsh-client-connection@0.2.1-rc.2` 编译输出，添加外部admission接点、禁止owner回退及`/connect`、释放Peer和核验body。未修改venv安装物或SEA VFS。

## 复现装配

需复用已接受的 M0a profile/官方 SDK runtime-bin `0.2.1rc2`，以及 npm/node/patch。官方 npm tarball 可重新获取：

```bash
npm pack @deepseek-ai/dsh-client-connection@0.2.1-rc.2 --pack-destination /tmp/aiops-dsh-web-m0c-1-pack
python3 apps/aiops_dsh_runtime/web_access/prepare_connection.py \
  /tmp/aiops-dsh-web-m0c-1-pack/deepseek-ai-dsh-client-connection-0.2.1-rc.2.tgz \
  /tmp/aiops-dsh-web-m0c-1-prepared
```

目标目录必须不存在；重复复验应选新的具名 `/tmp` 目录。preparer校验tarball、包名/版本、原module与patch后module SHA-256，并运行 `node --check`。实际本轮命令通过，见实施证据 `prepare.log`。tarball含上游MIT LICENSE，复制package时完整保留；版权及许可正文沿用上游包和已接受M0a的 `THIRD_PARTY_NOTICES.md`/`UPSTREAM-LICENSE`，不将包或bundle重复存档。

profile的connection row指向 `./node_modules/@deepseek-ai/dsh-client-connection/lib/index.js`，另加载本Module `index.mjs`，config注入 `keyFile/grantsFile/auditFile`。key/运行数据仅位于mode0700的临时树，key文件mode0600。

定向验证：`tests/test_dsh_web_access.py`（含调用 `tests/dsh_web_admission_contract.mjs` 的Python→JS签名contract）、`tests/test_dsh_web_transport.py`、`tests/test_dsh_runtime_http.py`。

## Viewer projection与nonowner原版shell

`projection.mjs:createViewer(grant, helpers)`为纯Module：grant在每次读/流打开时复制，helpers由固定rc.2 Host注入官方BlockAssembler/AssistantStreamAccumulator/expandAssistantStream。它返回按kind处理出口值的project函数，不修改journal或输入对象。`index.mjs`只做I/O和hook装配；无hook非owner拒绝。新增精确patch/固定hash为 `session-controller-rc2.patch`/`session-upstream.json`；非owner follow跳过promote，owner行为保留。

`gateway-rc2.patch`/`gateway-upstream.json`仅允许已认证`aiops-user`（interactions仍none）进入原版`$events`通知流取得ready，使原版Connection generation可建立。R1仅在aiops-user的ready出口将host.home置为空字符串；原版parser接受字符串，owner仍发送原值。回答/调用分支的owner-only及interactions检查保留。M0c-2接受时policy没有event授权，仅提供ready，内容更新使用已投影control/follow；当前M0c-3c的窄status通知差额见下。原生发送/取消或执行权限不扩展。原版源码依据与实际拒绝边界见实施票。

```bash
python3 apps/aiops_dsh_runtime/web_access/prepare_connection.py --session-controller \
  /tmp/aiops-dsh-web-m0c-2-pack/deepseek-ai-dsh-api-session-controller-0.2.1-rc.2.tgz \
  /tmp/aiops-dsh-web-m0c-2-prepared
python3 apps/aiops_dsh_runtime/web_access/prepare_connection.py --gateway \
  /tmp/aiops-dsh-web-m0c-2-pack/deepseek-ai-dsh-api-gateway-0.2.1-rc.2.tgz \
  /tmp/aiops-dsh-web-m0c-2-gateway
```

原官方包的LICENSE完整保留在/tmp副本，不归档bundle。`viewer_client/`是原版sidebar.footer.action的最小导航插件，只调用公开uiWorkspace.openSession，原版conversation负责所有渲染；没有第二套UI/浏览器状态机。`client.js`是按官方ModuleLoader factory格式手写的小入口，无新增构建依赖。本分片不判S8/完整S10通过。

R1差额验证：`tests/dsh_web_ready_contract.mjs:verifyReady`由隔离`ready-host.mjs`在真实固定Host内调用公开wireStream；owner原home相等、aiops-user空home、普通principal interactions=none拒绝均通过。最小两跳原版shell实际ready也断言空home且无真实home。固定patched digest、命令/清理与精确归档见M0c-2证据README的R1节；answers=false及result/interaction/write门禁只做精确差额静态核对，未扩大权限。

M0c-2第二分片补充：withheld边界未全部解析到turn/end时，viewer context保留unknown→全隐藏，避免空turn集合解除隐藏；仅全部匹配后使用精确映射。动态图片grant和完整S10仍未验，浏览器写门禁保持，不实现M0c-3。

## M0c-3a SDK 精确动作接缝

`sdk-server-rc2.patch`/`sdk-server-upstream.json` 固定官方SDK server npm包；通过同一preparer的`--sdk-server`模式只修改显式包副本。prompt携带requestId并复用原journal/inbox去重，包含driver已claim但user/message尚未写入时的`agent/inbox/spliced.inserted`。独立`session/cancel`要求受控`AIOPS_DSH_RUNTIME_EPOCH`及当前未闭合`turn/start.seq`匹配，只调用现有Agent.cancel，不创建/恢复Session。无epoch时拒绝，Web非owner写权限不变。

`DshSdkAdapter.dispatch(..., request_id=...)`使用官方通用request，`cancel(..., runtime_epoch=..., turn=...)`不启动Host。生产装配尚未配置epoch/接入Gateway取消路由；本子阶段仅隔离SDK验证，不表示完整S11或真实用户入口通过。精确复现、原生取消终态/现有view差异、50项定向/直接consumer结果及后续边界见M0c-3a证据。

## M0c-3c 原版写操作 UI 与未确认输入

平台prompt/cancel仍由已接受3b Gateway窄Adapter终止，原版Session生成requestId、乐观输入与cancel envelope均沿原组件。浏览器不取得owner或native写权限。`admission.mjs`仅给当前获准Session增加`event:api-session/status`，不在global增加事件；精确Gateway patch再将aiops-user emit限制为恰好sid字符串＋boolean，然后复用原资源授权判断。added/error等通知、answers/result及interaction/native写门禁保持；R1 ready.home空串差额包含在当前固定hash中。

`input_status_client/`为原版`conversation.input.dock`贡献状态区，仅GET `/api/v1/dsh-web/sessions/{native_id}/inputs`，显示Gateway receipt持久化的脱敏原问题/时间/未确认。该DTO由DshChat拥有；GET复用3b精确journal对账，无证明仍uncertain，不调用prompt或重投。新migration109为旧receipt保留null原问题；不从浏览器补造truth。HTTP响应与fetch均no-store，换Session/unmount中止读取，撤权清空问题。无新增浏览器持久状态。

原版running由获授权status通知更新，初始/刷新继续用原版list基线；slot不周期刷新list。原版Trajectory注册组件及其inject/locale通过公开slot账本复用为`aiops-trajectory`标签，不开放native settings/describe或修改全局developer preference，不重画视图；原版children slot仍由原注册拥有，图片/附件Trajectory完整承接不在此阶段证明内。原版导航仍只调用公开openSession。

本阶段公开Interface、定向selector、真实两跳/SDK/browser证据与严格边界见3c证据。Gateway/运行时生产入口仍未挂载；正式用户入口、完整F3/ModelTransport、自动重连独立恢复、全附件/非零工具均不因这次本地证明而开放。SDK3a底层未改，venv/VFS未改，固定包只在/tmp精确prepare。
