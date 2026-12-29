"""Domain-owned order bindings. The host authorizes each call independently."""
from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
import json
import sqlite3
from pathlib import Path

from muse_orders import Orders, _consistent
from muse_image import ImageOriginal
from muse_project import ProjectMismatch, ProjectScope, validate_project_options
from muse_task import RegisteredFrame, load_project_task, validate_record


_PHASES = {
    "queued": "muse_queued",
    "acceptance_unknown": "muse_acceptance_unknown",
    "running": "muse_running",
    "collecting": "muse_collecting",
    "collection_failed": "muse_collection_failed",
    "succeeded": "muse_awaiting_collection",
    "failed": "muse_failed",
    "cancelled": "muse_cancelled",
}


class IntentReader:
    """Lookup only. Never initialize a missing journal during recovery."""

    def __init__(self, path):
        self.path = path

    @staticmethod
    def _encode(loaded):
        return json.dumps(loaded.binding(), sort_keys=True, separators=(",", ":"), allow_nan=False)

    def require_submission(self, loaded):
        """Only an acknowledged domain order without an accepted website job."""
        binding = loaded.binding()
        intent = binding["intent"]
        uri = Path(self.path).absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            row = db.execute("""SELECT 1 FROM muse_project_intents i
                JOIN muse_project_receipts r USING(org,media,task)
                WHERE i.org=? AND i.media=? AND i.task=? AND i.binding=? AND i.attempted=1
                AND r.account=? AND r.state IN ('queued','acceptance_unknown')
                AND COALESCE(r.job,'')=''""",
                (loaded.scope.organization_id, loaded.media, intent["domain_task_id"],
                 self._encode(loaded), intent["channel_account_id"])).fetchone()
        if not row:
            raise ProjectMismatch("submission_unavailable")

    def load(self, store, *, media, scope, account, task, for_submission=False, resolve_image=False):
        """Resume by authorized identity and task ID without trusting the live parameters."""
        identity = (scope.organization_id, media, Orders._id(task))
        uri = Path(self.path).absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            row = db.execute("""SELECT binding,idem FROM muse_project_intents
                                WHERE org=? AND media=? AND task=?""", identity).fetchone()
        if not row:
            raise ProjectMismatch("missing_original_intent")
        binding = json.loads(row[0])
        if resolve_image:
            from muse_task import TextScope
            if media != "image" or not isinstance(scope, TextScope):
                raise ProjectMismatch("wrong_task_scope")
            if binding["kind"] == "user_import":
                scope = ProjectScope(**asdict(scope), revision_id=binding["scope"]["revision_id"])
        expected = binding["intent"]
        if (expected["domain_task_id"] != task or expected["idempotency_key"] != row[1]
                or binding["media"] != media or binding["scope"] != asdict(scope)):
            raise ProjectMismatch("wrong_task_scope")
        loaded = load_project_task(store, media=media, scope=scope, account=account, expected=expected,
                                   for_submission=for_submission)
        if self._encode(loaded) != row[0]:
            raise ProjectMismatch("conflicting_original_intent")
        return loaded

    def select_frame(self, image_store, *, scope, account, artifact_id, read_result):
        """Resolve a fixed version only within the authenticated Image installation."""
        if not isinstance(artifact_id, str) or not artifact_id.startswith("vfa1_"):
            raise ProjectMismatch("invalid_registered_frame")
        uri = Path(self.path).absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            rows = db.execute("""SELECT r.task,o.slot,o.digest FROM muse_project_receipts r
                JOIN muse_project_results o USING(call_id)
                JOIN muse_uploads u ON u.call_id=r.call_id AND u.slot=o.slot
                WHERE r.org=? AND r.account=? AND r.media='image' AND r.state='succeeded'
                AND u.version=? AND u.ref IS NOT NULL LIMIT 2""",
                (scope.organization_id, account, artifact_id.removeprefix("vfa1_"))).fetchall()
        if len(rows) != 1:
            raise ProjectMismatch("wrong_input_version")
        task, slot, digest = rows[0]
        frame = RegisteredFrame(task, slot, artifact_id, digest)
        source = self.resolve_frame(image_store, scope=scope, account=account, frame=frame, read_result=read_result)
        return frame, source

    def resolve_frame(self, image_store, *, scope, account, frame, read_result):
        """Image host only. read_result enforces current project, owner and rating."""
        if not isinstance(frame, RegisteredFrame):
            raise ProjectMismatch("invalid_registered_frame")
        from muse_task import TextScope
        loaded = self.load(image_store, media="image", scope=scope, account=account,
                           task=frame.image_task, resolve_image=isinstance(scope, TextScope))
        fresh = read_result(frame.image_task, frame.slot)
        if RegisteredFrame.from_result(fresh, scope, frame.image_task, frame.slot) != frame:
            raise ProjectMismatch("wrong_input_version")
        uri = Path(self.path).absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            row = db.execute("""SELECT r.call_id, o.digest, u.version, u.ref, u.artifact
                FROM muse_project_intents i JOIN muse_project_receipts r USING(org,media,task)
                JOIN muse_project_results o ON o.call_id=r.call_id
                JOIN muse_uploads u ON u.call_id=r.call_id AND u.slot=o.slot
                WHERE i.org=? AND i.media='image' AND i.task=? AND i.binding=? AND r.account=?
                AND r.state='succeeded' AND o.slot=?""",
                (scope.organization_id, frame.image_task, self._encode(loaded), account, frame.slot)).fetchone()
        if (not row or not row[3] or not row[4] or row[1] != frame.sha256
                or row[2] != frame.artifact_id.removeprefix("vfa1_")):
            raise ProjectMismatch("wrong_input_version")
        try:
            ref = json.loads(row[3])
        except (TypeError, ValueError):
            raise ProjectMismatch("wrong_input_version") from None
        if (not isinstance(ref, dict) or ref.get("version_id") != row[2]
                or ref.get("artifact_id") != row[4]):
            raise ProjectMismatch("wrong_input_version")
        self._recheck(image_store, loaded)
        return dict(id=row[0], slot=frame.slot, sha256=row[1])

    def _recheck(self, store, loaded):
        # A domain task may change ownership while a channel call is in flight.
        # Re-read outside journal transactions to avoid cross-store lock ordering.
        binding = loaded.binding()
        intent = binding["intent"]
        current = self.load(store, media=loaded.media, scope=loaded.scope,
                            account=intent["channel_account_id"], task=intent["domain_task_id"])
        if current.binding() != binding:
            raise ProjectMismatch("conflicting_original_intent")


class ProjectJournal(IntentReader):
    """Use a durable private file outside the channel and domain task databases."""

    def __init__(self, path):
        super().__init__(path)
        with closing(sqlite3.connect(path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS muse_project_intents (
                org TEXT NOT NULL, media TEXT NOT NULL, task TEXT NOT NULL,
                idem TEXT NOT NULL, binding TEXT NOT NULL,
                attempted INTEGER NOT NULL DEFAULT 0 CHECK(attempted IN (0,1)),
                PRIMARY KEY(org,media,task), UNIQUE(org,idem))""")
            db.execute("""CREATE TABLE IF NOT EXISTS muse_pending_receipts (
                org TEXT NOT NULL, media TEXT NOT NULL, task TEXT NOT NULL,
                call_id TEXT NOT NULL, job TEXT, state TEXT NOT NULL, reason TEXT NOT NULL,
                PRIMARY KEY(org,media,task))""")
            db.execute("""CREATE TABLE IF NOT EXISTS muse_project_receipts (
                org TEXT NOT NULL, media TEXT NOT NULL, task TEXT NOT NULL,
                call_id TEXT NOT NULL UNIQUE, account TEXT NOT NULL, job TEXT,
                state TEXT NOT NULL, reason TEXT NOT NULL,
                PRIMARY KEY(org,media,task), UNIQUE(account,media,job))""")
            db.execute("""CREATE TABLE IF NOT EXISTS muse_project_results (
                call_id TEXT NOT NULL, slot INTEGER NOT NULL, digest TEXT NOT NULL,
                PRIMARY KEY(call_id,slot))""")
            db.execute("""CREATE TABLE IF NOT EXISTS muse_manifests (
                call_id TEXT PRIMARY KEY, total INTEGER NOT NULL CHECK(total>0))""")
            db.execute("""CREATE TABLE IF NOT EXISTS muse_uploads (
                call_id TEXT NOT NULL, slot INTEGER NOT NULL, write_id TEXT NOT NULL UNIQUE,
                upload TEXT UNIQUE, artifact TEXT, version TEXT UNIQUE, started INTEGER NOT NULL DEFAULT 0,
                ref TEXT, PRIMARY KEY(call_id,slot))""")
            db.execute("""CREATE TABLE IF NOT EXISTS muse_video_info (
                call_id TEXT NOT NULL, slot INTEGER NOT NULL, digest TEXT NOT NULL, info TEXT NOT NULL,
                PRIMARY KEY(call_id,slot))""")
            db.execute("""CREATE TABLE IF NOT EXISTS muse_image_info (
                call_id TEXT NOT NULL, slot INTEGER NOT NULL, digest TEXT NOT NULL, info TEXT NOT NULL,
                PRIMARY KEY(call_id,slot))""")

    def prepare(self, store, *, media, scope, account, expected):
        """First admission only. Never reconstruct a missing journal during recovery."""
        loaded = load_project_task(store, media=media, scope=scope, account=account, expected=expected)
        if isinstance(scope, ProjectScope):
            validate_project_options(media, loaded.arguments()["parameters"])
        saved = loaded.binding()["intent"]
        identity = (scope.organization_id, media, saved["domain_task_id"])
        binding = self._encode(loaded)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""INSERT INTO muse_project_intents(org,media,task,idem,binding)
                          VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING""",
                       (*identity, saved["idempotency_key"], binding))
            row = db.execute("""SELECT binding FROM muse_project_intents
                                WHERE org=? AND media=? AND task=?""", identity).fetchone()
            if row != (binding,):
                raise ProjectMismatch("conflicting_original_intent")
        return loaded

    @staticmethod
    def _check_receipt(loaded, receipt):
        if (not isinstance(receipt, dict) or type(receipt.get("schema_version")) is not int
                or receipt["schema_version"] != 1 or receipt.get("media") != loaded.media
                or not _consistent(receipt)):
            raise ProjectMismatch("invalid_project_receipt")
        Orders._id(receipt.get("call_id"))

    @staticmethod
    def _match(prior, receipt):
        call, job, state, reason = prior
        if (call != receipt["call_id"] or (job and job != receipt.get("provider_job_id"))
                or (state == "acceptance_unknown" and receipt["state"] == "queued")
                or (state == "collecting" and receipt["state"] == "running")
                or (state == "collection_failed" and receipt["state"] not in ("collection_failed", "succeeded"))
                or (state in ("succeeded", "failed", "cancelled")
                    and (state, reason) != (receipt["state"], receipt["reason_code"]))):
            raise ProjectMismatch("conflicting_project_receipt")

    def _sync(self, store, loaded):
        # Read-only clients may supply only get(). A writable host serializes
        # projection per task, then reads the newest committed receipt.
        if not hasattr(type(store), "sync_muse_history"):
            return
        intent = loaded.binding()["intent"]
        task = intent["domain_task_id"]
        image = loaded.media == "image"

        def project(record):
            owner = record.request_params.get("channel_authority") if image else record.authority
            if not owner:
                raise ProjectMismatch("wrong_task_owner")
            current = validate_record(record, loaded.media, loaded.scope, intent["channel_account_id"], intent)
            if current.binding() != loaded.binding():
                raise ProjectMismatch("conflicting_original_intent")
            with closing(sqlite3.connect(self.path)) as db:
                row = db.execute("""SELECT r.state, o.digest, r.call_id FROM muse_project_intents i
                    JOIN muse_project_receipts r USING(org,media,task)
                    LEFT JOIN muse_project_results o ON o.call_id=r.call_id AND o.slot=0
                    WHERE i.org=? AND i.media=? AND i.task=? AND i.binding=?""",
                    (loaded.scope.organization_id, loaded.media, task, self._encode(loaded))).fetchone()
            if not row or row[0] not in _PHASES:
                raise ProjectMismatch("conflicting_project_receipt")
            state, digest, call = row
            if state == "succeeded":
                outputs = self._registered(call, image)
                if outputs:
                    final = "completed" if image else "succeeded"
                    if (record.status == final and record.artifact_id == "vfa1_" + outputs[0]["content_ref"]["version_id"]
                            and (record.phase if image else record.runtime_stage) == "muse_registered"):
                        return None
                    if record.status != "running" or record.artifact_id:
                        raise ProjectMismatch("conflicting_domain_status")
                    return final, "muse_registered", outputs
            phase = "muse_awaiting_import" if state == "succeeded" and digest else _PHASES[state]
            status = state if state in ("queued", "failed", "cancelled") else "running"
            if image and status == "cancelled":
                status = "canceled"
            old = record.phase if image else record.runtime_stage
            if (record.status, old) == (status, phase):
                return None
            if (record.status not in ("queued", "running") or record.artifact_id
                    or (record.status == "running" and status == "queued")
                    or (old == "muse_awaiting_import" and old != phase)):
                raise ProjectMismatch("conflicting_domain_status")
            return status, phase

        store.sync_muse_history(task, project)

    def _registered(self, call, image):
        table = "muse_image_info" if image else "muse_video_info"
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute(f"""SELECT m.total,u.slot,u.write_id,u.upload,u.ref,o.digest,v.info
                FROM muse_manifests m JOIN muse_uploads u USING(call_id)
                JOIN muse_project_results o USING(call_id,slot)
                JOIN {table} v USING(call_id,slot,digest)
                WHERE m.call_id=? AND u.ref IS NOT NULL ORDER BY u.slot""", (call,)).fetchall()
        if not rows or rows[0][0] != len(rows):
            return []
        if any(row[1] != slot for slot, row in enumerate(rows)):
            raise ProjectMismatch("conflicting_original")
        return [dict(write_id=write, upload_id=upload, content_ref=json.loads(ref),
                     sha256=digest, info=json.loads(info))
                for _, _, write, upload, ref, digest, info in rows]

    def _remember_submission(self, loaded, submitted):
        # Never project an unconfirmed POST response into a domain history.
        task = loaded.binding()["intent"]["domain_task_id"]
        key = (loaded.scope.organization_id, loaded.media, task)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("""SELECT 1 FROM muse_project_intents
                    WHERE org=? AND media=? AND task=? AND binding=? AND attempted=1""",
                              (*key, self._encode(loaded))).fetchone():
                raise ProjectMismatch("missing_original_intent")
            known = db.execute("""SELECT call_id,job,state,reason FROM muse_project_receipts
                WHERE org=? AND media=? AND task=?""", key).fetchone()
            if known:
                # A concurrent lookup may be earlier or later than the POST response.
                try:
                    self._match(known, submitted)
                except ProjectMismatch:
                    self._match((submitted["call_id"], submitted.get("provider_job_id"),
                                 submitted["state"], submitted["reason_code"]),
                                dict(call_id=known[0], provider_job_id=known[1], state=known[2], reason_code=known[3]))
                    return
            db.execute("""INSERT INTO muse_pending_receipts
                (org,media,task,call_id,job,state,reason) VALUES(?,?,?,?,?,?,?)""",
                       (*key, submitted["call_id"], submitted.get("provider_job_id"),
                        submitted["state"], submitted["reason_code"]))

    def _verified(self, store, orders, loaded):
        receipt = orders.recover(**loaded.arguments())
        self._check_receipt(loaded, receipt)
        self._recheck(store, loaded)
        intent = loaded.binding()["intent"]
        key = (loaded.scope.organization_id, loaded.media, intent["domain_task_id"])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("""UPDATE muse_project_intents SET attempted=1
                    WHERE org=? AND media=? AND task=? AND binding=?""",
                              (*key, self._encode(loaded))).rowcount:
                raise ProjectMismatch("missing_original_intent")
            pending = db.execute("""SELECT call_id,job,state,reason FROM muse_pending_receipts
                                    WHERE org=? AND media=? AND task=?""", key).fetchone()
            if pending:
                self._match(pending, receipt)
                db.execute("DELETE FROM muse_pending_receipts WHERE org=? AND media=? AND task=?", key)
            old = db.execute("""SELECT call_id,job,state,reason FROM muse_project_receipts
                                WHERE org=? AND media=? AND task=?""", key).fetchone()
            if old:
                self._match(old, receipt)
            try:
                db.execute("""INSERT INTO muse_project_receipts
                    (org,media,task,call_id,account,job,state,reason) VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(org,media,task) DO UPDATE SET
                    job=excluded.job,state=excluded.state,reason=excluded.reason""",
                           (*key, receipt["call_id"], intent["channel_account_id"],
                            receipt.get("provider_job_id"), receipt["state"], receipt["reason_code"]))
            except sqlite3.IntegrityError:
                raise ProjectMismatch("conflicting_project_receipt") from None
        self._sync(store, loaded)
        return receipt

    def result(self, store, orders, *, scope, account, task, slot=0, expected_image=None):
        """Return only the original bytes pinned to this order and output index."""
        if type(slot) is not int or not 0 <= slot < 2**63:
            raise ProjectMismatch("invalid_output_index")
        if expected_image is not None and (orders.media != "image" or not isinstance(expected_image, ImageOriginal)):
            raise ProjectMismatch("invalid_image_manifest")
        loaded = self.load(store, media=orders.media, scope=scope, account=account, task=task)
        receipt = self._verified(store, orders, loaded)
        if receipt["state"] not in ("succeeded", "collection_failed"):
            raise ProjectMismatch("original_unavailable")
        call = receipt["call_id"]
        data, info = orders.result_with_info(call, slot)
        self._recheck(store, loaded)
        digest = sha256(data).hexdigest()
        if expected_image is not None:
            expected_image.check(call, slot, digest, len(data), info)
        if orders.media == "image":
            info = dict(info, manifest_verified=expected_image is not None)
        with closing(sqlite3.connect(self.path)) as db, db:
            # Serialize first manifest and slot writes even for older responses
            # that omit the count.
            db.execute("BEGIN IMMEDIATE")
            if "output_count" in info:
                total = info["output_count"]
                if type(total) is not int or not slot < total < 2**63:
                    raise ProjectMismatch("invalid_output_count")
                db.execute("INSERT OR IGNORE INTO muse_manifests VALUES(?,?)", (call, total))
                if db.execute("SELECT 1 FROM muse_project_results WHERE call_id=? AND slot>=? LIMIT 1",
                              (call, total)).fetchone():
                    raise ProjectMismatch("conflicting_output_count")
            known = db.execute("SELECT total FROM muse_manifests WHERE call_id=?", (call,)).fetchone()
            if known:
                if slot >= known[0] or info.get("output_count", known[0]) != known[0]:
                    raise ProjectMismatch("conflicting_output_count")
                info = dict(info, output_count=known[0], size=len(data))
            db.execute("""INSERT INTO muse_project_results(call_id,slot,digest)
                          VALUES(?,?,?) ON CONFLICT DO NOTHING""", (call, slot, digest))
            if db.execute("SELECT digest FROM muse_project_results WHERE call_id=? AND slot=?",
                          (call, slot)).fetchone() != (digest,):
                raise ProjectMismatch("conflicting_original")
            table = "muse_image_info" if orders.media == "image" else "muse_video_info"
            prior = db.execute(f"SELECT info FROM {table} WHERE call_id=? AND slot=? AND digest=?",
                               (call, slot, digest)).fetchone()
            if prior:
                # Verification and output count can arrive on different reads.
                saved = json.loads(prior[0])
                info.update(saved)
                if expected_image is not None:
                    info["manifest_verified"] = True
            db.execute(f"""INSERT INTO {table}(call_id,slot,digest,info)
                          VALUES(?,?,?,?) ON CONFLICT(call_id,slot) DO UPDATE SET info=excluded.info""",
                       (call, slot, digest, json.dumps(info, sort_keys=True)))
        if slot == 0:
            self._sync(store, loaded)
        self._recheck(store, loaded)
        return data

    def video_info(self, store, *, scope, account, task, slot=0):
        return self._info(store, "video", scope, account, task, slot)

    def image_info(self, store, *, scope, account, task, slot=0):
        return self._info(store, "image", scope, account, task, slot)

    def compare_first_frame(self, store, *, scope, account, task, source, video, authorize, slot=0):
        """Review already collected bytes against the immutable input and result for this order."""
        from muse_video import first_frame_similarity

        if type(source) is not bytes or type(video) is not bytes:
            raise ProjectMismatch("invalid_review_bytes")
        frame_digest, video_digest = sha256(source).hexdigest(), sha256(video).hexdigest()

        def verify():
            if authorize(scope, "video", task) is not True:
                raise ProjectMismatch("review_authorization_required")
            loaded = self.load(store, media="video", scope=scope, account=account, task=task)
            frame = loaded.frame or loaded.pin
            if loaded.purpose != "first_frame" or not frame or frame.sha256 != frame_digest:
                raise ProjectMismatch("wrong_first_frame")
            self._info(store, "video", scope, account, task, slot, expected_digest=video_digest)
            return loaded.binding()

        binding = verify()
        result = first_frame_similarity(source, video)
        if verify() != binding:
            raise ProjectMismatch("wrong_task_intent")
        return dict(result, source_sha256=frame_digest, video_sha256=video_digest, slot=slot)

    def _info(self, store, media, scope, account, task, slot, *, expected_digest=None):
        """Read already verified output details after the host authorizes this task."""
        if type(slot) is not int or not 0 <= slot < 2**63:
            raise ProjectMismatch("invalid_output_index")
        loaded = self.load(store, media=media, scope=scope, account=account, task=task)
        table = "muse_image_info" if media == "image" else "muse_video_info"
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(f"""SELECT v.info,o.digest FROM muse_project_intents i
                JOIN muse_project_receipts r USING(org,media,task)
                JOIN muse_project_results o ON o.call_id=r.call_id
                JOIN {table} v ON v.call_id=o.call_id AND v.slot=o.slot AND v.digest=o.digest
                WHERE i.org=? AND i.media=? AND i.task=? AND i.binding=? AND o.slot=?""",
                             (scope.organization_id, media, task, self._encode(loaded), slot)).fetchone()
        if not row:
            raise ProjectMismatch("original_unavailable")
        if expected_digest is not None and row[1] != expected_digest:
            raise ProjectMismatch("wrong_video_original")
        return json.loads(row[0])

    def recover(self, store, orders, *, scope, account, task):
        """Recovery cannot start a submission, including after a pre-send crash."""
        loaded = self.load(store, media=orders.media, scope=scope, account=account, task=task)
        return self._verified(store, orders, loaded)

    def dispatch(self, store, orders, submit_intent, *, scope, account, task):
        """An authorized first send or a verified lookup. Never hold SQLite across HTTP."""
        loaded = self.load(store, media=orders.media, scope=scope, account=account, task=task)
        with closing(sqlite3.connect(self.path)) as db, db:
            identity = (scope.organization_id, orders.media, task, self._encode(loaded))
            updated = db.execute("""UPDATE muse_project_intents SET attempted=1
                                    WHERE org=? AND media=? AND task=? AND binding=? AND attempted=0""",
                                 identity).rowcount
            if updated and isinstance(scope, ProjectScope):
                # Roll back the attempted flag on invalid pre-upgrade snapshots.
                validate_project_options(orders.media, loaded.arguments()["parameters"])
            if not updated and not db.execute("""SELECT 1 FROM muse_project_intents
                    WHERE org=? AND media=? AND task=? AND binding=? AND attempted=1""", identity).fetchone():
                raise ProjectMismatch("missing_original_intent")
        if updated:
            submitted = submit_intent(orders, **loaded.arguments())
            self._check_receipt(loaded, submitted)
            self._remember_submission(loaded, submitted)
            self._recheck(store, loaded)
        return self._verified(store, orders, loaded)
