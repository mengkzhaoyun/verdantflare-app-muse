"""Offline form and receipt source for TestComposerLedger. No live requests."""
from tempfile import TemporaryDirectory
from unittest.mock import patch
from dataclasses import asdict
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "clients/browser"))
from test_muse_composer import HTML
from muse_composer import Trace
from muse_desktop import Controller, Viewer
from muse_worker import managed_session
from muse_response import observe_submission
from playwright.sync_api import sync_playwright


def exchange(event):
    print(json.dumps(event), flush=True)
    return input() == "ok"


def run(pw, root, media):
    scope = "1" * 64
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

    def pin(receipt):
        return len(requests) == 1 and exchange({"trace": asdict(receipt)})

    def claim(kind, message, files):
        return not files and exchange({"media": kind, "message": message})

    with patch.object(Viewer, "launch", launch):
        with managed_session(owner, scope, media=media, claim=claim, observe=observe, pin=pin,
                             check_account=lambda proof: exchange({"proof": proof})) as sender:
            if exchange({"ready": True}):
                sender.send_once(payload["message"])
    assert len(requests) == 1 and owner.worker_cancel is None


if __name__ == "__main__":
    with TemporaryDirectory() as folder, sync_playwright() as pw:
        run(pw, Path(folder), sys.argv[1])
