"""Start the unpacked Muse executable on an ephemeral loopback port."""

import base64
import http.client
import json
import os
from pathlib import Path
import queue
import re
import secrets
import subprocess
import sys
import tempfile
import threading


def check(binary, directory):
    secret = secrets.token_hex(32)
    auth = base64.b64encode(("local:" + secret).encode()).decode()
    env = dict(MUSE_LOCAL_SECRET=secret, MUSE_DB=str(directory / "orders.db"),
               MUSE_ORG="local", MUSE_PROJECT="demo", MUSE_USER="local", MUSE_PORT="0")
    if os.name == "nt":
        env["SystemRoot"] = os.environ["SystemRoot"]
    with subprocess.Popen([binary], cwd=directory, env=env, stderr=subprocess.PIPE,
                          text=True, stdin=subprocess.DEVNULL) as proc:
        try:
            lines = queue.Queue()
            threading.Thread(target=lambda: lines.put(proc.stderr.readline()), daemon=True).start()
            match = re.search(r"http://127\.0\.0\.1:([0-9]+)$", lines.get(timeout=20))
            if not match:
                raise RuntimeError("workbench did not bind a loopback port")
            conn = http.client.HTTPConnection("127.0.0.1", int(match[1]), timeout=5)
            try:
                def request(path, expected=200, signed=True):
                    headers = {"Authorization": "Basic " + auth} if signed else {}
                    conn.request("GET", path, headers=headers)
                    response = conn.getresponse()
                    body = response.read()
                    if response.status != expected:
                        raise RuntimeError(f"{path}: unexpected HTTP {response.status}")
                    return body
                request("/works", 401, False)
                if json.loads(request("/works")) != {"enabled": [], "works": []}:
                    raise RuntimeError("new installation is not empty")
                for path, marker in (("/", b"worksGrid"), ("/app.css", b".works-grid"),
                                     ("/app.js", b"/works")):
                    if marker not in request(path):
                        raise RuntimeError(f"missing embedded resource: {path}")
            finally:
                conn.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


if __name__ == "__main__":
    executable = Path(sys.argv[1]).resolve(strict=True)
    with tempfile.TemporaryDirectory() as folder:
        for _ in range(2):
            check(executable, Path(folder))
    print("packaged workbench: launch, authentication, assets and restart OK")
