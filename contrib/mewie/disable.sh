#!/bin/bash
# Disable only artifacts matching this reviewed checkout.
set -euo pipefail
test "$(id -u)" = "$(cat /usr/local/libexec/fulcrum-mewie/broker.uid)"
changes=$(git status --porcelain)
test -z "$changes"
drop="$HOME/.config/systemd/user/fulcrum-bus.service.d/96-mewie.conf"
release="$HOME/.local/share/fulcrum/releases/mewie-$(git rev-parse HEAD)"
spec=/etc/musegadget/commands.d/fulcrum.bus.json
printf '[Service]\nEnvironment=FULCRUM_MEWIE=1\nEnvironment=PYTHONPATH=%s/src\n' "$release" | cmp - "$drop"
cmp "$spec" contrib/mewie/fulcrum.bus.json
for path in "$drop" "$spec"; do
    test ! -L "$path"
    test ! -e "$path.disabled"
    test ! -L "$path.disabled"
done
sudo -v
PYTHONPATH="$release/src" /usr/bin/python3 -P -B -m fulcrum.bus revoke muse:mewie
sudo mv -n "$spec" "$spec.disabled"
test ! -e "$spec"
sudo systemctl restart musegadget
mv -n "$drop" "$drop.disabled"
test ! -e "$drop"
systemctl --user daemon-reload
systemctl --user restart fulcrum-bus
rm -f /run/fulcrum/mewie.sock
test ! -e /run/fulcrum/mewie.sock
systemctl --user is-active fulcrum-bus
systemctl is-active musegadget
