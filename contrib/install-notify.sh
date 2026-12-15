#!/usr/bin/env bash
# Install fulcrum-notify for the current user from the committed tree (no pip, stdlib only).
# Usage: contrib/install-notify.sh [--enable]
set -euo pipefail
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
bin="$HOME/.local/bin/fulcrum-notify"
if [[ -e "$bin" || -L "$bin" ]]; then echo "Already exists: $bin" >&2; exit 1; fi
sha="$(git -C "$repo" rev-parse HEAD)"
rel="$HOME/.local/share/fulcrum/releases/notify-$sha"
umask 077
units="$HOME/.config/systemd/user"
for target in "$rel" "$units/fulcrum-notify.service" "$units/fulcrum-notify.timer"; do
  if [[ -e "$target" || -L "$target" ]]; then
    echo "Already exists: $target" >&2
    exit 1
  fi
done
mkdir -p "$HOME/.local/share/fulcrum/releases" "$HOME/.local/bin" "$units"
mkdir "$rel"
git -C "$repo" archive "$sha" src | tar -x -C "$rel"
set -C
cat > "$bin" <<EOF
#!/bin/bash
set -eu
export PYTHONPATH="$rel/src"
cd /
exec python3 -m fulcrum.notify "\$@"
EOF
chmod 755 "$bin"
for unit in fulcrum-notify.service fulcrum-notify.timer; do
  cat "$repo/contrib/systemd/$unit" > "$units/$unit"
done
systemctl --user daemon-reload
if [ "${1:-}" = "--enable" ]; then systemctl --user enable --now fulcrum-notify.timer; fi
echo "installed $rel"
