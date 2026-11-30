"""Actual localhost HTTP/1.1: client pooling, wall budgets and closure."""
import asyncio,threading,time,unittest
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
import httpx
from batch_common import ApplicationHTTP,bounded_health_get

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
                events.append((self.client_address,self.headers.get("X-Identity"),time.perf_counter()))
                if self.path=="/slow":time.sleep(.1)
                self.send_response(200);self.send_header("Content-Length","2");self.end_headers()
                try:self.wfile.write(b"{}")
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
