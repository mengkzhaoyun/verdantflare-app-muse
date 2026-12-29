"""Local MCP tool boundary and independent journal lookup. No remote browser."""
import asyncio
import json
import os
from pathlib import Path
import site
import sys

if os.getenv("MUSE_TEST_DEPS"):
    site.addsitedir(os.environ["MUSE_TEST_DEPS"])
media, work, mode = sys.argv[1:]
cfg = json.loads(sys.stdin.readline())
assert media in ("image", "video") and cfg["project_url"].startswith("http://127.0.0.1:")
checkout = Path(os.environ["MUSE_DOMAIN_CHECKOUT"])
service = checkout / ("verdantflare-app-" + media) / "services" / (media + "-mcp-server")
client = Path(__file__).resolve().parents[3] / "clients/python"
if os.getenv("MUSE_TEST_CLIENT_ROOT"):
    client = Path(os.environ["MUSE_TEST_CLIENT_ROOT"]) / media
sys.path[:0] = [str(service), str(client)]
import muse_installation
from muse_installation import image_reader, video_reader, text_host

assert Path(muse_installation.__file__).resolve().parent == client.resolve()

domain = media.upper()
prefix = "MUSE_" + domain + "_"
os.environ.update(MUSE_ORG="org", MUSE_USER="owner", MUSE_PROJECT="project", MUSE_ACCOUNT=cfg["account"])
os.environ[domain + "_ARTIFACT_ROOT"] = work
os.environ[domain + "_PROJECT_SERVICE_URL"] = cfg["project_url"]
os.environ[domain + "_PROJECT_SERVICE_TOKEN"] = cfg["project_token"]
os.environ[prefix + "JOURNAL"] = str(Path(work) / "journal.db")
if mode in ("lookup", "input"):
    import socket
    import uvicorn

    if mode == "input":
        os.environ[prefix + "INPUT_TOKEN"] = cfg["token"]
        reader = muse_installation.image_input_reader() if media == "image" else muse_installation.video_input_reader()
    else:
        os.environ[prefix + "LOOKUP_TOKEN"] = cfg["token"]
        reader = image_reader() if media == "image" else video_reader()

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
if mode == "cancel":
    task = cfg["task"]
    if media == "image":
        server.tasks.update_status(task, "canceled")
    else:
        server.tasks.update(server.tasks.get(task), status="cancelled")
    print("true")
    sys.exit()
assert cfg["origin"].startswith("http://127.0.0.1:")
os.environ[prefix + "TOKEN"] = cfg["token"]
os.environ["MUSE_ORIGIN"] = cfg["origin"]
owner = dict(organization_id="org", user_id="owner")
store = server.tasks
args = dict(model="muse-" + media + "-2", prompt="private lake", project_id="project",
            idempotency_key="my-task", aspect_ratio="16:9")
args["engine" if media == "image" else "route"] = "muse"
if media == "video":
    args["duration_seconds"] = 5


def call(**changes):
    return asyncio.run(server.mcp.call_tool(media + ".create", dict(args, **changes)))


def allowed(sc, domain, account, key, model, digest):
    return ((sc.organization_id, sc.user_id, sc.project_id) == ("org", "owner", "project")
            and media == domain and account == cfg["account"]
            and model == args["model"] and key == "my-task" and len(digest) == 64)


caller = server.CALLER.set(owner)
try:
    assert call().is_error
    server.mcp.muse_host = text_host(media, allowed=allowed)
    assert call(channel_account_id="other").is_error
    assert call(idempotency_key="denied").is_error
    server.CALLER.set(dict(owner, user_id="other"))
    assert call().is_error
    server.CALLER.set(owner)
    result = call()
    assert not result.is_error, result.structured_content.get("error", {}).get("code")
    data = result.structured_content
    assert data["status"] == "queued" and data["project_id"] == args["project_id"]
    assert not any(v in json.dumps(data) for v in (cfg["account"], args["prompt"], cfg["token"]))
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
finally:
    server.CALLER.reset(caller)
