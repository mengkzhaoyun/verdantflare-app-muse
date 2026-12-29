"""Offline form and receipt source for TestComposerLedger. No live requests."""
from tempfile import TemporaryDirectory
from unittest.mock import patch
from dataclasses import asdict
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "clients/browser"))
from test_muse_composer import HTML
import os
from muse_composer import Attachment, Trace
from muse_desktop import Controller, Viewer
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "clients/python"))
from muse_task import TextScope, validate_record
from muse_orders import Orders
from muse_dispatch import DesktopStream, dispatch_task
from types import SimpleNamespace
from hashlib import sha256
from muse_response import observe_submission
from playwright.sync_api import sync_playwright


def run(pw, root, media):
    scope = sha256(b'["org","owner","project"]').hexdigest()
    folder = root / scope
    (folder / "profile").mkdir(parents=True)
    owner = Controller(root, Viewer(), lambda: True)
    owner.handle("status", {"scope": scope})
    owner.salt = "00"*32
    with patch.object(owner.viewer, "address", return_value="sample@example.invalid"):
        owner.observe("check", folder)
        owner.observe("confirm", folder)
    home = "https://muse.ai/"
    endpoint = home + "__offline__"
    payload = {"message": "test prompt", "media": media}
    job = "call_" + "1"*32 if media == "image" else "00000000-0000-4000-8000-000000000003"
    trace = Trace("thread", "00000000-0000-4000-8000-000000000001",
                  "00000000-0000-4000-8000-000000000002", job)
    requests = []

    def offline(route):
        req = route.request
        if req.url == home and req.method == "GET":
            return route.fulfill(content_type="text/html", body=HTML +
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

    def observe(page):
        def subscribe():
            page.evaluate("""media => send.addEventListener('click', () => {
              fetch('/__offline__', {method:'POST', body:JSON.stringify({media,message:field.value})});
            }, true)""", media)
            return observe_submission(page, lambda req: req.url == endpoint and req.post_data_json == payload,
                                      lambda res: Trace(**res.json()), timeout=3000)
        return subscribe

    account = input()
    model = "muse-" + media + "-2"
    image = media == "image"
    params = {"engine" if image else "route": "muse", "project_id": "project",
              "model": model, "prompt": payload["message"]}
    attachments = ()
    if sys.argv[2] == "first-frame":
        data = (Path(os.environ["MUSE_LOCAL_FIXTURES"]) / "I5-iceland.webp").read_bytes()
        digest = sha256(data).hexdigest()
        artifact = "vfa1_11111111-1111-7111-8111-111111111111"
        params.update(artifact_id=artifact, duration_seconds=5,
                      image_output=dict(artifact_id=artifact, image_task="imgtask-1111111111111111",
                                        slot=0, sha256=digest))
        attachments = (Attachment(data, "image/webp", digest),)

    def verify(box, expected_files):
        hashes = box.locator("input").evaluate("""async n => Promise.all([...n.files].map(async f =>
          Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",await f.arrayBuffer())),
            b=>b.toString(16).padStart(2,"0")).join("")))""")
        return hashes == [item.digest for item in expected_files]

    expected = Orders._intent(task="task-composer", key="composer", account=account,
                              model=model, operation="generate", parameters=params)
    authority = dict(organization_id="org", user_id="owner")
    record = SimpleNamespace(project_id="project", task_id="task-composer", video_task_id="task-composer",
                             engine="muse", service="muse", model=model, idempotency_key="composer",
                             request=params, request_params=dict(params, channel_authority=authority),
                             authority=authority, input_digest=expected["input_sha256"])
    task = validate_record(record, media, TextScope("org", "owner", "project"), account, expected)

    class TestStream(DesktopStream):
        def send(self, event):
            if event[1] == "done" and sys.argv[2] == "disconnect":
                return
            super().send(event)

    with patch.object(Viewer, "launch", launch):
        dispatch_task(owner, task, observe=observe, stream=TestStream(sys.stdin, sys.stdout),
                      attachments=attachments, verify_files=verify,
                      render=lambda t: t.arguments()["parameters"]["prompt"])
    assert len(requests) == 1 and owner.worker_cancel is None


if __name__ == "__main__":
    with TemporaryDirectory() as folder, sync_playwright() as pw:
        run(pw, Path(folder), sys.argv[1])
