"""Offline Chromium checks for the private browser sender."""
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import unittest

from playwright.sync_api import sync_playwright
from muse_composer import AcceptanceUnknown, Attachment, Composer, ComposerStopped, Trace, verify_previews

PREVIEWS = """<script>
document.querySelector('input').onchange = e => {
  for (const file of e.target.files) {
    const img = new Image();
    img.src = URL.createObjectURL(file);
    e.target.parentNode.append(img);
  }
};
</script>"""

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

    def preview_items(self):
        self.page.add_script_tag(content=PREVIEWS.split("<script>")[1].split("</script>")[0])
        rows = self.page.evaluate("""async () => {
          const canvas = document.createElement('canvas');
          canvas.width = canvas.height = 8;
          const ctx = canvas.getContext('2d'), result = [];
          for (const color of ['red','blue']) {
            ctx.fillStyle = color;
            ctx.fillRect(0,0,8,8);
            const blob = await new Promise(resolve => canvas.toBlob(resolve));
            result.push([...new Uint8Array(await blob.arrayBuffer())]);
          }
          return result;
        }""")
        return [Attachment(bytes(row), "image/png", sha256(bytes(row)).hexdigest()) for row in rows]

    def test_preview_order_and_busy_state(self):
        items = self.preview_items()
        box = self.page.locator("div[role=button]")
        self.page.locator("input").set_input_files([
            {"name": f"{i}.png", "mimeType": item.mime, "buffer": item.content}
            for i, item in enumerate(items)])
        self.assertTrue(verify_previews(box, items))
        box.evaluate("n => n.setAttribute('aria-busy','true')")
        self.assertFalse(verify_previews(box, items))
        box.evaluate("n => { n.removeAttribute('aria-busy'); n.append(n.querySelector('img')); }")
        self.assertFalse(verify_previews(box, items))
        box.evaluate("n => n.append(n.querySelector('img'))")
        self.assertTrue(verify_previews(box, items))
        box.evaluate("n => { n.querySelector('input').value = ''; }")
        self.assertFalse(verify_previews(box, items))

    def test_replaced_preview_before_click(self):
        items = self.preview_items()

        @contextmanager
        def replace():
            self.page.evaluate("() => { const [a,b] = document.images; a.src = b.src; }")
            yield lambda: self.receipt

        with self.assertRaisesRegex(ComposerStopped, "attachment_mismatch"):
            self.sender(observe=replace).send_once("test", items, verify_files=verify_previews)
        self.assertEqual(self.page.evaluate("submissions"), 0)
        self.assertEqual(self.pinned, [])

    def test_draft_changed_during_last_permission_check(self):
        for change in ("field.value='changed'", "const img=new Image(24,24);send.parentElement.append(img)",
                       "send.replaceWith(send.cloneNode(true))", "send.parentElement.append('积分')"):
            with self.subTest(change=change):
                self.page.goto("https://muse.ai/")
                self.claims = 0
                checks = 0

                @contextmanager
                def observe():
                    def check():
                        nonlocal checks
                        checks += 1
                        if checks == 2:
                            self.page.evaluate("() => { " + change + " }")
                        return True
                    sender.check = check
                    yield lambda: self.receipt

                sender = self.sender(observe)
                with self.assertRaises(ComposerStopped):
                    sender.send_once("test")
                self.assertEqual(checks, 2)
                self.assertEqual(self.page.evaluate("submissions"), 0)
                self.assertEqual(self.pinned, [])

    def test_change_during_receipt_snapshot(self):
        from unittest.mock import patch
        from muse_response import SubmissionReview
        for change in ("field.value='changed'", "send.parentElement.append('支付积分')",
                       "document.body.insertAdjacentHTML('beforeend','<div role=alert>credits</div>')",
                       "send.replaceWith(send.cloneNode(true))",
                       "document.querySelector('input').value=''"):
            with self.subTest(change=change):
                self.page.goto("https://muse.ai/")
                self.claims = 0
                files = self.preview_items() if "input" in change else ()
                armed = []

                @contextmanager
                def subscribe():
                    def result():
                        return self.receipt
                    result.arm = lambda: armed.append(True) is None
                    yield result

                review = SubmissionReview(lambda page: subscribe)
                sender = self.sender(review.subscribe(self.page))
                snapshot = "() => { " + change + "; return [] }"
                with patch("muse_response._BEFORE_SEND", snapshot), self.assertRaises(ComposerStopped):
                    sender.send_once("test", files, verify_files=verify_previews)
                self.assertEqual(self.page.evaluate("submissions"), 0)
                self.assertFalse(armed)
                self.assertFalse(self.pinned)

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

    def test_muse_token_prompts(self):
        for markup in (
            '<button>Buy additional tokens</button>',
            '<button aria-label="Buy additional Muse tokens"></button>',
            '<a href="#">購買其他符元</a>',
            '<span>购买额外的 Muse 代币</span>',
            '<span>Uses 20 Muse tokens</span>',
            '<span>每週免費使用額度上限</span>',
            '<span>Free weekly usage limit reached</span>',
        ):
            with self.subTest(markup=markup):
                self.claims = 0
                self.page.goto("https://muse.ai/")
                self.page.evaluate("s=>send.parentElement.insertAdjacentHTML('beforeend',s)", markup)
                with self.assertRaisesRegex(ComposerStopped, "manual_action_required"):
                    self.sender().send_once("test")
                self.assertEqual(self.claims, 0)
                self.assertEqual(self.page.evaluate("submissions"), 0)

        self.claims = 0
        self.page.goto("https://muse.ai/")
        self.page.evaluate("""field.addEventListener('input',()=>document.body.insertAdjacentHTML(
            'beforeend','<div role=status>Buy additional tokens</div>'))""")
        with self.assertRaisesRegex(ComposerStopped, "manual_action_required"):
            self.sender(media="video").send_once("landscape")
        self.assertEqual(self.page.evaluate("submissions"), 0)
        self.assertFalse(self.pinned)

    def test_unrelated_token_text(self):
        self.page.evaluate("""send.parentElement.insertAdjacentHTML('beforeend',
            '<button hidden aria-label="Buy additional tokens"></button><span>Token count</span>')""")
        self.assertEqual(self.sender().send_once("landscape with arcade tokens"), self.receipt)
        self.assertEqual(self.page.evaluate("submissions"), 1)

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

    def test_preexisting_post_is_not_acceptance(self):
        from muse_response import observe_submission
        initial = self.receipt

        @contextmanager
        def observe():
            with observe_submission(self.page, lambda _: True, lambda _: initial, 1000) as result:
                self.page.evaluate("fetch('/', {method:'POST'}).then(r=>r.status)")
                yield result

        with self.assertRaisesRegex(ComposerStopped, "ambiguous_request"):
            self.sender(observe).send_once("test")
        self.assertEqual(self.page.evaluate("submissions"), 0)
        self.assertFalse(self.pinned)

    def test_unrelated_response_cannot_confirm(self):
        from muse_response import observe_submission
        self.page.evaluate("send.addEventListener('click',()=>fetch('/',{method:'POST',body:'other'}))")
        def observe():
            return observe_submission(self.page, lambda req: req.post_data == "test",
                                      lambda res: self.receipt, 800)
        with self.assertRaises(AcceptanceUnknown):
            self.sender(observe).send_once("test")
        self.assertEqual(self.page.evaluate("submissions"), 1)
        self.assertFalse(self.pinned)

    def test_two_matching_requests_are_ambiguous(self):
        from muse_response import observe_submission
        self.page.evaluate("""send.addEventListener('click',()=>{
            for(let i=0;i<2;i++) fetch('/',{method:'POST',body:'test'})
        })""")
        def observe():
            return observe_submission(self.page, lambda req: req.post_data == "test",
                                      lambda res: self.receipt, 2000)
        with self.assertRaises(AcceptanceUnknown):
            self.sender(observe).send_once("test")
        self.assertEqual(self.page.evaluate("submissions"), 1)
        self.assertFalse(self.pinned)

    def socket_sender(self, replies, *, intermediate=None):
        from muse_response import SocketResponses
        observer = SocketResponses(self.page, lambda url: url == "wss://muse.ai/offline")

        # Playwright's route_web_socket replaces the browser WebSocket object.
        # Replay the frame events explicitly on the browser's click instead.
        from unittest.mock import Mock
        socket = Mock(url="wss://muse.ai/offline")
        socket.is_closed.return_value = False
        events = {}
        socket.on.side_effect = events.__setitem__
        observer.attach(socket)

        def frames(data):
            events["framesent"](data)
            for reply in replies:
                events["framereceived"](reply)

        self.page.expose_function("offlineFrames", frames)
        self.page.evaluate("""send.addEventListener('click',
          () => offlineFrames('request-1:' + field.value), true)""")
        from muse_response import SubmissionReview, MessageReceipt

        def decode(frame, ticket):
            if frame.startswith(ticket + ":message:"):
                return MessageReceipt(frame.split(":")[-1])
            return self.receipt if frame == ticket + ":job" else None

        def subscribe():
            return observer.observe(lambda frame: "request-1" if frame == "request-1:test" else None,
                                    decode, timeout=600)
        if intermediate is None:
            return self.sender(subscribe)
        review = SubmissionReview(lambda _: subscribe)
        review.remember = intermediate.append
        return self.sender(review.subscribe(self.page))

    def test_http_first_message_only(self):
        from muse_response import MessageReceipt, SubmissionReview, observe_submission
        self.page.evaluate("send.addEventListener('click',()=>fetch('/',{method:'POST',body:'test'}))")
        partial = []
        review = SubmissionReview(lambda page: lambda: observe_submission(
            page, lambda req: req.post_data == "test", lambda res: MessageReceipt(self.receipt.message), 2000))
        review.remember = partial.append
        with self.assertRaises(AcceptanceUnknown):
            self.sender(review.subscribe(self.page)).send_once("test")
        self.assertEqual(partial, [self.receipt.message])
        self.assertFalse(self.pinned)

    def test_conflicting_partial_messages(self):
        partial = []
        sender = self.socket_sender(["request-1:message:" + self.receipt.message,
                                     "request-1:message:" + self.receipt.execution, "request-1:job"],
                                    intermediate=partial)
        with self.assertRaises(AcceptanceUnknown):
            sender.send_once("test")
        self.assertEqual(partial, [self.receipt.message])
        self.assertFalse(self.pinned)

    def test_preexisting_message_is_never_retained(self):
        partial = []
        self.page.evaluate("id=>{document.body.dataset.messageId=id}", self.receipt.message)
        sender = self.socket_sender(["request-1:message:" + self.receipt.message, "request-1:job"],
                                    intermediate=partial)
        with self.assertRaises(AcceptanceUnknown):
            sender.send_once("test")
        self.assertEqual(partial, [])
        self.assertFalse(self.pinned)

    def test_progressive_same_message(self):
        partial = []
        event = "request-1:message:" + self.receipt.message
        sender = self.socket_sender(["older:message:bad", event, event, "request-1:job"], intermediate=partial)
        self.assertEqual(sender.send_once("test"), self.receipt)
        self.assertEqual(partial, [self.receipt.message])
        self.assertEqual(self.pinned, [self.receipt])

    def test_message_alone_never_confirms(self):
        partial = []
        sender = self.socket_sender(["request-1:message:" + self.receipt.message], intermediate=partial)
        with self.assertRaises(AcceptanceUnknown):
            sender.send_once("test")
        self.assertEqual(partial, [self.receipt.message])
        self.assertFalse(self.pinned)
        self.assertEqual(self.page.evaluate("submissions"), 1)

    def test_changed_message_never_confirms(self):
        partial = []
        sender = self.socket_sender(["request-1:message:" + self.receipt.execution, "request-1:job"],
                                    intermediate=partial)
        with self.assertRaises(AcceptanceUnknown):
            sender.send_once("test")
        self.assertEqual(partial, [self.receipt.execution])
        self.assertFalse(self.pinned)

    def test_socket_filter_drops_queries_and_requires_exact_origin_and_path(self):
        from muse_response import SocketResponses
        from unittest.mock import Mock
        accept = Mock(return_value=True)
        sockets = SocketResponses(self.page, accept)
        endpoint = "wss://hatch.metaaivm.com/v1/noise"
        for url in ["ws://hatch.metaaivm.com/v1/noise", "wss://hatch.metaaivm.com.invalid/v1/noise",
                    "wss://hatch.metaaivm.com@other.invalid/v1/noise", endpoint + "/other",
                    endpoint + "#fragment", endpoint + "%2f", "wss://hatch.metaaivm.com:8000/v1/noise"]:
            sock = Mock(url=url)
            sockets.attach(sock)
            sock.on.assert_not_called()
        accept.assert_not_called()
        sock = Mock(url=endpoint + "?private=not-for-adapter")
        sockets.attach(sock)
        accept.assert_called_once_with(endpoint)
        self.assertEqual(sock.on.call_count, 2)
        accept.return_value = False
        denied = Mock(url=endpoint)
        sockets.attach(denied)
        denied.on.assert_not_called()

    def test_socket_ignores_history_then_accepts_current(self):
        sender = self.socket_sender(["older:job", "request-1:job"])
        self.assertEqual(sender.send_once("test"), self.receipt)
        self.assertEqual(self.pinned, [self.receipt])

    def test_socket_history_alone_is_unknown(self):
        sender = self.socket_sender(["older:job"])
        with self.assertRaises(AcceptanceUnknown):
            sender.send_once("test")
        self.assertEqual(self.page.evaluate("submissions"), 1)
        self.assertFalse(self.pinned)

    def test_conversation_navigation_still_requires_receipt(self):
        self.page.evaluate("""send.addEventListener('click', () =>
            history.pushState({}, '', '/thread/current'))""")
        self.assertEqual(self.sender().send_once("test"), self.receipt)
        self.assertEqual(self.pinned, [self.receipt])

    def test_staging_cannot_cross_account_payment_or_document_change(self):
        for action in ("revoke", "payment", "reload"):
            with self.subTest(action=action):
                self.page.goto("https://muse.ai/")
                self.claims = 0
                staged = []
                sender = self.sender()

                def current():
                    if not self.page.evaluate("submissions"):
                        return True
                    if action == "reload":
                        self.page.reload()
                    elif action == "payment":
                        self.page.evaluate("""document.body.insertAdjacentHTML(
                            'beforeend','<div role=alert>支付积分</div>')""")
                    return action != "revoke"

                sender.check = current
                with self.assertRaises(AcceptanceUnknown):
                    sender.send_once("test", stage=lambda value: staged.append(value) or True)
                self.assertFalse(staged)
                self.assertFalse(self.pinned)
                with self.assertRaisesRegex(ComposerStopped, "already_attempted"):
                    sender.send_once("test")
