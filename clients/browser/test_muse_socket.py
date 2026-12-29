"""Opt-in Chromium to loopback WSS. No live traffic, accounts or website codec."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import ssl
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest

from muse_composer import AcceptanceUnknown, Composer, Trace
from muse_response import SocketResponses
from test_muse_composer import HTML


def local_tls(root):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(hours=1))
            .sign(key, hashes.SHA256()))
    pem = Path(root) / "test.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    return context


@unittest.skipUnless(os.getenv("MUSE_TEST_LOOPBACK_WSS") == "1", "requires websockets.sync and cryptography")
class BrowserSocketTest(unittest.TestCase):
    def exercise(self, same_connection):
        from playwright.sync_api import sync_playwright
        from websockets.sync.server import serve
        from websockets.exceptions import ConnectionClosed

        signal = Event()
        requests = []

        def peer(ws):
            try:
                if ws.request.path.endswith("?other"):
                    if signal.wait(6):
                        ws.send(b"ticket:accepted")
                else:
                    msg = ws.recv(timeout=6)
                    requests.append(msg)
                    if msg == b"ticket:landscape":
                        signal.set()
                        ws.send(b"older:accepted")
                        if same_connection:
                            ws.send(b"ticket:accepted")
                for _ in ws:
                    pass
            except ConnectionClosed:
                return

        def home(ws, request):
            if request.path == "/":
                response = ws.respond(200, HTML)
                del response.headers["Content-Type"]
                response.headers["Content-Type"] = "text/html"
                return response
            if request.path not in ("/v1/noise?other", "/v1/noise?send"):
                return ws.respond(404, "")

        with TemporaryDirectory() as root, serve(peer, "127.0.0.1", 0, ssl=local_tls(root), process_request=home,
                                                origins=["https://muse.ai"]) as server:
            port = server.socket.getsockname()[1]
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True, args=[
                        "--no-proxy-server", "--disable-background-networking",
                        f"--host-resolver-rules=MAP hatch.metaaivm.com 127.0.0.1:{port}, MAP muse.ai 127.0.0.1:{port}, MAP * ~NOTFOUND"])
                    try:
                        page = browser.new_page(ignore_https_errors=True, service_workers="block")
                        endpoint = "wss://hatch.metaaivm.com/v1/noise"
                        sockets = SocketResponses(page, lambda url: url == endpoint)
                        page.goto("https://muse.ai/")
                        page.evaluate("""async endpoint => {
                            const pair = await Promise.all(["?send","?other"].map(s => new Promise((ok,bad)=>{
                                const ws = new WebSocket(endpoint+s);
                                ws.onopen = () => ok(ws);
                                ws.onerror = () => bad(Error("local connection failed"));
                            })));
                            window.pair = pair;
                            window.otherReply = false;
                            pair[1].onmessage = async event => {
                                window.otherReply = (await event.data.text()) === "ticket:accepted";
                            };
                            send.addEventListener("click", () => pair[0].send(
                                new TextEncoder().encode("ticket:" + field.value)), true);
                        }""", endpoint)
                        trace = Trace("thread", "00000000-0000-4000-8000-000000000001",
                                      "00000000-0000-4000-8000-000000000002", "call_" + "1"*32)
                        confirmed = []

                        def subscribe():
                            return sockets.observe(
                                lambda frame: "ticket" if frame == b"ticket:landscape" else None,
                                lambda frame, key: trace if frame == (key + ":accepted").encode() else None,
                                timeout=1300)

                        sender = Composer(page, media="image", check=lambda: True, claim=lambda *_: True,
                                          observe=subscribe, pin=lambda item: confirmed.append(item) is None)
                        if same_connection:
                            self.assertEqual(sender.send_once("landscape"), trace)
                            self.assertEqual(confirmed, [trace])
                        else:
                            with self.assertRaises(AcceptanceUnknown):
                                sender.send_once("landscape")
                            self.assertEqual(confirmed, [])
                        page.wait_for_function("window.otherReply === true", timeout=2000)
                        self.assertEqual(requests, [b"ticket:landscape"])
                        self.assertEqual(page.evaluate("submissions"), 1)
                    finally:
                        browser.close()
            finally:
                server.shutdown()
                worker.join(timeout=5)
                self.assertFalse(worker.is_alive())

    def test_binary_response_on_sending_connection(self):
        self.exercise(True)

    def test_other_connection_cannot_confirm(self):
        self.exercise(False)
