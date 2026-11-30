import unittest
from pathlib import Path
import core
from test_platform import session, tti_config

class ConcurrencyLimits(unittest.TestCase):
    def test_boundaries_all_parallel_modes(self):
        for mode in ('none','parallel_delay','serial_create','wave_burst'):
            for count in (10,20,30,50,51):
                with self.subTest(mode=mode,count=count):
                    cfg=tti_config(mode='parallel',diagnostic=mode,runs=count,concurrency=count,wave_count=1)
                    if count==51:
                        with self.assertRaises(ValueError):core.prepare_job(session(),'tti',cfg)
                    else:self.assertEqual(core.prepare_job(session(),'tti',cfg)[1]['concurrency'],count)

    def test_runs_and_wave_constraints(self):
        for cfg in (tti_config(mode='parallel',runs=49,concurrency=50),
                    tti_config(mode='parallel',diagnostic='wave_burst',runs=100,concurrency=50,wave_count=3),
                    tti_config(mode='parallel',diagnostic='wave_burst',runs=150,concurrency=50,wave_count=3)):
            with self.assertRaises(ValueError):core.prepare_job(session(),'tti',cfg)
        cfg=tti_config(mode='parallel',diagnostic='wave_burst',runs=100,concurrency=50,wave_count=2)
        self.assertEqual(core.prepare_job(session(),'tti',cfg)[1]['runs'],100)

    def test_serial_and_defaults(self):
        self.assertEqual(core.prepare_job(session(),'tti',tti_config(mode='serial',concurrency=50))[1]['concurrency'],1)
        self.assertEqual(core.prepare_job(session(),'tti',tti_config(mode='parallel'))[1]['concurrency'],3)

    def test_frontend_limit(self):
        html=(Path(core.ROOT)/'static/index.html').read_text(encoding='utf-8')
        self.assertIn('id="tti-concurrency" type="number" value="1" min="1" max="50"',html)
