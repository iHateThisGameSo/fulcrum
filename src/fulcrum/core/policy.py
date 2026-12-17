"""Centralized policy management, client bridges, diagnostics, and self-healing.

Manages the single global `AGENTS.md`, `AGENTS_LEARNINGS.md`, thin pointer
bridges for CLI/IDE runtimes, copy-ready snippets for web/desktop GUIs, and
the `doctor` / `heal` self-healing engine.
"""

from __future__ import annotations

import fcntl
import json
import os
import platform
import shutil
import stat
import subprocess
import time
from dataclasses import asdict, dataclass
from importlib import resources
from pathlib import Path
from typing import Any

from fulcrum.core.adapters import (
    BRIDGE_MARKER,
    AdapterSpec,
    load_adapters,
    load_probe_cache,
    probe_all_runtimes,
)
from fulcrum.core.inbox import prune_expired_messages
from fulcrum.core.lock import prune_stale_locks
from fulcrum.storage import StorageLayout, ensure_private_dir, write_private_text

MAX_POLICY_LINES = 180
MAX_LEARNINGS_ITEMS = 15


@dataclass
class Finding:
    """Single diagnostic finding reported by `fulcrum doctor`."""

    code: str
    severity: str  # "ok", "info", "warn", "error"
    component: str
    message: str
    auto_healable: bool = False
    path: str = ""
    hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _read_template(name: str) -> str:
    return resources.files("fulcrum.templates").joinpath(name).read_text(encoding="utf-8")


def _backup_file(layout: StorageLayout, target: Path) -> Path:
    """Copy an existing file into `layout.backups_dir` before modifying it."""
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    dest_dir = layout.backups_dir / ts
    ensure_private_dir(layout.backups_dir)
    ensure_private_dir(dest_dir)
    safe_name = str(target).lstrip(os.sep).replace(os.sep, "__")
    dest = dest_dir / safe_name
    if target.is_symlink():
        write_private_text(dest, f"symlink -> {os.readlink(target)}\n")
    elif target.is_file():
        fd = os.open(dest, os.O_CREAT | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as output, target.open("rb") as source:
            os.fchmod(output.fileno(), 0o600)
            output.truncate(0)
            shutil.copyfileobj(source, output)
    return dest


def render_bridge_pointer(policy_file: Path, adapter: AdapterSpec) -> str:
    """Render a minimal managed bridge file pointing to the single global AGENTS.md."""
    return (
        f"{BRIDGE_MARKER}\n"
        f"# Host Agent Policy Bridge ({adapter.display_name})\n\n"
        f"Before your first action and after context compaction, read `{policy_file}` in full.\n"
        f"That file is the single global source of truth for all agents on this host. Do not duplicate rules here.\n"
        f"Repository-specific rules remain in each repository's own `AGENTS.md`.\n"
    )


def render_gui_bridge(layout: StorageLayout, client: str = "all") -> str:
    """Render a compact snippet for GUI clients (ChatGPT, Claude, Gemini web/desktop)."""
    policy = layout.policy_file
    snippets = {
        "claude": (
            "## Claude Desktop / Web (Project Instructions)\n"
            f"Global rules live in `{policy}`. When Fulcrum MCP is connected, call `policy_read` "
            "at session start, `handoff_list` to resume active work, and `handoff_update` before ending. "
            "When working without MCP, ask the user for the `fulcrum handoff resume --copy` packet."
        ),
        "chatgpt": (
            "## ChatGPT Desktop / Web (Custom Instructions or Project)\n"
            f"Global rules live in `{policy}`. When Fulcrum MCP is connected, call `policy_read` "
            "and `handoff_list` before editing. In web chats without MCP, expect a `fulcrum handoff resume` "
            "context packet and end every work turn with a compact handoff summary (goal, decisions, next step)."
        ),
        "gemini": (
            "## Gemini Web / Gems / Antigravity\n"
            f"Global rules live in `{policy}`. Use `fulcrum` CLI or MCP (`policy_read`, `handoff_*`, "
            "`lock_*`, `inbox_*`) to coordinate with Claude and Codex sessions. Never duplicate global rules "
            "into secondary files."
        ),
    }
    key = client.lower()
    if key in snippets:
        return snippets[key] + "\n"
    return "\n\n".join(snippets.values()) + "\n"


def _is_read_only(path: Path) -> bool:
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        return (mode & 0o222) == 0
    except OSError:
        return False


def _is_os_immutable(path: Path) -> bool:
    """Detect OS-level immutability (`chattr +i` on Linux, `chflags uchg` on macOS)."""
    sys_name = platform.system()
    if sys_name == "Darwin":
        try:
            flags = getattr(path.stat(), "st_flags", 0)
            uf_imm = getattr(stat, "UF_IMMUTABLE", 0x2)
            sf_imm = getattr(stat, "SF_IMMUTABLE", 0x20000)
            return bool(flags & (uf_imm | sf_imm))
        except OSError:
            return False

    if sys_name == "Linux":
        lsattr = shutil.which("lsattr")
        if not lsattr:
            return False
        try:
            proc = subprocess.run(
                [lsattr, "-d", str(path)],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return False
            attr_field = proc.stdout.strip().split()[0]
            return "i" in attr_field
        except (OSError, subprocess.TimeoutExpired):
            return False

    return False


def policy_status(layout: StorageLayout) -> dict[str, Any]:
    """Return status metadata for the global policy file."""
    path = layout.policy_file
    if not path.exists():
        return {"exists": False, "path": str(path), "locked": False, "immutable": False, "lines": 0}
    text = path.read_text(encoding="utf-8", errors="replace")
    mode = stat.S_IMODE(path.stat().st_mode)
    immutable = _is_os_immutable(path)
    return {
        "exists": True,
        "path": str(path),
        "locked": _is_read_only(path) or immutable,
        "immutable": immutable,
        "mode": oct(mode),
        "lines": len(text.splitlines()),
        "bytes": len(text.encode("utf-8")),
    }


def policy_lock(layout: StorageLayout, *, hard: bool = False) -> dict[str, Any]:
    """Protect `AGENTS.md` against accidental agent edits (`chmod 444`, optional OS lock)."""
    path = layout.policy_file
    if not path.exists():
        return {"ok": False, "message": f"Policy file not found: {path}"}

    os.chmod(path, 0o444)
    result: dict[str, Any] = {
        "ok": True,
        "path": str(path),
        "mode": "0o444",
        "hard_applied": False,
        "command_hint": "",
    }
    if not hard:
        result["message"] = f"Locked {path} (read-only 0444)."
        return result

    sys_name = platform.system()
    if sys_name == "Darwin":
        proc = subprocess.run(["chflags", "uchg", str(path)], capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            result["hard_applied"] = True
            result["message"] = f"Locked {path} (0444 + macOS uchg immutable flag)."
            return result
        result["command_hint"] = f"chflags uchg {path}"
        result["message"] = f"Applied 0444; run `{result['command_hint']}` for OS-level immutability."
        return result

    if sys_name == "Linux":
        chattr = shutil.which("chattr")
        if chattr:
            proc = subprocess.run([chattr, "+i", str(path)], capture_output=True, text=True, check=False)
            if proc.returncode == 0:
                result["hard_applied"] = True
                result["message"] = f"Locked {path} (0444 + Linux chattr +i)."
                return result
        result["command_hint"] = f"sudo chattr +i {path}"
        result["message"] = f"Applied 0444; run `{result['command_hint']}` for root-level immutability."
        return result

    result["message"] = f"Locked {path} (0444)."
    return result


def policy_unlock(layout: StorageLayout, *, hard: bool = False) -> dict[str, Any]:
    """Make `AGENTS.md` writable again for deliberate user edits."""
    path = layout.policy_file
    if not path.exists():
        return {"ok": False, "message": f"Policy file not found: {path}"}

    hint = ""
    if hard:
        sys_name = platform.system()
        if sys_name == "Darwin":
            proc = subprocess.run(["chflags", "nouchg", str(path)], capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                hint = f"chflags nouchg {path}"
        elif sys_name == "Linux":
            chattr = shutil.which("chattr")
            if chattr:
                proc = subprocess.run([chattr, "-i", str(path)], capture_output=True, text=True, check=False)
                if proc.returncode != 0:
                    hint = f"sudo chattr -i {path}"

    try:
        os.chmod(path, 0o644)
    except OSError as exc:
        cmd = hint or (f"sudo chattr -i {path} && chmod 644 {path}" if platform.system() == "Linux" else f"chflags nouchg {path} && chmod 644 {path}")
        return {
            "ok": False,
            "path": str(path),
            "command_hint": cmd,
            "message": f"Could not unlock {path} ({exc}). Run: {cmd}",
        }

    return {"ok": True, "path": str(path), "mode": "0o644", "message": f"Unlocked {path} (0644)."}


def _install_bridge(
    layout: StorageLayout,
    adapter: AdapterSpec,
    target: Path,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Install or update a single thin bridge file safely."""
    expected = render_bridge_pointer(layout.policy_file, adapter)
    target.parent.mkdir(parents=True, exist_ok=True)

    if target.is_symlink() and not target.exists():
        backup = _backup_file(layout, target)
        target.unlink()
        target.write_text(expected, encoding="utf-8")
        return {"path": str(target), "action": "repaired-broken-symlink", "backup": str(backup)}

    if target.exists():
        try:
            current = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            current = ""
        if current == expected and not target.is_symlink():
            return {"path": str(target), "action": "unchanged"}
        is_managed = BRIDGE_MARKER in current
        if not is_managed and not force:
            return {
                "path": str(target),
                "action": "skipped-unmanaged",
                "hint": "Existing unmanaged file preserved; pass --force to back up and replace.",
            }
        backup = _backup_file(layout, target)
        if target.is_symlink():
            target.unlink()
        target.write_text(expected, encoding="utf-8")
        return {"path": str(target), "action": "updated", "backup": str(backup)}

    target.write_text(expected, encoding="utf-8")
    return {"path": str(target), "action": "created"}


def init_workspace(
    layout: StorageLayout,
    *,
    force: bool = False,
    lock_policy: bool = True,
    run_probe: bool = True,
) -> dict[str, Any]:
    """Initialize Fulcrum global policy, learnings, bridges, and runtime probe."""
    layout.ensure_dirs()
    actions: list[dict[str, Any]] = []

    if not layout.policy_file.exists():
        layout.policy_file.write_text(_read_template("AGENTS.md"), encoding="utf-8")
        actions.append({"path": str(layout.policy_file), "action": "created"})
    else:
        actions.append({"path": str(layout.policy_file), "action": "preserved"})

    if not layout.learnings_file.exists():
        layout.learnings_file.write_text(_read_template("AGENTS_LEARNINGS.md"), encoding="utf-8")
        actions.append({"path": str(layout.learnings_file), "action": "created"})
    else:
        actions.append({"path": str(layout.learnings_file), "action": "preserved"})

    adapters = load_adapters(layout)
    for adapter in adapters.values():
        if adapter.bridge_mode != "pointer":
            continue
        for bridge_path in adapter.resolved_bridge_paths(layout.home):
            actions.append(_install_bridge(layout, adapter, bridge_path, force=force))

    if lock_policy and layout.policy_file.exists():
        lock_res = policy_lock(layout, hard=False)
        actions.append({"path": str(layout.policy_file), "action": "locked", "detail": lock_res["message"]})

    probe_data = probe_all_runtimes(layout, write_cache=True) if run_probe else None
    return {
        "ok": True,
        "home": str(layout.home),
        "state_dir": str(layout.state_dir),
        "actions": actions,
        "probe": probe_data,
    }


def _check_flock_health(layout: StorageLayout) -> tuple[bool, str]:
    layout.ensure_dirs()
    probe = layout.locks_dir / ".doctor-flock-check"
    try:
        fd = os.open(str(probe), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
            probe.unlink(missing_ok=True)
        return True, "flock works in locks directory."
    except OSError as exc:
        return False, f"flock check failed: {exc}"


def _count_stale_lock_files(layout: StorageLayout) -> list[str]:
    if not layout.locks_dir.exists():
        return []
    stale: list[str] = []
    for entry in sorted(layout.locks_dir.glob("*.lock")):
        try:
            fd = os.open(str(entry), os.O_RDONLY)
        except OSError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            else:
                stale.append(entry.name)
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    return stale


def diagnose(layout: StorageLayout, *, run_probe: bool = False) -> dict[str, Any]:
    """Inspect policy, bridges, conflicts, locks, and runtime adapters."""
    findings: list[Finding] = []
    adapters = load_adapters(layout)

    # 1. Global policy file
    pstat = policy_status(layout)
    if not pstat["exists"]:
        findings.append(
            Finding(
                code="POLICY_MISSING",
                severity="error",
                component="policy",
                message=f"Global policy file missing: {layout.policy_file}",
                auto_healable=True,
                path=str(layout.policy_file),
                hint="Run `fulcrum init` or `fulcrum heal`.",
            )
        )
    else:
        if not pstat["locked"]:
            findings.append(
                Finding(
                    code="POLICY_UNLOCKED",
                    severity="warn",
                    component="policy",
                    message=f"Global policy file is writable ({pstat['mode']}); agents could edit it accidentally.",
                    auto_healable=True,
                    path=str(layout.policy_file),
                    hint="Run `fulcrum policy lock` or `fulcrum heal`.",
                )
            )
        else:
            findings.append(
                Finding(
                    code="POLICY_OK",
                    severity="ok",
                    component="policy",
                    message=f"Global policy present and protected ({pstat['lines']} lines, {pstat['mode']}).",
                    path=str(layout.policy_file),
                )
            )
        if pstat["lines"] > MAX_POLICY_LINES:
            findings.append(
                Finding(
                    code="POLICY_BLOATED",
                    severity="warn",
                    component="policy",
                    message=f"Global policy has {pstat['lines']} lines (recommended <= {MAX_POLICY_LINES}).",
                    auto_healable=False,
                    path=str(layout.policy_file),
                    hint="Move mutable runbooks to on-demand docs to keep context lean.",
                )
            )

    # 2. Learnings file
    if not layout.learnings_file.exists():
        findings.append(
            Finding(
                code="LEARNINGS_MISSING",
                severity="warn",
                component="learnings",
                message=f"Shared learnings file missing: {layout.learnings_file}",
                auto_healable=True,
                path=str(layout.learnings_file),
            )
        )
    else:
        bullets = [
            line
            for line in layout.learnings_file.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.lstrip().startswith("- **")
        ]
        if len(bullets) > MAX_LEARNINGS_ITEMS:
            findings.append(
                Finding(
                    code="LEARNINGS_BLOATED",
                    severity="warn",
                    component="learnings",
                    message=f"AGENTS_LEARNINGS.md has {len(bullets)} entries (recommended <= {MAX_LEARNINGS_ITEMS}).",
                    auto_healable=False,
                    path=str(layout.learnings_file),
                    hint="Prune obsolete entries or automate them into scripts.",
                )
            )

    # 3. Runtime bridges and conflict detection
    for adapter in adapters.values():
        for conflict in adapter.resolved_conflict_paths(layout.home):
            if conflict.exists() or conflict.is_symlink():
                findings.append(
                    Finding(
                        code="CONFLICT_FILE",
                        severity="error",
                        component=adapter.id,
                        message=f"Conflicting file {conflict} can shadow AGENTS.md in {adapter.display_name}.",
                        auto_healable=False,
                        path=str(conflict),
                        hint="Review and remove or archive this file so AGENTS.md stays the single source of truth.",
                    )
                )

        if adapter.bridge_mode != "pointer":
            continue

        expected = render_bridge_pointer(layout.policy_file, adapter)
        for bridge_path in adapter.resolved_bridge_paths(layout.home):
            if bridge_path.is_symlink() and not bridge_path.exists():
                findings.append(
                    Finding(
                        code="BRIDGE_BROKEN_SYMLINK",
                        severity="error",
                        component=adapter.id,
                        message=f"Broken bridge symlink at {bridge_path}.",
                        auto_healable=True,
                        path=str(bridge_path),
                    )
                )
            elif not bridge_path.exists():
                findings.append(
                    Finding(
                        code="BRIDGE_MISSING",
                        severity="warn",
                        component=adapter.id,
                        message=f"Missing bridge for {adapter.display_name}: {bridge_path}",
                        auto_healable=True,
                        path=str(bridge_path),
                    )
                )
            else:
                content = bridge_path.read_text(encoding="utf-8", errors="replace")
                if content == expected and not bridge_path.is_symlink():
                    findings.append(
                        Finding(
                            code="BRIDGE_OK",
                            severity="ok",
                            component=adapter.id,
                            message=f"Bridge healthy for {adapter.display_name}.",
                            path=str(bridge_path),
                        )
                    )
                elif BRIDGE_MARKER in content:
                    findings.append(
                        Finding(
                            code="BRIDGE_DRIFTED",
                            severity="warn",
                            component=adapter.id,
                            message=f"Managed bridge drifted for {adapter.display_name}: {bridge_path}",
                            auto_healable=True,
                            path=str(bridge_path),
                        )
                    )
                elif str(layout.policy_file) in content:
                    findings.append(
                        Finding(
                            code="BRIDGE_CUSTOM_OK",
                            severity="ok",
                            component=adapter.id,
                            message=f"Custom bridge points to {layout.policy_file} ({bridge_path}).",
                            path=str(bridge_path),
                        )
                    )
                else:
                    findings.append(
                        Finding(
                            code="BRIDGE_UNMANAGED",
                            severity="warn",
                            component=adapter.id,
                            message=f"Unmanaged file at {bridge_path} does not reference {layout.policy_file}.",
                            auto_healable=False,
                            path=str(bridge_path),
                            hint="Inspect and run `fulcrum init --force` to back up and replace with a managed bridge.",
                        )
                    )

    # 4. Lock subsystem health
    flock_ok, flock_msg = _check_flock_health(layout)
    findings.append(
        Finding(
            code="FLOCK_OK" if flock_ok else "FLOCK_ERROR",
            severity="ok" if flock_ok else "error",
            component="lock",
            message=flock_msg,
            path=str(layout.locks_dir),
        )
    )
    stale_locks = _count_stale_lock_files(layout)
    if stale_locks:
        findings.append(
            Finding(
                code="STALE_LOCKS",
                severity="warn",
                component="lock",
                message=f"Found {len(stale_locks)} orphaned lock file(s) with no active holder.",
                auto_healable=True,
                path=str(layout.locks_dir),
                hint="Run `fulcrum heal` to prune stale lock metadata.",
            )
        )

    # 5. Runtime probe cache
    probe_data = probe_all_runtimes(layout, write_cache=True) if run_probe else load_probe_cache(layout)
    if probe_data is None:
        findings.append(
            Finding(
                code="PROBE_MISSING",
                severity="info",
                component="adapters",
                message="Runtime CLI probe cache not yet created.",
                auto_healable=True,
                path=str(layout.probe_cache_file),
                hint="Run `fulcrum heal` to probe installed CLIs (claude, codex, gemini, agy).",
            )
        )
    else:
        installed = [
            rid for rid, info in (probe_data.get("runtimes") or {}).items() if info.get("installed")
        ]
        findings.append(
            Finding(
                code="PROBE_OK",
                severity="ok",
                component="adapters",
                message=f"Probed CLIs available: {', '.join(installed) if installed else 'none detected in PATH'}.",
                path=str(layout.probe_cache_file),
            )
        )

    has_errors = any(f.severity == "error" for f in findings)
    has_warnings = any(f.severity == "warn" for f in findings)
    return {
        "ok": not has_errors,
        "status": "error" if has_errors else ("warn" if has_warnings else "healthy"),
        "findings": [f.to_dict() for f in findings],
        "healable_count": sum(1 for f in findings if f.auto_healable),
    }


def heal(
    layout: StorageLayout,
    *,
    dry_run: bool = False,
    run_probe: bool = True,
) -> dict[str, Any]:
    """Self-heal deterministic drift without destroying unmanaged user files."""
    diag = diagnose(layout, run_probe=False)
    repairs: list[dict[str, Any]] = []
    adapters = load_adapters(layout)

    for finding in diag["findings"]:
        if not finding["auto_healable"]:
            continue
        code = finding["code"]
        path = Path(finding["path"]) if finding["path"] else None

        if code == "POLICY_MISSING":
            if not dry_run:
                layout.ensure_dirs()
                layout.policy_file.write_text(_read_template("AGENTS.md"), encoding="utf-8")
                policy_lock(layout, hard=False)
            repairs.append({"code": code, "action": "create-and-lock-policy", "path": str(layout.policy_file)})

        elif code == "POLICY_UNLOCKED":
            if not dry_run:
                policy_lock(layout, hard=False)
            repairs.append({"code": code, "action": "relock-policy-0444", "path": str(layout.policy_file)})

        elif code == "LEARNINGS_MISSING":
            if not dry_run:
                layout.ensure_dirs()
                layout.learnings_file.write_text(_read_template("AGENTS_LEARNINGS.md"), encoding="utf-8")
            repairs.append({"code": code, "action": "create-learnings", "path": str(layout.learnings_file)})

        elif code in ("BRIDGE_MISSING", "BRIDGE_DRIFTED", "BRIDGE_BROKEN_SYMLINK") and path is not None:
            adapter = adapters.get(finding["component"])
            if adapter is not None:
                if not dry_run:
                    res = _install_bridge(layout, adapter, path, force=False)
                    repairs.append({"code": code, **res})
                else:
                    repairs.append({"code": code, "action": "would-repair-bridge", "path": str(path)})

        elif code == "STALE_LOCKS":
            if not dry_run:
                removed = prune_stale_locks(layout)
                repairs.append({"code": code, "action": "pruned-stale-locks", "removed": removed})
            else:
                repairs.append({"code": code, "action": "would-prune-stale-locks", "path": str(layout.locks_dir)})

        elif code == "PROBE_MISSING" and run_probe:
            if not dry_run:
                probe_all_runtimes(layout, write_cache=True)
            repairs.append({"code": code, "action": "probed-runtimes", "path": str(layout.probe_cache_file)})

    if run_probe and not any(r["code"] == "PROBE_MISSING" for r in repairs):
        if not dry_run:
            probe_all_runtimes(layout, write_cache=True)
        repairs.append({"code": "PROBE_REFRESH", "action": "refreshed-runtime-probe", "path": str(layout.probe_cache_file)})

    expired_removed = prune_expired_messages(layout, dry_run=dry_run)
    if expired_removed:
        repairs.append(
            {
                "code": "EXPIRED_INBOX",
                "action": "would-prune-expired-messages" if dry_run else "pruned-expired-messages",
                "count": expired_removed,
                "path": str(layout.inbox_dir),
            }
        )

    receipt = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "dry_run": dry_run,
        "repairs": repairs,
    }
    if not dry_run and repairs:
        layout.ensure_dirs()
        fd = os.open(layout.heal_log_file, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(json.dumps(receipt, sort_keys=True) + "\n")

    after = diagnose(layout, run_probe=False) if not dry_run else diag
    return {
        "ok": after["ok"],
        "dry_run": dry_run,
        "repairs": repairs,
        "status": after["status"],
        "remaining_findings": [f for f in after["findings"] if f["severity"] in ("warn", "error")],
    }
