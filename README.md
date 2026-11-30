# AgentSphere Lab：本地沙箱测试平台

这是一个可独立运行的交付包，包含 Python 后端、浏览器前端、命令行脚本、测试、依赖清单和文档。支持模板创建、快照构建与查询、沙箱创建和访问、串行 / 并行 TTI 测试，以及 OpenClaw 测试报告导出。

**首次接手先读本文；让 AI 帮忙时，再让它读 `AI_HANDOFF.md`。**

## 1. 接收者需要准备什么

本地：

- 安装 Python 3.10 或以上，推荐 Python 3.11。已有 Python 不符合版本时，先安装合适版本。
- 有浏览器。无需 Node.js、npm、本地 Docker，也无需购买服务器来部署本网页。
- 首次安装需要联网下载 Python 依赖。包内已附 AgentSphere Patch wheel；不包含其他所有平台的离线依赖，也不包含 Python 安装程序。

云端：

- 自己的华为云 AgentSphere 服务、API Key 和对应资源权限。
- 自己区域的管理 API 地址、入站网关公网域名和网关实例 ID。
- 按官方文档完成 OBS/SWR 终端节点等前置配置。
- 自己已经上传到 SWR 的 x86_64 镜像，或已有 Ready 模板快照。镜像访问权限需满足平台拉取要求。

本包不附带任何人的 API Key、真实网关 ID、个人镜像地址、已创建实例或测试运行数据。已有云资源不会因为复制文件而复制到接收者账号。

## 2. 解压并启动

将整个 `AgentSphere-Lab` 文件夹解压到任意可写目录，**不要只复制 index.html**。浏览器需要通过本地后端调用云服务。

### Mac / Linux

在终端进入解压后的文件夹，然后执行：

```bash
python3 run.py
```

也可执行：

```bash
bash start.sh
```

Mac 可双击 `start.command`；如果系统阻止双击或没有执行权限，直接使用上面的终端命令。

### Windows

双击 `start.cmd`，或在解压目录打开终端执行：

```powershell
py -3 run.py
```

若没有 `py` 命令但已有合适的 Python：

```powershell
python run.py
```

依赖版本由 requirements.txt 和 constraints.txt 固定。

首次启动自动在项目内创建 `.venv` 并安装依赖。安装成功后启动服务。以后依赖没有变化时直接启动，不重复安装。

浏览器打开：

```text
http://127.0.0.1:8765
```

保留这个终端。按 Ctrl+C 停止服务。端口被占用时：

```bash
python3 run.py --port 8766
```

对应地址为 `http://127.0.0.1:8766`。Windows 将命令开头的 `python3` 换成 `py -3` 或 `python`。

只安装、不启动：

```bash
python3 run.py --setup
```

只检查环境、不安装、不调用云端：

```bash
python3 run.py --check
```

## 3. 填写自己的配置

在网页顶部输入 API Key，展开“区域与网关配置”，填写：

| 字段 | 获取位置 / 含义 |
| --- | --- |
| 管理 API 地址 | 区域对应的 AgentSphere API。默认示例是西南－贵阳一，其他区域自行更换 |
| 沙箱入站网关地址 | 模板详情 → 网络配置 → 入站网关 → 公网域名，前面加 `https://`，不带路径 |
| 网关实例 ID | 自己账号的网关 UUID，不是域名，也不是模板 ID |
| API Key | AgentSphere API Key 管理页面申请；只在网页输入 |

点击“连接并查询”执行只读模板查询。Key 默认隐藏字符，连接成功后清空输入框，显示中间掩码；后端只保留在进程内存，不写进报告或浏览器持久存储。

不想每次填写非敏感地址，可以复制示例配置：

```bash
python3 -c "from shutil import copyfile; copyfile('config.example.json', 'config.json')"
```

编辑 `config.json`，填写自己的 `sandbox_url`、`gateway_id`、`image` 等默认值，再重启服务。**不要向这个文件添加 API Key**，配置加载器不接受密钥字段。没有 `config.json` 也能运行，直接在网页填写。

## 4. 模板与快照

1. 打开“模板与快照”。
2. 输入完整 SWR 镜像地址，格式为 `SWR域名/组织/镜像:版本`，不带 `docker pull` 或 `https://`。
3. 组织名、模板名、镜像名由使用者自己选择；例如 `team_lab` 只是组织名示例。模板名留空可自动生成。
4. CPU、内存默认 2 vCPU / 8 GiB。展开运行配置，确认启动命令、就绪命令、环境变量和健康检查适合镜像中的应用。
5. 点击“创建模板并构建”，在任务动态查看进度和日志。
6. 点击“查询云端模板”，找到模板，再查询快照。Ready 表示该构建可用。

当前 OpenClaw 预设：

```text
启动命令：node /app/openclaw.mjs gateway
就绪检查：curl -sf http://localhost:18789/healthz
应用端口：18789
健康路径：/healthz
配置路径：/home/node/.openclaw/openclaw.json
```

这些值可以修改，不是所有镜像的通用入口。更换应用时同步修改。envd 管理服务端口 49983 与 OpenClaw 应用端口 18789 用途不同。

取消“创建后立即构建快照”可只创建模板。之后可选择 waiting/error 项，点击“用上方配置构建”。该操作使用当前表单里的镜像和运行配置。

平台不会自动覆盖同名模板。没有填写完整 LTS 绑定参数时不发送日志采集开关。停止本地等待不会取消已经提交的云端构建，后续可重新查询。

**快照限制：**当前华为兼容文档的 SDK 创建参数只有模板 ID，未明确提供历史快照 ID 直传。页面可查看所有快照，但只允许使用当前默认的 Ready 快照创建；创建后检查实际 `buildID`。历史快照不会被假装当作创建目标。

## 5. 沙箱创建和访问

1. 选择模板和当前默认 Ready 快照。
2. 在“沙箱管理”点击创建，默认存活 1800 秒。
3. 创建时复用模板配置，无需再次向 `Sandbox.create()` 传应用端口。
4. 使用操作台查询状态、检查应用、执行远程命令；默认 Linux 用户 `node`、目录 `/home/node`，按镜像实际情况修改。
5. 浏览器访问需要先点击“浏览器访问配置”，按输出配置 Modify Headers 四条规则，再打开网关页面。
6. 网页需要 OpenClaw Gateway 密钥时，点击获取 Gateway 令牌并复制。它不是华为云 API Key。
7. 需要配对时，粘贴网页中 `openclaw devices approve` 后面的 requestId，再点击批准。只粘贴 ID，不是整条命令，也不是 Sandbox ID。
8. 使用完点击销毁，或等待实例超时。

关闭网页或本地服务不会自动销毁手动实例。服务重启后内存会话消失，云端资源仍按其生命周期运行；可以重新连接账号，查询云端实例并连接已有 ID。

看到 `500: Failed to connect to upstream cluster` 时，先查询云端实例，确认是否已经创建成功。平台区分创建请求与后续检查，只对已有实例的探测做有限重试，不为重试探测重新创建实例。500 的具体底层原因需要请求链路日志，不应仅凭提示认定是镜像或端口问题。

## 6. TTI 与报告

选好目标快照，在“TTI 性能测试”设置总轮数，默认 3 轮。可选**串行**（逐个创建、检测、销毁）或**并行**（同时最多 N 个沙箱，N 可设为 1～10 且不超过总轮数；完成一个再补一个）。每个沙箱独立调用 SDK、独立计时、独立探测并在结束时销毁；每次测试都计入成功率。并行模式的实际并发数还受账号云资源配额限制。

| 指标 | 口径 |
| --- | --- |
| create_ms | 调用 Sandbox.create 开始到 SDK 返回实例对象 |
| tti_ms | 同一起点到应用健康接口首次满足上述成功条件（Service Ready TTI） |
| batch_elapsed_ms | 该批次所有测试的总墙钟耗时，包含实例清理，不等于单实例 TTI |
| 成功率 | 成功轮数 / 实际记录的轮数，失败保留在分母中 |
| 平均 / P50 / P95 | 仅统计成功轮次；不足 20 个成功样本不提供 P95 |

计时包含客户端网络、SDK、网关认证与轮询等待；不包含模板构建、客户端初始化、额外快照核对、销毁、浏览器配对或模型首字延迟。每轮新建不代表保证云端冷启动，也不代表已经验证聊天和模型推理。

**重要：当前实现的是服务就绪 TTI，不是之前讨论的设备配对 + WebSocket Interactive TTI。后者尚未接入，不应在报告中混用。**

当前成功条件适合 OpenClaw 的 `/healthz`。其他应用如果响应不同，需要修改判定逻辑，不能只换路径就认为等价。

CSV 逐轮保存到项目 `results/`。任务完成或停止后可下载 CSV、Markdown 和可打印 HTML 报告。停止测试会在当前调用返回后清理已取得 ID 的测试实例；清理失败会停止后续轮次并提供实例 ID。若创建请求未返回 ID，应另查云端是否有残留实例。

## 7. 可选命令行脚本

先完成 `run.py --setup`。Mac/Linux 用 `.venv/bin/python`；Windows 用 `.venv\Scripts\python.exe`。

模板创建和构建（将引号内内容换成自己的实际地址和网关 UUID）：

```bash
.venv/bin/python scripts/create_template_build.py --image "SWR域名/组织/镜像:版本" --gateway-id "自己的网关UUID" --preview
```

确认预览后去掉 `--preview` 才会提交云端操作。也可以用 `--api-url` 更换区域。

查询云端模板：

```bash
.venv/bin/python scripts/create_access_sandbox.py --list-templates
```

创建并交互访问：

```bash
.venv/bin/python scripts/create_access_sandbox.py --sandbox-url "https://自己的网关域名"
```

TTI（命令行脚本暂只支持串行；网页操作台支持串行和并行模式）：

```bash
.venv/bin/python scripts/create_access_sandbox.py --sandbox-url "https://自己的网关域名" --tti --runs 3
```

命令行脚本通过参数或环境变量读取配置，不自动加载网页的 `config.json`。API Key 通过隐藏输入或 `E2B_API_KEY` 环境变量传入。

## 8. 测试与目录

在安装依赖后执行离线测试，不创建真实云资源：

```bash
.venv/bin/python -m unittest discover -s tests -v
```

```text
AgentSphere-Lab/
├── run.py、start.sh、start.command、start.cmd   安装和启动
├── requirements.txt、constraints.txt、vendor/                   固定版本依赖与 Patch
├── core.py、server.py、configuration.py         Python 后端
├── static/                                    HTML / CSS / JavaScript 前端
├── scripts/                                   可选命令行脚本
├── tests/                                     离线验证
├── docs/                                      随包参考文档
├── config.example.json                        非敏感配置示例
└── AI_HANDOFF.md                               AI 接手说明
```

`.venv/`、`config.json`、`results/` 为运行时内容，不随交付包分发。包内 `MANIFEST.sha256` 可核对文件是否完整。

已在 Mac / Python 3.11 验证依赖安装、后端与离线测试。Windows/Linux 提供跨平台入口，尚未分别在真实系统上验收。首次真实操作建议使用自己的测试账号，先查询，再小规模运行。

## Sandbox TTI 指标更新

核心 Sandbox TTI 从 Sandbox.create 前的 perf_counter 起点到首条唯一 printf 命令退出码为 0、stdout 精确匹配且未超时。create_ms 仅表示 SDK 返回耗时。OpenClaw Ready Time 从同一起点到网关 /healthz HTTP 200 且 JSON ok=true。Interactive TTI 需包含设备配对、WebSocket 认证及认证后交互验证；目前未实现自动验证，默认 not_tested，API interactive=true 时 manual_required，不产生时间。后续应用失败不抹掉 Sandbox TTI。

历史 tti_ms 仍是应用就绪时间，不能作为 Sandbox TTI；新统计仅使用 sandbox_status=success 的 sandbox_tti_ms。串行、1～10 并行、取消、清理失败停止调度保持原机制。

### 健康检查可靠性策略

Sandbox TTI 定义保持不变；应用健康失败不会清空已测得的 Sandbox TTI。
`ready_timeout` 仍为从创建开始的总测量截止时间（默认 60 秒，可配置 0.1～120 秒）。
`health_request_timeout` 默认 5 秒（可配置 0.1～5 秒），连接、读取及单次请求总时限均不超过该值与剩余预算的较小值；请求总时限通过异步取消执行，不留下后台请求线程。
`health_max_attempts` 默认 60（可配置 1～600），达到次数上限或总截止时间即停止；重试间隔也受剩余预算限制。
每个沙箱独立执行健康检查。截止后仍执行快照校验与清理，这些收尾操作不计入测量截止时间。
报告分别统计 Sandbox TTI、OpenClaw Ready、完整轮次（含清理）成功率；CSV 记录尝试次数、停止原因及各类失败计数。
502/503/504 记为 gateway_http，仅表示网关类 HTTP 状态，不能单凭状态码确定根因；另外区分连接/读取/请求超时、网络错误、认证、JSON 格式和应用未就绪。

### 小规模并发诊断（不会自动运行）

在 TTI 页面选择模板与 Ready 快照，设为“并行”，轮数与并发数均为 2（需要时均为 3）。
- 实验 A：选择“诊断：并行创建后延迟命令”，诊断延迟默认 1 秒。全部创建调用返回后，各实例等待指定延迟，再执行一次首条命令。
- 实验 B：选择“诊断：串行创建后并行命令”。创建调用互斥；全部实例创建返回后放行首条命令，不额外应用实验 A 的延迟。

用户点击开始会创建真实资源；本次开发验证只运行模拟离线测试。
API 参数分别为 `diagnostic=parallel_delay` / `diagnostic=serial_create`，共同要求 `mode=parallel` 且 `runs=concurrency`，实验 A 使用 `diagnostic_delay=1`。
恢复正式基准选择 `diagnostic=none`。每个作业和逐轮 CSV 均标记实验类型，独立汇总，不能把诊断值合并到正式 TTI 样本。
Sandbox TTI 仍从该实例最初 Sandbox.create 发起计至首条命令成功；屏障等待、诊断延迟均计入，串行创建排队发生在该实例创建发起之前，不计入该实例 TTI。总截止时间不重置；诊断等待可能耗尽预算并产生真实失败。
命令仅尝试一次，不自动恢复。CSV 保留完整脱敏 traceback、阶段、异常类型、尝试次数及请求区间；Markdown/HTML 提供时间表。对两个区间，`max(start1,start2) < min(end1,end2)` 表示客户端调用重叠，不表示服务器实际执行必然重叠。
身份诊断使用作业盐的哈希标识，记录 SDK 实例的 envd 路由、应用路由及实例 ID/凭据引用，比较 SDK 配置与该实例健康请求头的一致性。相同网关路由是正常情况，应结合实例 ID 和凭据判断。此检查覆盖请求构造配置，不是网络抓包，不能证明网关内部路由正确。创建请求尚无 Sandbox ID；快照核对与清理直接使用本轮 SDK 返回的 ID。异常及日志通过会话凭据脱敏，不输出 Token。
