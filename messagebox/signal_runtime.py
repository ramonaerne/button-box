"""Signal receive loop for MSGBOX_TRANSPORT=signal (run by messagebox.voicepoll).

One subscription to the local signal-cli daemon delivers messages as they
arrive. Audio and video from authorized chats are queued exactly like wacli
media; viewed receipts for this box's voice notes become listened notices.
signal-cli downloads attachments before it emits a message; every received
attachment file is deleted once handled, so nothing accumulates on the SD card.
"""

from __future__ import annotations

import os
import socket
import time

from messagebox import signal_client, sound_pack, voicepoll
from messagebox.listened_receipts import ReceiptStore, load_listener_profiles
from messagebox.runtime_paths import CONTACTS_FILE, STATE_DIR

HEARTBEAT_S = 3
RECONNECT_MAX_S = 60
LISTENED_DIR = STATE_DIR / "listened-receipts"
LISTENED_FALLBACK_WAV = os.environ.get(
    "MSGBOX_LISTENED_FALLBACK_WAV", str(sound_pack.voice_path("listened", "jessica")),
)
# 0 turns off "Your message was heard!" announcements; the phone's 🎧 is unaffected.
LISTENED_NOTICES = os.environ.get("MSGBOX_LISTENED_NOTICES", "1") != "0"


class _Lines:
    """Line reader that survives socket timeouts without losing buffered data."""

    def __init__(self, connection):
        self.connection = connection
        self.buffer = bytearray()

    def readline(self, limit):
        while b"\n" not in self.buffer:
            if len(self.buffer) > limit:
                return bytes(self.buffer)
            chunk = self.connection.recv(65536)
            if not chunk:
                line, self.buffer = bytes(self.buffer), bytearray()
                return line
            self.buffer.extend(chunk)
        line, _, rest = bytes(self.buffer).partition(b"\n")
        self.buffer = bytearray(rest)
        return line + b"\n"


def _envelope(document):
    if not isinstance(document, dict) or document.get("method") != "receive":
        return None
    params = document.get("params")
    if not isinstance(params, dict):
        return None
    # Manual receive mode wraps each message in a subscription result.
    payload = params.get("result") if "subscription" in params else params
    envelope = payload.get("envelope") if isinstance(payload, dict) else None
    return envelope if isinstance(envelope, dict) else None


def _media_type(attachment):
    content_type = attachment.get("contentType") if isinstance(attachment, dict) else None
    if not isinstance(content_type, str):
        return None
    kind = content_type.split("/", 1)[0].strip().lower()
    return kind if kind in voicepoll.PLAYABLE_MEDIA_TYPES else None


def _remove_attachments(attachments, directory):
    for attachment in attachments:
        path = signal_client.attachment_path(
            attachment.get("id") if isinstance(attachment, dict) else None, directory
        )
        if path:
            voicepoll.safe_unlink(path)


def handle_receipt(envelope, sender, store, *, profiles_path=CONTACTS_FILE):
    receipt = envelope.get("receiptMessage")
    if (not LISTENED_NOTICES or not isinstance(receipt, dict)
            or receipt.get("isViewed") is not True):
        return 0
    queued = 0
    for timestamp in receipt.get("timestamps") or []:
        if type(timestamp) is not int:
            continue
        message_id = str(timestamp)
        chat = store.tracked_chat(message_id)
        # In a direct chat only that person can have played the note.
        if not chat or (chat.endswith("@signal") and chat != sender):
            continue
        notices = store.ingest_played(
            {"EventType": "receipt", "Type": "played", "Chat": chat,
             "Sender": sender, "MessageIDs": [message_id]},
            load_listener_profiles(profiles_path),
            LISTENED_FALLBACK_WAV,
        )
        for notice in notices:
            voicepoll.log_event(type="listen_receipt", listener=notice.listener_name,
                                whatsapp_id=notice.whatsapp_id)
        queued += len(notices)
    return queued


def handle_message(envelope, sender, seen, *, attachments_dir=signal_client.ATTACHMENTS_DIR,
                   authorizations=None, queue=voicepoll.queue_message):
    """Queue the first playable attachment of an authorized message."""
    data = envelope.get("dataMessage")
    if not isinstance(data, dict):
        return False
    attachments = [item for item in data.get("attachments") or [] if isinstance(item, dict)]
    try:
        timestamp = data.get("timestamp", envelope.get("timestamp"))
        playable = next((item for item in attachments if _media_type(item)), None)
        if type(timestamp) is not int or playable is None:
            return False
        group = data.get("groupInfo")
        try:
            chat = (signal_client.group_jid(group.get("groupId"))
                    if isinstance(group, dict) else sender)
        except ValueError:
            return False
        message = {
            "ChatJID": chat,
            "MsgID": str(timestamp),
            "SenderJID": sender,
            "SenderName": envelope.get("sourceName"),
            "MediaType": _media_type(playable),
            "Timestamp": timestamp,
        }
        if authorizations is None:
            authorizations = voicepoll.load_contact_authorizations()
        if not voicepoll.message_is_authorized(message, authorizations):
            return False
        key = f"signal:{sender}:{timestamp}"
        if key in seen:
            return False
        path = signal_client.attachment_path(playable.get("id"), attachments_dir)
        if not path or not os.path.isfile(path):
            voicepoll.log_event(type="receive_skipped", msgid=message["MsgID"],
                                reason="attachment missing")
            return False
        seen.add(key)
        voicepoll.save_seen(seen)
        try:
            queued_path, duration = queue(message, path)
        except voicepoll.MediaRejected as exc:
            voicepoll.log_event(type="receive_skipped", msgid=message["MsgID"], reason=str(exc))
            return False
        except Exception:
            # The server already handed the message over; there is no redelivery.
            voicepoll.log_event(type="receive_failed", msgid=message["MsgID"],
                                reason="queue failure")
            return False
        voicepoll.log_event(
            type="received",
            chat=chat,
            sender=message["SenderName"],
            sender_jid=sender,
            msgid=message["MsgID"],
            file=os.path.basename(queued_path),
            dur=duration,
        )
        print("QUEUED Signal media", flush=True)
        return True
    finally:
        _remove_attachments(attachments, attachments_dir)


def handle(document, seen, own, store):
    envelope = _envelope(document)
    if envelope is None:
        return
    try:
        sender = signal_client.person_jid(envelope.get("sourceUuid"))
    except ValueError:
        data = envelope.get("dataMessage")
        if isinstance(data, dict):
            _remove_attachments([a for a in data.get("attachments") or [] if isinstance(a, dict)],
                                signal_client.ATTACHMENTS_DIR)
        return
    if sender == own:
        return
    handle_receipt(envelope, sender, store)
    handle_message(envelope, sender, seen)


def run(*, sleep=time.sleep):
    from messagebox.software import local_ready

    seen = voicepoll.load_seen()
    store = ReceiptStore(str(LISTENED_DIR))
    print(f"messagebox Signal receiver up: seen={len(seen)}", flush=True)
    backoff = 1
    while True:
        try:
            selector, own = signal_client.account()
            with signal_client.connect(timeout=HEARTBEAT_S) as connection:
                lines = _Lines(connection)
                connection.settimeout(signal_client.CALL_TIMEOUT_S)
                signal_client.request(connection, lines, "subscribeReceive", {"account": selector})
                connection.settimeout(HEARTBEAT_S)
                backoff = 1
                while True:
                    local_ready("heartbeat")
                    try:
                        document = signal_client.read_message(lines)
                    except socket.timeout:
                        continue
                    if document is None:
                        raise signal_client.SignalError("daemon_closed")
                    try:
                        handle(document, seen, own, store)
                    except Exception as exc:
                        print(f"Signal message error: {type(exc).__name__}", flush=True)
        except signal_client.SignalError as exc:
            print(f"Signal receiver waiting: {exc.code}", flush=True)
        except OSError as exc:
            print(f"Signal receiver waiting: {type(exc).__name__}", flush=True)
        sleep(backoff)
        backoff = min(RECONNECT_MAX_S, backoff * 2)
