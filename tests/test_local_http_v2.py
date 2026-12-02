"""Actual localhost HTTP/1.1: client pooling, wall budgets and closure."""
import asyncio,threading,time,unittest
import json
import os
import tempfile
import uuid
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import httpx
import batch_async, core
from batch_common import ApplicationHTTP,bounded_health_get
from test_platform import BID, FakeCloud, session, tti_config

class LocalHTTPV2(unittest.TestCase):
    def setUp(self):
        self.events=[];events=self.events
        class Handler(BaseHTTPRequestHandler):
            protocol_version="HTTP/1.1"
            def log_message(self,*a):pass
            def handle(self):
                try:super().handle()
                except (ConnectionAbortedError,ConnectionResetError):pass
            def do_GET(self):
                identity = self.headers.get("X-Identity") or self.headers.get("E2b-Sandbox-Id")
                events.append((self.client_address, identity, time.perf_counter()))
                if self.path=="/slow":time.sleep(.1)
                data = json.dumps({"ok": True, "buildID": BID}).encode()
                self.send_response(200);self.send_header("Content-Length",str(len(data)));self.end_headers()
                try:self.wfile.write(data)
                except (BrokenPipeError,ConnectionResetError,ConnectionAbortedError):pass
        self.server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.url="http://127.0.0.1:"+str(self.server.server_port)
    def tearDown(self):self.server.shutdown();self.server.server_close();self.thread.join()
    def test_sync_adapter_pool_and_shutdown(self):
        pool=ApplicationHTTP(2,trust_env=False)
        try:
            for identity in ("sandbox-a","sandbox-b"):pool.get(self.url,{"X-Identity":identity},1)
        finally:pool.close()
        self.assertTrue(pool.client.is_closed);self.assertFalse(pool.thread.is_alive());self.assertTrue(pool.loop.is_closed())
        other=ApplicationHTTP(2,trust_env=False)
        try:other.get(self.url,{"X-Identity":"sandbox-c"},1)
        finally:other.close()
        self.assertEqual(self.events[0][0],self.events[1][0]);self.assertNotEqual(self.events[1][0],self.events[2][0])
        self.assertEqual([x[1] for x in self.events],["sandbox-a","sandbox-b","sandbox-c"])
    def test_async_pool_reuse_rebuild_and_close(self):
        async def run():
            clients=[]
            for group in (("sandbox-a","sandbox-b"),("sandbox-c",)):
                async with httpx.AsyncClient(trust_env=False) as client:
                    clients.append(client)
                    for identity in group:await bounded_health_get(client,self.url,{"X-Identity":identity},1)
            self.assertTrue(all(c.is_closed for c in clients))
        asyncio.run(run())
        self.assertEqual(self.events[0][0],self.events[1][0]);self.assertNotEqual(self.events[1][0],self.events[2][0])
        self.assertEqual([x[1] for x in self.events],["sandbox-a","sandbox-b","sandbox-c"])
    def test_same_bounded_timeout(self):
        pool=ApplicationHTTP(1,trust_env=False)
        try:
            with self.assertRaises((TimeoutError,httpx.TimeoutException)):pool.get(self.url+"/slow",{},.01)
        finally:pool.close()
        async def run():
            async with httpx.AsyncClient(trust_env=False) as client:
                with self.assertRaises((TimeoutError,httpx.TimeoutException)):
                    await bounded_health_get(client,self.url+"/slow",{},.01)
        asyncio.run(run())
        self.assertFalse(pool.thread.is_alive())


    def test_formal_first_batch_reuses_the_warmup_socket(self):
        for engine in ("thread_pool", "async_io"):
            for strategy in ("health_job_pool", "health_per_batch"):
                with self.subTest(engine=engine, strategy=strategy):
                    ctx = session()
                    ctx.settings.api_url = ctx.settings.sandbox_url = self.url
                    cfg = tti_config(runs=2, concurrency=1, execution_engine=engine,
                                     connection_strategy=strategy, envd_enabled=False)
                    job = core.Job(ctx, "tti", cfg)
                    cloud = FakeCloud(ctx)

                    def sandbox():
                        return SimpleNamespace(
                            sandbox_id=str(uuid.uuid4()), traffic_access_token="fake-traffic",
                            _envd_access_token="fake-envd",
                        )

                    def sync_create(**kwargs):
                        sdk = sandbox()
                        sdk.kill = lambda **kw: True
                        return sdk

                    async def async_create(**kwargs):
                        sdk = sandbox()

                        async def kill(**kw):
                            return True

                        sdk.kill = kill
                        return sdk

                    with tempfile.TemporaryDirectory() as tmp, patch.object(core, "RESULTS", Path(tmp)), \
                         patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}), \
                         patch.object(core.Sandbox, "create", side_effect=sync_create), \
                         patch.object(batch_async.AsyncSandbox, "create", side_effect=async_create):
                        core.work_tti(job, cloud, cfg)

                    warmup = job.result["warmup"]
                    self.assertEqual(warmup["health_success_count"], 1)
                    self.assertEqual(warmup["envd_success_count"], 0)
                    ids = warmup["sandbox_ids"] + [row["sandbox_id"] for row in job.rows]
                    self.assertEqual(len(ids), 3)
                    peers = [peer for peer, sid, _ in self.events if sid in ids]
                    self.assertEqual(len(peers), 3)
                    self.assertEqual(peers[0], peers[1])
                    self.assertEqual(peers[1] == peers[2], strategy == "health_job_pool")
