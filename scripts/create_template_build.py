"""创建 AgentSphere 模板并构建快照，镜像必须已存在于远程 SWR。

预览：python scripts/create_template_build.py --gateway-id 自己的网关UUID --image 完整镜像地址 --preview
运行：去掉 --preview，按提示输入自己的 API Key。
API Key 可通过 E2B_API_KEY 环境变量传入，不写入代码或结果文件。
--api-url 更换区域；--no-wait 只提交构建；--input 使用每行一个镜像的列表文件。
--gateway-id 也可通过 AGENTSPHERE_GATEWAY_ID 设置，默认镜像可通过 AGENTSPHERE_IMAGE 设置。
本脚本不下载或上传 Docker 镜像，不创建沙箱实例。
"""

import argparse
import getpass
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

import httpx


# ==================== 1. 环境配置 ====================
# 正式区域名称为“西南－贵阳一”，其代码是 cn-southwest-2。
API_URL = "https://agentsandbox.cn-southwest-2.myhuaweicloud.com"

# 远程镜像地址：来自已有 Ready 快照的构建日志，不是本地 Docker 镜像名。
# 格式：SWR仓库域名 / 自己的组织 / 镜像名 : 版本标签。
# 同一镜像可以创建多个模板，不需要为每个模板重新制作或上传镜像。
# 这只是交互提示中的备选值，不代表脚本自动查询了 SWR 或确认镜像当前仍存在。
DEFAULT_IMAGE = os.getenv("AGENTSPHERE_IMAGE", "")

# 从自己现有模板详情接口读取的 gatewayID，不是网关公网域名。
GATEWAY_ID = os.getenv("AGENTSPHERE_GATEWAY_ID", "")
CPU_COUNT = 2
MEMORY_MB = 8192
ARCH = "x86_64"
TEMPLATE_DESCRIPTION = "OpenClaw：脚本创建模板与构建快照"

# 不填 API Key。运行时 getpass 输入；也可显式设置 E2B_API_KEY 环境变量。
# 原脚本的 X-User-Project-ID 是内网环境参数；本环境的 API Key 查询接口已可直接
# 使用。没有确认对应值时不乱填；如服务要求，可通过 --project-id 传入自己的值。
PROJECT_ID = None


# ==================== 2. 构建配置 ====================
# 默认使用公网出站；如需私网，请按自己的 VPC/子网配置扩展。
NETWORK_MODE = "public"
START_CMD = "node /app/openclaw.mjs gateway"
READY_CMD = "curl -sf http://localhost:18789/healthz"
ENV_VARS = {"OPENCLAW_CONFIG_PATH": "/home/node/.openclaw/openclaw.json"}

# 两个端口不是同一用途：invoke 的 49983 是沙箱管理守护进程 envd 的入口；
# OpenClaw 业务健康检查使用 18789。浏览器访问也通过请求头选择 18789。
INVOKE_PORT = 49983
HEALTH_PORT = 18789
HEALTH_PATH = "/healthz"

# 没有可靠确认自己完整的 LTS 三个 ID，因此不复制原作者的值。
# 默认不发送日志配置；指定下方三个命令行参数后，才开启标准日志采集。
# 平台会拒绝 enableStdLogs=True 却缺少 ltsGroupId 等绑定参数的请求。
LTS_PROJECT_ID = None
LTS_GROUP_ID = None
LTS_STREAM_ID = None

ROOT = Path(__file__).resolve().parents[1]


def derive_name(image):
    """自动生成新名字：镜像名片段 + 时间 + 随机后缀，限制为 48 字符。

    原脚本由镜像名直接派生，重复运行可能撞同名模板；本版默认避免这个问题。
    --name 是自己命名的名称，不是平台生成的 templateID。
    """
    part = image.split("@")[0].rsplit("/", 1)[-1].lower()
    part = re.sub(r"[^a-z0-9-]", "-", part)
    part = re.sub(r"-+", "-", part).strip("-")
    if not part or not part[0].isalpha():
        part = "template-" + part
    return f"{part[:24].rstrip('-')}-{datetime.now():%m%d%H%M%S}-{uuid.uuid4().hex[:6]}"


def make_bodies(name, image, args):
    """拼装模板创建与快照构建请求体，不发送网络请求。"""
    template_body = {
        "name": name,
        "description": TEMPLATE_DESCRIPTION,
        "cpuCount": args.cpu,
        "memoryMB": args.memory,
        "gatewayID": args.gateway_id,
        "arch": ARCH,
    }
    # 不照搬 alias、buildType=cold-start 等内网/版本特定配置。
    # fromImage 就是调用者指定的远程地址；镜像由 AgentSphere 在云端拉取。
    build_body = {
        "fromImage": image,
        "networkConfiguration": {"networkMode": NETWORK_MODE},
        "invoke": {"protocol": "HTTP", "port": INVOKE_PORT},
        "startCmd": args.start_cmd,
        "readyCmd": args.ready_cmd,
        "envVars": ENV_VARS.copy(),
        "livenessProbe": {
            "probeHandler": {
                "httpGet": {"protocol": "HTTP", "port": HEALTH_PORT, "path": HEALTH_PATH},
            },
            "probeConfig": {
                "enabled": True,
                "initialDelaySeconds": 10,
                "timeoutSeconds": 5,
                "periodSeconds": 5,
                "failureThreshold": 12,
            },
        },
    }
    if args.lts_group_id:
        build_body["observability"] = {
            "logs": {
                "enableStdLogs": True,
                "ltsProjectId": args.lts_project_id,
                "ltsGroupId": args.lts_group_id,
                "ltsStreamId": args.lts_stream_id,
            },
        }
    return template_body, build_body


def request_json(client, method, path, body=None):
    """发送 REST 请求；保留正常 HTTPS 校验，不重试 POST，避免重复创建资源。"""
    response = client.request(method, path, json=body)
    if not 200 <= response.status_code < 300:
        # 不打印请求头，避免输出 API Key；错误响应只截取一段。
        message = response.text.replace(client.headers.get("X-API-Key", ""), "[REDACTED]")
        raise RuntimeError(f"{method} {path}: HTTP {response.status_code} {message[:1000]}")
    # 发起构建可能只返回空对象/空响应，不能从这里重新读取 buildID。
    if not response.content:
        return {}
    return response.json()


def create_template(client, body):
    """第一步：POST /v3/templates，返回平台生成的模板 ID、快照/构建 ID。"""
    print("  [1/3] 创建模板：POST /v3/templates", flush=True)
    data = request_json(client, "POST", "/v3/templates", body)
    if not isinstance(data, dict) or not data.get("templateID") or not data.get("buildID"):
        raise RuntimeError("创建响应中没有 templateID/buildID，请查看控制台确认资源")
    return data["templateID"], data["buildID"]


def start_build(client, tid, bid, body):
    """第二步：将已上传镜像地址和运行参数提交到模板构建接口。"""
    path = f"/v2/templates/{tid}/builds/{bid}"
    print(f"  [2/3] 发起构建：POST {path}", flush=True)
    request_json(client, "POST", path, body)


def wait_for_ready(client, tid, bid, args):
    """第三步：只轮询 GET，不重复 POST。ready 才表示快照可用于创建沙箱。"""
    path = f"/templates/{tid}/builds/{bid}/status"
    deadline = time.monotonic() + args.wait_timeout
    previous = None
    while time.monotonic() < deadline:
        data = request_json(client, "GET", path)
        state = str(data.get("status", "unknown")).lower()
        if state != previous:
            print(f"  [3/3] 构建状态：{state}", flush=True)
            previous = state
        if state == "ready":
            return
        if state == "error":
            # 华为文档中独立构建日志接口可能返回空；这里从状态中的 logEntries 取日志。
            reason = data.get("reason", {})
            if isinstance(reason, dict):
                reason = reason.get("message") or json.dumps(reason, ensure_ascii=False)
            for item in data.get("logEntries", [])[-10:]:
                print("    日志：", item.get("message", ""), flush=True)
            raise RuntimeError(f"构建失败：{reason or '请在控制台和 LTS 查看原因'}")
        time.sleep(min(args.poll_interval, max(0, deadline - time.monotonic())))
    raise TimeoutError("本地等待超时，云端任务可能仍在构建；请用记录中的 ID 到控制台查看")


def read_images(path):
    """只有批量模式需要额外文件：每行一个已上传镜像地址，支持 # 注释和空行。"""
    return [line.strip() for line in path.read_text(encoding="utf-8-sig").splitlines()
            if line.strip() and not line.lstrip().startswith("#")]


def choose_image(image):
    """命令行已指定就直接用；否则交互输入，不依赖本地 Docker。

    地址获取：SWR 控制台 → 我的镜像 → 对应仓库 → 镜像版本，复制镜像地址。
    如果复制的是下载命令，只取 docker pull 后面的地址，不包含 docker pull。
    输入值最后进入构建请求体的 fromImage，云端据此拉取镜像。
    """
    if image is not None:
        return image.strip()
    print("\n请选择已经上传到 SWR 的镜像（本脚本不下载或上传镜像）。")
    print("地址获取：SWR → 我的镜像 → 对应仓库 → 镜像版本；复制完整镜像地址。")
    print("只粘贴地址，不带 docker pull 或 https://。")
    if DEFAULT_IMAGE:
        print(f"回车使用：{DEFAULT_IMAGE}")
    else:
        print("未设置默认镜像，请填写自己的完整镜像地址。")
    try:
        return input("粘贴镜像地址（仅设置了默认值时可直接回车）：").strip() or DEFAULT_IMAGE
    except EOFError:
        raise SystemExit("没有收到输入；在终端交互运行，或用 --image 指定完整镜像地址。") from None


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--image", help="已上传的完整镜像地址；不传时提示输入，回车使用预填的 OpenClaw 镜像")
    source.add_argument("--input", type=Path, help="批量镜像列表文件")
    parser.add_argument("--name", help="新模板名称；默认自动生成，不复用现有模板名")
    parser.add_argument("--api-url", default=API_URL)
    parser.add_argument("--gateway-id", default=GATEWAY_ID)
    parser.add_argument("--project-id", default=PROJECT_ID, help="可选 X-User-Project-ID；不要填他人的项目 ID")
    parser.add_argument("--cpu", type=int, default=CPU_COUNT)
    parser.add_argument("--memory", type=int, default=MEMORY_MB, help="内存 MB")
    parser.add_argument("--start-cmd", default=START_CMD)
    parser.add_argument("--ready-cmd", default=READY_CMD)
    parser.add_argument("--lts-project-id", default=LTS_PROJECT_ID)
    parser.add_argument("--lts-group-id", default=LTS_GROUP_ID)
    parser.add_argument("--lts-stream-id", default=LTS_STREAM_ID)
    parser.add_argument("--no-wait", action="store_true", help="只提交构建，不等 Ready（只提交构建）")
    parser.add_argument("--wait-timeout", type=float, default=900, help="最多等待 Ready 的秒数，默认 900")
    parser.add_argument("--poll-interval", type=float, default=3, help="状态查询间隔秒数")
    parser.add_argument("--rate", type=float, default=0, help="批量模板流程下发次数/秒，0 不限；不是 HTTP QPS")
    parser.add_argument("--preview", action="store_true", help="只展示两个请求体，不问 API Key、不发任何网络请求")
    parser.add_argument("--output", type=Path, help="运行记录 JSONL，默认 results/template_build_时间.jsonl")
    args = parser.parse_args(argv)
    if not args.gateway_id:
        parser.error("请用 --gateway-id 或 AGENTSPHERE_GATEWAY_ID 设置自己的网关实例 ID")
    if args.input and args.name:
        parser.error("--name 只适用于单镜像模式")
    if args.rate < 0 or (args.rate and not args.input):
        parser.error("--rate 需要 >=0，且只能用于 --input 批量模式")
    if args.wait_timeout <= 0 or args.poll_interval <= 0:
        parser.error("等待时长与轮询间隔必须大于 0")
    if not args.api_url.startswith("https://"):
        parser.error("API 地址应以 https:// 开头")
    if not 1 <= args.cpu <= 16 or (args.cpu != 1 and args.cpu % 2):
        parser.error("CPU 需为 1 或 2～16 的偶数")
    if not 2048 <= args.memory <= 32768 or args.memory % 1024 or args.memory // 1024 not in {args.cpu, args.cpu * 2, args.cpu * 4}:
        parser.error("内存需为 2048～32768 MB、1024 的整数倍，CPU:GiB 配比为 1:1、1:2 或 1:4")
    if any([args.lts_project_id, args.lts_group_id, args.lts_stream_id]) and not all([args.lts_project_id, args.lts_group_id, args.lts_stream_id]):
        parser.error("指定 LTS 时，需同时提供项目 ID、日志组 ID 和日志流 ID")
    args.api_url = args.api_url.rstrip("/")
    return args


def main(argv=None):
    args = parse_args(argv)
    # 批量模式直接读文件；单镜像模式通过 --image 或交互提示选择。
    images = read_images(args.input) if args.input else [choose_image(args.image)]
    if not images:
        raise SystemExit("镜像列表为空")
    jobs = []
    for image in images:
        name = args.name or derive_name(image)
        if not re.fullmatch(r"[a-z](?:[a-z0-9-]{0,46}[a-z0-9])?", name):
            raise SystemExit("模板名需以小写字母开头、以小写字母/数字结尾，最多 48 字符")
        if "://" in image or "/" not in image or any(ch.isspace() for ch in image):
            raise SystemExit("镜像应为仓库地址/组织/镜像:标签，不带 https://，不能是本地镜像简称")
        jobs.append((name, image, make_bodies(name, image, args)))

    # 学习时可先 --preview；以下内容没有密钥，便于对照 HTTP 请求字段。
    for name, image, (template_body, build_body) in jobs:
        print(f"\nAPI：{args.api_url}\n模板名：{name}\n远程镜像：{image}")
        print("创建模板请求体：", json.dumps(template_body, ensure_ascii=False, indent=2))
        print("发起构建请求体：", json.dumps(build_body, ensure_ascii=False, indent=2))
    if args.preview:
        print("\n预览结束：没有创建模板或构建云资源。")
        return 0

    key = os.getenv("E2B_API_KEY") or getpass.getpass("输入自己的 AgentSphere API Key（输入不显示）: ").strip()
    if not key:
        raise SystemExit("API Key 不能为空")
    headers = {"X-API-Key": key, "Content-Type": "application/json"}
    if args.project_id:
        headers["X-User-Project-ID"] = args.project_id
    output = args.output or ROOT / "results" / f"template_build_{datetime.now():%Y%m%d_%H%M%S_%f}.jsonl"
    output.parent.mkdir(parents=True, exist_ok=True)
    failures = 0
    next_start = time.monotonic()
    # x 不覆盖旧结果。每个阶段都写记录，后续失败也保留已创建的 ID，便于手工检查。
    with output.open("x", encoding="utf-8") as stream, httpx.Client(base_url=args.api_url, headers=headers, timeout=120) as client:
        def save(record):
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
            stream.flush()

        for number, (name, image, (template_body, build_body)) in enumerate(jobs, 1):
            if args.rate:
                time.sleep(max(0, next_start - time.monotonic()))
                next_start = time.monotonic() + 1 / args.rate
            record = {"time": datetime.now().astimezone().isoformat(), "name": name, "image": image}
            print(f"\n处理 {number}/{len(jobs)}：{name}", flush=True)
            try:
                tid, bid = create_template(client, template_body)
                record.update(templateID=tid, buildID=bid, stage="created")
                save(record)
                print(f"  templateID={tid}\n  buildID={bid}", flush=True)
                start_build(client, tid, bid, build_body)
                record["stage"] = "submitted"
                save(record)
                if args.no_wait:
                    print("  构建已提交，尚未确认 Ready。", flush=True)
                else:
                    wait_for_ready(client, tid, bid, args)
                    record["stage"] = "ready"
                    save(record)
                    print("  Ready：此快照可用于后续创建沙箱。", flush=True)
            except (httpx.HTTPError, ValueError, RuntimeError, TimeoutError) as exc:
                failures += 1
                message = str(exc).replace(key, "[REDACTED]")
                record.update(stage="error", error=message)
                save(record)
                print("  失败：", message, flush=True)
                print("  已创建的资源不自动删除；用记录中的 ID 到控制台检查。", flush=True)
    print(f"\n运行记录：{output.resolve()}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
