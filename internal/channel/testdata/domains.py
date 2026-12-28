"""Runs under TestDomainLoopback. No live provider or Station client."""
import asyncio
from atomic_history import check_local_history
import json
import os
from pathlib import Path
import site
import sys
from unittest.mock import patch
from urllib.parse import urlparse

cfg = json.load(sys.stdin)
assert urlparse(cfg["url"]).hostname in {"127.0.0.1", "::1"}
if os.getenv("MUSE_TEST_DEPS"):
    site.addsitedir(os.environ["MUSE_TEST_DEPS"])
root = Path(cfg["root"])
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "clients/python"))
for domain in ("image", "video"):
    sys.path.insert(0, str(root / ("verdantflare-app-" + domain) / "services" / (domain + "-mcp-server")))

import httpx
import jsonschema
from muse_orders import Orders
from muse_image import ImageOriginal
from muse_journal import ProjectJournal
from muse_project import ProjectMismatch
from muse_task import TextScope
from src.tasks import TaskStore as ImageTasks
from app.tasks import TaskStore as VideoTasks
from src import muse as image, server as images
from app import muse as video, server as videos

schema = json.loads((root / "docs/design/contracts/v1/mcp-budget-response.schema.json").read_text(encoding="utf8"))


class LoseReply(httpx.HTTPTransport):
    """Simulate a committed POST whose response never reached the caller."""
    posts = 0

    def handle_request(self, request):
        if request.method == "POST":
            self.posts += 1
            assert b"private" not in request.content
            assert b"points" not in request.content and b"budget" not in request.content
            response = super().handle_request(request)
            response.close()
            if self.posts == 1:
                assert response.status_code == 200
                if self.fault == "proxy":
                    return httpx.Response(503, text="gateway temporarily unavailable")
                if self.fault == "gzip":
                    return httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=b"broken")
            raise httpx.ReadTimeout("lost response")
        return super().handle_request(request)


def check(domain, field, adapter, server, sample):
    model = "muse-" + domain + "-2"
    args = dict(project_id="p", prompt="private", model=model, **{field: "muse"})
    work = Path(cfg["work"])
    store = ImageTasks(work / "images.db") if domain == "image" else VideoTasks(work)
    journal = ProjectJournal(work / "host.db")
    scope = TextScope("org", "u", "p")
    key = "intent-" + domain
    other = "video" if domain == "image" else "image"
    auth = {"Authorization": "Bearer " + cfg["tokens"][domain]}
    transport = LoseReply(trust_env=False)
    transport.fault = cfg["fault"]
    with httpx.Client(base_url=cfg["url"], headers=auth, transport=transport, trust_env=False) as client:
        orders = Orders(client, domain)
        if cfg["phase"] == "queue":
            with patch.object(server, "authorize", return_value={"organization_id": "org", "user_id": "u"}):
                call = server.mcp.call_tool
                tool = domain + ".create"
                quote = asyncio.run(call(domain + ".budget", {"tool": tool, "arguments": args})).structured_content
                jsonschema.validate(quote, schema)
                assert quote["status"] == "unknown" and quote["points"] is None
                assert quote["items"] == [{"source": "muse", "amount": None, "unit": None}]
                assert "private" not in json.dumps(quote)
                stopped = asyncio.run(call(tool, dict(args, idempotency_key=key)))
                assert stopped.is_error and stopped.structured_content["error"]["reason_code"] == "website_only"
                assert transport.posts == 0
            # Independent host fixture. Never use a public request as approval.
            owner = dict(user_id=scope.user_id, organization_id=scope.organization_id)
            if domain == "image":
                task = store.create("p", key, "muse", dict(args, channel_authority=owner), model).task_id
            else:
                digest = Orders._intent(task="pending", key=key, account="account", model=model,
                                        operation="generate", parameters=args)["input_sha256"]
                with store.exclusive():
                    task = store.create(project_id="p", idempotency_key=key, input_digest=digest,
                                        request=args, runtime_task_id=None, status="queued", authority=owner).video_task_id
            expected = Orders._intent(task=task, key=key, account="account", model=model,
                                      operation="generate", parameters=args)
            journal.prepare(store, media=domain, scope=scope, account="account", expected=expected)
            queued = journal.dispatch(store, orders, adapter.submit_intent, scope=scope,
                                      account="account", task=task)
            def submit(parameters):
                return adapter.submit_intent(orders, task=task, key=key, account="account",
                                             model=model, operation="generate", parameters=parameters)
            assert queued["state"] == "queued" and transport.posts == 1
            assert orders.by_key(key) == queued
            try:
                submit(dict(args, prompt="private changed"))
            except httpx.HTTPStatusError as exc:
                assert exc.response.status_code == 409
            else:
                raise AssertionError("lost conflict accepted a different request")
            assert transport.posts == 2
        else:
            task = (store.find_submission("p", key).task_id if domain == "image" else
                    store.find_idempotency("p", key, unique=True).video_task_id)
            identity = dict(scope=scope, account="account", task=task)
            original = journal.load(store, media=domain, **identity).arguments()
            receipt = journal.recover(store, orders, **identity)
            assert receipt == orders.by_key(key)
            for different in (dict(task="other"), dict(account="other"), dict(model="other"),
                              dict(parameters=dict(args, prompt="private changed"))):
                try:
                    orders.recover(**{**original, **different})
                except httpx.HTTPStatusError as exc:
                    assert exc.response.status_code == 409
                else:
                    raise AssertionError("recovery accepted different intent")
            assert transport.posts == 0
            if cfg["phase"] == "recover":
                check_local_history(root, server, store, domain, task, key, scope)
                assert receipt["state"] == "queued" and receipt["accepted"] is None
                print(domain, "recover OK")
                return
            expected_job = "fixture-" + domain
            if cfg["fault"] == "timeout":
                expected_job = ("call_" + "a" * 32 if domain == "image" else "00000000-0000-4000-8000-000000000003")
            if cfg["phase"] in (domain + "-unknown", domain + "-running"):
                live = cfg["phase"].endswith("-running")
                state = "running" if live else "acceptance_unknown"
                assert receipt["state"] == state and receipt["accepted"] is (True if live else None)
                assert receipt.get("provider_job_id") == (expected_job if live else None)
                check_local_history(root, server, store, domain, task, key, scope, "muse_" + state)
                assert orders.status(receipt["call_id"]) == receipt and transport.posts == 0
                print(domain, state, "OK")
                return
            if cfg["phase"] == "incomplete":
                assert receipt["state"] == "collection_failed" and receipt["accepted"] is True
                assert receipt["provider_job_id"] == expected_job
                try:
                    journal.result(store, orders, **identity)
                except httpx.HTTPStatusError as exc:
                    assert exc.response.status_code == 404
                    assert exc.response.json()["error"]["code"] == "not_found"
                else:
                    raise AssertionError("truncated original was served")
                if domain == "video":
                    try:
                        journal.video_info(store, **identity)
                    except ProjectMismatch as exc:
                        assert str(exc) == "original_unavailable"
                    else:
                        raise AssertionError("partial result has video details")
                assert orders.status(receipt["call_id"]) == receipt and transport.posts == 0
                check_local_history(root, server, store, domain, task, key, scope, "muse_collection_failed")
                print(domain, "incomplete OK")
                return
            assert receipt["provider_job_id"] == expected_job
            assert receipt["state"] == "succeeded" and receipt["accepted"] is True
            assert orders.status(receipt["call_id"]) == receipt
            check_local_history(root, server, store, domain, task, key, scope, "muse_awaiting_collection")
            path = Path(cfg["fixtures"]) / sample
            expected_image = None
            if domain == "image":
                meta = json.loads(path.with_suffix(".webp.json").read_text(encoding="utf-8-sig"))
                expected_image = ImageOriginal(receipt["call_id"], 0, meta["sha256"], meta["size"], 2048, 1152)
            assert journal.result(store, orders, expected_image=expected_image, **identity) == path.read_bytes()
            journal.recover(store, orders, **identity)
            check_local_history(root, server, store, domain, task, key, scope, "muse_awaiting_import")
            if domain == "image":
                info = ProjectJournal(work / "host.db").image_info(store, **identity)
                assert (info["width"], info["height"], info["aspect_ratio"]) == (2048, 1152, "16:9")
            if domain == "video":
                info = ProjectJournal(work / "host.db").video_info(store, **identity)
                assert (info["width"], info["height"], info["frames"]) == (1280, 720, 120)
                assert info["aspect_ratio"] == "16:9" and info["duration_ms"] == 5000
                assert [track["codec"] for track in info["audio_tracks"]] == ["aac"]
            response = client.get("/v1/calls/by-idempotency/intent-" + other)
            assert response.status_code == 404 and transport.posts == 0
        print(domain, cfg["phase"], "OK")


def bound_source():
    domain = cfg["domain"]
    adapter, field, operation = ((image, "engine", "edit") if domain == "image"
                                  else (video, "route", "generate"))
    model = "muse-" + domain + "-2"
    params = {field: "muse", "model": model, "prompt": "private", "artifact_id": cfg["version"]}
    original = dict(task="task-" + domain, key="key-" + domain, account="account",
                    model=model, operation=operation, parameters=params)
    transport = LoseReply(trust_env=False)
    transport.fault = "timeout"
    auth = {"Authorization": "Bearer " + cfg["token"]}
    with httpx.Client(base_url=cfg["url"], headers=auth, transport=transport, trust_env=False) as client:
        orders = Orders(client, domain)
        if cfg["phase"] == "bind":
            queued = adapter.submit_intent(orders, **original)
            assert queued["state"] == "queued" and transport.posts == 1
        else:
            receipt = orders.recover(**original)
            assert receipt["state"] == "succeeded" and receipt["accepted"] is True
            assert orders.result(receipt["call_id"]) == (Path(cfg["fixtures"]) / cfg["name"]).read_bytes()
            assert transport.posts == 0
        try:
            orders.recover(**{**original, "parameters": dict(params, artifact_id="changed")})
        except httpx.HTTPStatusError as exc:
            assert exc.response.status_code == 409
        else:
            raise AssertionError("wrong input version recovered")
        assert transport.posts == (1 if cfg["phase"] == "bind" else 0)
        print(domain, cfg["phase"], "OK")


if cfg["phase"] in ("bind", "read-bound"):
    bound_source()
elif cfg["phase"].startswith("image-"):
    check("image", "engine", image, images, "I3-lake.webp")
elif cfg["phase"].startswith("video-"):
    check("video", "route", video, videos, "V2-lake.mp4")
else:
    check("image", "engine", image, images, "I3-lake.webp")
    check("video", "route", video, videos, "V2-lake.mp4")
