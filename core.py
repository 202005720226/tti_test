"""AgentSphere 本地平台的业务逻辑。

管理面模板 API 参照华为《产品介绍》第 9 章；实例、命令、文件操作
使用已安装的 E2B SDK + AgentSphere Patch。密钥只保留在进程内存中。
"""
from __future__ import annotations

import sys
import os
import contextlib
import hashlib
import traceback
import asyncio
import csv
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import html
import io
import importlib.metadata
import json
import math
import re
import statistics
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from e2b import Sandbox

ROOT = Path(__file__).resolve().parent
RESULTS = ROOT / "results"
DEFAULTS = {
    "api_url": "https://agentsandbox.cn-southwest-2.myhuaweicloud.com",
    "sandbox_url": "",
    "gateway_id": "",
    "image": "",
    "arch": "x86_64",
    "cpu": 2, "memory": 8192, "app_port": 18789, "health_path": "/healthz",
    "start_cmd": "node /app/openclaw.mjs gateway",
    "ready_cmd": "curl -sf http://localhost:18789/healthz",
    "env_vars": {"OPENCLAW_CONFIG_PATH": "/home/node/.openclaw/openclaw.json"},
    "user": "node", "cwd": "/home/node", "config_path": "/home/node/.openclaw/openclaw.json",
}
from configuration import load_defaults
DEFAULTS = load_defaults(DEFAULTS, ROOT)

CSV_FIELDS = ["exceptions", "experiment", "instance_ref", "timeline", "request_identity", "failure_stage", "exception_type", "exception_traceback", "command_attempts", "round", "started_at", "template_id", "build_id", "sandbox_id", "actual_build_id",
              "status", "create_ms", "tti_ms", "sandbox_tti_ms", "openclaw_ready_ms", "openclaw_interactive_ms", "sandbox_status", "openclaw_ready_status", "interactive_status", "last_http_status", "health_attempts", "health_failure_counts", "health_stop_reason", "error", "cleanup_error"]


WAVE_FIELDS = "wave_id wave_position wave_start_at create_start_at create_end_at create_to_command_ms first_command_status first_command_error first_command_duration_ms recovery_attempts recovery_success recovery_time_ms recovery_details diagnostic_health_status".split()
CSV_FIELDS += "envd_ms app_ready_ms tti_total_ms envd_enabled create_returned_monotonic health_ready_monotonic".split()
CSV_FIELDS += WAVE_FIELDS
CSV_FIELDS += "round_id sandbox_index execution_engine connection_strategy scheduled_at create_request_started_at create_response_at command_ready_at application_ready_at cleanup_started_at cleanup_finished_at batch_metrics resource_state create_started_monotonic measurement_finished_monotonic cleanup_started_monotonic cleanup_finished_monotonic overall_p99_ms p99_algorithm p99_valid_samples".split()
CSV_FIELDS += "create_success first_command_success target_build_valid cleanup_success overall_success experiment_metadata diagnostic_wait_ms barrier_release_at command_start_at error_diagnostics".split()
_ACTIVE_LOCK = threading.Lock()
_ACTIVE_JOBS = set()


def experiment_metadata(job, config):
    names = ("envd_enabled", "rounds", "batch_interval_seconds", "execution_engine", "connection_strategy", "diagnostic", "mode", "runs", "concurrency", "wave_count", "ready_timeout", "diagnostic_delay", "recovery_enabled", "template_id", "build_id", "health_request_timeout", "health_max_attempts", "poll_interval", "app_port", "health_path")
    defaults = dict(diagnostic="none", mode="serial", concurrency=1, wave_count=0, diagnostic_delay=1, recovery_enabled=True)
    configured = {n: config.get(n, defaults.get(n)) for n in names}
    digest = hashlib.sha256()
    for path in sorted([*ROOT.glob("*.py"), *ROOT.glob("static/*")]):
        if path.is_file(): digest.update(path.relative_to(ROOT).as_posix().encode()); digest.update(path.read_bytes())
    versions = {}
    for name in ("e2b", "agentsphere-e2b-patch", "connectrpc", "httpx", "pyqwest"):
        try: versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError: versions[name] = "unavailable"
    with _ACTIVE_LOCK: active = len(_ACTIVE_JOBS)
    return dict(job_id=job.id, configured=configured,
                runtime=dict(python=sys.version.split()[0], versions=versions, source_sha256=digest.hexdigest(),
                             started_at=now(), finished_at=None, active_jobs_at_start=active,
                             proxy_environment_enabled=any(os.environ.get(n) for n in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")),
                             sdk_explicit_proxy_enabled=False),
                recovery_policy=dict(enabled=configured["diagnostic"] == "wave_burst" and configured["recovery_enabled"], offsets_ms=[200,1000], attempt_timeout_ms=2000, total_budget_ms=6000))


def error_diagnostics(exc, stage):
    # This SDK discards original HTTP metadata. Do not infer HTTP status from RPC code.
    from connectrpc.errors import ConnectError
    result = dict(stage=stage, http_status="unavailable", rpc_code="unavailable", request_id="unavailable", response_metadata="unavailable")
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, ConnectError): result["rpc_code"] = exc.code.value
        exc = exc.__cause__ or exc.__context__
    return json.dumps(result)


def finalize_facts(row):
    row.update(create_success=None if row.get("resource_state")=="UNKNOWN_RESOURCE_STATE" else bool(row.get("sandbox_id")),
               first_command_success=None if not row.get("envd_enabled",True) or row.get("sandbox_status")=="disabled" else row.get("sandbox_status") == "success",
               cleanup_success=(not bool(row.get("cleanup_error"))) if row.get("sandbox_id") else None)
    row["overall_success"] = row.get("status") == "success" and row.get("target_build_valid") is True and row["cleanup_success"] is True
    return row



def recover_command(job, sdk, row, failed_at):
    details = []
    row.update(recovery_attempts=0, recovery_success=False)
    deadline = failed_at + 6
    for offset in (.2, 1.0):
        if job.cancel.wait(max(0, failed_at + offset - time.perf_counter())):
            break
        if job.cancel.is_set() or time.perf_counter() >= deadline:
            break
        marker = "RECOVERY_" + uuid.uuid4().hex
        started = time.perf_counter()
        item = dict(at=datetime.now().astimezone().isoformat(timespec="microseconds"),
                    since_failure_ms=round((started-failed_at)*1000, 3), sandbox_id=sdk.sandbox_id)
        try:
            result = sdk.commands.run("printf '" + marker + "'", timeout=min(2, deadline-started),
                                      user="node", cwd="/home/node", envs={"HOME": "/home/node"})
            if result.exit_code != 0 or result.stdout != marker:
                raise RuntimeError("恢复命令退出码或 marker 不匹配")
            completed = time.perf_counter()
            if completed > min(deadline, started + 2):
                raise TimeoutError("恢复结果超过诊断截止时间")
            item["status"] = "success"
            row.update(recovery_success=True, recovery_time_ms=round((time.perf_counter()-failed_at)*1000, 3))
        except Exception as exc:
            item.update(status="failed", error=job.session.clean(str(exc)), exception_type=type(exc).__name__)
        item["duration_ms"] = round((time.perf_counter()-started)*1000, 3)
        details.append(item)
        if row["recovery_success"]:
            break
    row.update(recovery_attempts=len(details), recovery_details=json.dumps(job.session.clean(details), ensure_ascii=False))


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def identifier(value):
    value = str(value or "")
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise ValueError("请提供有效的 UUID（模板、快照、沙箱 ID），不要填写名称") from None


def positive(value, name, low=1, high=65535):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必须是数字") from None
    if not math.isfinite(number) or number < low or (high is not None and number > high):
        bounds = f"不小于 {low}" if high is None else f"在 {low}～{high} 之间"
        raise ValueError(f"{name} 须{bounds}")
    return number


def integer(value, name, low=1, high=65535):
    if high is None:
        if isinstance(value, bool):
            raise ValueError(f"{name} 必须是整数")
        if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
            value = int(value)
        if isinstance(value, int):
            if value < low:
                raise ValueError(f"{name} 须不小于 {low}")
            return value
    number = positive(value, name, low, high)
    if int(number) != number:
        raise ValueError(f"{name} 必须是整数")
    return int(number)


def root_url(value):
    value = str(value).strip().rstrip("/")
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.path or parsed.query or parsed.fragment):
        raise ValueError("云端地址必须是 HTTPS 根地址，不带路径或账号密码")
    return value


@dataclass
class Settings:
    api_key: str = field(repr=False)
    api_url: str = DEFAULTS["api_url"]
    sandbox_url: str = DEFAULTS["sandbox_url"]
    gateway_id: str = DEFAULTS["gateway_id"]

    @classmethod
    def from_body(cls, body):
        key = str(body.get("api_key", "")).strip()
        if not key:
            raise ValueError("请输入 AgentSphere API Key")
        return cls(key, root_url(body.get("api_url", DEFAULTS["api_url"])),
                   root_url(body.get("sandbox_url", DEFAULTS["sandbox_url"])),
                   identifier(body.get("gateway_id", DEFAULTS["gateway_id"])))

    def sdk_options(self):
        return dict(api_key=self.api_key, api_url=self.api_url, sandbox_url=self.sandbox_url, request_timeout=30)


class Session:
    def __init__(self):
        self.id = uuid.uuid4().hex
        self.csrf = uuid.uuid4().hex
        self.settings = None
        self.secrets = set()
        self.jobs = {}
        self.sandboxes = {}
        self.lock = threading.RLock()

    def remember(self, *values):
        with self.lock:
            self.secrets.update(str(v) for v in values if v)

    def clean(self, value):
        """日志、结果和错误中的已知凭据脱敏；访问令牌只在明确的访问接口中返回。"""
        if isinstance(value, dict):
            return {k: ("[REDACTED]" if re.search(r"token|password|api.?key|secret|authorization", k, re.I)
                        else self.clean(v)) for k, v in value.items()}
        if isinstance(value, list):
            return [self.clean(v) for v in value]
        if isinstance(value, str):
            with self.lock:
                secrets = sorted(self.secrets, key=len, reverse=True)
            for secret in secrets:
                value = value.replace(secret, "[REDACTED]")
        return value

    def public(self):
        cfg = self.settings
        key = cfg.api_key if cfg else ""
        return {"connected": cfg is not None,
                "key_mask": (key[:4] + "••••••••" + key[-4:]) if len(key) > 8 else "••••••••",
                "api_url": cfg.api_url if cfg else DEFAULTS["api_url"],
                "sandbox_url": cfg.sandbox_url if cfg else DEFAULTS["sandbox_url"],
                "gateway_id": cfg.gateway_id if cfg else DEFAULTS["gateway_id"]}


class Cloud:
    def __init__(self, settings, session):
        self.settings, self.session = settings, session

    def request(self, method, path, body=None, params=None):
        with httpx.Client(base_url=self.settings.api_url, headers={"X-API-Key": self.settings.api_key}, timeout=30) as client:
            response = client.request(method, path, json=body, params=params)
        if not 200 <= response.status_code < 300:
            message = self.session.clean(response.text)[:2000]
            raise RuntimeError(f"{method} {path} → HTTP {response.status_code}：{message}")
        return (response.json() if response.content else {}), response.headers

    def _list_paginated(self, path, id_field, list_name):
        output, cursor, seen = {}, None, set()
        while True:
            params = {"limit": 100}
            if cursor:
                params["nextToken"] = cursor
            data, headers = self.request("GET", path, params=params)
            if not isinstance(data, list):
                raise RuntimeError(f"{list_name}列表格式异常：预期数组")
            for item in data:
                if isinstance(item, dict) and item.get(id_field):
                    output[item[id_field]] = item
            cursor = headers.get("X-Next-Token")
            if not cursor:
                return list(output.values())
            if cursor in seen:
                raise RuntimeError("分页游标重复，已停止查询")
            seen.add(cursor)

    def templates(self):
        return self._list_paginated("/v2/templates", "templateID", "模板")

    def sandboxes(self):
        return self._list_paginated("/v2/sandboxes", "sandboxID", "云端实例")

    def template(self, tid):
        return self.request("GET", f"/templates/{identifier(tid)}")[0]

    def status(self, tid, bid):
        return self.request("GET", f"/templates/{identifier(tid)}/builds/{identifier(bid)}/status")[0]

    def chosen_build(self, tid, bid):
        """当前兼容文档只支持 templateID 创建，不伪造历史 buildID 直传参数。

        只允许选当前默认 Ready 快照，并在创建后用 Get Sandbox 的 buildID 再校验。
        历史快照仍可以查看日志；页面明确显示其只读状态。
        """
        tid, bid = identifier(tid), identifier(bid)
        item = next((row for row in self.templates() if row.get("templateID") == tid), None)
        if not item:
            raise ValueError("当前账号/区域找不到该模板，请重新查询")
        if item.get("buildID") != bid or str(item.get("buildStatus", "")).lower() != "ready":
            raise ValueError("请选择当前默认且状态为 ready 的快照；当前兼容 SDK 未提供历史快照创建参数")
        if item.get("gatewayID") and item["gatewayID"] != self.settings.gateway_id:
            raise ValueError("所选模板绑定了其他网关。请在连接配置中同步修改网关实例 ID 和公网域名后重试")
        return item


def template_summary(item):
    return {"id": item["templateID"], "name": ", ".join(item.get("names") or []) or "未命名模板",
            "build_id": item.get("buildID"), "status": item.get("buildStatus", "unknown"),
            "cpu": item.get("cpuCount"), "memory": item.get("memoryMB"),
            "gateway_id": item.get("gatewayID"), "created_at": item.get("createdAt"),
            "description": item.get("description") or ""}


class Cancelled(Exception):
    pass


class Job:
    def __init__(self, session, kind, config):
        self.id, self.session, self.kind = uuid.uuid4().hex, session, kind
        self.config = session.clean(config)
        self.status, self.started_at, self.finished_at = "queued", now(), None
        self.logs, self.rows, self.result = [], [], {}
        self.completed, self.total = 0, int(config.get("runs", 1))
        self.error = ""
        self.cancel = threading.Event()
        self.lock = threading.RLock()

    def log(self, message):
        with self.lock:
            self.logs.append({"time": now(), "message": self.session.clean(str(message))})
            self.logs = self.logs[-600:]

    def check_cancel(self):
        if self.cancel.is_set():
            raise Cancelled()

    def public(self):
        with self.lock:
            return self.session.clean({"id": self.id, "kind": self.kind, "status": self.status,
                "started_at": self.started_at, "finished_at": self.finished_at, "config": self.config,
                "logs": list(self.logs), "rows": list(self.rows), "result": dict(self.result),
                "completed": self.completed, "total": self.total, "error": self.error,
                "stats": dict(statistics_for(self.rows), experiment=self.config.get("diagnostic", "none"))})


HEALTH_TIMEOUT_REASONS = {"deadline_exceeded", "connect_timeout", "read_timeout", "request_timeout"}


def statistics_for(rows):
    values=[]
    missing_samples=0
    for row in rows:
        if row.get("openclaw_ready_status") != "success" or ("target_build_valid" in row and row.get("target_build_valid") not in (True,"True")):continue
        try:
            value=float(row.get("tti_total_ms"))
            if not math.isfinite(value) or value<0:raise ValueError("invalid sample")
            values.append(value)
        except (TypeError,ValueError):missing_samples+=1

    envd_enabled=any(r.get("envd_enabled",True) and r.get("sandbox_status")!="disabled" for r in rows)
    rate = lambda count: round(count / len(rows) * 100, 2) if rows else None
    return {"missing_valid_samples": missing_samples, "first_command_success_rate": rate(sum(r.get("sandbox_status") == "success" for r in rows)) if envd_enabled else None, "envd_success_rate": rate(sum(r.get("sandbox_status")=="success" for r in rows)) if envd_enabled else None,
            "openclaw_ready_success_rate": rate(sum(r.get("openclaw_ready_status") == "success" for r in rows)),
            "round_success_rate": rate(sum(r.get("status") == "success" and not r.get("cleanup_error") for r in rows)),
            "metric": "OpenClaw end-to-end TTI", "create_success_rate": round(sum(r.get("create_ms") not in (None, "") for r in rows) / len(rows) * 100, 2) if rows else None, "attempted": len(rows), "success": len(values),
            "success_rate": round(len(values) / len(rows) * 100, 2) if rows else None,
            "mean": round(statistics.mean(values), 2) if values else None,
            "p50": sorted(values)[math.ceil(len(values) * .50) - 1] if values else None,
            "min": min(values) if values else None, "max": max(values) if values else None,
            "p99": sorted(values)[math.ceil(len(values) * .99) - 1] if values else None,
            "p99_limited_samples": len(values) < 100,
            "failed_count": sum(r.get("status") == "failed" for r in rows),
            "timeout_count": sum("Timeout" in str(r.get("exception_type", "")) or r.get("health_stop_reason") in HEALTH_TIMEOUT_REASONS for r in rows),
            "p95": sorted(values)[math.ceil(len(values) * .95) - 1] if len(values) >= 20 else None,
            "cleanup_failures": sum(bool(r.get("cleanup_error")) for r in rows)}


def build_config(body, settings):
    image = str(body.get("image", "")).strip()
    if not image or "://" in image or "/" not in image or any(c.isspace() for c in image):
        raise ValueError("镜像地址应为 SWR域名/组织/镜像:版本，不带 docker pull 或 https://")
    name = str(body.get("name", "")).strip()
    if not name:
        base = re.sub(r"[^a-z0-9-]", "-", image.rsplit("/", 1)[-1].lower()).strip("-")[:22]
        if not base or not base[0].isalpha():
            base = "template"
        name = f"{base}-{datetime.now():%m%d%H%M%S}-{uuid.uuid4().hex[:5]}"
    if not re.fullmatch(r"[a-z](?:[a-z0-9-]{0,46}[a-z0-9])?", name):
        raise ValueError("模板名须为 1～48 位小写字母、数字、中划线，以字母开头，以字母或数字结尾")
    arch = body.get("arch", DEFAULTS["arch"])
    if arch not in ("x86_64", "arm64"):
        raise ValueError("CPU 架构须为 x86_64 或 arm64")
    cpu = integer(body.get("cpu", 2), "CPU", 1, 16)
    memory = integer(body.get("memory", 8192), "内存 MB", 2048, 32768)
    if (cpu != 1 and cpu % 2) or memory % 1024 or memory // 1024 not in (cpu, cpu*2, cpu*4):
        raise ValueError("CPU 为 1 或偶数；内存须是 1024 的倍数，CPU:GiB 配比为 1:1、1:2 或 1:4")
    port = integer(body.get("app_port", 18789), "应用端口")
    health_path = str(body.get("health_path", "/healthz"))
    if not health_path.startswith("/") or health_path.startswith("//"):
        raise ValueError("健康路径须以单个 / 开头")
    env = body.get("env_vars", DEFAULTS["env_vars"])
    if isinstance(env, str):
        env = json.loads(env)
    if not isinstance(env, dict) or len(env) > 50 or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        raise ValueError("环境变量须为字符串键值组成的 JSON 对象，最多 50 项")
    return {"image": image, "name": name, "arch": arch, "cpu": cpu, "memory": memory,
            "gateway_id": identifier(body.get("gateway_id") or settings.gateway_id),
            "start_cmd": str(body.get("start_cmd", DEFAULTS["start_cmd"])),
            "ready_cmd": str(body.get("ready_cmd", DEFAULTS["ready_cmd"])),
            "env_vars": env, "app_port": port, "health_path": health_path,
            "enable_probe": bool(body.get("enable_probe", True)),
            "build_now": bool(body.get("build_now", True))}


def build_bodies(config):
    metadata = {"name": config["name"], "description": "OpenClaw：本地测试平台创建",
                "cpuCount": config["cpu"], "memoryMB": config["memory"],
                "gatewayID": config["gateway_id"], "arch": config["arch"]}
    body = {"fromImage": config["image"], "networkConfiguration": {"networkMode": "public"},
            "invoke": {"protocol": "HTTP", "port": 49983}, "envVars": config["env_vars"]}
    if config["start_cmd"].strip():
        body["startCmd"] = config["start_cmd"]
    if config["ready_cmd"].strip():
        body["readyCmd"] = config["ready_cmd"]
    if config["enable_probe"]:
        body["livenessProbe"] = {
            "probeHandler": {"httpGet": {"protocol": "HTTP", "port": config["app_port"], "path": config["health_path"]}},
            "probeConfig": {"enabled": True, "initialDelaySeconds": 10, "timeoutSeconds": 5,
                            "periodSeconds": 5, "failureThreshold": 12}}
    # 不发送缺少 LTS 三个 ID 的日志开关，避免之前的构建请求 400。
    return metadata, body


def work_build(job, cloud, config, target=None):
    metadata, body = build_bodies(config)
    job.check_cancel()
    if target:
        tid, bid = target
        state = cloud.status(tid, bid).get("status")
        if state not in ("waiting", "error"):
            raise ValueError("仅能对 waiting/error 快照发起构建；ready 快照可直接用于创建沙箱")
    else:
        if any(config["name"] in (r.get("names") or []) for r in cloud.templates()):
            raise ValueError("模板名称已存在，请改名或在列表中使用已有模板")
        job.log(f"POST /v3/templates：以 {metadata['arch']} 创建模板并分配构建 ID")
        data, _ = cloud.request("POST", "/v3/templates", metadata)
        tid, bid = identifier(data.get("templateID")), identifier(data.get("buildID"))
    job.result.update(template_id=tid, build_id=bid, name=config["name"], image=config["image"])
    job.log(f"模板 ID：{tid}；快照/构建 ID：{bid}")
    if not config["build_now"]:
        job.log("模板已创建；尚未提交构建，可查询快照后选择该 waiting 项发起构建")
        return
    job.check_cancel()
    cloud.request("POST", f"/v2/templates/{tid}/builds/{bid}", body)
    job.log("构建已提交，正在轮询状态；构建耗时不计入 TTI")
    deadline, previous = time.monotonic() + 900, None
    seen = set()
    while time.monotonic() < deadline:
        job.check_cancel()
        data = cloud.status(tid, bid)
        state = data.get("status", "unknown")
        if state != previous:
            job.log(f"构建状态：{state}")
            previous = state
        for entry in data.get("logEntries", [])[-80:]:
            text = entry.get("message", "")
            if text and text not in seen:
                seen.add(text)
                job.log(text)
        if state == "ready":
            job.result["status"] = "ready"
            job.log("快照 Ready，可以创建沙箱或开始 TTI 测试")
            return
        if state == "error":
            raise RuntimeError("构建失败：" + str(data.get("reason") or "查看构建日志"))
        job.cancel.wait(3)
    raise TimeoutError("本地等待 900 秒超时；云端构建可能仍在继续，请查询快照状态")


def remember_sandbox(session, sdk, tid, bid, cfg, owned=True):
    session.remember(getattr(sdk, "_envd_access_token", None), getattr(sdk, "traffic_access_token", None))
    row = {"id": sdk.sandbox_id, "template_id": tid, "build_id": bid, "created_at": now(),
           "state": "running", "owned": owned, "sdk": sdk, "settings": cfg,
           "lock": threading.Lock()}
    with session.lock:
        session.sandboxes[sdk.sandbox_id] = row
    return row


def sandbox_public(row):
    return {k: row.get(k) for k in ("id", "template_id", "build_id", "created_at", "state", "owned", "warning", "end_at")}


class BuildMismatch(RuntimeError):
    """只有明确返回其他 buildID，才认为选错快照；网络故障不等于快照不匹配。"""
    pass


def verify_build(cloud, sid, bid):
    data = cloud.request("GET", f"/sandboxes/{identifier(sid)}")[0]
    actual = data.get("buildID")
    if not actual:
        raise RuntimeError("实例详情暂未返回 buildID，无法确认快照，请稍后查询实例状态")
    if actual != bid:
        raise BuildMismatch(f"实例快照校验失败：选择 {bid}，实际 {actual}；未将其当作成功")
    return actual


def check_envd(job, sdk, attempts=3):
    """只探测已经创建的实例；绝不为重试探测再次调用 Sandbox.create。"""
    last = "管理服务尚未可达"
    for attempt in range(1, attempts + 1):
        try:
            if sdk.is_running(request_timeout=10):
                return True, ""
            last = "SDK is_running 返回 False"
            transient = True
        except Exception as exc:
            last = job.session.clean(str(exc))
            transient = any(word in last.lower() for word in ("500", "502", "503", "504", "upstream", "timeout", "timed out", "connection"))
        job.log(f"管理服务检查 {attempt}/{attempts} 未通过：{last}")
        if not transient or attempt == attempts:
            break
        job.cancel.wait(1)
    return False, last


def work_sandbox(job, cloud, config):
    tid, bid = config.get("template_id"), config.get("build_id")
    job.check_cancel()
    if config.get("sandbox_id"):
        sid = identifier(config["sandbox_id"])
        job.result["phase"] = "connecting"
        job.log(f"连接已有实例 {sid}；不会新建沙箱")
        sdk = Sandbox.connect(sid, **cloud.settings.sdk_options())
        data = cloud.request("GET", f"/sandboxes/{sid}")[0]
        row = remember_sandbox(job.session, sdk, data.get("templateID"), data.get("buildID"), cloud.settings, False)
        row["end_at"] = data.get("endAt")
    else:
        cloud.chosen_build(tid, bid)
        job.result["phase"] = "creating"
        job.log("模板与快照预检通过；开始调用 Sandbox.create（只提交一次）")
        try:
            sdk = Sandbox.create(template=tid, timeout=config["timeout"], **cloud.settings.sdk_options())
        except Exception as exc:
            job.result["phase"] = "create_request_failed"
            raise RuntimeError("创建请求未返回可用实例 ID；请先查询云端实例，避免重复创建。原始错误：" + str(exc)) from exc
        row = remember_sandbox(job.session, sdk, tid, bid, cloud.settings)
        job.result.update(sandbox_id=sdk.sandbox_id, template_id=tid, build_id=bid, phase="verifying_snapshot")
        job.log(f"创建接口已返回实例 ID：{sdk.sandbox_id}；接下来核对快照和管理服务")
        try:
            verify_build(cloud, sdk.sandbox_id, bid)
        except BuildMismatch:
            try:
                sdk.kill(request_timeout=15)
                row["state"] = "deleted"
            except Exception as exc:
                job.log("校验失败后的清理也失败，请手工检查实例：" + str(exc))
            raise
        except Exception as exc:
            warning = "实例已创建，快照核对暂未完成：" + job.session.clean(str(exc))
            row.update(state="pending", warning=warning)
            job.result.update(phase="verification_pending", warning=warning)
            job.log(warning)
            job.log("已有实例已保留，可在沙箱管理中查询状态；没有重新创建，也没有因网络异常销毁它")
            return
    job.result.update(sandbox_id=sdk.sandbox_id, template_id=row["template_id"], build_id=row["build_id"])
    job.result["phase"] = "checking_envd"
    reachable, error = check_envd(job, sdk)
    if reachable:
        job.result["phase"] = "ready"
        job.log("SDK 管理服务检查通过；应用健康可在实例操作台单独检查")
        job.log("退出网页不会自动销毁实例，请使用“销毁”按钮或等待超时")
    else:
        warning = "实例已创建/连接，管理服务检查暂未通过：" + error
        row.update(state="pending", warning=warning)
        job.result.update(phase="envd_pending", warning=warning)
        job.log(warning)
        job.log("实例 ID 已保留；请稍后查询状态，不需要重新创建")


def headers_for(sdk, port):
    if not sdk.traffic_access_token or not sdk._envd_access_token:
        raise RuntimeError("SDK 没有返回完整访问令牌")
    return {"E2b-Sandbox-Id": sdk.sandbox_id, "E2b-Sandbox-Port": str(port),
            "E2b-Traffic-Access-Token": sdk.traffic_access_token, "X-Access-Token": sdk._envd_access_token}


from batch_common import ApplicationHTTP


def health_get(url, headers, timeout):
    """Phase limits plus a cancellable wall-clock budget; no detached request threads."""
    async def request():
        async with httpx.AsyncClient(follow_redirects=False, timeout=httpx.Timeout(timeout)) as client:
            return await client.get(url, headers=headers)
    async def bounded():
        return await asyncio.wait_for(request(), timeout=timeout)
    return asyncio.run(bounded())


def health_failure(exc):
    if isinstance(exc, httpx.ConnectTimeout): return "connect_timeout"
    if isinstance(exc, httpx.ReadTimeout): return "read_timeout"
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)): return "request_timeout"
    if isinstance(exc, httpx.HTTPError): return "network_error"
    return "invalid_json"


def trace_event(row, phase, edge):
    events = json.loads(row.get("timeline") or "[]")
    events.append(dict(phase=phase, edge=edge,
                       at=datetime.now().astimezone().isoformat(timespec="microseconds"),
                       monotonic=time.perf_counter()))
    row["timeline"] = json.dumps(events)


def trace_failure(job, row, phase, exc):
    row["error_diagnostics"] = error_diagnostics(exc, phase)
    errors = json.loads(row.get("exceptions") or "[]")
    errors.append(dict(stage=phase, type=type(exc).__module__ + "." + type(exc).__name__, traceback=job.session.clean(traceback.format_exc())))
    row["exceptions"] = json.dumps(errors)
    row.update(failure_stage=phase, exception_type=type(exc).__module__ + "." + type(exc).__name__,
               exception_traceback=job.session.clean(traceback.format_exc()))


def request_identity(job, sdk, cloud, config):
    # Per-job salted references permit comparison without exporting credentials.
    def ref(value):
        return hashlib.sha256((job.id + str(value)).encode()).hexdigest()[:16] if value else "missing"
    connection = getattr(sdk, "connection_config", None)
    headers = {k.lower(): v for k, v in getattr(connection, "sandbox_headers", {}).items()}
    return json.dumps(dict(instance=ref(sdk.sandbox_id),
        command_route=ref(getattr(sdk, "envd_api_url", None)),
        health_route=ref(cloud.settings.sandbox_url + config["health_path"]),
        sid_matches=headers.get("e2b-sandbox-id") == sdk.sandbox_id if headers else "unavailable",
        traffic_matches=headers.get("e2b-traffic-access-token") == sdk.traffic_access_token if headers else "unavailable",
        access_matches=headers.get("x-access-token") == sdk._envd_access_token if headers else "unavailable",
        command_sid=ref(headers.get("e2b-sandbox-id")),
        command_traffic=ref(headers.get("e2b-traffic-access-token")),
        command_access=ref(headers.get("x-access-token")),
        health_sid=ref(sdk.sandbox_id), health_traffic=ref(sdk.traffic_access_token),
        health_access=ref(sdk._envd_access_token)))


def merge_health(row, health):
    previous_error=row.get("error","")
    previous_status=row.get("status")
    for key,value in health.items():
        if key not in ("status","error"):row[key]=value
    row["error"]="; ".join(x for x in (previous_error,health.get("error","")) if x)
    if previous_status=="cancelled" or health.get("status")=="cancelled":row["status"]="cancelled"
    else:row["status"]="success" if health.get("status")=="success" else "failed"


def begin_warmup(job, count):
    job.check_cancel()
    record = {
        "status": "running",
        "operation": ("Full batch: create, envd, health check, verify snapshot, cleanup"
                      if job.config.get("envd_enabled", True) else
                      "Full batch: create, health check, verify snapshot, cleanup"),
        "started_at": now(),
        "planned_count": count,
    }
    job.result["warmup"] = record
    job.log(f"预热开始：按正式流程运行 {count} 台沙箱，结果单独记录")
    return record


def finish_warmup(job, record, rows):
    created = [row for row in rows if row.get("sandbox_id")]
    cleanup_errors = [{"sandbox_id": r["sandbox_id"], "error": r["cleanup_error"]}
                      for r in created if r.get("cleanup_error")]
    create_errors = [r.get("error") or "未取得沙箱 ID" for r in rows
                     if not r.get("sandbox_id") and r.get("status") != "cancelled"]
    ids = [r["sandbox_id"] for r in created]
    record.update(
        sandbox_ids=ids, created_count=len(created), cleaned_count=len(created) - len(cleanup_errors),
        cleanup_success=not cleanup_errors, cleanup_errors=cleanup_errors, create_errors=create_errors,
        envd_success_count=sum(r.get("sandbox_status") == "success" for r in rows),
        health_success_count=sum(r.get("openclaw_ready_status") == "success" for r in rows),
        measurements=[{key: r.get(key) for key in (
            "sandbox_id", "status", "create_ms", "envd_ms", "app_ready_ms", "tti_total_ms",
            "health_attempts", "last_http_status", "failure_stage", "error", "resource_state",
        )} for r in rows],
        finished_at=now(),
    )
    if len(ids) == 1:
        record["sandbox_id"] = ids[0]
    if any(r.get("resource_state") == "UNKNOWN_RESOURCE_STATE" for r in rows):
        record["resource_state"] = "UNKNOWN_RESOURCE_STATE"
    if cleanup_errors:
        residual = job.result.setdefault("residual_sandbox_ids", [])
        residual.extend(item["sandbox_id"] for item in cleanup_errors if item["sandbox_id"] not in residual)
    if cleanup_errors or create_errors:
        record["status"] = "failed"
        error = (f"预热清理失败，残留实例 {cleanup_errors[0]['sandbox_id']}：{cleanup_errors[0]['error']}"
                 if cleanup_errors else f"预热创建失败：{create_errors[0]}")
        record["error"] = error
        raise RuntimeError(error)
    probe_failed = any(row.get("error") for row in rows)
    record["status"] = "cancelled" if job.cancel.is_set() else "probe_failed" if probe_failed else "success"
    job.log(f"预热收尾完成，已清理 {record['cleaned_count']} 台沙箱"
            + ("，探测未全部通过，详见预热记录" if probe_failed and not job.cancel.is_set() else ""))
    job.check_cancel()


def warmup_sync(job, size, run_batch):
    record = begin_warmup(job, size)
    rows, _, _ = run_batch(0, size)
    finish_warmup(job, record, rows)


def measure_health_sync(job, cloud, config, sdk, start, create_end, deadline):
    row={"status":"failed","error":""}
    try:
        row["openclaw_ready_status"] = "failed"
        headers = headers_for(sdk, config["app_port"])
        last = "创建后尚未收到健康响应"
        failures = {}
        row["health_attempts"] = 0
        while time.perf_counter() < deadline and row["health_attempts"] < config.get("health_max_attempts", 60):
            job.check_cancel()
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                break
            try:
                row["health_attempts"] += 1
                response = getattr(job, "health_get", health_get)(cloud.settings.sandbox_url + config["health_path"],
                                      headers=headers, timeout=min(config.get("health_request_timeout", 5), remaining))
                received = time.perf_counter()
                row["last_http_status"] = response.status_code
                healthy = False
                if response.status_code == 200:
                    data = response.json()
                    healthy = isinstance(data, dict) and data.get("ok") is True
                if received <= deadline and healthy:
                    row["app_ready_ms"] = (received-create_end)*1000
                    row["tti_total_ms"] = (received-start)*1000
                    row["health_ready_monotonic"] = received
                    row["tti_ms"] = row["tti_total_ms"]
                    row.update(openclaw_ready_ms=row["app_ready_ms"], openclaw_ready_status="success")
                    row["status"] = "success"
                    row["application_ready_at"] = now()
                    break
                category = ("deadline_exceeded" if received > deadline else
                            "gateway_http" if response.status_code in (502, 503, 504) else
                            "auth_http" if response.status_code in (401, 403) else
                            "application_not_ready" if response.status_code == 200 else "http_error")
                last = f"HTTP {response.status_code}，未满足 200 且 JSON ok=true"
                failures[category] = failures.get(category, 0) + 1
            except (httpx.HTTPError, ValueError, TimeoutError) as exc:
                category = health_failure(exc)
                failures[category] = failures.get(category, 0) + 1
                last = f"{category}: {type(exc).__name__}: {exc}"
            row["health_failure_counts"] = json.dumps(failures, ensure_ascii=False)
            if row["health_attempts"] >= config.get("health_max_attempts", 60):
                break
            job.cancel.wait(min(config["poll_interval"], max(0, deadline - time.perf_counter())))
        if row["status"] != "success":
            row["health_stop_reason"] = "deadline_exceeded" if time.perf_counter() >= deadline else "attempts_exhausted"
            if row["health_attempts"] == 1 and failures.keys() & HEALTH_TIMEOUT_REASONS:
                row["health_stop_reason"] = next(iter(failures))
            row["error"] = f"{row['health_stop_reason']}；总截止时间 {config['ready_timeout']} 秒；{last}"
    except Cancelled:
        row.update(status="cancelled",error="用户停止测试")
    except Exception as exc:
        trace_failure(job,row,"health",exc)
        row["error"]=job.session.clean(str(exc))[:1500]
    return row


def tti_round(job, cloud, config, number):
    row = dict.fromkeys(CSV_FIELDS, "")
    row.update(round=number, started_at=now(), template_id=config["template_id"], build_id=config["build_id"], status="failed")
    row.update(sandbox_status="not_tested", openclaw_ready_status="not_tested", interactive_status="manual_required" if config.get("interactive") else "not_tested")
    row.update(experiment=config.get("diagnostic", "none"), instance_ref=uuid.uuid4().hex, command_attempts=0,envd_enabled=config.get("envd_enabled",True))
    phase = "preflight"
    gate_passed = False
    sdk = None
    health_future = None
    health_pool = None
    # 目标校验与 HTTP 客户端初始化都在计时外。每轮重新验证，避免构建切换后测错版本。
    template = getattr(job, "prepared_target", None) or cloud.chosen_build(config["template_id"], config["build_id"])
    with job.lock:
        if "environment" not in job.result:
            versions = {}
            for package in ("e2b", "agentsphere-e2b-patch", "httpx"):
                try:
                    versions[package] = importlib.metadata.version(package)
                except importlib.metadata.PackageNotFoundError:
                    versions[package] = "未检测到"
            job.result["environment"] = {
                "template_name": ", ".join(template.get("names") or []),
                "cpu": template.get("cpuCount"), "memory_mb": template.get("memoryMB"),
                "api_url": cloud.settings.api_url, "sandbox_url": cloud.settings.sandbox_url,
                "versions": versions,
            }
    with (contextlib.nullcontext() if hasattr(job,"prepared_target") else httpx.Client(follow_redirects=False)):
        options = cloud.settings.sdk_options()
        options["request_timeout"] = config["ready_timeout"]
        if hasattr(job, "wave_barrier"):
            job.check_cancel()
            job.wave_barrier.wait(timeout=min(30, config["ready_timeout"]))
            row["barrier_release_at"] = datetime.now().astimezone().isoformat(timespec="microseconds")
            job.check_cancel()
        start = time.perf_counter()
        deadline = start + config["ready_timeout"]
        try:
            job.check_cancel()
            phase = "create"
            with getattr(job, "diagnostic_create_lock", contextlib.nullcontext()):
                job.check_cancel()
                start = time.perf_counter()
                deadline = start + config["ready_timeout"]
                trace_event(row, phase, "start")
                row["create_request_started_at"] = now()
                row["create_started_monotonic"] = start
                if config.get("diagnostic") == "wave_burst": row["create_start_at"] = datetime.now().astimezone().isoformat(timespec="microseconds")
                try:
                    sdk = Sandbox.create(template=config["template_id"], timeout=180, **options)
                    create_end = time.perf_counter()
                finally:
                    trace_event(row, phase, "end")
            row["create_response_at"] = now()
            if config.get("diagnostic") == "wave_burst": row["create_end_at"] = datetime.now().astimezone().isoformat(timespec="microseconds")
            row["create_ms"] = (create_end-start)*1000
            row["create_returned_monotonic"] = create_end
            row["sandbox_id"] = sdk.sandbox_id
            job.session.remember(sdk.traffic_access_token, sdk._envd_access_token)
            row["request_identity"] = request_identity(job, sdk, cloud, config)
            health_pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix="tti-health-probe")
            health_future=health_pool.submit(measure_health_sync,job,cloud,config,sdk,start,create_end,deadline)
            if config.get("envd_enabled",True):
                phase = "diagnostic_wait"
                wait_start = time.perf_counter()
                if hasattr(job, "diagnostic_barrier"):
                    job.diagnostic_barrier.wait(timeout=max(.001, deadline - time.perf_counter()))
                gate_passed = True
                if config.get("diagnostic") == "parallel_delay":
                    job.cancel.wait(min(config.get("diagnostic_delay", 1), max(0, deadline-time.perf_counter())))
                row["diagnostic_wait_ms"] = round((time.perf_counter()-wait_start)*1000, 3)
                job.check_cancel()
                row["sandbox_status"] = "failed"
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    raise TimeoutError("创建后已超过截止时间")
                marker = "TTI_READY_" + uuid.uuid4().hex
                # OpenClaw 自定义镜像使用 node，不能依赖 envd 的默认 user 账号。
                phase = "command"
                row["command_attempts"] = 1
                row["command_start_at"] = datetime.now().astimezone().isoformat(timespec="microseconds")
                command_start = time.perf_counter()
                if config.get("diagnostic") == "wave_burst":
                    row.update(first_command_status="failed", create_to_command_ms=round((command_start-create_end)*1000, 3))
                trace_event(row, phase, "start")
                try:
                    result = sdk.commands.run("printf '" + marker + "'", timeout=remaining,
                                          user="node", cwd="/home/node", envs={"HOME": "/home/node"})
                finally:
                    trace_event(row, phase, "end")
                    if config.get("diagnostic") == "wave_burst":
                        command_end = time.perf_counter()
                        row["first_command_duration_ms"] = round((command_end-command_start)*1000, 3)
                received = time.perf_counter()
                from batch_common import validate_command
                validate_command(result, marker, received, deadline)
                if config.get("diagnostic") == "wave_burst": row["first_command_status"] = "success"
                row["command_ready_at"] = now()
                row.update(sandbox_status="success", envd_ms=(received - create_end) * 1000,
                           sandbox_tti_ms=(received - start) * 1000)
                job.check_cancel()
            else:
                row.update(sandbox_status="disabled",envd_ms="Disabled",sandbox_tti_ms="")
                gate_passed=True

        except Cancelled:
            row.update(status="cancelled", error="用户停止测试")
        except Exception as exc:
            trace_failure(job, row, phase, exc)
            row["error"] = job.session.clean(str(exc))[:1500]
            if config.get("diagnostic") == "wave_burst" and phase == "command":
                failed_at = command_end
                row["first_command_error"] = row["error"]
                if config.get("recovery_enabled", True) and "Failed to connect to upstream cluster" in str(exc):
                    recover_command(job, sdk, row, failed_at)
        finally:
            if hasattr(job, "diagnostic_barrier") and not gate_passed:
                job.diagnostic_barrier.abort()
            if health_future is not None:
                try: merge_health(row,health_future.result())
                finally:health_pool.shutdown(wait=True)
            if sdk is not None:
                try:
                    row["actual_build_id"] = verify_build(cloud, sdk.sandbox_id, config["build_id"])
                    row["target_build_valid"] = True
                except Exception as exc:
                    row["target_build_valid"] = False
                    trace_failure(job, row, "verify_build", exc)
                    row["status"] = "failed"
                    row["error"] += job.session.clean(str(exc))[:1500]
                row["measurement_finished_monotonic"] = time.perf_counter()
                if hasattr(job, "deferred_cleanup"):
                    with job.lock: job.deferred_cleanup[number] = sdk
                else:
                    cleanup_sync(job, cloud, config, row, sdk)
            elif row.get("create_request_started_at"):
                row["resource_state"] = "UNKNOWN_RESOURCE_STATE"
                row["measurement_finished_monotonic"] = time.perf_counter()

    return job.session.clean(finalize_facts(row))


def cleanup_sync(job, cloud, config, row, sdk):
    row.update(cleanup_started_at=now(), cleanup_started_monotonic=time.perf_counter())
    try:
        sdk.kill(request_timeout=15)
        row["resource_state"] = "DESTROYED"
    except Exception as exc:
        trace_failure(job, row, "cleanup", exc)
        row.update(cleanup_error=job.session.clean(str(exc) or type(exc).__name__)[:1500], resource_state="CLEANUP_FAILED")
        remember_sandbox(job.session, sdk, config["template_id"], config["build_id"], cloud.settings)
    finally:
        row.update(cleanup_finished_at=now(), cleanup_finished_monotonic=time.perf_counter())


def work_tti(job, cloud, config):
    """固定批次：统一准备、创建前屏障、独立测量、整批测量后清理。"""
    job.prepared_target = cloud.chosen_build(config["template_id"], config["build_id"])
    template=job.prepared_target
    job.result["environment"]={"template_name":", ".join(template.get("names") or []),"cpu":template.get("cpuCount"),"memory_mb":template.get("memoryMB"),
        "api_url":cloud.settings.api_url,"sandbox_url":cloud.settings.sandbox_url,
        "versions":{name:importlib.metadata.version(name) for name in ("e2b","agentsphere-e2b-patch","httpx","connectrpc","pyqwest")}}
    if config.get("execution_engine") == "async_io":
        from batch_async import run
        return asyncio.run(run(job,cloud,config))
    mode = config.get("mode", "serial")
    workers = config.get("concurrency", 1) if mode == "parallel" else 1
    job.log(f"执行模式：{'并行' if mode == 'parallel' else '串行'}；总轮数 {config['runs']}；最大同时运行 {workers} 个沙箱")
    job.log(f"当前计时：Create 请求开始 → {config['health_path']} 首次 HTTP 200 且 JSON ok=true（端到端 TTI）")
    job.log("尚未实现 WebSocket 认证和设备配对 TTI；不含模板构建、销毁或模型首字延迟")
    RESULTS.mkdir(exist_ok=True)
    path = RESULTS / f"tti_{job.id}.csv"
    batch_start = None
    cleanup_failed = False
    application_client = None
    if config.get("diagnostic") in ("parallel_delay", "serial_create"):
        job.diagnostic_barrier = threading.Barrier(config["runs"])
        if config["diagnostic"] == "serial_create":
            job.diagnostic_create_lock = threading.Lock()

    def run_one(number):
        try:
            return tti_round(job, cloud, config, number)
        except Cancelled:
            if hasattr(job, "wave_barrier"): job.wave_barrier.abort()
            if hasattr(job, "diagnostic_barrier"): job.diagnostic_barrier.abort()
            row = dict.fromkeys(CSV_FIELDS, "")
            row.update(round=number, started_at=now(), template_id=config["template_id"],
                       build_id=config["build_id"], status="cancelled", error="用户停止测试")
            return row
        except Exception as exc:
            if hasattr(job, "wave_barrier"): job.wave_barrier.abort()
            if hasattr(job, "diagnostic_barrier"): job.diagnostic_barrier.abort()
            row = dict.fromkeys(CSV_FIELDS, "")
            row.update(round=number, started_at=now(), template_id=config["template_id"],
                       build_id=config["build_id"], status="failed", error=job.session.clean(str(exc))[:1500])
            trace_failure(job, row, "preflight", exc)
            row["experiment"] = config.get("diagnostic", "none")
            return row

    def run_batch(pool, offset, size):
        batch_id = offset // workers + 1
        job.deferred_cleanup = {}
        batch_clock = {"batch_started_monotonic": time.perf_counter()}
        job.wave_barrier = threading.Barrier(size, action=lambda: batch_clock.update(barrier_released_monotonic=time.perf_counter()))
        if hasattr(job, "diagnostic_barrier"):
            job.diagnostic_barrier = threading.Barrier(size)
        scheduled = now()
        started = time.perf_counter()
        pending = {pool.submit(run_one, offset+pos): pos for pos in range(1,size+1)}
        batch_rows = []
        while pending:
            if job.cancel.is_set(): job.wave_barrier.abort()
            done, _ = wait(tuple(pending), timeout=.05, return_when=FIRST_COMPLETED)
            for future in done:
                pos = pending.pop(future)
                row = future.result()
                if not row.get("measurement_finished_monotonic"):row["measurement_finished_monotonic"]=time.perf_counter()
                row.update(round_id=batch_id,sandbox_index=pos,execution_engine="thread_pool",
                           connection_strategy=config.get("connection_strategy", "sdk_managed"),scheduled_at=scheduled)
                if config.get("diagnostic") == "wave_burst":
                    row.update(wave_id=batch_id,wave_position=pos,wave_start_at=scheduled,
                               experiment="wave_burst",diagnostic_health_status="not_tested")
                batch_rows.append(row)
        # Every measurement has settled before any normal destruction starts.
        batch_clock["measurements_finished_monotonic"] = time.perf_counter()
        batch_clock["cleanup_started_monotonic"] = time.perf_counter()
        for row in batch_rows:
            sdk = job.deferred_cleanup.pop(row["round"], None)
            if sdk is not None: cleanup_sync(job, cloud, config, row, sdk)
        batch_clock["cleanup_finished_monotonic"] = time.perf_counter()
        return batch_rows, batch_clock, started

    def record(writer, stream, row):
        finalize_facts(row)
        metadata = dict(job.result.get("experiment_metadata", {}))
        metadata["environment"] = job.result.get("environment", {})
        with _ACTIVE_LOCK: metadata["active_jobs_at_row_completion"] = len(_ACTIVE_JOBS)
        row["experiment_metadata"] = json.dumps(job.session.clean(metadata), ensure_ascii=False)
        with job.lock:
            job.rows.append(row)
            job.rows.sort(key=lambda item: item["round"])
            job.completed = len(job.rows)
        writer.writerow(row)  # 写 CSV 仅在主任务线程进行，不允许 worker 并发写同一文件
        stream.flush()
        job.log(f"第 {row['round']} 轮 {row['status']}；创建 {row['create_ms']} ms；TTI {row.get('tti_total_ms', '')} ms")
        if row["error"]:
            job.log(row["error"])
        if row["cleanup_error"]:
            job.log(f"清理失败，请检查实例 {row['sandbox_id']}：{row['cleanup_error']}")
        return bool(row["cleanup_error"])

    uses_application_pool = config.get("connection_strategy") in ("health_job_pool", "health_per_batch")
    try:
        if uses_application_pool:
            application_client = ApplicationHTTP(workers)
            job.health_get = application_client.get
        with path.open("x", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS)
            writer.writeheader()
            stream.flush()
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tti-batch") as pool:
                warmup_sync(job, min(workers, config["runs"]), lambda offset, size: run_batch(pool, offset, size))
                for offset in range(0, config["runs"], workers):
                    job.check_cancel()
                    size = min(workers, config["runs"]-offset)
                    if batch_start is None:
                        batch_start = time.perf_counter()
                    if uses_application_pool and application_client is None:
                        application_client = ApplicationHTTP(workers)
                        job.health_get = application_client.get
                    batch_id = offset // workers + 1
                    batch_rows, batch_clock, started = run_batch(pool, offset, size)
                    cleanup_failed = any(row.get("cleanup_error") for row in batch_rows)
                    if cleanup_failed:
                        job.cancel.set()
                    starts=[datetime.fromisoformat(r["create_request_started_at"]).timestamp() for r in batch_rows if r.get("create_request_started_at")]
                    stats=statistics_for(batch_rows)
                    details=dict(round_id=batch_id,planned_concurrency=size,actual_requests=len(starts),
                                 success=stats["success"],failed=stats["failed_count"],timeouts=stats["timeout_count"],
                                 request_start_skew_ms=(max(starts)-min(starts))*1000 if starts else None,
                                 batch_duration_ms=(time.perf_counter()-started)*1000,p99=stats["p99"],
                                 cleanup_failures=stats["cleanup_failures"])
                    cleanup_starts=[datetime.fromisoformat(r["cleanup_started_at"]).timestamp() for r in batch_rows if r.get("cleanup_started_at")]
                    cleanup_ends=[datetime.fromisoformat(r["cleanup_finished_at"]).timestamp() for r in batch_rows if r.get("cleanup_finished_at")]
                    details["cleanup_span_ms"]=(max(cleanup_ends)-min(cleanup_starts))*1000 if cleanup_starts and cleanup_ends else None
                    details["client_thread_count"]=threading.active_count()
                    details["pool_wait_ms"]="unavailable"
                    from batch_common import finish_batch
                    finish_batch(job, details, batch_rows, batch_clock)
                    for row in batch_rows:
                        row["batch_metrics"]=json.dumps(details)
                        record(writer,stream,row)
                    if config.get("connection_strategy") == "health_per_batch" and application_client is not None:
                        application_client.close(); application_client = None
                    if cleanup_failed or job.cancel.is_set():break
                    if offset+size < config["runs"]:
                        interval_end=time.perf_counter()+config.get("batch_interval_seconds",0)
                        while time.perf_counter()<interval_end:
                            if job.cancel.wait(max(0,interval_end-time.perf_counter())):break
        if cleanup_failed:
            raise RuntimeError("实例清理失败，已停止提交新沙箱；请在“沙箱管理”中重试销毁")
        job.check_cancel()
        if any(r["status"] != "success" for r in job.rows):
            raise RuntimeError("部分轮次失败；失败记录已保留在结果与报告中")
    finally:
        # Emergency path for unexpected coordinator failures; normal batches emptied this map.
        for number,sdk in list(getattr(job,"deferred_cleanup",{}).items()):
            emergency=dict.fromkeys(CSV_FIELDS, "");emergency.update(round=number,sandbox_id=sdk.sandbox_id)
            try:cleanup_sync(job,cloud,config,emergency,sdk)
            finally:job.result.setdefault("emergency_cleanup",[]).append(job.session.clean(emergency))
        if application_client is not None: application_client.close()
        if hasattr(job, "health_get"): del job.health_get
        with job.lock:
            job.result["batch_elapsed_ms"] = round((time.perf_counter() - batch_start) * 1000, 2) if batch_start is not None else 0


def validate_target(config):
    config["template_id"] = identifier(config.get("template_id"))
    config["build_id"] = identifier(config.get("build_id"))
    return config


def prepare_job(session, kind, body):
    if session.settings is None:
        raise ValueError("请先连接 AgentSphere")
    if kind in ("build", "start_build"):
        config = build_config(body, session.settings)
        for name, value in config["env_vars"].items():
            if re.search(r"token|password|api.?key|secret", name, re.I):
                session.remember(value)
        if kind == "start_build":
            config.update(template_id=identifier(body.get("template_id")), build_id=identifier(body.get("build_id")), build_now=True)
    elif kind in ("sandbox", "tti"):
        config = validate_target(dict(body))
        if kind == "sandbox":
            mode = body.get("lifecycle_mode", "timed")
            if mode not in ("continuous", "timed"):
                raise ValueError("生命周期模式仅支持 continuous 或 timed；不支持永久存活")
            config["lifecycle_mode"] = mode
            if mode == "continuous":
                if "timeout" in body:
                    raise ValueError("持续运行模式不能另传 timeout；固定申请 86400 秒，无自动续期")
                config["timeout"] = 86400
            else:
                config["timeout"] = integer(body.get("timeout", 1800), "实例存活秒数", 60, 1296000)
        else:
            config["diagnostic"] = str(body.get("diagnostic", "none"))
            config["envd_enabled"] = body.get("envd_enabled", config["diagnostic"] != "none")
            if not isinstance(config["envd_enabled"], bool):
                raise ValueError("envd_enabled 必须为布尔值")
            config["runs"] = integer(body.get("runs", 3), "总台数", 1, None)
            mode = str(body.get("mode", "serial"))
            if mode not in ("serial", "parallel"):
                raise ValueError("测试模式仅支持 serial 或 parallel")
            config["mode"] = mode
            config["concurrency"] = (integer(body.get("concurrency", 3), "并行沙箱数", 1, 50)
                                     if mode == "parallel" else 1)
            if "rounds" in body:
                config["rounds"] = integer(body["rounds"], "执行轮数", 1, 100)
                config["runs"] = config["rounds"] * config["concurrency"]
            interval = body.get("batch_interval_seconds", 2 if "rounds" in body else 0)
            if isinstance(interval, bool) or not isinstance(interval, (int,float)) or not math.isfinite(interval) or not 0 <= interval <= 3600:
                raise ValueError("批次间隔须为0–3600秒")
            config["batch_interval_seconds"] = float(interval)
            if mode == "parallel" and config["concurrency"] > config["runs"]:
                raise ValueError("并行沙箱数不能超过总台数")
            if config["diagnostic"] not in ("none", "parallel_delay", "serial_create", "wave_burst"):
                raise ValueError("未知诊断模式")
            if not isinstance(body.get("tail_diagnostics",False),bool):raise ValueError("tail_diagnostics 必须为布尔值")
            config["tail_diagnostics"]=body.get("tail_diagnostics",False)
            config["execution_engine"] = body.get("execution_engine", "thread_pool")
            if config["execution_engine"] not in ("thread_pool", "async_io"):
                raise ValueError("未知执行引擎")
            if config["tail_diagnostics"] and config["execution_engine"]!="async_io":raise ValueError("事件循环诊断仅支持 Async I/O")
            config["connection_strategy"] = body.get("connection_strategy", "health_job_pool")
            allowed = ("health_job_pool","health_per_batch") if config["execution_engine"]=="async_io" else ("health_job_pool","health_per_batch", "sdk_managed")
            if config["connection_strategy"] not in allowed:raise ValueError("当前引擎不支持该连接策略；SDK池始终由SDK管理")
            config["diagnostic_delay"] = positive(body.get("diagnostic_delay", 1), "诊断延迟", .01, 10)
            if config["diagnostic"] in ("parallel_delay", "serial_create") and (mode != "parallel" or config["runs"] != config["concurrency"]):
                raise ValueError("诊断要求并行模式且轮数等于并发数（建议 2 或 3）")
            if config["diagnostic"] == "wave_burst":
                config["wave_count"] = integer(body.get("wave_count", 3), "波次数", 1, 100)
                if mode != "parallel" or config["runs"] != config["wave_count"] * config["concurrency"]:
                    raise ValueError("分波诊断要求并行模式，且总台数 = 波次数 × 并行沙箱数")
                if not isinstance(body.get("recovery_enabled", True), bool):
                    raise ValueError("恢复探测开关必须为布尔值")
                config["recovery_enabled"] = body.get("recovery_enabled", True)
            config["ready_timeout"] = positive(body.get("ready_timeout", 60), "就绪截止时间", .1, 120)
            config["health_request_timeout"] = positive(body.get("health_request_timeout", 5), "健康请求时限", .1, 5)
            default_health_attempts = 1 if config["diagnostic"] == "none" else 60
            config["health_max_attempts"] = integer(body.get("health_max_attempts", default_health_attempts), "健康请求次数上限", 1, 600)
            config["poll_interval"] = positive(body.get("poll_interval", .2), "轮询间隔", .01, 10)
            config["app_port"] = integer(body.get("app_port", DEFAULTS["app_port"]), "应用端口")
            path = str(body.get("health_path", DEFAULTS["health_path"]))
            if not path.startswith("/") or path.startswith("//"):
                raise ValueError("健康路径应以单个 / 开头")
            config["health_path"] = path
    elif kind == "connect_sandbox":
        config = {"sandbox_id": identifier(body.get("sandbox_id"))}
    else:
        raise ValueError("未知任务类型")
    job = Job(session, kind, config)
    with session.lock:
        # 避免双击重复提交，以及同一会话同时运行多组有成本的任务。
        if any(j.status in ("queued", "running", "cancelling") for j in session.jobs.values()):
            raise ValueError("当前有任务进行中，请完成或停止后再提交")
        session.jobs[job.id] = job
    return job, config


def execute_job(job, settings, config):
    cloud = Cloud(settings, job.session)
    job.status = "running"
    with _ACTIVE_LOCK: _ACTIVE_JOBS.add(job.id)
    try:
        if job.kind == "tti": job.result["experiment_metadata"] = experiment_metadata(job, config)
        if job.kind in ("build", "start_build"):
            target = (config["template_id"], config["build_id"]) if job.kind == "start_build" else None
            work_build(job, cloud, config, target)
        elif job.kind in ("sandbox", "connect_sandbox"):
            work_sandbox(job, cloud, config)
        elif job.kind == "tti":
            work_tti(job, cloud, config)
        job.status = "succeeded"
        job.completed = job.total
    except Cancelled:
        job.status = "cancelled"
        job.log("已停止本地等待；已提交的云端模板构建仍可能继续" if job.kind in ("build", "start_build") else "测试已停止，当前轮次已执行清理流程")
    except Exception as exc:
        job.status, job.error = "failed", job.session.clean(str(exc))
        job.log(job.error)
    finally:
        job.finished_at = now()
        with _ACTIVE_LOCK: _ACTIVE_JOBS.discard(job.id)
        if job.kind == "tti":
            try:
                metadata = job.result.get("experiment_metadata", {})
                metadata.setdefault("runtime", {})["finished_at"] = job.finished_at
                metadata["environment"] = job.result.get("environment", {})
                metadata["warmup"] = job.result.get("warmup", {})
                RESULTS.mkdir(exist_ok=True)
                for row in job.rows:
                    row_metadata = json.loads(row.get("experiment_metadata") or "{}")
                    row_metadata.update({k:v for k,v in metadata.items() if k!="warmup"})
                    row["experiment_metadata"] = json.dumps(job.session.clean(row_metadata), ensure_ascii=False)
                if (RESULTS / f"tti_{job.id}.csv").exists():
                    csv_temp = RESULTS / f"tti_{job.id}.csv.tmp"
                    csv_temp.write_text(report_detail_csv(job), encoding="utf-8")
                    csv_temp.replace(RESULTS / f"tti_{job.id}.csv")
                (RESULTS / f"metadata_{job.id}.json").write_text(json.dumps(job.session.clean(metadata), ensure_ascii=False, indent=2), encoding="utf-8")
                (RESULTS / f"summary_{job.id}.csv").write_text(report_csv(job),encoding="utf-8")
                (RESULTS / f"report_{job.id}.md").write_text(report_markdown(job), encoding="utf-8")
            except OSError as exc:
                job.log("报告写入失败，但内存中的结果仍可下载：" + str(exc))


def wave_report(rows):
    lines = ["", "## 分波突发并发诊断", "",
             "首次成功率以该波全部实例为分母；恢复成功率以实际进行恢复探测的实例为分母。恢复耗时从首次失败计算，不写入 端到端 TTI；OpenClaw Ready 独立记录。",
             "重叠仅描述客户端 SDK 请求区间，不代表服务端同时执行。需要重复实验；初始化、突发负载或暂时性路由就绪可能相关，不能据此确定云端根因。", "",
             "| Wave | 实例数 | 首次成功 | 首次失败 | 未执行 | 恢复成功/探测数 | 首次成功率 | 恢复成功率 | 最早 create | 最晚 create | 跨度 ms | create 最大重叠 | command 最大重叠 |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for wave in sorted({r.get("wave_id") for r in rows if r.get("wave_id")}):
        group = [r for r in rows if r.get("wave_id") == wave]
        starts = []; dates = []; peaks = {}
        for phase in ("create", "command"):
            intervals = []
            for r in group:
                events = [e for e in json.loads(r.get("timeline") or "[]") if e["phase"] == phase]
                a = next((e for e in events if e["edge"] == "start"), None)
                b = next((e for e in events if e["edge"] == "end"), None)
                if a and phase == "create": starts.append(a["monotonic"]); dates.append(a["at"])
                if a and b: intervals.extend([(a["monotonic"],1),(b["monotonic"],-1)])
            active = peak = 0
            for _,delta in sorted(intervals): active += delta; peak = max(peak,active)
            peaks[phase] = peak
        success = sum(r.get("first_command_status") == "success" for r in group)
        failed = sum(r.get("first_command_status") == "failed" for r in group)
        attempts = sum(bool(r.get("recovery_attempts")) for r in group)
        recovered = sum(r.get("recovery_success") is True for r in group)
        rate = f"{100*recovered/attempts:.2f}%" if attempts else "未探测"
        span = round((max(starts)-min(starts))*1000,3) if starts else "未测得"
        lines.append(f"| {wave} | {len(group)} | {success} | {failed} | {len(group)-success-failed} | {recovered}/{attempts} | {100*success/len(group):.2f}% | {rate} | {min(dates) if dates else ''} | {max(dates) if dates else ''} | {span} | {peaks['create']} | {peaks['command']} |")
    for r in rows:
        lines.append(f"- #{r['round']} 恢复耗时 ms：{r.get('recovery_time_ms', '')}；恢复详情：{r.get('recovery_details', '')}")
    return lines


def format_report_ms(value, missing="—"):
    if value in (None, ""):
        return missing
    return f"{value:.2f}" if isinstance(value, (int, float)) else str(value)


def report_timing_columns(config):
    columns = [("create_ms", "创建 / ms")]
    if config.get("envd_enabled", True):
        columns.append(("envd_ms", "envd / ms"))
    columns.extend([("app_ready_ms", "应用就绪 / ms"), ("tti_total_ms", "TTI total / ms")])
    return columns


def report_warmup(job, warmup):
    if job.config.get("envd_enabled", True):
        return warmup
    result = {key: value for key, value in warmup.items() if key != "envd_success_count"}
    if "measurements" in result:
        result["measurements"] = [{key: value for key, value in sample.items() if key != "envd_ms"}
                                  for sample in result["measurements"]]
    return result


def report_markdown(job):
    data = job.public()
    cfg, stats = data["config"], data["stats"]
    columns = report_timing_columns(cfg)
    envd_enabled = cfg.get("envd_enabled", True)
    planned = cfg.get("runs")
    concurrency = cfg.get("concurrency", 1)
    batches = (planned + concurrency - 1) // concurrency if isinstance(planned, int) else "未记录"
    environment = data["result"].get("environment", {})
    def fmt(value):
        return "未测得" if value is None else str(value)
    lines = ["# OpenClaw / AgentSphere 测试报告", "", f"- 任务：`{job.id}`",
        f"- 开始：{data['started_at']}；结束：{data['finished_at'] or '进行中'}",
        f"- 实验类型：{cfg.get('diagnostic', 'none')}（none 为正式基准；诊断结果不得合并到正式基准）", f"- 执行状态：{data['status']}", f"- 模板：`{cfg.get('template_id', '')}`",
        f"- 所选快照：`{cfg.get('build_id', '')}`",
        f"- 模板名称：{environment.get('template_name', '未采集')}",
        f"- 规格：{environment.get('cpu', '未采集')} vCPU / {environment.get('memory_mb', '未采集')} MB",
        f"- API 地址：{environment.get('api_url', '未采集')}",
        f"- SDK 版本：{json.dumps(environment.get('versions', {}), ensure_ascii=False)}",
        f"- 应用检查：端口 {cfg.get('app_port')}，路径 `{cfg.get('health_path')}`",
        f"- 执行模式：{'并行' if cfg.get('mode') == 'parallel' else '串行'}；最大并行数：{cfg.get('concurrency', 1)}",
        f"- 计划批数：{batches}；计划总台数：{planned}；已记录：{stats['attempted']}；TTI有效成功：{stats['success']}",
        f"- 批次总耗时：{fmt(data['result'].get('batch_elapsed_ms'))} ms（包括实例清理）", "",
        "## 测量口径", "",
        f"TTI = 从 Create 请求开始到 `{cfg.get('health_path', DEFAULTS['health_path'])}` 首次 HTTP 200 且 JSON ok=true（T2−T0）。应用就绪 = T2−T1。历史未知口径字段不用于推算 TTI。",
        *(["envd 耗时从创建响应返回计到首条验证命令通过。"] if envd_enabled else []),
        "包含 SDK、网关网络、认证和健康检查等待；不包含客户端初始化、模板构建、销毁、浏览器配对或模型首字延迟。",
        "WebSocket 认证成功且包含设备配对的 Interactive TTI 尚未接入，本次不得作为该口径的测量结果。",
        "每轮新建实例，但不保证云端冷启动。每轮检查当前默认快照，并在计时结束后核对实例实际 buildID。", "",
        "## 汇总", "", "| 指标 | 结果 |", "| --- | --- |",
        *([f"| 原始首次命令成功率 | {fmt(stats['first_command_success_rate'])}% |"] if envd_enabled else []),
        f"| 有效目标 端到端 TTI 成功率 | {fmt(stats['success_rate'])}% |",
        f"| OpenClaw Ready 成功率 | {fmt(stats['openclaw_ready_success_rate'])}% |",
        f"| 完整轮次成功率（含清理） | {fmt(stats['round_success_rate'])}% |", f"| 平均 端到端 TTI / ms | {format_report_ms(stats['mean'], '未测得')} |",
        f"| P99 / ms | {format_report_ms(stats['p99'], '未测得')} |",
        f"| P99 样本提示 | {'有效样本少于100，尾部稳定性有限' if stats['p99_limited_samples'] else 'nearest-rank'} |",
        f"| 失败 / 超时记录数 | {stats['failed_count']} / {stats['timeout_count']} |",
        f"| P50 / ms | {format_report_ms(stats['p50'], '未测得')} |",
        f"| P95 / ms | {format_report_ms(stats['p95'], '不提供：成功样本少于 20')} |",
        f"| 最小 / 最大 端到端 TTI / ms | {format_report_ms(stats['min'], '未测得')} / {format_report_ms(stats['max'], '未测得')} |",
        f"| 清理失败轮数 | {stats['cleanup_failures']} |", "",
        "## 批次记录", "", json.dumps(data["result"].get("batches", []), ensure_ascii=False), "",
        "## 逐轮结果", ""]
    headings = ["轮次", "状态", *(label for _, label in columns), "沙箱 ID"]
    lines.extend(["| " + " | ".join(headings) + " |",
                  "| " + " | ".join("---" for _ in headings) + " |"])
    for row in data["rows"]:
        durations = " | ".join(format_report_ms(row.get(key)) for key, _ in columns)
        lines.append(f"| {row['round']} | {row['status']} | {durations} | {row['sandbox_id']} |")
    lines.append(f"创建成功率：{fmt(stats['create_success_rate'])}%")
    if envd_enabled:
        lines.append(f"命令成功率：{fmt(stats['first_command_success_rate'])}%")
    for row in data["rows"]:
        sandbox = f"Sandbox: {row.get('sandbox_status', 'not_tested')}; " if envd_enabled else ""
        lines.append(f"- #{row['round']} {sandbox}OpenClaw Ready: {format_report_ms(row.get('app_ready_ms'), 'N/A')} ms ({row.get('openclaw_ready_status', 'legacy')}); Interactive: {row.get('interactive_status', 'not_tested')}")
    lines.extend(["", "## 请求区间（同进程单调时钟，秒）", "", "| 轮次 | 实例标识 | 阶段 | 边界 | 精确时间 | 单调时钟 |", "| --- | --- | --- | --- | --- | --- |"])
    for row in data["rows"]:
        for event in json.loads(row.get("timeline") or "[]"):
            lines.append(f"| {row['round']} | {row.get('instance_ref', '')} | {event['phase']} | {event['edge']} | {event['at']} | {event['monotonic']:.9f} |")
    lines.append("两区间 max(start1,start2) < min(end1,end2) 即有重叠；这些是客户端 SDK 调用区间，不证明服务端实际执行重叠。")
    lines.extend(["", "## 错误与清理", ""])
    for row in data["rows"]:
        for fieldname in ("exceptions", "failure_stage", "exception_type", "exception_traceback", "request_identity", "command_attempts", "error", "health_attempts", "health_failure_counts", "health_stop_reason", "cleanup_error"):
            if row.get(fieldname):
                lines.append(f"- 第 {row['round']} 轮 {fieldname}：{str(row[fieldname]).replace(chr(10), ' ')}")
    if not any(r.get("error") or r.get("cleanup_error") for r in data["rows"]):
        lines.append("无已记录错误。")
    lines.extend(["", "## 验证范围", "",
        "- 本报告验证实例创建、指定快照校验、应用健康接口和本轮清理请求。",
        "- 模板与快照复用现有 Ready 产物；不据此宣称本次重新构建了镜像或模板。",
        "- 浏览器设备配对、WebSocket 认证、模型可用性和模型首字延迟未包含在本次 端到端 TTI / OpenClaw Ready 测试中。",
        "- 失败轮次保留在成功率分母中；耗时分位数仅统计成功轮次。",
        "- API Key、envd/traffic 令牌不会写入报告。", "",
        "## API 与 SDK 对照", "",
        "| 步骤 | AgentSphere 接口 / SDK |", "| --- | --- |",
        "| 创建模板 | POST /v3/templates |",
        "| 构建快照 | POST /v2/templates/{templateID}/builds/{buildID} |",
        "| 查询模板 / 快照 | GET /v2/templates；GET /templates/{templateID} |",
        "| 创建 / 清理实例 | E2B SDK Sandbox.create / Sandbox.kill + AgentSphere Patch |",
        "| 精确快照核对 | GET /sandboxes/{sandboxID} 的 buildID 扩展字段 |",
        "| 应用访问 | 入站网关 + E2b-Sandbox-Id/Port/Traffic-Access-Token、X-Access-Token |",
        "| envd 命令 / 文件 | sandbox.commands.run / sandbox.files.read |", "",
        "依据：本地 AgentSphere SDK 参考、产品介绍（E2B 兼容性说明）、用户指南与 OpenClaw 最佳实践。", ""])
    metadata = data["result"].get("experiment_metadata", {})
    if "warmup" in metadata:
        metadata = dict(metadata, warmup=report_warmup(job, metadata["warmup"]))
    lines.extend(["", "## 实验元数据（配置与运行观测分离）", "", json.dumps(metadata, ensure_ascii=False), "有效目标 TTI 排除目标未核实或不匹配样本；原始命令成功事实独立保留。执行中的 CSV 结束时间未知；任务结束后仅更新本任务 CSV，最终元数据同时保存于同任务 JSON。barrier_release_at 是各 worker 通过屏障的观测时间。"] )
    lines.extend(summary_markdown(job))
    if cfg.get("diagnostic") == "wave_burst": lines.extend(wave_report(data["rows"]))
    return "\n".join(lines)


def report_html(job):
    """可独立打开、打印的单文件报告；所有云端文本先转义，不执行报告内脚本。"""
    data = job.public()
    rows, cfg, stats = data["rows"], data["config"], data["stats"]
    env = data["result"].get("environment", {})
    e = lambda value: html.escape(str(value if value is not None and value != "" else "—"))
    summary_table = '<table><thead><tr>'+''.join(f'<th>{e(k)}</th>' for k in SUMMARY_FIELDS)+'</tr></thead><tbody>'+''.join('<tr>'+''.join(f'<td>{e(r[k])}</td>' for k in SUMMARY_FIELDS)+'</tr>' for r in formatted_performance_summary(job))+'</tbody></table>'
    max_tti = max([float(row.get("tti_total_ms") or 0) for row in rows] or [1]) or 1
    bars = "".join(f'<div class="bar"><span>#{r["round"]}</span><div><i style="width:{float(r.get("tti_total_ms") or 0)/max_tti*100:.2f}%"></i></div><b>{e(format_report_ms(r.get("tti_total_ms"), "N/A"))} ms</b></div>' for r in rows)
    columns = report_timing_columns(cfg)
    timing_headers = "".join(f"<th>{e(label)}</th>" for _, label in columns)
    records = []
    for row in rows:
        timings = "".join(f"<td>{e(format_report_ms(row.get(key)))}</td>" for key, _ in columns)
        records.append(f'<tr><td>{e(row["round"])}</td><td>{e(row["status"])}</td>{timings}<td class="id">{e(row["sandbox_id"])}</td></tr>')
    envd_note = "envd 耗时从创建返回计到首条验证命令通过。" if cfg.get("envd_enabled", True) else ""
    errors = "".join(f'<li>第 {r["round"]} 轮 · {label}：{e(r[fieldname])}</li>' for r in rows for fieldname, label in (("error", "测试"), ("cleanup_error", "清理")) if r[fieldname])
    stats_cards = "".join(f'<article><small>{label}</small><strong>{e(value)}</strong></article>' for label, value in (
        ("成功 / 已记录", f'{stats["success"]} / {stats["attempted"]}'), ("平均 端到端 TTI / ms", format_report_ms(stats["mean"])),
        ("P50 / ms", format_report_ms(stats["p50"])), ("P95 / ms", format_report_ms(stats["p95"])), ("P99 / ms", format_report_ms(stats["p99"], "N/A"))))
    return f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>OpenClaw 测试报告</title>
<style>body{{max-width:1040px;margin:52px auto;padding:0 28px;color:#213d30;font:14px/1.8 system-ui;background:#fff}}.eyebrow{{font-size:10px;letter-spacing:2px;color:#819a74}}h1{{font-size:32px;line-height:1.3;margin:12px 0}}h2{{font-size:19px;margin:30px 0 15px}}.sub{{color:#8d9d83;font-size:12px}}.line{{height:3px;background:#168564;margin:28px 0}}.stats{{display:grid;grid-template-columns:repeat(5,1fr);gap:15px}}article{{background:#f1f6ec;border:1px solid #dde8d4;border-radius:9px;padding:19px}}article small{{font-size:11px;color:#849a74}}article strong{{display:block;font-size:25px;font-weight:550}}table{{width:100%;border-collapse:collapse;font-size:12px}}td,th{{padding:12px;text-align:left;border-bottom:1px solid #e1e9d8;overflow-wrap:anywhere}}th{{background:#f2f6ec;color:#839a73;font-weight:500}}.id{{font-size:10px;font-family:monospace}}.context td:first-child{{width:150px;color:#879d76}}.bar{{display:flex;align-items:center;gap:12px;font-size:11px;margin:11px 0}}.bar span{{width:30px}}.bar>div{{flex:1;background:#f1f5eb;border-radius:4px;overflow:hidden}}.bar i{{display:block;height:19px;min-width:1px;background:#228760;border-radius:4px}}.bar b{{width:100px;font-size:10px;font-weight:500}}.note{{background:#f5f8f0;border-left:3px solid #81a66c;padding:14px 18px;font-size:12px;color:#7b916b}}li{{margin:7px 0;overflow-wrap:anywhere}}footer{{font-size:10px;color:#a1b094;border-top:1px solid #e1e9d8;margin-top:30px;padding-top:15px}}@media print{{body{{margin:10px;max-width:none}}article,table,.note{{break-inside:avoid}}}}@media(max-width:650px){{body{{padding:0 17px;margin:30px auto}}.stats{{grid-template-columns:1fr 1fr}}.id{{font-size:8px}}td,th{{padding:8px}}h1{{font-size:26px}}}}</style></head><body>
<div class="eyebrow">AGENTSPHERE LAB / TEST REPORT</div><h1>OpenClaw 沙箱 TTI 测试报告</h1><p class="sub">{e(data["started_at"])} — {e(data["finished_at"] or "进行中")} · 状态 {e(data["status"])}</p><div class="line"></div>
<div class="stats">{stats_cards}</div><p class="sub">模式：{e('并行' if cfg.get('mode') == 'parallel' else '串行')}（最大同时运行 {e(cfg.get('concurrency', 1))} 个） · 批次总耗时 {e(data['result'].get('batch_elapsed_ms'))} ms（包含清理） · 成功率 {e(stats["success_rate"])}% · 请求 {e(cfg.get("runs"))} 轮 · 清理失败 {stats["cleanup_failures"]} 轮。成功样本少于 20 时不提供 P95。</p>
<h2>测量口径</h2><div class="note">端到端 TTI：Create 请求开始至 <code>{e(cfg.get("health_path", DEFAULTS["health_path"]))}</code> 首次 HTTP 200 且 JSON ok=true；应用就绪：Create 返回至健康响应。{envd_note}历史未知计时口径不推算。包含 SDK、客户端网络、网关认证和健康检查等待；不含模板构建、初始化客户端、额外快照核对、销毁、浏览器配对和模型首字延迟。设备配对 + WebSocket Interactive TTI 尚未实现，不能将本次结果冒充 Interactive TTI。每轮新建实例，不保证冷启动。</div>
<h2>环境与目标</h2><table class="context"><tbody><tr><td>任务 ID</td><td>{e(job.id)}</td></tr><tr><td>模板名称</td><td>{e(env.get("template_name"))}</td></tr><tr><td>模板 ID</td><td>{e(cfg.get("template_id"))}</td></tr><tr><td>所选快照 ID</td><td>{e(cfg.get("build_id"))}</td></tr><tr><td>规格</td><td>{e(env.get("cpu"))} vCPU / {e(env.get("memory_mb"))} MB</td></tr><tr><td>应用接口</td><td>{e(cfg.get("app_port"))}{e(cfg.get("health_path"))}</td></tr><tr><td>API 地址</td><td>{e(env.get("api_url"))}</td></tr><tr><td>SDK 版本</td><td>{e(json.dumps(env.get("versions", {}),ensure_ascii=False))}</td></tr></tbody></table>
<h2>逐轮 TTI</h2>{bars or '<p class="sub">没有记录到测量样本。</p>'}
<table><thead><tr><th>轮次</th><th>状态</th>{timing_headers}<th>Sandbox ID</th></tr></thead><tbody>{"".join(records)}</tbody></table>
<h2>性能统计汇总（ms）</h2><div style="overflow-x:auto">{summary_table}</div><h2>指标详细记录</h2><pre>{e(report_markdown(job))}</pre><h2>错误与清理</h2>{'<ul>'+errors+'</ul>' if errors else '<p>无已记录错误。</p>'}
<h2>验证范围</h2><ul><li>测试实例创建、应用健康、实际 buildID 核对和本轮清理请求。</li><li>复用已有 Ready 模板；本报告不宣称重新构建了镜像或模板。</li><li>设备配对、WebSocket 认证、模型可用性及模型首字延迟未测试。</li><li>失败轮次保留在成功率分母中；耗时分位数仅统计成功轮次。</li></ul>
<h2>API / SDK 对照</h2><table><thead><tr><th>步骤</th><th>接口</th></tr></thead><tbody><tr><td>创建模板 / 构建快照</td><td>POST /v3/templates；POST /v2/templates/{{templateID}}/builds/{{buildID}}</td></tr><tr><td>沙箱创建 / 清理</td><td>Sandbox.create / Sandbox.kill + AgentSphere Patch</td></tr><tr><td>精确快照校验</td><td>GET /sandboxes/{{sandboxID}} → buildID</td></tr><tr><td>envd 命令 / 文件</td><td>commands.run / files.read</td></tr></tbody></table>
<footer>本地生成 · 可通过浏览器打印保存 PDF · 依据华为云 AgentSphere 本地官方文档与兼容 E2B SDK · 报告不包含 API Key 或访问令牌</footer></body></html>'''


def report_detail_csv(job):
    stream = io.StringIO(newline="")
    envd_fields = {"envd_ms", "envd_enabled", "sandbox_tti_ms", "sandbox_status",
                   "create_to_command_ms", "diagnostic_wait_ms"}
    fields = CSV_FIELDS if job.config.get("envd_enabled", True) else [
        field for field in CSV_FIELDS if field not in envd_fields
        and not field.startswith(("command_", "first_command_", "recovery_"))
    ]
    writer = csv.DictWriter(stream, fieldnames=fields)
    writer.writeheader()
    data=job.public()
    for original in data["rows"]:
        row=dict(original)
        row.update(overall_p99_ms=data["stats"]["p99"] if data["stats"]["p99"] is not None else "N/A",
                   p99_algorithm="nearest-rank",p99_valid_samples=data["stats"]["success"])
        exported={key:row.get(key, "") for key in fields}
        if "envd_ms" in exported and (row.get("envd_enabled") is False or row.get("sandbox_status") == "disabled"):
            exported["envd_ms"] = "Disabled"
        writer.writerow(exported)
    return "\ufeff" + stream.getvalue()


SUMMARY_FIELDS=["metric","Min",*[f"P{i}" for i in (10,20,30,40,50,60,70,80,90,95,99)],"Max","Mean","Valid_Count","Count"]

def performance_summary(job):
    count=job.config.get("runs",0)
    if "rounds" in job.config:count=job.config["rounds"]*job.config.get("concurrency",1)
    samples={"create":[],"healthz_wait":[],"e2e_measured":[]}
    def number(value):
        try:
            n=float(value)
            return n if math.isfinite(n) and n>=0 else None
        except (ValueError,TypeError):return None
    for row in job.public()["rows"]:
        if "target_build_valid" in row and row.get("target_build_valid") not in (True,"True"):continue
        created=number(row.get("create_ms"))
        if created is not None and row.get("sandbox_id"):samples["create"].append(created)
        if row.get("openclaw_ready_status")!="success":continue
        total=number(row.get("tti_total_ms"))

        wait=number(row.get("app_ready_ms"))
        # Old records retain their stored precision; do not rewrite those files.

        if wait is not None:samples["healthz_wait"].append(wait)
        if total is not None:samples["e2e_measured"].append(total)
    output=[]
    for metric,values in samples.items():
        values.sort();row=dict.fromkeys(SUMMARY_FIELDS,"N/A")
        row.update(metric=metric,Valid_Count=len(values),Count=count)
        if values:
            row.update(Min=values[0],Max=values[-1],Mean=statistics.mean(values))
            for percentile in (10,20,30,40,50,60,70,80,90,95,99):row[f"P{percentile}"]=values[math.ceil(len(values)*percentile/100)-1]
        output.append(row)
    return output


def formatted_performance_summary(job):
    return [{key: f"{value:.2f}" if isinstance(value, float) else value
             for key, value in row.items()} for row in performance_summary(job)]


def report_csv(job):
    stream=io.StringIO(newline="")
    writer=csv.DictWriter(stream,fieldnames=SUMMARY_FIELDS)
    writer.writeheader();writer.writerows(formatted_performance_summary(job))
    return "\ufeff"+stream.getvalue()


def summary_markdown(job):
    rows=formatted_performance_summary(job)
    data=job.public();records=data["rows"]
    successes=sum(r.get("status")=="success" and not r.get("cleanup_error") for r in records)
    failures=sum(r.get("status")=="failed" or bool(r.get("cleanup_error")) for r in records)
    cancelled=sum(r.get("status")=="cancelled" for r in records)
    warmup = report_warmup(job, data["result"].get("warmup", {"status": "not_recorded"}))
    return ["", "## 性能统计汇总（ms）", "",
        f"计划总台数 Count={rows[0]['Count']}；已记录={len(records)}；完整成功={successes}；失败（含清理失败）={failures}；取消={cancelled}。Valid_Count按各指标独立计算。",
        "新记录：create=T1−T0，healthz_wait=T2−T1，e2e_measured=T2−T0=create+healthz_wait。旧记录缺少明确的新指标时显示 N/A，不从历史 tti_ms 或命令时间推算。",
        "|"+"|".join(SUMMARY_FIELDS)+"|", "|"+"|".join("---" for _ in SUMMARY_FIELDS)+"|",
        *["|"+"|".join(str(row[k]) for k in SUMMARY_FIELDS)+"|" for row in rows],
        "", "### 整批预热（不计入正式样本）",json.dumps(warmup,ensure_ascii=False)]
