#!/usr/bin/env bash
# AgentSphere Lab 通用本地部署脚本（macOS / Linux）
# 用法：
#   ./deploy.sh                        # 自动查找 Python 3.11+、安装依赖、运行离线测试并启动服务（默认端口 8765）
#   ./deploy.sh --port 8766            # 指定端口启动
#   ./deploy.sh --python /path/python  # 手动指定 Python 3.11+ 解释器路径
#   ./deploy.sh --setup-only           # 仅初始化 .venv、安装依赖并自检，不启动服务
#   ./deploy.sh --skip-tests           # 跳过离线单元测试直接启动

set -euo pipefail

PORT=8765
SETUP_ONLY=0
SKIP_TESTS=0
CUSTOM_PYTHON="${PYTHON_BIN:-}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port)
      PORT="${2:?--port 需要指定端口号}"
      shift 2
      ;;
    --python)
      CUSTOM_PYTHON="${2:?--python 需要指定解释器路径}"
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
      sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'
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

is_valid_python() {
  local bin="$1"
  [[ -n "$bin" ]] || return 1
  if [[ "$bin" == */* ]]; then
    [[ -x "$bin" ]] || return 1
  else
    command -v "$bin" >/dev/null 2>&1 || return 1
  fi
  "$bin" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null
}

# 1. 检测 Python 3.11+（优先显式参数 -> PATH -> 常见安装路径 / uv / pyenv / conda）
PY_BIN=""

if [[ -n "$CUSTOM_PYTHON" ]]; then
  if is_valid_python "$CUSTOM_PYTHON"; then
    PY_BIN="$CUSTOM_PYTHON"
  else
    echo "错误：指定的 Python 不可用或版本低于 3.11: $CUSTOM_PYTHON" >&2
    exit 1
  fi
fi

if [[ -z "$PY_BIN" ]]; then
  for candidate in python3.11 python3.12 python3.13 python3 python; do
    if is_valid_python "$candidate"; then
      PY_BIN="$(command -v "$candidate")"
      break
    fi
  done
fi

if [[ -z "$PY_BIN" ]] && command -v uv >/dev/null 2>&1; then
  uv_py="$(uv python find '>=3.11' 2>/dev/null || true)"
  if is_valid_python "$uv_py"; then
    PY_BIN="$uv_py"
  fi
fi

if [[ -z "$PY_BIN" ]]; then
  shopt -s nullglob
  for candidate in \
    /opt/homebrew/bin/python3.11 \
    /opt/homebrew/bin/python3.12 \
    /opt/homebrew/bin/python3.13 \
    /opt/homebrew/bin/python3 \
    /usr/local/bin/python3.11 \
    /usr/local/bin/python3.12 \
    /usr/local/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/3.11/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 \
    "$HOME"/.local/share/uv/python/cpython-3.11*/bin/python3* \
    "$HOME"/.local/share/uv/python/cpython-3.12*/bin/python3* \
    "$HOME"/.local/share/uv/python/cpython-3.13*/bin/python3* \
    "$HOME"/.pyenv/versions/3.11*/bin/python \
    "$HOME"/.pyenv/versions/3.12*/bin/python \
    "$HOME"/.pyenv/versions/3.13*/bin/python \
    "$HOME"/miniconda3/bin/python \
    "$HOME"/anaconda3/bin/python
  do
    if is_valid_python "$candidate"; then
      PY_BIN="$candidate"
      break
    fi
  done
  shopt -u nullglob
fi

if [[ -z "$PY_BIN" ]]; then
  echo "错误：未找到 Python 3.11+。请先安装 Python 3.11+，或使用 --python /path/to/python3.11 指定路径。" >&2
  exit 1
fi

echo "==> 使用解释器: $("$PY_BIN" --version) ($PY_BIN)"

# 兼容 httpx 0.28.1：移除 NO_PROXY / no_proxy 中会导致 InvalidURL(':1]') 的 ::1 / [::1] 项
sanitize_no_proxy() {
  local val="$1"
  "$PY_BIN" -c '
import sys
items = [x.strip() for x in sys.argv[1].split(",") if x.strip()]
items = [x for x in items if x not in ("::1", "[::1]")]
print(",".join(items))
' "$val"
}
if [[ -n "${NO_PROXY:-}" ]]; then
  export NO_PROXY="$(sanitize_no_proxy "$NO_PROXY")"
fi
if [[ -n "${no_proxy:-}" ]]; then
  export no_proxy="$(sanitize_no_proxy "$no_proxy")"
fi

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
  echo "==> 初始化完成。后续可直接运行: $PY_BIN run.py --port $PORT"
  exit 0
fi

# 5. 启动本地 Web 服务
echo "==> 启动 AgentSphere Lab：http://127.0.0.1:${PORT}"
exec "$PY_BIN" run.py --port "$PORT"
