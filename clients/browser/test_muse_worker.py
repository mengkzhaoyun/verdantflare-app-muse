"""Private controller tests. All browser traffic is synthetic."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from muse_composer import ComposerStopped
from muse_desktop import Controller, Viewer, PROXY
from muse_worker import idle_profile, managed_session


class WorkerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.scope = "1"*64
        self.owner = Controller(Path(temp.name), Mock(), lambda: True)
        self.owner.handle("status", dict(scope=self.scope))
        self.folder = self.owner.root / self.scope
        (self.folder / "profile").mkdir(parents=True)
        self.owner.salt = "00"*32
        self.owner.viewer.address.return_value = "owner@example.invalid"
        self.owner.observe("check", self.folder)
        self.proof = self.owner.observe("confirm", self.folder)
        self.params = dict(media="image", check_account=lambda proof: proof == self.proof,
                           claim=Mock(), observe=Mock(), pin=Mock())

    def open(self):
        return self.owner.handle("open", dict(scope=self.scope, session_id="",
                                              revision=self.owner.revision))[0]

    def test_manual_has_priority(self):
        with idle_profile(self.owner, self.scope) as (_, cancel):
            with self.assertRaisesRegex(ComposerStopped, "desktop_busy"):
                with idle_profile(self.owner, self.scope):
                    self.fail()
            self.assertEqual(self.open(), 409)
            self.assertTrue(cancel.is_set())
            self.owner.viewer.start.assert_not_called()
        self.assertEqual(self.open(), 200)
        with self.assertRaisesRegex(ComposerStopped, "desktop_busy"):
            with idle_profile(self.owner, self.scope):
                self.fail()

    def test_other_scope_and_missing_binding(self):
        with self.assertRaisesRegex(ComposerStopped, "scope_changed"):
            with idle_profile(self.owner, "2"*64):
                self.fail()
        (self.folder / "binding.json").unlink()
        with self.assertRaisesRegex(ComposerStopped, "binding_required"):
            with idle_profile(self.owner, self.scope):
                self.fail()
        self.assertFalse((self.folder / "binding.json").exists())

    def test_offline(self):
        self.owner.probe = lambda: False
        with patch("muse_worker.Viewer") as factory:
            with self.assertRaisesRegex(ComposerStopped, "proxy_or_session_unavailable"):
                with managed_session(self.owner, self.scope, **self.params):
                    self.fail()
            factory.assert_not_called()
        self.assertIsNone(self.owner.worker_cancel)

    def test_account_changed(self):
        with patch("muse_worker.Viewer") as factory:
            viewer = factory.return_value
            viewer.address.return_value = "other@example.invalid"
            with self.assertRaisesRegex(ComposerStopped, "binding_mismatch"):
                with managed_session(self.owner, self.scope, **self.params):
                    self.fail()
            viewer.stop.assert_called_once()
            self.params["claim"].assert_not_called()
        self.assertIsNone(self.owner.worker_cancel)

    def test_profile_and_proxy(self):
        with patch("playwright.sync_api.sync_playwright") as pw:
            launch = pw.return_value.start.return_value.chromium.launch_persistent_context
            launch.return_value.pages = [Mock()]
            launch.return_value.pages[0].goto.return_value.status = 200
            viewer = Viewer()
            viewer.launch(self.folder / "profile", interactive=False)
            self.assertEqual(launch.call_args.args, (str(self.folder / "profile"),))
            self.assertEqual(launch.call_args.kwargs["proxy"], {"server": PROXY, "bypass": "<-loopback>"})
            self.assertTrue(launch.call_args.kwargs["headless"])
            self.assertIsNone(viewer.x)
            viewer.stop()

    def test_live_lease_is_revoked_before_claim(self):
        for action in ("takeover", "replace"):
            with self.subTest(action=action), patch("muse_worker.Viewer") as factory:
                viewer = factory.return_value
                viewer.address.return_value = "owner@example.invalid"
                viewer.linked = None
                page = viewer.home
                page.url = "https://muse.ai/"
                page.is_closed.return_value = False
                viewer.browser.pages = [page]
                page.locator.return_value.count.return_value = 0
                page.locator.return_value.filter.return_value.count.return_value = 0
                field = page.get_by_role.return_value
                field.count.return_value = 1
                field.input_value.return_value = ""
                box = field.locator.return_value
                box.locator.return_value.count.side_effect = [1, 0]
                box.locator.return_value.evaluate.return_value = 0
                notices = box.get_by_text.return_value
                notices.or_.return_value = notices
                notices.filter.return_value.count.return_value = 0
                with managed_session(self.owner, self.scope, **self.params) as sender:
                    if action == "takeover":
                        self.assertEqual(self.open(), 409)
                    else:
                        (self.folder / "binding.json").write_text("{}")
                    with self.assertRaisesRegex(ComposerStopped, "owner_or_grant_changed"):
                        sender.send_once("test")
                self.params["claim"].assert_not_called()
                viewer.stop.assert_called_once()
                self.assertIsNone(self.owner.worker_cancel)
