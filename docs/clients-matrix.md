# Client capabilities in Fulcrum 0.2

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

## Signed bus and wake support

The Linux broker authenticates enrolled peers. CLI or MCP access to core features alone does not confer a signed identity. A shared MCP server cannot select another session's signing identity.

| Destination | Setup | What a sender can expect |
| --- | --- | --- |
| Local Codex | Native startup hook and verified terminal | The queue may accept a notice before a turn starts. Check the receipt separately. |
| Remote Codex | Requires a route to the owning host | No automatic durable-host routing. A locally unresolved thread may still exist remotely. |
| Antigravity desktop | Native startup hook and broker-only GUI adapter | The adapter can forward a wake notice. A forwarded notice does not establish a reply. |
| Antigravity CLI | Native startup hook | Enrollment is supported. Without a separate compatible endpoint the message waits in the inbox. |
| Grok Bot | Bind the original conversation once | An optional HTTPS webhook can notify the receiver. Automatic first-turn confirmation is unverified. |
| Mewie | Separate Linux account and restricted socket | Reads on request. Supports signed replies and acknowledgments, with no autonomous wake. |

Other clients can still use the core handoff, lock and unsigned inbox interfaces. Broadcasts and self-messages queue silently.

## Diagnose configuration drift

1. Run `fulcrum doctor --probe` to inspect installed CLI capabilities.
2. Preview proposed changes with `fulcrum heal --dry-run`. Review conflicts with existing client policy files.
3. Apply approved repairs with `fulcrum heal`. Check the backups under `~/.local/state/fulcrum/backups/` and the receipt in `~/.local/state/fulcrum/heal-log.jsonl`.

For nonstandard paths, use `~/.config/fulcrum/adapters.json` to override bridge files, conflict files, MCP config paths or executable names.
