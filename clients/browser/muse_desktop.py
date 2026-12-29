"""One installation, one operator. No provider submission or credential API."""
from contextlib import ExitStack, contextmanager, suppress
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import re
import secrets
import select
import threading
import signal
import socket
import socketserver
import subprocess
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlsplit
from uuid import uuid4

PROXY = "http://openclash.openclash.svc.cluster.local:1082"
HOME = "https://muse.ai/"
CONTROL = Path("/run/muse/control.sock")
EMAIL = re.compile(r"[a-zA-Z0-9_.+%-]+@[a-zA-Z0-9.-]+[.][a-zA-Z]{2,}")
SCOPE = re.compile("[0-9a-f]{64}")


def reachable():
    proxy = urlsplit(PROXY)
    try:
        with socket.create_connection((proxy.hostname, proxy.port), timeout=2):
            return True
    except OSError:
        return False


class WindowFit:
    """Follow Xvnc's actual framebuffer, including reconnects and rotation."""

    def __init__(self):
        from Xlib import X
        from Xlib.display import Display
        self.display = Display()
        self.root = self.display.screen().root
        self.done = threading.Event()
        try:
            self.root.change_attributes(event_mask=X.StructureNotifyMask)
            self.display.sync()
            # Only the kiosk exists at startup. Never resize transient dialogs.
            deadline = time.monotonic() + 2
            while True:
                self.window = next((w for w in self.root.query_tree().children
                                    if w.get_attributes().map_state == X.IsViewable
                                    and (w.get_wm_class() or ("", ""))[-1] == "MuseLogin"), None)
                if self.window is not None:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("Muse login window did not appear")
                time.sleep(.05)
            self.fit()
            self.thread = threading.Thread(target=self.watch, daemon=True)
            self.thread.start()
        except BaseException:
            self.display.close()
            raise

    def fit(self):
        screen = self.root.get_geometry()
        self.window.configure(x=0, y=0, width=screen.width, height=screen.height)
        self.display.sync()

    def watch(self):
        from Xlib import X
        from Xlib.error import ConnectionClosedError
        try:
            while not self.done.is_set():
                if not self.display.pending_events() and not select.select([self.display], [], [], .25)[0]:
                    continue
                changed = False
                while self.display.pending_events():
                    changed |= self.display.next_event().type == X.ConfigureNotify
                if changed:
                    self.fit()
        except (ConnectionClosedError, OSError):
            return

    def close(self):
        self.done.set()
        self.thread.join(timeout=1)
        with suppress(Exception):
            self.display.close()


class Viewer:
    def __init__(self):
        self.x = self.browser = self.driver = self.fit = None

    def running(self):
        return self.x is not None and self.x.poll() is None and bool(self.browser and self.browser.pages)

    def start(self, profile):
        self.x = subprocess.Popen([
            "/usr/bin/Xvnc", ":1", "-geometry", "1600x900", "-depth", "24",
            "-nolisten", "tcp", "-interface", "0.0.0.0", "-websocketPort", "48083",
            "-publicIP", "127.0.0.1", "-httpd", "/usr/share/kasmvnc/www",
            "-DisableBasicAuth", "1", "-sslOnly", "0", "-SecurityTypes", "None",
            "-rfbport", "-1", "-FrameRate", "24", "-SendCutText", "0", "-AcceptCutText", "0",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            if self.x.poll() is not None:
                raise RuntimeError("display")
            if Path("/tmp/.X11-unix/X1").exists():
                break
            time.sleep(.05)
        self.launch(profile, interactive=True)

    def launch(self, profile, *, interactive):
        from playwright.sync_api import sync_playwright
        self.driver = sync_playwright().start()
        self.browser = self.driver.chromium.launch_persistent_context(
            str(profile), executable_path="/usr/bin/chromium", headless=not interactive,
            no_viewport=True, timeout=6000, accept_downloads=False,
            proxy={"server": PROXY, "bypass": "<-loopback>"},
            args=["--kiosk", "--class=MuseLogin", "--window-position=0,0",
                  "--window-size=1600,900", "--no-first-run", "--disable-quic",
                  "--disable-background-networking", "--disable-sync",
                  "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"])
        if interactive:
            self.fit = WindowFit()
        page = self.browser.pages[0]
        self.track_account_link(page)
        # Manual login can display the loading page immediately. The worker
        # inspects the account as soon as launch returns and needs a parsed DOM.
        response = page.goto(HOME, wait_until="commit" if interactive else "domcontentloaded",
                             timeout=7000)
        if response is None or response.status >= 500:
            raise RuntimeError("navigation")

    def track_account_link(self, page):
        # Meta opens a separate tab with no opener or referrer. Record only the
        # trusted click time, in this Muse document, never the account label.
        self.home = page
        self.linked = None
        page.add_init_script(r"""
          if (window === top && location.origin === 'https://muse.ai') {
            let clicked = 0;
            Object.defineProperty(window, '__museAccountClick', {get: () => clicked});
            addEventListener('click', event => {
              if (!event.isTrusted) return;
              const button = event.target.closest?.('[role=dialog] [role=button], [role=dialog] button');
              if (button && /^Meta\s*(账户|帳戶|账号|account)$/i.test(
                button.innerText.split('\n')[0].trim())) clicked = Date.now();
            }, true);
          }
        """)

    def open_center(self, page):
        # Only a check can navigate. Never traverse login, consent or
        # account selection screens, and never change tabs during confirmation.
        from playwright.sync_api import Error
        settings = re.compile(r"^(设置|設定|Settings)$", re.I)
        dialog = page.locator('[role=dialog]:visible')
        menu = page.locator('[role=menu]:visible')
        try:
            if not dialog.count():
                if not menu.count():
                    page.get_by_role("button", name=settings).click(timeout=1800)
                item = menu.locator('[role=menuitem]:visible').filter(
                    has_text=re.compile(r"^(设置|設定|Settings)(?:$|\s|Ctrl|⌘)", re.I))
                item.click(timeout=1500)
            button = dialog.locator('[role=button]:visible, button:visible').filter(
                has_text=re.compile(r"^Meta\s*(账户|帳戶|账号|account)", re.I))
            button.wait_for(timeout=1800)
            if (not page.url.startswith(HOME) or self.browser.pages != [page] or
                    not re.fullmatch(r"Meta\s*(账户|帳戶|账号|account)",
                                     button.inner_text(timeout=500).splitlines()[0].strip(), re.I)):
                return None
            self.reason = "center"
            with self.browser.expect_page(timeout=3500) as popup:
                button.click(timeout=1500)
            center = popup.value
            center.wait_for_url("https://accountscenter.meta.com/**", wait_until="commit", timeout=2500)
            self.linked = (center, center.evaluate("performance.timeOrigin"))
            return center
        except Error:
            return None

    def center_address(self, page, center):
        self.reason = "center"
        if not center.url.startswith("https://accountscenter.meta.com/"):
            return None
        click = page.evaluate("window.__museAccountClick || 0")
        self.reason = "source"
        linked = self.linked == (center, center.evaluate("performance.timeOrigin"))
        if not click and not linked:
            return None
        if linked:
            click = 0
        self.reason = "overview"
        from playwright.sync_api import TimeoutError
        try:
            center.locator('[role=listitem] a[href*="account_overview"]:visible').first.wait_for(timeout=3200)
        except TimeoutError:
            return None
        lines = center.evaluate(r"""click => {
          if (location.origin !== 'https://accountscenter.meta.com' || location.pathname !== '/' ||
              (click && (performance.timeOrigin < click - 100 || performance.timeOrigin > click + 15000))) return [];
          const links = [...document.querySelectorAll('[role=listitem] a[href]')]
            .filter(a => a.origin === location.origin && a.pathname === '/account_overview/' &&
              a.checkVisibility({opacityProperty:true, visibilityProperty:true}) && a.getClientRects().length);
          return links.length === 1 ? links[0].innerText.split('\n') : [];
        }""", click)
        self.reason = "email"
        addresses = [line.strip() for line in lines if EMAIL.fullmatch(line.strip())]
        if (len(addresses) == 1 and self.browser.pages == [page, center]
                and (not linked or self.linked == (center, center.evaluate("performance.timeOrigin")))
                and page.url.startswith(HOME) and center.url.startswith("https://accountscenter.meta.com/")
                and (linked or page.evaluate("window.__museAccountClick || 0") == click)):
            return addresses[0]
        return None

    def address(self, navigate=False):
        from playwright.sync_api import Error
        self.reason = "settings"
        try:
            # The Unix socket loop can be idle throughout interactive navigation.
            # Flush pending page and navigation events before taking a snapshot.
            self.home.evaluate("1")
            return self.read_address(navigate)
        except Error:
            self.reason = "loading"
            return None

    def read_address(self, navigate):
        # Read only an email exposed by the visible account/settings UI.
        # Never inspect login inputs, cookies, local storage or private app state.
        pages = self.browser.pages
        if len(pages) not in (1, 2):
            self.reason = "tabs"
            return None
        if pages[0] != self.home or not pages[0].url.startswith(HOME):
            return None
        page = pages[0]
        if len(pages) == 2:
            return self.center_address(page, pages[1])
        addresses = set()
        panels = page.locator('[role=dialog]:visible, [role=menu]:visible, [aria-label="Account"]:visible, [aria-label="账号"]:visible')
        for panel in panels.all()[:6]:
            text = panel.inner_text(timeout=500)
            if not re.search(r"账号|帐户|账户|设置|退出登录|Account|Settings|Log out|Sign out", text, re.I):
                continue
            for line in text.splitlines():
                if EMAIL.fullmatch(line.strip()):
                    addresses.add(line.strip())
        if self.browser.pages != [page] or not page.url.startswith(HOME):
            return None
        if not addresses and navigate:
            center = self.open_center(page)
            if center:
                return self.center_address(page, center)
        return addresses.pop() if len(addresses) == 1 else None

    def stop(self):
        if self.fit:
            self.fit.close()
            self.fit = None
        for obj, action in ((self.browser, "close"), (self.driver, "stop")):
            if obj:
                with suppress(Exception):
                    getattr(obj, action)()
        if self.x and self.x.poll() is None:
            self.x.terminate()
            try:
                self.x.wait(3)
            except subprocess.TimeoutExpired:
                self.x.kill()
                self.x.wait()
        self.x = self.driver = self.browser = None


class BindingWriteError(OSError):
    """The controller cannot acknowledge a durable owner yet."""


def _publish_binding(folder, binding, salt, fingerprint):
    # Never replace an existing owner, even on a concurrent confirmation.
    try:
        temp = NamedTemporaryFile("w", dir=folder, prefix="binding-", delete=False)
        try:
            with temp as out:
                json.dump(dict(salt=salt, fingerprint=fingerprint), out)
                out.flush()
                os.fsync(out.fileno())
            os.link(temp.name, binding)
        finally:
            Path(temp.name).unlink(missing_ok=True)
    except OSError:
        raise BindingWriteError("binding_write_failed") from None


def _sync_binding_directory(folder):
    try:
        if os.name == "posix":
            directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except OSError:
        raise BindingWriteError("binding_write_failed") from None


class Controller:
    def __init__(self, root, viewer, probe=reachable):
        self.root, self.viewer, self.probe = root, viewer, probe
        self.session = self.email = self.candidate = self.proof = ""
        self.revision = str(uuid4())
        self.state, self.checked, self.last, self.online = "idle", 0, 0, False
        self.scope = None
        self.sender_operations = ()
        self.verification_id = ""
        self.binding_unsynced = False
        self.salt = secrets.token_hex(32)
        self.gate = threading.Lock()
        self.worker_cancel = None

    def close(self, state="idle"):
        if state != "idle":
            self.email, self.checked = "", 0
        self.viewer.stop()
        self.session = self.candidate = self.proof = ""
        self.state = state
        self.revision = str(uuid4())

    def expire(self):
        if self.session and (time.monotonic() - self.last > 900 or not self.viewer.running()):
            self.close()

    def observe(self, action, folder):
        self.checked = 0
        address = self.viewer.address(navigate=action == "check")
        if not address:
            self.state, self.email, self.candidate = "verify", "", ""
            return
        binding = folder / "binding.json"
        if binding.is_symlink():
            raise ValueError("invalid binding")
        if binding.exists():
            saved = json.loads(binding.read_text())
            if (not isinstance(saved, dict) or set(saved) != {"salt", "fingerprint"}
                    or not all(isinstance(v, str) and SCOPE.fullmatch(v) for v in saved.values())):
                raise ValueError("invalid binding")
            salt = saved["salt"]
        else:
            saved = None
            salt = self.salt
        fp = hmac.new(bytes.fromhex(salt), address.lower().encode(), hashlib.sha256).hexdigest()
        self.email = address
        if saved:
            if not hmac.compare_digest(fp, saved["fingerprint"]):
                self.state, self.candidate, self.email = "mismatch", "", ""
                return
        elif action == "confirm" and hmac.compare_digest(self.candidate, fp):
            self.binding_unsynced = True
            _publish_binding(folder, binding, salt, fp)
        else:
            self.candidate, self.state = fp, "confirm"
            return
        if self.binding_unsynced:
            _sync_binding_directory(folder)
            self.binding_unsynced = False
        self.state, self.checked, self.candidate = "verified", int(time.time()), ""
        # This nonce links the idle display to the last successful ledger
        # acknowledgement. It is not account proof and cannot register an owner.
        self.verification_id = str(uuid4())
        # Only the private controller returns this session proof. Do not use
        # the email, the salt, or the binding fingerprint as an order key.
        return hmac.new(bytes.fromhex(salt), b"muse-orders-v1:" + fp.encode(), hashlib.sha256).hexdigest()

    def handle(self, action, data):
        with self.gate:
            return self._handle(action, data)

    def _handle(self, action, data):
        scope = data.get("scope")
        if not isinstance(scope, str) or not SCOPE.fullmatch(scope) or self.scope not in (None, scope):
            return 403, {}
        self.scope = scope
        folder = self.root / scope
        self.expire()
        if action == "installation":
            # Private read-only check. Never navigate or renew takeover, and
            # never hand off a cached proof after the visible owner changed.
            if (not self.session or self.state != "verified" or not self.checked
                    or not self.online or not self.proof or folder.is_symlink()):
                return 403, {}
            try:
                if not self.probe():
                    return 403, {}
                verifier = Controller(self.root, self.viewer, self.probe)
                proof = verifier.observe("installation", folder)
                if (not proof or not hmac.compare_digest(proof, self.proof)
                        or not self.viewer.running() or time.monotonic() - self.last > 900):
                    return 403, {}
            except Exception:
                return 403, {}
            return 200, dict(open=True, state="verified", proxy=True, checked_at=self.checked,
                             session_id=self.session, revision=self.revision,
                             verification_id=self.verification_id, account_proof=proof)
        if action != "status":
            if data.get("revision") != self.revision or data.get("session_id") != self.session:
                return 409, {}
            if action == "open":
                if self.worker_cancel is not None:
                    self.worker_cancel.set()
                    return 409, {}
                if self.session:
                    return 409, {}
                self.online = self.probe()
                if not self.online:
                    self.state = "offline"
                else:
                    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                    self.salt = secrets.token_hex(32)
                    self.viewer.start(folder / "profile")
                    self.session, self.revision = str(uuid4()), str(uuid4())
                    self.state, self.email, self.checked = "login", "", 0
                    self.last = time.monotonic()
            elif not self.session:
                return 409, {}
            elif action == "close":
                self.close("idle")
            elif action in ("check", "confirm"):
                if action == "confirm" and self.state != "confirm":
                    return 409, {}
                self.online = self.probe()
                if not self.online:
                    self.close("offline")
                else:
                    try:
                        self.proof = self.observe(action, folder)
                    except BindingWriteError:
                        # The final link might already exist. A fresh check
                        # must read it before any proof can reach the gateway.
                        self.state, self.checked = "verify", 0
                        self.proof = self.candidate = self.verification_id = self.email = ""
                        self.last, self.revision = time.monotonic(), str(uuid4())
                        logging.getLogger(__name__).warning("desktop %s binding_write_failed", action)
                        return 503, {}
                    # Checking the account may take the remaining idle window.
                    # Count the completed user action, never a status poll, so
                    # the next expire() cannot discard a freshly shown candidate.
                    self.last = time.monotonic()
                    self.revision = str(uuid4())
            else:
                return 400, {}
        reply = dict(open=bool(self.session), session_id=self.session, state=self.state,
                     revision=self.revision, proxy=self.online, email=self.email, checked_at=self.checked)
        if self.state == "verify" and isinstance(self.viewer.reason, str):
            reply["reason"] = self.viewer.reason
        if self.checked and self.state in ("verified", "idle"):
            reply["verification_id"] = self.verification_id
        if (action == "status" and self.state == "idle" and self.checked and self.verification_id
                and self.online and not self.session and self.sender_operations
                and (self.worker_cancel is None or not self.worker_cancel.is_set())):
            reply["sender_operations"] = self.sender_operations
        if self.state == "verified" and self.proof:
            reply["account_proof"] = self.proof
        return 200, reply


class Request(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        owner = self.server.owner
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size <= 512:
                raise ValueError()
            code, value = owner.handle(self.path[1:], json.loads(self.rfile.read(size)))
        except Exception:
            owner.close("unavailable")
            code, value = 503, {}
        body = json.dumps(value).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class PrivateRequest(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            self.connection.settimeout(120)
            self.server.operation(self.server.owner, self.rfile, self.wfile)
        except Exception:
            # No request contents, paths or account data in server logs.
            return


@contextmanager
def private_workers(owner, collect, *, submit=None):
    """Never select an operation from request data. A disabled sender has no listener."""
    with ExitStack() as stack:
        for name, operation in (("original.sock", collect), ("submit.sock", submit)):
            path = CONTROL.with_name(name)
            if path.is_socket():
                path.unlink()
            if operation is None:
                continue
            server = stack.enter_context(socketserver.UnixStreamServer(str(path), PrivateRequest))
            stack.callback(path.unlink, missing_ok=True)
            path.chmod(0o600)
            server.owner, server.operation = owner, operation
            worker = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
            worker.start()
            stack.callback(worker.join)
            stack.callback(server.shutdown)
        if owner is not None:
            owner.sender_operations = getattr(submit, "operations", ())
            stack.callback(setattr, owner, "sender_operations", ())
        yield


def prepare_desktop_environment():
    # The controller already captured its private readers. Do not let Xvnc,
    # Playwright or Chromium inherit installation identity or service secrets.
    for key in tuple(os.environ):
        if key.startswith("MUSE_"):
            del os.environ[key]
    os.environ.update(HOME="/tmp", DISPLAY=":1")


if __name__ == "__main__":
    import sys
    # The image starts this file with -I. Import only the image-owned modules.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.modules["muse_desktop"] = sys.modules[__name__]
    from muse_dispatch import serve_original
    from muse_input import installed_submission
    # No live response adapter yet. Configuration alone must never enable clicks.
    submit = installed_submission()
    os.umask(0o077)
    prepare_desktop_environment()
    CONTROL.unlink(missing_ok=True)
    signal.signal(signal.SIGTERM, lambda *_: exit(0))
    with socketserver.UnixStreamServer(str(CONTROL), Request) as server:
        server.timeout = 2
        server.owner = Controller(Path("/profiles"), Viewer())
        with private_workers(server.owner, serve_original, submit=submit):
            try:
                while True:
                    server.handle_request()
                    server.owner.expire()
            finally:
                with server.owner.gate:
                    if server.owner.worker_cancel is not None:
                        server.owner.worker_cancel.set()
                server.owner.close()
