"""Private per-domain installation. Never attach the reader to public MCP routes."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import ssl

import httpx

from muse_journal import IntentReader, ProjectJournal
from muse_lookup import TextIntentReader, TextInputReader
from muse_managed import ManagedTextHost, _binding
from muse_orders import Orders
from muse_task import TextScope


def _config(media, role):
    if media not in ("image", "video"):
        raise ValueError("invalid_muse_domain")
    env = os.environ
    domain = media.upper()
    prefix = "MUSE_" + domain + "_"
    key = prefix + role
    token = env.get(key, "")
    credentials = [domain + "_PROJECT_SERVICE_TOKEN", "MUSE_MANAGEMENT_TOKEN"]
    for other in ("IMAGE", "VIDEO"):
        credentials.extend("MUSE_" + other + "_" + name
                           for name in ("TOKEN", "LOOKUP_TOKEN", "BUDGET_TOKEN", "INPUT_TOKEN"))
    if (not token or any(token == env.get(k) for k in credentials if k != key)
            or not env.get(domain + "_PROJECT_SERVICE_TOKEN")
            or not env.get(domain + "_PROJECT_SERVICE_URL")):
        raise ValueError("invalid_muse_credentials")
    path = Path(env.get(prefix + "JOURNAL", ""))
    if not path.is_absolute() or path.is_symlink() or not path.parent.is_dir():
        raise ValueError("invalid_muse_journal")
    scope = TextScope(*(Orders._id(env.get(k)) for k in ("MUSE_ORG", "MUSE_USER", "MUSE_PROJECT")))
    return path, scope, Orders._id(env.get("MUSE_ACCOUNT")), token


def text_host(media, *, allowed):
    """The MCP supplies its own execution decision. No decision comes from the environment."""
    path, scope, account, token = _config(media, "TOKEN")
    origin = os.environ.get("MUSE_ORIGIN")
    _binding(origin, token, media, scope)
    if not callable(allowed):
        raise ValueError("invalid_muse_policy")
    return ManagedTextHost(ProjectJournal(path), origin=origin, media=media,
                           token=token, scope=scope, account=account, allowed=allowed)


class _ImageReader:
    """Avoid TaskStore.get's schema migrations on a read-only service."""
    def __init__(self, path):
        self.uri = Path(path).absolute().as_uri() + "?mode=ro"

    def get(self, task):
        with closing(sqlite3.connect(self.uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT tasks.rowid AS _rowid, tasks.* FROM tasks WHERE task_id = ?",
                             (task,)).fetchone()
            if row is None:
                raise ValueError("missing_original_task")
            from src.tasks import TaskRecord
            return TaskRecord.from_row(row)


def _reader(media, *, submission=False):
    path, scope, account, token = _config(media, "INPUT_TOKEN" if submission else "LOOKUP_TOKEN")
    if media == "image":
        from src.channel_authority import authorize, create_client
        from src.tasks import TaskStore
        store = _ImageReader(TaskStore.from_environment().db_path)
    else:
        from app.delivery import authorize
        from app.tasks import TaskStore
        store = TaskStore.from_environment()
        trust = ssl.create_default_context()
        if os.getenv("VIDEO_PROJECT_CA_FILE"):
            trust.load_verify_locations(cafile=os.environ["VIDEO_PROJECT_CA_FILE"])

        def create_client():
            return httpx.Client(verify=trust, trust_env=False, follow_redirects=False)

    def authorized(sc, domain, bound, task):
        # Both the fixed installation and persisted task must identify the same
        # owner. Never pass caller-supplied identity or an ambient MCP context.
        if (sc, domain, bound) != (scope, media, account):
            return False
        record = store.get(task)
        if record.project_id != sc.project_id:
            return False
        if media == "image":
            if record.engine != "muse" or record.task_id != task:
                return False
            saved = record.request_params.get("channel_authority")
        else:
            if record.service != "muse" or record.video_task_id != task:
                return False
            saved = record.authority
        owner = dict(organization_id=sc.organization_id, user_id=sc.user_id)
        if not isinstance(saved, dict) or not all(saved.get(k) == v for k, v in owner.items()):
            return False
        with create_client() as client:
            return authorize(client, sc.project_id, authority=owner, require_write=True) == owner

    reader = TextInputReader if submission else TextIntentReader
    return reader(IntentReader(path), store, scope=scope, media=media, account=account,
                  token=token, authorized=authorized)


def image_reader():
    return _reader("image")


def video_reader():
    return _reader("video")


def image_input_reader():
    return _reader("image", submission=True)


def video_input_reader():
    return _reader("video", submission=True)
