"""Offline restart check run against the managed image's installed files."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import os
import sys
import subprocess

sys.path.insert(0, "/opt")
from playwright.sync_api import Page
from muse_composer import ComposerStopped, Trace
from muse_desktop import Controller, HOME, Viewer
from muse_dispatch import dispatch_task
from muse_input import text_loader
from muse_response import observe_submission
from muse_original import measure_original, read_viewer


# No connection to Muse. The synthetic owner is visible only if Chromium opens
# the same isolated profile again, independently of the saved binding file.
HTML = """<!doctype html><meta charset=utf-8>
<div aria-label="Account">Account<br><span id="owner"></span></div>
<div role="button">
<input type=file multiple><textarea aria-label="Message"></textarea>
<button aria-label="Send">Send</button>
</div>
<script>
const id = document.querySelector('#owner');
id.textContent = localStorage.getItem('fixture-owner') || '';
document.querySelector('button').onclick = () => fetch('/offline', {
  method:'POST',body:document.querySelector('textarea').value
});
</script>"""

navigate = Page.goto


def check(root):
    scope = sha256(b'["org","user","project"]').hexdigest()
    folder = root / scope
    folder.mkdir()
    sends = []
    events = []
    email = "owner@example.invalid"
    traces = {}

    def route(request):
        req = request.request
        if req.url == HOME and req.method == "GET":
            return request.fulfill(content_type="text/html", body=HTML)
        if req.url == HOME + "offline" and req.method == "POST" and req.post_data in traces:
            sends.append(req.post_data)
            return request.fulfill(json=vars(traces[req.post_data]))
        return request.abort()

    def local(page, url, **kwargs):
        assert url == HOME
        page.route("**/*", route)
        return navigate(page, url, **kwargs)

    def observe(page, media):
        def subscribe():
            return observe_submission(page, lambda req: req.url == HOME + "offline"
                                      and req.post_data == media,
                                      lambda response: Trace(**response.json()), timeout=3000)
        return subscribe

    with patch.object(Page, "goto", local):
        setup = Controller(root, Viewer(), lambda: True)
        try:
            setup.viewer.launch(folder / "profile", interactive=False)
            page = setup.viewer.home
            page.wait_for_load_state("domcontentloaded")
            page.evaluate("""email => {
                localStorage.setItem('fixture-owner', email)
                document.querySelector('#owner').textContent = email
            }""", email)
            setup.observe("check", folder)
            proof = setup.observe("confirm", folder)
            assert proof
        finally:
            setup.viewer.stop()

        def record(event):
            assert event[0] == proof
            if event[1] in ("pin", "done"):
                assert event[-1] == traces[sends[-1]].job
            events.append(event[1])
            return True

        def dispatch(media):
            intent = dict(model_id="muse-" + media + "-2", domain_task_id="task-" + media,
                          idempotency_key="key-" + media, channel_account_id="account",
                          operation="generate", input_sha256="1"*64)
            task = SimpleNamespace(media=media, frame=None, pin=None, references=(),
                                   binding=lambda: dict(scope=dict(organization_id="org", user_id="user",
                                                                   project_id="project"), intent=intent))
            owner = Controller(root, Viewer(), lambda: True)
            owner.handle("status", {"scope": scope})
            try:
                dispatch_task(owner, task, reload_task=lambda: task, render=lambda item: item.media,
                              observe=lambda page: observe(page, media),
                              stream=SimpleNamespace(exchange=record, send=record))
            finally:
                assert owner.worker_cancel is None and not owner.session and not owner.email

        for media, job in [("image", "call_" + "1"*32),
                           ("video", "00000000-0000-4000-8000-000000000003")]:
            traces[media] = Trace("thread", "00000000-0000-4000-8000-000000000001",
                                  "00000000-0000-4000-8000-000000000002", job)
            events.clear()
            dispatch(media)
            assert [e for e in events if e != "check"] == ["ready", "claim", "pin", "done"]
        assert sends == ["image", "video"]

        # Re-open the same directory with a different synthetic owner.
        try:
            setup.viewer.launch(folder / "profile", interactive=False)
            setup.viewer.home.wait_for_load_state("domcontentloaded")
            setup.viewer.home.evaluate("localStorage.setItem('fixture-owner', 'other@example.invalid')")
        finally:
            setup.viewer.stop()
        events.clear()
        try:
            dispatch("image")
        except ComposerStopped as error:
            assert str(error) == "binding_mismatch"
        else:
            raise AssertionError("unexpected owner accepted")
        assert not events and sends == ["image", "video"]


def check_decoders(root):
    from PIL import Image
    image = root / "sample.webp"
    Image.new("RGB", (32, 16)).save(image, "WEBP")
    assert measure_original(image.read_bytes(), "image/webp", 32, 16)["aspect_ratio"] == "2:1"
    movie = root / "sample.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "color=size=32x16:rate=2:duration=1", "-an", "-c:v", "libx264",
                    "-threads", "1", str(movie)], timeout=20, check=True)
    info = measure_original(movie.read_bytes(), "video/mp4", 32, 16)
    assert (info["frames"], info["duration_ms"], info["audio_tracks"]) == (2, 1000, [])


os.environ["HOME"] = "/tmp"
with TemporaryDirectory() as temp:
    check_decoders(Path(temp))
    check(Path(temp))
