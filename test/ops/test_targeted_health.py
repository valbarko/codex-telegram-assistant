"""Admission fails closed and leaves the original queue untouched."""
import importlib.util
import json
import os
import types
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch, Mock

FILE = Path(__file__).resolve().parents[2] / 'scripts/ops/targeted/telo-targeted-health.py'
spec = importlib.util.spec_from_file_location('health', FILE)
health = importlib.util.module_from_spec(spec)
spec.loader.exec_module(health)


def probe(stamp, **changes):
    check = dict(ts=stamp, api=True, db=True, queue=0, busy=0, closing=0)
    check.update(changes)
    return dict(last_check=check, active={}, log_failures=0, error_window=dict(active=False))


class HealthTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        lock = self.root / 'admission.lock'
        lock.touch()
        for key, value in [('ADMISSION', lock), ('SLICE', self.root), ('READY', self.root/'ready'),
                           ('PRIVATE', self.root), ('GUARD', self.root/'guard')]:
            p = patch.object(health, key, value)
            p.start()
            self.addCleanup(p.stop)
        # Match the root-owned file contract on non-root test machines.
        boot = patch.object(health, 'boot_pending', return_value=False)
        boot.start()
        self.addCleanup(boot.stop)
        real = os.fstat
        def stat(fd):
            info = real(fd)
            if info.st_ino == lock.stat().st_ino:
                return types.SimpleNamespace(st_uid=0, st_mode=info.st_mode)
            return info
        p = patch.object(health.os, 'fstat', side_effect=stat)
        p.start()
        self.addCleanup(p.stop)

    def test_api_unavailable_or_stale(self):
        self.assertIsNone(health.trouble(probe(100), 144))
        for t in (99, 145, 161):
            self.assertEqual(health.decide({}, probe(100), t), 'stale-guard')
        for change in (dict(db=False),dict(db=None),dict(queue=None),dict(queue=False),
                       dict(queue=-1),dict(busy=None),dict(closing=None),dict(api=None)):
            self.assertNotIn(health.decide({},probe(100,**change),120), (None,'pause','resume'))
        for change in [dict(active={'incident': 1}), dict(log_failures=1),
                       dict(error_window={'active': True}), dict(error_window={'active': None})]:
            self.assertEqual(health.decide({},dict(probe(100),**change),120),'api-incident')

    def test_single_backlog_requires_two_distinct_good_samples(self):
        state = {}
        for ts, queue, result in [(100, 1, 'pause'), (100, 1, 'pause'), (115, 0, 'pause'),
                                  (115, 0, 'pause'), (130, 0, 'resume'), (130, 0, None)]:
            self.assertEqual(health.decide(state, probe(ts, queue=queue), ts), result)
            state = json.loads(json.dumps(state))
        self.assertEqual(state['gate']['returns'], [130])

    def test_pressure_escalates_and_does_not_count_time_gaps(self):
        for changed in [dict(queue=1), dict(api=False), dict(closing=1)]:
            state = {}
            for ts, kwargs in [(100, dict(queue=1)), (115, changed), (130, {}), (160, {}),
                               (175, {}), (190, {})]:
                self.assertEqual(health.decide(state, probe(ts, **kwargs), ts), 'pause')
            self.assertEqual(health.decide(state, probe(205), 205), 'resume')
        state = {}
        self.assertEqual(health.decide(state, probe(100, api=False), 100), 'pause')
        self.assertEqual(state['gate']['need'], 4)
        self.assertEqual(health.decide(state, dict(probe(115),active={'internal':{}}),115), 'api-incident')
        self.assertEqual(health.decide(state, probe(115), 115), 'pause')
        self.assertEqual(health.decide(state, probe(114), 116),'invalid-recovery-state')

    def test_new_guard_sample_during_log_scan(self):
        health.GUARD.write_text(json.dumps(probe(101)))
        with patch.object(health, 'safety', return_value=None), \
                patch.object(health, 'windows', return_value=None), \
                patch.object(health.time, 'time', return_value=101.2):
            self.assertIsNone(health.measure(100, {}))

    def test_memory_kill_reset_and_new_boot(self):
        state = {}
        normal = dict(oom='0', oom_kill='0')
        check = health.memory_incident
        self.assertIsNone(check(state, normal, 20, 'a'))
        for event in ('oom', 'oom_kill'):
            self.assertEqual(check(state, {**normal, event: '1'}, 20, 'a'), 'oom')
        self.assertEqual(check(state, normal, 21, 'a'), 'memory-cgroup')
        self.assertEqual(check({'oom': 3}, normal, 20, 'a'), 'oom')
        self.assertIsNone(check(state, normal, 21, 'b'))

    def test_admission_timeout_removes_stale_permission(self):
        health.READY.touch()
        with patch.object(health, 'measure', return_value=None), \
                patch.object(health.fcntl, 'flock', side_effect=BlockingIOError), \
                patch.object(health.time, 'monotonic', side_effect=[0, 12]):
            with self.assertRaises(TimeoutError):
                health.monitor()
        self.assertFalse(health.READY.exists())
        self.assertTrue((self.root / 'blocked').exists())

    def test_pause_must_survive_lost_state(self):
        (self.root / 'paused').touch()
        with patch.object(health, 'measure') as check:
            health.monitor()
            check.assert_not_called()
        self.assertTrue((self.root / 'blocked').exists())
        self.assertFalse(health.READY.exists())

    def test_rate_limit_survives_reload_and_ages_out(self):
        state = {}
        for i in range(4):
            ts = 100+i*60
            for t, queue in [(ts, 1), (ts+15, 0)]:
                self.assertEqual(health.decide(state,probe(t,queue=queue),t),'pause')
            state = json.loads(json.dumps(state))
            self.assertEqual(health.decide(state,probe(ts+30),ts+30),
                             'resume' if i < 3 else 'recovery-limit')
        self.assertIsNone(health.decide(state,probe(2200),2200))
        self.assertEqual(state['gate']['returns'], [])

    def tick(self, ts, **changes):
        health.GUARD.write_text(json.dumps(probe(ts, **changes)))
        with patch.object(health.time, 'time', return_value=ts+1):
            health.monitor()

    def test_timer_recovers_only_admission_and_checks_db(self):
        paused = self.root/'paused'
        with patch.object(health,'safety',return_value=None), patch.object(health,'windows'), \
                patch.object(health,'run') as command:
            health.windows.return_value = None
            self.tick(100)
            self.assertTrue(health.READY.is_file())
            self.tick(115,queue=1)
            self.assertTrue(paused.is_file())
            self.assertFalse(health.READY.exists())
            self.tick(130)
            self.assertTrue(paused.exists())
            self.tick(145)
            self.assertFalse(paused.exists())
            self.assertTrue(health.READY.is_file())
            command.assert_called_once_with(['/usr/bin/python3','-ISB',
                                             '/usr/local/libexec/telo-targeted-db.py','--check'])

    def test_hard_failure_during_pause_and_operator_stop(self):
        with patch.object(health,'safety',return_value=None), patch.object(health,'windows',return_value=None), \
                patch.object(health,'run') as command:
            self.tick(100, queue=1)
            self.tick(115)
            health.safety.return_value = 'isolation'
            self.tick(130)
            health.safety.return_value = None
            for t in (145,160,175,190):
                self.tick(t)
            self.assertEqual((self.root/'blocked').read_text().strip(),'isolation')
            self.assertFalse(health.READY.exists())
            self.assertFalse((self.root/'paused').exists())
            command.assert_not_called()
            self.assertEqual(health.windows.call_count,7)

    def test_recovery_rechecks_safety_before_admitting(self):
        for cause in ('db-error', 'isolation', 'new-backlog'):
            state = {}
            health.decide(state, probe(100,queue=1), 100)
            health.decide(state, probe(115), 115)
            health.GUARD.write_text(json.dumps(probe(130)))
            def check(cmd):
                if cause=='db-error':
                    raise RuntimeError('No DB')
                if cause=='new-backlog':
                    health.GUARD.write_text(json.dumps(probe(145,queue=1)))
            with patch.object(health,'safety',side_effect=[None, 'isolation' if cause=='isolation' else None]), \
                    patch.object(health,'windows',return_value=None), patch.object(health,'run',side_effect=check), \
                    patch.object(health.time,'time',return_value=145):
                if cause=='db-error':
                    with self.assertRaises(RuntimeError):
                        health.measure(130,state)
                else:
                    self.assertEqual(health.measure(130,state),'isolation' if cause=='isolation' else 'pause')

    def test_comparable_nonoverlapping_windows(self):
        base = dict(n=100, total=100, busy=False, p95=100, errors=0, end=300)
        a = dict(base, busy=True, end=600, p95=120, active_p95=120, active_n=100)
        b = dict(a, end=900)
        self.assertEqual(health.regression([base, a, b]), 'p95')
        for change in [dict(active_p95=115), dict(active_n=16), dict(end=1200), dict(busy=False), dict(n=500)]:
            self.assertIsNone(health.regression([base, a, dict(b, **change)]))
        self.assertIsNone(health.regression([a, b]))
        self.assertEqual(health.regression([dict(base, errors=3)]), '5xx')

    def test_prior_spikes_do_not_belong_to_a_late_job(self):
        state = {}
        for ts, busy in [(570, False), (582, True), (598, True), (612, False), (630, False)]:
            health.activity(state, ts, busy)
        self.assertEqual(state['intervals'], [[582, 598], [598, 612]])
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'log'
            row = dict(request={'uri': '/api/example'}, status=200)
            path.write_text(''.join(json.dumps(dict(row, ts=t, duration=ms/1000)) + '\n'
                                    for t, ms in [(340, 26), (400, 28)] + [(550, 3)] * 18
                                    + [(600, 20)] * 20 + [(615, 50)] * 4))
            a = health.sample('tvk', path, 300, 600, state['intervals'])
            b = health.sample('tvk', path, 600, 900, state['intervals'])
        self.assertEqual((a['p95'], a['active_n'], a['active_p95']), (26, 0, None))
        self.assertEqual((b['n'], b['active_n'], b['active_p95']), (24, 20, 20))
        base = dict(n=20, busy=False, p95=16, end=300)
        a.update(busy=True, end=600)
        b.update(busy=True, end=900)
        self.assertIsNone(health.regression([base, a, b]))
        self.assertEqual(health.regression([base, dict(a, active_n=20, active_p95=26), b]), 'p95')
        self.assertEqual(health.regression([base, dict(a, errors=3)]), '5xx')

    def test_gaps_and_legacy_samples_are_not_active_evidence(self):
        state = {}
        for t in (550, 580, 675, 694):
            health.activity(state, t, True)
        self.assertEqual(state['intervals'], [[550, 580], [675, 694]])
        health.activity(state, 1240, False)
        self.assertEqual(state['intervals'], [])
        base = dict(n=20, busy=False, p95=16, end=300)
        old = dict(base, busy=True, p95=45, end=600, errors=0)
        self.assertIsNone(health.regression([base, old, dict(old, end=900)]))

    def test_sticky_drain_on_monitor_failure(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            ready = root / 'ready'
            ready.touch()
            with patch.object(health, 'PRIVATE', root), patch.object(health, 'READY', ready), \
                    patch.object(health, 'SLICE', root), patch.object(health, 'run') as command, \
                    patch.object(health, 'measure', side_effect=ValueError) as read, \
                    patch.object(health, 'windows'), \
                    patch.object(health, 'has_worker', side_effect=[True, False]):
                (root / health.UNIT).mkdir()
                health.monitor()
                self.assertFalse(ready.exists())
                command.assert_not_called()
                health.monitor()
                read.assert_called_once()
                command.assert_called_once_with(['systemctl', 'stop', '--no-block', health.UNIT])

    def test_network_only_applies_to_one_account(self):
        rules = health.rules(999, {41001}, True)
        self.assertEqual(rules.count('delete table'), 1)
        self.assertNotIn('inet telo_ci', rules)
        self.assertIn('3306', rules)
        for network in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '169.254.0.0/16',
                        'fc00::/7', 'fe80::/10'):
            self.assertIn(network, rules)
        self.assertLess(rules.index('127.0.0.53'), rules.index('10.0.0.0/8'))
        self.assertLess(rules.index('41001'), rules.index('32768-60999'))
        self.assertIn('meta skuid 999 fib daddr type local reject', rules)
        for uid, ports in [(0, set()), (7, {99999})]:
            with self.assertRaises(ValueError):
                health.rules(uid, ports, False)

    def test_only_bounded_aggregate_is_retained(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'log'
            row = dict(ts=450, request={'uri': '/api/example?private=1'}, status=200, duration=.345)
            path.write_text(''.join(json.dumps(dict(row, **x)) + '\n' for x in [
                {}, dict(status=503), dict(ts=600), dict(request={'uri': '/other'})]))
            self.assertEqual(health.sample('tvk', path, 300, 600),
                             {'n': 1, 'total': 2, 'p95': 345, 'errors': 1, 'active_n': 0, 'active_p95': None})


if __name__ == '__main__':
    unittest.main()
