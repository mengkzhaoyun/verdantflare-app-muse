"""Runs only in a network-isolated release container."""
from pathlib import Path
import os
import sys
from urllib.request import urlopen

sys.path.insert(0, "/opt")
from muse_desktop import Viewer

os.environ.update(HOME="/tmp", DISPLAY=":1")
viewer = Viewer()
try:
    from playwright.sync_api import Page
    from unittest.mock import patch
    navigate = Page.goto

    def local(page, *args, **kwargs):
        page.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html",
                   body='<dialog open role="dialog">Account<br>sample@example.invalid</dialog>'))
        return navigate(page, *args, **kwargs)

    with patch.object(Page, "goto", local):
        viewer.start(Path("/tmp/test-profile"))
    assert viewer.running()
    viewer.browser.pages[0].wait_for_selector("dialog", timeout=5000)
    assert viewer.address() == "sample@example.invalid"
    with urlopen("http://127.0.0.1:48083/", timeout=3) as response:
        assert response.status == 200
finally:
    viewer.stop()
assert not viewer.running()
