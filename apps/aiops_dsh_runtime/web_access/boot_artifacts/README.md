# M2d2：原版 Web 发布差额与正式离线 profile（冻结交独审）

本阶段消费用户报告已接受的 M2d1/95eb8319，不修改其两源行为；M2b2/ef647b91、Gateway scope/671f8821 沿原范围接受。当前交付是可供原版入口消费的真实 Web/frontend 制品和正式离线 prepare，完整 Host/登录页面留下一整链阶段。

## 可消费产物

- web-rc2.patch.gz：精确官方 dsh-client-web@0.2.1-rc.2 上的发布差额，20 文件输出；真实 TypeScript 6.0.3 noCheck emit + 原 staticLinked/tsdown 0.22.2 编译。仅 lib/index.js 与声明输出有差额，Web 的 CSS 未变；部分声明差额只是原 map 尾注移除，不额外美化或扩大修改。
- frontend-rc2.patch.gz：精确官方 dsh-web-frontend@0.2.1-rc.2 上的真实 Vite 6.4.3 served-page 输出差额，92 文件输出。使用原 main.ts/config、CSS、字体、分块和产品隔离插件；选择发布 index，不构建官方 files 排除的 preview worker。没有字符串替换页面或新 loader。
- 未改行为的官方 dsh-web-app@0.2.1-rc.2：原 web-app 从自身位置 resolve frontend/package.json；正式 overlay 禁用原 web-runtime row，使用新的 web-runtime-npm row 显式加载 profile-local 官方包，以消费本次 dist。bundle 列表仍是原 dsh-base/web-app。
- profile-entry/：仅通过原 webserver/index-inject 公开 hook 在脚本前注入 __AIOPS_DSH_SCOPED_CONNECTION__=true；不注册路由、不提供 admission/grant。原 AppWebEntry 消费此可信配置；其他 profile 不加载它。
- 原冻结 scoped_connection_client 的 package.json/index.mjs/client.js 原样进入正式 profile。该插件、Session 双 client、四 patch 和七个既有官方包全部保留原身份。

正式 web_profile.py 预检十个 exact 官方 archives、两本地插件、编译 metadata/patch 的 SHA 后才写目标。原 Session/UiSession 组合顺序不变；新差额用系统 patch -E --batch --fuzz=0 -p1 重放并核对完整输出。篡改 receipt 不能改变已锁定的输出。正式路径不引用任务 /tmp；profile.py 原递归 seal 足够，无改动。关闭态仍沿原 Connection admission 拒绝访问，监听/凭据/授权不由本增量开放。

## 身份与复现

compiled-manifest.json 保存官方输入及完整发布输出的逐文件 SHA、差额 hash；official-archives.json 保存本次 npm pack --ignore-scripts 的固定版本、integrity/shasum/SHA256。正式 web-packages.lock.json 固定该 manifest SHA。build-inputs.json 为接受两源输出和原 Web 窄编译输入；frontend-inputs.json 为原 frontend 输入与实际编译 Web/依赖 lock 身份。frontend-package.json / frontend-package-lock.json 为独占任务构建依赖，不用于正式 prepare 安装。

构建只在新副本 /tmp/aiops-dsh-web-m2d2-source1，接受 source/deps/prepared 均只读。可复现步骤（参数自行选择新的独占目录）：

1. 从原接受源码建立新副本，校验 boot_barrier/source-identity.json 输入并零 fuzz 应用接受 source-rc2.patch。原 Session 五源保持接受输出。
2. 以现有锁定 TypeScript/tsdown tooling 供新副本解析依赖，运行 node build-web.mjs SOURCE TOOLING。编译 noCheck，不是语义 typecheck；原11源发射33文件，然后原 tsdown.config.ts 产出 JS/CSS。
3. 将 frontend-package.json 作为独占依赖目录的 package.json、frontend-package-lock.json 作为 package-lock.json，运行 npm ci --ignore-scripts --no-audit --no-fund。首次实际用了 npm install 创建该锁，再仅补 exact simple-icons@16.31.0；未全仓安装或改全局依赖。
4. 在该独占依赖目录的官方 dsh-client-web 包内，仅覆盖官方发布清单中 lib/ 对应的本次真实编译输出；保留官方 package.json/LICENSE。将新副本 node_modules 指向该任务依赖目录。运行 NODE_ENV=production node --import TOOLING/node_modules/tsx/dist/loader.mjs build-frontend.mjs SOURCE TOOLING。原 Vite 构建和最终输入门禁构建均成功；输入/输出身份未变，不再重复构建。
5. official-archives.json 的三个新官方输入可用 npm pack --ignore-scripts --pack-destination ARCHIVES 对应 name@version 取得，核对其 SHA；原七包输入沿既有锁。make-release.py --source SOURCE --archives ARCHIVES --work NEW_WORK 仅以系统 diff 生成压缩发布差额，不冒充编译。
6. 正式离线入口（不依赖上述任务目录）：python -m apps.aiops_dsh_runtime.web_profile --home HOME --archives ARCHIVES；然后 python -m apps.aiops_dsh_runtime.profile --home HOME --profile aiops-web --record-installed --admission-snapshot SNAPSHOT --evidence EVIDENCE --gateway-manifest MANIFEST。需要既有固定 SDK/runtime-bin；prepare 不联网、不 build、不安装。

本次 inputs：/tmp/aiops-dsh-web-m2d2-archives1；候选输出：/tmp/aiops-dsh-web-m2d2-offline-final1。最终 seal 在全部本阶段 runtime 源和 metadata 固定后重新生成，见 evidence/seal.log，不能复用 M2b2 或前轮 digest。
