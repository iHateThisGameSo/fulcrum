"""Bind a deferred Desktop hook to a verified first-turn command without reading chats."""

import hashlib
import json
import os
from pathlib import Path
import sys
import time

from fulcrum.storage import write_private_text

MAX_AGE = 900
DESKTOP_EXE = Path("/usr/lib/chatgpt/resources/codex")


def desktop_instance(pid):
    """Match a system Desktop installation and distinguish PID reuse on Linux."""
    if not sys.platform.startswith("linux") or not isinstance(pid, int) or pid <= 1:
        return None
    proc = Path("/proc") / str(pid)
    try:
        def started():
            return int((proc / "stat").read_text().rsplit(")", 1)[1].split()[19])

        start = started()
        if proc.stat().st_uid != os.getuid() or not (proc / "exe").samefile(DESKTOP_EXE):
            return None
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        if not boot or start != started():
            return None
        return f"{boot}:{pid}:{start}"
    except (OSError, ValueError, IndexError):
        return None


def pending_start(bus, instance, sid, operation):
    """Keep only short-lived digests. A digest alone never authorizes registration."""
    name = hashlib.sha256(f"{instance}:{sid}".encode()).hexdigest()
    path = bus.root / "pending-desktop.json"
    with bus.layout.transaction(bus.root):
        now = int(time.time())
        try:
            entries = json.loads(path.read_text())
        except FileNotFoundError:
            entries = {}
        if not isinstance(entries, dict):
            raise ValueError("Invalid pending desktop state")
        live = {k: t for k, t in entries.items() if type(t) is int and 0 <= now - t < MAX_AGE}
        if operation == "add":
            if len(live) >= 256 and name not in live:
                raise ValueError("Pending desktop startup limit reached")
            live[name] = now
        elif operation == "check":
            return name in live
        elif operation == "remove":
            live.pop(name, None)
        else:
            raise ValueError("Invalid desktop operation")
        write_private_text(path, json.dumps(live))
        return True
