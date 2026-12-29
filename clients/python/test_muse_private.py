import os
import unittest
from unittest.mock import patch

import muse_installation as install


class PrivateReaderTests(unittest.TestCase):
    def test_invalid_role_and_port(self):
        for args in (("image", "create", 9011), ("video", "frame", 9012), ("video", "original", 9012),
                     ("image", "input", 0), ("video", "lookup", 65536), ("video", "lookup", True)):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "invalid_private_reader"):
                install.private_server(*args)

    def test_no_foreign_secrets(self):
        for name in ("MUSE_IMAGE_TOKEN", "MUSE_IMAGE_ORIGINAL_TOKEN", "MUSE_IMAGE_STUDIO_TOKEN", "MUSE_VIDEO_INPUT_TOKEN", "MUSE_IMAGE_LOOKUP_TOKEN",
                     "MUSE_IMAGE_FRAME_TOKEN", "MUSE_MANAGEMENT_TOKEN", "VIDEO_PROJECT_SERVICE_TOKEN"):
            with self.subTest(name=name), patch.dict(os.environ, {name: "other"}, clear=True):
                with self.assertRaisesRegex(ValueError, "unexpected_private_credential"):
                    install.private_server("image", "input", 9012)

    def test_original_reader_credentials_are_separate(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from uuid import UUID
        from muse_project import ProjectScope
        scope = ProjectScope(*(str(UUID(int=i)) for i in range(1, 5)))
        with TemporaryDirectory() as root, patch.dict(os.environ, {}, clear=True), \
                patch.object(install, "_domain", return_value=(object(), lambda *args: True)):
            os.environ.update(MUSE_IMAGE_JOURNAL=str(Path(root) / "journal.db"),
                              MUSE_ORG=scope.organization_id, MUSE_USER=scope.user_id,
                              MUSE_PROJECT=scope.project_id, MUSE_ACCOUNT="account",
                              MUSE_IMAGE_ORIGINAL_TOKEN="o"*32, MUSE_IMAGE_STUDIO_TOKEN="s"*32,
                              MUSE_IMAGE_STUDIO_ENDPOINT="https://studio.example/mcp",
                              IMAGE_PROJECT_SERVICE_TOKEN="p"*32, IMAGE_PROJECT_SERVICE_URL="https://project.example")
            app = install.private_server("image", "original", 9014).config.app
            self.assertEqual(app.path, "/internal/muse/project-original")
            with app.studio(scope) as reader:
                self.assertEqual(reader.scope, scope)
            for bad in ("", "o"*32, "p"*32):
                os.environ["MUSE_IMAGE_STUDIO_TOKEN"] = bad
                with self.assertRaises(ValueError):
                    install.private_server("image", "original", 9014)

    def test_only_one_local_reader(self):
        for media, role, name in (("image", "original", "image_original_reader"),
                                  ("image", "input", "image_input_reader"),
                                  ("image", "lookup", "image_reader"), ("image", "frame", "image_frame_reader"),
                                  ("video", "lookup", "video_reader"), ("video", "input", "video_input_reader")):
            with self.subTest(name=name), patch.dict(os.environ, {}, clear=True), patch.object(install, name) as factory:
                cfg = install.private_server(media, role, 9011).config
                factory.assert_called_once_with()
                self.assertIs(cfg.app, factory.return_value)
                self.assertEqual((cfg.host, cfg.port, cfg.workers, cfg.ws), ("127.0.0.1", 9011, 1, "none"))
                self.assertFalse(cfg.access_log or cfg.proxy_headers or cfg.server_header)
