"""Offline viewer tests and byte source for the managed queue integration."""
from hashlib import sha256
import os
from pathlib import Path
import sys
import unittest

from playwright.sync_api import sync_playwright
from muse_composer import ComposerStopped, Trace
from muse_response import mounted_activity
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from muse_original import measure_original, read_viewer, transfer_original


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

    def activity(self, media, trace):
        self.page.evaluate("""([media,message,execution,job]) => {
          const image = media==='image';
          const row = document.createElement('section');
          row.dataset.messageId = message;
          const child = row.appendChild(document.createElement('span'));
          child.__reactFiberTest = {memoizedProps:{msg:{role:'user',id:message,messageId:message,
            rootMessageExecutionId:execution,content:'fixture prompt'}}};
          document.body.append(row);
          if (!image) {
            const reply = document.createElement('section');
            const id = '00000000-0000-4000-8000-000000000005';
            reply.dataset.messageId = id;
            reply.appendChild(document.createElement('span')).__reactFiberTest = {memoizedProps:{
              msg:{role:'assistant',id,messageId:id,rootMessageExecutionId:execution,content:job}}};
            document.body.append(reply);
          }
          const button = document.body.appendChild(document.createElement('button'));
          const id = 'activity_thread:00000000-0000-4000-8000-000000000004';
          const call = image ? job : 'call_'+'2'.repeat(32);
          const prefix = image ? 'ga-root-tool-' : 'ga-root-subagent-dispatch-';
          const step = {id:prefix+execution+'-'+call,kind:'tool_call',agent_id:'owner',
            action_index:1,subject_id:call,status:'SUCCESS'};
          const details = {goal:{id},activity_thread_agent_id:'owner',goal_action_count:1,
            goal_actions:[step],goal_actions_has_more:false,finish_status:{status:'success'}};
          button.__reactFiberTest = {stateNode:null,memoizedProps:{action:{
            type:'goal',message_id:id,status:'success',details}}};
        }""", [media, trace.message, trace.execution, trace.job])

    def test_video_reply_cannot_supply_or_replace_project(self):
        trace = Trace("thread", "00000000-0000-4000-8000-000000000001",
                      "00000000-0000-4000-8000-000000000002", "00000000-0000-4000-8000-000000000003")
        self.activity("video", trace)
        def lookup(job):
            return mounted_activity(self.page, "video", Trace(trace.thread, trace.message, trace.execution, job),
                                    "fixture prompt", current=lambda _: True)
        self.assertEqual(set(lookup(trace.job)), {"goal", "status", "delegate"})
        self.assertIsNone(lookup(trace.message))
        self.assertIsNone(lookup("call_"+"2"*32))
        self.page.evaluate("document.querySelectorAll('span')[1].__reactFiberTest.memoizedProps.msg.content += ' ' + " +
                           "document.querySelectorAll('span')[1].__reactFiberTest.memoizedProps.msg.content")
        self.assertIsNone(lookup(trace.job))

    def test_activity_guard(self):
        trace = Trace("thread", "00000000-0000-4000-8000-000000000001",
                      "00000000-0000-4000-8000-000000000002", "call_"+"1"*32)
        self.activity("image", trace)
        def lookup(value=trace, current=lambda thread: thread == "thread"):
            return mounted_activity(self.page, "image", value, "fixture prompt", current=current)
        self.assertEqual(lookup()["call"], trace.job)
        self.assertIsNone(lookup(Trace(trace.thread, trace.message, trace.execution, "call_"+"0"*32)))
        checks = iter([True, False])
        self.assertIsNone(lookup(current=lambda _: next(checks)))
        self.page.evaluate("document.body.append(document.querySelector('section').cloneNode(true))")
        self.assertIsNone(lookup())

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
        self.activity(media, trace)
        def identify(element):
            link = mounted_activity(self.page, media, trace, "fixture prompt",
                                    current=lambda thread: thread == "thread")
            if not link or link["status"] != "success":
                return None
            if not image and ("call" in link or link.get("delegate") != "call_"+"2"*32):
                return None
            return trace if element.get_attribute("data-job") == job else None
        return trace, identify, data

    def extract(self, media):
        trace, identify, data = self.mounted(media)
        result = read_viewer(self.page, media, trace, current=lambda: True, identify=identify,
                             expected_digest=sha256(data).hexdigest())
        self.assertTrue(data == result.content)
        if media == "video":
            self.assertEqual((result.width, result.height), (1280, 720))
            self.assertEqual(result.measurements["frames"], 120)
            self.assertEqual(result.measurements["duration_ms"], 5000)
            self.assertEqual([a["codec"] for a in result.measurements["audio_tracks"]], ["aac"])
        else:
            self.assertEqual(result.measurements["aspect_ratio"], "16:9")
        proof = "2183e51b628725b7f9e177be0575704c03cf625a6a8002ade381f7bb1bb2bb66"
        target = self.page.locator("div img,div video").element_handle()
        transfer_original(result, observe=lambda: (proof, identify(target)),
                          source=sys.stdin.buffer, sink=sys.stdout.buffer)

    @unittest.skipUnless(os.environ.get("MUSE_LOCAL_FIXTURES"), "private archives")
    def test_decode_originals(self):
        root = Path(os.environ["MUSE_LOCAL_FIXTURES"])
        silent = (root / "V4-iceland.mp4").read_bytes()
        info = measure_original(silent, "video/mp4", 1280, 720)
        self.assertEqual((info["duration_ms"], info["frames"], info["audio_tracks"]), (5000, 120, []))
        with self.assertRaisesRegex(ComposerStopped, "original_dimensions_changed"):
            measure_original(silent, "video/mp4", 720, 1280)
        # Preserve the container and first frame, damage later encoded packets.
        damaged = bytearray(silent)
        start = damaged.index(b"mdat") + 4
        offset = start + (len(silent)-start)//2
        damaged[offset:offset+65536] = bytes(65536)
        with self.assertRaisesRegex(ComposerStopped, "original_decode_failed"):
            measure_original(bytes(damaged), "video/mp4", 1280, 720)
        with self.assertRaisesRegex(ComposerStopped, "original_decode_failed"):
            measure_original((root / "I5-iceland.webp").read_bytes()[:-1], "image/webp", 2048, 1152)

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
            test.extract(sys.argv[1])
        finally:
            test.doCleanups()
    else:
        unittest.main()
