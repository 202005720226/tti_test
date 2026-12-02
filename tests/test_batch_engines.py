import unittest,tempfile,time,threading,json,asyncio
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import core,batch_async
from test_platform import session,tti_config,FakeCloud,BID

class BatchTests(unittest.TestCase):
    def test_p99(self):
        self.assertIsNone(core.statistics_for([])["p99"])
        rows=[dict(openclaw_ready_status="success",tti_total_ms=i,target_build_valid=True,cleanup_error="") for i in range(1,101)]
        self.assertEqual(core.statistics_for(rows)["p99"],99)
        self.assertEqual(core.statistics_for(rows[:1])["p99"],1)
        rows.append(dict(status="failed",sandbox_status="failed",sandbox_tti_ms=999,cleanup_error="",exception_type="TimeoutError"))
        stats=core.statistics_for(rows);self.assertEqual(stats["p99"],99);self.assertEqual(stats["timeout_count"],1)
    def test_new_config(self):
        cfg=core.prepare_job(session(),"tti",tti_config(rounds=3,mode="parallel",concurrency=5))[1]
        self.assertEqual((cfg["runs"],cfg["batch_interval_seconds"]),(15,2))
        cfg=core.prepare_job(session(),"tti",tti_config(rounds=3,mode="serial",concurrency=5))[1]
        self.assertEqual((cfg["runs"],cfg["concurrency"]),(3,1))
    def test_batch_isolation_evidence(self):
        cfg=tti_config(runs=15,mode="parallel",concurrency=5,batch_interval_seconds=.03)
        ctx=session();job=core.Job(ctx,"tti",cfg);events=[];lock=threading.Lock()
        def one(job,cloud,cfg,n):
            job.wave_barrier.wait(timeout=2)
            with lock:events.append((n,"create",time.perf_counter()))
            time.sleep(.03 if n%5==0 else .003)
            with lock:events.append((n,"cleanup",time.perf_counter()))
            row=dict.fromkeys(core.CSV_FIELDS,"");row.update(round=n,status="success",sandbox_status="success",sandbox_tti_ms=1,target_build_valid=True,sandbox_id=str(n))
            return row
        with tempfile.TemporaryDirectory() as d,patch.object(core,"RESULTS",Path(d)),patch.object(core,"warmup_sync"),patch.object(core,"tti_round",side_effect=one):
            core.work_tti(job,FakeCloud(ctx),cfg)
        self.assertEqual(len(job.rows),15)
        for batch in (1,2):
            previous=max(t for n,e,t in events if (n-1)//5==batch-1 and e=="cleanup")
            following=min(t for n,e,t in events if (n-1)//5==batch and e=="create")
            self.assertGreaterEqual(following-previous,.03)
        # Evidence from the previous delivery is immutable.
    def test_sync_warmup_drains_batch_after_partial_create_failure(self):
        ctx = session()
        cfg = tti_config(mode="parallel", concurrency=3)
        job = core.Job(ctx, "tti", cfg)
        gate = threading.Barrier(3, timeout=1)
        killed = []

        def create(**opts):
            slot = gate.wait()
            if slot == 0:
                raise TimeoutError("simulated create timeout")
            return SimpleNamespace(
                sandbox_id=str(slot), traffic_access_token="fake", _envd_access_token="fake",
                kill=lambda **kw: killed.append(str(slot)),
                commands=SimpleNamespace(run=lambda cmd, **kw: SimpleNamespace(exit_code=0, stdout=cmd.split("'")[1])),
            )

        with tempfile.TemporaryDirectory() as tmp, patch.object(core, "RESULTS", Path(tmp)), \
             patch.object(core.Sandbox, "create", side_effect=create) as call, \
             patch.object(core, "verify_build", return_value=BID), \
             patch.object(core, "health_get", return_value=SimpleNamespace(status_code=200, json=lambda: {"ok": True})):
            with self.assertRaisesRegex(RuntimeError, "预热创建失败"):
                core.work_tti(job, FakeCloud(ctx), cfg)
        self.assertEqual(call.call_count, 3)
        self.assertCountEqual(killed, ["1", "2"])
        self.assertEqual(job.result["warmup"]["health_success_count"], 2)
        self.assertEqual(job.result["warmup"]["envd_success_count"], 2)
        self.assertEqual(job.result["warmup"]["resource_state"], "UNKNOWN_RESOURCE_STATE")
        self.assertTrue(job.result["warmup"]["cleanup_success"])
        self.assertEqual(job.rows, [])

    def test_async_native_cleanup_and_stats(self):
        ctx=session();cfg=tti_config(runs=15,mode="parallel",concurrency=5,batch_interval_seconds=0)
        job=core.Job(ctx,"tti",cfg);created=[];killed=[]
        warmup_ready = asyncio.Event()

        class SDK:
            @classmethod
            async def create(cls,**kw):
                obj=cls();obj.sandbox_id=str(len(created)+1);created.append(obj.sandbox_id)
                if len(created) == 5:
                    warmup_ready.set()
                if len(created) <= 5:
                    await asyncio.wait_for(warmup_ready.wait(), timeout=1)
                else:
                    self.assertTrue(set(created[:5]).issubset(killed))
                obj.traffic_access_token="fake";obj._envd_access_token="fake";obj.commands=SimpleNamespace(run=obj.command);return obj
            async def command(self,cmd,**kw):return SimpleNamespace(exit_code=0,stdout=cmd.split("'")[1])
            async def kill(self,**kw):killed.append(self.sandbox_id)
        class Client:
            def __init__(self,**kw):pass
            async def __aenter__(self):return self
            async def __aexit__(self,*a):pass
            async def get(self,url,**kw):return SimpleNamespace(status_code=200,json=lambda:{"ok":True,"buildID":BID},raise_for_status=lambda:None)
        with tempfile.TemporaryDirectory() as d,patch.object(core,"RESULTS",Path(d)),patch.object(batch_async,"AsyncSandbox",SDK),patch.object(batch_async.httpx,"AsyncClient",Client):
            asyncio.run(batch_async.run(job,FakeCloud(ctx),cfg))
        self.assertEqual(len(created), 20)
        self.assertCountEqual(created,killed)
        warmup = job.result["warmup"]
        self.assertEqual((warmup["planned_count"], warmup["created_count"], warmup["cleaned_count"]), (5, 5, 5))
        self.assertCountEqual(warmup["sandbox_ids"], created[:5])
        self.assertEqual(warmup["health_success_count"], 5)
        self.assertEqual(warmup["envd_success_count"], 5)
        self.assertTrue(set(created[:5]).isdisjoint(r["sandbox_id"] for r in job.rows))
        self.assertEqual(core.statistics_for(job.rows)["success"],15)

    def test_local_real_http_connection_reuse(self):
        from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
        import httpx
        peers=[];auth=[]
        class Handler(BaseHTTPRequestHandler):
            protocol_version="HTTP/1.1"
            def log_message(self,*a):pass
            def do_GET(self):
                peers.append(self.client_address);auth.append(self.headers.get("X-Test-Identity"))
                self.send_response(200);self.send_header("Content-Length","2");self.end_headers();self.wfile.write(b"{}")
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        async def exercise():
            url="http://127.0.0.1:"+str(server.server_port)
            async with httpx.AsyncClient(trust_env=False) as client:
                await client.get(url,headers={"X-Test-Identity":"sandbox-a"})
                await client.get(url,headers={"X-Test-Identity":"sandbox-b"})
            self.assertTrue(client.is_closed)
            async with httpx.AsyncClient(trust_env=False) as other:await other.get(url)
            self.assertTrue(other.is_closed)
        try:asyncio.run(exercise())
        finally:server.shutdown();server.server_close();thread.join()
        self.assertEqual(peers[0],peers[1]);self.assertNotEqual(peers[1],peers[2]);self.assertEqual(auth[:2],["sandbox-a","sandbox-b"])
