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

assert Path(muse_installation.__file__).resolve().parent == client.resolve()

domain = media.upper()
prefix = "MUSE_" + domain + "_"
org, user, project = json.loads(os.getenv("TEST_FRAME_SCOPE", '["org","owner","project"]'))
os.environ.update(MUSE_ORG=org, MUSE_USER=user, MUSE_PROJECT=project, MUSE_ACCOUNT=cfg["account"])
os.environ[domain + "_ARTIFACT_ROOT"] = work
os.environ[domain + "_PROJECT_SERVICE_URL"] = cfg["project_url"]
os.environ[domain + "_PROJECT_SERVICE_TOKEN"] = cfg["project_token"]
os.environ[prefix + "JOURNAL"] = str(Path(work) / "journal.db")


def station_config():
    import re
    endpoint = os.environ["MUSE_TEST_STATION_URL"]
    assert re.fullmatch(r"https://127[.]0[.]0[.]1:[0-9]+", endpoint)
    cert = "-----BEGIN CERTIFICATE-----\n" + os.environ["MUSE_TEST_STATION_CERT"] + "\n-----END CERTIFICATE-----\n"
    ca = Path(work) / (mode + ".pem")
    ca.write_text(cert, encoding="ascii")
    os.environ[domain + "_ARTIFACT_SERVICE_URL"] = endpoint
    os.environ[domain + "_ARTIFACT_SERVICE_TOKEN"] = os.environ["MUSE_TEST_STATION_AUTH"]
    os.environ["IMAGE_PROJECT_CA_FILE" if media == "image" else "VIDEO_ARTIFACT_CA_FILE"] = str(ca)
    return cert


if mode in ("lookup", "input", "frame"):
    import socket

    if mode == "frame" and cfg.get("version"):
        from muse_task import TextScope
        station_config()
        os.environ[prefix+"FRAME_TOKEN"] = cfg["token"]
        reader = muse_installation.image_frame_reader()
        frame, source = reader.journal.select_frame(reader.store, scope=TextScope(org,user,project),
            account=cfg["account"], artifact_id=cfg["version"], read_result=reader.read_result)
        assert frame.sha256 == cfg["digest"] and source["id"] == cfg["call"]
    elif mode == "frame":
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
        owner = dict(user_id=user, organization_id=org)
        params = dict(model="muse-image-2", engine="muse", project_id=project, prompt="source image")
        with patch("src.tasks.uuid.uuid4", return_value=UUID("11111111-1111-4111-8111-111111111111")):
            task = store.create(project, "image-source", "muse", dict(params, channel_authority=owner),
                                params["model"]).task_id
        expected = Orders._intent(task=task, account=cfg["account"], key="image-source",
                                  operation="generate", model=params["model"], parameters=params)
        journal = ProjectJournal(os.environ[prefix+"JOURNAL"])
        journal.prepare(store, scope=TextScope(org,user,project), media="image",
                        account=cfg["account"], expected=expected)
        ref = dict(version_id="11111111-1111-7111-8111-111111111111", artifact_id="image-artifact")
        outputs = [dict(content_ref=ref, sha256=cfg["digest"], write_id="write", upload_id="upload",
                        info=dict(width=2048, height=1152, mime="image/webp", size=961028,
                                  orientation=1, aspect_ratio="16:9", output_count=1))]
        store.sync_muse_history(task, lambda _: ("completed", "muse_registered", outputs))
        with closing(sqlite3.connect(journal.path)) as db, db:
            db.execute("INSERT INTO muse_project_receipts VALUES(?,?,?,?,?,?,?,?)",
                       (org,"image",task,cfg["call"],cfg["account"],"parent-job","succeeded",""))
            db.execute("INSERT INTO muse_project_results VALUES(?,?,?)", (cfg["call"],0,cfg["digest"]))
            db.execute("""INSERT INTO muse_uploads(call_id,slot,write_id,upload,artifact,version,ref)
                          VALUES(?,?,?,?,?,?,?)""", (cfg["call"],0,"write","upload",ref["artifact_id"],
                                                    ref["version_id"],json.dumps(ref)))
        # No live Station. The domain result and rating checks remain in place.
        src.order_media.verify_original = lambda *args: args[-1]["content_ref"]
        reader = muse_installation.image_frame_reader()
        from src.content_rating import ContentRatingStore
        ratings = ContentRatingStore(store.db_path, domain="image")
        identity = dict(version_id="vfa1_" + ref["version_id"], project_id=project, actor_user_id=user)
        connect = sqlite3.connect
        opens = []
        def readonly(database, *args, **kwargs):
            assert kwargs.get("uri") and str(database).endswith("?mode=ro"), "frame reader opened writable database"
            opens.append(database)
            return connect(database, *args, **kwargs)
        with patch("sqlite3.connect", readonly):
            reader.read_result(task, 0)
        assert len(opens) >= 4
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
    else:
        os.environ[prefix + "LOOKUP_TOKEN"] = cfg["token"]

    async def listen():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            server = muse_installation.private_server(media, mode, sock.getsockname()[1])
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
    import logging
    logging.getLogger("httpx").setLevel(logging.WARNING)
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
assert cfg["origin"].startswith("https://127.0.0.1:" if os.getenv("MUSE_ORDER_CA_FILE") else "http://127.0.0.1:")
os.environ[prefix + "TOKEN"] = cfg["token"]
os.environ["MUSE_ORIGIN"] = cfg["origin"]
owner = dict(organization_id=org, user_id=user)
store = server.tasks
args = dict(model="muse-" + media + "-2", prompt="private lake", project_id=project,
            idempotency_key=cfg.get("idem","my-task"), aspect_ratio="16:9")
args["engine" if media == "image" else "route"] = "muse"
if media == "video":
    args["duration_seconds"] = 5


def call(**changes):
    return asyncio.run(server.mcp.call_tool(media + ".create", dict(args, **changes)))


def allowed(sc, domain, account, key, model, digest):
    return ((sc.organization_id, sc.user_id, sc.project_id) == (org, user, project)
            and media == domain and account == cfg["account"]
            and model == args["model"] and key == args["idempotency_key"] and len(digest) == 64)


def collect_slot(scope, task, account, data):
    import httpx
    from muse_installation import collect_original
    from muse_project import ProjectMismatch
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "channel/testdata"))
    from station import check_registration

    assert not os.getenv("MUSE_TEST_STATION_URL")

    def allowed(*args):
        return args == (scope, media, account, task, 0)

    def reject(req):
        raise AssertionError("unauthorized upload")

    endpoint = "https://station.invalid"
    os.environ[domain + "_ARTIFACT_SERVICE_URL"] = endpoint
    os.environ[domain + "_ARTIFACT_SERVICE_TOKEN"] = "fixture"
    for url, key in [("https://other.invalid", "fixture"), (endpoint, cfg["token"])]:
        with httpx.Client(base_url=url, headers={"Authorization": "Bearer " + key},
                          transport=httpx.MockTransport(reject)) as client:
            try:
                collect_original(media, task, 0, station=client, allowed=allowed)
            except ProjectMismatch as exc:
                assert str(exc) == "invalid_collection_binding"
            else:
                raise AssertionError("wrong Station accepted")

    decisions = iter([True, False])
    with httpx.Client(base_url=endpoint, headers={"Authorization": "Bearer fixture"},
                      transport=httpx.MockTransport(reject)) as client:
        for slot, policy in [(0, lambda *args: False), (1, allowed), (0, lambda *args: next(decisions))]:
            try:
                collect_original(media, task, slot, station=client, allowed=policy)
            except ProjectMismatch as exc:
                assert str(exc) == "archive_authorization_required"
            else:
                raise AssertionError("unauthorized collection")

    from contextlib import nullcontext
    from unittest.mock import patch
    from uuid import uuid4

    async def notify(client):
        client.headers["Authorization"] = "Bearer fixture"
        headers = {k: v[0] for k,v in json.loads(cfg["headers"]).items()
                   if k.lower().startswith("x-") or k.lower() in ("authorization","content-type")}
        path = "/internal/muse/collect"
        payload = json.loads(cfg["payload"])
        assert payload[0] == media and payload[2] == "0"
        with patch.dict(os.environ, {prefix+"COLLECT_TOKEN":cfg["secret"], "MUSE_STATION":"station"}), patch(
                "muse_collection._station", return_value=nullcontext(client)) as factory:
            async with server._muse_collection(server.app), httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=server.app), base_url="http://127.0.0.1") as api:
                async def check(status, body=payload, fields=headers):
                    res = await api.post(path, json=body, headers=fields)
                    assert res.status_code == status and not res.content, (res.status_code,status)
                    assert res.headers["cache-control"] == "no-store"
                for field in ("X-Forwarded-For", "Forwarded", "X-Real-IP"):
                    await check(403, fields=headers | {field: "127.0.0.1"})
                async with httpx.AsyncClient(transport=httpx.ASGITransport(
                        app=server.app, client=("192.0.2.1", 1234)), base_url="http://127.0.0.1") as external:
                    denied = await external.post(path, json=payload, headers=headers)
                    assert denied.status_code == 403 and not denied.content
                await check(403, fields=headers | {"Authorization":"Bearer " + cfg["token"]})
                await check(403, fields=headers | {"X-User-Id":"other"})
                await check(403, fields=list(headers.items())+[("X-User-Id",user)])
                await check(400, ["other",payload[1],"0"])
                await check(409, [media,"absent","0"])
                factory.assert_not_called()
                await check(204)
                await check(409)
                factory.assert_called_once_with(media)
        saved = json.loads((Path(work)/(media+"0.json")).read_text())
        return {k:saved[k] for k in ("store_id","artifact_id","version_id")}

    async def schedule(client):
        request = str(uuid4())
        client.headers["Authorization"] = "Bearer fixture"
        assert not hasattr(server.app.state, "muse_collect")
        async with server._muse_collection(server.app):
            assert not hasattr(server.app.state, "muse_collect")
        policy = lambda *args: args == (scope, media, account, task, 0, request)
        with patch.object(server.mcp, "muse_collection_policy", policy, create=True), patch(
                "muse_collection._station", return_value=nullcontext(client)) as factory:
            async with server._muse_collection(server.app):
                dispatch = server.app.state.muse_collect
                try:
                    await dispatch(request, task, 1)
                except ProjectMismatch as exc:
                    assert str(exc) == "archive_authorization_required"
                else:
                    raise AssertionError("wrong slot accepted")
                factory.assert_not_called()
                try:
                    return await dispatch(request, task, 0)
                finally:
                    try:
                        await dispatch(request, task, 0)
                    except ProjectMismatch as exc:
                        assert str(exc) == "unknown_order_or_replayed_request"
                    else:
                        raise AssertionError("request replayed")
                    factory.assert_called_once_with(media)

    def collect(client):
        try:
            return asyncio.run(notify(client) if "secret" in cfg else schedule(client))
        finally:
            assert not hasattr(server.app.state, "muse_collect")

    check_registration(Path(work), store, scope, task, media, account, data, 0, 1,
                       journal_name="journal.db", collect=collect)


def register_video():
    from hashlib import sha256
    from unittest.mock import patch
    import httpx
    from app import film_archive
    from muse_journal import ProjectJournal
    from muse_task import TextScope

    assert media == "video" and not os.getenv("MUSE_TEST_STATION_URL")
    task, account = cfg["task"], cfg["account"]
    scope = TextScope(org, user, project)
    identity = dict(scope=scope, account=account, task=task)
    journal = ProjectJournal(os.environ[prefix+"JOURNAL"])
    fixtures = Path(os.environ["MUSE_LOCAL_FIXTURES"])
    data = (fixtures / "V4-iceland-original.mp4").read_bytes()
    if mode == "register":
        collect_slot(scope, task, account, data)
        if "frame" in cfg:
            review = journal.compare_first_frame(store, **identity, source=(fixtures / "I5-iceland.webp").read_bytes(),
                                                 video=data, authorize=lambda s,m,t: (s,m,t) == (scope,media,task))
            print("First frame SSIM", review["ssim"], file=sys.stderr)
        print(json.dumps(store.get(task).artifact_id))
        return
    station = json.loads((Path(work) / "video0.json").read_text())
    fixed = "vfa1_" + station["version_id"]

    def resolve(req):
        assert req.method == "POST" and str(req.url) == "https://station.invalid/v2/artifacts/media/resolve"
        assert json.loads(req.content) == dict(project_id=project, artifact_id=fixed)
        assert req.headers["X-User-Id"] == user and req.headers["X-Organization-Id"] == org
        return httpx.Response(200, json=dict(station, size=len(data), sha256=sha256(data).hexdigest(),
                                             organization_id=org, created_by=user))

    def read():
        return asyncio.run(server.mcp.call_tool("video.result", dict(task_id=task)))

    os.environ.update(VIDEO_ARTIFACT_SERVICE_TOKEN="fixture", VIDEO_ARTIFACT_SERVICE_URL="https://station.invalid")
    with patch.object(film_archive, "_client", side_effect=lambda: httpx.Client(transport=httpx.MockTransport(resolve))):
        server.CALLER.set(dict(owner, user_id="other"))
        denied = read()
        assert denied.is_error and fixed not in str(denied.structured_content)
        server.CALLER.set(owner)
        status = asyncio.run(server.mcp.call_tool("video.status", dict(project_id=project, idempotency_key="my-task")))
        assert not status.is_error and status.structured_content["task_id"] == task
        assert status.structured_content["status"] == "succeeded"
        reply = read()
        assert not reply.is_error, reply.structured_content.get("error", {}).get("code")
        body = reply.structured_content
        assert body["task_id"] == task and body["artifact_id"] == fixed
        assert body["media"]["sha256"] == sha256(data).hexdigest()
        assert not any(v in json.dumps(body) for v in (account, cfg["token"], "content_ref", "private lake"))
    print(json.dumps(fixed))


async def managed_station():
    import socket
    import uvicorn

    cert = station_config()
    if mode == "station-result":
        task = cfg["task"]
        reply = await server.mcp.call_tool(media + ".result", dict(task_id=task))
        assert not reply.is_error, reply.structured_content.get("error", {}).get("code")
        body = reply.structured_content
        assert body["task_id"] == task and body["project_id"] == project
        assert body["artifact_id"] == store.get(task).artifact_id and body["artifact_id"].startswith("vfa1_")
        if media == "video":
            assert (body["media"]["duration_ms"], body["media"]["frames"]) == (5000,120)
        else:
            assert (body["width"], body["height"]) == (2048,1152)
        if os.getenv("MUSE_TEST_ATOMIC") == "1":
            sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "channel/testdata"))
            from atomic_collection import collect
            from muse_task import TextScope
            collect(Path(work), TextScope(org, user, project), media, body, [body["artifact_id"]],
                    cert, "44444444-4444-7444-8444-444444444444")
            name = "image-0.webp" if media == "image" else "video.mp4"
            original = "I5-iceland.webp" if media == "image" else "V4-iceland-original.mp4"
            assert (Path(work) / "atomic" / name).read_bytes() == (
                Path(os.environ["MUSE_LOCAL_FIXTURES"]) / original).read_bytes()
            if media == "video":
                assert (Path(work) / "muted-rejected").exists()
        print(json.dumps(body["artifact_id"]))
        return

    os.environ.update(MUSE_STATION="station")
    os.environ[prefix+"COLLECT_TOKEN"] = cfg["secret"]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        config = uvicorn.Config(server.app, host="127.0.0.1", port=sock.getsockname()[1],
                                proxy_headers=False, access_log=False, log_level="error", lifespan="off", ws="none")
        http = uvicorn.Server(config)
        async with server._muse_collection(server.app):
            running = asyncio.create_task(http.serve(sockets=[sock]))
            while not http.started:
                if running.done():
                    await running
                    raise RuntimeError("notification service unavailable")
                await asyncio.sleep(0.01)
            print("http://127.0.0.1:" + str(sock.getsockname()[1]), flush=True)
            await asyncio.to_thread(sys.stdin.readline)
            http.should_exit = True
            await running


async def authenticated_create():
    import httpx
    import secrets
    from unittest.mock import patch
    bearer = secrets.token_hex(32)
    env = {domain + "_MCP_BEARER_TOKEN": bearer, prefix + "CREATION": "mcp"}
    headers = {"Authorization": "Bearer " + bearer, "X-Organization-Id": org,
               "X-User-Id": user, "Accept": "application/json, text/event-stream"}
    with patch.dict(os.environ, env), server._muse_creation():
        # Recovery exercises only status requests, including the project service.
        if mode != "skill-read":
            assert (await server.mcp.call_tool(media + ".create", args)).is_error
        async with server.mcp.session_manager.run(), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server.app), base_url="http://localhost:8000") as client:
            async def invoke(tool, identity=headers, **changes):
                rpc = dict(jsonrpc="2.0", id=1, method="tools/call",
                           params=dict(name=media + "." + tool, arguments=dict(args, **changes)))
                response = await client.post("/mcp", headers=identity, json=rpc)
                if response.status_code in (401, 403):
                    assert identity != headers
                    return {"isError": True}
                assert response.status_code == 200, response.status_code
                return response.json()["result"]
            if mode in ("skill-create", "skill-read"):
                from atomic_create import exercise
                return await exercise(client, headers, media, args, Path(work), mode)
            for invalid in (dict(headers, Authorization="Bearer invalid"),
                            dict(headers, **{"X-User-Id":"other"}),
                            [*headers.items(), ("X-Organization-Id", org)]):
                assert (await invoke("create", invalid))["isError"]
            assert (await invoke("create", approved=True))["isError"]
            result = await invoke("create")
            assert not result.get("isError"), result.get("structuredContent", {}).get("error", {}).get("code")
            data = result["structuredContent"]
            assert data["status"] == "queued" and data["project_id"] == project
            assert not any(v in json.dumps(data) for v in (cfg["account"], args["prompt"], cfg["token"], bearer))
            alias = await invoke("generate")
            assert alias["structuredContent"]["task_id"] == data["task_id"]
            assert (await invoke("create", prompt="changed"))["isError"]
            return data["task_id"]


caller = server.CALLER.set(owner)
try:
    if mode in ("station-result","notify"):
        asyncio.run(managed_station())
        sys.exit()
    if mode == "register" and media == "image":
        from muse_task import TextScope
        collect_slot(TextScope(org, user, project), cfg["task"], cfg["account"],
                     (Path(os.environ["MUSE_LOCAL_FIXTURES"]) / "I5-iceland.webp").read_bytes())
        print(json.dumps(store.get(cfg["task"]).artifact_id))
        sys.exit()
    if mode in ("register", "result"):
        register_video()
        sys.exit()
    from unittest.mock import patch
    with server._muse_creation():
        assert call().is_error
    if "frame" in cfg:
        version = cfg.get("version") or "vfa1_11111111-1111-7111-8111-111111111111"
        ref = dict(artifact_id=version, purpose="first_frame")
        args["references"] = dict(images=[ref])
        if mode != "skill-read":
            with patch.object(server.mcp, "muse_execution_policy", allowed, create=True), server._muse_creation():
                assert call().is_error
        os.environ.update(MUSE_IMAGE_FRAME_ORIGIN=cfg["frame"], MUSE_IMAGE_FRAME_TOKEN=cfg["frame_token"])
    if mode in ("skill-create", "skill-read") or os.getenv("MUSE_TEST_MCP_HTTP") == "1":
        task = asyncio.run(authenticated_create())
        assert not hasattr(server.mcp, "muse_host") and not hasattr(server.mcp, "muse_execution_policy")
        assert call().is_error
        print(json.dumps(task))
        sys.exit()
    with patch.object(server.mcp, "muse_execution_policy", allowed, create=True), server._muse_creation():
        host = server.mcp.muse_host
        with patch.object(server.mcp, "muse_execution_policy", None):
            assert call().is_error
        if "frame" in cfg:
            assert call(references=dict(images=[ref, ref])).is_error
            assert call(references=dict(images=[dict(ref, purpose="last_frame")])).is_error
            assert call(references=dict(images=[dict(ref, artifact_id=version[:-1]+("2" if version[-1] != "2" else "3"))])).is_error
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
    assert not hasattr(server.mcp, "muse_host")
    assert not host.allowed(host.scope, media, cfg["account"], args["idempotency_key"], args["model"], "a"*64)
    assert call().is_error
    print(json.dumps(task))
finally:
    server.CALLER.reset(caller)
