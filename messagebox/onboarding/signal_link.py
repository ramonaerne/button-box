"""Signal linked-device setup with the same interface as the WhatsApp PairingEngine.

The box is a linked device of the household's Signal account. ``start`` asks
the signal-cli daemon for a ``sgnl://linkdevice`` URI, shown as a QR code and
as text that can be sent to the phone; a background call waits until the phone
approves it. The URI is short-lived pairing material: it is held only in the
private state file while the link is pending and is never logged.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import tempfile
import threading
import time
from pathlib import Path

from messagebox import signal_client
from messagebox.onboarding.activity import setup_activity
from messagebox.onboarding.recipients import RecipientError, RecipientSetup
from messagebox.qrcodegen import QrCode
from messagebox.runtime_paths import STATE_DIR
from messagebox.signal_client import SignalError

LINK_ROOT = Path("/var/lib/messagebox/signal-link")
LINK_TIMEOUT_S = 600
REFRESH_RECEIVE_S = 8
MAX_ELIGIBLE = 10
ACTIVE_STATUSES = frozenset({"starting", "code_pending", "verifying"})
PUBLIC_STATUSES = frozenset({"idle", "starting", "code_pending", "verifying", "expired",
                             "failed", "ready"})


class LinkError(RuntimeError):
    """A safe failure; the message is one of the worker's public error codes."""


def _pairing_error():
    # The worker and both web apps already map PairingError messages.
    from messagebox.onboarding.whatsapp import PairingError
    return PairingError


def link_qr_data_url(uri):
    """Render the link URI as an SVG data URL for an <img>; None if not a link."""
    if not isinstance(uri, str) or not signal_client.LINK_URI.fullmatch(uri):
        return None
    qr = QrCode.encode_text(uri, QrCode.Ecc.MEDIUM)
    size = qr.get_size()
    cells = "".join(
        f"M{x + 4},{y + 4}h1v1h-1z"
        for y in range(size) for x in range(size) if qr.get_module(x, y)
    )
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size + 8} {size + 8}">'
           f'<rect width="100%" height="100%" fill="white"/><path d="{cells}" fill="black"/></svg>')
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("ascii")).decode("ascii")


def _phone_hint(number):
    if isinstance(number, str) and number.startswith("+") and number[1:].isdigit():
        return f"Signal number ending in {number[-4:]}"
    return "Linked account"


class SignalLinkEngine:
    """Serialize Signal linking and expose recipient setup for one device."""

    VERSION = 1

    def __init__(self, *, root=LINK_ROOT, rpc=signal_client.call, clock=time.time,
                 recipient_setup=None, recover=True, start_thread=None, receive=None):
        self.root = Path(root)
        self.state_path = self.root / "state.json"
        self.candidates_path = self.root / "candidates.json"
        self.rpc = rpc
        self.clock = clock
        self.recipients = recipient_setup or RecipientSetup()
        self.start_thread = start_thread or (
            lambda target: threading.Thread(target=target, daemon=True).start()
        )
        self.receive = receive or self._receive_briefly
        self._lock = threading.RLock()
        self._cancel_requested = False
        self._checked_at = -math.inf
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        if not self.state_path.exists():
            self._write_state(self._default_state())
        if recover:
            state = self._load_state()
            # The waiting call died with the previous process; its URI is void.
            if state["status"] in ACTIVE_STATUSES:
                self._set_state("expired", error="PAIRING_INTERRUPTED")
            try:
                self.recipients.ensure_voice_request()
            except RecipientError:
                pass

    # -- state -------------------------------------------------------------

    def _default_state(self):
        return {"version": self.VERSION, "status": "idle", "link_uri": None,
                "phone_hint": None, "eligible_count": 0, "safe_error": None,
                "attempt": 0, "updated_at": self.clock()}

    def _load_state(self):
        try:
            document = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise _pairing_error()("pairing_state_unavailable") from exc
        if (not isinstance(document, dict) or set(document) != set(self._default_state())
                or document["version"] != self.VERSION
                or document["status"] not in PUBLIC_STATUSES
                or (document["status"] == "code_pending")
                != (isinstance(document["link_uri"], str)
                    and bool(signal_client.LINK_URI.fullmatch(document["link_uri"])))
                or type(document["eligible_count"]) is not int
                or not 0 <= document["eligible_count"] <= MAX_ELIGIBLE
                or type(document["attempt"]) is not int):
            raise _pairing_error()("pairing_state_unavailable")
        return document

    def _write_state(self, document):
        document = {**document, "updated_at": self.clock()}
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.root,
                                         prefix=".state-", delete=False) as handle:
            os.chmod(handle.name, 0o600)
            json.dump(document, handle, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name, self.state_path)

    def _set_state(self, status, *, link_uri=None, phone_hint=None, eligible_count=0,
                   error=None, attempt=None):
        state = self._load_state()
        state.update(status=status, link_uri=link_uri, phone_hint=phone_hint,
                     eligible_count=eligible_count, safe_error=error)
        if attempt is not None:
            state["attempt"] = attempt
        self._write_state(state)
        return self.public_state(check=False)

    def public_state(self, *, check=True):
        if check:
            self._reconcile_account()
        with self._lock:
            state = self._load_state()
            return {
                "status": state["status"],
                # WhatsApp shows a typed code; Signal shows link_uri instead.
                "pairing_code": None,
                "link_uri": state["link_uri"] if state["status"] == "code_pending" else None,
                "phone_hint": state["phone_hint"] if state["status"] == "ready" else None,
                "eligible_count": state["eligible_count"] if state["status"] == "ready" else 0,
                "safe_error": state["safe_error"],
                "attempt": state["attempt"],
            }

    def _reconcile_account(self):
        """Adopt an account linked outside setup; retire one removed on the phone."""
        state = self._load_state()
        # "expired" too: a link the phone approved while the old process died.
        if state["status"] not in {"idle", "expired", "ready"}:
            return
        now = self.clock()
        if now - self._checked_at < 30:
            return
        self._checked_at = now
        with self._lock:
            state = self._load_state()
            if state["status"] in {"idle", "expired"}:
                try:
                    found = signal_client.accounts(rpc=self.rpc)
                except SignalError:
                    return
                if len(found) == 1:
                    self._set_state("ready", phone_hint=_phone_hint(found[0]["number"]))
                    if (self.root / "previous-account").exists():
                        self._settle_account()
                    else:
                        self._remember_account()
            elif state["status"] == "ready":
                if signal_client.logged_out(rpc=self.rpc) is not True:
                    return
                try:
                    previous = (self.root / "account").read_text(encoding="ascii")
                except OSError:
                    previous = "unknown"
                (self.root / "previous-account").write_text(previous, encoding="ascii")
                self._delete_local_account()
                self.candidates_path.unlink(missing_ok=True)
                self._set_state("idle")

    def _remember_account(self):
        # Only a hash: enough to tell "same account" after the phone removed the box.
        try:
            _selector, own = signal_client.account(rpc=self.rpc)
        except SignalError:
            return None
        if own is None:
            return None
        digest = hashlib.sha256(own.encode("ascii")).hexdigest()
        path = self.root / "account"
        path.write_text(digest, encoding="ascii")
        os.chmod(path, 0o600)
        return digest

    def _settle_account(self):
        """After linking, keep chats and bindings only for the same account."""
        marker = self.root / "previous-account"
        if not marker.exists():
            return
        current = self._remember_account()
        if current is None or current != marker.read_text(encoding="ascii"):
            try:
                self.recipients.reset_for_whatsapp_relink()
            except (OSError, RecipientError) as exc:
                self._set_state("failed", error="CLEANUP_FAILED")
                raise _pairing_error()("cleanup_required") from exc
        marker.unlink()

    # -- linking -----------------------------------------------------------

    def start(self, phone=None):
        """Begin linking. ``phone`` is accepted for interface parity and ignored."""
        PairingError = _pairing_error()
        with self._lock:
            state = self._load_state()
            if state["status"] in ACTIVE_STATUSES:
                return self.public_state(check=False)
            if state["status"] == "ready":
                raise PairingError("unlink_current_account_first")
            if state["safe_error"] == "CLEANUP_FAILED":
                raise PairingError("cleanup_required")
            try:
                if signal_client.accounts(rpc=self.rpc):
                    raise PairingError("unlink_current_account_first")
                if signal_client.local_account_pending():
                    # The daemon is still (re)loading the linked account; never link over it.
                    raise PairingError("whatsapp_not_ready")
                result = self.rpc("startLink")
            except SignalError:
                return self._set_state("failed", error="PAIRING_UNAVAILABLE",
                                       attempt=state["attempt"] + 1)
            uri = result.get("deviceLinkUri") if isinstance(result, dict) else None
            if not isinstance(uri, str) or not signal_client.LINK_URI.fullmatch(uri):
                return self._set_state("failed", error="PAIRING_UNAVAILABLE",
                                       attempt=state["attempt"] + 1)
            self._cancel_requested = False
            public = self._set_state("code_pending", link_uri=uri, attempt=state["attempt"] + 1)
            self.start_thread(lambda: self._finish(uri))
            return public

    def _finish(self, uri):
        try:
            result = self.rpc("finishLink", {"deviceLinkUri": uri,
                                             "deviceName": signal_client.DEVICE_NAME},
                              timeout=LINK_TIMEOUT_S)
        except SignalError:
            with self._lock:
                if self._load_state()["status"] == "code_pending":
                    self._set_state("expired", error="PAIRING_INTERRUPTED")
            return
        with self._lock:
            if self._cancel_requested or self._load_state()["status"] != "code_pending":
                # Cancelled while the phone approved: do not keep that link.
                self._delete_local_account()
                return
            self._set_state("verifying")
        number = result.get("number") if isinstance(result, dict) else None
        try:
            candidates = self._discover(refresh=True)
        except SignalError:
            candidates = []  # The phone may still be syncing; refresh retries later.
        with self._lock:
            self._set_state("ready", phone_hint=_phone_hint(number),
                            eligible_count=len(candidates))
            self._settle_account()

    def cancel(self):
        with self._lock:
            state = self._load_state()
            if state["status"] not in ACTIVE_STATUSES:
                return self.public_state(check=False)
            self._cancel_requested = True
            return self._set_state("idle")

    def _delete_local_account(self):
        """Unregister this linked device and erase its keys; False on failure."""
        try:
            selector, _own = signal_client.account(rpc=self.rpc)
        except SignalError as exc:
            return exc.code == "not_linked"
        try:
            self.rpc("unregister", {"account": selector})
        except SignalError:
            pass  # A device the phone already removed cannot unregister itself.
        try:
            self.rpc("deleteLocalAccountData", {"account": selector, "ignoreRegistered": True})
        except SignalError:
            return False
        return True

    def unlink(self):
        PairingError = _pairing_error()
        with self._lock:
            state = self._load_state()
            if state["status"] != "ready":
                raise PairingError("whatsapp_not_ready")
            try:
                if self.recipients.public_state()["default"] is not None:
                    raise PairingError("recipient_setup_started")
            except RecipientError as exc:
                raise PairingError("recipient_state_failed") from exc
            if not self._delete_local_account():
                return self._set_state("ready", phone_hint=state["phone_hint"],
                                       eligible_count=state["eligible_count"],
                                       error="UNLINK_FAILED")
            self.candidates_path.unlink(missing_ok=True)
            return self._set_state("idle")

    def relink(self):
        """Unlink and erase every account-scoped routing and setup proof."""
        PairingError = _pairing_error()
        with self._lock:
            state = self._load_state()
            retry_cleanup = state["status"] == "failed" and state["safe_error"] == "CLEANUP_FAILED"
            if state["status"] != "ready" and not retry_cleanup:
                raise PairingError("whatsapp_not_ready")
            if not retry_cleanup and not self._delete_local_account():
                return self._set_state("ready", phone_hint=state["phone_hint"],
                                       eligible_count=state["eligible_count"],
                                       error="UNLINK_FAILED")
            self.candidates_path.unlink(missing_ok=True)
            try:
                self.recipients.reset_for_whatsapp_relink()
            except (OSError, RecipientError) as exc:
                self._set_state("failed", error="CLEANUP_FAILED")
                raise PairingError("cleanup_required") from exc
            return self._set_state("idle")

    # -- recipients --------------------------------------------------------

    def _receive_briefly(self):
        """Let the daemon process the phone's contact/group sync for a moment.

        shortcut: a voice note arriving in this window reaches only subscribers
        that are connected (the poller at runtime), not a queue. Acceptable for
        an explicit refresh; upgrade if refresh moves into normal operation.
        """
        selector, _own = signal_client.account(rpc=self.rpc)
        try:
            with signal_client.connect(timeout=REFRESH_RECEIVE_S) as connection:
                with connection.makefile("rb") as reader:
                    signal_client.request(connection, reader, "subscribeReceive",
                                          {"account": selector})
                    deadline = time.monotonic() + REFRESH_RECEIVE_S
                    while time.monotonic() < deadline:
                        if signal_client.read_message(reader) is None:
                            break
        except (SignalError, OSError):
            pass

    def _discover(self, *, refresh=False):
        if refresh:
            signal_client.request_sync(rpc=self.rpc)
            self.receive()
            # shortcut: no recency in signal-cli lists, so groups come first and
            # only MAX_ELIGIBLE fit; add numbers by phone for anyone missing.
            candidates = [{"jid": chat["jid"], "label": chat["label"]}
                          for chat in signal_client.chats(rpc=self.rpc)][:MAX_ELIGIBLE]
            temporary = self.candidates_path.with_suffix(".tmp")
            temporary.write_text(json.dumps({"version": 1, "conversations": candidates}),
                                 encoding="utf-8")
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.candidates_path)
            return candidates
        try:
            document = json.loads(self.candidates_path.read_text(encoding="utf-8"))
            candidates = document["conversations"]
        except FileNotFoundError:
            return []
        except (KeyError, OSError, UnicodeError, ValueError) as exc:
            raise _pairing_error()("recipient_list_failed") from exc
        if not isinstance(candidates, list):
            raise _pairing_error()("recipient_list_failed")
        return candidates

    def _require_ready(self):
        self._reconcile_account()
        if self._load_state()["status"] != "ready":
            raise _pairing_error()("whatsapp_not_ready")

    def _live_account_jid(self):
        self._require_ready()
        try:
            _selector, own = signal_client.account(rpc=self.rpc)
        except SignalError as exc:
            raise _pairing_error()("not_authenticated") from exc
        return own

    def _recipients(self, method, *args, exclude=False, **kwargs):
        self._require_ready()
        if exclude:
            kwargs["excluded_jid"] = self._live_account_jid()
        try:
            return getattr(self.recipients, method)(*args, **kwargs)
        except RecipientError as exc:
            raise _pairing_error()(str(exc)) from exc

    def recipient_state(self):
        return self._recipients("public_state")

    def activity_state(self):
        return setup_activity(STATE_DIR / "events.jsonl")

    def recipient_list(self, *, refresh=False):
        self._require_ready()
        with self._lock:
            try:
                candidates = self._discover(refresh=refresh)
            except SignalError as exc:
                raise _pairing_error()("recipient_refresh_failed") from exc
        return self._recipients("reconcile", candidates, exclude=True)

    def _resolve(self, phone):
        from messagebox.onboarding.whatsapp import normalize_phone
        try:
            jid = signal_client.resolve_phone(normalize_phone(phone), rpc=self.rpc)
        except SignalError as exc:
            raise _pairing_error()("recipient_lookup_failed") from exc
        if jid is None:
            raise _pairing_error()("recipient_not_on_signal")
        return normalize_phone(phone), jid

    def recipient_defer(self):
        return self._recipients("defer")

    def recipient_select(self, token):
        return self._recipients("select_default", token, exclude=True)

    def recipient_select_phone(self, phone, name=None):
        self._require_ready()
        phone, jid = self._resolve(phone)
        return self._recipients("select_phone", phone, name=name, jid=jid, exclude=True)

    def recipient_add(self, token):
        return self._recipients("add", token, exclude=True)

    def recipient_add_phone(self, phone, name=None):
        self._require_ready()
        phone, jid = self._resolve(phone)
        return self._recipients("add_phone", phone, name=name, jid=jid, exclude=True)

    def recipient_remove(self, token):
        return self._recipients("remove", token)

    def recipient_default(self, token):
        return self._recipients("choose_default", token, exclude=True)

    def recipient_rename(self, token, name):
        return self._recipients("rename", token, name)

    def recipient_unbind(self, channel):
        return self._recipients("unbind_button", channel)

    def recipient_bind(self, channel, token):
        return self._recipients("bind_button", channel, token, exclude=True)
