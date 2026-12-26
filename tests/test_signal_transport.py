"""Signal transport contracts, and proof that the shared wacli paths are unchanged."""

import base64
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from messagebox import signal_client, signal_runtime, voicepoll
from messagebox.contacts import ContactError, ContactStore, chat_kind, phone_label, validate_contact
from messagebox.listened_receipts import ReceiptStore
from messagebox.onboarding import relink_watch
from messagebox.onboarding.recipients import RecipientError, RecipientSetup

gpiozero = types.ModuleType("gpiozero")
gpiozero.Button = object
gpiozero.LED = object
with mock.patch.dict(sys.modules, {"gpiozero": gpiozero}):
    from messagebox import button_send

ACI = "0f0e0d0c-0b0a-4908-8706-050403020100"
OWN_ACI = "11111111-1111-4111-8111-111111111111"
PERSON = f"{ACI}@signal"
GROUP_ID = base64.b64encode(bytes(range(32))).decode("ascii")
GROUP = f"{bytes(range(32)).hex()}@signal.group"
LINK = "sgnl://linkdevice?uuid=AbCdEfGh12345678&pub_key=BQ%2Babcdefghijklmnopqrstuvwxyz0123456789"


class FakeRpc:
    """Records daemon calls; answers from a method -> result (or exception) map."""

    def __init__(self, answers=None, accounts=None):
        self.calls = []
        self.answers = {
            "listAccounts": [{"number": "+31612345678", "aci": OWN_ACI}]
            if accounts is None else accounts,
            **(answers or {}),
        }

    def __call__(self, method, params=None, *, timeout=None):
        self.calls.append((method, params))
        answer = self.answers.get(method)
        if isinstance(answer, Exception):
            raise answer
        return answer


class SignalIdentityTests(unittest.TestCase):
    def test_chat_ids_round_trip_to_daemon_targets_and_refuse_whatsapp(self):
        self.assertEqual(signal_client.person_jid(ACI.upper()), PERSON)
        self.assertEqual(signal_client.group_jid(GROUP_ID), GROUP)
        self.assertEqual(signal_client.target_params(PERSON), {"recipient": [ACI]})
        self.assertEqual(signal_client.target_params(GROUP), {"groupId": GROUP_ID})
        self.assertEqual(chat_kind(PERSON), "person")
        self.assertEqual(chat_kind(GROUP), "group")
        for other in ("15551234567@s.whatsapp.net", "123456789@g.us", "box:abc"):
            with self.subTest(other=other), self.assertRaises(ValueError):
                signal_client.target_params(other)
        for invalid in ("not-a-group", base64.b64encode(b"short").decode()):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                signal_client.group_jid(invalid)

    def test_whatsapp_contact_validation_and_labels_are_unchanged(self):
        self.assertEqual(validate_contact("15551234567@s.whatsapp.net", "Grandma")["kind"], "person")
        self.assertEqual(validate_contact("123456789-1@g.us", "Family")["kind"], "group")
        self.assertEqual(phone_label("15551234567@s.whatsapp.net"), "+15551234567")
        self.assertIsNone(phone_label(PERSON))
        for invalid in ("15551234567@signal", f"{ACI.upper()}@signal", "abc@g.us"):
            with self.subTest(invalid=invalid), self.assertRaises(ContactError):
                validate_contact(invalid, "Someone")

    def test_attachment_path_stays_inside_the_attachments_directory(self):
        self.assertEqual(signal_client.attachment_path("abc.m4a", "/data"), "/data/abc.m4a")
        self.assertEqual(signal_client.attachment_path("../x/y", "/data"), "/data/.._x_y")
        self.assertIsNone(signal_client.attachment_path("..", "/data"))
        self.assertIsNone(signal_client.attachment_path(None, "/data"))


class SignalClientTests(unittest.TestCase):
    def test_request_skips_notifications_and_hides_error_text_behind_a_code(self):
        class Reader:
            def __init__(self, lines):
                self.lines = [json.dumps(line).encode() + b"\n" for line in lines]

            def readline(self, limit):
                return self.lines.pop(0) if self.lines else b""

        connection = mock.Mock()
        with mock.patch.object(signal_client, "_ids", iter([7, 8])):
            reader = Reader([{"jsonrpc": "2.0", "method": "receive", "params": {}},
                             {"jsonrpc": "2.0", "id": 7, "result": {"ok": 1}}])
            self.assertEqual(signal_client.request(connection, reader, "listGroups"), {"ok": 1})
            reader = Reader([{"jsonrpc": "2.0", "id": 8,
                              "error": {"code": -1, "message": "+31612345678 failed"}}])
            with self.assertRaises(signal_client.SignalError) as raised:
                signal_client.request(connection, reader, "send")
        self.assertEqual(raised.exception.code, -1)

    def test_voice_note_is_sent_once_from_the_linked_account_as_a_voice_note(self):
        rpc = FakeRpc({"send": {"timestamp": 1700000000123}})
        with tempfile.NamedTemporaryFile(suffix=".m4a") as note:
            note.write(b"aac")
            note.flush()
            message_id = signal_client.send_voice_note(note.name, GROUP, rpc=rpc)
        self.assertEqual(message_id, "1700000000123")
        method, params = rpc.calls[-1]
        self.assertEqual(method, "send")
        self.assertEqual(params["account"], "+31612345678")
        self.assertEqual(params["groupId"], GROUP_ID)
        self.assertIs(params["voiceNote"], True)
        self.assertTrue(params["attachments"][0].startswith("data:audio/mp4;"))

    def test_sending_refuses_without_exactly_one_account(self):
        for accounts in ([], [{"number": "+1", "aci": OWN_ACI}, {"number": "+2", "aci": ACI}]):
            with self.subTest(accounts=len(accounts)):
                rpc = FakeRpc(accounts=accounts)
                with self.assertRaises(signal_client.SignalError):
                    signal_client.send_voice_note("/nonexistent", PERSON, rpc=rpc)
                self.assertNotIn("send", [method for method, _ in rpc.calls])

    def test_chats_lists_member_groups_then_contacts_without_self_or_blocked(self):
        rpc = FakeRpc({
            "listGroups": [
                {"id": GROUP_ID, "name": "Family", "isMember": True},
                {"id": base64.b64encode(bytes(32)).decode(), "name": "Old", "isMember": False},
            ],
            "listContacts": [
                {"uuid": ACI, "name": "", "profile": {"givenName": "Oma", "familyName": None}},
                {"uuid": OWN_ACI, "name": "Me"},
                {"uuid": "22222222-2222-4222-8222-222222222222", "name": "X", "isBlocked": True},
            ],
        })
        self.assertEqual(signal_client.chats(rpc=rpc), [
            {"jid": GROUP, "label": "Family", "kind": "group"},
            {"jid": PERSON, "label": "Oma", "kind": "person"},
        ])

    def test_logged_out_counts_only_clear_answers(self):
        self.assertTrue(signal_client.logged_out(rpc=FakeRpc(accounts=[])))
        self.assertFalse(signal_client.logged_out(rpc=FakeRpc({"listDevices": []})))
        denied = signal_client.SignalError(-1, "Authorization failed!")
        self.assertTrue(signal_client.logged_out(rpc=FakeRpc({"listDevices": denied})))
        offline = signal_client.SignalError(-3, "Connection reset")
        self.assertIsNone(signal_client.logged_out(rpc=FakeRpc({"listDevices": offline})))
        down = FakeRpc({"listAccounts": signal_client.SignalError("daemon_unavailable")})
        self.assertIsNone(signal_client.logged_out(rpc=down))

    def store_account(self, root, registered):
        data = Path(root) / "data"
        data.mkdir(parents=True)
        (data / "accounts.json").write_text(json.dumps(
            {"accounts": [{"path": "345040", "number": "+31612345678"}], "version": 2}))
        (data / "345040").write_text(json.dumps({"registered": registered}))

    def test_an_account_that_missed_the_network_at_start_is_unknown_not_logged_out(self):
        empty = FakeRpc(accounts=[])
        for registered, logged_out, linked, check in ((True, None, None, 1), (False, True, False, 0)):
            with self.subTest(registered=registered), tempfile.TemporaryDirectory() as root, \
                 mock.patch.object(signal_client, "DATA_DIR", Path(root)):
                self.store_account(root, registered)
                self.assertIs(signal_client.logged_out(rpc=empty), logged_out)
                self.assertIs(signal_client.linked(rpc=empty), linked)
                self.assertEqual(signal_client.wait_loaded(rpc=empty), check)
        with tempfile.TemporaryDirectory() as root, \
             mock.patch.object(signal_client, "DATA_DIR", Path(root)):
            self.assertEqual(signal_client.wait_loaded(rpc=empty), 0)  # Fresh box: nothing to load.
            self.assertEqual(signal_client.wait_loaded(rpc=FakeRpc()), 0)

    def test_the_start_check_waits_for_the_daemon_then_gives_up(self):
        down = FakeRpc({"listAccounts": signal_client.SignalError("daemon_unavailable")})
        now = [0.0]
        result = signal_client.wait_loaded(
            10, rpc=down, sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
            clock=lambda: now[0])
        self.assertEqual(result, 1)


class SignalReceiveTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.attachments = self.root / "attachments"
        self.attachments.mkdir()
        self.queued = []
        for name, value in {"STATE_FILE": str(self.root / "seen.json"),
                            "EVENTS_FILE": str(self.root / "events.jsonl")}.items():
            patcher = mock.patch.object(voicepoll, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def queue(self, message, path):
        self.queued.append((message, Path(path).read_bytes()))
        return str(self.root / "queue.wav"), 2.0

    def envelope(self, *, group=True, content_type="audio/aac", timestamp=1700000000000):
        (self.attachments / "att1.m4a").write_bytes(b"voice")
        data = {"timestamp": timestamp,
                "attachments": [{"id": "att1.m4a", "contentType": content_type}]}
        if group:
            data["groupInfo"] = {"groupId": GROUP_ID}
        return {"sourceUuid": ACI, "sourceName": "Oma", "timestamp": timestamp, "dataMessage": data}

    def handle(self, envelope, seen, authorizations=None):
        return signal_runtime.handle_message(
            envelope, PERSON, seen, attachments_dir=self.attachments,
            authorizations={GROUP: 0} if authorizations is None else authorizations,
            queue=self.queue,
        )

    def test_authorized_voice_note_is_queued_once_with_reply_route_and_file_removed(self):
        seen = set()
        self.assertTrue(self.handle(self.envelope(), seen))
        message, audio = self.queued[0]
        self.assertEqual(audio, b"voice")
        self.assertEqual((message["ChatJID"], message["SenderJID"], message["MsgID"],
                          message["MediaType"]), (GROUP, PERSON, "1700000000000", "audio"))
        self.assertFalse((self.attachments / "att1.m4a").exists())
        self.assertFalse(self.handle(self.envelope(), seen))  # Redelivery is ignored.
        self.assertEqual(len(self.queued), 1)
        event = json.loads((self.root / "events.jsonl").read_text().splitlines()[-1])
        self.assertEqual((event["type"], event["chat"]), ("received", GROUP))

    def test_unauthorized_or_unplayable_messages_are_dropped_and_their_files_removed(self):
        cases = (
            ("direct chat not approved", self.envelope(group=False), {GROUP: 0}),
            ("image", self.envelope(content_type="image/jpeg"), {GROUP: 0}),
            ("sent before the chat was approved", self.envelope(), {GROUP: 1700000001}),
        )
        for name, envelope, authorizations in cases:
            with self.subTest(name):
                self.assertFalse(self.handle(envelope, set(), authorizations))
                self.assertFalse((self.attachments / "att1.m4a").exists())
        self.assertEqual(self.queued, [])

    def test_viewed_receipt_for_a_tracked_note_queues_one_listened_notice(self):
        store = ReceiptStore(str(self.root / "listened"))
        contacts = self.root / "contacts.json"
        store.track_sent("1700000000555", PERSON, local_message_id="m1", flow="reply")
        receipt = {"receiptMessage": {"isViewed": True, "timestamps": [1700000000555, 99]}}
        stranger = "22222222-2222-4222-8222-222222222222@signal"
        self.assertEqual(signal_runtime.handle_receipt(receipt, stranger, store,
                                                       profiles_path=contacts), 0)
        self.assertEqual(signal_runtime.handle_receipt(receipt, PERSON, store,
                                                       profiles_path=contacts), 1)
        self.assertEqual(signal_runtime.handle_receipt(receipt, PERSON, store,
                                                       profiles_path=contacts), 0)
        delivery = {"receiptMessage": {"isDelivery": True, "timestamps": [1700000000555]}}
        self.assertEqual(signal_runtime.handle_receipt(delivery, PERSON, store,
                                                       profiles_path=contacts), 0)

    def test_listened_notices_can_be_turned_off(self):
        store = ReceiptStore(str(self.root / "listened"))
        store.track_sent("1700000000555", PERSON, local_message_id="m1", flow="reply")
        receipt = {"receiptMessage": {"isViewed": True, "timestamps": [1700000000555]}}
        with mock.patch.object(signal_runtime, "LISTENED_NOTICES", False):
            self.assertEqual(signal_runtime.handle_receipt(
                receipt, PERSON, store, profiles_path=self.root / "contacts.json"), 0)

    def test_subscription_notifications_are_unwrapped(self):
        envelope = {"sourceUuid": ACI}
        wrapped = {"method": "receive", "params": {"subscription": 0, "result": {"envelope": envelope}}}
        self.assertEqual(signal_runtime._envelope(wrapped), envelope)
        self.assertIsNone(signal_runtime._envelope({"id": 1, "result": {}}))

    def test_poller_dispatches_by_transport_and_still_rejects_unknown_values(self):
        with mock.patch.dict("os.environ", {"MSGBOX_TRANSPORT": "signal"}), \
             mock.patch.object(signal_runtime, "run", return_value="signal") as run:
            self.assertEqual(voicepoll.main(), "signal")
        run.assert_called_once_with()
        with mock.patch.dict("os.environ", {"MSGBOX_TRANSPORT": "business"}), \
             self.assertRaises(ValueError):
            voicepoll.main()


class SignalSendTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.notices = button_send.queue.SimpleQueue()
        self.store = mock.Mock()
        self.receipts = mock.Mock()
        self.events = []
        for name, value in {"send_success_notices": self.notices,
                            "TEMP_DIR": self.temporary.name,
                            "outbox_store": self.store,
                            "receipt_store": self.receipts,
                            "log": lambda *args: None,
                            "log_event": lambda name, **fields: self.events.append((name, fields))}.items():
            patcher = mock.patch.object(button_send, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def job(self, recipient=GROUP):
        job = types.SimpleNamespace(
            audio_path="sample.wav", recipient=recipient, message_id="local-1",
            flow_kind="reply", duration=2, transport="signal", path=Path("local-1.job"),
            state="pending", account_scope=None,
        )
        self.store.load.return_value = job
        self.store.set_state.return_value = job
        return job

    def send(self, job, *, sent=None, error=None):
        converted = types.SimpleNamespace(returncode=0)
        with mock.patch.dict("os.environ", {"MSGBOX_TRANSPORT": "signal"}), \
             mock.patch.object(button_send.subprocess, "run", return_value=converted) as run, \
             mock.patch.object(button_send.signal_client, "send_voice_note",
                               return_value=sent, side_effect=error) as send:
            result = button_send.send_guided_job(job)
        return result, run, send

    def test_success_marks_sending_first_then_completes_tracks_and_cues(self):
        job = self.job()
        result, run, send = self.send(job, sent="1700000000123")
        self.assertTrue(result)
        self.assertEqual(run.call_args.args[0][:2], ["ffmpeg", "-loglevel"])
        self.assertIn("aac", run.call_args.args[0])
        self.assertNotIn("-af", run.call_args.args[0])
        self.store.set_state.assert_called_once_with(job, "sending", increment_attempts=True)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[1], GROUP)
        self.receipts.track_sent.assert_called_once_with(
            "1700000000123", GROUP, local_message_id="local-1", flow="reply")
        self.store.complete.assert_called_once_with(job)
        self.assertTrue(self.notices.empty())  # The cue played at approval.
        self.assertEqual(self.events[-1][0], "sent")

    def test_approval_cues_the_whoosh_on_signal_but_not_on_wacli(self):
        for transport, cued in (("signal", True), ("wacli", False)):
            with self.subTest(transport), \
                 mock.patch.dict("os.environ", {"MSGBOX_TRANSPORT": transport}):
                button_send.recording_session_event(None, "guided_approved", message_id="local-1")
                self.assertEqual(not self.notices.empty(), cued)
                while not self.notices.empty():
                    self.notices.get_nowait()

    def test_daemon_failure_returns_the_job_to_pending_for_retry(self):
        job = self.job()
        result, _run, _send = self.send(job, error=signal_client.SignalError("daemon_unavailable"))
        self.assertFalse(result)
        self.assertEqual(self.store.set_state.call_args_list[-1], mock.call(job, "pending"))
        self.store.complete.assert_not_called()
        self.assertTrue(self.notices.empty())

    def test_a_whatsapp_recipient_on_a_signal_box_is_never_sent(self):
        job = self.job("15551234567@s.whatsapp.net")
        result, run, send = self.send(job, sent="1")
        self.assertTrue(result)
        send.assert_not_called()
        run.assert_not_called()
        self.store.set_state.assert_called_once_with(job, "failed", increment_attempts=True)

    def test_played_reaction_targets_the_original_author_and_timestamp(self):
        with mock.patch.dict("os.environ", {"MSGBOX_TRANSPORT": "signal"}), \
             mock.patch.object(button_send.threading, "Thread") as thread, \
             mock.patch.object(button_send.signal_client, "react") as react, \
             mock.patch.object(button_send.subprocess, "Popen") as popen:
            button_send.react_played({"chat": GROUP, "msgid": "1700000000000", "sender_jid": PERSON})
            thread.call_args.kwargs["target"]()
            button_send.presence("recording", GROUP)
        react.assert_called_once_with(GROUP, PERSON, "1700000000000", "🎧")
        popen.assert_not_called()

    def test_wacli_presence_and_reaction_commands_are_unchanged(self):
        with mock.patch.dict("os.environ", {"MSGBOX_TRANSPORT": "wacli"}), \
             mock.patch.object(button_send.subprocess, "Popen") as popen, \
             mock.patch.object(button_send.signal_client, "react") as react:
            button_send.presence("recording", "123456789@g.us")
            button_send.react_played({"chat": "123456789@g.us", "msgid": "ABC",
                                      "sender_jid": "15551234567@s.whatsapp.net"})
        react.assert_not_called()
        self.assertEqual(popen.call_args_list[0].args[0], [
            button_send.WACLI_BIN, "presence", "typing", "--media", "audio",
            "--to", "123456789@g.us", "--lock-wait", "0s"])
        self.assertEqual(popen.call_args_list[1].args[0], [
            button_send.WACLI_BIN, "send", "react", "--to", "123456789@g.us", "--id", "ABC",
            "--reaction", "🎧", "--lock-wait", "0s", "--sender", "15551234567@s.whatsapp.net"])


class SharedRecipientTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        tokens = iter(f"token-{index}" for index in range(100))
        self.setup = RecipientSetup(
            state_path=root / "state.json", contacts_path=root / "contacts.json",
            events_path=root / "events.jsonl", voice_request_path=root / "voice.json",
            account_reset_paths=(), token_factory=lambda: next(tokens),
        )
        self.contacts = ContactStore(root / "contacts.json")

    def test_wacli_people_keep_phone_labels_and_manual_numbers_become_whatsapp_chats(self):
        state = self.setup.reconcile([{"jid": "15551234567@s.whatsapp.net", "label": "Oma"}])
        self.assertEqual(state["recipients"][0]["label"], "+15551234567")
        self.setup.select_phone("+15557654321", name="Opa")
        self.assertEqual(self.contacts.load()["default_recipient"], "15557654321@s.whatsapp.net")

    def test_signal_people_keep_names_and_manual_numbers_use_the_resolved_id(self):
        state = self.setup.reconcile([{"jid": PERSON, "label": "Oma"}, {"jid": GROUP, "label": "Family"}])
        labels = {item["label"]: item["kind"] for item in state["recipients"]}
        self.assertEqual(labels, {"Oma": "person", "Family": "group"})
        self.setup.select_phone("+31611112222", name="Opa",
                                jid="33333333-3333-4333-8333-333333333333@signal")
        self.assertEqual(self.contacts.load()["default_recipient"],
                         "33333333-3333-4333-8333-333333333333@signal")
        with self.assertRaises(RecipientError):
            self.setup.add_phone("+31611112222", jid=GROUP)


class RelinkWatchTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.paths = {"count_path": root / "logged-out", "enabled_path": root / "enabled",
                      "configured_path": root / "configured"}
        self.paths["configured_path"].write_text("configured\n")

    def check(self, rpc, run):
        resets = []
        result = relink_watch.check(run=run, signal_rpc=rpc, channels=["1", "2"],
                                    reset=lambda **kwargs: resets.append(kwargs), **self.paths)
        return result, resets

    def test_signal_box_resets_after_two_clean_logouts_and_never_calls_wacli(self):
        wacli = mock.Mock(side_effect=AssertionError("wacli must not run"))
        with mock.patch.dict("os.environ", {"MSGBOX_TRANSPORT": "signal"}):
            self.assertEqual(self.check(FakeRpc({"listDevices": []}), wacli)[0], "authenticated")
            down = FakeRpc({"listAccounts": signal_client.SignalError("daemon_unavailable")})
            self.assertEqual(self.check(down, wacli)[0], "unknown")
            self.assertEqual(self.check(FakeRpc(accounts=[]), wacli)[0], "logged-out")
            result, resets = self.check(FakeRpc(accounts=[]), wacli)
        self.assertEqual(result, "relink")
        self.assertEqual(len(resets), 1)

    def test_wacli_box_still_asks_wacli_and_ignores_signal(self):
        rpc = mock.Mock(side_effect=AssertionError("Signal must not be asked"))
        answer = types.SimpleNamespace(returncode=0, stdout='{"data":{"authenticated":true}}')
        run = mock.Mock(return_value=answer)
        with mock.patch.dict("os.environ", {"MSGBOX_TRANSPORT": "wacli"}):
            self.assertEqual(self.check(rpc, run)[0], "authenticated")
        self.assertEqual(run.call_args.args[0], relink_watch.AUTH_COMMAND)


if __name__ == "__main__":
    unittest.main()
