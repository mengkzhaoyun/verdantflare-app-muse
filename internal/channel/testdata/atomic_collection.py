"""Opt-in local atomic clients against MCP results and isolated Station TLS.

The Studio revision binding and transport are test doubles. Resolution, stored
bytes, MCP result bodies, client validation and local sidecars are real.
"""
from contextlib import redirect_stdout
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import ssl
import sys
from unittest.mock import Mock, patch
from urllib.parse import urlencode

import httpx


def collect(work, scope, domain, body, expected, cert, revision):
    from muse_output import _uuid7

    endpoint = os.environ["MUSE_TEST_STATION_URL"]
    assert re.fullmatch(r"https://127[.]0[.]0[.]1:[0-9]+", endpoint)
    root = Path(os.environ["MUSE_DOMAIN_CHECKOUT"]) / "verdantflare-skills" / "skills"
    scripts = root / ("verdantflare-atomic-" + domain) / "scripts"
    assert scripts.is_dir()
    sys.path.insert(0, str(scripts))
    project = scope.project_id
    dest = work / "atomic"
    dest.mkdir(exist_ok=True)
    downloads = {}
    reads = []
    tls = ssl.create_default_context(cadata=cert)
    headers = {"Authorization": "Bearer " + os.environ["MUSE_TEST_STATION_AUTH"],
               "X-Organization-Id": scope.organization_id, "X-User-Id": scope.user_id,
               "Accept-Encoding": "identity"}

    def read(name, args):
        fixed = args["artifact_id"]
        assert name == "artifact.read" and fixed in expected
        assert args == dict(project_id=project, revision_id=revision, artifact_id=fixed, mode="download")
        result = client.post("/v2/artifacts/media/resolve", headers={"X-Request-Id": _uuid7(), "X-Project-Id": project},
                             json=dict(project_id=project, artifact_id=fixed))
        assert result.status_code == 200
        version = result.json()
        assert version["version_id"] == fixed[5:] and version["source"]["run_id"] == body["task_id"]
        assert version["source"]["service_id"] == domain
        path = "/v2/artifacts/" + fixed[5:] + "/content"
        keys = {k: version[k] for k in ("store_id", "artifact_id")}
        target = path + "?" + urlencode(dict(keys, project_id=project, project_revision_id=revision))
        downloads[target] = (path, keys, version)
        return dict(status="hit", artifact_id=fixed, sha256=version["sha256"], size=version["size"],
                    mime=version["mime"], content_path=target)

    def get(target, stream, size):
        path, keys, version = downloads[target]
        response = client.get(path, params=keys, headers={"X-Request-Id": _uuid7()})
        assert response.status_code == 200 and len(response.content) == size, (response.status_code, len(response.content), size)
        assert sha256(response.content).hexdigest() == version["sha256"]
        reads.append("vfa1_" + version["version_id"])
        stream.write(response.content)

    with httpx.Client(base_url=endpoint, headers=headers, verify=tls, trust_env=False) as client:
        if domain == "image":
            import image_client as skill
            outputs = skill.image_outputs(body, project, body["task_id"])
            assert [row["artifact_id"] for row in outputs] == expected
            def run():
                for row in outputs:
                    path = dest / ("image-" + str(row["index"]) + ".webp")
                    with patch.object(skill, "call_mcp_tool", side_effect=lambda _, token, name, args: read(name, args)), \
                            patch.object(skill, "Studio", return_value=Mock(get=get)), redirect_stdout(io.StringIO()):
                        assert skill.download_artifact(endpoint + "/mcp", "fixture", row["artifact_id"],
                            path, project_id=project, revision_id=revision, expected=row) == row["sha256"]
        else:
            import video_client as skill
            def run(fetch=get):
                with patch.object(skill, "check_mcp_tools", return_value={"tools": ["artifact.read"]}), \
                        patch.object(skill, "_call_inventory_tool", side_effect=lambda _, inv, name, args: read(name, args)), \
                        patch.object(skill, "_artifact_get", side_effect=lambda _, *args: fetch(*args)):
                    result = skill.download_mcp_result(None, body, dest / "video.mp4",
                                                       project_id=project, revision_id=revision)
                    assert result["download"]["verified"] and result["download"]["artifact_id"] == expected[0]
        before = list(dest.glob(domain + "*.json"))
        video = dest / "video.mp4"
        if domain == "video" and not before and body["media"]["sha256"] == (
                "2622add7f1a7f25e1bf510303c769ee3b78e2a55a0385e64e2875c3c0e288ca7"):
            muted = (Path(os.environ["MUSE_LOCAL_FIXTURES"]) / "V4-iceland.mp4").read_bytes()
            assert sha256(muted).hexdigest() == "acd4364014de4bc19f336c0214593353a5f3d82a521690e910b5f00b58368eac"
            wrong = Mock(side_effect=lambda target, stream, size: stream.write(muted))
            try:
                run(wrong)
            except skill.ClientError:
                wrong.assert_called_once()
                assert not video.exists() and not (dest / "video.mp4.json").exists()
                (work / "muted-rejected").touch()
            else:
                raise AssertionError("accepted muted copy as original")
        run()
        run()
        if domain == "video":
            assert sha256(video.read_bytes()).hexdigest() == body["media"]["sha256"]
        assert reads == ([] if before else expected)
        receipts = [json.loads(path.read_text()) for path in dest.glob(domain + "*.json")]
        assert sorted(row["artifact_id"] for row in receipts) == sorted(expected)
        for _, _, version in downloads.values():
            assert any(row["sha256"] == version["sha256"] and row["size"] == version["size"]
                       and row["artifact_id"] == "vfa1_" + version["version_id"] for row in receipts)
