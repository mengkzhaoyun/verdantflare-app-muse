import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from playwright.sync_api import Error as BrowserError
from muse_browser import (_allowed_page, open_home, Identity, INTERNAL_PROXY, SlotError, _environment, _exclusive,
                          browser_slot, proxy_config)


class Probe(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.seen.append(self.path)
        if self.path.endswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", "http://other.test/blocked")
            self.end_headers()
            return
        body = b"proxy-probe"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_CONNECT(self):
        self.send_error(502)


class SlotTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "slots"
        self.owner = Identity("org", "user", "account")
        self.enabled = True
        self.proxy = self.listener()
        self.endpoint = "http://127.0.0.1:" + str(self.proxy.server_port)

    def listener(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Probe)
        server.seen = []
        thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        return server

    def slot(self, owner=None):
        return browser_slot(self.root, owner or self.owner, endpoint=self.endpoint,
                            authorized=lambda identity: self.enabled)

    def test_policy(self):
        self.assertEqual(proxy_config(INTERNAL_PROXY)["server"], INTERNAL_PROXY)
        for bad in ("", None, "direct", "http://proxy.example", INTERNAL_PROXY + "/",
                    "http://127.0.0.1:80", "http://127.0.0.1:65536", INTERNAL_PROXY + "@example.org"):
            with self.assertRaisesRegex(SlotError, "proxy_unavailable"):
                proxy_config(bad)
        with patch.dict(os.environ, {"MUSE_IMAGE_TOKEN": "hidden", "HTTPS_PROXY": "other"}):
            env = _environment(self.root)
            self.assertNotIn("MUSE_IMAGE_TOKEN", env)
            self.assertNotIn("HTTPS_PROXY", env)
        with self.assertRaisesRegex(SlotError, "invalid_identity"):
            with self.slot(Identity("org", "user", "../other")):
                self.fail()
        self.enabled = False
        with self.assertRaisesRegex(SlotError, "account_disabled"):
            with self.slot():
                self.fail()
        self.assertFalse(self.root.exists())

    def test_redirect_boundaries(self):
        for host in ("muse.ai", "auth.muse.ai", "auth.meta.com", "www.facebook.com", "www.instagram.com"):
            self.assertTrue(_allowed_page("https://" + host + "/"))
        for url in ("http://muse.ai/", "https://muse.ai:8080/", "https://muse.ai.other.test/",
                    "https://muse.ai@other.test/", "https://other.test@muse.ai/"):
            self.assertFalse(_allowed_page(url))
        initial = "http://muse-slot.test/redirect"
        with self.slot() as ctx, patch("muse_browser.HOME", initial), patch(
                "muse_browser._allowed_page", side_effect=lambda url: url == initial):
            with self.assertRaisesRegex(SlotError, "unexpected_destination"):
                open_home(ctx)
        self.assertIn(initial, self.proxy.seen)
        self.assertNotIn("http://other.test/blocked", self.proxy.seen)

    def test_restart_and_revocation(self):
        origin = "http://muse-slot.test/"
        with self.slot() as ctx:
            page = ctx.new_page()
            page.goto(origin)
            self.assertIn(origin, self.proxy.seen)
            page.evaluate("localStorage.setItem('marker','first')")
            ctx.add_cookies([dict(name="probe", value="local", url=origin, expires=2100000000)])
            self.enabled = False
            with self.assertRaises(BrowserError):
                page.goto(origin + "revoked")
            self.assertNotIn(origin + "revoked", self.proxy.seen)
        self.enabled = True
        for scope in (Identity("org", "other", "account"), Identity("other", "user", "account"),
                      Identity("org", "user", "other"), self.owner):
            with self.slot(scope) as ctx:
                page = ctx.new_page()
                page.goto(origin)
                self.assertEqual(page.evaluate("localStorage.getItem('marker')"),
                                 "first" if scope == self.owner else None)
                self.assertEqual(bool(ctx.cookies(origin)), scope == self.owner)
                self.assertTrue((self.root / scope.key() / "output").is_dir())

    def test_proxy_offline_never_connects_directly(self):
        direct = self.listener()
        url = f"http://127.0.0.1:{direct.server_port}/probe"
        with self.slot() as ctx:
            page = ctx.new_page()
            page.goto(url)
            self.assertIn(url, self.proxy.seen)
            self.proxy.shutdown()
            self.proxy.server_close()
            with self.assertRaises(BrowserError):
                page.goto(url + "-offline", timeout=6000)
        self.assertEqual(direct.seen, [])

    def test_exclusive_process(self):
        lock = self.root.parent / "lock"
        code = ("from muse_browser import _exclusive,SlotError;from pathlib import Path;import sys\n"
                "try:\n with _exclusive(Path(sys.argv[1])): pass\n"
                "except SlotError as e: sys.exit(7 if str(e)=='account_busy' else 8)")
        def acquire():
            return subprocess.run([sys.executable, "-B", "-c", code, str(lock)],
                                  cwd=Path(__file__).parent, timeout=15).returncode
        with _exclusive(lock):
            self.assertEqual(acquire(), 7)
        self.assertEqual(acquire(), 0)
