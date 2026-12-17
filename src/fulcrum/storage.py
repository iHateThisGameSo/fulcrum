"""Storage layout abstraction for Fulcrum.

Defaults to a global per-user layout rooted at $HOME and XDG directories.
Designed so project-local layouts can be added later without changing core logic.
"""

from __future__ import annotations

import fcntl
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


def ensure_private_dir(path: Path) -> None:
    """Create a managed directory and restrict access to its owner."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.stat().st_mode & 0o777 != 0o700:
        path.chmod(0o700)


def write_private_text(path: Path, content: str) -> None:
    """Replace a state file atomically using a private, unique temporary file."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class StorageLayout:
    """Resolved filesystem paths for Fulcrum policy, config, and runtime state."""

    home: Path
    config_dir: Path
    state_dir: Path
    policy_file: Path
    learnings_file: Path
    locks_dir: Path
    handoffs_dir: Path
    inbox_dir: Path
    backups_dir: Path
    adapters_override_file: Path
    probe_cache_file: Path
    heal_log_file: Path

    @classmethod
    def resolve(
        cls,
        *,
        home: Path | None = None,
        config_dir: Path | None = None,
        state_dir: Path | None = None,
    ) -> StorageLayout:
        """Resolve paths from explicit args, environment variables, or XDG defaults."""
        resolved_home = Path(
            home or os.environ.get("FULCRUM_HOME") or Path.home()
        ).expanduser()

        if config_dir is not None:
            resolved_config = Path(config_dir).expanduser()
        elif os.environ.get("FULCRUM_CONFIG_DIR"):
            resolved_config = Path(os.environ["FULCRUM_CONFIG_DIR"]).expanduser()
        elif os.environ.get("XDG_CONFIG_HOME") and home is None and not os.environ.get("FULCRUM_HOME"):
            resolved_config = Path(os.environ["XDG_CONFIG_HOME"]).expanduser() / "fulcrum"
        else:
            resolved_config = resolved_home / ".config" / "fulcrum"

        if state_dir is not None:
            resolved_state = Path(state_dir).expanduser()
        elif os.environ.get("FULCRUM_STATE_DIR"):
            resolved_state = Path(os.environ["FULCRUM_STATE_DIR"]).expanduser()
        elif os.environ.get("XDG_STATE_HOME") and home is None and not os.environ.get("FULCRUM_HOME"):
            resolved_state = Path(os.environ["XDG_STATE_HOME"]).expanduser() / "fulcrum"
        else:
            resolved_state = resolved_home / ".local" / "state" / "fulcrum"

        return cls(
            home=resolved_home,
            config_dir=resolved_config,
            state_dir=resolved_state,
            policy_file=resolved_home / "AGENTS.md",
            learnings_file=resolved_home / "AGENTS_LEARNINGS.md",
            locks_dir=resolved_state / "locks",
            handoffs_dir=resolved_state / "handoffs",
            inbox_dir=resolved_state / "inbox",
            backups_dir=resolved_state / "backups",
            adapters_override_file=resolved_config / "adapters.json",
            probe_cache_file=resolved_state / "runtime-probe.json",
            heal_log_file=resolved_state / "heal-log.jsonl",
        )

    def ensure_dirs(self) -> None:
        """Create required Fulcrum directories with owner-only permissions for state."""
        for directory in (
            self.config_dir,
            self.state_dir,
            self.locks_dir,
            self.handoffs_dir,
            self.inbox_dir,
            self.backups_dir,
        ):
            ensure_private_dir(directory)

    @contextmanager
    def transaction(self, directory: Path) -> Iterator[None]:
        """Serialize state changes separately from user-facing scope locks."""
        self.ensure_dirs()
        # Keep the lock file in place so every process locks the same inode.
        fd = os.open(directory / ".transaction", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)
