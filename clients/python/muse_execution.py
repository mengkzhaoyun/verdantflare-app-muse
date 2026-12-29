"""Request-scoped MCP execution. Pricing and consent stay at the invoking entry point."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import os
import re
from threading import Lock

from muse_installation import creation_session


class Execution:
    def __init__(self, media, caller):
        self.media = media
        self.caller = caller
        self.current = ContextVar("muse_execution", default=None)

    async def dispatch(self, request, actor, next_handler):
        # The domain middleware supplies actor only after bearer validation.
        if (not isinstance(actor, dict) or actor.get("tela_bridge") or actor.get("refvsr_bridge")
                or request.method != "POST" or request.url.path.rstrip("/") not in
                ("/mcp", "/" + self.media + "/mcp", "/" + self.media)
                or any(len(request.headers.getlist(k)) != 1 for k in
                       ("Authorization", "X-Organization-Id", "X-User-Id"))):
            return await next_handler(request)
        try:
            rpc = await request.json()
        except ValueError:
            rpc = None
        params = rpc.get("params") if isinstance(rpc, dict) and rpc.get("method") == "tools/call" else None
        tools = (self.media + ".create", self.media + ".generate")
        if self.media == "image":
            tools += ("image.edit",)
        if not isinstance(params, dict) or rpc.get("jsonrpc") != "2.0" or rpc.get("id") is None or params.get("name") not in tools:
            return await next_handler(request)
        args = params.get("arguments")
        selector = "engine" if self.media == "image" else "route"
        if not isinstance(args, dict) or args.get(selector) != "muse":
            return await next_handler(request)
        if (actor.get("organization_id") != request.headers["X-Organization-Id"]
                or actor.get("user_id") != request.headers["X-User-Id"]):
            return await next_handler(request)
        binding = (actor.get("organization_id"), actor.get("user_id"), args.get("project_id"),
                   self.media, args.get("idempotency_key"), args.get("model"))
        state = {"binding": binding, "lock": Lock(), "active": True}
        if self.media == "image" and (params["name"] == "image.edit") == ("source_artifact_id" in args):
            state["image_args"] = deepcopy(args)
        token = self.current.set(state)
        try:
            return await next_handler(request)
        finally:
            with state["lock"]:
                state["active"] = False
            self.current.reset(token)

    def image_request(self, scope, arguments):
        state, actor = self.current.get(), self.caller.get()
        if (not state or not isinstance(actor, dict) or actor.get("organization_id") != scope.organization_id
                or actor.get("user_id") != scope.user_id or state["binding"][:4] != (
                    scope.organization_id, scope.user_id, scope.project_id, "image")):
            return False
        with state["lock"]:
            return state["active"] and state.get("image_args") == arguments

    def __call__(self, scope, media, account, key, model, digest):
        state = self.current.get()
        actor = self.caller.get()
        if (state is None or not isinstance(actor, dict)
                or actor.get("organization_id") != scope.organization_id or actor.get("user_id") != scope.user_id
                or state["binding"] != (scope.organization_id, scope.user_id, scope.project_id, media, key, model)
                or not re.fullmatch("[0-9a-f]{64}", digest)):
            return False
        with state["lock"]:
            return state["active"] and state.setdefault("intent", (account, digest)) == (account, digest)


@contextmanager
def installed_creation(mcp, media, caller, tokens):
    if (os.environ.get("MUSE_" + media.upper() + "_CREATION") != "mcp" or not tokens
            or getattr(mcp, "muse_execution_policy", None) is not None):
        raise ValueError("invalid_muse_execution_binding")
    policy = Execution(media, caller)
    mcp.muse_execution_policy = policy
    try:
        with creation_session(mcp, media, tokens):
            mcp.muse_execution_dispatch = policy.dispatch
            try:
                yield
            finally:
                del mcp.muse_execution_dispatch
    finally:
        del mcp.muse_execution_policy
