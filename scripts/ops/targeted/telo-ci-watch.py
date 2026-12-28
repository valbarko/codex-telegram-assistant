#!/usr/bin/env python3
"""Independent, owner-only observation of Telo CI listeners."""

import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

UNITS = ("telo-ci.service", "telo-ci-targeted.service", "telo-ci-light.service")
TARGETED = UNITS[1]
LABELS = dict(zip(UNITS, ("Основной CI", "Второй CI", "Планировщик CI")))
READY = Path("/run/telo-targeted-health/ready")
PAUSED = Path("/run/telo-targeted-health/paused")
BLOCKED = Path("/var/lib/telo-targeted-health/blocked")
STATE = Path("/var/lib/telo-ci-watch")
CGROUP = Path("/sys/fs/cgroup")
PROC = Path("/proc")
GUARD = "/opt/telo-api-guard/current"
DELAY = 300
MAX_GAP = 90
MAX_ATTEMPTS = 8
MAX_EVENTS = 64


def unit_properties():
    command = ["/usr/bin/systemctl", "show", "--no-pager",
               "--property=Id,ActiveState,SubState,MainPID,ControlGroup"]
    def query(units):
        return subprocess.run([*command, *units], capture_output=True, text=True, timeout=5,
                              check=True).stdout
    try:
        output = query(UNITS)
    except (OSError, subprocess.SubprocessError):
        # A missing unit must not hide the state of the other listeners.
        output = ""
        for unit in UNITS:
            try:
                output += query((unit,)).strip() + "\n\n"
            except (OSError, subprocess.SubprocessError):
                continue
    result = {}
    for block in output.strip().split("\n\n"):
        row = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if row.get("Id") in UNITS:
            result[row["Id"]] = row
    return result


def listener_present(unit, row):
    if not row or not all(k in row for k in ("ActiveState", "SubState", "MainPID", "ControlGroup")):
        raise ValueError("incomplete unit state")
    if row["ActiveState"] != "active" or row["SubState"] != "running" or int(row["MainPID"]) <= 0:
        return False
    group = row["ControlGroup"]
    if not group.startswith("/system.slice/") or ".." in Path(group).parts or Path(group).name != unit:
        raise ValueError("unexpected control group")
    root = CGROUP / group.lstrip("/")
    def fail(error):
        raise error
    for directory, _, _ in os.walk(root, onerror=fail, followlinks=False):
        for pid in (Path(directory) / "cgroup.procs").read_text().split():
            if not pid.isdigit():
                raise ValueError("invalid process")
            try:
                proc = PROC / pid
                if (proc / "comm").read_text().strip() != "Runner.Listener":
                    continue
                executable = (proc / "cmdline").read_bytes().split(b"\0", 1)[0]
                if executable.rsplit(b"/", 1)[-1] == b"Runner.Listener":
                    return True
            except FileNotFoundError:
                continue  # The process exited during the scan.
    return False


def marker(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError("invalid marker")
    return info


def admission(now=None):
    paused, blocked, ready = marker(PAUSED), marker(BLOCKED), marker(READY)
    if now is None:
        now = time.time()
    if paused is not None or blocked is not None:
        return "Приём новых задач приостановлен"
    if ready is None or not 0 <= now - ready.st_mtime < 45:
        return "Нет свежего подтверждения приёма задач"
    return None


def observe():
    try:
        rows = unit_properties()
    except (OSError, ValueError, subprocess.SubprocessError):
        rows = {}
    result = {}
    for unit in UNITS:
        try:
            if not listener_present(unit, rows.get(unit)):
                result[unit] = "Слушатель остановлен"
            else:
                result[unit] = admission() if unit == TARGETED else None
        except (OSError, ValueError):
            result[unit] = "Не удалось проверить состояние"
    return result


def write_state(state):
    temporary = STATE / "state.tmp"
    with temporary.open("w") as stream:
        json.dump(state, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(STATE / "state.json")
    fd = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def transition(state, observations, now):
    previous = state.get("last")
    continuous = previous is not None and 0 < now - previous <= MAX_GAP
    units = state.setdefault("units", {})
    events = state.setdefault("events", [])
    for unit in UNITS:
        row = units.setdefault(unit, {})
        detail = observations[unit]
        if detail is None:
            if row.get("alerted"):
                detail = ("Слушатель и приём задач проверены." if unit == TARGETED
                          else "Слушатель снова работает.")
                if not enqueue(events, unit, "Восстановлен", detail, now):
                    continue
            row.clear()
        else:
            if not continuous or "since" not in row:
                row["since"] = now
            if not row.get("alerted") and now - row["since"] >= DELAY:
                title = "Нет подтверждения работы" if detail == "Не удалось проверить состояние" else "Недоступен"
                row["alerted"] = enqueue(events, unit, title, detail + ".", now)
    state["last"] = now


def enqueue(events, unit, title, detail, now):
    stamp = time.strftime("%d.%m %H:%M UTC", time.gmtime(now))
    text = f"Тело в порядке · {LABELS[unit]} · {title}\n{detail} {stamp}"
    # Each transition has its own outbox so a recovery cannot replace a warning.
    if len(events) >= MAX_EVENTS:
        print("ci_watch_outbox_full", file=sys.stderr)
        return False
    events.append({"outbox": {"ci/telegram": {"text": text, "next": now, "attempts": 0}}})
    return True


def deliver(state, now, save, notify):
    events = state.setdefault("events", [])
    while events and not events[0]["outbox"]:
        events.pop(0)
        save()
    if not events:
        return
    event = events[0]
    row = event["outbox"]["ci/telegram"]
    def abandon():
        state["failed_deliveries"] = min(1000000, state.get("failed_deliveries", 0) + 1)
        events.pop(0)
        save()
        print("ci_watch_delivery_exhausted", file=sys.stderr)

    if row["attempts"] >= MAX_ATTEMPTS:
        abandon()
        return
    if row["next"] > now:
        return
    if notify is None:
        row["attempts"] += 1
        row["next"] = now + min(300, 15 * 2 ** min(5, row["attempts"]))
        save()
    else:
        notify.flush(event, now, False, save)
    if row["attempts"] >= MAX_ATTEMPTS and event["outbox"]:
        abandon()
    elif not event["outbox"]:
        events.pop(0)
        save()


def main():
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = STATE / "state.json"
        state = json.loads(path.read_text()) if path.exists() else {}
        readings = observe()
        now = int(time.time())
        transition(state, readings, now)
        write_state(state)
        # The installed guard provides the owner-only Telegram transport.
        # Do not import or invoke the guard's monitor or its state.
        sys.path.insert(0, GUARD)
        try:
            import notify
        except ImportError:
            notify = None
        deliver(state, now, lambda: write_state(state), notify)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("ci_watch_failed", type(error).__name__, file=sys.stderr)
        sys.exit(1)
