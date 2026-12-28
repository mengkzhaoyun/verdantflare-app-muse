"""Exercise the real dashboard against the loopback controller fixture only."""
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

origin = sys.argv[1]
assert urlsplit(origin).hostname == "127.0.0.1"


def persisted(expected):
    ledger = Path(sys.argv[2])
    db = sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)
    try:
        assert db.execute("SELECT (SELECT count(*) FROM accounts), "
                          "(SELECT count(*) FROM grants), (SELECT count(*) FROM calls)").fetchone() == (expected, 0, 0)
        assert len(list(ledger.parent.glob("*/binding.json"))) == expected
    finally:
        db.close()


def open_panel(context):
    page = context.new_page()
    page.set_default_timeout(5000)
    page.goto(origin + "/internal/dashboard/index.html")
    page.locator("#navManage").click()
    return page.locator(".desktop-account")


def click(panel, label):
    panel.get_by_role("button", name=label, exact=True).click()


def verify(context):
    context.route("**/*", lambda route: route.continue_()
                  if route.request.url.startswith(origin + "/") else route.abort())
    context.add_init_script("""window.open = () => null;
    window.$wujie = {props:{appSDK:{app:{request:async ({method,path,body})=>{
      const res = await fetch(path,{method,body:body && JSON.stringify(body),
        headers:{"Content-Type":"application/json"}});
      const data = await res.json();
      if ("account_proof" in data || "verification_id" in data) throw Error("private field");
      return {status:res.status,data};
    }}}}};""")
    owner = "Owner+Test@example.invalid"
    panel = open_panel(context)
    click(panel, "登录 Muse")
    click(panel, "检查登录")
    expect(panel).to_contain_text(owner)
    # The fixture expires the first session just before confirmation.
    click(panel, "确认绑定")
    expect(panel).to_contain_text("桌面会话已变化")
    click(panel, "刷新")
    expect(panel).to_contain_text("尚未确认绑定")
    persisted(0)
    click(panel, "登录 Muse")
    click(panel, "检查登录")
    expect(panel).to_contain_text(owner)
    other = open_panel(context)
    expect(other).to_contain_text("待确认")
    persisted(0)
    click(panel, "确认绑定")
    expect(panel).to_contain_text("已绑定 · 登录已核验")
    persisted(1)
    click(other, "确认绑定")
    expect(other).to_contain_text("桌面会话已变化")
    click(other, "刷新")
    expect(other).to_contain_text("已绑定 · 登录已核验")
    click(other, "结束接管")
    expect(other).to_contain_text("已绑定 · 登录资料已保留")
    again = open_panel(context)
    expect(again).to_contain_text(owner)
    expect(again).to_contain_text("已绑定 · 登录资料已保留")
    click(again, "打开桌面")
    click(again, "检查登录")
    expect(again).to_contain_text("已绑定 · 登录已核验")
    click(again, "结束接管")
    expect(again).to_contain_text("已绑定 · 登录资料已保留")
    persisted(1)


with sync_playwright() as pw:
    browser = pw.chromium.launch(headless=True)
    try:
        verify(browser.new_context())
    finally:
        browser.close()
