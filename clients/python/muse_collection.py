"""Private, explicit collection. Startup and history reads never enqueue work."""
import asyncio
from contextlib import asynccontextmanager, closing, contextmanager
import os
import sqlite3
import ssl

import httpx

from muse_installation import _config, collect_original
from muse_orders import Orders
from muse_project import ProjectMismatch


@contextmanager
def _exclusive(path):
    # Separate from the order database. Never hold a SQLite transaction over HTTP.
    # The OS releases the lock on process exit, including an interrupted upload.
    with path.with_suffix(path.suffix + ".collect.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ProjectMismatch("collection_busy") from None
        yield


def _station(media):
    domain = media.upper()
    prefix = domain + "_ARTIFACT_SERVICE_"
    trust = ssl.create_default_context()
    ca = "IMAGE_PROJECT_CA_" if media == "image" else "VIDEO_ARTIFACT_CA_"
    if os.getenv(ca + "FILE"):
        trust.load_verify_locations(cafile=os.environ[ca + "FILE"])
    if media == "image" and os.getenv(ca + "PEM"):
        trust.load_verify_locations(cadata=os.environ[ca + "PEM"])
    return httpx.Client(base_url=os.environ[prefix + "URL"].rstrip("/"),
                        headers={"Authorization": "Bearer " + os.environ[prefix + "TOKEN"]},
                        verify=trust, trust_env=False, follow_redirects=False,
                        timeout=httpx.Timeout(120, connect=5))


def _reserve(path, scope, media, account, task, request_id, slot):
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS muse_collection_requests (
            org TEXT NOT NULL, media TEXT NOT NULL, request_id TEXT NOT NULL,
            call_id TEXT NOT NULL, slot INTEGER NOT NULL,
            PRIMARY KEY(org, media, request_id))""")
        saved = db.execute("""INSERT INTO muse_collection_requests
            SELECT r.org,r.media,?,r.call_id,? FROM muse_project_receipts r
            JOIN muse_project_intents i USING(org,media,task)
            WHERE r.org=? AND r.media=? AND r.account=? AND r.task=? AND i.attempted=1
            ON CONFLICT DO NOTHING""", (request_id, slot, scope.organization_id, media, account, task))
        if saved.rowcount != 1:
            raise ProjectMismatch("unknown_order_or_replayed_request")


@asynccontextmanager
async def collection_session(media, allowed):
    """One trusted service callback per installation. No public route or auto-retry."""
    if not callable(allowed):
        raise ProjectMismatch("archive_authorization_required")
    path, scope, account, _ = _config(media, "TOKEN")
    closed = False
    running = None

    def execute(request_id, task, slot, expected_image):
        def check(sc, domain, bound, tid, index):
            return (not closed and (sc, domain, bound, tid, index) == (scope, media, account, task, slot)
                    and allowed(scope, media, account, task, slot, request_id) is True)

        if not check(scope, media, account, task, slot):
            raise ProjectMismatch("archive_authorization_required")
        with _exclusive(path):
            _reserve(path, scope, media, account, task, request_id, slot)
            with _station(media) as station:
                return collect_original(media, task, slot, station=station, allowed=check,
                                        expected_image=expected_image)

    async def dispatch(request_id, task, slot, *, expected_image=None):
        nonlocal running
        if closed or (running is not None and not running.done()):
            raise ProjectMismatch("collection_unavailable")
        if type(slot) is not int or not 0 <= slot < 2**63:
            raise ProjectMismatch("invalid_output_index")
        running = asyncio.get_running_loop().run_in_executor(
            None, execute, Orders._id(request_id), Orders._id(task), slot, expected_image)
        return await asyncio.shield(running)

    try:
        yield dispatch
    finally:
        closed = True
        if running is not None:
            await asyncio.gather(running, return_exceptions=True)
