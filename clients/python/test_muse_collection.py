import asyncio
from contextlib import closing
from pathlib import Path
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from muse_collection import _exclusive, _station, collection_session
from muse_journal import ProjectJournal
from muse_project import ProjectMismatch


class CollectionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve() / "orders.db"
        self.enterContext(patch.dict(os.environ, {
            "MUSE_VIDEO_JOURNAL": str(self.path), "MUSE_VIDEO_TOKEN": "v"*32,
            "MUSE_ORG": "org", "MUSE_USER": "owner", "MUSE_PROJECT": "project",
            "MUSE_ACCOUNT": "account", "VIDEO_PROJECT_SERVICE_TOKEN": "p"*32,
            "VIDEO_PROJECT_SERVICE_URL": "https://project",
            "VIDEO_ARTIFACT_SERVICE_URL": "https://station/",
            "VIDEO_ARTIFACT_SERVICE_TOKEN": "a"*32,
        }))
        self.send = self.enterContext(patch("muse_collection.collect_original", return_value="fixed"))
        ProjectJournal(self.path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO muse_project_intents VALUES(?,?,?,?,?,?)",
                       ("org","video","task","key","{}",1))
            db.execute("INSERT INTO muse_project_receipts VALUES(?,?,?,?,?,?,?,?)",
                       ("org","video","task","call","account","job","succeeded",""))

    async def test_restart_never_replays_failed_request(self):
        self.send.side_effect = [TimeoutError(), "fixed"]
        async with collection_session("video", lambda *_: True) as dispatch:
            self.send.assert_not_called()
            with self.assertRaises(TimeoutError):
                await dispatch("request", "task", 0)
        with self.assertRaisesRegex(ProjectMismatch, "unavailable"):
            await dispatch("fresh", "task", 0)
        async with collection_session("video", lambda *_: True) as new:
            with self.assertRaisesRegex(ProjectMismatch, "replayed"):
                await new("request", "task", 0)
            with self.assertRaisesRegex(ProjectMismatch, "unknown_order"):
                await new("fresh", "other", 0)
            self.assertEqual(await new("fresh", "task", 0), "fixed")
        self.assertEqual(self.send.call_count, 2)

    async def test_no_implicit_policy_or_integer_coercion(self):
        with self.assertRaises(ProjectMismatch):
            async with collection_session("video", None):
                self.fail()
        async with collection_session("video", lambda *_: 1) as dispatch:
            for slot in [True, -1, 2**63, "0", 0]:
                with self.assertRaises(ProjectMismatch):
                    await dispatch("first", "task", slot)
        self.send.assert_not_called()

    async def test_cancellation_cannot_free_the_worker_early(self):
        started, finish = threading.Event(), threading.Event()

        def collect(*args, **kwargs):
            started.set()
            if not finish.wait(10):
                raise AssertionError("worker stalled")

        self.send.side_effect = collect
        async with collection_session("video", lambda *_: True) as dispatch:
            pending = asyncio.create_task(dispatch("a", "task", 0))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 5))
                pending.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await pending
                with self.assertRaisesRegex(ProjectMismatch, "unavailable"):
                    await dispatch("b", "task", 0)
                async with collection_session("video", lambda *_: True) as other:
                    with self.assertRaisesRegex(ProjectMismatch, "busy"):
                        await other("b", "task", 0)
            finally:
                finish.set()
        self.send.assert_called_once()

    async def test_independent_process_exit_releases_lock(self):
        code = ("import os,sys; from pathlib import Path; from muse_collection import _exclusive; "
                "guard=_exclusive(Path(sys.argv[1])); guard.__enter__(); print('ready',flush=True); "
                "sys.stdin.readline(); os._exit(0)")
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-c", code, str(self.path), cwd=Path(__file__).parent,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        try:
            self.assertEqual((await asyncio.wait_for(child.stdout.readline(), 10)).strip(), b"ready")
            with self.assertRaisesRegex(ProjectMismatch, "busy"):
                with _exclusive(self.path):
                    self.fail()
        finally:
            child.stdin.close()
            await asyncio.wait_for(child.wait(), 10)
        self.assertEqual(child.returncode, 0)
        with _exclusive(self.path):
            pass

    async def test_configuration_and_lock_release(self):
        with _station("video") as client:
            self.assertEqual(str(client.base_url).rstrip("/"), "https://station")
            self.assertEqual(client.base_url.raw_path, b"/")
            self.assertFalse(client.follow_redirects)
            self.assertEqual(client.headers["authorization"], "Bearer " + "a"*32)
        with _exclusive(self.path):
            with self.assertRaisesRegex(ProjectMismatch, "busy"):
                with _exclusive(self.path):
                    self.fail()
        with _exclusive(self.path):
            pass
