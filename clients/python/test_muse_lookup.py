import json
import unittest
from unittest.mock import AsyncMock, Mock

from muse_lookup import TextIntentReader
from muse_task import TextScope


class TextReaderTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.journal = Mock()
        self.auth = Mock(return_value=True)
        self.reader = TextIntentReader(self.journal, Mock(), scope=TextScope("org", "owner", "project"),
                                       account="account", media="video", token="x"*32, authorized=self.auth)
        self.fields = ["text-v1", "org", "owner", "project", "video", "account", "task"]
        self.headers = [(b"authorization", b"Bearer "+b"x"*32), (b"content-type", b"application/json")]
        self.row = dict(kind="text", purpose="generate", intent={"domain_task_id": "task"})
        self.journal.load.return_value.binding.return_value = self.row

    async def request(self, raw=None, **overrides):
        scope = dict(type="http", path="/internal/muse/text-intent", method="POST",
                     query_string=b"", headers=self.headers)
        scope.update(overrides)
        receive = AsyncMock(return_value=dict(type="http.request", body=raw or json.dumps(self.fields).encode()))
        send = AsyncMock()
        await self.reader(scope, receive, send)
        start, end = [call.args[0] for call in send.call_args_list]
        return start["status"], end["body"]

    async def test_denied_before_lookup(self):
        for changes in (dict(headers=[]), dict(headers=self.headers+self.headers[:1]),
                        dict(query_string=b"key=other"), dict(method="GET"), dict(path="/v1/calls")):
            self.assertEqual(await self.request(**changes), (403, b""))
        for i in range(6):
            wrong = self.fields.copy()
            wrong[i] = "other"
            self.assertEqual(await self.request(json.dumps(wrong).encode()), (403, b""))
        for raw in (b"x"*2049, b"{}", b"[]"):
            self.assertEqual(await self.request(raw), (403, b""))
        self.auth.return_value = False
        self.assertEqual(await self.request(), (403, b""))
        self.journal.load.assert_not_called()

    async def test_revoke_after_read_and_never_downgrade_attachments(self):
        self.auth.side_effect = [True, False]
        self.assertEqual(await self.request(), (403, b""))
        self.auth.side_effect = None
        for kind in ("user_import", "task_output"):
            self.row["kind"] = kind
            self.assertEqual(await self.request(), (403, b""))
        self.row["kind"] = "text"
        status, data = await self.request()
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data), [self.fields, self.row["intent"]])
        self.journal.load.side_effect = ValueError("private failure")
        self.assertEqual(await self.request(), (403, b""))
