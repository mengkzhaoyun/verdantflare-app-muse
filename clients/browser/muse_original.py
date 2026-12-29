"""Read a single correlated original from an already mounted Muse viewer."""
from base64 import b64decode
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


# The blob URL never crosses the page boundary. Keep the same decoded element
# and object URL for the entire read, including the final authorization check.
_OPEN = """async (el, [tag, mime, max]) => {
  const src = el.currentSrc;
  const visible = n => n.checkVisibility({opacityProperty:true,visibilityProperty:true})
    && n.getBoundingClientRect().width && n.getBoundingClientRect().height;
  const stable = () => {
    const dialogs = [...document.querySelectorAll('[role=dialog],dialog[open]')].filter(visible);
    if (dialogs.length !== 1 || !dialogs[0].contains(el)) return false;
    const items = [...dialogs[0].querySelectorAll(tag)].filter(visible);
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
        locator = page.locator(':is([role=dialog],dialog[open]):visible ' + tag + ':visible')
        if locator.count() != 1:
            raise ComposerStopped("ambiguous_original")
        element = locator.element_handle(timeout=2000)
        if identify(element) != trace:
            raise ComposerStopped("original_receipt_mismatch")
        guard()
        handle = element.evaluate_handle(_OPEN, [tag, mime, 268435456])
        width, height, size, digest = handle.evaluate("h => h?.meta")
        if (not all(type(n) is int and n > 0 for n in (width, height, size))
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
        guard()
        if identify(element) != trace or handle.evaluate("h=>h.stable()") is not True:
            raise ComposerStopped("original_changed")
        guard()
        return ViewerOriginal(trace, mime, width, height, digest, content, info)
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
