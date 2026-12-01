"""仅监听 127.0.0.1 的本地控制台；标准库 HTTP 服务，无 Node.js/额外 Web 框架。"""
import argparse
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from core import (DEFAULTS, Cloud, Job, Session, Settings, execute_job, headers_for,
                  identifier, integer, positive, prepare_job, report_csv, report_detail_csv, report_html,
                  report_markdown, sandbox_public, template_summary)
import httpx

STATIC = Path(__file__).resolve().parent / "static"


class App:
    def __init__(self):
        self.sessions = {}
        self.lock = threading.RLock()
        self.executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="agentsphere")

    def session(self, cookie):
        cookies = SimpleCookie()
        try:
            cookies.load(cookie or "")
        except Exception:
            pass
        sid = cookies["as_session"].value if "as_session" in cookies else ""
        with self.lock:
            if sid not in self.sessions:
                value = Session()
                self.sessions[value.id] = value
                return value, True
            return self.sessions[sid], False

    def submit(self, session, kind, body):
        job, config = prepare_job(session, kind, body)
        self.executor.submit(execute_job, job, session.settings, config)
        return job.public()


class Handler(BaseHTTPRequestHandler):
    server_version = "AgentSphereLocal/1.0"

    def log_message(self, *_args):
        # 不记录请求体、Header 或含访问令牌的操作结果。
        pass

    def send(self, status, body, content_type="application/json; charset=utf-8", filename=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if getattr(self, "new_session", False):
            self.send_header("Set-Cookie", f"as_session={self.session.id}; HttpOnly; SameSite=Strict; Path=/")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def setup_request(self, mutate=False):
        host = self.headers.get("Host", "")
        expected = f"127.0.0.1:{self.server.server_port}"
        alternate = f"localhost:{self.server.server_port}"
        if host not in (expected, alternate):
            raise PermissionError("请通过本机 127.0.0.1 或 localhost 访问")
        origin = self.headers.get("Origin")
        if origin and origin != "http://" + host:
            raise PermissionError("不允许跨来源操作本地控制台")
        self.session, self.new_session = self.server.app.session(self.headers.get("Cookie"))
        if mutate and self.headers.get("X-CSRF-Token") != self.session.csrf:
            raise PermissionError("页面会话已变更，请刷新页面后重试")

    def body(self):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= 1024 * 1024:
            raise ValueError("请求体不能为空且不可超过 1 MB")
        if self.headers.get_content_type() != "application/json":
            raise ValueError("请求需要 application/json")
        value = json.loads(self.rfile.read(size))
        if not isinstance(value, dict):
            raise ValueError("请求体应为 JSON 对象")
        return value

    def cloud(self):
        if not self.session.settings:
            raise ValueError("请先填写 API Key 并连接 AgentSphere")
        return Cloud(self.session.settings, self.session)

    def fail(self, exc):
        status = 403 if isinstance(exc, PermissionError) else 400 if isinstance(exc, (ValueError, KeyError)) else 502
        text = self.session.clean(str(exc)) if hasattr(self, "session") else str(exc)
        self.send(status, {"error": text[:4000]})

    def do_GET(self):
        try:
            self.setup_request()
            path = urlsplit(self.path).path
            files = {"/": ("index.html", "text/html; charset=utf-8"),
                     "/app.js": ("app.js", "application/javascript; charset=utf-8"),
                     "/styles.css": ("styles.css", "text/css; charset=utf-8")}
            if path in files:
                file, mime = files[path]
                return self.send(200, (STATIC / file).read_bytes(), mime)
            docs = {"/docs/sdk": "AgentSphere SDK参考.pdf", "/docs/product": "AgentSphere 产品介绍.pdf",
                    "/docs/guide": "AgentSphere 用户指南.pdf", "/docs/practice": "AgentSphere 最佳实践.pdf"}
            if path in docs:
                file = Path(__file__).resolve().parent / "docs" / docs[path]
                return self.send(200, file.read_bytes(), "application/pdf")
            if path == "/favicon.ico":
                return self.send(204, b"", "image/x-icon")
            if path == "/api/bootstrap":
                return self.send(200, {"csrf": self.session.csrf, "defaults": DEFAULTS, "connection": self.session.public()})
            if path == "/api/state":
                with self.session.lock:
                    job_objects = list(self.session.jobs.values())
                    sandboxes = [sandbox_public(r) for r in self.session.sandboxes.values()]
                # Job.public 会持有任务锁并脱敏；不要在持有会话锁时调用，避免锁顺序反转。
                jobs = [j.public() for j in reversed(job_objects)]
                return self.send(200, {"connection": self.session.public(), "jobs": jobs, "sandboxes": sandboxes})
            if path == "/api/templates":
                return self.send(200, {"templates": [template_summary(r) for r in self.cloud().templates()]})
            if path == "/api/cloud-sandboxes":
                # 创建请求返回不确定错误时，先只读查询已有实例，不盲目重新 POST 创建。
                data, _ = self.cloud().request("GET", "/v2/sandboxes", params={"limit": 100})
                if not isinstance(data, list):
                    raise RuntimeError("云端实例列表格式异常")
                rows = [{"id": r.get("sandboxID"), "template_id": r.get("templateID"),
                         "build_id": r.get("buildID") or r.get("buidID"),
                         "state": r.get("state"), "started_at": r.get("startedAt"), "end_at": r.get("endAt")}
                        for r in data]
                return self.send(200, {"sandboxes": rows})
            match = re.fullmatch(r"/api/templates/([^/]+)/builds", path)
            if match:
                tid = identifier(match[1])
                cloud = self.cloud()
                data = cloud.template(tid)
                current = next((r for r in cloud.templates() if r.get("templateID") == tid), {})
                builds = [{"id": r.get("buildID"), "status": r.get("status", "unknown"),
                           "created_at": r.get("createdAt"), "cpu": r.get("cpuCount"), "memory": r.get("memoryMB"),
                           "current": r.get("buildID") == current.get("buildID"),
                           "selectable": r.get("buildID") == current.get("buildID") and r.get("status") == "ready" and current.get("buildStatus") == "ready"}
                          for r in data.get("builds", [])]
                return self.send(200, {"template_id": tid, "builds": builds, "gateway_id": data.get("gatewayID")})
            match = re.fullmatch(r"/api/templates/([^/]+)/builds/([^/]+)/status", path)
            if match:
                return self.send(200, self.session.clean(self.cloud().status(match[1], match[2])))
            match = re.fullmatch(r"/api/reports/([a-f0-9]{32})\.(csv|summary\.csv|details\.csv|md|html)", path)
            if match:
                job = self.session.jobs.get(match[1])
                if not job or job.kind != "tti":
                    return self.send(404, {"error": "当前会话中没有这份报告"})
                ext = match[2]
                formats = {"summary.csv": (report_csv, "text/csv; charset=utf-8"), "details.csv": (report_detail_csv, "text/csv; charset=utf-8"), "csv": (report_csv, "text/csv; charset=utf-8"), "md": (report_markdown, "text/markdown; charset=utf-8"),
                           "html": (report_html, "text/html; charset=utf-8")}
                make, mime = formats[ext]
                filename = {"csv":"tti_summary.csv", "summary.csv":"tti_summary.csv", "details.csv":"tti_details.csv"}.get(ext, f"openclaw-report-{job.id[:8]}.{ext}")
                return self.send(200, make(job), mime, filename)
            self.send(404, {"error": "页面或接口不存在"})
        except Exception as exc:
            self.fail(exc)

    def do_POST(self):
        try:
            self.setup_request(mutate=True)
            body = self.body()
            path = urlsplit(self.path).path
            if path == "/api/connect":
                if any(j.status in ("queued", "running", "cancelling") for j in self.session.jobs.values()):
                    raise ValueError("请等待当前任务结束后再切换连接")
                settings = Settings.from_body(body)
                self.session.remember(settings.api_key)
                # 只读验证 Key 与区域，再保存到进程内存；不从本地 CSV 偷读凭据。
                templates = Cloud(settings, self.session).templates()
                self.session.settings = settings
                return self.send(200, {"connection": self.session.public(), "templates": [template_summary(r) for r in templates]})
            if path == "/api/jobs":
                return self.send(202, {"job": self.server.app.submit(self.session, body.get("kind"), body.get("config") or {})})
            match = re.fullmatch(r"/api/jobs/([a-f0-9]{32})/cancel", path)
            if match:
                job = self.session.jobs.get(match[1])
                if not job:
                    raise ValueError("找不到这个任务")
                if job.kind not in ("build", "start_build", "tti"):
                    raise ValueError("已提交的创建请求不能撤回；创建完成后可在实例卡片销毁")
                if job.status in ("queued", "running", "cancelling"):
                    job.cancel.set()
                    job.status = "cancelling"
                return self.send(200, {"ok": True})
            match = re.fullmatch(r"/api/sandboxes/([^/]+)/action", path)
            if match:
                return self.send(200, self.sandbox_action(identifier(match[1]), body))
            self.send(404, {"error": "操作接口不存在"})
        except Exception as exc:
            self.fail(exc)

    def sandbox_action(self, sid, body):
        row = self.session.sandboxes.get(sid)
        if not row:
            raise ValueError("请先在当前会话创建或连接该沙箱")
        sdk, settings = row["sdk"], row["settings"]
        action = body.get("action")
        with row["lock"]:
            if action == "delete":
                sdk.kill(request_timeout=15)
                row["state"] = "deleted"
                return {"ok": True, "sandbox": sandbox_public(row)}
            if row["state"] == "deleted":
                raise ValueError("该实例已销毁，请创建新的实例")
            if action == "info":
                try:
                    data = Cloud(settings, self.session).request("GET", f"/sandboxes/{sid}")[0]
                except Exception:
                    row["state"] = "unknown"
                    raise
                row["end_at"] = data.get("endAt")
                row["state"] = str(data.get("state") or data.get("detailedState") or "unknown").lower()
                if row.get("warning"):
                    # 管理面写 running 不一定代表 envd 可达；只在探测和快照核对通过后清除提示。
                    try:
                        recovered = sdk.is_running(request_timeout=5) and data.get("buildID") == row.get("build_id")
                    except Exception:
                        recovered = False
                    if recovered:
                        row["warning"] = ""
                    else:
                        row["state"] = "pending"
                return {"info": self.session.clean({k: data.get(k) for k in ("sandboxID", "templateID", "buildID", "state", "startedAt", "endAt", "cpuCount", "memoryMB", "name")})}
            if action == "access":
                port = integer(body.get("app_port", 18789), "应用端口")
                parsed = urlsplit(settings.sandbox_url)
                host = re.escape(parsed.netloc) + (r"(?::443)?" if parsed.port is None else "")
                return {"url": settings.sandbox_url + "/", "pattern": rf"^(https|wss)://{host}(/|$)", "headers": headers_for(sdk, port)}
            user, cwd = str(body.get("user") or "node"), str(body.get("cwd") or "/home/node")
            config_path = str(body.get("config_path") or DEFAULTS["config_path"])
            if action == "gateway_token":
                config = json.loads(sdk.files.read(config_path, user=user, request_timeout=15))
                token = config.get("gateway", {}).get("auth", {}).get("token")
                if not token:
                    raise ValueError("此配置文件没有 gateway.auth.token；请检查实际认证方式")
                self.session.remember(token)
                return {"gateway_token": str(token)}
            if action == "health":
                port = integer(body.get("app_port", 18789), "应用端口")
                path = str(body.get("health_path", "/healthz"))
                if not path.startswith("/") or path.startswith("//"):
                    raise ValueError("健康路径应以单个 / 开头")
                with httpx.Client(follow_redirects=False) as client:
                    response = client.get(settings.sandbox_url + path, headers=headers_for(sdk, port), timeout=10)
                try:
                    data = response.json()
                except ValueError:
                    data = response.text[:2000]
                ok = response.status_code == 200 and isinstance(data, dict) and data.get("ok") is True
                return {"http_status": response.status_code, "healthy": ok, "body": self.session.clean(data)}
            if action == "pair":
                request_id = identifier(body.get("request_id"))
                command = "node /app/openclaw.mjs devices approve " + request_id
            elif action == "command":
                command = str(body.get("command", "")).strip()
                if not command or len(command) > 4096:
                    raise ValueError("远程命令长度须为 1～4096 字符")
            else:
                raise ValueError("未知实例操作")
            result = sdk.commands.run(command, user=user, cwd=cwd, envs={"HOME": cwd, "OPENCLAW_CONFIG_PATH": config_path}, timeout=45)
            return self.session.clean({"stdout": result.stdout, "stderr": result.stderr, "exit_code": result.exit_code})


def make_server(port=8765, app=None):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    server.app = app or App()
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    server = make_server(args.port)
    print(f"AgentSphere 本地测试平台：http://127.0.0.1:{server.server_port}", flush=True)
    print("API Key 仅保留在当前进程内存。关闭服务不会自动销毁手动创建的沙箱；TTI 实例逐轮清理。", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在结束本地服务；进行中的任务将停止等待，TTI 当前实例执行清理。", flush=True)
    finally:
        for session in server.app.sessions.values():
            for job in session.jobs.values():
                job.cancel.set()
        server.server_close()
        server.app.executor.shutdown(wait=True, cancel_futures=True)


if __name__ == "__main__":
    main()
