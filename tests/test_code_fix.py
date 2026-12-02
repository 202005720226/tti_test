import unittest,json,tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import core
import test_platform
from test_platform import session,tti_config,Clock,Event,OLD
from connectrpc.errors import ConnectError
from connectrpc.code import Code

class CodeFixTests(unittest.TestCase):
    def measurement(self,**kw): return test_platform.MeasurementTests().run_round(**kw)[0]
    def test_target_mismatch(self):
        r=self.measurement(actual_bid=OLD)
        self.assertTrue(r['first_command_success']);self.assertFalse(r['target_build_valid'])
        self.assertEqual(core.statistics_for([r])['success'],0)
        self.assertIsNone(core.statistics_for([r])['p95'])
    def test_create_failure(self):
        r=self.measurement(create_error=RuntimeError('mock'))
        self.assertFalse(r['create_success']);self.assertFalse(r['overall_success'])
    def test_command_failure(self):
        r=self.measurement(command_code=1)
        self.assertTrue(r['create_success']);self.assertFalse(r['first_command_success'])
    def test_cleanup_failure(self):
        r=self.measurement(cleanup_error=RuntimeError('mock'))
        self.assertFalse(r['cleanup_success']);self.assertFalse(r['overall_success'])
        self.assertEqual(core.statistics_for([r])['success'],1)
    def test_cancel_after_success(self):
        original=core.Job.check_cancel
        def check(job):
            # Trigger cancellation only once the command has returned; recovery-independent.
            import inspect
            f=inspect.currentframe().f_back
            if f.f_code.co_name=='tti_round' and 'received' in f.f_locals: job.cancel.set()
            return original(job)
        with patch.object(core.Job,'check_cancel',check):r=self.measurement()
        self.assertEqual(r['status'],'cancelled');self.assertTrue(r['first_command_success'])
        self.assertNotEqual(r['sandbox_tti_ms'],'')
    def test_recovery_late(self):
        clock=Clock();job=core.Job(session(),'tti',tti_config());job.cancel=Event(clock)
        def command(cmd,**kw):
            clock.value+=3
            return SimpleNamespace(exit_code=0,stdout=cmd.split("'")[1])
        sdk=SimpleNamespace(sandbox_id='mock-id',commands=SimpleNamespace(run=command));r={}
        with patch.object(core,'time',clock):core.recover_command(job,sdk,r,0)
        self.assertFalse(r['recovery_success']);self.assertEqual(r['recovery_attempts'],2)
    def test_error_mapping(self):
        from e2b.envd.client_shared import plain_http_error
        from e2b.envd.rpc import handle_rpc_exception
        e=plain_http_error(500,'application/json',b'{"message":"Failed to connect to upstream cluster"}')
        try: raise e
        except ConnectError:
            try: raise handle_rpc_exception(e)
            except Exception as outer:d=json.loads(core.error_diagnostics(outer,'command'))
        self.assertEqual(d['rpc_code'],'internal');self.assertEqual(d['http_status'],'unavailable')
        self.assertEqual(d['request_id'],'unavailable')
    def test_identity_isolation(self):
        from e2b.connection_config import ConnectionConfig
        from agentsphere_e2b_patch._hook import _inject
        from concurrent.futures import ThreadPoolExecutor
        def one(n):
            c=ConnectionConfig(api_key='mock-key',extra_sandbox_headers={'E2b-Sandbox-Id':str(n),'X-Access-Token':'env-'+str(n)})
            _inject(dict(traffic_access_token='traffic-'+str(n),connection_config=c))
            return c.sandbox_headers
        with ThreadPoolExecutor(8) as pool:headers=list(pool.map(one,range(32)))
        for n,h in enumerate(headers):self.assertEqual(h['e2b-traffic-access-token'],'traffic-'+str(n));self.assertEqual(h['E2b-Sandbox-Id'],str(n))
    def test_metadata_and_jobs(self):
        a=core.Job(session(),'tti',tti_config());b=core.Job(session(),'tti',tti_config())
        ma=core.experiment_metadata(a,a.config);mb=core.experiment_metadata(b,b.config)
        self.assertNotEqual(ma['job_id'],mb['job_id']);ma['configured']['runs']=99
        self.assertNotEqual(mb['configured']['runs'],99)
        self.assertNotIn('api_key',json.dumps(ma));self.assertIn('pyqwest',ma['runtime']['versions'])
    def test_legacy_stats(self):
        r=dict(sandbox_status='success',sandbox_tti_ms=12,create_ms=2,status='success',cleanup_error='')
        self.assertEqual(core.statistics_for([r])['success'],0)
    def test_persistence(self):
        ctx=session();cfg=tti_config(runs=1);job=core.Job(ctx,'tti',cfg)
        r=self.measurement()
        def work(job,cloud,cfg):
            job.rows.append(r)
            (core.RESULTS / ('tti_'+job.id+'.csv')).write_text(core.report_csv(job),encoding='utf-8')
        with tempfile.TemporaryDirectory() as d,patch.object(core,'RESULTS',Path(d)),patch.object(core,'work_tti',work):
            core.execute_job(job,ctx.settings,cfg)
            m=json.loads((Path(d)/('metadata_'+job.id+'.json')).read_text(encoding='utf-8'))
            self.assertTrue(m['runtime']['finished_at'])
            self.assertIn('finished_at',core.report_detail_csv(job));self.assertIn('source_sha256',core.report_html(job))

    def test_delay_actual_wait(self):
        r=self.measurement(config=tti_config(diagnostic="parallel_delay", diagnostic_delay=.01))
        self.assertGreaterEqual(r['diagnostic_wait_ms'],9.999)
        self.assertTrue(r['command_start_at'])
    def test_effective_percentiles_exclude_invalid(self):
        rows=[dict(sandbox_status='success',openclaw_ready_status='success',tti_total_ms=n,target_build_valid=True,create_ms=1,status='success',cleanup_error='') for n in range(1,21)]
        rows.append(dict(rows[0],target_build_valid=False,tti_total_ms=9999))
        stats=core.statistics_for(rows)
        self.assertEqual(stats['p50'],10);self.assertEqual(stats['p95'],19);self.assertEqual(stats['first_command_success_rate'],100)
