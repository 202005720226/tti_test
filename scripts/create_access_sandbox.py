"""按华为 SDK 参考创建、连接和访问 AgentSphere 沙箱（当前预设为 OpenClaw）。

运行：python scripts/create_access_sandbox.py
先输入 API Key，查询云端模板列表，再按序号选择；--template 可直接指定。
只浏览模板：加 --list-templates，不创建实例、不运行 TTI。
预览：加 --preview，只显示配置，不问 API Key、不请求云端。
默认流程不需要填写应用端口；SDK 自动处理其管理服务连接。
仅网页访问换端口时：加 --app-port 49987；前提是应用已经使用这个端口。
连接已有实例：加 --sandbox-id 实例ID；连接不会新建沙箱。
TTI 测试：加 --tti --runs 3；每轮新建实例，测到 OpenClaw 健康接口可用后销毁。

学习对应关系：
  SDK 参考第 3 章：Sandbox.create / connect / get_info / is_running / kill
  SDK 参考第 4、5 章：sandbox.files.read / sandbox.commands.run
  OpenClaw 最佳实践阶段三：四条请求头，通过入站网关访问应用
  token、pair 是 OpenClaw 应用操作，不是 AgentSphere SDK 自带功能。

本脚本不制作镜像、不构建模板；必须先有 Ready 的模板快照。
"""

import argparse
import csv
import getpass
import json
import math
import os
import re
import shlex
import statistics
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from e2b import Sandbox


ROOT = Path(__file__).resolve().parents[1]
API_URL = "https://agentsandbox.cn-southwest-2.myhuaweicloud.com"
# 来自模板详情 → 网络配置 → 入站网关 → 公网域名，前面加 https://。
# 这是自己的网关；用 --sandbox-url 或 E2B_SANDBOX_URL 提供。
SANDBOX_URL = os.getenv("E2B_SANDBOX_URL", "")
TTI_FIELDS = [
    "round", "started_at", "template_id", "sandbox_id", "app_port", "health_path",
    "status", "create_ms", "tti_ms", "last_http_status", "error", "cleanup_error",
]


def latest_ready_template():
    """只读取本地构建记录，不访问云端，也不执行构建脚本。

    只推荐记录中 stage=ready 的模板，跳过仅创建成功或构建失败的记录。
    这不是实时查询：如果后来在控制台删除了模板，请指定其他有效模板 ID。
    """
    for path in sorted((ROOT / "results").glob("template_build_*.jsonl"), reverse=True):
        latest = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict) and record.get("templateID"):
                latest[(record["templateID"], record.get("buildID"))] = record
        for record in reversed(list(latest.values())):
            if record.get("stage") == "ready":
                return record, path
    return None, None


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--template", help="直接指定具有 Ready 快照的模板 ID；不传时查询云端列表并按序号选择")
    target.add_argument("--sandbox-id", help="连接已有沙箱实例，不是模板 ID")
    target.add_argument("--list-templates", action="store_true", help="只浏览当前账号/区域可见的云端模板，不创建实例")
    parser.add_argument("--api-url", default=os.getenv("E2B_API_URL") or API_URL)
    parser.add_argument("--sandbox-url", default=os.getenv("E2B_SANDBOX_URL") or SANDBOX_URL)
    parser.add_argument("--timeout", type=int, default=1800, help="普通模式新建沙箱的存活时长，默认 1800 秒；TTI 模式固定为每轮 180 秒")
    parser.add_argument("--user", default="node", help="远程命令/文件操作使用的 Linux 用户，当前镜像为 node")
    parser.add_argument("--cwd", default="/home/node", help="远程命令工作目录，当前镜像为 /home/node")
    parser.add_argument("--preview", action="store_true", help="只展示配置，不请求云端、不输入 API Key")
    web = parser.add_argument_group("OpenClaw 网页访问附加配置（创建沙箱不需要，当前值可直接使用）")
    web.add_argument("--app-port", dest="port", type=int, default=18789, help="网页访问/TTI 使用的应用端口，默认 18789；不传给 Sandbox.create")
    web.add_argument("--health-path", default="/healthz", help="网页检查/TTI 使用的应用接口路径")
    web.add_argument("--health-timeout", type=float, default=30, help="仅 health 操作等待 HTTP 200 的最长秒数")
    web.add_argument("--config-path", default="/home/node/.openclaw/openclaw.json", help="token、pair 操作使用的远程 OpenClaw 配置路径")
    tti = parser.add_argument_group("TTI 自动测试（与手动浏览器访问分开运行，结果保存 CSV）")
    tti.add_argument("--tti", action="store_true", help="测试创建请求开始到 OpenClaw HTTP 200 且 JSON ok=true 的耗时")
    tti.add_argument("--runs", type=int, help="TTI 串行轮数，默认 3，每轮新建并销毁一个实例")
    tti.add_argument("--tti-timeout", type=float, default=60, help="每轮从创建开始计的就绪截止时间，默认 60 秒，最大 120 秒")
    tti.add_argument("--poll-interval", type=float, default=0.2, help="TTI 未就绪时的轮询间隔秒数，默认 0.2")
    tti.add_argument("--output", type=Path, help="TTI 结果 CSV 路径，默认 results/tti_时间.csv；不覆盖旧文件")
    args = parser.parse_args(argv)
    if args.tti and (args.sandbox_id or args.list_templates):
        parser.error("TTI 必须创建新实例，不能与 --sandbox-id 或 --list-templates 同时使用")
    if not args.tti and (args.runs is not None or args.output is not None):
        parser.error("--runs、--output 仅用于 --tti 模式")
    args.runs = 3 if args.runs is None else args.runs
    if (args.runs < 1 or not math.isfinite(args.tti_timeout) or not 0 < args.tti_timeout <= 120
            or not math.isfinite(args.poll_interval) or args.poll_interval <= 0):
        parser.error("TTI 轮数至少 1；就绪截止时间须为 0～120 秒之间的有限正数；轮询间隔须为有限正数")
    for attr in ("api_url", "sandbox_url"):
        if attr == "sandbox_url" and args.list_templates and not args.sandbox_url:
            continue
        value = getattr(args, attr).rstrip("/")
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment):
            parser.error(f"--{attr.replace('_', '-')} 必须是 HTTPS 根地址，不带路径、查询参数或账号密码")
        setattr(args, attr, value)
    if not 1 <= args.timeout <= 86400 or not 1 <= args.port <= 65535 or args.health_timeout <= 0:
        parser.error("存活时长须为 1～86400 秒；端口须为 1～65535；健康检查等待时长须大于 0")
    if not args.health_path.startswith("/") or args.health_path.startswith("//"):
        parser.error("健康检查路径应以单个 / 开头，例如 /healthz")
    return args


def choose_template(args):
    """仅 --preview 使用本地记录，保证预览不需要认证、也不请求云端。"""
    if args.sandbox_id or args.template:
        return
    record, path = latest_ready_template()
    default = record["templateID"] if record else None
    if record:
        print(f"最近成功构建的模板：{record.get('name', '')}\n模板 ID：{default}\n记录来源：{path}")
    args.template = input("粘贴模板 ID（不是快照 ID/Sandbox ID）；直接回车使用上面的模板：").strip() or default
    if not args.template:
        raise ValueError("没有可用的模板 ID；先构建成功，或用 --template 指定有效模板")


def list_cloud_templates(args, key):
    """只读查询模板，接口与已安装 SDK 的 get_v2_templates 生成代码一致。

    SDK 参考的 Sandbox.list() 查询的是实例，不是模板；此处查询 GET /v2/templates。
    实际响应名称在 names 数组，构建状态在 buildStatus；不能误用 name/status。
    每页 100 条，通过响应头 X-Next-Token 和下页 nextToken 参数翻页。
    """
    templates = {}
    cursor = None
    seen_cursors = set()
    try:
        with httpx.Client(base_url=args.api_url, headers={"X-API-Key": key}, timeout=30) as client:
            while True:
                params = {"limit": 100}
                if cursor:
                    params["nextToken"] = cursor
                response = client.get("/v2/templates", params=params)
                if response.status_code != 200:
                    message = response.text.replace(key, "[REDACTED]")[:500]
                    raise RuntimeError(f"查询模板失败：HTTP {response.status_code} {message}")
                data = response.json()
                if not isinstance(data, list):
                    raise RuntimeError("模板列表响应不是预期的数组，请检查 API 地址与服务版本")
                for item in data:
                    if isinstance(item, dict) and item.get("templateID"):
                        templates[item["templateID"]] = item
                cursor = response.headers.get("X-Next-Token")
                if not cursor:
                    break
                if cursor in seen_cursors:
                    raise RuntimeError("模板分页游标重复，已停止查询，避免无限翻页")
                seen_cursors.add(cursor)
    except (httpx.HTTPError, ValueError) as exc:
        raise RuntimeError("查询模板失败：" + str(exc).replace(key, "[REDACTED]")[:500]) from None
    return list(templates.values())


def print_template_list(templates):
    print(f"\n云端模板列表（当前 API Key 可见，共 {len(templates)} 个）：")
    for number, item in enumerate(templates, 1):
        names = item.get("names") or []
        name = ", ".join(str(value) for value in names) if isinstance(names, list) else str(names)
        state = str(item.get("buildStatus") or "unknown").lower()
        print(f"[{number}] {name or '(未命名)'}")
        print(f"    模板 ID：{item['templateID']}")
        print(f"    构建状态：{state}；CPU：{item.get('cpuCount', '?')}；内存：{item.get('memoryMB', '?')} MB")
    if not templates:
        print("当前账号/区域没有返回模板，请确认 API Key 和区域，或先完成模板构建。")


def choose_cloud_template(args, key):
    """输入序号或列表中的模板 ID；不默认替用户选中某个模板。"""
    if args.sandbox_id or args.template:
        return True
    while True:
        print("正在查询 AgentSphere 云端模板……", flush=True)
        templates = list_cloud_templates(args, key)
        print_template_list(templates)
        if not templates:
            return False
        print("仅可选择构建状态为 ready 的模板；r=刷新列表，q=退出。")
        while True:
            choice = input("输入模板序号（例如 1），也可粘贴列表中的模板 ID：").strip()
            if choice.lower() == "q":
                print("已取消，没有创建沙箱。")
                return False
            if choice.lower() == "r":
                break
            selected = None
            if choice.isdigit() and 1 <= int(choice) <= len(templates):
                selected = templates[int(choice) - 1]
            else:
                selected = next((item for item in templates if item["templateID"] == choice), None)
            if selected is None:
                print("请填写列表中的序号或模板 ID，直接回车不会自动选择。")
                continue
            if str(selected.get("buildStatus") or "").lower() != "ready":
                print("这个模板的列表构建状态不是 ready，请选其他模板或输入 r 刷新。")
                continue
            args.template = selected["templateID"]
            print(f"已选择模板：{args.template}；网关实例 ID：{selected.get('gatewayID', '(未返回)')}")
            return True


def access_headers(sandbox, port):
    """SDK 返回的本次实例凭据；新建实例后 ID 和令牌都会变化。"""
    envd = getattr(sandbox, "_envd_access_token", None)
    traffic = getattr(sandbox, "traffic_access_token", None)
    if not envd or not traffic:
        raise RuntimeError("SDK 未返回完整访问令牌，请检查 SDK/AgentSphere Patch 安装和实例状态")
    return {
        "E2b-Sandbox-Id": sandbox.sandbox_id,
        "E2b-Sandbox-Port": str(port),
        "E2b-Traffic-Access-Token": traffic,
        "X-Access-Token": envd,
    }


def print_browser_access(args, headers):
    # 只给当前网关添加请求头；https 和 wss 分别覆盖网页和 WebSocket。
    parsed = urlsplit(args.sandbox_url)
    host_pattern = re.escape(parsed.netloc) + (r"(?::443)?" if parsed.port is None else "")
    pattern = rf"^(https|wss)://{host_pattern}(/|$)"
    print(f"\n浏览器访问地址：{args.sandbox_url}/")
    print("Modify Headers：下面四条都选 Request、Modify(set)、Active。")
    print("每条规则的 DOMAIN / URL PATTERN 都填写：\n" + pattern)
    for name, value in headers.items():
        print(f"\nHEADER NAME：{name}\nHEADER VALUE：{value}")
    print("\n请用这里输出的本次值更新四条规则，不要沿用旧 Sandbox ID/令牌。")


def check_http(args, headers):
    """这一步访问的是应用，不是 SDK 管理接口，也不测模型能否回答。"""
    deadline = time.monotonic() + args.health_timeout
    last = "尚未收到响应"
    with httpx.Client(follow_redirects=False) as client:
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                response = client.get(args.sandbox_url + args.health_path, headers=headers,
                                      timeout=min(5, remaining))
                last = f"HTTP {response.status_code}"
                if response.status_code == 200:
                    print(f"应用访问成功：端口 {args.port}，路径 {args.health_path}，HTTP 200")
                    return True
            except httpx.HTTPError as exc:
                last = type(exc).__name__
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    print(f"应用访问暂未通过：{last}；可检查应用日志、端口和健康路径，输入 health 重试。")
    return False


def run_remote(sandbox, args, command):
    """SDK 参考中的 commands.run；命令在云端沙箱执行，不是在本地 Mac。"""
    return sandbox.commands.run(
        command, user=args.user, cwd=args.cwd,
        envs={"HOME": args.cwd, "OPENCLAW_CONFIG_PATH": args.config_path}, timeout=45,
    )


def approve_browser(sandbox, args):
    request_id = input("粘贴浏览器最新的 requestId（就是 openclaw devices approve 后面的那串 ID，不是 Sandbox ID）：").strip()
    try:
        uuid.UUID(request_id)
    except ValueError:
        raise ValueError("请只复制 requestId 本身，不要复制整条命令") from None
    # 只批准用户明确粘贴的请求，不自动批准列表中其他设备。
    result = run_remote(sandbox, args, "node /app/openclaw.mjs devices approve " + shlex.quote(request_id))
    print(result.stdout)
    if result.stderr:
        print(result.stderr)
    if result.exit_code != 0:
        raise RuntimeError("批准命令未成功；刷新浏览器后核对最新 requestId")
    print("批准命令执行成功；回到浏览器等待连接或点击“立即检查”。")


def redact(value, secrets):
    text = str(value)
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text


def run_tti_round(number, args, key, sandbox_class):
    """一轮：SDK 创建 → 应用 HTTP 就绪 → finally 销毁。

    create_ms：Sandbox.create 调用到返回的客户端耗时。
    tti_ms：同一个起点到健康接口首次 HTTP 200 且 JSON ok=true 的客户端耗时。
    初始化 HTTP 客户端、销毁实例均不计时；创建、认证、网关网络和轮询等待计时。
    不额外调用 is_running/commands.run，避免把无关操作插进 TTI 测量路径。
    """
    row = dict.fromkeys(TTI_FIELDS, "")
    row.update(round=number, started_at=datetime.now().astimezone().isoformat(),
               template_id=args.template, app_port=args.port, health_path=args.health_path,
               status="failed")
    sandbox = None
    secrets = [key]
    with httpx.Client(follow_redirects=False) as client:
        start = time.perf_counter()
        deadline = start + args.tti_timeout
        try:
            # timeout 是实例存活时长；request_timeout 才是创建请求的网络超时。
            # TTI 每轮最多等 120 秒，实例存活 180 秒，便于失败时进行清理。
            sandbox = sandbox_class.create(
                template=args.template, timeout=180, api_key=key,
                api_url=args.api_url, sandbox_url=args.sandbox_url,
                request_timeout=args.tti_timeout,
            )
            row["create_ms"] = round((time.perf_counter() - start) * 1000, 2)
            row["sandbox_id"] = sandbox.sandbox_id
            secrets.extend([getattr(sandbox, "_envd_access_token", None), getattr(sandbox, "traffic_access_token", None)])
            headers = access_headers(sandbox, args.port)
            last_error = "创建完成后尚未收到健康响应"
            while time.perf_counter() < deadline:
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    break
                try:
                    response = client.get(args.sandbox_url + args.health_path, headers=headers,
                                          timeout=min(5, remaining))
                    row["last_http_status"] = response.status_code
                    received_at = time.perf_counter()
                    healthy = False
                    if response.status_code == 200:
                        data = response.json()
                        healthy = isinstance(data, dict) and data.get("ok") is True
                    if received_at <= deadline and healthy:
                        row["tti_ms"] = round((received_at - start) * 1000, 2)
                        row["status"] = "success"
                        break
                    last_error = f"HTTP {response.status_code}，未满足 HTTP 200 且 JSON ok=true"
                except (httpx.HTTPError, ValueError) as exc:
                    last_error = redact(exc, secrets)[:500]
                remaining = deadline - time.perf_counter()
                if remaining > 0:
                    time.sleep(min(args.poll_interval, remaining))
            if row["status"] != "success":
                row["error"] = f"超过 {args.tti_timeout:g} 秒截止时间；{last_error}"
        except KeyboardInterrupt:
            row.update(status="interrupted", error="用户中断，已进入本轮实例清理流程")
        except Exception as exc:
            row["error"] = redact(exc, secrets)[:500]
        finally:
            # 只删除本轮创建且取得 ID 的实例，不触碰其他沙箱；清理不计入 TTI。
            if sandbox is not None:
                try:
                    sandbox.kill(request_timeout=15)
                except Exception as exc:
                    row["cleanup_error"] = redact(exc, secrets)[:500]
    return row


def run_tti(args, key):
    """顺序测试，逐轮保存结果；失败不排除出成功率，清理失败则停止后续轮次。"""
    output = args.output or ROOT / "results" / f"tti_{datetime.now():%Y%m%d_%H%M%S_%f}.csv"
    output.parent.mkdir(parents=True, exist_ok=True)
    print(f"\nTTI：串行 {args.runs} 轮，每轮新建实例并销毁。")
    print(f"口径：创建请求开始 → 应用 {args.port}{args.health_path} 首次 HTTP 200 且 JSON ok=true。")
    print("含客户端网络和轮询耗时，不含模板构建、实例销毁、浏览器配对或模型首字延迟；不保证冷启动。")
    rows = []
    interrupted = False
    # x 模式避免覆盖旧结果；只保存 ID、耗时和脱敏错误，不保存任何访问令牌。
    with output.open("x", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=TTI_FIELDS)
        writer.writeheader()
        stream.flush()
        try:
            for number in range(1, args.runs + 1):
                row = run_tti_round(number, args, key, Sandbox)
                rows.append(row)
                writer.writerow(row)
                stream.flush()
                print(f"[{number}/{args.runs}] {row['status']} | 创建 {row['create_ms']} ms | TTI {row['tti_ms']} ms", flush=True)
                if row["error"]:
                    print("  原因：", row["error"], flush=True)
                if row["cleanup_error"]:
                    print("  清理失败，停止后续轮次；请在控制台检查 Sandbox ID：", row["sandbox_id"], flush=True)
                    print("  清理错误：", row["cleanup_error"], flush=True)
                interrupted = row["status"] == "interrupted"
                if interrupted or row["cleanup_error"]:
                    break
        except KeyboardInterrupt:
            interrupted = True
            print("\n已停止后续轮次，已完成的结果仍保存在 CSV。")
    print(f"\n结果文件：{output.resolve()}")
    values = [row["tti_ms"] for row in rows if row["status"] == "success"]
    print(f"已完成 {len(rows)}/{args.runs} 轮；成功 {len(values)}/{len(rows)} 轮" +
          (f"，成功率 {len(values) / len(rows):.1%}" if rows else ""))
    if values:
        print(f"TTI(ms)：平均 {statistics.mean(values):.2f}，P50 {statistics.median(values):.2f}，最小 {min(values):.2f}，最大 {max(values):.2f}")
        if len(values) >= 20:
            print(f"P95(ms，nearest-rank)：{sorted(values)[math.ceil(len(values) * 0.95) - 1]:.2f}")
        else:
            print("成功样本不足 20，先验证流程，不据此判断稳定的 P95。")
    if interrupted:
        return 130
    return 1 if any(row["status"] != "success" or row["cleanup_error"] for row in rows) else 0


def interact(sandbox, args, secrets):
    print("\nSDK 操作：ls=远程列文件；info=实例状态；exit=结束")
    print("可选网页操作：headers=显示浏览器地址和四条请求头；health=检查应用 HTTP 接口")
    print("OpenClaw 操作：token=读取应用 Gateway 令牌；pair=批准当前浏览器")
    print("exit/Ctrl+C：新建的沙箱会销毁；通过 --sandbox-id 连接的已有沙箱只断开，不销毁。")
    print("直接按回车只继续等待，不会销毁。新建实例到设定存活时长后仍会自动终止。")
    while True:
        action = input("\n输入操作：").strip().lower()
        if action == "exit":
            return
        try:
            if action == "health":
                check_http(args, access_headers(sandbox, args.port))
            elif action == "headers":
                print_browser_access(args, access_headers(sandbox, args.port))
            elif action == "info":
                print("是否运行：", sandbox.is_running(request_timeout=15))
                print(sandbox.get_info(request_timeout=15))
            elif action == "ls":
                result = run_remote(sandbox, args, "id && pwd && ls -la")
                print(redact(result.stdout, secrets))
                if result.stderr:
                    print(redact(result.stderr, secrets))
            elif action == "token":
                # 只读取并显示应用令牌，不把整个配置文件和其他密钥打印出来。
                config = json.loads(sandbox.files.read(args.config_path, user=args.user, request_timeout=15))
                token = config.get("gateway", {}).get("auth", {}).get("token")
                if token:
                    secrets.append(str(token))
                    print("OpenClaw Gateway 密钥（填网页 Gateway 密钥框，不是华为云 API Key）：\n" + str(token))
                else:
                    print("配置文件中未找到 gateway.auth.token；请检查此应用实际使用的认证配置。")
            elif action == "pair":
                approve_browser(sandbox, args)
            elif action:
                print("请输入菜单中的操作；pair 内再粘贴 requestId。")
        except Exception as exc:
            print("本次操作失败：", redact(exc, secrets))


def main(argv=None):
    args = parse_args(argv)
    key = None
    if args.preview:
        if args.list_templates:
            print(f"预览：将查询 {args.api_url}/v2/templates；本次未输入 API Key，也未请求云端。")
            return 0
        # 离线预览仍可从本地构建记录选择；真正运行时改为查询云端。
        choose_template(args)
    else:
        if not args.list_templates and not getattr(Sandbox.__init__, "_agentsphere_e2b_patched", False):
            raise RuntimeError("当前 Python 未加载 AgentSphere Patch；请使用项目 .venv 的 Python 并检查补丁安装")
        key = os.getenv("E2B_API_KEY") or getpass.getpass("请输入自己的 AgentSphere API Key（输入不显示）：").strip()
        if not key:
            raise ValueError("API Key 不能为空")
        if args.list_templates:
            print_template_list(list_cloud_templates(args, key))
            print("仅浏览模板，没有创建或连接沙箱。")
            return 0
        if not choose_cloud_template(args, key):
            return 0
    print(f"\n管理 API：{args.api_url}\n入站网关：{args.sandbox_url}")
    if args.tti:
        print(f"TTI 模板：{args.template}；轮数：{args.runs}；应用检查：{args.port}{args.health_path}")
    else:
        print(f"连接已有实例：{args.sandbox_id}" if args.sandbox_id else f"创建自模板：{args.template}；存活时长：{args.timeout} 秒")
    if args.preview:
        print("预览结束：未输入 API Key，未访问云端，未创建或连接沙箱。")
        return 0
    if args.tti:
        return run_tti(args, key)
    secrets = [key]
    sandbox = None
    failed = False
    try:
        options = dict(api_key=key, api_url=args.api_url, sandbox_url=args.sandbox_url, request_timeout=30)
        if args.sandbox_id:
            # 复用已有实例，不重新 Sandbox.create；不在退出时销毁该实例。
            sandbox = Sandbox.connect(args.sandbox_id, **options)
            print("Sandbox connected:", sandbox.sandbox_id)
        else:
            # SDK 参考第 3 章：template 是模板 ID，不是镜像地址或快照 ID。
            sandbox = Sandbox.create(template=args.template, timeout=args.timeout, **options)
            print("Sandbox created:", sandbox.sandbox_id)
        secrets.extend([getattr(sandbox, "_envd_access_token", None), getattr(sandbox, "traffic_access_token", None)])
        # SDK 参考第 3 章：检查管理服务是否可达，无需提供应用端口。
        # is_running 成功不表示 OpenClaw 网页或大模型已经可用。
        print("SDK is_running（管理服务可达）：", sandbox.is_running(request_timeout=15))
        interact(sandbox, args, secrets)
    except (KeyboardInterrupt, EOFError):
        print("\n结束当前操作。")
    except Exception as exc:
        failed = True
        print("运行失败：", redact(exc, secrets))
    finally:
        if sandbox is not None and not args.sandbox_id:
            try:
                sandbox.kill(request_timeout=15)
                print("本脚本新建的沙箱已请求销毁；模板及模板快照仍可复用。")
            except Exception as exc:
                failed = True
                print("销毁请求失败，请在控制台检查实例：", sandbox.sandbox_id)
                print(redact(exc, secrets))
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, RuntimeError, OSError) as exc:
        sys.exit(str(exc))
    except (KeyboardInterrupt, EOFError):
        sys.exit("输入已结束，没有继续创建沙箱。")
