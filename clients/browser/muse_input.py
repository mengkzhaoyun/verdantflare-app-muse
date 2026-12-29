"""Private browser input reader. Only the installation supplies addresses and secrets."""
from hashlib import sha256
import os
import ssl
from types import SimpleNamespace
from http.client import HTTPConnection, HTTPSConnection
import json
import re
from urllib.parse import urlsplit

from muse_composer import ComposerStopped


class _InputTask:
    purpose = "generate"
    references = ()
    frame = pin = None

    def __init__(self, media, scope, intent, params):
        self.media = media
        self._binding = dict(media=media, scope=scope, intent=intent, kind="text", purpose=self.purpose)
        if "image_output" in params:
            self.frame = SimpleNamespace(**params["image_output"])
            self.purpose = "first_frame"
            self._binding.update(kind="task_output", purpose=self.purpose, frame=dict(params["image_output"]))
        if "project_input" in params:
            from muse_project import ProjectScope, project_pins, validate_project_options
            validate_project_options(media, params)
            self.purpose = "edit" if intent["operation"] == "edit" else "reference"
            self.pin, self.references = project_pins(ProjectScope(**scope), params,
                                                     purpose=self.purpose, image=True)
            self._binding.update(kind="user_import", purpose=self.purpose)
            if self.pin:
                self._binding.update(artifact_id=self.pin.artifact_id, sha256=self.pin.sha256)
            if self.references:
                self._binding["references"] = [dict(artifact_id=p.artifact_id, sha256=p.sha256)
                                                for p in self.references]
        self._params = params

    def binding(self):
        return self._binding

    def arguments(self):
        return dict(model=self._binding["intent"]["model_id"], operation=self._binding["intent"]["operation"], parameters=self._params)


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def text_loader(*, organization, user, project, account, media, origin, token):
    """Build a fixed-domain reader without inheriting ambient proxies or redirects."""
    valid = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,191}").fullmatch
    if (media not in ("image", "video") or not all(valid(x) for x in (organization, user, project, account))
            or not re.fullmatch(r"[!-~]{32,512}", token)
            or not re.fullmatch(r"(https://[a-zA-Z0-9][a-zA-Z0-9.-]*|http://127\.0\.0\.1)(:[1-9][0-9]{0,4})?", origin)):
        raise ValueError("invalid_input_reader")
    endpoint = urlsplit(origin)
    port = endpoint.port
    connect = HTTPSConnection if endpoint.scheme == "https" else HTTPConnection
    ca = os.getenv("MUSE_DOMAIN_CA_FILE")
    if ca and not os.path.isabs(ca):
        raise ValueError("invalid_domain_ca")
    options = {"context": ssl.create_default_context(cafile=ca)} if ca and endpoint.scheme == "https" else {}
    scope = dict(organization_id=organization, user_id=user, project_id=project)
    bound = media, account

    def load(*, media, account, task_id, key, digest, frame_digest=None, purpose=None, revision_id=None):
        try:
            if (bound != (media, account) or not valid(task_id) or not valid(key)
                    or not re.fullmatch("[a-f0-9]{64}", digest)):
                raise ValueError
            identity = ["input-v1", organization, user, project, media, account, task_id, key, digest]
            if frame_digest is not None:
                if media != "video" or not re.fullmatch("[0-9a-f]{64}", frame_digest):
                    raise ValueError
                identity[0] = "frame-input-v1"
                identity.append(frame_digest)
            imported = purpose is not None or revision_id is not None
            if imported:
                if (media != "image" or frame_digest is not None or purpose not in ("edit", "reference")
                        or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", revision_id)):
                    raise ValueError
                identity[0] = "project-input-v1"
                identity.extend([purpose, revision_id])
            conn = connect(endpoint.hostname, port, timeout=5, **options)
            try:
                conn.request("POST", "/internal/muse/text-input", json.dumps(identity).encode("ascii"),
                             {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
                res = conn.getresponse()
                if (res.status != 200 or res.headers.get_all("Content-Type") != ["application/json"]
                        or res.headers.get_all("Cache-Control") != ["no-store"] or "Content-Encoding" in res.headers):
                    raise ValueError
                data = res.read(65537)
            finally:
                conn.close()
            if len(data) > 65536:
                raise ValueError
            echo, params = json.loads(data.decode("utf8"), object_pairs_hook=_unique)
            model = "muse-" + media + "-2"
            selector = "engine" if media == "image" else "route"
            allowed = {"model", selector, "project_id", "prompt", "aspect_ratio"}
            if media == "video":
                allowed.add("duration_seconds")
            if frame_digest is not None:
                frame = params["image_output"]
                allowed.update(("artifact_id", "image_output"))
                if (not isinstance(frame, dict) or set(frame) != {"artifact_id", "image_task", "slot", "sha256"}
                        or frame["artifact_id"] != params["artifact_id"] or frame["sha256"] != frame_digest
                        or type(frame["slot"]) is not int or not 0 <= frame["slot"] < 2**63
                        or not re.fullmatch(r"imgtask-[0-9a-f]{16}", frame["image_task"])
                        or not re.fullmatch(r"vfa1_[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
                                            frame["artifact_id"])):
                    raise ValueError
            if imported:
                allowed.update(("project_input", "artifact_id", "reference_artifact_ids", "options"))
                if not isinstance(params.get("project_input"), dict):
                    raise ValueError
            if (echo != identity or not isinstance(params, dict) or set(params) - allowed
                    or params.get("model") != model or params.get("project_id") != project
                    or params.get(selector) != "muse"):
                raise ValueError
            canonical = json.dumps(params, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            if sha256(canonical.encode()).hexdigest() != digest:
                raise ValueError
            intent = dict(schema_version=1, domain_task_id=task_id, idempotency_key=key,
                          channel_account_id=account, model_id=model, operation="generate", input_sha256=digest)
            if imported:
                intent["operation"] = "edit" if purpose == "edit" else "generate"
                return _InputTask(media, dict(scope, revision_id=revision_id), intent, params)
            return _InputTask(media, scope, intent, params)
        except Exception:
            raise ComposerStopped("input_unavailable") from None

    return load


def installed_submission(*, observe=None):
    """Consume installation credentials before starting any desktop subprocess."""
    env = os.environ
    settings = {}
    for media in ("image", "video"):
        prefix = "MUSE_" + media.upper() + "_INPUT_"
        origin, token = env.pop(prefix + "ORIGIN", ""), env.pop(prefix + "TOKEN", "")
        if origin or token:
            settings[media] = (origin, token)
    if not settings or observe is None:
        return None
    if not callable(observe):
        raise ValueError("invalid_submission_observer")

    from muse_dispatch import serve_submission
    reserved = {env.get(key) for key in ("MUSE_MANAGEMENT_TOKEN", "MUSE_CATALOG_PASSWORD", "ETCD_PASSWORD",
                                         "IMAGE_PROJECT_SERVICE_TOKEN", "VIDEO_PROJECT_SERVICE_TOKEN")}
    for domain in ("IMAGE", "VIDEO"):
        for role in ("TOKEN", "LOOKUP_TOKEN", "BUDGET_TOKEN", "FRAME_TOKEN", "COLLECT_TOKEN",
                     "ORIGINAL_TOKEN", "STUDIO_TOKEN", "IMPORT_TOKEN"):
            reserved.add(env.get("MUSE_" + domain + "_" + role))
    readers = {}
    for media, (origin, token) in settings.items():
        if not origin or not token or token in reserved:
            raise ValueError("invalid_input_credentials")
        reserved.add(token)
        readers[media] = text_loader(organization=env.get("MUSE_ORG", ""), user=env.get("MUSE_USER", ""),
                                     project=env.get("MUSE_PROJECT", ""), account=env.get("MUSE_ACCOUNT", ""),
                                     media=media, origin=origin, token=token)

    def load(*, media, **query):
        if media not in readers:
            raise ComposerStopped("input_unavailable")
        return readers[media](media=media, **query)

    def submit(owner, source, sink):
        return serve_submission(owner, source, sink, load=load, observe=observe)

    # Only a code-installed response adapter may declare supported operations.
    # Credentials and the presence of a socket alone never advertise readiness.
    supported = getattr(observe, "operations", ())
    submit.operations = tuple(op for op in ("image.generate", "image.edit", "video.generate")
                              if op.partition(".")[0] in readers and op in supported)
    return submit
