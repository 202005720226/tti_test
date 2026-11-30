import unittest
import core
from test_platform import session,tti_config

class LifecycleTests(unittest.TestCase):
    def test_above_one_day_and_frontend(self):
        from pathlib import Path
        for timeout in (86401,1296000):
            cfg=core.prepare_job(session(),'sandbox',tti_config(lifecycle_mode='timed',timeout=timeout))[1]
            self.assertEqual(cfg['timeout'],timeout)
        html=(Path(core.ROOT)/'static/index.html').read_text(encoding='utf-8')
        self.assertIn('id="sandbox-timeout" type="number" value="1800" min="60" max="1296000"',html)
    def test_continuous(self):
        cfg=core.prepare_job(session(),'sandbox',tti_config(lifecycle_mode='continuous'))[1]
        self.assertEqual(cfg['timeout'],86400)
    def test_timed_legacy(self):
        for extra in ({},{'lifecycle_mode':'timed','timeout':60},{'lifecycle_mode':'timed','timeout':1296000}):
            cfg=core.prepare_job(session(),'sandbox',tti_config(**extra))[1]
            self.assertEqual(cfg['timeout'],extra.get('timeout',1800))
    def test_invalid(self):
        for extra in ({'lifecycle_mode':'forever'},{'lifecycle_mode':None},{'timeout':0},{'timeout':None},{'timeout':1296001},{'lifecycle_mode':'continuous','timeout':60}):
            with self.subTest(extra=extra),self.assertRaises(ValueError):core.prepare_job(session(),'sandbox',tti_config(**extra))
    def test_expiry_public(self):
        self.assertEqual(core.sandbox_public({'end_at':'example'})['end_at'],'example')
