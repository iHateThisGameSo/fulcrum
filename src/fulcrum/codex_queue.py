"""Request a Codex queue operation without interpreting it as a started turn."""

import os
from pathlib import Path
import re
import subprocess

UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)


def queue_notice(executable, session_id, text, *, socket_path=None, timeout=15):
    if not UUID.fullmatch(session_id):
        return {"status": "invalid-session"}
    command = [str(Path(executable).expanduser()), "queue", "--thread", session_id, "--message", text]
    resume = os.environ.get("FULCRUM_CODEX_RESUME") == "1"
    if resume and not socket_path:
        return {"status": "invalid-socket"}
    if socket_path:
        endpoint = Path(socket_path).expanduser()
        if not endpoint.is_absolute():
            return {"status": "invalid-socket"}
        if not endpoint.is_socket():
            return {"status": "socket-unavailable"}
        command.extend(("--remote", f"unix://{endpoint}"))
        if resume:
            command.append("--resume")
    # A CPU-sized runtime can exhaust the broker's task budget before queueing.
    environment = os.environ.copy()
    environment.setdefault("TOKIO_WORKER_THREADS", "2")
    try:
        run = subprocess.run(
            command, check=False, timeout=timeout, env=environment,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
    except subprocess.TimeoutExpired:
        return {"status": "timeout"}
    except OSError:
        return {"status": "launcher-unavailable"}
    if run.returncode == 0:
        result = {"status": "queue-accepted"}
        if resume:
            # Exit zero can include a failed resume. Never retry an accepted queue operation.
            result.update(resume_requested=True, stderr_present=bool(run.stderr))
        return result
    # Map only a known diagnostic. Never persist CLI output, paths or session contents.
    missing = b"no rollout found for thread id" in (run.stderr or b"").lower()
    return {"status": "session-unresolved" if missing else "queue-rejected", "exit_code": run.returncode}
