"""Local managed app and real blob URLs. Only the Studio SDK transport is substituted."""
import json
import sys
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

cfg = json.loads(sys.stdin.readline())
origin = cfg["origin"]
assert urlsplit(origin).hostname == "127.0.0.1"
headers = {"Authorization": "Bearer " + cfg["secret"], "X-Station-Id": "station",
           "X-Organization-Id": "org", "X-User-Id": "user", "X-Request-Id": "test"}


def route_local(route):
    if not route.request.url.startswith(origin + "/"):
        route.abort()
        return
    route.continue_(headers={**route.request.headers, **headers})


def check_regrant(page):
    page.wait_for_function("document.querySelectorAll('#worksGrid [src^=blob]').length === 2")
    page.locator("#worksGrid .gallery-card").filter(has=page.locator("video")).click()
    frame = page.locator(".sources [aria-pressed=true] img[src^=blob]")
    frame.wait_for()
    old = frame.get_attribute("src")
    view = page.get_by_role("button", name="查看首帧", exact=True)
    view.wait_for()
    video = page.locator("a[download][href^=blob]")
    url = video.get_attribute("href")
    page.get_by_role("button", name="任务详情", exact=True).click()
    assert "原始首帧" in page.locator("#videoInfo").inner_text()
    print("image", flush=True)
    new_id = sys.stdin.readline().strip()
    assert new_id and new_id != cfg["ids"]["image"]
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    page.locator(".sources button[title=replacement] img[src^=blob]").wait_for()
    assert not page.locator(".sources [aria-pressed=true], #videoInfo[open], #videoInfo *").count()
    assert not view.count()
    assert not page.evaluate("url=>fetch(url).then(r=>r.ok,()=>false)", old)
    assert video.get_attribute("href") == url and page.evaluate("url=>fetch(url).then(r=>r.ok)", url)
    assert page.evaluate("""async id => (await window.$wujie.props.appSDK.app.request({
      method:'POST',path:'/v1/media',body:{id,slot:0,offset:0}
    })).status""", cfg["ids"]["image"]) == 404
    page.get_by_role("button", name="任务详情", exact=True).click()
    assert "原始首帧" not in page.locator("#videoInfo").inner_text()
    print("video", flush=True)
    assert sys.stdin.readline().strip() == "done"
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    page.wait_for_function("document.querySelectorAll('#worksGrid .gallery-card').length===1")
    assert not page.evaluate("url=>fetch(url).then(r=>r.ok,()=>false)", url)
    page.locator("#worksGrid .gallery-card").click()
    assert page.locator("a[download][href^=blob]").get_attribute("download") == new_id + "-0"


def verify(page):
    page.set_default_timeout(10000)
    page.route("**/*", route_local)
    page.add_init_script("""window.videoBlobs = 0;
    const makeURL = URL.createObjectURL.bind(URL);
    URL.createObjectURL = file => {
      if (file.type === "video/mp4") window.videoBlobs++;
      return makeURL(file);
    };
    window.$wujie = {props:{appSDK:{app:{request:async ({method,path,body})=>{
      const res = await fetch(path,{method,body:body && JSON.stringify(body),
        headers:{"Content-Type":"application/json"}});
      const data = await res.json();
      if (window.videoOffsets && path === "/v1/media" &&
          (data.mime === "video/mp4" || body.offset > 0)) {
        window.videoOffsets.push([body.offset, res.status]);
        if (body.offset === 0) await new Promise(resolve => window.resumeChunk = resolve);
      }
      if (location.hash === "#late" && data.mime === "video/mp4" &&
          data.offset + 2 * 1024 * 1024 >= data.size) {
        window.lastOffset = data.offset;
        await new Promise(resolve => window.resumePart = resolve);
      }
      return {status:res.status,data};
    }}}}};""")
    if cfg["midstream"]:
        page.add_init_script("""window.videoOffsets = []; window.resumeChunk = null;""")
    page.goto(origin + "/internal/dashboard/index.html" + ("#late" if cfg["late"] else ""))
    if cfg["midstream"]:
        page.wait_for_function("window.resumeChunk && document.querySelector('#worksGrid img[src^=blob]')")
        print("video", flush=True)
        assert sys.stdin.readline().strip() == "done"
        page.evaluate("window.resumeChunk()")
        page.wait_for_function("window.videoOffsets.length >= 2")
        assert page.evaluate("window.videoOffsets") == [[0, 200], [2 * 1024 * 1024, 404]]
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.wait_for_function("document.querySelectorAll('#worksGrid .gallery-card').length === 1")
        assert not page.locator("a[download],video").count()
    if cfg["regrant"]:
        return check_regrant(page)
    domains = [cfg["first"], "video" if cfg["first"] == "image" else "image"]
    if cfg["midstream"]:
        domains = ["image"]
    elif cfg["late"]:
        page.wait_for_function("window.lastOffset > 0 && document.querySelector('#worksGrid img[src^=blob]')")
        page.locator("#worksGrid .gallery-card").filter(has=page.locator("video")).click()
        page.locator("a[download]").wait_for()
        assert not page.locator("a[download][href]").count()
        page.evaluate("""window.heldMedia = [...mediaEntries.entries()].find(
            ([key])=>key.includes(document.querySelector('a[download]').download.slice(0,-2)))[1].pending;void 0""")
        print("video", flush=True)
        assert sys.stdin.readline().strip() == "done"
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.wait_for_function("document.querySelectorAll('#worksGrid .gallery-card').length === 1")
        page.evaluate("async () => {window.resumePart();await window.heldMedia.catch(()=>{})}")
        assert not page.locator("a[download],video").count()
        domains = ["image"]
    else:
        page.wait_for_function("document.querySelectorAll('#worksGrid [src^=blob]').length === 2")
    for count, domain in enumerate(domains, start=2-len(domains)):
        tag = "img" if domain == "image" else "video"
        page.locator("#worksGrid .gallery-card").filter(has=page.locator(tag)).click()
        link = page.locator("a[download][href^=blob]")
        link.wait_for()
        assert link.get_attribute("download") == cfg["ids"][domain] + "-0"
        old = link.get_attribute("href")
        assert page.evaluate("url=>fetch(url).then(r=>r.ok)", old)
        page.locator(".stage-topbar").get_by_text("任务详情", exact=True).click()
        page.locator("#videoInfo[open]").wait_for()
        print(domain, flush=True)
        assert sys.stdin.readline().strip() == "done"
        denied = page.evaluate("""async id => window.$wujie.props.appSDK.app.request({
          method:'POST',path:'/v1/media',body:{id,slot:0,offset:0}
        })""", cfg["ids"][domain])
        assert denied == {"status": 404, "data": {"code": "MEDIA_UNAVAILABLE"}}
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.wait_for_function("n=>document.querySelectorAll('#worksGrid .gallery-card').length===n",
                               arg=1-count)
        assert not page.locator("#videoInfo[open], #videoInfo *, a[download]").count()
        assert not page.locator(tag + "[src^=blob]").count()
        assert page.evaluate("""url=>![...document.querySelectorAll('[href],[src]')].some(
            el=>(el.href || el.src || '').startsWith(url))""", old)
        assert not page.evaluate("url=>fetch(url).then(r=>r.ok,()=>false)", old)
        assert page.locator("#pageWorks").is_visible()
    if cfg["late"] or cfg["midstream"]:
        assert page.evaluate("window.videoBlobs") == 0


with sync_playwright() as pw:
    browser = pw.chromium.launch(headless=True)
    try:
        verify(browser.new_page())
    finally:
        browser.close()
