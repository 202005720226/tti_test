"""跨平台入口：创建项目虚拟环境、安装依赖、检查环境或启动本地服务。"""
import argparse
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import venv

ROOT = Path(__file__).resolve().parent
PYTHON_RELATIVE = "Scripts/python.exe" if os.name == "nt" else "bin/python"
ENVIRONMENT = next((ROOT / name for name in (".venv-new", ".venv")
                    if (ROOT / name / PYTHON_RELATIVE).exists()), ROOT / ".venv")
PYTHON = ENVIRONMENT / PYTHON_RELATIVE
STAMP = ENVIRONMENT / ".dependencies.sha256"


def dependencies_installed():
    """核对已有环境的固定版本，不因缺少安装标记重复下载。"""
    probe = (
        "from importlib.metadata import version; from pathlib import Path; "
        "lines = Path('constraints.txt').read_text(encoding='utf-8').splitlines(); "
        "pins = [line.strip().split('==') for line in lines "
        "if line.strip() and not line.lstrip().startswith('#')]; "
        "assert all(version(name) == expected for name, expected in pins)"
    )
    result = subprocess.run([str(PYTHON), "-c", probe], cwd=ROOT, capture_output=True)
    if result.returncode:
        return False
    return subprocess.run([str(PYTHON), "-m", "pip", "check"], cwd=ROOT,
                          capture_output=True).returncode == 0


def fingerprint():
    digest = hashlib.sha256((ROOT / "requirements.txt").read_bytes())
    digest.update((ROOT / "constraints.txt").read_bytes())
    for wheel in sorted((ROOT / "vendor").glob("*.whl")):
        digest.update(wheel.read_bytes())
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--setup", action="store_true", help="只创建虚拟环境并安装依赖")
    mode.add_argument("--check", action="store_true", help="只检查环境，不安装依赖、不访问云端")
    parser.add_argument("--port", type=int, default=8765, help="本地网页端口")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        raise SystemExit("固定依赖需要 Python 3.11 或以上，建议使用已验证的 Python 3.11。")
    if not 1 <= args.port <= 65535:
        raise SystemExit("端口应为 1～65535。")
    os.chdir(ROOT)
    print(f"使用项目解释器：{PYTHON}", flush=True)
    if args.check:
        if not PYTHON.exists():
            raise SystemExit("尚未初始化，请先执行 python run.py --setup。")
    else:
        if not PYTHON.exists():
            print("正在创建项目 .venv……", flush=True)
            venv.EnvBuilder(with_pip=True).create(ENVIRONMENT)
        signature = fingerprint()
        if not STAMP.exists() or STAMP.read_text().strip() != signature:
            if dependencies_installed():
                print("固定依赖已安装，跳过安装。", flush=True)
            else:
                print("正在安装项目依赖，首次需要联网访问 Python 包仓库……", flush=True)
                subprocess.run([str(PYTHON), "-X", "utf8", "-m", "pip", "install", "-r", "requirements.txt"], cwd=ROOT, check=True)
            STAMP.write_text(signature)
    check = (
        "from e2b import Sandbox; import httpx; from importlib.metadata import version; "
        "assert getattr(Sandbox.__init__, '_agentsphere_e2b_patched', False), 'AgentSphere Patch 未加载'; "
        "import core; print('环境检查通过：e2b=' + version('e2b') + ', httpx=' + version('httpx') "
        "+ ', patch=' + version('agentsphere-e2b-patch'))"
    )
    subprocess.run([str(PYTHON), "-c", check], cwd=ROOT, check=True)
    if args.setup or args.check:
        return
    os.execv(str(PYTHON), [str(PYTHON), str(ROOT / "server.py"), "--port", str(args.port)])


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"命令执行失败（退出码 {exc.returncode}）。检查上方错误、Python 版本和网络后重试。") from None
