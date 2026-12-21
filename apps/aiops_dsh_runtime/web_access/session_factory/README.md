# M2a Session connection factory 候选

2026-11-17。独审报告已裁定 SOURCE ACCEPT，R1/R2关闭；两反例2/2 PASS、三 selector43/43 PASS、五源SHA未变。**compiled候选冻结供独立验收；不把作者自测等同artifact接受。** 原同步契约阻断已由接受的异步差额解决。

## 范围和证据

factory支持同步/Promise lease，必需ready；同SID共享装配与普通首次open。同步retain返回reference；pending getter拒绝。Agent ready仅等装配，不等lease.ready/history，避免inbound自等待。pending UiSession返回稳定observable；原Controller/Session snapshot/stream及无factory同步路径保留。root catalog/status/control/reconnect与routed SID隔离；失败/release/root dispose复用精确清理。

独审R1修复：按新reference自身getter/ready判断，不能借已发布全局binding；失败release。R2修复：独立观察lease.ready rejection并退役，即使只有Agent引用；不增加history I/O。只改原五源中的index/service，两个回归加入原public selector。

- 源码三selector：43 passed / 0 failed，contract-default4.log；用户转达独审亦43/43，两反例2/2。
- exact prepare的两个真实bundle经原createClientModuleSystem运行同一公开Interface selector：9 passed / 0 failed，compiled-selector3.log。
- 正常TypeScript6.0.3五源emit共10项，noCheck=true；原upstream tsdown/clientBundle只构建两个client。**未执行语义typecheck，emit/build不冒充typecheck。**

没有runtime/login/routing/Gateway/API接线、浏览器入口、模型/凭据、业务网络/远端/部署；不改accepted venv/VFS/M1 prepared，无Git stage/commit/push或主管摘要改动。依赖仅下载到任务/tmp。M2b另有owner，本成果不进入其范围。

## 冻结产物

    /tmp/aiops-dsh-web-m2a-prepare2/session/package
    /tmp/aiops-dsh-web-m2a-prepare2/ui/package

- source-rc2.patch：精确五源，对只读rc2 dry-run成功。
- session-client-rc2.patch：相对exact Session发布包，client bundle及四源emitted JS/declarations，共9路径。
- ui-client-rc2.patch：相对exact UiSession发布包，client bundle/client declaration，共2路径；发布清单不含emitted JS，保持原发布面。
- compiled-manifest.json：两个exact tarball/patch hash、全部最终81/12文件SHA、package.json身份；manifest.json汇总源码/工具/checks/archive。
- build_clients.py / emit_types.mjs / client-only.config.ts：正常TypeScript emit和两包原upstream /client配置；Session指定原tsconfig.client.json，无自建bundler/全仓编译。
- archive_compiled.py / prepare_candidate.py：从exact release生成/组合窄patch，在全新output逐文件核验，未接入生产prepare/profile。
- tests/：原公开对象synthetic carrier与原ModuleLoader双bundle装载适配，不替换Controller/UiSession/Remote/scheduler。

原connection-rc2.patch、session-controller-rc2.patch、gateway-rc2.patch、sdk-server-rc2.patch四项均未变。Session组合：exact release → accepted session-controller-rc2.patch → 新client patch。最终server lib/index.js SHA256=a38a53feb0672e4ef0c98379cd439dfa01e6b5afca33b7abc73987396fb8ec5c，保留冷follow/projection修复。两个package.json、正常ModuleLoader格式与/client types/default exports原样保留。source maps正常生成；exact release的files不发布map，本候选保持该发布面。

## 复现命令

仓库根目录：

    OWNER=apps/aiops_dsh_runtime/web_access/session_factory
    python3 "$OWNER/build_clients.py" --source /tmp/aiops-dsh-web-m2a-source1 --tooling /tmp/aiops-dsh-web-m2a-deps1
    python3 "$OWNER/archive_compiled.py" --source /tmp/aiops-dsh-web-m2a-source1 --session-tgz /tmp/aiops-dsh-web-m0c-2-pack/deepseek-ai-dsh-api-session-controller-0.2.1-rc.2.tgz --ui-tgz /tmp/aiops-dsh-web-m2a-artifacts1/deepseek-ai-dsh-client-ui-session-0.2.1-rc.2.tgz --work /tmp/aiops-dsh-web-m2a-archive-NEW
    python3 "$OWNER/prepare_candidate.py" --session-tgz /tmp/aiops-dsh-web-m0c-2-pack/deepseek-ai-dsh-api-session-controller-0.2.1-rc.2.tgz --ui-tgz /tmp/aiops-dsh-web-m2a-artifacts1/deepseek-ai-dsh-client-ui-session-0.2.1-rc.2.tgz --output /tmp/aiops-dsh-web-m2a-prepare-NEW

先将source patch应用到rc2任务副本。测试准备：tests/vitest.config.mts复制到副本根vitest.m2a.config.mts；tests另外两文件复制到packages/api/session-controller/tests/；副本node_modules链接任务deps。其它upstream原码和测试不修改。

已通过源码命令（不再重跑）：

    cd /tmp/aiops-dsh-web-m2a-source1
    /tmp/aiops-dsh-web-m2a-deps1/node_modules/.bin/vitest run packages/api/session-controller/tests/session-factory-public.client.spec.ts packages/client/ui-session/tests/ui-session.client.spec.ts packages/api/session-controller/tests/client-contract.client.spec.ts --config vitest.m2a.config.mts

准确compiled / 原ModuleLoader命令（已实际9/9）：

    cd /tmp/aiops-dsh-web-m2a-source1
    M2A_COMPILED_SOURCE=/tmp/aiops-dsh-web-m2a-prepare2 /tmp/aiops-dsh-web-m2a-deps1/node_modules/.bin/vitest run packages/api/session-controller/tests/session-factory-public.client.spec.ts --config vitest.m2a.config.mts

装载适配仅向原createClientModuleSystem提供公开boot/staticModules/loadBundle；两个bundle走正常window.__ModuleLoader__.load/factory，种子为原Cordis/Gateway/store/slots/React。Node同realm脚本执行模拟classic script，不代表真实浏览器验收。
