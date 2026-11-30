"""Push an existing Docker image to Huawei Cloud SWR using Docker's login."""

import re
import shlex
import subprocess
import threading


PLATFORM = "linux/amd64"
TAG = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}"
IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")
SOURCE = re.compile(r"[a-z0-9][a-z0-9._:/-]{0,254}:" + TAG)
SWR_HOST = r"swr\.[a-z0-9-]+\.myhuaweicloud\.com"
SWR = re.compile(
    SWR_HOST + r"/[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*:" + TAG
)
LAYER_PROGRESS = re.compile(r"[a-f0-9]{8,64}:\s*(Waiting|Preparing|Pushing|Retrying|Pushed|Layer already exists)\b", re.I)
AUTH_ERROR = re.compile(r"authenticate error|get user token error|unauthorized|authentication required|no basic auth|denied", re.I)
_DOCKER_WRITE_LOCK = threading.Lock()


def docker(*args, timeout=20, stdin_text=None):
    input_options = {"stdin": subprocess.DEVNULL} if stdin_text is None else {"input": stdin_text}
    try:
        result = subprocess.run(
            ["docker", *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", timeout=timeout, **input_options,
        )
    except FileNotFoundError:
        raise RuntimeError("找不到 Docker 命令，请先安装 Docker Desktop。") from None
    except subprocess.TimeoutExpired:
        if stdin_text is not None:
            raise RuntimeError("Docker 登录超时，请确认 Docker Desktop 正常运行后重试。") from None
        raise RuntimeError("Docker 操作超时。若正在推送，请先到 SWR 确认目标标签状态。") from None
    if result.returncode:
        if stdin_text is not None:
            # 登录输出不回传，避免错误响应意外带出登录凭据。
            raise RuntimeError("SWR 登录失败。请确认 Docker Desktop 已启动，并使用该仓库新生成的登录指令。")
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if args[:2] == ("image", "push"):
            lines = [line for line in lines if not LAYER_PROGRESS.match(line)]
            auth_line = next((line for line in reversed(lines) if AUTH_ERROR.search(line)), None)
            if auth_line:
                raise RuntimeError("SWR 认证失败。请生成新的登录指令，在上传区登录 SWR 后重试。\n" + auth_line[:600])
        detail = "\n".join(lines[-4:])[-1200:] or f"退出码 {result.returncode}"
        raise RuntimeError(detail)
    return result.stdout


def parse_login(command, expected_registry):
    invalid = "请粘贴华为云 SWR 控制台生成的完整 docker login 指令。"
    if not isinstance(command, str) or len(command) > 8192:
        raise ValueError(invalid)
    command = command.replace("\\\r\n", " ").replace("\\\n", " ")
    try:
        parts = shlex.split(command)
    except ValueError:
        raise ValueError(invalid) from None
    if parts[:2] != ["docker", "login"]:
        raise ValueError(invalid)

    fields = {}
    registry = ""
    flags = {"-u": "user", "--username": "user", "-p": "password", "--password": "password"}
    tokens = iter(parts[2:])
    for token in tokens:
        flag, equals, value = token.partition("=")
        if flag in flags:
            name = flags[flag]
            value = value if equals else next(tokens, "")
            if name in fields or not value or re.search(r"[\x00-\x1f\x7f]", value):
                raise ValueError(invalid)
            fields[name] = value
        elif not registry and re.fullmatch(SWR_HOST, token):
            registry = token
        else:
            raise ValueError(invalid)

    if not registry or fields.keys() != {"user", "password"} or fields["user"].startswith("-"):
        raise ValueError(invalid)
    if expected_registry and registry != expected_registry:
        raise ValueError("登录指令的仓库域名与上传区填写的不一致。请确认区域和仓库后重试。")
    return registry, fields["user"], fields["password"]


def login_to_swr(command, expected_registry):
    registry, user, password = parse_login(command, expected_registry)
    if not _DOCKER_WRITE_LOCK.acquire(blocking=False):
        raise RuntimeError("本机 Docker 正在上传或登录，请等当前操作结束。")
    try:
        # 固定 Docker 子命令。秘密只通过标准输入传递，由 Docker 保存登录凭据。
        docker("login", "--username", user, "--password-stdin", registry, stdin_text=password + "\n")
        return registry
    finally:
        _DOCKER_WRITE_LOCK.release()


def local_images():
    rows = docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}}").splitlines()
    return sorted({row for row in rows if SOURCE.fullmatch(row)})


def upload_config(body):
    source = str(body.get("source", "")).strip()
    target = str(body.get("target", "")).strip()
    if not SOURCE.fullmatch(source):
        raise ValueError("请选择带标签的本机 Docker 镜像。")
    if len(target) > 255 or not SWR.fullmatch(target):
        raise ValueError("目标须为华为云 SWR 域名/组织/仓库:标签。请检查四个字段。")
    return {"source": source, "target": target}


def push_image(source, target, log):
    if not _DOCKER_WRITE_LOCK.acquire(blocking=False):
        raise RuntimeError("本机 Docker 正在上传或登录，请等当前操作结束。")
    try:
        log(f"检查本地镜像 {source} 是否有 {PLATFORM} 版本")
        # 固定选中标签此刻的镜像 ID，后续检查与打标签使用同一份镜像。
        listed = docker("image", "ls", "--no-trunc", "--format", "{{.ID}}", source)
        ids = {line for line in listed.splitlines() if IMAGE_ID.fullmatch(line)}
        if len(ids) != 1:
            raise RuntimeError(f"无法从本机镜像列表唯一定位 {source}。请重新读取镜像列表并选择。")
        image_id = ids.pop()
        try:
            platform = docker(
                "image", "inspect", "--platform", PLATFORM,
                "--format", "{{.Os}}/{{.Architecture}}", image_id,
            ).strip()
        except RuntimeError as exc:
            raise RuntimeError(f"无法读取 {PLATFORM} 版本：{exc}") from exc
        if platform != PLATFORM:
            raise RuntimeError(f"本机未保存 {source} 的完整 {PLATFORM} 镜像。")
        docker("image", "tag", image_id, target)
        log(f"正在推送 {target}")
        output = docker("image", "push", "--platform", PLATFORM, target, timeout=1800)
        for line in output.splitlines()[-4:]:
            log(line)
        log(f"镜像已上传：{target}")
    finally:
        _DOCKER_WRITE_LOCK.release()
