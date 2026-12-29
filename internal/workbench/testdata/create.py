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
if mode in ("lookup", "input", "frame"):
    import socket
    import uvicorn

    if mode == "frame":
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch
        from uuid import UUID
        from src.tasks import TaskStore, TaskNotFound
        from muse_journal import ProjectJournal
        from muse_task import TextScope
        from muse_orders import Orders
        import src.order_media

        os.environ[prefix+"FRAME_TOKEN"] = cfg["token"]
        store = TaskStore.from_environment()
        owner = dict(user_id="owner", organization_id="org")
        params = dict(model="muse-image-2", engine="muse", project_id="project", prompt="source image")
        with patch("src.tasks.uuid.uuid4", return_value=UUID("11111111-1111-4111-8111-111111111111")):
            task = store.create("project", "image-source", "muse", dict(params, channel_authority=owner),
                                params["model"]).task_id
        expected = Orders._intent(task=task, account=cfg["account"], key="image-source",
                                  operation="generate", model=params["model"], parameters=params)
        journal = ProjectJournal(os.environ[prefix+"JOURNAL"])
        journal.prepare(store, scope=TextScope("org","owner","project"), media="image",
                        account=cfg["account"], expected=expected)
        ref = dict(version_id="11111111-1111-7111-8111-111111111111", artifact_id="image-artifact")
        outputs = [dict(content_ref=ref, sha256=cfg["digest"], write_id="write", upload_id="upload",
                        info=dict(width=2048, height=1152, mime="image/webp", size=961028,
                                  orientation=1, aspect_ratio="16:9", output_count=1))]
        store.sync_muse_history(task, lambda _: ("completed", "muse_registered", outputs))
        with closing(sqlite3.connect(journal.path)) as db, db:
            db.execute("INSERT INTO muse_project_receipts VALUES(?,?,?,?,?,?,?,?)",
                       ("org","image",task,cfg["call"],cfg["account"],"parent-job","succeeded",""))
            db.execute("INSERT INTO muse_project_results VALUES(?,?,?)", (cfg["call"],0,cfg["digest"]))
            db.execute("""INSERT INTO muse_uploads(call_id,slot,write_id,upload,artifact,version,ref)
                          VALUES(?,?,?,?,?,?,?)""", (cfg["call"],0,"write","upload",ref["artifact_id"],
                                                    ref["version_id"],json.dumps(ref)))
        # No live Station. The domain result and rating checks remain in place.
        src.order_media.verify_original = lambda *args: args[-1]["content_ref"]
        reader = muse_installation.image_frame_reader()
        from src.content_rating import ContentRatingStore
        ratings = ContentRatingStore(store.db_path, domain="image")
        identity = dict(version_id="vfa1_" + ref["version_id"], project_id="project", actor_user_id="owner")
        reader.read_result(task, 0)
        ratings.mark_rating(**identity)
        try:
            reader.read_result(task, 0)
        except TaskNotFound as exc:
            assert str(exc) == "output_not_found", exc
        else:
            raise AssertionError("restricted image was readable")
        ratings.clear_rating(**identity)
        reader.read_result(task, 0)
    elif mode == "input":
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
    if "frame" in cfg:
        version = "vfa1_11111111-1111-7111-8111-111111111111"
        resolve = muse_installation.frame_selector(cfg["frame"], cfg["frame_token"])
        ref = dict(artifact_id=version, purpose="first_frame")
        args["references"] = dict(images=[ref])
        assert call().is_error
        server.mcp.muse_host = text_host(media, allowed=allowed, select_frame=resolve)
        assert call(references=dict(images=[ref, ref])).is_error
        assert call(references=dict(images=[dict(ref, purpose="last_frame")])).is_error
        assert call(references=dict(images=[dict(ref, artifact_id=version[:-1]+"2")])).is_error
        assert call(references=dict(images=[dict(ref, sha256=cfg["frame"])])).is_error
        assert call(image_output=dict(slot=0)).is_error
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
