"""Muse private channel client. The host supplies a scoped HTTP client."""
from hashlib import sha256
import json
import re

import httpx


_RETIRED_CONTROLS = frozenset({
    "budget_limit", "budget_unit", "price_ceiling", "budget_per_call", "total_budget",
    "points", "platform_points", "budget", "quote_id", "approval", "approved",
    "approval_id", "budget_approved",
})


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("invalid_receipt")
    return fields


def _consistent(data):
    state, accepted, reason = data.get("state"), data.get("accepted"), data.get("reason_code")
    if "accepted" not in data or not isinstance(reason, str):
        return False
    if accepted is True:
        Orders._id(data.get("provider_job_id"))
        return ((state in ("running", "collecting", "succeeded") and reason == "")
                or (state == "collection_failed" and reason == "collection_failed")
                or (state == "failed" and reason == "provider_failed"))
    if "provider_job_id" in data:
        return False
    if accepted is None:
        return ((state == "queued" and reason == "")
                or (state == "acceptance_unknown" and reason == "submission_unknown"))
    return accepted is False and (
        (state == "cancelled" and reason == "revoked")
        or (state == "failed" and reason in ("provider_rejected", "moderation", "rate_limited",
                                             "authorization_required", "entitlement_exhausted")))


class Orders:
    def __init__(self, client: httpx.Client, media: str):
        if media not in ("image", "video"):
            raise ValueError("invalid_media")
        self.client = client
        self.media = media

    @staticmethod
    def _id(value):
        if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,191}", value):
            raise ValueError("invalid_identifier")
        return value

    def _receipt(self, response, expected=None):
        response.raise_for_status()
        data = response.json(object_pairs_hook=_unique_fields)
        if (response.status_code != 200 or not isinstance(data, dict)
                or type(data.get("schema_version")) is not int or data["schema_version"] != 1
                or data.get("media") != self.media
                or (expected and data.get("call_id") != expected)
                or not _consistent(data)):
            raise ValueError("invalid_receipt")
        self._id(data.get("call_id"))
        return data

    @classmethod
    def _intent(cls, *, task, key, account, model, operation, parameters):
        # Order identifiers and digest only. The domain retains the original request.
        payload = json.dumps(parameters, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False, allow_nan=False).encode()
        return dict(schema_version=1, domain_task_id=cls._id(task),
                    idempotency_key=cls._id(key), channel_account_id=cls._id(account),
                    model_id=cls._id(model), operation=cls._id(operation),
                    input_sha256=sha256(payload).hexdigest())

    def recover(self, *, task, key, account, model, operation, parameters):
        """Rebuild the query from the domain record after restart. Never POST."""
        body = self._intent(task=task, key=key, account=account, model=model,
                            operation=operation, parameters=parameters)
        return self.by_key(key, expected=body)

    def submit(self, *, task, key, account, model, operation, parameters):
        # Old orders still need their original digest for read-only recovery.
        if not isinstance(parameters, dict) or not _RETIRED_CONTROLS.isdisjoint(parameters):
            raise ValueError("unsupported_parameter")
        body = self._intent(task=task, key=key, account=account, model=model,
                            operation=operation, parameters=parameters)
        # A missing reply never authorizes a second POST.
        try:
            response = self.client.post("/v1/calls", json=body, follow_redirects=False)
        except (httpx.TransportError, httpx.DecodingError):
            return self.by_key(key, expected=body)
        if response.status_code == 503:
            # The host explicitly rejects admission before enqueue. A proxy
            # can independently replace a committed response with a 503.
            try:
                error = response.json(object_pairs_hook=_unique_fields)
            except ValueError:
                error = None
            if (isinstance(error, dict) and type(error.get("schema_version")) is int
                    and error == {"schema_version": 1, "error": {"code": "channel_unavailable"}}):
                response.raise_for_status()
            return self.by_key(key, expected=body)
        if response.status_code in (408, 500, 502, 504):
            return self.by_key(key, expected=body)
        try:
            return self._receipt(response)
        except ValueError:
            # An unreadable success response may follow a committed order.
            return self.by_key(key, expected=body)

    def by_key(self, key, *, expected=None):
        headers = {}
        if expected is not None:
            encoded = json.dumps(expected, sort_keys=True, separators=(",", ":"))
            headers["X-Muse-Expected-Intent"] = encoded
        response = self.client.get("/v1/calls/by-idempotency/" + self._id(key),
                                   headers=headers, follow_redirects=False)
        data = self._receipt(response)
        if expected is not None and (
                response.headers.get("X-Muse-Verified-Intent-SHA256") != sha256(encoded.encode()).hexdigest()):
            raise ValueError("unverified_intent")
        return data

    def status(self, call_id):
        return self._receipt(self.client.get("/v1/calls/" + self._id(call_id),
                                             follow_redirects=False), call_id)

    def result(self, call_id, slot=0):
        return self.result_with_info(call_id, slot)[0]

    def result_with_info(self, call_id, slot=0):
        if type(slot) is not int or slot < 0:
            raise ValueError("invalid_output_index")
        response = self.client.get("/v1/calls/" + self._id(call_id) + "/result",
                                   params={"output_index": slot}, follow_redirects=False)
        response.raise_for_status()
        h, data = response.headers, response.content
        allowed = {"image/png", "image/jpeg", "image/webp"} if self.media == "image" else {"video/mp4"}
        if (response.status_code != 200 or "Content-Range" in h or not data
                or h.get("X-Schema-Version") != "1" or h.get("X-Call-ID") != call_id
                or h.get("X-Output-Index") != str(slot) or h.get("Content-Type") not in allowed
                or h.get("Content-Length") != str(len(data))
                or h.get("X-Content-SHA256") != sha256(data).hexdigest()):
            raise ValueError("invalid_original")
        if self.media == "video":
            from muse_video import inspect_video
            info = inspect_video(data)
        else:
            from muse_image import inspect_image
            info = inspect_image(data, h["Content-Type"])
        if "X-Output-Count" in h:
            total = h["X-Output-Count"]
            if not re.fullmatch(r"[1-9][0-9]{0,18}", total) or not slot < int(total) < 2**63:
                raise ValueError("invalid_output_count")
            info["output_count"] = int(total)
        return data, info
