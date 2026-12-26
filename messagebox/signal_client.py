"""Signal transport boundary: JSON-RPC to the local signal-cli daemon.

The daemon (messagebox-signal.service) runs in multi-account mode on a private
UNIX socket and owns the account keys under DATA_DIR. Every caller runs as the
``messagebox`` user. Chat IDs follow contacts.py: ``<ACI>@signal`` for people
and ``<hex group id>@signal.group`` for groups. Error text from signal-cli can
contain numbers or names, so callers log only SignalError.code.
"""

from __future__ import annotations

import base64
import itertools
import json
import os
import re
import socket
import time
from pathlib import Path

from messagebox.contacts import SIGNAL_GROUP_JID, SIGNAL_PERSON_JID

SOCKET_PATH = "/run/messagebox-signal/socket"
DATA_DIR = Path("/var/lib/messagebox/signal-cli")
ATTACHMENTS_DIR = DATA_DIR / "attachments"
DEVICE_NAME = "Button Box"
CALL_TIMEOUT_S = 30
MAX_LINE_BYTES = 64 * 1024 * 1024
LINK_URI = re.compile(
    r"sgnl://linkdevice\?uuid=[A-Za-z0-9%_.~+/=-]{8,128}&pub_key=[A-Za-z0-9%_.~+/=-]{20,256}"
    r"(?:&capabilities=[a-z0-9,]{0,64})?"
)
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_ids = itertools.count(1)


class SignalError(RuntimeError):
    """A failed daemon call. ``code`` is safe to log; the message is not."""

    def __init__(self, code, message=""):
        super().__init__(message or str(code))
        self.code = code


def connect(socket_path=SOCKET_PATH, timeout=CALL_TIMEOUT_S):
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.settimeout(timeout)
    try:
        connection.connect(socket_path)
    except OSError as exc:
        connection.close()
        raise SignalError("daemon_unavailable") from exc
    return connection


def read_message(reader):
    """Return the next JSON-RPC object from a line reader, or None at EOF."""
    line = reader.readline(MAX_LINE_BYTES + 1)
    if not line:
        return None
    if len(line) > MAX_LINE_BYTES:
        raise SignalError("response_too_large")
    try:
        document = json.loads(line)
    except (TypeError, ValueError) as exc:
        raise SignalError("response_invalid") from exc
    if not isinstance(document, dict):
        raise SignalError("response_invalid")
    return document


def request(connection, reader, method, params=None):
    """Send one request on an open connection and return its result."""
    request_id = next(_ids)
    body = {"jsonrpc": "2.0", "method": method, "id": request_id}
    if params:
        body["params"] = params
    try:
        connection.sendall(json.dumps(body, separators=(",", ":")).encode("utf-8") + b"\n")
        while True:
            document = read_message(reader)
            if document is None:
                raise SignalError("daemon_closed")
            if document.get("id") != request_id:
                continue  # A receive notification on a subscribed connection.
            error = document.get("error")
            if error is not None:
                code = error.get("code") if isinstance(error, dict) else None
                message = error.get("message") if isinstance(error, dict) else ""
                raise SignalError(code if isinstance(code, int) else "rpc_error",
                                  message if isinstance(message, str) else "")
            return document.get("result")
    except OSError as exc:
        raise SignalError("daemon_io") from exc


def call(method, params=None, *, timeout=CALL_TIMEOUT_S, socket_path=SOCKET_PATH):
    """One request on a fresh connection to the daemon."""
    with connect(socket_path, timeout) as connection:
        with connection.makefile("rb") as reader:
            return request(connection, reader, method, params)


def accounts(*, rpc=call):
    result = rpc("listAccounts")
    if not isinstance(result, list):
        raise SignalError("response_invalid")
    found = []
    for entry in result:
        if not isinstance(entry, dict):
            continue
        number, aci = entry.get("number"), entry.get("aci")
        if isinstance(number, str) or isinstance(aci, str):
            found.append({"number": number if isinstance(number, str) else None,
                          "aci": aci.lower() if isinstance(aci, str) else None})
    return found


def account(*, rpc=call):
    """The single linked account: (selector for "account" params, own person JID)."""
    found = accounts(rpc=rpc)
    if not found:
        raise SignalError("not_loaded" if local_account_pending() else "not_linked")
    if len(found) != 1:
        # Never guess which account sends: the box is linked to exactly one.
        raise SignalError("multiple_accounts")
    entry = found[0]
    own = person_jid(entry["aci"]) if entry["aci"] and _UUID.fullmatch(entry["aci"]) else None
    return entry["number"] or entry["aci"], own


def local_account_pending(data_dir=None):
    """True when signal-cli stores a registered account that the daemon did not load.

    signal-cli marks a device removed on the phone as unregistered on disk and
    then skips it; an account whose start-up check failed (no network) stays
    registered and is simply missing from the running daemon until a restart.
    """
    data = Path(data_dir or DATA_DIR) / "data"
    try:
        listed = json.loads((data / "accounts.json").read_text(encoding="utf-8"))["accounts"]
        return any(
            json.loads((data / Path(entry["path"]).name).read_text(encoding="utf-8"))
            .get("registered") is True
            for entry in listed
        )
    except FileNotFoundError:
        return False
    except (OSError, ValueError, KeyError, TypeError):
        return True  # Unreadable is unknown, never "logged out".


def wait_loaded(timeout=240, *, rpc=call, sleep=time.sleep, clock=time.monotonic):
    """Exit status for the daemon's ExecStartPost: 1 if it came up without its account."""
    deadline = clock() + timeout
    while True:
        try:
            found = accounts(rpc=rpc)
            break
        except (SignalError, OSError):
            if clock() >= deadline:
                return 1
            sleep(2)
    return 1 if not found and local_account_pending() else 0


def person_jid(aci):
    aci = aci.strip().lower() if isinstance(aci, str) else ""
    if not _UUID.fullmatch(aci):
        raise ValueError("Signal ACI is invalid")
    return f"{aci}@signal"


def group_jid(group_id):
    try:
        raw = base64.b64decode(group_id, validate=True)
    except (TypeError, ValueError) as exc:
        raise ValueError("Signal group ID is invalid") from exc
    if len(raw) != 32:
        raise ValueError("Signal group ID is invalid")
    return f"{raw.hex()}@signal.group"


def target_params(jid):
    """Map a stored chat JID to signal-cli recipient params; refuse anything else."""
    if isinstance(jid, str) and SIGNAL_PERSON_JID.fullmatch(jid):
        return {"recipient": [jid.split("@", 1)[0]]}
    if isinstance(jid, str) and SIGNAL_GROUP_JID.fullmatch(jid):
        raw = bytes.fromhex(jid.split("@", 1)[0])
        return {"groupId": base64.b64encode(raw).decode("ascii")}
    raise ValueError("recipient is not a Signal chat")


def voice_note_command(source_wav, destination):
    """AAC in MP4, the format Signal's own apps record voice notes in."""
    return [
        "ffmpeg", "-loglevel", "error", "-y", "-i", source_wav,
        "-c:a", "aac", "-b:a", "48k", "-ar", "44100", "-ac", "1",
        "-movflags", "+faststart", destination,
    ]


def send_voice_note(path, jid, *, rpc=call):
    """Send one voice note; return the Signal message ID (sent timestamp)."""
    target = target_params(jid)
    selector, _own = account(rpc=rpc)
    encoded = base64.b64encode(Path(path).read_bytes()).decode("ascii")
    result = rpc("send", {
        "account": selector,
        **target,
        # A data URI keeps the daemon off the button service's private files.
        "attachments": [f"data:audio/mp4;filename=voice-note.m4a;base64,{encoded}"],
        "voiceNote": True,
    }, timeout=120)
    timestamp = result.get("timestamp") if isinstance(result, dict) else None
    if type(timestamp) is not int or timestamp <= 0:
        raise SignalError("response_invalid")
    return str(timestamp)


def react(chat, author, message_id, emoji, *, rpc=call):
    """React to a received message identified by its author and timestamp."""
    target = target_params(chat)
    if not (isinstance(author, str) and SIGNAL_PERSON_JID.fullmatch(author)):
        raise ValueError("reaction author is not a Signal person")
    if not (isinstance(message_id, str) and message_id.isdigit()):
        raise ValueError("Signal message ID is invalid")
    selector, _own = account(rpc=rpc)
    rpc("sendReaction", {
        "account": selector,
        **target,
        "emoji": emoji,
        "targetAuthor": author.split("@", 1)[0],
        "targetTimestamp": int(message_id),
    })


def resolve_phone(phone, *, rpc=call):
    """Return the person JID registered for an E.164 number, or None."""
    selector, _own = account(rpc=rpc)
    result = rpc("getUserStatus", {"account": selector, "recipient": [phone]})
    for entry in result if isinstance(result, list) else []:
        if isinstance(entry, dict) and entry.get("isRegistered") is True:
            try:
                return person_jid(entry.get("uuid"))
            except ValueError:
                return None
    return None


def _label(value):
    if not isinstance(value, str):
        return ""
    return " ".join(value.replace("\x00", "").split())[:80]


def _contact_label(contact):
    profile = contact.get("profile") if isinstance(contact.get("profile"), dict) else {}
    for value in (
        contact.get("nickName"),
        contact.get("name"),
        " ".join(part for part in (profile.get("givenName"), profile.get("familyName"))
                 if isinstance(part, str)),
        contact.get("number"),
    ):
        label = _label(value)
        if label:
            return label
    return "Signal contact"


def chats(*, rpc=call):
    """Groups the account belongs to, then known contacts: [{jid, label, kind}]."""
    selector, own = account(rpc=rpc)
    groups = rpc("listGroups", {"account": selector})
    contacts = rpc("listContacts", {"account": selector})
    if not isinstance(groups, list) or not isinstance(contacts, list):
        raise SignalError("response_invalid")
    found = {}
    for group in groups:
        if not isinstance(group, dict) or group.get("isMember") is False or group.get("isBlocked"):
            continue
        try:
            jid = group_jid(group.get("id"))
        except ValueError:
            continue
        found[jid] = {"jid": jid, "label": _label(group.get("name")) or "Unnamed group",
                      "kind": "group"}
    people = {}
    for contact in contacts:
        if not isinstance(contact, dict) or contact.get("isBlocked") or contact.get("unregistered"):
            continue
        try:
            jid = person_jid(contact.get("uuid"))
        except ValueError:
            continue
        if jid != own:
            people[jid] = {"jid": jid, "label": _contact_label(contact), "kind": "person"}
    ordered = sorted(found.values(), key=lambda chat: chat["label"].casefold())
    ordered += sorted(people.values(), key=lambda chat: chat["label"].casefold())
    return ordered


def request_sync(*, rpc=call):
    """Ask the phone to resend contacts and groups to this linked device."""
    selector, _own = account(rpc=rpc)
    rpc("sendSyncRequest", {"account": selector})


def attachment_path(attachment_id, directory=ATTACHMENTS_DIR):
    """Where signal-cli stored a received attachment (it sanitizes IDs the same way)."""
    if not isinstance(attachment_id, str) or not attachment_id:
        return None
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", attachment_id)
    if safe in {".", ".."}:
        return None
    return os.path.join(os.fspath(directory), safe)


def linked(*, rpc=call):
    """True when exactly one account is linked, False when none, None when unknown."""
    try:
        found = accounts(rpc=rpc)
    except SignalError:
        return None
    if not found and local_account_pending():
        return None
    return len(found) == 1


def logged_out(*, rpc=call):
    """True when the server rejects the linked device (removed on the phone).

    Removing the device on the phone makes signal-cli drop the account (checked
    with 0.14.10), which lands in not_linked. shortcut: the error-text match is a
    fallback for an account the daemon still lists; upgrade if signal-cli adds
    an explicit state.
    """
    try:
        selector, _own = account(rpc=rpc)
    except SignalError as exc:
        return True if exc.code == "not_linked" else None
    try:
        rpc("listDevices", {"account": selector})
    except SignalError as exc:
        text = str(exc).lower()
        if "authoriz" in text or "unregistered" in text or "not registered" in text:
            return True
        return None
    return False


if __name__ == "__main__":
    # messagebox-signal.service ExecStartPost: failing makes systemd restart the
    # daemon, which retries loading an account that missed the network at start.
    raise SystemExit(wait_loaded())
