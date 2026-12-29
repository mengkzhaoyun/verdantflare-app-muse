"""Exercise the installed Image reader on loopback with a real isolated task store."""
from contextlib import contextmanager
import os
from pathlib import Path
import site
import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID


@contextmanager
def installed_project_reader(root, task, account, observe):
    from stored import stores
    from muse_composer import ComposerStopped
    from muse_input import installed_submission, text_loader
    from muse_installation import image_input_reader
    if os.getenv("MUSE_TEST_DEPS"):
        site.addsitedir(os.environ["MUSE_TEST_DEPS"])
    import uvicorn
    work = Path(root) / "image"
    work.mkdir()
    store, journal, _ = stores("image", work)
    scope = task.scope
    intent = task.binding()["intent"]
    authority = dict(organization_id=scope.organization_id, user_id=scope.user_id)
    params = task.arguments()["parameters"]
    with patch("src.tasks.uuid.uuid4", return_value=UUID("11111111-1111-4111-8111-111111111111")):
        task_id = store.create(scope.project_id, intent["idempotency_key"], "muse",
                               dict(params, channel_authority=authority), params["model"]).task_id
    assert task_id == intent["domain_task_id"]
    journal.prepare(store, media="image", scope=scope, account=account, expected=intent)
    receipt = dict(schema_version=1, media="image", call_id="original-call",
                   accepted=None, state="queued", reason_code="")
    orders = SimpleNamespace(media="image", recover=lambda **_: receipt)
    journal.dispatch(store, orders, lambda *a, **kw: receipt, scope=scope, account=account, task=task_id)

    token = "i"*32
    env = dict(MUSE_IMAGE_INPUT_TOKEN=token, MUSE_ORG=scope.organization_id,
               MUSE_USER=scope.user_id, MUSE_PROJECT=scope.project_id, MUSE_ACCOUNT=account,
               MUSE_IMAGE_JOURNAL=str(journal.path), IMAGE_ARTIFACT_ROOT=str(work),
               IMAGE_PROJECT_SERVICE_TOKEN="p"*32, IMAGE_PROJECT_SERVICE_URL="http://127.0.0.1:1")
    with patch.dict(os.environ, env), patch("src.channel_authority.authorize", return_value=authority) as auth, \
            patch("src.channel_authority.create_client"), socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        os.environ["MUSE_IMAGE_INPUT_ORIGIN"] = origin
        reader = image_input_reader()
        server = uvicorn.Server(uvicorn.Config(reader, host="127.0.0.1", port=port, access_log=False,
                                               lifespan="off", log_level="error", ws="none"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(.01)
            assert server.started
            load = text_loader(organization=scope.organization_id, user=scope.user_id, project=scope.project_id,
                               account=account, media="image", origin=origin, token=token)
            query = dict(media="image", account=account, task_id=task_id, key=intent["idempotency_key"],
                         digest=intent["input_sha256"], purpose=task.purpose, revision_id=scope.revision_id)

            def denied(fields):
                try:
                    load(**fields)
                except ComposerStopped:
                    return
                raise AssertionError("unexpected project input disclosure")

            denied({**query, "revision_id": "00000000-0000-4000-8000-000000000005"})
            denied({**query, "purpose": "reference" if task.pin else "edit"})
            denied({k: v for k, v in query.items() if k not in ("revision_id", "purpose")})
            auth.side_effect = [authority, {}]
            denied(query)
            auth.side_effect = None
            assert load(**query).binding() == task.binding()
            before = auth.call_count
            yield installed_submission(observe=observe)
            assert auth.call_count > before and all(c.kwargs["require_write"] for c in auth.call_args_list)
            store.update_status(task_id, "canceled")
            denied(query)
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()
