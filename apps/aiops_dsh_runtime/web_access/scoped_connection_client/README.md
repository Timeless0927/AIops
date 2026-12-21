# Gateway Session-scoped Connection 插件（M2d）

仅装配已接受 M2a 原版 public factory。Host 加载本包只贡献 manifest/browser half；本阶段不修改正式七包 profile。入口为原 ModuleLoader factory，生产客户端约60行，无新依赖、Controller、Remote 实现或重连循环。

## 装配 contract

装配方在原 Session Controller / Remote descriptor 服务就绪后，通过原 Cordis Loader mount 本 entry，并等待 entry 的公开 fiber.await() 成功，之后才允许首个 retain / Agent materialization / navigation 恢复。setConnectionFactory 在 apply 内同步且只调用一次；重复或迟到装配沿已接受 setter 明确拒绝。不要把 dsh.client.immediately 或 package inject 视为 apply 排序保证：上游 bootClient 并发 create，manifest 的 package inject 管模块到达，真实 Cordis 服务 inject 管服务可用性。本票不修改正式 boot/profile/已有导航；独立测试使用真实 loader.create、loader.await、entry.fiber.await 再执行首个 retain。完整产品启动的排序仍须总装 owner 消费此 contract，尚未证明。

factory 为每个 SID：复用 Controller 提供的 connection/remote 隔离 scope，再用 public isolate('typert') 创建本地 registry；原 installConnection、Gateway.apply/inject、root registry 的 public descriptor snapshot 与原 $mount 装配真实 Remote namespace。仅复制 session/commands/subagents descriptor，保留生成的 codec/context adapter，不生成协议。原 Agent context resolver复用同一 Controller；lease Promise 仅在 namespace mount 完成后交付，ready 表示 descriptor 可调用；网络 generation readiness/recovery 由原 Connection/Gateway 继续拥有。

final release 由原 Controller 先停 Session/control，再一次调用幂等且可等待的 lease.dispose；本插件依次释放声明式 consumer、Gateway transport、local registry，Controller 最后释放 scope。factory 交付前失败自行清理已分配资源。不调用 connection.start/reconnect 或 Session.resync，不重发输入。

## 浏览器路径

- mux：wss/ws 同源 /dsh/session/{encodeURIComponent(SID)}/api/remote.mux，仅设置原 transport.streamBaseUrl，使用原浏览器 WebSocket/Cookie。
- page/projections：同源 /dsh/session/{encodedSID}/api/session/{page|projections}，原 unary envelope、fetch credentials:same-origin、cache:no-store。
- 其余原 unary（包括原 prompt/cancel 受控入口）仍走 /dsh/api/...，保留 Gateway 原命令屏障；测试不提交输入。
- history/root Connection 保持 catalog/list/control owner；routed Session 不从 history 打开 follow。浏览器不选择 upstream、PID、port、epoch 或 child generation；child 失效使原 Connection 重新请求同一 mux URL，由 Gateway 重新 resolve owner。
- 拒绝空值、点/双点，避免 WHATWG URL 路径归一化；其余 SID 仅编码。编码测试证明 client 不注入路径，不表示 Gateway 允许该 SID：M2c 当前 _scope 拒绝路径中的百分号，因此空格/Unicode等编码 ID 的实际两跳仍 pending，只读报告给 owner，不越界修改。
