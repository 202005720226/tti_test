import sys,unittest,tempfile,json,csv,threading,ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import isolated_sdk_probe as probe

class ProbeTests(unittest.TestCase):
    def run_case(self,create_fail=False,command_fail=False,cleanup_fail=False,code=0,match=True):
        calls=[];kills=[]
        class SDK(probe.FakeSDK):
            @classmethod
            def create(cls,**kw):
                if create_fail:raise RuntimeError('mock-create')
                return cls()
            def run(self,cmd,**kw):
                calls.append(kw)
                if command_fail:raise RuntimeError('Failed to connect to upstream cluster '+self.traffic_access_token)
                return SimpleNamespace(exit_code=code,stdout=cmd.split("'")[1] if match else 'wrong')
            def kill(self,**kw):
                kills.append(self.sandbox_id)
                if cleanup_fail:raise RuntimeError('mock-cleanup')
        r=probe.round_once(1,SDK,{},lambda sid:probe.BUILD)
        return r,calls,kills
    def test_success(self):
        r,c,k=self.run_case();self.assertTrue(r['first_command_success']);self.assertEqual(len(c),1);self.assertEqual(len(k),1)
        self.assertEqual(c[0]['user'],'node');self.assertEqual(c[0]['envs'],{'HOME':'/home/node'})
    def test_create_failure(self):
        r,c,k=self.run_case(create_fail=True);self.assertEqual(r['resource_state'],'unknown_create_outcome');self.assertIsNone(r['cleanup_success']);self.assertFalse(k)
    def test_command_failure(self):
        r,c,k=self.run_case(command_fail=True);self.assertFalse(r['first_command_success']);self.assertEqual(len(c),1);self.assertEqual(len(k),1);self.assertNotIn('fake-traffic-',json.dumps(r))
    def test_exit_code(self):self.assertFalse(self.run_case(code=1)[0]['first_command_success'])
    def test_exact_stdout(self):self.assertFalse(self.run_case(match=False)[0]['first_command_success'])
    def test_cleanup_failure(self):self.assertTrue(self.run_case(cleanup_fail=True)[0]['stop_dispatch'])
    def test_rpc(self):
        from e2b.envd.client_shared import plain_http_error
        try:raise plain_http_error(500,'application/json',b'{"message":"upstream"}')
        except Exception as e:r=probe.error(e,'command',[])
        self.assertEqual(r['rpc_code'],'internal');self.assertEqual(r['http_status'],'unavailable')
    def test_ten_workers_identity(self):
        gate=threading.Barrier(10);seen=[];lock=threading.Lock()
        class SDK(probe.FakeSDK):
            def run(self,cmd,**kw):
                with lock:seen.append((self.sandbox_id,self.traffic_access_token,self._envd_access_token))
                gate.wait(timeout=5);return super().run(cmd,**kw)
        rows=probe.dynamic(10,10,SDK,{},lambda sid:probe.BUILD)
        self.assertEqual(len({r['sandbox_id'] for r in rows}),10);self.assertEqual(len({r['round'] for r in rows}),10)
        for sid,traffic,envd in seen:self.assertTrue(traffic.endswith(sid));self.assertTrue(envd.endswith(sid))
        self.assertEqual(probe.overlap(rows,'command'),10)
    def test_exports_denominator(self):
        rows=[self.run_case()[0],self.run_case(command_fail=True)[0]]
        with tempfile.TemporaryDirectory() as d:
            probe.save(Path(d),{'execution':'OFFLINE_SIMULATED'},rows)
            m=json.loads((Path(d)/'metadata.json').read_text());self.assertEqual(m['summary']['recorded'],2);self.assertEqual(m['summary']['failed'],1)
            self.assertEqual(len(list(csv.DictReader((Path(d)/'rows.csv').read_text(encoding='utf-8-sig').splitlines()))),2)
            self.assertIn('OFFLINE_SIMULATED',(Path(d)/'summary.md').read_text())
    def test_independent_default_no_sleep(self):
        source=Path(probe.__file__).read_text(encoding='utf-8-sig');tree=ast.parse(source)
        imports=[n.module for n in ast.walk(tree) if isinstance(n,ast.ImportFrom)]+[a.name for n in ast.walk(tree) if isinstance(n,ast.Import) for a in n.names]
        self.assertFalse(set(imports)&{'core','server'});self.assertNotIn('Barrier(',source)
        with patch.object(probe.time,'sleep',side_effect=AssertionError('default must not sleep')):
            self.assertTrue(self.run_case()[0]['first_command_success'])

    def test_delay_order_and_measured_intervals(self):
        events=[];clock=[0]
        class SDK(probe.FakeSDK):
            @classmethod
            def create(cls,**kw):events.append('create');clock[0]+=10_000_000;return cls()
            def run(self,*a,**kw):events.append('command');clock[0]+=5_000_000;return super().run(*a,**kw)
        def sleep(seconds):
            events.append('sleep');self.assertEqual(seconds,0.2);clock[0]+=215_000_000
        with patch.object(probe.time,'sleep',side_effect=sleep),patch.object(probe.time,'perf_counter_ns',side_effect=lambda:clock[0]):
            r=probe.round_once(1,SDK,{},lambda sid:probe.BUILD,post_create_delay_ms=200)
        self.assertEqual(events,['create','sleep','command'])
        self.assertEqual(r['post_create_delay_actual_ms'],215)
        self.assertEqual(r['create_to_command_ms'],215)
        self.assertEqual(r['total_tti_ms'],230)
        self.assertEqual(r['experiment_type'],'diagnostic')

    def test_delay_workers_overlap(self):
        gate=threading.Barrier(4);threads=set();lock=threading.Lock()
        def sleep(seconds):
            self.assertEqual(seconds,1)
            with lock:threads.add(threading.get_ident())
            gate.wait(timeout=5)
        with patch.object(probe.time,'sleep',side_effect=sleep):
            rows=probe.dynamic(4,4,probe.FakeSDK,{},lambda sid:probe.BUILD,post_create_delay_ms=1000)
        self.assertEqual(len(threads),4);self.assertTrue(all(r['first_command_success'] for r in rows))

    def test_delay_input_range(self):
        import contextlib,io
        for value in ('-1','60001','nan','inf','0.5'):
            with self.subTest(value=value),contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit) as exc:
                probe.main(['--post-create-delay-ms',value])
            self.assertEqual(exc.exception.code,2)
        for value in (0,200,1000,60000):self.assertEqual(probe.validate_delay(value),value)

    def test_delay_create_failure_does_not_sleep(self):
        class SDK(probe.FakeSDK):
            @classmethod
            def create(cls,**kw):raise RuntimeError('create failed')
        with patch.object(probe.time,'sleep') as sleep:
            r=probe.round_once(1,SDK,{},lambda sid:probe.BUILD,post_create_delay_ms=200)
        sleep.assert_not_called();self.assertIsNone(r['post_create_delay_actual_ms'])

    def test_delay_retention_and_exports(self):
        class SDK(probe.FakeSDK):
            def run(self,*a,**kw):raise RuntimeError('Failed to connect to upstream cluster')
            def set_timeout(self,*a,**kw):pass
            def kill(self,**kw):self.fail('must retain')
        with patch.object(probe.time,'sleep') as sleep:
            r=probe.round_once(1,SDK,{},lambda sid:probe.BUILD,probe.Retention(),200)
        sleep.assert_called_once_with(0.2)
        self.assertTrue(r['cleanup_pending']);self.assertFalse(r['first_command_success'])
        with tempfile.TemporaryDirectory() as d:
            probe.save(Path(d),dict(execution='OFFLINE_SIMULATED',experiment_type='diagnostic',post_create_delay_ms=200),[r])
            meta=json.loads((Path(d)/'metadata.json').read_text())
            self.assertEqual(meta['summary']['failed'],1);self.assertEqual(meta['summary']['first_success'],0)
            self.assertIn('diagnostic',(Path(d)/'summary.md').read_text())
            row=next(csv.DictReader((Path(d)/'rows.csv').read_text(encoding='utf-8-sig').splitlines()))
            self.assertEqual(row['post_create_delay_ms'],'200');self.assertIn('create_to_command_ms',row)
    def test_verify_error_still_cleanup(self):
        r=probe.round_once(1,probe.FakeSDK,{},lambda sid:(_ for _ in ()).throw(ValueError('mock')))
        self.assertTrue(r['cleanup_success']);self.assertTrue(r['stop_dispatch'])
    def test_default_offline(self):
        import e2b
        with tempfile.TemporaryDirectory() as d,patch.object(probe,'ROOT',Path(d)),patch.object(e2b.Sandbox,'create',side_effect=AssertionError('cloud forbidden')):
            self.assertEqual(probe.main([]),0)
    def test_stop_dispatch(self):
        class SDK(probe.FakeSDK):
            def kill(self,**kw):raise RuntimeError('mock')
        rows=probe.dynamic(20,1,SDK,{},lambda sid:probe.BUILD);self.assertEqual(len(rows),1)

    def test_retention_limit_and_lifetime(self):
        killed=[];extended=[]
        class SDK(probe.FakeSDK):
            def run(self,*a,**kw):raise RuntimeError('Failed to connect to upstream cluster')
            def set_timeout(self,seconds,**kw):extended.append(seconds)
            def kill(self,**kw):killed.append(self.sandbox_id)
        rows=probe.dynamic(10,10,SDK,{},lambda sid:dict(buildID=probe.BUILD,endAt='example-expiry',state='running'),retention=probe.Retention())
        self.assertEqual(sum(bool(r.get('cleanup_pending')) for r in rows),2)
        self.assertEqual(len(killed),8);self.assertEqual(extended,[900,900])
        self.assertFalse(any(r['first_command_success'] for r in rows))
        self.assertFalse(any(r['cleanup_success'] is False for r in rows))
        with tempfile.TemporaryDirectory() as d:
            probe.save(Path(d),{'execution':'OFFLINE_SIMULATED'},rows)
            meta=json.loads((Path(d)/'metadata.json').read_text())
            self.assertEqual(len(meta['retained_sandbox_ids']),2)
            self.assertEqual(meta['summary']['cleanup_failures'],0)
            self.assertEqual(meta['summary']['failed'],10)
            self.assertIn(meta['retained_sandbox_ids'][0],(Path(d)/'summary.md').read_text())
    def test_extension_failure(self):
        class SDK(probe.FakeSDK):
            def run(self,*a,**kw):raise RuntimeError('Failed to connect to upstream cluster')
            def set_timeout(self,*a,**kw):raise RuntimeError('unsupported')
            def kill(self,**kw):raise AssertionError('retained must not kill')
        r=probe.round_once(1,SDK,{},lambda sid:probe.BUILD,probe.Retention())
        self.assertTrue(r['cleanup_pending']);self.assertIn('failed_original_180',r['lifetime_extension'])
    def test_non_target_failure_cleans(self):
        class SDK(probe.FakeSDK):
            def run(self,*a,**kw):raise RuntimeError('other failure')
        r=probe.round_once(1,SDK,{},lambda sid:probe.BUILD,probe.Retention())
        self.assertTrue(r['cleanup_success']);self.assertFalse(r.get('cleanup_pending',False))
    def test_retain_mode_success_cleans(self):
        r=probe.round_once(1,probe.FakeSDK,{},lambda sid:probe.BUILD,probe.Retention())
        self.assertTrue(r['cleanup_success'])
    def test_manual_cleanup_allowlist(self):
        import uuid
        sid=str(uuid.uuid4());alive={sid}
        with tempfile.TemporaryDirectory() as d,patch.object(probe,'ROOT',Path(d)):
            folder=Path(d)/'results'/'isolated_sdk_probe'/'experiment';folder.mkdir(parents=True)
            (folder/'metadata.json').write_text(json.dumps(dict(execution='CLOUD',retained_sandbox_ids=[sid])))
            with self.assertRaises(ValueError):probe.cleanup_retained(folder,[str(uuid.uuid4())],alive.remove,lambda s:s not in alive)
            self.assertTrue(probe.cleanup_retained(folder,[sid],alive.remove,lambda s:s not in alive)[0]['absent_verified'])
            # Already absent must not call kill and cannot prove expiry as cause.
            self.assertTrue(probe.cleanup_retained(folder,[sid],lambda s:self.fail('unexpected kill'),lambda s:True)[0]['already_absent'])
    def test_manual_cleanup_failure_recorded(self):
        import uuid
        sid=str(uuid.uuid4())
        with tempfile.TemporaryDirectory() as d,patch.object(probe,'ROOT',Path(d)):
            folder=Path(d)/'results'/'isolated_sdk_probe'/'experiment';folder.mkdir(parents=True)
            (folder/'metadata.json').write_text(json.dumps(dict(execution='CLOUD',retained_sandbox_ids=[sid])))
            def fail(s):raise RuntimeError('secret-must-not-appear')
            rows=probe.cleanup_retained(folder,[sid],fail,lambda s:False)
            self.assertTrue(rows[0]['cleanup_pending']);self.assertFalse(rows[0]['absent_verified'])
            self.assertNotIn('secret-must-not-appear',json.dumps(rows))
