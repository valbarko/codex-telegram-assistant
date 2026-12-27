#!/usr/bin/env python3
"""Root-owned health gate. Only aggregate counts/times survive a sample."""
import calendar
import hashlib
import json
import math
import os
from pathlib import Path
import pwd
import socket
import subprocess
import sys
import time

UNIT = 'telo-ci-targeted.service'
SLICE = Path('/sys/fs/cgroup/system.slice/system-valci.slice')
PRIVATE = Path('/var/lib/telo-targeted-health')
READY = Path('/run/telo-targeted-health/ready')
GUARD = Path('/var/lib/telo-api-guard/state.json')
LOGS = {'telo': Path('/var/log/caddy/telovporyadke-api.log'),
        'gmk': Path('/var/log/caddy/gmk-access.log'),
        'tvk': Path('/srv/inyourbody/logs/caddy-access.json')}
NFT = ['nft', '-n', 'list', 'table', 'inet', 'telo_targeted']


def run(args, data=None):
    return subprocess.run(args, input=data, capture_output=True, text=True, timeout=4, check=True).stdout


def rules(uid, ports, exists):
    # The site suite creates a temporary Caddy on a random loopback port.
    # No other local peers except the DNS stub and ephemeral TCP fixtures.
    if not isinstance(uid, int) or uid < 1 or any(type(p) != int or not 1 <= p <= 65535 for p in ports):
        raise ValueError('bad account or port')
    deny = ', '.join(map(str, sorted(set(ports) | {22, 80, 443, 2019, 3306, 33060})))
    prefix = 'delete table inet telo_targeted\n' if exists else ''
    return prefix + f'''table inet telo_targeted {{
 chain output {{
  type filter hook output priority -11; policy accept;
  meta skuid {uid} ip daddr 127.0.0.53 udp dport 53 accept
  meta skuid {uid} ip daddr 127.0.0.53 tcp dport 53 accept
  meta skuid {uid} fib daddr type local tcp dport {{ {deny} }} reject
  meta skuid {uid} ip daddr 127.0.0.1 tcp dport 32768-60999 accept
  meta skuid {uid} fib daddr type local reject
  meta skuid {uid} ip daddr {{ 10.0.0.0/8, 100.64.0.0/10, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16 }} reject
  meta skuid {uid} ip6 daddr {{ fc00::/7, fe80::/10 }} reject
 }}
}}
'''


def network():
    uid = pwd.getpwnam('telo-ci-targeted').pw_uid
    ports = {int(line.split()[3].rsplit(':', 1)[1]) for line in run(['ss', '-H', '-lnt']).splitlines()}
    exists = subprocess.run(NFT, capture_output=True).returncode == 0
    data = rules(uid, ports, exists)
    run(['nft', '-c', '-f', '-'], data)
    run(['nft', '-f', '-'], data)
    (PRIVATE / 'network').write_text(network_hash())


def network_hash():
    return hashlib.sha256(run(NFT).encode()).hexdigest()


def preflight():
    if not 0 <= time.time() - READY.stat().st_mtime < 45:
        raise RuntimeError('No fresh admission heartbeat')
    if os.getuid() != pwd.getpwnam('telo-ci-targeted').pw_uid:
        raise RuntimeError('Unexpected CI identity')
    for path in ['/run/tvk-ci-mysql/mysql.sock', '/run/mysqld/mysqld.sock', '/run/docker.sock',
                 '/var/lib/telo-ci/test.env', '/srv/inyourbody', '/etc/telo-targeted-mysql/root-client.cnf']:
        if os.access(path, os.R_OK):
            raise RuntimeError('Inaccessible path visible')
    if os.environ.get('TELO_CI_TARGETED') != '1':
        raise RuntimeError('Missing targeted plan guard')
    if os.environ.get('TELO_TEST_DB_SOCKET') != '/run/telo-targeted-mysql/mysql.sock':
        raise RuntimeError('Unexpected test socket')
    for port in (22, 443, 3306):
        with socket.socket() as sock:
            sock.settimeout(1)
            if sock.connect_ex(('127.0.0.1', port)) == 0:
                raise RuntimeError('Host network is not isolated')
    run(['php', '-r', """$p=new PDO('mysql:unix_socket=/run/telo-targeted-mysql/mysql.sock;dbname=telo_test_ci',
        getenv('TELO_TEST_DB_USER'),getenv('TELO_TEST_DB_PASSWORD'));
        if (!$p->query("SELECT @@datadir='/var/lib/telo-targeted-mysql/' AND @@skip_networking AND NOT @@log_bin
        AND CURRENT_USER()='telo_ci@localhost'")->fetchColumn()) exit(1);"""])


def healthy(data, now):
    check = data['last_check']
    return (0 <= now - check['ts'] < 60 and check['api'] is True and check['db'] is True
            and not data['active'] and not data['log_failures'] and not check['queue']
            and not data['error_window']['active'])


def activity(state, now, running):
    # A worker observed late in a window cannot explain earlier slow requests.
    # Record only adjacent observations. Never bridge a stopped monitor.
    intervals = state.setdefault('intervals', [])
    since = state.get('observed')
    if since is not None and 0 < now - since < 45:
        intervals.append([since, now])
    state['observed'] = now if running else None
    start = int(now // 300) * 300 - 300
    state['intervals'] = [pair for pair in intervals if pair[1] > start]


def percentile(times):
    return sorted(times)[math.ceil(len(times) * .95)-1] if times else None


def sample(name, path, start, end, intervals=()):
    times, active, errors, count = [], [], 0, 0
    with path.open('rb') as stream:
        size = os.fstat(stream.fileno()).st_size
        if size > 4 * 1024**2:
            stream.seek(-4 * 1024**2, 2)
            stream.readline()
        for line in stream:
            if not line.endswith(b'\n'):
                continue
            if name != 'telo' and b'/api/' not in line:
                continue
            row = json.loads(line[line.index(b'{'):])
            if name == 'gmk':
                ts = calendar.timegm(time.strptime(line[:19].decode(), '%Y/%m/%d %H:%M:%S'))
            else:
                ts = row['ts']
            if not start <= ts < end:
                continue
            if name != 'telo' and not row['request']['uri'].startswith('/api/'):
                continue
            count += 1
            if row['status'] >= 500:
                errors += 1
            if 200 <= row['status'] < 300:
                duration = round(1000 * row['duration'])
                times.append(duration)
                if any(a <= ts < b for a, b in intervals):
                    active.append(duration)
    return {'n': len(times), 'total': count, 'errors': errors, 'p95': percentile(times),
            'active_n': len(active), 'active_p95': percentile(active)}


def regression(rows):
    # Compare two distinct, consecutive busy windows to similar-volume idle
    # windows. Never treat missing data as a latency of zero.
    last = rows[-1]
    if last['errors'] >= 3 and last['errors'] >= .01 * last['total']:
        return '5xx'
    if len(rows) < 3 or rows[-1]['end'] - rows[-2]['end'] != 300:
        return None
    for recent in rows[-2:]:
        if not recent['busy'] or recent.get('active_n', 0) < 20:
            return None
        baseline = [r['p95'] for r in rows[:-2] if not r['busy'] and r['n'] >= 20
                    and .75 * recent['n'] <= r['n'] <= 1.25 * recent['n']]
        if not baseline or recent['active_p95'] * 100 <= 115 * sorted(baseline)[len(baseline)//2]:
            return None
    return 'p95'


def has_worker():
    path = SLICE / UNIT
    for file in path.rglob('cgroup.procs'):
        for pid in file.read_text().split():
            try:
                if (Path('/proc') / pid / 'comm').read_text().startswith('Runner.Worker'):
                    return True
            except FileNotFoundError:
                continue
    return False


def measure(now, state):
    if not healthy(json.loads(GUARD.read_text()), now):
        return 'api-guard'
    if network_hash() != (PRIVATE / 'network').read_text():
        return 'isolation'
    if not Path('/run/telo-targeted-mysql/mysql.sock').is_socket():
        return 'test-db'
    if not (SLICE / 'telo-targeted-mysql.service').is_dir():
        return 'test-db-slice'
    events = dict(line.split() for line in (SLICE / 'memory.events').read_text().splitlines())
    if int(events['oom']) > state.setdefault('oom', int(events['oom'])):
        return 'oom'
    data = dict(line.split(':', 1) for line in Path('/proc/meminfo').read_text().splitlines())
    if int(data['MemAvailable'].split()[0]) < 512 * 1024:
        return 'memory'
    running = has_worker()
    activity(state, now, running)
    end = int(now // 300) * 300
    reason = None
    if state.get('end') != end:
        intervals = [(a, b) for a, b in state['intervals'] if a < end and b > end - 300]
        busy = bool(intervals) or state.get('busy', False)
        for name, path in LOGS.items():
            row = sample(name, path, end - 300, end, intervals)
            history = state.setdefault(name, [])
            # Older versions could latch before committing the window cursor.
            if history and history[-1]['end'] == end:
                continue
            history.append(dict(row, end=end, busy=busy))
            del history[:-288]
            issue = regression(history)
            if issue and not reason:
                reason = name + '-' + issue
        state.update(end=end, busy=False)
    state['busy'] = state.get('busy', False) or running
    return reason


def monitor():
    blocked, record = PRIVATE / 'blocked', PRIVATE / 'samples.json'
    if not blocked.exists():
        try:
            state = json.loads(record.read_text()) if record.exists() else {}
            # During boot give MySQL and the existing API monitor time to
            # produce their first samples. Do not grant early admission.
            if not READY.exists() and float(Path('/proc/uptime').read_text().split()[0]) < 120:
                if not GUARD.exists() or not Path('/run/telo-targeted-mysql/mysql.sock').is_socket() or (
                        time.time() - GUARD.stat().st_mtime > 45):
                    return
            reason = measure(time.time(), state)
            staging = PRIVATE / 'sample.tmp'
            staging.write_text(json.dumps(state))
            staging.replace(record)
            if not reason:
                READY.touch()
                return
        except Exception as exc:
            reason = 'monitor-' + type(exc).__name__
        blocked.write_text(reason + '\n')
        print('Admission disabled:', reason, flush=True)
    READY.unlink(missing_ok=True)
    # Running jobs retain their slot until cleanup. New admissions check the
    # heartbeat under the queue lock even when the listener is still draining.
    if not has_worker() and (SLICE / UNIT).exists():
        run(['systemctl', 'stop', '--no-block', UNIT])


if __name__ == '__main__':
    command = sys.argv[1]
    if command == 'preflight':
        preflight()
    elif socket.gethostname() == 'gmk-prod-1' and os.geteuid() == 0:
        {'network': network, 'monitor': monitor}[command]()
    else:
        raise SystemExit('Wrong host or identity')
