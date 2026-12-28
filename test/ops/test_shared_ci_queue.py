"""Fail-closed queue safety contracts; real processes are exercised on Linux."""
import importlib.util
import hashlib
import json
import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch, Mock

FILE = Path(__file__).resolve().parents[2] / 'scripts/ops/shared-ci-queue.py'
spec = importlib.util.spec_from_file_location('queue_gate', FILE)
queue = importlib.util.module_from_spec(spec)
spec.loader.exec_module(queue)


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name in ['ROOT', 'PROC', 'CGROUP']:
            target = self.root / name
            target.mkdir()
            p = patch.object(queue, name, target)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(queue, 'SLOTS_FILE', self.root / 'capacity.json')
        p.start()
        self.addCleanup(p.stop)
        self.unit = next(iter(queue.RUNNERS))
        self.context = {'unit': self.unit, 'tracking_id': 'test-marker', 'repository': 'valbarko/telovporiadke',
                        'workflow': 'check', 'job': 'check',
                        'worker': {'pid': 123, 'start': 456, 'group': '/system.slice/system-valci.slice/' + self.unit}}
        p = patch.object(queue, 'TARGETED_HEALTH', self.root / 'health')
        p.start()
        self.addCleanup(p.stop)
        queue.TARGETED_HEALTH.mkdir()
        for unit in queue.RUNNERS:
            (queue.ROOT / unit).mkdir()

    def test_lost_keeper_latch_blocks_next_job(self):
        queue.write_state(self.context, 'holding', 'worker')
        with self.assertRaisesRegex(RuntimeError, 'Unreleased CI lease'):
            queue.check_latches()
        # Starting the next hook must not overwrite the earlier worker's lease.
        self.assertEqual(queue.load_state(self.unit)['worker']['pid'], 123)

    def test_only_terminal_leases_allow_admission(self):
        queue.write_state(self.context, 'released', 'complete')
        queue.check_latches()
        queue.write_state(self.context, 'incident', 'keeper-failed')
        with self.assertRaises(RuntimeError):
            queue.check_latches()

    def test_corrupt_or_foreign_cgroup_state_fails_closed(self):
        queue.state_path(self.unit).write_text('not json')
        with self.assertRaises(ValueError):
            queue.check_latches()
        context = {**self.context, 'worker': {**self.context['worker'], 'group': '/system.slice/mysql.service'}}
        queue.write_state(context, 'holding')
        with self.assertRaisesRegex(RuntimeError, 'Invalid queue state'):
            queue.check_latches()

    def test_atomic_state_is_private_and_refuses_symlinks(self):
        queue.write_state(self.context, 'holding')
        self.assertEqual(queue.state_path(self.unit).stat().st_mode & 0o777, 0o640)
        queue.state_path(self.unit).unlink()
        target = self.root / 'preserve'
        target.write_text('preserve')
        queue.state_path(self.unit).symlink_to(target)
        with self.assertRaises(RuntimeError):
            queue.write_state(self.context, 'released')
        self.assertEqual(target.read_text(), 'preserve')

    def test_worker_pid_reuse_is_not_original_worker(self):
        with patch.object(queue, 'read_process', return_value={'start': 457, 'state': 'S'}):
            self.assertFalse(queue.same_process(self.context['worker']))
        with patch.object(queue, 'read_process', return_value={'start': 456, 'state': 'Z'}):
            self.assertFalse(queue.same_process(self.context['worker']))

    def test_orphan_scan_only_matches_marker_and_does_not_return_environment(self):
        cg = queue.CGROUP / self.context['worker']['group'].lstrip('/')
        cg.mkdir(parents=True)
        (cg / 'cgroup.procs').write_text('123\n124\n125\n')
        for pid, marker in [(123, 'test-marker'), (124, 'other'), (125, '')]:
            p = queue.PROC / str(pid)
            p.mkdir()
            (p / 'environ').write_bytes(b'SECRET=not-output\0RUNNER_TRACKING_ID=' + marker.encode() + b'\0')
        with patch.object(queue, 'read_process', return_value={'start': 456, 'state': 'S'}):
            self.assertEqual(queue.marker_processes(self.context), [123])
        with patch.object(queue, 'read_process', return_value={'start': 456, 'state': 'S'}), \
                patch.object(queue, 'has_marker', side_effect=PermissionError('denied')):
            with self.assertRaises(PermissionError):
                queue.marker_processes(self.context)

    def test_light_allowlist_is_exact_and_unknown_jobs_are_heavy(self):
        light = {**self.context, 'workflow': 'Site placeholder', 'job': 'validate'}
        with patch.object(queue, 'worker_context', return_value=light), patch.object(queue, 'open_lock') as lock:
            queue.hook()
            lock.assert_not_called()
        with patch.object(queue, 'worker_context', return_value={**light, 'workflow': 'another'}), \
                patch.object(queue, 'try_admit', side_effect=RuntimeError('heavy lock required')):
            with self.assertRaisesRegex(RuntimeError, 'heavy lock required'):
                queue.hook()

    def test_keeper_exec_has_no_job_environment_and_waits_for_ack(self):
        child = Mock()
        # Separate from actual Popen/FD ownership: test the missing-ack branch.
        with patch.object(queue.subprocess, 'Popen', return_value=child) as launch, \
                patch.object(queue.json, 'dump'), \
                patch.object(queue.select, 'select', return_value=([], [], [])):
            with self.assertRaisesRegex(RuntimeError, 'did not acknowledge'):
                queue.start_keeper(55, self.context)
            self.assertEqual(launch.call_args.kwargs['env'], {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
            self.assertTrue(launch.call_args.kwargs['start_new_session'])
            child.terminate.assert_called_once()

    def test_wait_timeout_is_bounded(self):
        with patch.object(queue, 'try_admit', return_value=None), \
                patch.object(queue.time, 'monotonic', side_effect=[0, 2]):
            with self.assertRaisesRegex(RuntimeError, 'wait exceeded'):
                queue.acquire(self.context, limit=1)

    def test_default_wait_survives_more_than_thirty_minutes(self):
        with patch.object(queue, 'try_admit', side_effect=[None, 2]), \
                patch.object(queue.time, 'monotonic', side_effect=[0, 3601]), \
                patch.object(queue.time, 'sleep'):
            self.assertEqual(queue.acquire(self.context), 2)

    def test_legacy_capacity_defaults_to_one_and_invalid_policy_fails_closed(self):
        self.assertEqual(queue.read_capacity(), 1)
        queue.SLOTS_FILE.write_text('{"slots": 3}')
        with patch.object(queue.os, 'fstat', return_value=types.SimpleNamespace(st_mode=0o100644, st_uid=0)):
            with self.assertRaisesRegex(RuntimeError, 'Invalid CI capacity'):
                queue.read_capacity()
            queue.SLOTS_FILE.write_text('{"slots": true}')
            with self.assertRaisesRegex(RuntimeError, 'Invalid CI capacity'):
                queue.read_capacity()
            queue.SLOTS_FILE.write_text('{"slots": 2}')
            self.assertEqual(queue.read_capacity(), 2)

    def test_live_holder_allows_another_unit_but_not_same_unit(self):
        queue.write_state(self.context, 'holding')
        fd = os.open(self.root / 'occupied.lock', os.O_CREAT | os.O_RDONLY, 0o600)
        with patch.object(queue, 'open_lock', return_value=fd), \
                patch.object(queue.fcntl, 'flock', side_effect=BlockingIOError):
            queue.check_latches(allow_active=True, requesting_unit='another')
        with self.assertRaisesRegex(RuntimeError, 'Unreleased CI lease'):
            queue.check_latches(allow_active=True, requesting_unit=self.unit)

    def test_free_slot_with_nonterminal_legacy_lease_blocks_admission(self):
        queue.write_state(self.context, 'holding')
        fd = os.open(self.root / 'lost-keeper.lock', os.O_CREAT | os.O_RDONLY, 0o600)
        with patch.object(queue, 'open_lock', return_value=fd), \
                patch.object(queue.fcntl, 'flock'):
            with self.assertRaisesRegex(RuntimeError, 'Unreleased CI lease'):
                queue.check_latches(allow_active=True, requesting_unit='another')

    def test_second_slot_is_admitted_when_first_is_busy(self):
        paths = [self.root / name for name in ['guard', 'first', 'second']]
        fds = [os.open(path, os.O_CREAT | os.O_RDONLY, 0o600) for path in paths]
        def flock(fd, flags):
            if fd == fds[1]:
                raise BlockingIOError()
        with patch.object(queue, 'open_root_lock', return_value=fds[0]), \
                patch.object(queue, 'open_lock', side_effect=fds[1:]), \
                patch.object(queue, 'check_latches'), patch.object(queue, 'read_capacity', return_value=2), \
                patch.object(queue.fcntl, 'flock', side_effect=flock), patch.object(queue, 'start_keeper') as keep:
            self.assertEqual(queue.try_admit(self.context), 2)
            self.assertEqual(keep.call_args.args[1]['slot'], 2)
        for fd in fds:
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_indeterminate_freeze_error_still_thaws_listener(self):
        fd = os.open(self.root / 'recovery.lock', os.O_CREAT | os.O_RDWR, 0o600)
        calls = []
        def run(*args):
            calls.append(args)
            if args[1] == 'freeze':
                raise RuntimeError('freeze timed out after kernel accepted it')
        fake = types.SimpleNamespace(properties=lambda u: {'ActiveState': 'active', 'FreezerState': 'running'}, run=run)
        guard = os.open(self.root / 'guard.lock', os.O_CREAT | os.O_RDONLY, 0o600)
        with patch.object(queue, 'open_root_lock', return_value=guard), \
                patch.object(queue, 'open_lock', return_value=fd), patch.object(queue, 'budget_module', return_value=fake):
            with self.assertRaisesRegex(RuntimeError, 'freeze timed out'):
                queue.recover(self.unit)
        self.assertEqual(calls, [('systemctl', 'freeze', self.unit), ('systemctl', 'thaw', self.unit)])

    def test_recovery_preserves_another_operations_freeze(self):
        fd = os.open(self.root / 'recovery.lock', os.O_CREAT | os.O_RDWR, 0o600)
        fake = types.SimpleNamespace(properties=lambda u: {'ActiveState': 'active', 'FreezerState': 'frozen'}, run=Mock())
        guard = os.open(self.root / 'guard.lock', os.O_CREAT | os.O_RDONLY, 0o600)
        with patch.object(queue, 'open_root_lock', return_value=guard), \
                patch.object(queue, 'open_lock', return_value=fd), patch.object(queue, 'budget_module', return_value=fake):
            with self.assertRaisesRegex(RuntimeError, 'already frozen'):
                queue.recover(self.unit)
        fake.run.assert_not_called()

    def test_recovery_refuses_production_before_inspection(self):
        with patch.object(queue, 'open_lock') as lock:
            with self.assertRaisesRegex(RuntimeError, 'managed CI units'):
                queue.recover('mysql.service')
        lock.assert_not_called()

    def test_install_failure_removes_only_unchanged_owned_files(self):
        module = queue.budget_module()
        backup_root = self.root / 'backups'
        backup_root.mkdir()
        paths = {self.root / 'installed/one': b'one', self.root / 'installed/two': b'two'}
        workspace = self.root / 'runner'
        workspace.mkdir()
        (workspace / '.env').write_text('LANG=C.UTF-8\n')
        calls = []
        def run(*args):
            calls.append(args)
            if args[:2] == ('systemctl', 'show'):
                if 'WorkingDirectory' in args:
                    return str(workspace)
                return 'User=' + queue.RUNNERS[args[2]][0] + '\nEnvironment='
            if args[0] == 'systemd-analyze':
                (self.root / 'installed/two').write_bytes(b'operator-change')
                raise RuntimeError('unit validation failed')
            return ''
        with patch.object(module, 'preflight'), patch.object(module, 'properties', return_value={}), \
                patch.object(module, 'in_target', return_value=True), patch.object(module, 'run', side_effect=run), \
                patch.object(queue, 'budget_module', return_value=module), patch.object(queue, 'BACKUPS', backup_root), \
                patch.object(queue, 'ROOT', self.root / 'not-created-yet'), \
                patch.object(queue, 'installed_files', return_value=paths), patch.object(queue.grp, 'getgrnam', side_effect=KeyError):
            backup = backup_root / 'shared-ci-queue-fixture'
            with self.assertRaisesRegex(RuntimeError, 'unit validation failed'):
                queue.install(backup)
        self.assertFalse((self.root / 'installed/one').exists())
        self.assertEqual((self.root / 'installed/two').read_bytes(), b'operator-change')
        self.assertTrue((backup / 'manifest.json').is_file())
        self.assertEqual((backup / 'manifest.json').stat().st_mode & 0o777, 0o600)
        self.assertEqual(calls[-1], ('systemctl', 'daemon-reload'))
        self.assertFalse(any('stop' in c or 'restart' in c for c in calls))

    def test_reconcile_never_restarts_holding_or_incident_listener(self):
        queue.write_state(self.context, 'holding')
        fake = types.SimpleNamespace(
            UNITS=list(queue.RUNNERS), SLICE='system-valci.slice', properties=lambda u: {},
            in_target=lambda state, target: True,
            reconcile=Mock(return_value={'pending': [], 'migrated': []}))
        with patch.object(queue, 'budget_module', return_value=fake), \
                patch.object(queue, 'runtime_enabled', return_value=False):
            result = queue.reconcile()
        self.assertNotIn(self.unit, fake.reconcile.call_args.kwargs['restart_units'])
        self.assertIn(self.unit, [r['unit'] for r in result['pending']])

    def test_production_runner_is_not_hooked(self):
        files = queue.installed_files()
        self.assertEqual(len(files), 8)
        self.assertFalse(any('/actions-runner.service.d/' in str(p) for p in files))
        self.assertFalse(any('mysql.service.d' in str(p) or 'php' in str(p) for p in files))
        self.assertNotIn('actions-runner.service', queue.RUNNERS)
        for p, value in files.items():
            if p.name == '95-shared-ci-queue.conf':
                self.assertNotIn(b'ExecStart=', value)
                self.assertNotIn(b'EnvironmentFile=', value)

    def test_started_hook_uses_runner_supported_shell_extension(self):
        self.assertEqual(queue.HOOK, Path('/usr/local/libexec/shared-ci-queue-hook.sh'))
        files = queue.installed_files()
        self.assertIn(queue.HOOK, files)
        self.assertTrue(files[queue.HOOK].startswith(b'#!/bin/sh\n'))
        for path, content in files.items():
            if path.name == '95-shared-ci-queue.conf':
                self.assertIn(b'ACTIONS_RUNNER_HOOK_JOB_STARTED=' + str(queue.HOOK).encode(), content)

    def test_targeted_heartbeat_precedes_slot_claim(self):
        sample = types.SimpleNamespace(st_mode=0o100644, st_uid=0, st_mtime=100)
        path = Mock()
        path.lstat.return_value = sample
        with patch.object(queue.time, 'time', return_value=144):
            self.assertTrue(queue.targeted_ready(path))
            sample.st_mode = 0o100666
            self.assertFalse(queue.targeted_ready(path))
            sample.st_mode = 0o100644
            sample.st_mtime = 99
            self.assertFalse(queue.targeted_ready(path))
        with patch.object(queue, 'targeted_ready', return_value=False), \
                patch.object(queue, 'open_root_lock', return_value=os.open(self.root, os.O_RDONLY)), \
                patch.object(queue, 'open_lock') as slots:
            with self.assertRaisesRegex(RuntimeError, 'paused'):
                queue.try_admit(dict(self.context, unit=queue.TARGETED))
            slots.assert_not_called()

    def test_verified_pause_waits_outside_locks_without_claiming_slot(self):
        guard = self.root/'admission.lock'
        guard.touch()
        ctx = dict(self.context, unit=queue.TARGETED)
        with patch.object(queue, 'open_root_lock', side_effect=lambda n: os.open(guard,os.O_RDONLY)), \
                patch.object(queue, 'targeted_ready', side_effect=lambda p=None: p is not None), \
                patch.object(queue, 'open_lock') as slots, patch.object(queue, 'start_keeper') as keeper:
            self.assertIsNone(queue.try_admit(ctx))
            with guard.open() as handle:
                queue.fcntl.flock(handle,queue.fcntl.LOCK_EX | queue.fcntl.LOCK_NB)
            slots.assert_not_called()
            keeper.assert_not_called()

    def test_stale_pause_or_conflicting_markers_cannot_authorize(self):
        (queue.TARGETED_HEALTH/'paused').touch()
        with patch.object(queue,'targeted_ready',side_effect=lambda p=None:p is None), \
                patch.object(queue,'open_root_lock',return_value=os.open(self.root,os.O_RDONLY)), \
                patch.object(queue,'open_lock') as slots:
            with self.assertRaisesRegex(RuntimeError,'paused'):
                queue.try_admit(dict(self.context,unit=queue.TARGETED))
            slots.assert_not_called()

    def test_targeted_is_heavy_and_only_approved_pairs_are_admitted(self):
        context = {**self.context, 'unit': queue.TARGETED}
        for workflow, job in queue.TARGETED_JOBS:
            env = dict(GITHUB_ACTOR='valbarko', TELO_CI_TARGETED='1', GITHUB_REF='refs/heads/main',
                       GITHUB_EVENT_NAME='push' if job == 'check' else 'workflow_dispatch')
            file = 'check.yml' if job == 'check' else 'targeted-pilot.yml'
            env['GITHUB_WORKFLOW_REF'] = f'valbarko/telovporiadke/.github/workflows/{file}@refs/heads/main'
            with patch.dict(os.environ, env, clear=True), patch.object(queue, 'worker_context', return_value={**context, 'workflow': workflow, 'job': job}), \
                    patch.object(queue, 'acquire', return_value=2) as acquire:
                queue.hook()
                acquire.assert_called_once()
        for workflow, job in [('Site placeholder', 'validate'), ('check', 'replay'), ('Targeted pilot', 'check'), ('', '')]:
            with patch.object(queue, 'worker_context', return_value={**context, 'workflow': workflow, 'job': job}), \
                    patch.object(queue, 'acquire') as acquire:
                with self.assertRaisesRegex(RuntimeError, 'not allowed'):
                    queue.hook()
                acquire.assert_not_called()

    def test_targeted_source_and_identity(self):
        context = dict(workflow='check', job='check')
        env = dict(GITHUB_ACTOR='valbarko', TELO_CI_TARGETED='1', GITHUB_EVENT_NAME='pull_request',
                   GITHUB_REF='refs/pull/42/merge', GITHUB_BASE_REF='main',
                   GITHUB_WORKFLOW_REF='valbarko/telovporiadke/.github/workflows/check.yml@refs/pull/42/merge')
        self.assertTrue(queue.trusted_targeted_job(context, env))
        for key in env:
            self.assertFalse(queue.trusted_targeted_job(context, dict(env, **{key: 'other'})), key)
        self.assertFalse(queue.trusted_targeted_job(dict(workflow='Targeted pilot', job='replay'), env))

    def test_targeted_worker_checks_user_repository_and_cgroup(self):
        group = '/system.slice/system-valci.slice/' + queue.TARGETED
        worker = {'pid': 123, 'start': 456, 'comm': 'Runner.Worker', 'group': group}
        env = {'SHARED_CI_QUEUE_UNIT': queue.TARGETED, 'GITHUB_REPOSITORY': 'valbarko/telovporiadke',
               'RUNNER_TRACKING_ID': 'marker', 'GITHUB_WORKFLOW': 'check', 'GITHUB_JOB': 'check'}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(queue.pwd, 'getpwnam', return_value=types.SimpleNamespace(pw_uid=42)) as user, \
                patch.object(queue.os, 'geteuid', return_value=42), \
                patch.object(queue, 'read_process', return_value=worker):
            self.assertEqual(queue.worker_context()['unit'], queue.TARGETED)
            user.assert_called_with('telo-ci-targeted')
            os.environ['GITHUB_REPOSITORY'] = 'valbarko/other'
            with self.assertRaisesRegex(RuntimeError, 'repository mismatch'):
                queue.worker_context()
            os.environ['GITHUB_REPOSITORY'] = 'valbarko/telovporiadke'
            worker['group'] = '/system.slice/other.service'
            with self.assertRaisesRegex(RuntimeError, 'outside expected'):
                queue.worker_context()
        with patch.dict(os.environ, env, clear=True), \
                patch.object(queue.pwd, 'getpwnam', return_value=types.SimpleNamespace(pw_uid=42)), \
                patch.object(queue.os, 'geteuid', return_value=43):
            with self.assertRaisesRegex(RuntimeError, 'identity'):
                queue.worker_context()

    def test_targeted_lease_participates_in_latches_and_recovery(self):
        (queue.ROOT / queue.TARGETED).mkdir()
        context = {**self.context, 'unit': queue.TARGETED,
                   'worker': {**self.context['worker'], 'group': '/system.slice/system-valci.slice/' + queue.TARGETED}}
        queue.write_state(context, 'incident', 'orphaned-payload')
        with self.assertRaisesRegex(RuntimeError, 'Unreleased CI lease'):
            queue.check_latches(allow_active=True, requesting_unit=self.unit)
        guard = os.open(self.root / 'guard', os.O_CREAT | os.O_RDONLY, 0o600)
        slot = os.open(self.root / 'slot', os.O_CREAT | os.O_RDONLY, 0o600)
        fake = types.SimpleNamespace(properties=lambda u: {'ActiveState': 'active', 'FreezerState': 'running'}, run=Mock())
        with patch.object(queue, 'optional_loaded', return_value=True), \
                patch.object(queue, 'open_root_lock', return_value=guard), patch.object(queue, 'open_lock', return_value=slot), \
                patch.object(queue, 'budget_module', return_value=fake), patch.object(queue, 'same_process', return_value=False), \
                patch.object(queue, 'marker_processes', return_value=[]):
            self.assertEqual(queue.recover(queue.TARGETED), {'recovered': queue.TARGETED})
        self.assertEqual(fake.run.call_args_list[0].args, ('systemctl', 'freeze', queue.TARGETED))
        self.assertEqual(fake.run.call_args_list[1].args, ('systemctl', 'thaw', queue.TARGETED))
        self.assertEqual(queue.load_state(queue.TARGETED)['status'], 'released')
        queue.check_latches()

    def test_optional_unit_absent_or_loaded_and_errors_are_distinguished(self):
        for state, expected in [('not-found', False), ('loaded', True)]:
            result = types.SimpleNamespace(stdout=state + '\n', check_returncode=Mock())
            with patch.object(queue.subprocess, 'run', return_value=result):
                self.assertEqual(queue.optional_loaded(queue.TARGETED), expected)
        result = types.SimpleNamespace(stdout='', check_returncode=Mock(side_effect=RuntimeError('systemctl failed')))
        with patch.object(queue.subprocess, 'run', return_value=result):
            with self.assertRaisesRegex(RuntimeError, 'systemctl failed'):
                queue.optional_loaded(queue.TARGETED)
        with patch.object(queue, 'optional_loaded', return_value=False):
            self.assertFalse(queue.runtime_enabled(queue.TARGETED))
            with self.assertRaisesRegex(RuntimeError, 'absent'):
                queue.recover(queue.TARGETED)

    def test_targeted_runtime_requires_hook_unit_and_group(self):
        process = queue.PROC / '123'
        process.mkdir()
        (process / 'environ').write_bytes(
            b'ACTIONS_RUNNER_HOOK_JOB_STARTED=' + str(queue.HOOK).encode() + b'\0'
            + b'SHARED_CI_QUEUE_UNIT=' + queue.TARGETED.encode() + b'\0')
        (process / 'status').write_text('Groups:\t55 66\n')
        fake = types.SimpleNamespace(properties=lambda u: {'MainPID': '123'})
        with patch.object(queue, 'optional_loaded', return_value=True), \
                patch.object(queue, 'budget_module', return_value=fake), \
                patch.object(queue.grp, 'getgrnam', return_value=types.SimpleNamespace(gr_gid=55)):
            self.assertTrue(queue.runtime_enabled(queue.TARGETED))
            (process / 'status').write_text('Groups:\t66\n')
            self.assertFalse(queue.runtime_enabled(queue.TARGETED))
            (process / 'status').write_text('Groups:\t55\n')
            (process / 'environ').write_bytes(b'SHARED_CI_QUEUE_UNIT=other\0')
            self.assertFalse(queue.runtime_enabled(queue.TARGETED))

    def test_targeted_is_never_installed_or_reconciled_by_shared_management(self):
        files = queue.installed_files()
        self.assertFalse(any(queue.TARGETED in str(p) for p in files))
        self.assertFalse(any(queue.TARGETED.encode() in content for path, content in files.items() if path != queue.LIBRARY))
        fake = types.SimpleNamespace(UNITS=list(queue.RUNNERS), SLICE='system-valci.slice',
                                     properties=lambda u: {}, in_target=lambda s, t: True,
                                     reconcile=Mock(return_value={'pending': [], 'migrated': []}))
        with patch.object(queue, 'budget_module', return_value=fake), patch.object(queue, 'runtime_enabled', return_value=False):
            queue.reconcile()
        self.assertNotIn(queue.TARGETED, fake.reconcile.call_args.kwargs['restart_units'])

    def test_shared_rollback_refuses_while_targeted_is_provisioned_or_has_state(self):
        with patch.object(queue, 'optional_loaded', return_value=True):
            with self.assertRaisesRegex(RuntimeError, 'Deprovision'):
                queue.rollback(self.root / 'unused')
        (queue.ROOT / queue.TARGETED).mkdir()
        with patch.object(queue, 'optional_loaded', return_value=False):
            with self.assertRaisesRegex(RuntimeError, 'Deprovision'):
                queue.rollback(self.root / 'unused')


if __name__ == '__main__':
    unittest.main()
