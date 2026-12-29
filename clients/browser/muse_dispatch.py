"""Single private handoff from a locked domain task to the desktop ledger."""
from hashlib import sha256
import json

from muse_composer import AcceptanceUnknown, ComposerStopped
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


def dispatch_task(owner, task, *, render, observe, stream,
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
            or (files and not callable(verify_files))):
        raise ComposerStopped("attachment_mismatch")

    message = render(task)
    if not isinstance(message, str) or not message.strip() or "\x00" in message:
        raise ComposerStopped("invalid_message")
    digest = intent["input_sha256"]
    proof = None

    def check(value):
        nonlocal proof
        if proof is not None and value != proof:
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
        receipt = sender.send_once(message, files, verify_files=verify_files)
        try:
            stream.send([proof, "done", receipt.job])
        except Exception:
            raise AcceptanceUnknown("submission_unknown") from None
