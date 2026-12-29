import json
import os
import socket
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from muse_desktop import Controller


class WorkerTests(unittest.TestCase):
    def test_desktop_environment(self):
        from muse_desktop import prepare_desktop_environment
        with patch.dict(os.environ, {"MUSE_ACCOUNT": "anonymous", "MUSE_USER": "owner",
                                     "MUSE_IMAGE_INPUT_TOKEN": "private", "PATH": "/bin"}, clear=True):
            prepare_desktop_environment()
            self.assertEqual(dict(os.environ), {"HOME": "/tmp", "DISPLAY": ":1", "PATH": "/bin"})

    @unittest.skipUnless(hasattr(socket, "AF_UNIX"), "requires Unix sockets")
    def test_private_workers(self):
        from muse_desktop import private_workers

        def operation(marker):
            def handle(owner, source, sink):
                sink.write(marker + source.readline(32))
            return handle

        def read(path):
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(3)
                client.connect(str(path))
                client.sendall(b"test\n")
                return client.recv(32)

        with TemporaryDirectory() as tmp, patch("muse_desktop.CONTROL", Path(tmp)/"control.sock"):
            submit, original = Path(tmp)/"submit.sock", Path(tmp)/"original.sock"
            with socket.socket(socket.AF_UNIX) as old:
                old.bind(str(submit))
            with private_workers(None, operation(b"read")):
                self.assertFalse(submit.exists())
                self.assertEqual(read(original), b"readtest\n")
            with private_workers(None, operation(b"read"), submit=operation(b"send")):
                self.assertEqual(submit.stat().st_mode & 0o777, 0o600)
                self.assertEqual(read(submit), b"sendtest\n")
                self.assertEqual(read(original), b"readtest\n")
            self.assertFalse(submit.exists() or original.exists())


class DesktopTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.viewer = Mock()
        self.viewer.running.return_value = True
        self.viewer.address.return_value = "sample@example.invalid"
        self.probe = Mock(return_value=True)
        self.restart()

    def restart(self):
        self.ctrl = Controller(self.root, self.viewer, self.probe)
        self.call("status")

    def call(self, action, status=200, **changes):
        req = dict(scope="1" * 64, revision=self.ctrl.revision, session_id=self.ctrl.session)
        code, data = self.ctrl.handle(action, dict(req, **changes))
        self.assertEqual(code, status)
        self.assertNotIn("@", json.dumps({k: v for k, v in data.items() if k != "email"}))
        if status != 200:
            self.assertNotIn("email", data)
        return data

    def test_operations_require_idle_current_binding_and_live_sender(self):
        import threading
        self.ctrl.sender_operations = ("image.generate",)
        self.assertNotIn("sender_operations", self.call("status"))
        self.call("open")
        self.call("check")
        self.call("confirm")
        self.assertNotIn("sender_operations", self.call("status"))
        self.call("close")
        self.assertEqual(self.call("status")["sender_operations"], ("image.generate",))
        self.ctrl.worker_cancel = threading.Event()
        self.ctrl.worker_cancel.set()
        self.assertNotIn("sender_operations", self.call("status"))
        self.ctrl.worker_cancel = None
        self.ctrl.sender_operations = ()
        self.assertNotIn("sender_operations", self.call("status"))

    def test_installation_rechecks_owner_without_navigation_or_session_renewal(self):
        self.call("open")
        self.call("check")
        self.call("installation", 403)
        verified = self.call("confirm")
        last = self.ctrl.last
        self.viewer.address.reset_mock()
        proof = self.call("installation")
        self.viewer.address.assert_called_once_with(navigate=False)
        self.assertEqual(proof["account_proof"], verified["account_proof"])
        self.assertNotIn("email", proof)
        self.probe.return_value = False
        self.call("installation", 403)
        self.probe.return_value = True
        for changed in ("other@example.invalid", None):
            self.viewer.address.return_value = changed
            self.call("installation", 403)
        self.viewer.address.return_value = "sample@example.invalid"
        binding = next(self.root.rglob("binding.json"))
        binding.write_text("{}")
        self.call("installation", 403)
        self.assertEqual(binding.read_text(), "{}")
        self.assertEqual(self.ctrl.last, last)
        self.assertEqual(self.ctrl.revision, verified["revision"])
        self.assertEqual(self.ctrl.session, verified["session_id"])
        self.viewer.stop.assert_not_called()
        self.call("close")
        self.call("installation", 403)

    def test_owner_email_is_complete_and_memory_only(self):
        email = "Sample+Owner@example.invalid"
        self.viewer.address.return_value = email
        self.call("open")
        self.assertEqual(self.call("check")["email"], email)
        self.assertEqual(self.call("close")["email"], email)
        self.assertFalse(self.call("status")["checked_at"])
        self.call("open")
        self.call("check")
        self.assertEqual(self.call("confirm")["email"], email)
        self.call("close")
        self.assertEqual(self.call("status")["email"], email)
        self.assertNotIn("@", next(self.root.rglob("binding.json")).read_text())
        self.restart()
        self.assertFalse(self.call("status")["email"])
        self.call("open")
        self.viewer.address.return_value = email.lower()
        self.assertEqual(self.call("check")["state"], "verified")
        self.viewer.address.return_value = "another@example.invalid"
        self.assertFalse(self.call("check")["email"])
        self.assertFalse(self.call("close")["checked_at"])

    def test_binding_reopened_and_wrong_owner(self):
        initial = self.call("open")
        self.assertTrue(initial["open"])
        self.call("open", 409)
        self.call("status", 403, scope="2" * 64)
        self.call("confirm", 409)
        self.assertEqual(self.call("check")["state"], "confirm")
        self.assertEqual(self.call("confirm")["state"], "verified")
        binding = next(self.root.rglob("binding.json"))
        original = binding.read_bytes()
        self.assertNotIn(b"sample", original)
        self.assertFalse(self.call("close")["open"])
        self.restart()
        self.call("open")
        self.call("close", 409, revision=initial["revision"], session_id=initial["session_id"])
        self.assertEqual(self.call("check")["state"], "verified")
        self.viewer.address.return_value = "other@example.invalid"
        self.assertEqual(self.call("check")["state"], "mismatch")
        self.call("confirm", 409)
        self.assertEqual(binding.read_bytes(), original)

    def test_only_current_verified_actions_supply_stable_private_proof(self):
        self.call("open")
        self.assertNotIn("account_proof", self.call("check"))
        proof = self.call("confirm")["account_proof"]
        self.assertRegex(proof, "^[0-9a-f]{64}$")
        self.assertNotIn(proof, next(self.root.rglob("binding.json")).read_text())
        self.assertEqual(proof, self.call("status")["account_proof"])
        self.assertNotIn("account_proof", self.call("close"))
        self.restart()
        self.call("open")
        self.assertEqual(proof, self.call("check")["account_proof"])
        self.viewer.address.return_value = "changed@example.invalid"
        self.assertNotIn("account_proof", self.call("check"))

    def test_invalid_binding_cannot_supply_account_proof(self):
        self.call("open")
        self.call("check")
        self.call("confirm")
        binding = next(self.root.rglob("binding.json"))
        binding.write_text('{"salt":"","fingerprint":""}')
        with self.assertRaises(ValueError):
            self.call("check")

    def test_interrupted_binding_never_publishes_partial_owner(self):
        self.call("open")
        self.call("check")
        with patch("muse_desktop.os.fsync", side_effect=OSError("storage unavailable")):
            self.call("confirm", 503)
        self.viewer.stop.assert_not_called()
        self.call("close")
        self.assertFalse(list(self.root.rglob("binding*")))
        self.restart()
        self.call("open")
        self.assertEqual(self.call("check")["state"], "confirm")
        self.assertEqual(self.call("confirm")["state"], "verified")
        binding, = self.root.rglob("binding*")
        self.assertEqual(binding.name, "binding.json")

    def test_write_failure_keeps_takeover_but_requires_fresh_check(self):
        initial = self.call("open")
        pending = self.call("check")
        with self.assertLogs("muse_desktop", level="WARNING") as events, patch(
                "muse_desktop.os.link", side_effect=OSError("private account and path")):
            self.assertEqual(self.call("confirm", 503), {})
        self.assertEqual(events.output, ["WARNING:muse_desktop:desktop confirm binding_write_failed"])
        status = self.call("status")
        self.assertEqual(status["session_id"], initial["session_id"])
        self.assertNotEqual(status["revision"], pending["revision"])
        self.assertTrue(status["open"])
        self.assertFalse(status["checked_at"] or status["email"])
        self.assertNotIn("account_proof", status)
        self.assertNotIn("verification_id", status)
        self.assertFalse(list(self.root.rglob("binding*")))
        self.call("confirm", 409, revision=pending["revision"])
        self.call("confirm", 409)
        self.assertEqual(self.call("check")["state"], "confirm")
        self.assertEqual(self.call("confirm")["state"], "verified")
        self.viewer.start.assert_called_once()
        self.viewer.stop.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "directory fsync")
    def test_directory_sync_failure_rechecks_published_binding(self):
        self.call("open")
        self.call("check")
        with patch("muse_desktop.os.fsync", side_effect=[None, OSError("directory")]):
            self.call("confirm", 503)
        binding, = self.root.rglob("binding*")
        before = binding.read_bytes()
        self.assertNotIn("account_proof", self.call("status"))
        self.viewer.address.return_value = "another@example.invalid"
        self.assertEqual(self.call("check")["state"], "mismatch")
        self.viewer.address.return_value = "sample@example.invalid"
        with patch("muse_desktop.os.fsync", side_effect=OSError("still unavailable")):
            self.call("check", 503)
        self.assertNotIn("account_proof", self.call("status"))
        self.assertEqual(self.call("check")["state"], "verified")
        self.assertEqual(binding.read_bytes(), before)
        self.viewer.stop.assert_not_called()

    def test_partial_write_does_not_block_next_confirmation(self):
        def interrupted_dump(value, stream):
            stream.write('{"salt":')
            raise OSError("write interrupted")

        self.call("open")
        self.call("check")
        with patch("muse_desktop.json.dump", side_effect=interrupted_dump):
            self.call("confirm", 503)
        self.viewer.stop.assert_not_called()
        self.call("close")
        self.assertFalse(list(self.root.rglob("binding*")))
        self.restart()
        self.call("open")
        self.assertEqual(self.call("check")["state"], "confirm")
        self.assertEqual(self.call("confirm")["state"], "verified")

    def test_binding_publication_never_replaces_another_owner(self):
        self.call("open")
        self.call("check")
        original = json.dumps(dict(salt="a" * 64, fingerprint="b" * 64))
        link = os.link

        def concurrent_write(source, destination):
            destination.write_text(original)
            link(source, destination)

        with patch("muse_desktop.os.link", side_effect=concurrent_write):
            self.call("confirm", 503)
        self.assertEqual(self.call("check")["state"], "mismatch")
        self.viewer.stop.assert_not_called()
        self.call("close")
        binding, = self.root.rglob("binding*")
        self.assertEqual(binding.read_text(), original)
        self.restart()
        self.call("open")
        self.assertEqual(self.call("check")["state"], "mismatch")

    def test_changed_during_confirmation(self):
        self.call("open")
        self.assertEqual(self.call("check")["state"], "confirm")
        self.viewer.address.return_value = "other@example.invalid"
        self.assertEqual(self.call("confirm")["state"], "confirm")
        self.assertFalse(list(self.root.rglob("binding.json")))
        self.viewer.address.return_value = None
        self.assertEqual(self.call("check")["state"], "verify")

    def test_interactive_check_gets_time_to_confirm_but_poll_does_not_extend(self):
        with patch("muse_desktop.time.monotonic") as clock:
            clock.return_value = 100
            self.call("open")
            clock.return_value = 999

            def slow_address(**_):
                clock.return_value = 1005
                return "sample@example.invalid"

            self.viewer.address.side_effect = slow_address
            self.assertEqual(self.call("check")["state"], "confirm")
            self.ctrl.expire()  # The server runs expire immediately after the reply.
            self.assertTrue(self.call("status")["open"])
            self.assertFalse(list(self.root.rglob("binding.json")))
            self.viewer.address.side_effect = None
            clock.return_value = 1904
            self.assertEqual(self.call("confirm")["state"], "verified")
            clock.return_value = 1906
            self.assertTrue(self.call("status")["open"])
            clock.return_value = 2805
            self.assertFalse(self.call("status")["open"])
            self.assertTrue(self.call("status")["checked_at"])

    def test_stale_session_cannot_extend_takeover(self):
        with patch("muse_desktop.time.monotonic") as clock:
            clock.return_value = 100
            self.call("open")
            clock.return_value = 999
            self.call("check", status=409, revision="stale")
            clock.return_value = 1001
            self.call("check", status=409)
            self.assertFalse(self.call("status")["open"])
            self.viewer.address.assert_not_called()

    def test_outage_and_expiry(self):
        self.probe.return_value = False
        self.assertEqual(self.call("open")["state"], "offline")
        self.viewer.start.assert_not_called()
        self.probe.return_value = True
        self.call("open")
        self.ctrl.last -= 901
        self.assertFalse(self.call("status")["open"])
        self.call("open")
        self.probe.return_value = False
        self.assertFalse(self.call("check")["open"])
        self.assertEqual(self.viewer.stop.call_count, 2)
