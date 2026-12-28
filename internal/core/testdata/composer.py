"""Offline form and receipt source for TestComposerLedger. No live requests."""
from contextlib import contextmanager
from dataclasses import asdict
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "clients/browser"))
from test_muse_composer import HTML
from muse_composer import Composer, Trace
from playwright.sync_api import sync_playwright


def exchange(event):
    print(json.dumps(event), flush=True)
    return input() == "ok"


def run(browser, media):
    context = browser.new_context(service_workers="block")
    page = context.new_page()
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
            return route.fulfill(content_type="text/html", body=HTML)
        if req.url == endpoint and req.method == "POST" and req.post_data_json == payload:
            requests.append(req)
            return route.fulfill(json=asdict(trace))
        route.abort()

    context.route("**/*", offline)
    page.goto(home)
    page.evaluate("""media => send.addEventListener('click', () => {
      fetch('/__offline__', {method:'POST', body:JSON.stringify({media,message:field.value})});
    }, true)""", media)

    @contextmanager
    def observe():
        with page.expect_response(endpoint, timeout=3000) as pending:
            yield lambda: Trace(**pending.value.json())

    def pin(receipt):
        return (len(requests) == 1 and page.evaluate("submissions") == 1
                and exchange({"trace": asdict(receipt)}))

    def claim(kind, message, files):
        return not files and exchange({"media": kind, "message": message})

    Composer(page, media=media, check=lambda: exchange({"check": True}),
             claim=claim, observe=observe, pin=pin).send_once(payload["message"])


if __name__ == "__main__":
    with sync_playwright() as pw:
        chromium = pw.chromium.launch(headless=True)
        try:
            run(chromium, sys.argv[1])
        finally:
            chromium.close()
