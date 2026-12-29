"""Protocol fixture or opt-in isolated Station service with pinned test TLS."""
from dataclasses import replace
import os
import ssl
import re
import json
from hashlib import sha256

import httpx

from muse_journal import ProjectJournal
from muse_output import register, _uuid7
from muse_project import ProjectMismatch


def check_registration(work, store, scope, task, domain, account, data, slot, total, *, journal_name="host.db", collect=None):
    image = domain == "image"
    owner = dict(user_id=scope.user_id, organization_id=scope.organization_id)
    path = work / (domain + str(slot) + ".json")
    resumed = path.exists()
    station = json.loads(path.read_text()) if resumed else {}
    requests = []
    fault = "lost"

    def send(request):
        assert request.url.host == "station.invalid"
        assert request.headers["X-Organization-Id"] == scope.organization_id
        assert request.headers["X-User-Id"] == scope.user_id
        endpoint = request.url.path.removeprefix("/v2/artifacts/")
        requests.append(request.method)
        if endpoint == "generation-originals":
            assert not station and request.method == "POST"
            body = json.loads(request.content)
            assert body["output_id"] == str(slot)
            upload = body["upload"]
            source = upload["source"]
            assert source["service_id"] == domain and source["project_id"] == scope.project_id
            assert source["run_id"] == task and source["kind"] == "task_output"
            assert upload["sha256"] == sha256(data).hexdigest() and upload["size"] == len(data)
            assert "private" not in str(body)
            station.update(upload_id=_uuid7(), version_id=_uuid7(), artifact_id=_uuid7(),
                           state="prepared", store_id=_uuid7(), source=source, mime=upload["mime"])
            return httpx.Response(200, json=station)
        upload_path = "uploads/" + station["upload_id"]
        if endpoint == upload_path:
            assert request.method == "GET"
            return httpx.Response(200, json=station)
        if endpoint == upload_path + "/content":
            assert request.method == "PUT" and request.content == data and not station.get("received")
            station["received"] = True
            raise httpx.ReadTimeout("lost PUT reply")
        if endpoint == "media/resolve":
            assert request.headers["X-Project-Id"] == scope.project_id
            assert json.loads(request.content) == dict(project_id=scope.project_id,
                                                       artifact_id="vfa1_" + station["version_id"])
            return httpx.Response(200, json=dict(station, size=len(data), sha256=sha256(data).hexdigest(),
                                 organization_id=scope.organization_id, created_by=scope.user_id))
        if endpoint == upload_path + "/commit":
            assert station["received"] and request.method == "POST"
            station["state"] = "committed"
            version = dict(station, size=len(data), sha256=sha256(data).hexdigest(),
                           organization_id=scope.organization_id, created_by=scope.user_id)
            if fault == "owner":
                version["created_by"] = _uuid7()
            return httpx.Response(200, json=version)
        assert endpoint == station["version_id"] + "/content" and request.method == "GET"
        assert dict(request.url.params) == {k: station[k] for k in ("store_id", "artifact_id")}
        return httpx.Response(200, headers={"Content-Type": station["mime"]},
                              content=data[:-1] if fault == "short" else data)

    endpoint = os.getenv("MUSE_TEST_STATION_URL")
    if endpoint:
        assert re.fullmatch(r"https://127[.]0[.]0[.]1:[0-9]+", endpoint)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls.load_verify_locations(cadata="-----BEGIN CERTIFICATE-----\n" +
                                  os.environ["MUSE_TEST_STATION_CERT"] + "\n-----END CERTIFICATE-----\n")

        class StationTransport(httpx.HTTPTransport):
            def handle_request(self, request):
                assert request.url.host == "127.0.0.1"
                if request.url.path.endswith("/resolve"):
                    assert request.headers["X-Project-Id"] == scope.project_id
                    assert json.loads(request.content)["artifact_id"] == "vfa1_" + station["version_id"]
                requests.append(request.method)
                response = super().handle_request(request)
                body = response.read()
                response.close()
                if response.status_code != 200:
                    raise AssertionError((request.method, request.url.path, response.status_code, body[:128]))
                headers = {"Content-Type": response.headers["Content-Type"]}
                if request.method == "PUT" and fault == "lost":
                    raise httpx.ReadTimeout("lost PUT reply")
                if request.url.path.endswith("/commit"):
                    version = json.loads(body)
                    if fault == "owner":
                        version["created_by"] = _uuid7()
                        return httpx.Response(200, json=version)
                    station.update({k: version[k] for k in ("store_id", "artifact_id", "version_id")})
                if request.method == "GET" and request.url.path.endswith("/content") and fault == "short":
                    body = body[:-1]
                return httpx.Response(200, headers=headers, content=body)

        client = httpx.Client(base_url=endpoint, transport=StationTransport(verify=tls, trust_env=False),
                              headers={"Authorization": "Bearer " + os.environ["MUSE_TEST_STATION_AUTH"]},
                              trust_env=False, timeout=40)
    else:
        client = httpx.Client(base_url="https://station.invalid", transport=httpx.MockTransport(send))
    with client:
        def save(content=data, allowed=True):
            if collect and content is data and allowed:
                return collect(client)
            return register(ProjectJournal(work / journal_name), store, client, media=domain,
                            task=task, scope=scope, account=account, slot=slot, data=content,
                            authorize=lambda s, m, t: allowed and (s, m, t) == (scope, domain, task))

        for field in ("organization_id", "user_id", "project_id"):
            try:
                register(ProjectJournal(work / journal_name), store, client, media=domain, task=task,
                         scope=replace(scope, **{field: _uuid7()}), account=account, slot=slot,
                         data=data, authorize=lambda *args: True)
            except ProjectMismatch:
                assert not requests
            else:
                raise AssertionError("cross-scope registration")
        for bad, allowed in [(data, False), (data[:-1], True)]:
            try:
                save(bad, allowed)
            except ProjectMismatch:
                assert not requests
            else:
                raise AssertionError("unverified upload")
        if not resumed:
            for fault, error in [("lost", httpx.ReadTimeout), ("owner", ProjectMismatch), ("short", ProjectMismatch)]:
                try:
                    save()
                except error:
                    assert store.get(task).status == "running"
                else:
                    raise AssertionError("fault accepted")
        fault = ""
        ref = save()
        if resumed:
            assert requests == ["POST", "GET"]
        else:
            assert requests.count("PUT") == 1
            path.write_text(json.dumps(station))
        assert ref == {k: station[k] for k in ("store_id", "artifact_id", "version_id")}
        record = store.get(task)
        if not resumed and slot + 1 < total:
            assert record.status == "running" and not record.artifact_id
            return
        assert record.status == ("completed" if image else "succeeded")
        if slot == 0:
            assert record.artifact_id == "vfa1_" + ref["version_id"]
        if image:
            assert store.station_output(record, owner, slot)["content_ref"] == ref
        else:
            assert record.provider_state["muse_outputs"][slot]["content_ref"] == ref


def check_result(work, store, scope, task, domain, total, *, revision=None):
    """Call each real MCP result handler against the isolated TLS service."""
    import asyncio
    from contextlib import ExitStack
    from unittest.mock import Mock, patch

    image = domain == "image"
    if image:
        from src import server
    else:
        from app import server

    def call(**options):
        return asyncio.run(server.mcp.call_tool(domain + ".result", dict(task_id=task, **options)))

    def denied(**options):
        from mcp.server.mcpserver.exceptions import UnexpectedToolError
        try:
            reply = call(**options)
        except UnexpectedToolError as exc:
            if not image or not isinstance(exc.__cause__, server.TaskNotFound):
                raise
        else:
            assert reply.is_error and "vfa1_" not in str(reply.structured_content)

    owner = dict(organization_id=scope.organization_id, user_id=scope.user_id)
    cert = "-----BEGIN CERTIFICATE-----\n" + os.environ["MUSE_TEST_STATION_CERT"] + "\n-----END CERTIFICATE-----\n"
    ca = work / "station.pem"
    ca.write_text(cert, encoding="ascii")
    expected = ["vfa1_" + json.loads((work / (domain + str(index) + ".json")).read_text())["version_id"]
                for index in range(total)]
    record = store.get(task)
    with ExitStack() as stack:
        auth = stack.enter_context(patch.object(server, "authorize", return_value=owner))
        ratings = Mock()
        ratings.is_nsfw.return_value = False
        stack.enter_context(patch.object(server, "_active_ratings", return_value=ratings))
        stack.enter_context(patch.dict(os.environ, {
            domain.upper() + "_ARTIFACT_SERVICE_URL": os.environ["MUSE_TEST_STATION_URL"],
            domain.upper() + "_ARTIFACT_SERVICE_TOKEN": os.environ["MUSE_TEST_STATION_AUTH"],
            "IMAGE_PROJECT_CA_PEM": cert, "IMAGE_PROJECT_CA_FILE": "", "VIDEO_ARTIFACT_CA_FILE": str(ca)}))
        if image:
            stack.enter_context(patch.object(server, "tasks", store))
        else:
            stack.enter_context(patch.object(server, "_active_tasks", return_value=store))
            stack.enter_context(patch.object(server, "_project_auth_enabled", return_value=False))
            stack.enter_context(patch.object(server.executor, "result", side_effect=AssertionError("provider call")))
        reply = call()
        body = reply.structured_content
        assert not reply.is_error and body["task_id"] == task and body["artifact_id"] == expected[0], body
        assert body["project_id"] == scope.project_id
        assert not any(k in json.dumps(body) for k in ("private", "upload_id", "write_id", "provider_job_id",
                                                        "channel_account_id", "content_ref", "call_id"))
        if image:
            assert [row["artifact_id"] for row in body["outputs"]] == expected
            assert (body["width"], body["height"], body["aspect_ratio"]) == (2048, 1152, "16:9")
            assert all(row["orientation"] == 1 and row["aspect_ratio"] == "16:9"
                       for row in body["outputs"])
            for index, fixed in enumerate(expected):
                only = call(original=True, output_index=index)
                assert not only.is_error and only.structured_content["artifact_id"] == fixed
                assert only.structured_content["received_count"] == 1
                assert only.structured_content["outputs"] == [body["outputs"][index]]
            denied(output_index=total)
            if total > 1:
                ratings.is_nsfw.side_effect = lambda key, **kw: key == expected[1]
                denied(output_index=1)
                filtered = call()
                assert not filtered.is_error and filtered.structured_content["received_count"] == 1
                assert filtered.structured_content["artifact_id"] == expected[0]
                assert expected[1] not in json.dumps(filtered.structured_content)
                ratings.is_nsfw.side_effect = lambda key, **kw: key == task
                denied()
                ratings.is_nsfw.side_effect = None
        else:
            assert body["media"]["duration_ms"] == 5000 and body["media"]["frames"] == 120
            assert body["media"]["sha256"] == record.media["sha256"]
            media = body["media"]
            assert (media["width"], media["height"], media["aspect_ratio"]) == (1280, 720, "16:9")
            assert media["rotation"] == 0 and media["codec"] == record.media["codec"]
            assert media["audio_tracks"] == record.media["audio_tracks"]
            assert [track["codec"] for track in media["audio_tracks"]] == ["aac"]
        assert call(execution_proof_only=True).is_error
        for wrong in (dict(owner, user_id=_uuid7()), dict(owner, organization_id=_uuid7()), {}):
            auth.return_value = wrong
            denied()
        auth.return_value = owner
        auth.side_effect = [owner, owner, owner, dict(owner, user_id=_uuid7())] if image else [
            owner, dict(owner, user_id=_uuid7())]
        denied()
        auth.side_effect = None
        ratings.is_nsfw.return_value = True
        denied()
        ratings.is_nsfw.return_value = False
        with patch.dict(os.environ, {domain.upper() + "_ARTIFACT_SERVICE_TOKEN": _uuid7()}):
            denied()
        assert store.get(task) == record
        if os.getenv("MUSE_TEST_ATOMIC") == "1":
            from atomic_collection import collect
            collect(work, scope, domain, body, expected, cert, revision or scope.revision_id)
        return body
