"""Read pinned user imports through a host-provided authenticated Studio client.

The host supplies the principal, not the prompt. Its get callback reads a
relative path on the same trusted origin without redirects or retries.
"""
from dataclasses import asdict, dataclass
from hashlib import sha256
import re
from tempfile import SpooledTemporaryFile
from urllib.parse import parse_qsl


class ProjectMismatch(ValueError):
    """Do not fall back to a different revision, filename or upload."""


# These retired fields are rejected by both MCP adapters. Validate before
# opening any project media and before committing the first dispatch attempt.
_ORDER_CONTROLS = frozenset({
    "budget_limit", "budget_unit", "price_ceiling", "budget_per_call", "total_budget",
    "points", "platform_points", "budget", "quote_id", "approval", "approved",
    "approval_id", "budget_approved",
})
_EXTRA_SOURCES = frozenset({
    "image_output", "first_frame", "first_frame_artifact_id", "source_artifact_id",
    "references", "reference_images", "source_image", "source_url",
})


def validate_project_options(media, params):
    """Only for new user_import operations. Never rewrite a saved intent."""
    options = params.get("options", {})
    selector = "engine" if media == "image" else "route"
    other = "route" if media == "image" else "engine"
    if (not isinstance(options, dict) or params.get(selector) != "muse" or other in params
            or not {"engine", "route", "project_id", "model", "project_input", "artifact_id",
                    "reference_artifact_ids", "options"}.isdisjoint(options)
            or not _EXTRA_SOURCES.isdisjoint(params) or not _EXTRA_SOURCES.isdisjoint(options)
            or not _ORDER_CONTROLS.isdisjoint(params) or not _ORDER_CONTROLS.isdisjoint(options)):
        raise ProjectMismatch("conflicting_project_input")
    for field in ("prompt", "aspect_ratio", "duration_seconds"):
        if field in params and field in options:
            raise ProjectMismatch("ambiguous_project_option")
    spec = {**options, **params}
    if (("prompt" in spec and (not isinstance(spec["prompt"], str) or not spec["prompt"].strip()))
            or ("aspect_ratio" in spec and (not isinstance(spec["aspect_ratio"], str)
                or not re.fullmatch(r"[1-9][0-9]*:[1-9][0-9]*", spec["aspect_ratio"])))
            or ("duration_seconds" in spec and (media != "video"
                or type(spec["duration_seconds"]) is not int or spec["duration_seconds"] <= 0))):
        raise ProjectMismatch("invalid_project_options")


def _require(ok, reason):
    if not ok:
        raise ProjectMismatch(reason)


@dataclass(frozen=True)
class ProjectScope:
    organization_id: str
    user_id: str
    project_id: str
    revision_id: str


@dataclass(frozen=True)
class PinnedMedia:
    path: str
    artifact_id: str
    sha256: str
    size: int
    mime: str


class _VerifiedSink:
    def __init__(self, stream, size):
        self.stream = stream
        self.remaining = size
        self.digest = sha256()

    def write(self, data):
        _require(isinstance(data, bytes) and len(data) <= self.remaining, "invalid_length")
        self.remaining -= len(data)
        self.digest.update(data)
        return self.stream.write(data)


def _match(receipt, pin):
    _require(isinstance(receipt, dict) and receipt.get("status") == "hit"
             and receipt.get("artifact_id") == pin.artifact_id
             and receipt.get("sha256") == pin.sha256
             and type(receipt.get("size")) is int and receipt["size"] == pin.size
             and receipt.get("mime") == pin.mime, "version_mismatch")


def validate_project_media(scope: ProjectScope, pin: PinnedMedia, *, purpose):
    _require(all(isinstance(s, str) and s.strip() for s in
                 (scope.organization_id, scope.user_id, scope.project_id, scope.revision_id)),
             "missing_scope")
    _require(isinstance(pin.artifact_id, str) and re.fullmatch(
        r"vfa1_[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
        pin.artifact_id), "invalid_fixed_id")
    _require(isinstance(pin.path, str) and pin.path and "\\" not in pin.path
             and not set(pin.path.split("/")).intersection({"", ".", ".."})
             and type(pin.size) is int and pin.size > 0 and isinstance(pin.sha256, str)
             and re.fullmatch("[0-9a-f]{64}", pin.sha256), "invalid_pin")
    _require(purpose in ("edit", "reference", "first_frame", "review"), "unsupported_purpose")
    image = pin.mime in ("image/webp", "image/jpeg", "image/png")
    _require(image or (purpose == "review" and pin.mime == "video/mp4"), "wrong_media")
    return image


def read_project_media(call, get, scope: ProjectScope, pin: PinnedMedia, *, purpose):
    """Return a rewound temporary binary file. Use the result as a context manager."""
    image = validate_project_media(scope, pin, purpose=purpose)
    project = dict(project_id=scope.project_id)
    revision = dict(project, revision_id=scope.revision_id)
    fixed = dict(project, artifact_id=pin.artifact_id)
    _match(call("artifact.lookup", fixed), pin)
    opened = call("project.open", dict(revision, require_write=True))
    manifest = opened.get("manifest") or {}
    _require(opened.get("project_id") == manifest.get("project_id") == scope.project_id
             and opened.get("revision_id") == scope.revision_id
             and opened.get("can_write") is True
             and {"kind": "ownership", "role": "owner"} in (opened.get("access_sources") or []),
             "wrong_project_scope")
    members = [f for f in manifest.get("files", []) if f.get("path") == pin.path]
    _require(len(members) == 1 and members[0].get("role") == ("image" if image else "video"),
             "not_revision_member")
    ref = members[0].get("content_ref")
    version_id = pin.artifact_id[5:]
    _require(isinstance(ref, dict) and ref.get("version_id") == version_id
             and all(isinstance(ref.get(k), str) and ref[k] for k in ("store_id", "artifact_id")),
             "wrong_content_ref")
    access = dict(project, project_revision_id=scope.revision_id)
    metadata = call("artifact.read", dict(mode="metadata", access=access, content_ref=ref))
    version = metadata.get("version") or {}
    _require(metadata.get("mode") == "metadata" and all(version.get(k) == ref[k]
             for k in ("store_id", "artifact_id", "version_id"))
             and version.get("organization_id") == scope.organization_id
             and version.get("created_by") == scope.user_id
             and version.get("source", {}).get("kind") == "user_import"
             and version["source"].get("project_id") == scope.project_id, "wrong_provenance")
    _require(type(version.get("size")) is int and version["size"] == pin.size
             and version.get("mime") == pin.mime and version.get("sha256") == pin.sha256,
             "wrong_metadata")
    receipt = call("artifact.read", dict(fixed, revision_id=scope.revision_id, mode="download"))
    _match(receipt, pin)
    target = receipt.get("content_path")
    _require(isinstance(target, str) and len(target) <= 1024, "invalid_download")
    endpoint, _, query = target.partition("?")
    _require(endpoint == "/v2/artifacts/" + version_id + "/content"
             and re.fullmatch("[a-z0-9_=&-]+", query), "invalid_download")
    fields = parse_qsl(query, keep_blank_values=True)
    expected = dict(access, store_id=ref["store_id"], artifact_id=ref["artifact_id"])
    _require(len(fields) == len(expected) and dict(fields) == expected, "wrong_download_scope")
    stream = SpooledTemporaryFile(max_size=1 << 20, mode="w+b")
    try:
        sink = _VerifiedSink(stream, pin.size)
        get(target, sink, pin.size)
        _require(sink.remaining == 0 and sink.digest.hexdigest() == pin.sha256,
                 "invalid_original")
        stream.seek(0)
        return stream
    except BaseException:
        stream.close()
        raise


def project_pins(scope, params, *, purpose, image):
    """Resolve only the ordered imports pinned in the authorized task."""
    binding = params.get("project_input")
    if (not isinstance(binding, dict) or binding.get("kind") != "user_import"
            or params.get("project_id", scope.project_id) != scope.project_id
            or "reference_images" in params or "source_artifact_id" in params
            or set(binding) - {"kind", "purpose", "scope", "file", "references"}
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
        return None, refs
    try:
        pin = PinnedMedia(**binding["file"])
    except (KeyError, TypeError):
        raise ProjectMismatch("invalid_pin") from None
    validate_project_media(scope, pin, purpose=purpose)
    if params.get("artifact_id") != pin.artifact_id:
        raise ProjectMismatch("wrong_input_version")
    return pin, refs
