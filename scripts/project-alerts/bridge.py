#!/usr/bin/env python3
"""Root-owned SSH entry point. Every mailbox is accessed as its owning service."""

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

CODE = re.compile(r"[a-z][a-z0-9_-]{0,62}\Z")
USER = re.compile(r"[a-z_][a-z0-9_-]{0,62}\Z")
ROOT = "/var/lib/codex-project-alerts"
CATALOG = Path("/etc/codex-project-alerts/sources.json")
QUEUE = "/opt/codex-project-alerts/queue.py"
LIMIT = 16384


def sources():
    metadata = CATALOG.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_mode & 0o022:
        raise PermissionError
    with CATALOG.open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError
    entries = json.loads(raw)
    if (not isinstance(entries, dict) or len(entries) > 16 or any(
            not CODE.fullmatch(source) or not isinstance(user, str) or not USER.fullmatch(user)
            for source, user in entries.items())):
        raise ValueError
    return entries


def mailbox(source, user, action, payload=None):
    child = subprocess.run(
        ["/usr/sbin/runuser", "-u", user, "--", "/usr/bin/env", f"CODEX_ALERT_QUEUE={ROOT}/{source}",
         "/usr/bin/python3", "-I", QUEUE, action],
        input=json.dumps(payload).encode() if payload is not None else b"",
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=3,
    )
    if len(child.stdout) > 256 * 1024:
        raise ValueError
    return json.loads(child.stdout)


def pending(catalog):
    # Take one entry from each mailbox before taking another from the same
    # source. A noisy service should never hide the other projects.
    pages = []
    failed = []
    for source, user in catalog.items():
        try:
            events = mailbox(source, user, "pending")["incidents"]
            if not isinstance(events, list):
                raise ValueError
            pages.append([(source, event) for event in events[:8]])
        except (ValueError, KeyError, subprocess.SubprocessError, OSError):
            failed.append(source)
    if pages:
        offset = int(time.time() // 60) % len(pages)
        pages = pages[offset:] + pages[:offset]
    incidents = []
    for index in range(8):
        for page in pages:
            if len(page) > index:
                source, event = page[index]
                incidents.append({"mailbox": source, "event": event})
    return {"incidents": incidents, "unavailable_sources": failed}


def main():
    if os.geteuid() != 0 or len(sys.argv) != 2 or sys.argv[1] not in ("pending", "submit", "defer"):
        return 2
    try:
        catalog = sources()
        action = sys.argv[1]
        if action == "pending":
            result = pending(catalog)
        else:
            body = sys.stdin.buffer.read(LIMIT + 1)
            if len(body) > LIMIT:
                raise ValueError
            data = json.loads(body)
            user = catalog[data["mailbox"]]
            request = {"id": data["id"]}
            if action == "submit":
                request["diagnosis"] = data["diagnosis"]
            result = mailbox(data["mailbox"], user, action, request)
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print("Project alert bridge unavailable or invalid input", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
