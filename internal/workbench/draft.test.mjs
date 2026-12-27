import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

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
    rows: [], current: null, enabled: [], mode: 3, drafts: new Map(),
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
