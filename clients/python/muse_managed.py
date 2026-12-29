"""Access Muse orders using the host's service binding, never prompt fields."""
from contextlib import contextmanager
import os
import re
import ssl

import httpx

from muse_orders import Orders
from muse_project import ProjectMismatch


class ManagedReader:
    """The journal can recover receipts and fetch originals, but cannot submit."""

    def __init__(self, orders):
        self.media = orders.media
        self.recover = orders.recover
        self.by_key = orders.by_key
        self.status = orders.status
        self.result = orders.result
        self.result_with_info = orders.result_with_info


def _binding(origin, token, media, scope):
    """Use a trusted host-configured HTTPS origin or a local loopback process."""
    if not isinstance(origin, str) or not re.fullmatch(
            r"(?:https://[a-zA-Z0-9][a-zA-Z0-9.-]*|http://127[.]0[.]0[.]1)(?::[1-9][0-9]{0,4})?", origin):
        raise ValueError("invalid_muse_origin")
    if media not in ("image", "video") or not isinstance(token, str) or not re.fullmatch(r"[!-~]{32,}", token):
        raise ValueError("invalid_muse_binding")
    url = httpx.URL(origin)
    if url.port and url.port > 65535:
        raise ValueError("invalid_muse_origin")
    headers = {"X-Caller-Id": media + "-mcp", "Authorization": "Bearer " + token,
               "X-Organization-Id": Orders._id(scope.organization_id),
               "X-User-Id": Orders._id(scope.user_id),
               "X-Project-Id": Orders._id(scope.project_id),
               "Accept-Encoding": "identity"}
    return url, headers


@contextmanager
def _orders(*, origin, token, media, scope):
    url, headers = _binding(origin, token, media, scope)
    ca = os.getenv("MUSE_ORDER_CA_FILE")
    if ca and (not os.path.isabs(ca) or url.scheme != "https"):
        raise ValueError("invalid_muse_order_trust")
    trust = ssl.create_default_context(cafile=ca) if ca else True
    with httpx.Client(base_url=url, headers=headers, follow_redirects=False, trust_env=False, verify=trust,
                      timeout=httpx.Timeout(30, connect=5)) as client:
        yield Orders(client, media)


@contextmanager
def managed_reader(*, origin, token, media, scope):
    with _orders(origin=origin, token=token, media=media, scope=scope) as orders:
        yield ManagedReader(orders)


def dispatch_managed(journal, store, *, origin, token, media, scope, account, task, authorize):
    """Host-only handoff. The host checks project write access and its execution
    decision for this exact task. Never accept parameters from an MCP request here.
    """
    def check():
        if authorize(scope, media, account, task) is not True:
            raise ProjectMismatch("project_access_denied")

    check()
    with _orders(origin=origin, token=token, media=media, scope=scope) as orders:
        def submit(client, **args):
            # The journal committed the first attempt. Re-read the domain owner
            # and task immediately before POST. A lost response only permits GET.
            check()
            loaded = journal.load(store, media=media, scope=scope, account=account,
                                  task=task, for_submission=True)
            if loaded.arguments() != args:
                raise ProjectMismatch("conflicting_original_intent")
            if media == "image":
                from src.muse import submit_intent
            else:
                from app.muse import submit_intent
            return submit_intent(client, **args)

        receipt = journal.dispatch(store, orders, submit, scope=scope, account=account, task=task)
        check()
        return receipt


class ManagedTextHost:
    """One installation binding. Only the MCP process can supply the policy."""

    def __init__(self, journal, *, scope, media, origin, token, account, allowed, select_frame=None, project_reader=None, reference_limit=None):
        from muse_task import TextScope
        if not isinstance(scope, TextScope) or media not in ("image", "video"):
            raise ProjectMismatch("invalid_muse_binding")
        _binding(origin, token, media, scope)
        if not callable(allowed):
            raise ProjectMismatch("invalid_muse_binding")
        self.scope, self.media, self.account = scope, media, Orders._id(account)
        if select_frame is not None and (media != "video" or not callable(select_frame)):
            raise ProjectMismatch("invalid_frame_reader")
        if project_reader is not None and (media != "image" or not callable(project_reader)):
            raise ProjectMismatch("invalid_project_reader")
        self.project_reader, self.reference_limit = project_reader, reference_limit
        self.select_frame = select_frame
        self.journal, self.allowed = journal, allowed
        self.origin, self.token = origin, token

    def create(self, media, arguments, store, authorize):
        """Admit text, fixed project images or one verified first frame."""
        from contextlib import nullcontext
        scope = self.scope
        image = media == "image"
        selector = "engine" if image else "route"
        fields = {"project_id", "prompt", "model", selector, "idempotency_key", "aspect_ratio"}
        if image and self.project_reader:
            fields.update(("source_artifact_id", "reference_artifact_ids", "reference_images"))
        if not image:
            fields.add("duration_seconds")
            if self.select_frame:
                fields.add("references")
        params = dict(arguments)
        if (media != self.media or params.keys() - fields or params.get(selector) != "muse"
                or params.get("project_id") != scope.project_id
                or params.get("model") != "muse-" + media + "-2"
                or not isinstance(params.get("prompt"), str) or not params["prompt"].strip()
                or "\x00" in params["prompt"]):
            raise ProjectMismatch("invalid_text_input")
        key = Orders._id(params.pop("idempotency_key", None))
        model = params["model"]
        if image:
            params.setdefault("aspect_ratio", "16:9")
        else:
            seconds = params.setdefault("duration_seconds", 5)
            if type(seconds) is not int or seconds <= 0:
                raise ProjectMismatch("invalid_duration")
        if "aspect_ratio" in params and (not isinstance(params["aspect_ratio"], str)
                or not re.fullmatch(r"[1-9][0-9]*:[1-9][0-9]*", params["aspect_ratio"])):
            raise ProjectMismatch("invalid_aspect_ratio")
        owner = dict(organization_id=scope.organization_id, user_id=scope.user_id)
        def owner_allowed():
            actor = authorize(scope.project_id)
            return isinstance(actor, dict) and all(actor.get(k) == v for k, v in owner.items())

        operation = "generate"
        if image and {"source_artifact_id", "reference_artifact_ids", "reference_images"} & params.keys():
            from muse_project import ProjectScope
            if "reference_images" in params and "reference_artifact_ids" in params:
                raise ProjectMismatch("ambiguous_project_input")
            if "source_artifact_id" in params:
                operation = "edit"
                if not params["source_artifact_id"]:
                    raise ProjectMismatch("missing_edit_source")
            source = params.pop("source_artifact_id", None)
            refs = params.pop("reference_images" if "reference_images" in params else "reference_artifact_ids", [])
            if (not isinstance(refs, list) or not (refs or source) or len(refs) > 32
                    or not owner_allowed()):
                raise ProjectMismatch("invalid_project_input")
            with self.project_reader(arguments) as reader:
                sc = reader.scope
                if (not isinstance(sc, ProjectScope) or sc.organization_id != scope.organization_id
                        or sc.user_id != scope.user_id or sc.project_id != scope.project_id):
                    raise ProjectMismatch("wrong_project_scope")
                scope = sc
                prior = store.find_submission(scope.project_id, key)
                if prior is None:
                    params = reader.image_parameters(params, source=source, references=refs,
                                                     reference_limit=self.reference_limit)
                else:
                    saved = self.journal.load(store, media=media, scope=scope, account=self.account,
                                              task=prior.task_id)
                    original = saved.arguments()["parameters"]
                    public = {k: v for k, v in original.items()
                              if k not in ("artifact_id", "reference_artifact_ids", "project_input")}
                    if (public != params or source != original.get("artifact_id")
                            or refs != original.get("reference_artifact_ids", [])):
                        raise ProjectMismatch("conflicting_original_intent")
                    params = original
        frame = None
        if "references" in params:
            from dataclasses import asdict
            from muse_task import RegisteredFrame
            refs = params.pop("references")
            items = refs.get("images") if isinstance(refs, dict) else None
            if (not isinstance(items, list) or len(items) != 1 or set(refs) != {"images"}
                    or not isinstance(items[0], dict) or set(items[0]) != {"artifact_id", "purpose"}
                    or items[0]["purpose"] != "first_frame" or not owner_allowed()):
                raise ProjectMismatch("invalid_registered_frame")
            version = items[0]["artifact_id"]
            if not isinstance(version, str) or not re.fullmatch(
                    r"vfa1_[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", version):
                raise ProjectMismatch("invalid_registered_frame")
            frame = self.select_frame(scope, self.account, version)
            if not isinstance(frame, RegisteredFrame) or frame.artifact_id != version:
                raise ProjectMismatch("wrong_input_version")
            params.update(artifact_id=version, image_output=asdict(frame))
        args = dict(key=key, account=self.account, model=model, operation=operation, parameters=params)
        digest = Orders._intent(task="pending", **args)["input_sha256"]

        def permitted():
            return (owner_allowed()
                    and (frame is None or self.select_frame(scope, self.account, frame.artifact_id) == frame)
                    and self.allowed(scope, media, self.account, key, model, digest) is True)

        if not permitted():
            raise ProjectMismatch("project_access_denied")
        with nullcontext() if image else store.exclusive():
            if image:
                existing = store.find_submission(scope.project_id, key)
                record = store.create(scope.project_id, key, "muse", dict(params, channel_authority=owner), model)
                task = record.task_id
            else:
                existing = store.find_idempotency(scope.project_id, key, unique=True)
                if existing is not None and (existing.service != "muse" or existing.request != params
                                             or existing.authority != owner or existing.input_digest != digest):
                    raise ProjectMismatch("conflicting_original_intent")
                record = existing or store.create(project_id=scope.project_id, idempotency_key=key,
                                                  input_digest=digest, request=params, runtime_task_id=None,
                                                  status="queued", authority=owner)
                task = record.video_task_id
        expected = Orders._intent(task=task, **args)
        if existing is None:
            self.journal.prepare(store, media=media, scope=scope, account=self.account, expected=expected)
        else:
            saved = self.journal.load(store, media=media, scope=scope, account=self.account, task=task)
            if saved.binding()["intent"] != expected:
                raise ProjectMismatch("conflicting_original_intent")

        def check(sc, domain, account, task_id):
            return (sc, domain, account, task_id) == (scope, media, self.account, task) and permitted()

        dispatch_managed(self.journal, store, origin=self.origin, token=self.token, media=media,
                         scope=scope, account=self.account, task=task, authorize=check)
        current = store.get(task)
        result = dict(task_id=task, project_id=scope.project_id, status=current.status)
        if image:
            return dict(result, engine="muse")
        return dict(result, video_task_id=task, service="muse")
