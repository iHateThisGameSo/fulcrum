"""Real mutual-exclusion scope locks via advisory `flock` (Linux & macOS).

Ported from battle-tested host locking primitives (`trava-escopo` + physical
inode overlap detection):
- Zero false positives and zero false negatives among cooperating processes.
- Parent/child overlap works in both directions using resolved paths AND
  physical `dev:ino` ancestry (survives symlinks, hardlinks, and renames).
- Locks die automatically with their owner PID via a lightweight watchdog.
- `exec` mode forwards fatal signals to the child process group before
  releasing the lock and preserves the child's exit code.
- Self-healing: orphaned lock files whose `flock` is no longer held are
  detected and pruned safely.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import platform
import shlex
import signal
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fulcrum.storage import StorageLayout, ensure_private_dir

OK = 0
BUSY = 1
USAGE_ERROR = 2

REGISTRY_FILENAME = ".registry"
WATCHDOG_POLL_S = 0.25
RELEASE_TIMEOUT_S = 10.0
REGISTRY_MIN_WAIT_S = 5.0


def _fatal_forwardable_signals() -> tuple[int, ...]:
    """Derive interceptable signals whose default action terminates the wrapper."""
    excluded_names = {
        "SIGKILL",
        "SIGSTOP",
        "SIGSEGV",
        "SIGBUS",
        "SIGFPE",
        "SIGILL",
        "SIGSYS",
        "SIGABRT",
        "SIGIOT",
        "SIGTRAP",
        "SIGCHLD",
        "SIGCLD",
        "SIGCONT",
        "SIGURG",
        "SIGWINCH",
        "SIGTSTP",
        "SIGTTIN",
        "SIGTTOU",
        "SIGPIPE",
    }
    excluded = {getattr(signal, name, None) for name in excluded_names}
    result: list[int] = []
    for sig in signal.valid_signals():
        if isinstance(sig, signal.Signals) and sig not in excluded:
            result.append(int(sig))
    return tuple(sorted(set(result)))


def canonical_path(path: str | Path) -> str:
    """Resolve symlinks and relative segments to a canonical path."""
    return os.path.realpath(os.path.expanduser(str(path)))


def scope_identity(scope: str) -> dict[str, Any]:
    """Compute physical (`dev:ino`) identity and ancestor chain for a canonical path."""
    ancestors: list[str] = []
    current = scope if os.path.isdir(scope) else os.path.dirname(scope)
    while current:
        try:
            st = os.stat(current)
            ident = f"{st.st_dev}:{st.st_ino}"
            if ident not in ancestors:
                ancestors.append(ident)
        except OSError:
            pass
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent

    try:
        st = os.stat(scope)
        obj_id = f"{st.st_dev}:{st.st_ino}"
        obj_dir = stat.S_ISDIR(st.st_mode)
    except OSError:
        obj_id, obj_dir = "", False

    return {
        "scope": scope,
        "obj_id": obj_id,
        "obj_dir": obj_dir,
        "ancestors": ancestors,
    }


def is_under(path: str, root: str) -> bool:
    """Return True if `path` equals `root` or is inside `root`."""
    if not path or not root:
        return False
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def scopes_overlap(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Symmetric physical and lexical overlap check; fails closed on empty scope."""
    pa = a.get("scope") or ""
    pb = b.get("scope") or ""
    if not pa or not pb:
        return True
    if is_under(pa, pb) or is_under(pb, pa):
        return True
    ia = a.get("obj_id") or ""
    ib = b.get("obj_id") or ""
    if ia and ib and ia == ib:
        return True
    aa = set(a.get("ancestors") or [])
    ab = set(b.get("ancestors") or [])
    return bool((ib and ib in aa) or (ia and ia in ab))


def pid_start_token(pid: int) -> str | None:
    """Return an OS-specific process start token to guard against PID reuse."""
    if pid <= 0:
        return None
    if platform.system() == "Linux":
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            rparen = raw.rfind(")")
            if rparen == -1:
                return None
            fields = raw[rparen + 2 :].split()
            # field index 19 after comm is starttime (field 22 overall)
            if len(fields) > 19:
                return fields[19]
        except OSError:
            return None
        return None

    # macOS / POSIX fallback via `ps`
    try:
        proc = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        token = proc.stdout.strip()
        return token if proc.returncode == 0 and token else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def is_pid_alive(pid: int, start_token: str | None = None) -> bool:
    """Check whether `pid` is alive (and not a zombie / reused PID)."""
    if pid <= 0:
        return False
    if platform.system() == "Linux":
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            rparen = raw.rfind(")")
            if rparen == -1:
                return False
            fields = raw[rparen + 2 :].split()
            if not fields or fields[0] == "Z":
                return False
            if start_token is not None and len(fields) > 19 and fields[19] != start_token:
                return False
            return True
        except OSError:
            return False

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False

    if start_token is not None:
        current = pid_start_token(pid)
        if current is None or current != start_token:
            return False
    return True


def _lock_file_for(locks_dir: Path, scope: str) -> Path:
    digest = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:24]
    return locks_dir / f"{digest}.lock"


def _open_lock_file(target: Path) -> int:
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(target), flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"Not a regular lock file: {target}")
        return fd
    except Exception:
        os.close(fd)
        raise


def _read_meta(fd: int) -> dict[str, Any]:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 65536).decode("utf-8", errors="replace").strip()
        if not raw:
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_meta(fd: int, meta: dict[str, Any]) -> None:
    payload = (json.dumps(meta, sort_keys=True) + "\n").encode("utf-8")
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    os.write(fd, payload)
    os.fsync(fd)


def _acquire_registry(locks_dir: Path, timeout: float = REGISTRY_MIN_WAIT_S) -> int:
    ensure_private_dir(locks_dir)
    reg_path = locks_dir / REGISTRY_FILENAME
    fd = _open_lock_file(reg_path)
    deadline = time.monotonic() + max(timeout, REGISTRY_MIN_WAIT_S)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError as exc:
            if time.monotonic() >= deadline:
                os.close(fd)
                raise TimeoutError("Timed out waiting for lock registry") from exc
            time.sleep(0.05)


def _iter_active_locks(locks_dir: Path) -> list[dict[str, Any]]:
    """Return metadata for all currently held locks (caller holds `.registry`)."""
    active: list[dict[str, Any]] = []
    if not locks_dir.exists():
        return active
    for entry in sorted(locks_dir.glob("*.lock")):
        try:
            fd = os.open(str(entry), os.O_RDONLY)
        except OSError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                # Lock is actively held by another process.
                meta = _read_meta(fd)
                meta["_lock_file"] = str(entry)
                active.append(meta)
            else:
                # Not held; release immediately.
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    return active


def list_active_locks(layout: StorageLayout, scope_filter: str | None = None) -> list[dict[str, Any]]:
    """Inspect active locks, optionally filtered to those overlapping `scope_filter`."""
    layout.ensure_dirs()
    reg_fd = _acquire_registry(layout.locks_dir)
    try:
        locks = _iter_active_locks(layout.locks_dir)
    finally:
        fcntl.flock(reg_fd, fcntl.LOCK_UN)
        os.close(reg_fd)

    if scope_filter is None:
        return locks

    target_ident = scope_identity(canonical_path(scope_filter))
    return [lock for lock in locks if scopes_overlap(target_ident, lock)]


def prune_stale_locks(layout: StorageLayout) -> list[str]:
    """Self-healing cleanup: remove `.lock` files whose `flock` is no longer held."""
    layout.ensure_dirs()
    removed: list[str] = []
    reg_fd = _acquire_registry(layout.locks_dir)
    try:
        for entry in sorted(layout.locks_dir.glob("*.lock")):
            try:
                fd = os.open(str(entry), os.O_RDWR)
            except OSError:
                continue
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                try:
                    entry.unlink(missing_ok=True)
                    removed.append(entry.name)
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
    finally:
        fcntl.flock(reg_fd, fcntl.LOCK_UN)
        os.close(reg_fd)
    return removed


@dataclass
class LockResult:
    ok: bool
    exit_code: int
    message: str
    lock: dict[str, Any] | None = None
    conflicts: list[dict[str, Any]] | None = None


def _try_acquire_fd(
    layout: StorageLayout,
    scope_meta: dict[str, Any],
    wait_seconds: float,
) -> tuple[int | None, Path | None, list[dict[str, Any]]]:
    """Attempt to acquire a non-overlapping `flock`, polling up to `wait_seconds`."""
    layout.ensure_dirs()
    deadline = time.monotonic() + max(0.0, wait_seconds)
    target = _lock_file_for(layout.locks_dir, scope_meta["scope"])

    while True:
        reg_fd = _acquire_registry(layout.locks_dir)
        try:
            active = _iter_active_locks(layout.locks_dir)
            conflicts = [item for item in active if scopes_overlap(scope_meta, item)]
            if not conflicts:
                fd = _open_lock_file(target)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return fd, target, []
                except BlockingIOError:
                    os.close(fd)
                    conflicts = _iter_active_locks(layout.locks_dir)
        finally:
            fcntl.flock(reg_fd, fcntl.LOCK_UN)
            os.close(reg_fd)

        if time.monotonic() >= deadline:
            return None, None, conflicts
        time.sleep(0.1)


def _watchdog_loop(fd: int, lock_path: Path, owner_pid: int, owner_start: str | None) -> None:
    """Hold `fd` until SIGTERM/SIGINT or until `owner_pid` exits."""
    stop = False

    def _on_term(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    try:
        while not stop:
            if not is_pid_alive(owner_pid, owner_start):
                break
            time.sleep(WATCHDOG_POLL_S)
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def acquire_lock(
    layout: StorageLayout,
    path: str | Path,
    *,
    reason: str,
    wait_seconds: float = 0.0,
    owner_pid: int | None = None,
    session_id: str | None = None,
) -> LockResult:
    """Acquire a persistent scope lock backed by a background watchdog bound to `owner_pid`."""
    resolved = canonical_path(path)
    ident = scope_identity(resolved)
    pid = owner_pid if owner_pid is not None else os.getppid()
    start_tok = pid_start_token(pid)
    if not is_pid_alive(pid, start_tok):
        return LockResult(False, USAGE_ERROR, f"Owner PID {pid} is not alive.")

    fd, lock_path, conflicts = _try_acquire_fd(layout, ident, wait_seconds)
    if fd is None or lock_path is None:
        return LockResult(
            False,
            BUSY,
            f"BUSY: scope overlaps an active lock ({resolved}).",
            conflicts=conflicts,
        )

    # Double-fork a detached watchdog reparented to PID 1 so long-lived callers never accrue zombies.
    r_pipe, w_pipe = os.pipe()
    mid_pid = os.fork()
    if mid_pid == 0:
        os.close(r_pipe)
        try:
            os.setsid()
            grandchild_pid = os.fork()
            if grandchild_pid == 0:
                meta = {
                    **ident,
                    "reason": reason,
                    "owner_pid": pid,
                    "owner_start": start_tok,
                    "holder_pid": os.getpid(),
                    "holder_start": pid_start_token(os.getpid()),
                    "session": session_id or f"pid:{pid}",
                    "acquired_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
                _write_meta(fd, meta)
                os.write(w_pipe, (json.dumps(meta) + "\n").encode("utf-8"))
                os.close(w_pipe)

                devnull = os.open(os.devnull, os.O_RDWR)
                for std_fd in (0, 1, 2):
                    os.dup2(devnull, std_fd)
                os.close(devnull)
                _watchdog_loop(fd, lock_path, pid, start_tok)
                os._exit(0)
            os.close(w_pipe)
            os.close(fd)
        finally:
            os._exit(0)

    # Parent process reaps the intermediate child, closes fd, and reads grandchild metadata.
    os.close(w_pipe)
    os.close(fd)
    os.waitpid(mid_pid, 0)
    raw = b""
    while True:
        chunk = os.read(r_pipe, 65536)
        if not chunk:
            break
        raw += chunk
    os.close(r_pipe)

    try:
        meta = json.loads(raw.decode("utf-8"))
    except ValueError:
        return LockResult(False, BUSY, "Failed to initialize lock holder process.")

    return LockResult(True, OK, f"ACQUIRED {resolved}", lock=meta)


def release_lock(
    layout: StorageLayout,
    path: str | Path,
    *,
    force: bool = False,
    owner_pid: int | None = None,
) -> LockResult:
    """Release an active lock matching `path` by signaling its watchdog process."""
    resolved = canonical_path(path)
    target_ident = scope_identity(resolved)
    caller_owner = owner_pid if owner_pid is not None else os.getppid()

    active = list_active_locks(layout)
    matches = [
        item
        for item in active
        if item.get("scope") == resolved
        or (item.get("obj_id") and item.get("obj_id") == target_ident.get("obj_id"))
    ]
    if not matches:
        prune_stale_locks(layout)
        return LockResult(True, OK, f"FREE (no active lock for {resolved})")

    target = matches[0]
    if not force and target.get("owner_pid") not in (caller_owner, os.getpid()):
        return LockResult(
            False,
            BUSY,
            f"REFUSED: lock on {resolved} belongs to PID {target.get('owner_pid')} (use --force to override).",
            lock=target,
        )

    holder_pid = target.get("holder_pid")
    holder_start = target.get("holder_start")
    if isinstance(holder_pid, int) and holder_pid > 0:
        if is_pid_alive(holder_pid, holder_start):
            try:
                os.kill(holder_pid, signal.SIGTERM)
            except OSError:
                pass
            deadline = time.monotonic() + RELEASE_TIMEOUT_S
            while time.monotonic() < deadline:
                if not is_pid_alive(holder_pid, holder_start):
                    break
                time.sleep(0.05)

    prune_stale_locks(layout)
    return LockResult(True, OK, f"RELEASED {resolved}", lock=target)


def exec_with_lock(
    layout: StorageLayout,
    path: str | Path,
    command: list[str],
    *,
    reason: str,
    wait_seconds: float = 0.0,
    session_id: str | None = None,
) -> int:
    """Hold a scope lock directly while executing `command`, forwarding fatal signals."""
    if not command:
        print("Error: missing command after --", file=sys.stderr)
        return USAGE_ERROR

    resolved = canonical_path(path)
    ident = scope_identity(resolved)
    fd, lock_path, conflicts = _try_acquire_fd(layout, ident, wait_seconds)
    if fd is None or lock_path is None:
        print(f"BUSY: scope overlaps an active lock ({resolved})", file=sys.stderr)
        for item in conflicts:
            print(
                f"  held by pid={item.get('owner_pid')} scope={item.get('scope')} reason={item.get('reason')}",
                file=sys.stderr,
            )
        return BUSY

    meta = {
        **ident,
        "reason": reason,
        "owner_pid": os.getpid(),
        "owner_start": pid_start_token(os.getpid()),
        "holder_pid": os.getpid(),
        "holder_start": pid_start_token(os.getpid()),
        "session": session_id or f"pid:{os.getpid()}",
        "command": shlex.join(command),
        "acquired_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    _write_meta(fd, meta)

    proc: subprocess.Popen[bytes] | None = None
    previous_handlers: dict[int, Any] = {}

    def _forward_signal(signum: int, _frame: Any) -> None:
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signum)
            except OSError:
                try:
                    proc.send_signal(signum)
                except OSError:
                    pass

    try:
        for sig in _fatal_forwardable_signals():
            try:
                previous_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _forward_signal)
            except (OSError, ValueError):
                pass

        proc = subprocess.Popen(command, start_new_session=True)
        rc = proc.wait()
        return (128 + (-rc)) if rc < 0 else rc
    finally:
        for sig, prev in previous_handlers.items():
            try:
                signal.signal(sig, prev)
            except (OSError, ValueError):
                pass
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass
