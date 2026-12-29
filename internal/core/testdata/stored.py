"""Isolated Image and Video task stores for the managed queue integration test."""
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "clients/python"))
from muse_journal import ProjectJournal
from muse_orders import Orders
from muse_task import TextScope


def stores(media, root):
    assert media in ("image", "video")
    checkout = Path(os.environ["MUSE_DOMAIN_CHECKOUT"])
    service = checkout / ("verdantflare-app-" + media) / "services" / (media + "-mcp-server")
    sys.path.insert(0, str(service))
    if media == "image":
        from src.tasks import TaskStore
        store = TaskStore(root / "tasks.db")
    else:
        from app.tasks import TaskStore
        store = TaskStore(root)
    return store, ProjectJournal(root / "journal.db"), TextScope("org", "owner", "project")


def prepare(media, root, account):
    store, journal, scope = stores(media, root)
    image = media == "image"
    model = "muse-" + media + "-2"
    params = dict(model=model, prompt="冰岛湖面，薄雾随风飘动。", project_id=scope.project_id,
                  aspect_ratio="16:9")
    params["engine" if image else "route"] = "muse"
    if not image:
        params["duration_seconds"] = 5
    auth = dict(organization_id=scope.organization_id, user_id=scope.user_id)
    args = dict(model=model, key="composer", parameters=params, account=account, operation="generate")
    if image:
        task_id = store.create(scope.project_id, args["key"], "muse",
                               dict(params, channel_authority=auth), model).task_id
    else:
        digest = Orders._intent(task="pending", **args)["input_sha256"]
        with store.exclusive():
            task_id = store.create(project_id=scope.project_id, idempotency_key=args["key"],
                                   input_digest=digest, request=params, runtime_task_id=None,
                                   status="queued", authority=auth).video_task_id
    intent = Orders._intent(task=task_id, **args)
    task = journal.prepare(store, media=media, scope=scope, account=account, expected=intent)
    return task.binding()


if __name__ == "__main__":
    media, root = sys.argv[1], Path(sys.argv[2])
    if len(sys.argv) == 3:
        print(json.dumps(prepare(media, root, input())))
    else:
        from muse_managed import dispatch_managed
        store, journal, scope = stores(media, root)
        cfg = json.load(sys.stdin)
        assert cfg["origin"].startswith("http://127.0.0.1:")
        def allowed(sc, domain, account, task):
            return (sc, domain, account, task) == (scope, media, cfg["account"], cfg["task"])
        result = dispatch_managed(journal, store, media=media, scope=scope, authorize=allowed, **cfg)
        assert result["state"] == "queued"
