# AI 接手说明

## 用户可直接复制的提示词

```text
这是一个本地 AgentSphere / OpenClaw 沙箱测试平台。
请先阅读 README.md 和 AI_HANDOFF.md，确认 Python、依赖和我的云端配置，
使用 run.py 初始化并启动。先执行环境检查和离线测试，再进行只读资源查询。
API Key 由我在网页输入，不写入源码、配置、日志或报告。
创建、构建、运行真实 TTI 和销毁云资源，按我实际要求或网页操作执行。
遇到问题请结合真实响应定位，不要把示例名称、端口或 ID 当成所有环境的固定值。
```

## 结构与边界

- 前端是 `static/index.html`、`styles.css`、`app.js`。不需要 Node.js 构建，不依赖在线 CDN。
- 本地后端是 Python 标准库 `ThreadingHTTPServer`，监听 127.0.0.1。任务通过线程执行，网页轮询更新。
- `core.py` 包含管理面 REST 请求、SDK 实例操作、TTI 和报告；`server.py` 包含 HTTP 路由和会话。
- `configuration.py` 只加载 `config.json` 中已声明的非敏感默认项。密钥在网页提交后保留于内存。
- `run.py` 创建项目自己的 `.venv`，按 `requirements.txt` 安装；不要依赖交付者原有虚拟环境或绝对目录。
- `vendor/` 中为 AgentSphere Patch 0.2.0。E2B 版本固定为 2.42.0，httpx 为 0.28.1。
- 独立 CLI 位于 `scripts/`，不要当作前端后台必须并行启动的两个进程；网页运行只需启动 `run.py`。
- 平台本地运行，实例仍运行在华为云。交付包不包含任何云资源权限。

## 建议接手顺序

1. 查看当前用户 Python 版本；推荐 3.11，最低 3.10。
2. 在包根目录执行 `python3 run.py --setup`；Windows 按 README 使用 `py -3`。
3. 执行 `python3 run.py --check`。
4. 使用 `.venv` 的 Python 执行 `-m unittest discover -s tests -v`。
5. 根据用户所在区域和账号填写网关和镜像。不要把空配置换成交付者的个人信息。
6. 启动 `python3 run.py`，访问本地地址，先查询模板/快照验证连接。
7. 按用户需求创建沙箱或运行小规模 TTI，确认清理与报告的真实结果。

Windows 虚拟环境 Python 在 `.venv\Scripts\python.exe`，Unix 在 `.venv/bin/python`。

## 核心 API 对照

| 功能 | 接口 / SDK |
| --- | --- |
| 创建模板 | POST /v3/templates → templateID、buildID |
| 查询模板 | GET /v2/templates，名称为 names 数组，状态为 buildStatus |
| 查询快照 | GET /templates/{templateID} → builds |
| 构建 | POST /v2/templates/{templateID}/builds/{buildID}，镜像字段 fromImage |
| 构建状态和日志 | GET /templates/{templateID}/builds/{buildID}/status，日志为 logEntries |
| 创建 / 连接实例 | Sandbox.create / Sandbox.connect |
| 快照核对 | GET /sandboxes/{sandboxID} → buildID |
| 实例列表 | GET /v2/sandboxes |
| envd 命令 / 文件 | sandbox.commands.run / sandbox.files.read |
| 销毁 | sandbox.kill |

华为兼容实现与上游 E2B 不完全相同。优先查 `docs/` 中“产品介绍”的 E2B 兼容性说明，再查 SDK 参考和本地已安装源码；不要直接套用上游未支持的参数。

## 必须保持的行为

- 不把任意历史快照 ID 塞进 `Sandbox.create(template=...)` 冒充精确版本选择。当前仅创建默认 Ready 快照，并检查实际 buildID。
- 管理服务检查和应用检查分开；49983 是当前 envd 入口，18789 是 OpenClaw 应用预设，可按实际配置调整。
- 创建请求异常不能直接证明实例不存在。后续检查异常时保留已返回的实例 ID；只重试只读探测，不盲目重试创建。
- `io.weight unavailable ... skipping` 不能独立证明沙箱启动失败。用时间、模板 ID、快照 ID、Sandbox ID 核对日志归属。
- 未提供完整 LTS ID 时不要只发送 `enableStdLogs=true`。
- 同名模板可能有更新语义；本平台默认阻止无意覆盖。
- 手动实例退出页面后保留，受超时控制；TTI 实例逐轮清理；清理失败停止后续轮次。
- TTI 支持串行或最多 10 个并行工作线程，每个实例独立清理；不自动批准浏览器，也不代表模型可用。报告只能写已验证内容。
- 已知凭据必须脱敏，只有显式获取访问配置或应用令牌时返回相应值；报告不包含凭据。

## TTI 定义

串行/并行均从每个 Sandbox.create 开始，到该实例应用接口 HTTP 200 且 JSON ok=true；并行的 batch_elapsed_ms 仅为批次总耗时。创建前的目标校验、HTTP 客户端初始化、计时后的精确快照核对和销毁不计入。失败保留在成功率分母；统计耗时只取成功样本；不足 20 个成功样本不提供 P95。不保证冷启动，也不是模型首字延迟或设备配对+WebSocket Interactive TTI。

修改计时、重试、取消、清理或判定条件时，应同步修改测试、README 和报告文案。不要为了让测试“通过”放宽真实成功条件。

## 当前限制

- 无历史快照直接创建能力；当前默认 Ready 快照才可选用于创建。
- 无云端 API Key 或网关权限时，不能靠本地代码自动解决。
- 第一次安装依赖需要网络；不是全平台离线安装包。
- 文档链接只指向随包 docs 文件，不依赖交付者磁盘路径。
- 没有服务端会话持久化。重启后需要重新连接账号和已有实例，已保存的结果文件仍在 results/。
- macOS / Python 3.11 已验证；其他系统需要在对应环境做实际验证。

## Sandbox TTI 指标更新

核心 Sandbox TTI 从 Sandbox.create 前的 perf_counter 起点到首条唯一 printf 命令退出码为 0、stdout 精确匹配且未超时。create_ms 仅表示 SDK 返回耗时。OpenClaw Ready Time 从同一起点到网关 /healthz HTTP 200 且 JSON ok=true。Interactive TTI 需包含设备配对、WebSocket 认证及认证后交互验证；目前未实现自动验证，默认 not_tested，API interactive=true 时 manual_required，不产生时间。后续应用失败不抹掉 Sandbox TTI。

历史 tti_ms 仍是应用就绪时间，不能作为 Sandbox TTI；新统计仅使用 sandbox_status=success 的 sandbox_tti_ms。串行、1～10 并行、取消、清理失败停止调度保持原机制。
