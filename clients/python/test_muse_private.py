import os
import unittest
from unittest.mock import patch

import muse_installation as install


class PrivateReaderTests(unittest.TestCase):
    def test_invalid_role_and_port(self):
        for args in (("image", "create", 9011), ("video", "frame", 9012),
                     ("image", "input", 0), ("video", "lookup", 65536), ("video", "lookup", True)):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "invalid_private_reader"):
                install.private_server(*args)

    def test_no_foreign_secrets(self):
        for name in ("MUSE_IMAGE_TOKEN", "MUSE_VIDEO_INPUT_TOKEN", "MUSE_IMAGE_LOOKUP_TOKEN",
                     "MUSE_IMAGE_FRAME_TOKEN", "MUSE_MANAGEMENT_TOKEN", "VIDEO_PROJECT_SERVICE_TOKEN"):
            with self.subTest(name=name), patch.dict(os.environ, {name: "other"}, clear=True):
                with self.assertRaisesRegex(ValueError, "unexpected_private_credential"):
                    install.private_server("image", "input", 9012)

    def test_only_one_local_reader(self):
        for media, role, name in (("image", "input", "image_input_reader"),
                                  ("image", "lookup", "image_reader"), ("image", "frame", "image_frame_reader"),
                                  ("video", "lookup", "video_reader"), ("video", "input", "video_input_reader")):
            with self.subTest(name=name), patch.dict(os.environ, {}, clear=True), patch.object(install, name) as factory:
                cfg = install.private_server(media, role, 9011).config
                factory.assert_called_once_with()
                self.assertIs(cfg.app, factory.return_value)
                self.assertEqual((cfg.host, cfg.port, cfg.workers, cfg.ws), ("127.0.0.1", 9011, 1, "none"))
                self.assertFalse(cfg.access_log or cfg.proxy_headers or cfg.server_header)
