"""Read-only, bounded evidence for the GMK incident worker on the owner's Mac."""

from collections import Counter
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection, HTTPException
import json
import os
import re
import stat
import subprocess
import sys
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

UTC = timezone.utc
MSK = ZoneInfo("Europe/Moscow")
BRIDGE = "/srv/gmk/current/scripts/gmk-incident-analysis.php"
SERVICES = ("mysql.service", "php8.5-fpm.service", "apt-daily-upgrade.service")
MAX_INCIDENTS = 4
TVK_HOSTS = {"trenervkarmane.ru", "www.trenervkarmane.ru"}
TVK_JOURNAL_UNITS = {
    "inyourbody-monitor.service": "monitor",
    "actions.runner.valbarko-vbclub-training.gmk-val-ci-tvk.service": "tvk_ci",
    "actions.runner.valbarko-gde-moi-klienty.gmk-val-ci-gmk.service": "gmk_ci",
    "gmk-db-backup.service": "gmk_db_backup",
    "caddy.service": "caddy",
}
TVK_NETDATA = (
    ("system.load", "load1", "load_1m"),
    ("system.cpu_some_pressure_stall_time", "time", "cpu_stall_ms_per_s"),
    ("system.io_some_pressure_stall_time", "time", "io_stall_ms_per_s"),
    ("system.memory_some_pressure_stall_time", "time", "memory_stall_ms_per_s"),
)
MONITOR_LOAD = re.compile(r"load_1m=(\d{1,6}(?:\.\d{1,6})?) load_5m=\S+ load_15m=\S+ cpus=(\d{1,5}) consecutive_high=(\d{1,6})")
MONITOR_HEALTH = re.compile(r"health=(\d{3}) curl_exit=(\d{1,3}) latency_s=(\d{1,3}(?:\.\d{1,6})?) consecutive_failures=\d+")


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


def tvk_netdata(start, end):
    metrics = {}
    for chart, dimension, key in TVK_NETDATA:
        query = urlencode({"chart": chart, "after": start, "before": end, "points": 20, "group": "average"})
        connection = HTTPConnection("127.0.0.1", 19999, timeout=1.5)
        try:
            connection.request("GET", "/api/v1/data?" + query)
            reply = connection.getresponse()
            if reply.status != 200:
                continue
            data = json.loads(reply.read(64 * 1024))
            column = data["labels"].index(dimension, 1)
            samples = sorted((row[0], row[column]) for row in data["data"][:30]
                             if type(row[0]) is int and start <= row[0] <= end
                             and type(row[column]) in (int, float) and 0 <= row[column] <= 1_000_000)
        except (OSError, HTTPException, ValueError, KeyError, TypeError, IndexError, AttributeError):
            samples = []
        finally:
            connection.close()
        if samples:
            peak_at, peak = max(samples, key=lambda row: row[1])
            last_at, last = samples[-1]
            metrics[key] = {"samples": len(samples), "peak": round(peak, 2), "peak_at": clock(peak_at),
                            "last": round(last, 2), "last_at": clock(last_at)}
    return metrics


def clock(epoch):
    return iso(datetime.fromtimestamp(epoch, UTC))


def tvk_journal(occurred, start, end):
    args = ["/usr/bin/journalctl", "--no-pager", "-q", "-o", "json", "--lines=450",
            "--output-fields=__REALTIME_TIMESTAMP,_SYSTEMD_UNIT,UNIT,_COMM,MESSAGE",
            "--since", "@" + str(occurred - 12 * 60), "--until", "@" + str(end)]
    for unit in TVK_JOURNAL_UNITS:
        args += ["-u", unit]
    result = command(args, timeout=3)
    if result is None or result.returncode:
        return {"available": False}

    load = []
    health = []
    activity = []
    incomplete = 0
    lines = result.stdout.splitlines()
    for line in lines:
        try:
            row = json.loads(line)
            stamp = int(row["__REALTIME_TIMESTAMP"]) / 1e6
            service = TVK_JOURNAL_UNITS.get(row.get("UNIT")) or TVK_JOURNAL_UNITS.get(row.get("_SYSTEMD_UNIT"))
            msg = row["MESSAGE"]
            if not isinstance(msg, str):
                continue
            if service == "monitor" and start <= stamp <= end:
                if match := MONITOR_LOAD.fullmatch(msg):
                    load.append({"at": clock(stamp), "load_1m": float(match[1]), "cpu_count": int(match[2]),
                                 "consecutive_high": int(match[3])})
                if match := MONITOR_HEALTH.fullmatch(msg):
                    health.append({"at": clock(stamp), "http_status": int(match[1]), "curl_exit": int(match[2]),
                                   "latency_ms": round(float(match[3]) * 1000)})
            elif service in {"tvk_ci", "gmk_ci"}:
                if re.match(r"^\S+ \S+Z: Running job: ", msg):
                    activity.append({"at": clock(stamp), "service": service, "state": "started"})
                elif re.fullmatch(r"\S+ \S+Z: Job .{1,240} completed with result: (Succeeded|Failed|Canceled|Skipped)", msg):
                    activity.append({"at": clock(stamp), "service": service, "state": "finished"})
            elif service == "gmk_db_backup" and row.get("_COMM") == "systemd" and msg.startswith(("Starting ", "Finished ")):
                activity.append({"at": clock(stamp), "service": service,
                                 "state": "started" if msg.startswith("Starting ") else "finished"})
            elif service == "caddy" and start <= stamp <= end and msg.startswith("{"):
                record = json.loads(msg)
                incomplete += (record.get("msg") == "aborting with incomplete response"
                               and record.get("request", {}).get("host") in TVK_HOSTS)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            continue
    return {"available": True, "line_limit_reached": len(lines) >= 450,
            "load_samples": load[-12:], "health_samples": health[-12:],
            "workload_activity": activity[-20:], "tvk_incomplete_responses": incomplete}


def tvk_http(start, end, lines):
    first = None
    last = None
    counts = Counter()
    api_max_ms = None
    slow_api_finished = []
    for line in lines:
        try:
            row = json.loads(line)
            stamp = row["ts"]
            request = row["request"]
            if type(stamp) not in (int, float) or not 1e9 <= stamp < 1e10 or request.get("host") not in TVK_HOSTS:
                continue
            first = stamp if first is None else min(stamp, first)
            last = stamp if last is None else max(stamp, last)
            status = row["status"]
            duration = row["duration"]
            if not start <= stamp <= end or type(status) is not int or type(duration) not in (int, float) or not 0 <= duration <= 86_400:
                continue
            counts["requests"] += 1
            counts["http_5xx"] += 500 <= status < 600
            if request["uri"].startswith("/api/"):
                counts["api_requests"] += 1
                counts["api_5xx"] += 500 <= status < 600
                counts["api_over_1s"] += duration > 1
                counts["api_over_10s"] += duration > 10
                counts["api_over_60s"] += duration > 60
                if duration > 10:
                    slow_api_finished.append(stamp)
                api_max_ms = max(api_max_ms or 0, round(duration * 1000))
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            continue
    keys = ("requests", "http_5xx", "api_requests", "api_5xx", "api_over_1s", "api_over_10s", "api_over_60s")
    return {"first_retained_at": clock(first) if first is not None else None,
            "last_retained_at": clock(last) if last is not None else None,
            "first_slow_api_finished_at": clock(min(slow_api_finished)) if slow_api_finished else None,
            "last_slow_api_finished_at": clock(max(slow_api_finished)) if slow_api_finished else None,
            "api_max_ms": api_max_ms, **{key: counts[key] for key in keys}}


def tvk_load_evidence(occurred, now):
    start = occurred - 5 * 60
    end = max(occurred, min(now, occurred + 5 * 60))
    return {"from": clock(start), "through": clock(end), "seconds_after_event": end - occurred,
            "netdata": tvk_netdata(start, end), "journal": tvk_journal(occurred, start, end),
            "http": tvk_http(start, end, recent_lines("/srv/inyourbody/logs/caddy-access.json", 8 * 1024 * 1024))}


def main():
    if sys.argv[1:]:
        if len(sys.argv) != 3 or sys.argv[1] != "--tvk-load" or not re.fullmatch(r"[0-9]{10}", sys.argv[2]):
            raise SystemExit("Invalid evidence request")
        print(json.dumps(tvk_load_evidence(int(sys.argv[2]), int(datetime.now(UTC).timestamp())), allow_nan=False))
        return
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
