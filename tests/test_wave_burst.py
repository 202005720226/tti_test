"""Offline wave integration tests; all cloud and SDK operations are mocked."""
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import core
from test_platform import session, tti_config, FakeCloud

class WaveTests(unittest.TestCase):
    def exercise(self, fail=False, recover=True, cleanup=False, preflight=False, cancel=False):
        ctx=session(); cfg=tti_config(mode='parallel', diagnostic='wave_burst', runs=6, concurrency=2, wave_count=3)
        job=core.Job(ctx,'tti',cfg); cloud=FakeCloud(ctx)
        lock=threading.Lock(); active=set(); created=[]; killed=[]
        def create(**kw):
            with lock:
                n=len(created)+1
                if n%2==1: self.assertFalse(active)
                active.add(n); created.append(n)
            sdk=SimpleNamespace(sandbox_id=str(n),traffic_access_token='mock-traffic',_envd_access_token='mock-envd')
            calls=[]
            def command(cmd,**kwargs):
                calls.append(cmd)
                if fail and (len(calls)==1 or not recover):
                    if cancel: job.cancel.set()
                    raise RuntimeError('Failed to connect to upstream cluster mock-traffic')
                return SimpleNamespace(exit_code=0,stdout=cmd.split("'")[1])
            def kill(**kwargs):
                with lock: active.remove(n); killed.append(n)
                if cleanup: raise RuntimeError('mock cleanup failure')
            sdk.commands=SimpleNamespace(run=command); sdk.kill=kill
            return sdk
        if preflight: cloud.chosen_build=lambda *a: (_ for _ in ()).throw(RuntimeError('mock preflight failure'))
        with tempfile.TemporaryDirectory() as d, patch.object(core,'RESULTS',Path(d)), patch.object(core,'warmup_sync'), patch.object(core.Sandbox,'create',side_effect=create), patch.object(core,'verify_build',return_value=cfg['build_id']), patch.object(core,'request_identity',return_value={}), patch.object(core,'health_get',return_value=SimpleNamespace(status_code=200,json=lambda:{'ok':True})):
            try: core.work_tti(job,cloud,cfg)
            except (RuntimeError,core.Cancelled): pass
            self.assertEqual(len(created),len(killed))
            for report in (core.report_csv(job),core.report_markdown(job),core.report_html(job)):
                self.assertNotIn('mock-traffic',report)
            if preflight:
                self.assertEqual(created, []); self.assertEqual(job.rows, []); return job
            self.assertEqual(len(job.rows),2 if cleanup or cancel else 6)
            self.assertEqual([r['wave_id'] for r in job.rows], [1,1] if cleanup or cancel else [1,1,2,2,3,3])
            if fail:
                for r in job.rows:
                    if cancel and not r['command_attempts']: continue
                    self.assertEqual(r['first_command_status'],'failed')
                    self.assertEqual(r['sandbox_tti_ms'],'')
                    self.assertEqual(r['recovery_success'],recover and not cancel)
            return job
    def test_waves(self): self.exercise()
    def test_recovery(self): self.exercise(fail=True)
    def test_recovery_exhaustion(self): self.exercise(fail=True,recover=False)
    def test_cleanup_stop(self): self.exercise(cleanup=True)
    def test_preflight_abort(self): self.exercise(preflight=True)
    def test_cancel_recovery(self): self.exercise(fail=True,cancel=True)
    def test_parameters(self):
        cfg=tti_config(mode='parallel',diagnostic='wave_burst',runs=24,concurrency=8,wave_count=3)
        self.assertEqual(core.prepare_job(session(),'tti',cfg)[1]['wave_count'],3)
        cfg['runs']=25
        with self.assertRaises(ValueError): core.prepare_job(session(),'tti',cfg)


    def test_barrier_timeout(self):
        cfg=tti_config(diagnostic='wave_burst',ready_timeout=.05)
        ctx=session(); job=core.Job(ctx,'tti',cfg); job.wave_barrier=threading.Barrier(2)
        with patch.object(core.Sandbox,'create') as create:
            with self.assertRaises(threading.BrokenBarrierError): core.tti_round(job,FakeCloud(ctx),cfg,1)
            create.assert_not_called()
