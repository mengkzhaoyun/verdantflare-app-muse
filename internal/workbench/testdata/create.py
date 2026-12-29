"""Local MCP tool boundary and independent journal lookup. No remote browser."""
import asyncio
import json
import os
from pathlib import Path
import site
import sys
from unittest.mock import patch

if os.getenv("MUSE_TEST_DEPS"):
    site.addsitedir(os.environ["MUSE_TEST_DEPS"])
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core/testdata"))
from stored import stores
from muse_managed import ManagedTextHost

media, work, mode = sys.argv[1:]
cfg = json.loads(sys.stdin.readline())
store, journal, scope = stores(media, Path(work))
if mode == "lookup":
    import socket
    import uvicorn
    from muse_lookup import TextIntentReader

    def allowed(sc, domain, account, task):
        return (sc, domain, account) == (scope, media, cfg["account"])

    reader = TextIntentReader(journal, store, scope=scope, media=media, authorized=allowed, **cfg)

    async def listen():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            server = uvicorn.Server(uvicorn.Config(reader, access_log=False, lifespan="off",
                                                    log_level="error", proxy_headers=False))
            running = asyncio.create_task(server.serve(sockets=[sock]))
            while not server.started:
                if running.done():
                    await running
                    raise RuntimeError("lookup unavailable")
                await asyncio.sleep(0.01)
            print("http://127.0.0.1:" + str(sock.getsockname()[1]), flush=True)
            await asyncio.to_thread(sys.stdin.readline)
            server.should_exit = True
            await running

    asyncio.run(listen())
    sys.exit()

if media == "image":
    from src import server
else:
    from app import server
assert cfg["origin"].startswith("http://127.0.0.1:")
owner = dict(organization_id="org", user_id="owner")
args = dict(model="muse-" + media + "-2", prompt="private lake", project_id="project",
            idempotency_key="my-task", aspect_ratio="16:9")
args["engine" if media == "image" else "route"] = "muse"
if media == "video":
    args["duration_seconds"] = 5


def call(**changes):
    return asyncio.run(server.mcp.call_tool(media + ".create", dict(args, **changes)))


def allowed(sc, domain, account, key, model, digest):
    return (sc == scope and media == domain and account == cfg["account"]
            and model == args["model"] and key == "my-task" and len(digest) == 64)


with patch.object(server, "tasks", store), patch.object(server, "authorize", return_value=owner) as auth:
    assert call().is_error
    server.mcp.muse_host = ManagedTextHost(journal, scope=scope, media=media, allowed=allowed, **cfg)
    assert call(channel_account_id="other").is_error
    assert call(idempotency_key="denied").is_error
    auth.return_value = dict(owner, user_id="other")
    assert call().is_error
    auth.return_value = owner
    result = call()
    assert not result.is_error, result.structured_content.get("error", {}).get("code")
    data = result.structured_content
    assert data["status"] == "queued" and data["project_id"] == scope.project_id
    assert not any(v in json.dumps(data) for v in (cfg["account"], args["prompt"], cfg["token"]))
    assert auth.call_args.kwargs == {"require_write": True}
    assert call(prompt="changed").is_error
    task = data["task_id"]
    alias = asyncio.run(server.mcp.call_tool(media + ".generate", args))
    assert not alias.is_error and alias.structured_content["task_id"] == task
    assert call(aspect_ratio="invalid").is_error
    assert call(project_id="wrong").is_error
    assert call(resolution="4k").is_error
    assert call(idempotency_key="").is_error
    assert call(prompt="").is_error
    if media == "image":
        assert store.try_claim_task(task) == "skipped"
        assert store.get(task).phase == "muse_queued"
    else:
        assert store.get(task).runtime_stage == "muse_queued"
    print(json.dumps(task))
