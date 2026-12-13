#!/usr/bin/env python3
"""Durable alert analysis mailbox. Run in the source service's account."""

from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

ID = re.compile(r"[a-f0-9]{64}\Z")
CODE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}\Z")
ROUTE = re.compile(r"/[A-Za-z0-9._/-]{0,179}\Z")
FACT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,95}\Z")
PRIVATE = re.compile(r"token|pass(word|wd)|secret|cookie|headers?|email|phone|body|raw_|message|chat_id|user_id|\bsk-", re.I)
FIELDS = ("summary", "cause", "impact", "recommendation")
INPUT_LIMIT = 16384
PAGE_LIMIT = 8


def code(value):
    return isinstance(value, str) and CODE.fullmatch(value) is not None


def identifier(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError
    return value


def input_json():
    data = sys.stdin.buffer.read(INPUT_LIMIT + 1)
    if len(data) > INPUT_LIMIT:
        raise ValueError
    return json.loads(data)


def event(value):
    if not isinstance(value, dict):
        raise ValueError
    result = {"id": identifier(value.get("id"))}
    for key in ("project", "source", "kind"):
        candidate = value.get(key)
        if not code(candidate):
            raise ValueError
        result[key] = candidate
    date = datetime.fromisoformat(value["occurred_at"].replace("Z", "+00:00"))
    if date.tzinfo is None:
        raise ValueError
    result["occurred_at"] = date.astimezone(timezone.utc).isoformat(timespec="seconds")
    signals = value.get("signals", [])
    routes = value.get("routes", [])
    facts = value.get("facts", {})
    count = value.get("count", 1)
    if (not isinstance(signals, list) or not isinstance(routes, list) or not isinstance(facts, dict)
            or type(count) is not int or not 1 <= count <= 2**31 - 1):
        raise ValueError
    result["signals"] = list(dict.fromkeys(item for item in signals if code(item) and not PRIVATE.search(item)))[:12]
    result["routes"] = [item for item in routes if isinstance(item, str) and ROUTE.fullmatch(item)][:8]
    result["count"] = count
    result["facts"] = {
        key: item for key, item in list(facts.items())[:24] if code(key) and not PRIVATE.search(key) and (
            type(item) is bool or type(item) is int and abs(item) <= 2**53 - 1
            or isinstance(item, str) and FACT.fullmatch(item) and not PRIVATE.search(item)
        )
    }
    return result


def diagnosis(value):
    if not isinstance(value, dict) or set(value) != {*FIELDS, "confidence"}:
        raise ValueError
    if value["confidence"] not in ("confirmed", "likely", "unknown"):
        raise ValueError
    for field in FIELDS:
        item = value[field]
        if (not isinstance(item, str) or not 1 <= len(item.strip()) <= 500
                or re.search(r"[\x00-\x1f\x7f]|https?://", item, re.I)):
            raise ValueError
    return {key: item.strip() for key, item in value.items()}


def connect():
    folder = Path(os.environ["CODEX_ALERT_QUEUE"])
    if not folder.is_absolute():
        raise ValueError
    folder.mkdir(mode=0o700, parents=False, exist_ok=True)
    if folder.is_symlink() or folder.stat().st_uid != os.geteuid() or folder.stat().st_mode & 0o077:
        raise PermissionError
    path = folder / "analysis.sqlite3"
    if path.is_symlink():
        raise PermissionError
    db = sqlite3.connect(path, timeout=5)
    db.execute("""CREATE TABLE IF NOT EXISTS alerts (
        id TEXT PRIMARY KEY, event TEXT NOT NULL, received INTEGER NOT NULL,
        available INTEGER NOT NULL, diagnosis TEXT, done INTEGER
    )""")
    return db


def handle(db, action, payload=None, now=None):
    now = int(time.time()) if now is None else now
    if action == "request":
        item = event(payload)
        with db:
            db.execute("INSERT OR IGNORE INTO alerts (id,event,received,available) VALUES (?,?,?,?)",
                       (item["id"], json.dumps(item), now, now))
            stored, result = db.execute("SELECT event,diagnosis FROM alerts WHERE id = ?", (item["id"],)).fetchone()
        stored = json.loads(stored)
        if any(stored[key] != item[key] for key in ("project", "source", "kind")):
            raise ValueError
        return {"status": "diagnosed", "diagnosis": json.loads(result)} if result else {"status": "pending"}
    if action == "pending":
        rows = db.execute("SELECT event FROM alerts WHERE diagnosis IS NULL AND available <= ? "
                          "ORDER BY received, rowid LIMIT ?", (now, PAGE_LIMIT))
        return {"incidents": [json.loads(row[0]) for row in rows]}

    incident_id = identifier(payload["id"])
    with db:
        if action == "submit":
            report = diagnosis(payload["diagnosis"])
            db.execute("UPDATE alerts SET diagnosis = COALESCE(diagnosis, ?) WHERE id = ?",
                       (json.dumps(report, ensure_ascii=False), incident_id))
            exists = db.execute("SELECT 1 FROM alerts WHERE id = ?", (incident_id,)).fetchone()
            return {"accepted": True} if exists else {"accepted": False, "reason": "not_pending"}
        if action == "defer":
            db.execute("UPDATE alerts SET available = ? WHERE id = ? AND diagnosis IS NULL", (now + 150, incident_id))
            return {"accepted": True}
        if action == "ack":
            db.execute("UPDATE alerts SET done = COALESCE(done, ?) WHERE id = ? AND diagnosis IS NOT NULL",
                       (now, incident_id))
            db.execute("DELETE FROM alerts WHERE done < ?", (now - 30 * 86400,))
            return {"accepted": True}
    raise ValueError


def main():
    os.umask(0o077)
    try:
        if len(sys.argv) != 2 or sys.argv[1] not in ("request", "pending", "submit", "defer", "ack"):
            raise ValueError
        action = sys.argv[1]
        with closing(connect()) as db:
            result = handle(db, action, None if action == "pending" else input_json())
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    except (ValueError, KeyError, TypeError, AttributeError, OSError, sqlite3.Error):
        print("Project alert mailbox unavailable or invalid input", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
