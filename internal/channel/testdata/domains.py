"""Runs under TestDomainLoopback. No live provider or Station client."""
import asyncio
import json
import os
from pathlib import Path
import site
import sys
from unittest.mock import patch
from urllib.parse import urlparse

cfg = json.load(sys.stdin)
assert urlparse(cfg["url"]).hostname in {"127.0.0.1", "::1"}
if os.getenv("MUSE_TEST_DEPS"):
    site.addsitedir(os.environ["MUSE_TEST_DEPS"])
root = Path(cfg["root"])
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "clients/python"))
for domain in ("image", "video"):
    sys.path.insert(0, str(root / ("verdantflare-app-" + domain) / "services" / (domain + "-mcp-server")))

import httpx
import jsonschema
from muse_orders import Orders
from src import muse as image, server as images
from app import muse as video, server as videos

schema = json.loads((root / "docs/design/contracts/v1/mcp-budget-response.schema.json").read_text(encoding="utf8"))


class LoseReply(httpx.HTTPTransport):
    """Simulate a committed POST whose response never reached the caller."""
    posts = 0

    def handle_request(self, request):
        if request.method == "POST":
            self.posts += 1
            assert b"private" not in request.content
            assert b"points" not in request.content and b"budget" not in request.content
            response = super().handle_request(request)
            response.close()
            raise httpx.ReadTimeout("lost response")
        return super().handle_request(request)


def check(domain, field, adapter, server, sample):
    model = "muse-" + domain + "-2"
    args = dict(project_id="p", prompt="private", model=model, **{field: "muse"})
    task = "task-" + domain
    key = "intent-" + domain
    other = "video" if domain == "image" else "image"
    auth = {"Authorization": "Bearer " + cfg["tokens"][domain]}
    transport = LoseReply(trust_env=False)
    with httpx.Client(base_url=cfg["url"], headers=auth, transport=transport, trust_env=False) as client:
        orders = Orders(client, domain)
        if cfg["phase"] == "queue":
            with patch.object(server, "authorize", return_value={"organization_id": "org", "user_id": "u"}):
                call = server.mcp.call_tool
                tool = domain + ".create"
                quote = asyncio.run(call(domain + ".budget", {"tool": tool, "arguments": args})).structured_content
                jsonschema.validate(quote, schema)
                assert quote["status"] == "unknown" and quote["points"] is None
                assert quote["items"] == [{"source": "muse", "amount": None, "unit": None}]
                assert "private" not in json.dumps(quote)
                stopped = asyncio.run(call(tool, dict(args, idempotency_key=key)))
                assert stopped.is_error and stopped.structured_content["error"]["reason_code"] == "website_only"
                assert transport.posts == 0
            # Independent host fixture. Never use a public request as approval.
            def submit(parameters):
                return adapter.submit_intent(orders, task=task, key=key, account="account",
                                             model=model, operation="generate", parameters=parameters)
            queued = submit(args)
            assert queued["state"] == "queued" and transport.posts == 1
            assert orders.by_key(key) == queued
            try:
                submit(dict(args, prompt="private changed"))
            except httpx.HTTPStatusError as exc:
                assert exc.response.status_code == 409
            else:
                raise AssertionError("lost conflict accepted a different request")
            assert transport.posts == 2
        else:
            original = dict(task=task, key=key, account="account", model=model, operation="generate",
                            parameters=dict(reversed(list(args.items()))))
            receipt = orders.recover(**original)
            assert receipt == orders.by_key(key)
            for different in (dict(task="other"), dict(account="other"), dict(model="other"),
                              dict(parameters=dict(args, prompt="private changed"))):
                try:
                    orders.recover(**{**original, **different})
                except httpx.HTTPStatusError as exc:
                    assert exc.response.status_code == 409
                else:
                    raise AssertionError("recovery accepted different intent")
            assert transport.posts == 0
            if cfg["phase"] == "recover":
                assert receipt["state"] == "queued" and receipt["accepted"] is None
                print(domain, "recover OK")
                return
            assert receipt["state"] == "succeeded" and receipt["accepted"] is True
            assert orders.status(receipt["call_id"]) == receipt
            assert orders.result(receipt["call_id"]) == (Path(cfg["fixtures"]) / sample).read_bytes()
            response = client.get("/v1/calls/by-idempotency/intent-" + other)
            assert response.status_code == 404 and transport.posts == 0
        print(domain, cfg["phase"], "OK")


check("image", "engine", image, images, "I3-lake.webp")
check("video", "route", video, videos, "V2-lake.mp4")
