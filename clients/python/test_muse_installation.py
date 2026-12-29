import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from muse_installation import image_reader, text_host, video_reader, _ImageReader
from muse_journal import IntentReader
from muse_task import TextScope


class InstallationTest(unittest.TestCase):
    def test_invalid_frame_domain_trust(self):
        from muse_installation import frame_selector
        select = frame_selector("https://image", "x"*32)
        with TemporaryDirectory() as root, patch("muse_installation.httpx.Client") as client:
            bad = Path(root) / "bad.pem"
            bad.write_bytes(b"invalid")
            for path in ("relative.pem", str(bad), str(bad)+".missing"):
                with patch.dict(os.environ, MUSE_DOMAIN_CA_FILE=path), self.assertRaises((ValueError, OSError)):
                    select(TextScope("org", "user", "proj"), "account", "artifact")
            client.assert_not_called()

    def test_partial_or_shared_credentials_do_not_initialize_journal(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "muse.db"
            for media, reader in (("image", image_reader), ("video", video_reader)):
                prefix = "MUSE_" + media.upper() + "_"
                project = media.upper() + "_PROJECT_SERVICE_"
                env = {prefix+"JOURNAL": str(path), "MUSE_ORG": "org", "MUSE_USER": "owner",
                       "MUSE_PROJECT": "project", "MUSE_ACCOUNT": "account",
                       project+"TOKEN": "p"*32, project+"URL": "https://project",
                       prefix+"TOKEN": "e"*32, prefix+"LOOKUP_TOKEN": "l"*32,
                       "MUSE_ORIGIN": "https://muse"}
                for bad in ({prefix+"INPUT_TOKEN": "l"*32}, {prefix+"BUDGET_TOKEN": "l"*32}, {prefix+"TOKEN": "l"*32},
                            {project+"TOKEN": "l"*32}, {project+"URL": ""},
                            {prefix+"LOOKUP_TOKEN": ""}, {prefix+"JOURNAL": "relative"}):
                    with patch.dict(os.environ, env | bad, clear=True), self.assertRaises(ValueError):
                        reader()
                for bad in ({prefix+"TOKEN": ""}, {"MUSE_ORIGIN": "http://remote"},
                            {prefix+"TOKEN": "p"*32}, {prefix+"BUDGET_TOKEN": "e"*32},
                            {"MUSE_USER": ""}, {"MUSE_PROJECT": ""}):
                    with patch.dict(os.environ, env | bad, clear=True), self.assertRaises(ValueError):
                        text_host(media, allowed=lambda *_: True)
                with patch.dict(os.environ, env, clear=True), self.assertRaises(ValueError):
                    text_host(media, allowed=None)
                self.assertFalse(path.exists())

    def test_missing_task_and_journal_stay_missing(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "missing.db"
            with self.assertRaises(sqlite3.OperationalError):
                _ImageReader(path).get("task")
            with self.assertRaises(sqlite3.OperationalError):
                IntentReader(path).load(None, media="image", scope=TextScope("o", "u", "p"),
                                        account="account", task="task")
            self.assertFalse(path.exists())
