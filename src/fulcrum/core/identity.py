"""Runtime identity detection and canonical session addressing.

Detects the current coding agent runtime (`claude`, `codex`, `gemini`, `agy`, `grok`)
from the process tree (Linux `/proc` and macOS `ps`) and reads only the
matching runtime's session environment variable. Supports explicit `--as`
declarations for GUI/MCP clients with `verified=False`.
"""

from __future__ import annotations

import os
import platform
import re
import socket
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

RUNTIME_ALIASES: dict[str, str] = {
    "claude": "claude",
    "claude-code": "claude",
    "claude-desktop": "claude",
    "codex": "codex",
    "codex-cli": "codex",
    "chatgpt": "chatgpt",
    "chatgpt-gui": "chatgpt",
    "gemini": "gemini",
    "gemini-cli": "gemini",
    "agy": "agy",
    "agy-raw": "agy",
    "antigravity": "agy",
    "antigravity-cli": "agy",
    "grok": "grok",
    "grok-bot": "grok",
    "grokbot": "grok",
    "muse": "muse",
    "human": "human",
}

ENV_VARS_BY_RUNTIME: dict[str, tuple[str, ...]] = {
    "claude": ("CLAUDE_SESSION_ID",),
    "codex": ("CODEX_SESSION_ID", "CODEX_THREAD_ID"),
    "gemini": ("GEMINI_SESSION_ID",),
    "agy": ("AGY_CONVERSATION_ID", "AGY_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID"),
    "grok": ("GROK_SESSION_ID",),
}

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


@dataclass(frozen=True)
class RuntimeIdentity:
    host_id: str
    runtime: str
    session_id: str | None
    verified: bool
    shared_host: bool = False
    pid: int | None = None
    error: str = ""

    @property
    def address(self) -> str | None:
        if self.runtime and self.session_id:
            return f"{self.runtime}:{self.session_id}"
        return None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["address"] = self.address
        return data


def normalize_runtime(name: str) -> str:
    key = name.strip().lower()
    if key in RUNTIME_ALIASES:
        return RUNTIME_ALIASES[key]
    raise ValueError(f"Unsupported runtime name: {name!r}")


def validate_session_id(session_id: str) -> str:
    cleaned = session_id.strip()
    if not SESSION_ID_RE.match(cleaned):
        raise ValueError(
            f"Invalid session ID {session_id!r}: must start with alphanumeric and match [A-Za-z0-9._-] (max 128 chars)."
        )
    return cleaned


def parse_address(address: str) -> tuple[str, str]:
    """Parse `<runtime>:<session_id>` into canonical `(runtime, session_id)`."""
    if ":" not in address:
        raise ValueError(f"Invalid address {address!r}: expected '<runtime>:<session_id>'.")
    raw_rt, raw_sid = address.split(":", 1)
    return normalize_runtime(raw_rt), validate_session_id(raw_sid)


def _proc_info_linux(pid: int) -> tuple[int | None, str, str]:
    """Return `(ppid, comm, cmdline)` for a Linux PID."""
    ppid: int | None = None
    comm = ""
    cmdline = ""
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        rparen = stat_text.rfind(")")
        if rparen != -1:
            comm = stat_text[stat_text.find("(") + 1 : rparen]
            fields = stat_text[rparen + 2 :].split()
            if len(fields) > 1:
                ppid = int(fields[1])
    except (OSError, ValueError):
        return None, "", ""

    try:
        raw_cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
        cmdline = " ".join(part.decode("utf-8", errors="replace") for part in raw_cmd.split(b"\x00") if part)
    except OSError:
        pass
    return ppid, comm, cmdline


def _proc_info_posix(pid: int) -> tuple[int | None, str, str]:
    """Return `(ppid, comm, cmdline)` using `ps` (macOS / BSD fallback)."""
    try:
        proc = subprocess.run(
            ["ps", "-o", "ppid=,comm=,args=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        line = proc.stdout.strip()
        if proc.returncode != 0 or not line:
            return None, "", ""
        parts = line.split(None, 2)
        ppid = int(parts[0])
        comm = Path(parts[1]).name if len(parts) > 1 else ""
        cmdline = parts[2] if len(parts) > 2 else comm
        return ppid, comm, cmdline
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None, "", ""


def _classify_process(comm: str, cmdline: str) -> tuple[str | None, bool]:
    """Classify a process as `(runtime, shared_host)` from its name and argv."""
    base = Path(comm).name.lower()
    lower_cmd = cmdline.lower()

    if base in ("agy", "agy-raw"):
        return "agy", False
    if base in ("antigravity", "language_server") and "antigravity" in lower_cmd:
        return "agy", True
    if base == "claude" or "/.claude/" in lower_cmd or "@anthropic-ai/claude-code" in lower_cmd:
        return "claude", False
    if base == "codex" or "/codex" in lower_cmd and "openai" in lower_cmd:
        return "codex", False
    if base == "gemini" or "@google/gemini-cli" in lower_cmd:
        return "gemini", False
    if base == "grok-bot":
        # All Grok Bot assistants share one desktop host process, so identity is unverified.
        return "grok", True
    return None, False


def detect_runtime(
    *,
    env: dict[str, str] | None = None,
    explicit_as: str | None = None,
    max_depth: int = 16,
) -> RuntimeIdentity:
    """Detect the active agent runtime and session ID, or parse explicit `--as`."""
    host_id = socket.gethostname()
    environ = os.environ if env is None else env

    if explicit_as:
        runtime, sid = parse_address(explicit_as)
        return RuntimeIdentity(
            host_id=host_id,
            runtime=runtime,
            session_id=sid,
            verified=False,
            shared_host=False,
            pid=os.getpid(),
        )

    is_linux = platform.system() == "Linux"
    pid: int | None = os.getpid()
    seen: set[int] = set()
    detected_runtime: str | None = None
    shared_host = False
    matched_pid: int | None = None

    for _ in range(max_depth):
        if pid is None or pid <= 1 or pid in seen:
            break
        seen.add(pid)
        ppid, comm, cmdline = _proc_info_linux(pid) if is_linux else _proc_info_posix(pid)
        rt, is_shared = _classify_process(comm, cmdline)
        if rt is not None:
            detected_runtime = rt
            shared_host = is_shared
            matched_pid = pid
            break
        pid = ppid

    if detected_runtime is not None:
        sid: str | None = None
        if detected_runtime in ("codex", "agy"):
            ids = {environ.get(k, "").strip() for k in ENV_VARS_BY_RUNTIME[detected_runtime]} - {""}
            if len(ids) > 1:
                return RuntimeIdentity(host_id, detected_runtime, None, False, shared_host, matched_pid,
                                       f"Conflicting native {detected_runtime} session identifiers")
        for var in ENV_VARS_BY_RUNTIME.get(detected_runtime, ()):
            raw = environ.get(var, "").strip()
            if raw:
                try:
                    sid = validate_session_id(raw)
                    break
                except ValueError:
                    return RuntimeIdentity(
                        host_id=host_id,
                        runtime=detected_runtime,
                        session_id=None,
                        verified=False,
                        shared_host=shared_host,
                        pid=matched_pid,
                        error=f"Invalid session ID in {var}",
                    )
        return RuntimeIdentity(
            host_id=host_id,
            runtime=detected_runtime,
            session_id=sid,
            verified=bool(sid) and not shared_host,
            shared_host=shared_host,
            pid=matched_pid,
            error="" if sid else f"No session ID env var set for {detected_runtime}",
        )

    # Fallback: check if exactly one runtime's env var is present (unverified).
    env_matches: list[tuple[str, str]] = []
    for rt, vars_tuple in ENV_VARS_BY_RUNTIME.items():
        for var in vars_tuple:
            raw = environ.get(var, "").strip()
            if raw:
                try:
                    env_matches.append((rt, validate_session_id(raw)))
                    break
                except ValueError:
                    continue
    if len(env_matches) == 1:
        rt, sid = env_matches[0]
        return RuntimeIdentity(
            host_id=host_id,
            runtime=rt,
            session_id=sid,
            verified=False,
            shared_host=False,
            pid=os.getpid(),
        )

    return RuntimeIdentity(
        host_id=host_id,
        runtime="unknown",
        session_id=None,
        verified=False,
        shared_host=False,
        pid=os.getpid(),
        error="No agent runtime detected in process tree; pass --as <runtime>:<id> if needed.",
    )
