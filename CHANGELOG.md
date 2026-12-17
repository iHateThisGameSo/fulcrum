# Fulcrum 0.3.0

- Add SQLite WAL event-driven dispatch engine (`fulcrum.events`, `fulcrum.events_store`, `fulcrum.events_adapters`, and `fulcrum.broker_events`) with persist-before-signal guarantees, seven explicit lifecycle states, atomic per-route leases, FIFO conversation ordering, round-robin fairness, and zero-blind-resend `uncertain` reconciliation.
- Wire `Router`, `WakeQueue`, `fulcrum-notify`, and the out-of-process `fulcrum-events` worker (`contrib/systemd/fulcrum-events.service`) for zero-overlap per-route cutover (`legacy`, `observe`, and `active`), Stripe-style `X-Fulcrum-Signature` (`t=<unix>,v1=<hmac>`) Grok micro-batches, and signed inbox reconciliation.
- Support `--limit` and `--after` cursor pagination in `fulcrum-bus read` while preserving `v0.2.x` signed envelope and receipt formats.
- Add `fulcrum events dispatch-metrics`, `routes`, `set-mode`, and `revert` commands for read-only telemetry and per-route rollback.

# Fulcrum 0.2.1

- Preserve signed `bus.v1` envelopes and historical acknowledgments during `fulcrum heal` while reporting planned unsigned inbox pruning in `--dry-run`.
- Enforce a strict monotonic external signing deadline in Mewie, collect external signatures outside the broker and inbox locks, and revalidate peers and state before committing.
- Harden `fulcrum-notify` against malformed envelope timestamps, mismatched `message_id` filenames, interrupted revocations, XDG/config path overrides, and first-cycle or `--retry` locking races.
- Reject empty or malformed `ack` IDs, validate non-object `SessionStart` inputs, isolate `WakeQueue.recover()` failures per peer, align broker process detection with Node-hosted Codex, double-fork scope lock watchdogs, and harden `client.c`, `trace.py`, `sidecar_gate.py`, and core-only wheel CLI errors.
- Bound MCP `stdio` header lines (`8 KiB`) and frame bodies (`16 MiB`), detect truncated EOF frames, preserve framed `-32700` parse errors, and configure `[tool.ruff]` (`py310`) checks.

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
