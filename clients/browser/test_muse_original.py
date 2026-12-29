"""Offline viewer tests and byte source for the managed queue integration."""
from hashlib import sha256
import os
from pathlib import Path
import sys
import unittest

from playwright.sync_api import sync_playwright
from muse_composer import ComposerStopped, Trace
from muse_response import mounted_activity, video_detail, image_publication
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from muse_original import measure_original, read_viewer, transfer_original, video_identifier, image_identifier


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
          const id = 'activity_thread:00000000-0000-4000-8000-00000000000'+(image?'4':'6');
          const call = image ? job : 'call_'+'2'.repeat(32);
          const prefix = image ? 'ga-root-tool-' : 'ga-root-subagent-dispatch-';
          const step = {id:prefix+execution+'-'+call,kind:'tool_call',agent_id:'owner',
            action_index:1,subject_id:call,status:'SUCCESS'};
          const details = {goal:{id},activity_thread_agent_id:'owner',goal_action_count:1,
            goal_actions:[step],goal_actions_has_more:false,finish_status:{status:'success'}};
          button.__reactFiberTest = {stateNode:null,memoizedProps:{action:{
            type:'goal',message_id:id,status:'success',details}}};
        }""", [media, trace.message, trace.execution, trace.job])

    def video_steps(self, trace):
        self.page.evaluate("""job => {
          const d = document.querySelector('button').__reactFiberTest.memoizedProps.action.details;
          const steps = d.goal_actions;
          for (const [kind,subject_id] of [['subagent_started','child'],['tool_call','call_'+'3'.repeat(32)],
                                            ['subagent_finished','child']]) {
            steps.push({kind,subject_id,agent_id:'child',id:'s'+steps.length,
                        status:'SUCCESS',action_index:steps.length+1});
          }
          d.goal_action_count = steps.length;
          const reports = steps.map(s=>({id:s.id,actionIndex:s.action_index,subjectId:s.subject_id,
            agentId:s.agent_id,status:s.status,kind:s.kind}));
          reports[0].report = 'video_id '+job;
          reports[2].report = 'workspace/video-projects/'+job+'/original.mp4';
          for (const list of [reports,structuredClone(reports)]) {
            document.querySelector('div').appendChild(document.createElement('button')).__reactFiberTest =
              {memoizedProps:{goalActions:list}};
          }
          window.reports = reports;
        }""", trace.job)

    def test_video_detail_consensus(self):
        trace = Trace("thread", "00000000-0000-4000-8000-000000000001",
                      "00000000-0000-4000-8000-000000000002", "00000000-0000-4000-8000-000000000003")
        self.activity("video", trace)
        def read():
            return video_detail(self.page, trace, "fixture prompt", current=lambda _: True)
        self.assertIsNone(read())
        self.video_steps(trace)
        path = "workspace/video-projects/"+trace.job+"/original.mp4"
        original = {"path": path, "call": "call_"+"3"*32}
        self.assertEqual(read(), original)
        for changed in [path.replace(trace.job, trace.message), path+"?url=x", path+" "+path,
                        path.replace("original", "other")]:
            self.page.evaluate("value => reports[2].report=value", changed)
            self.assertIsNone(read())
        self.page.evaluate("value => reports[2].report=value", path)
        self.assertEqual(read(), original)
        self.page.evaluate("reports[0].report += ' video_id duplicate'")
        self.assertIsNone(read())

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
        if not image:
            self.video_steps(trace)
            detail = video_detail(self.page, trace, "fixture prompt", current=lambda _: True)
            self.assertEqual(detail["path"], "workspace/video-projects/"+job+"/original.mp4")
            self.page.evaluate("""path => {
              const el = document.querySelector('video'), src = el.currentSrc;
              const originalSource = '/fixture/'+path;
              const mediaItem = {kind:'video', path:originalSource, originalSource, filename:'original.mp4'};
              el.__reactFiberTest = {memoizedProps:{src,mediaItem,source:{url:src}},
                                     return:{memoizedProps:{src:originalSource,goalActions:reports}}};
            }""", detail["path"])
            return trace, video_identifier(self.page, trace, "fixture prompt",
                                           current=lambda thread: thread == "thread"), data
        self.page.evaluate("""([execution,size]) => {
          const el = document.querySelector('img'), filename='source.webp';
          const path='workspace/imagine_media/'+filename, published='/private/imagine_media/'+filename;
          const publication = {mimeType:'image/webp',publicationId:'publication',sizeBytes:size,path:published};
          const item = {kind:'image',filename,publication};
          el.__reactFiberTest = {memoizedProps:{item,path,pathBacked:true,src:el.currentSrc,imageRef:{}}};
          const mount = (id,data) => {
            const row=document.body.appendChild(document.createElement('section'));
            row.dataset.messageId=id;
            row.appendChild(document.createElement('span')).__reactFiberTest = {memoizedProps:{
              msg:{id,messageId:id,role:'assistant',...data}}};
          };
          mount('response',{rootMessageExecutionId:execution,images:[{path,filename,mimeType:'image/webp'}]});
          window.publishedImage = {path:published,mime:'image/webp',missing:false,byteLen:size,
            publicationId:'publication',width:el.naturalWidth,height:el.naturalHeight};
          mount('output',{presentations:[{kind:'image',hostMessageId:'output',
            presentationMessageId:'output',presentationId:'presentation',data:{images:[publishedImage]}}]});
        }""", [trace.execution, len(data)])
        return trace, image_identifier(self.page, trace, "fixture prompt",
                                       current=lambda thread: thread == "thread"), data

    @unittest.skipUnless(os.environ.get("MUSE_LOCAL_FIXTURES"), "private archives")
    def test_image_to_video_reference(self):
        trace, _, data = self.mounted("image")
        video = Trace("thread", "00000000-0000-4000-8000-000000000007",
                      "00000000-0000-4000-8000-000000000008", "00000000-0000-4000-8000-000000000009")
        self.activity("video", video)
        def lookup():
            return image_publication(self.page, trace, "fixture prompt", current=lambda _: True,
                                     video=(video, "fixture prompt"))
        self.assertIsNone(lookup())
        self.page.evaluate("""id => {
          const el=[...document.querySelectorAll('section')].find(e=>e.dataset.messageId===id);
          const msg=el.firstChild.__reactFiberTest.memoizedProps.msg;
          msg.replyToTarget={type:'presentation',presentationEventId:'output'};
        }""", video.message)
        self.assertEqual(lookup()["size"], len(data))
        self.page.evaluate("publishedImage.path='/other/file.webp'")
        self.assertIsNone(lookup())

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
    def test_video_viewer_substitution(self):
        trace, identify, _ = self.mounted("video")
        el = self.page.locator("video").element_handle()
        self.assertEqual(identify(el), trace)
        el.evaluate("n=>n.__reactFiberTest.memoizedProps.mediaItem.originalSource+='.copy'")
        self.assertIsNone(identify(el))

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
        self.page.evaluate("document.querySelector('img').__reactFiberTest.memoizedProps.item.publication.publicationId='other'")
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
