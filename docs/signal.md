# Signal transport

A box can use Signal instead of WhatsApp. It becomes a **linked device** of
an existing Signal account (like Signal Desktop), using
[signal-cli](https://github.com/AsamK/signal-cli). WhatsApp (`wacli`) and Cloud
boxes are unaffected: the messenger is fixed per box in `/etc/messagebox/env`.

Status: implemented and unit-tested; the signal-cli protocol was checked on a
laptop (2026-12-02) and the box was verified on a two-button Zero 2 W
(2026-12-26). See [Hardware check](#hardware-check) for what is still open.

## How it differs from WhatsApp

| | WhatsApp (`wacli`) | Signal (`signal-cli`) |
| --- | --- | --- |
| Linking | 8-character code typed on the phone | QR code scanned by the phone, or a `sgnl://linkdevice` link sent to and opened on the phone |
| Logout rule | phone offline ~14 days | phone offline 30 days; the box itself inactive 45 days |
| Receiving | `wacli sync` + poller | one subscription to the signal-cli daemon, attachments delivered with the message |
| Voice note format sent | Ogg/Opus | AAC in MP4 (`.m4a`), sent with signal-cli's voice-note flag |
| "Played" for the sender | 🎧 reaction | 🎧 reaction (same) |
| Listened notices on the box | WhatsApp "played" receipts via webhook | Signal "viewed" receipts (only if the listener has read receipts on; off with `MSGBOX_LISTENED_NOTICES=0`) |
| Whoosh after a send | after wacli accepted the send | at approval, once the outbox holds it; the outbox retries the send (~10 s on a Zero 2 W) |
| "Recording…" while recording | yes | none (Signal has no recording indicator) |

## Install

Signal needs Java 25 (`openjdk-25-jre-headless` from Debian trixie), the pinned
signal-cli release, and an arm64 build of signal-cli's native crypto library.
signal-cli ships that library for x86_64 only. The install script takes the
aarch64 build of the exact matching version from
[exquo/signal-libs-build](https://github.com/exquo/signal-libs-build), which the
signal-cli wiki links to. It is a third-party binary, so the script refuses it
unless its SHA-256 matches the pinned value. All downloads are checksum-pinned
in `scripts/install/signal-cli.sh`.

1. Install the box as usual (`scripts/setup.sh`).
2. Set the messenger and rerun setup, which then also installs signal-cli:

   ```sh
   sudo sed -i 's/^MSGBOX_TRANSPORT=.*/MSGBOX_TRANSPORT=signal/' /etc/messagebox/env
   ./scripts/setup.sh
   ```

   `./scripts/install/signal-cli.sh` can also be run on its own.
3. `messagebox-signal.service` runs the signal-cli daemon in setup and runtime
   alike. Account keys live in `/var/lib/messagebox/signal-cli` (`messagebox`
   only, mode 0700). Never copy that directory off the box or into logs. The
   daemon listens only on `/run/messagebox-signal/socket`.

The service caps the Java heap at 192 MB for 512 MB boards. If it runs out of
memory, raise `-Xmx` with a drop-in:

```sh
sudo systemctl edit messagebox-signal.service
# [Service]
# Environment="JAVA_OPTS=-Xmx256m -Xss512k -XX:+UseSerialGC -XX:TieredStopAtLevel=1"
```

## Link the box

Open the setup page (or the dashboard). The "Link Signal" step shows
**Show Signal link**, then a QR code and the link as text.

- **Phone nearby:** in Signal on the phone, open Settings → Linked devices →
  Link new device and scan the QR code.
- **Phone elsewhere:** copy the link, send it to that phone through another
  channel and open it there. Whether opening a link (rather than scanning)
  starts Signal's link screen depends on the Signal app version; if it does not,
  photograph the QR code and scan the photo from a second screen.

The link expires after **2 minutes**, so send it only to someone holding the
phone. An approval after that fails silently on the phone (no error, no new
device): press **Show Signal link** again. Treat the link like a password while it is
valid: anyone who opens it with their own Signal app could link the box to
*their* account. It cannot give access to yours. The box never logs it.

After linking, the box lists your Signal groups first, then contacts (up to 10).
signal-cli gives no "most recent" order, so add people missing from the list by
phone number; the box looks the number up on Signal.

## Switch an existing box from WhatsApp

Recipients and button bindings are WhatsApp chat IDs, which a Signal box
refuses to send to. Clear them before switching:

```sh
sudo messageboxctl stop
sudo rm -f /var/lib/messagebox/state/contacts.json \
  /var/lib/messagebox/state/recipient-onboarding.json
sudo sed -i 's/^MSGBOX_TRANSPORT=.*/MSGBOX_TRANSPORT=signal/' /etc/messagebox/env
./scripts/setup.sh
```

Then reopen setup (on a channel box: the [full reset](channel-box.md#setup-and-changes)
gesture), link Signal and bind the buttons again. The old WhatsApp link is not
removed; unlink "Button Box" in WhatsApp on the phone if you no longer need it.

## Unlinking and logout

"Link a different account" unregisters the box and deletes its local Signal
data. Also remove "Button Box" under Linked devices on the phone; only the phone
can remove a linked device from the account.

On channel boxes `messagebox-relink-watch.timer` asks the daemon every 5
minutes. Two clear "not linked" answers in a row (the phone removed the box, or
Signal unlinked it after 30 days without the phone) reopen setup on the current
Wi-Fi, as for WhatsApp. A daemon that is down counts as unknown, never as logged out.
signal-cli checks the account with the server when it starts. Without network
(router still booting, or the reset gesture switching to the hotspot) it runs on
without the account and never retries. The box then reports "not loaded", also
unknown, and the service's start check fails so systemd restarts the daemon
every 30 s until the account loads. A device removed on the phone is marked
unregistered on disk and still counts as logged out.

## Chat IDs

`contacts.json` stores Signal chats as `<ACI UUID>@signal` (people) and
`<64 hex characters>@signal.group` (the 32-byte group ID, hex encoded). The
shared validation accepts both formats on every box. Routing stays fail-closed:
a Signal box marks a job for a WhatsApp chat as failed and never sends it, and
wacli refuses Signal IDs.

## Checked on a laptop

signal-cli 0.14.10 on x86_64, driven through the box's own client code
(2026-12-02, direct chat with one Android phone):

- Linking by opening the link on the phone; the link lives 2 minutes.
- A received voice note arrives as `audio/aac` with `isVoiceNote`, is already
  stored under its attachment `id` (which includes the extension), and converts
  into the play queue.
- 🎧 reaction, an `.m4a` voice note sent from the box, and the delivered, read
  and viewed receipts for it; the viewed receipt matches the sent message ID.
- Removing the device on the phone: signal-cli drops the account, so
  `logged_out` reports true and the relink watch sees "not authenticated".

## Hardware check

Verified on a two-button Zero 2 W (Debian trixie, 415 MB RAM) on 2026-12-26:

- Install: Java 25 and the pinned arm64 libsignal load; the daemon starts.
- Linking by scanning the QR code from the setup page, then choosing chats
  and Finish setup.
- Receiving and playing a voice note in a group, on both buttons; the sender
  sees the 🎧 reaction.
- Sending from both buttons, including discard by a press during review.
- Listened notices from Signal "viewed" receipts.
- Recipient refresh.

Memory is the limit: with signal-cli and the box services running, about
300 MB sits in zram swap. Each ffmpeg start then takes seconds, so the pause
between releasing the button and the review is about 2 to 5 s (the mic filter
run), and a group send takes about 10 s (hence the whoosh at approval). A
128 MB heap did not help noticeably.

Still open:

- A green-hold reset keeps the Signal link.
- Unlink from the box ("Link a different account").
- iPhone senders.
