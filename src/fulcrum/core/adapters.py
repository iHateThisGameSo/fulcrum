"""Declarative runtime adapters and live CLI capability probing.

Vendors frequently change config paths, bridge filenames, and CLI flags.
Fulcrum keeps adapter definitions declarative, allows user overrides in
`adapters.json`, and probes installed CLIs dynamically so `doctor` and `heal`
can detect and recover from upstream drift without waiting for a new release.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fulcrum.storage import StorageLayout

BRIDGE_MARKER = "<!-- fulcrum:managed-bridge -->"


@dataclass(frozen=True)
class AdapterSpec:
    """Declarative specification for one AI coding runtime (CLI or GUI)."""

    id: str
    vendor: str
    kind: str  # "cli" or "gui"
    display_name: str
    bridge_files: tuple[str, ...] = ()
    bridge_mode: str = "pointer"  # "pointer", "direct", or "snippet"
    conflict_files: tuple[str, ...] = ()
    mcp_config_paths: tuple[str, ...] = ()
    cli_binaries: tuple[str, ...] = ()
    session_env_vars: tuple[str, ...] = ()
    notes: str = ""

    def resolved_bridge_paths(self, home: Path) -> list[Path]:
        return [home / rel for rel in self.bridge_files]

    def resolved_conflict_paths(self, home: Path) -> list[Path]:
        return [home / rel for rel in self.conflict_files]

    def resolved_mcp_paths(self, home: Path) -> list[Path]:
        return [home / rel for rel in self.mcp_config_paths]


def _default_mcp_paths_claude_desktop() -> tuple[str, ...]:
    if platform.system() == "Darwin":
        return ("Library/Application Support/Claude/claude_desktop_config.json",)
    return (".config/Claude/claude_desktop_config.json",)


def _default_mcp_paths_chatgpt_desktop() -> tuple[str, ...]:
    if platform.system() == "Darwin":
        return ("Library/Application Support/ChatGPT/mcp_config.json",)
    return (".config/ChatGPT/mcp_config.json",)


def builtin_adapters() -> dict[str, AdapterSpec]:
    """Return built-in adapter specs for Anthropic, OpenAI, and Google (CLI + GUI)."""
    specs = [
        AdapterSpec(
            id="claude-code",
            vendor="anthropic",
            kind="cli",
            display_name="Claude Code",
            bridge_files=(),
            bridge_mode="direct",
            conflict_files=(".claude/CLAUDE.md", "CLAUDE.md", "CLAUDE.local.md"),
            mcp_config_paths=(".claude.json",),
            cli_binaries=("claude",),
            session_env_vars=("CLAUDE_SESSION_ID",),
            notes="Reads AGENTS.md directly unless shadowed by a CLAUDE.md file.",
        ),
        AdapterSpec(
            id="claude-desktop",
            vendor="anthropic",
            kind="gui",
            display_name="Claude Desktop / Web",
            bridge_files=(),
            bridge_mode="snippet",
            mcp_config_paths=_default_mcp_paths_claude_desktop(),
            cli_binaries=(),
            session_env_vars=(),
            notes="Uses Fulcrum MCP server in Desktop or GUI snippet in Claude Projects.",
        ),
        AdapterSpec(
            id="codex",
            vendor="openai",
            kind="cli",
            display_name="Codex CLI / App",
            bridge_files=(".codex/AGENTS.md",),
            bridge_mode="pointer",
            mcp_config_paths=(".codex/config.toml",),
            cli_binaries=("codex",),
            session_env_vars=("CODEX_SESSION_ID", "CODEX_THREAD_ID"),
            notes="Loads ~/.codex/AGENTS.md as a thin pointer to ~/AGENTS.md.",
        ),
        AdapterSpec(
            id="chatgpt-gui",
            vendor="openai",
            kind="gui",
            display_name="ChatGPT Desktop / Web",
            bridge_files=(),
            bridge_mode="snippet",
            mcp_config_paths=_default_mcp_paths_chatgpt_desktop(),
            cli_binaries=(),
            session_env_vars=(),
            notes="Uses Fulcrum MCP server where supported or GUI snippet + clipboard resume.",
        ),
        AdapterSpec(
            id="gemini-cli",
            vendor="google",
            kind="cli",
            display_name="Gemini CLI",
            bridge_files=(".gemini/GEMINI.md",),
            bridge_mode="pointer",
            mcp_config_paths=(".gemini/settings.json",),
            cli_binaries=("gemini",),
            session_env_vars=("GEMINI_SESSION_ID",),
            notes="Loads ~/.gemini/GEMINI.md as a thin pointer to ~/AGENTS.md.",
        ),
        AdapterSpec(
            id="agy",
            vendor="google",
            kind="gui",
            display_name="Antigravity (AGY)",
            bridge_files=(".gemini/config/plugins/host-agent-policy/rules/AGENTS.md",),
            bridge_mode="pointer",
            mcp_config_paths=(".gemini/config/mcp_config.json", ".gemini/antigravity/mcp_config.json"),
            cli_binaries=("agy",),
            session_env_vars=(
                "AGY_CONVERSATION_ID",
                "AGY_SESSION_ID",
                "ANTIGRAVITY_CONVERSATION_ID",
            ),
            notes="Supports both AGY IDE/Desktop and CLI; shared desktop host declares unverified identity.",
        ),
    ]
    return {spec.id: spec for spec in specs}


def load_adapters(layout: StorageLayout) -> dict[str, AdapterSpec]:
    """Load built-in adapters merged with any user overrides in `adapters.json`."""
    adapters = builtin_adapters()
    override_file = layout.adapters_override_file
    if not override_file.exists():
        return adapters

    try:
        raw = json.loads(override_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return adapters

    if not isinstance(raw, dict):
        return adapters

    for adapter_id, patch in raw.items():
        if not isinstance(patch, dict):
            continue
        base = adapters.get(adapter_id)
        data: dict[str, Any] = asdict(base) if base else {
            "id": adapter_id,
            "vendor": patch.get("vendor", "custom"),
            "kind": patch.get("kind", "cli"),
            "display_name": patch.get("display_name", adapter_id),
            "bridge_files": (),
            "bridge_mode": "pointer",
            "conflict_files": (),
            "mcp_config_paths": (),
            "cli_binaries": (),
            "session_env_vars": (),
            "notes": "",
        }
        for key, value in patch.items():
            if key in ("bridge_files", "conflict_files", "mcp_config_paths", "cli_binaries", "session_env_vars"):
                if isinstance(value, list):
                    data[key] = tuple(str(v) for v in value)
            elif key in data:
                data[key] = value
        data["id"] = adapter_id
        adapters[adapter_id] = AdapterSpec(**data)
    return adapters


def _run_probe_cmd(args: list[str], timeout: float = 3.0) -> tuple[int, str]:
    """Run a read-only probe command (`--version` or `--help`) safely."""
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env={**os.environ, "NO_COLOR": "1", "PAGER": "cat"},
        )
        output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        return proc.returncode, output.strip()
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""


def probe_cli_binary(binary: str, timeout: float = 3.0) -> dict[str, Any]:
    """Probe one installed CLI binary for path, version, and observed flags."""
    resolved = shutil.which(binary)
    if not resolved:
        return {"binary": binary, "installed": False}

    rc_ver, ver_out = _run_probe_cmd([resolved, "--version"], timeout=timeout)
    version_line = ver_out.splitlines()[0].strip() if ver_out else ""

    rc_help, help_out = _run_probe_cmd([resolved, "--help"], timeout=timeout)
    flags: dict[str, bool] = {}
    if rc_help == 0 and help_out:
        for flag in ("--print", "-p", "--prompt", "--resume", "--model", "--mcp", "--json"):
            flags[flag] = flag in help_out

    return {
        "binary": binary,
        "installed": True,
        "path": resolved,
        "version": version_line if rc_ver == 0 else "",
        "flags": flags,
        "probed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def probe_all_runtimes(
    layout: StorageLayout,
    *,
    write_cache: bool = True,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Probe all adapter CLI binaries and optionally persist `runtime-probe.json`."""
    adapters = load_adapters(layout)
    results: dict[str, Any] = {
        "schema_version": 1,
        "os": platform.system().lower(),
        "probed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "runtimes": {},
    }
    for adapter_id, spec in adapters.items():
        if not spec.cli_binaries:
            continue
        chosen: dict[str, Any] = {"binary": spec.cli_binaries[0], "installed": False}
        for binary in spec.cli_binaries:
            probed = probe_cli_binary(binary, timeout=timeout)
            if probed.get("installed"):
                chosen = probed
                break
        results["runtimes"][adapter_id] = chosen

    if write_cache:
        layout.ensure_dirs()
        tmp = layout.probe_cache_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(results, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, layout.probe_cache_file)
    return results


def load_probe_cache(layout: StorageLayout) -> dict[str, Any] | None:
    """Load cached runtime probe results if present and valid JSON."""
    if not layout.probe_cache_file.exists():
        return None
    try:
        data = json.loads(layout.probe_cache_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None
