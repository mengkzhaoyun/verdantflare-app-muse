import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

from muse_composer import ComposerStopped, Trace
from muse_dispatch import (_save_receipt, _scope_id, collect_stored, dispatch_stored,
                           render_message, stored_trace)


def source(media="image", purpose="generate", **options):
    model = "muse-" + media + "-2"
    params = {"model": model, "prompt": "山湖", "options": options}
    args = dict(parameters=params, model=model, operation="edit" if purpose == "edit" else "generate")
    binding = dict(scope=dict(organization_id="org", user_id="owner", project_id="project"),
                   intent=dict(domain_task_id="task", idempotency_key="key", channel_account_id="account",
                               model_id=model, operation=args["operation"], input_sha256="a"*64))
    return SimpleNamespace(media=media, purpose=purpose, pin=None, references=(), frame=None,
                           arguments=lambda: args, binding=lambda: binding)


class StoredDispatchTests(unittest.TestCase):
    def test_frame_transfer_rejects_short_replaced_and_invalid_originals(self):
        from hashlib import sha256
        import sys
        self.addCleanup(setattr, sys, "path", sys.path)
        sys.path = [*sys.path, str(Path(__file__).resolve().parents[1] / "python")]
        from muse_dispatch import DesktopStream
        data = b"not an image"
        expected = sha256(data).hexdigest()
        for size, raw, digest, error in (
                (0, b"", expected, "invalid_frame_transfer"),
                ((256 << 20)+1, b"", expected, "invalid_frame_transfer"),
                (len(data), data[:-1], expected, "incomplete_frame"),
                (len(data), data, "0"*64, "frame_changed"),
                (len(data), data, expected, "invalid_frame")):
            with self.subTest(error=error):
                source = io.BytesIO(size.to_bytes(4, "big")+raw)
                sink = io.BytesIO()
                with self.assertRaisesRegex(ComposerStopped, error):
                    DesktopStream(source, sink, binary=True).first_frame("proof", digest)
                self.assertEqual(json.loads(sink.getvalue()), ["proof", "frame-v1", "0"])

    def test_project_image_checks_slot_size_mime_and_digest(self):
        from hashlib import sha256
        import sys
        self.addCleanup(setattr, sys, "path", sys.path)
        sys.path = [*sys.path, str(Path(__file__).resolve().parents[1] / "python")]
        from muse_dispatch import DesktopStream
        data = b"RIFFunexpected"
        for size, mime, digest, error in (
                (len(data)+1, "image/webp", sha256(data).hexdigest(), "attachment_mismatch"),
                (len(data), "image/png", sha256(data).hexdigest(), "attachment_mismatch"),
                (len(data), "image/webp", "0"*64, "frame_changed"),
                (len(data), "image/webp", sha256(data).hexdigest(), "invalid_frame")):
            source = io.BytesIO(len(data).to_bytes(4, "big")+data)
            sink = io.BytesIO()
            pin = SimpleNamespace(size=size, mime=mime, sha256=digest)
            with self.assertRaisesRegex(ComposerStopped, error):
                DesktopStream(source, sink, binary=True).project_image("proof", 2, pin)
            self.assertEqual(json.loads(sink.getvalue()), ["proof", "project-image-v1", "2", "0"])

    def test_submission_refuses_stale_or_changed_work(self):
        import threading
        from muse_dispatch import serve_submission
        task = source()
        binding = task.binding()
        binding.update(media="image", kind="text", purpose="generate")
        binding["intent"]["schema_version"] = 1
        scope = _scope_id(binding["scope"])
        verified = "abcdefff-0000-4000-8000-000000000003"
        revision = "abcdefff-0000-4000-8000-000000000002"
        header = ["submit-text-v1", scope, verified, revision, "image", "account", "task", "key", "a"*64]
        with TemporaryDirectory() as tmp, patch("muse_dispatch.dispatch_task") as send:
            owner = SimpleNamespace(scope=scope, gate=threading.Lock(), verification_id=verified,
                                    revision=revision, checked=1, state="idle", online=True,
                                    session="", root=Path(tmp))
            (owner.root / scope).mkdir()
            load = Mock(return_value=task)
            observe = Mock()
            def run(fields):
                raw = json.dumps(fields).encode() + b"\n"
                serve_submission(owner, io.BytesIO(raw), io.BytesIO(), load=load, observe=observe)
            for index, value in [(0, "collect-v1"), (1, "0"*64), (2, revision), (3, verified), (4, "other")]:
                changed = header.copy()
                changed[index] = value
                with self.assertRaises(ComposerStopped):
                    run(changed)
            with self.assertRaises(ComposerStopped):
                run(header + ["unexpected prompt"])
            load.assert_not_called()
            for index, value in [(4, "video"), (5, "foreign"), (6, "another"), (7, "new"), (8, "b"*64)]:
                changed = header.copy()
                changed[index] = value
                with self.assertRaisesRegex(ComposerStopped, "submission_mismatch"):
                    run(changed)
            task.references = ("unexpected",)
            with self.assertRaisesRegex(ComposerStopped, "submission_mismatch"):
                run(header)
            task.references = ()
            trace = Trace("thread", "00000000-0000-4000-8000-000000000001",
                          "00000000-0000-4000-8000-000000000002", "call_"+"2"*32)
            _save_receipt(owner, "image", binding, render_message(task), "a"*64, trace)
            with self.assertRaisesRegex(ComposerStopped, "already_attempted"):
                run(header)
            send.assert_not_called()

    def test_private_observer_uses_exact_composer_input(self):
        import threading
        from muse_dispatch import serve_submission
        for media, frame in (("image", None), ("video", None), ("video", "b"*64)):
            task = source(media, "first_frame" if frame else "generate", aspect_ratio="16:9")
            binding = task.binding()
            binding.update(media=media, kind="task_output" if frame else "text", purpose=task.purpose)
            binding["intent"]["schema_version"] = 1
            if frame:
                task.frame = SimpleNamespace(sha256=frame)
            scope = _scope_id(binding["scope"])
            verified = "abcdefff-0000-4000-8000-000000000003"
            revision = "abcdefff-0000-4000-8000-000000000002"
            header = ["submit-frame-v1" if frame else "submit-text-v1", scope, verified, revision,
                      media, "account", "task", "key", "a"*64]
            if frame:
                header.append(frame)
            with TemporaryDirectory() as tmp, patch("muse_dispatch.dispatch_task") as send:
                owner = SimpleNamespace(scope=scope, gate=threading.Lock(), verification_id=verified,
                                        revision=revision, checked=1, state="idle", online=True,
                                        session="", root=Path(tmp))
                (owner.root / scope).mkdir()
                observe, page = Mock(), object()
                serve_submission(owner, io.BytesIO(json.dumps(header).encode()+b"\n"), io.BytesIO(),
                                 load=Mock(return_value=task), observe=observe)
                args = send.call_args.kwargs
                original = render_message(task)
                task.arguments()["parameters"]["prompt"] = "replacement"
                args["observe"](page)
                observe.assert_called_once_with(page, media=media, message=original, frame_digest=frame)
                self.assertEqual(args["render"](task), original)

    def test_original_requires_ledger_before_browser(self):
        from muse_dispatch import serve_original
        task = source()
        binding = task.binding()
        scope = _scope_id(binding["scope"])
        trace = Trace("thread", "00000000-0000-4000-8000-000000000001",
                      "00000000-0000-4000-8000-000000000002", "call_"+"2"*32)
        line = json.dumps(["collect-v1", scope, "image", "key", trace.job]).encode() + b"\n"
        with TemporaryDirectory() as root, patch("muse_worker.collect_original") as collect:
            owner = SimpleNamespace(scope=scope, root=Path(root))
            folder = owner.root / scope
            folder.mkdir()
            _save_receipt(owner, "image", binding, render_message(task), "a"*64, trace)
            for ack in (b"", b"\x00"):
                sink = io.BytesIO()
                with self.assertRaisesRegex(ComposerStopped, "original_receipt_mismatch"):
                    serve_original(owner, io.BytesIO(line + ack), sink)
                self.assertEqual(json.loads(sink.getvalue()), ["locate-v1", "image", "", trace.thread,
                                                               trace.message, trace.execution, trace.job])
            path, = folder.iterdir()
            path.write_text(json.dumps(json.loads(path.read_bytes())[:-1]))
            with self.assertRaisesRegex(ComposerStopped, "invalid_original"):
                serve_original(owner, io.BytesIO(line + b"\x01"), io.BytesIO())
            collect.assert_not_called()

    def test_video_delegate_restart_and_collection(self):
        from dataclasses import replace
        from muse_dispatch import serve_original
        task = source("video", duration_seconds=5)
        binding, message, proof = task.binding(), render_message(task), "a"*64
        scope = _scope_id(binding["scope"])
        job = "00000000-0000-4000-8000-000000000003"
        trace = Trace("thread", "00000000-0000-4000-8000-000000000001",
                      "00000000-0000-4000-8000-000000000002", job, "call_"+"2"*32)
        self.assertFalse(replace(trace, job=trace.delegate).matches("image"))
        self.assertFalse(replace(trace, job=trace.delegate).matches("video"))
        self.assertFalse(replace(trace, delegate=job).matches("video"))
        with TemporaryDirectory() as root, patch("muse_worker.collect_original") as collect:
            owner = SimpleNamespace(scope=scope, root=Path(root))
            (owner.root / scope).mkdir()
            _save_receipt(owner, "video", binding, message, proof, trace)
            path, = (owner.root / scope).iterdir()
            saved = path.read_bytes()
            owner = SimpleNamespace(scope=scope, root=Path(root))
            self.assertEqual(stored_trace(owner, task, message, proof, expected_job=job), trace)
            with self.assertRaises(ComposerStopped):
                stored_trace(owner, task, message, proof, expected_job=trace.delegate)
            for changed in (False, True):
                if changed:
                    path.write_bytes(saved.replace(trace.delegate.encode(), b"call_"+b"3"*32))
                    with self.assertRaises(ComposerStopped):
                        stored_trace(owner, task, message, proof)
                line = json.dumps(["collect-v1", scope, "video", "key", job]).encode()
                sink = io.BytesIO()
                serve_original(owner, io.BytesIO(line + bytes([10, 1, 1])), sink)
                args = collect.call_args.kwargs
                self.assertTrue(args["check_account"](proof))
                page = Mock()
                page.evaluate.return_value = message
                self.assertEqual(args["text"](page, proof, lambda: True), None if changed else message)
                for event in sink.getvalue().splitlines():
                    self.assertEqual(json.loads(event)[3:], [trace.thread, trace.message, trace.execution, job])

    def test_interrupted_message_survives_restart_without_resend_or_collection(self):
        from muse_dispatch import dispatch_task, stored_message
        from muse_response import MessageReceipt, SubmissionReview
        task = source()
        message = render_message(task)
        scope = _scope_id(task.binding()["scope"])
        proof = "a"*64
        mid = "00000000-0000-4000-8000-000000000001"
        review = SubmissionReview(None)
        review.before = frozenset()

        @contextmanager
        def session(owner, scope, *, check_account, claim, **kwargs):
            self.assertTrue(check_account(proof))

            def send(*args, **kw):
                if not claim("image", message, ()):
                    raise ComposerStopped("not_claimed")
                review.record_message(MessageReceipt(mid))
                raise ComposerStopped("interrupted")
            yield SimpleNamespace(send_once=send)

        stream = Mock()
        stream.exchange.return_value = True
        with TemporaryDirectory() as root, patch("muse_dispatch.managed_session", session):
            owner = SimpleNamespace(scope=scope, root=Path(root))
            folder = owner.root / scope
            folder.mkdir()
            for error in ("interrupted", "not_claimed"):
                with self.assertRaisesRegex(ComposerStopped, error):
                    dispatch_task(owner, task, reload_task=lambda: task, render=render_message,
                                  observe=Mock(), stream=stream, review=review)
                owner = SimpleNamespace(scope=scope, root=Path(root))
                self.assertEqual(stored_message(owner, task, message, proof), mid)
            path, = folder.iterdir()
            self.assertEqual(path.suffix, ".pending")
            for secret in (proof, "account", "owner", "山湖", "project", "task"):
                self.assertNotIn(secret.encode(), path.read_bytes())
            with self.assertRaises(ComposerStopped):
                stored_trace(owner, task, message, proof)
            for text, token in ((message+"x", proof), (message, "b"*64)):
                with self.assertRaises(ComposerStopped):
                    stored_message(owner, task, text, token)
            path.write_bytes(path.read_bytes().replace(mid.encode(), (mid[:-1]+"2").encode()))
            with self.assertRaises(ComposerStopped):
                stored_message(owner, task, message, proof)

    def test_private_receipt_restart(self):
        task = source()
        message = render_message(task)
        binding = task.binding()
        scope = _scope_id(binding["scope"])
        proof = "a"*64
        trace = Trace("thread", "00000000-0000-4000-8000-000000000001",
                      "00000000-0000-4000-8000-000000000002", "call_"+"2"*32)
        with TemporaryDirectory() as root:
            owner = SimpleNamespace(scope=scope, root=Path(root))
            folder = owner.root / scope
            folder.mkdir()
            _save_receipt(owner, "image", binding, message, proof, trace)
            path, = folder.iterdir()
            saved = path.read_bytes()
            for secret in (proof, "account", "user", "山湖", "project", "task"):
                self.assertNotIn(secret.encode(), saved)
            with self.assertRaises(FileExistsError):
                _save_receipt(owner, "image", binding, message, proof, trace)
            self.assertEqual(saved, path.read_bytes())
            another = SimpleNamespace(scope=scope, root=Path(root))
            self.assertEqual(stored_trace(another, task, message, proof), trace)
            for text, token, job in ((message+"x", proof, trace.job), (message, "b"*64, trace.job),
                                     (message, proof, "call_"+"3"*32)):
                with self.assertRaisesRegex(ComposerStopped, "receipt_unavailable"):
                    stored_trace(another, task, text, token, expected_job=job)
            journal = Mock()
            journal.load.return_value = task
            @contextmanager
            def blocked_session(owner, scope, *, check_account, claim, **kwargs):
                self.assertTrue(check_account(proof))
                def send(*args, **kw):
                    self.assertFalse(claim("image", message, ()))
                    raise ComposerStopped("not_claimed")
                yield SimpleNamespace(send_once=send)

            stream = Mock()
            stream.exchange.return_value = True
            with patch("muse_dispatch.managed_session", blocked_session):
                with self.assertRaisesRegex(ComposerStopped, "not_claimed"):
                    dispatch_stored(another, journal, Mock(), media="image", scope=object(), account="account",
                                    task_id="task", observe=Mock(), stream=stream)
            self.assertEqual([call.args[0][1] for call in stream.exchange.call_args_list], ["check", "ready"])
            with patch("muse_worker.collect_original") as collect:
                collect_stored(another, journal, Mock(), media="image", scope=object(), account="account",
                               task_id="task", job=trace.job, proof=proof, check_account=lambda _: True,
                               in_thread=Mock(), source=Mock(), sink=Mock())
                kwargs = collect.call_args.kwargs
                self.assertEqual(kwargs["trace"], trace)
                self.assertTrue(kwargs["check_account"](proof))
                binding["intent"]["input_sha256"] = "b"*64
                with self.assertRaisesRegex(ComposerStopped, "receipt_unavailable"):
                    stored_trace(another, task, message, proof)
                binding["intent"]["input_sha256"] = "a"*64
                path.write_bytes(saved.replace(b"thread", b"other"))
                with self.assertRaisesRegex(ComposerStopped, "receipt_unavailable"):
                    kwargs["check_account"](proof)

    def test_ordered_references_and_edit(self):
        task = source(purpose="reference", aspect_ratio="4:3")
        task.references = ("a", "b")
        self.assertEqual(render_message(task), "请按附件顺序使用参考图，生成一张图片。画面比例 4:3。\n山湖")
        task = source(purpose="edit")
        task.pin = "base"
        self.assertIn("编辑第一张", render_message(task))

    def test_no_silent_downgrade(self):
        for task in (source(duration_seconds=5), source(resolution="4k"),
                     source("video", "first_frame"), source("video", duration_seconds=True),
                     source("video", aspect_ratio="16:9 extra"), source(purpose="reference"),
                     source(purpose="edit"), source(approval=True), source(prompt="other")):
            with self.assertRaises(ComposerStopped):
                render_message(task)

    def test_stale_owner_or_parameters_stop_before_click(self):
        for reason in ("owner", "digest"):
            original, changed = source(), source()
            changed.binding()["intent"]["input_sha256"] = "b"*64
            journal, stream = Mock(), Mock()
            journal.load.side_effect = [original, original, changed if reason == "digest" else ValueError("changed")]
            stream.exchange.return_value = True
            clicked = []

            @contextmanager
            def session(owner, scope, *, check_account, **kwargs):
                self.assertTrue(check_account("proof"))
                def send(*args, **kw):
                    if not check_account("proof"):
                        raise ComposerStopped("owner_or_grant_changed")
                    clicked.append(True)
                yield SimpleNamespace(send_once=send)

            with patch("muse_dispatch.managed_session", session):
                with self.assertRaisesRegex(ComposerStopped, "owner_or_grant_changed"):
                    dispatch_stored(None, journal, Mock(), media="image", scope=object(),
                                    account="account", task_id="task", observe=Mock(), stream=stream)
            self.assertEqual(clicked, [])
            self.assertEqual([call.args[0][1] for call in stream.exchange.call_args_list], ["check", "ready"])
            stream.send.assert_not_called()
