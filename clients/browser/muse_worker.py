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
def _owner_page(owner, scope, check_account):
    """Use only the already bound, idle private profile for either operation."""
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

            def current():
                return (not cancel.is_set() and viewer.browser.pages == [page]
                        and not binding.is_symlink() and binding.is_file()
                        and sha256(binding.read_bytes()).digest() == stamp
                        and owner.probe() and check_account(proof) is True
                        and not cancel.is_set())

            yield page, proof, current
        finally:
            viewer.stop()


@contextmanager
def managed_session(owner, scope, *, media, check_account, claim, observe, pin):
    """Keep Inspect and the one Submit on the same private browser lease.

    check_account validates the proof against the queued or claimed call.
    The caller must exit the context even when the ledger refuses its claim.
    """
    with _owner_page(owner, scope, check_account) as (page, _, current):
        # Only navigate the worker's own page, never a user's active tab.
        # Install listeners before loading the composer so an already-open
        # WebSocket can be observed at click time.
        subscribe = observe(page)
        response = page.goto(HOME, wait_until="domcontentloaded", timeout=10000)
        if response is None or not response.ok or page.url != HOME:
            raise ComposerStopped("composer_unavailable")
        page.locator("textarea:visible").first.wait_for(timeout=7000)

        sender = Composer(page, media=media, check=current, claim=claim,
                          observe=subscribe, pin=pin)
        sender.inspect()
        yield sender


# Only in the dedicated background page. Click in the same DOM turn as
# identity verification, never a generic button or a control inside a form.
_IMAGE_ROW = r"""([id,scroll])=>{
  if (location.origin!=='https://muse.ai' || !id ||
      document.querySelector('[role=dialog],dialog[open],[role=alertdialog]')) return false;
  const rows=[...document.querySelectorAll('[data-message-id]')].filter(el=>el.dataset.messageId===id);
  if (rows.length!==1) return false;
  if (scroll) {
    rows[0].scrollIntoView({block:'center',behavior:'instant'});
    return true;
  }
  return [...rows[0].querySelectorAll('button[type=button]')].some(el=>
    el.offsetWidth && el.offsetHeight && el.closest('[data-hatch-thread-media]') &&
    /^(打开生成的图片|Open generated image)/i.test(el.getAttribute('aria-label')||''));
}"""


_OPEN_ORIGINAL = r"""([kind,record])=>{
  if (location.origin!=='https://muse.ai') return false;
  const dialogs = document.querySelectorAll('[role=dialog],dialog[open],[role=alertdialog]');
  if (dialogs.length!==(kind==='video'?1:0)) return false;
  const root = dialogs[0] || document;
  const matches = [...root.querySelectorAll('button[type=button]')].filter(el=>{
    if (!el.offsetWidth || !el.offsetHeight || el.disabled || el.closest('form') ||
        el.getAttribute('aria-disabled')==='true') return false;
    const keys=Object.keys(el).filter(k=>k.startsWith('__reactFiber'));
    if (keys.length!==1) return false;
    const chain=[];
    for(let n=el[keys[0]],i=0;n&&i<64;n=n.return,i++)
      if(n.memoizedProps) chain.push(n.memoizedProps);
    if (kind==='detail') return chain.some(({action:a})=>a?.type==='goal' &&
      a.status==='success' && a.message_id===record.goal && a.details?.goal?.id===record.goal &&
      a.details?.goal_actions?.[0]?.subject_id===(record.delegate ?? record.call));
    const label=el.getAttribute('aria-label')||'';
    if (kind==='image') return /^(打开生成的图片|Open generated image)/i.test(label) &&
      el.closest('[data-message-id]')?.dataset.messageId===record.message &&
      el.closest('[data-hatch-thread-media]') && chain.some(p=>{
        const f=p.mediaItem?.publication;
        return f?.publicationId===record.publication && f.sizeBytes===record.size &&
          f.mimeType==='image/webp' && f.path?.endsWith('/'+record.path.slice('workspace/'.length));
      });
    return kind==='video' && /^(播放|Play\b)/i.test(label) &&
      label.endsWith(record.path.split('/').pop()) &&
      chain.some(p=>typeof p.src==='string' && p.src.endsWith('/'+record.path));
  });
  if (matches.length!==1) return false;
  if (kind==='video') root.addEventListener('play',e=>{
    if (e.target.tagName==='VIDEO') { e.target.muted=true; e.target.pause(); }
  },true);
  matches[0].click();
  return true;
}"""


def collect_original(owner, scope, *, media, trace, text, check_account, in_thread,
                     source, sink, expected_digest=None, reconcile=None):
    """Read one previously accepted output. The private host checks the pinned
    trace and account against the ledger, never a URL or job supplied by Studio.
    """
    try:
        _collect_original(owner, scope, media, trace, text, check_account, in_thread,
                          source, sink, expected_digest, reconcile)
    except ComposerStopped:
        raise
    except Exception:
        # Browser and transport exceptions may contain private navigation data.
        raise ComposerStopped("original_unavailable") from None


def _collect_original(owner, scope, media, trace, text, check_account, in_thread,
                      source, sink, expected_digest, reconcile):
    from time import monotonic
    from muse_composer import Trace
    from muse_original import image_identifier, video_identifier, verified_viewer, transfer_original, viewer_target
    from muse_response import _TOOL_DETAIL, mounted_activity

    if (not isinstance(trace, Trace) or not trace.matches(media) or not callable(in_thread)
            or not callable(check_account) or not (callable(text) or isinstance(text, str) and text.strip())):
        raise ComposerStopped("invalid_original")
    with _owner_page(owner, scope, check_account) as (page, proof, active):
        stopped = False

        def current(thread):
            nonlocal stopped
            if stopped:
                return False
            stopped = True
            if (thread == trace.thread and active() and not page.is_closed()
                    and page.url == HOME and in_thread(page, thread) is True
                    and page.url == HOME and active()):
                stopped = False
            return not stopped

        def guard():
            return current(trace.thread)

        def wait_for(read):
            deadline = monotonic()+10
            while guard() and monotonic()<deadline:
                value = read()
                if value:
                    return value
                page.wait_for_timeout(200)
            raise ComposerStopped("original_unavailable")

        def open_one(kind, record):
            if not guard() or page.evaluate(_OPEN_ORIGINAL, [kind, record]) is not True:
                raise ComposerStopped("original_unavailable")

        if not active():
            raise ComposerStopped("original_access_changed")
        response = page.goto(HOME, wait_until="domcontentloaded", timeout=10000)
        if response is None or not response.ok or page.url != HOME:
            raise ComposerStopped("original_unavailable")
        page.locator("[data-message-id]").first.wait_for(state="attached", timeout=7000)
        if callable(text):
            text = text(page, proof, active)
            if not isinstance(text, str) or not text.strip():
                raise ComposerStopped("original_receipt_mismatch")
        link = wait_for(lambda: mounted_activity(page, media, trace, text, current=current))
        if link["status"] != "success":
            raise ComposerStopped("original_pending")
        if media == "video":
            open_one("detail", link)
            page.locator('[role=dialog] button').first.wait_for(timeout=7000)

            def locate_video():
                try:
                    return video_identifier(page, trace, text, current=current)
                except ComposerStopped:
                    return None

            identify = wait_for(locate_video)
        else:
            # Muse defers the original button until its message is in view.
            # Scrolling can remount the row. Re-resolve before the single click.
            pinned = image_identifier(page, trace, text, current=current).detail
            if not guard() or page.evaluate(_IMAGE_ROW, [pinned["message"], True]) is not True:
                raise ComposerStopped("original_unavailable")
            wait_for(lambda: page.evaluate(_IMAGE_ROW, [pinned["message"], False]))
            identify = image_identifier(page, trace, text, current=current)
            if identify.detail != pinned:
                raise ComposerStopped("original_receipt_mismatch")
            if reconcile is not None:
                # Only corroborate a previously staged trace. The tool report
                # cannot establish the job or select a different publication.
                open_one("detail", link)
                query = dict(media="image", goal=link["goal"], execution=trace.execution,
                             job=trace.job, path=pinned["path"])
                wait_for(lambda: page.evaluate(_TOOL_DETAIL, query) is True)
                if (image_identifier(page, trace, text, current=current).detail != pinned
                        or mounted_activity(page, media, trace, text, current=current) != link
                        or page.evaluate(_TOOL_DETAIL, query) is not True):
                    raise ComposerStopped("original_receipt_mismatch")
        if reconcile is not None:
            if not guard() or reconcile(proof) is not True:
                raise ComposerStopped("original_receipt_mismatch")
            return
        open_one(media, identify.detail)
        def loaded():
            target = viewer_target(page, media)
            if target.count() == 1 and target.evaluate(
                    "n=>n.tagName==='IMG'?n.complete && n.naturalWidth>0:n.readyState>=2", timeout=1500):
                return True
            return False

        wait_for(loaded)
        with verified_viewer(page, media, trace, current=guard, identify=identify,
                             expected_digest=expected_digest) as (result, recheck):
            transfer_original(result, observe=lambda: (proof, recheck()), source=source, sink=sink)
