"""Tests for cross-provider handoffs, self-healing index, Git drift, and resume packets."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from fulcrum.core.handoff import (
    build_resume_packet,
    create_handoff,
    get_handoff,
    list_handoffs,
    resume_handoff,
    update_handoff,
)
from fulcrum.core.policy import init_workspace
from fulcrum.storage import StorageLayout


def _layout(tmp_path: Path) -> StorageLayout:
    return StorageLayout.resolve(home=tmp_path)


def _clean_git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _init_git_repo(repo: Path) -> str:
    env = _clean_git_env()
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, env=env, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, env=env)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, env=env, capture_output=True)
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, env=env, capture_output=True, text=True
    ).stdout.strip()


def test_handoff_lifecycle_git_drift_and_self_healing_index(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    init_workspace(layout, run_probe=False)
    repo = tmp_path / "sample-repo"
    sha1 = _init_git_repo(repo)

    h1 = create_handoff(
        layout,
        "Migrate auth guard",
        goal="Unify token verification",
        next_step="Run auth tests",
        repo=repo,
        decisions=["Use stdlib only"],
        runtime="codex",
    )
    assert h1["id"] == "H-001"
    assert h1["git"]["head_sha"] == sha1
    assert len(list_handoffs(layout, open_only=True)) == 1

    # Corrupt index.json and verify self-healing rebuilds it cleanly from H-*.md
    (layout.handoffs_dir / "index.json").write_text("{corrupt", encoding="utf-8")
    rebuilt = list_handoffs(layout)
    assert len(rebuilt) == 1
    assert rebuilt[0]["id"] == "H-001"

    # Advance HEAD in the repo to trigger drift warning in resume packet
    env = _clean_git_env()
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "second"], check=True, env=env, capture_output=True)
    sha2 = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, env=env, capture_output=True, text=True
    ).stdout.strip()
    assert sha2 != sha1

    packet = build_resume_packet(layout, "H-001")
    assert "Resume Handoff H-001: Migrate auth guard" in packet
    assert "HEAD drifted" in packet
    assert sha1 in packet and sha2 in packet
    assert "AGENTS_LEARNINGS.md" in packet

    # Update refreshes HEAD and transitions status
    updated = update_handoff(
        layout,
        "H-001",
        status="done",
        add_decision="Shipped v1",
        note="Verified in Gemini",
        runtime="gemini",
    )
    assert updated["status"] == "done"
    assert updated["git"]["head_sha"] == sha2
    assert updated["last_runtime"] == "gemini"
    assert list_handoffs(layout, open_only=True) == []
    assert get_handoff(layout, "h-001") is not None


def test_resume_degrades_gracefully_when_target_cli_missing(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    init_workspace(layout, run_probe=False)
    create_handoff(layout, "Quick task", goal="Test resume", next_step="Verify fallback")

    # Write a probe cache declaring gemini-cli not installed
    layout.probe_cache_file.write_text(
        '{"schema_version": 1, "runtimes": {"gemini-cli": {"binary": "gemini", "installed": false}}}\n',
        encoding="utf-8",
    )
    res = resume_handoff(layout, "H-001", target="gemini")
    assert res["ok"] is False
    assert res["degraded_to_prompt"] is True
    assert "Resume Handoff H-001" in res["packet"]
