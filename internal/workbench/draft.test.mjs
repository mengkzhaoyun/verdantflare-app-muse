import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import { createHash, webcrypto } from "node:crypto";

const script = readFileSync(new URL("app.js", import.meta.url), "utf8");
const controls = script.slice(0, script.indexOf("document.addEventListener"));

function setup() {
  const box = { hidden: true, isConnected: true, dataset: {} };
  const buttons = ["time", "ratio", "quality"].map((id) => ({
    id,
    label: {},
    getAttribute: () => id,
    setAttribute() {},
    querySelector() { return this.label; },
  }));
  const context = vm.createContext({
    $: () => box,
    pane: { querySelectorAll: () => buttons },
  });
  vm.runInContext(controls, context);
  const draft = { sample: -1 };
  const measure = context.bindQuick(draft);
  const labels = () => buttons.map((button) => button.label.textContent);
  return { box, draft, measure, labels };
}

test("an archived film matches only its full dimensions and millisecond duration", () => {
  const { measure, labels } = setup();
  measure(720, 960, 10);
  assert.deepEqual(labels(), ["10s", "3:4", "720p"]);
  measure(1280, 720, 5);
  assert.deepEqual(labels(), ["5s", "16:9", "720p"]);
  for (const film of [[720, 960, 5], [1280, 720, 5.001], [640, 360, 5], [1280, 720, NaN]]) {
    measure(...film);
    assert.deepEqual(labels(), ["时长", "比例", "画质"]);
  }
});

test("late metadata cannot replace a manual draft or a detached view", () => {
  const { box, draft, measure, labels } = setup();
  measure(720, 960, 10);
  draft.chosen = true;
  measure(1280, 720, 5);
  assert.equal(draft.sample, 1);
  draft.chosen = false;
  box.isConnected = false;
  measure(1280, 720, 5);
  assert.equal(draft.sample, 1);
  assert.deepEqual(labels(), ["10s", "3:4", "720p"]);
});

test("revoked sources leave only the authorized video draft", () => {
  const image = { id: "photo", slot: 0, media: "image", state: "succeeded" };
  const video = { id: "film", slot: 0, media: "video", state: "succeeded" };
  let redraws = 0, closed = 0, stopped = 0;
  const context = vm.createContext({
    window: {}, rows: [], current: null, enabled: [], mode: 3, drafts: new Map(),
    document: { querySelectorAll: () => [{
      pause() { stopped++; }, removeAttribute() {}, load() {},
    }] },
    $: (id) => ({
      classList: { contains: () => id === "navStudio" },
      close() { closed++; }, replaceChildren() {},
    }),
    draw() { redraws++; },
    page(name) { assert.equal(name, "works"); },
    edit(row) { if (row) assert.equal(row.id, "film"); },
  });
  const part = (start, end) => script.slice(script.indexOf(start), script.indexOf(end));
  vm.runInContext(part("function source(", "function loadMedia(") +
    part("let checking;", "async function refresh(") +
    part("function resolveImage(", "function details("), context);
  const initial = { enabled: ["image", "video"], works: [image, { ...video, source: image }] };
  context.applyCatalog(initial);
  context.current = context.rows[1];
  context.drafts.set("photo", { owner: context.source(image) });
  const draft = { owner: context.source(video), text: "draft", frame: image };
  context.drafts.set("film", draft);
  context.applyCatalog(structuredClone(initial));
  assert.equal(redraws, 1);
  assert.equal(stopped, 0);
  context.applyCatalog({ enabled: ["video"], works: [video] });
  assert.equal(closed, 1);
  assert.equal(stopped, 1);
  assert.equal(context.drafts.size, 1);
  assert.equal(context.current.source, undefined);
  assert.equal(draft.frame, undefined);
  assert.equal(draft.text, "draft");
  context.applyCatalog({ enabled: [], works: [] });
  assert.equal(context.drafts.size, 0);
  assert.ok(!context.current);

  // A failed read is not a revocation. Never replace the chosen slot by the
  // film's original first frame, even if the two belong to the same order.
  const alternate = { ...image, slot: 1, task: "private title" };
  const both = { ...initial, works: [...initial.works, alternate] };
  context.applyCatalog(both);
  context.current = context.rows[1];
  draft.frame = context.rows[2];
  context.drafts.set("film", draft);
  const empty = { enabled: [], works: [] };
  context.applyCatalog(empty, true);
  context.applyCatalog(empty, true);
  assert.equal(draft.frame, undefined);
  assert.deepEqual({ ...draft.pendingFrame }, { id: "photo", slot: 1 });
  context.applyCatalog(both);
  assert.equal(draft.frame, context.rows[2]);
  assert.equal(draft.pendingFrame, undefined);
  context.current = context.rows[1];
  context.applyCatalog(empty, true);
  context.applyCatalog(initial);
  assert.equal(draft.frame, undefined);
  assert.equal(draft.pendingFrame, undefined);
  context.applyCatalog(both);
  assert.equal(draft.frame, undefined);
});

test("Studio reads a verified blob once, drops late replies and refuses corruption", async () => {
  const payload = Buffer.alloc(4500000, 33);
  const hash = createHash("sha256").update(payload).digest("hex");
  let requests = 0, corrupt = false, wait, release;
  const request = async ({method, path, body}) => {
    assert.equal(method, "POST");
    assert.equal(path, "/v1/media");
    requests++;
    const {offset} = body;
    if (wait) await wait;
    return {status: 200, data: {size: payload.length, offset, mime:"video/mp4",
      sha256: corrupt ? "0".repeat(64) : hash,
      data: payload.subarray(offset, offset + 2097152).toString("base64")}};
  };
  const revoked = [];
  const context = vm.createContext({
    window: {$wujie: {props: {appSDK: {app: {request}}}}},
    atob, crypto: webcrypto, Blob, URL: {
      createObjectURL(blob) { assert.equal(blob.size, payload.length); return "blob:ok"; },
      revokeObjectURL(url) { revoked.push(url); },
    },
  });
  vm.runInContext(script.slice(script.indexOf("function source("), script.indexOf("function loadMedia(")), context);
  const r = {id:"film", slot:0, video:true};
  const node = {isConnected:true};
  const pending = () => vm.runInContext("Array.from(mediaEntries.values())[0].pending", context);
  context.attachMedia(node, r, "src");
  context.attachMedia(node, r, "href");
  await pending();
  assert.equal(requests,3);
  assert.equal(node.src,"blob:ok");
  assert.equal(node.href,node.src);
  context.discardMedia();
  assert.deepEqual(revoked,["blob:ok"]);
  corrupt = true;
  context.attachMedia(node,r,"bad");
  await assert.rejects(pending(), /Media unavailable/);
  assert.equal(node.bad,undefined);
  corrupt = false;
  wait = new Promise(resolve => { release = resolve; });
  context.attachMedia(node,r,"late");
  const late = pending();
  context.discardMedia();
  release();
  await assert.rejects(late, /expired/);
  assert.equal(node.late,undefined);
});

function hostedSession() {
  const revoked = [];
  const nodes = {};
  const session = vm.createContext({
    window: {$wujie: {props: {appSDK: {app: {request: req => session.reply(req)}}}}},
    AbortController, setTimeout, clearTimeout, rows: [], current: null, enabled: [],
    mode: 3, drafts: new Map(), search: {value:"private"}, model: {value:"video"},
    document: {querySelectorAll: () => []}, URL: {revokeObjectURL: url => revoked.push(url)},
    $: id => nodes[id] ??= {classList:{contains: () => false}, close(){}, replaceChildren(){}},
    draw(){}, page(name){ session.pageName = name; },
  });
  const part = (start, end) => script.slice(script.indexOf(start), script.indexOf(end));
  vm.runInContext(part("function source(", "function loadMedia(") +
    part("let checking;", "function details(") + "this.entries = mediaEntries;", session);
  const frame = {id:"photo", slot:0, media:"image"};
  const data = {enabled:["image","video"], works:[frame,{id:"movie",slot:0,media:"video"}]};
  session.applyCatalog(data);
  session.current = session.rows[1];
  session.drafts.set("custom", {owner:null, text:"private", frame});
  session.entries.set(session.source(frame), {url:"blob:photo"});
  return {session, data, revoked, nodes};
}

test("Studio catalog denial drops drafts even after a transient outage", async () => {
  for (const failure of [{status:403}, {status:401}, {status:410,data:{code:"DASHBOARD_SESSION_EXPIRED"}},
    new Error("SESSION_EXPIRED"), new Error("DASHBOARD_DENIED"), {code:"UNAUTHENTICATED"}]) {
    const {session, data, revoked} = hostedSession();
    session.reply = () => ({status:503});
    await session.refresh();
    assert.equal(session.drafts.get("custom").pendingFrame.id, "photo");
    assert.deepEqual(revoked, ["blob:photo"]);
    session.reply = () => { if (failure.status) return failure; throw failure; };
    await session.refresh();
    assert.equal(session.drafts.size, 0);
    assert.equal(session.pageName, "works");
    assert.equal(session.search.value, "");
    session.reply = () => ({status:200, data});
    await session.refresh();
    assert.equal(session.rows.length, 2);
    assert.equal(session.drafts.size, 0);
  }
});

test("Studio media denial invalidates an in-flight catalog but a missing original does not", async () => {
  const {session, data, revoked, nodes} = hostedSession();
  const movie = session.current;
  const read = () => {
    session.attachMedia({isConnected:true}, movie, "src");
    return session.entries.get(session.source(movie)).pending;
  };
  session.reply = () => ({status:404});
  await assert.rejects(read());
  await Promise.resolve();
  assert.equal(session.rows.length, 2);
  let finish;
  session.reply = req => req.method === "GET" ? new Promise(resolve => { finish = resolve; }) : {status:403};
  const refresh = session.refresh();
  await assert.rejects(read());
  finish({status:200, data});
  await refresh;
  assert.deepEqual(revoked, ["blob:photo"]);
  assert.equal(session.rows.length, 0);
  assert.equal(session.drafts.size, 0);
  assert.equal(nodes.worksRefreshBtn.disabled, false);
});

test("a delayed media rejection cannot clear a replacement session", async () => {
  const {session, data} = hostedSession();
  let finish;
  session.reply = () => new Promise(resolve => { finish = resolve; });
  session.attachMedia({isConnected:true}, session.current, "src");
  const pending = session.entries.get(session.source(session.current)).pending;
  session.applyCatalog({works:[], enabled:[]});
  session.applyCatalog(data);
  finish({status:403});
  await assert.rejects(pending);
  assert.equal(session.rows.length, 2);
});
