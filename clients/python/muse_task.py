"""Private host bridge for authorized Image and Video task stores."""
from dataclasses import asdict, dataclass, field
from contextlib import ExitStack, contextmanager
import json
import re

from muse_orders import Orders
from muse_project import PinnedMedia, ProjectMismatch, ProjectScope, validate_project_media


@dataclass(frozen=True)
class TextScope:
    organization_id: str
    user_id: str
    project_id: str


@dataclass(frozen=True)
class RegisteredFrame:
    image_task: str
    slot: int
    artifact_id: str
    sha256: str

    def __post_init__(self):
        if (not isinstance(self.image_task, str) or not re.fullmatch(r"imgtask-[0-9a-f]{16}", self.image_task)
                or type(self.slot) is not int or not 0 <= self.slot < 2**63
                or not isinstance(self.artifact_id, str) or not re.fullmatch(
                    r"vfa1_[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", self.artifact_id)
                or not isinstance(self.sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", self.sha256)):
            raise ProjectMismatch("invalid_registered_frame")

    @classmethod
    def from_result(cls, result, scope, task, slot):
        """Accept only an authorized single-slot image.result response."""
        if (not isinstance(result, dict) or result.get("error") or result.get("task_id") != task
                or result.get("project_id") != scope.project_id or result.get("status") != "completed"
                or not isinstance(result.get("outputs"), list) or len(result["outputs"]) != 1):
            raise ProjectMismatch("wrong_image_result")
        item = result["outputs"][0]
        if (not isinstance(item, dict) or type(item.get("index")) is not int or item["index"] != slot
                or item.get("validation") != "passed" or item.get("delivery") != "validated"
                or item.get("artifact_id") != result.get("artifact_id")
                or item.get("sha256") != result.get("sha256")):
            raise ProjectMismatch("wrong_image_result")
        return cls(task, slot, item.get("artifact_id"), item.get("sha256"))


@dataclass(frozen=True)
class ProjectTask:
    media: str
    scope: ProjectScope | TextScope
    pin: PinnedMedia | None
    purpose: str
    _snapshot: str = field(repr=False)
    references: tuple[PinnedMedia, ...] = ()
    frame: RegisteredFrame | None = None

    def arguments(self):
        """Return a fresh copy for the private adapter or GET-only recovery."""
        return json.loads(self._snapshot)

    def binding(self):
        """Minimal private projection for the host. Never send to the public MCP."""
        if self.frame:
            return dict(media=self.media, intent=Orders._intent(**self.arguments()),
                        scope=asdict(self.scope), kind="task_output", purpose="first_frame",
                        frame=asdict(self.frame))
        if isinstance(self.scope, TextScope):
            return dict(media=self.media, intent=Orders._intent(**self.arguments()),
                        scope=asdict(self.scope), kind="text", purpose="generate")
        result = dict(media=self.media, intent=Orders._intent(**self.arguments()),
                      scope=asdict(self.scope), kind="user_import", purpose=self.purpose)
        if self.pin:
            result.update(artifact_id=self.pin.artifact_id, sha256=self.pin.sha256)
        if self.references:
            result["references"] = [dict(artifact_id=p.artifact_id, sha256=p.sha256)
                                    for p in self.references]
        return result

    @contextmanager
    def read_references(self, reader):
        if not self.references or reader.scope != self.scope:
            raise ProjectMismatch("wrong_project_scope")
        with ExitStack() as stack:
            yield tuple(stack.enter_context(reader.read(ref, purpose="reference"))
                        for ref in self.references)

    def read_original(self, reader):
        if self.pin is None or reader.scope != self.scope:
            raise ProjectMismatch("wrong_project_scope")
        return reader.read(self.pin, purpose=self.purpose)


def load_project_task(store, *, media, scope, account, expected, for_submission=False):
    """The host supplies an independently saved intent and authenticated scope."""
    if (media not in ("image", "video") or not isinstance(scope, (ProjectScope, TextScope))
            or not all(isinstance(v, str) and v.strip() for v in asdict(scope).values())
            or not isinstance(expected, dict) or type(expected.get("schema_version")) is not int
            or expected.get("schema_version") != 1 or expected.get("channel_account_id") != account):
        raise ProjectMismatch("wrong_task_scope")
    task = Orders._id(expected.get("domain_task_id"))
    record = store.get(task)
    loaded = validate_record(record, media, scope, account, expected)
    if for_submission:
        # During the private handoff the domain can observe the ledger claim
        # before the browser click. Completed and cancelled tasks are read-only.
        phase = record.phase if media == "image" else record.runtime_stage
        if record.artifact_id or not (record.status == "queued" or
                                      (record.status == "running" and phase == "muse_acceptance_unknown")):
            raise ProjectMismatch("conflicting_domain_status")
    return loaded


def validate_record(record, media, scope, account, expected):
    """Recheck a locked domain row against an already validated intent."""
    task = expected["domain_task_id"]
    image = media == "image"
    purpose, operation, selector = (("edit", "edit", "engine") if image else
                                    ("first_frame", "generate", "route"))
    if isinstance(scope, TextScope):
        purpose = operation = "generate"
    elif image and expected.get("operation") == "generate":
        purpose, operation = "reference", "generate"
    if (record.project_id != scope.project_id or (record.task_id if image else record.video_task_id) != task
            or (record.engine if image else record.service) != "muse"):
        raise ProjectMismatch("wrong_task_scope")
    params = record.request_params if image else record.request
    if not isinstance(params, dict) or params.get(selector) != "muse":
        raise ProjectMismatch("wrong_task_route")
    # Authority belongs to the domain store, never to the generation prompt.
    owner = params.get("channel_authority") if image else getattr(record, "authority", None)
    if (not isinstance(owner, dict)
            or owner.get("user_id") != scope.user_id
            or owner.get("organization_id") != scope.organization_id):
        raise ProjectMismatch("wrong_task_owner")
    if image:
        params = {k: v for k, v in params.items() if k != "channel_authority"}
    model = params.get("model")
    if (not isinstance(model, str) or not re.fullmatch("muse-" + media + r"(?:-[a-z0-9]+)*", model)
            or model == "muse-video-2-ext" or (image and record.model != model)):
        raise ProjectMismatch("wrong_task_model")
    args = dict(task=task, account=account, key=record.idempotency_key, model=model,
                operation=operation, parameters=params)
    snapshot = json.dumps(args, allow_nan=False, ensure_ascii=False)
    saved = json.loads(snapshot)
    intent = Orders._intent(**saved)
    if intent != expected or (not image and record.input_digest != intent["input_sha256"]):
        raise ProjectMismatch("wrong_task_intent")
    if isinstance(scope, TextScope):
        text = saved["parameters"]
        allowed = {"project_id", selector, "model", "prompt", "aspect_ratio"}
        frame = None
        if not image:
            allowed.add("duration_seconds")
            if "image_output" in text:
                try:
                    frame = RegisteredFrame(**text["image_output"])
                except TypeError:
                    raise ProjectMismatch("invalid_registered_frame") from None
                if text.get("artifact_id") != frame.artifact_id:
                    raise ProjectMismatch("wrong_input_version")
                allowed.update(("image_output", "artifact_id"))
        if (not set(text) <= allowed or text.get("project_id") != scope.project_id
                or not isinstance(text.get("prompt"), str) or not text["prompt"].strip()
                or ("aspect_ratio" in text and (not isinstance(text["aspect_ratio"], str)
                    or not re.fullmatch(r"[1-9][0-9]*:[1-9][0-9]*", text["aspect_ratio"])))
                or ("duration_seconds" in text and (type(text["duration_seconds"]) is not int
                    or text["duration_seconds"] <= 0))):
            raise ProjectMismatch("invalid_text_input")
        return ProjectTask(media, scope, None, "first_frame" if frame else purpose, snapshot, frame=frame)
    params = saved["parameters"]
    binding = params.get("project_input")
    if (not isinstance(binding, dict) or binding.get("kind") != "user_import"
            or params.get("project_id", scope.project_id) != scope.project_id
            or "reference_images" in params or "source_artifact_id" in params
            or binding.get("purpose") != purpose or binding.get("scope") != asdict(scope)):
        raise ProjectMismatch("wrong_project_scope")
    refs = ()
    if "references" in binding or "reference_artifact_ids" in params or purpose == "reference":
        raw = binding.get("references")
        if not image or not isinstance(raw, list) or not raw:
            raise ProjectMismatch("invalid_references")
        try:
            refs = tuple(PinnedMedia(**item) for item in raw)
        except TypeError:
            raise ProjectMismatch("invalid_references") from None
        for ref in refs:
            validate_project_media(scope, ref, purpose="reference")
        if params.get("reference_artifact_ids") != [ref.artifact_id for ref in refs]:
            raise ProjectMismatch("wrong_reference_order")
    if purpose == "reference":
        if "file" in binding or "artifact_id" in params:
            raise ProjectMismatch("conflicting_project_input")
        return ProjectTask(media, scope, None, purpose, snapshot, refs)
    try:
        pin = PinnedMedia(**binding["file"])
    except (KeyError, TypeError):
        raise ProjectMismatch("invalid_pin") from None
    validate_project_media(scope, pin, purpose=purpose)
    if saved["parameters"].get("artifact_id") != pin.artifact_id:
        raise ProjectMismatch("wrong_input_version")
    return ProjectTask(media, scope, pin, purpose, snapshot, refs)
