"""Private browser input reader. Only the installation supplies addresses and secrets."""
from hashlib import sha256
from http.client import HTTPConnection, HTTPSConnection
import json
import re
from urllib.parse import urlsplit

from muse_composer import ComposerStopped


class _TextTask:
    purpose = "generate"
    references = ()
    frame = pin = None

    def __init__(self, media, scope, intent, params):
        self.media = media
        self._binding = dict(media=media, scope=scope, intent=intent, kind="text", purpose=self.purpose)
        self._params = params

    def binding(self):
        return self._binding

    def arguments(self):
        return dict(model=self._binding["intent"]["model_id"], operation="generate", parameters=self._params)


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
    scope = dict(organization_id=organization, user_id=user, project_id=project)
    bound = media, account

    def load(*, media, account, task_id, key, digest):
        try:
            if (bound != (media, account) or not valid(task_id) or not valid(key)
                    or not re.fullmatch("[a-f0-9]{64}", digest)):
                raise ValueError
            identity = ["input-v1", organization, user, project, media, account, task_id, key, digest]
            conn = connect(endpoint.hostname, port, timeout=5)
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
            if (echo != identity or not isinstance(params, dict) or set(params) - allowed
                    or params.get("model") != model or params.get("project_id") != project
                    or params.get(selector) != "muse"):
                raise ValueError
            canonical = json.dumps(params, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            if sha256(canonical.encode()).hexdigest() != digest:
                raise ValueError
            intent = dict(schema_version=1, domain_task_id=task_id, idempotency_key=key,
                          channel_account_id=account, model_id=model, operation="generate", input_sha256=digest)
            return _TextTask(media, scope, intent, params)
        except Exception:
            raise ComposerStopped("input_unavailable") from None

    return load
