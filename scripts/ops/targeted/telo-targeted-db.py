#!/usr/bin/env python3
"""Provision a fresh, isolated Telo CI MySQL instance. Run as root on gmk-prod-1."""
import argparse
import os
import pwd
import secrets
import shutil
import socket
import stat
import subprocess
import tempfile
import time
from pathlib import Path

HOST = 'gmk-prod-1'
ACCOUNT = 'telo-targeted-mysql'
BASE = Path('/opt/tvk-ci-mysql/current')
MYSQLD = BASE / 'bin/mysqld'
LIBRARIES = f'/opt/tvk-ci-mysql/compat/lib:{BASE}/lib/private:{BASE}/lib'
MYSQL = Path('/usr/bin/mysql')
DATA = Path('/var/lib/telo-targeted-mysql')
RUN = Path('/run/telo-targeted-mysql')
SOCKET = RUN / 'mysql.sock'
ETC = Path('/etc/telo-targeted-mysql')
ROOT_CNF = ETC / 'root-client.cnf'
TEST_CNF = ETC / 'test-client.cnf'
ENV = ETC / 'runner.env'
UNIT = Path('/etc/systemd/system/telo-targeted-mysql.service')
SCHEMA = 'telo_test_ci'
USER = 'telo_ci'


def require_host():
    if os.geteuid() != 0 or socket.gethostname() != HOST:
        raise RuntimeError('Requires root on the designated host')


def clean_env():
    return {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': '/nonexistent',
            'MYSQL_TEST_LOGIN_FILE': '/dev/null', 'LANG': 'C.UTF-8'}


def server_env():
    return dict(clean_env(), LD_LIBRARY_PATH=LIBRARIES)


def verify_binary():
    result = subprocess.run([str(MYSQLD), '--no-defaults', '--version'], env=server_env(),
                            cwd='/', capture_output=True, timeout=10)
    if result.returncode or b'Ver 8.4.' not in result.stdout:
        raise RuntimeError('MySQL 8.4 runtime or compatibility libraries unavailable')


def run(args, sql=None):
    result = subprocess.run([str(x) for x in args], input=sql, text=True,
                            capture_output=True, env=clean_env())
    if result.returncode:
        # Neither command output nor SQL may be printed: they can contain credentials.
        raise RuntimeError('Provisioning command failed: ' + Path(args[0]).name)
    return result.stdout.strip()


def mysql(sock, sql, cnf=None):
    defaults = '--defaults-file=' + str(cnf) if cnf else '--no-defaults'
    return run([MYSQL, defaults, '--protocol=socket', '--socket=' + str(sock),
                '--user=' + (USER if cnf == TEST_CNF else 'root'),
                '--batch', '--skip-column-names'], sql)


def secure_file(path, contents):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        stream.write(contents)
        stream.flush()
        os.fsync(stream.fileno())


def check_private(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
        raise RuntimeError('Unsafe credential file ownership or permissions')


def options(sock):
    return ['--no-defaults', '--basedir=' + str(BASE), '--datadir=' + str(DATA),
            '--socket=' + str(sock), '--pid-file=' + str(sock.parent / 'mysqld.pid'),
            '--skip-networking', '--skip-name-resolve', '--mysqlx=OFF', '--skip-log-bin', '--local-infile=OFF',
            '--secure-file-priv=NULL', '--performance-schema=OFF', '--innodb-flush-log-at-trx-commit=2',
            '--innodb-redo-log-capacity=64M', '--table-open-cache=128', '--table-definition-cache=128',
            '--innodb-buffer-pool-size=128M', '--default-time-zone=+00:00',
            '--max-connections=16', '--partial-revokes=ON']


def unit_text():
    command = ' '.join([str(MYSQLD), *options(SOCKET)])
    return f'''[Unit]
Description=Isolated Telo targeted CI MySQL
After=local-fs.target

[Service]
Type=simple
User={ACCOUNT}
Group={ACCOUNT}
Slice=system-valci.slice
RuntimeDirectory=telo-targeted-mysql
RuntimeDirectoryMode=0750
Environment=LD_LIBRARY_PATH={LIBRARIES}
ExecStart={command}
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes
PrivateNetwork=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
PrivateDevices=yes
CapabilityBoundingSet=
TasksMax=96
CPUWeight=20
IOWeight=20
RestrictAddressFamilies=AF_UNIX
IPAddressDeny=any
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadWritePaths={DATA}
MemoryHigh=384M
MemoryMax=640M
Nice=15
UMask=0007

[Install]
WantedBy=multi-user.target
'''


def verify(sock, root_cnf, test_cnf):
    identity = mysql(sock, 'SELECT @@datadir, @@skip_networking, @@log_bin, '
                     '@@partial_revokes, @@socket, @@max_connections, @@time_zone, '
                     '@@local_infile, @@innodb_buffer_pool_size;\n', root_cnf).split('\t')
    if len(identity) != 9 or Path(identity[0]).resolve() != DATA.resolve() or identity[1:4] != ['1', '0', '1'] \
            or identity[4] != str(sock) or identity[5:] != ['16', '+00:00', '0', '134217728']:
        raise RuntimeError('Unexpected MySQL instance settings')
    active_x = mysql(sock, "SELECT COUNT(*) FROM information_schema.plugins "
                     "WHERE LOWER(PLUGIN_NAME)='mysqlx' AND PLUGIN_STATUS='ACTIVE';\n", root_cnf)
    if active_x != '0':
        raise RuntimeError('MySQL X plugin is active')
    login = mysql(sock, f'USE `{SCHEMA}`; SELECT CURRENT_USER(), DATABASE();\nSHOW GRANTS;\n', test_cnf).splitlines()
    if len(login) != 3 or login[0] != f'{USER}@localhost\t{SCHEMA}':
        raise RuntimeError('Unexpected test login or grants')
    expected_user = f' TO `{USER}`@`localhost`'
    if login[1] != 'GRANT USAGE ON *.*' + expected_user or login[2] != f'GRANT ALL PRIVILEGES ON `{SCHEMA}`.*' + expected_user:
        raise RuntimeError('Unexpected test grants')


def runner_env(password):
    return (f'TELO_TEST_DB_NAME={SCHEMA}\nTELO_TEST_DB_USER={USER}\n'
            f'TELO_TEST_DB_PASSWORD={password}\nTELO_TEST_DB_SOCKET={SOCKET}\n')


def check():
    info = ETC.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise RuntimeError('Unsafe credential directory')
    check_private(ROOT_CNF)
    check_private(TEST_CNF)
    check_private(ENV)
    values = dict(line.split('=', 1) for line in ENV.read_text().splitlines())
    if set(values) != {'TELO_TEST_DB_NAME', 'TELO_TEST_DB_USER', 'TELO_TEST_DB_PASSWORD', 'TELO_TEST_DB_SOCKET'} \
            or values['TELO_TEST_DB_NAME'] != SCHEMA or values['TELO_TEST_DB_USER'] != USER \
            or values['TELO_TEST_DB_SOCKET'] != str(SOCKET) or len(values['TELO_TEST_DB_PASSWORD']) != 64 \
            or any(c not in '0123456789abcdef' for c in values['TELO_TEST_DB_PASSWORD']):
        raise RuntimeError('Invalid runner environment')
    if TEST_CNF.read_text() != f'[client]\npassword={values["TELO_TEST_DB_PASSWORD"]}\n':
        raise RuntimeError('Test client and runner credentials differ')
    verify(SOCKET, ROOT_CNF, TEST_CNF)


def install():
    # Never adopt or overwrite an existing instance, even after a partial installation.
    for path in (DATA, RUN, ETC, UNIT):
        if os.path.lexists(path):
            raise RuntimeError('Existing instance paths require manual inspection')
    if not MYSQLD.is_file() or not MYSQL.is_file():
        raise RuntimeError('MySQL binaries unavailable')
    verify_binary()
    try:
        pwd.getpwnam(ACCOUNT)
    except KeyError:
        pass
    else:
        raise RuntimeError('Dedicated account already exists; inspect before provisioning')
    run(['useradd', '--system', '--user-group', '--no-create-home', '--shell', '/usr/sbin/nologin', ACCOUNT])
    account = pwd.getpwnam(ACCOUNT)
    ETC.mkdir(mode=0o700)
    DATA.mkdir(mode=0o700)
    os.chown(DATA, account.pw_uid, account.pw_gid)
    root_password, test_password = secrets.token_hex(32), secrets.token_hex(32)
    secure_file(ROOT_CNF, f'[client]\npassword={root_password}\n')
    secure_file(TEST_CNF, f'[client]\npassword={test_password}\n')
    # Bootstrap uses a private directory owned by the dedicated MySQL UID.
    private = Path(tempfile.mkdtemp(prefix='telo-targeted-bootstrap-', dir='/run'))
    os.chown(private, account.pw_uid, account.pw_gid)
    sock = private / 'mysql.sock'

    def drop_privileges():
        os.initgroups(ACCOUNT, account.pw_gid)
        os.setgid(account.pw_gid)
        os.setuid(account.pw_uid)

    process = None
    try:
        init = subprocess.run([str(MYSQLD), '--no-defaults', '--initialize-insecure', '--skip-name-resolve',
                               '--basedir=' + str(BASE), '--datadir=' + str(DATA)],
                              preexec_fn=drop_privileges, env=server_env(), cwd='/', capture_output=True)
        if init.returncode:
            raise RuntimeError('MySQL initialization failed')
        process = subprocess.Popen([str(MYSQLD), *options(sock)], preexec_fn=drop_privileges,
                                   env=server_env(), cwd='/', stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(120):
            if process.poll() is not None:
                raise RuntimeError('Private bootstrap server exited')
            try:
                mysql(sock, 'SELECT 1;\n')
                break
            except RuntimeError:
                time.sleep(0.5)
        else:
            raise RuntimeError('Private bootstrap server did not start')
        mysql(sock, f"ALTER USER 'root'@'localhost' IDENTIFIED BY '{root_password}';\n")
        mysql(sock, f"CREATE DATABASE `{SCHEMA}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;\n"
              f"CREATE USER '{USER}'@'localhost' IDENTIFIED BY '{test_password}';\n"
              f"GRANT ALL PRIVILEGES ON `{SCHEMA}`.* TO '{USER}'@'localhost';\n", ROOT_CNF)
        verify(sock, ROOT_CNF, TEST_CNF)
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        shutil.rmtree(private)
    # Publish only after root is password-protected and bootstrap is stopped.
    secure_file(ENV, runner_env(test_password))
    secure_file(UNIT, unit_text())
    UNIT.chmod(0o644)
    run(['systemctl', 'daemon-reload'])
    run(['systemd-analyze', 'verify', str(UNIT)])
    run(['systemctl', 'enable', '--now', UNIT.name])
    for _ in range(60):
        try:
            mysql(SOCKET, 'SELECT 1;', ROOT_CNF)
            break
        except RuntimeError:
            time.sleep(.5)
    check()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--install', action='store_true')
    group.add_argument('--check', action='store_true')
    args = parser.parse_args()
    require_host()
    if args.install:
        install()
    else:
        check()
    print('Targeted MySQL verification passed')


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, ValueError) as exc:
        # Only our explicit validation errors are suitable for the receipt.
        detail = str(exc) if type(exc) is RuntimeError else type(exc).__name__
        raise SystemExit('Targeted MySQL operation stopped: ' + detail) from None
