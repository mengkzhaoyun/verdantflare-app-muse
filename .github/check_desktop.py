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
    center_url = "https://accountscenter.meta.com/"
    account = '<li role="listitem"><a role="link" href="/account_overview/?source=settings">Sample@example.invalid<br>Other</a></li>'
    def fixture(route):
        route.fulfill(content_type="text/html", body='<ul role="list">' + account + '</ul>')
    viewer.browser.route("**/*", fixture)
    page.route("**/settings", lambda route: route.fulfill(content_type="text/html", body='<meta charset="utf-8"><dialog open role="dialog"><button role="button" onclick="window.open(\'https://accountscenter.meta.com/\', \'_blank\', \'noopener\')">Meta 账户<br>Nickname</button></dialog>') )
    page.goto("https://muse.ai/settings")
    unrelated = viewer.browser.new_page()
    unrelated.goto(center_url)
    assert viewer.address() is None
    unrelated.close()
    with viewer.browser.expect_page(timeout=5000) as opened:
        page.locator("button").click()
    center = opened.value
    center.wait_for_selector("a", timeout=5000)
    assert viewer.address() == "sample@example.invalid"
    extra = viewer.browser.new_page()
    assert viewer.address() is None
    extra.close()
    center.set_content('<ul role="list">' + account * 2 + '</ul>')
    assert viewer.address() is None
    center.goto("https://accountscenter.meta.com.example.invalid/")
    assert viewer.address() is None
    center.close()
    page.goto("https://muse.ai/settings")
    page.evaluate("""() => {
        document.querySelector('dialog').close();
        document.body.insertAdjacentHTML('beforeend',
            '<button aria-label="设置" onclick="this.nextElementSibling.hidden=false"></button>' +
            '<div role="menu" hidden><div role="menuitem" onclick="document.body.firstElementChild.show()">设置<br>Ctrl+,</div></div>');
    }""")
    assert viewer.address() is None
    assert viewer.address(navigate=True) == "sample@example.invalid", viewer.reason
    assert viewer.address() == "sample@example.invalid"
    viewer.browser.pages[1].close()
finally:
    viewer.stop()
assert not viewer.running()
