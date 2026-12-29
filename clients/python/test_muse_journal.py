import json
import multiprocessing
import os
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import httpx

from muse_journal import ProjectJournal
from muse_image import ImageOriginal, inspect_image
from test_muse_image import sample
from muse_orders import Orders
from muse_project import PinnedMedia, ProjectMismatch, ProjectScope
from muse_task import RegisteredFrame, TextScope


def _video_recovery(path, record, args, barrier, slot):
    store = Mock()
    store.get.return_value = record
    orders = Mock(media="video")
    orders.recover.return_value = dict(schema_version=1, media="video", call_id="video-call",
                                       state="succeeded", accepted=True, provider_job_id="video-job",
                                       reason_code="")

    def download(call, index):
        barrier.wait(timeout=15)
        return bytes([index]), ({} if index else {"output_count": 1})

    orders.result_with_info.side_effect = download
    try:
        ProjectJournal(path).result(store, orders, slot=slot, **args)
    except ProjectMismatch as exc:
        return str(exc)
    return "saved"


class ProjectJournalTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "host.db"
        self.scope = ProjectScope(*(str(UUID(int=i)) for i in range(1, 5)))
        self.pin = PinnedMedia("private/scene.webp", "vfa1_00000000-0000-7000-8000-000000000001",
                               "1" * 64, 23, "image/webp")
        self.params = dict(engine="muse", model="muse-image-2", prompt="secret prompt",
                           artifact_id=self.pin.artifact_id, project_input=dict(
                               kind="user_import", purpose="edit", file=asdict(self.pin),
                               scope=asdict(self.scope)))
        self.owner = dict(user_id=self.scope.user_id, organization_id=self.scope.organization_id)
        self.record = SimpleNamespace(task_id="task", project_id=self.scope.project_id, engine="muse",
                                      model=self.params["model"], request_params=dict(self.params, channel_authority=self.owner),
                                      idempotency_key="key")
        self.store = Mock()
        self.store.get.return_value = self.record
        self.expected = Orders._intent(task="task", model=self.record.model, account="account",
                                       key="key", operation="edit", parameters=self.params)
        self.scope_args = dict(scope=self.scope, account="account")
        self.host = ProjectJournal(self.path)
        self.prepare()
        self.queued = dict(schema_version=1, media="image", call_id="local", state="queued",
                           accepted=None, reason_code="")

    def prepare(self):
        return self.host.prepare(self.store, media="image", expected=self.expected, **self.scope_args)

    def test_image_lookup_resolves_only_the_registered_revision(self):
        from muse_lookup import TextIntentReader
        scope = TextScope(self.scope.organization_id, self.scope.user_id, self.scope.project_id)
        auth = Mock(return_value=True)
        reader = TextIntentReader(self.host, self.store, scope=scope, media="image",
                                  account="account", token="i"*32, authorized=auth)
        query = ["image-v1", *reader.prefix[1:], "task"]
        raw = json.dumps(query).encode()
        self.assertEqual(json.loads(reader._read(raw)), [query, self.expected,
                         ["edit", self.scope.revision_id, self.pin.artifact_id, self.pin.sha256]])
        for invalid in (query + [self.scope.revision_id], [*reader.prefix, "task"],
                        [*query[:3], "another", *query[4:]]):
            with self.assertRaises(ValueError):
                reader._read(json.dumps(invalid).encode())
        other = replace(scope, project_id="another")
        with self.assertRaises(ProjectMismatch):
            self.host.load(self.store, media="image", scope=other, account="account",
                           task="task", resolve_image=True)
        auth.side_effect = [True, False]
        with self.assertRaises(ValueError):
            reader._read(raw)
        auth.side_effect = None
        self.record.request_params["project_input"]["scope"]["revision_id"] = str(UUID(int=8))
        with self.assertRaises(ProjectMismatch):
            reader._read(raw)

    def test_original_requires_pinned_index_and_live_grant_after_download(self):
        from contextlib import nullcontext
        from io import BytesIO
        from muse_lookup import ProjectOriginalReader
        scope = TextScope(self.scope.organization_id, self.scope.user_id, self.scope.project_id)
        self.record.status, self.record.phase, self.record.artifact_id = "queued", "", None
        orders = Mock(media="image")
        orders.recover.return_value = self.queued
        self.host.dispatch(self.store, orders, lambda *a, **kw: self.queued, task="task", **self.scope_args)
        auth = Mock(return_value=True)
        studio = Mock(scope=self.scope)
        reader = ProjectOriginalReader(self.host, self.store, scope=scope, media="image",
                                       account="account", token="o"*32, authorized=auth,
                                       studio=lambda sc: nullcontext(studio))
        query = [*reader.prefix, "task", "key", self.expected["input_sha256"], "edit",
                 self.scope.revision_id, "0", self.pin.artifact_id, self.pin.sha256]
        raw = json.dumps(query).encode()
        for i, value in ((0, "project-input-v1"), (9, "reference"), (11, "1"), (11, "-1"),
                         (11, "00"), (12, "other"), (13, "2"*64)):
            fields = query.copy()
            fields[i] = value
            with self.assertRaises((ValueError, IndexError)):
                reader._read(json.dumps(fields).encode())
        studio.read.assert_not_called()
        stream = BytesIO(b"x"*self.pin.size)
        studio.read.return_value = stream
        auth.side_effect = [True, True, False]
        with self.assertRaises(ValueError):
            reader._read(raw)
        studio.read.assert_called_once_with(self.pin, purpose="edit")
        self.assertTrue(stream.closed)
        auth.side_effect = None

        def cancel(*args, **kwargs):
            self.record.status = "canceled"
            return BytesIO(b"x"*self.pin.size)

        studio.read.side_effect = cancel
        with self.assertRaises(ValueError):
            reader._read(raw)

    def test_private_project_input(self):
        from muse_lookup import TextInputReader
        from muse_project import project_pins

        scope = TextScope(self.scope.organization_id, self.scope.user_id, self.scope.project_id)
        auth = Mock(return_value=True)
        reader = TextInputReader(self.host, self.store, scope=scope, media="image",
                                 account="account", token="i"*32, authorized=auth)
        query = ["project-input-v1", *reader.prefix[1:], "task", "key",
                 self.expected["input_sha256"], "edit", self.scope.revision_id]
        raw = json.dumps(query).encode()
        self.record.status, self.record.phase, self.record.artifact_id = "queued", "", None
        with self.assertRaises(ValueError):
            reader._read(raw)
        orders = Mock(media="image")
        orders.recover.return_value = self.queued
        self.host.dispatch(self.store, orders, lambda *a, **kw: self.queued, task="task", **self.scope_args)
        self.assertEqual(json.loads(reader._read(raw)), [query, self.params])
        for index, value in ((0, "input-v1"), (7, "other"), (8, "2"*64), (9, "reference"),
                             (10, str(UUID(int=9))), (10, None)):
            wrong = query.copy()
            wrong[index] = value
            with self.assertRaises(ValueError):
                reader._read(json.dumps(wrong).encode())
        auth.side_effect = [True, False]
        with self.assertRaises(ValueError):
            reader._read(raw)
        auth.side_effect = None
        self.record.status = "canceled"
        with self.assertRaises(ValueError):
            reader._read(raw)
        self.params["project_input"]["url"] = "unexpected"
        with self.assertRaises(ProjectMismatch):
            project_pins(self.scope, self.params, purpose="edit", image=True)

    def test_submission_requires_acknowledged_unaccepted_order(self):
        row = self.prepare()
        with self.assertRaises(ProjectMismatch):
            self.host.require_submission(row)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE muse_project_intents SET attempted=1")
            db.commit()
            with self.assertRaises(ProjectMismatch):
                self.host.require_submission(row)
            db.execute("""INSERT INTO muse_project_receipts(org,media,task,account,call_id,state,reason)
                          SELECT org,media,task,'account','local','queued','' FROM muse_project_intents""")
            db.commit()
            self.host.require_submission(row)
            for state, job in (("queued", "assigned"), ("acceptance_unknown", "assigned"),
                               ("running", None), ("failed", None), ("succeeded", None)):
                db.execute("UPDATE muse_project_receipts SET state=?,job=?", (state, job))
                db.commit()
                with self.assertRaises(ProjectMismatch):
                    self.host.require_submission(row)

    def test_registered_frame_requires_one_explicit_output(self):
        task = "imgtask-0123456789abcdef"
        item = dict(index=1, artifact_id=self.pin.artifact_id, sha256=self.pin.sha256,
                    validation="passed", delivery="validated")
        result = dict(item, outputs=[item], task_id=task, project_id=self.scope.project_id, status="completed")
        frame = RegisteredFrame.from_result(result, self.scope, task, 1)
        self.assertEqual(frame, RegisteredFrame(task, 1, self.pin.artifact_id, self.pin.sha256))
        for change in (dict(outputs=[]), dict(outputs=[item, item]), dict(outputs=[dict(item, index=0)]),
                       dict(outputs=[dict(item, delivery="original_only")]), dict(error="not_ready"),
                       dict(outputs=[dict(item, validation="failed")]), dict(task_id="other"),
                       dict(project_id="other"), dict(status="running"), dict(artifact_id="other"),
                       dict(sha256="0"*64)):
            with self.assertRaises(ProjectMismatch):
                RegisteredFrame.from_result(dict(result, **change), self.scope, task, 1)
        with self.assertRaises(ProjectMismatch):
            RegisteredFrame.from_result(result, self.scope, task, True)

    def test_first_frame_rechecks_owner_and_fixed_reference(self):
        task = "imgtask-0123456789abcdef"
        self.record.task_id = task
        self.record.idempotency_key = "frame-key"
        expected = dict(self.expected, domain_task_id=task, idempotency_key="frame-key")
        self.host.prepare(self.store, media="image", expected=expected, **self.scope_args)
        item = dict(index=1, artifact_id=self.pin.artifact_id, sha256=self.pin.sha256,
                    validation="passed", delivery="validated")
        result = dict(item, outputs=[item], task_id=task, project_id=self.scope.project_id, status="completed")
        frame = RegisteredFrame.from_result(result, self.scope, task, 1)
        version = self.pin.artifact_id.removeprefix("vfa1_")
        ref = dict(version_id=version, artifact_id="artifact", store_id="store")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO muse_project_receipts VALUES(?,?,?,?,?,?,?,?)",
                       (self.scope.organization_id, "image", task, "call", "account", "job", "succeeded", ""))
            db.execute("INSERT INTO muse_project_results VALUES(?,?,?)", ("call", 1, self.pin.sha256))
            db.execute("""INSERT INTO muse_uploads(call_id,slot,write_id,upload,artifact,version,ref)
                          VALUES(?,?,?,?,?,?,?)""", ("call", 1, "write", "upload", "artifact", version, json.dumps(ref)))

        def select(version, read):
            return self.host.select_frame(self.store, artifact_id=version, read_result=read, **self.scope_args)

        self.assertEqual(select(frame.artifact_id, lambda *_: result)[0], frame)
        installed = TextScope(self.scope.organization_id, self.scope.user_id, self.scope.project_id)
        self.assertEqual(self.host.select_frame(self.store, scope=installed, account="account",
                                              artifact_id=frame.artifact_id, read_result=lambda *_: result)[0], frame)
        with self.assertRaises(ProjectMismatch):
            self.host.select_frame(self.store, scope=replace(installed, project_id="other"), account="account",
                                   artifact_id=frame.artifact_id, read_result=lambda *_: result)
        with self.assertRaises(ProjectMismatch):
            select(frame.artifact_id, lambda *_: dict(result, status="failed"))
        with self.assertRaises(ProjectMismatch):
            select("vfa1_00000000-0000-7000-8000-000000000002", lambda *_: result)

        def resolve(read):
            return ProjectJournal(self.path).resolve_frame(self.store, frame=frame, read_result=read,
                                                          **self.scope_args)

        def changed_owner(*_):
            self.record.request_params["channel_authority"] = dict(self.owner, user_id="other")
            return result

        self.assertEqual(resolve(lambda *_: result), dict(id="call", slot=1, sha256=self.pin.sha256))
        with self.subTest("owner"), self.assertRaisesRegex(ProjectMismatch, "wrong_task_owner"):
            resolve(changed_owner)
        self.record.request_params["channel_authority"] = self.owner
        for field in ("artifact_id", "version_id"):
            with self.subTest(field=field):
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("UPDATE muse_uploads SET ref=? WHERE call_id='call'",
                               (json.dumps(dict(ref, **{field: "other"})),))
                with self.assertRaisesRegex(ProjectMismatch, "wrong_input_version"):
                    resolve(lambda *_: result)

    def test_project_preflight_does_not_consume_attempt(self):
        params = dict(self.params, budget_limit=10)
        self.record.request_params = dict(params, channel_authority=self.owner)
        intent = Orders._intent(task="task", model=self.record.model, account="account",
                                key="key", operation="edit", parameters=params)
        from muse_task import load_project_task
        loaded = load_project_task(self.store, media="image", expected=intent, **self.scope_args)
        host = ProjectJournal(self.path.with_name("legacy.db"))
        with self.assertRaises(ProjectMismatch):
            host.prepare(self.store, media="image", expected=intent, **self.scope_args)
        with closing(sqlite3.connect(host.path)) as db, db:
            self.assertEqual(db.execute("SELECT count(*) FROM muse_project_intents").fetchone(), (0,))
            db.execute("INSERT INTO muse_project_intents VALUES (?,?,?,?,?,0)",
                       (self.scope.organization_id, "image", "task", "key", host._encode(loaded)))
        orders = Mock(media="image")
        send = Mock()
        args = dict(task="task", **self.scope_args)
        with self.assertRaises(ProjectMismatch):
            host.dispatch(self.store, orders, send, **args)
        send.assert_not_called()
        orders.recover.assert_not_called()
        with closing(sqlite3.connect(host.path)) as db, db:
            self.assertEqual(db.execute("SELECT attempted FROM muse_project_intents").fetchone(), (0,))
            db.execute("UPDATE muse_project_intents SET attempted=1")
        orders.recover.return_value = self.queued
        self.assertEqual(host.dispatch(self.store, orders, send, **args), self.queued)
        orders.recover.assert_called_once_with(**loaded.arguments())
        send.assert_not_called()

    def test_missing_domain_owner_blocks_admission_dispatch_and_restart(self):
        for media in ("image", "video"):
            args = dict(task="task", **self.scope_args) if media == "image" else self.prepare_video()
            restarted = ProjectJournal(self.path)
            loaded = restarted.load(self.store, media=media, **args)
            record = self.store.get.return_value
            orders = Mock(media=media)
            send = Mock()
            for owner in (None, {}, dict(self.owner, user_id="other"),
                          dict(self.owner, organization_id="other")):
                with self.subTest(media=media, owner=owner):
                    if media == "image":
                        record.request_params["channel_authority"] = owner
                    else:
                        record.authority = owner
                    with self.assertRaisesRegex(ProjectMismatch, "wrong_task_owner"):
                        restarted.prepare(self.store, media=media, scope=args["scope"],
                                          account=args["account"], expected=loaded.binding()["intent"])
                    with self.assertRaisesRegex(ProjectMismatch, "wrong_task_owner"):
                        restarted.dispatch(self.store, orders, send, **args)
                    with self.assertRaisesRegex(ProjectMismatch, "wrong_task_owner"):
                        restarted.recover(self.store, orders, **args)
                    send.assert_not_called()
                    orders.recover.assert_not_called()
            with closing(sqlite3.connect(self.path)) as db:
                self.assertEqual(db.execute("SELECT attempted FROM muse_project_intents WHERE media=?",
                                            (media,)).fetchall(), [(0,)])

    def test_owner_changed_during_channel_io(self):
        for media in ("image", "video"):
            args = dict(task="task", **self.scope_args) if media == "image" else self.prepare_video()
            record = self.store.get.return_value

            def owner(value):
                if media == "image":
                    record.request_params["channel_authority"] = value
                else:
                    record.authority = value

            for phase in ("lookup", "primary", "secondary"):
                with self.subTest(media=media, phase=phase):
                    owner(self.owner)
                    orders = Mock(media=media)

                    def lookup(**kwargs):
                        if phase == "lookup":
                            owner(dict(self.owner, user_id="other"))
                        return dict(schema_version=1, media=media, call_id=media + "-call",
                                    state="succeeded", accepted=True, provider_job_id="job",
                                    reason_code="")

                    def download(call, slot):
                        owner(None)
                        return b"private", {"output_count": 2}

                    orders.recover.side_effect = lookup
                    orders.result_with_info.side_effect = download
                    slot = 1 if phase == "secondary" else 0
                    with self.assertRaisesRegex(ProjectMismatch, "wrong_task_owner"):
                        ProjectJournal(self.path).result(self.store, orders, slot=slot, **args)
                    if phase == "lookup":
                        orders.result_with_info.assert_not_called()
                    with closing(sqlite3.connect(self.path)) as db:
                        for table in ("muse_project_results", "muse_manifests",
                                      "muse_video_info", "muse_image_info"):
                            self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone(), (0,))
                        if phase == "lookup":
                            self.assertIsNone(db.execute("SELECT 1 FROM muse_project_receipts WHERE media=?",
                                                         (media,)).fetchone())

    def test_persistent_identity(self):
        self.prepare()
        restarted = ProjectJournal(self.path)
        args = dict(media="image", task="task", **self.scope_args)
        self.assertEqual(restarted.load(self.store, **args).binding()["intent"], self.expected)
        with closing(sqlite3.connect(self.path)) as db:
            text, = db.execute("SELECT binding FROM muse_project_intents").fetchone()
            self.assertNotIn("secret prompt", text)
            self.assertNotIn(self.pin.path, text)
            self.assertNotIn("parameters", json.loads(text))
        self.store.reset_mock()
        for change in [dict(account="other"), dict(media="video"), dict(task="another"),
                       dict(scope=replace(self.scope, user_id="other")),
                       dict(scope=replace(self.scope, project_id="other")),
                       dict(scope=replace(self.scope, revision_id="other"))]:
            with self.assertRaises(ProjectMismatch):
                restarted.load(self.store, **dict(args, **change))
        self.store.get.assert_not_called()
        self.params["prompt"] = "replaced"
        self.record.request_params["prompt"] = "replaced"
        with self.assertRaises(ProjectMismatch):
            restarted.load(self.store, **args)
        self.expected = Orders._intent(task="task", model=self.record.model, account="account",
                                       key="key", operation="edit", parameters=self.params)
        with self.assertRaises(ProjectMismatch):
            self.prepare()
        self.record.task_id = self.expected["domain_task_id"] = "other"
        with self.assertRaises(ProjectMismatch):
            self.prepare()

    def test_text_bindings_cannot_drop_sources(self):
        scope = TextScope(self.scope.organization_id, self.scope.user_id, self.scope.project_id)
        for media in ("image", "video"):
            selector = "engine" if media == "image" else "route"
            model = "muse-" + media + "-2"
            task = "text-" + media
            prompt = {selector: "muse", "model": model, "project_id": scope.project_id,
                      "prompt": "湖面日出", "aspect_ratio": "16:9"}
            if media == "video":
                prompt["duration_seconds"] = 5

            def prepare(params):
                intent = Orders._intent(task=task, model=model, account="account", key=task,
                                        operation="generate", parameters=params)
                self.store.get.return_value = SimpleNamespace(
                    task_id=task, video_task_id=task, project_id=scope.project_id, model=model,
                    engine="muse", service="muse", request_params=dict(params, channel_authority=self.owner),
                    request=params, authority=self.owner,
                    input_digest=intent["input_sha256"], idempotency_key=task)
                return self.host.prepare(self.store, media=media, scope=scope,
                                         account="account", expected=intent)

            for change in (dict(artifact_id=self.pin.artifact_id), dict(project_input={}),
                           dict(project_id="other"), dict(prompt=" "), dict(first_frame="other"),
                           dict(duration_seconds=True), dict(aspect_ratio={"x": 1})):
                with self.assertRaisesRegex(ProjectMismatch, "invalid_text_input"):
                    prepare(dict(prompt, **change))
            task_data = prepare(prompt)
            self.assertEqual(task_data.binding()["kind"], "text")
            self.assertNotIn("revision_id", task_data.binding()["scope"])
            self.assertNotIn("artifact_id", task_data.binding())
            with self.assertRaises(ProjectMismatch):
                task_data.read_original(None)
            with self.assertRaises(ProjectMismatch):
                self.host.load(self.store, media=media, task=task, **self.scope_args)
            fresh = ProjectJournal(self.path).load(self.store, media=media, scope=scope,
                                                   account="account", task=task)
            self.assertEqual(fresh.arguments()["parameters"], prompt)

    def test_pre_send_crash_and_missing_journal(self):
        orders = Mock(media="image")
        orders.recover.side_effect = httpx.HTTPStatusError("missing", request=None, response=None)
        restarted = ProjectJournal(self.path)
        with self.assertRaises(httpx.HTTPStatusError):
            restarted.recover(self.store, orders, task="task", **self.scope_args)
        orders.recover.assert_called_once()
        orders.submit.assert_not_called()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT attempted FROM muse_project_intents").fetchone(), (0,))
        empty = ProjectJournal(self.path.with_name("empty.db"))
        with self.assertRaises(ProjectMismatch):
            empty.recover(self.store, orders, task="task", **self.scope_args)
        orders.recover.assert_called_once()

    def test_interruption_never_resends(self):
        # The channel never received the first POST. Even a subsequent 404
        # must not automatically re-arm an uncertain submission.
        def lookup(request):
            self.assertEqual(request.method, "GET")
            self.assertIn("X-Muse-Expected-Intent", request.headers)
            return httpx.Response(404)

        send = Mock(side_effect=InterruptedError)
        with httpx.Client(base_url="https://local.invalid", transport=httpx.MockTransport(lookup)) as client:
            orders = Orders(client, "image")
            with self.assertRaises(InterruptedError):
                self.host.dispatch(self.store, orders, send, task="task", **self.scope_args)
            self.prepare()
            for _ in range(2):
                with self.assertRaises(httpx.HTTPStatusError) as exc:
                    ProjectJournal(self.path).dispatch(self.store, orders, send, task="task", **self.scope_args)
                self.assertEqual(exc.exception.response.status_code, 404)
        send.assert_called_once()

    def test_owner_changed_after_submit_preserves_only_pending_receipt(self):
        for media in ("image", "video"):
            args = dict(task="task", **self.scope_args) if media == "image" else self.prepare_video()
            record = self.store.get.return_value
            receipt = dict(self.queued, media=media, call_id=media + "-call", state="running",
                           accepted=True, provider_job_id="job")
            orders = Mock(media=media)

            def set_owner(value):
                if media == "image":
                    record.request_params["channel_authority"] = value
                else:
                    record.authority = value

            def submit(*unused, **kwargs):
                set_owner(None)
                return receipt

            send = Mock(side_effect=submit)
            with self.assertRaisesRegex(ProjectMismatch, "wrong_task_owner"):
                self.host.dispatch(self.store, orders, send, **args)
            orders.recover.assert_not_called()
            with closing(sqlite3.connect(self.path)) as db:
                self.assertEqual(db.execute("SELECT call_id FROM muse_pending_receipts WHERE media=?",
                                            (media,)).fetchone(), (receipt["call_id"],))
                self.assertIsNone(db.execute("SELECT 1 FROM muse_project_receipts WHERE media=?",
                                             (media,)).fetchone())
            set_owner(self.owner)
            orders.recover.return_value = receipt
            recovered = ProjectJournal(self.path).dispatch(self.store, orders, send, **args)
            self.assertEqual(recovered, receipt)
            send.assert_called_once()
            orders.recover.assert_called_once()

    def test_first_receipt_survives_interrupted_verification(self):
        for media in ("image", "video"):
            args = dict(task="task", **self.scope_args) if media == "image" else self.prepare_video()
            first = dict(self.queued, media=media, call_id=media + "-call", state="running",
                         accepted=True, provider_job_id="original-job")
            send = Mock(return_value=first)
            orders = Mock(media=media)
            orders.recover.side_effect = TimeoutError
            with self.assertRaises(TimeoutError):
                self.host.dispatch(self.store, orders, send, **args)
            with closing(sqlite3.connect(self.path)) as db:
                self.assertFalse(db.execute("SELECT 1 FROM muse_project_receipts WHERE media=?", (media,)).fetchone())
            orders.recover.side_effect = None
            for changed in (dict(call_id="replacement"), dict(provider_job_id="replacement")):
                orders.recover.return_value = dict(first, **changed)
                with self.subTest(media=media, changed=changed), self.assertRaisesRegex(
                        ProjectMismatch, "conflicting_project_receipt"):
                    ProjectJournal(self.path).dispatch(self.store, orders, send, **args)
            orders.recover.return_value = dict(first, state="succeeded")
            self.assertEqual(ProjectJournal(self.path).dispatch(self.store, orders, send, **args),
                             orders.recover.return_value)
            send.assert_called_once()

    def test_lookup_while_first_response_is_in_flight(self):
        args = dict(task="task", **self.scope_args)
        running = dict(self.queued, state="running", accepted=True, provider_job_id="job")
        orders = Mock(media="image")
        orders.recover.return_value = running

        def send(*unused, **kwargs):
            self.host.recover(self.store, orders, **args)
            return self.queued

        self.assertEqual(self.host.dispatch(self.store, orders, send, **args), running)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertFalse(db.execute("SELECT 1 FROM muse_pending_receipts").fetchone())
            self.assertEqual(db.execute("SELECT job,state FROM muse_project_receipts").fetchone(), ("job", "running"))

    def test_competing_workers(self):
        barrier = threading.Barrier(8)
        send = Mock(return_value=self.queued)
        def worker(_):
            host = ProjectJournal(self.path)
            orders = SimpleNamespace(media="image", recover=lambda **kw: self.queued)
            barrier.wait(timeout=15)
            return host.dispatch(self.store, orders, send, task="task", **self.scope_args)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(worker, range(8)))
        send.assert_called_once()
        self.assertEqual(results, [self.queued] * 8)

    def test_history_repair_and_stale_receipts(self):
        record = self.record
        record.request_params = dict(self.params, channel_authority=dict(
            user_id=self.scope.user_id, organization_id=self.scope.organization_id))
        record.status, record.phase, record.artifact_id = "queued", None, None

        class Store:
            def get(self, task):
                return record

            def sync_muse_history(self, task, project):
                change = project(record)
                if change:
                    record.status, record.phase = change

        store = Store()
        orders = Mock(media="image")
        args = dict(task="task", **self.scope_args)
        accepted = dict(self.queued, state="running", accepted=True, provider_job_id="job")
        orders.recover.return_value = dict(accepted, state="collecting")
        self.host.recover(self.store, orders, **args)
        ProjectJournal(self.path).recover(store, orders, **args)
        self.assertEqual((record.status, record.phase), ("running", "muse_collecting"))
        orders.recover.return_value = accepted
        with self.assertRaisesRegex(ProjectMismatch, "conflicting_project_receipt"):
            self.host.recover(store, orders, **args)
        orders.recover.return_value = dict(accepted, state="succeeded")
        record.status = "failed"
        with self.assertRaisesRegex(ProjectMismatch, "conflicting_domain_status"):
            self.host.recover(store, orders, **args)
        record.status = "running"
        record.request_params["channel_authority"]["user_id"] = "other"
        with self.assertRaisesRegex(ProjectMismatch, "wrong_task_owner"):
            self.host.recover(store, orders, **args)
        self.assertEqual(record.phase, "muse_collecting")

    def test_replaced_receipts_and_slots(self):
        orders = Mock(media="image")
        orders.recover.return_value = dict(self.queued, call_id="another")
        send = Mock(return_value=self.queued)
        args = dict(task="task", **self.scope_args)
        with self.assertRaisesRegex(ProjectMismatch, "conflicting_project_receipt"):
            self.host.dispatch(self.store, orders, send, **args)
        orders.recover.return_value = self.queued
        self.host.dispatch(self.store, orders, send, **args)
        send.assert_called_once()
        accepted = dict(self.queued, state="running", accepted=True, provider_job_id="job")
        orders.recover.return_value = accepted
        self.host.recover(self.store, orders, **args)
        for changed in (self.queued, dict(accepted, call_id="other"), dict(accepted, provider_job_id="other")):
            orders.recover.return_value = changed
            with self.assertRaisesRegex(ProjectMismatch, "conflicting_project_receipt"):
                ProjectJournal(self.path).recover(self.store, orders, **args)
        orders.recover.return_value = dict(accepted, state="succeeded")
        orders.result_with_info.return_value = b"first", {"width": 10}
        self.assertEqual(self.host.result(self.store, orders, **args), b"first")
        orders.result_with_info.return_value = b"second", {"width": 20}
        self.assertEqual(self.host.result(self.store, orders, slot=1, **args), b"second")
        with self.assertRaisesRegex(ProjectMismatch, "conflicting_original"):
            ProjectJournal(self.path).result(self.store, orders, **args)
        orders.result_with_info.return_value = b"first", {"width": 10}
        self.assertEqual(ProjectJournal(self.path).result(self.store, orders, **args), b"first")
        orders.recover.return_value = accepted
        with self.assertRaisesRegex(ProjectMismatch, "conflicting_project_receipt"):
            self.host.recover(self.store, orders, **args)

    def test_manifest_size_is_immutable(self):
        orders = Mock(media="image")
        orders.recover.return_value = dict(self.queued, state="succeeded", accepted=True, provider_job_id="job")
        args = dict(task="task", **self.scope_args)
        orders.result_with_info.return_value = b"first", {"output_count": 2}
        self.host.result(self.store, orders, **args)
        orders.result_with_info.return_value = b"first", {"output_count": 1}
        with self.assertRaisesRegex(ProjectMismatch, "conflicting_output_count"):
            ProjectJournal(self.path).result(self.store, orders, **args)
        self.assertEqual(self.host.image_info(self.store, **args)["output_count"], 2)

    def test_manifest_survives_mixed_version_recovery(self):
        orders = Mock(media="image")
        orders.recover.return_value = dict(self.queued, state="succeeded", accepted=True, provider_job_id="job")
        args = dict(task="task", **self.scope_args)
        data = sample("PNG")
        info = inspect_image(data, "image/png")
        manifest = ImageOriginal("local", 0, sha256(data).hexdigest(), len(data), 16, 8)
        orders.result_with_info.return_value = data, info
        self.host.result(self.store, orders, expected_image=manifest, **args)
        expected = dict(info, manifest_verified=True, output_count=2, size=len(data))
        orders.result_with_info.return_value = data, dict(info, output_count=2)
        ProjectJournal(self.path).result(self.store, orders, **args)
        self.assertEqual(self.host.image_info(self.store, **args), expected)
        orders.result_with_info.return_value = data, info
        ProjectJournal(self.path).result(self.store, orders, expected_image=manifest, **args)
        self.assertEqual(self.host.image_info(self.store, **args), expected)
        with self.assertRaisesRegex(ProjectMismatch, "conflicting_output_count"):
            ProjectJournal(self.path).result(self.store, orders, slot=2, **args)
        with self.assertRaisesRegex(ProjectMismatch, "original_unavailable"):
            self.host.image_info(self.store, slot=2, **args)

    def test_late_manifest_cannot_exclude_a_saved_slot(self):
        orders = Mock(media="image")
        orders.recover.return_value = dict(self.queued, state="succeeded", accepted=True, provider_job_id="job")
        args = dict(task="task", **self.scope_args)
        orders.result_with_info.return_value = b"second", {"width": 10}
        self.host.result(self.store, orders, slot=1, **args)
        orders.result_with_info.return_value = b"first", {"width": 10, "output_count": 1}
        with self.assertRaisesRegex(ProjectMismatch, "conflicting_output_count"):
            ProjectJournal(self.path).result(self.store, orders, **args)
        orders.result_with_info.return_value = b"first", {"width": 10, "output_count": 2}
        ProjectJournal(self.path).result(self.store, orders, **args)
        self.assertEqual(self.host.image_info(self.store, **args)["output_count"], 2)

    def prepare_video(self, frame=None):
        scope = TextScope(self.scope.organization_id, self.scope.user_id, self.scope.project_id)
        task = "video-race"
        params = dict(route="muse", model="muse-video-2", project_id=scope.project_id,
                      prompt="lake", duration_seconds=5, aspect_ratio="16:9")
        if frame:
            params.update(image_output=asdict(frame), artifact_id=frame.artifact_id)
        intent = Orders._intent(task=task, model=params["model"], account="account", key=task,
                                operation="generate", parameters=params)
        self.store.get.return_value = SimpleNamespace(
            video_task_id=task, project_id=scope.project_id, model=params["model"], service="muse",
            request=params, authority=self.owner, input_digest=intent["input_sha256"], idempotency_key=task)
        self.host.prepare(self.store, media="video", scope=scope, account="account", expected=intent)
        return dict(task=task, scope=scope, account="account")

    @unittest.skipUnless(os.getenv("MUSE_LOCAL_FIXTURES"), "requires I5 and V4 archives")
    def test_registered_frame_comparison(self):
        from muse_video import inspect_video
        root = Path(os.environ["MUSE_LOCAL_FIXTURES"])
        source = (root / "I5-iceland.webp").read_bytes()
        video = (root / "V4-iceland-original.mp4").read_bytes()
        silent = (root / "V4-iceland.mp4").read_bytes()
        frame = RegisteredFrame("imgtask-0123456789abcdef", 0, self.pin.artifact_id, sha256(source).hexdigest())
        args = self.prepare_video(frame)
        orders = Mock(media="video")
        orders.recover.return_value = dict(schema_version=1, media="video", call_id="video-call",
                                           state="succeeded", accepted=True, provider_job_id="video-job",
                                           reason_code="")
        orders.result_with_info.return_value = video, dict(inspect_video(video), output_count=1)
        self.host.result(self.store, orders, **args)
        def review(image=source, movie=video, allow=lambda *_: True, slot=0):
            return ProjectJournal(self.path).compare_first_frame(
                self.store, **args, source=image, video=movie, authorize=allow, slot=slot)
        info = review()
        self.assertAlmostEqual(info["ssim"], 0.926935, delta=0.002)
        self.assertEqual((info["frame_index"], info["duration_ms"], info["frames"]), (0, 5000, 120))
        self.assertEqual(info["source_sha256"], frame.sha256)
        self.assertEqual(info["video_sha256"], sha256(video).hexdigest())
        self.assertEqual(len(info["audio_tracks"]), 1)
        with self.assertRaisesRegex(ProjectMismatch, "wrong_first_frame"):
            review(image=source[:-1])
        with self.assertRaisesRegex(ProjectMismatch, "wrong_video_original"):
            review(movie=silent)
        with self.assertRaisesRegex(ProjectMismatch, "original_unavailable"):
            review(slot=1)
        with self.assertRaisesRegex(ProjectMismatch, "review_authorization_required"):
            review(allow=Mock(side_effect=[True, False]))
        orders.result_with_info.assert_called_once()

    def test_concurrent_video_manifest_and_legacy_slot(self):
        args = self.prepare_video()
        ctx = multiprocessing.get_context("spawn")
        with ctx.Manager() as manager, ProcessPoolExecutor(max_workers=2, mp_context=ctx) as pool:
            barrier = manager.Barrier(2)
            jobs = [pool.submit(_video_recovery, self.path, self.store.get.return_value,
                                args, barrier, slot) for slot in (0, 1)]
            results = [job.result(timeout=30) for job in jobs]
        self.assertCountEqual(results, ["saved", "conflicting_output_count"])
        restarted = ProjectJournal(self.path)
        winner = results.index("saved")
        info = restarted.video_info(self.store, slot=winner, **args)
        self.assertEqual(info.get("output_count"), 1 if winner == 0 else None)
        with self.assertRaisesRegex(ProjectMismatch, "original_unavailable"):
            restarted.video_info(self.store, slot=1 - winner, **args)

    def test_image_manifest_before_persistence(self):
        orders = Mock(media="image")
        orders.recover.return_value = dict(self.queued, state="succeeded", accepted=True, provider_job_id="job")
        args = dict(task="task", **self.scope_args)
        data = sample("PNG")
        info = inspect_image(data, "image/png")
        manifest = ImageOriginal("local", 0, sha256(data).hexdigest(), len(data), 16, 8)
        orders.result_with_info.return_value = data, info
        for changes in (dict(call_id="other"), dict(slot=1), dict(width=32), dict(height=16),
                        dict(size=len(data)+1), dict(sha256="a"*64)):
            with self.assertRaisesRegex(ValueError, "image_manifest_mismatch"):
                self.host.result(self.store, orders, expected_image=replace(manifest, **changes), **args)
        with self.assertRaisesRegex(ProjectMismatch, "original_unavailable"):
            self.host.image_info(self.store, **args)
        self.host.result(self.store, orders, **args)
        self.assertFalse(self.host.image_info(self.store, **args)["manifest_verified"])
        self.assertEqual(self.host.result(self.store, orders, expected_image=manifest, **args), data)
        restarted = ProjectJournal(self.path)
        restarted.result(self.store, orders, **args)
        self.assertEqual(restarted.image_info(self.store, **args), dict(info, manifest_verified=True))
        for change in (dict(scope=replace(self.scope, user_id="another")), dict(slot=1)):
            with self.assertRaises(ProjectMismatch):
                restarted.image_info(self.store, **dict(args, **change))
