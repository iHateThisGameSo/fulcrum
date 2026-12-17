"""Tests for real flock scope locking, overlap detection, signal forwarding, and self-healing."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from fulcrum.core.lock import (
    BUSY,
    OK,
    acquire_lock,
    canonical_path,
    exec_with_lock,
    list_active_locks,
    prune_stale_locks,
    release_lock,
    scope_identity,
    scopes_overlap,
)
from fulcrum.storage import StorageLayout


def _layout(tmp_path: Path) -> StorageLayout:
    return StorageLayout.resolve(home=tmp_path)


def test_physical_scope_overlap_rules(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    sub = root / "src"
    sub.mkdir(parents=True)
    file_a = sub / "a.py"
    file_b = sub / "b.py"
    file_a.write_text("x = 1\n", encoding="utf-8")
    file_b.write_text("y = 2\n", encoding="utf-8")
    hardlink_a = tmp_path / "a_hardlink.py"
    os.link(file_a, hardlink_a)

    id_root = scope_identity(canonical_path(root))
    id_a = scope_identity(canonical_path(file_a))
    id_b = scope_identity(canonical_path(file_b))
    id_hl = scope_identity(canonical_path(hardlink_a))

    assert scopes_overlap(id_root, id_a) is True
    assert scopes_overlap(id_a, id_root) is True
    assert scopes_overlap(id_a, id_b) is False
    assert scopes_overlap(id_a, id_hl) is True
    # Fail-closed on empty scope
    assert scopes_overlap({"scope": ""}, id_a) is True


def test_acquire_overlap_and_release(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    repo = tmp_path / "project"
    child = repo / "app.py"
    repo.mkdir()
    child.write_text("print('hi')\n", encoding="utf-8")

    # Bind lock to current pytest process so it stays alive until release
    res = acquire_lock(layout, repo, reason="edit repo", owner_pid=os.getpid())
    assert res.ok is True
    assert res.exit_code == OK

    # Overlapping child file must be rejected as BUSY
    conflict = acquire_lock(layout, child, reason="edit child", owner_pid=os.getpid())
    assert conflict.ok is False
    assert conflict.exit_code == BUSY
    assert conflict.conflicts

    # Status shows the active lock
    active = list_active_locks(layout, scope_filter=str(child))
    assert len(active) == 1
    assert active[0]["reason"] == "edit repo"

    # Release succeeds for same owner
    rel = release_lock(layout, repo, owner_pid=os.getpid())
    assert rel.ok is True
    assert list_active_locks(layout) == []


def test_lock_auto_releases_when_owner_pid_dies(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    target = tmp_path / "shared.txt"
    target.write_text("data\n", encoding="utf-8")

    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        res = acquire_lock(layout, target, reason="ephemeral owner", owner_pid=sleeper.pid)
        assert res.ok is True
        assert len(list_active_locks(layout)) == 1
    finally:
        sleeper.terminate()
        sleeper.wait(timeout=5)

    # Watchdog polls every 0.25s; lock should vanish automatically within ~2s.
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if not list_active_locks(layout):
            break
        time.sleep(0.1)
    assert list_active_locks(layout) == []


def test_exec_preserves_exit_code_and_releases_lock(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    target = tmp_path / "build"
    target.mkdir()

    rc_ok = exec_with_lock(layout, target, [sys.executable, "-c", "raise SystemExit(0)"], reason="ok run")
    assert rc_ok == 0
    assert list_active_locks(layout) == []

    rc_err = exec_with_lock(layout, target, [sys.executable, "-c", "raise SystemExit(42)"], reason="fail run")
    assert rc_err == 42
    assert list_active_locks(layout) == []


def test_exec_forwards_sigterm_to_child_before_releasing(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    target = tmp_path / "svc"
    target.mkdir()
    marker = tmp_path / "child_got_sigterm"
    ready = tmp_path / "child_ready"

    child_code = (
        "import pathlib, signal, time\n"
        f"p = pathlib.Path({str(marker)!r})\n"
        f"r = pathlib.Path({str(ready)!r})\n"
        "def on_term(s, f):\n"
        "    p.write_text('yes')\n"
        "    raise SystemExit(143)\n"
        "signal.signal(signal.SIGTERM, on_term)\n"
        "r.write_text('ready')\n"
        "time.sleep(30)\n"
    )

    env = {**os.environ, "FULCRUM_HOME": str(tmp_path), "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    wrapper = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "fulcrum.cli",
            "lock",
            "exec",
            str(target),
            "--reason",
            "sigterm test",
            "--",
            sys.executable,
            "-c",
            child_code,
        ],
        env=env,
    )

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if ready.exists() and list_active_locks(layout):
            break
        time.sleep(0.05)
    assert ready.exists()
    assert len(list_active_locks(layout)) == 1

    wrapper.send_signal(signal.SIGTERM)
    rc = wrapper.wait(timeout=5)
    assert rc == 143
    assert marker.exists()
    assert list_active_locks(layout) == []


def test_prune_stale_locks_self_heals_orphans(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    layout.ensure_dirs()
    orphan = layout.locks_dir / "orphan123.lock"
    orphan.write_text('{"scope": "/tmp/old"}\n', encoding="utf-8")

    removed = prune_stale_locks(layout)
    assert removed == ["orphan123.lock"]
    assert not orphan.exists()


def test_acquire_and_release_leave_no_zombie_child(tmp_path: Path) -> None:
    import pytest

    layout = _layout(tmp_path)
    target = tmp_path / "zcheck"
    target.mkdir()
    res = acquire_lock(layout, target, reason="zombie check", owner_pid=os.getpid())
    assert res.ok is True
    rel = release_lock(layout, target, owner_pid=os.getpid())
    assert rel.ok is True
    with pytest.raises(ChildProcessError):
        os.waitpid(-1, os.WNOHANG)
