"""Deterministic Fake SDK integration. No production credentials or cloud requests."""
import asyncio, csv, io, json, tempfile, threading, time, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import core, batch_async
from test_platform import session, tti_config, FakeCloud, BID

EVIDENCE=[]
class BatchV2(unittest.TestCase):
    def exercise(self,engine="thread_pool",fault=None,strategy="health_job_pool",diagnostic="none",cancel=None,workers=2):
        ctx=session();cfg=tti_config(runs=3*workers,mode="parallel",concurrency=workers,execution_engine=engine,
            connection_strategy=strategy,batch_interval_seconds=.012,health_max_attempts=2,poll_interval=.001,
            diagnostic=diagnostic,diagnostic_delay=.01,recovery_enabled=True,ready_timeout=.15)
        if diagnostic in ("parallel_delay","serial_create"):cfg["runs"]=2
        job=core.Job(ctx,"tti",cfg);cloud=FakeCloud(ctx);events=[];clients=[];lock=threading.Lock();seq=[0]
        original_sleep=asyncio.sleep
        original_wait=job.cancel.wait
        async def controlled_sleep(seconds):
            if cancel=="interval" and job.result.get("batches"):
                job.cancel.set()
                return await original_sleep(0)
            return await original_sleep(seconds)
        def controlled_wait(seconds=None):
            if cancel=="interval" and job.result.get("batches") and seconds is not None and 0 < seconds <= cfg["batch_interval_seconds"]:
                job.cancel.set()
            return original_wait(seconds)
        job.cancel.wait=controlled_wait
        def event(kind,n):
            with lock:events.append((kind,n,time.perf_counter()))
        def allocated():
            with lock:seq[0]+=1;n=seq[0]
            event("create",n)
            if cancel=="create":job.cancel.set()
            if fault=="create_timeout" and n==1:raise TimeoutError("fake create timeout")
            return n
        def result(sdk,cmd):
            sdk.calls+=1;event("command",sdk.n)
            if cancel=="command":job.cancel.set()
            if fault in ("command_timeout","upstream") and sdk.n==1 and sdk.calls==1:
                if fault=="upstream":raise RuntimeError("Failed to connect to upstream cluster")
                raise TimeoutError("fake command timeout")
            return SimpleNamespace(exit_code=0,stdout=cmd.split("'")[1])
        def killed(sdk):
            event("cleanup",sdk.n)
            if cancel=="cleanup":job.cancel.set()
            if fault=="cleanup" and sdk.n==1:raise RuntimeError("fake cleanup failure")
        class SyncSDK:
            @classmethod
            def create(cls,**kw):
                obj=cls();obj.n=allocated();obj.sandbox_id=str(obj.n);obj.calls=0
                obj.traffic_access_token="fake-traffic-"+str(obj.n);obj._envd_access_token="fake-envd-"+str(obj.n)
                obj.commands=SimpleNamespace(run=obj.command);return obj
            def command(self,cmd,**kw):
                time.sleep(.006 if self.n%2 else .001)
                return result(self,cmd)
            def kill(self,**kw):killed(self)
        class AsyncSDK(SyncSDK):
            @classmethod
            async def create(cls,**kw):return super().create(**kw)
            async def command(self,cmd,**kw):
                await asyncio.sleep(.006 if self.n%2 else .001)
                return result(self,cmd)
            async def kill(self,**kw):killed(self)
        def response(url,headers):
            if "/sandboxes/" not in url:
                n=int(headers["E2b-Sandbox-Id"])
                self.assertEqual(headers["E2b-Traffic-Access-Token"],"fake-traffic-"+str(n))
                event("health",n)
                if cancel=="health":job.cancel.set()
                if fault=="health_502":return SimpleNamespace(status_code=502)
            return SimpleNamespace(status_code=200,json=lambda:{"ok":fault!="health","buildID":BID},raise_for_status=lambda:None)
        class Client:
            def __init__(self,*args,**kw):self.closed=False;self.used=False;self.pool=bool(args) or "limits" in kw;clients.append(self)
            def __enter__(self):return self
            def __exit__(self,*a):self.close()
            def close(self):self.closed=True
            def get(self,url,headers,timeout):
                self.used=True;return response(url,headers)
        class AsyncClient(Client):
            async def __aenter__(self):return self
            async def __aexit__(self,*a):self.close()
            async def get(self,url,headers,timeout):
                self.used=True;return response(url,headers)
        with tempfile.TemporaryDirectory() as d,patch.object(batch_async.asyncio,"sleep",controlled_sleep),patch.object(core,"RESULTS",Path(d)),patch.object(core,"warmup_sync"),patch.object(batch_async,"warmup"),patch.object(core,"Sandbox",SyncSDK),patch.object(batch_async,"AsyncSandbox",AsyncSDK),patch.object(core,"ApplicationHTTP",Client),patch.object(core.httpx,"Client",Client),patch.object(core.httpx,"AsyncClient",AsyncClient),patch.object(core,"health_get",side_effect=lambda url,headers,timeout:response(url,headers)),patch.object(core,"verify_build",return_value=BID),patch.object(cloud,"chosen_build",wraps=cloud.chosen_build) as preflight:
            try:core.work_tti(job,cloud,cfg)
            except (RuntimeError,core.Cancelled):pass
            self.assertEqual(preflight.call_count,1)
        self.assertTrue(all(c.closed for c in clients))
        for batch in job.result.get("batches",[]):
            self.assertLessEqual(batch["measurements_finished_monotonic"],batch["cleanup_started_monotonic"])
            group=[r for r in job.rows if r["round_id"]==batch["round_id"]]
            self.assertTrue(all(r["measurement_finished_monotonic"]<=batch["cleanup_started_monotonic"] for r in group))
            if batch["next_batch_started_monotonic"] is not None:
                self.assertGreaterEqual(batch["next_batch_started_monotonic"]-batch["cleanup_finished_monotonic"],.012)
        return job,events,clients

    def test_sync_three_batches(self):
        job,events,_=self.exercise(workers=5);self.assertEqual(len(job.rows),15);self.assertEqual(core.statistics_for(job.rows)["success"],15)
        EVIDENCE.append(dict(engine="thread_pool",batches=job.result["batches"],events=events))
    def test_async_three_batches(self):
        job,events,_=self.exercise("async_io",workers=5);self.assertEqual(len(job.rows),15);self.assertEqual(core.statistics_for(job.rows)["success"],15)
        EVIDENCE.append(dict(engine="async_io",batches=job.result["batches"],events=events))
    def test_cleanup_failure_stops_both(self):
        for engine in ("thread_pool","async_io"):
            with self.subTest(engine=engine):
                job,events,_=self.exercise(engine,fault="cleanup")
                self.assertEqual(len(job.rows),2);self.assertEqual(sum(e[0]=="cleanup" for e in events),2)
                self.assertTrue(any(r["resource_state"]=="CLEANUP_FAILED" for r in job.rows))
    def test_unknown_create_outcome(self):
        for engine in ("thread_pool","async_io"):
            job,events,_=self.exercise(engine,fault="create_timeout")
            self.assertEqual(len(job.rows),6)
            self.assertEqual(sum(r["resource_state"]=="UNKNOWN_RESOURCE_STATE" for r in job.rows),1)
            self.assertEqual(sum(e[0]=="create" for e in events),6)
            self.assertEqual(sum(e[0]=="cleanup" for e in events),5)
    def test_command_timeout_and_health_failure(self):
        for engine in ("thread_pool","async_io"):
            job, _, _ = self.exercise(engine, fault="command_timeout")
            self.assertEqual(core.statistics_for(job.rows)["success"], 6)
            self.assertEqual(sum(r["sandbox_status"] == "success" for r in job.rows), 5)

            job, _, _ = self.exercise(engine, fault="health_502")
            self.assertEqual(core.statistics_for(job.rows)["success"], 0)
            self.assertTrue(all(r["sandbox_status"] == "success" for r in job.rows))
            self.assertTrue(all(r["openclaw_ready_status"] == "failed" for r in job.rows))
            self.assertTrue(all("HTTP 502" in r["error"] for r in job.rows))
    def test_multistage_cancellation(self):
        for engine in ("thread_pool","async_io"):
            for stage in ("create","command","health","cleanup"):
                with self.subTest(engine=engine,stage=stage):
                    job,events,_=self.exercise(engine,cancel=stage)
                    self.assertEqual(len(job.result["batches"]),1)
                    self.assertEqual(sum(e[0]=="create" for e in events),sum(e[0]=="cleanup" for e in events))
                    if stage=="command":self.assertTrue(any(r["sandbox_status"]=="success" for r in job.rows))
    def test_pool_strategies(self):
        for engine in ("thread_pool","async_io"):
            for strategy in ("health_job_pool","health_per_batch"):
                job,_,clients=self.exercise(engine,strategy=strategy)
                used=[c for c in clients if type(c).__name__==("AsyncClient" if engine=="async_io" else "Client")]
                self.assertEqual(sum(c.pool for c in used),1 if strategy=="health_job_pool" else 3)
                self.assertTrue(all(c.closed for c in used));self.assertEqual(len(job.rows),6)
    def test_async_diagnostics(self):
        for diagnostic in ("parallel_delay","serial_create","wave_burst"):
            job,_,_=self.exercise("async_io",diagnostic=diagnostic)
            self.assertTrue(all(r["experiment"]==diagnostic for r in job.rows))
            self.assertTrue(all(r["execution_engine"]=="async_io" for r in job.rows))
            if diagnostic=="parallel_delay":self.assertTrue(all(r["diagnostic_wait_ms"]>=10 for r in job.rows))
    def test_async_recovery_preserves_first_failure(self):
        job,_,_=self.exercise("async_io",fault="upstream",diagnostic="wave_burst")
        row=next(r for r in job.rows if r["sandbox_id"]=="1")
        self.assertTrue(row["recovery_success"]);self.assertEqual(row["sandbox_status"],"failed");self.assertEqual(row["sandbox_tti_ms"],"")
    def test_percentile_vectors_and_export(self):
        for values,expected in (([],None),([7],7),([4]*100,4),(list(range(1,11)),10),(list(range(1,101)),99),(list(range(1,1001)),990),([1]*99+[999999],1)):
            rows=[dict(round=i+1,status="success",openclaw_ready_status="success",tti_total_ms=v,target_build_valid=True) for i,v in enumerate(values)]
            self.assertEqual(core.statistics_for(rows)["p99"],expected)
            rows.append(dict(status="failed",sandbox_status="failed",sandbox_tti_ms=9999999,exception_type="TimeoutError"))
            self.assertEqual(core.statistics_for(rows)["p99"],expected)
        job,_,_=self.exercise("async_io")
        self.assertIn("P99",core.report_markdown(job));self.assertIn("P99",core.report_html(job))
        data=list(csv.DictReader(io.StringIO(core.report_detail_csv(job).lstrip("\ufeff"))));self.assertIn("p99",data[0]["batch_metrics"]);self.assertEqual(float(data[0]["overall_p99_ms"]),core.statistics_for(job.rows)["p99"])
    def test_legacy_raw_rows(self):
        self.assertIsNone(core.statistics_for([dict(sandbox_status="success", sandbox_tti_ms=17)])["p99"])
        self.assertIsNone(core.statistics_for([])["p99"])
        stats = core.statistics_for([dict(openclaw_ready_status="success")])
        self.assertIsNone(stats["p99"])
        self.assertEqual(stats["missing_valid_samples"], 1)

    def test_interval_cancellation(self):
        for engine in ("thread_pool","async_io"):
            job,events,_=self.exercise(engine,cancel="interval")
            self.assertEqual(len(job.rows),2)
            self.assertEqual(sum(e[0]=="create" for e in events),2)
    def test_cancel_before_barrier(self):
        for engine in ("thread_pool","async_io"):
            ctx=session();cfg=tti_config(runs=2,mode="parallel",concurrency=2,execution_engine=engine)
            job=core.Job(ctx,"tti",cfg);job.cancel.set()
            with tempfile.TemporaryDirectory() as d,patch.object(core,"RESULTS",Path(d)),patch.object(core.Sandbox,"create") as sync,patch.object(batch_async.AsyncSandbox,"create") as async_create:
                with self.assertRaises(core.Cancelled):core.work_tti(job,FakeCloud(ctx),cfg)
                sync.assert_not_called();async_create.assert_not_called()
    def test_async_broken_barrier_no_create(self):
        class Broken:
            def __init__(self,*a):pass
            async def wait(self):raise RuntimeError("fake barrier broken")
            async def abort(self):pass
        with patch.object(batch_async.asyncio,"Barrier",Broken):
            job,events,_=self.exercise("async_io")
        self.assertEqual(events,[]);self.assertTrue(all(r["failure_stage"]=="barrier" for r in job.rows))
    def test_shared_timing_validation(self):
        from batch_common import validate_command
        good=SimpleNamespace(exit_code=0,stdout="marker")
        validate_command(good,"marker",10,10)
        with self.assertRaises(TimeoutError):validate_command(good,"marker",10.001,10)
        with self.assertRaises(RuntimeError):validate_command(SimpleNamespace(exit_code=1,stdout="marker"),"marker",9,10)
        with self.assertRaises(RuntimeError):validate_command(good,"other",9,10)
    def test_global_p99_not_average_of_batches(self):
        rows=[dict(openclaw_ready_status="success",tti_total_ms=1,cleanup_error="") for _ in range(99)]
        rows.append(dict(openclaw_ready_status="success",tti_total_ms=1000,cleanup_error=""))
        self.assertEqual(core.statistics_for(rows)["p99"],1)
        self.assertNotEqual(core.statistics_for(rows)["p99"],(core.statistics_for(rows[:99])["p99"]+core.statistics_for(rows[99:])["p99"])/2)

    def test_external_async_cancellation_drains_owned_resources(self):
        for stage in ("create","command","health","cleanup"):
            with self.subTest(stage=stage):
                async def scenario():
                    reached=asyncio.Event();release=asyncio.Event();created=[];killed=[];clients=[]
                    ctx=session();cfg=tti_config(runs=4,mode="parallel",concurrency=2,batch_interval_seconds=0)
                    job=core.Job(ctx,"tti",cfg)
                    async def hold(where):
                        if stage==where:reached.set();await release.wait()
                    class SDK:
                        @classmethod
                        async def create(cls,**kw):
                            obj=cls();obj.sandbox_id=str(len(created)+1);created.append(obj.sandbox_id)
                            obj.traffic_access_token="fake";obj._envd_access_token="fake";obj.commands=SimpleNamespace(run=obj.command)
                            await hold("create");return obj
                        async def command(self,cmd,**kw):
                            await hold("command");return SimpleNamespace(exit_code=0,stdout=cmd.split("'")[1])
                        async def kill(self,**kw):await hold("cleanup");killed.append(self.sandbox_id)
                    class Client:
                        def __init__(self,**kw):self.closed=False;clients.append(self)
                        async def __aenter__(self):return self
                        async def __aexit__(self,*a):self.closed=True
                        async def get(self,url,**kw):
                            if "/sandboxes/" not in url:await hold("health")
                            return SimpleNamespace(status_code=200,json=lambda:{"ok":True,"buildID":BID},raise_for_status=lambda:None)
                    with tempfile.TemporaryDirectory() as d,patch.object(core,"RESULTS",Path(d)),patch.object(batch_async,"warmup"),patch.object(batch_async,"AsyncSandbox",SDK),patch.object(batch_async.httpx,"AsyncClient",Client):
                        runner=asyncio.create_task(batch_async.run(job,FakeCloud(ctx),cfg))
                        await asyncio.wait_for(reached.wait(),2)
                        runner.cancel();await asyncio.sleep(0);release.set()
                        with self.assertRaises(core.Cancelled):await runner
                    self.assertEqual(len(created),2);self.assertCountEqual(killed,created)
                    self.assertTrue(all(c.closed for c in clients))
                    self.assertEqual([t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()],[])
                asyncio.run(scenario())
    def test_async_warmup_cancellation_drains_creation_and_cleans_up(self):
        async def scenario():
            ctx = session()
            cfg = tti_config(mode="parallel", concurrency=3)
            job = core.Job(ctx, "tti", cfg)
            create_started = asyncio.Event()
            create_release = asyncio.Event()
            killed = []
            started = []

            async def create(**opts):
                sid = f"warmup-{len(started) + 1}"
                started.append(sid)
                if len(started) == 3:
                    create_started.set()
                await create_release.wait()

                async def kill(**options):
                    killed.append((sid, options["request_timeout"]))

                return SimpleNamespace(sandbox_id=sid, traffic_access_token="fake",
                                       _envd_access_token="fake", kill=kill)

            class Client:
                def __init__(self, **kw): pass
                async def __aenter__(self): return self
                async def __aexit__(self, *args): pass
                async def get(self, url, **kw):
                    if "/sandboxes/" not in url:
                        raise AssertionError("Cancel should skip the health probe")
                    return SimpleNamespace(json=lambda: {"buildID": BID}, raise_for_status=lambda: None)

            with tempfile.TemporaryDirectory() as tmp, patch.object(core, "RESULTS", Path(tmp)), \
                 patch.object(batch_async.AsyncSandbox, "create", side_effect=create), \
                 patch.object(batch_async.httpx, "AsyncClient", Client):
                warmup = asyncio.create_task(batch_async.run(job, FakeCloud(ctx), cfg))
                await asyncio.wait_for(create_started.wait(), timeout=1)
                warmup.cancel()
                await asyncio.sleep(0)
                create_release.set()
                with self.assertRaises(core.Cancelled):
                    await asyncio.wait_for(warmup, timeout=1)

            self.assertCountEqual(killed, [(sid, 15) for sid in started])
            self.assertEqual(job.result["warmup"]["status"], "cancelled")
            self.assertEqual(job.result["warmup"]["cleaned_count"], 3)
            self.assertEqual(job.rows, [])

        asyncio.run(scenario())

    def test_async_exact_measurement_boundaries(self):
        from test_platform import Clock
        clock=Clock();ctx=session();cfg=tti_config(runs=1,concurrency=1,batch_interval_seconds=0)
        job=core.Job(ctx,"tti",cfg)
        class SDK:
            @classmethod
            async def create(cls,**kw):
                clock.value+=.2
                obj=cls();obj.sandbox_id="1";obj.traffic_access_token="fake";obj._envd_access_token="fake";obj.commands=SimpleNamespace(run=obj.command);return obj
            async def command(self,cmd,**kw):return SimpleNamespace(exit_code=0,stdout=cmd.split("'")[1])
            async def kill(self,**kw):clock.value+=100
        class Client:
            def __init__(self,**kw):clock.value+=4
            async def __aenter__(self):return self
            async def __aexit__(self,*a):pass
            async def get(self,url,**kw):
                clock.value+=7 if "/sandboxes/" in url else .1
                return SimpleNamespace(status_code=200,json=lambda:{"ok":True,"buildID":BID},raise_for_status=lambda:None)
        with tempfile.TemporaryDirectory() as d,patch.object(core,"RESULTS",Path(d)),patch.object(batch_async,"AsyncSandbox",SDK),patch.object(batch_async.httpx,"AsyncClient",Client),patch.object(batch_async,"time",clock):
            asyncio.run(batch_async.run(job,FakeCloud(ctx),cfg))
        row = job.rows[0]
        self.assertAlmostEqual(row["create_ms"], 200)
        self.assertAlmostEqual(row["app_ready_ms"], 100)
        self.assertAlmostEqual(row["tti_total_ms"], 300)
        self.assertAlmostEqual(row["envd_ms"], 0)
        self.assertAlmostEqual(row["sandbox_tti_ms"], 200)
        self.assertAlmostEqual(row["openclaw_ready_ms"], 100)
        # Same exact expectations as sync test_platform.MeasurementTests.

    def test_backend_rejects_inert_strategy_and_invalid_diagnostic(self):
        with self.assertRaises(ValueError):core.prepare_job(session(),"tti",tti_config(execution_engine="async_io",connection_strategy="sdk_managed"))
        for engine in ("thread_pool","async_io"):
            with self.assertRaises(ValueError):core.prepare_job(session(),"tti",tti_config(rounds=3,mode="parallel",concurrency=2,diagnostic="parallel_delay",execution_engine=engine))
