"""Offline MCP budget calls to a local Go Muse handler. No provider access."""
import asyncio
import json
import os
from pathlib import Path
import site
import socket
import sys
from unittest.mock import patch
from urllib.parse import urlsplit

cfg = json.load(sys.stdin)
target = urlsplit(cfg["url"])
assert target.scheme == "http" and target.hostname == "127.0.0.1"
connect = socket.socket.connect


def local_only(sock, address):
    if address != (target.hostname, target.port):
        raise AssertionError("unexpected destination")
    return connect(sock, address)


if os.getenv("MUSE_TEST_DEPS"):
    site.addsitedir(os.environ["MUSE_TEST_DEPS"])
root = Path(cfg["root"])
for domain in ("image", "video"):
    sys.path.insert(0, str(root / ("verdantflare-app-" + domain) / "services" / (domain + "-mcp-server")))
    os.environ["MUSE_" + domain.upper() + "_BUDGET_TOKEN"] = cfg[domain]

import jsonschema
from src import muse_budget as image_budget, server as images
from app import muse_budget as video_budget, server as videos

schema = json.loads((root / "docs/design/contracts/v1/mcp-budget-response.schema.json").read_text(encoding="utf8"))
fixed = "vfa1_00000000-0000-7000-8000-000000000001"
image_budget.ENDPOINT = video_budget.ENDPOINT = cfg["url"] + "/v1/budget"


revoked = set()


async def check(domain, tool, **options):
    server, field = (images, "engine") if domain == "image" else (videos, "route")
    actor = dict(organization_id="org", user_id="member")
    args = dict(project_id="other" if cfg["wrong_project"] else "project",
                prompt="private lake", model="muse-" + domain + "-2",
                aspect_ratio="16:9", **{field: "muse"}, **options)
    with patch.object(server, "authorize", return_value=actor):
        reply = await server.mcp.call_tool(domain + ".budget", {"tool": tool, "arguments": args})
    result = reply.structured_content
    if cfg["denied"]:
        assert result == {"error": {"code": "forbidden"}}
        return
    if cfg["revoke"] and domain not in revoked:
        revoked.add(domain)
        assert result == {"error": {"code": "capability_not_supported", "field": "arguments.model"}}
        return
    jsonschema.validate(result, schema)
    assert result["status"] == "unknown" and result["points"] is None
    assert result["reason"] == ("rate_unknown" if domain in cfg["enabled"] else "budget_catalog_empty")
    basis = result["basis"]
    assert basis[field] == "muse" and basis["model"] == args["model"]
    assert basis["aspect_ratio"] == args["aspect_ratio"]
    if domain == "video":
        assert basis["duration_seconds"] == options["duration_seconds"]
        assert basis["mode"] == options["mode"]
    else:
        assert basis["action"] == ("edit" if tool == "image.edit" else "generate")
        assert "resolution" not in basis and "quality" not in basis
    assert result["items"] == [dict(source="muse", amount=None, unit=None)]
    assert "private" not in json.dumps(result) and fixed not in json.dumps(result)


async def run():
    socket.socket.connect = local_only
    await check("image", "image.create")
    await check("image", "image.edit", source_artifact_id=fixed)
    await check("video", "video.create", mode="text_to_video", duration_seconds=5)
    await check("video", "video.create", mode="image_to_video", duration_seconds=5,
                references={"images": [{"artifact_id": fixed, "purpose": "first_frame"}]})


asyncio.run(run())
