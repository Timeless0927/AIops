# M2d1：可选 scoped factory boot barrier（源码冻结）

## 公开装配与范围

生产修改仅 packages/client/web/src/boot-client.ts 和 boot.ts。bootClient 的 aiopsScopedConnection 可选 boolean 仅在 true 时启用；AppWebEntry 从可信入口的 globalThis.__AIOPS_DSH_SCOPED_CONNECTION__ === true 转发。缺省/false 仍调用原 entries.start(loader, manifest)。

启用时先核对第一阶段实际 graph 闭包，再调用原 entries.start；所有第一阶段 entry 必须 ACTIVE，实际 M2d entry 必须已 mount 且 fiber.await 后仍 ACTIVE，才允许原 entries.sync 放行完整 graph。parked 的 await settlement 不等同 ready。缺 owner、消费者混入前置闭包、descriptor owner 失败/parked、factory setter 失败均拒绝启动消费者。未增加生命周期机制、私有 fiber 操作、Controller 或重试平台。

固定第一阶段为 M2d 与下列七个实际 owner：

- @deepseek-ai/dsh-client-modules
- @deepseek-ai/dsh-typert-registry
- @deepseek-ai/dsh-client-connection
- @deepseek-ai/dsh-api-gateway
- @deepseek-ai/dsh-api-remotes
- @deepseek-ai/dsh-client-file-upload
- @deepseek-ai/dsh-api-session-controller
`tests/phase-graph.json` 提供引导顺序测试所需的模块依赖图。

原公开 seam 定位：modules/src/client/entries.ts:84 的 start 创建 entries 并等待 loader；:109 的 sync；:223 的 reconcile 复用 managed identity 与 revision。boot-client.ts:36 是组合入口；boot.ts:85 是选项转发处。原 ui-workspace/src/client/index.ts:94 说明 inject 不保证 apply 顺序；navigation.ts:408 起可能在 catalog ready 后 retain。immediately 仅 prefetch，不能替代 barrier。

第一阶段仍使用原服务 inject 并发规则，全部 owner 与 M2d ACTIVE 后才创建 navigation/Agent 消费者。这里等待的是本地服务/descriptor 装配；不等待依赖全 loader ready 才启动的远端网络循环。完整 graph 从原 parsed manifest 重建 wire graph，保留每行 revision/release。原 managed entries 在 sync 时保留；定向测试验证 setter 一次。

## 输入、patch 与复现

只读输入 /tmp/aiops-dsh-web-m2a-source1；依赖 /tmp/aiops-dsh-web-m2a-deps1/node_modules。独占候选 /tmp/aiops-dsh-web-m2d1-source1；精确两源输入/输出 SHA 和行数见 source-identity.json，输入门禁见 input-sha256.json。

耐久 source-rc2.patch 仅含上述两生产文件；在 /tmp/aiops-dsh-web-m2d1-patch-verify1 上执行 patch --batch --fuzz=0 -p1，exit 0，输出 SHA 与候选完全相同（evidence/patch-apply.json）。不向接受源码应用 patch。

复现准备（仅说明，本次没有再次执行）：

1. 新建接受 source1 的独占副本，保留既有 node_modules 链接，核对输入 SHA 后应用 source-rc2.patch。
2. 将本包 tests/boot-barrier.client.spec.ts、boot-option.client.spec.ts 复制到副本 packages/client/web/tests/；将 tests/vitest.m2d1.config.mts 复制到副本根。
3. 只读复制冻结 scoped_connection_client/tests/public-fixture.ts 到副本 packages/client/web/tests/m2d1-public-fixture.ts。该 fixture SHA 为 1077b0d72a7f94bed7ac7115fc6dea7a33320d2692a148619e4c95c8729b64dc。
4. 复制原 packages/client/web/tests/boot-client.client.spec.ts 为同目录 m2d1-default-contract.client.spec.ts，仅将首行 @vitest-environment jsdom 改为 node，断言不变。原文件 SHA 为 df47988bfe87d542c768b61335faa064971e5ec30c081541502b4d107ec70b9f。
5. 运行测试前，将环境变量 `AIOPS_WEB_ACCESS` 设为本仓库 `apps/aiops_dsh_runtime/web_access` 的绝对路径。随后在上游源码副本运行以下测试。

    /tmp/aiops-dsh-web-m2a-deps1/node_modules/.bin/vitest run packages/client/web/tests/boot-barrier.client.spec.ts packages/client/web/tests/boot-option.client.spec.ts packages/client/web/tests/m2d1-default-contract.client.spec.ts --config vitest.m2d1.config.mts

配置复用原 vitest.shared.ts 的 decorator plugin 与 tsconfig.base.json，不安装依赖、不重造 loader/DOM/driver。
