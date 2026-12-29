"""Offline form and receipt source for TestComposerLedger. No live requests."""
from tempfile import TemporaryDirectory
from unittest.mock import patch
from dataclasses import asdict
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "clients/browser"))
from test_muse_composer import HTML, PREVIEWS
import os
from muse_composer import Trace
from muse_desktop import Controller, Viewer
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "clients/python"))
from muse_task import TextScope, validate_record
from muse_orders import Orders
from muse_dispatch import stored_trace, DesktopStream, dispatch_task, dispatch_stored, render_message
from types import SimpleNamespace
from hashlib import sha256
from muse_response import observe_submission
from playwright.sync_api import sync_playwright


def run(pw, root, media):
    ids = os.getenv("TEST_FRAME_SCOPE", '["org","owner","project"]')
    org, user, project = json.loads(ids)
    scope = sha256(ids.encode()).hexdigest()
    folder = root / scope
    (folder / "profile").mkdir(parents=True)
    owner = Controller(root, Viewer(), lambda: True)
    owner.handle("status", {"scope": scope})
    owner.salt = "00"*32
    with patch.object(owner.viewer, "address", return_value="sample@example.invalid"):
        owner.observe("check", folder)
        proof = owner.observe("confirm", folder)
    home = "https://muse.ai/"
    endpoint = home + "__offline__"
    payload = {"message": "test prompt", "media": media}
    job = "call_" + "1"*32 if media == "image" else "00000000-0000-4000-8000-000000000003"
    trace = Trace("thread", "00000000-0000-4000-8000-000000000001",
                  "00000000-0000-4000-8000-000000000002", job, "call_"+"2"*32 if media == "video" else None)
    requests = []
    browser_pages = []

    def offline(route):
        req = route.request
        if req.url == home and req.method == "GET":
            return route.fulfill(content_type="text/html", body=HTML + PREVIEWS +
                                 '<div aria-label="Account">Account<br>sample@example.invalid</div>')
        if req.url == endpoint and req.method == "POST" and req.post_data_json == payload:
            requests.append(req)
            return route.fulfill(json=asdict(trace))
        route.abort()

    def launch(viewer, profile, *, interactive):
        assert not interactive and profile == folder / "profile"
        viewer.browser = pw.chromium.launch_persistent_context(
            str(profile), headless=True, service_workers="block", proxy={"server": "http://127.0.0.1:1"})
        viewer.browser.route("**/*", offline)
        viewer.track_account_link(viewer.browser.pages[0])
        viewer.home.goto(home)

    def observe(page, **order):
        browser_pages.append(page)
        expected = payload
        if recovering or first_frame or project_images:
            expected = dict(media=order["media"], message=order["message"])
            assert expected == payload
            if project_images:
                assert order["image_digests"] == tuple(pin.sha256 for pin in ((task.pin,) if task.pin else ()) + task.references)
            else:
                assert bool(order["frame_digest"]) == bool(first_frame or os.getenv("TEST_FRAME_CREATE"))
            if first_frame:
                assert order["frame_digest"] == digest

        def subscribe():
            page.evaluate("""media => send.addEventListener('click', () => {
              fetch('/__offline__', {method:'POST', body:JSON.stringify({media,message:field.value})});
            }, true)""", media)
            def decode(res):
                if recovering or first_frame or project_images:
                    from test_muse_original import ViewerTests
                    history = ViewerTests()
                    history.page = page
                    history.prompt = payload["message"]
                    history.submitted_activity(media, trace)
                return Trace(**res.json())

            return observe_submission(page, lambda req: req.url == endpoint and req.post_data_json == expected,
                                      decode, timeout=3000)
        return subscribe

    project_images = sys.argv[2] in ("edit", "reference")
    first_frame = sys.argv[2] == "first-frame"
    recovering = len(sys.argv) == 6 and sys.argv[5] == "recover"
    if recovering or first_frame or project_images:
        identity = json.dumps(["muse-orders-v1", org, user, project, proof], separators=(",", ":"))
        account = "muse_" + sha256(identity.encode()).hexdigest()
    else:
        account = input()
    if sys.argv[2] == "stored":
        from stored import stores
        store, journal, _ = stores(media, Path(sys.argv[3]))
        scope_obj = TextScope(org, user, project)
        first = "请生成一张图片。画面比例 16:9。" if media == "image" else "请生成一段视频。画面比例 16:9。时长 5 秒。"
        payload["message"] = first + "\n冰岛湖面，薄雾随风飘动。"
        if os.getenv("TEST_TEXT_CREATE"):
            payload["message"] = first + "\nprivate lake"
        if os.getenv("TEST_FRAME_CREATE"):
            payload["message"] = "请以第一张附件图片为首帧生成一段视频。画面比例 16:9。时长 5 秒。\nprivate lake"
        with patch.object(Viewer, "launch", launch):
            if recovering:
                from muse_input import installed_submission
                owner.close()
                owner.online = True
                owner.verification_id = "abcdefff-0000-4000-8000-000000000003"
                owner.revision = "abcdefff-0000-4000-8000-000000000002"

                cfg = json.loads(os.environ.pop("TEST_INPUT_READER"))
                prefix = "MUSE_" + media.upper() + "_INPUT_"
                os.environ.update(MUSE_ORG=org, MUSE_USER=user, MUSE_PROJECT=project, MUSE_ACCOUNT=account)
                os.environ[prefix + "ORIGIN"] = cfg["origin"]
                os.environ[prefix + "TOKEN"] = cfg["token"]
                submit = installed_submission(observe=observe)
                assert prefix + "TOKEN" not in os.environ
                submit(owner, sys.stdin.buffer, sys.stdout.buffer)
            else:
                dispatch_stored(owner, journal, store, media=media, scope=scope_obj, account=account,
                                task_id=sys.argv[4], observe=observe, stream=DesktopStream(sys.stdin, sys.stdout))
        assert len(requests) == 1 and owner.worker_cancel is None
        restarted = Controller(root, Viewer(), lambda: True)
        restarted.handle("status", {"scope": scope})
        saved_task = journal.load(store, media=media, scope=scope_obj, account=account, task=sys.argv[4])
        assert stored_trace(restarted, saved_task, render_message(saved_task), proof, expected_job=job) == trace
        if recovering:
            # Replay the browser's observed request in the offline history page.
            (root / "message.txt").write_text(requests[0].post_data_json["message"], encoding="utf8")
            return
        # A later cancellation must block fresh submission without hiding history.
        from muse_project import ProjectMismatch
        task_id = sys.argv[4]
        if media == "image":
            store.update_status(task_id, "canceled")
        else:
            store.update(store.get(task_id), status="cancelled")
        identity = dict(media=media, scope=scope_obj, account=account, task=task_id)
        journal.load(store, **identity)
        try:
            journal.load(store, **identity, for_submission=True)
        except ProjectMismatch as exc:
            assert str(exc) == "conflicting_domain_status"
        else:
            raise AssertionError("cancelled task still dispatchable")
        return

    model = "muse-" + media + "-2"
    image = media == "image"
    params = {"engine" if image else "route": "muse", "project_id": "project",
              "model": model, "prompt": payload["message"]}
    if first_frame:
        assert "MUSE_LOCAL_FIXTURES" not in os.environ
        digest = sys.argv[3]
        artifact = "vfa1_11111111-1111-7111-8111-111111111111"
        params.update(artifact_id=artifact, duration_seconds=5,
                      image_output=dict(artifact_id=artifact, image_task="imgtask-1111111111111111",
                                        slot=0, sha256=digest))

    prefix = "请生成一张图片。" if image else "请生成一段视频。"
    if first_frame:
        prefix = "请以第一张附件图片为首帧生成一段视频。时长 5 秒。"
    task_scope = TextScope("org", "owner", "project")
    operation = "generate"
    if project_images:
        assert "MUSE_LOCAL_FIXTURES" not in os.environ
        from muse_project import ProjectScope
        params = json.loads(sys.argv[3])
        task_scope = ProjectScope(**params["project_input"]["scope"])
        prefix = "请按附件顺序使用参考图，生成一张图片。"
        if sys.argv[2] == "edit":
            operation = "edit"
            prefix = "请编辑第一张附件图片，其余附件按顺序作为参考图。"
    payload["message"] = prefix + "\ntest prompt"

    task_id = "imgtask-1111111111114111" if project_images else "task-composer"
    expected = Orders._intent(task=task_id, key="composer", account=account,
                              model=model, operation=operation, parameters=params)
    authority = dict(organization_id="org", user_id="owner")
    record = SimpleNamespace(project_id="project", task_id=task_id, video_task_id=task_id,
                             engine="muse", service="muse", model=model, idempotency_key="composer",
                             request=params, request_params=dict(params, channel_authority=authority),
                             authority=authority, input_digest=expected["input_sha256"])
    task = validate_record(record, media, task_scope, account, expected)

    class TestStream(DesktopStream):
        def exchange(self, event):
            ok = super().exchange(event)
            if (sys.argv[2] == "review-navigation" and event[1] == "check" and requests
                    and browser_pages[-1].url == home):
                browser_pages[-1].evaluate("history.pushState({}, '', '/thread/current')")
            return ok

        def send(self, event):
            if event[1] == "done" and sys.argv[2] == "disconnect":
                return
            super().send(event)

    with patch.object(Viewer, "launch", launch):
        if first_frame or project_images:
            from muse_dispatch import serve_submission
            owner.close()
            owner.online = True
            owner.verification_id = "abcdefff-0000-4000-8000-000000000003"
            owner.revision = "abcdefff-0000-4000-8000-000000000002"

            def load(**query):
                if project_images:
                    assert query["purpose"] == task.purpose and query["revision_id"] == task.scope.revision_id
                else:
                    assert query["frame_digest"] == task.frame.sha256
                return task

            if project_images and os.getenv("MUSE_DOMAIN_CHECKOUT"):
                from project_reader import installed_project_reader
                with installed_project_reader(root, task, account, observe) as submit:
                    submit(owner, sys.stdin.buffer, sys.stdout.buffer)
            else:
                serve_submission(owner, sys.stdin.buffer, sys.stdout.buffer, load=load, observe=observe)
        elif sys.argv[2] in ("review-interrupted", "review-navigation"):
            from muse_response import SubmissionReview
            from muse_composer import AcceptanceUnknown
            review = SubmissionReview(observe)
            def interrupt(page, kind, receipt, text, active):
                assert kind == media and receipt == trace and active()
                raise ConnectionError("review interrupted")
            with patch.object(review, "confirm", side_effect=interrupt) as confirm:
                try:
                    dispatch_task(owner, task, reload_task=lambda: task, observe=review.subscribe,
                                  stream=TestStream(sys.stdin, sys.stdout), render=render_message, review=review)
                except AcceptanceUnknown:
                    pass
                else:
                    raise AssertionError("accepted before review")
                if sys.argv[2] == "review-navigation":
                    confirm.assert_not_called()
                else:
                    confirm.assert_called_once()
            assert stored_trace(owner, task, render_message(task), proof, expected_job=job) == trace
            (root / "message.txt").write_text(requests[0].post_data_json["message"], encoding="utf8")
        else:
            dispatch_task(owner, task, reload_task=lambda: task, observe=observe,
                          stream=TestStream(sys.stdin, sys.stdout), render=render_message)
    assert len(requests) == 1 and owner.worker_cancel is None


if __name__ == "__main__":
    with TemporaryDirectory() as folder, sync_playwright() as pw:
        root = Path(sys.argv[3]) / "desktop" if len(sys.argv) == 6 and sys.argv[5] == "recover" else Path(folder)
        if sys.argv[2] in ("review-interrupted", "review-navigation"):
            root = Path(sys.argv[3])
        run(pw, root, sys.argv[1])
