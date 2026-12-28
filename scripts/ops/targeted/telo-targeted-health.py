#!/usr/bin/env python3
"""Root-owned health gate. Only aggregate counts/times survive a sample."""
import calendar
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import pwd
import socket
import stat
import subprocess
import sys
import time

UNIT = 'telo-ci-targeted.service'
SLICE = Path('/sys/fs/cgroup/system.slice/system-valci.slice')
PRIVATE = Path('/var/lib/telo-targeted-health')
READY = Path('/run/telo-targeted-health/ready')
ADMISSION = Path('/run/shared-ci-queue/admission.lock')
MAX_RETURNS = 3
WINDOW = 30 * 60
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
    stamp = READY.stat().st_mtime
    if READY.with_name('paused').exists() or not 0 <= time.time() - stamp < 45:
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


def trouble(data, now):
    """Only queue pressure and temporary loss of API availability are recoverable."""
    check = data['last_check']
    ts = check['ts']
    if type(ts) is not int or not 0 <= now - ts < 45:
        return 'stale-guard'
    if check['db'] is not True:
        return 'database'
    if (type(check['api']) is not bool or not isinstance(data['active'], dict)
            or any(type(check[k]) is not int or check[k] < 0 for k in ('queue', 'busy', 'closing'))):
        return 'invalid-guard'
    if (type(data['log_failures']) is not int or data['log_failures'] != 0
            or data['error_window']['active'] is not False or data['active']):
        return 'api-incident'
    if not check['api'] or check['closing']:
        return 'api'
    return 'queue' if check['queue'] else None


def decide(state, data, now):
    """Advance once per independent probe. Never remove an operator or incident latch."""
    issue = trouble(data, now)
    if issue not in (None, 'queue', 'api'):
        return issue
    stamp = data['last_check']['ts']
    gate = state.setdefault('gate', dict(stamp=0, need=0, good=0, returns=[]))
    last, required, good, returns = (gate[k] for k in ('stamp', 'need', 'good', 'returns'))
    if (type(last) is not int or not 0 <= last <= stamp or type(required) is not int
            or required not in (0, 2, 4) or type(good) is not int or not 0 <= good < max(1, required)
            or not isinstance(returns, list) or len(returns) > MAX_RETURNS or
            any(type(t) is not int or not 0 < t <= last for t in returns)):
        return 'invalid-recovery-state'
    if stamp == last:
        if issue != gate.get('signal'):
            return 'inconsistent-guard'
        return 'pause' if required else None
    gate.update(stamp=stamp, signal=issue)
    gate['returns'] = [t for t in returns if stamp - t < WINDOW]
    if issue:
        gate.update(need=4 if required or issue == 'api' else 2, good=0)
        return 'pause'
    if not required:
        return None
    # Ignore duplicate reads. Restart the healthy streak after a gap.
    gate['good'] = good + 1 if 10 <= stamp - last <= 25 else 1
    if gate['good'] < required:
        return 'pause'
    gate.update(need=0, good=0)
    if len(gate['returns']) >= MAX_RETURNS:
        return 'recovery-limit'
    gate['returns'].append(stamp)
    return 'resume'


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
            except (FileNotFoundError, ProcessLookupError):
                continue
    return False


def has_payload():
    # A worker may be inside the start hook waiting without a slot. Only
    # the queue keeper holds a slot throughout execution and post steps.
    for file in (SLICE / UNIT).rglob('cgroup.procs'):
        for pid in file.read_text().split():
            try:
                base = Path('/proc') / pid
                if (base / 'comm').read_text().startswith('python'):
                    with (base / 'cmdline').open('rb') as stream:
                        args = stream.read(512).split(b'\x00')
                    if args[1:3] == [b'/usr/local/libexec/shared-ci-queue.py', b'keep']:
                        return True
            except (FileNotFoundError, ProcessLookupError):
                continue
    return False


def memory_incident(state, events, group, boot):
    # A cgroup can disappear along with both counters. A new boot is
    # expected, but a reset during the same boot needs investigation.
    counts = [int(events[k]) for k in ('oom', 'oom_kill')]
    old = state.get('memory')
    if old is None:
        previous = [state.get('oom', 0), 0]
    elif old['boot'] != boot:
        previous = [0, 0]
    elif old['group'] != group:
        return 'memory-cgroup'
    else:
        previous = old['counts']
    if counts != previous or min(counts) < 0:
        return 'oom'
    state['memory'] = dict(counts=counts, group=group, boot=boot)
    return None


def safety(state):
    if network_hash() != (PRIVATE / 'network').read_text():
        return 'isolation'
    if not Path('/run/telo-targeted-mysql/mysql.sock').is_socket():
        return 'test-db'
    if not (SLICE / 'telo-targeted-mysql.service').is_dir():
        return 'test-db-slice'
    events = dict(line.split() for line in (SLICE / 'memory.events').read_text().splitlines())
    issue = memory_incident(state, events, SLICE.stat().st_ino,
                            Path('/proc/sys/kernel/random/boot_id').read_text().strip())
    if issue:
        return issue
    data = dict(line.split(':', 1) for line in Path('/proc/meminfo').read_text().splitlines())
    if int(data['MemAvailable'].split()[0]) < 512 * 1024:
        return 'memory'
    return None


def windows(now, state):
    running = has_payload()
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


def measure(now, state):
    # Evaluate isolation, OOM, HTTP errors and latency even during a pause.
    issue = safety(state)
    pressure = windows(now, state)
    if issue or pressure:
        return issue or pressure
    data = json.loads(GUARD.read_text())
    # A new sample can arrive during a log scan or isolation check.
    decision = decide(state, data, time.time())
    if decision == 'resume':
        # Revalidate the socket-only DB, identity, grants and network before
        # granting admission. Do not mix samples if the source changed.
        run(['/usr/bin/python3', '-ISB', '/usr/local/libexec/telo-targeted-db.py', '--check'])
        issue = safety(state)
        if issue:
            return issue
        fresh = json.loads(GUARD.read_text())
        if trouble(fresh, time.time()) or fresh['last_check']['ts'] < data['last_check']['ts']:
            state['gate']['returns'].pop()
            state['gate'].update(need=4, good=0)
            return decide(state, fresh, time.time())
    return decision


def publish(decision, state):
    # Serialize only the marker transition with admission. No network, DB
    # probes, process scans or service-manager calls under this shared lock.
    blocked = PRIVATE / 'blocked'
    paused = READY.with_name('paused')
    fd = os.open(ADMISSION, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError('Unsafe admission lock')
        deadline = time.monotonic() + 11
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError('admission lock')
                time.sleep(.05)
        if not blocked.exists() and decision in (None, 'resume', 'pause'):
            stamp = state['gate']['stamp']
            if 0 <= time.time() - stamp < 45:
                if decision == 'pause':
                    READY.unlink(missing_ok=True)
                    if not paused.exists():
                        print('Admission paused:', state['gate']['signal'], flush=True)
                    marker = paused
                else:
                    paused.unlink(missing_ok=True)
                    marker = READY
                marker.touch()
                os.utime(marker, (stamp, stamp))
                if decision == 'resume':
                    print('Admission resumed after verified recovery', flush=True)
                return True
            decision = 'stale-guard'
        READY.unlink(missing_ok=True)
        paused.unlink(missing_ok=True)
        if not blocked.exists():
            with blocked.open('x') as out:
                out.write(decision + '\n')
            print('Admission disabled:', decision, flush=True)
        return False
    finally:
        os.close(fd)


def boot_pending():
    return (not READY.exists() and float(Path('/proc/uptime').read_text().split()[0]) < 120
            and (not GUARD.exists() or not Path('/run/telo-targeted-mysql/mysql.sock').is_socket()
                 or time.time() - GUARD.stat().st_mtime > 45))


def monitor():
    blocked, record = PRIVATE / 'blocked', PRIVATE / 'samples.json'
    state = {}
    try:
        state = json.loads(record.read_text()) if record.exists() else {}
        if READY.with_name('paused').exists() and not state.get('gate', {}).get('need'):
            raise ValueError('Missing pause state')
        if blocked.exists():
            # A hard stop is never cleared by the timer. Continue aggregate
            # observations while keeping the original incident evidence.
            windows(time.time(), state)
            decision = 'latched'
        else:
            if boot_pending():
                return
            decision = measure(time.time(), state)
    except Exception as exc:
        decision = 'monitor-' + type(exc).__name__
        state = None
    try:
        # Persist an incident before advancing its window cursor. For a
        # normal transition, persist the gate before reopening admission.
        hard = decision not in (None, 'pause', 'resume')
        if hard:
            publish(decision, state)
        if state is not None:
            staging = PRIVATE / 'sample.tmp'
            staging.write_text(json.dumps(state))
            staging.replace(record)
        if not hard and publish(decision, state):
            return
    except Exception:
        READY.unlink(missing_ok=True)
        READY.with_name('paused').unlink(missing_ok=True)
        if not blocked.exists():
            with blocked.open('x') as out:
                out.write('monitor-publish\n')
        raise
    if not has_worker() and (SLICE / UNIT).exists():
        run(['systemctl', 'stop', '--no-block', UNIT])


if __name__ == '__main__':
    command = sys.argv[1]
    if command == 'preflight':
        preflight()
    elif socket.gethostname() == 'gmk-prod-1' and os.geteuid() == 0:
        if command == 'block':
            publish('operator', {})
        else:
            {'network': network, 'monitor': monitor}[command]()
    else:
        raise SystemExit('Wrong host or identity')
