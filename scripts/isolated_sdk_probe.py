"""Independent dynamic SDK probe. Default is explicitly labelled offline simulation."""
import argparse
import csv
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from types import SimpleNamespace
from urllib.parse import urlsplit

# Fixture IDs for offline simulation only. Cloud runs require explicit IDs.
TEMPLATE = '00000000-0000-4000-8000-000000000001'
BUILD = '00000000-0000-4000-8000-000000000002'
ROOT = Path(__file__).resolve().parents[1]

def now(): return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='microseconds')

def clean(value, secrets):
    text = str(value)
    for secret in sorted((str(x) for x in secrets if x), key=len, reverse=True): text = text.replace(secret, '[REDACTED]')
    text = re.sub(r'(?i)(Bearer\s+)\S+', r'\1[REDACTED]', text)
    return re.sub(r'(?i)((?:api[_-]?key|token|password|authorization|cookie)["\s:=]+)[^\s,;}]+',r'\1[REDACTED]',text)

def error(exc, phase, secrets):
    from connectrpc.errors import ConnectError
    code = 'unavailable'; current=exc; seen=set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current,ConnectError): code=current.code.value
        current=current.__cause__ or current.__context__
    return dict(stage=phase, type=type(exc).__module__+'.'+type(exc).__qualname__, message=clean(exc,secrets),
                traceback=clean(traceback.format_exc(),secrets), rpc_code=code,
                http_status='unavailable',request_id='unavailable',at=now())

class FakeSDK:
    def __init__(self): self.commands=SimpleNamespace(run=self.run); self.sandbox_id=str(uuid.uuid4());self.traffic_access_token='fake-traffic-'+self.sandbox_id;self._envd_access_token='fake-envd-'+self.sandbox_id
    @classmethod
    def create(cls,**kwargs): return cls()
    def run(self,cmd,**kwargs): return SimpleNamespace(exit_code=0,stdout=cmd.split("'")[1])
    def kill(self,**kwargs): return True

class Retention:
    def __init__(self): self.lock=threading.Lock();self.count=0
    def claim(self):
        with self.lock:
            if self.count>=2:return False
            self.count+=1;return True


def cleanup_retained(folder, ids, kill, absent):
    folder=Path(folder).resolve()
    if not folder.is_relative_to((ROOT/'results'/'isolated_sdk_probe').resolve()):raise ValueError('Not a probe result directory')
    meta=json.loads((folder/'metadata.json').read_text(encoding='utf-8'))
    if meta.get('execution')!='CLOUD':raise ValueError('Not a cloud experiment')
    allowed=set(meta.get('retained_sandbox_ids',[]))
    ids=list(dict.fromkeys(str(uuid.UUID(x)) for x in ids))
    if not ids or not set(ids)<=allowed:raise ValueError('IDs not retained by this experiment')
    results=[]
    for sid in ids:
        result=dict(sandbox_id=sid,absent_verified=False,cleanup_pending=True)
        try:
            already_absent=absent(sid)
            if not already_absent:kill(sid)
            result.update(absent_verified=absent(sid),already_absent=already_absent)
            result['cleanup_pending']=not result['absent_verified']
        except Exception as exc:
            # Never serialize arbitrary SDK exception text in this cleanup path.
            result['error_type']=type(exc).__name__
        result['checked_at']=now();results.append(result)
    (folder/('manual_cleanup_'+uuid.uuid4().hex+'.json')).write_text(json.dumps(results,indent=2),encoding='utf-8')
    return results


def validate_delay(value):
    if type(value) is not int or not 0 <= value <= 60000:
        raise ValueError('post-create delay must be an integer from 0 to 60000 ms')
    return value


def round_once(number, sdk_class, options, verify, retention=None, post_create_delay_ms=0, *,
               template_id=TEMPLATE, build_id=BUILD):
    validate_delay(post_create_delay_ms)
    r=dict(round=number,template_id=template_id,target_build_id=build_id,sandbox_id='',actual_build_id='',target_build_valid=False,
           post_create_delay_ms=post_create_delay_ms,post_create_delay_actual_ms=None,experiment_type='diagnostic' if post_create_delay_ms else 'independent_probe',
           create_success=False,first_command_success=False,cleanup_success=None,resource_state='not_created',exit_code=None,stdout_match=None,
           total_tti_ms=None,create_to_command_ms=None,create_duration_ms=None,command_duration_ms=None,errors=[],stop_dispatch=False)
    sdk=None; secrets=[options.get('api_key')];phase='create'
    marker='ISOLATED_'+uuid.uuid4().hex
    def edge(stage,side):
        r[stage+'_'+side+'_at']=now();r[stage+'_'+side+'_monotonic']=time.perf_counter_ns()
    try:
        edge('create','start')
        try: sdk=sdk_class.create(template=template_id,timeout=180,**options)
        finally: edge('create','end')
        r['create_success']=True
        r['post_create_delay_actual_ms']=0.0
        if post_create_delay_ms:
            phase='post_create_delay'
            edge('post_create_delay','start')
            try: time.sleep(post_create_delay_ms / 1000)
            finally:
                edge('post_create_delay','end')
                r['post_create_delay_actual_ms']=(r['post_create_delay_end_monotonic']-r['post_create_delay_start_monotonic'])/1e6
        phase='command'
        edge('command','start')
        try: result=sdk.commands.run("printf '"+marker+"'",timeout=60,user='node',cwd='/home/node',envs={'HOME':'/home/node'})
        finally: edge('command','end')
        r.update(exit_code=result.exit_code,stdout_match=result.stdout==marker)
        if result.exit_code != 0 or result.stdout != marker: raise RuntimeError('First command exit code or marker mismatch')
        r['first_command_success']=True
        r['total_tti_ms']=(r['command_end_monotonic']-r['create_start_monotonic'])/1e6
    except Exception as exc:
        if sdk is not None: secrets.extend([getattr(sdk,'traffic_access_token',None),getattr(sdk,'_envd_access_token',None)])
        r['errors'].append(error(exc,phase,secrets))
        if phase=='create':r.update(resource_state='unknown_create_outcome',stop_dispatch=True)
        if any(x in type(exc).__name__.lower() for x in ('auth','ratelimit','quota')):r['stop_dispatch']=True
    finally:
        retained = False
        if sdk is not None:
            r['sandbox_id']=sdk.sandbox_id
            secrets.extend([getattr(sdk,'traffic_access_token',None),getattr(sdk,'_envd_access_token',None)])
            if retention is not None and any(e['stage']=='command' and 'Failed to connect to upstream cluster' in e['message'] for e in r['errors']) and retention.claim():
                retained=True
                r.update(cleanup_pending=True,resource_state='retained_kill_skipped_running_unverified',expiry_at='unavailable',lifetime_extension='pending')
                try:
                    sdk.set_timeout(900,request_timeout=15)
                    r['lifetime_extension']='accepted_900_seconds_expiry_unverified'
                except Exception as exc:
                    r['lifetime_extension']='failed_original_180_seconds_requested'
                    r['errors'].append(error(exc,'lifetime_extension',secrets))
            try:
                detail=verify(sdk.sandbox_id)
                r['actual_build_id']=detail.get('buildID','unavailable') if isinstance(detail,dict) else detail
                if retained and isinstance(detail,dict):
                    r['expiry_at']=detail.get('endAt') or 'unavailable'
                    r['observed_created_at']=detail.get('startedAt') or 'unavailable'
                    r['observed_cloud_state']=detail.get('state','unavailable')
                    r['state_checked_at']=now()
                r['target_build_valid']=r['actual_build_id']==build_id
                if not r['target_build_valid']:raise RuntimeError('Actual build mismatch')
            except Exception as exc:r['errors'].append(error(exc,'verify_build',secrets));r['stop_dispatch']=True
            finally:
                edge('cleanup','start')
                try:
                    if not retained:
                        sdk.kill(request_timeout=15);r.update(cleanup_success=True,resource_state='cleanup_completed')
                except Exception as exc:
                    r.update(cleanup_success=False,resource_state='cleanup_failed',stop_dispatch=True);r['errors'].append(error(exc,'cleanup',secrets))
                finally:edge('cleanup','end')
        if 'create_end_monotonic' in r:r['create_duration_ms']=(r['create_end_monotonic']-r['create_start_monotonic'])/1e6
        if 'command_start_monotonic' in r:r['create_to_command_ms']=(r['command_start_monotonic']-r['create_end_monotonic'])/1e6
        if 'command_end_monotonic' in r:r['command_duration_ms']=(r['command_end_monotonic']-r['command_start_monotonic'])/1e6
    return r

def dynamic(runs, concurrency, sdk_class, options, verify, record=lambda r:None, retention=None,
            post_create_delay_ms=0, *, template_id=TEMPLATE, build_id=BUILD):
    validate_delay(post_create_delay_ms)
    rows=[];next_round=1;stop=False
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        pending={}
        def refill():
            nonlocal next_round
            while not stop and next_round<=runs and len(pending)<concurrency:
                future = pool.submit(round_once, next_round, sdk_class, options, verify, retention,
                                     post_create_delay_ms, template_id=template_id, build_id=build_id)
                pending[future] = next_round
                next_round += 1
        refill()
        try:
            while pending:
                done,_=wait(pending,return_when=FIRST_COMPLETED)
                for f in done:
                    pending.pop(f);r=f.result();rows.append(r);record(r);stop=stop or r['stop_dispatch']
                refill()
        except BaseException:
            # Drain submitted workers; their finally blocks own cleanup.
            for f in pending:
                try:r=f.result();rows.append(r);record(r)
                except Exception:pass
            raise
    return sorted(rows,key=lambda r:r['round'])

def overlap(rows,stage):
    events=[]
    for r in rows:
        a=r.get(stage+'_start_monotonic');b=r.get(stage+'_end_monotonic')
        if a is not None and b is not None:events.extend([(a,1),(b,-1)])
    n=peak=0
    for _,delta in sorted(events):n+=delta;peak=max(n,peak)
    return peak

def save(folder,meta,rows):
    for r in rows:
        for stage in ('create','command'):
            a=r.get(stage+'_start_monotonic');b=r.get(stage+'_end_monotonic')
            r[stage+'_overlapping_rounds']=[other['round'] for other in rows if other is not r and a is not None and b is not None and other.get(stage+'_start_monotonic') is not None and other.get(stage+'_end_monotonic') is not None and max(a,other[stage+'_start_monotonic']) < min(b,other[stage+'_end_monotonic'])]
    fields=sorted(set().union(*(r.keys() for r in rows))) if rows else ['round']
    with (folder/'rows.csv').open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=fields);w.writeheader()
        for r in rows:w.writerow({k:json.dumps(v,ensure_ascii=False) if isinstance(v,(list,dict)) else v for k,v in r.items()})
    summary=dict(recorded=len(rows),first_success=sum(r['first_command_success'] for r in rows),failed=sum(not r['first_command_success'] for r in rows),
                 valid_target_success=sum(r['first_command_success'] and r['target_build_valid'] for r in rows),cleanup_failures=sum(r['cleanup_success'] is False for r in rows),
                 upstream_failures=sum(any('Failed to connect to upstream cluster' in e['message'] and e['stage']=='command' for e in r['errors']) for r in rows),
                 create_peak_overlap=overlap(rows,'create'),command_peak_overlap=overlap(rows,'command'))
    meta['retained_sandbox_ids']=[r['sandbox_id'] for r in rows if r.get('cleanup_pending')]
    meta['cleanup_pending']=bool(meta['retained_sandbox_ids'])
    meta['summary']=summary
    summary['experiment_type']=meta.get('experiment_type','independent_probe')
    summary['post_create_delay_ms']=meta.get('post_create_delay_ms',0)
    retained=[{k:r.get(k,'unavailable') for k in ('sandbox_id','template_id','actual_build_id','create_start_at','command_end_at','expiry_at','observed_cloud_state','state_checked_at','lifetime_extension','cleanup_pending')} for r in rows if r.get('cleanup_pending')]
    (folder/'metadata.json').write_text(json.dumps(meta,indent=2,ensure_ascii=False),encoding='utf-8')
    (folder/'failures.json').write_text(json.dumps([r for r in rows if r['errors']],indent=2,ensure_ascii=False),encoding='utf-8')
    (folder/'summary.md').write_text('# Independent SDK probe: '+meta['execution']+'\n\n'+json.dumps(summary,indent=2)+'\n\nRetained instances (kill skipped; running status not guaranteed):\n\n'+json.dumps(retained,indent=2)+'\n\nClient SDK intervals only; not server concurrency. No healthz polling. Not directly comparable with full TTI workloads. Offline data is simulated, never cloud evidence.\n',encoding='utf-8')

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--concurrency',type=int,default=4);p.add_argument('--runs',type=int,default=4);p.add_argument('--execute-cloud',action='store_true');p.add_argument('--confirmed-idle-quota-cost',action='store_true')
    p.add_argument('--retain-failed',action='store_true');p.add_argument('--cleanup-experiment');p.add_argument('--sandbox-id',action='append',default=[])
    p.add_argument('--post-create-delay-ms',type=int,default=0,help='Per-worker diagnostic delay, integer 0..60000 ms; 0 skips sleep')
    p.add_argument('--template-id', type=uuid.UUID, help="Cloud template ID")
    p.add_argument('--build-id', type=uuid.UUID, help="Template's current Ready build ID")
    a=p.parse_args(argv)
    try:validate_delay(a.post_create_delay_ms)
    except ValueError as exc:p.error(str(exc))
    if a.cleanup_experiment and not a.execute_cloud:p.error('Cleanup requires --execute-cloud')
    if not 1<=a.concurrency<=10 or not 1<=a.runs<=20 or a.concurrency>a.runs:p.error('Require 1 <= concurrency <= 10, concurrency <= runs <= 20')
    template_id, build_id = TEMPLATE, BUILD
    target = {"name": "offline-simulation", "cpuCount": 2, "memoryMB": 8192}
    options={};verify=lambda sid:BUILD;sdk_class=FakeSDK
    if a.execute_cloud:
        if (a.concurrency,a.runs) not in ((4,4),(10,20)):p.error('Authorized cloud groups are only 4x4 and 10x20')
        if not a.confirmed_idle_quota_cost:p.error('Confirm no active tests, available quota and accepted costs explicitly')
        if not a.cleanup_experiment:
            if not a.template_id or not a.build_id:
                p.error('Cloud runs require --template-id and --build-id')
            template_id, build_id = str(a.template_id), str(a.build_id)
        import agentsphere_e2b_patch
        from e2b import Sandbox
        import httpx
        key=os.environ.get('E2B_API_KEY');api=os.environ.get('E2B_API_URL','https://agentsandbox.cn-southwest-2.myhuaweicloud.com');gateway=os.environ.get('E2B_SANDBOX_URL')
        if not key or not gateway:p.error('Configure E2B_API_KEY and E2B_SANDBOX_URL securely')
        for u in (api,gateway):
            v=urlsplit(u)
            if v.scheme!='https' or not v.hostname or v.username or v.password or v.query or v.fragment or v.path not in ('','/'):p.error('Require HTTPS root URLs without credentials')
        if os.environ.get('E2B_DEBUG','').lower() in ('true','1'):p.error('E2B_DEBUG must be disabled')
        if not getattr(Sandbox.__init__,'_agentsphere_e2b_patched',False):p.error('Patch not active')
        def get(path,params=None):
            with httpx.Client(base_url=api,headers={'X-API-Key':key},timeout=30) as client:
                response=client.get(path,params=params)
                if response.status_code!=200:raise RuntimeError('Read-only API returned HTTP '+str(response.status_code))
                return response.json(),response.headers.get('X-Next-Token')
        if a.cleanup_experiment:
            saved=json.loads((Path(a.cleanup_experiment)/'metadata.json').read_text(encoding='utf-8'))
            if saved.get('api_url','').rstrip('/')!=api.rstrip('/'):raise ValueError('Cleanup API must match experiment API')
            def absent(sid):
                with httpx.Client(base_url=api,headers={'X-API-Key':key},timeout=30) as client:
                    response=client.get('/sandboxes/'+sid)
                    if response.status_code==404:return True
                    if response.status_code==200:
                        detail=response.json()
                        if detail.get('sandboxID')!=sid or detail.get('templateID')!=saved.get('template_id'):raise ValueError('Sandbox identity mismatch; refusing cleanup')
                        return False
                    raise RuntimeError('Cannot verify absence')
            results=cleanup_retained(a.cleanup_experiment,a.sandbox_id,lambda sid:Sandbox.kill(sid,api_key=key,api_url=api,sandbox_url=gateway,request_timeout=15),absent)
            print(json.dumps(results));return 0 if all(r['absent_verified'] for r in results) else 1
        cursor=None;seen=set();target=None
        while True:
            data,cursor=get('/v2/templates',dict(limit=100,**({'nextToken':cursor} if cursor else {})))
            target=next((r for r in data if r.get('templateID')==template_id),None)
            if target or not cursor:break
            if cursor in seen:raise RuntimeError('Repeated pagination cursor')
            seen.add(cursor)
        if not target or target.get('buildID')!=build_id or target.get('buildStatus')!='ready' or target.get('cpuCount')!=2 or target.get('memoryMB')!=8192:raise RuntimeError('Cannot confirm requested Ready build and specification')
        options=dict(api_key=key,api_url=api,sandbox_url=gateway,request_timeout=60);sdk_class=Sandbox
        def verify(sid):
            detail=get('/sandboxes/'+str(uuid.UUID(sid)))[0]
            return detail if a.retain_failed else detail.get('buildID','unavailable')
    from e2b.api import connection_retries
    meta=dict(experiment_id=uuid.uuid4().hex,execution='CLOUD' if a.execute_cloud else 'OFFLINE_SIMULATED',mode='dynamic',concurrency=a.concurrency,runs=a.runs,
              experiment_type='diagnostic' if a.post_create_delay_ms else 'independent_probe',post_create_delay_ms=a.post_create_delay_ms,
              retain_failed=a.retain_failed,max_retained=2 if a.retain_failed else 0,retained_timeout_requested_seconds=900 if a.retain_failed else None,
              template_id=template_id,target_build_id=build_id,vcpu=target.get('cpuCount'),memory_mb=target.get('memoryMB'),template_name=(target.get('names') or [target.get('name')])[0],monotonic_unit='nanoseconds',sandbox_lifetime_seconds=180,python=sys.version,versions={n:importlib.metadata.version(n) for n in ('e2b','agentsphere-e2b-patch','connectrpc','httpx','pyqwest')},
              source_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),api_url=options.get('api_url','not_used'),
              proxy_environment_configured=any(os.environ.get(n) for n in ('HTTPS_PROXY','HTTP_PROXY','ALL_PROXY','https_proxy','http_proxy','all_proxy')),sdk_connection_retries=connection_retries,started_at=now(),finished_at=None)
    folder=ROOT/'results'/'isolated_sdk_probe'/meta['experiment_id'];folder.mkdir(parents=True,exist_ok=False)
    rows=[]
    def record(row):rows.append(row);save(folder,meta,rows)
    try:
        dynamic(a.runs, a.concurrency, sdk_class, options, verify, record,
                Retention() if a.retain_failed else None, a.post_create_delay_ms,
                template_id=template_id, build_id=build_id)
    finally:meta['finished_at']=now();save(folder,meta,rows)
    print(json.dumps(dict(directory=str(folder),execution=meta['execution'],summary=meta['summary'])))
    return 1 if any(r['stop_dispatch'] for r in rows) else 0

if __name__=='__main__':
    try:sys.exit(main())
    except Exception as exc:
        # Never print an unreviewed cloud response or credential-bearing exception.
        print('Probe stopped: '+type(exc).__name__+'. No automatic rerun.',file=sys.stderr);sys.exit(1)
