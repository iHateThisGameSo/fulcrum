# Client Compatibility Matrix (CLI & GUI)

Fulcrum exposes one core library (`fulcrum.core`) through three thin surfaces so every major coding agent works without duplicating rules or locking you into a single vendor.

## Supported Clients (v0.1, Linux & macOS)

| Vendor | Client | Surface | Global Rules Bridge | Handoff & Resume | Scope Lock (`flock`) | Cross-Agent Inbox | Known Limits |
|---|---|---|---|---|---|---|---|
| **Anthropic** | Claude Code (CLI / IDE) | CLI (`fulcrum`) | Reads `~/AGENTS.md` directly | `fulcrum handoff new\|update\|resume` | `fulcrum lock acquire\|exec\|release` | `fulcrum inbox` + `CLAUDE_SESSION_ID` | Any `CLAUDE.md` in the directory or ancestor can shadow `AGENTS.md`; `fulcrum doctor` detects conflicts |
| **Anthropic** | Claude Desktop (GUI) | MCP (`fulcrum mcp serve`) | `policy_read` MCP tool or Project Instructions | `handoff_*` MCP tools | `lock_*` MCP tools | `inbox_*` MCP tools | Requires adding `fulcrum mcp config json` to `claude_desktop_config.json` |
| **Anthropic** | Claude Web (GUI) | Prompt & Clipboard | `fulcrum bridge --gui claude` in Project Instructions | `fulcrum handoff resume <ID> --copy` | User/CLI side | User/CLI side | Web UI has no local filesystem or stdio MCP access |
| **OpenAI** | Codex CLI / Codex App | CLI (`fulcrum`) + optional MCP | `~/.codex/AGENTS.md` pointer bridge | `fulcrum handoff` or `--target codex` | `fulcrum lock` | `fulcrum inbox` + `CODEX_SESSION_ID` / `CODEX_THREAD_ID` | MCP config uses TOML (`fulcrum mcp config codex`) |
| **OpenAI** | ChatGPT Desktop / Web (GUI) | MCP (where enabled) or Prompt/Clipboard | `fulcrum bridge --gui chatgpt` in Custom Instructions / Project | `fulcrum handoff resume <ID> --copy` or MCP | MCP or CLI side | MCP or CLI side | Web UI relies on clipboard/prompt packets |
| **Google** | Gemini CLI | CLI (`fulcrum`) | `~/.gemini/GEMINI.md` pointer bridge | `fulcrum handoff` or `--target gemini` | `fulcrum lock` | `fulcrum inbox` + `GEMINI_SESSION_ID` | No native push wake-up transport; cooperative inbox polling |
| **Google** | Antigravity (AGY IDE / CLI) | CLI + MCP (`fulcrum mcp serve`) | `~/.gemini/config/plugins/host-agent-policy/rules/AGENTS.md` pointer bridge | `fulcrum handoff` / MCP / `--copy` | `fulcrum lock` / MCP | `fulcrum inbox` + `AGY_CONVERSATION_ID` | Shared desktop `language_server` host marks identity as `shared_host=true`, `verified=false` |
| **xAI** | Grok Bot (desktop assistant running shell commands) | CLI (`fulcrum`) | Reads `~/AGENTS.md` via the host | `fulcrum handoff --runtime grok:<name>` | `fulcrum lock` | `fulcrum inbox` + `GROK_SESSION_ID` or `--as grok:<name>` | All assistants share one `grok-bot` host process, so detected identity is `shared_host=true`, `verified=false`; pass `--as` explicitly |
| **Google** | Gemini Web / Gems (GUI) | Prompt & Clipboard | `fulcrum bridge --gui gemini` | `fulcrum handoff resume <ID> --copy` | User/CLI side | User/CLI side | Web UI relies on clipboard/prompt packets |

## Self-Healing When Clients Change

Upstream tools frequently rename config files, move MCP paths, or alter CLI flags. Fulcrum handles this in three layers:

1. **Live CLI Probing:** `fulcrum heal` (and `fulcrum doctor --probe`) probes installed binaries (`claude`, `codex`, `gemini`, `agy`) and caches observed versions and flags in `~/.local/state/fulcrum/runtime-probe.json`.
2. **User Adapter Overrides:** Create or edit `~/.config/fulcrum/adapters.json` to override any client's `bridge_files`, `conflict_files`, `mcp_config_paths`, or `cli_binaries` immediately without waiting for a new Fulcrum release.
3. **Safe Recovery:** `fulcrum heal` backs up modified files to `~/.local/state/fulcrum/backups/`, writes an audit receipt to `~/.local/state/fulcrum/heal-log.jsonl`, and never deletes unmanaged user files or conflicting `CLAUDE.md` files automatically.
