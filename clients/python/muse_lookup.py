"""Private ASGI application for one installation's read-only text task lookup."""
import asyncio
import hmac
import json
import re

from muse_orders import Orders
from muse_task import TextScope


class TextIntentReader:
    def __init__(self, journal, store, *, scope, media, account, token, authorized):
        if (not isinstance(scope, TextScope) or media not in ("image", "video")
                or not isinstance(token, str) or not re.fullmatch(r"[!-~]{32,512}", token)
                or not callable(authorized)):
            raise ValueError("invalid_reader")
        self.prefix = ["text-v1", Orders._id(scope.organization_id), Orders._id(scope.user_id),
                       Orders._id(scope.project_id), media, Orders._id(account)]
        self.credential = b"Bearer " + token.encode("ascii")
        self.scope, self.media, self.account = scope, media, account
        self.journal, self.store, self.authorized = journal, store, authorized

    def _read(self, raw):
        identity = json.loads(raw.decode("utf-8"))
        if not isinstance(identity, list) or len(identity) != 7 or identity[:-1] != self.prefix:
            raise ValueError
        task = Orders._id(identity[-1])
        if self.authorized(self.scope, self.media, self.account, task) is not True:
            raise ValueError
        row = self.journal.load(self.store, media=self.media, scope=self.scope,
                                account=self.account, task=task)
        binding = row.binding()
        if (binding["kind"] != "text" or binding["purpose"] != "generate"
                or self.authorized(self.scope, self.media, self.account, task) is not True):
            raise ValueError
        return json.dumps([identity, binding["intent"]], separators=(",", ":")).encode("ascii")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        status, body = 403, b""
        try:
            headers = scope["headers"]
            auth = [v for k, v in headers if k.lower() == b"authorization"]
            if (scope["method"] != "POST" or scope["path"] != "/internal/muse/text-intent"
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
        await send(dict(type="http.response.start", status=status,
                        headers=[(b"content-type", b"application/json"), (b"cache-control", b"no-store")]))
        await send(dict(type="http.response.body", body=body))
