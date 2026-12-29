"""Read a single correlated original from an already mounted Muse viewer."""
from base64 import b64decode
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import re
import json

from muse_composer import ComposerStopped, Trace
from muse_image import inspect_image
from muse_video import inspect_video


@dataclass(frozen=True)
class ViewerOriginal:
    trace: Trace
    mime: str
    width: int
    height: int
    digest: str
    content: bytes
    measurements: dict


def measure_original(content, mime, width, height):
    """Confirm the whole file independently of the browser's initial frame."""
    try:
        if mime == "video/mp4":
            info = inspect_video(content)
            swap = info["rotation"] in (90, 270)
        elif mime == "image/webp":
            info = inspect_image(content, mime)
            swap = info["orientation"] >= 5
        else:
            raise ValueError
    except ValueError as error:
        if str(error) in ("image_decoder_unavailable", "video_probe_unavailable"):
            raise ComposerStopped("original_decoder_unavailable") from None
        raise ComposerStopped("original_decode_failed") from None
    dimensions = info["width"], info["height"]
    if (dimensions[::-1] if swap else dimensions) != (width, height):
        raise ComposerStopped("original_dimensions_changed")
    return info


def viewer_target(page, media):
    dialog = page.locator(':is([role=dialog],dialog[open]):visible')
    if media == "image" and dialog.locator('[data-media-edit-backdrop]').count():
        return dialog.locator('[role=group][data-media-edit-backdrop]:visible img:visible')
    return dialog.locator('img:visible' if media == "image" else 'video:visible')


# The blob URL never crosses the page boundary. Keep the same decoded element
# and object URL for the entire read, including the final authorization check.
_OPEN = """async (el, [tag, mime, max]) => {
  const src = el.currentSrc;
  const dialog = el.closest('[role=dialog],dialog[open]');
  const visible = n => n.checkVisibility({opacityProperty:true,visibilityProperty:true})
    && n.getBoundingClientRect().width && n.getBoundingClientRect().height;
  const backdrop = tag === 'img' && el.closest('[role=group][data-media-edit-backdrop]');
  const stable = () => {
    const dialogs = [...document.querySelectorAll('[role=dialog],dialog[open]')].filter(visible);
    if (dialogs.length !== 1 || dialogs[0] !== dialog || !dialog.contains(el) ||
        el.closest('[aria-hidden=true]')) return false;
    const frames = tag === 'img' ? dialogs[0].querySelectorAll('[role=group][data-media-edit-backdrop]') : [];
    if (backdrop ? frames.length!==1 || frames[0]!==backdrop || !visible(backdrop) ||
        backdrop.getAttribute('role')!=='group' || !backdrop.contains(el) : frames.length) return false;
    const items = [...(backdrop || dialogs[0]).querySelectorAll(tag)].filter(visible);
    return items.length === 1 && items[0] === el && el.isConnected && el.currentSrc === src &&
      !el.closest('[aria-busy=true]') && !el.error;
  };
  if (location.origin !== 'https://muse.ai' || !src.startsWith('blob:https://muse.ai/') ||
      !stable()) return null;
  const load = async () => {
    if (tag === 'img') await el.decode();
    else if (el.readyState < 2 || !Number.isFinite(el.duration) || el.duration <= 0) return null;
    const width = tag === 'img' ? el.naturalWidth : el.videoWidth;
    const height = tag === 'img' ? el.naturalHeight : el.videoHeight;
    if (!width || !height || !stable()) return null;
    const res = await fetch(src, {credentials:'omit', redirect:'error', signal:AbortSignal.timeout(12000)});
    const size = Number(res.headers.get('Content-Length'));
    if (res.status !== 200 || res.headers.get('Content-Type') !== mime ||
        !Number.isSafeInteger(size) || size < 1 || size > max) return null;
    const bytes = new Uint8Array(await res.arrayBuffer());
    if (bytes.length !== size || !stable()) return null;
    const hash = await crypto.subtle.digest('SHA-256', bytes);
    const digest = Array.from(new Uint8Array(hash), b=>b.toString(16).padStart(2,'0')).join('');
    return {
      meta:[width,height,size,digest], stable,
      chunk(offset) {
        if (!stable()) return null;
        const part = bytes.subarray(offset, offset + 196608);
        let raw = '';
        for (let i=0;i<part.length;i+=8192)
          raw += String.fromCharCode(...part.subarray(i,i+8192));
        return btoa(raw);
      }
    };
  };
  return Promise.race([load(), new Promise(resolve=>setTimeout(()=>resolve(null),15000))]);
}"""


def read_viewer(page, media, trace, *, current, identify, expected_digest=None):
    with verified_viewer(page, media, trace, current=current, identify=identify,
                         expected_digest=expected_digest) as (result, _):
        return result


@contextmanager
def verified_viewer(page, media, trace, *, current, identify, expected_digest=None):
    """identify must link this exact element to the observed activity and job.

    The trusted host checks the trace against the ledger. A visible dialog or
    a filename alone never establishes ownership. No navigation or submission.
    """
    if (not isinstance(trace, Trace) or not trace.matches(media)
            or not callable(current) or not callable(identify)):
        raise ComposerStopped("invalid_original")
    tag, mime = ("img", "image/webp") if media == "image" else ("video", "video/mp4")
    handle = element = None
    data = bytearray()
    try:
        url = page.url

        def guard():
            if (not url.startswith("https://muse.ai/") or page.is_closed() or page.url != url
                    or current() is not True or page.url != url):
                raise ComposerStopped("original_access_changed")

        guard()
        locator = viewer_target(page, media)
        if locator.count() != 1:
            raise ComposerStopped("ambiguous_original")
        element = locator.element_handle(timeout=2000)
        if identify(element) != trace:
            raise ComposerStopped("original_receipt_mismatch")
        guard()
        handle = element.evaluate_handle(_OPEN, [tag, mime, 268435456])
        width, height, size, digest = handle.evaluate("h => h?.meta")
        if (not all(type(n) is int and n > 0 for n in (width, height, size))
                or size != getattr(identify, "original_size", size)
                or size > 268435456 or not re.fullmatch("[a-f0-9]{64}", digest)
                or (expected_digest is not None and digest != expected_digest)):
            raise ComposerStopped("original_mismatch")
        while len(data) < size:
            guard()
            part = b64decode(handle.evaluate("(h,i)=>h.chunk(i)", len(data)), validate=True)
            if len(part) != min(196608, size - len(data)):
                raise ComposerStopped("original_mismatch")
            data.extend(part)
        if sha256(data).hexdigest() != digest or identify(element) != trace:
            raise ComposerStopped("original_mismatch")
        guard()
        content = bytes(data)
        data.clear()
        info = measure_original(content, mime, width, height)

        def recheck():
            guard()
            if identify(element) != trace or handle.evaluate("h=>h.stable()") is not True:
                raise ComposerStopped("original_changed")
            guard()
            return trace

        recheck()
        # Retain only the stability check during transfer. Drop the browser's
        # decoded byte buffer before waiting for the gateway acknowledgements.
        handle.evaluate("h=>{delete h.chunk}")
        yield ViewerOriginal(trace, mime, width, height, digest, content, info), recheck
    except ComposerStopped:
        raise
    except Exception:
        raise ComposerStopped("original_unavailable") from None
    finally:
        data.clear()
        for item in (handle, element):
            if item is not None:
                try:
                    item.dispose()
                except Exception:
                    pass


def transfer_original(result, *, observe, source, sink):
    """Private binary pipe for a single output. Reobserve the pinned viewer
    and owner before both headers and each authorized chunk.
    """
    media = {"image/webp": "image", "video/mp4": "video"}.get(result.mime)
    trace = result.trace
    if (not trace.matches(media) or not 0 < len(result.content) <= 268435456
            or sha256(result.content).hexdigest() != result.digest):
        raise ComposerStopped("original_mismatch")

    def verify():
        proof, seen = observe()
        if (not isinstance(proof, str) or not re.fullmatch("[a-f0-9]{64}", proof)
                or seen != trace):
            raise ComposerStopped("original_access_changed")
        return proof

    def write(data):
        if sink.write(data) != len(data):
            raise ComposerStopped("original_transfer_interrupted")
        sink.flush()

    def header(phase, *fields):
        row = [phase, media, proof, trace.thread, trace.message, trace.execution, trace.job, *fields]
        write(json.dumps(row, separators=(",", ":")).encode("ascii") + b"\n")

    proof = verify()
    header("original-v1", result.mime, str(len(result.content)), result.digest)
    for start in range(0, len(result.content), 196608):
        if source.read(1) != bytes([1]) or verify() != proof:
            raise ComposerStopped("original_access_changed")
        write(memoryview(result.content)[start:start+196608])
    if verify() != proof:
        raise ComposerStopped("original_access_changed")
    header("complete-v1")


def video_identifier(page, trace, text, *, current):
    """Build read_viewer's identity callback from the verified tool output."""
    from muse_response import video_detail
    detail = video_detail(page, trace, text, current=current)
    if not detail:
        raise ComposerStopped("original_receipt_mismatch")
    url = page.url

    def identify(element):
        if page.url != url or current(trace.thread) is not True:
            return None
        matched = element.evaluate(r"""(el, detail) => {
          if (!el.isConnected || el.tagName!=='VIDEO' || !el.closest('[role=dialog]') ||
              location.origin!=='https://muse.ai' || !el.currentSrc.startsWith('blob:https://muse.ai/'))
            return false;
          const keys = Object.keys(el).filter(k=>k.startsWith('__reactFiber'));
          if (keys.length!==1) return false;
          const chain = [];
          for (let n=el[keys[0]],i=0;n&&i<64;n=n.return,i++)
            if (n.memoizedProps) chain.push(n.memoizedProps);
          const files = chain.filter(p=>p.mediaItem?.kind==='video');
          const groups = chain.filter(p=>Array.isArray(p.goalActions));
          if (files.length!==1 || files[0].src!==el.currentSrc || !groups.length) return false;
          const item = files[0].mediaItem;
          return item.filename===detail.path.split('/').pop() &&
            [item.path,item.originalSource].every(p=>typeof p==='string' && p.endsWith('/'+detail.path)) &&
            chain.some(p=>p.src===item.originalSource) &&
            chain.some(p=>p.source?.url===el.currentSrc) &&
            groups.every(({goalActions})=>{
              const hits = goalActions.filter(s=>s.subjectId===detail.call);
              if (hits.length!==1 || hits[0].kind!=='tool_call' || hits[0].status!=='SUCCESS' ||
                  typeof hits[0].report!=='string') return false;
              const paths = hits[0].report.match(/(?<![\w./-])workspace\/video-projects\/[0-9a-f-]+\/[A-Za-z0-9][A-Za-z0-9_-]{0,240}\.mp4(?![\w./?#%-])/g);
              return paths?.length===1 && paths[0]===detail.path &&
                hits[0].report.match(/\.mp4/gi)?.length===1;
            });
        }""", detail)
        if matched is True and current(trace.thread) is True and page.url == url:
            return trace
        return None
    identify.detail = detail
    return identify


def image_identifier(page, trace, text, *, current, video=None):
    """Pin a published original before opening its viewer."""
    from muse_response import image_publication
    record = image_publication(page, trace, text, current=current, video=video)
    if not record:
        raise ComposerStopped("original_receipt_mismatch")
    url = page.url

    def identify(element):
        if page.url != url or current(trace.thread) is not True:
            return None
        matched = element.evaluate(r"""(el, record) => {
          if (!el.isConnected || el.tagName!=='IMG' || !el.closest('[role=dialog]') ||
              location.origin!=='https://muse.ai' || !el.currentSrc.startsWith('blob:https://muse.ai/') ||
              el.naturalWidth!==record.width || el.naturalHeight!==record.height) return false;
          const keys = Object.keys(el).filter(k=>k.startsWith('__reactFiber'));
          if (keys.length!==1) return false;
          const chain = [];
          for (let n=el[keys[0]],i=0;n&&i<64;n=n.return,i++)
            if (n.memoizedProps) chain.push(n.memoizedProps);
          const files = chain.filter(p=>p.item?.kind==='image');
          if (files.length!==1) return false;
          const item = files[0].item, file = item.publication;
          return item.filename===record.path.split('/').pop() &&
            file?.mimeType==='image/webp' && file.publicationId===record.publication &&
            file.sizeBytes===record.size && typeof file.path==='string' &&
            file.path.endsWith('/'+record.path.slice('workspace/'.length)) &&
            chain.some(p=>p.src===el.currentSrc && Object.hasOwn(p,'imageRef')) &&
            chain.some(p=>p.path===record.path && p.pathBacked===true);
        }""", record)
        if matched is True and current(trace.thread) is True and page.url == url:
            return trace
        return None
    identify.detail = record
    identify.original_size = record["size"]
    return identify
