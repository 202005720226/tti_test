"""AgentSphere 学习脚本。用一个 Python 文件跑通模板、快照和沙箱。

--template-id：复用已有模板，创建一个临时沙箱。
--image：用已上传到 SWR 的镜像创建模板，构建快照，再创建临时沙箱。
--sandbox-id：连接已有沙箱，运行结束后保留该实例。
"""

import argparse
import json
import os
import time
from getpass import getpass
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from e2b import Sandbox


def build_template(api, settings, image):
    # 1. 创建模板。json= 会把下面的 Python 字典序列化为 HTTP 请求的 JSON 正文。
    template_body = {
        "name": f"openclaw-learn-{uuid4().hex[:8]}",  # 自取的控制台展示名称，随机后缀减少重名。
        "gatewayID": settings["gateway_id"],           # 模板绑定的入站网关实例 ID，取自 config.json。
        "arch": "x86_64",                              # 沙箱 CPU 架构，要求源镜像有 linux/amd64 版本。
        "cpuCount": settings["cpu"],                  # 沙箱规格的 vCPU 数量，例如 2。
        "memoryMB": settings["memory"],               # 沙箱规格的内存，单位 MB，例如 8192 表示 8 GiB。
    }
    template = api.post("/v3/templates", json=template_body).raise_for_status().json()
    # templateID 是平台生成的模板 ID。buildID 是平台为本次构建分配的快照 ID。
    template_id, build_id = template["templateID"], template["buildID"]
    print(f"已创建模板 {template_id}，等待快照 {build_id} 构建完成。", flush=True)

    # 2. 用刚拿到的两个 ID 提交快照构建。构建请求成功表示云端已接单。
    build_body = {
        "fromImage": image,                 # 已上传的完整 SWR 镜像地址，由 AgentSphere 在云端拉取。
        "startCmd": settings["start_cmd"],   # 沙箱内启动业务进程的命令，本项目用它启动 OpenClaw。
        "readyCmd": settings["ready_cmd"],   # 预热时在沙箱内执行的就绪检查，退出码 0 表示通过。
        "envVars": settings["env_vars"],      # 注入沙箱的应用环境变量，例如 OPENCLAW_CONFIG_PATH。
        "networkConfiguration": {
            "networkMode": "public",         # 沙箱的出站网络模式。本示例允许沙箱访问公网服务。
        },
        "invoke": {
            "protocol": "HTTP",             # 沙箱服务调用入口的协议。
            "port": 49983,                   # 本示例保留 envd 的默认端口，供 SDK 访问命令和文件。
        },
    }
    api.post(f"/v2/templates/{template_id}/builds/{build_id}", json=build_body).raise_for_status()

    # 轮询同一个 buildID。ready 表示快照可用，error 表示构建失败。
    status_path = f"/templates/{template_id}/builds/{build_id}/status"
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        build = api.get(status_path).raise_for_status().json()
        if build["status"] == "ready":
            return template_id, build_id
        if build["status"] == "error":
            raise RuntimeError(f"快照 {build_id} 构建失败，请查看控制台构建记录。")
        time.sleep(3)
    raise TimeoutError(f"等待快照 {build_id} 超时，云端可能还在构建。")


def open_sandbox(template_id, sandbox_id, sdk_options):
    # 3. 新建时传模板 ID。连接时传已存在的沙箱 ID。
    if sandbox_id:
        return Sandbox.connect(str(sandbox_id), **sdk_options)
    # timeout=180 设置沙箱的存活时限，单位为秒。
    return Sandbox.create(template=template_id, timeout=180, **sdk_options)


def use_sandbox(api, sandbox, settings, expected_build):
    # 创建接口按模板 ID 选快照。查询实例的 buildID 确认实际使用的快照版本。
    instance = api.get(f"/sandboxes/{sandbox.sandbox_id}").raise_for_status().json()
    build_id = instance["buildID"]
    if expected_build is not None and build_id != expected_build:
        raise RuntimeError(f"预期快照 {expected_build}，实际为 {build_id}。")

    # 4. 远程执行命令。SDK 和 Patch 为 envd 请求准备路由和认证头。
    # user 和 cwd 是沙箱内的执行账号和目录。timeout 是这条命令的超时秒数。
    command = sandbox.commands.run(
        "printf 'SDK_OK'", user=settings["user"], cwd=settings["cwd"], timeout=15,
    )
    if command.exit_code != 0 or command.stdout != "SDK_OK":
        raise RuntimeError("沙箱命令没有返回预期的 SDK_OK。")

    # 5. 从沙箱读取文件。这个示例只读系统版本文件。
    os_release = sandbox.files.read("/etc/os-release", user=settings["user"])
    if not os_release.strip():
        raise RuntimeError("沙箱系统版本文件为空。")

    # 6. 直接访问 OpenClaw 的 HTTP 接口。外部 URL 是网关域名加 /healthz。
    # 网关根据请求头选择沙箱和端口。本项目的 OpenClaw 端口是 18789。
    health = httpx.get(
        settings["sandbox_url"].rstrip("/") + settings["health_path"],
        headers={
            "E2b-Sandbox-Id": sandbox.sandbox_id,                 # 要访问的沙箱实例 ID。
            "E2b-Sandbox-Port": str(settings["app_port"]),         # 目标应用端口，作为请求头发送。
            "E2b-Traffic-Access-Token": sandbox.traffic_access_token,  # 该实例的网关流量认证令牌。
            "X-Access-Token": sandbox._envd_access_token,          # 该实例的 envd 访问令牌。
        },
        timeout=10,
    ).raise_for_status()
    body = health.json()
    if health.status_code != 200 or not isinstance(body, dict) or body.get("ok") is not True:
        raise RuntimeError("OpenClaw 健康接口没有返回 HTTP 200 和 ok=true。")
    return build_id


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--template-id", type=UUID, help="复用已有模板，创建临时沙箱")
    target.add_argument("--image", help="SWR 镜像完整地址，创建模板并构建快照")
    target.add_argument("--sandbox-id", type=UUID, help="连接并保留已有沙箱")
    args = parser.parse_args()

    # 连接地址和 OpenClaw 参数沿用项目的 config.json。
    # API Key 优先从 E2B_API_KEY 读取，未设置时在终端隐藏输入。
    config_file = Path(__file__).resolve().parents[1] / "config.json"
    settings = json.loads(config_file.read_text(encoding="utf-8"))
    if not getattr(Sandbox.__init__, "_agentsphere_e2b_patched", False):
        parser.error("请用已安装 AgentSphere Patch 的项目 Python 运行。")
    key = (os.getenv("E2B_API_KEY") or getpass("AgentSphere API Key（输入不显示）：")).strip()
    if not key:
        parser.error("请提供 AgentSphere API Key。")
    sdk_options = {
        "api_key": key,                          # AgentSphere 管理 API 的账号凭据。
        "api_url": settings["api_url"],           # 管理面地址，用于创建和查询资源。
        "sandbox_url": settings["sandbox_url"],   # 数据面地址，使用同一个网关实例的公开域名。
        "request_timeout": 30,                  # SDK 请求等待时间，单位为秒。
    }

    with httpx.Client(base_url=settings["api_url"], headers={"X-API-Key": key}, timeout=30) as api:
        expected_build = None
        if args.image:
            template_id, expected_build = build_template(api, settings, args.image)
        else:
            template_id = str(args.template_id) if args.template_id else None

        sandbox = open_sandbox(template_id, args.sandbox_id, sdk_options)
        try:
            build_id = use_sandbox(api, sandbox, settings, expected_build)
        finally:
            # 7. 只销毁本次脚本新建的临时沙箱，即使上面的验证失败也尝试清理。
            if not args.sandbox_id:
                sandbox.kill(request_timeout=15)

    cleanup = "保留已有沙箱" if args.sandbox_id else "临时沙箱已清理"
    print(f"命令、文件读取、OpenClaw 健康检查均通过 | 快照 {build_id} | {cleanup}")


if __name__ == "__main__":
    main()
