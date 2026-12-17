# Fulcrum inbox notifier

[Client capabilities](clients-matrix.md) · [Conversation bus](session-bus.md)

The notifier checks for unread messages every 60 seconds when its systemd user timer is enabled. It does not invoke a model directly. A notification can start work in another service.

## Choose one installation

- **Package or pipx**. The package includes `fulcrum-notify`. Check its location with `command -v fulcrum-notify`. Review the [service](../contrib/systemd/fulcrum-notify.service) and [timer](../contrib/systemd/fulcrum-notify.timer) before installing them in your user systemd directory. Match the service executable to the installed path.
- **Standalone checkout**. From a clean Git checkout, run `bash contrib/install-notify.sh`. It installs the committed revision and refuses existing launchers, release directories and unit files. Use `--enable` only after reviewing the configuration.

## Inspect before enabling

Configure `~/.config/fulcrum/notify.json` using the [available settings](../src/fulcrum/notify.py). Keep receiver details and signing material outside the repository.

```bash
fulcrum-notify --status
fulcrum-notify --dry-run
```

Status includes unread counts and pending recipients excluded by `grok_names`. Dry-run can create the state directory and lock file. It skips delivery and leaves the notification ledger unchanged. After installing and reviewing both units, run `systemctl --user daemon-reload` and `systemctl --user enable --now fulcrum-notify.timer`. Inspect logs with `journalctl --user -u fulcrum-notify`.

## Delivery behavior

Each cycle reads `<state>/inbox/<runtime>/<session>/*.json` read-only, resolving paths through `StorageLayout` (`FULCRUM_STATE_DIR`, `FULCRUM_CONFIG_DIR`, `XDG_STATE_HOME`, `XDG_CONFIG_HOME`, or `FULCRUM_HOME`). It announces only active addresses enrolled in the session bus registry (`bus-v1/peers.json` minus `session-revocations.json` and `session-policy.json` revocations, read-only; `recipients=all` ignores the registry). Envelope signatures are not verified: the notifier announces that mail exists, and the recipient verifies it with `fulcrum-bus read`. Each message id is announced once, recorded in `<notify-state>/state.json` under a file lock. Self-sent, acked and expired messages are skipped. One optional reminder is sent for a message still unread after `reminder_seconds` (6 h, `0` disables it).

- `grok:<name>`: enrolled Grok addresses are eligible by default. Set `grok_names` to a list to restrict dispatch further. Configure an HTTPS `webhook_url` for your receiver before dispatching Grok notifications. Messages stay queued while no receiver is configured. Check `fulcrum-notify --status` after upgrades. A false `webhook_configured` with a positive `grok_due` means the receiver is missing. Configure it in private host settings before starting the timer. The notifier sends one signed HTTPS POST per cycle with every Grok recipient batched (`{"source":"fulcrum-notify","messages":[...]}`). Header `X-Fulcrum-Signature: t=<unix>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">`, key from `secret_file` (default `~/.config/fulcrum/grok-webhook.secret`, never logged). Each POST costs a routine run, so nothing is posted when nothing is new. The notifier does not follow redirects. An ambiguous outcome remains visible for reconciliation.
- `codex:<uuid>`: `codex queue --thread <uuid> --message ...`, the call the session bus uses. It never creates a session. Non-UUID boxes are logged and skipped. Set `FULCRUM_CODEX_SOCKET` or the notifier setting `codex_socket` to use an existing Desktop-owned Unix endpoint. The queue acceptance log does not attest that a turn started.
- `agy:<uuid>`: broker-owned messages are handled by the broker so the Antigravity sidecar can verify the caller. The notifier only logs legacy Antigravity messages. The former `agy_wake` and `agy_socket` notifier settings no longer select an adapter. Configure the broker with `FULCRUM_AGY_SOCKET`.
- The notifier skips queued broadcasts, self-addressed messages, legacy quiet messages, broker-owned wakes, and any route currently set to `active` in `bus-v1/dispatch.sqlite3` (`excluded_by_active_events`), preventing duplicate alerts during per-route cutover to `fulcrum-events`. For signed direct Codex and Antigravity wakes, inspect the broker receipt with `fulcrum-bus wake-status MESSAGE_ID`. Legacy messages use `agent_grace_seconds` (600) and `agent_cooldown_seconds` (1800) to batch pending notifications by address. `preview_chars` controls how much of each body goes to the Grok webhook. The default of `0` sends no body preview.
- First run: unread messages older than `fresh_seconds` (2 h) are only seeded, newer ones are announced.

To request resumption on an existing Desktop-owned endpoint, first verify that the installed CLI supports `codex queue --resume`. Configure an absolute Unix socket with `FULCRUM_CODEX_SOCKET` (or `codex_socket`) and explicitly set `FULCRUM_CODEX_RESUME=1`. This mode refuses to fall back to a default daemon. The notifier records `codex_queue` dispatch metadata (including `resume_requested` and `stderr_present` when present) without storing diagnostic text or message bodies. Check for a matching turn and a signed reply separately. Never replay an accepted message based on a warning alone.

## Bounded recovery

HTTP 429 and failures proven to precede sending allow at most three attempts per notification ID, with 30 and 60 seconds of backoff before the next eligible cycle. A failed queue call, an ambiguous network outcome (including HTTP 5xx), or an interrupted dispatch stops automatic replay. Inspect `fulcrum-notify --status` for `failures`. Check the queue and recipient receipt before running `fulcrum-notify --retry ID` under the state lock to rearm only that item for the next cycle. Never rearm a delivered message. New IDs remain eligible and the monitor never acknowledges mail.
