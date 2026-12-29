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
    def test_frame_database_cannot_initialize_or_write(self):
        from muse_installation import _ReadOnlyImageView
        with TemporaryDirectory() as folder:
            view = _ReadOnlyImageView()
            view.db_path = Path(folder) / "image #1.db"
            with self.assertRaises(ValueError), view._get_conn():
                self.fail("missing image database was created")
            self.assertFalse(view.db_path.exists())
            from contextlib import closing
            with closing(sqlite3.connect(view.db_path)) as db, db:
                db.execute("CREATE TABLE slots (idx INTEGER)")
                db.execute("INSERT INTO slots VALUES (1)")
            with view._get_conn() as db:
                self.assertEqual(db.execute("SELECT idx FROM slots").fetchone()["idx"], 1)
                for sql in ("DELETE FROM slots", "CREATE TABLE content_ratings (id TEXT)"):
                    with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                        db.execute(sql)
            with self.assertRaises(sqlite3.ProgrammingError):
                db.execute("SELECT 1")

    def test_creation_only_during_verified_host_lifetime(self):
        from types import SimpleNamespace
        from muse_installation import creation_session
        for media in ("image", "video"):
            with self.subTest(media=media), TemporaryDirectory() as root:
                domain = media.upper()
                prefix = "MUSE_" + domain + "_"
                env = {prefix+"JOURNAL": str(Path(root) / "journal.db"), prefix+"TOKEN": "e"*32,
                       "MUSE_ORG": "org", "MUSE_USER": "owner", "MUSE_PROJECT": "project",
                       "MUSE_ACCOUNT": "account", "MUSE_ORIGIN": "https://orders",
                       domain+"_PROJECT_SERVICE_TOKEN": "p"*32, domain+"_PROJECT_SERVICE_URL": "https://project"}
                if media == "video":
                    env.update(MUSE_IMAGE_FRAME_ORIGIN="https://image", MUSE_IMAGE_FRAME_TOKEN="f"*32)
                decision = lambda *args: True
                mcp = SimpleNamespace(muse_execution_policy=decision)
                with patch.dict(os.environ, env, clear=True):
                    with self.assertRaises(ValueError), creation_session(mcp, media, ["e"*32]):
                        self.fail("shared dashboard credential")
                    with creation_session(mcp, media):
                        old = mcp.muse_host
                        self.assertEqual(old.select_frame is not None, media == "video")
                        args = (old.scope, media, old.account, "key", "muse-"+media+"-2", "a"*64)
                        self.assertTrue(old.allowed(*args))
                        with self.assertRaises(ValueError), creation_session(mcp, media):
                            self.fail("overlapping host")
                        mcp.muse_execution_policy = None
                        self.assertFalse(old.allowed(*args))
                        mcp.muse_execution_policy = decision
                    self.assertFalse(hasattr(mcp, "muse_host"))
                    with creation_session(mcp, media):
                        self.assertFalse(old.allowed(*args))
                        self.assertTrue(mcp.muse_host.allowed(*args))
                    for policy in (lambda *args: 1, lambda *args: 1/0):
                        mcp.muse_execution_policy = policy
                        with creation_session(mcp, media):
                            self.assertFalse(mcp.muse_host.allowed(*args))
                    if media == "video":
                        for bad in ({"MUSE_IMAGE_FRAME_ORIGIN": ""}, {"MUSE_IMAGE_FRAME_TOKEN": ""},
                                    {"MUSE_IMAGE_FRAME_TOKEN": "p"*32}, {"MUSE_IMAGE_FRAME_TOKEN": "e"*32},
                                    {"MUSE_IMAGE_FRAME_ORIGIN": "http://remote"}):
                            with patch.dict(os.environ, bad), self.assertRaises(ValueError), creation_session(mcp, media):
                                self.fail("untrusted frame reader")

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
