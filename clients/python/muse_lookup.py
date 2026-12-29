"""Private ASGI application for one installation's read-only text task lookup."""
import asyncio
import hmac
import json
import re

from muse_orders import Orders
from muse_task import TextScope


class TextIntentReader:
    content_type = b"application/json"
    path = "/internal/muse/text-intent"
    version = "text-v1"

    def __init__(self, journal, store, *, scope, media, account, token, authorized):
        if (not isinstance(scope, TextScope) or media not in ("image", "video")
                or not isinstance(token, str) or not re.fullmatch(r"[!-~]{32,512}", token)
                or not callable(authorized)):
            raise ValueError("invalid_reader")
        self.prefix = [self.version, Orders._id(scope.organization_id), Orders._id(scope.user_id),
                       Orders._id(scope.project_id), media, Orders._id(account)]
        self.credential = b"Bearer " + token.encode("ascii")
        self.scope, self.media, self.account = scope, media, account
        self.journal, self.store, self.authorized = journal, store, authorized

    def _read(self, raw):
        identity = json.loads(raw.decode("utf-8"))
        video = (self.media == "video" and isinstance(identity, list)
                 and identity[:6] == ["video-v1", *self.prefix[1:]])
        image = (self.media == "image" and isinstance(identity, list)
                 and identity[:6] == ["image-v1", *self.prefix[1:]])
        if not isinstance(identity, list) or len(identity) != 7 or (
                not video and not image and identity[:-1] != self.prefix):
            raise ValueError
        task = Orders._id(identity[-1])
        if self.authorized(self.scope, self.media, self.account, task) is not True:
            raise ValueError
        args = dict(media=self.media, scope=self.scope, account=self.account, task=task)
        if image:
            args["resolve_image"] = True
        row = self.journal.load(self.store, **args)
        binding = row.binding()
        response = [identity, binding["intent"]]
        if video and binding["kind"] == "task_output" and binding["purpose"] == "first_frame":
            frame = row.frame
            response.append([frame.image_task, str(frame.slot), frame.artifact_id, frame.sha256])
        elif image and binding["kind"] == "user_import" and binding["purpose"] in ("edit", "reference"):
            pins = [row.purpose, row.scope.revision_id]
            if row.pin:
                pins.extend((row.pin.artifact_id, row.pin.sha256))
            for ref in row.references:
                pins.extend((ref.artifact_id, ref.sha256))
            response.append(pins)
        elif binding["kind"] == "text" and binding["purpose"] == "generate":
            if video or image:
                response.append([])
        else:
            raise ValueError
        if self.authorized(self.scope, self.media, self.account, task) is not True:
            raise ValueError
        return json.dumps(response, separators=(",", ":")).encode("ascii")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        status, body = 403, b""
        try:
            headers = scope["headers"]
            auth = [v for k, v in headers if k.lower() == b"authorization"]
            if (scope["method"] != "POST" or scope["path"] != self.path
                    or scope["query_string"] or len(auth) != 1
                    or not hmac.compare_digest(auth[0], self.credential)
                    or [v for k, v in headers if k.lower() == b"content-type"] != [b"application/json"]
                    or any(k.lower() == b"content-encoding" for k, _ in headers)):
                raise ValueError
            data = bytearray()
            while True:
                event = await asyncio.wait_for(receive(), timeout=5)
                if event["type"] != "http.request" or len(data) + len(event["body"]) > 2048:
                    raise ValueError
                data.extend(event["body"])
                if not event.get("more_body"):
                    break
            body = await asyncio.to_thread(self._read, bytes(data))
            status = 200
        except Exception:
            # Never reveal which owner, record or underlying service was missing.
            pass
        headers = [(b"content-type", self.content_type), (b"cache-control", b"no-store")]
        if isinstance(body, bytes):
            await send(dict(type="http.response.start", status=status, headers=headers))
            await send(dict(type="http.response.body", body=body))
            return
        stream, size = body
        with stream:
            headers.append((b"content-length", str(size).encode("ascii")))
            await send(dict(type="http.response.start", status=status, headers=headers))
            while size:
                chunk = await asyncio.to_thread(stream.read, min(size, 512 * 1024))
                if not chunk:
                    raise RuntimeError("incomplete_original")
                size -= len(chunk)
                await send(dict(type="http.response.body", body=chunk, more_body=bool(size)))


class TextInputReader(TextIntentReader):
    """Separate private process and credential. Never mount on the lookup listener."""
    path = "/internal/muse/text-input"
    version = "input-v1"

    def _load(self, identity):
        if not isinstance(identity, list):
            raise ValueError
        frame = (self.media == "video" and len(identity) == 10
                 and identity[:6] == ["frame-input-v1", *self.prefix[1:]])
        project = (self.media == "image" and len(identity) == 11
                   and identity[:6] == ["project-input-v1", *self.prefix[1:]])
        if not frame and not project and (len(identity) != 9 or identity[:6] != self.prefix):
            raise ValueError
        task, key, digest = identity[6:9]
        Orders._id(task)
        Orders._id(key)
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError
        if self.authorized(self.scope, self.media, self.account, task) is not True:
            raise ValueError
        args = dict(media=self.media, scope=self.scope, account=self.account, task=task, for_submission=True)
        if project:
            from muse_project import ProjectScope
            purpose, revision = identity[9:]
            if purpose not in ("reference", "edit") or not isinstance(revision, str) or not re.fullmatch(
                    r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", revision):
                raise ValueError
            args["scope"] = ProjectScope(*self.prefix[1:4], revision)
        row = self.journal.load(self.store, **args)
        binding = row.binding()
        expected = dict(schema_version=1, domain_task_id=task, idempotency_key=key,
                        channel_account_id=self.account, model_id="muse-" + self.media + "-2",
                        operation="generate", input_sha256=digest)
        kind, purpose = ("task_output", "first_frame") if frame else ("text", "generate")
        if project:
            kind, purpose = "user_import", identity[9]
            if purpose == "edit":
                expected["operation"] = "edit"
        if (binding["kind"] != kind or binding["purpose"] != purpose or binding["intent"] != expected
                or (frame and (not row.frame or row.frame.sha256 != identity[-1]))):
            raise ValueError
        self.journal.require_submission(row)
        if self.authorized(self.scope, self.media, self.account, task) is not True:
            raise ValueError
        # Cancellation can arrive while the Project service is replying.
        current = self.journal.load(self.store, **args)
        if current.binding() != binding:
            raise ValueError
        self.journal.require_submission(current)
        return current

    def _read(self, raw):
        identity = json.loads(raw.decode("utf-8"))
        current = self._load(identity)
        body = json.dumps([identity, current.arguments()["parameters"]], ensure_ascii=False,
                          separators=(",", ":"), allow_nan=False).encode()
        if len(body) > 65536:
            raise ValueError
        return body


class ProjectOriginalReader(TextInputReader):
    """Gateway-only download by original order and ordered attachment index."""
    path = "/internal/muse/project-original"
    version = "project-original-v1"
    content_type = b"application/octet-stream"

    def __init__(self, *args, studio, **kwargs):
        super().__init__(*args, **kwargs)
        if self.media != "image" or not callable(studio):
            raise ValueError("invalid_original_reader")
        self.studio = studio

    def _read(self, raw):
        fields = json.loads(raw.decode("utf-8"))
        if (not isinstance(fields, list) or len(fields) != 14 or fields[:6] != self.prefix
                or not isinstance(fields[11], str) or not re.fullmatch(r"0|[1-9][0-9]*", fields[11])):
            raise ValueError
        identity = ["project-input-v1", *fields[1:11]]
        task = self._load(identity)
        pins = ((task.pin,) if task.pin else ()) + task.references
        index = int(fields[11])
        pin = pins[index]
        if fields[12:] != [pin.artifact_id, pin.sha256] or pin.size > 256 << 20:
            raise ValueError
        with self.studio(task.scope) as reader:
            if reader.scope != task.scope:
                raise ValueError
            purpose = "edit" if task.pin and index == 0 else "reference"
            stream = reader.read(pin, purpose=purpose)
        try:
            if self._load(identity).binding() != task.binding():
                raise ValueError
            return stream, pin.size
        except BaseException:
            stream.close()
            raise


class ImageFrameReader(TextIntentReader):
    """Image-only selection by immutable output version. Never return media or prompts."""
    path = "/internal/muse/image-frame"
    version = "image-frame-v1"

    def __init__(self, *args, read_result, **kwargs):
        super().__init__(*args, **kwargs)
        if self.media != "image" or not callable(read_result):
            raise ValueError("invalid_frame_reader")
        self.read_result = read_result

    def _read(self, raw):
        fields = json.loads(raw.decode("utf-8"))
        if not isinstance(fields, list) or len(fields) != 7 or fields[:-1] != self.prefix:
            raise ValueError

        def read(task, slot):
            if self.authorized(self.scope, "image", self.account, task) is not True:
                raise ValueError
            result = self.read_result(task, slot)
            if self.authorized(self.scope, "image", self.account, task) is not True:
                raise ValueError
            return result

        frame, source = self.journal.select_frame(self.store, scope=self.scope, account=self.account,
                                                  artifact_id=fields[-1], read_result=read)
        return json.dumps([fields, [frame.image_task, str(frame.slot), frame.artifact_id, frame.sha256],
                           Orders._id(source["id"])], separators=(",", ":")).encode("ascii")
