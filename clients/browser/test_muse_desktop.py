import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from muse_desktop import Controller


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

    def test_changed_during_confirmation(self):
        self.call("open")
        self.assertEqual(self.call("check")["state"], "confirm")
        self.viewer.address.return_value = "other@example.invalid"
        self.assertEqual(self.call("confirm")["state"], "confirm")
        self.assertFalse(list(self.root.rglob("binding.json")))
        self.viewer.address.return_value = None
        self.assertEqual(self.call("check")["state"], "verify")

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
