"""Native AsyncSandbox batch runner; no synchronous SDK calls or to_thread."""
import asyncio
import csv
from contextlib import AsyncExitStack
import json
import math
import time
import uuid
import httpx
from e2b import AsyncSandbox
from batch_common import finish_batch, validate_command, command_options, healthy_response, bounded_health_get

async def _run(job, cloud, config):
    import core as c
    workers=config["concurrency"]
    # Target preflight is outside the measured batch and uses the existing exact contract.
    # Called before entering this coroutine by the caller.
    limits=httpx.Limits(max_connections=workers, max_keepalive_connections=workers, keepalive_expiry=30)
    async def pause(seconds):
        until=time.perf_counter()+max(0,seconds)
        while time.perf_counter()<until:
            job.check_cancel()
            await asyncio.sleep(min(.05, max(0,until-time.perf_counter())))
        job.check_cancel()

    async def wait_gate(gate, timeout):
        waiter=asyncio.create_task(gate.wait());end=time.perf_counter()+timeout
        try:
            while not waiter.done():
                job.check_cancel()
                remaining=end-time.perf_counter()
                if remaining<=0:raise TimeoutError("启动/诊断屏障等待超时")
                await asyncio.wait([waiter],timeout=min(.05,remaining))
            return await waiter
        except BaseException:
            await gate.abort()
            raise
        finally:
            if not waiter.done():waiter.cancel()
            await asyncio.gather(waiter,return_exceptions=True)

    async def recover(sdk, row, failed_at):
        details=[]; row.update(recovery_attempts=0,recovery_success=False)
        deadline=failed_at+6
        for offset in (.2,1.0):
            if job.cancel.is_set(): break
            try: await pause(max(0,failed_at+offset-time.perf_counter()))
            except c.Cancelled: break
            started=time.perf_counter()
            if started>=deadline: break
            marker="RECOVERY_"+uuid.uuid4().hex
            item=dict(at=c.now(),since_failure_ms=(started-failed_at)*1000,sandbox_id=sdk.sandbox_id)
            try:
                result=await sdk.commands.run("printf '"+marker+"'",**command_options(min(2,deadline-started)))
                validate_command(result,marker,time.perf_counter(),min(deadline,started+2))
                item["status"]="success"
                row.update(recovery_success=True,recovery_time_ms=(time.perf_counter()-failed_at)*1000)
            except Exception as exc: item.update(status="failed",error=job.session.clean(str(exc)),exception_type=type(exc).__name__)
            item["duration_ms"]=(time.perf_counter()-started)*1000;details.append(item)
            if row["recovery_success"]:break
        row.update(recovery_attempts=len(details),recovery_details=json.dumps(job.session.clean(details)))

    async def measure_health(sdk,health,start,create_end,deadline,ready):
        row={"status":"failed","error":""}
        ready.set()
        try:
            job.check_cancel();row["openclaw_ready_status"]="failed"
            failures={}
            for attempt in range(config.get("health_max_attempts",60)):
                job.check_cancel();remaining=deadline-time.perf_counter()
                if remaining<=0:break
                row["health_attempts"]=attempt+1
                try:
                    timeout=min(config.get("health_request_timeout",5),remaining)
                    response=await bounded_health_get(health,cloud.settings.sandbox_url+config["health_path"],
                        headers=c.headers_for(sdk,config["app_port"]),timeout=timeout)
                    received=time.perf_counter();row["last_http_status"]=response.status_code
                    if received<=deadline and healthy_response(response):
                        row.update(status="success",openclaw_ready_status="success",application_ready_at=c.now(),
                                   openclaw_ready_ms=(received-start)*1000,tti_ms=(received-start)*1000,
                                   health_ready_monotonic=received,app_ready_ms=(received-create_end)*1000,tti_total_ms=(received-start)*1000)
                        break
                    category=("deadline_exceeded" if received>deadline else "gateway_http" if response.status_code in (502,503,504) else "auth_http" if response.status_code in (401,403) else "application_not_ready" if response.status_code==200 else "http_error")
                    failures[category]=failures.get(category,0)+1
                except (httpx.HTTPError,ValueError,TimeoutError) as exc:
                    category=c.health_failure(exc);failures[category]=failures.get(category,0)+1
                    row["error"]=job.session.clean(str(exc))[:1500]
                row["health_failure_counts"]=json.dumps(failures)
                if attempt+1 < config.get("health_max_attempts",60):
                    await pause(min(config["poll_interval"],max(0,deadline-time.perf_counter())))
            if row["status"]!="success":
                row["health_stop_reason"]="deadline_exceeded" if time.perf_counter()>=deadline else "attempts_exhausted"
                row["error"]=row["health_stop_reason"]
        except (c.Cancelled,asyncio.CancelledError):row.update(status="cancelled",error="用户停止测试")
        except Exception as exc:
            c.trace_failure(job,row,"health",exc);row["error"]=job.session.clean(str(exc))[:1500]
        return row

    async def one(number, gate, health, handles, diagnostic_gate, create_lock, clock):
        row=dict.fromkeys(c.CSV_FIELDS, "")
        row.update(round=number,template_id=config["template_id"],build_id=config["build_id"],status="failed",
                   sandbox_status="not_tested",openclaw_ready_status="not_tested",interactive_status="not_tested",
                   instance_ref=uuid.uuid4().hex,experiment=config.get("diagnostic","none"),command_attempts=0,started_at=c.now(),envd_enabled=config.get("envd_enabled",True))
        sdk=None;phase="barrier";gate_passed=False;start=deadline=create_end=0;health_task=None
        options=dict(cloud.settings.sdk_options(),request_timeout=config["ready_timeout"])
        try:
            job.check_cancel()
            await wait_gate(gate,min(30,config["ready_timeout"]))
            clock.setdefault("barrier_released_monotonic",time.perf_counter())
            row["barrier_release_at"]=c.now()
            job.check_cancel()
            phase="create"
            async def create():
                nonlocal start,deadline,create_end
                job.check_cancel()
                start=time.perf_counter();deadline=start+config["ready_timeout"]
                row.update(create_request_started_at=c.now(),create_start_at=c.now(),create_started_monotonic=start)
                c.trace_event(row,"create","start")
                try:
                    created=await AsyncSandbox.create(template=config["template_id"],timeout=180,
                        **options)
                    create_end=time.perf_counter()
                    return created
                finally:c.trace_event(row,"create","end")
            if config.get("diagnostic")=="serial_create":
                async with create_lock: sdk=await create()
            else:sdk=await create()
            handles[number]=sdk
            row.update(create_response_at=c.now(),create_ms=(create_end-start)*1000,sandbox_id=sdk.sandbox_id,create_returned_monotonic=create_end)
            job.session.remember(sdk.traffic_access_token,sdk._envd_access_token)
            row["request_identity"]=c.request_identity(job,sdk,cloud,config)
            row["create_end_at"]=c.now()
            health_ready=asyncio.Event()
            health_task=asyncio.create_task(measure_health(sdk,health,start,create_end,deadline,health_ready))
            await health_ready.wait()
            # Schedule health immediately; never wait for envd or diagnostic gates.
            if config.get("envd_enabled",True):
                phase="diagnostic_wait";wait_start=time.perf_counter()
                if diagnostic_gate is not None:
                    await wait_gate(diagnostic_gate,max(.001,deadline-time.perf_counter()))
                gate_passed=True
                if config.get("diagnostic")=="parallel_delay":
                    await pause(min(config.get("diagnostic_delay",1),max(0,deadline-time.perf_counter())))
                row["diagnostic_wait_ms"]=(time.perf_counter()-wait_start)*1000
                job.check_cancel()
                phase="command";row["sandbox_status"]="failed";row["command_attempts"]=1
                remaining=deadline-time.perf_counter()
                if remaining<=0:raise TimeoutError("创建后已超过截止时间")
                marker="TTI_READY_"+uuid.uuid4().hex
                command_start=time.perf_counter();row["command_start_at"]=c.now()
                if config.get("diagnostic")=="wave_burst":row.update(first_command_status="failed",create_to_command_ms=(command_start-create_end)*1000)
                c.trace_event(row,"command","start")
                try:result=await sdk.commands.run("printf '"+marker+"'",**command_options(remaining))
                finally:
                    command_end=time.perf_counter();c.trace_event(row,"command","end")
                    if config.get("diagnostic")=="wave_burst":row["first_command_duration_ms"]=(command_end-command_start)*1000
                received=time.perf_counter()
                validate_command(result,marker,received,deadline)
                if config.get("diagnostic")=="wave_burst":row["first_command_status"]="success"
                row.update(sandbox_status="success",command_ready_at=c.now(),envd_ms=(received-start)*1000)
            else:
                row.update(sandbox_status="disabled",envd_ms="Disabled",sandbox_tti_ms="");gate_passed=True

        except (c.Cancelled, asyncio.CancelledError):row.update(status="cancelled",error="用户停止测试")
        except Exception as exc:
            c.trace_failure(job,row,phase,exc);row["error"]=job.session.clean(str(exc))[:1500]
            if config.get("diagnostic")=="wave_burst" and phase=="command":
                row["first_command_error"]=row["error"]
                if config.get("recovery_enabled",True) and "Failed to connect to upstream cluster" in str(exc):
                    await recover(sdk,row,command_end)
        finally:
            if not gate_passed and diagnostic_gate is not None:await diagnostic_gate.abort()
            if phase=="barrier":await gate.abort()
            if health_task is not None:
                try:health_result=await asyncio.shield(health_task)
                except asyncio.CancelledError:
                    job.cancel.set();health_result=await health_task
                c.merge_health(row,health_result)
            if sdk is not None:
                try:
                    response=await verification.get(cloud.settings.api_url+"/sandboxes/"+sdk.sandbox_id,
                        headers={"X-API-Key":cloud.settings.api_key},timeout=30)
                    response.raise_for_status();actual=response.json().get("buildID")
                    row.update(actual_build_id=actual,target_build_valid=actual==config["build_id"])
                    if not row["target_build_valid"]:raise RuntimeError("实际 buildID 不匹配")
                except Exception as exc:
                    c.trace_failure(job,row,"verify_build",exc)
                    row.update(target_build_valid=False,status="failed",error=job.session.clean(str(exc))[:1500])
                handles[number]=sdk
            elif row.get("create_request_started_at"):
                row["resource_state"]="UNKNOWN_RESOURCE_STATE"
            row["measurement_finished_monotonic"]=time.perf_counter()
        return job.session.clean(c.finalize_facts(row))

    c.RESULTS.mkdir(exist_ok=True);started=None;handles={}
    try:
        async with AsyncExitStack() as stack:
            verification=await stack.enter_async_context(
                httpx.AsyncClient(follow_redirects=False)
            )
            await warmup(job,cloud,config)
            health=None
            if config.get("connection_strategy")!="health_per_batch":
                health=await stack.enter_async_context(httpx.AsyncClient(limits=limits,follow_redirects=False))
            started=time.perf_counter()
            with (c.RESULTS/f"tti_{job.id}.csv").open("x",encoding="utf-8-sig",newline="") as stream:
                writer=csv.DictWriter(stream,fieldnames=c.CSV_FIELDS);writer.writeheader()
                for offset in range(0,config["runs"],workers):
                    job.check_cancel();size=min(workers,config["runs"]-offset);gate=asyncio.Barrier(size)
                    scheduled=c.now();batch_start=time.perf_counter()
                    clock={"batch_started_monotonic":batch_start};handles={}
                    diagnostic_gate=asyncio.Barrier(size) if config.get("diagnostic") in ("parallel_delay","serial_create") else None
                    create_lock=asyncio.Lock()
                    async def measure(client):
                        tasks=[asyncio.create_task(one(offset+i,gate,client,handles,diagnostic_gate,create_lock,clock)) for i in range(1,size+1)]
                        group=asyncio.gather(*tasks)
                        try:return await asyncio.shield(group)
                        except asyncio.CancelledError:
                            job.cancel.set()
                            return await group
                        finally:
                            await asyncio.gather(*tasks,return_exceptions=True)
                    async def cleanup(row):
                        sdk=handles.pop(row["round"],None)
                        if sdk is None:return
                        row.update(cleanup_started_at=c.now(),cleanup_started_monotonic=time.perf_counter())
                        try:
                            await sdk.kill(request_timeout=15);row["resource_state"]="DESTROYED"
                        except Exception as exc:
                            row.update(cleanup_error=job.session.clean(str(exc))[:1500],resource_state="CLEANUP_FAILED")
                            c.trace_failure(job,row,"cleanup",exc)
                            job.result.setdefault("residual_sandbox_ids",[]).append(sdk.sandbox_id)
                        finally:row.update(cleanup_finished_at=c.now(),cleanup_finished_monotonic=time.perf_counter())
                    if config.get("connection_strategy") == "health_per_batch":
                        async with httpx.AsyncClient(limits=limits,follow_redirects=False) as batch_health:
                            rows=await measure(batch_health)
                    else:
                        rows=await measure(health)
                    clock["measurements_finished_monotonic"]=time.perf_counter()
                    clock["cleanup_started_monotonic"]=time.perf_counter()
                    cleanup_group=asyncio.gather(*(cleanup(row) for row in sorted(rows,key=lambda r:r.get("create_started_monotonic") or 0)))
                    try:await asyncio.shield(cleanup_group)
                    except asyncio.CancelledError:
                        job.cancel.set();await cleanup_group
                    clock["cleanup_finished_monotonic"]=time.perf_counter()
                    for row in rows:c.finalize_facts(row)
                    stats=c.statistics_for(rows)
                    starts=[c.datetime.fromisoformat(r["create_request_started_at"]).timestamp() for r in rows if r.get("create_request_started_at")]
                    details=dict(round_id=offset//workers+1,planned_concurrency=size,actual_requests=len(starts),success=stats["success"],
                        failed=stats["failed_count"],timeouts=stats["timeout_count"],p99=stats["p99"],
                        request_start_skew_ms=(max(starts)-min(starts))*1000 if starts else None,
                        batch_duration_ms=(time.perf_counter()-batch_start)*1000,cleanup_failures=stats["cleanup_failures"])
                    cleanup_starts=[c.datetime.fromisoformat(r["cleanup_started_at"]).timestamp() for r in rows if r.get("cleanup_started_at")]
                    cleanup_ends=[c.datetime.fromisoformat(r["cleanup_finished_at"]).timestamp() for r in rows if r.get("cleanup_finished_at")]
                    details["cleanup_span_ms"]=(max(cleanup_ends)-min(cleanup_starts))*1000 if cleanup_starts and cleanup_ends else None
                    details["pool_wait_ms"]="unavailable"
                    finish_batch(job,details,rows,clock)
                    for i,row in enumerate(rows,1):
                        row.update(round_id=offset//workers+1,sandbox_index=i,execution_engine="async_io",
                            connection_strategy=config.get("connection_strategy","health_job_pool"),scheduled_at=scheduled,batch_metrics=json.dumps(details))
                        if config.get("diagnostic")=="wave_burst":row.update(wave_id=offset//workers+1,wave_position=i,wave_start_at=scheduled,diagnostic_health_status="not_tested")
                        row["experiment_metadata"]=json.dumps(job.session.clean(job.result.get("experiment_metadata",{})))
                        with job.lock:job.rows.append(row);job.completed=len(job.rows)
                        writer.writerow(row);stream.flush()
                    if any(r.get("cleanup_error") for r in rows):
                        job.cancel.set()
                        raise RuntimeError("实例清理失败，停止后续批次；请核对残留ID")
                    if offset+size<config["runs"]:
                        until=time.perf_counter()+config.get("batch_interval_seconds",0)
                        while time.perf_counter()<until:
                            job.check_cancel();await asyncio.sleep(min(.05,max(0,until-time.perf_counter())))
        job.check_cancel()
        if any(r["status"]!="success" for r in job.rows):raise RuntimeError("部分实例失败，记录已保留")
    finally:
        for number,sdk in list(handles.items()):
            emergency=dict(round=number,sandbox_id=sdk.sandbox_id)
            try:
                task=asyncio.create_task(sdk.kill(request_timeout=15))
                try:await asyncio.shield(task)
                except asyncio.CancelledError:await task
                emergency["resource_state"]="DESTROYED"
            except Exception as exc:
                emergency.update(resource_state="CLEANUP_FAILED",cleanup_error=job.session.clean(str(exc)))
                job.result.setdefault("residual_sandbox_ids",[]).append(sdk.sandbox_id)
            job.result.setdefault("emergency_cleanup",[]).append(emergency)
        job.result["batch_elapsed_ms"]=(time.perf_counter()-started)*1000 if started is not None else 0


async def run(job, cloud, config):
    """Opt-in loop scheduling observer; never intercepts SDK requests or headers."""
    if not config.get("tail_diagnostics", False):
        return await _run(job, cloud, config)
    stop=asyncio.Event()
    observation={"scope":"diagnostic", "interval_seconds":.01,"samples":[],
        "connection_wait_ms":"unavailable","connection_establishment_ms":"unavailable",
        "rpc_sent_at":"unavailable","response_first_byte_at":"unavailable",
        "internal_retry_count":"unavailable","command_stream_end_at":"unavailable",
        "note":"timeline command end is SDK await completion, not wire stream completion"}
    job.result["tail_diagnostics"]=observation
    async def monitor():
        while not stop.is_set():
            expected=time.perf_counter()+.01
            try:await asyncio.wait_for(stop.wait(),.01)
            except TimeoutError:pass
            actual=time.perf_counter()
            if not stop.is_set():
                sample={"monotonic":actual,"lag_ms":max(0,(actual-expected)*1000)}
                observation["samples"].append(sample)
    watcher=asyncio.create_task(monitor())
    try:return await _run(job, cloud, config)
    finally:
        stop.set();await watcher
        observation["max_loop_lag_ms"]=max((s["lag_ms"] for s in observation["samples"]),default=None)


async def warmup(job,cloud,config):
    import core as c
    record={"status":"running","operation":"Create + Kill; includes cloud path warmup","started_at":c.now()}
    record["transport_scope"]="SDK-managed cached transport for matching configuration; client wrappers and TCP/TLS connection reuse are not guaranteed"
    job.result["warmup"]=record;job.log("预热开始：独立 Create + Kill，不计入正式样本")
    sdk=None
    job.check_cancel()
    try:
        sdk=await AsyncSandbox.create(template=config["template_id"],timeout=180,**dict(cloud.settings.sdk_options(),request_timeout=config["ready_timeout"]))
        record["sandbox_id"]=sdk.sandbox_id
        job.session.remember(sdk.traffic_access_token,sdk._envd_access_token)
        job.log("预热 Create 成功")
    except BaseException as exc:
        record.update(status="failed",resource_state="UNKNOWN_RESOURCE_STATE",error=job.session.clean(str(exc)))
        job.log("预热失败，正式测试未开始")
        raise
    finally:
        if sdk is not None:
            try:
                cleanup=asyncio.create_task(sdk.kill(request_timeout=15))
                try:await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    job.cancel.set();await cleanup
                record["cleanup_success"]=True;job.log("预热 Kill 成功")
            except BaseException as exc:
                record.update(status="failed",cleanup_success=False,error=job.session.clean(str(exc)))
                job.result.setdefault("residual_sandbox_ids",[]).append(sdk.sandbox_id)
                job.log("预热清理失败，停止正式测试")
                raise
    record.update(status="success",finished_at=c.now())
    job.log("预热结束，预热实例已清理")
    job.check_cancel()
