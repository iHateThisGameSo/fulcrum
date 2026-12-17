# Client capabilities in Fulcrum 0.3

[Quickstart](../README.md) · [Signed messaging](session-bus.md) · [Notifications](notify.md)

## Choose how to resume a task

The core runs on Linux and macOS. A handoff stays on the machine where you created it. A client needs access to those files, a configured MCP connection, or a handoff you choose to share.

| Client | How to continue |
| --- | --- |
| Claude Code, Codex CLI, Gemini CLI, Antigravity CLI | Preview a launch with `fulcrum handoff resume H-001 --target codex --dry-run`. Supported targets include `claude`, `codex`, `gemini` and `agy`. |
| Codex app and MCP clients | Generate configuration with `fulcrum mcp config codex` or `fulcrum mcp config json`. Review it before adding the server to the client. |
| Claude, ChatGPT or Gemini in a browser | Use `fulcrum bridge --gui all` for instructions and `fulcrum handoff resume H-001 --copy` for the task. Review the clipboard before sharing it. |
| Grok Bot with a local shell | Run `fulcrum handoff new "Review invoices" --runtime grok:example` to label a handoff. The label does not authenticate the session. |
| MuseGadget | Use the optional [Mewie command](mewie.md) for the signed inbox. It does not launch a handoff. |

## Signed bus and wake support (simulated vs live status)

The Linux broker authenticates enrolled peers. Routes verified only with synthetic test adapters remain marked `limited` until proven end-to-end against live endpoints. Run `fulcrum events routes` to inspect per-route mode (`legacy`, `observe`, or `active`) and live verification status.

| Destination | Setup | Simulated CI | Live status | What a sender can expect |
| --- | --- | --- | --- | --- |
| Local Codex | Native startup hook and verified terminal | Verified | Partial (idle/busy queue acceptance separated from native turn) | Busy sessions stay queued instead of blind-replaying. Check `ack-receipt` separately. |
| Remote Codex | Explicit authorized remote endpoint | Verified (fail-closed queue) | Limited (no live durable host route in bundle) | Fails closed to persistent queue; never starts a substitute local daemon. |
| Antigravity desktop | Native startup hook and broker-only GUI adapter | Verified | Partial (adapter forwarding proven) | Forwarded notices do not imply native turn start or reply. |
| Antigravity CLI | Separate CLI enrollment and endpoint | Verified (isolated queue) | Limited (no live CLI endpoint bundled) | Keeps CLI separate from GUI and never redirects to the GUI sidecar. |
| Grok Bot | Bind original conversation and HMAC webhook | Verified (micro-batch HMAC) | Limited (webhook HTTP 200 distinct from wake) | HTTP 200 confirms webhook receipt only; deterministic monitor remains active for pending work. |
| Mewie | Separate Linux account and restricted socket | Verified (pull-only queue) | Partial (pull on request) | Reads when called; never reprovisions or opens serial devices. |

Other clients can still use the core handoff, lock and unsigned inbox interfaces. Broadcasts and self-messages queue silently.

## Diagnose configuration drift

1. Run `fulcrum doctor --probe` to inspect installed CLI capabilities.
2. Preview proposed changes with `fulcrum heal --dry-run`. Review conflicts with existing client policy files.
3. Apply approved repairs with `fulcrum heal`. Check the backups under `~/.local/state/fulcrum/backups/` and the receipt in `~/.local/state/fulcrum/heal-log.jsonl`.

For nonstandard paths, use `~/.config/fulcrum/adapters.json` to override bridge files, conflict files, MCP config paths or executable names.
