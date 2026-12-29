"""Real MCP middleware, Image store and Muse orders with isolated Studio replies."""
import json
import os
import secrets
from unittest.mock import patch

import httpx


async def exercise(cfg, work, sc, fixture_for):
    assert cfg["url"].startswith("http://127.0.0.1:")
    bearer = secrets.token_hex(32)
    lake, gold = fixture_for("image"), fixture_for("video")
    base, ref = lake.pin.artifact_id, gold.pin.artifact_id
    actor = dict(organization_id=sc.organization_id, user_id=sc.user_id)
    os.environ.update(IMAGE_MCP_BEARER_TOKEN=bearer, IMAGE_ARTIFACT_ROOT=str(work),
                      IMAGE_PROJECT_SERVICE_TOKEN="p"*32, IMAGE_PROJECT_SERVICE_URL="http://127.0.0.1:1",
                      MUSE_IMAGE_CREATION="mcp", MUSE_IMAGE_JOURNAL=str(work / "host.db"),
                      MUSE_IMAGE_TOKEN="m"*32, MUSE_ORIGIN=cfg["url"], MUSE_ACCOUNT="project-account",
                      MUSE_ORG=sc.organization_id, MUSE_USER=sc.user_id, MUSE_PROJECT=sc.project_id,
                      MUSE_IMAGE_STUDIO_ENDPOINT=lake.endpoint, MUSE_IMAGE_IMPORT_TOKEN=lake.token,
                      MUSE_IMAGE_PROJECT_REVISION=sc.revision_id)
    os.environ.pop("MUSE_IMAGE_REFERENCE_LIMIT", None)
    if not cfg["restart"]:
        os.environ["MUSE_IMAGE_REFERENCE_LIMIT"] = "2"
    from src import server, tasks
    from muse_studio import StudioProjectReader
    server.tasks = tasks.TaskStore(work / "image.db")
    calls = []
    replay = cfg["restart"]

    def respond(request):
        calls.append(request.method)
        assert not replay, "replay downloaded source"
        if request.method == "GET":
            return (gold if gold.version in request.url.path else lake).respond(request)
        rpc = json.loads(request.content)
        args = rpc["params"]["arguments"]
        if rpc["params"]["name"] == "project.open":
            body = lake.respond(request).json()
            files = body["result"]["structuredContent"]["manifest"]["files"]
            files.append(dict(path=gold.pin.path, role="image", content_ref=gold.ref))
            return httpx.Response(200, json=body)
        return (gold if gold.version in json.dumps(args) else lake).respond(request)

    def studio(endpoint, token, scope):
        return StudioProjectReader(endpoint, token, scope, transport=httpx.MockTransport(respond))

    headers = {"Authorization": "Bearer " + bearer, "X-Organization-Id": sc.organization_id,
               "X-User-Id": sc.user_id, "Accept": "application/json, text/event-stream"}
    with patch("muse_studio.StudioProjectReader", studio), patch.object(
            server, "authorize", return_value=actor) as auth, server._muse_creation():
        async with server.mcp.session_manager.run(), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server.app), base_url="http://localhost:8000") as client:
            async def invoke(tool, key, **kw):
                args = dict(project_id=sc.project_id, prompt="private lake", idempotency_key=key,
                            engine="muse", model="muse-image-2", **kw)
                rpc = dict(jsonrpc="2.0", id=1, method="tools/call",
                           params=dict(name="image." + tool, arguments=args))
                res = await client.post("/mcp", headers=headers, json=rpc)
                assert res.status_code == 200, res.status_code
                return res.json()["result"]

            assert (await invoke("edit", "missing"))["isError"]
            assert (await invoke("edit", "invalid", source_artifact_id="latest"))["isError"]
            assert (await invoke("create", "over", reference_artifact_ids=[base, ref, base]))["isError"]
            auth.return_value = {}
            assert (await invoke("edit", "denied", source_artifact_id=base))["isError"]
            auth.return_value = actor
            if cfg["restart"]:
                # Without a verified limit, new reference orders stop before Studio.
                assert (await invoke("create", "new-refs", reference_artifact_ids=[ref]))["isError"]
                assert (await invoke("edit", "new-mixed", source_artifact_id=base,
                                     reference_artifact_ids=[ref]))["isError"]
            assert not calls
            for tool, key, fields in [
                    ("edit", "edit", dict(source_artifact_id=base)),
                    ("edit", "edit-ref", dict(source_artifact_id=base, reference_artifact_ids=[ref])),
                    ("create", "refs", dict(reference_artifact_ids=[ref, base]))]:
                result = await invoke(tool, key, **fields)
                assert not result.get("isError"), (key, result.get("structuredContent", {}).get("error"))
                data = result["structuredContent"]
                assert data["status"] == "queued" and data["engine"] == "muse"
                assert not any(v in json.dumps(data) for v in (base, ref, "private lake", bearer))
            count = len(calls)
            alias = await invoke("generate", "refs", reference_images=[ref, base])
            assert alias["structuredContent"]["task_id"] == data["task_id"]
            assert (await invoke("generate", "refs", reference_artifact_ids=[base, ref]))["isError"]
            assert (await invoke("edit", "edit", source_artifact_id=ref))["isError"]
            assert len(calls) == count and calls.count("GET") == (0 if cfg["restart"] else 5)
            if cfg["restart"]:
                replay = False
                fresh = await invoke("edit", "source-only", source_artifact_id=base)
                assert not fresh.get("isError") and fresh["structuredContent"]["status"] == "queued"
                assert calls.count("GET") == 1
            assert all(c.kwargs["require_write"] for c in auth.call_args_list)
