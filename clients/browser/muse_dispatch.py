"""Single private handoff from a locked domain task to the desktop ledger."""
from hashlib import sha256
import json
import re

from muse_composer import AcceptanceUnknown, ComposerStopped, verify_previews
from muse_worker import managed_session


class DesktopStream:
    """One private line stream per submission. The host owns its lifetime."""

    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    def send(self, event):
        line = json.dumps(event, ensure_ascii=True, separators=(",", ":")) + "\n"
        if len(line) > 8192 or self.writer.write(line) != len(line):
            raise ComposerStopped("handoff_failed")
        self.writer.flush()

    def exchange(self, event):
        self.send(event)
        return self.reader.readline(4) == "ok\n"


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
                  attachments=(), verify_files=None):
    """Use a validated ProjectTask and host-supplied renderer, never MCP input.

    Only the final event needs no acknowledgement. The caller closes the private
    stream on every exit. No prompt, attachment bytes or email enter the stream.
    """
    binding = task.binding()
    intent, scope = binding["intent"], binding["scope"]
    identity = [scope["organization_id"], scope["user_id"], scope["project_id"]]
    scope_id = sha256(json.dumps(identity, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    files = tuple(attachments)
    expected = []
    if task.frame:
        expected.append(task.frame.sha256)
    if task.pin:
        expected.append(task.pin.sha256)
    expected.extend(item.sha256 for item in task.references)
    if ([item.digest for item in files] != expected or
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
        return (media == task.media and text == message and items == files
                and stream.exchange([proof, "claim", digest, *expected]) is True)

    def pin(trace):
        return stream.exchange([proof, "pin", trace.thread, trace.message, trace.execution, trace.job])

    with managed_session(owner, scope_id, media=task.media, claim=claim, pin=pin,
                         observe=observe, check_account=check) as sender:
        ready = [proof, "ready", *identity, intent["domain_task_id"], intent["idempotency_key"],
                 intent["channel_account_id"], task.media, intent["model_id"], intent["operation"], digest, *expected]
        if stream.exchange(ready) is not True:
            raise ComposerStopped("not_claimed")
        receipt = sender.send_once(message, files, verify_files=verify)
        try:
            stream.send([proof, "done", receipt.job])
        except Exception:
            raise AcceptanceUnknown("submission_unknown") from None
