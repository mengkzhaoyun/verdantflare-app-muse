"""The Studio bearer has already been authenticated by each domain middleware."""
import asyncio
from contextvars import ContextVar, copy_context
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from muse_execution import Execution, installed_creation
from muse_task import TextScope


class Headers(dict):
    def getlist(self, key):
        return [self[key]] if key in self else []


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.actor = dict(organization_id="org", user_id="owner")
        self.caller = ContextVar("actor", default=self.actor)
        self.policy = Execution("video", self.caller)
        self.args = (TextScope("org", "owner", "proj"), "video", "account", "key", "muse-video-2", "a"*64)

    def request(self, key="key", name="video.create"):
        args = dict(route="muse", project_id="proj", model="muse-video-2", idempotency_key=key)
        rpc = dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name=name, arguments=args))
        headers = Headers({"Authorization":"Bearer fixture", "X-Organization-Id":"org", "X-User-Id":"owner"})
        return SimpleNamespace(method="POST", url=SimpleNamespace(path="/mcp"),
                               headers=headers, json=AsyncMock(return_value=rpc))

    async def test_parallel_requests_pin_separate_inputs(self):
        async def submit(key, digest):
            async def execute(request):
                args = (*self.args[:3], key, self.args[4], digest)
                self.assertTrue(await asyncio.to_thread(self.policy, *args))
                self.assertFalse(self.policy(*args[:-1], "f"*64))
                self.assertFalse(self.policy(*args[:2], "other", *args[3:]))
                self.assertFalse(self.policy(*args[:3], "other", *args[4:]))
                await asyncio.sleep(0)
                self.assertTrue(self.policy(*args))
                return copy_context(), args
            ctx, args = await self.policy.dispatch(self.request(key), self.actor, execute)
            self.assertFalse(ctx.run(self.policy, *args))
            self.assertFalse(self.policy(*args))
        await asyncio.gather(submit("key", "a"*64), submit("second", "b"*64))

    async def test_no_authority_for_non_creation_or_bridge(self):
        async def denied(request):
            self.assertFalse(self.policy(*self.args))
        for name in ("video.budget", "video.status", "video.preflight", "image.create"):
            await self.policy.dispatch(self.request(name=name), self.actor, denied)
        for field in ("tela_bridge", "refvsr_bridge"):
            await self.policy.dispatch(self.request(), dict(self.actor, **{field:True}), denied)
        for field in ("Authorization", "X-User-Id", "X-Organization-Id"):
            request = self.request()
            del request.headers[field]
            await self.policy.dispatch(request, self.actor, denied)

    async def test_exception_revokes_copied_context(self):
        captured = []
        async def execute(request):
            self.assertTrue(self.policy(*self.args))
            captured.append(copy_context())
            raise RuntimeError("interrupted")
        with self.assertRaises(RuntimeError):
            await self.policy.dispatch(self.request(), self.actor, execute)
        self.assertFalse(captured[0].run(self.policy, *self.args))
        self.assertIsNone(self.policy.current.get())

    def test_install_requires_explicit_mode_and_service_identity(self):
        for mode, tokens in (("enabled", ["token"]), ("mcp", [])):
            with patch.dict("os.environ", MUSE_VIDEO_CREATION=mode), self.assertRaises(ValueError):
                with installed_creation(SimpleNamespace(), "video", self.caller, tokens):
                    self.fail("unbound installation")
