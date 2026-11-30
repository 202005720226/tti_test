# AgentSphere Lab · GitHub 通用本地部署指南

本仓库为 **AgentSphere Lab 本地沙箱测试平台** 的完整可独立运行项目，支持华为云 AgentSphere 模板创建、快照构建与查询、SWR 本机镜像推送、沙箱创建与远程访问、串行/并行 TTI 性能测试及测试报告导出。

---

## 1. 环境前置条件

| 类别 | 要求 |
| --- | --- |
| **Python** | Python **3.11+**（已在 macOS / Python 3.11 验证，`run.py` 强制校验 `>= 3.11`） |
| **Git** | 用于从 GitHub 克隆仓库 |
| **网络** | 首次部署需联网从 PyPI 安装 `requirements.txt` / `constraints.txt` 固定依赖；`agentsphere_e2b_patch-0.2.0-py3-none-any.whl` 已随仓库内置在 `vendor/` |
| **浏览器** | 现代浏览器即可（无需 Node.js / npm） |
| **Docker（可选）** | 仅在通过网页「上传本机镜像到 SWR」功能推送本机 `linux/amd64` 镜像时需要 |
| **云端账号** | 华为云 AgentSphere API Key、区域管理 API 地址、入站网关公网域名、网关实例 UUID 及 SWR 镜像 / Ready 快照 |

---

## 2. 一键克隆并部署

### macOS / Linux

```bash
git clone https://github.com/202005720226/tti_test.git AgentSphere-Lab
cd AgentSphere-Lab
chmod +x deploy.sh start.sh start.command
./deploy.sh
```

常用参数：
```bash
./deploy.sh --port 8766               # 指定端口（默认 8765）
./deploy.sh --python /path/python3.11 # 手动指定 Python 3.11+ 解释器路径（默认自动扫描 PATH/Homebrew/uv/pyenv/conda）
./deploy.sh --setup-only              # 仅创建 .venv、安装依赖并自检，不启动服务
./deploy.sh --skip-tests              # 跳过离线单元测试直接启动
```

### Windows（PowerShell）

```powershell
git clone https://github.com/202005720226/tti_test.git AgentSphere-Lab
cd AgentSphere-Lab
.\deploy.ps1
```

常用参数：
```powershell
.\deploy.ps1 -Port 8766                      # 指定端口（默认 8765）
.\deploy.ps1 -Python "C:\Python311\python.exe" # 手动指定 Python 3.11+ 解释器
.\deploy.ps1 -SetupOnly                      # 仅初始化环境与自检，不启动服务
.\deploy.ps1 -SkipTests                      # 跳过离线单元测试直接启动
```

---

## 3. 日常快捷启动

首次部署完成后，依赖已缓存在项目内 `.venv/` 中，后续无需重复安装：

- **macOS / Linux**：`bash start.sh` 或 `python3.11 run.py`（macOS 也可双击 `start.command`）
- **Windows**：双击 `start.cmd` 或运行 `py -3.11 run.py`
- **访问地址**：浏览器打开 `http://127.0.0.1:8765`
- **停止服务**：在终端按 `Ctrl+C`

---

## 4. 可选：预置非敏感默认配置（`config.json`）

如不想每次启动在网页重新填写区域、网关与镜像默认值，可复制示例配置（已被 `.gitignore` 忽略，不会提交到 Git）：

```bash
cp config.example.json config.json
```

编辑 `config.json`（**禁止写入 API Key**，配置加载器会拒绝密钥字段；API Key 仅在网页输入并保存在后端进程内存）：

```json
{
  "api_url": "https://agentsandbox.cn-southwest-2.myhuaweicloud.com",
  "sandbox_url": "https://你的入站网关公网域名",
  "gateway_id": "你的网关实例UUID",
  "image": "SWR域名/组织/镜像:版本",
  "cpu": 2,
  "memory": 8192,
  "app_port": 18789,
  "health_path": "/healthz",
  "start_cmd": "node /app/openclaw.mjs gateway",
  "ready_cmd": "curl -sf http://localhost:18789/healthz",
  "env_vars": {
    "OPENCLAW_CONFIG_PATH": "/home/node/.openclaw/openclaw.json"
  },
  "user": "node",
  "cwd": "/home/node",
  "config_path": "/home/node/.openclaw/openclaw.json"
}
```

---

## 5. 部署后验证

1. **检查本地后端状态**（只读本地，不触发云端请求）：
   ```bash
   curl -s http://127.0.0.1:8765/api/bootstrap
   ```
2. **连接云端验证**：
   打开 `http://127.0.0.1:8765` → 顶部输入 **API Key** → 展开「区域与网关配置」填写管理 API 地址、沙箱入站网关地址和网关实例 ID → 点击 **「连接并查询」**。成功返回模板列表即部署完成。
3. **离线单元测试（随时可复跑）**：
   ```bash
   # macOS / Linux
   .venv/bin/python -m unittest discover -s tests -v

   # Windows
   .\.venv\Scripts\python.exe -m unittest discover -s tests -v
   ```

---

## 6. 仓库目录结构说明

```text
AgentSphere-Lab/
├── deploy.sh / deploy.ps1                 # GitHub 克隆后的一键部署与自检脚本（macOS/Linux & Windows）
├── DEPLOY.md                              # 本文档：GitHub 通用部署与目录说明
├── run.py                                 # 跨平台核心入口（创建 .venv、校验/安装依赖、启动 server.py）
├── start.sh / start.command / start.cmd   # 日常快捷启动脚本
├── requirements.txt / constraints.txt     # 固定版本 Python 依赖清单（e2b==2.42.0、httpx==0.28.1 等）
├── vendor/
│   └── agentsphere_e2b_patch-0.2.0-py3-none-any.whl  # 内置 AgentSphere E2B SDK Patch
├── AgentSphere_SDK_Source.zip             # AgentSphere SDK 源码参考包
├── configuration.py                       # 非敏感配置加载与校验
├── config.example.json                    # 非敏感默认配置模板
├── core.py                                # 华为云 AgentSphere API/SDK 封装、模板构建、沙箱管理与 TTI 引擎
├── batch_async.py / batch_common.py       # 异步批处理引擎与公共批处理逻辑
├── server.py                              # 本地 HTTP 后端与 API 路由（默认端口 8765）
├── static/
│   ├── index.html                         # Web 操作台页面结构
│   ├── app.js                             # 前端交互与状态管理
│   └── styles.css                         # 界面样式
├── scripts/
│   ├── create_template_build.py           # CLI：模板创建与快照构建（支持 --preview）
│   ├── create_access_sandbox.py           # CLI：模板查询、沙箱创建访问与串行 TTI
│   ├── isolated_sdk_probe.py              # CLI：SDK 独立排查探针（默认离线模拟）
│   └── verify_batch_ui_v2.mjs / verify_live_ui_v2.mjs  # UI 验收脚本
├── tests/                                 # 离线单元测试套件（共 129 项，不访问云端）
│   ├── test_platform.py / test_code_fix.py
│   ├── test_batch_engines.py / test_batch_v2.py / test_concurrency_limits.py
│   ├── test_local_http_v2.py / test_manual_lifecycle.py / ui_fixture_v2.py
│   └── test_isolated_sdk_probe.py / test_wave_burst.py
├── docs/                                  # 随包手册、PDF 文档、审计与验收记录
│   ├── AgentSphere-Lab_Web端使用手册.md / .docx / _图文版.docx
│   ├── AgentSphere-Lab_Web端功能核验清单.md
│   ├── AgentSphere 产品介绍.pdf / 用户指南.pdf / SDK参考.pdf / 最佳实践.pdf
│   ├── BATCH_ENGINE_DELIVERY*.md / ENGINE_PARITY_AUDIT.md / SDK_CONNECTION_POOL_AUDIT.md 等
│   └── assets/web-user-guide/             # 使用手册配图
├── MANIFEST.sha256                        # 原始交付包文件 SHA-256 校验清单
├── README.md                              # 完整功能与操作手册
└── AI_HANDOFF.md                          # AI 协助接手与维护指南
```

> **运行时生成目录（已写入 `.gitignore`，不会提交至仓库）**：`.venv/`、`.venv-new/`、`config.json`、`results/`、`__pycache__/`。
