"""Admission fails closed and leaves the original queue untouched."""
import hashlib
import importlib.util
import json
import os
import subprocess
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
    return dict(last_check=check, active={}, log_failures=0,
                error_window=dict(active=False, latest_api_5xx_ts=None, catalog_image_evidence={}))


def incident(stamp, reason='errors'):
    data = probe(stamp, api=reason != 'internal')
    data['active'][reason] = dict(since=stamp, good=0)
    data['error_window']['active'] = reason == 'errors'
    if reason == 'errors':
        data['error_window']['latest_api_5xx_ts'] = stamp - .5
    return data


def images(count, offset=0):
    rows, proofs = [], {}
    for i in range(count):
        key = f'12345678-1234-4123-a123-{offset+i:012x}'
        row = dict(ts=599.5, status=503, method='GET', request_id=key, request={'uri': '/api/example'})
        rows.append(row)
        proofs[hashlib.sha256(key.encode()).hexdigest()] = dict(ts=599.49, status=503)
    return rows, proofs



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

    def test_check_timeouts_require_four_fresh_probes_without_stopping_listener(self):
        db = ['/usr/bin/python3', '-ISB', '/usr/local/libexec/telo-targeted-db.py', '--check']
        (self.root / health.UNIT).mkdir()
        for failure in ('db', 'network'):
            with self.subTest(failure=failure):
                for path in (self.root / 'samples.json', self.root / 'paused',
                             self.root / 'blocked', health.READY):
                    path.unlink(missing_ok=True)
                fail = False
                calls = []

                def command(args):
                    nonlocal fail
                    calls.append(args)
                    if fail and failure == 'db' and args == db:
                        fail = False
                        raise subprocess.TimeoutExpired(args, 4)

                def safety(state):
                    nonlocal fail
                    if fail and failure == 'network':
                        fail = False
                        raise subprocess.TimeoutExpired(health.NFT, 4)

                with patch.object(health, 'safety', side_effect=safety), \
                        patch.object(health, 'windows', return_value=None), \
                        patch.object(health, 'run', side_effect=command), \
                        patch.object(health, 'has_worker', return_value=False):
                    self.tick(100)
                    self.tick(115, queue=1)
                    self.tick(130)
                    fail = True
                    self.tick(145)
                    self.assertFalse(fail)
                    self.assertTrue((self.root / 'paused').is_file())
                    self.assertFalse(health.READY.exists())
                    self.assertFalse((self.root / 'blocked').exists())
                    state = json.loads((self.root / 'samples.json').read_text())
                    self.assertEqual(state['gate']['returns'], [])
                    for t in (160, 160, 175, 175, 190):
                        self.tick(t)
                        self.assertTrue((self.root / 'paused').is_file())
                        self.assertFalse(health.READY.exists())
                    self.tick(205)
                    self.assertTrue(health.READY.is_file())
                    self.assertFalse((self.root / 'paused').exists())
                    state = json.loads((self.root / 'samples.json').read_text())
                    self.assertEqual(state['gate']['returns'], [205])
                    self.assertIn(db, calls)
                    self.assertNotIn(['systemctl', 'stop', '--no-block', health.UNIT], calls)

    def test_timeout_does_not_clear_operator_or_hard_failure(self):
        for reason in ('operator', 'isolation'):
            with self.subTest(reason=reason), \
                    patch.object(health, 'safety', return_value='isolation'), \
                    patch.object(health, 'windows', return_value=None), \
                    patch.object(health, 'run') as command, \
                    patch.object(health, 'has_worker', return_value=False):
                blocked = self.root / 'blocked'
                blocked.write_text(reason + '\n')
                self.tick(100)
                health.safety.side_effect = subprocess.TimeoutExpired(health.NFT, 4)
                self.tick(115)
                self.assertEqual(blocked.read_text().strip(), reason)
                self.assertFalse(health.READY.exists())
                self.assertFalse((self.root / 'paused').exists())
                command.assert_not_called()

    def test_network_timeout_cannot_shorten_incident_quiet_period(self):
        (self.root / health.UNIT).mkdir()
        with patch.object(health, 'safety', return_value=None) as safety, \
                patch.object(health, 'windows', return_value=None), \
                patch.object(health, 'run') as command, \
                patch.object(health, 'has_worker', return_value=False):
            health.GUARD.write_text(json.dumps(incident(100)))
            with patch.object(health.time, 'time', return_value=101):
                health.monitor()
            for t in range(115, 566, 15):
                safety.side_effect = subprocess.TimeoutExpired(health.NFT, 4) if t == 250 else None
                self.tick(t)
                if t < 565:
                    self.assertFalse(health.READY.exists())
                if t == 310:
                    state = json.loads((self.root / 'samples.json').read_text())
                    self.assertEqual(state['gate']['returns'], [])
            self.assertTrue(health.READY.is_file())
            self.assertNotIn(['systemctl', 'stop', '--no-block', health.UNIT],
                             [call.args[0] for call in command.call_args_list])
            self.assertIn(['/usr/bin/python3', '-ISB', '/usr/local/libexec/telo-targeted-db.py', '--check'],
                          [call.args[0] for call in command.call_args_list])

    def test_timeout_during_final_network_recheck_and_real_fault(self):
        with patch.object(health, 'safety', return_value=None) as check, \
                patch.object(health, 'windows', return_value=None), patch.object(health, 'run'):
            self.tick(100, queue=1)
            self.tick(115)
            check.side_effect = [None, subprocess.TimeoutExpired(health.NFT, 4)]
            self.tick(130)
            gate = json.loads((self.root / 'samples.json').read_text())['gate']
            self.assertEqual((gate['need'], gate['good'], gate['returns']), (4, 0, []))
            self.assertFalse(health.READY.exists())
            check.side_effect = None
            check.return_value = 'isolation'
            self.tick(145)
            self.assertEqual((self.root / 'blocked').read_text().strip(), 'isolation')

    def test_only_known_timeouts_can_pause(self):
        for cmd, pressure, reason in [(health.NFT, 'tvk-5xx', 'tvk-5xx'),
                                      (['unknown'], None, 'monitor-TimeoutExpired')]:
            with self.subTest(cmd=cmd), patch.object(health, 'windows', return_value=pressure), \
                    patch.object(health, 'safety', side_effect=subprocess.TimeoutExpired(cmd, 4)):
                blocked = self.root / 'blocked'
                blocked.unlink(missing_ok=True)
                self.tick(100)
                self.assertEqual(blocked.read_text().strip(), reason)
                self.assertFalse(health.READY.exists())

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

    def test_image_proof_requires_matching_telo_id_method_time_and_status(self):
        rows, proof = images(1)
        path = self.root/'caddy'
        for change in ({}, dict(method='HEAD'), dict(status=502), dict(ts=590),
                       dict(request_id=''), dict(request_id=images(1, 1)[0][0]['request_id'])):
            path.write_text(json.dumps(dict(rows[0], **change)) + '\n')
            row = health.sample('telo', path, 300, 600, evidence=proof)
            self.assertEqual((row['total'], row['errors'], row['image_errors']),
                             (1, int(bool(change)), int(not change)))
            self.assertEqual(health.sample('telo', path, 300, 600)['errors'], 1)
            self.assertEqual(health.sample('tvk', path, 300, 600, evidence=proof)['errors'], 1)
        path.write_text((json.dumps(rows[0]) + '\n') * 2)
        self.assertEqual(health.sample('telo', path, 300, 600, evidence=proof)['errors'], 1)
        self.assertEqual(len(proof), 1)
        for bad in (None, {}, [], {'ts': None, 'status': 503}, {'ts': 599.4, 'status': '503'}):
            other = dict.fromkeys(proof, bad)
            self.assertEqual(health.sample('telo', path, 300, 600, evidence=other)['errors'], 2)

    def test_catalog_only_and_mixed_windows_keep_denominator_and_threshold(self):
        rows, proof = images(4)
        path = self.root/'caddy'
        for total, other in [(154, 0), (283, 0), (283, 3), (301, 3), (154, 4)]:
            failures = rows + images(other, 50)[0]
            successes = [dict(ts=410, status=200, duration=.011)] * (total-len(failures))
            path.write_text(''.join(json.dumps(r)+'\n' for r in successes + failures))
            raw = health.sample('telo', path, 300, 600)
            result = health.sample('telo', path, 300, 600, evidence=proof)
            self.assertEqual((result['total'], result['errors'], result['image_errors']), (total, other, 4))
            self.assertEqual((raw['n'], raw['p95']), (result['n'], result['p95']))
            self.assertEqual(health.regression([raw]), '5xx')
            self.assertEqual(health.regression([result]), '5xx' if other >= .01 * total else None)

    def test_december_29_photo_bursts_never_latch_either_window(self):
        # MSK seconds relative to 17:55 and 20:20. Preserve all 11 failures,
        # their actual window boundaries and the original request counts.
        for offsets, counts in [([262.439, 307.957, 308.452, 310.408, 384.413], {1: 255, 2: 154}),
                                ([264.877, 268.309, 666.799, 676.941, 694.002, 727.317], {1: 77, 3: 283})]:
            rows, proofs = images(len(offsets))
            for row, proof, t in zip(rows, proofs.values(), offsets):
                row['ts'], proof['ts'] = 3000 + t + .007, 3000 + t
            path = self.root/'caddy'
            for number, total in counts.items():
                end = 3000 + 300 * number
                n = sum(end-300 <= r['ts'] < end for r in rows)
                valid = [dict(ts=end-10, status=200, duration=.012)] * (total-n)
                path.write_text(''.join(json.dumps(r)+'\n' for r in rows + valid))
                raw = health.sample('telo', path, end-300, end)
                actual = health.sample('telo', path, end-300, end, evidence=proofs)
                self.assertEqual((raw['total'], raw['errors']), (total, n))
                self.assertEqual(health.regression([raw]), '5xx' if n == 4 else None)
                self.assertEqual((actual['errors'], actual['image_errors']), (0, n))
                self.assertIsNone(health.regression([actual]))

    def test_guard_lag_at_window_boundary_holds_burst_without_skipping_siblings(self):
        rows, proof = images(4)
        path, sibling = self.root/'caddy', self.root/'tvk'
        path.write_text(''.join(json.dumps(r)+'\n' for r in rows))
        sibling.write_text('')
        with patch.object(health, 'LOGS', {'telo': path, 'tvk': sibling}), \
                patch.object(health, 'has_payload', return_value=False), \
                patch.object(health, 'safety', return_value=None), \
                patch.object(health.time, 'time', return_value=602):
            data, state = probe(590), {}
            health.decide(state, data, 590)
            health.GUARD.write_text(json.dumps(data))
            self.assertEqual(health.measure(602, state), 'pause')
            self.assertEqual((len(state['telo']), len(state['tvk'])), (0, 1))
            self.assertIsNone(health.windows(616, state, proof, 605))
            self.assertEqual((len(state['telo']), len(state['tvk']), state['end']), (1, 1, 600))
            self.assertEqual(state['telo'][0]['image_errors'], 4)
            self.assertEqual(health.windows(630, {}, {}, 590), 'telo-5xx')
            sibling.write_text(path.read_text())
            self.assertEqual(health.windows(601, {}, {}, 590), 'tvk-5xx')
            self.assertEqual(health.windows(601, {}, proof, 600), 'tvk-5xx')

    def test_only_confirmed_isolated_incidents_get_a_timed_pause(self):
        for good in (0, 1):
            data = incident(100, 'internal')
            data['active']['internal']['good'] = good
            data['last_check']['api'] = bool(good)
            self.assertEqual(health.decide({}, data, 100), 'api-incident')
        state = {}
        self.assertEqual(health.decide(state, incident(100), 100), 'pause')
        for t in range(115, 401, 15):
            state = json.loads(json.dumps(state))
            self.assertEqual(health.decide(state, probe(t), t), 'pause')
            self.assertEqual(health.decide(state, probe(t), t+1), 'pause')
        self.assertEqual(state['gate']['quiet_since'], 115)
        self.assertEqual(health.decide(state, probe(415), 415), 'resume')
        self.assertEqual(state['gate']['returns'], [415])
        self.assertNotIn('quiet_since', state['gate'])
        for bad in [dict(active={'errors': {}}), dict(log_failures=1),
                    dict(active={'internal': {'since': 100, 'good': 0}}),
                    dict(active={'errors': {'since': 101, 'good': 0}}),
                    dict(active={'errors': {'since': 100, 'good': 1}}),
                    dict(active={'errors': {'since': 100, 'good': 0}, 'logs': {}}),
                    dict(last_check=probe(100, db=False)['last_check'])]:
            data = dict(incident(100), **bad)
            self.assertNotIn(health.decide({}, data, 100), (None, 'pause', 'resume'))

    def test_no_return_after_299_seconds_or_after_gap_late_error_or_pressure(self):
        for change in ('299s', 'gap', 'late-error', 'queue', 'incident'):
            state = {}
            health.decide(state, incident(100), 100)
            for t in range(115, 401, 15):
                self.assertEqual(health.decide(state, probe(t), t), 'pause')
            stamp = {'gap': 430, '299s': 414}.get(change, 415)
            data = incident(stamp) if change == 'incident' else probe(stamp, queue=int(change == 'queue'))
            if change == 'late-error':
                data['error_window']['latest_api_5xx_ts'] = 372.4
            self.assertEqual(health.decide(state, data, stamp), 'pause')
            self.assertEqual(state['gate']['returns'], [])
            if change != '299s':
                self.assertIn(state['gate']['quiet_since'], (0, stamp))

    def test_lost_recovery_timer_or_missing_evidence_cannot_downgrade(self):
        for change in ('timer', 'need', 'missing', 'invalid'):
            state = {}
            health.decide(state, incident(100), 100)
            health.decide(state, probe(115), 115)
            data = probe(130)
            if change == 'timer':
                del state['gate']['quiet_since']
            elif change == 'need':
                state['gate']['need'] = 4
            elif change == 'missing':
                del data['error_window']['latest_api_5xx_ts']
            else:
                data['error_window']['latest_api_5xx_ts'] = float('nan')
            self.assertIn(health.decide(state, data, 130), ('invalid-recovery-state', 'invalid-guard'))

    def test_real_burst_and_p95_precedence(self):
        base = dict(n=100, total=100, busy=False, p95=100, errors=0, end=300)
        a = dict(base, busy=True, end=600, p95=120, active_p95=120, active_n=100)
        self.assertEqual(health.regression([base, a, dict(a, end=900, errors=5)]), 'p95')
        with patch.object(health, 'safety', return_value=None), patch.object(health, 'windows'), \
                patch.object(health.time, 'time', return_value=101):
            for reason in ('gmk-5xx', 'tvk-5xx', 'telo-p95', 'telo-5xx'):
                health.windows.return_value = reason
                for data in (probe(100), incident(100), incident(100, 'internal')):
                    health.GUARD.write_text(json.dumps(data))
                    self.assertEqual(health.measure(100, {}), reason)

    def test_only_same_window_fully_correlated_burst_can_recover(self):
        rows, proof = images(4)
        path = self.root/'caddy'
        path.write_text(''.join(json.dumps(r)+'\n' for r in rows))
        events = {key: dict(item, method='GET', source='php', catalog_image=False)
                  for key, item in proof.items()}
        with patch.object(health, 'LOGS', {'telo': path}), \
                patch.object(health, 'has_payload', return_value=False), \
                patch.object(health, 'safety', return_value=None), \
                patch.object(health.time, 'time', return_value=612):
            for change in ('valid', 'missing', 'conflict', 'old', 'caddy', 'logs'):
                data = incident(610)
                data['active']['errors']['since'] = 295 if change == 'old' else 610
                records = data['error_window']['events'] = {k: v.copy() for k, v in events.items()}
                first = next(iter(records))
                if change == 'missing':
                    del records[first]
                if change == 'conflict':
                    records[first]['conflict'] = True
                if change == 'caddy':
                    records[first]['source'] = 'caddy'
                if change == 'logs':
                    data['log_failures'] = 1
                health.GUARD.write_text(json.dumps(data))
                self.assertEqual(health.measure(612, {}), 'pause' if change == 'valid' else 'telo-5xx')

    def test_new_fault_under_admission_lock_cancels_return_without_spending_quota(self):
        for problem in ('fresh-api-error', 'new-incident', 'db'):
            state = {}
            health.decide(state, incident(100), 100)
            for t in range(115, 401, 15):
                health.decide(state, probe(t), t)
            previous = state['gate'].copy()
            self.assertEqual(health.decide(state, probe(415), 415), 'resume')
            data = incident(430) if problem == 'new-incident' else probe(430, db=problem != 'db')
            if problem == 'fresh-api-error':
                data['error_window']['latest_api_5xx_ts'] = 410.1
            health.GUARD.write_text(json.dumps(data))
            with patch.object(health.time, 'time', return_value=431):
                self.assertEqual(health.publish('resume', state, previous), problem != 'db')
            self.assertFalse(health.READY.exists())
            self.assertEqual(state['gate']['returns'], [])
            if problem == 'db':
                self.assertEqual((self.root/'blocked').read_text().strip(), 'database')
            else:
                self.assertEqual(state['gate']['quiet_since'], 0)
                self.assertTrue((self.root/'paused').is_file())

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
