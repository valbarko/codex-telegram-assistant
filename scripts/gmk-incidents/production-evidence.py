"""Read-only, bounded evidence for the GMK incident worker on the owner's Mac."""

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import os
import re
import stat
import subprocess
from zoneinfo import ZoneInfo

UTC = timezone.utc
MSK = ZoneInfo("Europe/Moscow")
BRIDGE = "/srv/gmk/current/scripts/gmk-incident-analysis.php"
SERVICES = ("mysql.service", "php8.5-fpm.service", "apt-daily-upgrade.service")
MAX_INCIDENTS = 4


def command(args, timeout=5):
    try:
        return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None


def recent_lines(path, limit):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            size = os.fstat(source.fileno())
            if not stat.S_ISREG(size.st_mode):
                return
            if size.st_size > limit:
                source.seek(size.st_size - limit)
                source.readline()
            for line in source.read(limit).splitlines():
                yield line.decode("utf-8", errors="replace")
    except OSError:
        return


def iso(stamp):
    return stamp.astimezone(MSK).isoformat(timespec="seconds")


def service_events(occurred):
    since = occurred - timedelta(seconds=120)
    until = occurred + timedelta(seconds=120)
    args = ["/usr/bin/journalctl", "--no-pager", "-q", "-o", "json",
            "--since", "@" + str(int(since.timestamp())), "--until", "@" + str(int(until.timestamp()))]
    for unit in SERVICES:
        args += ["-u", unit]
    result = command(args)
    if result is None or result.returncode:
        return []
    events = []
    for line in result.stdout.splitlines():
        try:
            row = json.loads(line)
            if row.get("_COMM") != "systemd" or row.get("_UID") != "0":
                continue
            unit = row.get("UNIT")
            verb = row.get("MESSAGE", "").split(" ", 1)[0].lower()
            if unit not in SERVICES or verb not in {"starting", "started", "stopping", "stopped", "failed", "finished"}:
                continue
            stamp = datetime.fromtimestamp(int(row["__REALTIME_TIMESTAMP"]) / 1e6, UTC)
            events.append({"at": iso(stamp), "unit": unit, "state": verb})
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return events[-24:]


def apt_evidence(occurred):
    packages = set()
    for line in recent_lines("/var/log/dpkg.log", 196608):
        parts = line.split()
        if len(parts) < 6 or parts[2:4] != ["status", "installed"]:
            continue
        name = parts[4].split(":", 1)[0]
        if name not in {"openssl", "libssl3t64", "mysql-server", "mysql-server-8.0", "mysql-server-core-8.0"}:
            continue
        try:
            stamp = datetime.fromisoformat("T".join(parts[:2])).replace(tzinfo=MSK)
        except ValueError:
            continue
        if abs((stamp - occurred).total_seconds()) <= 120:
            packages.add((iso(stamp), name))

    mysql_restart_requested = False
    started = None
    for line in recent_lines("/var/log/unattended-upgrades/unattended-upgrades-dpkg.log", 196608):
        if line.startswith("Log started: "):
            try:
                started = datetime.fromisoformat(" ".join(line[13:].split())).replace(tzinfo=MSK)
            except ValueError:
                started = None
        elif (started and abs((started - occurred).total_seconds()) <= 120
              and line.strip().startswith("systemctl restart ") and "mysql.service" in line.split()):
            mysql_restart_requested = True

    return {"packages": [{"at": when, "package": name} for when, name in sorted(packages)],
            "unattended_upgrade_requested_mysql_restart": mysql_restart_requested}


def edge_requests(routes):
    for line in recent_lines("/var/log/caddy/gmk-access.log", 24 * 1024 * 1024):
        if not any(route in line for route in routes):
            continue
        prefix, brace, suffix = line.partition("{")
        if not brace:
            continue
        try:
            row = json.loads(brace + suffix)
            path = row["request"]["uri"].split("?", 1)[0]
            status = row["status"]
            if path not in routes or type(status) is not int:
                continue
            if "ts" in row:
                stamp = datetime.fromtimestamp(row["ts"], UTC)
            else:
                date, time = prefix.split()[:2]
                stamp = datetime.strptime(date + " " + time.split(".", 1)[0],
                                           "%Y/%m/%d %H:%M:%S").replace(tzinfo=UTC)
            yield stamp, path, status
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
            continue


def route_evidence(occurred, routes, requests):
    counts = Counter()
    recovery = {}
    for stamp, route, status in requests:
        if route not in routes:
            continue
        delta = (stamp - occurred).total_seconds()
        if -40 <= delta <= 40 and 500 <= status < 600:
            counts[(route, status)] += 1
        if 0 < delta <= 600 and 200 <= status < 300:
            recovery[route] = min(stamp, recovery.get(route, stamp))
    return [{"route": route,
             "errors_near_event": [{"status": status, "count": count}
                                   for (affected_route, status), count in sorted(counts.items())
                                   if affected_route == route],
             "first_2xx_within_ten_minutes": iso(recovery[route]) if route in recovery else None}
            for route in routes]


def observed_health():
    db = command(["/usr/sbin/runuser", "-u", "gmk-app", "--", "/usr/bin/php",
                  "-d", "display_errors=0", "-d", "log_errors=0", "-r",
                  "require '/srv/gmk/current/config/db.php'; exit((int) db()->query('SELECT 1')->fetchColumn() === 1 ? 0 : 1);"])
    http = command(["/usr/bin/curl", "--silent", "--max-time", "4", "--resolve",
                    "gdeklienty.ru:443:127.0.0.1", "--output", "/dev/null",
                    "--write-out", "%{http_code}", "https://gdeklienty.ru/healthz"])
    status = int(http.stdout) if http and http.returncode == 0 and http.stdout.isdigit() else None
    return {"checked_at": iso(datetime.now(UTC)), "gmk_php_db_select": db is not None and db.returncode == 0,
            "edge_health_status": status}


def gather(incidents):
    targets = []
    routes = set()
    for incident in incidents[:MAX_INCIDENTS]:
        try:
            occurred = datetime.fromisoformat(incident["occurred_at"])
            if not occurred.tzinfo:
                continue
            candidate_routes = [route for route in incident["routes"][:8]
                                if re.fullmatch(r"/[A-Za-z0-9._/-]{0,179}", route)]
        except (KeyError, TypeError, ValueError):
            continue
        routes.update(candidate_routes)
        targets.append((incident, occurred, candidate_routes))
    if not targets:
        return []
    requests = list(edge_requests(routes)) if routes else []
    health = observed_health()
    return [{"event": incident, "evidence": {"services": service_events(occurred), "apt": apt_evidence(occurred),
            "http": route_evidence(occurred, candidate_routes, requests), "current": health}}
            for incident, occurred, candidate_routes in targets]


def main():
    result = command(["/usr/sbin/runuser", "-u", "gmk-app", "--", "/usr/bin/php", BRIDGE, "pending"], timeout=8)
    if result is None or result.returncode:
        raise SystemExit("GMK incident feed unavailable")
    try:
        incidents = json.loads(result.stdout)["incidents"]
        if not isinstance(incidents, list):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise SystemExit("GMK incident feed invalid") from None
    print(json.dumps({"incidents": gather(incidents)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
