"""Route-specific dispatch adapters and capabilities matrix for Fulcrum v0.3.0."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import ssl
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

VALID_ROUTES: tuple[str, ...] = (
    "codex_local",
    "codex_remote",
    "agy_gui",
    "agy_cli",
    "grok",
    "muse_mewie",
)


def route_for_address(address: str, *, is_remote: bool = False, agy_mode: str = "gui") -> str:
    """Resolve canonical Fulcrum route name for a target session address."""
    runtime = address.split(":", 1)[0].strip().lower()
    if runtime == "codex":
        return "codex_remote" if is_remote else "codex_local"
    if runtime == "agy":
        return "agy_cli" if agy_mode == "cli" else "agy_gui"
    if runtime == "grok":
        return "grok"
    if runtime == "muse":
        return "muse_mewie"
    return "codex_local"

AdapterOutcome = Literal[
    "accepted",
    "native_started",
    "pre_send_failed",
    "ambiguous_outcome",
    "refused",
    "unavailable",
]


@dataclass(frozen=True)
class DispatchTarget:
    """Minimal post-persistence dispatch metadata passed to adapters."""

    message_id: str
    recipient: str
    route: str
    event_type: str
    sender: str
    correlation_id: str
    hop: int
    created_at_epoch: float
    expires_at_epoch: float


@dataclass(frozen=True)
class AdapterResult:
    """Explicit outcome returned by a route adapter."""

    outcome: AdapterOutcome
    reason: str = ""
    external_id: str | None = None
    batch_ms: float = 0.0
    network_ms: float = 0.0
    native_started_at: float | None = None


class RouteAdapter(Protocol):
    """Protocol implemented by deterministic per-route notification adapters."""

    route_name: str

    def dispatch(
        self,
        item: DispatchTarget,
        batch: Sequence[DispatchTarget] | None = None,
    ) -> AdapterResult: ...

    def probe_status(self, item: DispatchTarget) -> AdapterOutcome | None: ...


class CodexDesktopAdapter:
    """Local Codex Desktop route distinguishing busy sessions from native turn starts."""

    route_name = "codex_local"

    def __init__(
        self,
        session_probe: Callable[[str], str] | None = None,
        submitter: Callable[[DispatchTarget], AdapterResult] | None = None,
    ) -> None:
        self._session_probe = session_probe
        self._submitter = submitter

    def dispatch(
        self,
        item: DispatchTarget,
        batch: Sequence[DispatchTarget] | None = None,
    ) -> AdapterResult:
        if self._session_probe is not None:
            state = self._session_probe(item.recipient)
            if state == "busy":
                return AdapterResult(outcome="unavailable", reason="session_busy")
            if state not in ("idle", "unknown"):
                return AdapterResult(outcome="unavailable", reason=f"session_{state}")
        if self._submitter is None:
            return AdapterResult(outcome="unavailable", reason="no_codex_desktop_adapter")
        return self._submitter(item)

    def probe_status(self, item: DispatchTarget) -> AdapterOutcome | None:
        if self._session_probe is None:
            return None
        state = self._session_probe(item.recipient)
        return "accepted" if state in ("idle", "busy") else None


class CodexRemoteAdapter:
    """Remote durable Codex route: fails closed unless an explicit endpoint is configured."""

    route_name = "codex_remote"

    def __init__(
        self,
        authorized_endpoint: str | None = None,
        submitter: Callable[[str, DispatchTarget], AdapterResult] | None = None,
    ) -> None:
        self._endpoint = authorized_endpoint.strip() if authorized_endpoint else ""
        self._submitter = submitter

    def dispatch(
        self,
        item: DispatchTarget,
        batch: Sequence[DispatchTarget] | None = None,
    ) -> AdapterResult:
        if not self._endpoint or self._submitter is None:
            # Never substitute a local daemon for an unauthorized or missing remote route.
            return AdapterResult(outcome="unavailable", reason="no_authorized_remote_endpoint")
        return self._submitter(self._endpoint, item)

    def probe_status(self, item: DispatchTarget) -> AdapterOutcome | None:
        return None


class AgyGuiAdapter:
    """Antigravity GUI route forwarding to the local UI sidecar without assuming reply."""

    route_name = "agy_gui"

    def __init__(
        self,
        socket_exists: Callable[[], bool] | None = None,
        forwarder: Callable[[DispatchTarget], AdapterResult] | None = None,
    ) -> None:
        self._socket_exists = socket_exists
        self._forwarder = forwarder

    def dispatch(
        self,
        item: DispatchTarget,
        batch: Sequence[DispatchTarget] | None = None,
    ) -> AdapterResult:
        if self._socket_exists is not None and not self._socket_exists():
            return AdapterResult(outcome="unavailable", reason="agy_sidecar_socket_missing")
        if self._forwarder is None:
            return AdapterResult(outcome="unavailable", reason="no_agy_gui_forwarder")
        return self._forwarder(item)

    def probe_status(self, item: DispatchTarget) -> AdapterOutcome | None:
        if self._socket_exists is not None and not self._socket_exists():
            return "unavailable"
        return None


class AgyCliAdapter:
    """Antigravity CLI route: keeps separate enrollment and never redirects to GUI."""

    route_name = "agy_cli"

    def __init__(
        self,
        cli_endpoint: str | None = None,
        sender: Callable[[str, DispatchTarget], AdapterResult] | None = None,
    ) -> None:
        self._endpoint = cli_endpoint.strip() if cli_endpoint else ""
        self._sender = sender

    def dispatch(
        self,
        item: DispatchTarget,
        batch: Sequence[DispatchTarget] | None = None,
    ) -> AdapterResult:
        if not self._endpoint or self._sender is None:
            return AdapterResult(outcome="unavailable", reason="no_cli_endpoint_inbox_only")
        return self._sender(self._endpoint, item)

    def probe_status(self, item: DispatchTarget) -> AdapterOutcome | None:
        return None


class GrokWebhookAdapter:
    """Event-driven Grok webhook route with bounded micro-batching and HMAC signing."""

    route_name = "grok"

    def __init__(
        self,
        host: str = "",
        port: int = 443,
        path: str = "/webhook",
        *,
        use_tls: bool = True,
        secret: bytes | None = None,
        timeout_s: float = 5.0,
        max_batch: int = 8,
        transport: Callable[[str, bytes, dict[str, str], float], int] | None = None,
    ) -> None:
        self._host = host.strip()
        self._port = int(port)
        self._path = path if path.startswith("/") else f"/{path}"
        self._use_tls = use_tls
        self._secret = secret
        self._timeout_s = max(0.2, float(timeout_s))
        self._max_batch = max(1, min(64, int(max_batch)))
        self._transport = transport

    def dispatch(
        self,
        item: DispatchTarget,
        batch: Sequence[DispatchTarget] | None = None,
    ) -> AdapterResult:
        if not self._host and self._transport is None:
            return AdapterResult(outcome="pre_send_failed", reason="webhook_not_configured")
        if self._secret is None or len(self._secret) == 0:
            return AdapterResult(outcome="pre_send_failed", reason="webhook_secret_missing")

        t0 = time.monotonic()
        items = list(batch[: self._max_batch]) if batch else [item]
        payload = json.dumps(
            {
                "type": "fulcrum.wake.batch.v1",
                "count": len(items),
                "events": [
                    {
                        "message_id": ev.message_id,
                        "to": ev.recipient,
                        "sender": ev.sender,
                        "correlation_id": ev.correlation_id,
                        "hop": ev.hop,
                        "created_at_epoch": ev.created_at_epoch,
                        "expires_at_epoch": ev.expires_at_epoch,
                    }
                    for ev in items
                ],
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        sig = hmac.new(self._secret, payload, hashlib.sha256).hexdigest()
        headers = {
            "Content-Type": "application/json",
            "X-Fulcrum-Signature": f"sha256={sig}",
        }
        batch_ms = (time.monotonic() - t0) * 1000.0
        net_start = time.monotonic()
        try:
            if self._transport is not None:
                status = self._transport(self._path, payload, headers, self._timeout_s)
            else:
                conn_cls = http.client.HTTPSConnection if self._use_tls else http.client.HTTPConnection
                kwargs: dict[str, Any] = {"timeout": self._timeout_s}
                if self._use_tls:
                    kwargs["context"] = ssl.create_default_context()
                conn = conn_cls(self._host, self._port, **kwargs)
                try:
                    conn.request("POST", self._path, body=payload, headers=headers)
                    resp = conn.getresponse()
                    resp.read(4096)
                    status = int(resp.status)
                finally:
                    conn.close()
        except (OSError, http.client.HTTPException) as exc:
            network_ms = (time.monotonic() - net_start) * 1000.0
            return AdapterResult(
                outcome="ambiguous_outcome",
                reason=f"webhook_io_uncertain:{type(exc).__name__}",
                batch_ms=round(batch_ms, 3),
                network_ms=round(network_ms, 3),
            )

        network_ms = (time.monotonic() - net_start) * 1000.0
        if 200 <= status < 300:
            # HTTP 200 confirms webhook receipt only, never native turn start or ack.
            return AdapterResult(
                outcome="accepted",
                reason="http_2xx_webhook_accepted",
                batch_ms=round(batch_ms, 3),
                network_ms=round(network_ms, 3),
            )
        if 400 <= status < 500 and status != 429:
            return AdapterResult(
                outcome="refused",
                reason=f"http_{status}",
                batch_ms=round(batch_ms, 3),
                network_ms=round(network_ms, 3),
            )
        return AdapterResult(
            outcome="ambiguous_outcome",
            reason=f"http_{status}_uncertain",
            batch_ms=round(batch_ms, 3),
            network_ms=round(network_ms, 3),
        )

    def probe_status(self, item: DispatchTarget) -> AdapterOutcome | None:
        return None


class MewieAdapter:
    """MuseGadget Mewie route: pull-only socket with zero auto-reprovision or serial probing."""

    route_name = "muse_mewie"

    def __init__(
        self,
        socket_path: Path | None = None,
        reader_active: Callable[[], bool] | None = None,
    ) -> None:
        self._socket_path = socket_path
        self._reader_active = reader_active

    def dispatch(
        self,
        item: DispatchTarget,
        batch: Sequence[DispatchTarget] | None = None,
    ) -> AdapterResult:
        if self._socket_path is not None and not self._socket_path.exists():
            return AdapterResult(outcome="unavailable", reason="mewie_socket_absent")
        if self._reader_active is not None and self._reader_active():
            return AdapterResult(outcome="accepted", reason="mewie_reader_notified")
        return AdapterResult(outcome="unavailable", reason="mewie_pull_only_waiting")

    def probe_status(self, item: DispatchTarget) -> AdapterOutcome | None:
        if self._reader_active is not None and self._reader_active():
            return "accepted"
        return "unavailable"


def build_capabilities_matrix(
    route_modes: dict[str, str],
    simulated_proven: dict[str, bool] | None = None,
    real_proven: dict[str, bool] | None = None,
) -> list[dict[str, Any]]:
    """Return per-route capability rows keeping simulated vs real evidence separate."""
    sim = simulated_proven or {}
    real = real_proven or {}
    rows: list[dict[str, Any]] = []
    for route in VALID_ROUTES:
        is_real = bool(real.get(route, False))
        rows.append(
            {
                "route": route,
                "mode": route_modes.get(route, "legacy"),
                "simulated_verified": bool(sim.get(route, False)),
                "real_verified": is_real,
                "status": "verified" if is_real else "limited",
            }
        )
    return rows
