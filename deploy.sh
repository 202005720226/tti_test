#!/usr/bin/env bash
# AgentSphere Lab 通用本地部署脚本（macOS / Linux）
# 用法：
#   ./deploy.sh                  # 安装依赖、运行离线自检并启动服务（默认端口 8765）
#   ./deploy.sh --port 8766      # 指定端口启动
#   ./deploy.sh --setup-only     # 仅初始化 .venv 与安装依赖，不启动服务
#   ./deploy.sh --skip-tests     # 跳过离线单元测试直接启动

set -euo pipefail

PORT=8765
SETUP_ONLY=0
SKIP_TESTS=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port)
      PORT="${2:?--port 需要指定端口号}"
      shift 2
      ;;
    --setup-only)
      SETUP_ONLY=1
      shift
      ;;
    --skip-tests)
      SKIP_TESTS=1
      shift
      ;;
    -h|--help)
      sed -n '2,7p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "未知参数: $1（使用 --help 查看用法）" >&2
      exit 1
      ;;
  esac
done

PROJECT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
cd "$PROJECT_DIR"

# 1. 检测 Python 3.11+
PY_BIN=""
for candidate in python3.11 python3 python; do
  if command -v "$candidate" >/dev/null 2>&1; then
    if "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      PY_BIN="$candidate"
      break
    fi
  fi
done

if [[ -z "$PY_BIN" ]]; then
  echo "错误：未找到 Python 3.11+，请先安装 Python 3.11 或以上版本。" >&2
  exit 1
fi

echo "==> 使用解释器: $("$PY_BIN" --version) ($PY_BIN)"

# 2. 创建项目虚拟环境并安装固定版本依赖（含内置 vendor/ Patch wheel）
echo "==> 初始化虚拟环境并安装依赖..."
"$PY_BIN" run.py --setup

# 3. 环境自检（校验 e2b / httpx / agentsphere-e2b-patch）
echo "==> 执行环境自检..."
"$PY_BIN" run.py --check

# 4. 运行离线单元测试（不访问云端、不创建云资源）
if [[ "$SKIP_TESTS" -eq 0 ]]; then
  echo "==> 运行离线单元测试..."
  .venv/bin/python -m unittest discover -s tests -v
fi

if [[ "$SETUP_ONLY" -eq 1 ]]; then
  echo "==> 初始化完成。后续可直接运行: ./start.sh 或 $PY_BIN run.py --port $PORT"
  exit 0
fi

# 5. 启动本地 Web 服务
echo "==> 启动 AgentSphere Lab：http://127.0.0.1:${PORT}"
exec "$PY_BIN" run.py --port "$PORT"
