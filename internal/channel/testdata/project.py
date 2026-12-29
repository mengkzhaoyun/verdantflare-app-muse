"""Private adapter acceptance with real task stores and isolated Studio responses."""
import json
import os
import site
import sys
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlparse

cfg = json.loads(sys.stdin.readline())
if os.getenv("MUSE_TEST_DEPS"):
    site.addsitedir(os.environ["MUSE_TEST_DEPS"])
root = Path(cfg["root"])
work = Path(cfg["work"])
sys.path[:0] = [str(Path(__file__).resolve().parents[3] / "clients/python")] + [
    str(root / ("verdantflare-app-" + d) / "services" / (d + "-mcp-server"))
    for d in ("image", "video")]

import httpx
from src import muse as image, tasks as images
from app import muse as video, tasks as videos
from muse_orders import Orders
from muse_task import TextScope
from muse_image import ImageOriginal
from muse_project import ProjectScope
from muse_journal import ProjectJournal
from station import check_registration


def project_scope():
    return ProjectScope(*(f"00000000-0000-7000-8000-{n:012d}" for n in range(11, 15)))


def fixture_for(domain):
    from test_muse_studio import StudioReaderTest
    from muse_project import PinnedMedia
    fixture = StudioReaderTest()
    fixture.setUp()
    fixture.scope = project_scope()
    name = "I3-lake.webp" if domain == "image" else "I4-gold.webp"
    fixture.data = (Path(cfg["fixtures"]) / name).read_bytes()
    if domain == "video":
        fixture.version = fixture.version[:-1] + "2"
        fixture.ref["version_id"] = fixture.version
    fixture.pin = PinnedMedia(name, "vfa1_" + fixture.version, sha256(fixture.data).hexdigest(),
                              len(fixture.data), "image/webp")
    return fixture


def snapshot(domain, operation, model):
    if cfg["mode"] == "text":
        params = dict(project_id=project_scope().project_id, prompt="private", model=model,
                      aspect_ratio="16:9")
        if domain == "image":
            return dict(params, engine="muse")
        return dict(params, route="muse", duration_seconds=5)
    fixture = fixture_for(domain)
    field = "engine" if domain == "image" else "route"
    params = {field: "muse", "model": model, "prompt": "private"}
    if domain == "image" and cfg["mode"] == "reference":
        gold = fixture_for("video")
        with fixture.reader() as reader, gold.reader() as second:
            read = reader.read
            reader.read = lambda pin, purpose: (second.read if pin == gold.pin else read)(pin, purpose=purpose)
            return reader.order_parameters(None, media=domain, operation=operation, parameters=params,
                                           references=[gold.pin, fixture.pin], reference_limit=2)
    with fixture.reader() as reader:
        return reader.order_parameters(fixture.pin, media=domain, operation=operation, parameters=params)


class DropReply(httpx.HTTPTransport):
    posts = 0
    omitted_counts = 0

    def handle_request(self, request):
        if request.method == "POST":
            self.posts += 1
            assert cfg["phase"] in ("submit", "frame-submit") and self.posts == 1
            assert len(json.loads(request.content)) == 7 and b"vfa1_" not in request.content
            reply = super().handle_request(request)
            reply.close()
            assert reply.status_code == 200
            raise httpx.ReadTimeout("dropped")
        reply = super().handle_request(request)
        if cfg["phase"] == "legacy-result" and request.url.path.endswith("/result"):
            assert reply.status_code == 200 and "X-Output-Count" in reply.headers
            del reply.headers["X-Output-Count"]
            self.omitted_counts += 1
        return reply


def check(domain):
    is_image = domain == "image"
    model = "muse-" + domain + "-2"
    op = "edit" if is_image and cfg["mode"] == "edit" else "generate"
    store = images.TaskStore(work / "image.db") if is_image else videos.TaskStore(work)
    scope = project_scope()
    if cfg["mode"] == "text":
        scope = TextScope(scope.organization_id, scope.user_id, scope.project_id)
    account = "project-account"
    journal = ProjectJournal(work / "host.db")
    if cfg["phase"] == "prepare":
        params = snapshot(domain, op, model)
        key = ("text-" if cfg["mode"] == "text" else "import-") + domain
        project = scope.project_id
        owner = dict(user_id=scope.user_id, organization_id=scope.organization_id)
        digest = sha256(json.dumps(params, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if is_image:
            record = store.create(project, key, "muse", dict(params, channel_authority=owner), model)
            task = record.task_id
        else:
            with store.exclusive():
                record = store.create(project_id=project, idempotency_key=key, input_digest=digest,
                                      request=params, runtime_task_id=None, status="queued", authority=owner)
            task = record.video_task_id
        expected = Orders._intent(task=task, key=key, account=account, model=model,
                                  operation=op, parameters=params)
        journal.prepare(store, media=domain, scope=scope, account=account, expected=expected)
        return task
    task = cfg["tasks"][domain]
    loaded = journal.load(store, media=domain, scope=scope, account=account, task=task)
    if cfg["phase"] == "lookup":
        return loaded.binding()
    original = loaded.arguments()
    params = original["parameters"]
    assert urlparse(cfg["url"]).hostname == "127.0.0.1"
    transport = DropReply(trust_env=False)
    with httpx.Client(base_url=cfg["url"], headers={"X-Test": domain},
                      transport=transport, trust_env=False) as client:
        orders = Orders(client, domain)
        expected_job = "call_" + "b" * 32 if is_image else "00000000-0000-4000-8000-000000000006"
        if cfg["phase"].startswith(domain + "-"):
            from atomic_history import check_local_history
            if is_image:
                from src import server
            else:
                from app import server
            state = cfg["phase"].split("-", 1)[1]
            assert state in ("acceptance_unknown", "running", "collection_failed")
            assert loaded.pin == fixture_for(domain).pin
            assert loaded.purpose == ("edit" if is_image else "first_frame")
            args = dict(scope=scope, account=account, task=task)
            receipt = journal.recover(store, orders, **args)
            assert receipt["state"] == state and receipt == orders.status(receipt["call_id"])
            unknown = state == "acceptance_unknown"
            assert receipt["accepted"] is (None if unknown else True)
            assert receipt.get("provider_job_id") == (None if unknown else expected_job)
            check_local_history(root, server, store, domain, task, original["key"], scope, "muse_" + state)
            if state == "collection_failed":
                try:
                    journal.result(store, orders, **args)
                except httpx.HTTPStatusError as exc:
                    assert exc.response.status_code == 404
                else:
                    raise AssertionError("partial output returned")
            assert transport.posts == 0
            return receipt["call_id"]
        if cfg["phase"] in ("result", "legacy-result"):
            args = dict(scope=scope, account=account, task=task)
            receipt = journal.recover(store, orders, **args)
            assert receipt["state"] == "succeeded" and receipt["provider_job_id"] == expected_job
            output = "I4-gold.webp" if is_image else "V3-gold.mp4"
            if cfg["mode"] == "text":
                output = "I5-iceland.webp" if is_image else "V2-lake.mp4"
            path = Path(cfg["fixtures"]) / output
            expected_image = None
            if is_image:
                if cfg["mode"] == "text":
                    meta = dict(sha256="c33b09f3e0020816f888ea8f657d1beb9fd9759a04e5eb6bcba31e890d6b1888", size=961028)
                else:
                    meta = json.loads(path.with_suffix(".webp.json").read_text(encoding="utf-8-sig"))
                expected_image = ImageOriginal(receipt["call_id"], 0, meta["sha256"], meta["size"], 2048, 1152)
            assert journal.result(store, orders, expected_image=expected_image, **args) == path.read_bytes()
            saved = store.get(task)
            if not (work / (domain + "0.json")).exists():
                assert saved.status == "running" and not saved.artifact_id
                assert (saved.phase if is_image else saved.runtime_stage) == "muse_awaiting_import"
            if is_image:
                info = ProjectJournal(work / "host.db").image_info(store, **args)
                assert info["manifest_verified"] is True
                assert (info["width"], info["height"], info["aspect_ratio"]) == (2048, 1152, "16:9")
            if not is_image:
                info = ProjectJournal(work / "host.db").video_info(store, **args)
                assert (info["width"], info["height"], info["frames"]) == (1280, 720, 120)
                assert info["aspect_ratio"] == "16:9" and info["duration_ms"] == 5000
                assert [track["codec"] for track in info["audio_tracks"]] == ["aac"]
            total = 2 if is_image and cfg["mode"] == "reference" else 1
            assert info["output_count"] == total and info["size"] == path.stat().st_size
            def collect(index):
                if not is_image or cfg["mode"] == "text" or cfg["phase"] == "legacy-result":
                    return None

                def archive(station):
                    from contextlib import nullcontext
                    from unittest.mock import patch
                    from muse_installation import collect_original
                    installation = TextScope(scope.organization_id, scope.user_id, scope.project_id)
                    secret = os.getenv("MUSE_TEST_STATION_AUTH", "fixture")
                    if not os.getenv("MUSE_TEST_STATION_URL"):
                        station.headers["Authorization"] = "Bearer " + secret
                    env = dict(IMAGE_ARTIFACT_SERVICE_URL=str(station.base_url).rstrip("/"),
                               IMAGE_ARTIFACT_SERVICE_TOKEN=secret, IMAGE_PROJECT_SERVICE_TOKEN="p"*32,
                               MUSE_IMAGE_PROJECT_REVISION="00000000-0000-7000-8000-000000000099")
                    def allowed(sc, media, bound, tid, slot=index):
                        return (sc, media, bound, tid, slot) == (installation, domain, account, task, index)
                    with patch.dict(os.environ, env), patch("muse_installation._config", return_value=(
                            work / "host.db", installation, account, "m"*32)), patch(
                            "muse_installation._domain", return_value=(store, allowed)), patch(
                            "muse_managed.managed_reader", return_value=nullcontext(orders)):
                        return collect_original(domain, task, index, station=station, allowed=allowed,
                                                expected_image=expected_image if index == 0 else None)
                return archive

            check_registration(work, store, scope, task, domain, account, path.read_bytes(), 0, total,
                               collect=collect(0))
            if total == 2:
                second = journal.result(store, orders, slot=1, **args)
                assert second == (Path(cfg["fixtures"]) / "I3-lake.webp").read_bytes()
                check_registration(work, store, scope, task, domain, account, second, 1, total, collect=collect(1))
            journal.recover(store, orders, **args)
            assert store.get(task).status == ("completed" if is_image else "succeeded")
            if os.getenv("MUSE_TEST_STATION_URL"):
                from station import check_result
                check_result(work, store, scope, task, domain, total, revision=project_scope().revision_id)
            assert transport.omitted_counts == (total if cfg["phase"] == "legacy-result" else 0)
            assert transport.posts == 0
            return receipt["call_id"]
        if cfg["phase"] == "submit":
            receipt = journal.dispatch(store, orders, (image if is_image else video).submit_intent,
                                       scope=scope, account=account, task=task)
            assert transport.posts == 1
        else:
            receipt = journal.recover(store, orders, scope=scope, account=account, task=task)
            for field, key in (("scope", "revision_id"), ("file", "artifact_id"), ("file", "sha256"),
                               ("references", "order")):
                changed = json.loads(json.dumps(params))
                if cfg["mode"] == "text":
                    if field != "scope":
                        continue
                    changed["prompt"] += "-different"
                    try:
                        orders.recover(**dict(original, parameters=changed))
                    except httpx.HTTPStatusError as exc:
                        assert exc.response.status_code == 409
                    else:
                        raise AssertionError("changed text recovered")
                    continue
                binding = changed["project_input"]
                if field == "references":
                    if "references" not in binding:
                        continue
                    binding["references"].reverse()
                    changed["reference_artifact_ids"].reverse()
                elif field == "file" and "references" in binding:
                    binding["references"][0][key] = "changed"
                else:
                    binding[field][key] = "changed"
                try:
                    orders.recover(**dict(original, parameters=changed))
                except httpx.HTTPStatusError as exc:
                    assert exc.response.status_code == 409
                else:
                    raise AssertionError("changed binding recovered")
            assert transport.posts == 0
        assert receipt["state"] == "queued"
        return receipt["call_id"]


if cfg["phase"] in ("serve-image", "serve-original"):
    import socket
    import threading
    import time
    import uvicorn
    from muse_installation import _ImageReader
    from muse_journal import IntentReader
    from muse_lookup import TextIntentReader

    sc = project_scope()
    owner = TextScope(sc.organization_id, sc.user_id, sc.project_id)
    def authorized(scope, media, account, task):
        return ((scope, media, account) == (owner, "image", "project-account")
                and (cfg["tasks"] is None or task == cfg["tasks"]["image"]))

    reader = TextIntentReader(IntentReader(work / "host.db"), _ImageReader(work / "image.db"),
                              scope=owner, media="image", account="project-account",
                              token="i"*32, authorized=authorized)
    if cfg["phase"] == "serve-original":
        from contextlib import contextmanager
        from muse_lookup import ProjectOriginalReader

        @contextmanager
        def studio(scope):
            assert scope == sc
            lake, gold = fixture_for("image"), fixture_for("video")
            with lake.reader() as first, gold.reader() as second:
                read = first.read
                first.read = lambda pin, purpose: (second.read if pin == gold.pin else read)(pin, purpose=purpose)
                yield first

        reader = ProjectOriginalReader(IntentReader(work / "host.db"), _ImageReader(work / "image.db"),
                                       scope=owner, media="image", account="project-account",
                                       token="o"*32, authorized=authorized, studio=studio)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(reader, access_log=False, lifespan="off",
                                               log_level="error", ws="none"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(.01)
            assert server.started
            print("http://127.0.0.1:" + str(sock.getsockname()[1]), flush=True)
            sys.stdin.readline()
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()
elif cfg["phase"] == "create-mcp":
    import asyncio
    from image_admission import exercise
    asyncio.run(exercise(cfg, work, project_scope(), fixture_for))
elif cfg["phase"].startswith("frame-"):
    from frame import handoff
    print(json.dumps(handoff(cfg, work, project_scope(), images, videos, video, DropReply)))
elif cfg["phase"].startswith(("image-", "video-")):
    domain = cfg["phase"].split("-", 1)[0]
    print(json.dumps({domain: check(domain)}))
else:
    print(json.dumps({domain: check(domain) for domain in ("image", "video")}))
