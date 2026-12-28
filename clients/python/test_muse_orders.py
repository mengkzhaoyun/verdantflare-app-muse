"""Client contract checks with no external services."""
from hashlib import sha256
import json
import unittest

import httpx

from muse_orders import Orders


def receipt(media, state="queued", accepted=None, reason="", **extra):
    return dict(schema_version=1, media=media, call_id="call", state=state,
                accepted=accepted, reason_code=reason, **extra)


class OrdersTest(unittest.TestCase):
    def client(self, media, handler):
        client = httpx.Client(base_url="https://local.invalid", transport=httpx.MockTransport(handler))
        self.addCleanup(client.close)
        return Orders(client, media)

    def test_manifest_size(self):
        from test_muse_image import sample
        data = sample("PNG")
        headers = {"Content-Type": "image/png", "X-Schema-Version": "1", "X-Call-ID": "call",
                   "X-Output-Index": "1", "X-Content-SHA256": sha256(data).hexdigest()}
        orders = self.client("image", lambda req: httpx.Response(200, headers=headers, content=data))
        self.assertNotIn("output_count", orders.result_with_info("call", 1)[1])
        for value in ("0", "1", "02", "2.0", "-2", "9223372036854775808"):
            headers["X-Output-Count"] = value
            with self.assertRaisesRegex(ValueError, "invalid_output_count"):
                orders.result_with_info("call", 1)
        headers["X-Output-Count"] = "2"
        self.assertEqual(orders.result_with_info("call", 1)[1]["output_count"], 2)

    def test_states(self):
        for media in ("image", "video"):
            for state, accepted, reason in [
                ("queued", None, ""), ("acceptance_unknown", None, "submission_unknown"),
                ("cancelled", False, "revoked"), ("failed", False, "moderation"),
                ("running", True, ""), ("collecting", True, ""),
                ("collection_failed", True, "collection_failed"),
                ("failed", True, "provider_failed"), ("succeeded", True, ""),
            ]:
                with self.subTest(media=media, state=state, accepted=accepted):
                    data = receipt(media, state, accepted, reason)
                    if accepted:
                        data["provider_job_id"] = "job"
                    orders = self.client(media, lambda req: httpx.Response(200, json=data))
                    self.assertEqual(orders.status("call"), data)
                    data["accepted"] = not accepted
                    with self.assertRaises(ValueError):
                        orders.status("call")

    def test_controls_rejected_only_for_new_submissions(self):
        for media in ("image", "video"):
            sent = []

            def reply(req):
                sent.append(req.method)
                self.assertEqual(req.url.path, "/v1/calls/by-idempotency/k")
                encoded = req.headers["X-Muse-Expected-Intent"]
                self.assertEqual(json.loads(encoded)["input_sha256"], sha256(b'{"budget_limit":null}').hexdigest())
                return httpx.Response(200, json=receipt(media),
                                      headers={"X-Muse-Verified-Intent-SHA256": sha256(encoded.encode()).hexdigest()})

            orders = self.client(media, reply)
            args = dict(task="t", key="k", account="a", model="m", operation="generate")
            for field in ("budget_limit", "budget_unit", "price_ceiling", "budget_per_call", "total_budget",
                          "points", "platform_points", "budget", "quote_id", "approval", "approved",
                          "approval_id", "budget_approved"):
                with self.subTest(media=media, field=field), self.assertRaisesRegex(ValueError, "unsupported_parameter"):
                    orders.submit(**args, parameters={field: None})
            self.assertEqual(sent, [])
            self.assertEqual(orders.recover(**args, parameters={"budget_limit": None}), receipt(media))
            self.assertEqual(sent, ["GET"])

    def test_invalid_queries_stop(self):
        valid = receipt("image")
        for change in [dict(call_id="wrong"), dict(media="video"), dict(schema_version=True),
                       dict(state="unknown"), dict(provider_job_id="job"), dict(accepted=0),
                       dict(state="succeeded", accepted=True), dict(reason_code="revoked")]:
            with self.subTest(change=change):
                orders = self.client("image", lambda req: httpx.Response(200, json={**valid, **change}))
                with self.assertRaises(ValueError):
                    orders.status("call")

    def test_malformed_submission_only_queries_once(self):
        for media in ("image", "video"):
            valid = receipt(media)
            duplicate = json.dumps(valid)[:-1] + ', "accepted": null}'
            for broken in ("", "{", duplicate, json.dumps(dict(valid, state="succeeded"))):
                with self.subTest(media=media, body=broken):
                    sent = []

                    def reply(req):
                        sent.append(req)
                        if req.method == "POST":
                            return httpx.Response(200, text=broken)
                        self.assertEqual(req.url.path, "/v1/calls/by-idempotency/k")
                        self.assertEqual(json.loads(req.headers["X-Muse-Expected-Intent"]),
                                         json.loads(sent[0].content))
                        digest = sha256(req.headers["X-Muse-Expected-Intent"].encode()).hexdigest()
                        return httpx.Response(200, json=valid,
                                              headers={"X-Muse-Verified-Intent-SHA256": digest})

                    got = self.client(media, reply).submit(task="t", key="k", account="a",
                                                          model="m", operation="generate", parameters={})
                    self.assertEqual(got, valid)
                    self.assertEqual([r.method for r in sent], ["POST", "GET"])

    def test_gateway_errors_after_commit(self):
        for media in ("image", "video"):
            for fault in ("proxy", "gzip", "closed", "denied"):
                with self.subTest(media=media, fault=fault):
                    methods = []

                    def reply(req):
                        methods.append(req.method)
                        if req.method == "GET":
                            self.assertEqual(req.url.path, "/v1/calls/by-idempotency/k")
                            intent = req.headers["X-Muse-Expected-Intent"]
                            self.assertEqual(json.loads(intent)["domain_task_id"], "t")
                            return httpx.Response(200, json=receipt(media), headers={
                                "X-Muse-Verified-Intent-SHA256": sha256(intent.encode()).hexdigest()})
                        if fault == "proxy":
                            return httpx.Response(503, text="gateway temporarily unavailable")
                        if fault == "gzip":
                            return httpx.Response(200, content=b"damaged", headers={"Content-Encoding": "gzip"})
                        if fault == "closed":
                            return httpx.Response(503, json={"schema_version": 1,
                                                            "error": {"code": "channel_unavailable"}})
                        return httpx.Response(403)

                    orders = self.client(media, reply)
                    args = dict(task="t", key="k", account="a", model="m",
                                operation="generate", parameters={})
                    if fault in ("closed", "denied"):
                        with self.assertRaises(httpx.HTTPStatusError):
                            orders.submit(**args)
                        self.assertEqual(methods, ["POST"])
                    else:
                        self.assertEqual(orders.submit(**args), receipt(media))
                        self.assertEqual(methods, ["POST", "GET"])

    def test_recovery_requires_verified_query(self):
        for media in ("image", "video"):
            for headers in ({}, {"X-Muse-Verified-Intent-SHA256": "0" * 64}):
                with self.subTest(media=media, headers=headers):
                    def reply(req):
                        self.assertEqual(req.method, "GET")
                        self.assertNotIn("secret", req.headers["X-Muse-Expected-Intent"])
                        return httpx.Response(200, headers=headers, json=receipt(media))

                    with self.assertRaisesRegex(ValueError, "unverified_intent"):
                        self.client(media, reply).recover(task="t", key="k", account="a",
                                                          model="m", operation="generate",
                                                          parameters={"prompt": "secret"})

    def test_original_must_be_complete_and_bound(self):
        for media, mime, other in [("image", "image/webp", "video/mp4"),
                                   ("video", "video/mp4", "image/webp")]:
            headers = {"Content-Type": mime, "X-Schema-Version": "1", "X-Call-ID": "call",
                       "X-Output-Index": "0", "X-Content-SHA256": sha256(b"x").hexdigest()}
            for status, change in [(206, {}), (200, {"Content-Range": "bytes 0-0/100"}),
                                   (200, {"Content-Type": other}), (200, {"Content-Length": "2"}),
                                   (200, {"X-Output-Index": "1"}), (200, {"X-Call-ID": "other"}),
                                   (200, {"X-Content-SHA256": "0" * 64})]:
                with self.subTest(media=media, status=status, change=change):
                    orders = self.client(media, lambda req: httpx.Response(
                        status, headers={**headers, **change}, content=b"x"))
                    with self.assertRaisesRegex(ValueError, "invalid_original"):
                        orders.result("call")
