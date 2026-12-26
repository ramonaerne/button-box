"""SignalLinkEngine: linking, cancel, unlink and recipient setup through signal-cli."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from messagebox import signal_client
from messagebox.onboarding import whatsapp
from messagebox.onboarding.recipients import RecipientSetup
from messagebox.onboarding.signal_link import SignalLinkEngine, link_qr_data_url
from messagebox.onboarding.whatsapp import PairingError

OWN_ACI = "11111111-1111-4111-8111-111111111111"
FRIEND_ACI = "0f0e0d0c-0b0a-4908-8706-050403020100"
LINK = "sgnl://linkdevice?uuid=AbCdEfGh12345678&pub_key=BQ%2Babcdefghijklmnopqrstuvwxyz0123456789"


class Daemon:
    """A fake signal-cli daemon holding at most one linked account."""

    def __init__(self):
        self.linked = False
        self.calls = []
        self.finish_error = None
        self.registered = {"+31600000001": FRIEND_ACI}

    def __call__(self, method, params=None, *, timeout=None):
        self.calls.append(method)
        if method == "listAccounts":
            return [{"number": "+31612345678", "aci": OWN_ACI}] if self.linked else []
        if method == "startLink":
            return {"deviceLinkUri": LINK}
        if method == "finishLink":
            if self.finish_error:
                raise self.finish_error
            self.linked = True
            return {"number": "+31612345678", "aci": OWN_ACI}
        if method == "deleteLocalAccountData":
            self.linked = False
            return {}
        if method in {"unregister", "sendSyncRequest", "listDevices"}:
            return {} if method != "listDevices" else []
        if method == "listGroups":
            return []
        if method == "listContacts":
            return [{"uuid": FRIEND_ACI, "name": "Oma"}]
        if method == "getUserStatus":
            aci = self.registered.get(params["recipient"][0])
            return [{"isRegistered": aci is not None, "uuid": aci}]
        raise AssertionError(method)


class SignalLinkEngineTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.daemon = Daemon()
        self.pending = []
        self.recipients = RecipientSetup(
            state_path=root / "recipients.json", contacts_path=root / "contacts.json",
            events_path=root / "events.jsonl", voice_request_path=root / "voice.json",
            account_reset_paths=(),
        )
        self.engine = self.make_engine(root)

    def make_engine(self, root):
        return SignalLinkEngine(
            root=root / "signal-link", rpc=self.daemon, recipient_setup=self.recipients,
            start_thread=self.pending.append, receive=lambda: None,
        )

    def link(self):
        state = self.engine.start(None)
        self.pending.pop()()
        return state

    def test_start_shows_the_link_then_ready_after_the_phone_approves(self):
        state = self.engine.start(None)
        self.assertEqual((state["status"], state["link_uri"]), ("code_pending", LINK))
        self.assertIsNone(state["pairing_code"])
        self.pending.pop()()
        state = self.engine.public_state()
        self.assertEqual(state["status"], "ready")
        self.assertEqual(state["phone_hint"], "Signal number ending in 5678")
        self.assertIsNone(state["link_uri"])
        self.assertEqual(state["eligible_count"], 1)
        stored = json.loads(self.engine.state_path.read_text())
        self.assertIsNone(stored["link_uri"])  # The link is not kept once used.

    def test_expired_link_and_restart_leave_no_account(self):
        self.daemon.finish_error = signal_client.SignalError(-1, "timeout")
        self.engine.start(None)
        self.pending.pop()()
        self.assertEqual(self.engine.public_state(check=False)["status"], "expired")
        self.daemon.finish_error = None
        self.engine.start(None)
        restarted = self.make_engine(Path(self.temporary.name))
        state = restarted.public_state(check=False)
        self.assertEqual((state["status"], state["safe_error"]), ("expired", "PAIRING_INTERRUPTED"))

    def test_a_link_approved_while_the_process_died_is_adopted_after_restart(self):
        self.engine.start(None)
        self.daemon.linked = True  # The phone approved; the waiting thread died with the process.
        restarted = self.make_engine(Path(self.temporary.name))
        self.assertEqual(restarted.public_state(check=False)["status"], "expired")
        state = restarted.public_state()
        self.assertEqual((state["status"], state["safe_error"]), ("ready", None))
        self.assertEqual(state["phone_hint"], "Signal number ending in 5678")

    def test_no_new_link_while_the_daemon_has_not_loaded_the_stored_account(self):
        with mock.patch.object(signal_client, "local_account_pending", return_value=True):
            with self.assertRaises(PairingError) as raised:
                self.engine.start(None)
        self.assertEqual(str(raised.exception), "whatsapp_not_ready")
        self.assertNotIn("startLink", self.daemon.calls)

    def test_cancel_discards_a_link_approved_afterwards(self):
        self.engine.start(None)
        self.assertEqual(self.engine.cancel()["status"], "idle")
        self.pending.pop()()
        self.assertFalse(self.daemon.linked)
        self.assertIn("deleteLocalAccountData", self.daemon.calls)

    def test_a_second_account_is_refused_until_the_first_is_unlinked(self):
        self.link()
        with self.assertRaises(PairingError):
            self.engine.start(None)
        self.assertEqual(self.engine.relink()["status"], "idle")
        self.assertFalse(self.daemon.linked)

    def test_recipients_come_from_signal_and_numbers_resolve_to_signal_ids(self):
        self.link()
        listed = self.engine.recipient_list()
        self.assertEqual([item["label"] for item in listed["recipients"]], ["Oma"])
        self.engine.recipient_select_phone("+31600000001", "Oma")
        self.assertEqual(self.recipients.contacts.load()["default_recipient"],
                         f"{FRIEND_ACI}@signal")
        with self.assertRaises(PairingError) as raised:
            self.engine.recipient_add_phone("+31600000009")
        self.assertEqual(str(raised.exception), "recipient_not_on_signal")

    def test_an_account_removed_on_the_phone_returns_to_idle(self):
        self.link()
        self.daemon.linked = False  # The daemon no longer lists the account.
        self.engine._checked_at = float("-inf")
        self.assertEqual(self.engine.public_state()["status"], "idle")


class LinkingEngineSelectionTests(unittest.TestCase):
    def test_worker_and_dashboard_pick_the_engine_by_transport(self):
        with mock.patch.object(whatsapp, "PairingEngine", return_value="whatsapp"), \
             mock.patch("messagebox.onboarding.signal_link.SignalLinkEngine", return_value="signal"):
            with mock.patch.dict("os.environ", {"MSGBOX_TRANSPORT": "wacli"}):
                self.assertEqual(whatsapp.linking_engine(), "whatsapp")
            with mock.patch.dict("os.environ", {"MSGBOX_TRANSPORT": "signal"}):
                self.assertEqual(whatsapp.linking_engine(), "signal")

    def test_qr_is_rendered_only_for_link_uris(self):
        self.assertTrue(link_qr_data_url(LINK).startswith("data:image/svg+xml;base64,"))
        # Shape signal-cli 0.14.10 really prints: encoded uuid plus capabilities.
        real = ("sgnl://linkdevice?uuid=AbCdEfGh12345678%2BAbCdEfGh12&pub_key="
                "BQabcdefghijklmnopqrstuvwxyz0123456789ABCDEF&capabilities=backup4,abc")
        self.assertTrue(link_qr_data_url(real))
        for other in (None, "https://example.com", LINK + "<script>", real + "&x=1"):
            with self.subTest(other=other):
                self.assertIsNone(link_qr_data_url(other))

    def test_worker_client_sends_no_number_only_for_signal_links(self):
        client = whatsapp.WhatsAppPairingClient()
        with mock.patch.object(client, "_request", return_value={}) as request:
            client.start(None)
            client.start("+1 415 555 0123")
        self.assertEqual(request.call_args_list[0].args[0], {"action": "start", "phone": None})
        self.assertEqual(request.call_args_list[1].args[0],
                         {"action": "start", "phone": "+14155550123"})
        with self.assertRaises(PairingError):
            client.start("")



class DashboardTransportTests(unittest.TestCase):
    def test_chat_discovery_and_connection_use_signal_only_on_signal_boxes(self):
        import messagebox.dashboard.app as dashboard

        chats = [{"jid": f"{FRIEND_ACI}@signal", "label": "Oma", "kind": "person"}]
        with mock.patch.dict("os.environ", {"MSGBOX_TRANSPORT": "signal"}), \
             mock.patch.object(dashboard.signal_client, "chats", return_value=chats), \
             mock.patch.object(dashboard.subprocess, "run", side_effect=AssertionError("wacli")):
            found = dashboard.discover_whatsapp_chats()
        self.assertEqual(found, [{**chats[0], "last_active": None, "discovered": True}])
        listing = mock.Mock(returncode=0, stdout=json.dumps({"data": [
            {"jid": "15551234567@s.whatsapp.net", "name": "Oma"}]}))
        with mock.patch.dict("os.environ", {"MSGBOX_TRANSPORT": "wacli"}), \
             mock.patch.object(dashboard.signal_client, "chats", side_effect=AssertionError("signal")), \
             mock.patch.object(dashboard.subprocess, "run", return_value=listing) as run:
            found = dashboard.discover_whatsapp_chats()
        self.assertEqual(run.call_args.args[0][0], dashboard.WACLI_BIN)
        self.assertEqual(found[0]["jid"], "15551234567@s.whatsapp.net")

    def test_pending_signal_link_gets_a_qr_and_whatsapp_states_pass_through(self):
        import messagebox.dashboard.app as dashboard

        whatsapp_state = {"status": "code_pending", "pairing_code": "ABCD EFGH"}
        self.assertIs(dashboard.whatsapp_state_payload(whatsapp_state), whatsapp_state)
        signal_state = dashboard.whatsapp_state_payload({"status": "code_pending", "link_uri": LINK})
        self.assertTrue(signal_state["link_qr"].startswith("data:image/svg+xml;base64,"))


if __name__ == "__main__":
    unittest.main()
