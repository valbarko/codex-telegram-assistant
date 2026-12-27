#!/usr/bin/env python3
"""Local, offline tests. No MySQL, systemd or account changes."""
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('targeted', Path(__file__).with_name('telo-targeted-db.py'))
db = importlib.util.module_from_spec(spec)
spec.loader.exec_module(db)


class TargetedTests(unittest.TestCase):
    def test_requires_exact_host_and_root(self):
        with patch.object(db.os, 'geteuid', return_value=0), patch.object(db.socket, 'gethostname', return_value=db.HOST):
            db.require_host()
        for uid, host in [(1000, db.HOST), (0, 'other')]:
            with patch.object(db.os, 'geteuid', return_value=uid), patch.object(db.socket, 'gethostname', return_value=host):
                with self.assertRaises(RuntimeError):
                    db.require_host()

    def test_server_compatibility_is_checked_before_provisioning(self):
        self.assertIn('Environment=LD_LIBRARY_PATH=' + db.LIBRARIES, db.unit_text())
        self.assertNotIn('LD_LIBRARY_PATH', db.clean_env())
        with patch.object(db.subprocess, 'run', return_value=SimpleNamespace(returncode=127)) as call:
            with self.assertRaisesRegex(RuntimeError, 'compatibility'):
                db.verify_binary()
            self.assertEqual(call.call_args.kwargs['env']['LD_LIBRARY_PATH'], db.LIBRARIES)
        with patch.object(db.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=b'Ver 8.4.11')):
            db.verify_binary()

    def test_service_isolated(self):
        unit = db.unit_text()
        for option in ['PrivateNetwork=yes', 'RestrictAddressFamilies=AF_UNIX', 'IPAddressDeny=any',
                       'Slice=system-valci.slice', 'MemoryHigh=384M', 'MemoryMax=640M', 'Nice=15',
                       '--skip-networking', '--mysqlx=OFF', '--skip-log-bin', '--local-infile=OFF',
                       '--innodb-buffer-pool-size=128M', '--default-time-zone=+00:00', '--max-connections=16',
                       '--partial-revokes=ON', 'RuntimeDirectoryMode=0750']:
            self.assertIn(option, unit)
        self.assertNotIn('password', unit.lower())
        self.assertNotIn('/run/tvk-ci-mysql', unit)

    def test_verification_rejects_wrong_instance_or_extra_grants(self):
        identity = f'{db.DATA}/\t1\t0\t1\t{db.SOCKET}\t16\t+00:00\t0\t134217728'
        login = (f'{db.USER}@localhost\t{db.SCHEMA}\n'
                 f'GRANT USAGE ON *.* TO `{db.USER}`@`localhost`\n'
                 f'GRANT ALL PRIVILEGES ON `{db.SCHEMA}`.* TO `{db.USER}`@`localhost`')
        with patch.object(db, 'mysql', side_effect=[identity, '0', login]):
            db.verify(db.SOCKET, db.ROOT_CNF, db.TEST_CNF)
        for result in ([identity.replace('\t1\t0\t1\t', '\t0\t0\t1\t')],
                       [identity, '1'],
                       [identity, '0', login + '\nGRANT SUPER ON *.* TO `telo_ci`@`localhost`']):
            with patch.object(db, 'mysql', side_effect=result), self.assertRaises(RuntimeError):
                db.verify(db.SOCKET, db.ROOT_CNF, db.TEST_CNF)

    def test_existing_paths_fail_before_any_command(self):
        with patch.object(db.os.path, 'lexists', return_value=True), patch.object(db, 'run') as command:
            with self.assertRaises(RuntimeError):
                db.install()
            command.assert_not_called()

    def test_secret_sql_is_stdin_and_failure_is_redacted(self):
        with patch.object(db.subprocess, 'run', return_value=SimpleNamespace(returncode=1, stdout='secret', stderr='secret')) as call:
            with self.assertRaises(RuntimeError) as error:
                db.run([db.MYSQL], "ALTER USER secret")
            self.assertNotIn('secret', str(error.exception))
            self.assertNotIn('secret', str(call.call_args.args[0]))
            self.assertEqual(call.call_args.kwargs['input'], 'ALTER USER secret')

    def test_private_file_rejects_symlink_and_insecure_mode(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / 'secret'
            db.secure_file(target, 'secret')
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            link = Path(temp) / 'link'
            link.symlink_to(target)
            with self.assertRaises(RuntimeError):
                db.check_private(link)
            target.chmod(0o644)
            with self.assertRaises(RuntimeError):
                db.check_private(target)

    def test_runner_environment_has_only_explicit_settings(self):
        env = dict(line.split('=', 1) for line in db.runner_env('a' * 64).splitlines())
        self.assertEqual(env, {'TELO_TEST_DB_NAME': 'telo_test_ci', 'TELO_TEST_DB_USER': 'telo_ci',
                               'TELO_TEST_DB_PASSWORD': 'a' * 64, 'TELO_TEST_DB_SOCKET': str(db.SOCKET)})


if __name__ == '__main__':
    unittest.main()
