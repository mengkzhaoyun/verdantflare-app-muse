import json
import unittest
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from hashlib import sha256
from uuid import UUID

import httpx

from muse_project import ProjectMismatch, ProjectScope, PinnedMedia
from muse_studio import StudioProjectReader
from muse_orders import Orders
from muse_task import load_project_task


class StudioReaderTest(unittest.TestCase):
    def setUp(self):
        ids = [str(UUID(int=i)) for i in range(1, 7)]
        self.scope = ProjectScope(*ids[:4])
        self.endpoint = "https://studio.example/mcp"
        self.token = "test-only"
        self.data = b"verified"
        self.version = "00000000-0000-7000-8000-000000000001"
        self.pin = PinnedMedia("media/still.webp", "vfa1_" + self.version,
                               sha256(self.data).hexdigest(), len(self.data), "image/webp")
        self.ref = dict(store_id=ids[4], artifact_id=ids[5], version_id=self.version)
        self.log = []
        self.fault = ""

    def respond(self, request):
        self.assertEqual(request.url.host, "studio.example")
        self.assertEqual(request.headers["authorization"], "Bearer " + self.token)
        self.assertEqual(request.headers["x-user-id"], self.scope.user_id)
        self.assertEqual(request.headers["x-organization-id"], self.scope.organization_id)
        self.log.append(request.method)
        if self.fault == "reject":
            return httpx.Response(403)
        if self.fault == "redirect" or self.fault == "get_redirect" and request.method == "GET":
            return httpx.Response(307, headers={"Location": "https://example.invalid/"})
        if request.method == "GET":
            self.assertEqual(request.url.path, "/v2/artifacts/" + self.version + "/content")
            if self.fault == "partial":
                return httpx.Response(206, content=self.data)
            if self.fault == "timeout":
                raise httpx.ReadTimeout("sensitive path")
            return httpx.Response(200, content=self.data)
        self.assertEqual(request.url.path, "/mcp")
        rpc = json.loads(request.content)
        self.assertEqual(rpc["method"], "tools/call")
        name, args = rpc["params"]["name"], rpc["params"]["arguments"]
        body = dict(status="hit", artifact_id=self.pin.artifact_id, mime=self.pin.mime,
                    size=self.pin.size, sha256=self.pin.sha256)
        if name == "studio.invoke_tool":
            self.assertEqual(args["name"], "artifact.lookup")
        elif name == "project.open":
            body = dict(project_id=self.scope.project_id, revision_id=self.scope.revision_id,
                        can_write=True, access_sources=[dict(kind="ownership", role="owner")],
                        manifest=dict(project_id=self.scope.project_id,
                                      files=[dict(path=self.pin.path, role="image", content_ref=self.ref)]))
        elif name == "artifact.read" and args["mode"] == "metadata":
            body = dict(mode="metadata", version=dict(
                self.ref, size=self.pin.size, mime=self.pin.mime, sha256=self.pin.sha256,
                created_by=self.scope.user_id, organization_id=self.scope.organization_id,
                source=dict(project_id=self.scope.project_id, kind="user_import")))
        else:
            self.assertEqual((name, args["mode"]), ("artifact.read", "download"))
            body["content_path"] = (
                f"/v2/artifacts/{self.version}/content?store_id={self.ref['store_id']}"
                f"&artifact_id={self.ref['artifact_id']}&project_id={self.scope.project_id}"
                f"&project_revision_id={self.scope.revision_id}")
        result = dict(jsonrpc="2.0", id=rpc["id"] if self.fault != "id" else "other",
                      result=dict(isError=self.fault == "tool", structuredContent=body))
        if self.fault == "duplicate":
            return httpx.Response(200, content='{"id":0,' + json.dumps(result)[1:],
                                  headers={"Content-Type": "application/json"})
        if self.fault == "sse":
            return httpx.Response(200, content="data: " + json.dumps(result) + "\n\n",
                                  headers={"Content-Type": "text/event-stream"})
        return httpx.Response(200, json=result)

    def reader(self, endpoint=None):
        return StudioProjectReader(endpoint or self.endpoint, self.token, self.scope,
                                   transport=httpx.MockTransport(self.respond))

    def test_edit_handoff(self):
        from io import BytesIO
        roles = ("source", "edited_first_frame", "original_video", "silent_remux")
        pins = {role: replace(self.pin, path="media/" + role,
                              artifact_id=self.pin.artifact_id[:-1] + str(i + 1),
                              sha256=sha256(role.encode()).hexdigest(),
                              mime="image/webp" if i < 2 else "video/mp4")
                for i, role in enumerate(roles)}
        doc = dict(project_id=self.scope.project_id, files=[
            dict(role=role, filename=role, source_filename=roles[i - 1] if i else None,
                 artifact_id=pins[role].artifact_id, size=pins[role].size, mime=pins[role].mime,
                 sha256=pins[role].sha256) for i, role in enumerate(roles)])
        project = dict(project_id=self.scope.project_id, revision_id=self.scope.revision_id,
                       can_write=True, access_sources=[dict(kind="ownership", role="owner")],
                       manifest=dict(project_id=self.scope.project_id, files=[
                           dict(path="media/versions.json", role="reference", content_ref=self.ref)]))

        def responses(content, **changes):
            raw = content.encode()
            version = dict(self.ref, organization_id=self.scope.organization_id, created_by=self.scope.user_id,
                           source=dict(kind="user_edit", project_id=self.scope.project_id),
                           size=len(raw), sha256=sha256(raw).hexdigest(), mime="application/json")
            version.update(changes)
            return [project, dict(mode="metadata", version=version),
                    dict(mode="text", version=deepcopy(version), text=content)]

        with self.reader() as reader:
            text = json.dumps(doc)
            reader._call = Mock(side_effect=responses(text))
            streams = [BytesIO() for _ in roles]
            reader.read = Mock(side_effect=streams)
            self.assertEqual(reader.verify_edit_handoff(**pins), pins)
            self.assertTrue(all(s.closed for s in streams))
            self.assertEqual(reader.read.call_count, 4)
            reader.read.reset_mock()
            wrong = deepcopy(doc)
            wrong["files"][2]["source_filename"] = "source"
            duplicate = deepcopy(doc)
            duplicate["files"][3] = duplicate["files"][2]
            changed = responses(text)
            changed[2]["version"]["version_id"] = "changed"
            for batch in (responses(text, created_by="other"), responses(text, size=65537),
                          responses(text, sha256="f" * 64), changed, responses(json.dumps(wrong)),
                          responses(json.dumps(duplicate)), responses('{"files": [],' + text[1:]),
                          [dict(project, can_write=False)]):
                reader._call = Mock(side_effect=batch)
                with self.assertRaises(ProjectMismatch):
                    reader.verify_edit_handoff(**pins)
                reader.read.assert_not_called()
            with self.assertRaisesRegex(ProjectMismatch, "duplicate_media"):
                reader.verify_edit_handoff(**dict(pins, silent_remux=pins["original_video"]))
            reader._call = Mock(side_effect=responses(text))
            reader.read = Mock(side_effect=[BytesIO(), BytesIO(), ProjectMismatch("interrupted")])
            with self.assertRaisesRegex(ProjectMismatch, "interrupted"):
                reader.verify_edit_handoff(**pins)
            self.assertEqual(reader.read.call_count, 3)

    def test_json_and_event_stream(self):
        for self.fault in ("", "sse"):
            self.log.clear()
            with self.reader() as reader, reader.read(self.pin, purpose="edit") as stream:
                self.assertEqual(stream.read(), self.data)
            self.assertEqual(self.log, ["POST"] * 4 + ["GET"])

    def test_rejection_is_final(self):
        for self.fault in ("reject", "redirect", "tool", "duplicate", "id", "partial",
                           "get_redirect", "timeout"):
            with self.subTest(case=self.fault):
                self.log.clear()
                with self.reader() as reader, self.assertRaises(ProjectMismatch) as problem:
                    reader.read(self.pin, purpose="first_frame")
                self.assertNotIn("sensitive", str(problem.exception))
                expected = 5 if self.fault in ("partial", "get_redirect", "timeout") else 1
                self.assertEqual(len(self.log), expected)

    def test_reject_invalid_endpoint(self):
        for url in ("http://studio.example/mcp", self.endpoint + "?query=1",
                    "https://user@studio.example/mcp", self.endpoint + "#other"):
            with self.assertRaises(ProjectMismatch):
                self.reader(url)
        self.assertFalse(self.log)

    def test_image_admission_resolves_only_unique_fixed_members(self):
        args = dict(parameters=dict(engine="muse", model="muse-image-2", project_id=self.scope.project_id),
                    source=None, references=[self.pin.artifact_id], reference_limit=1)
        with self.reader() as reader:
            for fault in (dict(reference_limit=None), dict(reference_limit=0),
                          dict(references=["latest"]), dict(references=[])):
                with self.assertRaises(ProjectMismatch):
                    reader.image_parameters(**{**args, **fault})
            self.assertFalse(self.log)
            params = reader.image_parameters(**args)
            self.assertEqual(params["reference_artifact_ids"], args["references"])
            self.assertEqual(params["project_input"]["references"][0]["path"], self.pin.path)
            files = reader._revision_files()
            for invalid in ([], files*2, [dict(files[0], role="video")]):
                reader._revision_files = Mock(return_value=invalid)
                with self.assertRaises(ProjectMismatch):
                    reader.image_parameters(**args)
            self.assertEqual(self.log.count("GET"), 1)

    def test_project_order_recovery(self):
        for media, operation, field, purpose in (("image", "edit", "engine", "edit"),
                                                ("video", "generate", "route", "first_frame")):
            model = "muse-" + media + "-2"
            params = {field: "muse", "model": model, "options": {"prompt": "private"}}
            with self.reader() as reader:
                saved = reader.order_parameters(self.pin, media=media, operation=operation,
                                                parameters=params)
            params["options"].clear()
            self.assertEqual(saved["options"]["prompt"], "private")
            self.assertEqual(saved["project_input"]["purpose"], purpose)
            self.assertEqual(saved["project_input"]["kind"], "user_import")
            self.assertNotIn(self.token, json.dumps(saved))
            posts = []

            def handle(request):
                if request.method == "POST":
                    posts.append(json.loads(request.content))
                    raise httpx.ReadTimeout("lost receipt")
                encoded = request.headers["X-Muse-Expected-Intent"]
                if json.loads(encoded) != posts[0]:
                    return httpx.Response(409)
                return httpx.Response(200, headers={
                    "X-Muse-Verified-Intent-SHA256": sha256(encoded.encode()).hexdigest()},
                    json=dict(schema_version=1, call_id="call", media=media,
                              state="queued", accepted=None, reason_code=""))

            task = dict(task="task", key="key", account="account", model=model, operation=operation)
            with httpx.Client(base_url="https://local.invalid",
                              transport=httpx.MockTransport(handle)) as client:
                queued = Orders(client, media).submit(**task, parameters=saved)
                orders = Orders(client, media)
                self.assertEqual(orders.recover(**task, parameters=saved), queued)
                for group in ("scope", "file"):
                    for name in saved["project_input"][group]:
                        changed = deepcopy(saved)
                        changed["project_input"][group][name] = "changed"
                        with self.assertRaises(httpx.HTTPStatusError) as error:
                            orders.recover(**task, parameters=changed)
                        self.assertEqual(error.exception.response.status_code, 409)
            self.assertEqual(len(posts), 1)
            self.assertEqual(len(posts[0]), 7)
            self.assertNotIn(self.pin.artifact_id, json.dumps(posts))
        self.assertEqual(self.log, (["POST"] * 4 + ["GET"]) * 2)

    def test_project_spec_conflicts_precede_media_read(self):
        for media, selector, operation in (("image", "engine", "edit"), ("video", "route", "generate")):
            params = {selector: "muse", "model": "muse-" + media + "-2", "prompt": "mountain"}
            invalid = [dict(points=0), dict(options=dict(approved=True)), dict(first_frame="other"),
                       dict(prompt=" "), dict(options=dict(prompt="other")), dict(aspect_ratio="16:0"),
                       dict(options=dict(artifact_id="other")), dict(image_output={}),
                       dict(options=dict(aspect_ratio="1.5")), dict(references={"images": []}),
                       dict(duration_seconds=True), dict(duration_seconds=-1),
                       {"route" if media == "image" else "engine": "apimart"}]
            with self.reader() as reader:
                for change in invalid:
                    with self.subTest(media=media, change=change), self.assertRaises(ProjectMismatch):
                        reader.order_parameters(self.pin, media=media, operation=operation,
                                                parameters={**params, **change})
                self.assertFalse(self.log)

    def test_project_order_rejects_ambiguous_input(self):
        with self.reader() as reader:
            for params in ({"engine": "other"}, {"engine": "muse", "artifact_id": "other"},
                           {"engine": "muse", "project_input": {}}):
                with self.assertRaises(ProjectMismatch):
                    reader.order_parameters(self.pin, media="image", operation="edit", parameters=params)
            with self.assertRaises(ProjectMismatch):
                reader.order_parameters(self.pin, media="video", operation="edit", parameters={})
            self.assertFalse(self.log)
            self.fault = "partial"
            with self.assertRaises(ProjectMismatch):
                reader.order_parameters(self.pin, media="video", operation="generate",
                                        parameters={"route": "muse"})

    def test_private_task_reopen(self):
        for media, operation, selector in (("image", "edit", "engine"), ("video", "generate", "route")):
            model = "muse-" + media + "-2"
            with self.reader() as reader:
                params = reader.order_parameters(self.pin, media=media, operation=operation,
                                                 parameters={selector: "muse", "model": model})
            expected = Orders._intent(task="task", account="account", key="key", model=model,
                                      operation=operation, parameters=params)
            store = Mock()
            owner = dict(user_id=self.scope.user_id, organization_id=self.scope.organization_id)
            record = SimpleNamespace(project_id=self.scope.project_id, task_id="task", video_task_id="task",
                                     engine="muse", service="muse", model=model, request=params,
                                     request_params=dict(params, channel_authority=owner), authority=owner, idempotency_key="key",
                                     input_digest=expected["input_sha256"])
            store.get.return_value = record
            kwargs = dict(scope=self.scope, media=media, account="account", expected=expected)
            self.log.clear()
            loaded = load_project_task(store, **kwargs)
            self.assertEqual(loaded.binding()["intent"], expected)
            self.assertNotIn("parameters", loaded.binding())
            self.assertFalse(self.log)
            for field in ("organization_id", "user_id", "project_id", "revision_id"):
                other = replace(self.scope, **{field: str(UUID(int=32))})
                with self.assertRaises(ProjectMismatch):
                    load_project_task(store, **dict(kwargs, scope=other))
                with self.assertRaises(ProjectMismatch):
                    loaded.read_original(SimpleNamespace(scope=other))
            with self.assertRaises(ProjectMismatch):
                load_project_task(store, **dict(kwargs, account="other"))
            if media == "video":
                record.input_digest = "0" * 64
                with self.assertRaises(ProjectMismatch):
                    load_project_task(store, **kwargs)
                record.input_digest = expected["input_sha256"]
            params["artifact_id"] = "changed"
            record.request_params["artifact_id"] = "changed"
            with self.assertRaises(ProjectMismatch):
                load_project_task(store, **kwargs)
            loaded.arguments()["parameters"].clear()
            self.assertEqual(loaded.binding()["intent"], expected)
            self.assertFalse(self.log)
            with self.reader() as reader, loaded.read_original(reader) as stream:
                self.assertEqual(stream.read(), self.data)

    def test_reference_order_and_role(self):
        from io import BytesIO
        other = replace(self.pin, path="media/other.webp", artifact_id=self.pin.artifact_id[:-1] + "2")
        model = "muse-image-2"
        args = dict(media="image", operation="generate", parameters=dict(engine="muse", model=model),
                    references=[other, self.pin])
        with self.reader() as reader:
            for limit in (None, 1, True):
                with self.assertRaises(ProjectMismatch):
                    reader.order_parameters(None, reference_limit=limit, **args)
            with self.assertRaises(ProjectMismatch):
                reader.order_parameters(self.pin, reference_limit=2, **args)
            self.assertFalse(self.log)
            reader.read = Mock(side_effect=lambda pin, purpose: BytesIO(pin.path.encode()))
            params = reader.order_parameters(None, reference_limit=2, **args)
            self.assertEqual(params["reference_artifact_ids"], [other.artifact_id, self.pin.artifact_id])
            self.assertNotIn("artifact_id", params)
            store = Mock()
            owner = dict(user_id=self.scope.user_id, organization_id=self.scope.organization_id)
            store.get.return_value = SimpleNamespace(project_id=self.scope.project_id, task_id="task",
                                                     engine="muse", model=model, request_params=dict(params, channel_authority=owner),
                                                     idempotency_key="key")

            def load():
                expected = Orders._intent(task="task", model=model, account="account", key="key",
                                          operation="generate", parameters=params)
                return load_project_task(store, media="image", scope=self.scope,
                                         account="account", expected=expected)

            loaded = load()
            self.assertEqual(loaded.references, (other, self.pin))
            with loaded.read_references(reader) as streams:
                self.assertEqual([s.read().decode() for s in streams], [other.path, self.pin.path])
            self.assertTrue(all(s.closed for s in streams))
            first = BytesIO(b"first")
            reader.read.side_effect = [first, ProjectMismatch("wrong_provenance")]
            with self.assertRaises(ProjectMismatch), loaded.read_references(reader):
                self.fail("partial reference set escaped")
            self.assertTrue(first.closed)
            params["reference_artifact_ids"].reverse()
            with self.assertRaisesRegex(ProjectMismatch, "wrong_reference_order"):
                load()
