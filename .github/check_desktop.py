"""Runs only in a network-isolated release container."""
from pathlib import Path
import os
import sys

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
                   body='<dialog open role="dialog">Account<br>sample@example.invalid</dialog>'
                        '<input autofocus style="position:fixed;top:50%;left:50%;transform:translate(-50%,-50%)">'))
        return navigate(page, *args, **kwargs)

    with patch.object(Page, "goto", local):
        viewer.start(Path("/tmp/test-profile"))
    assert viewer.running()
    viewer.browser.pages[0].wait_for_selector("dialog", timeout=5000)
    assert viewer.address() == "sample@example.invalid"
    page = viewer.browser.pages[0]
    page.locator("input").fill("preserved")
    client = viewer.driver.chromium.launch(executable_path="/usr/bin/chromium", headless=True)
    try:
        remote = client.new_page(viewport={"width": 2560, "height": 1308})
        remote.goto("http://127.0.0.1:48083/?path=websockify&autoconnect=1&resize=remote")
        remote.wait_for_selector("canvas", state="attached")
        for width, height in [(2560, 1308), (1440, 900), (390, 844), (1024, 600), (1920, 1000)]:
            remote.set_viewport_size({"width": width, "height": height})
            page.wait_for_function(
                "([w,h]) => innerWidth === w && innerHeight === h && screenX === 0 && screenY === 0",
                arg=[width, height], timeout=10000)
            remote.wait_for_function(
                "([w,h]) => [...document.querySelectorAll('canvas')].some(c => c.width === w && c.height === h)",
                arg=[width, height], timeout=10000)
            assert page.locator("input").input_value() == "preserved"
            assert page.evaluate("document.activeElement.tagName") == "INPUT"
            assert remote.title() == "Muse · 登录"
            assert remote.locator("link[rel=icon]").get_attribute("href").startswith("data:image/svg+xml")
            assert not remote.locator("#noVNC_notification_overlay").is_visible()
        remote.close()
        remote = client.new_page(viewport={"width": 1280, "height": 720})
        remote.goto("http://127.0.0.1:48083/?path=websockify&autoconnect=1&resize=remote")
        page.wait_for_function("innerWidth === 1280 && innerHeight === 720", timeout=10000)
        assert page.locator("input").input_value() == "preserved"
    finally:
        client.close()
finally:
    viewer.stop()
assert not viewer.running()
