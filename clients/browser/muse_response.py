"""Correlate an in-flight form request, never an activity-history response."""
from contextlib import contextmanager

from muse_composer import AcceptanceUnknown
from muse_desktop import HOME


@contextmanager
def observe_submission(page, matches_input, decode, timeout=10000):
    """The private adapter must verify the operation and exact normalized inputs.

    decode extracts only a Trace from the correlated response. No fallback to
    the latest chat, other requests, or identifiers supplied by a caller.
    """
    candidates = []
    invalid = False
    armed = False

    def request_seen(request):
        nonlocal invalid
        if (request.method != "POST" or not request.url.startswith(HOME)
                or request.resource_type not in ("fetch", "xhr")):
            return
        try:
            if (request.frame != page.main_frame or request.redirected_from
                    or matches_input(request) is not True):
                return
            if not armed or candidates:
                invalid = True
            candidates.append(request)
        except Exception:
            invalid = True

    def match(response):
        return bool(candidates) and response.request == candidates[0]

    def read_response():
        response = pending.value
        if invalid or len(candidates) != 1 or not response.ok or response.from_service_worker:
            raise AcceptanceUnknown("submission_unknown")
        evidence = decode(response)
        if invalid or len(candidates) != 1:
            raise AcceptanceUnknown("submission_unknown")
        return evidence

    def arm():
        nonlocal armed
        if invalid or candidates:
            return False
        armed = True
        return True

    def result():
        return evidence

    result.arm = arm
    page.on("request", request_seen)
    try:
        with page.expect_response(match, timeout=timeout) as pending:
            yield result
        evidence = read_response()
    finally:
        page.remove_listener("request", request_seen)


class SocketResponses:
    """Attach before navigation. Read only a single owner-approved socket family.

    The adapter supplies protocol-specific parsers. No raw frames are retained.
    An outbound match must carry an independent request identifier and exact
    normalized inputs. The inbound parser must confirm that identifier.
    """

    def __init__(self, page, accepts_url):
        self.page = page
        self.accepts_url = accepts_url
        self.active = None
        self.page.on("websocket", self.attach)

    def attach(self, socket):
        if not socket.url.startswith("wss://muse.ai/") or self.accepts_url(socket.url) is not True:
            return

        def relay(direction, frame):
            if self.active is not None:
                self.active(socket, direction, frame)

        socket.on("framesent", lambda frame: relay("sent", frame))
        socket.on("framereceived", lambda frame: relay("received", frame))

    @contextmanager
    def observe(self, identify, decode, timeout=10000):
        from time import monotonic
        if self.active is not None:
            raise AcceptanceUnknown("observer_busy")
        armed = invalid = False
        source = ticket = evidence = None

        def receive(socket, direction, frame):
            nonlocal source, ticket, evidence, invalid
            if invalid:
                return
            try:
                if direction == "sent":
                    match = identify(frame)
                    if match is None:
                        return
                    if (not armed or source is not None or not isinstance(match, str)
                            or not 0 < len(match) <= 192 or not match.strip()):
                        invalid = True
                        return
                    source, ticket = socket, match
                elif source is socket:
                    item = decode(frame, ticket)
                    if item is not None:
                        if evidence is not None and item != evidence:
                            invalid = True
                        evidence = item
            except Exception:
                invalid = True

        def arm():
            nonlocal armed
            armed = True
            return not invalid

        def result():
            return evidence

        result.arm = arm
        self.active = receive
        try:
            yield result
            deadline = monotonic() + timeout / 1000
            while evidence is None and not invalid and monotonic() < deadline:
                if source is not None and source.is_closed():
                    break
                self.page.wait_for_timeout(40)
            if invalid or evidence is None:
                raise AcceptanceUnknown("submission_unknown")
        finally:
            self.active = None
