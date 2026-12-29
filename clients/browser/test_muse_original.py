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
    prompt = "fixture prompt"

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
        self.page.evaluate("""([media,message,execution,job,prompt]) => {
          const image = media==='image';
          const row = document.createElement('section');
          row.dataset.messageId = message;
          const child = row.appendChild(document.createElement('span'));
          child.__reactFiberTest = {memoizedProps:{msg:{role:'user',id:message,messageId:message,
            rootMessageExecutionId:execution,content:prompt}}};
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
        }""", [media, trace.message, trace.execution, trace.job, self.prompt])

    def video_steps(self, trace):
        self.page.evaluate("""job => {
          const d = document.querySelector('body > button').__reactFiberTest.memoizedProps.action.details;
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
            document.querySelector('[role=dialog]').appendChild(document.createElement('button')).__reactFiberTest =
              {memoizedProps:{goalActions:list}};
          }
          window.reports = reports;
        }""", trace.job)

    def submitted_activity(self, media, trace):
        self.activity(media, trace)
        if media == "video":
            self.page.evaluate("""() => {
              const b=document.querySelector('body > button');
              b.type='button'; b.innerText='Activity';
              const dialog=document.createElement('div');
              dialog.setAttribute('role','dialog');
              document.body.append(dialog);
              b.onclick=()=>{dialog.setAttribute('role','dialog');window.openCount++};
              window.openCount=0;
            }""")
            self.video_steps(trace)
            self.page.evaluate("document.querySelector('[role=dialog]').removeAttribute('role')")

    def test_review_requires_fresh_correlated_response(self):
        from muse_response import SubmissionReview, _BEFORE_SEND
        trace = Trace("thread", "00000000-0000-4000-8000-000000000001",
                      "00000000-0000-4000-8000-000000000002", "call_"+"1"*32)
        self.page.evaluate("document.body.replaceChildren()")
        self.submitted_activity("image", trace)
        review = SubmissionReview(None)

        def confirm(value=trace, active=lambda: True):
            return review.confirm(self.page, "image", value, self.prompt, active, timeout=0.3)

        self.assertFalse(confirm())
        self.page.evaluate("document.body.append(document.createElement('dialog'))")
        review.before = frozenset()
        self.page.evaluate("document.querySelector('dialog').showModal()")
        self.assertFalse(confirm())
        self.page.evaluate("document.querySelector('dialog').close()")
        review.before = frozenset(self.page.evaluate(_BEFORE_SEND))
        self.assertFalse(confirm())
        review.before = frozenset()
        self.assertFalse(confirm(Trace(trace.thread, trace.message, trace.execution, "call_"+"9"*32)))
        review.before = frozenset()
        checks = iter([True, False])
        self.assertFalse(confirm(active=lambda: next(checks)))
        review.before = frozenset()
        self.assertTrue(confirm())
        self.assertFalse(confirm())

    def test_review_requires_video_reply_and_matching_report(self):
        from muse_response import SubmissionReview, _BEFORE_SEND
        trace = Trace("thread", "00000000-0000-4000-8000-000000000001",
                      "00000000-0000-4000-8000-000000000002", "00000000-0000-4000-8000-000000000003")
        for change in ("reply", "report", "delegate", "valid"):
            with self.subTest(change=change):
                self.page.evaluate("document.body.replaceChildren()")
                self.submitted_activity("video", trace)
                self.assertIn(trace.job, self.page.evaluate(_BEFORE_SEND))
                if change == "reply":
                    self.page.evaluate("document.querySelectorAll('section')[1].remove()")
                if change == "report":
                    self.page.evaluate("reports[0].report='video_id 00000000-0000-4000-8000-000000000009'")
                review = SubmissionReview(None)
                review.before = frozenset(["call_"+"2"*32] if change == "delegate" else [])
                self.assertEqual(review.confirm(self.page, "video", trace, self.prompt, lambda: True,
                                                timeout=1), change == "valid")
                self.assertEqual(self.page.evaluate("openCount"), int(change in ("report", "valid")))

    def test_video_running_before_reply(self):
        from dataclasses import replace
        from unittest.mock import patch
        from muse_response import SubmissionReview
        trace = Trace("thread", "00000000-0000-4000-8000-000000000001",
                      "00000000-0000-4000-8000-000000000002", "00000000-0000-4000-8000-000000000003")
        pinned = replace(trace, delegate="call_"+"2"*32)
        review = SubmissionReview(None)
        review.before = frozenset([pinned.delegate])
        self.assertFalse(review.fresh(pinned))
        for change in ("goal", "delegate", "same"):
            with self.subTest(change=change):
                self.page.evaluate("document.body.replaceChildren()")
                self.submitted_activity("video", trace)
                self.page.evaluate("""change => {
                  document.querySelectorAll('section')[1].remove();
                  const a=document.querySelector('body > button').__reactFiberTest.memoizedProps.action;
                  a.status='running'; a.details.finish_status=null;
                  if(change==='goal') a.details.goal.id=a.message_id=a.message_id.slice(0,-1)+'7';
                  if(change==='delegate'){
                    const s=a.details.goal_actions[0];
                    s.subject_id='call_'+'8'.repeat(32);
                    s.id=s.id.slice(0,-37)+s.subject_id;
                  }
                }""", change)

                def finish(_):
                    self.assertEqual(self.page.evaluate("openCount"), 0)
                    self.page.evaluate("document.body.replaceChildren()")
                    self.submitted_activity("video", trace)

                review.before = frozenset()
                with patch.object(self.page, "wait_for_timeout", side_effect=finish) as wait:
                    result = review.confirm(self.page, "video", pinned if change=="same" else trace,
                                            self.prompt, lambda: True, timeout=2)
                wait.assert_called_once()
                self.assertEqual(result, change == "same")
                self.assertEqual(self.page.evaluate("openCount"), int(change == "same"))
        wrong = replace(pinned, delegate="call_"+"9"*32)
        self.assertIsNone(video_detail(self.page, wrong, self.prompt, current=lambda _: True))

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
            detail = video_detail(self.page, trace, self.prompt, current=lambda _: True)
            self.assertEqual(detail["path"], "workspace/video-projects/"+job+"/original.mp4")
            self.page.evaluate("""path => {
              const el = document.querySelector('video'), src = el.currentSrc;
              const originalSource = '/fixture/'+path;
              const mediaItem = {kind:'video', path:originalSource, originalSource, filename:'original.mp4'};
              el.__reactFiberTest = {memoizedProps:{src,mediaItem,source:{url:src}},
                                     return:{memoizedProps:{src:originalSource,goalActions:reports}}};
            }""", detail["path"])
            return trace, video_identifier(self.page, trace, self.prompt,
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
        return trace, image_identifier(self.page, trace, self.prompt,
                                       current=lambda thread: thread == "thread"), data

    @unittest.skipUnless(os.environ.get("MUSE_LOCAL_FIXTURES"), "private archives")
    def test_image_report_must_match_staged_call_and_publication(self):
        from muse_response import _TOOL_DETAIL
        from muse_worker import _OPEN_ORIGINAL
        trace, identify, _ = self.mounted("image")
        self.queued_viewer("image")
        link = mounted_activity(self.page, "image", trace, self.prompt, current=lambda _: True)
        query = dict(media="image", goal=link["goal"], execution=trace.execution,
                     job=trace.job, path=identify.detail["path"])
        self.assertFalse(self.page.evaluate(_OPEN_ORIGINAL, ["detail", dict(link, call="other")]))
        self.assertTrue(self.page.evaluate(_OPEN_ORIGINAL, ["detail", link]))
        self.assertEqual(self.page.evaluate("opens"), ["detail"])
        self.assertIs(self.page.evaluate(_TOOL_DETAIL, query), True)
        for key in ("goal", "execution", "job", "path"):
            self.assertIsNone(self.page.evaluate(_TOOL_DETAIL, dict(query, **{key: "other"})))
        for field, value in (("subjectId", "other"), ("agentId", "other"), ("id", "other"),
                             ("status", "RUNNING"), ("actionIndex", 2), ("report", "empty"),
                             ("report", query["path"] + "?x"), ("report", "extra/" + query["path"]),
                             ("report", query["path"] + " second.webp"),
                             ("report", "workspace/imagine_media/other.webp")):
            old = self.page.evaluate("k=>imageReport[k]", field)
            self.page.evaluate("([k,v])=>imageReport[k]=v", [field, value])
            self.assertIsNone(self.page.evaluate(_TOOL_DETAIL, query), field)
            self.page.evaluate("([k,v])=>imageReport[k]=v", [field, old])
        self.assertIs(self.page.evaluate(_TOOL_DETAIL, query), True)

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

    def test_publication_refresh_timestamp(self):
        from muse_response import _IMAGE_PUBLICATION
        self.page.evaluate("""() => {
          const path='workspace/imagine_media/source.webp';
          const rows=[
            {id:'source',role:'assistant',rootMessageExecutionId:'execution',
             images:[{path,filename:'source.webp',mimeType:'image/webp'}]},
            {id:'output',role:'assistant',presentations:[{kind:'image',hostMessageId:'output',
              presentationMessageId:'output',presentationId:'presentation',data:{images:[{
                publicationId:'publication',path:'/private/imagine_media/source.webp',mime:'image/webp',
                width:2048,height:1152,byteLen:961028,missing:false}]}}]},
            {id:'video',role:'user',rootMessageExecutionId:'video-exec',content:'test',
             replyToTarget:{type:'presentation',presentationEventId:'output'}}];
          window.duplicates=rows.map(msg=>{
            const row=document.body.appendChild(document.createElement('section'));
            row.dataset.messageId=msg.messageId=msg.id;
            const copy=structuredClone(msg);
            msg.updatedAt=1;
            copy.updatedAt=2;
            for(const data of [msg,copy])
              row.appendChild(document.createElement('span')).__reactFiberTest={memoizedProps:{msg:data}};
            return copy;
          });
        }""")
        pin = dict(execution="execution")
        self.assertEqual(self.page.evaluate(_IMAGE_PUBLICATION, pin)["size"], 961028)
        pin["video"] = dict(message="video", execution="video-exec")
        self.assertEqual(self.page.evaluate(_IMAGE_PUBLICATION, pin)["width"], 2048)
        for change in ("duplicates[0].rootMessageExecutionId='other'",
                       "duplicates[0].images[0].path='other.webp'",
                       "duplicates[1].presentations[0].data.images[0].updatedAt=3",
                       "duplicates[1].presentations[0].data.images[0].publicationId='other'",
                       "duplicates[2].content='changed'",
                       "duplicates[2].replyToTarget.presentationEventId='other'"):
            with self.subTest(change=change):
                self.page.evaluate("window.backup=structuredClone(duplicates)")
                self.page.evaluate(change)
                self.assertIsNone(self.page.evaluate(_IMAGE_PUBLICATION, pin))
                self.page.evaluate("duplicates.forEach((copy,i)=>Object.assign(copy,backup[i]))")
                self.assertIsNotNone(self.page.evaluate(_IMAGE_PUBLICATION, pin))

    def queued_viewer(self, media):
        self.page.evaluate("""media => {
          const dialog = document.querySelector('div');
          const el = dialog.querySelector('img,video');
          dialog.removeAttribute('role');
          dialog.hidden = true;
          el.hidden = true;
          window.opens = [];
          const show = () => { dialog.hidden=false; dialog.setAttribute('role','dialog'); };
          const display = () => { window.opens.push(media); show(); el.hidden=false; };
          if (media==='image') {
            const activity = document.querySelector('body > button');
            activity.type='button';
            activity.innerText='Activity';
            const step = activity.__reactFiberTest.memoizedProps.action.details.goal_actions[0];
            window.imageReport = {id:step.id,actionIndex:1,kind:step.kind,agentId:step.agent_id,
              subjectId:step.subject_id,status:'SUCCESS',report:'Saved: workspace/imagine_media/source.webp'};
            activity.onclick=()=>{
              const detail=document.body.appendChild(document.createElement('div'));
              detail.setAttribute('role','dialog');
              for(const item of [imageReport,structuredClone(imageReport)])
                detail.appendChild(document.createElement('button')).__reactFiberTest =
                  {memoizedProps:{goalActions:[item]}};
              window.opens.push('detail');
            };
            const group = dialog.appendChild(document.createElement('div'));
            group.setAttribute('role','group');
            group.setAttribute('data-media-edit-backdrop','');
            const layer = group.appendChild(document.createElement('div'));
            layer.setAttribute('data-media-edit-backdrop','');
            layer.appendChild(el);
            const thumbnail = dialog.appendChild(el.cloneNode(true));
            thumbnail.hidden=false;
            thumbnail.width=60;
            const row = document.querySelector('[data-message-id="output"]');
            const b = document.createElement('button');
            row.scrollIntoView=()=>setTimeout(()=>row.appendChild(b),60);
            b.type='button';
            b.setAttribute('aria-label','Open generated image');
            b.setAttribute('data-hatch-thread-media','');
            const mediaItem=el.__reactFiberTest.memoizedProps.item;
            b.__reactFiberTest={memoizedProps:{mediaItem}};
            b.onclick=display;
          } else {
            const b=document.querySelector('body > button');
            b.type='button'; b.innerText='Activity';
            b.onclick=()=>{window.opens.push('detail'); show();};
            const play=dialog.appendChild(document.createElement('button'));
            play.type='button'; play.innerText='Play';
            play.setAttribute('aria-label','Play original.mp4');
            play.__reactFiberTest={memoizedProps:{src:el.__reactFiberTest.memoizedProps.mediaItem.path}};
            play.onclick=display;
          }
        }""", media)

    @unittest.skipUnless(os.environ.get("MUSE_LOCAL_FIXTURES"), "private archives")
    def test_managed_collection(self):
        from io import BytesIO
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock, patch
        from muse_desktop import Controller
        from muse_worker import collect_original
        for media in ("image", "video"):
            with self.subTest(media=media), TemporaryDirectory() as directory:
                self.page.goto("https://muse.ai/")
                trace, _, data = self.mounted(media)
                self.queued_viewer(media)
                scope = "1"*64
                folder = Path(directory)/scope
                (folder/"profile").mkdir(parents=True)
                owner = Controller(Path(directory), Mock(), lambda: True)
                owner.handle("status", dict(scope=scope))
                owner.viewer.address.return_value = "sample@example.invalid"
                owner.observe("check", folder)
                proof = owner.observe("confirm", folder)
                saved = (folder/"binding.json").read_bytes()
                def collect(sink, check):
                    with patch("muse_worker.Viewer") as factory, patch.object(self.page, "goto") as goto:
                        goto.return_value.ok = True
                        viewer = factory.return_value
                        viewer.linked = None
                        viewer.home = self.page
                        viewer.browser.pages = [self.page]
                        viewer.address.return_value = owner.viewer.address.return_value
                        try:
                            collect_original(owner, scope, media=media, trace=trace, text="fixture prompt",
                                             check_account=check, in_thread=lambda page,t: t=="thread",
                                             source=BytesIO(bytes([1])*100), sink=sink)
                        finally:
                            viewer.stop.assert_called_once()
                            self.assertIsNone(owner.worker_cancel)
                            self.assertEqual((folder/"binding.json").read_bytes(), saved)
                sink = BytesIO()
                def takeover(value):
                    if self.page.evaluate("opens.length"):
                        owner.worker_cancel.set()
                    return value == proof
                with self.assertRaises(ComposerStopped):
                    collect(sink, takeover)
                self.assertEqual(sink.getvalue(), b"")
                self.page.goto("https://muse.ai/")
                self.mounted(media)
                self.queued_viewer(media)
                collect(sink, lambda value: value == proof)
                self.assertEqual(self.page.evaluate("opens"), ["image"] if media=="image" else ["detail","video"])
                _, payload = sink.getvalue().split(b"\n", 1)
                self.assertTrue(payload[:len(data)] == data)
                self.assertTrue(payload[len(data):].startswith(b'["complete-v1"'))

    @unittest.skipUnless(os.environ.get("MUSE_LOCAL_FIXTURES"), "private archives")
    def test_transfer_keeps_original_viewer(self):
        from io import BytesIO
        from muse_original import verified_viewer

        for media, change in (("image", "duplicate"), ("image", "dialog"),
                              ("image", "replace"), ("video", "hide")):
            with self.subTest(media=media, change=change):
                self.page.goto("https://muse.ai/")
                trace, identify, data = self.mounted(media)
                page, sink = self.page, BytesIO()

                class Acks:
                    count = 0

                    def read(self, n):
                        self.count += 1
                        if self.count == 2:
                            page.evaluate("""change => {
                              const dialog=document.querySelector('[role=dialog]');
                              if (change==='duplicate') dialog.append(dialog.querySelector('img').cloneNode(true));
                              if (change==='dialog') {
                                const other=dialog.cloneNode(false);
                                other.append(...dialog.childNodes);
                                dialog.replaceWith(other);
                              }
                              if (change==='hide') dialog.setAttribute('aria-hidden','true');
                              if (change==='replace') {
                                const image=dialog.querySelector('img');
                                const url=URL.createObjectURL(document.querySelector('input').files[0]);
                                image.__reactFiberTest.memoizedProps.src=image.src=url;
                                return image.decode();
                              }
                            }""", change)
                        return bytes([1])

                with self.assertRaisesRegex(ComposerStopped, "original_changed"):
                    with verified_viewer(page, media, trace, current=lambda: True,
                                         identify=identify) as (result, check):
                        transfer_original(result, observe=lambda: ("a"*64, check()),
                                          source=Acks(), sink=sink)
                header, payload = sink.getvalue().split(b"\n", 1)
                self.assertIn(b"original-v1", header)
                self.assertEqual(payload, data[:196608])

    def serve(self, media, root=None):
        if root is not None:
            self.prompt = (root / "message.txt").read_text(encoding="utf8")
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock, patch
        from muse_dispatch import _scope_id, _save_receipt, serve_original
        from muse_desktop import Controller
        trace, _, _ = self.mounted(media)
        self.queued_viewer(media)
        binding = dict(scope=dict(organization_id="org", user_id="owner", project_id="project"),
                       intent=dict(idempotency_key="socket"))
        if os.getenv("TEST_FRAME_SCOPE"):
            import json
            org, user, project = json.loads(os.environ["TEST_FRAME_SCOPE"])
            binding["scope"] = dict(organization_id=org, user_id=user, project_id=project)
        scope = _scope_id(binding["scope"])
        with TemporaryDirectory() as tmp:
            owner = Controller(root or Path(tmp), Mock(), lambda: True)
            folder = owner.root / scope
            if root is None:
                (folder / "profile").mkdir(parents=True)
                owner.handle("status", dict(scope=scope))
                owner.salt = "00"*32
                owner.viewer.address.return_value = "sample@example.invalid"
                owner.observe("check", folder)
                proof = owner.observe("confirm", folder)
                _save_receipt(owner, media, binding, "fixture prompt", proof, trace)
            else:
                owner.handle("status", dict(scope=scope))
            with patch("muse_worker.Viewer") as factory, patch.object(self.page, "goto") as goto:
                goto.return_value.ok = True
                viewer = factory.return_value
                viewer.linked = None
                viewer.home = self.page
                viewer.browser.pages = [self.page]
                viewer.address.return_value = "sample@example.invalid"
                serve_original(owner, sys.stdin.buffer, sys.stdout.buffer)
                viewer.stop.assert_called_once()
                self.assertIsNone(owner.worker_cancel)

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
        self.page.evaluate("""() => {
          const dialog=document.querySelector('[role=dialog]');
          const image=dialog.querySelector('img');
          const frame=dialog.appendChild(document.createElement('div'));
          frame.setAttribute('role','group');
          frame.setAttribute('data-media-edit-backdrop','');
          frame.appendChild(image);
          dialog.appendChild(image.cloneNode(true));
          dialog.appendChild(frame.cloneNode(true));
        }""")
        with self.assertRaisesRegex(ComposerStopped, "ambiguous_original"):
            read()
        self.page.evaluate("""() => {
          const dialog=document.querySelector('[role=dialog]');
          dialog.lastChild.remove();
          dialog.lastChild.remove();
        }""")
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
    if (len(sys.argv) == 4 and sys.argv[1] == "recover") or sys.argv[1:] in (["image"], ["video"], ["socket","image"], ["socket","video"]):
        test = ViewerTests()
        try:
            test.setUp()
            if sys.argv[1] == "recover":
                test.serve(sys.argv[2], Path(sys.argv[3]))
            elif sys.argv[1] == "socket":
                test.serve(sys.argv[2])
            else:
                test.extract(sys.argv[1])
        finally:
            test.doCleanups()
    else:
        unittest.main()
