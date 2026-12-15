# Fulcrum 0.2.0

- Resolve handoffs by ID or topic across the CLI and MCP. Ambiguous requests return choices.
- Add an optional Linux broker with Ed25519 signatures, direct replies, signed receipts, revocation, delivery tracing and bounded retries.
- Support Codex and Antigravity session enrollment and previously paired Grok Bot conversations.
- Add the opt-in Mewie adapter for a separate MuseGadget account, with a restricted socket and local signing.

## Transport limits

| Client | Delivery and wake behavior |
| --- | --- |
| Codex local | Queue acceptance is distinct from a started turn. |
| Codex remote | No automatic routing to a durable host. |
| Antigravity desktop | Requires the configured local notification adapter. |
| Antigravity CLI | Enrollment works. No CLI wake adapter is bundled. |
| Grok Bot | Requires binding and a configured webhook for notification. Automatic startup is unverified. |
| Mewie | Reads when called. No automatic wake. |

Broadcasts queue silently. Use signed receipts to confirm handling. The broker assumes cooperative local processes. See the [session bus](docs/session-bus.md) and [Mewie](docs/mewie.md) guides for installation and trust boundaries.
