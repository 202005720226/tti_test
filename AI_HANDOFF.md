# AgentSphere Lab · AI 接手说明

给协助接手的 AI 的提示词，可直接复制：

```text
请先读 README.md 和 AI_HANDOFF.md。帮我在解压目录检查 Python 3.11，运行 run.py
初始化并启动本地 AgentSphere Lab，再根据平台界面指导我填写自己的区域、网关和镜像配置。
API Key 和 SWR 登录指令由我在页面输入。先运行离线测试、检查本地页面，再用模板查询验证云端连接。
创建模板、构建快照、推送镜像、运行云端测试或销毁资源，请按我明确要求的目标执行。
解释问题时标明具体失败阶段，并区分实际响应、离线模拟和你的推断。
```

## 启动与交接验证

1. 在解压目录确认解释器为 Python 3.11。macOS/Linux 用 `python3`，Windows 用 `py -3.11`，以实际安装路径为准。先执行 `python3 --version` 或 `py -3.11 --version`。
2. 用该解释器执行 `run.py --setup`，首次安装需要访问 Python 包仓库。启动器在项目目录新建 `.venv`，并从 `vendor/` 安装随包 AgentSphere Patch。
3. 用相同解释器执行 `run.py --check`。离线回归用 `.venv/bin/python -m unittest discover -s tests -v`。Windows 的虚拟环境解释器在 `.venv\Scripts\python.exe`。
4. 执行 `run.py`，打开终端打印的本地地址。检查首页和 `GET /api/bootstrap` 可读取，后者只验证本地后端。
5. 用户在网页填自己的配置并点击「连接并查询」。模板列表返回成功后，再按用户需求从模板构建、沙箱验证或正式 TTI 中选择下一步。

## 从哪里读代码

| 任务 | 文件和入口 |
| --- | --- |
| 启动、依赖和默认设置 | `run.py`、`configuration.py`、`config.example.json`、`requirements.txt`、`constraints.txt` |
| 前端交互 | `static/index.html` 和 `static/app.js`，模板、沙箱和 TTI 都从页面提交 |
| 本地 API、会话、鉴权 | `server.py`，查看 `do_GET`、`do_POST`、`sandbox_action` |
| 构建及 SDK 操作 | `core.py`，从 `Cloud`、`prepare_job`、`execute_job` 追到模板、实例、TTI 和报告逻辑 |
| SWR 登录和推送 | `swr_upload.py`，从 `login_to_swr`、`local_images`、`push_image` 看实际 Docker 调用 |
| 学习 API 顺序 | `scripts/create_template_build.py` → `scripts/create_access_sandbox.py`，综合例见 `scripts/learn_agentsphere.py` |
| 离线检查及兼容说明 | `tests/` 和 `docs/` 中的产品介绍、用户指南、SDK 参考、最佳实践 |

前端由本地 Python 服务提供，直接启动 `run.py` 即可。网页的模板和实例仍由华为云运行。CLI 是独立学习工具。Web 连接配置只从界面或当前项目的 `config.json` 获取。API Key 通过网页输入并保留在后端进程内存。服务重启后重新连接账号，当前会话的下载入口随会话结束，已经写入的结果文件还在 `results/`。

## API 与凭据对照

| 操作 | 服务及接口 |
| --- | --- |
| 登录 SWR、读取本机镜像、推送 | 本地 `POST /api/docker/swr-login`、`GET /api/docker/images` 和 `swr_upload` 任务调用本机 Docker。登录指令由 SWR 控制台生成，后端通过标准输入传递密码 |
| 创建模板 | AgentSphere `POST /v3/templates` 返回 `templateID`、`buildID` |
| 构建快照 | AgentSphere `POST /v2/templates/{templateID}/builds/{buildID}`，`fromImage` 指向 SWR 镜像 |
| 查询模板、快照和构建状态 | `GET /v2/templates`、`GET /templates/{templateID}`、`GET /templates/{templateID}/builds/{buildID}/status` |
| 创建、连接和销毁 | 使用打过 AgentSphere Patch 的 E2B `Sandbox.create`、`Sandbox.connect`、`Sandbox.kill` |
| 核对实例和实际快照 | `GET /v2/sandboxes` 和 `GET /sandboxes/{sandboxID}`，逐实例核对 `buildID` |
| envd 命令和文件 | `sandbox.commands.run`、`sandbox.files.read` |
| OpenClaw 应用访问 | 入站网关使用四个请求头路由到沙箱内的应用端口，数据见网页「浏览器访问配置」 |

管理面 REST 请求在 `X-API-Key` 请求头携带 AgentSphere API Key，SDK 通过 `api_key` 参数接收。SWR 使用 Docker 凭据。沙箱访问头使用本次实例的 ID、envd 和 traffic 令牌。OpenClaw 自己的 Gateway 密钥和设备批准属于应用登录。使用者提供自己账号的区域、网关域名和网关 UUID。构建用自己的 SWR 镜像地址，也可以选择现有模板的默认 Ready 快照。

## 维护时留意

- 复用当前默认 Ready 快照。兼容 SDK 按模板 ID 创建，创建后校验实际 `buildID`。历史快照可查状态和构建日志。
- OpenClaw 预设端口为 `18789`，健康路径 `/healthz`。应用端口以镜像内的实际服务配置为准。构建的 `invoke.port=49983` 是本平台使用的 envd 入口。
- Sandbox TTI 从创建发起到首条 envd 命令退出码为 0、stdout 精确匹配。OpenClaw Ready 从同一起点到健康检查 HTTP 200 且 JSON `ok=true`。设备配对和 WebSocket 交互未自动测量。诊断结果和正式基准分开分析。
- 失败先看阶段。创建调用返回不明确时先查询已有实例。envd 命令的 upstream 错误需要按时间和 Sandbox ID 关联数据面请求，不能用一行应用 stdout 确定网关根因。
- 实例的删除由其生命周期负责。测试实例逐个尝试清理，清理失败时看报告里的实例 ID。保留手工创建的实例直到主动销毁或到期。报告中的模拟结果只能用来验证代码流程。
- 单独排查 SDK 时可阅读 `scripts/isolated_sdk_probe.py`。默认离线模拟。显式开启云端模式需提供自己的模板 ID 和当前 Ready 快照 ID，见脚本 `--help`。日常测试从网页入口运行。
