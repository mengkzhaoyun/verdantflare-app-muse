from email.message import Message
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from muse_composer import ComposerStopped
from muse_input import text_loader


class InputTest(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(organization="org", user="owner", project="project", media="image",
                        account="account", origin="https://private", token="t"*32)
        self.params = dict(project_id="project", model="muse-image-2", engine="muse", prompt="雪山")
        conn = patch("muse_input.HTTPSConnection")
        self.connection = conn.start()
        self.addCleanup(conn.stop)
        self.load = text_loader(**self.cfg)
        self.result = self.connection.return_value.getresponse.return_value
        self.result.status = 200
        self.result.headers = Message()
        self.result.headers["Content-Type"] = "application/json"
        self.result.headers["Cache-Control"] = "no-store"

    def fetch(self, *, params=None, mutate=False, project="project"):
        data = dict(params or self.params)
        digest = sha256(json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if mutate:
            data["prompt"] = "changed"
        fields = ["input-v1", "org", "owner", project, "image", "account", "task", "key", digest]
        self.result.read.return_value = json.dumps([fields, data]).encode()
        return self.load(media="image", account="account", task_id="task", key="key", digest=digest)

    def test_invalid_domain_trust(self):
        with patch.dict("os.environ", MUSE_DOMAIN_CA_FILE="relative.pem"):
            with self.assertRaisesRegex(ValueError, "invalid_domain_ca"):
                text_loader(**self.cfg)
        self.connection.assert_not_called()

    def test_binding_and_no_redirect(self):
        row = self.fetch()
        self.assertEqual(row.arguments()["parameters"], self.params)
        self.result.status = 307
        with self.assertRaises(ComposerStopped):
            self.fetch()
        self.assertEqual(self.connection.call_count, 2)
        self.assertEqual(self.connection.return_value.close.call_count, 2)

    def test_reject_changed_input(self):
        for options in (dict(mutate=True), dict(project="wrong"),
                        dict(params=dict(self.params, artifact_id="unexpected"))):
            with self.assertRaises(ComposerStopped):
                self.fetch(**options)
        del self.result.headers["Cache-Control"]
        with self.assertRaises(ComposerStopped):
            self.fetch()

    def test_fixed_installation(self):
        for value in ("http://private", "https://user@private", "https://private/?q", "https://private:65536"):
            with self.assertRaises(ValueError):
                text_loader(**dict(self.cfg, origin=value))
        with self.assertRaises(ComposerStopped):
            self.load(media="video", account="account", task_id="task", key="key", digest="a"*64)
        self.connection.assert_not_called()
