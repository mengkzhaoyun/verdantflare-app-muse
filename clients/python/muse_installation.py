"""Private per-domain installation. Never attach the reader to public MCP routes."""
from contextlib import closing, contextmanager
import os
import json
import re
from pathlib import Path
import sqlite3
import ssl

import httpx

from muse_journal import IntentReader, ProjectJournal
from muse_lookup import TextIntentReader, TextInputReader, ImageFrameReader
from muse_managed import ManagedTextHost, _binding
from muse_orders import Orders
from muse_task import TextScope, RegisteredFrame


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
                           for name in ("TOKEN", "LOOKUP_TOKEN", "BUDGET_TOKEN", "INPUT_TOKEN", "FRAME_TOKEN", "COLLECT_TOKEN", "ORIGINAL_TOKEN", "STUDIO_TOKEN", "IMPORT_TOKEN"))
    if (not token or any(token == env.get(k) for k in credentials if k != key)
            or not env.get(domain + "_PROJECT_SERVICE_TOKEN")
            or not env.get(domain + "_PROJECT_SERVICE_URL")):
        raise ValueError("invalid_muse_credentials")
    path = Path(env.get(prefix + "JOURNAL", ""))
    if not path.is_absolute() or path.is_symlink() or not path.parent.is_dir():
        raise ValueError("invalid_muse_journal")
    scope = TextScope(*(Orders._id(env.get(k)) for k in ("MUSE_ORG", "MUSE_USER", "MUSE_PROJECT")))
    return path, scope, Orders._id(env.get("MUSE_ACCOUNT")), token


def text_host(media, *, allowed, select_frame=None, project_reader=None, reference_limit=None):
    """The MCP supplies its own execution decision. No decision comes from the environment."""
    path, scope, account, token = _config(media, "TOKEN")
    origin = os.environ.get("MUSE_ORIGIN")
    _binding(origin, token, media, scope)
    if not callable(allowed):
        raise ValueError("invalid_muse_policy")
    return ManagedTextHost(ProjectJournal(path), origin=origin, media=media,
                           token=token, scope=scope, account=account, allowed=allowed, select_frame=select_frame,
                           project_reader=project_reader, reference_limit=reference_limit)


@contextmanager
def creation_session(mcp, media, reserved=()):
    """Bind the domain's own decision for this service lifetime, never a request flag."""
    policy = getattr(mcp, "muse_execution_policy", None)
    if getattr(mcp, "muse_host", None) is not None or not callable(policy):
        raise ValueError("invalid_muse_execution_policy")
    _, scope, _, token = _config(media, "TOKEN")
    if token in reserved:
        raise ValueError("invalid_muse_credentials")
    select = None
    if media == "video":
        origin = os.getenv("MUSE_IMAGE_FRAME_ORIGIN", "")
        reader = os.getenv("MUSE_IMAGE_FRAME_TOKEN", "")
        if origin or reader:
            if (reader in reserved or any(value == reader for name, value in os.environ.items()
                    if name.endswith("_TOKEN") and name != "MUSE_IMAGE_FRAME_TOKEN")):
                raise ValueError("invalid_frame_credential")
            _binding(origin, reader, media, scope)
            select = frame_selector(origin, reader)

    def current():
        return (active and getattr(mcp, "muse_host", None) is host
                and getattr(mcp, "muse_execution_policy", None) is policy)

    def allowed(*args):
        if not current():
            return False
        try:
            return policy(*args) is True and current()
        except Exception:
            return False

    active = False
    project_reader = limit = None
    if media == "image" and os.getenv("MUSE_IMAGE_PROJECT_REVISION"):
        from muse_project import ProjectScope
        from muse_studio import StudioProjectReader
        _, _, _, credential = _config("image", "IMPORT_TOKEN")
        if credential in reserved or not callable(getattr(policy, "image_request", None)):
            raise ValueError("invalid_import_binding")
        endpoint = os.environ["MUSE_IMAGE_STUDIO_ENDPOINT"]
        fixed = ProjectScope(scope.organization_id, scope.user_id, scope.project_id,
                             os.environ["MUSE_IMAGE_PROJECT_REVISION"])
        raw = os.getenv("MUSE_IMAGE_REFERENCE_LIMIT", "")
        if raw:
            if not re.fullmatch(r"[1-9][0-9]?", raw) or int(raw) > 32:
                raise ValueError("invalid_reference_limit")
            limit = int(raw)

        def project_reader(arguments):
            if not current() or policy.image_request(scope, arguments) is not True:
                raise ValueError("invalid_image_request")
            return StudioProjectReader(endpoint, credential, fixed)

    host = text_host(media, allowed=allowed, select_frame=select,
                     project_reader=project_reader, reference_limit=limit)
    mcp.muse_host = host
    active = True
    try:
        yield
    finally:
        active = False
        if getattr(mcp, "muse_host", None) is host:
            del mcp.muse_host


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


class _ReadOnlyImageView:
    """Use Image's output and rating checks without initializing its database."""

    def ensure_ready(self):
        # Schema creation and migrations belong to the primary Image service.
        # Missing tables or columns must fail on the original SELECT.
        if not self.db_path.is_file():
            raise ValueError("missing_image_store")

    @contextmanager
    def _get_conn(self):
        self.ensure_ready()
        with closing(sqlite3.connect(self.db_path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            yield db


def _domain(media, scope, account, *, readonly):
    if media == "image":
        from src.channel_authority import authorize, create_client
        from src.tasks import TaskStore
        store = TaskStore.from_environment()
        if readonly:
            store = _ImageReader(store.db_path)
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

    return store, authorized


def collect_original(media, task, slot, *, station, allowed, expected_image=None):
    """Internal host operation. The host supplies a scoped Station service client
    and an independent archive decision. Neither comes from the tool request.
    """
    from muse_managed import managed_reader
    from muse_output import register
    from muse_project import ProjectMismatch

    path, scope, account, token = _config(media, "TOKEN")
    origin = os.environ.get("MUSE_ORIGIN")
    prefix = media.upper() + "_ARTIFACT_SERVICE_"
    endpoint = os.getenv(prefix + "URL", "").rstrip("/")
    credential = os.getenv(prefix + "TOKEN", "")
    if (not callable(allowed) or type(slot) is not int or not 0 <= slot < 2**63
            or not credential or credential in (token, os.environ[media.upper() + "_PROJECT_SERVICE_TOKEN"])
            or station.base_url.scheme != "https" or station.base_url.userinfo
            or not station.base_url.host or station.base_url.raw_path != b"/"
            or str(station.base_url).rstrip("/") != endpoint
            or station.headers.get("authorization") != "Bearer " + credential):
        raise ProjectMismatch("invalid_collection_binding")
    task = Orders._id(task)
    store, authorized = _domain(media, scope, account, readonly=False)

    installation = scope

    def check(sc, domain, tid):
        return ((sc, domain, tid) == (scope, media, task)
                and allowed(installation, media, account, task, slot) is True
                and authorized(installation, media, account, task))

    if not check(scope, media, task):
        raise ProjectMismatch("archive_authorization_required")
    journal = ProjectJournal(path)
    if media == "image":
        # The collection notice selects only the task. Resolve the revision
        # from the original registration, never from current creation settings.
        scope = journal.load(store, media=media, scope=installation, account=account,
                             task=task, resolve_image=True).scope
        if not check(scope, media, task):
            raise ProjectMismatch("archive_authorization_required")
    identity = dict(scope=scope, account=account, task=task, slot=slot)
    with managed_reader(origin=origin, token=token, media=media, scope=scope) as reader:
        data = journal.result(store, reader, expected_image=expected_image, **identity)
    return register(journal, store, station, media=media, data=data, authorize=check, **identity)


def _reader(media, *, submission=False, frame=False):
    role = "FRAME_TOKEN" if frame else ("INPUT_TOKEN" if submission else "LOOKUP_TOKEN")
    path, scope, account, token = _config(media, role)
    store, authorized = _domain(media, scope, account, readonly=True)
    if frame:
        from src.content_rating import ContentRatingStore
        from src.order_view import registered_result
        from src.tasks import TaskStore
        class FrameTasks(_ReadOnlyImageView, TaskStore):
            pass

        class FrameRatings(_ReadOnlyImageView, ContentRatingStore):
            pass

        images = FrameTasks.from_environment()
        ratings = FrameRatings(images.db_path, domain="image")
        actor = dict(organization_id=scope.organization_id, user_id=scope.user_id)

        def result(task, slot):
            row = store.get(task)
            if row.status != "completed" or row.phase != "muse_registered" or row.engine != "muse":
                raise ValueError("unregistered_image")
            return registered_result(row, images, ratings, actor, original=False, index=slot)

        return ImageFrameReader(IntentReader(path), store, scope=scope, media=media, account=account,
                                token=token, authorized=authorized, read_result=result)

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


def image_original_reader():
    from muse_lookup import ProjectOriginalReader
    from muse_studio import StudioProjectReader
    path, scope, account, token = _config("image", "ORIGINAL_TOKEN")
    _, _, _, studio_token = _config("image", "STUDIO_TOKEN")
    endpoint = os.environ["MUSE_IMAGE_STUDIO_ENDPOINT"]
    store, authorized = _domain("image", scope, account, readonly=True)

    def studio(revision):
        return StudioProjectReader(endpoint, studio_token, revision)

    return ProjectOriginalReader(IntentReader(path), store, scope=scope, media="image", account=account,
                                 token=token, authorized=authorized, studio=studio)


def image_frame_reader():
    return _reader("image", frame=True)


def frame_selector(origin, token):
    """Video installation callback. Require Image to resolve the exact selected version."""
    def select(scope, account, artifact_id):
        url, headers = _binding(origin, token, "video", scope)
        fields = ["image-frame-v1", scope.organization_id, scope.user_id, scope.project_id,
                  "image", Orders._id(account), Orders._id(artifact_id)]
        ca = os.getenv("MUSE_DOMAIN_CA_FILE")
        if ca and not Path(ca).is_absolute():
            raise ValueError("invalid_domain_ca")
        trust = ssl.create_default_context(cafile=ca) if ca else True
        with httpx.Client(base_url=url, headers=headers, follow_redirects=False, trust_env=False, verify=trust,
                          timeout=10) as client:
            with client.stream("POST", ImageFrameReader.path, json=fields) as res:
                if (res.status_code != 200 or res.headers.get("content-type") != "application/json"
                        or res.headers.get("cache-control") != "no-store" or "content-encoding" in res.headers):
                    raise ValueError("frame_unavailable")
                data = bytearray()
                for chunk in res.iter_raw():
                    if len(data) + len(chunk) > 4096:
                        raise ValueError("invalid_frame_response")
                    data.extend(chunk)
        response = json.loads(data)
        if not isinstance(response, list) or len(response) != 3 or not isinstance(response[2], str):
            raise ValueError("invalid_frame_response")
        echo, values, call = response
        Orders._id(call)
        if (echo != fields or not isinstance(values, list) or len(values) != 4
                or not all(isinstance(value, str) for value in values)
                or values[2] != artifact_id or str(int(values[1])) != values[1]):
            raise ValueError("wrong_input_version")
        return RegisteredFrame(values[0], int(values[1]), values[2], values[3])

    return select


def private_server(media, role, port):
    """One private reader per process, reached through the local internal proxy."""
    routes = {
        ("image", "lookup"): image_reader, ("video", "lookup"): video_reader,
        ("image", "input"): image_input_reader, ("video", "input"): video_input_reader,
        ("image", "frame"): image_frame_reader, ("image", "original"): image_original_reader,
    }
    factory = routes.get((media, role))
    if factory is None or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid_private_reader")
    own = f"MUSE_{media.upper()}_{role.upper()}_TOKEN"
    for name, value in os.environ.items():
        if (media, role, name) == ("image", "original", "MUSE_IMAGE_STUDIO_TOKEN"):
            continue
        if not value or name == own:
            continue
        if ((name.startswith("MUSE_") and name.endswith("_TOKEN"))
                or name == ("VIDEO" if media == "image" else "IMAGE") + "_PROJECT_SERVICE_TOKEN"):
            raise ValueError("unexpected_private_credential")
    import uvicorn
    config = uvicorn.Config(factory(), host="127.0.0.1", port=port, workers=1,
                            proxy_headers=False, access_log=False, log_level="error",
                            server_header=False, ws="none", lifespan="off", interface="asgi3")
    return uvicorn.Server(config)


if __name__ == "__main__":
    import sys
    if len(sys.argv) != 4 or not sys.argv[3].isascii() or not sys.argv[3].isdigit():
        raise SystemExit("usage: python -m muse_installation image|video lookup|input|frame|original PORT")
    try:
        server = private_server(sys.argv[1], sys.argv[2], int(sys.argv[3]))
    except Exception:
        raise SystemExit("private reader configuration rejected") from None
    server.run()
    if not server.started:
        raise SystemExit("private reader unavailable")
