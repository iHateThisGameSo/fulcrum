"""Tests for policy management, bridges, diagnostics, adapters, and self-healing."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from fulcrum.cli import main
from fulcrum.core.adapters import BRIDGE_MARKER, load_adapters
from fulcrum.core.policy import (
    diagnose,
    heal,
    init_workspace,
    policy_lock,
    policy_status,
    policy_unlock,
    render_gui_bridge,
)
from fulcrum.storage import StorageLayout


def _layout(tmp_path: Path) -> StorageLayout:
    return StorageLayout.resolve(home=tmp_path)


def test_init_creates_locked_policy_learnings_and_bridges(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    res = init_workspace(layout, run_probe=False)
    assert res["ok"] is True
    assert layout.policy_file.exists()
    assert layout.learnings_file.exists()
    assert policy_status(layout)["locked"] is True

    # Codex, Gemini CLI, and AGY pointer bridges should exist and contain the managed marker.
    for rel in (
        ".codex/AGENTS.md",
        ".gemini/GEMINI.md",
        ".gemini/config/plugins/host-agent-policy/rules/AGENTS.md",
    ):
        bridge = tmp_path / rel
        assert bridge.exists(), f"missing bridge: {rel}"
        text = bridge.read_text(encoding="utf-8")
        assert BRIDGE_MARKER in text
        assert str(layout.policy_file) in text

    # Claude Code reads AGENTS.md directly; init must never create CLAUDE.md.
    assert not (tmp_path / "CLAUDE.md").exists()
    assert not (tmp_path / ".claude" / "CLAUDE.md").exists()


def test_doctor_detects_claude_conflict_and_never_auto_deletes(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    init_workspace(layout, run_probe=False)

    conflict = tmp_path / ".claude" / "CLAUDE.md"
    conflict.parent.mkdir(parents=True, exist_ok=True)
    conflict.write_text("# stray file\n", encoding="utf-8")

    diag = diagnose(layout, run_probe=False)
    assert diag["ok"] is False
    codes = {f["code"] for f in diag["findings"]}
    assert "CONFLICT_FILE" in codes

    # Self-healing must NOT silently delete user conflict files.
    heal(layout, run_probe=False)
    assert conflict.exists()


def test_heal_repairs_broken_symlink_drifted_bridge_and_unlocked_policy(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    init_workspace(layout, run_probe=False)

    # 1. Unlock policy (permission drift)
    policy_unlock(layout)
    assert policy_status(layout)["locked"] is False

    # 2. Drift a managed bridge
    codex_bridge = tmp_path / ".codex" / "AGENTS.md"
    codex_bridge.write_text(f"{BRIDGE_MARKER}\n# stale content\n", encoding="utf-8")

    # 3. Break a bridge symlink
    gemini_bridge = tmp_path / ".gemini" / "GEMINI.md"
    gemini_bridge.unlink()
    gemini_bridge.symlink_to(tmp_path / "does-not-exist.md")

    # 4. Drop an orphaned stale lock file
    stale_lock = layout.locks_dir / "deadbeef.lock"
    stale_lock.write_text('{"scope": "/tmp/ghost"}\n', encoding="utf-8")

    before = diagnose(layout, run_probe=False)
    before_codes = {f["code"] for f in before["findings"]}
    assert {"POLICY_UNLOCKED", "BRIDGE_DRIFTED", "BRIDGE_BROKEN_SYMLINK", "STALE_LOCKS"} <= before_codes

    # Dry-run leaves everything untouched
    dry = heal(layout, dry_run=True, run_probe=False)
    assert dry["dry_run"] is True
    assert policy_status(layout)["locked"] is False
    assert stale_lock.exists()

    # Real heal fixes all 4 deterministically and writes audit log + backups
    healed = heal(layout, dry_run=False, run_probe=False)
    assert healed["ok"] is True
    assert policy_status(layout)["locked"] is True
    assert not gemini_bridge.is_symlink()
    assert str(layout.policy_file) in gemini_bridge.read_text(encoding="utf-8")
    assert str(layout.policy_file) in codex_bridge.read_text(encoding="utf-8")
    assert not stale_lock.exists()
    assert layout.heal_log_file.exists()
    assert any(layout.backups_dir.rglob("*"))


def test_unmanaged_bridge_is_preserved_without_force(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    codex_bridge = tmp_path / ".codex" / "AGENTS.md"
    codex_bridge.parent.mkdir(parents=True, exist_ok=True)
    codex_bridge.write_text("# my custom rules\n", encoding="utf-8")

    init_workspace(layout, force=False, run_probe=False)
    assert codex_bridge.read_text(encoding="utf-8") == "# my custom rules\n"

    init_workspace(layout, force=True, run_probe=False)
    assert BRIDGE_MARKER in codex_bridge.read_text(encoding="utf-8")
    assert any(layout.backups_dir.rglob("*"))


def test_user_adapter_override_in_adapters_json(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    layout.ensure_dirs()
    layout.adapters_override_file.write_text(
        json.dumps(
            {
                "codex": {"bridge_files": [".codex/NEW_RULES.md"]},
                "custom-ide": {
                    "vendor": "custom",
                    "kind": "gui",
                    "display_name": "Custom IDE",
                    "bridge_files": [".custom/AGENTS.md"],
                    "bridge_mode": "pointer",
                },
            }
        ),
        encoding="utf-8",
    )

    adapters = load_adapters(layout)
    assert adapters["codex"].bridge_files == (".codex/NEW_RULES.md",)
    assert "custom-ide" in adapters

    init_workspace(layout, run_probe=False)
    assert (tmp_path / ".codex" / "NEW_RULES.md").exists()
    assert (tmp_path / ".custom" / "AGENTS.md").exists()


def test_gui_bridge_renders_all_vendors(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    snippet = render_gui_bridge(layout, client="all")
    assert "Claude Desktop / Web" in snippet
    assert "ChatGPT Desktop / Web" in snippet
    assert "Gemini Web / Gems / Antigravity" in snippet


def test_cli_init_doctor_policy_roundtrip(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("FULCRUM_HOME", str(tmp_path))
    monkeypatch.delenv("FULCRUM_STATE_DIR", raising=False)
    monkeypatch.delenv("FULCRUM_CONFIG_DIR", raising=False)

    assert main(["init", "--no-probe", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True

    assert main(["policy", "unlock", "--json"]) == 0
    assert (stat.S_IMODE((tmp_path / "AGENTS.md").stat().st_mode) & 0o200) != 0
    capsys.readouterr()

    assert main(["policy", "lock", "--json"]) == 0
    assert (stat.S_IMODE((tmp_path / "AGENTS.md").stat().st_mode) & 0o222) == 0
    capsys.readouterr()

    assert main(["doctor", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is True


def test_os_immutable_policy_is_recognized_as_locked(tmp_path: Path, monkeypatch) -> None:
    layout = _layout(tmp_path)
    init_workspace(layout, lock_policy=False, run_probe=False)
    assert policy_status(layout)["locked"] is False

    monkeypatch.setattr("fulcrum.core.policy._is_os_immutable", lambda _p: True)
    st = policy_status(layout)
    assert st["immutable"] is True
    assert st["locked"] is True

    diag = diagnose(layout, run_probe=False)
    codes = {f["code"] for f in diag["findings"]}
    assert "POLICY_OK" in codes
    assert "POLICY_UNLOCKED" not in codes
