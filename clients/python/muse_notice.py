"""Single-use service notification, never exposed as an MCP tool."""
import hmac
import json
import os
import re
import sqlite3
from contextlib import closing

from starlette.responses import Response

from muse_installation import _config
from muse_orders import Orders


def reply(status):
    return Response(status_code=status, headers={"Cache-Control": "no-store"})


class Notice:
    def __init__(self, media, other_tokens):
        self.media = media
        self.path, self.scope, self.account, self.token = _config(media, "COLLECT_TOKEN")
        self.station = Orders._id(os.environ["MUSE_STATION"])
        if (not re.fullmatch(r"[!-~]{32,512}", self.token) or self.token in other_tokens
                or any(value == self.token for key, value in os.environ.items()
                       if key.endswith("_TOKEN") and key != "MUSE_" + media.upper() + "_COLLECT_TOKEN")):
            raise ValueError("invalid_collection_credential")
        self.active = None

    def __call__(self, scope, media, account, task, slot, request_id):
        return (self.active == (scope, media, account, task, slot, request_id)
                and self.token == os.getenv("MUSE_" + self.media.upper() + "_COLLECT_TOKEN")
                and self.station == os.getenv("MUSE_STATION"))

    def task(self, call):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("""SELECT task FROM muse_project_receipts
                WHERE org=? AND media=? AND account=? AND call_id=?""",
                (self.scope.organization_id, self.media, self.account, call)).fetchone()
            if not row:
                raise ValueError("missing_receipt")
            return Orders._id(row[0])

    async def handle(self, request):
        # The domain proxy connects over IPv4 loopback and rebuilds its
        # upstream headers. Public requests must never act as local notices.
        headers = request.headers
        if (not request.client or request.client.host != "127.0.0.1"
                or any(k == "forwarded" or k == "x-real-ip" or k.startswith("x-forwarded-")
                       for k in headers)):
            return reply(403)
        auth = headers.getlist("authorization")
        keys = headers.getlist("x-request-id")
        actor = {"x-organization-id": self.scope.organization_id, "x-user-id": self.scope.user_id,
                 "x-project-id": self.scope.project_id, "x-station-id": self.station}
        if (len(auth) != 1 or not hmac.compare_digest(auth[0].encode(), ("Bearer " + self.token).encode())
                or any(headers.getlist(k) != [v] for k, v in actor.items())):
            return reply(403)
        if (request.method != "POST" or request.url.query or len(keys) != 1
                or headers.getlist("content-type") != ["application/json"] or "content-encoding" in headers):
            return reply(400)
        data = bytearray()
        async for part in request.stream():
            if len(data) + len(part) > 512:
                return reply(400)
            data.extend(part)
        try:
            values = json.loads(data)
            if not isinstance(values, list) or len(values) != 3 or values[0] != self.media:
                return reply(400)
            call, request_id = Orders._id(values[1]), Orders._id(keys[0])
            if not isinstance(values[2], str) or not re.fullmatch(r"0|[1-9][0-9]{0,18}", values[2]):
                return reply(400)
            slot = int(values[2])
            if slot >= 2**63:
                return reply(400)
        except ValueError:
            return reply(400)
        if self.active is not None:
            return reply(409)
        try:
            task = self.task(call)
            self.active = (self.scope, self.media, self.account, task, slot, request_id)
            await request.app.state.muse_collect(request_id, task, slot)
            return reply(204)
        except Exception:
            # Never echo service errors, credentials, task identifiers or response bodies.
            return reply(409)
        finally:
            self.active = None
