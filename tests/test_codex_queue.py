import socket
import subprocess

import pytest

from fulcrum import codex_queue


@pytest.fixture(autouse=True)
def clear_resume(monkeypatch):
    monkeypatch.delenv("FULCRUM_CODEX_RESUME", raising=False)

SESSION = "00000000-0000-0000-0000-000000000001"


def test_queue_uses_only_explicit_unix_endpoint(tmp_path, monkeypatch):
    endpoint = tmp_path / "desktop.sock"
    calls = []
    monkeypatch.delenv("TOKIO_WORKER_THREADS", raising=False)

    def run(args, **kwargs):
        assert kwargs["env"]["TOKIO_WORKER_THREADS"] == "2"
        calls.append(args)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(codex_queue.subprocess, "run", run)
    assert codex_queue.queue_notice("codex", SESSION, "notice", socket_path=endpoint)["status"] == "socket-unavailable"
    assert not calls
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(endpoint))
        assert codex_queue.queue_notice("codex", SESSION, "notice", socket_path=endpoint)["status"] == "queue-accepted"
    assert calls == [["codex", "queue", "--thread", SESSION, "--message", "notice", "--remote", f"unix://{endpoint}"]]


def test_queue_reports_exit_code_without_subprocess_output(monkeypatch):
    def run(args, **kwargs):
        assert kwargs["stdout"] == subprocess.DEVNULL and kwargs["stderr"] == subprocess.PIPE
        return subprocess.CompletedProcess(args, 17)

    monkeypatch.setattr(codex_queue.subprocess, "run", run)
    assert codex_queue.queue_notice("codex", SESSION, "notice") == {"status": "queue-rejected", "exit_code": 17}


def test_queue_reports_timeout_without_retry(monkeypatch):
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(codex_queue.subprocess, "run", run)
    assert codex_queue.queue_notice("codex", SESSION, "notice") == {"status": "timeout"}
    assert len(calls) == 1

def test_missing_rollout_is_specific_but_never_returns_cli_details(monkeypatch):
    def run(args, **kwargs):
        return subprocess.CompletedProcess(args, 1, stderr=b"Invalid thread: No rollout found for thread id private")

    monkeypatch.setattr(codex_queue.subprocess, "run", run)
    assert codex_queue.queue_notice("codex", SESSION, "notice") == {"status": "session-unresolved", "exit_code": 1}


def test_resume_requires_explicit_socket_and_does_not_replay_warning(tmp_path, monkeypatch):
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stderr=b"private resume failure")

    monkeypatch.setenv("FULCRUM_CODEX_RESUME", "1")
    monkeypatch.setattr(codex_queue.subprocess, "run", run)
    assert codex_queue.queue_notice("codex", SESSION, "notice") == {"status": "invalid-socket"}
    endpoint = tmp_path / "desktop.sock"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(endpoint))
        result = codex_queue.queue_notice("codex", SESSION, "notice", socket_path=endpoint)
    assert result == {"status": "queue-accepted", "resume_requested": True, "stderr_present": True}
    assert len(calls) == 1 and calls[0][-3:] == ["--remote", f"unix://{endpoint}", "--resume"]
