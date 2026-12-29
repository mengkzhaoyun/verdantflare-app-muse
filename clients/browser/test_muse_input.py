from email.message import Message
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from muse_composer import ComposerStopped
from muse_input import installed_submission, text_loader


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


class InstallationTests(unittest.TestCase):
    def setUp(self):
        self.env = dict(MUSE_ORG="org", MUSE_USER="owner", MUSE_PROJECT="project", MUSE_ACCOUNT="account",
                        MUSE_IMAGE_INPUT_ORIGIN="https://image", MUSE_IMAGE_INPUT_TOKEN="i"*32,
                        MUSE_VIDEO_INPUT_ORIGIN="https://video", MUSE_VIDEO_INPUT_TOKEN="v"*32)

    def test_no_submission_from_configuration_alone(self):
        with patch.dict("os.environ", self.env, clear=True) as env:
            self.assertIsNone(installed_submission())
            self.assertFalse(any("_INPUT_" in key for key in env))
        with patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(installed_submission(observe=lambda: None))

    def test_partial_and_shared_credentials_rejected(self):
        for changes in (dict(MUSE_ACCOUNT=""), dict(MUSE_IMAGE_INPUT_ORIGIN=""),
                        dict(MUSE_VIDEO_INPUT_TOKEN=""), dict(MUSE_VIDEO_INPUT_TOKEN="i"*32),
                        dict(MUSE_VIDEO_LOOKUP_TOKEN="i"*32), dict(MUSE_IMAGE_FRAME_TOKEN="v"*32),
                        dict(MUSE_VIDEO_TOKEN="v"*32), dict(IMAGE_PROJECT_SERVICE_TOKEN="v"*32),
                        dict(MUSE_IMAGE_ORIGINAL_TOKEN="i"*32), dict(MUSE_IMAGE_IMPORT_TOKEN="v"*32),
                        dict(MUSE_MANAGEMENT_TOKEN="i"*32), dict(MUSE_IMAGE_INPUT_ORIGIN="http://image")):
            with patch.dict("os.environ", {**self.env, **changes}, clear=True) as env:
                with self.assertRaises(ValueError):
                    installed_submission(observe=lambda: None)
                self.assertFalse(any("_INPUT_" in key for key in env))

    def test_domain_selection_is_fixed_before_opening_the_socket(self):
        with patch.dict("os.environ", self.env, clear=True) as env, patch("muse_dispatch.serve_submission") as serve:
            with patch("muse_input.text_loader", side_effect=lambda **cfg: lambda **query: cfg):
                observer = lambda: None
                submit = installed_submission(observe=observer)
            self.assertFalse(any("_INPUT_" in key for key in env))
            env["MUSE_VIDEO_INPUT_ORIGIN"] = "https://other"
            submit(None, None, None)
            self.assertIs(serve.call_args.kwargs["observe"], observer)
            load = serve.call_args.kwargs["load"]
            for domain in ("image", "video"):
                self.assertEqual(load(media=domain), dict(media=domain, origin="https://"+domain,
                                 token=domain[0]*32, organization="org", user="owner",
                                 project="project", account="account"))
            with self.assertRaises(ComposerStopped):
                load(media="other")

    def test_only_supported_installed_domains_advertise_operations(self):
        def observe():
            pass
        with patch.dict("os.environ", self.env, clear=True):
            self.assertEqual(installed_submission(observe=observe).operations, ())
        observe.operations = ("image.generate", "video.generate", "image.unknown")
        del self.env["MUSE_VIDEO_INPUT_TOKEN"], self.env["MUSE_VIDEO_INPUT_ORIGIN"]
        with patch.dict("os.environ", self.env, clear=True):
            self.assertEqual(installed_submission(observe=observe).operations, ("image.generate",))

    def test_image_only_never_falls_back_for_video(self):
        del self.env["MUSE_VIDEO_INPUT_TOKEN"], self.env["MUSE_VIDEO_INPUT_ORIGIN"]
        with patch.dict("os.environ", self.env, clear=True), patch("muse_dispatch.serve_submission") as serve:
            installed_submission(observe=lambda: None)(None, None, None)
            load = serve.call_args.kwargs["load"]
            with self.assertRaises(ComposerStopped):
                load(media="video")
