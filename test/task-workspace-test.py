"""Filesystem checks for disposable-cache ownership and protected work."""
import importlib.util
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / 'scripts/task-workspace.py'
SPEC = importlib.util.spec_from_file_location('task_workspace', SOURCE)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def hashlib_sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


def stat_mode(path):
    return path.stat().st_mode & 0o777


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='task-workspace-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.git('init', '-q')
        (self.root / '.gitignore').write_text('tmp/\n')
        (self.root / 'source.txt').write_text('keep source\n')
        self.git('add', '.')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                 '-c', 'commit.gpgsign=false', 'commit', '-qm', 'fixture')

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.root), *args], check=True,
                              capture_output=True, text=True)

    def create(self, platform='ios', configuration='debug'):
        path = MODULE.build_path(self.root, platform, configuration)
        (path / 'generated.o').write_bytes(b'build output')
        return path

    def export(self):
        temp = tempfile.TemporaryDirectory(prefix='task-build-export-test-')
        self.addCleanup(temp.cleanup)
        with patch.object(MODULE, 'ensure_idle'), \
                patch.object(MODULE, 'archive_free_bytes', return_value=100 * MODULE.GIB):
            result = MODULE.export_build(self.root, Path(temp.name).resolve())
        self.assertFalse(result['retained'], result)
        return Path(result['receipt_path'])

    def protected_file(self, name='app.ipa', configuration='release'):
        path = self.create(configuration=configuration)
        artifact = path / name
        artifact.write_bytes(b'needed release artifact')
        return path, artifact

    def test_export_preserves_complete_containers_keys_metadata_and_allows_verified_cleanup(self):
        path = self.create(configuration='export-release')
        symbols = path / 'app.dSYM/Contents/Resources/DWARF'
        symbols.mkdir(parents=True)
        (symbols / 'app').write_bytes(b'release symbols')
        bundle = path / 'app.app/assets/node_modules'
        bundle.mkdir(parents=True)
        (bundle / 'payload.bin').write_bytes(b'bundled data must stay')
        xcframework = path / 'Foo.xcframework'
        slice_root = xcframework / 'ios-arm64/Foo.framework'
        slice_root.mkdir(parents=True)
        (xcframework / 'Info.plist').write_bytes(b'needed xcframework root metadata')
        (slice_root / 'Foo').write_bytes(b'needed xcframework slice binary')
        (path / 'expo-prebuild.tar.gz').write_bytes(b'needed Expo prebuild archive')
        (path / 'release.keystore').write_bytes(b'needed key')
        os.chmod(path / 'release.keystore', 0o600)
        attribute = 'com.example.task-workspace' if sys.platform == 'darwin' else 'user.task-workspace'
        with (path / 'release.keystore').open('rb') as key:
            MODULE.set_xattr(key.fileno(), attribute, b'metadata')
        self.assertTrue(MODULE.clean_build(self.root)['retained'])
        receipt = self.export()
        data = json.loads(receipt.read_text())
        self.assertEqual(stat_mode(receipt.parent), 0o700)
        self.assertEqual(stat_mode(receipt), 0o600)
        entries = data['caches']['ios/export-release']['entries']
        self.assertIn('app.app/assets/node_modules/payload.bin', entries)
        self.assertIn('Foo.xcframework/Info.plist', entries)
        self.assertIn('expo-prebuild.tar.gz', entries)
        destination = receipt.parent / hashlib_sha('ios/export-release')
        self.assertEqual((destination / 'release.keystore').read_bytes(), b'needed key')
        self.assertEqual(stat_mode(destination / 'release.keystore'), 0o600)
        with (destination / 'release.keystore').open('rb') as key:
            self.assertEqual(MODULE.xattrs(key.fileno())[attribute], b'metadata')
        plan = MODULE.clean_build(self.root, receipt_path=receipt)
        self.assertEqual(len(plan['would_remove']), 1, plan)
        self.assertTrue(path.exists())
        with patch.object(MODULE, 'ensure_idle'):
            result = MODULE.clean_build(self.root, apply=True, receipt_path=receipt)
        self.assertEqual(len(result['removed']), 1, result)
        self.assertFalse(path.exists())
        self.assertEqual((destination / 'app.dSYM/Contents/Resources/DWARF/app').read_bytes(), b'release symbols')
        self.assertEqual((destination / 'Foo.xcframework/Info.plist').read_bytes(),
                         b'needed xcframework root metadata')
        self.assertEqual((destination / 'Foo.xcframework/ios-arm64/Foo.framework/Foo').read_bytes(),
                         b'needed xcframework slice binary')
        self.assertEqual((destination / 'expo-prebuild.tar.gz').read_bytes(),
                         b'needed Expo prebuild archive')

    def test_changed_source_or_new_artifact_invalidates_receipt(self):
        for change in ['source', 'new']:
            with self.subTest(change=change):
                path, artifact = self.protected_file(configuration='changed-' + change)
                receipt = self.export()
                if change == 'source':
                    artifact.write_bytes(b'new release')
                else:
                    (path / 'new.keystore').write_bytes(b'new key')
                with patch.object(MODULE, 'ensure_idle'):
                    result = MODULE.clean_build(self.root, apply=True, receipt_path=receipt)
                self.assertTrue(any(r['path'] == str(path) for r in result['retained']), result)
                self.assertTrue(path.exists())

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS extended ACLs')
    def test_export_clears_inherited_root_acl_and_preserves_artifact_acl(self):
        path, artifact = self.protected_file()
        subprocess.run(['chmod', '+a', 'everyone allow read,readattr,readextattr',
                        str(artifact)], check=True, capture_output=True)
        archive = self.root.parent / (self.root.name + '-acl-export')
        archive.mkdir(mode=0o700)
        self.addCleanup(shutil.rmtree, archive)
        subprocess.run(['chmod', '+a',
                        'everyone allow list,search,readattr,file_inherit,directory_inherit',
                        str(archive)], check=True, capture_output=True)
        with patch.object(MODULE, 'ensure_idle'), \
                patch.object(MODULE, 'archive_free_bytes', return_value=100 * MODULE.GIB):
            result = MODULE.export_build(self.root, archive)
        self.assertFalse(result['retained'], result)
        receipt = Path(result['receipt_path'])
        with MODULE.directory(receipt.parent) as fd:
            self.assertIsNone(MODULE.darwin_acl(fd))
        destination = receipt.parent / hashlib_sha('ios/release') / 'app.ipa'
        with artifact.open('rb') as src, destination.open('rb') as dst:
            self.assertIsNotNone(MODULE.darwin_acl(src.fileno()))
            self.assertEqual(MODULE.darwin_acl(src.fileno()), MODULE.darwin_acl(dst.fileno()))
        with patch.object(MODULE, 'ensure_idle'):
            cleaned = MODULE.clean_build(self.root, apply=True, receipt_path=receipt)
        self.assertEqual(len(cleaned['removed']), 1, cleaned)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS extended ACLs')
    def test_changed_export_acl_preserves_source(self):
        path, _ = self.protected_file()
        receipt = self.export()
        destination = receipt.parent / hashlib_sha('ios/release') / 'app.ipa'
        subprocess.run(['chmod', '+a', 'everyone allow read,readattr', str(destination)],
                       check=True, capture_output=True)
        with patch.object(MODULE, 'ensure_idle'):
            result = MODULE.clean_build(self.root, apply=True, receipt_path=receipt)
        self.assertTrue(result['retained'], result)
        self.assertTrue(path.exists())

    def test_oversized_receipt_export_keeps_source(self):
        path, artifact = self.protected_file()
        archive = self.root.parent / (self.root.name + '-bounded-export')
        self.addCleanup(lambda: shutil.rmtree(archive) if archive.exists() else None)
        with patch.object(MODULE, 'ensure_idle'), patch.object(MODULE, 'MAX_RECEIPT_BYTES', 10), \
                patch.object(MODULE, 'archive_free_bytes', return_value=100 * MODULE.GIB):
            with self.assertRaises(MODULE.Refused):
                MODULE.export_build(self.root, archive)
        self.assertTrue(path.exists())
        self.assertEqual(artifact.read_bytes(), b'needed release artifact')

    def test_missing_or_tampered_export_preserves_source(self):
        for change in ['missing', 'tampered']:
            with self.subTest(change=change):
                path, artifact = self.protected_file(configuration='destination-' + change)
                receipt = self.export()
                destination = receipt.parent / hashlib_sha('ios/destination-' + change) / 'app.ipa'
                if change == 'missing': destination.unlink()
                else: destination.write_bytes(b'tampered')
                with patch.object(MODULE, 'ensure_idle'):
                    result = MODULE.clean_build(self.root, apply=True, receipt_path=receipt)
                self.assertTrue(any(r['path'] == str(path) for r in result['retained']), result)
                self.assertEqual(artifact.read_bytes(), b'needed release artifact')

    def test_changed_head_and_replaced_cache_are_protected(self):
        path, artifact = self.protected_file()
        receipt = self.export()
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                 '-c', 'commit.gpgsign=false', 'commit', '--allow-empty', '-qm', 'new head')
        self.assertTrue(MODULE.clean_build(self.root, apply=True, receipt_path=receipt)['retained'])
        receipt = self.export()
        path.rename(path.with_name('saved-release'))
        shutil.copytree(path.with_name('saved-release'), path)
        self.assertTrue(MODULE.clean_build(self.root, apply=True, receipt_path=receipt)['retained'])
        self.assertEqual(artifact.read_bytes(), b'needed release artifact')

    def test_export_directory_symlink_replacement_is_rejected(self):
        path, artifact = self.protected_file()
        receipt = self.export()
        saved = receipt.parent.with_name('saved-export')
        receipt.parent.rename(saved)
        receipt.parent.symlink_to(saved, target_is_directory=True)
        result = MODULE.clean_build(self.root, apply=True, receipt_path=receipt)
        self.assertTrue(result['retained'], result)
        self.assertTrue(path.exists())

    def test_destination_swap_after_initial_verification_blocks_deletion(self):
        path, artifact = self.protected_file()
        receipt = self.export()
        exported = receipt.parent / hashlib_sha('ios/release')
        def swap(_path):
            exported.rename(exported.with_name('saved-artifacts'))
            exported.mkdir()
        with patch.object(MODULE, 'ensure_idle', side_effect=swap):
            result = MODULE.clean_build(self.root, apply=True, receipt_path=receipt)
        self.assertTrue(result['retained'], result)
        self.assertFalse(result['removed'])
        self.assertEqual(artifact.read_bytes(), b'needed release artifact')

    def test_protected_symlink_is_preserved_without_copying_or_deleting_its_target(self):
        path = self.create()
        outside_root = Path(tempfile.mkdtemp(prefix='task-key-target-')).resolve()
        self.addCleanup(shutil.rmtree, outside_root)
        outside = outside_root / 'private-key'
        outside.write_bytes(b'canonical key')
        (path / 'key.pem').symlink_to(outside)
        receipt = self.export()
        exported = receipt.parent / hashlib_sha('ios/debug') / 'key.pem'
        self.assertTrue(exported.is_symlink())
        self.assertEqual(os.readlink(exported), str(outside))
        with patch.object(MODULE, 'ensure_idle'):
            result = MODULE.clean_build(self.root, apply=True, receipt_path=receipt)
        self.assertEqual(len(result['removed']), 1, result)
        self.assertEqual(outside.read_bytes(), b'canonical key')

    def test_internal_and_cross_cache_artifact_symlinks_remain_protected(self):
        for target_kind in ('relative-internal', 'absolute-cross-cache', 'relative-external'):
            with self.subTest(target_kind=target_kind):
                path = self.create(configuration='link-' + target_kind)
                if target_kind == 'relative-internal':
                    target = path / 'raw-debug-dir'
                    target.mkdir()
                    (target / 'unique-symbols').write_bytes(b'needed symbols')
                    link_target = 'raw-debug-dir'
                elif target_kind == 'absolute-cross-cache':
                    target = self.create(configuration='link-target') / 'raw-debug-dir'
                    target.mkdir()
                    (target / 'unique-symbols').write_bytes(b'needed symbols')
                    link_target = str(target)
                else:
                    target = self.root / 'source.txt'
                    link_target = os.path.relpath(target, path)
                (path / 'Release.dSYM').symlink_to(link_target, target_is_directory=target.is_dir())
                with patch.object(MODULE, 'ensure_idle'):
                    direct = MODULE.clean_build(self.root, apply=True)
                self.assertFalse(direct['removed'], direct)
                self.assertTrue(target.exists())
                archive = self.root.parent / (self.root.name + '-links-' + target_kind)
                self.addCleanup(lambda archive=archive: shutil.rmtree(archive) if archive.exists() else None)
                with patch.object(MODULE, 'ensure_idle'), \
                        patch.object(MODULE, 'archive_free_bytes', return_value=100 * MODULE.GIB):
                    exported = MODULE.export_build(self.root, archive)
                self.assertTrue(any(r['path'] == str(path) for r in exported['retained']), exported)
                with patch.object(MODULE, 'ensure_idle'):
                    cleaned = MODULE.clean_build(self.root, apply=True,
                                                 receipt_path=exported['receipt_path'])
                self.assertTrue(any(r['path'] == str(path) for r in cleaned['retained']), cleaned)
                self.assertTrue(path.exists())
                self.assertTrue(target.exists())

    def test_self_contained_framework_link_graph_is_preserved_and_restored(self):
        path = self.create(configuration='framework')
        framework = path / 'Foo.app/Frameworks/Foo.framework'
        version = framework / 'Versions/A'
        version.mkdir(parents=True)
        (version / 'Foo').write_bytes(b'needed framework binary')
        (framework / 'Versions/Current').symlink_to('A', target_is_directory=True)
        (framework / 'Foo').symlink_to('Versions/Current/Foo')
        receipt = self.export()
        destination = receipt.parent / hashlib_sha('ios/framework')
        with patch.object(MODULE, 'ensure_idle'):
            result = MODULE.clean_build(self.root, apply=True, receipt_path=receipt)
        self.assertEqual(len(result['removed']), 1, result)
        self.assertFalse(path.exists())
        restored = destination / 'Foo.app/Frameworks/Foo.framework/Foo'
        self.assertTrue(restored.is_symlink())
        self.assertEqual(restored.read_bytes(), b'needed framework binary')

    def test_whole_tree_manifest_link_validation_requires_same_root_graph(self):
        entries = {'tmp': {'kind': 'directory'}, 'tmp/report': {'kind': 'file'},
                   'tmp/link': {'kind': 'symlink', 'target': 'report'}}
        MODULE.validate_manifest_links(self.root, entries, container_only=False)
        with self.assertRaises(MODULE.Refused):
            MODULE.validate_manifest_links(self.root, entries)
        for target in ('../../outside', 'missing'):
            entries['tmp/link']['target'] = target
            with self.assertRaises(MODULE.Refused):
                MODULE.validate_manifest_links(self.root, entries, container_only=False)

    def test_container_relative_links_must_not_escape_dangle_or_cycle(self):
        for target in ('../../outside', 'missing', 'Current'):
            with self.subTest(target=target):
                path = self.create(configuration='unsafe-' + target.replace('/', '-'))
                version = path / 'Foo.app/Versions'
                version.mkdir(parents=True)
                (version / 'Current').symlink_to(target)
                with patch.object(MODULE, 'ensure_idle'):
                    result = MODULE.clean_build(self.root, apply=True)
                self.assertTrue(result['retained'], result)
                self.assertTrue(path.exists())

    def test_external_artifact_symlink_must_use_direct_canonical_path(self):
        path = self.create(configuration='external-chain')
        external = Path(tempfile.mkdtemp(prefix='task-link-target-')).resolve()
        self.addCleanup(shutil.rmtree, external)
        (external / 'canonical').write_bytes(b'canonical key')
        (external / 'alias').symlink_to(external / 'canonical')
        (path / 'key.pem').symlink_to(external / 'alias')
        with patch.object(MODULE, 'ensure_idle'), \
                patch.object(MODULE, 'archive_free_bytes', return_value=100 * MODULE.GIB):
            result = MODULE.export_build(self.root, external / 'archive')
        self.assertTrue(result['retained'], result)
        self.assertTrue(path.exists())

    def test_busy_other_cache_blocks_cross_cache_cleanup_pass(self):
        source = self.create(configuration='source')
        target = self.create(configuration='target')
        with MODULE.lease(self.root, source), patch.object(MODULE, 'ensure_idle'):
            result = MODULE.clean_build(self.root, apply=True)
        self.assertFalse(result['removed'], result)
        self.assertEqual(len(result['retained']), 2)
        self.assertTrue(source.exists())
        self.assertTrue(target.exists())

    def test_shared_credentials_are_never_exported(self):
        for name in ['db.php', '.env.local', 'secrets.json']:
            path, artifact = self.protected_file(name, 'secret-' + name.replace('.', '-'))
        temp = tempfile.TemporaryDirectory(prefix='task-build-export-test-')
        self.addCleanup(temp.cleanup)
        with patch.object(MODULE, 'ensure_idle'), \
                patch.object(MODULE, 'archive_free_bytes', return_value=100 * MODULE.GIB):
            result = MODULE.export_build(self.root, Path(temp.name).resolve())
        self.assertEqual(len(result['retained']), 3, result)
        self.assertFalse(result['exported'])
        self.assertEqual([p.name for p in Path(temp.name).rglob('*') if p.is_file()], ['receipt.json'])
        self.assertTrue(MODULE.clean_build(self.root, apply=True, receipt_path=Path(result['receipt_path']))['retained'])

    def test_export_inside_checkout_or_through_symlink_is_refused(self):
        path, artifact = self.protected_file()
        with self.assertRaises(MODULE.Refused):
            MODULE.export_build(self.root, self.root / 'tmp/export')
        temp = tempfile.TemporaryDirectory(prefix='task-build-export-test-')
        self.addCleanup(temp.cleanup)
        archive = Path(temp.name).resolve()
        (archive / 'link').symlink_to(archive / 'real', target_is_directory=True)
        (archive / 'real').mkdir()
        with self.assertRaises(OSError):
            MODULE.export_build(self.root, archive / 'link/export')
        self.assertEqual(artifact.read_bytes(), b'needed release artifact')

    def test_export_keeps_capacity_reserve(self):
        path, artifact = self.protected_file()
        temp = tempfile.TemporaryDirectory(prefix='task-build-export-test-')
        self.addCleanup(temp.cleanup)
        with patch.object(MODULE, 'ensure_idle'), patch.object(MODULE, 'archive_free_bytes', return_value=0):
            result = MODULE.export_build(self.root, Path(temp.name).resolve())
        self.assertIn('30 GiB', result['retained'][0]['reason'])
        self.assertFalse(result['exported'])
        self.assertTrue(path.exists())

    def test_export_into_another_registered_task_worktree_is_refused(self):
        self.protected_file()
        temp = tempfile.TemporaryDirectory(prefix='task-build-export-test-')
        self.addCleanup(temp.cleanup)
        other = Path(temp.name).resolve() / 'other'
        self.git('worktree', 'add', '-q', '-b', 'other', str(other), 'HEAD')
        with self.assertRaises(MODULE.Refused):
            MODULE.export_build(self.root, other / 'export')
        self.assertFalse((other / 'export').exists())

    def test_malformed_receipt_does_not_delete_cache(self):
        path, artifact = self.protected_file()
        receipt = self.export()
        receipt.write_text('{"version": 1, "kind": "task-workspace-export"}')
        result = MODULE.clean_build(self.root, apply=True, receipt_path=receipt)
        self.assertTrue(result['retained'], result)
        self.assertTrue(path.exists())

    def test_exported_hardlink_cannot_bypass_private_archive_protection(self):
        path, artifact = self.protected_file()
        receipt = self.export()
        exported = receipt.parent / hashlib_sha('ios/release') / 'app.ipa'
        os.link(exported, self.root / 'outside-link')
        with patch.object(MODULE, 'ensure_idle'):
            result = MODULE.clean_build(self.root, apply=True, receipt_path=receipt)
        self.assertTrue(result['retained'], result)
        self.assertTrue(path.exists())

    def test_busy_lease_refuses_export_as_well_as_cleanup(self):
        path, artifact = self.protected_file()
        temp = tempfile.TemporaryDirectory(prefix='task-build-export-test-')
        self.addCleanup(temp.cleanup)
        with MODULE.lease(self.root, path), patch.object(MODULE, 'ensure_idle') as idle:
            result = MODULE.export_build(self.root, Path(temp.name).resolve())
        idle.assert_not_called()
        self.assertIn('lease is busy', result['retained'][0]['reason'])
        self.assertFalse(result['exported'])
        self.assertTrue(path.exists())

    def test_status_is_read_only_and_lists_current_checkout(self):
        before = set(self.root.iterdir())
        result = MODULE.status(self.root)
        self.assertEqual(set(self.root.iterdir()), before)
        self.assertIn(str(self.root), result['registered_worktrees'])
        self.assertEqual(result['build_caches'], [])

    def test_reuses_path_and_separates_platform_and_configuration(self):
        first = self.create()
        self.assertEqual(MODULE.build_path(self.root, 'ios', 'debug'), first)
        self.assertTrue((first / 'generated.o').exists())
        self.assertNotEqual(self.create('android'), first)
        self.assertNotEqual(self.create(configuration='release'), first)

    def test_default_cleanup_is_a_plan(self):
        path = self.create()
        with patch.object(MODULE, 'ensure_idle') as idle:
            result = MODULE.clean_build(self.root)
        idle.assert_not_called()
        self.assertEqual(len(result['would_remove']), 1)
        self.assertTrue(path.exists())

    def test_cleanup_removes_only_owned_cache_and_preserves_source_and_legacy_builds(self):
        path = self.create()
        legacy = self.root / 'tmp/old-build/DerivedData'
        legacy.mkdir(parents=True)
        (legacy / 'valuable.txt').write_text('keep')
        before = self.git('status', '--porcelain').stdout
        with patch.object(MODULE, 'ensure_idle'):
            result = MODULE.clean_build(self.root, apply=True)
        self.assertEqual(len(result['removed']), 1)
        self.assertFalse(path.exists())
        self.assertTrue(legacy.exists())
        self.assertEqual((self.root / 'source.txt').read_text(), 'keep source\n')
        self.assertEqual(self.git('status', '--porcelain').stdout, before)

    def test_existing_unregistered_cache_is_never_adopted_or_removed(self):
        path = self.root / 'tmp/task-builds/ios/debug'
        path.mkdir(parents=True)
        (path / 'keep.txt').write_text('keep')
        with self.assertRaises(MODULE.Refused):
            MODULE.build_path(self.root, 'ios', 'debug')
        result = MODULE.clean_build(self.root, apply=True)
        self.assertEqual(len(result['retained']), 1)
        self.assertTrue((path / 'keep.txt').exists())

    def test_tracked_build_file_blocks_cleanup(self):
        path = self.create()
        self.git('add', '-f', str(path / 'generated.o'))
        result = MODULE.clean_build(self.root, apply=True)
        self.assertEqual(len(result['retained']), 1)
        self.assertTrue(path.exists())

    def test_release_packages_and_symbols_block_cleanup(self):
        for name in ['app.xcarchive', 'app.ipa', 'app.aab', 'app.dSYM', '.env.local',
                     'db.php', 'key.pem']:
            with self.subTest(name=name):
                path = self.create(configuration='test-' + name.replace('.', '-'))
                (path / name).write_text('keep')
        result = MODULE.clean_build(self.root, apply=True)
        self.assertEqual(len(result['retained']), 7)
        self.assertFalse(result['removed'])

    def test_mismatched_owner_is_preserved(self):
        path = self.create()
        marker = path / MODULE.MARKER
        data = json.loads(marker.read_text())
        data['checkout'] = '/another/checkout'
        marker.write_text(json.dumps(data))
        self.assertTrue(MODULE.clean_build(self.root, apply=True)['retained'])
        self.assertTrue(path.exists())

    def test_symlink_ancestors_and_cache_targets_are_protected(self):
        outside = self.root / 'outside'
        outside.mkdir()
        (self.root / 'tmp').symlink_to(outside, target_is_directory=True)
        with self.assertRaises(MODULE.Refused):
            self.create()
        self.assertFalse((outside / 'task-builds').exists())
        (self.root / 'tmp').unlink()
        path = self.root / 'tmp/task-builds/ios/debug'
        path.parent.mkdir(parents=True)
        path.symlink_to(outside, target_is_directory=True)
        self.assertTrue(MODULE.clean_build(self.root, apply=True)['retained'])
        self.assertTrue(outside.exists())

    def test_active_files_and_failed_inspection_preserve_cache(self):
        path = self.create()
        for result in [subprocess.CompletedProcess([], 0, 'p123\n', ''),
                       subprocess.CompletedProcess([], 1, '', 'permission denied')]:
            with self.subTest(result=result), patch.object(MODULE.shutil, 'which', return_value='lsof'), \
                    patch.object(MODULE.subprocess, 'run', return_value=result):
                with self.assertRaises(MODULE.Refused):
                    MODULE.ensure_idle(path)
        with patch.object(MODULE, 'ensure_idle', side_effect=MODULE.Refused('active build')):
            self.assertTrue(MODULE.clean_build(self.root, apply=True)['retained'])
        self.assertTrue(path.exists())

    def test_unignored_cache_and_path_traversal_are_refused(self):
        (self.root / '.gitignore').write_text('')
        with self.assertRaises(MODULE.Refused):
            self.create()
        with self.assertRaises(MODULE.Refused):
            MODULE.build_path(self.root, '../ios', 'debug')
        self.assertFalse((self.root / 'tmp').exists())

    @unittest.skipUnless(shutil.which('lsof'), 'lsof required')
    def test_real_open_file_is_preserved_until_holder_stops(self):
        path = self.create()
        holder = subprocess.Popen(
            [sys.executable, '-u', '-c',
             'import sys,time; f=open(sys.argv[1]); print("ready",flush=True); time.sleep(60)',
             str(path / 'generated.o')], cwd=path, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), 'ready')
            result = MODULE.clean_build(self.root, apply=True)
            self.assertTrue(result['retained'])
            self.assertTrue(path.exists())
        finally:
            holder.terminate()
            holder.wait(timeout=5)
            holder.stdout.close()
        result = MODULE.clean_build(self.root, apply=True)
        self.assertEqual(len(result['removed']), 1, result)
        self.assertFalse(path.exists())

    def test_parent_swap_cannot_redirect_removal_outside_owned_cache(self):
        path = self.create()
        outside = self.root / 'outside'
        (outside / path.name).mkdir(parents=True)
        sentinel = outside / path.name / 'keep.txt'
        sentinel.write_text('keep')
        original_parent = path.parent.with_name('saved-ios')
        rename = MODULE.os.rename
        def swap_before_rename(source, destination, **kwargs):
            if source == path.name:
                rename(path.parent, original_parent)
                path.parent.symlink_to(outside, target_is_directory=True)
            return rename(source, destination, **kwargs)
        with patch.object(MODULE, 'ensure_idle'), patch.object(MODULE.os, 'rename', swap_before_rename):
            result = MODULE.clean_build(self.root, apply=True)
        self.assertEqual(len(result['removed']), 1, result)
        self.assertEqual(sentinel.read_text(), 'keep')
        self.assertFalse((original_parent / path.name).exists())

    def test_leaf_swap_is_retained_without_deleting_replacement(self):
        path = self.create()
        original = path.with_name('saved-debug')
        rename = MODULE.os.rename
        def swap_before_rename(source, destination, **kwargs):
            if source == path.name:
                rename(path, original)
                path.mkdir()
                (path / 'keep.txt').write_text('replacement')
            return rename(source, destination, **kwargs)
        with patch.object(MODULE, 'ensure_idle'), patch.object(MODULE.os, 'rename', swap_before_rename):
            result = MODULE.clean_build(self.root, apply=True)
        self.assertTrue(result['retained'], result)
        self.assertFalse(result['removed'])
        self.assertEqual((path / 'keep.txt').read_text(), 'replacement')
        self.assertTrue((original / 'generated.o').exists())

    def test_full_inventory_measures_worktrees_and_legacy_tmp_without_writing(self):
        legacy = self.root / 'tmp/old-release'
        legacy.mkdir(parents=True)
        (legacy / 'keep.txt').write_text('old required release')
        before = sorted(str(p) for p in self.root.rglob('*'))
        result = MODULE.status(self.root)
        self.assertGreater(result['worktree_sizes'][0]['allocated_bytes'], 0)
        self.assertEqual(result['legacy_tmp_directories'][0]['path'], str(legacy))
        self.assertEqual(sorted(str(p) for p in self.root.rglob('*')), before)
        self.assertNotIn('worktree_sizes', MODULE.status(self.root, summary=True))

    def test_swap_after_quarantine_cannot_redirect_recursive_deletion(self):
        path = self.create()
        outside = self.root / 'outside'
        outside.mkdir()
        sentinel = outside / 'keep.txt'
        sentinel.write_text('keep')
        remove = MODULE.remove_contents_fd
        def replace_quarantine(fd, *, build_cache=False):
            quarantine = next(path.parent.glob('.deleting-*'))
            quarantine.rename(path.parent / 'original-owned')
            outside.rename(quarantine)
            return remove(fd, build_cache=build_cache)
        with patch.object(MODULE, 'ensure_idle'), patch.object(MODULE, 'remove_contents_fd', replace_quarantine):
            result = MODULE.clean_build(self.root, apply=True)
        self.assertTrue(result['retained'], result)
        self.assertEqual((path / 'keep.txt').read_text(), 'keep')

    def test_nested_symlink_removal_preserves_external_files(self):
        path = self.create()
        outside = self.root / 'outside'
        outside.mkdir()
        (outside / 'keep.txt').write_text('keep')
        (path / 'generated/nested').mkdir(parents=True)
        (path / 'generated/nested/link').symlink_to(outside, target_is_directory=True)
        with patch.object(MODULE, 'ensure_idle'):
            result = MODULE.clean_build(self.root, apply=True)
        self.assertEqual(len(result['removed']), 1, result)
        self.assertEqual((outside / 'keep.txt').read_text(), 'keep')

    def start_leased_builder(self, configuration='debug', close_inherited=False):
        ready = self.root / f'{configuration}-ready'
        release = self.root / f'{configuration}-release'
        code = ('import os,pathlib,sys,time; '
                + ('os.closerange(3,256); ' if close_inherited else '')
                + 'ready,release=map(pathlib.Path,sys.argv[1:]); '
                'ready.write_text(os.environ["TASK_BUILD_CACHE"]); '
                '\nwhile not release.exists(): time.sleep(.02)\n'
                'pathlib.Path(os.environ["TASK_BUILD_CACHE"],"later.o").write_text("built")')
        child = subprocess.Popen([sys.executable, '-B', str(SOURCE), 'run', '--checkout',
            str(self.root), '--platform', 'ios', '--configuration', configuration,
            '--', sys.executable, '-c', code, str(ready), str(release)],
            cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: child.poll() is None and child.terminate())
        deadline = time.monotonic() + 5
        while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(ready.exists(), f'builder did not start: {child.poll()}')
        return child, Path(ready.read_text()), release

    def test_whole_build_lease_protects_pauses_and_prevents_parallel_reuse(self):
        child, path, release = self.start_leased_builder()
        try:
            for apply in (False, True):
                result = MODULE.clean_build(self.root, apply=apply)
                self.assertIn('lease is busy', result['retained'][0]['reason'])
                self.assertTrue(path.exists())
            with self.assertRaises(MODULE.Refused):
                MODULE.build_path(self.root, 'ios', 'debug')
            self.assertNotEqual(MODULE.build_path(self.root, 'ios', 'release'), path)
        finally:
            release.touch()
            output, errors = child.communicate(timeout=5)
        self.assertEqual(child.returncode, 0, errors)
        self.assertEqual(output, '')
        self.assertEqual((path / 'later.o').read_text(), 'built')
        with patch.object(MODULE, 'ensure_idle'):
            self.assertFalse(MODULE.clean_build(self.root, apply=True)['retained'])

    def test_build_exit_code_is_preserved_and_cache_remains_for_reuse(self):
        result = subprocess.run([sys.executable, '-B', str(SOURCE), 'run', '--checkout',
            str(self.root), '--platform', 'android', '--configuration', 'debug', '--',
            sys.executable, '-c', 'import sys; print("output"); sys.exit(7)'],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout, 'output\n')
        self.assertTrue(MODULE.build_path(self.root, 'android', 'debug').exists())

    def test_active_orphan_process_group_record_blocks_cleanup(self):
        path = self.create()
        with MODULE.lease(self.root, path) as fd:
            MODULE.write_lease(fd, {'pgid': os.getpgrp()})
        result = MODULE.clean_build(self.root, apply=True)
        self.assertIn('process group is still active', result['retained'][0]['reason'])
        self.assertTrue(path.exists())

    def test_killed_helper_retains_child_group_even_if_child_closes_inherited_lock(self):
        child, path, release = self.start_leased_builder(close_inherited=True)
        lock = next((MODULE.cache_base(self.root) / '.locks').glob('*.lock'))
        pgid = json.loads(lock.read_text())['pgid']
        try:
            child.kill()
            child.wait(timeout=5)
            result = MODULE.clean_build(self.root, apply=True)
            self.assertIn('process group is still active', result['retained'][0]['reason'])
            self.assertTrue(path.exists())
        finally:
            release.touch()
            child.communicate(timeout=5)
            if MODULE.group_alive(pgid):
                os.killpg(pgid, signal.SIGTERM)

    def test_hardlinked_lock_is_refused_without_modifying_external_file(self):
        path = self.create()
        lock = next((MODULE.cache_base(self.root) / '.locks').glob('*.lock'))
        outside = self.root / 'keep.txt'
        outside.write_text('private data')
        lock.unlink()
        os.link(outside, lock)
        with self.assertRaises(MODULE.Refused):
            MODULE.build_path(self.root, 'ios', 'debug')
        self.assertEqual(outside.read_text(), 'private data')
        self.assertTrue(path.exists())


if __name__ == '__main__':
    unittest.main()
