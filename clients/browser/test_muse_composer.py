"""Offline Chromium checks for the private browser sender."""
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import unittest

from playwright.sync_api import sync_playwright
from muse_composer import AcceptanceUnknown, Attachment, Composer, ComposerStopped, Trace

HTML = """<!doctype html><meta charset=utf-8>
<div role="button">
<input type=file multiple><textarea aria-label="消息"></textarea>
<button aria-label="附加文件"></button>
<button aria-label="发送" disabled>发送</button>
</div>
<script>
const field=document.querySelector('textarea'),send=document.querySelector('[aria-label=发送]');
let submissions=0;
field.oninput=()=>send.disabled=!field.value;
send.onclick=()=>{submissions++;field.value='';send.disabled=true};
</script>"""


class BrowserSenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(headless=True)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        context = self.browser.new_context(service_workers="block")
        self.addCleanup(context.close)
        context.route("**/*", lambda r: r.fulfill(content_type="text/html", body=HTML)
                      if r.request.url == "https://muse.ai/" else r.abort())
        self.page = context.new_page()
        self.page.goto("https://muse.ai/")
        self.allowed = True
        self.claims = 0
        self.receipt = Trace("thread", "00000000-0000-4000-8000-000000000001",
                             "00000000-0000-4000-8000-000000000002", "call_" + "1"*32)
        self.pinned = []

    def pin(self, trace):
        self.pinned.append(trace)
        return trace == self.receipt

    def claim(self, media, text, attachments):
        self.claims += 1
        return self.claims == 1

    @contextmanager
    def observe(self):
        self.assertEqual(self.page.evaluate("submissions"), 0)
        yield lambda: self.receipt

    def sender(self, observe=None, media="image"):
        return Composer(self.page, media=media, pin=self.pin, check=lambda: self.allowed, claim=self.claim, observe=observe or self.observe)

    def test_single_image_message(self):
        sender = self.sender()
        self.assertEqual(sender.send_once("生成一张雪山风景图"), self.receipt)
        self.assertEqual(self.page.evaluate("submissions"), 1)
        with self.assertRaisesRegex(ComposerStopped, "already_attempted"):
            sender.send_once("生成一张雪山风景图")
        self.assertEqual(self.claims, 1)
        self.assertEqual(self.pinned, [self.receipt])

    def test_video_first_frame_and_reference_order(self):
        content = b"fixture"
        if os.environ.get("MUSE_LOCAL_FIXTURES"):
            content = (Path(os.environ["MUSE_LOCAL_FIXTURES"]) / "I5-iceland.webp").read_bytes()
        items = [Attachment(data, "image/webp", sha256(data).hexdigest())
                 for data in (content, b"second")]
        def verify(box, expected):
            hashes = box.locator('input').evaluate("""async n => Promise.all([...n.files].map(async f =>
              Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",await f.arrayBuffer())),
                b=>b.toString(16).padStart(2,"0")).join("")))""")
            return hashes == [item.digest for item in expected]
        self.receipt = Trace("thread", self.receipt.message, self.receipt.execution,
                             "00000000-0000-4000-8000-000000000003")
        self.assertEqual(self.sender(media="video").send_once("以首图为首帧生成五秒风景视频", items,
                                                 verify_files=verify), self.receipt)
        self.assertEqual(self.page.evaluate("submissions"), 1)

    def test_login_or_payment_prompt_does_not_claim(self):
        for role in ["alert", "dialog"]:
            self.page.evaluate("role=>document.body.insertAdjacentHTML('beforeend', '<div role='+role+'>支付积分</div>')", role)
            with self.assertRaisesRegex(ComposerStopped, "manual_action_required"):
                self.sender().send_once("test")
            self.page.locator(f'[role={role}]').evaluate("n=>n.remove()")
        self.assertEqual(self.claims, 0)

    def test_existing_draft_is_untouched(self):
        self.page.locator("textarea").fill("existing")
        with self.assertRaisesRegex(ComposerStopped, "composer_not_empty"):
            self.sender().send_once("other")
        self.assertEqual(self.page.locator("textarea").input_value(), "existing")
        self.assertEqual(self.claims, 0)

    def test_revoked_after_observer_starts(self):
        @contextmanager
        def revoke():
            self.allowed = False
            yield lambda: self.receipt
        with self.assertRaisesRegex(ComposerStopped, "owner_or_grant_changed"):
            self.sender(revoke).send_once("test")
        self.assertEqual(self.page.evaluate("submissions"), 0)

    def test_no_retry_after_disconnect(self):
        self.receipt = None
        with self.assertRaises(AcceptanceUnknown):
            self.sender(media="video").send_once("生成一段五秒风景视频")
        with self.assertRaisesRegex(ComposerStopped, "not_claimed"):
            self.sender(media="video").send_once("生成一段五秒风景视频")
        self.assertEqual(self.page.evaluate("submissions"), 1)

    def test_file_mismatch_cannot_send(self):
        item = Attachment(b"first", "image/png", sha256(b"first").hexdigest())
        with self.assertRaisesRegex(ComposerStopped, "attachment_mismatch"):
            self.sender().send_once("test", [item], verify_files=lambda *_: False)
        self.assertEqual(self.page.evaluate("submissions"), 0)

    def test_video_delegation_is_not_a_project(self):
        with self.assertRaises(AcceptanceUnknown):
            self.sender(media="video").send_once("test")
        self.assertEqual(self.page.evaluate("submissions"), 1)
        self.assertEqual(self.pinned, [])

    def test_failed_persistence_never_retries(self):
        sender = self.sender()
        sender.pin = lambda _: False
        with self.assertRaises(AcceptanceUnknown):
            sender.send_once("test")
        with self.assertRaisesRegex(ComposerStopped, "already_attempted"):
            sender.send_once("test")
        self.assertEqual(self.page.evaluate("submissions"), 1)

    def test_new_attachment_during_claim(self):
        sender = self.sender()
        def claim(*args):
            self.page.locator("input").set_input_files(
                {"name": "other.png", "mimeType": "image/png", "buffer": b"other"})
            return True
        sender.claim = claim
        with self.assertRaisesRegex(ComposerStopped, "unconfirmed_draft"):
            sender.send_once("test")
        self.assertEqual(self.page.evaluate("submissions"), 0)

    def test_single_first_frame_and_hidden_notice(self):
        self.page.locator("div").evaluate(
            "n => n.insertAdjacentHTML('beforeend', '<span hidden>支付积分</span>')")
        item = Attachment(b"first", "image/png", sha256(b"first").hexdigest())
        self.receipt = Trace("thread", self.receipt.message, self.receipt.execution,
                             "00000000-0000-4000-8000-000000000003")

        def verify(box, expected):
            return box.locator("input").evaluate(
                "async n => n.files.length === 1 && await n.files[0].text() === 'first'")

        self.sender(media="video").send_once("test", [item], verify_files=verify)
        self.assertEqual(self.page.evaluate("submissions"), 1)

    def test_invalid_trace(self):
        for value in (None, "", "invalid thread", "x"*193):
            self.assertIs(Trace(value, self.receipt.message, self.receipt.execution,
                                self.receipt.job).matches("image"), False)
