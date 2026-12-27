"""Smoke-test the non-root image on an isolated GitHub-hosted runner."""

import http.client
import json
import os
import secrets
import subprocess
import sys
import time
from contextlib import ExitStack


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True, timeout=40).strip()


def get(port, path, expected, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", path, headers=headers or {})
        response = conn.getresponse()
        body = response.read()
        if response.status != expected:
            raise RuntimeError(f"{path}: HTTP {response.status}, expected {expected}")
        return body
    finally:
        conn.close()


def verify(image):
    if os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("MUSE_RUNNER_ENVIRONMENT") != "github-hosted":
        raise RuntimeError("requires a GitHub-hosted runner")
    info = json.loads(docker("image", "inspect", image))[0]
    config = info["Config"]
    if (info["Architecture"] != "amd64" or info["Os"] != "linux"
            or config["User"] != "65532:65532"
            or config["Labels"]["org.opencontainers.image.revision"] != os.environ["GITHUB_SHA"]
            or image != "muse:muse-v" + config["Labels"]["org.opencontainers.image.version"]):
        raise RuntimeError("image identity mismatch")
    args = ["--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "-p", "127.0.0.1::8000", "-p", "127.0.0.1::8001",
            "-e", "MUSE_ORG=org", "-e", "MUSE_PROJECT=project",
            "-e", "MUSE_USER=owner", "-e", "MUSE_STATION=station"]
    for role in ("MANAGEMENT", "IMAGE", "VIDEO"):
        key = f"MUSE_{role}_TOKEN"
        os.environ[key] = secrets.token_hex(32)
        args.extend(["-e", key])
    with ExitStack() as cleanup:
        volume = docker("volume", "create")
        cleanup.callback(docker, "volume", "rm", volume)
        for attempt in range(2):
            with ExitStack() as run:
                cid = docker("run", "-d", *args, "-v", volume + ":/data", image)
                run.callback(docker, "rm", "-f", cid)
                ports = json.loads(docker("inspect", cid))[0]["NetworkSettings"]["Ports"]
                api, ui = [int(ports[f"{p}/tcp"][0]["HostPort"]) for p in (8000, 8001)]
                for _ in range(50):
                    try:
                        get(api, "/ready", 200)
                        break
                    except (OSError, http.client.HTTPException):
                        time.sleep(0.2)
                else:
                    raise RuntimeError("managed image did not become ready")
                get(api, "/health", 200)
                get(api, "/v1/capabilities", 403)
                get(ui, "/works", 403)
                headers = {"Authorization": "Bearer " + os.environ["MUSE_MANAGEMENT_TOKEN"],
                           "X-Organization-Id": "org", "X-User-Id": "owner",
                           "X-Station-Id": "station", "X-Request-Id": secrets.token_hex(16)}
                if json.loads(get(ui, "/works", 200, headers)) != {"works": [], "enabled": []}:
                    raise RuntimeError("unexpected initial catalog")
                get(ui, "/works", 403, dict(headers, **{"X-User-Id": "other"}))
                for role in ("IMAGE", "VIDEO"):
                    caller = {"Authorization": "Bearer " + os.environ[f"MUSE_{role}_TOKEN"],
                              "X-Caller-Id": role.lower() + "-mcp", "X-Project-Id": "project",
                              "X-Organization-Id": "org", "X-User-Id": "owner"}
                    if json.loads(get(api, "/v1/capabilities", 200, caller))["capabilities"] != []:
                        raise RuntimeError("unexpected active models")
                    get(ui, "/works", 403, caller)
                docker("stop", "--time=12", cid)
                if json.loads(docker("inspect", cid))[0]["State"]["ExitCode"] != 0:
                    raise RuntimeError("managed shutdown failed")
                print("managed image on shared test volume: pass", attempt + 1)


if __name__ == "__main__":
    verify(sys.argv[1])
