"""Owner-only permissions for coordination state."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from fulcrum.core.handoff import create_handoff, get_handoff, update_handoff
from fulcrum.core.identity import detect_runtime
from fulcrum.core.inbox import ack_message, send_message
from fulcrum.storage import StorageLayout


def test_private_state_under_standard_umask(tmp_path: Path) -> None:
    layout = StorageLayout.resolve(home=tmp_path)
    previous = os.umask(0o022)
    try:
        box = layout.inbox_dir / "agy" / "receiver"
        box.mkdir(parents=True)
        legacy = box / "legacy.json"
        legacy.write_text('{"message_id":"legacy","acked":false}', encoding="utf-8")
        assert stat.S_IMODE(box.stat().st_mode) == 0o755
        assert stat.S_IMODE(legacy.stat().st_mode) == 0o644

        handoff = create_handoff(layout, "Private task")
        record = Path(handoff["_file"])
        record.chmod(0o644)
        update_handoff(layout, handoff["id"], note="Local state")
        assert get_handoff(layout, handoff["id"])["notes"][0]["text"] == "Local state"
        sender = detect_runtime(explicit_as="codex:sender")
        env, _ = send_message(layout, sender=sender, to="agy:receiver", body="Local message")
        ack_message(layout, runtime="agy", session_id="receiver", message_id="legacy")
    finally:
        os.umask(previous)

    for path in (layout.config_dir, layout.state_dir, layout.handoffs_dir, layout.inbox_dir, box.parent, box):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    for path in (record, layout.handoffs_dir / "index.json", legacy, box / f"{env['message_id']}.json"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
