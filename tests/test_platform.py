"""离线功能测试：模拟云端与 SDK，不创建任何华为云资源。"""
import contextlib
import csv
import io
import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core
import server

TID = "11111111-1111-4111-8111-111111111111"
BID = "22222222-2222-4222-8222-222222222222"
OLD = "33333333-3333-4333-8333-333333333333"
SID = "44444444-4444-4444-8444-444444444444"
KEY = "example-private-api-key-for-offline-tests"
core.DEFAULTS.update(gateway_id="55555555-5555-4555-8555-555555555555", image="registry.example.com/team/openclaw:test")
TEMPLATE = {"templateID": TID, "names": ["openclaw-test"], "buildID": BID, "buildStatus": "ready",
            "cpuCount": 2, "memoryMB": 8192, "gatewayID": core.DEFAULTS["gateway_id"]}


def session():
    value = core.Session()
    value.settings = core.Settings(KEY, sandbox_url="https://gateway.example.com", gateway_id=core.DEFAULTS["gateway_id"])
    value.remember(KEY)
    return value


def tti_config(**updates):
    value = dict(template_id=TID, build_id=BID, runs=3, app_port=18789,
                 health_path="/healthz", ready_timeout=60, poll_interval=.2)
    value.update(updates)
    return value


class Clock:
    def __init__(self): self.value = 0
    def perf_counter(self): return self.value
    def monotonic(self): return self.value


class ProbeClock(Clock):
    """Independent fake clock progression for the two parallel probes."""
    def __init__(self):
        self.local = threading.local()
        super().__init__()

    @property
    def value(self):
        return self.local.value

    @value.setter
    def value(self, value):
        self.local.value = value


class Event:
    def __init__(self, clock): self.clock, self.stopped = clock, False
    def wait(self, seconds): self.clock.value += seconds; return self.stopped
    def is_set(self): return self.stopped
    def set(self): self.stopped = True


class FakeCloud:
    def __init__(self, ctx, clock=None): self.session, self.settings, self.clock = ctx, ctx.settings, clock
    def chosen_build(self, *_): return TEMPLATE
    def request(self, method, path, *args, **kwargs):
        if self.clock: self.clock.value += 7
        return {"buildID": BID, "templateID": TID}, {}


class MeasurementTests(unittest.TestCase):
    def run_round(self, responses=None, delay=.1, config=None, cleanup_error=None,
                  create_error=None, actual_bid=BID, cancel_on_create=False, command_code=0, command_stdout=None, command_delay=0,
                  command_calls=None):
        clock, ctx = ProbeClock(), session()
        cfg = config or tti_config()
        job = core.Job(ctx, "tti", cfg)
        job.cancel = Event(clock)
        values = list(responses or [(200, {"ok": True})])
        calls = []
        fake = SimpleNamespace(sandbox_id=SID, traffic_access_token="traffic-private-token", _envd_access_token="envd-private-token")
        killed = []
        def kill(**kwargs):
            killed.append(kwargs)
            clock.value += 100
            if cleanup_error: raise RuntimeError(cleanup_error)
        fake.kill = kill
        def command(cmd, **kwargs):
            if command_calls is not None:
                command_calls.append((cmd, kwargs))
            clock.value += command_delay
            return SimpleNamespace(exit_code=command_code, stdout=cmd.split("'")[1] if command_stdout is None else command_stdout)
        fake.commands = SimpleNamespace(run=command)
        def create(**kwargs):
            calls.append(kwargs)
            clock.value += .2
            if create_error: raise RuntimeError(create_error)
            if cancel_on_create: job.cancel.set()
            return fake
        class HTTP:
            def __init__(self, **kwargs): clock.value += 4
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def get(self, url, headers, timeout):
                self_outer.assertEqual(headers["E2b-Sandbox-Port"], str(cfg["app_port"]))
                self_outer.assertTrue(url.endswith(cfg["health_path"]))
                clock.value += delay
                value = values.pop(0) if values else (503, {})
                if isinstance(value, Exception): raise value
                status, body = value
                return httpx.Response(status, json=body)
        self_outer = self
        cloud = FakeCloud(ctx, clock)
        def detail(*args, **kwargs):
            clock.value += 7
            return {"buildID": actual_bid}, {}
        cloud.request = detail
        measure_health = core.measure_health_sync

        def measure(job, cloud, config, sdk, start, create_end, deadline):
            clock.value = create_end
            return measure_health(job, cloud, config, sdk, start, create_end, deadline)

        with patch.object(core, "measure_health_sync", side_effect=measure), patch.object(core, "time", clock), patch.object(core, "Sandbox", SimpleNamespace(create=create)), patch.object(core.httpx, "Client", HTTP), patch.object(core, "health_get", side_effect=lambda url, headers, timeout: HTTP.__new__(HTTP).get(url, headers, timeout)):
            result = core.tti_round(job, cloud, cfg, 1)
        return result, job, killed, calls

    def test_health_timeout_retry_and_limit(self):
        row, _, killed, _ = self.run_round([httpx.ReadTimeout("slow"), (200, {"ok": True})])
        self.assertEqual(row["health_attempts"], 2)
        self.assertEqual(row["status"], "success")
        self.assertIn("read_timeout", row["health_failure_counts"])
        row, _, killed, _ = self.run_round([httpx.ConnectTimeout("slow")] * 3,
                                          config=tti_config(health_max_attempts=2))
        self.assertEqual(row["health_stop_reason"], "attempts_exhausted")
        self.assertEqual(row["sandbox_status"], "success")
        self.assertEqual(len(killed), 1)
        stats = core.statistics_for([row])
        self.assertEqual(stats["envd_success_rate"], 100)
        self.assertEqual(stats["openclaw_ready_success_rate"], 0)
        self.assertEqual(stats["round_success_rate"], 0)

    def test_formal_health_probe_does_not_retry(self):
        _, config = core.prepare_job(session(), "tti", tti_config())
        for failure, reason in (((502, {}), "attempts_exhausted"), (httpx.ReadTimeout("slow"), "read_timeout")):
            with self.subTest(reason=reason):
                calls = []
                row, _, killed, _ = self.run_round([failure, (200, {"ok": True})],
                                                   config=config, command_calls=calls)
                self.assertEqual(row["health_attempts"], 1)
                self.assertEqual(row["health_stop_reason"], reason)
                self.assertEqual(row["status"], "failed")
                self.assertEqual(len(killed), 1)
                self.assertEqual(calls, [])
                self.assertEqual(core.statistics_for([row])["timeout_count"], int(reason == "read_timeout"))

    def test_openclaw_command_uses_node(self):
        commands = []
        row, *_ = self.run_round(command_calls=commands)
        self.assertEqual(row["sandbox_status"], "success")
        self.assertEqual(len(commands), 1)
        cmd, options = commands[0]
        self.assertTrue(cmd.startswith("printf 'TTI_READY_"))
        self.assertEqual(options["user"], "node")
        self.assertEqual(options["cwd"], "/home/node")
        self.assertEqual(options["envs"], {"HOME": "/home/node"})
        self.assertGreater(options["timeout"], 0)

    def test_timing_excludes_client_init_validation_and_cleanup(self):
        row, _, killed, calls = self.run_round()
        self.assertEqual(row["status"], "success")
        self.assertAlmostEqual(row["create_ms"], 200)
        self.assertAlmostEqual(row["tti_total_ms"], 300)
        self.assertAlmostEqual(row["app_ready_ms"], 100)
        self.assertAlmostEqual(row["openclaw_ready_ms"], 100)
        self.assertAlmostEqual(row["envd_ms"], 0)
        self.assertAlmostEqual(row["tti_total_ms"], row["create_ms"] + row["app_ready_ms"])
        self.assertEqual(row["actual_build_id"], BID)
        self.assertEqual(len(killed), 1)
        self.assertNotIn("port", calls[0])
        self.assertEqual(calls[0]["timeout"], 180)

    def test_not_ready_200_false_is_retried(self):
        row, *_ = self.run_round([(200, {"ok": False}), (200, {"ok": True})])
        self.assertEqual(row["status"], "success")
        self.assertAlmostEqual(row["tti_ms"], 600)

    def test_non_object_json_is_not_healthy(self):
        row, *_ = self.run_round([(200, ["ok"]), (200, {"ok": True})])
        self.assertAlmostEqual(row["tti_ms"], 600)

    def test_response_after_deadline_is_not_success(self):
        row, _, killed, _ = self.run_round(delay=61)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["tti_ms"], "")
        self.assertEqual(len(killed), 1)

    def test_snapshot_mismatch_is_failure_and_cleans_instance(self):
        row, _, killed, _ = self.run_round(actual_bid=OLD)
        self.assertEqual(row["status"], "failed")
        self.assertIn("快照校验失败", row["error"])
        self.assertEqual(len(killed), 1)

    def test_cancel_after_create_cleans_instance(self):
        row, _, killed, _ = self.run_round(cancel_on_create=True)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(len(killed), 1)

    def test_create_error_redacts_key(self):
        row, _, killed, _ = self.run_round(create_error=KEY)
        self.assertEqual(row["status"], "failed")
        self.assertNotIn(KEY, row["error"])
        self.assertEqual(killed, [])

    def test_cleanup_error_keeps_instance_for_manual_retry(self):
        row, job, _, _ = self.run_round(cleanup_error=KEY+" traffic-private-token envd-private-token")
        self.assertEqual(row["cleanup_error"].count("[REDACTED]"), 3)
        self.assertIn(SID, job.session.sandboxes)

    def test_command_validation_and_independent_metrics(self):
        for options in ({"command_code": 1}, {"command_stdout": "wrong"}, {"command_delay": 61}):
            row, _, killed, _ = self.run_round(**options)
            self.assertEqual(row["sandbox_status"], "failed")
            self.assertEqual(row["sandbox_tti_ms"], "")
            self.assertEqual(len(killed), 1)
        row, *_ = self.run_round(delay=61)
        self.assertEqual(row["sandbox_status"], "success")
        self.assertAlmostEqual(row["sandbox_tti_ms"], 200)
        self.assertEqual(row["openclaw_ready_ms"], "")
        self.assertEqual(row["interactive_status"], "not_tested")

    def test_legacy_is_not_sandbox(self):
        stats = core.statistics_for([dict(status="success", tti_ms=12, cleanup_error="")])
        self.assertIsNone(stats["mean"])

    def test_custom_application_port(self):
        row, *_ = self.run_round(config=tti_config(app_port=49987))
        self.assertEqual(row["status"], "success")


class HealthDeadlineTests(unittest.TestCase):
    def test_deadline_cancels_request_and_other_worker_finishes(self):
        from concurrent.futures import ThreadPoolExecutor
        import asyncio
        entered, cancelled = threading.Event(), threading.Event()
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def get(self, url, headers):
                if url == "slow":
                    entered.set()
                    try:
                        await asyncio.sleep(10)
                    finally:
                        cancelled.set()
                return httpx.Response(200, json={"ok": True})
        with patch.object(core.httpx, "AsyncClient", Client), ThreadPoolExecutor(2) as pool:
            slow = pool.submit(core.health_get, "slow", {}, .3)
            self.assertTrue(entered.wait(1))
            fast = pool.submit(core.health_get, "fast", {}, .1)
            self.assertEqual(fast.result(timeout=.2).status_code, 200)
            self.assertFalse(slow.done())
            with self.assertRaises(TimeoutError): slow.result(timeout=1)
            self.assertTrue(cancelled.is_set())


class DiagnosticTests(unittest.TestCase):
    def test_modes_timeline_isolation_and_first_failure(self):
        for mode in ("parallel_delay", "serial_create"):
            ctx = session()
            cfg = tti_config(runs=2, mode="parallel", concurrency=2,
                             diagnostic=mode, diagnostic_delay=.03)
            job = core.Job(ctx, "tti", cfg)
            created, killed, calls = [], [], []
            lock = threading.Lock()
            command_gate = threading.Barrier(2)
            def create(**kwargs):
                with lock:
                    n = len(created)
                    sdk = SimpleNamespace(sandbox_id=str(uuid.uuid4()), traffic_access_token=f"secret-traffic-{n}",
                                          _envd_access_token=f"secret-envd-{n}", envd_api_url="https://gateway.example.com")
                    created.append(sdk)
                time.sleep(.01)
                sdk.connection_config = SimpleNamespace(sandbox_headers=core.headers_for(sdk, 49983))
                def command(cmd, **kwargs):
                    self.assertEqual(len(created), 2)
                    calls.append(n)
                    command_gate.wait(timeout=2)
                    if n == 1:
                        raise RuntimeError("Code.INTERNAL: Failed to connect to upstream cluster " + sdk.traffic_access_token)
                    return SimpleNamespace(exit_code=0, stdout=cmd.split("'")[1])
                sdk.commands = SimpleNamespace(run=command)
                sdk.kill = lambda **kwargs: killed.append(n)
                return sdk
            with tempfile.TemporaryDirectory() as folder, patch.object(core, "RESULTS", Path(folder)), patch.object(core, "warmup_sync"), patch.object(core.Sandbox, "create", side_effect=create), patch.object(core, "health_get", return_value=httpx.Response(200, json={"ok": True})):
                core.work_tti(job, FakeCloud(ctx), cfg)
            self.assertEqual(sorted(calls), [0, 1])
            self.assertEqual(sorted(killed), [0, 1])
            failed = next(r for r in job.rows if r["sandbox_status"] == "failed")
            self.assertEqual(failed["openclaw_ready_status"], "success")
            self.assertEqual(failed["failure_stage"], "command")
            self.assertIn("RuntimeError", failed["exception_traceback"])
            self.assertNotIn("secret-", json.dumps(job.public()))
            self.assertEqual(failed["sandbox_tti_ms"], "")
            intervals = []
            create_intervals = []
            for row in job.rows:
                self.assertEqual(row["command_attempts"], 1)
                self.assertEqual(row["experiment"], mode)
                identity = json.loads(row["request_identity"])
                self.assertTrue(identity["sid_matches"])
                self.assertTrue(identity["traffic_matches"])
                events = {(e["phase"], e["edge"]): e["monotonic"] for e in json.loads(row["timeline"])}
                intervals.append((events["command", "start"], events["command", "end"]))
                create_intervals.append((events["create", "start"], events["create", "end"]))
                if mode == "parallel_delay":
                    self.assertGreaterEqual(events["command", "start"] - events["create", "end"], .029)
            self.assertLess(max(v[0] for v in intervals), min(v[1] for v in intervals))
            if mode == "serial_create":
                a, b = sorted(create_intervals)
                self.assertLessEqual(a[1], b[0])
            self.assertIn("请求区间", core.report_markdown(job))

    def test_invalid_diagnostic_batch_rejected(self):
        with self.assertRaises(ValueError):
            core.prepare_job(session(), "tti", tti_config(diagnostic="serial_create"))


class ParallelTTITests(unittest.TestCase):
    def test_tti_mode_defaults_serial_and_validates_concurrency(self):
        ctx = session()
        job, config = core.prepare_job(ctx, "tti", tti_config())
        self.assertEqual((config["mode"], config["concurrency"]), ("serial", 1))
        self.assertEqual(job.total, 3)
        for mode, count in (("parallel", 0), ("parallel", 11), ("parallel", 4), ("invalid", 2)):
            with self.subTest(mode=mode, concurrency=count):
                other = session()
                with self.assertRaises(ValueError):
                    core.prepare_job(other, "tti", tti_config(mode=mode, concurrency=count))
        _, config = core.prepare_job(session(), "tti", tti_config(mode="parallel", concurrency=3))
        self.assertEqual((config["mode"], config["concurrency"]), ("parallel", 3))

    def test_parallel_bounded_workers_and_export_all_rows(self):
        ctx = session()
        cfg = tti_config(runs=7, mode="parallel", concurrency=3)
        job = core.Job(ctx, "tti", cfg)
        lock = threading.Lock()
        running = 0
        peak = 0
        ids = []
        def fake_round(job, cloud, config, number):
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
                ids.append(number)
            time.sleep(.024)
            with lock:
                running -= 1
            row = dict.fromkeys(core.CSV_FIELDS, "")
            row.update(round=number, started_at=core.now(), template_id=TID, build_id=BID,
                       sandbox_id=f"sandbox-{number}", status="success",
                       create_ms=9, tti_ms=20, sandbox_status="success", sandbox_tti_ms=10, target_build_valid=True,
                       openclaw_ready_status="success", tti_total_ms=20)
            return row
        with tempfile.TemporaryDirectory() as folder, patch.object(core, "RESULTS", Path(folder)), patch.object(core, "warmup_sync"), patch.object(core, "tti_round", side_effect=fake_round):
            core.work_tti(job, FakeCloud(ctx), cfg)
            with (Path(folder)/f"tti_{job.id}.csv").open(encoding="utf-8-sig") as stream:
                saved = list(csv.DictReader(stream))
        self.assertEqual((job.completed, job.total), (7, 7))
        self.assertEqual([r["round"] for r in job.rows], list(range(1, 8)))
        self.assertEqual(sorted(ids), list(range(1, 8)))
        self.assertEqual(len(saved), 7)
        self.assertEqual(peak, 3)
        self.assertGreater(job.result["batch_elapsed_ms"], 0)
        self.assertEqual(core.statistics_for(job.rows)["success"], 7)
        self.assertIn("并行", core.report_markdown(job))
        self.assertIn("并行", core.report_html(job))

    def test_cleanup_failure_stops_new_parallel_dispatch_and_drains_workers(self):
        ctx = session()
        cfg = tti_config(runs=6, mode="parallel", concurrency=2)
        job = core.Job(ctx, "tti", cfg)
        started = []
        lock = threading.Lock()
        def fake_round(job, cloud, config, number):
            with lock:
                started.append(number)
            row = dict.fromkeys(core.CSV_FIELDS, "")
            row.update(round=number, started_at=core.now(), template_id=TID, build_id=BID,
                       sandbox_id=f"sandbox-{number}", status="success", create_ms=3, tti_ms=10, sandbox_status="success", sandbox_tti_ms=5)
            if number == 1:
                time.sleep(.025)
                row["cleanup_error"] = "cleanup failed"
            else:
                # 代表第二个在途 worker 收到取消后执行完自己的 finally 清理。
                for _ in range(300):
                    if job.cancel.is_set():
                        break
                    time.sleep(.001)
                row["status"] = "cancelled" if job.cancel.is_set() else "success"
            return row
        with tempfile.TemporaryDirectory() as folder, patch.object(core, "RESULTS", Path(folder)), patch.object(core, "warmup_sync"), patch.object(core, "tti_round", side_effect=fake_round):
            with self.assertRaisesRegex(RuntimeError, "清理失败"):
                core.work_tti(job, FakeCloud(ctx), cfg)
            with (Path(folder)/f"tti_{job.id}.csv").open(encoding="utf-8-sig") as stream:
                saved = list(csv.DictReader(stream))
        self.assertEqual(sorted(started), [1, 2])
        self.assertEqual(len(saved), 2)
        self.assertTrue(job.cancel.is_set())
        self.assertEqual(job.completed, 2)


class LogicTests(unittest.TestCase):
    def test_build_body_no_incomplete_lts(self):
        cfg = core.build_config({"image": core.DEFAULTS["image"]}, core.Settings(KEY, sandbox_url="https://gateway.example.com", gateway_id=core.DEFAULTS["gateway_id"]))
        metadata, body = core.build_bodies(cfg)
        self.assertEqual(metadata["memoryMB"], 8192)
        self.assertEqual(metadata["arch"], "x86_64")
        self.assertNotIn("observability", body)
        self.assertEqual(body["livenessProbe"]["probeHandler"]["httpGet"]["port"], 18789)

    def test_optional_start_and_probe_can_be_omitted(self):
        cfg = core.build_config({"image": core.DEFAULTS["image"], "start_cmd": "", "ready_cmd": "", "enable_probe": False}, core.Settings(KEY, sandbox_url="https://gateway.example.com", gateway_id=core.DEFAULTS["gateway_id"]))
        _, body = core.build_bodies(cfg)
        self.assertNotIn("startCmd", body)
        self.assertNotIn("readyCmd", body)
        self.assertNotIn("livenessProbe", body)

    def test_invalid_resource_ratio_and_image_rejected(self):
        for body in [{"image":"docker pull example.com/a:b"}, {"image":"example.com/a:b","cpu":3}, {"image":"example.com/a:b","memory":6144}]:
            with self.assertRaises(ValueError): core.build_config(body, core.Settings(KEY, sandbox_url="https://gateway.example.com", gateway_id=core.DEFAULTS["gateway_id"]))

    def test_template_pagination_and_real_names(self):
        ctx = session()
        seen = []
        def request(_self, method, path, body=None, params=None):
            seen.append(params)
            if len(seen) == 1: return [TEMPLATE], {"X-Next-Token":"next"}
            return [TEMPLATE, dict(TEMPLATE, templateID=OLD, names=["another"])], {}
        with patch.object(core.Cloud, "request", request):
            data = core.Cloud(ctx.settings, ctx).templates()
        self.assertEqual(len(data), 2)
        self.assertEqual(seen[1]["nextToken"], "next")
        self.assertEqual(core.template_summary(data[0])["name"], "openclaw-test")

    def test_only_current_ready_snapshot_is_creatable(self):
        ctx=session();cloud=core.Cloud(ctx.settings,ctx)
        with patch.object(cloud,"templates",return_value=[TEMPLATE]):
            self.assertEqual(cloud.chosen_build(TID,BID)["templateID"],TID)
            with self.assertRaises(ValueError): cloud.chosen_build(TID,OLD)

    def test_wrong_gateway_is_rejected_before_creation(self):
        ctx=session();cloud=core.Cloud(ctx.settings,ctx)
        with patch.object(cloud,"templates",return_value=[dict(TEMPLATE,gatewayID=OLD)]):
            with self.assertRaisesRegex(ValueError,"其他网关"): cloud.chosen_build(TID,BID)

    def test_build_calls_and_status_poll(self):
        ctx=session();cfg=core.build_config({"image":core.DEFAULTS["image"],"arch":"arm64"},ctx.settings)
        job=core.Job(ctx,"build",cfg)
        cloud=SimpleNamespace(templates=lambda:[], request=lambda *args:({"templateID":TID,"buildID":BID},{}),
                              status=lambda *args:{"status":"ready","logEntries":[{"message":"ready"}]})
        with patch.object(cloud,"request",wraps=cloud.request) as request:
            core.work_build(job,cloud,cfg)
        self.assertEqual(request.call_args_list[0].args[:2],("POST","/v3/templates"))
        self.assertEqual(request.call_args_list[0].args[2]["arch"],"arm64")
        self.assertNotIn("arch",request.call_args_list[1].args[2])
        self.assertEqual(request.call_args_list[1].args[1],f"/v2/templates/{TID}/builds/{BID}")
        self.assertEqual(job.result["status"],"ready")

    def test_invalid_template_architecture_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "CPU 架构"):
            core.build_config({"image": core.DEFAULTS["image"], "arch": "mips"}, session().settings)

    def test_duplicate_template_is_not_overwritten(self):
        ctx=session();cfg=core.build_config({"image":core.DEFAULTS["image"],"name":"openclaw-test"},ctx.settings)
        cloud=SimpleNamespace(templates=lambda:[TEMPLATE])
        with self.assertRaisesRegex(ValueError,"名称已存在"):
            core.work_build(core.Job(ctx,"build",cfg),cloud,cfg)

    def test_job_duplicate_submission_blocked(self):
        ctx=session()
        core.prepare_job(ctx,"tti",tti_config())
        with self.assertRaisesRegex(ValueError,"任务进行中"):
            core.prepare_job(ctx,"tti",tti_config())

    def test_cleanup_failure_stops_batch_and_persists_failed_rows(self):
        ctx=session();cfg=tti_config();job=core.Job(ctx,"tti",cfg)
        row=dict.fromkeys(core.CSV_FIELDS,"")
        row.update(round=1,status="failed",error="application failed",sandbox_id=SID,cleanup_error="cleanup failed")
        with tempfile.TemporaryDirectory() as folder, patch.object(core,"RESULTS",Path(folder)), patch.object(core,"warmup_sync"), patch.object(core,"tti_round",return_value=row) as one:
            with self.assertRaisesRegex(RuntimeError,"清理失败"): core.work_tti(job,FakeCloud(ctx),cfg)
            self.assertEqual(one.call_count,1)
            with (Path(folder)/f"tti_{job.id}.csv").open(encoding="utf-8-sig") as stream:
                saved=list(csv.DictReader(stream))
            self.assertEqual(saved[0]["status"],"failed")

    def test_statistics_failure_denominator_and_small_sample_p95(self):
        rows=[{"openclaw_ready_status":"success","tti_total_ms":10,"cleanup_error":""},{"status":"failed","tti_ms":"","cleanup_error":""}]
        result=core.statistics_for(rows)
        self.assertEqual(result["success_rate"],50)
        self.assertEqual(result["mean"],10)
        self.assertIsNone(result["p95"])
        rows=[{"openclaw_ready_status":"success","tti_total_ms":i,"cleanup_error":""} for i in range(1,21)]
        self.assertEqual(core.statistics_for(rows)["p95"],19)

    def test_report_secrets_and_html_escaped(self):
        ctx=session();ctx.remember("traffic-private-token")
        job=core.Job(ctx,"tti",tti_config());job.status="failed"
        row=dict.fromkeys(core.CSV_FIELDS,"")
        row.update(round=1,status="failed",error=KEY+" <script>alert(1)</script> traffic-private-token")
        job.rows.append(row)
        for report in (core.report_markdown(job),core.report_csv(job),core.report_html(job)):
            self.assertNotIn(KEY,report)
            self.assertNotIn("traffic-private-token",report)
        self.assertNotIn("<script>",core.report_html(job))
        self.assertIn("未包含",core.report_markdown(job))

    def test_round_timings_in_reports_have_two_decimal_places(self):
        ctx = session()
        job = core.Job(ctx, "tti", tti_config())
        row = dict.fromkeys(core.CSV_FIELDS, "")
        row.update(round=1, status="success", create_ms=12, envd_ms=None,
                   app_ready_ms=0, tti_total_ms=12.004, sandbox_id=SID)
        job.rows.append(row)
        self.assertIn("| 1 | success | 12.00 | — | 0.00 | 12.00 |", core.report_markdown(job))
        html = core.report_html(job)
        self.assertIn("<td>12.00</td><td>—</td><td>0.00</td><td>12.00</td>", html)
        self.assertIn("<b>12.00 ms</b>", html)
        detail = next(csv.DictReader(io.StringIO(core.report_detail_csv(job).lstrip("﻿"))))
        self.assertEqual(detail["tti_total_ms"], "12.004")

    def test_no_secret_in_settings_repr_or_job_public(self):
        ctx=session()
        self.assertNotIn(KEY,repr(ctx.settings))
        job=core.Job(ctx,"tti",{"api_key":KEY,"nested":{"OPENAI_API_KEY":"hidden"}})
        self.assertNotIn("hidden",json.dumps(job.public()))

    def manual_sdk(self):
        return SimpleNamespace(sandbox_id=SID,traffic_access_token="manual-traffic-token",
                               _envd_access_token="manual-envd-token",kill=Mock(),is_running=Mock(return_value=True))

    def test_transient_envd_500_retries_check_without_recreating(self):
        ctx=session();job=core.Job(ctx,"sandbox",dict(template_id=TID,build_id=BID,timeout=1800));sdk=self.manual_sdk()
        sdk.is_running.side_effect=[RuntimeError("500: Failed to connect to upstream cluster"),True]
        job.cancel.wait=Mock(return_value=False)
        with patch.object(core.Sandbox,"create",return_value=sdk) as create,patch.object(core,"verify_build",return_value=BID):
            core.work_sandbox(job,FakeCloud(ctx),job.config)
        self.assertEqual(create.call_count,1)
        self.assertEqual(sdk.is_running.call_count,2)
        self.assertEqual(job.result['phase'],'ready')
        sdk.kill.assert_not_called()

    def test_persistent_envd_error_preserves_created_instance_as_pending(self):
        ctx=session();job=core.Job(ctx,"sandbox",dict(template_id=TID,build_id=BID,timeout=1800));sdk=self.manual_sdk()
        sdk.is_running.side_effect=RuntimeError("500: Failed to connect to upstream cluster")
        job.cancel.wait=Mock(return_value=False)
        with patch.object(core.Sandbox,"create",return_value=sdk) as create,patch.object(core,"verify_build",return_value=BID):
            core.work_sandbox(job,FakeCloud(ctx),job.config)
        self.assertEqual(create.call_count,1)
        self.assertEqual(sdk.is_running.call_count,3)
        self.assertEqual(ctx.sandboxes[SID]['state'],'pending')
        self.assertEqual(job.result['sandbox_id'],SID)
        self.assertIn('已创建',job.result['warning'])
        sdk.kill.assert_not_called()

    def test_snapshot_lookup_network_error_does_not_delete_created_instance(self):
        ctx=session();job=core.Job(ctx,"sandbox",dict(template_id=TID,build_id=BID,timeout=1800));sdk=self.manual_sdk()
        with patch.object(core.Sandbox,"create",return_value=sdk),patch.object(core,"verify_build",side_effect=RuntimeError('HTTP 500 upstream')):
            core.work_sandbox(job,FakeCloud(ctx),job.config)
        self.assertEqual(job.result['phase'],'verification_pending')
        self.assertEqual(ctx.sandboxes[SID]['state'],'pending')
        sdk.kill.assert_not_called()

    def test_snapshot_mismatch_still_cleans_wrong_instance(self):
        ctx=session();job=core.Job(ctx,"sandbox",dict(template_id=TID,build_id=BID,timeout=1800));sdk=self.manual_sdk()
        with patch.object(core.Sandbox,"create",return_value=sdk),patch.object(core,"verify_build",side_effect=core.BuildMismatch('wrong build')):
            with self.assertRaises(core.BuildMismatch):core.work_sandbox(job,FakeCloud(ctx),job.config)
        sdk.kill.assert_called_once()

    def test_creation_request_error_is_marked_separately(self):
        ctx=session();job=core.Job(ctx,"sandbox",dict(template_id=TID,build_id=BID,timeout=1800))
        with patch.object(core.Sandbox,"create",side_effect=RuntimeError('500: Failed to connect to upstream cluster')) as create:
            with self.assertRaisesRegex(RuntimeError,'未返回可用实例 ID'):
                core.work_sandbox(job,FakeCloud(ctx),job.config)
        self.assertEqual(create.call_count,1)
        self.assertEqual(job.result['phase'],'create_request_failed')


class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=server.App()
        cls.http=server.make_server(0,cls.app)
        cls.thread=threading.Thread(target=cls.http.serve_forever,daemon=True);cls.thread.start()
        cls.base=f"http://127.0.0.1:{cls.http.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown();cls.http.server_close();cls.app.executor.shutdown(wait=True)

    def setUp(self):
        self.client=httpx.Client(base_url=self.base,timeout=10)
        response=self.client.get("/api/bootstrap")
        self.csrf=response.json()["csrf"]

    def tearDown(self): self.client.close()

    def post(self,path,body):return self.client.post(path,json=body,headers={"X-CSRF-Token":self.csrf})

    def ctx(self): return self.app.sessions[self.client.cookies["as_session"]]

    def test_static_page_assets_and_bootstrap(self):
        for path in ("/","/app.js","/styles.css"):
            response=self.client.get(path);self.assertEqual(response.status_code,200)
        self.assertEqual(self.client.get("/").headers["cache-control"],"no-store")
        self.assertIn("type=\"password\"",self.client.get("/").text)
        self.assertFalse(self.client.get("/api/bootstrap").json()["connection"]["connected"])

    def test_csrf_origin_and_host_validation(self):
        self.assertEqual(self.client.post("/api/connect",json={}).status_code,403)
        self.assertEqual(self.client.post("/api/connect",json={},headers={"X-CSRF-Token":self.csrf,"Origin":"https://other.example"}).status_code,403)
        # 使用原始本地连接，避免 HTTP 客户端/环境代理按伪造 Host 转发请求。
        connection=http.client.HTTPConnection("127.0.0.1",self.http.server_port)
        try:
            connection.request("GET","/api/state",headers={"Host":"attacker.example"})
            self.assertEqual(connection.getresponse().status,403)
        finally:
            connection.close()

    def test_connect_and_list_are_read_only_and_show_true_name(self):
        with patch.object(core.Cloud,"templates",return_value=[TEMPLATE]):
            response=self.post("/api/connect",{"api_key":KEY,"sandbox_url":"https://gateway.example.com","gateway_id":core.DEFAULTS["gateway_id"]})
            self.assertEqual(response.status_code,200)
            self.assertNotIn(KEY,response.text)
            self.assertEqual(response.json()["templates"][0]["name"],"openclaw-test")
            self.assertEqual(self.client.get("/api/templates").json()["templates"][0]["id"],TID)

    def test_snapshot_list_marks_historical_read_only(self):
        self.ctx().settings=core.Settings(KEY, sandbox_url="https://gateway.example.com", gateway_id=core.DEFAULTS["gateway_id"])
        detail={"builds":[{"buildID":BID,"status":"ready"},{"buildID":OLD,"status":"ready"}]}
        with patch.object(core.Cloud,"template",return_value=detail),patch.object(core.Cloud,"templates",return_value=[TEMPLATE]):
            builds=self.client.get(f"/api/templates/{TID}/builds").json()["builds"]
        self.assertTrue(builds[0]["selectable"])
        self.assertFalse(builds[1]["selectable"])

    def test_report_is_scoped_to_browser_session(self):
        ctx=self.ctx();ctx.settings=core.Settings(KEY, sandbox_url="https://gateway.example.com", gateway_id=core.DEFAULTS["gateway_id"]);ctx.remember(KEY)
        job=core.Job(ctx,"tti",tti_config());ctx.jobs[job.id]=job
        response=self.client.get(f"/api/reports/{job.id}.md")
        self.assertEqual(response.status_code,200)
        self.assertIn("attachment",response.headers["content-disposition"])
        self.assertNotIn(KEY,response.text)
        with httpx.Client(base_url=self.base) as other:
            self.assertEqual(other.get(f"/api/reports/{job.id}.md").status_code,404)

    def test_access_secrets_only_returned_on_explicit_action(self):
        ctx=self.ctx();ctx.settings=core.Settings(KEY, sandbox_url="https://gateway.example.com", gateway_id=core.DEFAULTS["gateway_id"])
        sdk=SimpleNamespace(sandbox_id=SID,traffic_access_token="traffic-private-token",_envd_access_token="envd-private-token")
        core.remember_sandbox(ctx,sdk,TID,BID,ctx.settings)
        self.assertNotIn("traffic-private-token",self.client.get("/api/state").text)
        response=self.post(f"/api/sandboxes/{SID}/action",{"action":"access"})
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json()["headers"]["E2b-Traffic-Access-Token"],"traffic-private-token")

    def test_invalid_pair_id_cannot_be_shell_command(self):
        ctx=self.ctx();ctx.settings=core.Settings(KEY, sandbox_url="https://gateway.example.com", gateway_id=core.DEFAULTS["gateway_id"])
        sdk=SimpleNamespace(sandbox_id=SID,traffic_access_token="a",_envd_access_token="b")
        core.remember_sandbox(ctx,sdk,TID,BID,ctx.settings)
        response=self.post(f"/api/sandboxes/{SID}/action",{"action":"pair","request_id":"x; rm -rf /"})
        self.assertEqual(response.status_code,400)

    def test_pending_warning_clears_only_after_envd_recovers(self):
        ctx=self.ctx();ctx.settings=core.Settings(KEY, sandbox_url="https://gateway.example.com", gateway_id=core.DEFAULTS["gateway_id"])
        sdk=SimpleNamespace(sandbox_id=SID,traffic_access_token='a',_envd_access_token='b',is_running=Mock(side_effect=[RuntimeError('500 upstream'),True]))
        row=core.remember_sandbox(ctx,sdk,TID,BID,ctx.settings)
        row.update(state='pending',warning='管理服务暂不可达')
        with patch.object(core.Cloud,'request',return_value=({'state':'running','buildID':BID},{})):
            self.assertEqual(self.post(f'/api/sandboxes/{SID}/action',{'action':'info'}).status_code,200)
            self.assertEqual(row['state'],'pending')
            self.assertTrue(row['warning'])
            self.assertEqual(self.post(f'/api/sandboxes/{SID}/action',{'action':'info'}).status_code,200)
            self.assertEqual(row['state'],'running')
            self.assertFalse(row['warning'])

    def test_invalid_body_and_path_traversal(self):
        self.assertEqual(self.client.get("/../../core.py").status_code,404)
        response=self.client.post("/api/jobs",content="[]",headers={"X-CSRF-Token":self.csrf,"Content-Type":"application/json"})
        self.assertEqual(response.status_code,400)

    def test_cloud_sandbox_query_is_read_only_and_redacts_access_fields(self):
        self.ctx().settings=core.Settings(KEY, sandbox_url="https://gateway.example.com", gateway_id=core.DEFAULTS["gateway_id"])
        first = [{'sandboxID':SID,'templateID':TID,'buildID':BID,'state':'running','envdAccessToken':'do-not-return-this'}]
        second = [{'sandboxID':SID,'state':'paused'}, {'sandboxID':OLD,'state':'running'}]
        with patch.object(core.Cloud, 'request', side_effect=[(first, {'X-Next-Token':'next'}), (second, {})]) as request:
            response = self.client.get('/api/cloud-sandboxes')
        self.assertEqual(response.status_code, 200)
        rows = response.json()['sandboxes']
        self.assertEqual([row['id'] for row in rows], [SID, OLD])
        self.assertEqual(rows[0]['state'], 'paused')
        self.assertNotIn('do-not-return-this', response.text)
        self.assertEqual([call.args for call in request.call_args_list], [('GET', '/v2/sandboxes')] * 2)
        self.assertEqual([call.kwargs['params'] for call in request.call_args_list],
                         [{'limit': 100}, {'limit': 100, 'nextToken': 'next'}])

    def test_end_to_end_local_routes_with_simulated_cloud(self):
        created=[];sdk_instances=[];http_calls=[];cloud_calls=[]
        def request(cloud, method, path, body=None, params=None):
            cloud_calls.append((method,path,body))
            if method=="POST" and path=="/v3/templates":
                created.append(True)
                return {"templateID":TID,"buildID":BID},{}
            if method=="GET" and path.startswith("/sandboxes/"):
                return {"templateID":TID,"buildID":BID,"sandboxID":path.rsplit('/',1)[-1],"state":"running"},{}
            return {},{}
        class SDK:
            def __init__(self):
                self.sandbox_id=str(uuid.uuid4());self.traffic_access_token="integration-traffic-token";self._envd_access_token="integration-envd-token";self.killed=0
                self.commands=SimpleNamespace(run=lambda command,**kwargs:SimpleNamespace(stdout=command.split("'")[1] if command.startswith("printf ") else "remote: "+command,stderr="",exit_code=0))
                self.files=SimpleNamespace(read=lambda *args,**kwargs:json.dumps({"gateway":{"auth":{"token":"integration-app-token"}}}))
            @classmethod
            def create(cls,**kwargs):
                self_outer.assertEqual(kwargs['template'],TID)
                value=cls();sdk_instances.append(value);return value
            def is_running(self,**kwargs):return True
            def kill(self,**kwargs):self.killed+=1
        class HTTP:
            def __init__(self,*args,**kwargs):pass
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def close(self):pass
            def get(self,url,headers,timeout):
                self_outer.assertEqual(url, 'https://gateway.example.com/ready')
                self_outer.assertEqual(headers['E2b-Sandbox-Port'], '8080')
                http_calls.append(headers['E2b-Sandbox-Id'])
                return httpx.Response(200,json={"ok":True})
        self_outer=self
        def wait_for_job(jid):
            for _ in range(100):
                data=self.client.get('/api/state').json()
                job=next(j for j in data['jobs'] if j['id']==jid)
                if job['status'] not in ('queued','running','cancelling'):return job
                time.sleep(.01)
            self.fail('任务没有结束')
        with tempfile.TemporaryDirectory() as folder,patch.object(core,'RESULTS',Path(folder)),patch.object(core,'Sandbox',SDK),patch.object(core.Cloud,'request',request),patch.object(core.Cloud,'templates',side_effect=lambda:[TEMPLATE] if created else []),patch.object(core.Cloud,'status',return_value={"status":"ready","logEntries":[]}),patch.object(core.Cloud,'template',return_value={"builds":[{"buildID":BID,"status":"ready"}]}):
            self.assertEqual(self.post('/api/connect',{"api_key":KEY,"sandbox_url":"https://gateway.example.com","gateway_id":core.DEFAULTS["gateway_id"]}).status_code,200)
            result=self.post('/api/jobs',{"kind":"build","config":{"image":core.DEFAULTS['image'],"name":"openclaw-integration"}})
            self.assertEqual(result.status_code,202)
            built=wait_for_job(result.json()['job']['id'])
            self.assertEqual(built['status'],'succeeded',built.get('error'))
            self.assertEqual(built['result']['build_id'],BID)
            snapshots=self.client.get(f'/api/templates/{TID}/builds').json()['builds']
            self.assertTrue(snapshots[0]['selectable'])
            result=self.post('/api/jobs',{"kind":"sandbox","config":{"template_id":TID,"build_id":BID}})
            manual=wait_for_job(result.json()['job']['id'])
            self.assertEqual(manual['status'],'succeeded',manual.get('error'))
            sid=manual['result']['sandbox_id']
            self.assertEqual(self.post(f'/api/sandboxes/{sid}/action',{"action":"command","command":"id"}).json()['stdout'],'remote: id')
            self.assertEqual(self.post(f'/api/sandboxes/{sid}/action',{"action":"gateway_token"}).json()['gateway_token'],'integration-app-token')
            self.assertEqual(self.post(f'/api/sandboxes/{sid}/action',{"action":"pair","request_id":OLD}).json()['exit_code'],0)
            with patch.object(core.httpx,'Client',HTTP),patch.object(core,'ApplicationHTTP',HTTP), patch.object(core, 'health_get', side_effect=lambda url, headers, timeout: HTTP.__new__(HTTP).get(url, headers, timeout)):
                result=self.post('/api/jobs',{"kind":"tti","config":tti_config(runs=5,mode="parallel",concurrency=2,app_port=8080,health_path="/ready")})
                measured=wait_for_job(result.json()['job']['id'])
            self.assertEqual(measured['status'],'succeeded',measured.get('error'))
            self.assertEqual(measured['stats']['success'],5)
            self.assertEqual(len(set(http_calls)), 7)
            self.assertEqual([b["planned_concurrency"] for b in measured["result"]["batches"]], [2, 2, 1])
            warmup = measured["result"]["warmup"]
            self.assertEqual(warmup["status"], "success")
            self.assertEqual(warmup["cleaned_count"], 2)
            self.assertEqual(warmup["envd_success_count"], 0)
            self.assertEqual(set(http_calls[:2]), set(warmup["sandbox_ids"]))
            self.assertEqual([s.killed for s in sdk_instances], [0] + [1] * 7)
            self.assertFalse(set(warmup["sandbox_ids"]) & {r["sandbox_id"] for r in measured["rows"]})
            self.assertTrue(all(r["command_attempts"] == 0 and r["health_attempts"] == 1 for r in measured["rows"]))
            reports = {}
            for ext in ("csv", "summary.csv", "details.csv", "md", "html"):
                report = self.client.get(f"/api/reports/{measured['id']}.{ext}")
                self.assertEqual(report.status_code, 200)
                self.assertNotIn(KEY, report.text)
                self.assertNotIn("integration-traffic-token", report.text)
                self.assertNotIn("integration-app-token", report.text)
                reports[ext] = report.text
            self.assertEqual(reports["csv"], reports["summary.csv"])
            self.assertIn("到 `/ready` 首次 HTTP 200", reports["md"])
            self.assertIn("至 <code>/ready</code> 首次 HTTP 200", reports["html"])
            self.assertTrue(any("→ /ready 首次" in log["message"] for log in measured["logs"]))
            summary = {r["metric"]: r for r in csv.DictReader(io.StringIO(reports["summary.csv"].lstrip("\ufeff")))}
            self.assertEqual(set(summary), {"create", "healthz_wait", "e2e_measured"})
            self.assertTrue(all(r["Count"] == r["Valid_Count"] == "5" for r in summary.values()))
            for row in summary.values():
                for key in ("Min", "P50", "P99", "Max", "Mean"):
                    self.assertRegex(row[key], r"^\d+\.\d{2}$")
            self.assertIn(f"<td>{summary['create']['Mean']}</td>", reports["html"])
            self.assertIn("|" + "|".join(summary["create"][key] for key in core.SUMMARY_FIELDS) + "|", reports["md"])
            details = list(csv.DictReader(io.StringIO(reports["details.csv"].lstrip("\ufeff"))))
            self.assertEqual([r["sandbox_id"] for r in details], [r["sandbox_id"] for r in measured["rows"]])
            for format in ("html", "md"):
                self.assertNotIn("envd / ms", reports[format])
                self.assertNotIn("命令成功率", reports[format])
                self.assertNotIn("envd_success_count", reports[format])
                self.assertNotIn("envd_ms", reports[format])
            self.assertNotIn("envd_ms", details[0])
            self.assertNotIn("command_attempts", details[0])
            for row in details:
                self.assertEqual(row["app_ready_ms"], row["openclaw_ready_ms"])
                self.assertAlmostEqual(float(row["tti_total_ms"]), float(row["create_ms"]) + float(row["app_ready_ms"]))
            self.assertEqual(self.post(f'/api/sandboxes/{sid}/action',{"action":"delete"}).status_code,200)
            self.assertEqual(sdk_instances[0].killed,1)
            self.assertIn(('POST',f'/v2/templates/{TID}/builds/{BID}'),[(m,p) for m,p,_ in cloud_calls])


if __name__ == "__main__": unittest.main()
