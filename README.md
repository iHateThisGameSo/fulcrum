# Fulcrum

Lightweight, self-healing multi-provider coordination for AI coding agents across **CLI** and **GUI** clients (**Claude**, **Codex / ChatGPT**, and **Gemini / Antigravity**).

## Why Fulcrum?

Switching between providers mid-task or running two agents in parallel on the same repository usually breaks down in four ways:

1. **Fragmented rules:** every tool wants its own instruction file (`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, Custom Instructions) and they drift apart.
2. **Lost context on provider switch:** moving from Codex to Gemini or Claude forces you to re-explain goals, decisions, and repository state.
3. **Concurrent write collisions:** two agents editing the same repo or shared file step on each other.
4. **Upstream churn:** agent CLIs and desktop apps constantly change config paths and flags.

Fulcrum solves these with **one small, locked `~/AGENTS.md`**, **file-based primitives (zero daemons, zero databases, Python 3.10+ stdlib)**, and **self-healing diagnostics (`fulcrum doctor --heal`)**.

## Quickstart (Linux & macOS)

```bash
pipx install fulcrum-agents   # or: uv tool install fulcrum-agents
fulcrum init
fulcrum doctor
```

If an upstream app update breaks a bridge, changes permissions, or leaves stale locks behind:

```bash
fulcrum heal --dry-run
fulcrum heal
```

For web/desktop GUIs without shell access (ChatGPT, Claude Desktop/Web, Gemini Gems):

```bash
fulcrum bridge --gui
```

To guard shared writes when running multiple agents in parallel:

```bash
fulcrum lock exec ./repo --reason "apply migration" -- pytest -q
```

## Roadmap (v0.1.0)

- [x] **Phase 1:** Global `AGENTS.md` + `AGENTS_LEARNINGS.md` templates, declarative self-healing adapters (`adapters.json` override + live CLI probing), `init` / `doctor` / `heal` / `policy` / `bridge`, and real `flock` scope locks (`lock acquire|release|exec|status`).
- [ ] **Phase 2:** Cross-provider handoffs (`handoff new|update|list|show|resume` for CLI & clipboard/prompt) and durable cross-agent messaging (`inbox send|read|ack|reply`) with process-tree runtime identity.
- [ ] **Phase 3:** Zero-dependency stdio MCP server (`fulcrum mcp`) for GUI clients (Claude Desktop, Codex Desktop, Antigravity, ChatGPT Desktop).

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
