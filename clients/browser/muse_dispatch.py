"""Single private handoff from a locked domain task to the desktop ledger."""
from hashlib import sha256
import json
import hmac
import os
from tempfile import NamedTemporaryFile
import re

from muse_composer import AcceptanceUnknown, ComposerStopped, Trace, verify_previews
from muse_worker import managed_session


def _scope_id(scope):
    parts = [scope[k] for k in ("organization_id", "user_id", "project_id")]
    return sha256(json.dumps(parts, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def _receipt_file(owner, media, binding):
    scope = _scope_id(binding["scope"])
    return _locator_path(owner, scope, media, binding["intent"]["idempotency_key"])


def _locator_path(owner, scope, media, key):
    if scope != owner.scope or media not in ("image", "video"):
        raise ComposerStopped("scope_changed")
    folder = owner.root / scope
    if folder.is_symlink() or not folder.is_dir():
        raise ComposerStopped("binding_required")
    name = sha256(json.dumps([media, key], separators=(",", ":")).encode()).hexdigest()
    return folder / ("receipt-" + name + ".json")


def _message_tag(proof, scope, media, key, fields, message):
    material = json.dumps(["muse-original-v1", scope, media, key, fields, message],
                          separators=(",", ":"), allow_nan=False).encode()
    return hmac.digest(bytes.fromhex(proof), material, "sha256").hex()


def _receipt_bytes(media, binding, message, proof, trace, *, legacy=False):
    if (not isinstance(proof, str) or not re.fullmatch("[a-f0-9]{64}", proof)
            or not isinstance(trace, Trace) or not trace.matches(media)):
        raise ComposerStopped("invalid_receipt")
    fields = [trace.thread, trace.message, trace.execution, trace.job]
    if trace.delegate is not None:
        fields.append(trace.delegate)
    material = json.dumps(["muse-browser-receipt-v1", media, binding, message, fields],
                          sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    tag = hmac.digest(bytes.fromhex(proof), material, "sha256").hex()
    record = [*fields, tag]
    if not legacy:
        record.append(_message_tag(proof, _scope_id(binding["scope"]), media,
                                   binding["intent"]["idempotency_key"], fields, message))
    return json.dumps(record, separators=(",", ":")).encode("ascii")


def _save_receipt(owner, media, binding, message, proof, trace):
    """Publish once before acknowledging the sender. No prompt or identity on disk."""
    path = _receipt_file(owner, media, binding)
    payload = _receipt_bytes(media, binding, message, proof, trace)
    _publish_once(path, payload)


def _publish_once(path, payload):
    temp = NamedTemporaryFile(dir=path.parent, prefix=".receipt-", delete=False)
    try:
        with temp as out:
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
        os.link(temp.name, path)
    finally:
        os.unlink(temp.name)


def _pending_bytes(media, binding, message, proof, message_id):
    from muse_composer import _UUID
    if (not isinstance(proof, str) or not re.fullmatch("[a-f0-9]{64}", proof)
            or not isinstance(message_id, str) or not _UUID.fullmatch(message_id)):
        raise ComposerStopped("invalid_receipt")
    material = json.dumps(["muse-pending-message-v1", media, binding, message, message_id],
                          sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    tag = hmac.digest(bytes.fromhex(proof), material, "sha256").hex()
    return json.dumps([message_id, tag], separators=(",", ":")).encode("ascii")


def stored_message(owner, task, message, proof):
    """A restart hint only. Never substitute this for a full submission trace."""
    try:
        binding = task.binding()
        path = _receipt_file(owner, task.media, binding).with_suffix(".pending")
        if path.is_symlink() or not path.is_file():
            raise ValueError
        with path.open("rb") as stream:
            data = stream.read(257)
        if len(data) > 256:
            raise ValueError
        message_id, _ = json.loads(data)
        if not hmac.compare_digest(data, _pending_bytes(task.media, binding, message, proof, message_id)):
            raise ValueError
        return message_id
    except Exception:
        raise ComposerStopped("message_unavailable") from None


def _attempted(path):
    return any(p.is_symlink() or p.exists() for p in (path, path.with_suffix(".pending")))


def stored_trace(owner, task, message, proof, *, expected_job=None):
    """Read the sender's locator. Only the independent ledger can accept it."""
    try:
        binding = task.binding()
        path = _receipt_file(owner, task.media, binding)
        if path.is_symlink() or not path.is_file():
            raise ValueError
        with path.open("rb") as stream:
            data = stream.read(2049)
        if len(data) > 2048:
            raise ValueError
        record = json.loads(data)
        if (not isinstance(record, list) or len(record) not in (5, 6, 7)
                or not all(isinstance(item, str) for item in record)):
            raise ValueError
        trace = Trace(*record[:5 if len(record) == 7 else 4])
        expected = _receipt_bytes(task.media, binding, message, proof, trace, legacy=len(record) == 5)
        if (not hmac.compare_digest(data, expected)
                or (expected_job is not None and trace.job != expected_job)):
            raise ValueError
        return trace
    except Exception:
        raise ComposerStopped("receipt_unavailable") from None


def collect_stored(owner, journal, store, *, media, scope, account, task_id, job, proof,
                   check_account, in_thread, source, sink, expected_digest=None):
    """Resolve a trusted host's accepted job without a browser search or new send."""
    from muse_worker import collect_original

    def load():
        return journal.load(store, media=media, scope=scope, account=account, task=task_id)

    if not job or check_account(proof) is not True:
        raise ComposerStopped("original_access_changed")
    task = load()
    binding = task.binding()
    message = render_message(task)
    trace = stored_trace(owner, task, message, proof, expected_job=job)

    def current(value):
        return (value == proof and check_account(value) is True and load().binding() == binding
                and stored_trace(owner, task, message, value, expected_job=job) == trace)

    collect_original(owner, _scope_id(binding["scope"]), media=media, trace=trace, text=message,
                     check_account=current, in_thread=in_thread, source=source, sink=sink,
                     expected_digest=expected_digest)


class DesktopStream:
    """One private line stream per submission. The host owns its lifetime."""

    def __init__(self, reader, writer, *, binary=False):
        self.reader, self.writer = reader, writer
        self.binary = binary

    def send(self, event):
        line = json.dumps(event, ensure_ascii=True, separators=(",", ":")) + "\n"
        if self.binary:
            line = line.encode("ascii")
        if len(line) > 8192 or self.writer.write(line) != len(line):
            raise ComposerStopped("handoff_failed")
        self.writer.flush()

    def exchange(self, event):
        self.send(event)
        return self.reader.readline(4) == (b"ok\n" if self.binary else "ok\n")

    def first_frame(self, proof, digest):
        return self._image(proof, ["frame-v1"], digest)

    def project_image(self, proof, index, pin):
        return self._image(proof, ["project-image-v1", str(index)], pin.sha256, pin)

    def _image(self, proof, prefix, digest, pin=None):
        from muse_composer import Attachment
        from muse_image import inspect_image
        if not self.binary:
            raise ComposerStopped("invalid_frame_transfer")
        self.send([proof, *prefix, "0"])
        header = self.reader.read(4)
        size = int.from_bytes(header, "big")
        if len(header) != 4 or not 0 < size <= 256 << 20:
            raise ComposerStopped("invalid_frame_transfer")
        if pin is not None and size != pin.size:
            raise ComposerStopped("attachment_mismatch")
        data = bytearray()
        while len(data) < size:
            if data:
                self.send([proof, *prefix, str(len(data))])
            length = min(512 << 10, size - len(data))
            chunk = self.reader.read(length)
            if len(chunk) != length:
                raise ComposerStopped("incomplete_frame")
            data.extend(chunk)
        if sha256(data).hexdigest() != digest:
            raise ComposerStopped("frame_changed")
        content = bytes(data)
        mime = ("image/webp" if content.startswith(b"RIFF") else
                "image/png" if content.startswith(b"\x89PNG") else "image/jpeg")
        try:
            if pin is not None and pin.mime != mime:
                raise ComposerStopped("attachment_mismatch")
            inspect_image(content, mime)
        except ValueError:
            raise ComposerStopped("invalid_frame") from None
        return Attachment(content, mime, digest)


def serve_submission(owner, source, sink, *, load, observe):
    """One private connection, one domain lookup identity, no caller-provided draft.

    load is the installation's authenticated submission reader, never the
    read-only history projection. It must reject cancelled or terminal tasks.
    """
    line = source.readline(2049)
    if len(line) > 2048 or not line.endswith(b"\n") or not callable(load) or not callable(observe):
        raise ComposerStopped("invalid_submission")
    try:
        fields = json.loads(line)
    except ValueError:
        raise ComposerStopped("invalid_submission") from None
    if not isinstance(fields, list) or len(fields) not in (9, 10, 11) or not all(isinstance(v, str) for v in fields):
        raise ComposerStopped("invalid_submission")
    version, scope, verification, revision, media, account, task_id, key, digest = fields[:9]
    project = len(fields) == 11
    if project and (version != "submit-project-v1" or media != "image" or fields[9] not in ("edit", "reference")
                    or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", fields[10])):
        raise ComposerStopped("invalid_submission")
    frame_hash = fields[9] if len(fields) == 10 else None
    if frame_hash is not None and (version != "submit-frame-v1" or media != "video"
                                   or not re.fullmatch("[a-f0-9]{64}", frame_hash)):
        raise ComposerStopped("invalid_submission")
    nonce = r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}"
    if ((not project and frame_hash is None and version != "submit-text-v1") or media not in ("image", "video")
            or not all(re.fullmatch(nonce, v) for v in (verification, revision))
            or not all(re.fullmatch("[a-f0-9]{64}", v) for v in (scope, digest))
            or not all(re.fullmatch("[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,191}", v) for v in (account, task_id, key))):
        raise ComposerStopped("invalid_submission")

    def current():
        with owner.gate:
            if (owner.scope != scope or owner.verification_id != verification or owner.revision != revision
                    or not owner.checked or owner.state != "idle" or owner.session or not owner.online):
                raise ComposerStopped("desktop_changed")

    def reload_task():
        current()
        query = dict(media=media, account=account, task_id=task_id, key=key, digest=digest)
        if frame_hash:
            query["frame_digest"] = frame_hash
        if project:
            query.update(purpose=fields[9], revision_id=fields[10])
        row = load(**query)
        binding = row.binding()
        expected = dict(schema_version=1, domain_task_id=task_id, idempotency_key=key,
                        channel_account_id=account, model_id="muse-" + media + "-2",
                        operation="generate", input_sha256=digest)
        kind, purpose = ("task_output", "first_frame") if frame_hash else ("text", "generate")
        if project:
            kind, purpose = "user_import", fields[9]
            if purpose == "edit":
                expected["operation"] = "edit"
            if ((purpose == "edit") != bool(row.pin) or (not row.pin and not row.references)
                    or binding["scope"].get("revision_id") != fields[10]):
                raise ComposerStopped("submission_mismatch")
        if (row.media != media or row.purpose != purpose or (not project and (row.pin or row.references))
                or bool(row.frame) != bool(frame_hash) or (frame_hash and row.frame.sha256 != frame_hash)
                or binding.get("kind") != kind or binding.get("media") != media
                or binding.get("purpose") != purpose or _scope_id(binding["scope"]) != scope
                or binding.get("intent") != expected):
            raise ComposerStopped("submission_mismatch")
        current()
        return row

    task = reload_task()
    path = _receipt_file(owner, media, task.binding())
    if _attempted(path):
        raise ComposerStopped("already_attempted")
    from muse_response import SubmissionReview
    # Use the same immutable input for observation and the composer. The
    # adapter cannot infer this order from a page, a prior turn or a task ID.
    message = render_message(task)

    def listen(page):
        if project:
            pins = ((task.pin,) if task.pin else ()) + tuple(task.references)
            return observe(page, media=media, message=message, image_digests=tuple(pin.sha256 for pin in pins))
        return observe(page, media=media, message=message, frame_digest=frame_hash)

    review = SubmissionReview(listen)
    dispatch_task(owner, task, reload_task=reload_task, render=lambda _: message,
                  observe=review.subscribe, stream=DesktopStream(source, sink, binary=True), review=review)


def render_message(task):
    """Render only supported generation fields. Never interpolate task metadata."""
    args = task.arguments()
    params = args["parameters"]
    options = params.get("options", {})
    fields = {"prompt", "aspect_ratio", "duration_seconds"}
    metadata = {"project_id", "model", "project_input", "image_output", "options",
                "artifact_id", "reference_artifact_ids", "engine" if task.media == "image" else "route"}
    if (not isinstance(options, dict) or set(options) - fields or set(params) - fields - metadata
            or set(params) & set(options) or args["model"] != "muse-" + task.media + "-2"):
        raise ComposerStopped("unsupported_parameter")
    spec = {**params, **options}
    prompt = spec.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip() or "\x00" in prompt:
        raise ComposerStopped("invalid_message")
    instructions = {
        ("image", "generate"): "请生成一张图片。",
        ("image", "reference"): "请按附件顺序使用参考图，生成一张图片。",
        ("image", "edit"): "请编辑第一张附件图片，其余附件按顺序作为参考图。",
        ("video", "generate"): "请生成一段视频。",
        ("video", "first_frame"): "请以第一张附件图片为首帧生成一段视频。",
    }
    instruction = instructions.get((task.media, task.purpose))
    if (instruction is None or args["operation"] != ("edit" if task.purpose == "edit" else "generate")
            or (task.purpose == "first_frame" and bool(task.frame) == bool(task.pin))
            or (task.purpose == "edit" and not task.pin)
            or (task.purpose == "reference" and not task.references)
            or (task.purpose == "generate" and (task.frame or task.pin or task.references))):
        raise ComposerStopped("unsupported_operation")
    if "aspect_ratio" in spec:
        ratio = spec["aspect_ratio"]
        if not isinstance(ratio, str) or not re.fullmatch(r"[1-9][0-9]*:[1-9][0-9]*", ratio):
            raise ComposerStopped("invalid_aspect_ratio")
        instruction += f"画面比例 {ratio}。"
    if "duration_seconds" in spec:
        seconds = spec["duration_seconds"]
        if task.media != "video" or type(seconds) is not int or seconds <= 0:
            raise ComposerStopped("invalid_duration")
        instruction += f"时长 {seconds} 秒。"
    return instruction + "\n" + prompt


def dispatch_stored(owner, journal, store, *, media, scope, account, task_id, observe,
                    stream, attachments=(), verify_files=None):
    """The host supplies the authenticated task store and existing private journal."""
    def load():
        return journal.load(store, media=media, scope=scope, account=account, task=task_id,
                            for_submission=True)

    dispatch_task(owner, load(), reload_task=load, render=render_message, observe=observe,
                  stream=stream, attachments=attachments, verify_files=verify_files)


def dispatch_task(owner, task, *, reload_task, render, observe, stream,
                  attachments=(), verify_files=None, review=None):
    """Use a validated ProjectTask and host-supplied renderer, never MCP input.

    Only the final event needs no acknowledgement. The caller closes the private
    stream on every exit. Only the gateway may return claimed frame bytes.
    """
    binding = task.binding()
    intent, scope = binding["intent"], binding["scope"]
    identity = [scope["organization_id"], scope["user_id"], scope["project_id"]]
    scope_id = _scope_id(scope)
    files = tuple(attachments)
    expected = []
    if task.frame:
        expected.append(task.frame.sha256)
    if task.pin:
        expected.append(task.pin.sha256)
    expected.extend(item.sha256 for item in task.references)
    if task.frame and (files or task.pin or task.references or task.media != "video" or not stream.binary):
        raise ComposerStopped("invalid_frame_transfer")
    project_images = ()
    if task.media == "image" and expected and stream.binary:
        if (files or binding.get("kind") != "user_import" or task.purpose not in ("edit", "reference")
                or (task.purpose == "edit") != bool(task.pin)):
            raise ComposerStopped("attachment_mismatch")
        project_images = ((task.pin,) if task.pin else ()) + tuple(task.references)
    if ((not task.frame and not project_images and [item.digest for item in files] != expected) or
            any(sha256(item.content).hexdigest() != item.digest for item in files)
            or (verify_files is not None and not callable(verify_files))):
        raise ComposerStopped("attachment_mismatch")

    def verify(box, items):
        return ((verify_files is None or verify_files(box, items) is True)
                and verify_previews(box, items))

    message = render(task)
    if not isinstance(message, str) or not message.strip() or "\x00" in message:
        raise ComposerStopped("invalid_message")
    digest = intent["input_sha256"]
    proof = None

    def check(value):
        nonlocal proof
        if proof is not None and value != proof:
            return False
        try:
            if reload_task().binding() != binding:
                return False
        except Exception:
            # Never leak a domain row or fall back to the original cached owner.
            return False
        proof = value
        return stream.exchange([proof, "check"])

    def claim(media, text, items):
        # A previous sender may have lost the ledger acknowledgement.
        # A matching key can only be inspected, never clicked again.
        path = _receipt_file(owner, task.media, binding)
        return (not _attempted(path)
                and media == task.media and text == message and items == files
                and stream.exchange([proof, "claim", digest, *expected]) is True)

    if review is not None:
        def remember(message_id):
            path = _receipt_file(owner, task.media, binding).with_suffix(".pending")
            _publish_once(path, _pending_bytes(task.media, binding, message, proof, message_id))
        review.remember = remember

    staged = None

    def stage(trace):
        nonlocal staged
        # A slow page may outlive this connection. Persist the independent
        # response on both sides, without declaring the order accepted.
        fields = (trace.thread, trace.message, trace.execution, trace.job)
        _save_receipt(owner, task.media, binding, message, proof, trace)
        if review is not None and stream.exchange([proof, "stage", *fields]) is not True:
            return False
        staged = trace
        return True

    def pin(trace):
        if review is None:
            if not stage(trace):
                return False
        elif staged != trace or not review.confirm(sender.page, task.media, trace, message, sender.check):
            return False
        return stream.exchange([proof, "pin", trace.thread, trace.message, trace.execution, trace.job])

    with managed_session(owner, scope_id, media=task.media, claim=claim, pin=pin,
                         observe=observe, check_account=check) as sender:
        ready = [proof, "ready", *identity, intent["domain_task_id"], intent["idempotency_key"],
                 intent["channel_account_id"], task.media, intent["model_id"], intent["operation"], digest, *expected]
        if stream.exchange(ready) is not True:
            raise ComposerStopped("not_claimed")
        if task.frame:
            files = (stream.first_frame(proof, task.frame.sha256),)
        elif project_images:
            files = tuple(stream.project_image(proof, i, pin) for i, pin in enumerate(project_images))
        receipt = sender.send_once(message, files, verify_files=verify, stage=stage if review is not None else None)
        try:
            stream.send([proof, "done", receipt.job])
        except Exception:
            raise AcceptanceUnknown("submission_unknown") from None


# A separate private socket keeps manual takeover responsive during collection.
# It cannot start submissions or bind accounts. The caller must first prove the
# full trace against the accepted ledger record before any viewer is opened.
def serve_original(owner, source, sink):
    from muse_worker import collect_original
    line = source.readline(2049)
    if len(line) > 2048 or not line.endswith(b"\n"):
        raise ComposerStopped("invalid_original")
    version, scope, media, key, job = json.loads(line)
    reconcile = version == "reconcile-v1" and job == ""
    if ((not reconcile and version != "collect-v1") or not re.fullmatch("[0-9a-f]{64}", scope)
            or not re.fullmatch("[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,191}", key)):
        raise ComposerStopped("invalid_original")
    path = _locator_path(owner, scope, media, key)
    if path.is_symlink() or not path.is_file():
        raise ComposerStopped("receipt_unavailable")
    with path.open("rb") as stream:
        data = stream.read(2049)
    if len(data) > 2048:
        raise ComposerStopped("invalid_original")
    record = json.loads(data)
    if (not isinstance(record, list) or len(record) not in (6, 7)
            or not all(isinstance(item, str) for item in record)
            or not all(re.fullmatch("[0-9a-f]{64}", item) for item in record[-2:])):
        raise ComposerStopped("invalid_original")
    fields = record[:-2]
    tag = record[-1]
    trace = Trace(*fields)
    if not trace.matches(media) or (not reconcile and job != trace.job):
        raise ComposerStopped("original_receipt_mismatch")
    accepted = None

    def unchanged():
        if path.is_symlink() or not path.is_file():
            return False
        with path.open("rb") as stream:
            return stream.read(2049) == data

    def approve(phase, proof):
        event = [phase, media, proof, *fields[:4]]
        sink.write(json.dumps(event, separators=(",", ":")).encode("ascii") + b"\n")
        sink.flush()
        return source.read(1) == b"\x01"

    if not approve("locate-v1", "") or not unchanged():
        raise ComposerStopped("original_receipt_mismatch")

    def check(proof):
        nonlocal accepted
        if accepted is None:
            if not approve("verify-v1", proof):
                return False
            accepted = proof
        return proof == accepted and unchanged()

    def message(page):
        return page.evaluate("""([id,execution])=>{
          const rows=[...document.querySelectorAll('[data-message-id]')].filter(n=>n.dataset.messageId===id);
          if(rows.length!==1) return null;
          const texts=new Set();
          for(const el of rows[0].querySelectorAll('*')){
            const keys=Object.keys(el).filter(k=>k.startsWith('__reactFiber'));
            if(keys.length!==1) continue;
            for(let n=el[keys[0]],i=0;n&&n.stateNode!==rows[0]&&i<48;n=n.return,i++){
              const m=n.memoizedProps?.msg;
              if(!m) continue;
              if(m.role!=='user'||m.id!==id||m.messageId!==id||
                 m.rootMessageExecutionId!==execution||typeof m.content!=='string') return null;
              texts.add(m.content);
            }
          }
          return texts.size===1?[...texts][0]:null;
        }""", [trace.message, trace.execution])

    def verified_text(page, proof, active):
        if not active():
            return None
        value = message(page)
        if value and hmac.compare_digest(tag, _message_tag(proof, scope, media, key, fields, value)):
            return value
        return None

    def in_thread(page, expected):
        return (expected == trace.thread and accepted is not None
                and verified_text(page, accepted, lambda: True) is not None)

    def confirm(proof):
        return proof == accepted and unchanged() and approve("confirmed-v1", proof)

    collect_original(owner, scope, media=media, trace=trace, text=verified_text, check_account=check,
                     reconcile=confirm if reconcile else None,
                     in_thread=in_thread, source=source, sink=sink)
