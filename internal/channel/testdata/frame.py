"""Exercise the actual registered Image -> Video handoff with local Station."""
import asyncio
from dataclasses import asdict, replace
import os
import re
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from muse_journal import ProjectJournal
from muse_orders import Orders
from muse_project import ProjectMismatch
from muse_task import TextScope, RegisteredFrame
from station import check_registration, check_result, _uuid7


def handoff(cfg, work, project, images, videos, adapter, transport_type):
    from src import server
    assert re.fullmatch(r"https://127[.]0[.]0[.]1:[0-9]+", os.environ["MUSE_TEST_STATION_URL"])
    if cfg["url"]:
        assert re.fullmatch(r"http://127[.]0[.]0[.]1:[0-9]+", cfg["url"])
    image_store = images.TaskStore(work / "image.db")
    image_task = cfg["tasks"]["image"]
    image_host = ProjectJournal(work / "host.db")
    target = work / "first-frame"
    target.mkdir(exist_ok=True)
    video_store = videos.TaskStore(target)
    host = ProjectJournal(target / "host.db")
    scope = TextScope(project.organization_id, project.user_id, project.project_id)
    owner = dict(user_id=scope.user_id, organization_id=scope.organization_id)
    account = "project-account"
    phase = cfg["phase"]
    model = "muse-video-2"
    key = "registered-first-frame"

    def read(task, slot):
        assert task == image_task
        ratings = Mock()
        ratings.is_nsfw.return_value = False
        cert = "-----BEGIN CERTIFICATE-----\n" + os.environ["MUSE_TEST_STATION_CERT"] + "\n-----END CERTIFICATE-----\n"
        with (patch.object(server, "tasks", image_store),
              patch.object(server, "authorize", return_value=owner),
              patch.object(server, "_active_ratings", return_value=ratings),
              patch.dict(os.environ, {"IMAGE_ARTIFACT_SERVICE_URL": os.environ["MUSE_TEST_STATION_URL"],
                                      "IMAGE_ARTIFACT_SERVICE_TOKEN": os.environ["MUSE_TEST_STATION_AUTH"],
                                      "IMAGE_PROJECT_CA_FILE": "", "IMAGE_PROJECT_CA_PEM": cert})):
            reply = asyncio.run(server.mcp.call_tool("image.result", dict(task_id=task, output_index=slot)))
            assert not reply.is_error
            return reply.structured_content

    if phase == "frame-prepare":
        frame = RegisteredFrame.from_result(read(image_task, 0), scope, image_task, 0)
        params = dict(project_id=scope.project_id, route="muse", model=model, prompt="private",
                      artifact_id=frame.artifact_id, image_output=asdict(frame), duration_seconds=5)
        expected = Orders._intent(task="pending", key=key, account=account, model=model,
                                  operation="generate", parameters=params)
        with video_store.exclusive():
            task = video_store.create(project_id=scope.project_id, idempotency_key=key,
                                      input_digest=expected["input_sha256"], request=params,
                                      runtime_task_id=None, status="queued", authority=owner).video_task_id
        expected["domain_task_id"] = task
        host.prepare(video_store, media="video", scope=scope, account=account, expected=expected)
        return task

    task = cfg["tasks"]["video"]
    args = dict(scope=scope, account=account, task=task)
    loaded = host.load(video_store, media="video", **args)
    frame = loaded.frame
    if phase == "frame-lookup":
        def resolve(pin):
            return image_host.resolve_frame(image_store, scope=scope if cfg["mode"] == "text" else project, account=account,
                                            frame=pin, read_result=read)
        source = resolve(frame)
        for wrong in (replace(frame, artifact_id="vfa1_" + _uuid7()), replace(frame, sha256="0" * 64)):
            try:
                resolve(wrong)
            except ProjectMismatch:
                pass
            else:
                raise AssertionError("wrong registered image accepted")
        if cfg["mode"] == "reference":
            other = RegisteredFrame.from_result(read(image_task, 1), scope, image_task, 1)
            second = resolve(other)
            assert second["id"] == source["id"] and second["slot"] == 1 and second["sha256"] != source["sha256"]
            try:
                resolve(replace(frame, slot=1))
            except ProjectMismatch:
                pass
            else:
                raise AssertionError("wrong slot accepted")
        return dict(task=loaded.binding(), source=source)
    transport = transport_type(trust_env=False)
    with httpx.Client(base_url=cfg["url"], headers={"X-Test": "video"},
                      transport=transport, trust_env=False) as client:
        orders = Orders(client, "video")
        if phase == "frame-submit":
            receipt = host.dispatch(video_store, orders, adapter.submit_intent, **args)
            assert transport.posts == 1 and receipt["state"] == "queued"
        elif phase in ("frame-acceptance_unknown", "frame-running", "frame-collection_failed"):
            from atomic_history import check_local_history
            from app import server as video_server
            state = phase.removeprefix("frame-")
            assert frame == RegisteredFrame.from_result(read(image_task, 0), scope, image_task, 0)
            receipt = host.recover(video_store, orders, **args)
            assert receipt["state"] == state and receipt == orders.status(receipt["call_id"])
            unknown = state == "acceptance_unknown"
            assert receipt["accepted"] is (None if unknown else True)
            assert receipt.get("provider_job_id") == (None if unknown else "00000000-0000-4000-8000-000000000009")
            check_local_history(Path(cfg["root"]), video_server, video_store, "video", task, key, scope, "muse_" + state)
            assert transport.posts == 0
        else:
            receipt = host.recover(video_store, orders, **args)
            assert receipt["provider_job_id"] == "00000000-0000-4000-8000-000000000009"
            assert receipt["state"] == "succeeded"
            data = host.result(video_store, orders, **args)
            fixture = "V4-iceland-original.mp4" if cfg["mode"] == "text" else "V3-gold.mp4"
            assert data == (Path(cfg["fixtures"]) / fixture).read_bytes()
            check_registration(target, video_store, scope, task, "video", account, data, 0, 1)
            result = check_result(target, video_store, scope, task, "video", 1, revision=project.revision_id)
            assert result["artifact_id"] != frame.artifact_id and transport.posts == 0
        return receipt["call_id"]
