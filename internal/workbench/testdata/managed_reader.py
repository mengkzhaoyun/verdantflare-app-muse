"""Private stdin from the isolated managed process regression only."""
import json
import os
import site
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "clients/python"))
from muse_managed import managed_reader
from muse_project import ProjectScope


def denied(status, action, *args):
    try:
        action(*args)
    except httpx.HTTPStatusError as exc:
        assert exc.response.status_code == status
    else:
        raise AssertionError("unexpected access")


cfg = json.load(sys.stdin)
scope = ProjectScope("org", "owner", "project", "local")
if checkout := os.environ.get("MUSE_DOMAIN_CHECKOUT"):
    if deps := os.environ.get("MUSE_TEST_DEPS"):
        site.addsitedir(deps)
    sys.path.insert(0, str(Path(checkout) / "verdantflare-app-video/services/video-mcp-server"))
    from app.channel_catalog import read_directory, validate_directory

    # The generic dashboard carries no project identity. It must not get
    # personal capabilities just because it has a service credential.
    unscoped = read_directory("muse", cfg["origin"], cfg["video"])
    assert unscoped["state"] == "unavailable"
    headers = {"Authorization": "Bearer " + cfg["video"], "X-Caller-Id": "video-mcp",
               "X-Organization-Id": scope.organization_id, "X-User-Id": scope.user_id,
               "X-Project-Id": scope.project_id}
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=3) as client:
        response = client.get(cfg["origin"] + "/v1/capabilities", headers=headers)
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        catalog = validate_directory(response.json(), "muse")
        assert catalog["version"] and catalog["capabilities"] == []

for media, other, filename, size in (
        ("image", "video", "I5-iceland.webp", (2048, 1152)),
        ("video", "image", "V4-iceland-original.mp4", (1280, 720))):
    call = cfg[media + "_id"]
    args = dict(origin=cfg["origin"], media=media, token=cfg[media], scope=scope)
    with managed_reader(**dict(args, token=cfg[other])) as wrong:
        denied(403, wrong.status, call)
    with managed_reader(**dict(args, scope=ProjectScope("org", "owner", "other", "local"))) as wrong:
        denied(403, wrong.status, call)
    with managed_reader(**args) as reader:
        assert not hasattr(reader, "submit")
        denied(404, reader.status, cfg[other + "_id"])
        if media == "image" and cfg["revoked"]:
            denied(404, reader.status, call)
            denied(404, reader.by_key, media)
            denied(404, reader.result, call)
            continue
        receipt = reader.by_key(media)
        assert receipt["call_id"] == call and receipt["state"] == "succeeded"
        intent = dict(task=media, key=media, account="local", model="fixture",
                      operation="generate", parameters={"fixture": media})
        assert reader.recover(**intent) == reader.status(call) == receipt
        denied(409, lambda: reader.recover(**dict(intent, parameters={"fixture": other})))
        data, info = reader.result_with_info(call)
        assert data == (Path(cfg["fixtures"]) / filename).read_bytes()
        assert (info["width"], info["height"]) == size
        if media == "video":
            assert info["duration_ms"] == 5000 and info["frames"] == 120
