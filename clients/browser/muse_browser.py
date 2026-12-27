"""Private Muse browser slot. Only the trusted host configures the account and proxy."""
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
import re
import stat

from playwright.sync_api import Error as BrowserError, sync_playwright


INTERNAL_PROXY = "http://openclash.openclash.svc.cluster.local:1082"
HOME = "https://muse.ai/"


class SlotError(RuntimeError):
    pass


@dataclass(frozen=True)
class Identity:
    organization: str
    user: str
    account: str

    def key(self):
        fields = (self.organization, self.user, self.account)
        if not all(isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,191}", s)
                   for s in fields):
            raise SlotError("invalid_identity")
        return sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


def proxy_config(endpoint):
    # A loopback listener is only for an isolated test or a host-managed tunnel.
    local = re.fullmatch(r"http://127[.]0[.]0[.]1:([1-9][0-9]{0,4})", endpoint or "") if isinstance(endpoint, str) else None
    if endpoint != INTERNAL_PROXY and not (local and 1024 <= int(local[1]) <= 65535):
        raise SlotError("proxy_unavailable")
    return {"server": endpoint, "bypass": "<-loopback>"}


def _directory(path):
    if path.is_symlink() or os.path.isjunction(path):
        raise SlotError("unsafe_profile")
    path.mkdir(mode=0o700, exist_ok=True)
    if not path.is_dir() or (os.name != "nt" and path.stat().st_mode & 0o077):
        raise SlotError("unsafe_profile")
    return path


@contextmanager
def _exclusive(path):
    if path.is_symlink() or (path.exists() and not stat.S_ISREG(path.stat().st_mode)):
        raise SlotError("unsafe_profile")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SlotError("account_busy") from None
        yield
    finally:
        os.close(fd)


def _environment(home):
    # Keep browser caches in the account slot and never inherit MCP credentials.
    keep = {"PATH", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL", "DISPLAY", "XAUTHORITY"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TMP", "TEMP", "TMPDIR",
                "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        env[key] = str(home)
    return env


@contextmanager
def browser_slot(root, identity, *, endpoint, authorized, headless=True):
    """Owner-only process. Revalidate the current grant before each browser request."""
    proxy = proxy_config(endpoint)
    key = identity.key()
    if authorized(identity) is not True:
        raise SlotError("account_disabled")
    root = Path(root)
    if not root.is_absolute():
        raise SlotError("unsafe_profile")
    directory = _directory(_directory(root) / key)
    with _exclusive(directory / "browser.lock"):
        profile = _directory(directory / "profile")
        output = _directory(directory / "output")
        with sync_playwright() as pw:
            if authorized(identity) is not True:
                raise SlotError("account_disabled")
            try:
                browser = pw.chromium.launch_persistent_context(
                    profile, proxy=proxy, downloads_path=output, env=_environment(directory),
                    headless=headless, accept_downloads=True, service_workers="block",
                    args=["--disable-quic", "--disable-background-networking"],
                )
            except BrowserError:
                raise SlotError("browser_unavailable") from None
            try:
                def guard(route):
                    if authorized(identity) is not True:
                        route.abort("blockedbyclient")
                    else:
                        route.continue_()
                browser.route("**/*", guard)
                yield browser
            finally:
                browser.close()


_LOGIN_HOSTS = frozenset({"muse.ai", "auth.muse.ai", "auth.meta.com", "www.facebook.com",
                          "www.instagram.com"})


def _allowed_page(url):
    try:
        parts = urlsplit(url)
        return parts.scheme == "https" and parts.netloc in _LOGIN_HOSTS
    except ValueError:
        return False


def open_home(browser):
    """Only navigate to the public homepage. No login, prompt or generation."""
    page = browser.new_page()
    blocked = []
    try:
        # Chromium pauses every document redirect, unlike a one-shot route handler.
        session = browser.new_cdp_session(page)

        def check(event):
            params = {"requestId": event["requestId"]}
            if _allowed_page(event["request"]["url"]):
                session.send("Fetch.continueRequest", params)
            else:
                blocked.append(True)
                session.send("Fetch.failRequest", dict(params, errorReason="BlockedByClient"))

        session.on("Fetch.requestPaused", check)
        session.send("Fetch.enable", {"patterns": [{"resourceType": "Document"}]})
        reply = page.goto(HOME, wait_until="commit", timeout=45000)
        if reply is None or not page.url.startswith(HOME):
            raise SlotError("unexpected_destination")
        return reply.status
    except BrowserError:
        raise SlotError("unexpected_destination" if blocked else "website_unavailable") from None
    finally:
        page.close()
