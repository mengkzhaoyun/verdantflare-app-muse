const samples = [
  { seconds: 5, ratio: "16:9", width: 1280, height: 720, source: "文生 · 首帧" },
  { seconds: 10, ratio: "3:4", width: 720, height: 960, source: "参考图" },
].map((s) => ({ ...s, pixels: s.width + " × " + s.height }));

function matchSample(width, height, seconds) {
  return samples.findIndex(
    (s) =>
      s.width === width &&
      s.height === height &&
      s.seconds * 1000 === Math.round(seconds * 1000),
  );
}

function bindQuick(draft) {
  const box = $("choices"),
    buttons = [...pane.querySelectorAll(".quick button")];
  function sync() {
    const s = samples[draft.sample];
    buttons.forEach((b, i) => {
      const label = s
        ? [s.seconds + "s", s.ratio, "720p"][i]
        : ["时长", "比例", "画质"][i];
      b.querySelector("span").textContent = label;
      b.title = s
        ? b.getAttribute("aria-label") + " · " + label + " · " + s.pixels
        : "尚未选择草稿样本";
      b.setAttribute(
        "aria-expanded",
        String(!box.hidden && box.dataset.owner === b.id),
      );
    });
  }
  function node(tag, parent, text = "") {
    const el = document.createElement(tag);
    el.textContent = text;
    parent.append(el);
    return el;
  }
  function open(button, index) {
    if (!box.hidden && box.dataset.owner === button.id) {
      box.hidden = true;
      sync();
      return;
    }
    box.dataset.owner = button.id;
    box.hidden = false;
    box.replaceChildren();
    const row = node("div", box);
    row.className = "vrow";
    node("b", row, ["时长", "画面比例", "分辨率"][index] + " · 官网实测");
    const value = node("small", row);
    function change(i) {
      draft.sample = i;
      draft.chosen = true;
      const s = samples[i];
      value.textContent = s.seconds + "s · " + s.ratio + " · " + s.pixels;
      sync();
    }
    if (index === 0) {
      const slider = node("input", box);
      Object.assign(slider, {
        type: "range",
        min: 0,
        max: 1,
        step: 1,
        value: Math.max(0, draft.sample),
      });
      slider.setAttribute("aria-label", "目标时长");
      const ticks = node("div", box);
      ticks.className = "vrow ticks";
      function highlight() {
        slider.setAttribute(
          "aria-valuetext",
          draft.sample < 0 ? "未选择" : samples[draft.sample].seconds + " 秒",
        );
        [...ticks.children].forEach((b, i) =>
          b.setAttribute("aria-pressed", i === draft.sample),
        );
      }
      slider.oninput = () => {
        change(slider.valueAsNumber);
        highlight();
      };
      samples.forEach(
        (s, i) =>
          (node("button", ticks, s.seconds + "s").onclick = () => {
            slider.value = i;
            slider.oninput();
          }),
      );
      highlight();
    } else if (index === 1) {
      samples.forEach((s, i) => {
        const option = node("button", box, s.ratio + "　" + s.pixels);
        const shape = document.createElement("i");
        if (i) shape.className = "portrait";
        option.prepend(shape);
        if (i === draft.sample) option.className = "chosen";
        option.onclick = () => {
          box.hidden = true;
          change(i);
        };
      });
    }
    const selected = samples[draft.sample];
    value.textContent = selected
      ? selected.seconds + "s · " + selected.ratio + " · " + selected.pixels
      : "请选择草稿样本";
    sync();
    const note = node("p", box);
    note.className = "muted-caption";
    note.classList.add("lines");
    note.textContent =
      index === 2
        ? samples.map((s) => s.source + "　" + s.pixels).join("\n") +
          "\n原片短边均为 720 像素。未确认可手动调画质。"
        : "按原片联动时长、比例与尺寸，仅作草稿参考。";
  }
  buttons.forEach((b, i) => {
    b.setAttribute("aria-controls", "choices");
    b.onclick = () => open(b, i);
  });
  sync();
  return (w, h, seconds) => {
    if (!box.isConnected || draft.chosen) return;
    draft.sample = matchSample(w, h, seconds);
    if (box.hidden) return sync();
    const index = buttons.findIndex((b) => b.id === box.dataset.owner);
    box.hidden = true;
    open(buttons[index], index);
  };
}

document.addEventListener("pointerdown", (e) => {
  const box = $("choices");
  if (box && !box.hidden && !e.target.closest("#spec"))
    $(box.dataset.owner).click();
});
document.addEventListener("keydown", (e) => {
  const box = $("choices");
  if (e.key === "Escape" && box && !box.hidden) {
    const owner = $(box.dataset.owner);
    owner.click();
    owner.focus();
  }
});

const $ = (id) => document.getElementById(id);
const pane = $("pane"),
  model = $("worksModelFilter"),
  search = $("worksSearch");
const states = [
  "全部",
  "已出图",
  "已出片",
  "进行中",
  "待核对",
  "失败",
  "已取消",
];
const drafts = new Map();
let rows = [],
  enabled = [],
  statusIndex = 0,
  clean = false,
  current = null,
  mode = 0,
  timer;
const dark = matchMedia("(prefers-color-scheme:dark)");
function theme() {
  document.documentElement.dataset.theme = dark.matches ? "dark" : "light";
}
dark.onchange = theme;
theme();
function el(parent, tag, cls = "", text = "") {
  const n = document.createElement(tag);
  n.className = cls;
  n.textContent = text;
  parent.append(n);
  return n;
}
function button(parent, label, fn, cls = "btn") {
  const b = el(parent, "button", cls, label);
  b.onclick = fn;
  return b;
}
function toast(text) {
  clearTimeout(timer);
  $("toast").hidden = false;
  $("toast").textContent = text;
  timer = setTimeout(() => ($("toast").hidden = true), 2000);
}
function source(r) {
  return "/original/" + encodeURIComponent(r.id) + "/" + r.slot;
}
const hosted = Boolean(window.$wujie);
const mediaEntries = new Map();

async function studioRequest(method, path, body) {
  const app = window.$wujie?.props?.appSDK?.app;
  if (!app?.request) throw Error("Studio unavailable");
  const reply = await app.request({method, path, ...(body ? {body} : {})});
  if (reply?.status !== 200) {
    throw Object.assign(Error("Studio request failed"), {
      status: reply?.status, code: reply?.data?.code,
    });
  }
  return reply.data;
}

function lostAccess(error) {
  const fatal = ["DASHBOARD_DENIED", "DASHBOARD_SESSION_EXPIRED", "SESSION_EXPIRED",
    "UNAUTHENTICATED", "APP_STOPPED", "INVALID_DASHBOARD_BINDING", "DASHBOARD_UNSUPPORTED"];
  return [401, 403].includes(error?.status) ||
    fatal.includes(error?.code) || fatal.includes(error?.message);
}

function discardMedia(visible) {
  for (const [key, entry] of mediaEntries) {
    if (!visible?.has(key)) {
      mediaEntries.delete(key);
      if (entry.url) URL.revokeObjectURL(entry.url);
    }
  }
}

async function fetchParts(r, key, entry) {
  const active = () => mediaEntries.get(key) === entry;
  const chunks = [];
  let offset = 0, first;
  do {
    const part = await studioRequest("POST", "/v1/media", {
      id: r.id, slot: r.slot, offset,
    });
    if (!active()) throw Error("Media expired");
    first ??= part;
    if (!Number.isSafeInteger(part.size) || part.size <= offset ||
        part.offset !== offset || part.size !== first.size ||
        part.sha256 !== first.sha256 || part.mime !== first.mime ||
        !(r.video ? part.mime === "video/mp4" :
          ["image/webp", "image/jpeg", "image/png"].includes(part.mime))) {
      throw Error("Media mismatch");
    }
    const bytes = Uint8Array.from(atob(part.data), c => c.charCodeAt(0));
    if (bytes.length !== Math.min(2 * 1024 * 1024, part.size - offset))
      throw Error("Invalid part size");
    chunks.push(bytes);
    offset += bytes.length;
  } while (offset < first.size);
  const blob = new Blob(chunks, {type: first.mime});
  const digest = await crypto.subtle.digest("SHA-256", await blob.arrayBuffer());
  const hex = Array.from(new Uint8Array(digest), n => n.toString(16).padStart(2, "0")).join("");
  if (hex !== first.sha256 || !active()) throw Error("Media unavailable");
  entry.url = URL.createObjectURL(blob);
  return entry.url;
}

function attachMedia(node, r, attribute, suffix = "") {
  const key = source(r);
  if (!hosted) {
    node[attribute] = key + suffix;
    return;
  }
  let entry = mediaEntries.get(key);
  if (!entry) {
    entry = {};
    mediaEntries.set(key, entry);
    entry.pending = fetchParts(r, key, entry).catch(error => {
      if (mediaEntries.get(key) === entry && lostAccess(error)) clearSession();
      throw error;
    });
  }
  entry.pending.then(url => {
    if (node.isConnected && mediaEntries.get(key) === entry)
      node[attribute] = url + suffix;
  }).catch(() => {
    if (mediaEntries.get(key) === entry) mediaEntries.delete(key);
    if (node.isConnected) node.onerror?.();
  });
}

function loadMedia(parent, r, full = false, meta = null, onVideo = null) {
  const n = el(parent, r.video ? "video" : "img");
  if (r.video) {
    n.muted = true;
    n.playsInline = true;
    n.controls = full;
    n.preload = full || parent.closest(".recentVideo") ? "auto" : "metadata";
  } else n.alt = r.task;
  n.onerror = () => {
    n.replaceWith(
      Object.assign(document.createElement("span"), {
        className: "blank",
        textContent: "原件不可用，请刷新并核对权限",
      }),
    );
  };
  const dimensions = () => {
    if (!meta || !n.isConnected) return;
    const w = n.videoWidth || n.naturalWidth,
      h = n.videoHeight || n.naturalHeight;
    if (!w || !h) return;
    const gcd = (a, b) => (b ? gcd(b, a % b) : a),
      d = gcd(w, h);
    meta.textContent =
      w / d +
      ":" +
      h / d +
      (full ? " · " + w + " × " + h : "") +
      (r.video && Number.isFinite(n.duration)
        ? " · " + Number(n.duration.toFixed(3)) + " 秒"
        : "");
    if (r.video) onVideo?.(w, h, n.duration);
  };
  n.onload = n.onloadedmetadata = dimensions;
  attachMedia(n, r, "src", r.video && !full ? "#t=0.1" : "");
}
function page(name) {
  document
    .querySelectorAll("[data-page]")
    .forEach((n) => n.classList.toggle("active", n.dataset.page === name));
  $("pageWorks").hidden = name !== "works";
  pane.hidden = name === "works";
  pane.className = name === "studio" ? "studio-workbench" : "works-page";
  pane.replaceChildren();
  window.scrollTo(0, 0);
}
function works() {
  page("works");
  draw();
}
function draw() {
  const grid = $("worksGrid"),
    bar = $("statusChipBar");
  grid.replaceChildren();
  bar.replaceChildren();
  const filtered = rows.filter(
    (r) =>
      (!model.value || model.value === r.media) &&
      (!clean || r.st !== 5) &&
      (r.id + " " + r.task)
        .toLowerCase()
        .includes(search.value.trim().toLowerCase()),
  );
  $("worksCountBadge").textContent = rows.filter((r) => r.available).length;
  $("worksCleanBtn").disabled = !rows.some((r) => r.st === 5);
  $("worksCleanBtn").textContent = clean ? "恢复失败记录" : "清理";
  states.forEach((s, i) =>
    button(
      bar,
      s + " " + filtered.filter((r) => !i || r.st === i).length,
      () => {
        statusIndex = i;
        draw();
      },
      "status-chip" + (statusIndex === i ? " active" : ""),
    ),
  );
  for (const r of filtered.filter(
    (r) => !statusIndex || r.st === statusIndex,
  )) {
    const card = button(
      grid,
      "",
      () => (r.available ? edit(r) : details(r)),
      "gallery-card",
    );
    const thumb = el(card, "div", "card-thumb");
    if (r.available) {
      loadMedia(
        thumb,
        r,
        false,
        el(thumb, "span", "pill-overlay pill-model num"),
      );
      if (r.video) el(thumb, "span", "play", "▶");
    } else el(thumb, "span", "blank", states[r.st]);
    el(
      thumb,
      "span",
      "pill-overlay pill-status " +
        (r.st === 5 ? "err" : r.st > 2 ? "warn" : "ok"),
      states[r.st],
    );
    el(
      thumb,
      "span",
      "pill-overlay pill-acct",
      "Muse " + (r.video ? "Video" : "Image"),
    );
    el(thumb, "span", "card-hover-edit", r.available ? "查看作品" : "任务详情");
    const body = el(card, "div", "card-body");
    el(body, "div", "card-prompt", r.task);
    el(
      body,
      "div",
      "card-foot",
      r.id + (r.available ? " · #" + (r.slot + 1) : ""),
    );
  }
  if (!grid.children.length)
    el(
      grid,
      "div",
      "works-empty",
      rows.length ? "没有匹配的记录" : "当前项目暂无可见作品",
    );
}
let checking;
let lastCatalog;

function clearSession() {
  // A media request may lose access while an older catalog is still in flight.
  checking?.abort();
  checking = null;
  $("worksRefreshBtn").disabled = false;
  discardMedia();
  drafts.clear();
  search.value = "";
  mode = 0;
  page("works");
  applyCatalog({works: [], enabled: []});
  $("summary").textContent = "访问已失效，请核对权限后刷新";
}

function applyCatalog(data, failed = false) {
  const snapshot = JSON.stringify(data);
  if (snapshot === lastCatalog) return;
  const next = data.works.map((r) => ({
    ...r,
    available: r.slot !== null,
    video: r.media === "video",
    st:
      {
        failed: 5,
        cancelled: 6,
        acceptance_unknown: 4,
        collection_failed: 4,
        succeeded: r.media === "video" ? 2 : 1,
      }[r.state] || 3,
  }));
  const visible = new Map(next.map((r) => [source(r), r]));
  if (hosted) discardMedia(visible);
  const removed = rows.some((r) => !visible.has(source(r)));
  const previous = current;
  const studio = $("navStudio").classList.contains("active");
  const management = $("navManage").classList.contains("active");
  enabled = data.enabled;
  rows = next;
  current = previous ? visible.get(source(previous)) : null;
  for (const [key, draft] of drafts) {
    if (!failed && draft.owner && !visible.has(draft.owner)) drafts.delete(key);
    else if (failed) {
      // Keep only the selection key while access cannot be verified.
      if (draft.frame) {
        draft.pendingFrame = { id: draft.frame.id, slot: draft.frame.slot };
        draft.frame = undefined;
      }
    } else {
      draft.frame = resolveImage(draft.frame ?? draft.pendingFrame);
      delete draft.pendingFrame;
    }
  }
  if (removed) {
    const dialog = $("videoInfo");
    dialog.close();
    dialog.replaceChildren();
    for (const video of document.querySelectorAll("video")) {
      video.onerror = null;
      video.pause();
      video.removeAttribute("src");
      video.load();
    }
  }
  if (studio && (removed || (!previous && !failed && lastCatalog === null))) {
    if (previous && !current) {
      mode = 0;
      page("works");
    } else edit(current, mode);
  } else if (management) manage();
  draw();
  lastCatalog = failed ? null : snapshot;
}

async function refresh() {
  checking?.abort();
  const request = new AbortController();
  checking = request;
  const timeout = setTimeout(() => request.abort(), 4000);
  $("worksRefreshBtn").disabled = true;
  try {
    let data;
    if (hosted) {
      data = await Promise.race([
        studioRequest("GET", "/v1/works"),
        new Promise((_, reject) =>
          request.signal.addEventListener("abort", () => reject(Error("Aborted")), {once: true})),
      ]);
    } else {
      const response = await fetch("/works", {
        cache: "no-store",
        signal: request.signal,
      });
      if (!response.ok) throw Object.assign(Error(), {status: response.status});
      data = await response.json();
    }
    if (checking !== request) return;
    applyCatalog(data);
    $("summary").textContent = "当前项目 · 只读";
  } catch (error) {
    if (checking !== request) return;
    if (lostAccess(error)) return clearSession();
    applyCatalog({ works: [], enabled: [] }, true);
    $("summary").textContent = "读取失败，请核对本地访问权限后刷新";
  } finally {
    clearTimeout(timeout);
    if (checking === request) {
      checking = null;
      $("worksRefreshBtn").disabled = false;
    }
  }
}
function resolveImage(ref) {
  return (
    ref &&
    rows.find(
      (x) => !x.video && x.available && x.id === ref.id && x.slot === ref.slot,
    )
  );
}
function details(r) {
  const dialog = $("videoInfo");
  dialog.replaceChildren();
  const row = el(dialog, "div", "vrow");
  el(row, "h3", "", "任务详情");
  button(row, "关闭", () => dialog.close(), "textAct");
  const dl = el(dialog, "dl");
  for (const [k, v] of [
    ["任务", r.task],
    ["调用编号", r.id],
    ["媒体", r.video ? "视频" : "图片"],
    ...(resolveImage(r.source)
      ? [
          [
            r.video ? "原始首帧" : "编辑底图",
            resolveImage(r.source).task + " · #" + (r.source.slot + 1),
          ],
        ]
      : []),
    ["状态", states[r.st]],
    ["原件", r.available ? "第 " + (r.slot + 1) + " 份" : "暂不可用"],
  ]) {
    el(dl, "dt", "", k);
    el(dl, "dd", "", v);
  }
  if (r.available)
    button(
      dialog,
      "编辑草稿",
      () => {
        dialog.close();
        edit(r);
      },
      "btn primary",
    );
  dialog.showModal();
}
function edit(
  r = null,
  m = r?.video ? (resolveImage(r.source) ? 3 : 2) : r ? 1 : 0,
  frame = null,
) {
  current = r;
  mode = m;
  page("studio");
  const video = m >= 2,
    needsImage = m === 1 || m === 3;
  pane.classList.toggle("videoDesk", video);
  const key = [r?.id, r?.slot, m].join("/");
  const d = drafts.get(key) || {
    owner: r ? source(r) : null,
    text: "",
    frame: resolveImage(r?.source) || (m === 1 ? r : null),
    sample: video && r ? -1 : 0,
  };
  drafts.set(key, d);
  if (frame) d.frame = frame;
  const rail = el(pane, "aside", "create-rail");
  function tabs(parent, labels, index, fn) {
    const group = el(parent, "div", "rail-mode-tabs");
    labels.forEach((label, i) =>
      button(
        group,
        label,
        () => fn(i),
        "rail-mode-tab" + (index === i ? " active" : ""),
      ),
    );
  }
  tabs(el(rail, "div", "rail-top"), ["图片", "视频"], +video, (i) => {
    if (i !== +video) edit(null, i ? 2 : 0);
  });
  const form = el(rail, "div", "rail-scroll");
  el(form, "strong", "", video ? "Muse Video" : "Muse Image");
  tabs(
    form,
    video ? ["文生视频", "首帧生视频"] : ["文生图", "编辑图片"],
    m % 2,
    (i) => edit(r, (video ? 2 : 0) + i),
  );
  if (needsImage) {
    const panel = el(form, "div", "frame"),
      label = el(panel, "b", "", video ? "首帧" : "编辑底图"),
      images = el(panel, "div", "sources");
    for (const img of rows.filter((x) => !x.video && x.available)) {
      const b = button(images, "", () => {
        d.frame = img;
        edit(r, m);
      });
      b.setAttribute("aria-pressed", img === d.frame);
      b.title = img.task;
      loadMedia(b, img);
      el(b, "span", "", img.task);
    }
    if (!images.children.length) label.textContent += " · 暂无可用图片";
  }
  const writing = el(form, "div", "writing"),
    line = el(writing, "div", "vrow");
  el(line, "b", "", "提示词");
  const expand = button(
    line,
    "全屏编辑",
    () => {
      expand.textContent = writing.classList.toggle("full")
        ? "收起编辑"
        : "全屏编辑";
      box.focus();
    },
    "textAct",
  );
  const box = el(writing, "textarea", "input");
  box.id = "promptBox";
  box.placeholder = "描述画面、动作和光线…";
  box.value = d.text;
  box.oninput = () => (d.text = box.value);
  box.onkeydown = (e) => {
    if (e.key === "Escape" && writing.classList.contains("full"))
      expand.click();
  };
  const footer = el(rail, "div", "actions");
  let onVideo;
  if (video) {
    footer.append($("params").content.cloneNode(true));
    onVideo = bindQuick(d);
  }
  const tools = el(footer, "div", "vrow");
  el(tools, "span", "info", "本页草稿 · 自动提交关闭");
  button(
    tools,
    "复制提示词",
    async () => {
      if (!box.value.trim()) return toast("请填写提示词");
      try {
        await navigator.clipboard.writeText(box.value);
        toast("已复制");
      } catch {
        box.select();
        toast("请手动复制");
      }
    },
    "textAct",
  );
  button(
    footer,
    video ? "生成视频" : "生成图片",
    null,
    "btn primary",
  ).disabled = true;
  const stage = el(pane, "section", "studio-stage-pane"),
    top = el(stage, "div", "stage-topbar");
  el(
    top,
    "strong",
    "stage-heading",
    r?.task || (video ? "视频预览" : "图片预览"),
  );
  const actions = el(top, "div", "lineup");
  if (r) {
    if (!video)
      button(actions, "用作首帧", () => edit(null, 3, r), "btn primary");
    const parent = resolveImage(r.source);
    if (parent) {
      button(actions, video ? "查看首帧" : "查看底图", () => edit(parent));
      if (!video)
        button(actions, "原图对比", () =>
          compareImages(canvas, parent, r, meta),
        );
    }
    if (!video) {
      const children = rows.filter(
        (x) => x.available && resolveImage(x.source) === r,
      );
      if (children.length === 1)
        button(actions, children[0].video ? "查看成片" : "查看改图", () =>
          edit(children[0]),
        );
      if (children.length > 1)
        button(actions, "关联作品 " + children.length, () => {
          const dialog = $("videoInfo");
          dialog.replaceChildren();
          const row = el(dialog, "div", "vrow");
          el(row, "h3", "", "关联作品");
          button(row, "关闭", () => dialog.close(), "textAct");
          for (const child of children)
            button(dialog, child.task + " · #" + (child.slot + 1), () => {
              dialog.close();
              edit(child);
            });
          dialog.showModal();
        });
    }
    button(actions, "任务详情", () => details(r));
    const link = el(actions, "a", "btn", "下载");
    attachMedia(link, r, "href");
    link.download = r.id + "-" + r.slot;
  }
  const canvas = el(stage, "div", "stage-canvas-box"),
    meta = el(stage, "div", "info");
  if (r) loadMedia(canvas, r, true, meta, onVideo);
  else el(canvas, "div", "blank", "暂无成片，请选择已有作品");
  const recent = el(stage, "section", video ? "recentRow" : ""),
    row = el(recent, "div", "vrow");
  el(row, "b", "", "最近作品");
  button(
    row,
    "查看全部 →",
    () => showMedia(video ? "video" : "image"),
    "textAct",
  );
  const strip = el(recent, "div", video ? "recentVideo" : "film");
  for (const item of rows.filter(
    (x) => x.video === video && x.available && x.state === "succeeded",
  )) {
    const b = button(strip, "", () => edit(item), item === r ? "active" : "");
    b.setAttribute("aria-pressed", item === r);
    loadMedia(b, item);
    el(b, "span", "", item.task);
  }
  if (!strip.children.length) el(strip, "span", "info", "暂无作品");
}
function compareImages(canvas, base, edited, meta) {
  if (canvas.querySelector(".compare")) {
    canvas.replaceChildren();
    loadMedia(canvas, edited, true, meta);
    return;
  }
  canvas.replaceChildren();
  const group = el(canvas, "div", "compare");
  loadMedia(group, edited, true);
  const result = group.firstElementChild;
  loadMedia(group, base, true);
  const before = group.lastElementChild;
  const divider = el(group, "i");
  const slider = el(group, "input");
  slider.type = "range";
  slider.setAttribute("aria-label", "底图占比");
  slider.oninput = () => {
    before.style.clipPath =
      "inset(0 " + (100 - slider.valueAsNumber) + "% 0 0)";
    divider.style.left = slider.value + "%";
  };
  slider.oninput();
  result.addEventListener("load", () => {
    const ratio = result.naturalWidth / result.naturalHeight;
    group.style.aspectRatio = String(ratio);
    group.style.width = "min(100cqw," + ratio * 100 + "cqh)";
  });
  meta.textContent = "左侧底图 · 右侧改图 · 再点原图对比退出";
}
function showMedia(value) {
  model.value = value;
  statusIndex = 0;
  clean = false;
  search.value = "";
  works();
}
function desktopPanel(panel) {
  const box = el(panel, "section", "desktop-account");
  const summary = el(box, "div", "desktop-summary");
  const title = el(summary, "b", "", "Muse 账号");
  const detail = el(summary, "span", "info", "正在核对远程桌面…");
  detail.setAttribute("role", "status");
  const actions = el(box, "div", "desktop-actions");
  let current, busy = false;
  const viewer = "/apps/muse/desktop/";
  function openViewer() {
    const popup = window.open(viewer, "_blank", "noopener");
    return popup;
  }
  function render(data) {
    current = data;
    actions.replaceChildren();
    const reasons = {
      settings: "请回到 Muse 官网首页，等左下角菜单出现后再检查登录",
      tabs: "远程桌面有多个页面，请只保留 Muse 和一个 Meta 账户中心",
      source: "未关联到 Muse 的设置入口，请关闭账户中心，在 Muse 首页重新检查登录",
      center: "请完成官网登录并返回 Muse 首页，再检查登录",
      overview: "账户概览还未显示，请等待账户中心首页加载完成后再检查",
      email: "账户概览中未找到唯一的完整邮箱，请检查是否选中了正确的 Meta 账户",
      loading: "官网页面正在切换，请等待加载完成后再检查",
    };
    const messages = {
      idle: data.checked_at ? "已绑定 · 登录资料已保留" :
        data.email ? "上次识别 · 尚未确认绑定，请打开桌面重新检查" : "打开桌面后检查登录",
      login: "登录后在 Muse 首页点「检查登录」，将打开设置和 Meta 账户中心核验",
      verify: reasons[data.reason] || "未识别唯一账号，请从 Muse 设置打开「Meta 账户」，保留一个账户中心页面并等邮箱显示",
      confirm: "待确认 · 请核对完整邮箱，确认后绑定当前账号",
      verified: "已绑定 · 登录已核验，图片和视频执行资格待验证",
      mismatch: "账号与原绑定不符，请切回原账号",
      offline: "内部代理不可用，已暂停连接",
      unavailable: "远程桌面不可用，请稍后重试",
    };
    title.textContent = "Muse 账号" + (data.email ? " · " + data.email : "");
    const proxy = data.proxy ? "上次代理检查通过" : "登录前检查代理";
    detail.textContent = [messages[data.state] || "状态待核实", proxy,
      data.checked_at ? "上次核验 " + new Date(data.checked_at * 1000).toLocaleString() : ""].filter(Boolean).join(" · ");
    if (!data.open) {
      button(actions, data.checked_at ? "打开桌面" : "登录 Muse", () => run("open"), "btn primary");
    } else {
      button(actions, "打开桌面", openViewer);
      const confirming = data.state === "confirm";
      button(actions, confirming ? "确认绑定" : "检查登录", () => run(confirming ? "confirm" : "check"), "btn primary");
      button(actions, "结束接管", () => run("close"));
    }
    button(actions, "刷新", () => run("status"), "btn sm");
  }
  async function run(action) {
    if (busy || !box.isConnected) return;
    busy = true;
    for (const node of actions.children) node.disabled = true;
    const popup = action === "open" ? window.open("about:blank", "_blank") : null;
    if (popup) popup.opener = null;
    if (action === "check") detail.textContent = "正在核对 Muse 与 Meta 账户中心…";
    if (action === "open") detail.textContent = "正在通过内部代理启动专属浏览器…";
    try {
      const data = action === "status"
        ? await studioRequest("GET", "/v1/desktop")
        : await studioRequest("POST", "/v1/desktop/" + action,
          {revision: current.revision, session_id: current.session_id});
      if (!box.isConnected) { popup?.close(); return; }
      render(data);
      if (popup && !popup.closed && data.open) popup.location.replace(viewer);
      else popup?.close();
    } catch (err) {
      popup?.close();
      if (!box.isConnected) return;
      title.textContent = "Muse 账号";
      actions.replaceChildren();
      detail.textContent = lostAccess(err) ? "管理权限已失效" :
        err.status === 409 ? "桌面会话已变化，请刷新" : "无法连接远程桌面，请检查服务和代理";
      if (!lostAccess(err)) button(actions, "刷新", () => run("status"));
    } finally {
      busy = false;
    }
  }
  run("status");
}

function manage() {
  page("manage");
  const panel = el(pane, "section", "panel");
  el(panel, "h3", "", "渠道管理");
  if (hosted) desktopPanel(panel);
  el(panel, "p", "info", "本地授权状态 · 官网自动提交关闭");
  for (const media of ["image", "video"]) {
    const row = el(panel, "div", "rowM");
    el(row, "b", "", media === "image" ? "Muse Image" : "Muse Video");
    el(
      row,
      "span",
      "info",
      enabled.includes(media) ? "本地授权有效" : "未授权",
    );
    button(row, "查看记录", () => showMedia(media));
  }
}
$("navWorks").onclick = works;
$("navManage").onclick = manage;
$("navStudio").onclick = () => edit(current, mode);
$("goStudioBtn").onclick = () => edit(null, model.value === "video" ? 2 : 0);
$("worksRefreshBtn").onclick = () => {
  // A manual refresh also retries previews when the catalog is unchanged.
  if (lastCatalog !== null) lastCatalog = undefined;
  refresh();
};
$("worksCleanBtn").onclick = () => {
  clean = !clean;
  statusIndex = 0;
  draw();
};
search.oninput = model.onchange = () => {
  statusIndex = 0;
  draw();
};
window.addEventListener("focus", refresh);
window.addEventListener("pagehide", () => {
  if (hosted) {
    checking?.abort();
    checking = null;
    applyCatalog({ works: [], enabled: [] }, true);
    discardMedia();
  }
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});
setInterval(() => {
  if (!document.hidden && !checking) refresh();
}, 5000);
refresh();
