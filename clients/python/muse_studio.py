"""Read-only Studio MCP transport for Muse's pinned project inputs."""
import json
import re
from dataclasses import asdict
from hashlib import sha256
from uuid import uuid4

import httpx

from muse_project import (PinnedMedia, ProjectMismatch, ProjectScope, read_project_media,
                          validate_project_media, validate_project_options)


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ProjectMismatch("ambiguous_studio_response")
    return data


def _result(response, request_id):
    content_type = response.headers.get("content-type", "").split(";")[0].strip()
    if content_type == "application/json":
        raw = response.content
    elif content_type == "text/event-stream":
        # This gateway returns one JSON-RPC result for each tool call.
        parts = [line[5:].strip() for line in response.text.splitlines() if line.startswith("data:")]
        if len(parts) != 1:
            raise ProjectMismatch("ambiguous_studio_response")
        raw = parts[0]
    else:
        raise ProjectMismatch("unexpected_studio_response")
    try:
        envelope = json.loads(raw, object_pairs_hook=_unique)
    except ValueError:
        raise ProjectMismatch("invalid_studio_response") from None
    if (not isinstance(envelope, dict) or envelope.get("id") != request_id
            or envelope.get("jsonrpc") != "2.0" or "error" in envelope):
        raise ProjectMismatch("studio_rpc_failed")
    result = envelope.get("result")
    if (not isinstance(result, dict) or result.get("isError") is not False
            or not isinstance(result.get("structuredContent"), dict)):
        raise ProjectMismatch("studio_tool_failed")
    return result["structuredContent"]


class StudioProjectReader:
    """One trusted host endpoint and verified principal per instance.

    Configure from the host, never from a task, artifact or prompt. The Studio
    MCP gateway verifies the bearer and compares the two expected IDs. A
    denied response is final. No credentials are stored in the order ledger.
    """

    def __init__(self, endpoint, token, scope: ProjectScope, *, transport=None):
        url = httpx.URL(endpoint)
        if (url.scheme != "https" or not url.host or url.userinfo or url.raw_path != b"/mcp"
                or url.fragment or not re.fullmatch(r"[^\s\x00-\x1f\x7f]+", token)):
            raise ProjectMismatch("invalid_studio_configuration")
        for identity in (scope.organization_id, scope.user_id, scope.project_id, scope.revision_id):
            if not isinstance(identity, str) or not re.fullmatch(
                    r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", identity):
                raise ProjectMismatch("invalid_studio_scope")
        self._scope = scope
        self._http = httpx.Client(
            base_url=url.copy_with(path="/"), timeout=40, trust_env=False, follow_redirects=False,
            transport=transport, headers={
                "Authorization": "Bearer " + token,
                "X-User-Id": scope.user_id,
                "X-Organization-Id": scope.organization_id,
                "Accept-Encoding": "identity",
            })

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._http.close()

    def _call(self, name, args):
        if name == "artifact.lookup":
            name, args = "studio.invoke_tool", {"name": name, "arguments": args}
        elif name != "project.open" and not (
                name == "artifact.read" and args.get("mode") in ("metadata", "download", "text")):
            raise ProjectMismatch("unsupported_studio_tool")
        request_id = str(uuid4())
        response = self._http.post(
            "/mcp", headers={"Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                  "params": {"name": name, "arguments": args}})
        if response.status_code != 200:
            raise ProjectMismatch("studio_request_rejected")
        return _result(response, request_id)

    def _get(self, path, sink, size):
        # read_project_media has already matched the complete revision query.
        if not re.fullmatch(r"/v2/artifacts/[0-9a-f-]{36}/content\?[a-z0-9_=&-]+", path):
            raise ProjectMismatch("invalid_studio_path")
        with self._http.stream("GET", path) as response:
            if (response.status_code != 200 or "content-range" in response.headers
                    or response.headers.get("content-encoding", "identity") != "identity"
                    or response.headers.get("content-length", str(size)) != str(size)):
                raise ProjectMismatch("invalid_original_response")
            for chunk in response.iter_bytes(chunk_size=256 * 1024):
                sink.write(chunk)

    def read(self, pin: PinnedMedia, *, purpose):
        try:
            return read_project_media(self._call, self._get, self._scope, pin, purpose=purpose)
        except httpx.HTTPError:
            raise ProjectMismatch("studio_transport_failed") from None

    @property
    def scope(self):
        return self._scope

    def verify_edit_handoff(self, *, source, edited_first_frame, original_video, silent_remux):
        """Check an existing four-file import, never infer pins from a project document."""
        pins = dict(source=source, edited_first_frame=edited_first_frame,
                    original_video=original_video, silent_remux=silent_remux)
        for role, pin in pins.items():
            image = validate_project_media(self._scope, pin, purpose="review")
            if image != (role in ("source", "edited_first_frame")):
                raise ProjectMismatch("wrong_media_role")
        if any(len({getattr(pin, field) for pin in pins.values()}) != 4
               for field in ("artifact_id", "path", "sha256")):
            raise ProjectMismatch("duplicate_media")
        try:
            doc = self._version_index()
        except httpx.HTTPError:
            raise ProjectMismatch("studio_transport_failed") from None
        if (not isinstance(doc, dict) or doc.get("project_id") != self._scope.project_id
                or not isinstance(doc.get("files"), list) or len(doc["files"]) != len(pins)):
            raise ProjectMismatch("invalid_version_index")
        names = set()
        parent = None
        for role, pin in pins.items():
            rows = [row for row in doc["files"] if isinstance(row, dict) and row.get("role") == role]
            name = pin.path.rsplit("/", 1)[-1]
            if (len(rows) != 1 or name in names or type(rows[0].get("size")) is not int
                    or rows[0] != dict(role=role, filename=name, source_filename=parent,
                                       artifact_id=pin.artifact_id, sha256=pin.sha256,
                                       size=pin.size, mime=pin.mime)):
                raise ProjectMismatch("wrong_handoff")
            names.add(name)
            parent = name
        for pin in pins.values():
            with self.read(pin, purpose="review"):
                pass
        return pins

    def _revision_files(self):
        scope = self._scope
        result = self._call("project.open", dict(project_id=scope.project_id,
                            revision_id=scope.revision_id, require_write=True))
        manifest = result.get("manifest") or {}
        if (result.get("project_id") != scope.project_id or result.get("revision_id") != scope.revision_id
                or result.get("can_write") is not True or not isinstance(manifest, dict)
                or manifest.get("project_id") != scope.project_id or not isinstance(manifest.get("files"), list)
                or {"kind": "ownership", "role": "owner"} not in (result.get("access_sources") or [])):
            raise ProjectMismatch("wrong_project_scope")
        return manifest["files"]

    def _version_index(self):
        scope = self._scope
        rows = [f for f in self._revision_files() if isinstance(f, dict) and f.get("path") == "media/versions.json"]
        if len(rows) != 1 or rows[0].get("role") != "reference":
            raise ProjectMismatch("missing_version_index")
        ref = rows[0].get("content_ref")
        keys = ("store_id", "artifact_id", "version_id")
        if not isinstance(ref, dict) or not all(isinstance(ref.get(k), str) and ref[k] for k in keys):
            raise ProjectMismatch("wrong_content_ref")
        args = dict(access=dict(project_id=scope.project_id, project_revision_id=scope.revision_id),
                    content_ref={k: ref[k] for k in keys})
        metadata = self._call("artifact.read", dict(mode="metadata", **args))
        version = metadata.get("version")
        if (metadata.get("mode") != "metadata" or not isinstance(version, dict)
                or any(version.get(k) != ref[k] for k in keys)
                or version.get("organization_id") != scope.organization_id or version.get("created_by") != scope.user_id
                or version.get("source") != dict(kind="user_edit", project_id=scope.project_id)
                or version.get("mime") != "application/json" or type(version.get("size")) is not int
                or not 0 < version["size"] <= 65536):
            raise ProjectMismatch("wrong_version_index")
        content = self._call("artifact.read", dict(mode="text", **args))
        text = content.get("text")
        if content.get("mode") != "text" or content.get("version") != version or not isinstance(text, str):
            raise ProjectMismatch("wrong_version_index")
        try:
            raw = text.encode("utf8")
            if len(raw) != version["size"] or sha256(raw).hexdigest() != version.get("sha256"):
                raise ValueError
            return json.loads(raw, object_pairs_hook=_unique)
        except (ValueError, RecursionError):
            raise ProjectMismatch("invalid_version_index") from None

    def image_parameters(self, parameters, *, source, references, reference_limit):
        """Resolve public fixed IDs only against the installation's pinned revision."""
        if not isinstance(references, list) or (references and (
                type(reference_limit) is not int or len(references) > reference_limit)):
            raise ProjectMismatch("reference_limit_unverified_or_exceeded")
        ids = ([source] if source is not None else []) + references
        if not ids or any(not isinstance(v, str) or not re.fullmatch(
                r"vfa1_[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", v)
                for v in ids):
            raise ProjectMismatch("invalid_fixed_id")
        sc = self.scope
        files = self._revision_files()
        pins = []
        for fixed in ids:
            matches = [row for row in files if isinstance(row, dict)
                       and row.get("role") == "image" and isinstance(row.get("content_ref"), dict)
                       and row["content_ref"].get("version_id") == fixed[5:]]
            if len(matches) != 1:
                raise ProjectMismatch("ambiguous_project_version")
            info = self._call("artifact.lookup", dict(project_id=sc.project_id, artifact_id=fixed))
            if info.get("status") != "hit" or info.get("artifact_id") != fixed:
                raise ProjectMismatch("wrong_input_version")
            pin = PinnedMedia(matches[0].get("path"), fixed, info.get("sha256"), info.get("size"), info.get("mime"))
            validate_project_media(sc, pin, purpose="reference")
            if pin.size > 256 << 20:
                raise ProjectMismatch("invalid_length")
            pins.append(pin)
        base = pins.pop(0) if source is not None else None
        return self.order_parameters(base, media="image", operation="edit" if base else "generate",
                                     parameters=parameters, references=pins, reference_limit=reference_limit)

    def order_parameters(self, pin: PinnedMedia | None, *, media, operation, parameters,
                         references=(), reference_limit=None):
        """Prepare a private domain snapshot once. Recover from the saved snapshot."""
        if not isinstance(references, (list, tuple)):
            raise ProjectMismatch("invalid_references")
        refs = tuple(references)
        if refs and (media != "image" or type(reference_limit) is not int
                     or len(refs) > reference_limit):
            raise ProjectMismatch("reference_limit_unverified_or_exceeded")
        if (media, operation) == ("image", "generate") and refs and pin is None:
            field, purpose = "engine", "reference"
        elif (media, operation) == ("image", "edit") and isinstance(pin, PinnedMedia):
            field, purpose = "engine", "edit"
        elif (media, operation) == ("video", "generate") and isinstance(pin, PinnedMedia):
            field, purpose = "route", "first_frame"
        else:
            raise ProjectMismatch("unsupported_project_operation")
        if (not isinstance(parameters, dict) or parameters.get(field) != "muse"
                or parameters.get("project_id", self._scope.project_id) != self._scope.project_id
                or set(parameters).intersection({"project_input", "artifact_id", "source_artifact_id",
                                                 "reference_images", "reference_artifact_ids"})):
            raise ProjectMismatch("conflicting_project_input")
        validate_project_options(media, parameters)
        for ref in refs:
            if not isinstance(ref, PinnedMedia):
                raise ProjectMismatch("invalid_references")
            validate_project_media(self._scope, ref, purpose="reference")
        snapshot = json.loads(json.dumps(parameters, allow_nan=False), object_pairs_hook=_unique)
        binding = dict(kind="user_import", purpose=purpose, scope=asdict(self._scope))
        if pin is not None:
            with self.read(pin, purpose=purpose):
                snapshot["artifact_id"] = pin.artifact_id
                binding["file"] = asdict(pin)
        if refs:
            for ref in refs:
                with self.read(ref, purpose="reference"):
                    pass
            snapshot["reference_artifact_ids"] = [ref.artifact_id for ref in refs]
            binding["references"] = [asdict(ref) for ref in refs]
        snapshot["project_input"] = binding
        return snapshot
