"""Whole-workflow adapter checks; mobile tools are stubs in disposable Git fixtures."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
HELPER = REPO / 'scripts/task-workspace.py'
ADAPTER = REPO / 'scripts/lib/task-workspace.sh'
PROJECTS = Path('/Users/valentinbarko/WORK')


class AdapterTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='task-workspace-adapter-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True)
        (self.root / '.gitignore').write_text('tmp/\n')
        (self.root / 'scripts/lib').mkdir(parents=True)
        shutil.copyfile(ADAPTER, self.root / 'scripts/lib/task-workspace.sh')
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.env = dict(os.environ, TASK_WORKSPACE_HELPER=str(HELPER),
                        PATH=f'{self.bin}:{os.environ["PATH"]}')
        self.env.pop('TASK_WORKSPACE_LEASED', None)
        self.env.pop('TASK_BUILD_CACHE', None)

    def stub(self, name, body):
        path = self.bin / name
        path.write_text(f'#!{sys.executable}\n' + body + '\n')
        path.chmod(0o700)

    def run_script(self, path, *args, env=None):
        return subprocess.run(['bash', str(path), *args], cwd=self.root,
                              env=env or self.env, capture_output=True, text=True, timeout=15)

    def script(self, body):
        path = self.root / 'scripts/build.sh'
        path.write_text('set -euo pipefail\nroot="$(cd "$(dirname "$0")/.." && pwd)"\n'
                        'source "$root/scripts/lib/task-workspace.sh"\n' + body)
        return path

    def test_reentry_preserves_arguments_stdout_and_reuses_cache(self):
        script = self.script('task_workspace_enter "$root" ios debug "$0" "$@"\n'
                             'printf "%s\\n%s\\n" "$TASK_BUILD_CACHE" "$1"\n')
        first = self.run_script(script, 'argument with spaces')
        second = self.run_script(script, 'argument with spaces')
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(first.stdout, second.stdout)
        cache, argument = first.stdout.splitlines()
        self.assertEqual(argument, 'argument with spaces')
        self.assertEqual(Path(cache), self.root / 'tmp/task-builds/ios/debug')
        self.assertTrue((Path(cache) / '.codex-task-build.json').is_file())

    def test_missing_mac_helper_fails_before_build_and_clean_linux_ci_falls_back(self):
        script = self.script('task_workspace_enter "$root" ios debug "$0" "$@"\n'
                             'printf "built\\n"\n')
        env = dict(self.env, CODEX_HOME=str(self.root / 'missing'))
        env.pop('TASK_WORKSPACE_HELPER')
        self.stub('uname', 'print("Darwin")')
        result = self.run_script(script, env=env)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn('built', result.stdout)
        self.assertFalse((self.root / 'tmp').exists())
        self.stub('uname', 'print("Linux")')
        result = self.run_script(script, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'built\n')

    @unittest.skipUnless(shutil.which('rsync'), 'rsync required')
    def test_fixture_refresh_removes_stale_files_and_preserves_source(self):
        source = self.root / 'Source.app'
        source.mkdir()
        (source / 'current').write_text('v1')
        script = self.script('task_workspace_enter "$root" ios fixture "$0" "$@"\n'
                             'task_workspace_copy_fixture "$root/Source.app" "$TASK_BUILD_CACHE/Fixture.app"\n')
        first = self.run_script(script)
        self.assertEqual(first.returncode, 0, first.stderr)
        target = self.root / 'tmp/task-builds/ios/fixture/Fixture.app'
        (target / 'stale').write_text('old export')
        (source / 'current').write_text('v2')
        second = self.run_script(script)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual((target / 'current').read_text(), 'v2')
        self.assertFalse((target / 'stale').exists())
        self.assertEqual((source / 'current').read_text(), 'v2')

    def native_stubs(self):
        self.stub('php', '')
        self.stub('plutil', '')
        self.stub('xcrun', '''import pathlib,sys
if '-o' in sys.argv:
    p=pathlib.Path(sys.argv[sys.argv.index('-o')+1]);p.write_text('#!/bin/sh\\nexit 0\\n');p.chmod(0o700)
''')
        self.stub('ruby', '''import pathlib,sys
if len(sys.argv)>2 and sys.argv[1].endswith('.rb'):
    pathlib.Path(sys.argv[2],'TeloDeviceChecks.xcodeproj').mkdir(exist_ok=True)
''')
        self.stub('xcodebuild', '''import json,os,pathlib,subprocess,sys
args=sys.argv[1:]
if '-derivedDataPath' not in args: raise SystemExit(0)
cache=pathlib.Path(os.environ['TASK_BUILD_CACHE'])
derived=pathlib.Path(args[args.index('-derivedDataPath')+1]);assert derived.is_relative_to(cache)
result=subprocess.run([sys.executable,'-B',os.environ['TASK_WORKSPACE_HELPER'],'clean-build','--checkout',str(cache.parents[3])],capture_output=True,text=True)
assert any('lease is busy' in r['reason'] for r in json.loads(result.stdout)['retained']),result.stdout
record={'derived':str(derived),'result':args[args.index('-resultBundlePath')+1] if '-resultBundlePath' in args else None}
with pathlib.Path(cache.parents[3],'calls.jsonl').open('a') as output:output.write(json.dumps(record)+'\\n')
configuration=args[args.index('-configuration')+1] if '-configuration' in args else 'Debug'
(derived/'Build/Products'/f'{configuration}-iphonesimulator'/'TrainerVKarmane.app').mkdir(parents=True,exist_ok=True)
''')

    @unittest.skipUnless((PROJECTS / 'telovporiadke/scripts/mobile-check-ios.sh').exists(), 'Local TVP wrapper required')
    def test_real_ios_check_wrapper_reuses_builds_and_separates_results(self):
        self.native_stubs()
        for name in ('mobile-check-ios.sh', 'create-mobile-device-check.rb'):
            shutil.copyfile(PROJECTS / 'telovporiadke/scripts' / name, self.root / 'scripts' / name)
        (self.root / 'scripts/ios_device_resolver.py').write_text('print("core-device\\tudid")\n')
        script = self.root / 'scripts/mobile-check-ios.sh'
        for _ in range(2):
            result = self.run_script(script, 'fixture-device', 'Example/test')
            self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(line) for line in (self.root / 'calls.jsonl').read_text().splitlines()]
        self.assertEqual(calls[0]['derived'], calls[1]['derived'])
        self.assertNotEqual(calls[0]['result'], calls[1]['result'])
        self.assertIn('/tmp/task-builds/ios/check-ios/', calls[0]['derived'])

    def test_real_tvk_wrapper_separates_configurations_and_artifact_does_not_allocate(self):
        self.native_stubs()
        script = self.root / 'scripts/mobile-wrapper-ios-i2.sh'
        supplied = os.environ.get('TASK_WORKSPACE_TVK_WRAPPER')
        directory = PROJECTS / 'trenervkarmane/scripts'
        if not supplied and not (directory / 'lib/task-workspace.sh').is_file():
            self.skipTest('Local TVK checkout has no workspace adapter')
        shutil.copyfile(Path(supplied) if supplied else directory / script.name, script)
        artifact = self.run_script(script, 'artifact')
        self.assertEqual(artifact.returncode, 1, artifact.stderr)  # No existing app yet.
        self.assertFalse((self.root / 'tmp').exists())
        for action in ('build-simulator', 'build-simulator', 'build-simulator-release'):
            result = self.run_script(script, action)
            self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(line) for line in (self.root / 'calls.jsonl').read_text().splitlines()]
        self.assertEqual(calls[0]['derived'], calls[1]['derived'])
        self.assertNotEqual(calls[0]['derived'], calls[2]['derived'])
        artifact = self.run_script(script, 'artifact')
        self.assertIn(calls[0]['derived'], artifact.stdout)

    @unittest.skipUnless((PROJECTS / 'telovporiadke/scripts/mobile-check-catalog-android.sh').exists() and shutil.which('rsync'), 'Local Android fixture and rsync required')
    def test_android_fixture_refreshes_sources_keeps_cache_and_removes_deleted_sources(self):
        # Execute only its source-refresh Python block, never Gradle/adb or private setup.
        script = (PROJECTS / 'telovporiadke/scripts/mobile-check-catalog-android.sh').read_text()
        block = script.split('python3 - "$mobile_root" "$build_root" <<\'PY\'\n', 1)[1].split('\nPY', 1)[0]
        mobile = self.root / 'mobile'
        android = mobile / 'android'
        java = android / 'app/src/main/java/ru/valbarko/telovporiadke'
        java.mkdir(parents=True)
        (android / 'app/build.gradle').write_text('react {\n    entryFile = file("old")\n}\napplicationId \'ru.valbarko.telovporiadke\'\n')
        (android / 'app/src/main/AndroidManifest.xml').write_text('<application >')
        (java / 'MainApplication.kt').write_text('context = applicationContext,')
        (android / 'deleted.txt').write_text('remove from next source')
        build = self.root / 'fixture';build.mkdir()
        def refresh():
            result = subprocess.run([sys.executable, '-c', block, str(mobile), str(build)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        refresh()
        outputs = build / 'android/app/build';outputs.mkdir()
        (outputs / 'cached.o').write_text('warm output')
        (android / 'deleted.txt').unlink()
        (android / 'new.txt').write_text('new source')
        refresh()
        self.assertFalse((build / 'android/deleted.txt').exists())
        self.assertEqual((build / 'android/new.txt').read_text(), 'new source')
        self.assertEqual((outputs / 'cached.o').read_text(), 'warm output')
        self.assertIn('ru.valbarko.telovporiadke.catalogcheck', (build / 'android/app/build.gradle').read_text())


if __name__ == '__main__':
    unittest.main()
