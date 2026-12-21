# AIOps 开发与部署

AIOps 汇集 Kubernetes 告警、调查证据和变更审批。浏览器经 Gateway 访问服务，集群内的 Connector 只执行已授权的命令。

## 开发入口

- [领域术语](../CONTEXT.md)、[架构概览](architecture-overview.md)和[组件与数据流](current-architecture.md)
- [Gateway API](../api/openapi/gateway-v1.json)、[Console 开发](../apps/aiops_console_web/README.md)和[DSH Runtime](../apps/aiops_dsh_runtime/README.md)
- [用户手册](user-guide.md)、[Kubernetes 部署](../deploy/k8s/README.md)和[DSH 关闭态安装](../deploy/dsh/README.md)

## 镜像验证与发布

开发分支 push 不构建镜像。草稿 PR 跳过构建，转为正式评审后运行服务镜像检查，Console 按相关路径运行检查。PR 不登录镜像仓库。合入 `main` 后服务镜像自动发布，Console 仍支持按路径自动构建和手动触发。生产部署需要独立审批。

从仓库根目录，在装有 pytest 和 PyYAML 的 Python 3.11 环境里运行以下检查。它们只验证工作流和本地发布脚本，不会发布镜像。

```sh
python3.11 -m pytest -q tests/test_docker_image_workflow.py tests/test_console_delivery.py tests/test_release_local_images.py
```

## 验收边界

DSH Web 的离线制品验证与实际浏览器验收分开进行。图片附件仍需验证正常投递、投递凭证缺失时的展示限制，以及刷新不重复发送。部署前请在目标环境验证存储、网络策略、配置和恢复流程。
