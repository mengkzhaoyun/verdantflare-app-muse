"""Exercise the checked-out MCP catalog readers against loopback only."""
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

import httpx

params = json.load(sys.stdin)
media, origin, token = (params[key] for key in ("media", "origin", "token"))
assert media in ("image", "video") and urlsplit(origin).hostname == "127.0.0.1"
root = Path(os.environ["MUSE_DOMAIN_CHECKOUT"]) / ("verdantflare-app-" + media)
sys.path.insert(0, str(root / "services" / (media + "-mcp-server")))

if media == "image":
    from src.providers.channel import ImageChannel, ChannelUnavailable
    with httpx.Client(trust_env=False, follow_redirects=False) as client:
        reader = ImageChannel(origin, token, client)
        try:
            reader.capabilities("org")
        except ChannelUnavailable:
            pass
        else:
            raise AssertionError("missing personal scope accepted")
        # The generic Image reader supplies the organization only. This test
        # host supplies the verified user and project on its own client.
        client.headers.update({"X-User-Id": "owner", "X-Project-Id": "project"})
        value = reader.capabilities("org")
else:
    from app.channel_catalog import read_directory

    def local(request):
        assert request.method == "GET" and request.url.path == "/v1/capabilities"
        with httpx.Client(trust_env=False, follow_redirects=False) as client:
            res = client.get(origin + request.url.path, headers=dict(request.headers))
            assert "no-store" in res.headers["cache-control"]
            return httpx.Response(res.status_code, content=res.content)

    address = "http://muse-channel.verdantflare-app.svc.cluster.local:8000"
    value = read_directory("muse", address, token, muse_scope=("org", "owner", "project"),
                           transport=httpx.MockTransport(local))

assert value["channel_id"] == "muse" and value["state"] == "available"
assert len(value["capabilities"]) == 1
row = value["capabilities"][0]
assert row["model_id"] == "muse-" + media + "-2" and row["type"] == media
assert row["operation"] == media + ".generate" and row["execution_state"] == "catalog_only"
assert row["display_name"] == "Muse " + media.title() + " 2"
assert row["parameter_schema"] == {}
