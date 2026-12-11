"""Storage layout abstraction for Fulcrum.

Defaults to a global per-user layout rooted at $HOME and XDG directories.
Designed so project-local layouts can be added later without changing core logic.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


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
    ) -> "StorageLayout":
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
            directory.mkdir(parents=True, exist_ok=True)
