#!/bin/bash
# Run from the reviewed worktree as the broker owner under fulcrum lock.
set -euo pipefail
umask 077
test "$(id -u)" -ne 0
test "$(id -u)" != "$(id -u musegadget)"
grep -Eq '^NoNewPrivs:[[:space:]]+0$' /proc/self/status
options=$(findmnt -n -o VFS-OPTIONS -T /usr/local)
case ",$options," in
    *,nosuid,*|*,ro,*|*,noexec,*) echo "Unsupported /usr/local mount"; exit 1 ;;
esac
test "$(systemctl show musegadget -p NoNewPrivileges --value)" = no
test -d /etc/musegadget/commands.d
test "$(id -u musegadget)" -ne 0
test "$(pwd -P)" = "$(git rev-parse --show-toplevel)"
changes=$(git status --porcelain)
test -z "$changes"
systemctl --user is-active --quiet fulcrum-bus
systemctl is-active --quiet musegadget
base=/usr/local/libexec/fulcrum-mewie
spec=/etc/musegadget/commands.d/fulcrum.bus.json
rule=/etc/tmpfiles.d/fulcrum-mewie.conf
drop="$HOME/.config/systemd/user/fulcrum-bus.service.d/96-mewie.conf"
runtime="$XDG_RUNTIME_DIR/systemd/user/fulcrum-bus.service.d"
systemctl --user is-enabled --quiet fulcrum-bus
PYTHONPATH="$PWD/src" /usr/bin/python3 -P -B -c '
from fulcrum.bus import Bus, StorageLayout, MEWIE
bus = Bus(StorageLayout.resolve())
if MEWIE in bus.read_registry() or MEWIE in bus.revoked_addresses():
    raise SystemExit("Pre-existing Mewie identity or revocation")
'
release="$HOME/.local/share/fulcrum/releases/mewie-$(git rev-parse HEAD)"
for path in "$base" "$spec" "$rule" /run/fulcrum "$drop" "$drop.disabled" "$runtime/96-mewie.conf" "$spec.disabled" "$release"; do
    if test -e "$path" || test -L "$path"; then echo "Already present: $path"; exit 1; fi
done
if getent group fulcrum-mewie >/dev/null; then echo "Group already exists"; exit 1; fi
/usr/bin/python3 -I -c 'from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey as K; assert hasattr(K, "private_bytes_raw")'
build=$(mktemp -d)
trap 'rm -f "$build/client" "$build/rule"; rmdir "$build"' EXIT
/usr/bin/cc -Wall -Wextra -Werror -O2 -U_FORTIFY_SOURCE -D_FORTIFY_SOURCE=3 -fstack-protector-strong -Wl,-z,relro,-z,now -o "$build/client" contrib/mewie/client.c
echo "d /run/fulcrum 2710 $(id -u) fulcrum-mewie -" > "$build/rule"
sha256sum "$build/client" contrib/mewie/{client.c,client.py,fulcrum.bus.json}
sudo -v
sudo -H -u musegadget -- /usr/bin/test -d /home/musegadget
sudo groupadd --system fulcrum-mewie
sudo install -d -o root -g root -m 0755 "$base"
id -u | sudo install -o root -g root -m 0644 /dev/stdin "$base/broker.uid"
sudo install -o root -g fulcrum-mewie -m 2755 "$build/client" "$base/client"
sudo install -o root -g root -m 0644 contrib/mewie/client.py "$base/client.py"
sudo install -o root -g root -m 0644 "$build/rule" "$rule"
sudo systemd-tmpfiles --create "$rule"
public=$(cd / && sudo -H -u musegadget -- /usr/bin/python3 -I "$base/client.py" init)
mkdir -p "$release"
git archive HEAD src/fulcrum | tar -x -C "$release"
mkdir -p "$(dirname "$drop")"
set -C
printf '[Service]\nEnvironment=FULCRUM_MEWIE=1\nEnvironment=PYTHONPATH=%s/src\n' "$release" > "$drop"
rollback() {
    trap - ERR
    PYTHONPATH="$release/src" /usr/bin/python3 -P -B -c '
import json, sys
from fulcrum.bus import Bus, MEWIE, StorageLayout
bus = Bus(StorageLayout.resolve())
with bus.layout.transaction(bus.root):
    if bus.read_registry().get(MEWIE) == json.loads(sys.argv[1])["public"]:
        bus.change(MEWIE, remove=True)
' "$public" || echo "Check Mewie enrollment manually" >&2
    if test -f "$spec" && cmp -s "$spec" contrib/mewie/fulcrum.bus.json; then
        sudo mv -n "$spec" "$spec.disabled"
        sudo systemctl restart musegadget || echo "Check MuseGadget service" >&2
    fi
    mv -n "$drop" "$drop.disabled"
    systemctl --user daemon-reload
    systemctl --user restart fulcrum-bus
    echo "Mewie activation failed. Check enrollment and provisioning before retrying." >&2
    exit 1
}
trap rollback ERR
systemctl --user daemon-reload
systemctl --user restart fulcrum-bus
for i in {1..50}; do
    if test -S /run/fulcrum/mewie.sock; then break; fi
    sleep 0.1
done
test -S /run/fulcrum/mewie.sock
PYTHONPATH="$release/src" /usr/bin/python3 -P -B -c '
import json, sys
from fulcrum.bus import Bus, StorageLayout
from fulcrum.mewie import credentials
credentials()
Bus(StorageLayout.resolve()).enroll_mewie(json.loads(sys.argv[1])["public"])
' "$public"
python3 -I contrib/mewie/accept.py probe
sudo install -o root -g root -m 0644 contrib/mewie/fulcrum.bus.json "$spec"
sudo systemctl restart musegadget
systemctl is-active musegadget
systemctl --user is-active fulcrum-bus
sudo stat -c '%U %G %a %n' /run/fulcrum/mewie.sock /home/musegadget/.local/state/fulcrum/mewie.ed25519
trap - ERR
