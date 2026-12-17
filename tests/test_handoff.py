"""Tests for cross-provider handoffs, self-healing index, Git drift, and resume packets."""

from __future__ import annotations

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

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


def test_concurrent_creates_assign_unique_ids(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    count = 12
    start = Barrier(count)

    def create(number: int) -> str:
        start.wait(timeout=5)
        return create_handoff(layout, f"Task {number}")["id"]

    with ThreadPoolExecutor(max_workers=count) as pool:
        ids = list(pool.map(create, range(count)))

    assert sorted(ids) == [f"H-{number:03d}" for number in range(1, count + 1)]
    assert [item["id"] for item in list_handoffs(layout)] == sorted(ids)
    assert len(list(layout.handoffs_dir.glob("H-*.md"))) == count


def test_concurrent_updates_preserve_every_note(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    handoff_id = create_handoff(layout, "Shared work")["id"]
    notes = [f"Note {number}" for number in range(12)]
    start = Barrier(len(notes))

    def update(note: str) -> None:
        start.wait(timeout=5)
        update_handoff(layout, handoff_id, note=note)

    with ThreadPoolExecutor(max_workers=len(notes)) as pool:
        list(pool.map(update, notes))

    stored = get_handoff(layout, handoff_id)
    assert stored is not None
    assert sorted(entry["text"] for entry in stored["notes"]) == sorted(notes)


def test_html_comment_end_round_trips_in_handoff_text(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    note = "Example HTML comment:\n<!-- line -->\nEnd of example."
    handoff_id = create_handoff(layout, "Document <!-- example -->")["id"]
    update_handoff(layout, handoff_id, note=note)

    stored = get_handoff(layout, handoff_id)
    assert stored is not None
    assert stored["notes"][0]["text"] == note
    assert "Document <!-- example -->" in build_resume_packet(layout, handoff_id)
    assert [item["id"] for item in list_handoffs(layout)] == [handoff_id]


def test_valid_but_stale_index_recovers_after_interrupted_write(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    create_handoff(layout, "First task")
    index = layout.handoffs_dir / "index.json"
    stale = index.read_bytes()
    second = create_handoff(layout, "Second task")
    index.write_bytes(stale)

    assert [item["id"] for item in list_handoffs(layout)] == ["H-001", "H-002"]
    index.write_bytes(stale)
    assert create_handoff(layout, "Second task")["id"] == "H-003"
    assert get_handoff(layout, "H-002")["title"] == second["title"]


def test_transactions_work_inside_public_scope_lock(tmp_path: Path) -> None:
    env = {
        **_clean_git_env(),
        "FULCRUM_HOME": str(tmp_path),
        "FULCRUM_STATE_DIR": str(tmp_path / "state"),
        "FULCRUM_CONFIG_DIR": str(tmp_path / "config"),
    }
    cli = [sys.executable, "-m", "fulcrum.cli"]
    for command in (
        ["handoff", "new", "From scope lock"],
        ["inbox", "send", "--to", "agy:scope-check", "--body", "Hello"],
    ):
        result = subprocess.run(
            [*cli, "lock", "exec", "--reason", "Regression", str(tmp_path), "--", *cli, *command],
            env=env, check=True, capture_output=True, text=True, timeout=10,
        )
        assert result.stdout


def test_get_handoff_rejects_glob_metacharacters_and_traversal(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    create_handoff(layout, "Target task")
    assert get_handoff(layout, "*") is None
    assert get_handoff(layout, "../H-001") is None
    assert get_handoff(layout, "H-00?") is None
    assert get_handoff(layout, "H-001")["id"] == "H-001"
