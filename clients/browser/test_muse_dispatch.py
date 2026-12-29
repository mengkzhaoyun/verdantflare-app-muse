import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

from muse_composer import ComposerStopped
from muse_dispatch import dispatch_stored, render_message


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
