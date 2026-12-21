# DSH Web 制品与补丁声明

- 上游：DeepSeek Harness，官方 tag `dsh-v0.2.1-rc.2`，release commit `332895e`，MIT。
- Python SDK/runtime-bin：`0.2.1rc2`，沿 requirements-dsh.txt 与既有 Linux wheel lock，carrier 内含原版 Web client/dist；本轮不重编译或修改 carrier/VFS。
- 六个 npm 包均固定 `0.2.1-rc.2`，精确包名、tarball SHA 与编译模块 SHA 见 web-packages.lock.json 及其引用 metadata。prepare 完整保留各包 LICENSE、package.json、README、类型、client/dist；部署分发时应连同它们交付。
- 原样补包：host-directory-picker、api-workspace-controller。最小编译制品补丁：client-connection（外部 admission，拒绝 owner fallback）、api-session-controller（非 owner 冷读/安全投影）、api-gateway（受限 ready、R1 home 清空、窄 status）、sdk-jsonrpc-server（requestId 去重与受控 cancel）；统一 diff 与输入/输出 SHA 均在 web_access/。
- aiops-web.patch.yml 是平台配置 overlay，未复制或重画原版 UI；M1 不装 browser admission，不开放页面。

本声明及 artifact seal 只描述当前固定制品与修改，不构成上游供应链证明。
