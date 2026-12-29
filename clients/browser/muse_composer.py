"""Single-use UI handoff on the page owned by the managed Muse browser.

The host supplies the exact rendered message, ordered verified originals,
live ownership check and durable order claim. No session material is copied.
"""
from dataclasses import dataclass
from hashlib import sha256
import re

from playwright.sync_api import Error as BrowserError, expect


class ComposerStopped(RuntimeError):
    pass


class AcceptanceUnknown(ComposerStopped):
    """Only read the original order after this error."""


@dataclass(frozen=True)
class Attachment:
    content: bytes
    mime: str
    digest: str


_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
_CALL = re.compile(r"call_[0-9a-f]{32}")


@dataclass(frozen=True)
class Trace:
    thread: str
    message: str
    execution: str
    job: str
    delegate: str | None = None

    def matches(self, media):
        if self.delegate is not None and (media != "video" or not isinstance(self.delegate, str)
                                          or not _CALL.fullmatch(self.delegate)):
            return False
        pattern = _CALL if media == "image" else _UUID
        return media in ("image", "video") and all(
            isinstance(value, str) and re.fullmatch(regex, value) is not None
            for regex, value in ((r"[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,191}", self.thread),
                                 (_UUID, self.message), (_UUID, self.execution), (pattern, self.job))
        )


_FORMATS = {"image/png": "png", "image/webp": "webp", "image/jpeg": "jpg"}
_MESSAGE = re.compile(r"^(消息|訊息|Message)$", re.I)
_SEND = re.compile(r"^(发送|發送|Send)(消息|訊息| message)?$", re.I)
_PAYMENT = re.compile(
    r"积分|積分|点数|點數|支付|付款|升级|升級|订阅|訂閱|credits?|upgrade|payment|subscribe"
    r"|\b(?:buy|purchase|additional|extra|\d+)\s+(?:(?:additional|more|extra)\s+)?(?:muse\s+)?tokens?\b"
    r"|\busage\s+limit\s+(?:reached|exceeded)\b|\breached\s+(?:your\s+)?(?:free\s+)?(?:weekly\s+)?usage\s+limit\b"
    r"|(?:购买|購買|额外|額外|\d+)\s*(?:其他|额外|額外|更多)?的?\s*(?:Muse\s*)?(?:符元|代币|代幣|令牌)"
    r"|(?:使用|免费|免費)(?:额度|額度|量)上限", re.I)


def _payment_notice(root):
    notices = root.get_by_text(_PAYMENT).or_(root.get_by_role("button", name=_PAYMENT))
    return notices.or_(root.get_by_role("link", name=_PAYMENT)).filter(visible=True).count() > 0


def verify_previews(box, items):
    """Accept only decoded local originals. Never request a remote thumbnail."""
    if not items:
        return False
    expected = [[item.mime, len(item.content), item.digest] for item in items]
    try:
        expect(box.locator("img:visible")).to_have_count(len(items), timeout=4500)
        expect(box.locator("[role=progressbar]:visible, progress:visible")).to_have_count(0, timeout=4500)
        return box.evaluate("""async (root, expected) => {
          const check = async () => {
            const inputs = root.querySelectorAll('input[type=file]');
            if (inputs.length !== 1) return false;
            const input = inputs[0], files = [...input.files];
            const images = [...root.querySelectorAll('img')];
            const sources = images.map(img => img.currentSrc || img.src);
            const stable = () => root.isConnected && !root.closest('[aria-busy=true]') &&
              !root.querySelector('video, canvas, progress, [role=progressbar], [aria-busy=true]') &&
              root.querySelectorAll('input[type=file]').length === 1 &&
              root.contains(input) && input.files.length === expected.length &&
              root.querySelectorAll('img').length === expected.length &&
              expected.every((_, i) => input.files[i] === files[i] &&
                root.querySelectorAll('img')[i] === images[i] &&
                (images[i].currentSrc || images[i].src) === sources[i] &&
                images[i].checkVisibility({opacityProperty:true,visibilityProperty:true}) &&
                images[i].getBoundingClientRect().width && images[i].getBoundingClientRect().height);
            if (!stable()) return false;
            for (const [i, [mime,size,digest]] of expected.entries()) {
              const url = sources[i];
              if (!url.startsWith('blob:https://muse.ai/') || new URL(url).origin !== location.origin)
                return false;
              await images[i].decode();
              if (!images[i].naturalWidth || !images[i].naturalHeight) return false;
              const response = await fetch(url, {credentials:'omit',redirect:'error'});
              if (!response.ok || Number(response.headers.get('Content-Length')) !== size) return false;
              for (const file of [files[i], await response.blob()]) {
                if (file.size !== size || file.type !== mime) return false;
                const hash = await crypto.subtle.digest('SHA-256', await file.arrayBuffer());
                if (Array.from(new Uint8Array(hash), b=>b.toString(16).padStart(2,'0')).join('') !== digest)
                  return false;
              }
            }
            return stable();
          };
          return Promise.race([check().catch(() => false),
            new Promise(resolve => setTimeout(() => resolve(false), 5000))]);
        }""", expected, timeout=6000) is True
    except (BrowserError, AssertionError):
        return False


class Composer:
    """One instance per claimed call. Only a trusted local sender may construct it."""

    def __init__(self, page, *, media, check, claim, observe, pin):
        if media not in ("image", "video") or not all(map(callable, (check, claim, observe, pin))):
            raise ComposerStopped("invalid_sender")
        self.media = media
        self.pin = pin
        self.page = page
        self.check = check
        self.claim = claim
        self.observe = observe
        self.used = False

    def _guard(self, url, *, staging_document=None):
        page = self.page
        if page.is_closed() or page.url != url or not url.startswith("https://muse.ai/"):
            raise ComposerStopped("page_changed")
        if self.check() is not True:
            raise ComposerStopped("owner_or_grant_changed")
        if staging_document is not None:
            # A same-document route change can preserve evidence only. The
            # original URL remains mandatory for the final acceptance guard.
            if (not page.url.startswith("https://muse.ai/")
                    or staging_document.evaluate("doc => doc === document") is not True):
                raise ComposerStopped("page_changed")
            url = page.url
        if page.url != url or page.locator(
                '[role=dialog]:visible, [role=alertdialog]:visible, dialog[open]:visible').count():
            raise ComposerStopped("manual_action_required")
        alerts = page.locator('[role=alert]:visible, [role=status]:visible')
        if alerts.filter(has_text=_PAYMENT).count() or page.url != url:
            raise ComposerStopped("manual_action_required")

    @staticmethod
    def _check_empty(box, upload):
        if (upload.count() != 1 or upload.evaluate("n => n.files.length") or
                box.locator('img:visible, video:visible, [role=progressbar]:visible').count()):
            raise ComposerStopped("unconfirmed_draft")

    def inspect(self):
        page, url = self.page, self.page.url
        self._guard(url)
        field = page.get_by_role("textbox", name=_MESSAGE)
        if field.count() != 1 or not field.is_editable() or field.input_value(timeout=1500):
            raise ComposerStopped("composer_not_empty")
        box = field.locator('xpath=ancestor::*[@role="button"][1]')
        upload = box.locator('input[type=file]')
        self._check_empty(box, upload)
        if _payment_notice(box):
            raise ComposerStopped("manual_action_required")
        return field, box, upload

    def send_once(self, text, attachments=(), *, verify_files=None, stage=None):
        if self.used:
            raise ComposerStopped("already_attempted")
        self.used = True
        if not isinstance(text, str) or not text.strip() or "\x00" in text:
            raise ComposerStopped("invalid_message")
        if stage is not None and not callable(stage):
            raise ComposerStopped("invalid_sender")
        attachments = tuple(attachments)
        files = []
        for index, item in enumerate(attachments):
            if (not isinstance(item, Attachment) or item.mime not in _FORMATS
                    or not isinstance(item.content, bytes) or not item.content
                    or sha256(item.content).hexdigest() != item.digest):
                raise ComposerStopped("original_changed")
            files.append({"name": f"input-{index}.{_FORMATS[item.mime]}",
                          "mimeType": item.mime, "buffer": item.content})
        if files and not callable(verify_files):
            raise ComposerStopped("attachment_verification_required")
        page, url = self.page, self.page.url
        attempted = False
        document = None
        try:
            field, box, upload = self.inspect()
            if self.claim(self.media, text, attachments) is not True:
                raise ComposerStopped("not_claimed")
            self._guard(url)
            if field.input_value(timeout=1500) or _payment_notice(box):
                raise ComposerStopped("composer_changed")
            self._check_empty(box, upload)
            if files:
                upload.set_input_files(files, timeout=5000)
                if verify_files(box, attachments) is not True:
                    raise ComposerStopped("attachment_mismatch")
                self._guard(url)
            if field.input_value(timeout=1500):
                raise ComposerStopped("composer_not_empty")
            field.fill(text, timeout=2500)
            send = box.get_by_role("button", name=_SEND)
            expect(send).to_be_enabled(timeout=4000)
            button = send.element_handle(timeout=1500)
            button.click(trial=True, timeout=2000)
            # Subscribe first. The observer must bind a new receipt to this
            # submission. A cleared text box is never proof of acceptance.
            with self.observe() as receipt:
                # Check the draft on both passes. The final permission check
                # can involve network I/O while the page is still changing.
                snapshot = getattr(receipt, "snapshot", None)
                for index in range(2):
                    # Reading page history can yield to UI updates. Keep the
                    # observer disarmed until the live draft is checked again.
                    if index == 1 and snapshot is not None and snapshot() is not True:
                        raise ComposerStopped("ambiguous_request")
                    self._guard(url)
                    if files:
                        if verify_files(box, attachments) is not True:
                            raise ComposerStopped("attachment_mismatch")
                    else:
                        self._check_empty(box, upload)
                    if (page.url != url or field.input_value(timeout=1500) != text or
                            send.count() != 1 or not send.evaluate("(n,b) => n === b && !n.disabled", button)
                            or _payment_notice(box)):
                        raise ComposerStopped("composer_changed")
                if stage is not None:
                    document = page.evaluate_handle("document")
                arm = getattr(receipt, "arm", None)
                if arm is not None and arm() is not True:
                    raise ComposerStopped("ambiguous_request")
                attempted = True
                button.click(timeout=2500)
            # A fresh conversation may replace the home URL after the click.
            # Only a correlated receipt on the same Muse origin can confirm it.
            after = page.url
            self._guard(after, staging_document=document)
            evidence = receipt()
            if not attempted or not isinstance(evidence, Trace) or not evidence.matches(self.media):
                raise AcceptanceUnknown("submission_unknown")
            if stage is not None and stage(evidence) is not True:
                raise AcceptanceUnknown("submission_unknown")
            self._guard(after)
            if document is not None and document.evaluate("doc => doc === document") is not True:
                raise AcceptanceUnknown("submission_unknown")
            if self.pin(evidence) is not True:
                raise AcceptanceUnknown("submission_unknown")
            return evidence
        except Exception as exc:
            if attempted:
                raise AcceptanceUnknown("submission_unknown") from None
            if isinstance(exc, ComposerStopped):
                raise
            if isinstance(exc, (BrowserError, AssertionError)):
                raise ComposerStopped("composer_unavailable") from None
            raise ComposerStopped("handoff_failed") from None
        finally:
            if document is not None:
                try:
                    document.dispose()
                except BrowserError:
                    pass
