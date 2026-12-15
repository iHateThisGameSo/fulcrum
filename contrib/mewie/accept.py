"""Run as the broker owner under the bus lock. One ping only, then verify separately."""

import grp
import json
import os
import stat
from pathlib import Path
import subprocess
import sys

CLIENT = "/usr/local/libexec/fulcrum-mewie/client"
ME = "muse:mewie"


def run(*args):
    return json.loads(subprocess.check_output(
        ["sudo", "-H", "-u", "musegadget", "--", CLIENT, *args], cwd="/"))


def require(condition):
    if not condition:
        raise SystemExit("Acceptance failed or pending. Do not resend.")


SOCKET = Path("/run/fulcrum/mewie.sock")


def probe():
    subprocess.run(["systemctl", "--user", "is-active", "--quiet", "fulcrum-bus"], check=True)
    pid = int(subprocess.check_output(["systemctl", "--user", "show", "fulcrum-bus",
                                       "-p", "MainPID", "--value"]))
    info = SOCKET.lstat()
    require(pid > 1 and info.st_mode == stat.S_IFSOCK | 0o660)
    require(info.st_uid == os.getuid() and info.st_gid == grp.getgrnam("fulcrum-mewie").gr_gid)
    result = run("probe")
    require(result == dict(bound=ME, pid=pid, uid=info.st_uid))
    require(SOCKET.lstat().st_ino == info.st_ino)
    evidence = dict(socket=str(SOCKET), inode=info.st_ino, mode="0660", gid=info.st_gid, **result)
    print(json.dumps(evidence), flush=True)
    return evidence


def main(state, mode):
    if mode == "probe":
        probe()
    elif mode == "ping":
        require(not state.exists())
        evidence = probe()
        peer = os.environ.get("FULCRUM_TEST_PEER")
        peers = run("peers")
        require(peer and peer != ME and peer in peers and ME in peers and run("bind") == {"bound": ME})
        mid = run("send", ME, "Mewie acceptance")["delivered"][ME]
        require(any(m["message_id"] == mid and m["from"]["address"] == ME for m in run("read")))
        require(run("ack", mid) == {"acked": mid})
        require(run("ack-receipt", ME, mid)["receipt"]["message_id"] == mid)
        with state.open("x") as out:
            ping = run("send", peer, "Ping. Please reply once with pong via fulcrum-bus reply and ack.")
            record = dict(peer=peer, listener=evidence, peers=len(peers), self_ack=mid, ping=ping["delivered"][peer],
                          correlation=ping["correlation"])
            json.dump(record, out)
            print(json.dumps(record))
    elif mode == "verify":
        record = json.loads(state.read_text())
        matches = [m for m in run("read", "--history") if (
            m["from"]["address"] == record["peer"] and m["to"] == ME
            and m.get("in_reply_to") == record["ping"]
            and m["correlation_id"] == record["correlation"]
            and m["body"].strip().casefold() == "pong")]
        require(len(matches) == 1)
        mid = matches[0]["message_id"]
        require(run("ack", mid) == {"acked": mid})
        require(run("ack-receipt", ME, mid)["receipt"]["sender"] == record["peer"])
        print(json.dumps(dict(**record, pong_ack=mid)))
    else:
        raise SystemExit("Use probe, ping or verify")


if __name__ == "__main__":
    main(Path.home() / ".local/state/fulcrum/mewie-acceptance.json", sys.argv[1])
