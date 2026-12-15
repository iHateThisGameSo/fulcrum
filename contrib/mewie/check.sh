#!/bin/bash
# Run in the operator's terminal. Keep sudo attached to the controlling TTY.
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
[[ -t 0 && -t 1 ]] || { echo "Use an interactive terminal." >&2; exit 1; }
root="$HOME/.local/state/fulcrum"
state="$root/mewie-acceptance.json"
run_locked() (
    set -e
    fulcrum lock acquire "$root/bus-v1" --reason "Mewie acceptance: $1" || exit 1
    trap 'fulcrum lock release "$root/bus-v1"' EXIT
    /usr/bin/python3 -I accept.py "$1"
)
sudo -v
if [[ ! -e "$state" && ! -L "$state" ]]; then
    run_locked ping
fi
[[ -s "$state" ]] || { echo "Uncertain dispatch. Do not resend." >&2; exit 1; }
echo "Waiting up to 180 seconds for the approved peer. No additional ping will be sent."
/usr/bin/python3 -I - "$state" <<'PY'
import json, sys, time
from pathlib import Path
state = Path(sys.argv[1])
record = json.loads(state.read_text())
inbox = state.parent / "inbox/muse/mewie"
deadline = time.monotonic() + 180
while True:
    for path in inbox.glob("*.json"):
        try:
            item = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        # This is only a wake signal. The broker verifies the signed message.
        if (isinstance(item, dict) and item.get("in_reply_to") == record["ping"]
                and item.get("correlation_id") == record["correlation"]):
            sys.exit(0)
    if time.monotonic() >= deadline:
        sys.exit("Pong pending. Run the same check later to verify only.")
    time.sleep(2)
PY
run_locked verify
