#!/usr/bin/env python3
"""Inspect workspace capacity and lease explicitly owned disposable build caches."""
from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack
import ctypes
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import uuid

MARKER = '.codex-task-build.json'
GIB = 1024 ** 3
IMPORTANT_SUFFIXES = ('.xcarchive', '.dsym', '.app', '.framework', '.xcframework', '.xctest', '.xcresult', '.ipa', '.apk', '.aab', '.apks',
                      '.keystore', '.jks', '.p12', '.pem', '.mobileprovision',
                      '.bcsymbolmap', '.tar.gz', '.tgz', '.zip', '.aar')
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
EXPORT_RESERVE_BYTES = 30 * GIB
# Multiple Xcode archives can contain over 150,000 individually hashed members.
MAX_RECEIPT_BYTES = 128 * 1024 * 1024


class Refused(Exception):
    pass


def git(checkout, *args):
    result = subprocess.run(['git', '-C', str(checkout), *args], capture_output=True,
                            text=True, timeout=20)
    if result.returncode:
        raise Refused(f'Git inspection failed: {" ".join(args[:2])}')
    return result.stdout.strip()


def checkout_root(path):
    return Path(git(path, 'rev-parse', '--show-toplevel')).resolve()


def component(value):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', value):
        raise Refused('Platform/configuration must be a simple directory name')
    return value


def cache_base(checkout):
    return checkout / 'tmp/task-builds'


def inspect_path(checkout, path):
    if not path.is_relative_to(cache_base(checkout)):
        raise Refused('Path is outside the disposable build-cache root')
    cursor = path
    while cursor != checkout:
        if cursor.is_symlink():
            raise Refused(f'Symlink path is protected: {cursor}')
        cursor = cursor.parent
    relative = path.relative_to(checkout).as_posix()
    if git(checkout, 'ls-files', '-z', '--', f':(literal){relative}'):
        raise Refused('Cache contains tracked files')
    ignored = subprocess.run(['git', '-C', str(checkout), 'check-ignore', '--quiet',
                              '--no-index', '--', relative], capture_output=True,
                             timeout=20)
    if ignored.returncode != 0:
        raise Refused('Build-cache path must be ignored by Git')


@contextmanager
def directory(path, create_from=None):
    """Pin every ancestor, never following a link during lookup or creation."""
    fd = os.open('/', DIRECTORY_FLAGS)
    cursor = Path('/')
    try:
        for name in path.parts[1:]:
            cursor /= name
            if create_from is not None and cursor.is_relative_to(create_from):
                try:
                    os.mkdir(name, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            next_fd = os.open(name, DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield fd
    finally:
        os.close(fd)


def expected_metadata(checkout, path):
    return {'version': 1, 'checkout': str(checkout),
            'platform': path.parent.name, 'configuration': path.name}


def metadata_fd(checkout, path, fd):
    try:
        marker_fd = os.open(MARKER, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
        with os.fdopen(marker_fd) as marker:
            if not stat.S_ISREG(os.fstat(marker.fileno()).st_mode):
                raise Refused('Ownership marker must be a regular file')
            data = json.load(marker)
    except (OSError, ValueError) as error:
        raise Refused('Unregistered cache or invalid ownership marker') from error
    if data != expected_metadata(checkout, path):
        raise Refused('Ownership marker does not match this checkout/cache')
    return data


def metadata(checkout, path):
    inspect_path(checkout, path)
    with directory(path) as fd:
        return metadata_fd(checkout, path, fd)


def group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


@contextmanager
def lease(checkout, path, create=True):
    """One persistent lock inode per cache, separate from removable output."""
    inspect_path(checkout, path)
    lock_root = cache_base(checkout) / '.locks'
    name = hashlib.sha256(str(path.relative_to(cache_base(checkout))).encode()).hexdigest() + '.lock'
    if not create and not os.path.lexists(lock_root):
        yield None
        return
    with directory(lock_root, cache_base(checkout).parent if create else None) as fd:
        try:
            lock_fd = os.open(name, os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT if create else 0),
                              mode=0o600, dir_fd=fd)
        except FileNotFoundError:
            if create:
                raise
            yield None
            return
        try:
            lock_info = os.fstat(lock_fd)
            if not stat.S_ISREG(lock_info.st_mode) or lock_info.st_nlink != 1:
                raise Refused('Build lock must be a private regular file without hardlinks')
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise Refused('Build/cleanup lease is busy') from error
            saved = os.read(lock_fd, 4096)
            if saved:
                try:
                    active = json.loads(saved)
                    pgid = active['pgid']
                    if not isinstance(pgid, int) or pgid <= 1:
                        raise ValueError('Invalid process group')
                except (ValueError, KeyError, TypeError) as error:
                    raise Refused('Build lease record is invalid; inspect before reuse') from error
                if group_alive(pgid):
                    raise Refused('A previous build process group is still active')
            yield lock_fd
        finally:
            os.close(lock_fd)


def write_lease(fd, value):
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    if value:
        os.write(fd, json.dumps(value).encode())
    os.fsync(fd)


def size_bytes(path):
    if not path.exists():
        return 0
    result = subprocess.run(['du', '-sk', str(path)], capture_output=True,
                            text=True, timeout=30)
    if result.returncode:
        raise Refused(f'Could not measure directory: {path}')
    return int(result.stdout.split()[0]) * 1024


def candidates(checkout):
    base = cache_base(checkout)
    if base.is_symlink():
        raise Refused('Symlink cache root is protected')
    if not base.exists():
        return []
    paths = []
    for platform in sorted(base.iterdir()):
        if platform.name == '.locks':
            continue
        if platform.is_symlink():
            paths.append(platform)
        elif platform.is_dir():
            paths.extend(sorted(p for p in platform.iterdir()
                                if p.is_dir() or p.is_symlink()))
    return paths


def allocate(checkout, path):
    inspect_path(checkout, path)
    with directory(path.parent, cache_base(checkout).parent) as parent_fd:
        try:
            os.mkdir(path.name, mode=0o700, dir_fd=parent_fd)
        except FileExistsError:
            with directory(path) as fd:
                metadata_fd(checkout, path, fd)
        else:
            fd = os.open(path.name, DIRECTORY_FLAGS, dir_fd=parent_fd)
            try:
                marker_fd = os.open(MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                    mode=0o600, dir_fd=fd)
                with os.fdopen(marker_fd, 'w') as marker:
                    json.dump(expected_metadata(checkout, path), marker)
                    marker.write('\n')
            finally:
                os.close(fd)
    return path


def build_path(checkout, platform, configuration):
    path = cache_base(checkout) / component(platform) / component(configuration)
    with lease(checkout, path):
        return allocate(checkout, path)


def stale_xcode_product(cache_fd, relative, target):
    """Only ignore an Xcode archive alias whose matching install product is gone."""
    parts = relative.split('/')
    if (len(parts) < 8 or parts[-8:-4] != ['DerivedData', 'Build', 'Intermediates.noindex',
                                            'ArchiveIntermediates']
            or parts[-3] != 'BuildProductsPath' or not parts[-1].endswith('.app')
            or not re.fullmatch(r'[A-Za-z0-9_.+-]+', parts[-2])
            or any(protected_name(p) for p in parts[:-1])
            or target != '../../InstallationBuildProductsLocation/Applications/' + parts[-1]):
        return False
    # Anchor at the scheme, never follow the link or any target-side symlink.
    with relative_directory(cache_fd, parts[:-3]) as scheme:
        try:
            with relative_directory(scheme, ('InstallationBuildProductsLocation', 'Applications')) as apps:
                os.stat(parts[-1], dir_fd=apps, follow_symlinks=False)
        except FileNotFoundError:
            return True
    return False


def important_artifacts_fd(fd, prefix='', cache_fd=None):
    if cache_fd is None:
        cache_fd = fd
    for name in os.listdir(fd):
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if protected_name(name):
            if (stat.S_ISLNK(info.st_mode) and
                    stale_xcode_product(cache_fd, prefix + name, os.readlink(name, dir_fd=fd))):
                continue
            raise Refused(f'Required artifact/configuration is protected: {name}')
        if stat.S_ISDIR(info.st_mode):
            child = os.open(name, DIRECTORY_FLAGS, dir_fd=fd)
            try:
                important_artifacts_fd(child, prefix + name + '/', cache_fd)
            finally:
                os.close(child)


def important_artifacts(path):
    with directory(path) as fd:
        important_artifacts_fd(fd)


def protected_name(name):
    lower = name.lower()
    return (lower.endswith(IMPORTANT_SUFFIXES)
            or lower in ('.env', 'db.php', 'secrets.json', 'mapping.txt')
            or lower.startswith('.env.'))


def shared_secret_name(name):
    lower = name.lower()
    return lower in ('.env', 'db.php', 'secrets.json') or lower.startswith('.env.')


def file_digest(fd):
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    for block in iter(lambda: os.read(fd, 1024 * 1024), b''):
        digest.update(block)
    return digest.hexdigest()


def darwin_metadata_call(name, *args):
    function = getattr(ctypes.CDLL(None, use_errno=True), name)
    function.restype = ctypes.c_ssize_t if name in ('flistxattr', 'fgetxattr') else ctypes.c_int
    result = function(*args)
    if result < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return result


def xattrs(fd):
    if hasattr(os, 'listxattr'):
        return {name: os.getxattr(fd, name) for name in sorted(os.listxattr(fd))}
    if sys.platform != 'darwin':
        raise Refused('Descriptor-based extended attributes are unavailable')
    size = darwin_metadata_call('flistxattr', fd, None, ctypes.c_size_t(0), 0)
    if size > 1024 * 1024:
        raise Refused('Extended-attribute name list is too large to verify')
    names = ctypes.create_string_buffer(size + 1)
    darwin_metadata_call('flistxattr', fd, names, ctypes.c_size_t(size), 0)
    result = {}
    for name in sorted(filter(None, names.raw[:size].split(b'\0'))):
        size = darwin_metadata_call('fgetxattr', fd, ctypes.c_char_p(name), None,
                                   ctypes.c_size_t(0), 0, 0)
        if size > 16 * 1024 * 1024:
            raise Refused('Extended attribute is too large to verify safely')
        value = ctypes.create_string_buffer(size + 1)
        length = darwin_metadata_call('fgetxattr', fd, ctypes.c_char_p(name), value,
                                     ctypes.c_size_t(size), 0, 0)
        result[os.fsdecode(name)] = value.raw[:length]
    return result


def set_xattr(fd, name, value):
    if hasattr(os, 'setxattr'):
        os.setxattr(fd, name, value)
    elif sys.platform == 'darwin':
        data = ctypes.create_string_buffer(value)
        darwin_metadata_call('fsetxattr', fd, ctypes.c_char_p(os.fsencode(name)),
                             data, ctypes.c_size_t(len(value)), 0, 0)
    else:
        raise Refused('Descriptor-based extended attributes are unavailable')


def darwin_acl(fd, clear=False):
    """Read or clear an extended ACL through its pinned descriptor."""
    library = ctypes.CDLL(None, use_errno=True)
    library.acl_get_fd_np.argtypes = [ctypes.c_int, ctypes.c_int]
    library.acl_get_fd_np.restype = ctypes.c_void_p
    library.acl_free.argtypes = [ctypes.c_void_p]
    if clear:
        library.acl_init.argtypes = [ctypes.c_int]
        library.acl_init.restype = ctypes.c_void_p
        library.acl_set_fd_np.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        acl = library.acl_init(0)
        if not acl:
            raise OSError(ctypes.get_errno(), 'acl_init failed')
        try:
            if library.acl_set_fd_np(fd, acl, 0x100):  # ACL_TYPE_EXTENDED
                raise OSError(ctypes.get_errno(), 'acl_set_fd_np failed')
        finally:
            library.acl_free(acl)
    ctypes.set_errno(0)
    acl = library.acl_get_fd_np(fd, 0x100)
    if not acl:
        if ctypes.get_errno() == 2:  # ENOENT means no extended ACL on Darwin.
            return None
        raise OSError(ctypes.get_errno(), 'acl_get_fd_np failed')
    try:
        library.acl_to_text.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ssize_t)]
        library.acl_to_text.restype = ctypes.c_void_p
        size = ctypes.c_ssize_t()
        text = library.acl_to_text(acl, ctypes.byref(size))
        if not text:
            raise OSError(ctypes.get_errno(), 'acl_to_text failed')
        try:
            return hashlib.sha256(ctypes.string_at(text, size.value)).hexdigest()
        finally:
            library.acl_free(text)
    finally:
        library.acl_free(acl)


def object_metadata(fd):
    attributes = xattrs(fd)
    return {'mode': stat.S_IMODE(os.fstat(fd).st_mode),
            'acl': darwin_acl(fd) if sys.platform == 'darwin' else None,
            'metadata_bytes': sum(map(len, attributes.values())),
            'xattrs': {name: hashlib.sha256(value).hexdigest()
                       for name, value in attributes.items()}}


def validate_artifact_symlink(checkout, target):
    if checkout is None or not Path(target).is_absolute():
        raise Refused('Relative protected artifact symlink requires separate preservation')
    canonical = Path(target).resolve(strict=True)
    if str(canonical) != target:
        raise Refused('Protected artifact symlink must point directly to a canonical external path')
    inspect_export_location(checkout, canonical)


def validate_manifest_links(checkout, entries, container_only=True):
    """Check relocated link graphs using manifest members, never dereference them.

    Whole-worktree archives may set container_only=False when all preserved
    ancestors and targets share the same destination root.
    """
    for name, entry in entries.items():
        if entry['kind'] != 'symlink':
            continue
        target = entry['target']
        if Path(target).is_absolute():
            validate_artifact_symlink(checkout, target)
            continue
        parts = name.split('/')
        roots = [parts[:i] for i in range(1, len(parts))
                 if entries.get('/'.join(parts[:i]), {}).get('kind') == 'directory'
                 and protected_name(parts[i - 1])]
        if container_only and not roots:
            raise Refused('Relative protected artifact symlink has no preserved container')
        root = roots[0] if container_only else []
        current, pending, followed = parts[:-1], target.split('/'), 0
        while pending:
            part = pending.pop(0)
            if part in ('', '.'):
                continue
            if part == '..':
                if len(current) <= len(root):
                    raise Refused('Relative artifact symlink escapes its preserved container')
                current.pop()
                continue
            current.append(part)
            resolved = entries.get('/'.join(current))
            if resolved is None or current[:len(root)] != root:
                raise Refused('Relative artifact symlink target is not completely preserved')
            if resolved['kind'] == 'symlink':
                followed += 1
                if followed > 40 or Path(resolved['target']).is_absolute():
                    raise Refused('Relative artifact symlink chain is unsafe')
                current.pop()
                pending = resolved['target'].split('/') + pending
            elif pending and resolved['kind'] != 'directory':
                raise Refused('Relative artifact symlink traverses a non-directory')


def validate_artifact_links(fd, checkout):
    """Refuse a pass that could delete another retained artifact's link target."""
    entries = {}
    def walk(parent, prefix='', preserve=False):
        for name in os.listdir(parent):
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            selected = preserve or protected_name(name)
            relative = prefix + name
            if stat.S_ISLNK(info.st_mode) and selected:
                target = os.readlink(name, dir_fd=parent)
                if preserve or not stale_xcode_product(fd, relative, target):
                    entries[relative] = {'kind': 'symlink', 'target': target}
            elif stat.S_ISDIR(info.st_mode):
                with relative_directory(parent, (name,)) as child:
                    if identity(os.fstat(child)) != identity(info):
                        raise Refused('Artifact directory changed during link inspection')
                    if selected:
                        entries[relative] = {'kind': 'directory'}
                    walk(child, relative + '/', selected)
            elif selected:
                entries[relative] = {'kind': 'file'}
            if identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != identity(info):
                raise Refused('Artifact path changed during link inspection')
    walk(fd)
    validate_manifest_links(checkout, entries)


def snapshot_artifacts(fd, archive=False, checkout=None):
    """Describe protected objects without following any directory or file link."""
    entries = {}
    def walk(parent, prefix='', preserve=False):
        for name in sorted(os.listdir(parent)):
            relative = prefix + name
            original = os.stat(name, dir_fd=parent, follow_symlinks=False)
            selected = preserve or protected_name(name)
            if selected and shared_secret_name(name):
                raise Refused('Shared/unknown ignored credentials require separate preservation')
            if stat.S_ISLNK(original.st_mode):
                if selected:
                    target = os.readlink(name, dir_fd=parent)
                    if archive or preserve or not stale_xcode_product(fd, relative, target):
                        entries[relative] = {'kind': 'symlink',
                            'target': target,
                            'identity': list(identity(original))}
            elif stat.S_ISDIR(original.st_mode):
                child = os.open(name, DIRECTORY_FLAGS, dir_fd=parent)
                try:
                    if identity(os.fstat(child)) != identity(original):
                        raise Refused('Artifact directory changed during inspection')
                    if selected:
                        entries[relative] = {'kind': 'directory',
                            'identity': list(identity(original)), **object_metadata(child)}
                    walk(child, relative + '/', selected)
                finally:
                    os.close(child)
            elif selected:
                if not stat.S_ISREG(original.st_mode):
                    raise Refused('Protected artifact is not a file, directory or symlink')
                if archive and original.st_nlink != 1:
                    raise Refused('Exported artifact must not have hardlinks outside its archive')
                child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
                try:
                    before = os.fstat(child)
                    if identity(before) != identity(original):
                        raise Refused('Artifact file changed during inspection')
                    entry = {'kind': 'file', 'bytes': before.st_size,
                             'sha256': file_digest(child),
                             'identity': list(identity(before)), **object_metadata(child)}
                    after = os.fstat(child)
                    if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                            after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                        raise Refused('Artifact file was modified during inspection')
                    entries[relative] = entry
                finally:
                    os.close(child)
            if identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != identity(original):
                raise Refused('Artifact path changed during inspection')
    walk(fd)
    validate_manifest_links(checkout, entries)
    return entries


def payload(entries):
    return {name: {key: value for key, value in entry.items() if key != 'identity'}
            for name, entry in entries.items()}


def relative_parts(value):
    if not isinstance(value, str) or not value:
        raise Refused('Invalid relative artifact path')
    path = Path(value)
    if path.is_absolute() or '..' in path.parts:
        raise Refused('Invalid relative artifact path')
    return path.parts


@contextmanager
def relative_directory(parent, parts, create=False):
    fd = os.dup(parent)
    try:
        for part in parts:
            if part in ('', '.', '..'):
                raise Refused('Invalid artifact directory component')
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def copy_metadata(source, destination):
    source_info = os.fstat(source)
    if sys.platform == 'darwin':
        # COPYFILE_METADATA = ACL | STAT | XATTR; both descriptors are already pinned.
        darwin_metadata_call('fcopyfile', source, destination, None, ctypes.c_uint32(7))
    else:
        for name, value in xattrs(source).items():
            set_xattr(destination, name, value)
    os.fchmod(destination, stat.S_IMODE(source_info.st_mode))
    os.utime(destination, ns=(source_info.st_atime_ns, source_info.st_mtime_ns))


def copy_artifacts(source, destination, entries):
    # Copy exact manifest members; generated neighbours are never followed/copied.
    for name, entry in entries.items():
        parts = relative_parts(name)
        with relative_directory(source, parts[:-1]) as source_parent, \
                relative_directory(destination, parts[:-1], create=True) as target_parent:
            leaf = parts[-1]
            if entry['kind'] == 'directory':
                with relative_directory(target_parent, (leaf,), create=True):
                    pass
            elif entry['kind'] == 'symlink':
                os.symlink(entry['target'], leaf, dir_fd=target_parent)
            else:
                src = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=source_parent)
                dst = os.open(leaf, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                              mode=0o600, dir_fd=target_parent)
                try:
                    for block in iter(lambda: os.read(src, 1024 * 1024), b''):
                        view = memoryview(block)
                        while view:
                            view = view[os.write(dst, view):]
                    copy_metadata(src, dst)
                    os.fsync(dst)
                finally:
                    os.close(src)
                    os.close(dst)
    # Preserve directory metadata after children so a read-only bundle's mode or
    # inherited ACL cannot prevent copying its complete contents.
    for name, entry in reversed(list(entries.items())):
        if entry['kind'] == 'directory':
            parts = relative_parts(name)
            with relative_directory(source, parts) as src, relative_directory(destination, parts) as dst:
                copy_metadata(src, dst)
                os.fsync(dst)
    os.fsync(destination)


def archive_free_bytes(fd):
    value = os.fstatvfs(fd)
    return value.f_bavail * value.f_frsize


def inspect_export_location(checkout, archive_root):
    if archive_root.is_relative_to(checkout):
        raise Refused('Export destination must be outside the checkout')
    roots = [Path(entry.removeprefix('worktree ')) for entry in
             git(checkout, 'worktree', 'list', '--porcelain', '-z').split('\0')
             if entry.startswith('worktree ')]
    if any(archive_root.is_relative_to(root) for root in roots[1:]):
        raise Refused('Export destination must be outside other task worktrees')
    managed = Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))) / 'worktrees'
    if archive_root.is_relative_to(managed):
        raise Refused('Export destination must be outside Codex-managed worktrees')


def export_build(checkout, archive_root):
    archive_root = Path(os.path.abspath(archive_root))
    inspect_export_location(checkout, archive_root)
    nearest = archive_root
    while not os.path.lexists(nearest):
        nearest = nearest.parent
    result = {'receipt_path': None, 'exported': [], 'retained': []}
    with directory(archive_root, nearest) as root_fd:
        job = 'build-export-' + uuid.uuid4().hex
        os.mkdir(job, mode=0o700, dir_fd=root_fd)
        job_path = archive_root / job
        with relative_directory(root_fd, (job,)) as job_fd, directory(checkout) as checkout_fd:
            if sys.platform == 'darwin' and darwin_acl(job_fd, clear=True) is not None:
                raise Refused('Export directory inherited an ACL that could not be removed')
            head = git(checkout, 'rev-parse', 'HEAD')
            receipt = {'version': 1, 'kind': 'task-workspace-export',
                       'checkout': str(checkout), 'head': head,
                       'checkout_identity': list(identity(os.fstat(checkout_fd))),
                       'export_root': str(job_path),
                       'export_identity': list(identity(os.fstat(job_fd))), 'caches': {}}
            for path in candidates(checkout):
                try:
                    metadata(checkout, path)
                    with lease(checkout, path), directory(path) as cache_fd:
                        ensure_idle(path)
                        owner = metadata_fd(checkout, path, cache_fd)
                        cache_identity = list(identity(os.fstat(cache_fd)))
                        entries = snapshot_artifacts(cache_fd, checkout=checkout)
                        amount = sum(e.get('bytes', 0) + e.get('metadata_bytes', 0)
                                     for e in entries.values())
                        if archive_free_bytes(job_fd) - amount - 4096 * len(entries) < EXPORT_RESERVE_BYTES:
                            raise Refused('Export would leave less than 30 GiB free')
                        relative = str(path.relative_to(cache_base(checkout)))
                        name = hashlib.sha256(relative.encode()).hexdigest()
                        with relative_directory(job_fd, (name,), create=True) as target_fd:
                            copy_artifacts(cache_fd, target_fd, entries)
                            if snapshot_artifacts(cache_fd, checkout=checkout) != entries:
                                raise Refused('Source artifacts changed during export')
                            if payload(snapshot_artifacts(target_fd, archive=True, checkout=checkout)) != payload(entries):
                                raise Refused('Exported artifacts did not verify')
                            export_identity = list(identity(os.fstat(target_fd)))
                        if git(checkout, 'rev-parse', 'HEAD') != head:
                            raise Refused('Checkout HEAD changed during export')
                        receipt['caches'][relative] = {'owner': owner,
                            'identity': cache_identity, 'export_identity': export_identity,
                            'entries': entries}
                        result['exported'].append({'path': str(path),
                            'artifact_count': len(entries), 'exported_bytes': amount})
                except (Refused, OSError, ValueError, subprocess.TimeoutExpired) as error:
                    result['retained'].append({'path': str(path), 'reason': str(error)})
            serialized = (json.dumps(receipt, ensure_ascii=False, separators=(',', ':')) + '\n').encode()
            if len(serialized) > MAX_RECEIPT_BYTES:
                raise Refused('Export receipt is too large to verify safely')
            receipt_fd = os.open('receipt.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 mode=0o600, dir_fd=job_fd)
            with os.fdopen(receipt_fd, 'wb') as target:
                target.write(serialized)
                target.flush()
                os.fsync(target.fileno())
            os.fsync(job_fd)
            os.fsync(root_fd)
            result['receipt_path'] = str(job_path / 'receipt.json')
    return result


@contextmanager
def receipt_guard(checkout, path, receipt_path):
    receipt_path = Path(os.path.abspath(receipt_path))
    if receipt_path.name != 'receipt.json' or receipt_path.is_relative_to(checkout):
        raise Refused('Receipt must be an outside-checkout export receipt')
    inspect_export_location(checkout, receipt_path.parent)
    with directory(receipt_path.parent) as export_fd:
        info = os.fstat(export_fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise Refused('Export directory must be private and owned by this user')
        if sys.platform == 'darwin' and darwin_acl(export_fd) is not None:
            raise Refused('Export directory must not grant access through an ACL')
        fd = os.open(receipt_path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=export_fd)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077
                    or info.st_size > MAX_RECEIPT_BYTES):
                raise Refused('Receipt must be a bounded private regular file')
            with os.fdopen(fd) as source:
                fd = None
                data = json.load(source)
        finally:
            if fd is not None:
                os.close(fd)
        try:
            if (data['version'] != 1 or data['kind'] != 'task-workspace-export'
                    or data['checkout'] != str(checkout)
                    or data['export_root'] != str(receipt_path.parent)
                    or data['export_identity'] != list(identity(os.fstat(export_fd)))):
                raise Refused('Receipt does not match this checkout/export directory')
            record = data['caches'].get(str(path.relative_to(cache_base(checkout))))
            if record is None:
                raise Refused('Receipt has no successful export for this cache')
            relative = str(path.relative_to(cache_base(checkout)))
            export_name = hashlib.sha256(relative.encode()).hexdigest()
            with relative_directory(export_fd, (export_name,)) as artifacts_fd:
                def verify(cache_fd):
                    with directory(checkout) as checkout_fd, directory(receipt_path.parent) as current_export, \
                            relative_directory(export_fd, (export_name,)) as current_artifacts:
                        current_info = os.fstat(current_export)
                        if (current_info.st_uid != os.getuid()
                                or stat.S_IMODE(current_info.st_mode) & 0o077
                                or (sys.platform == 'darwin' and darwin_acl(current_export) is not None)):
                            raise Refused('Export directory is no longer private')
                        if (data['checkout_identity'] != list(identity(os.fstat(checkout_fd)))
                                or data['export_identity'] != list(identity(os.fstat(current_export)))
                                or data['head'] != git(checkout, 'rev-parse', 'HEAD')):
                            raise Refused('Checkout HEAD/path or export directory changed since export')
                        if (record['export_identity'] != list(identity(os.fstat(artifacts_fd)))
                                or record['export_identity'] != list(identity(os.fstat(current_artifacts)))):
                            raise Refused('Export artifact directory changed since export')
                    if (record['owner'] != metadata_fd(checkout, path, cache_fd)
                            or record['identity'] != list(identity(os.fstat(cache_fd)))):
                        raise Refused('Cache ownership/path changed since export')
                    if snapshot_artifacts(cache_fd, checkout=checkout) != record['entries']:
                        raise Refused('Protected artifacts changed or were added since export')
                    if payload(snapshot_artifacts(artifacts_fd, archive=True, checkout=checkout)) != payload(record['entries']):
                        raise Refused('Exported artifact is missing or changed')
                yield verify
        except (KeyError, TypeError, AttributeError) as error:
            raise Refused('Malformed export receipt') from error


def ensure_idle(path):
    if not shutil.which('lsof'):
        raise Refused('lsof is unavailable; active-file inspection is required')
    result = subprocess.run(['lsof', '-F', 'p', '+D', str(path)], capture_output=True,
                            text=True, timeout=30)
    # Pinned inspection descriptors belong to this helper, not an active builder.
    owner = None
    for line in result.stdout.splitlines():
        if line.startswith('p') and line[1:].isdigit():
            owner = int(line[1:])
            if owner != os.getpid():
                raise Refused('Cache has open files or a process working inside it')
        elif not (line.startswith('f') and owner == os.getpid()):
            raise Refused('Active-file inspection returned an unexpected record')
    if result.returncode not in (0, 1) or result.stderr.strip():
        raise Refused('Active-file inspection was inconclusive')


def identity(info):
    return info.st_dev, info.st_ino


def remove_empty_cache_dir(parent, name, fd):
    """Retry a Finder metadata race once. Never rescan and erase new work."""
    try:
        os.rmdir(name, dir_fd=parent)
        return
    except OSError as error:
        if (error.errno != errno.ENOTEMPTY or os.listdir(fd) != ['.DS_Store']
                or identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != identity(os.fstat(fd))):
            raise
        info = os.stat('.DS_Store', dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise
        entry = os.open('.DS_Store', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            if (identity(os.fstat(entry)) != identity(info)
                    or os.read(entry, 8) != bytes.fromhex('0000000142756431')
                    or identity(os.stat('.DS_Store', dir_fd=fd, follow_symlinks=False)) != identity(info)):
                raise
            os.unlink('.DS_Store', dir_fd=fd)
        finally:
            os.close(entry)
    if identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != identity(os.fstat(fd)):
        raise Refused('Cache directory changed during metadata retry')
    os.rmdir(name, dir_fd=parent)


def remove_contents_fd(fd, *, build_cache=False):
    """Delete through already-opened directories, never reopening the cache root."""
    names = os.listdir(fd)
    if build_cache and MARKER in names:
        names.remove(MARKER)
        names.append(MARKER)
    for name in names:
        original = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISDIR(original.st_mode):
            child = os.open(name, DIRECTORY_FLAGS, dir_fd=fd)
            try:
                if identity(os.fstat(child)) != identity(original):
                    raise Refused('Build subdirectory changed during removal')
                remove_contents_fd(child, build_cache=build_cache)
                if identity(os.stat(name, dir_fd=fd, follow_symlinks=False)) != identity(original):
                    raise Refused('Build subdirectory was replaced; replacement preserved')
                if build_cache:
                    remove_empty_cache_dir(fd, name, child)
                else:
                    os.rmdir(name, dir_fd=fd)
            finally:
                os.close(child)
        else:
            os.unlink(name, dir_fd=fd)


def remove_owned(checkout, path, artifact_guard=None):
    guard = artifact_guard or important_artifacts_fd
    with directory(path.parent) as parent_fd:
        cache_fd = os.open(path.name, DIRECTORY_FLAGS, dir_fd=parent_fd)
        quarantine = '.deleting-' + uuid.uuid4().hex
        renamed = False
        try:
            metadata_fd(checkout, path, cache_fd)
            guard(cache_fd)
            expected = identity(os.fstat(cache_fd))
            ensure_idle(path)
            # Rename and delete relative to the pinned parent, never the absolute path.
            os.rename(path.name, quarantine, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            renamed = True
            if identity(os.stat(quarantine, dir_fd=parent_fd, follow_symlinks=False)) != expected:
                raise Refused('Cache was replaced during inspection; removal refused')
            metadata_fd(checkout, path, cache_fd)
            guard(cache_fd)
            remove_contents_fd(cache_fd, build_cache=True)
            if identity(os.stat(quarantine, dir_fd=parent_fd, follow_symlinks=False)) != expected:
                raise Refused('Cache was replaced during removal; replacement preserved')
            remove_empty_cache_dir(parent_fd, quarantine, cache_fd)
            renamed = False
        finally:
            os.close(cache_fd)
            if renamed:
                # Preserve a failed deletion for inspection; never overwrite a replacement.
                try:
                    os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    os.rename(quarantine, path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                else:
                    raise Refused(f'Removal interrupted; preserved recovery directory {quarantine}')


def clean_build(checkout, apply=False, receipt_path=None):
    paths = candidates(checkout)
    # A retained cache may refer to an otherwise disposable neighbour. Hold all
    # cooperative builders still while checking the complete cache set, and
    # refuse the pass when a protected link cannot be safely relocated.
    try:
        with ExitStack() as stack:
            for path in paths:
                stack.enter_context(lease(checkout, path, create=apply))
            for path in paths:
                with directory(path) as fd:
                    validate_artifact_links(fd, checkout)
            return clean_leased_build(checkout, paths, apply, receipt_path)
    except (Refused, OSError, ValueError, subprocess.TimeoutExpired) as error:
        return {'removed': [], 'would_remove': [],
                'retained': [{'path': str(path), 'reason': str(error)} for path in paths]}


def clean_leased_build(checkout, paths, apply, receipt_path):
    result = {'removed': [], 'would_remove': [], 'retained': []}
    for path in paths:
        try:
            metadata(checkout, path)
            if receipt_path is None:
                important_artifacts(path)
                amount = size_bytes(path)
                if apply:
                    inspect_path(checkout, path)
                    remove_owned(checkout, path)
            else:
                with receipt_guard(checkout, path, receipt_path) as guard:
                    with directory(path) as cache_fd:
                        guard(cache_fd)
                    amount = size_bytes(path)
                    if apply:
                        inspect_path(checkout, path)
                        remove_owned(checkout, path, guard)
            result['removed' if apply else 'would_remove'].append(
                {'path': str(path), 'allocated_bytes': amount})
        except (Refused, OSError, ValueError, subprocess.TimeoutExpired) as error:
            result['retained'].append({'path': str(path), 'reason': str(error)})
    return result


def measured(path):
    result = {'path': str(path)}
    try:
        result['allocated_bytes'] = size_bytes(path)
    except (Refused, OSError, ValueError, subprocess.TimeoutExpired) as error:
        result['measurement_error'] = str(error)
    return result


def status(checkout, summary=False):
    warnings = []
    caches = []
    free = shutil.disk_usage(checkout).free
    if free < 30 * GIB:
        warnings.append('Less than 30 GiB free; inspect capacity before heavy builds')
    for path in candidates(checkout):
        try:
            metadata(checkout, path)
            amount = size_bytes(path)
            caches.append({'path': str(path), 'allocated_bytes': amount})
            if amount > 10 * GIB:
                warnings.append(f'Build cache exceeds 10 GiB: {path}')
        except (Refused, OSError, subprocess.TimeoutExpired) as error:
            warnings.append(f'Protected/unmeasured cache {path}: {error}')
    worktrees = [entry.removeprefix('worktree ') for entry in
                 git(checkout, 'worktree', 'list', '--porcelain', '-z').split('\0')
                 if entry.startswith('worktree ')]
    result = {'checkout': str(checkout), 'branch': git(checkout, 'branch', '--show-current'),
              'free_bytes': free, 'registered_worktrees': worktrees,
              'build_caches': caches, 'warnings': warnings}
    if not summary:
        roots = list(dict.fromkeys([checkout, Path(worktrees[0])]))
        result['worktree_sizes'] = [measured(Path(path)) for path in worktrees]
        result['tmp_sizes'] = [measured(root / 'tmp') for root in roots]
        result['legacy_tmp_directories'] = [measured(path) for root in roots
            if (root / 'tmp').is_dir() and not (root / 'tmp').is_symlink()
            for path in sorted((root / 'tmp').iterdir())
            if path.name != 'task-builds' and path.is_dir() and not path.is_symlink()]
        result['measurement_note'] = 'Allocated du bytes overlap for nested paths; do not sum as reclaimed space'
    return result


def run_build(checkout, platform, configuration, command):
    path = cache_base(checkout) / component(platform) / component(configuration)
    with lease(checkout, path) as lock_fd:
        allocate(checkout, path)
        for warning in status(checkout, summary=True)['warnings']:
            print(f'task-workspace: {warning}', file=sys.stderr)
        env = dict(os.environ, TASK_BUILD_CACHE=str(path),
                   TASK_WORKSPACE_LEASED=f'{checkout}:{platform}:{configuration}')
        # Gate exec until the PGID is durable. Long-lived helpers (e.g. adb)
        # must not inherit the cache lock after their foreground build exits.
        read_fd, start_fd = os.pipe()
        try:
            child = subprocess.Popen(
                [sys.executable, '-B', '-c',
                 'import os,sys; fd=int(sys.argv[1]); ok=os.read(fd,1); os.close(fd); '
                 'ok==b"1" or sys.exit(125); os.execvpe(sys.argv[2],sys.argv[2:],os.environ)',
                 str(read_fd), *command],
                env=env, start_new_session=True, pass_fds=(read_fd,))
            write_lease(lock_fd, {'pgid': child.pid})
            os.write(start_fd, b'1')
        finally:
            os.close(start_fd)
            os.close(read_fd)
        previous = {}
        cancelled = False
        completed = False
        def forward(signum, _frame):
            nonlocal cancelled
            cancelled = True
            if group_alive(child.pid):
                os.killpg(child.pid, signum)
        try:
            for signum in (signal.SIGINT, signal.SIGTERM):
                previous[signum] = signal.signal(signum, forward)
            code = child.wait()
            completed = True
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGTERM)
                child.wait()
            # A completed foreground command may leave idle Gradle/download daemons.
            # Preserve process-group protection after interruption or helper failure.
            if (completed and not cancelled) or not group_alive(child.pid):
                write_lease(lock_fd, None)
        return code if code >= 0 else 128 - code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['status', 'build-path', 'clean-build', 'export-build', 'run'])
    parser.add_argument('--checkout', type=Path, default=Path.cwd())
    parser.add_argument('--platform')
    parser.add_argument('--configuration')
    parser.add_argument('--summary', action='store_true', help='Skip full worktree/tmp size inventory')
    parser.add_argument('--apply', action='store_true', help='Remove eligible owned build caches')
    parser.add_argument('--archive-root', type=Path, help='Outside-checkout destination for protected build artifacts')
    parser.add_argument('--receipt', type=Path, help='Verified export receipt for protected cache cleanup')
    options = sys.argv[1:]
    separator = options.index('--') if '--' in options else len(options)
    args = parser.parse_args(options[:separator])
    command = options[separator + 1:]
    if args.apply and args.command != 'clean-build':
        parser.error('--apply is only valid with clean-build')
    if args.summary and args.command != 'status':
        parser.error('--summary is only valid with status')
    if args.receipt and args.command != 'clean-build':
        parser.error('--receipt is only valid with clean-build')
    if args.archive_root and args.command != 'export-build':
        parser.error('--archive-root is only valid with export-build')
    if args.command == 'export-build' and not args.archive_root:
        parser.error('export-build requires --archive-root')
    if args.command in ('build-path', 'run') and not (args.platform and args.configuration):
        parser.error('build-path/run requires --platform and --configuration')
    if args.command == 'run' and not command:
        parser.error('run requires -- followed by a build command')
    if command and args.command != 'run':
        parser.error('A child command is only valid with run')
    try:
        checkout = checkout_root(args.checkout)
        if args.command == 'build-path':
            print(build_path(checkout, args.platform, args.configuration))
            return 0
        if args.command == 'run':
            return run_build(checkout, args.platform, args.configuration, command)
        if args.command == 'status':
            result = status(checkout, args.summary)
        elif args.command == 'export-build':
            result = export_build(checkout, args.archive_root)
        else:
            free_before = shutil.disk_usage(checkout).free
            result = clean_build(checkout, args.apply, args.receipt)
            result['free_bytes_before'] = free_before
            result['free_bytes_after'] = shutil.disk_usage(checkout).free
            result['observed_free_bytes_delta'] = result['free_bytes_after'] - free_before
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result.get('retained') else 0
    except (Refused, OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(f'task-workspace: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
