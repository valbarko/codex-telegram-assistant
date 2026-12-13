"""Regression tests for the shared disposable build cache helper."""
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import unittest

ws = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/task-workspace.py'))


class TaskWorkspaceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / 'repo'
        subprocess.run(['git', 'init', '-q', self.repo], check=True)
        (self.repo / '.gitignore').write_text('tmp/\n')
        subprocess.run(['git', '-C', self.repo, 'add', '.gitignore'], check=True)
        subprocess.run(['git', '-C', self.repo, '-c', 'user.email=test@example.invalid',
                        '-c', 'user.name=Test', '-c', 'commit.gpgsign=false', 'commit', '-qm', 'init'], check=True)
        self.cache = ws['build_path'](self.repo, 'ios', 'fixture')
        self.scheme = self.cache / 'DerivedData/Build/Intermediates.noindex/ArchiveIntermediates/Test'
        self.alias = self.scheme / 'BuildProductsPath/Release-iphoneos/Sample.app'
        self.alias.parent.mkdir(parents=True)
        self.target = '../../InstallationBuildProductsLocation/Applications/Sample.app'
        self.alias.symlink_to(self.target)

    def plan(self, apply=False, receipt=None):
        return ws['clean_build'](self.repo, apply, receipt)

    def test_only_stale_alias_is_disposable(self):
        self.assertEqual(len(self.plan()['would_remove']), 1)
        self.assertEqual(len(self.plan(True)['removed']), 1)
        self.assertFalse(self.cache.exists())

    def test_live_product_stays(self):
        product = self.scheme / 'InstallationBuildProductsLocation/Applications/Sample.app'
        product.mkdir(parents=True)
        self.assertTrue(self.plan(True)['retained'])
        self.assertTrue(product.exists())

    def test_unrelated_or_escaping_alias_stays(self):
        self.alias.unlink()
        self.alias.symlink_to('../../../../elsewhere.app')
        self.assertTrue(self.plan(True)['retained'])
        self.alias.unlink()
        (self.cache / 'Other.app').symlink_to(self.target)
        self.assertTrue(self.plan(True)['retained'])

    def test_ancestor_symlink_is_never_followed(self):
        (self.scheme / 'InstallationBuildProductsLocation').symlink_to(self.root)
        self.assertTrue(self.plan(True)['retained'])

    def test_bundle_internals_remain_protected(self):
        self.alias.unlink()
        (self.cache / 'Test.xcarchive').mkdir()
        (self.cache / 'DerivedData').rename(self.cache / 'Test.xcarchive/DerivedData')
        self.assertTrue(self.plan(True)['retained'])

    def test_verified_export_and_tamper_detection(self):
        package = self.cache / 'Test.ipa'
        package.write_bytes(b'demo')
        self.assertTrue(self.plan(True)['retained'])
        receipt = Path(ws['export_build'](self.repo, self.root / 'export')['receipt_path'])
        target = next(receipt.parent.rglob('Test.ipa'))
        self.assertFalse(list(receipt.parent.rglob('Sample.app')))
        target.write_bytes(b'changed')
        self.assertTrue(self.plan(True, receipt)['retained'])
        target.write_bytes(b'demo')
        self.assertTrue(self.plan(True, receipt)['removed'])
        self.assertEqual(target.read_bytes(), b'demo')

    def test_daemon_does_not_inherit_lock(self):
        program = ('import os,subprocess,sys; '
                   'assert os.environ["TASK_BUILD_CACHE"].endswith("/ios/fixture"); '
                   'subprocess.Popen(["/bin/sleep","2"],close_fds=False,start_new_session=True,'
                   'cwd="/",stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)')
        code = ws['run_build'](self.repo, 'ios', 'fixture', [sys.executable, '-c', program])
        self.assertEqual(code, 0)
        self.assertEqual(len(self.plan()['would_remove']), 1)

    def test_interrupted_supervisor_keeps_live_build_protected(self):
        started = self.root / 'started'
        stop = self.root / 'stop'
        script = ("from pathlib import Path; import sys,time; "
                  "Path(sys.argv[1]).touch(); "
                  "stop=Path(sys.argv[2]); until=time.monotonic()+15; "
                  "exec('while not stop.exists() and time.monotonic()<until: time.sleep(0.05)')")
        proc = subprocess.Popen(
            [sys.executable, '-B', ws['__file__'], 'run', '--checkout', self.repo,
             '--platform', 'ios', '--configuration', 'fixture', '--',
             sys.executable, '-c', script, started, stop],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            until = time.monotonic() + 8
            while not started.exists() and proc.poll() is None and time.monotonic() < until:
                time.sleep(0.05)
            self.assertTrue(started.exists())
            proc.kill()
            proc.wait(timeout=3)
            plan = self.plan(True)
            self.assertFalse(plan['removed'])
            self.assertIn('process group is still active', plan['retained'][0]['reason'])
        finally:
            stop.touch()
            proc.wait(timeout=5)
            until = time.monotonic() + 5
            while time.monotonic() < until:
                if self.plan()['would_remove']:
                    break
                time.sleep(0.05)
        self.assertEqual(len(self.plan()['would_remove']), 1)

    def test_only_finder_metadata_can_be_retried(self):
        for name, body, removable in [('.DS_Store', bytes.fromhex('0000000142756431'), True),
                                      ('.DS_Store', b'unexpected', False),
                                      ('new.txt', b'new file', False)]:
            with tempfile.TemporaryDirectory(dir=self.root) as scratch:
                parent = Path(scratch)
                folder = parent / 'generated'
                folder.mkdir()
                (folder / name).write_bytes(body)
                with ws['directory'](parent) as fd, ws['directory'](folder) as child:
                    if removable:
                        ws['remove_empty_cache_dir'](fd, 'generated', child)
                        self.assertFalse(folder.exists())
                    else:
                        with self.assertRaises(OSError):
                            ws['remove_empty_cache_dir'](fd, 'generated', child)
                        self.assertEqual((folder / name).read_bytes(), body)

    def test_busy_cache_stays(self):
        with ws['lease'](self.repo, self.cache):
            self.assertTrue(self.plan(True)['retained'])
        self.assertTrue(self.cache.is_dir())


if __name__ == '__main__':
    unittest.main()
