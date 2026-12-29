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


# Read-only corroboration of a sender-pinned message. A video delegation
# can locate its detail but can never replace the accepted project number.
_MOUNTED_ACTIVITY = r"""pin => {
  if (location.origin !== 'https://muse.ai' || !['image','video'].includes(pin.media) ||
      typeof pin.text !== 'string' || !pin.text.trim()) return null;
  const uuid = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/;
  if (!uuid.test(pin.message) || !uuid.test(pin.execution)) return null;
  const entries = [...document.querySelectorAll('[data-message-id]')];
  if (entries.filter(el => el.dataset.messageId === pin.message).length !== 1) return null;
  function* props(el,stop) {
    const keys = Object.keys(el).filter(k => k.startsWith('__reactFiber'));
    if (keys.length !== 1) return;
    for (let n=el[keys[0]], i=0; n && (!stop || n.stateNode!==stop) && i<48; n=n.return,i++)
      if (n.memoizedProps) yield n.memoizedProps;
  }
  let matched = false;
  const replies = new Map();
  for (const row of entries) {
    for (const el of row.querySelectorAll('*')) for (const {msg} of props(el,row)) {
      if (!msg) continue;
      if (msg.messageId !== pin.message && msg.id !== pin.message) {
        if (msg.role==='user' && msg.rootMessageExecutionId===pin.execution) return null;
        if (pin.media==='video' && msg.role==='assistant' && msg.rootMessageExecutionId===pin.execution) {
          if (row.dataset.messageId!==msg.messageId || msg.id!==msg.messageId ||
              typeof msg.content!=='string' ||
              (replies.has(msg.id) && replies.get(msg.id)!==msg.content)) return null;
          replies.set(msg.id,msg.content);
        }
        continue;
      }
      if (row.dataset.messageId !== pin.message || msg.messageId !== pin.message ||
          msg.id !== pin.message || msg.role !== 'user' || msg.content !== pin.text ||
          msg.rootMessageExecutionId !== pin.execution) return null;
      matched = true;
    }
  }
  if (!matched) return null;
  const goals = new Set();
  for (const el of document.querySelectorAll('button,[role=button]'))
    for (const {action} of props(el,null)) if (action?.type === 'goal') goals.add(action);
  const hits = [...goals].filter(g => g.details?.goal_actions?.some(
    a => typeof a?.id==='string' && a.id.includes(pin.execution)));
  if (hits.length !== 1) return null;
  const row = hits[0], d = row.details, steps = d.goal_actions, first = steps[0];
  const goal = row.message_id, image = pin.media === 'image';
  const prefix = image ? 'ga-root-tool-' : 'ga-root-subagent-dispatch-';
  if (typeof goal !== 'string' || !goal.startsWith('activity_thread:') ||
      !uuid.test(goal.slice('activity_thread:'.length)) || d.goal?.id !== goal ||
      [...goals].filter(g=>g.message_id===goal).length!==1 ||
      d.goal_actions_refresh_required || d.goal_actions_has_more!==false ||
      d.goal_actions_removed?.length || d.goal_action_count!==steps.length ||
      steps.some((s,i)=>s.action_index!==i+1 || !s.id) ||
      new Set(steps.map(s=>s.id)).size!==steps.length ||
      first?.kind!=='tool_call' || !first.agent_id || first.agent_id!==d.activity_thread_agent_id ||
      !/^call_[a-f0-9]{32}$/.test(first.subject_id) ||
      steps.filter(s=>s.subject_id===first.subject_id).length!==1 ||
      first.id!==prefix+pin.execution+'-'+first.subject_id) return null;
  if (row.status==='success') {
    if (d.finish_status?.status!=='success' || first.status!=='SUCCESS') return null;
  } else if (row.status!=='running' || d.finish_status!=null ||
             !['RUNNING','SUCCESS'].includes(first.status)) return null;
  if (image && first.subject_id!==pin.job) return null;
  if (!image) {
    const ids = [...replies.values()].flatMap(text =>
      text.match(/\b[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}\b/gi) ?? []);
    // A reply can contradict a pinned project, never independently prove it.
    if (ids.length>1 || (ids.length===1 && ids[0]!==pin.job)) return null;
  }
  return {goal, status:row.status, [image?'call':'delegate']:first.subject_id};
}"""


def mounted_activity(page, media, trace, text, *, current):
    """The host independently checks the account and conversation on both sides.

    This returns a locator for subsequent detail verification, never a Trace.
    It cannot claim an order, navigate the desktop or select a latest message.
    """
    from muse_composer import Trace
    if (not isinstance(trace, Trace) or not trace.matches(media)
            or not isinstance(text, str) or not text.strip() or not callable(current)):
        return None
    try:
        url = page.url
        if not url.startswith(HOME) or current(trace.thread) is not True or page.url != url:
            return None
        pin = dict(media=media, text=text, message=trace.message, execution=trace.execution)
        pin["job"] = trace.job
        link = page.evaluate(_MOUNTED_ACTIVITY, pin)
        if not link or current(trace.thread) is not True or page.url != url:
            return None
        return link
    except Exception:
        return None
