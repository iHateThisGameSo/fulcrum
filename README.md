# Fulcrum

Lightweight, self-healing multi-provider coordination for AI coding agents across **CLI** and **GUI** clients (**Claude**, **Codex / ChatGPT**, and **Gemini / Antigravity**).

## Version 0.2.0

The optional Linux [session bus](docs/session-bus.md) adds signed deliveries, linked replies, receipts and delivery tracing. The [Mewie adapter](docs/mewie.md) keeps the external account's signing key outside the broker. See [release notes](CHANGELOG.md) for supported transports and limits.

## Why Fulcrum?

Switching between providers mid-task or running two agents in parallel on the same repository usually breaks down in four ways:

1. **Fragmented rules:** every tool expects its own instruction file (`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, Custom Instructions) and they drift apart.
2. **Lost context on provider switch:** moving from Codex to Gemini or Claude forces you to re-explain goals, decisions, and repository state.
3. **Concurrent write collisions:** two agents editing the same repository or shared file step on each other.
4. **Upstream churn:** agent CLIs and desktop apps constantly change config paths and flags.

Fulcrum solves these with **one small, locked `~/AGENTS.md`**, **file-based handoffs and locks (Python 3.10+)**, **three thin interfaces over one core (CLI, stdio MCP server, and clipboard/prompt bridge)**, and **self-healing diagnostics (`fulcrum doctor --heal`)**.

## Core quickstart (Linux and macOS)

From a checkout of the revision you intend to use:

```bash
pipx install .
fulcrum init
fulcrum doctor
```

On Linux, install `pipx install ".[bus]"` from that checkout for the optional signed messaging and session enrollment commands. See the [conversation bus guide](docs/session-bus.md) for Linux requirements and the [notifier guide](docs/notify.md) for the available wake adapters and their receipts.

### 1. Switch providers mid-task without losing context

```bash
# In Codex or Claude Code:
fulcrum handoff new "Refactor auth middleware" \
  --repo . \
  --goal "Move JWT verification to shared guard" \
  --next "Update middleware tests and run pytest"

# Continue in Gemini, Claude, Codex, or paste into any web/desktop GUI:
fulcrum handoff resume H-001 --copy
fulcrum handoff resume H-001 --target gemini
fulcrum handoff resume continua H 1
fulcrum handoff resume "continua o handoff de auth middleware"
fulcrum handoff resolve "auth middleware" --json
```

In a connected agent, say “continua H 1” or “continua o handoff de auth middleware”. The MCP `handoff_resume` tool accepts the phrase directly. Topic lookup considers open handoff titles, ignores case and accents, and asks you to choose by ID if several titles match. At significant checkpoints the packet suggests an update for you to approve.

### 2. Run multiple agents in parallel safely

```bash
# Real mutual exclusion via flock (auto-releases if the owning process dies):
fulcrum lock exec ./repo --reason "apply migration" -- pytest -q

# Durable cross-agent messaging (no daemon, payloads treated strictly as data):
fulcrum inbox send --to gemini:sess-42 --body "PR #12 ready for review"
fulcrum inbox read --session gemini:sess-42 --unread
```

### 3. Connect GUI clients (Claude Desktop, Codex Desktop, Antigravity, ChatGPT)

```bash
# Generate MCP server config for JSON-based clients or Codex TOML:
fulcrum mcp config json
fulcrum mcp config codex

# Or generate copy-ready instruction snippets for web GUIs (Projects, Custom Instructions, Gems):
fulcrum bridge --gui
```

### 4. Self-heal after upstream app updates

```bash
fulcrum heal --dry-run
fulcrum heal
```

If a vendor changes a bridge path or binary name before a new Fulcrum release, patch `~/.config/fulcrum/adapters.json` and re-run `fulcrum heal`.

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
