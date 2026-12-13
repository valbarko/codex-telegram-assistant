"""Install the GMK diagnosis worker beside the current Telegram assistant."""

import argparse
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import tempfile

LABEL = "com.local.codex-telegram-assistant.gmk-incidents"
SOURCE = Path(__file__).resolve().parent
FILES = ("worker.mjs", "production-evidence.py")


def load(args, *, check=True):
    return subprocess.run(["/bin/launchctl", *args], check=check,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        staged = Path(output.name)
        try:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def install(release, node, codex):
    home = Path.home()
    runtime = home / "Library/Application Support/CodexTelegramAssistant/gmk-incidents" / release
    logs = home / "Library/Logs/CodexTelegramAssistant"
    plist = home / "Library/LaunchAgents" / f"{LABEL}.plist"
    domain = f"gui/{os.getuid()}"
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    logs.mkdir(parents=True, exist_ok=True, mode=0o700)
    plist.parent.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        content = (SOURCE / name).read_bytes()
        destination = runtime / name
        if destination.exists() and destination.read_bytes() != content:
            raise SystemExit("Release directory already contains a different artifact")
        atomic_write(destination, content)

    worker = str(runtime / "worker.mjs")
    subprocess.run([node, worker, "--check"], check=True, timeout=60)
    old = plist.read_bytes() if plist.exists() else None
    data = plistlib.dumps({
        "Label": LABEL, "ProgramArguments": [node, worker],
        "EnvironmentVariables": {"GMK_INCIDENT_CODEX": codex,
                                 "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
        "WorkingDirectory": str(runtime), "RunAtLoad": True, "StartInterval": 60,
        "ProcessType": "Background", "ThrottleInterval": 30,
        "StandardOutPath": str(logs / "gmk-incidents.log"),
        "StandardErrorPath": str(logs / "gmk-incidents.error.log"),
    })
    service = f"{domain}/{LABEL}"
    was_active = load(["print", service], check=False).returncode == 0
    if was_active:
        load(["bootout", service])
    try:
        atomic_write(plist, data)
        load(["bootstrap", domain, str(plist)])
        load(["print", service])
    except (OSError, subprocess.SubprocessError):
        load(["bootout", service], check=False)
        if old is not None:
            atomic_write(plist, old)
            if was_active:
                load(["bootstrap", domain, str(plist)])
        else:
            plist.unlink(missing_ok=True)
        raise
    print(f"Installed {LABEL} at release {release}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True, help="Verified assistant Git commit SHA")
    parser.add_argument("--node", default=shutil.which("node"))
    parser.add_argument("--codex", default=shutil.which("codex"))
    args = parser.parse_args()
    if not re.fullmatch(r"[a-f0-9]{40}", args.release):
        parser.error("--release must be the full commit SHA")
    for path in (args.node, args.codex):
        if not path or not os.path.isabs(path) or not os.access(path, os.X_OK):
            parser.error("Provide working absolute executable paths for Node and Codex")
    install(args.release, args.node, args.codex)


if __name__ == "__main__":
    main()
