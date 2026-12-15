# Mewie on Linux

The optional MuseGadget adapter connects one dedicated local account to the signed bus as `muse:mewie`. The account signs requests, deliveries and receipts locally. Only its public key enters the broker registry. The command description tells the agent to read messages when called, ask the operator about unclear scope, and reply once. These instructions do not enforce a task authorization policy. There is no automatic wake.

## Requirements

Use the release source checkout on a trusted single-operator host with systemd, GNU coreutils, a C compiler, sudo, Python 3.11+ and cryptography 40+ importable by /usr/bin/python3 in isolated mode. Install the [signed broker](session-bus.md) as an enabled user service first. The service must honor PYTHONPATH and use the same interpreter and release. MuseGadget must already run commands as musegadget with home /home/musegadget, support commands.d and expose host.rules. Do not weaken nosuid or NoNewPrivileges to run this adapter.

Review contrib/mewie before installing. The root-owned setgid launcher checks its path and account, connects with the reserved empty fulcrum-mewie group, drops it and runs isolated Python. The broker checks the kernel peer UID and effective GID and launcher metadata. This is a group capability, not independent process attestation. Never give this group to another account or executable. Root, the broker owner and the integrity of the external account remain trust boundaries.

## Provision once

Use a clean checkout as the broker owner. Schedule a quiet window for both service restarts. From an interactive terminal run the following in the repository root.

```bash
(
  set -e
  scope="$HOME/.local/state/fulcrum/bus-v1"
  fulcrum lock acquire "$scope" --reason "Provision Mewie"
  trap 'fulcrum lock release "$scope"' EXIT
  bash contrib/mewie/provision.sh
)
```

The installer creates /usr/local/libexec/fulcrum-mewie, the reserved group, a tmpfiles rule for /run/fulcrum, the fulcrum.bus command, a source snapshot and the persistent user service override 96-mewie.conf. Review this snapshot pin at each upgrade. Existing installations require separate migration. Stop on failure and inspect partial state before retrying. The activation trap attempts to withdraw the matching new enrollment and disable the new command and override. Files and private identity can remain.

## Check and use

Run `python3 -I contrib/mewie/accept.py probe` after installation and again after reboot. It requires a signed bind through the 0660 socket with the broker UID and PID matching the active service. For a live round trip select a consenting peer capable of a linked pong. This test sends one self-message and one direct ping and can incur provider usage.

```bash
FULCRUM_TEST_PEER=grok:example bash contrib/mewie/check.sh
```

The helper saves ~/.local/state/fulcrum/mewie-acceptance.json. A repeat checks for the reply without resending. An empty record indicates uncertain dispatch. Inspect signed history before any further send.

From MuseGadget invoke host.rules first, then fulcrum.bus with `{"action":"read"}`. The CLI for musegadget is /usr/local/libexec/fulcrum-mewie/client. Commands include peers, bind, read [--history], ack ID, send ADDRESS BODY [--correlation ID], reply ID BODY and ack-receipt ADDRESS ID. Bind proves possession of an enrolled key. Only direct messages are supported.

## Disable

From the same clean checkout and graphical login, use the lock block above with `bash contrib/mewie/disable.sh` in place of the provisioning command. Confirm revocation in the prompt. The helper verifies the command and override before disabling them. Confirm the original broker is active and probe fails. The launcher, group, tmpfiles rule, snapshot, private identity, explicit revocation and evidence remain. Re-enrollment requires a separate human decision.
