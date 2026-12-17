# Fulcrum

[![Linux CI](https://github.com/persiopucci/fulcrum/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/persiopucci/fulcrum/actions/workflows/ci.yml)  [**Download v0.4.0**](https://github.com/persiopucci/fulcrum/releases/tag/v0.4.0) · [Supported clients](docs/clients-matrix.md) · [Release notes](CHANGELOG.md) · [Apache 2.0](LICENSE)

**Pick up a coding task in another agent without reconstructing the conversation.** Fulcrum saves the goal, decisions, blockers and next step as local Markdown. You can resume by topic, share a handoff through MCP, or paste it into a web chat.

## Try a handoff

Install the [released wheel](https://github.com/persiopucci/fulcrum/releases/tag/v0.4.0) with Python 3.10+ on Linux or macOS. The core uses the Python standard library. The example uses [pipx](https://pipx.pypa.io/stable/) to keep the command in its own environment.

```bash
pipx install https://github.com/persiopucci/fulcrum/releases/download/v0.4.0/fulcrum_agents-0.4.0-py3-none-any.whl
fulcrum --version
```

**1. Leave a concrete next step** in the first terminal.

```bash
fulcrum handoff new "Fix duplicate invoices" \
  --goal "Make retries safe" \
  --next "Test two deliveries of the same event"
```

**2. Resume by topic** in a second terminal on the same account.

```bash
fulcrum handoff resume "duplicate invoices"
```

On a fresh workspace, the prompt includes this excerpt.

```text
# Resume Handoff H-001: Fix duplicate invoices

## Goal
Make retries safe

## Next Concrete Step
Test two deliveries of the same event
```

**3. Choose where to continue.** The default command prints the prompt. Add `--copy` to use the clipboard or preview a launch with `--target codex --dry-run`. If the target CLI is missing, Fulcrum prints the prompt instead. If several open titles match, select an ID from `fulcrum handoff list`.

## What else can I do?

| Task | Start here |
| --- | --- |
| Keep two agents from editing the same checkout | `fulcrum lock exec . --reason "Run migrations" -- pytest -q` |
| Connect an MCP client | `fulcrum mcp config json` or `fulcrum mcp config codex` |
| Prepare instructions for a browser chat | `fulcrum bridge --gui all` |
| Check local policy and client configuration | `fulcrum doctor` |
| Preview repairs before applying them | `fulcrum heal --dry-run` |
| Inspect event-driven dispatch metrics and route modes | `fulcrum events dispatch-metrics` and `fulcrum events routes` |
| Control optional local message triage (`off` by default) | `fulcrum triage status`, `fulcrum triage set-mode observe`, and `fulcrum triage suggestions` |

Locks coordinate processes that use the same Fulcrum scope. For shared rules, review your existing files before running `fulcrum init`. It creates policy and bridge files in your home directory and makes `AGENTS.md` read-only by default. The handoff example works without initialization. On an uninitialized account, `doctor` and the repair preview can report missing policy files.

## Signed messaging on Linux

The optional [session bus](docs/session-bus.md) adds a local broker, Ed25519 signatures and linked replies. The standard `fulcrum inbox` remains available for unsigned messages. Choose the signed bus when the receiving agent needs to verify who sent a request.

| I want to… | Guide |
| --- | --- |
| Enroll a session, send a request and verify its receipt | [Conversation bus](docs/session-bus.md) |
| See which clients can start a turn automatically | [Client capabilities](docs/clients-matrix.md) |
| Configure batched Grok alerts or diagnose a failed notification | [Notifier](docs/notify.md) |
| Connect MuseGadget as **Mewie** with its own Linux account and signing key | [Mewie setup and rollback](docs/mewie.md) |

A stored message, a queued notification and a signed acknowledgment are separate events. Mewie reads messages when called. Remote Codex routing and an Antigravity CLI wake adapter are outside this release.

## Where does my data go?

By default, handoffs live in `~/.local/state/fulcrum/handoffs/`. The bus keeps its registry and signing material under `~/.local/state/fulcrum/bus-v1/`. Keep these directories private. Review handoffs and traces before sharing them. Optional launchers and notification adapters can send data to the clients and services you configure.

[Contributing and running the checks](CONTRIBUTING.md) · [Source archive](https://github.com/persiopucci/fulcrum/archive/refs/tags/v0.4.0.tar.gz)
