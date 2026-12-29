"""Offline viewer tests and byte source for the managed queue integration."""
from hashlib import sha256
import os
from pathlib import Path
import sys
import unittest

from playwright.sync_api import sync_playwright
from muse_composer import ComposerStopped, Trace
from muse_original import read_viewer


class ViewerTests(unittest.TestCase):
    def setUp(self):
        pw = sync_playwright().start()
        self.addCleanup(pw.stop)
        browser = pw.chromium.launch(headless=True)
        self.addCleanup(browser.close)
        page = self.page = browser.new_page(service_workers="block")
        page.route("**/*", lambda r: r.fulfill(content_type="text/html",
                   body='<input type=file><div role=dialog></div>')
                   if r.request.url == "https://muse.ai/" else r.abort())
        page.goto("https://muse.ai/")

    def mounted(self, media):
        image = media == "image"
        name = "I5-iceland.webp" if image else "V4-iceland-original.mp4"
        mime = "image/webp" if image else "video/mp4"
        job = "call_" + "1"*32 if image else "00000000-0000-4000-8000-000000000003"
        trace = Trace("thread", "00000000-0000-4000-8000-000000000001",
                      "00000000-0000-4000-8000-000000000002", job)
        data = (Path(os.environ["MUSE_LOCAL_FIXTURES"]) / name).read_bytes()
        self.page.locator("input").set_input_files({"name": name, "mimeType": mime, "buffer": data})
        self.page.evaluate("""async ([tag,job]) => {
          const el = document.createElement(tag);
          document.querySelector('div').append(el);
          el.dataset.job = job;
          const ready = new Promise((resolve,reject) => {
            el.addEventListener(tag==='img'?'load':'loadeddata',resolve);
            el.onerror=reject;
            setTimeout(reject,8000);
          });
          el.src = URL.createObjectURL(document.querySelector('input').files[0]);
          await ready;
        }""", ["img" if image else "video", job])
        def identify(element):
            return trace if element.get_attribute("data-job") == job else None
        return trace, identify, data

    def extract(self, media):
        trace, identify, data = self.mounted(media)
        result = read_viewer(self.page, media, trace, current=lambda: True, identify=identify,
                             expected_digest=sha256(data).hexdigest())
        self.assertTrue(data == result.content)
        if media == "video":
            self.assertEqual((result.width, result.height), (1280, 720))
        return result.content

    @unittest.skipUnless(os.environ.get("MUSE_LOCAL_FIXTURES"), "private archives")
    def test_reject_changes(self):
        trace, identify, _ = self.mounted("image")
        def read(current=lambda: True, digest=None):
            return read_viewer(self.page, "image", trace, current=current, identify=identify,
                               expected_digest=digest)
        with self.assertRaisesRegex(ComposerStopped, "original_mismatch"):
            read(digest="0"*64)
        checks = iter([True, True, False])
        with self.assertRaisesRegex(ComposerStopped, "original_access_changed"):
            read(lambda: next(checks))
        self.page.evaluate("document.querySelector('img').dataset.job = 'other'")
        with self.assertRaisesRegex(ComposerStopped, "original_receipt_mismatch"):
            read()
        self.page.evaluate("document.body.append(document.querySelector('div').cloneNode(true))")
        with self.assertRaisesRegex(ComposerStopped, "ambiguous_original"):
            read()


if __name__ == "__main__":
    if sys.argv[1:] in (["image"], ["video"]):
        test = ViewerTests()
        try:
            test.setUp()
            sys.stdout.buffer.write(test.extract(sys.argv[1]))
        finally:
            test.doCleanups()
    else:
        unittest.main()
