"""Transport-independent batch evidence and measurement contracts."""
import time
import json

def command_options(timeout):
    return dict(timeout=timeout, user="node", cwd="/home/node", envs={"HOME":"/home/node"})

def validate_command(result, marker, received, deadline):
    if received > deadline: raise TimeoutError("首条命令超过截止时间")
    if result.exit_code != 0 or result.stdout != marker:
        raise RuntimeError("首条命令退出码非零或 stdout 与预期不一致")

def healthy_response(response):
    data = response.json() if response.status_code == 200 else None
    return isinstance(data, dict) and data.get("ok") is True

def finish_batch(job, details, rows, clock):
    details.update(clock)
    details["cleanup_span_ms"]=(clock["cleanup_finished_monotonic"]-clock["cleanup_started_monotonic"])*1000
    starts = [r["create_started_monotonic"] for r in rows if isinstance(r.get("create_started_monotonic"), (int,float))]
    details.update(earliest_create_monotonic=min(starts) if starts else None,
                   latest_create_monotonic=max(starts) if starts else None,
                   request_start_skew_ms=(max(starts)-min(starts))*1000 if starts else None,
                   pool_wait_ms="unavailable", lifecycle_policy="destroy_after_all_measurements",
                   unknown_resources=sum(r.get("resource_state")=="UNKNOWN_RESOURCE_STATE" for r in rows))
    batches=job.result.setdefault("batches", [])
    if batches:
        previous=batches[-1];previous["next_batch_started_monotonic"]=clock.get("batch_started_monotonic")
        for row in job.rows:
            if row.get("round_id")==previous["round_id"]:row["batch_metrics"]=json.dumps(previous)
    details["next_batch_started_monotonic"]=None
    batches.append(details)
    unknown=[r["round"] for r in rows if r.get("resource_state")=="UNKNOWN_RESOURCE_STATE"]
    if unknown: job.result.setdefault("pending_resource_rounds", []).extend(unknown)


async def bounded_health_get(client, url, headers, timeout):
    import asyncio
    return await asyncio.wait_for(client.get(url, headers=headers, timeout=timeout), timeout)

class ApplicationHTTP:
    """Thread engine adapter to the same bounded async health transport.

    One owned event-loop thread per application pool, never one thread per request.
    SDK calls remain on the executor workers; no SDK object is passed to this loop.
    """
    def __init__(self, workers, *, trust_env=True):
        import asyncio, threading, httpx
        self.loop=asyncio.new_event_loop()
        self.client=httpx.AsyncClient(follow_redirects=False, trust_env=trust_env,
            limits=httpx.Limits(max_connections=workers,max_keepalive_connections=workers,keepalive_expiry=30))
        self.thread=threading.Thread(target=self.loop.run_forever,name="tti-health-http",daemon=True)
        self.thread.start()
        self.closed=False
    def get(self,url,headers,timeout):
        import asyncio
        return asyncio.run_coroutine_threadsafe(bounded_health_get(self.client,url,headers,timeout),self.loop).result()
    def close(self):
        import asyncio
        if self.closed:return
        try:asyncio.run_coroutine_threadsafe(self.client.aclose(),self.loop).result()
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join();self.loop.close();self.closed=True
