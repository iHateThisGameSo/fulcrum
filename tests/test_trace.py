import json
import socket
from fulcrum.bus import Bus
from fulcrum.storage import StorageLayout
from fulcrum.trace import rows


def test_empty_has_no_side_effects(tmp_path):
    assert rows(StorageLayout.resolve(home=tmp_path)) == []
    assert not list(tmp_path.iterdir())


def test_read_only_trace(tmp_path):
    layout = StorageLayout.resolve(home=tmp_path)
    b = Bus(layout)
    a, c = "codex:alpha", "grok:bravo"
    for p in (a, c):
        b.change(p)
    text = f"Ready\n{a} {socket.gethostname()} ~/private/report C:\\private\\report 12345678-1234-1234-1234-123456789abc \033[1m"
    mid = b.send(a, c, text, "topic")["delivered"][c]
    b.read(c, ack=mid)
    b.send(c, a, "Response", "other")

    def snapshot():
        return {
            p: (p.stat().st_mtime_ns, p.read_bytes())
            for p in layout.inbox_dir.rglob("*.json")
        }

    before = snapshot()
    first, second = rows(layout)
    assert first.startswith(first[:20] + " | codex -> grok | bus.v1 | Ready")
    assert second.endswith(" | grok -> codex | bus.v1 | Response")
    assert not any(
        value in first
        for value in (
            "alpha",
            socket.gethostname(),
            "private",
            "12345678",
            "\n",
            "\033",
            mid,
        )
    )
    assert rows(layout, "topic") == rows(layout, ids=[mid]) == [first]
    assert snapshot() == before
    path = layout.inbox_dir / "grok" / "bravo" / (mid + ".json")
    data = json.loads(path.read_text())
    data["body"] = "modified"
    path.write_text(json.dumps(data))
    assert rows(layout) == [second]
    b.change(c, True)
    assert rows(layout) == []


def test_sensitive_and_malformed(tmp_path):
    layout = StorageLayout.resolve(home=tmp_path)
    b = Bus(layout)
    b.change("agy:one")
    b.send("agy:one", "agy:one", "Do not display this signature")
    (layout.inbox_dir / "agy" / "one" / "bad.json").write_text("{")
    (line,) = rows(layout)
    assert line.endswith("| [redacted]")


def test_relative_paths_redacted_completely(tmp_path):
    layout = StorageLayout.resolve(home=tmp_path)
    b = Bus(layout)
    b.change("agy:one")
    b.send("agy:one", "agy:one", "Inspect cliente/interno/relatorio.txt now")
    (line,) = rows(layout)
    assert line.endswith("| Inspect [redacted] now")
    assert "cliente" not in line and "relatorio" not in line
