"""Correlate an in-flight form request, never an activity-history response."""
from contextlib import contextmanager
from dataclasses import dataclass

from muse_composer import AcceptanceUnknown
from muse_desktop import HOME


@dataclass(frozen=True)
class MessageReceipt:
    """Only a correlated response can supply this intermediate identifier."""
    message: str


@contextmanager
def observe_submission(page, matches_input, decode, timeout=10000):
    """The private adapter must verify the operation and exact normalized inputs.

    decode extracts a Trace or MessageReceipt from the correlated response. No fallback to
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
        if isinstance(evidence, MessageReceipt):
            if callable(getattr(result, "on_message", None)):
                result.on_message(evidence)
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
        # The web client can open multiple connections to this exact origin.
        # A URL is only a filter, never a request ID. Do not forward its query.
        raw = socket.url
        endpoint = raw.partition("?")[0]
        if ("#" in raw or not (endpoint.startswith("wss://muse.ai/")
                              or endpoint == "wss://hatch.metaaivm.com/v1/noise")):
            return
        if self.accepts_url(endpoint) is not True:
            return

        def relay(direction, frame):
            if self.active is not None and self.page.url.startswith(HOME):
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
                    if isinstance(item, MessageReceipt):
                        result.on_message(item)
                    elif item is not None:
                        if evidence is not None and item != evidence:
                            invalid = True
                        evidence = item
            except Exception:
                invalid = True

        def arm():
            nonlocal armed
            if armed or invalid or not self.page.url.startswith(HOME):
                return False
            armed = True
            return True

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
    if ((pin.requireReply && ids.length!==1) || ids.length>1 || (ids.length===1 && ids[0]!==pin.job)) return null;
  }
  return {goal, status:row.status, [image?'call':'delegate']:first.subject_id};
}"""


def mounted_activity(page, media, trace, text, *, current, require_reply=False):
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
        pin.update(job=trace.job, requireReply=require_reply)
        link = page.evaluate(_MOUNTED_ACTIVITY, pin)
        if trace.delegate is not None and (not link or link.get("delegate") != trace.delegate):
            return None
        if not link or current(trace.thread) is not True or page.url != url:
            return None
        return link
    except Exception:
        return None


_TOOL_DETAIL = r"""pin => {
  const image = pin.media==='image';
  const call = image ? pin.job : pin.delegate;
  if (location.origin!=='https://muse.ai' ||
      (!image && !/^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(pin.job)) ||
      !/^call_[a-f0-9]{32}$/.test(call)) return null;
  const dialogs = document.querySelectorAll('[role=dialog]');
  if (dialogs.length!==1) return null;
  const rows = new Set(), groups = new Set();
  for (const el of document.querySelectorAll('button,[role=button]')) {
    const keys = Object.keys(el).filter(k=>k.startsWith('__reactFiber'));
    if (keys.length!==1) continue;
    for (let n=el[keys[0]],i=0;n&&i<48;n=n.return,i++) {
      const props = n.memoizedProps;
      if (props?.action?.message_id===pin.goal) rows.add(props.action);
      if (dialogs[0].contains(el) && Array.isArray(props?.goalActions)) groups.add(props.goalActions);
    }
  }
  if (rows.size!==1 || !groups.size) return null;
  const row = [...rows][0], d = row.details, steps = d?.goal_actions;
  if (row.type!=='goal' || row.status!=='success' || d?.goal?.id!==pin.goal ||
      d.finish_status?.status!=='success' || d.goal_actions_has_more!==false ||
      d.goal_actions_refresh_required || d.goal_actions_removed?.length ||
      !Array.isArray(steps) || steps.length<(image?1:4) || steps.length!==d.goal_action_count ||
      new Set(steps.map(s=>s.id)).size!==steps.length ||
      steps[0].id!==(image?'ga-root-tool-':'ga-root-subagent-dispatch-')+pin.execution+'-'+call ||
      steps[0].agent_id!==d.activity_thread_agent_id) return null;
  const one = list => list.length===1 ? list[0] : null;
  let result = null;
  for (const reports of groups) {
    if (reports.length!==steps.length) return null;
    for (const [i,s] of steps.entries()) {
      const r = one(reports.filter(r=>r.id===s.id));
      if (!r || !s.id || !s.subject_id || !s.agent_id || s.action_index!==i+1 ||
          r.actionIndex!==s.action_index || r.agentId!==s.agent_id || r.kind!==s.kind ||
          r.subjectId!==s.subject_id || r.status!==s.status) return null;
    }
    const root = one(reports.filter(r=>r.subjectId===call));
    if (image) {
      if (!root || root.kind!=='tool_call' || root.actionIndex!==1 || root.status!=='SUCCESS' ||
          typeof root.report!=='string') return null;
      const paths = root.report.match(/(?<![\w./-])workspace\/imagine_media\/[A-Za-z0-9_-]+\.webp(?![\w./?#%-])/g);
      if (paths?.length!==1 || paths[0]!==pin.path ||
          root.report.match(/\.webp/gi)?.length!==1) return null;
      result = true;
      continue;
    }
    if (!root || root.kind!=='tool_call' || root.actionIndex!==1 || root.status!=='SUCCESS' ||
        typeof root.report!=='string' || (root.report.match(/\bvideo_id\b/g)||[]).length!==1 ||
        root.report.match(/\bvideo_id\s+([a-f0-9-]+)\b/)?.[1]!==pin.job) return null;
    const candidates = [];
    for (const r of reports) {
      if (r.kind!=='tool_call' || r.status!=='SUCCESS' || r.agentId===root.agentId ||
          typeof r.report!=='string' || !/^call_[a-f0-9]{32}$/.test(r.subjectId)) continue;
      const paths = r.report.match(/(?<![\w./-])workspace\/video-projects\/[0-9a-f-]+\/[A-Za-z0-9][A-Za-z0-9_-]{0,240}\.mp4(?![\w./?#%-])/g);
      if (!paths) continue;
      if (paths.length!==1 || (r.report.match(/\.mp4/gi)||[]).length!==1 ||
          !paths[0].startsWith('workspace/video-projects/'+pin.job+'/') ||
          reports.filter(a=>a.subjectId===r.subjectId).length!==1) return null;
      const child = kind => one(reports.filter(a=>a.kind===kind && a.subjectId===r.agentId));
      const start = child('subagent_started'), end = child('subagent_finished');
      if (start?.status!=='SUCCESS' || end?.status!=='SUCCESS' ||
          !(1<start.actionIndex && start.actionIndex<r.actionIndex && r.actionIndex<end.actionIndex))
        return null;
      candidates.push({call:r.subjectId,path:paths[0]});
    }
    const found = one(candidates);
    if (!found || (result && (result.call!==found.call || result.path!==found.path))) return null;
    result = found;
  }
  return result;
}"""


def video_detail(page, trace, text, *, current):
    """Locate the accepted project's original in an already-open activity.

    A candidate from chat text cannot replace the host's pinned project.
    Revalidate the message after inspection in case the dialog changed.
    """
    try:
        url = page.url
        link = mounted_activity(page, "video", trace, text, current=current)
        if not link or link["status"] != "success" or page.url != url:
            return None
        pin = dict(goal=link["goal"], delegate=link["delegate"],
                   execution=trace.execution, job=trace.job)
        found = page.evaluate(_TOOL_DETAIL, pin)
        if (not found or page.url != url
                or mounted_activity(page, "video", trace, text, current=current) != link
                or page.evaluate(_TOOL_DETAIL, pin) != found
                or current(trace.thread) is not True or page.url != url):
            return None
        return found
    except Exception:
        return None


_IMAGE_PUBLICATION = r"""pin => {
  if (location.origin!=='https://muse.ai') return null;
  // One mounted message can have multiple render snapshots. Only the
  // top-level refresh timestamp may differ, never nested file metadata.
  const stable = ({updatedAt, ...record}) => JSON.stringify(record);
  const mounted = new Map();
  const elements = document.querySelectorAll('[data-message-id]');
  for (const row of elements) {
    const id = row.dataset.messageId;
    if (!id || mounted.has(id)) return null;
    let value;
    for (const el of row.querySelectorAll('*')) {
      const keys = Object.keys(el).filter(k=>k.startsWith('__reactFiber'));
      if (keys.length!==1) continue;
      for (let n=el[keys[0]],i=0;n && n.stateNode!==row && i<48;n=n.return,i++) {
        const msg = n.memoizedProps?.msg;
        if (!msg) continue;
        if (msg.id!==id || msg.messageId!==id) return null;
        if (value && value!==msg && stable(msg)!==stable(value)) return null;
        value=msg;
      }
    }
    if (!value) return null;
    mounted.set(id,value);
  }
  const messages = [...mounted.values()];
  const outputs = messages.filter(m=>m.role==='assistant' &&
    m.rootMessageExecutionId===pin.execution && m.images?.length);
  if (outputs.length!==1 || outputs[0].images.length!==1) return null;
  const image = outputs[0].images[0], path = image.path;
  if (image.mimeType!=='image/webp' || typeof path!=='string' ||
      !/^workspace\/imagine_media\/[A-Za-z0-9_-]+\.webp$/.test(path) ||
      image.filename!==path.split('/').pop()) return null;
  if (messages.some(m=>m!==outputs[0] && m.role==='assistant' &&
      m.images?.some(i=>i.path===path))) return null;
  const matches = [];
  for (const m of messages) for (const p of m.presentations ?? []) {
    for (const file of p.data?.images ?? []) {
      if (typeof file.path!=='string' || !file.path.endsWith('/'+path.slice('workspace/'.length))) continue;
      if (m.role!=='assistant' || m.presentations.length!==1 || p.kind!=='image' ||
          p.data.images.length!==1 || p.presentationMessageId!==m.id || p.hostMessageId!==m.id ||
          m.files?.length || m.images?.length || file.missing!==false || file.mime!=='image/webp' ||
          ![file.width,file.height,file.byteLen].every(n=>Number.isSafeInteger(n)&&n>0) ||
          ![p.presentationId,file.publicationId].every(s=>typeof s==='string' && s.trim())) return null;
      matches.push({message:m.id,presentation:p.presentationId,publication:file.publicationId,
                    path,width:file.width,height:file.height,size:file.byteLen});
    }
  }
  if (matches.length!==1) return null;
  const result = matches[0];
  if (pin.video) {
    const m = mounted.get(pin.video.message), target = m?.replyToTarget;
    if (m?.role!=='user' || m.rootMessageExecutionId!==pin.video.execution ||
        m.replyToMessageId!=null || m.images?.length || m.files?.length ||
        target?.type!=='presentation' || target.presentationEventId!==result.message ||
        target.path!=null) return null;
  }
  return result;
}"""


def image_publication(page, trace, text, *, current, video=None):
    """Cross-check an accepted single image and optional existing presentation reply.

    video is an independently pinned (trace, rendered message) pair.
    This is not an acceptance or a fallback for uploaded video attachments.
    """
    try:
        url = page.url
        def links():
            image = mounted_activity(page, "image", trace, text, current=current)
            if not image or image["status"] != "success":
                return None
            if video is None:
                return image
            other, prompt = video
            if other.thread != trace.thread or other.execution == trace.execution:
                return None
            reply = mounted_activity(page, "video", other, prompt, current=current)
            return (image, reply) if reply else None

        before = links()
        if not before or page.url != url:
            return None
        pin = {"execution": trace.execution}
        if video is not None:
            pin["video"] = dict(message=video[0].message, execution=video[0].execution)
        result = page.evaluate(_IMAGE_PUBLICATION, pin)
        if (not result or links() != before or page.url != url
                or page.evaluate(_IMAGE_PUBLICATION, pin) != result
                or current(trace.thread) is not True or page.url != url):
            return None
        return result
    except Exception:
        return None


# Only identifiers, held in memory for the duration of this one click.
_BEFORE_SEND = r"""() => {
  if (location.origin !== 'https://muse.ai') return null;
  const ids = new Set(), seen = new Set();
  const add = id => { if (typeof id==='string' && id) ids.add(id); };
  for (const row of document.querySelectorAll('[data-message-id]')) add(row.dataset.messageId);
  for (const el of document.querySelectorAll('[data-message-id] *,button,[role=button]')) {
    const keys = Object.keys(el).filter(k => k.startsWith('__reactFiber'));
    if (keys.length !== 1) continue;
    for (let n=el[keys[0]],i=0;n && i<48;n=n.return,i++) {
      const {msg,action} = n.memoizedProps || {};
      if (msg && !seen.has(msg)) {
        seen.add(msg);
        add(msg.id);
        add(msg.rootMessageExecutionId);
        if (msg.role==='assistant' && typeof msg.content==='string') {
          for (const id of msg.content.match(/\b[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}\b/gi) || [])
            add(id.toLowerCase());
        }
      }
      if (action?.type !== 'goal') continue;
      add(action.message_id);
      for (const step of action.details?.goal_actions || []) add(step.subject_id);
    }
    if (ids.size>4096) return null;
  }
  return [...ids];
}"""


class SubmissionReview:
    """Corroborate an independent send response, never discover a job from history."""
    def __init__(self, observe):
        self.observe = observe
        self.before = None
        self.intermediate = None
        self.remember = None

    def record_message(self, item):
        from muse_composer import _UUID
        if (self.before is None or not isinstance(item, MessageReceipt)
                or not isinstance(item.message, str) or not _UUID.fullmatch(item.message)
                or item.message in self.before or not callable(self.remember)
                or (self.intermediate is not None and self.intermediate != item)):
            raise AcceptanceUnknown("submission_unknown")
        if self.intermediate is None:
            self.remember(item.message)
            self.intermediate = item

    def subscribe(self, page):
        subscribe = self.observe(page)

        @contextmanager
        def watch():
            with subscribe() as result:
                def read():
                    trace = result()
                    if not self.fresh(trace):
                        raise AcceptanceUnknown("submission_unknown")
                    return trace

                def snapshot():
                    if self.before is not None or page.url != HOME:
                        return False
                    ids = page.evaluate(_BEFORE_SEND)
                    if not isinstance(ids, list) or page.url != HOME:
                        return False
                    self.before = frozenset(ids)
                    return True

                def arm():
                    return self.before is not None and page.url == HOME and result.arm() is True

                result.on_message = self.record_message
                read.snapshot = snapshot
                read.arm = arm
                yield read

        return watch

    def fresh(self, trace):
        from muse_composer import Trace
        return (self.before is not None and isinstance(trace, Trace)
                and (self.intermediate is None or self.intermediate.message == trace.message)
                and (trace.matches("image") or trace.matches("video"))
                and len({trace.message, trace.execution, trace.job}) == 3
                and self.before.isdisjoint((trace.message, trace.execution, trace.job, trace.delegate)))

    def confirm(self, page, media, trace, text, active, *, timeout=90):
        from time import monotonic
        from muse_worker import _OPEN_ORIGINAL

        if not self.fresh(trace) or not trace.matches(media):
            self.before = None
            return False
        before, self.before = self.before, None
        deadline = monotonic() + timeout
        url = page.url

        def current(thread):
            return (thread == trace.thread and monotonic() < deadline and page.url == url
                    and not page.is_closed() and url.startswith(HOME))

        def read(*, require_reply=True):
            return mounted_activity(page, media, trace, text, current=current, require_reply=require_reply)

        first = None
        opened = False
        while current(trace.thread) and active() is True:
            if not opened and page.locator('[role=dialog],dialog[open],[role=alertdialog]').count():
                return False
            link = read(require_reply=False)
            if link:
                identity = (link["goal"], link["call" if media == "image" else "delegate"])
                if before.intersection(identity) or (first is not None and first != identity):
                    return False
                first = identity
                if media == "image":
                    return active() is True and read() == link
                if link["status"] == "success" and read() == link and active() is True:
                    if not opened:
                        if page.evaluate(_OPEN_ORIGINAL, ["detail", link]) is not True:
                            return False
                        opened = True
                    detail = video_detail(page, trace, text, current=current)
                    if detail:
                        return (active() is True and read() == link
                                and video_detail(page, trace, text, current=current) == detail)
            elif first is not None:
                return False
            page.wait_for_timeout(500)
        return False
