"""Admission fails closed and leaves the original queue untouched."""
import importlib.util
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

FILE = Path(__file__).resolve().parents[2] / 'scripts/ops/targeted/telo-targeted-health.py'
spec = importlib.util.spec_from_file_location('health', FILE)
health = importlib.util.module_from_spec(spec)
spec.loader.exec_module(health)


class HealthTests(unittest.TestCase):
    def test_api_unavailable_or_stale(self):
        data = dict(last_check=dict(ts=100, api=True, db=True, queue=0),
                    active={}, log_failures=0, error_window=dict(active=[]))
        self.assertTrue(health.healthy(data, 148))
        self.assertFalse(health.healthy(data, 160))
        self.assertFalse(health.healthy(data, 90))
        for key in ['api', 'db', 'queue']:
            altered = dict(data['last_check'])
            altered[key] = not altered[key]
            self.assertFalse(health.healthy(dict(data, last_check=altered), 135))
        for mutation in [dict(active={'incident': 1}), dict(log_failures=1),
                         dict(error_window={'active': ['timeout']})]:
            self.assertFalse(health.healthy(dict(data, **mutation), 120))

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
