---
status: accepted
date: 2026-10-28
---

# ADR-0062：DSH Runtime 显式模型 CONNECT 代理

## 背景

父 `ModelTransport` 默认本地解析并校验地址范围，固定第一个数值 IP 连接，随后验证原域名 TLS。
特定部署的直连 DNS/TCP/TLS 不可用，而部署可信 HTTP 代理的原域名 CONNECT 和系统 CA/hostname TLS 已通过无模型 API 检查。
该观察不证明模型 Key、协议或能力；也不授权隐式读取系统代理或降低证书校验。

## 决策

部署可用 `--model-http-connect-proxy <JSON文件路径>` 显式配置一个无认证 HTTP CONNECT 代理和一个精确模型 endpoint。
仅支持数值 IPv4 或括号 IPv6 代理地址、显式端口；拒绝 hostname、userinfo、路径、query、fragment、歧义重复 JSON 字段及额外字段。
代理可有意位于部署内网或 loopback，必须由部署 owner 信任并限制可达来源；它不是管理员模型设置，也不进入 DB 或 SDK child。

`target_endpoint` 在装配时必须精确命中现有 `ApprovedModelTargets` 的 external HTTPS scheme/host/port/path/scope；
明确非公网 literal、Service/内部域和 localhost 不可作为代理 target。只有这一目标采用代理，其他 approved target（含内部模型）保留直连。
父进程在每次模型请求前仍复核 allowlist。默认未配置完全沿用原行为，不读取环境/系统代理，不重试、换 IP 或 direct fallback。

**此路径把目标 DNS 与出口选择交给部署可信代理。** CONNECT 使用原域名 authority；本地不先解析目标。
代理 200 和原域名 TLS 均不能证明远端 peer IP 已经通过本地范围校验；代理侧 DNS/出口约束是该路由新增的信任边界。
对比“本地解析后 CONNECT 数值 IP”，后者会保留本地 DNS 故障，也不能约束代理实际连接行为，因此不采用。
域名过滤只拒绝显然内部输入，不能证明任意外域在代理端不会解析到内网。

CONNECT 明文只发送 authority/Host，不发送模型 Authorization、Key、child marker、prompt 或请求体，不协商代理认证。
状态行、单 header、header 数量、总 header 分别限制为1024 bytes、2048 bytes、32个、8192 bytes；
只接受 HTTP/1.0/1.1 200，严格消费到空行，拒绝畸形 framing、不消费代理正文、不暴露代理返回内容。
之后仍通过原域名 SNI、CA 与 hostname 完成 TLS，再发送原模型字节及父 Key。

代理 TCP/CONNECT/TLS/响应/SSE 共用原 `_Call` 的累计 deadline、socket registry、cancel/close 和可信结果回调。
完整 HTTP 才可报告成功；SSE `[DONE]` 不替代 HTTP EOF，F3 完整父 barrier 和冷恢复凭证规则保持。
失败只产生现有安全错误，不泄露代理 header/配置或模型 Key。

## 部署与验收边界

修改平台 Python 源码会改变既有 profile artifact inventory；复用原 native 安装，以 `profile --record-installed` 重算 evidence/manifest，
同步 Gateway 所用 manifest 并校验实际运行源码，不重装 native、不改历史 DB 或补造旧成功。
代理 JSON 由独立部署配置治理，网络私有转发/来源规则归部署 owner；它不成为 native 插件或新 provider/framework。

受控本地 CONNECT/TLS 和 synthetic Key 的定向测试验证配置、凭据、证书、失败关闭及父结果边界；
真实外部模型验证由独立部署窗口执行，代码测试和此前无 API 网络观察均不能代替该结果。
