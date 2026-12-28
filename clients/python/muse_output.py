"""Private domain host only. Use a scoped Station service client, never a provider token."""
from contextlib import closing
from hashlib import sha256
import json
import re
import secrets
import sqlite3
import time
from uuid import UUID

from muse_orders import _unique_fields
from muse_project import ProjectMismatch


def _uuid7():
    bits = (time.time_ns() // 1_000_000 << 80) | (7 << 76) | (secrets.randbits(12) << 64)
    return str(UUID(int=bits | (2 << 62) | secrets.randbits(62)))


def _check(ok):
    if not ok:
        raise ProjectMismatch("artifact_receipt_mismatch")


def _id(value):
    _check(isinstance(value, str) and re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", value))
    return value


def register(journal, store, client, *, media, scope, account, task, slot, data, authorize):
    """Explicit registration of a previously inspected slot. Never fetch from Muse."""
    _check(type(slot) is int and 0 <= slot < 2**63 and type(data) is bytes and data)
    _check(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", task))
    _check(client.base_url.scheme == "https" and not client.base_url.userinfo)
    for value in (scope.organization_id, scope.user_id, scope.project_id):
        _id(value)

    def recheck():
        if authorize(scope, media, task) is not True:
            raise ProjectMismatch("archive_authorization_required")
        current = journal.load(store, media=media, scope=scope, account=account, task=task)
        record = store.get(task)
        owner = record.request_params.get("channel_authority") if media == "image" else record.authority
        _check(owner and owner.get("user_id") == scope.user_id
               and owner.get("organization_id") == scope.organization_id)
        phase = record.phase if media == "image" else record.runtime_stage
        _check((record.status == "running" and not record.artifact_id
                and phase in ("muse_awaiting_import", "muse_awaiting_collection", "muse_collection_failed"))
               or (record.status == ("completed" if media == "image" else "succeeded")
                   and phase == "muse_registered" and record.artifact_id))
        return current

    loaded = recheck()
    info = journal._info(store, media, scope, account, task, slot)
    total = info.get("output_count")
    _check(type(total) is int and slot < total < 2**63)
    mime = info["mime"] if media == "image" else "video/mp4"
    digest = sha256(data).hexdigest()
    with closing(sqlite3.connect(journal.path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT r.call_id FROM muse_project_intents i
            JOIN muse_project_receipts r USING(org,media,task)
            JOIN muse_project_results o ON o.call_id=r.call_id
            WHERE i.org=? AND i.media=? AND i.task=? AND i.binding=? AND o.slot=? AND o.digest=?
            AND r.state IN ('succeeded','collection_failed')""",
            (scope.organization_id, media, task, journal._encode(loaded), slot, digest)).fetchone()
        _check(row)
        call, = row
        key = (call, slot)
        db.execute("""INSERT INTO muse_uploads(call_id,slot,write_id) VALUES(?,?,?)
                      ON CONFLICT(call_id,slot) DO NOTHING""", (*key, _uuid7()))
        write, upload, artifact, version, saved = db.execute("""SELECT write_id,upload,artifact,version,ref
            FROM muse_uploads WHERE call_id=? AND slot=?""", key).fetchone()

    def request(method, path, **kwargs):
        recheck()
        headers = {"X-Organization-Id": scope.organization_id, "X-User-Id": scope.user_id,
                   "X-Request-Id": _uuid7(), "Accept-Encoding": "identity"}
        if path == "media/resolve":
            headers["X-Project-Id"] = scope.project_id
        if method == "PUT":
            headers["Content-Type"] = mime
        return client.request(method, "/v2/artifacts/" + path, headers=headers,
                              follow_redirects=False, **kwargs)

    def read(response):
        result = response.raise_for_status().json(object_pairs_hook=_unique_fields)
        _check(isinstance(result, dict))
        return result

    source = dict(kind="task_output", service_id=media, project_id=scope.project_id, run_id=task)
    if media == "image":
        source["task_id"] = write
    facts = dict(source=source, sha256=digest, size=len(data), mime=mime)
    if not upload:
        prepared = read(request("POST", "generation-originals",
                                json=dict(output_id=str(slot), upload=dict(write_id=write, **facts))))
        upload, artifact, version = (_id(prepared.get(k)) for k in ("upload_id", "artifact_id", "version_id"))
        with closing(sqlite3.connect(journal.path)) as db, db:
            db.execute("""UPDATE muse_uploads SET upload=?,artifact=?,version=?
                          WHERE call_id=? AND slot=? AND upload IS NULL""", (upload, artifact, version, *key))
            _check(db.execute("SELECT upload,artifact,version FROM muse_uploads WHERE call_id=? AND slot=?",
                              key).fetchone() == (upload, artifact, version))
    path = "uploads/" + _id(upload)
    expected = dict(**facts, organization_id=scope.organization_id, created_by=scope.user_id,
                    artifact_id=artifact, version_id=version)
    if not saved:
        status = read(request("GET", path))
        _check(status.get("upload_id") == upload and status.get("version_id") == version
               and status.get("artifact_id") == artifact and status.get("state") in ("prepared", "committed"))
        commit = None
        if status["state"] == "prepared":
            with closing(sqlite3.connect(journal.path)) as db, db:
                first = db.execute("""UPDATE muse_uploads SET started=1 WHERE call_id=? AND slot=?
                                      AND started=0""", key).rowcount
            if not first:
                probe = request("POST", path + "/commit")
                if probe.status_code != 409 or probe.json(object_pairs_hook=_unique_fields).get("code") != "CONTENT_NOT_READY":
                    commit = read(probe)
            if commit is None:
                request("PUT", path + "/content", content=data).raise_for_status()
        if commit is None:
            commit = read(request("POST", path + "/commit"))
        _check(type(commit.get("size")) is int and all(commit.get(k) == v for k, v in expected.items()))
        ref = dict(store_id=_id(commit.get("store_id")), artifact_id=_id(artifact), version_id=_id(version))
    else:
        ref = json.loads(saved)
        _check(ref["version_id"] == version and ref["artifact_id"] == artifact)
    resolved = read(request("POST", "media/resolve", json={
        "project_id": scope.project_id, "artifact_id": "vfa1_" + _id(version)}))
    _check(type(resolved.get("size")) is int and resolved.get("store_id") == _id(ref["store_id"])
           and all(resolved.get(k) == v for k, v in expected.items()))
    content = request("GET", _id(version) + "/content",
                      params=dict(store_id=_id(ref["store_id"]), artifact_id=_id(artifact)))
    content.raise_for_status()
    _check(content.status_code == 200 and "Content-Range" not in content.headers
           and content.headers.get("Content-Type") == mime and content.content == data)
    recheck()
    encoded = json.dumps(ref, sort_keys=True)
    with closing(sqlite3.connect(journal.path)) as db, db:
        _check(db.execute("""UPDATE muse_uploads SET ref=? WHERE call_id=? AND slot=? AND
                           (ref IS NULL OR ref=?)""", (encoded, *key, encoded)).rowcount)
    journal._sync(store, loaded)
    return ref
