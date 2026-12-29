"""Private managed-browser handoff. No public command or login export."""
from contextlib import contextmanager
import threading
from hashlib import sha256

from muse_composer import Composer, ComposerStopped
from muse_desktop import Controller, HOME, SCOPE, Viewer


@contextmanager
def idle_profile(owner, scope):
    """Reserve the controller's profile, without sharing Playwright across threads."""
    cancel = threading.Event()
    with owner.gate:
        if not isinstance(scope, str) or not SCOPE.fullmatch(scope) or scope != owner.scope:
            raise ComposerStopped("scope_changed")
        if owner.session or owner.worker_cancel is not None:
            raise ComposerStopped("desktop_busy")
        folder = owner.root / scope
        profile = folder / "profile"
        binding = folder / "binding.json"
        if (folder.is_symlink() or profile.is_symlink() or not profile.is_dir()
                or binding.is_symlink() or not binding.is_file()):
            raise ComposerStopped("binding_required")
        owner.worker_cancel = cancel
    try:
        yield folder, cancel
    finally:
        with owner.gate:
            owner.worker_cancel = None


@contextmanager
def managed_session(owner, scope, *, media, check_account, claim, observe, pin):
    """Keep Inspect and the one Submit on the same private browser lease.

    check_account validates the proof against the queued or claimed call.
    The caller must exit the context even when the ledger refuses its claim.
    """
    with idle_profile(owner, scope) as (folder, cancel):
        if not owner.probe() or cancel.is_set():
            raise ComposerStopped("proxy_or_session_unavailable")
        viewer = Viewer()
        try:
            binding = folder / "binding.json"
            stamp = sha256(binding.read_bytes()).digest()
            viewer.launch(folder / "profile", interactive=False)
            page = viewer.home
            # A separate controller reads the existing binding. It never calls
            # confirm, overwrites desktop status or transfers an email to Go.
            verifier = Controller(owner.root, viewer, owner.probe)
            proof = verifier.observe("check", folder)
            if not proof or cancel.is_set() or check_account(proof) is not True:
                raise ComposerStopped("binding_mismatch")
            if viewer.linked:
                center, _ = viewer.linked
                if not center.is_closed():
                    center.close()
            if viewer.browser.pages != [page]:
                raise ComposerStopped("unexpected_tab")
            # Only navigate the worker's own page, never a user's active tab.
            # Install listeners before loading the composer so an already-open
            # WebSocket can be observed at click time.
            subscribe = observe(page)
            response = page.goto(HOME, wait_until="domcontentloaded", timeout=10000)
            if response is None or not response.ok or page.url != HOME:
                raise ComposerStopped("composer_unavailable")
            page.locator("textarea:visible").first.wait_for(timeout=7000)

            def current():
                return (not cancel.is_set() and viewer.browser.pages == [page]
                        and not binding.is_symlink() and binding.is_file()
                        and sha256(binding.read_bytes()).digest() == stamp
                        and owner.probe() and check_account(proof) is True
                        and not cancel.is_set())

            sender = Composer(page, media=media, check=current, claim=claim,
                              observe=subscribe, pin=pin)
            sender.inspect()
            yield sender
        finally:
            viewer.stop()
