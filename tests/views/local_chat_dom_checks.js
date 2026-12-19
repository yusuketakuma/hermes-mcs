"use strict";
// Dependency-free DOM contract checks, run by the Python test when Node is available.
const fs = require("node:fs"), vm = require("node:vm"), assert = require("node:assert/strict");
// Insertion reconnects the subtree, matching what a browser reports for isConnected.
function reconnect(node) {
  node.isConnected = true;
  for (const child of node.children || []) reconnect(child);
}
class Element {
  constructor(tag) {this.tagName = tag; this.children = []; this.className = ""; this.textContent = ""; this.hidden = false; this.value = ""; this.scrollTop = 0; this.scrollHeight = 0; this.dataset = {}; this.style = {}; this.isConnected = true; const names = new Set(); this.classList = {add: name => names.add(name), remove: name => names.delete(name), toggle: (name, on) => on ? names.add(name) : names.delete(name), contains: name => names.has(name)};}
  append(...nodes) {for (let node of nodes) {if (typeof node === "string") {const text = new Element("#text"); text.textContent = node; node = text;} if (node.tagName === "fragment") this.append(...node.children); else {if (node.parentNode) node.parentNode.children = node.parentNode.children.filter(x => x !== node); node.parentNode = this; reconnect(node); this.children.push(node);}}}
  prepend(...nodes) {const items = nodes.flatMap(node => node.tagName === "fragment" ? node.children : [node]); for (const item of items) {item.parentNode = this; reconnect(item);} this.children.unshift(...items);}
  replaceChildren(...nodes) {this.children = []; this.append(...nodes);}
  get firstElementChild() {return this.children[0];}
  get lastElementChild() {return this.children[this.children.length - 1] || null;}
  get firstChild() {return this.children[0];}
  get nextElementSibling() {const siblings = this.parentNode?.children || []; return siblings[siblings.indexOf(this) + 1] || null;}
  remove() {if (!this.parentNode) return; this.parentNode.children = this.parentNode.children.filter(node => node !== this); this.parentNode = null; this.isConnected = false;}
  after(node) {if (node.parentNode) node.parentNode.children = node.parentNode.children.filter(x => x !== node); const siblings = this.parentNode.children; node.parentNode = this.parentNode; reconnect(node); siblings.splice(siblings.indexOf(this) + 1, 0, node);}
  before(...nodes) {const siblings = this.parentNode.children; for (const node of nodes) {if (node.parentNode) node.parentNode.children = node.parentNode.children.filter(x => x !== node); node.parentNode = this.parentNode; reconnect(node);} siblings.splice(siblings.indexOf(this), 0, ...nodes);}
  insertBefore(node, ref) {
    if (node.parentNode) node.parentNode.children = node.parentNode.children.filter(x => x !== node);
    node.parentNode = this;
    reconnect(node);
    const at = ref ? this.children.indexOf(ref) : -1;
    if (at < 0) this.children.push(node);
    else this.children.splice(at, 0, node);
    return node;
  }
  closest(selector) {for (let node = this; node; node = node.parentNode) if (node.matches?.(selector)) return node; return null;}
  get parentElement() {return this.parentNode || null;}
  get id() {return this._id ?? "";}
  set id(value) {this._id = value; nodes.set(value, this);}
  setAttribute(name, value) {this[name] = value;}
  getAttribute(name) {return this[name] ?? null;}
  removeAttribute(name) {delete this[name];}
  removeEventListener(type, handler) {
    const handlers = this.handlers?.[type];
    if (handlers?.delete(handler) && !handlers.size) delete this.listeners[type];
  }
  scrollIntoView(options) {this.scrollOptions = options;}
  select() {}
  focus() {document.activeElement = this;}
  contains(node) {for (; node; node = node.parentNode) if (node === this) return true; return false;}
  click() {this.onclick?.({preventDefault() {}});}
  cloneNode(deep) {
    const copy = new Element(this.tagName);
    copy.className = this.className; copy.textContent = this.textContent; copy.value = this.value; copy.hidden = this.hidden;
    if (deep) for (const child of this.children) copy.append(child.cloneNode(true));
    return copy;
  }
  get options() {return this.children.filter(node => node.tagName === "option");}
  matches(selector) {
    if (selector.includes(", ")) return selector.split(", ").some(part => this.matches(part));
    const attr = selector.match(/^(.*?)\[data-([a-z-]+)="([^"]*)"\]$/);
    if (attr) {
      const key = attr[2].replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      if (this.dataset?.[key] !== attr[3]) return false;
      selector = attr[1];
      if (!selector) return true;
    }
    return selector === this.tagName || (selector.startsWith(".") && this.className.split(" ").includes(selector.slice(1))) || (selector.startsWith('[name="') && this.name === selector.slice(7, -2));}
  querySelector(selector) {return this.querySelectorAll(selector)[0] || null;}
  querySelectorAll(selector) {const out = []; const walk = node => {for (const child of node.children) {if (child.matches && child.matches(selector)) out.push(child); walk(child);}}; walk(this); return out;}
  addEventListener(type, handler) {
    // Validation and dirty tracking both listen to the same form events.
    const handlers = (this.handlers ||= {})[type] ||= new Set();
    handlers.add(handler);
    (this.listeners ||= {})[type] = event => {
      let result;
      for (const callback of handlers) result = callback.call(this, event);
      return result;
    };
  }
  // patient text reaches the page only as textContent, never parsed as HTML
  set innerHTML(value) {throw new Error("innerHTML is not allowed in the local chat UI");}
}
const nodes = new Map();
const listeners = {};
const document = {body: Object.assign(new Element("body"), {dataset: {}}), activeElement: null, addEventListener(type, handler) {(listeners[type] ||= []).push(handler);}, removeEventListener() {}, getElementById(id) {if (!nodes.has(id)) nodes.set(id, new Element("div")); return nodes.get(id);}, querySelectorAll: () => [], createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag), createTextNode: text => {const node = new Element("#text"); node.textContent = String(text); return node;}, createDocumentFragment: () => new Element("fragment")};
// Polls wait on timers the checks step by hand; dialogs answer what each check sets.
const timers = [];
function Option(text, value) {const option = new Element("option"); option.textContent = text; option.value = value; return option;}
// Columns read lazily when scrolled into view. By default the mock viewport intersects
// everything at observe time; a check can set sandbox.ioIntersects(target, options) to make
// only chosen columns intersect (options.rootMargin tells "near" from "in view") and use
// ioFire() to deliver a later callback, as a scroll would.
const ioInstances = new Set();
class IntersectionObserverMock {
  constructor(callback, options = {}) {this.callback = callback; this.options = options; this.targets = new Set(); ioInstances.add(this);}
  observe(target) {this.targets.add(target); this.callback([{isIntersecting: Boolean(sandbox.ioIntersects(target, this.options)), target}], this);}
  unobserve(target) {this.targets.delete(target);}
  disconnect() {this.targets.clear(); ioInstances.delete(this);}
}
function ioFire(target, isIntersecting, test = () => true) {
  for (const observer of [...ioInstances]) if (observer.targets.has(target) && test(observer.options)) observer.callback([{isIntersecting, target}], observer);
}
const sandbox = {document, Node: Element, URLSearchParams, Option, location: {}, fetch: () => new Promise(() => {}), setTimeout: step => timers.push(step), clearTimeout: () => {},
  IntersectionObserver: IntersectionObserverMock, ioIntersects: () => true,
  prompt: () => null, confirm: () => false, alert: () => {}};
// the page keeps no patient data in browser storage; a swallowed throw is still recorded
document.body.append(document.getElementById("site-header"), document.getElementById("sidebar"), document.getElementById("workspace"));
const scopeIcon = new Element("svg");
scopeIcon.className = "scope-icon";
document.getElementById("hc-scope-bar").append(scopeIcon);
const accountMenu = new Element("div");
accountMenu.className = "hc-account-menu";
const actorRow = new Element("label");
actorRow.className = "hc-actor";
actorRow.append(document.getElementById("hc-actor"));
accountMenu.append(actorRow, document.getElementById("account-settings"), document.getElementById("account-system"), document.getElementById("account-login"), document.getElementById("account-logout"));
const accountSummary = new Element("summary");
accountSummary.append(document.getElementById("hc-account-name"));
document.getElementById("hc-account").append(accountSummary, accountMenu);
document.getElementById("hc-tools").append(document.getElementById("hc-modes"), document.getElementById("hc-scope-bar"), document.getElementById("hc-account"));
document.getElementById("site-header").append(document.getElementById("hc-tools"), document.getElementById("scope-outside"));
document.getElementById("sidebar").append(document.getElementById("close-list"), document.getElementById("patient-browser"));
document.getElementById("patient-browser").append(document.getElementById("patient-form"), document.getElementById("patients"));
document.getElementById("patient-form").append(document.getElementById("patient-search"));
document.getElementById("workspace").inert = false;
const storageUses = [];
for (const name of ["localStorage", "sessionStorage"]) {
  const deny = (use, key) => {storageUses.push(`${name} ${use} ${String(key)}`); throw new Error(`${name} is not allowed in the local chat UI`);};
  sandbox[name] = new Proxy({}, {get: (_, key) => deny("get", key), set: (_, key) => deny("set", key), has: (_, key) => deny("has", key)});
}
// chat.js asks one media query when it loads, the 899px phone breakpoint: the harness answers
// that query alone (every other query stays unanswered, as before) so a check can cross it
// through chat.js's own listener. Nothing asks after loading, so the answer is withdrawn.
const chatBreakpoint = {media: "(max-width: 899px)", matches: false, listeners: new Set(),
  addEventListener(type, handler) {if (type === "change") this.listeners.add(handler);},
  removeEventListener(type, handler) {this.listeners.delete(handler);},
  change(matches) {this.matches = matches; for (const handler of this.listeners) handler({matches, media: this.media});}};
sandbox.matchMedia = query => query === chatBreakpoint.media ? chatBreakpoint : undefined;
vm.createContext(sandbox);
const source = process.argv.slice(2).map(path => fs.readFileSync(path, "utf8")).join("\n");
vm.runInContext(source, sandbox);
delete sandbox.matchMedia;
const originalMobileColumns = sandbox.mobileColumns;
const realApi = sandbox.api, realOpsPost = sandbox.opsPost;
const formatTime = vm.runInContext("fmt", sandbox);
for (const ts of [0, Date.UTC(2025, 11, 31, 14, 59, 59) / 1000, Date.UTC(2025, 11, 31, 15) / 1000, 1793582443.5]) {
  for (const options of [undefined, {}, {year: "numeric", month: "numeric", day: "numeric"},
    {year: "numeric", month: "long", day: "numeric", weekday: "short"}, {month: "numeric", day: "numeric"},
    {hour: "2-digit", minute: "2-digit"}, {year: "numeric", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit"}]) {
    assert.equal(formatTime(ts, options), new Date(ts * 1000).toLocaleString("ja-JP", {timeZone: "Asia/Tokyo", ...options}));
  }
}
assert.equal(formatTime(null), "時刻未取得");
assert.equal(formatTime(NaN, {year: "numeric"}), "時刻未取得");
assert.equal(vm.runInContext("timeFormats.size", sandbox), 5, "formatter keys never include the timestamp");
function content(node) {return [node.textContent, ...node.children.map(content)].join("\n");}
const section = vm.runInContext('contextSection({patient_context:[{text:"糖尿病",subject:"family",evidence:"母に糖尿病の既往あり",details:[]}]})', sandbox);
assert.match(content(section), /対象: 家族/);
assert.match(content(section), /母に糖尿病の既往あり/);
assert.equal(section.children.find(node => node.tagName === "blockquote").textContent, "母に糖尿病の既往あり");
const unknown = vm.runInContext('contextSection({patient_context:[{text:"合成記録",subject:"unspecified",evidence:"合成記録"}]})', sandbox);
assert.match(content(unknown), /本人か家族か未判定/);
const mixed = vm.runInContext('contextSection({patient_context:[{text:"アレルギー：なし",subject:"unspecified",evidence:"アレルギー：なし",source_evidence:"アレルギー：なし\\n訪問しました。体温36.5℃。",scope_note:"続きあり・分類範囲は未確認"}]})', sandbox);
assert.equal(mixed.children.find(node => node.tagName === "blockquote").textContent, "アレルギー：なし");
assert.doesNotMatch(mixed.children.filter(node => node.tagName === "p").map(content).join("\n"), /訪問しました/);
assert.match(content(mixed.children.find(node => node.className === "context-source")), /原文全体（どこまでがこの項目かは未判定）[\s\S]*訪問しました/);
async function checkReplyRecords() {
  sandbox.reply = {project_id: 101, message_id: 3, parent_id: 1};
  vm.runInContext("state.project = reply.project_id", sandbox);
  sandbox.api = async (kind, params) => {
    assert.equal(params.project, 101); assert.equal(params.message, 3);
    return kind === "attachments" ? {items: []} : {message: {...sandbox.reply, patient_context:[{text:"合成の返信の記録",subject:"family",evidence:"合成の家族情報"}]}};
  };
  await vm.runInContext("showMessageInfo(reply, state.detailRequest)", sandbox);
  const text = content(document.getElementById("message-info"));
  assert.match(text, /合成の返信の記録/);
  assert.match(text, /対象: 家族/);
  assert.match(text, /合成の家族情報/);
}
async function checkOrphanReply() {
  vm.runInContext("state.project = 101", sandbox);
  sandbox.orphan = {project_id: 101, message_id: 7, parent_id: 999, parent_available: false, body_text:"合成の孤立した返信", body_state:"full"};
  sandbox.api = async (kind, params) => {
    assert.equal(params.message, 7, "never request the unavailable parent");
    return kind === "evidence" ? {message: sandbox.orphan} : {items: []};
  };
  await vm.runInContext("openDetail(orphan)", sandbox);
  const text = content(document.getElementById("detail-content"));
  assert.match(text, /元の投稿は未取得/);
  assert.match(text, /合成の孤立した返信/);
}
async function checkReplyDetailSelection() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const row = id => ({project_id: 101, message_id: id, parent_id: 40, body_state: "full", body_complete: true,
    body_text: `合成の返信${id}`, patient_context: [{subject: "family", text: `合成の背景${id}`}], metadata_flags: [`合成の状態${id}`]});
  const root = {...row(40), parent_id: null, body_text: "合成の元の投稿"};
  const pending = new Map();
  sandbox.api = async (kind, {message}) => {
    if (kind === "evidence") {assert.equal(message, 40); return {message: root};}
    if (kind === "thread") return {items: [row(41), row(42)]};
    assert.equal(kind, "attachments");
    if (message === 40) throw new Error("合成の添付取得エラー");
    return new Promise((resolve, reject) => pending.set(message, {resolve, reject}));
  };
  await run("openDetail")({message_id: 40, project_id: 101});
  const detail = byId("detail-content"), info = byId("message-info");
  assert.match(content(info), /投稿 40の添付を取得できませんでした/);
  assert.match(content(info), /合成の状態40[\s\S]*合成の背景40/, "an attachment failure keeps the available record");
  const replies = detail.querySelectorAll(".thread-reply");
  const files = n => button(replies[n], "添付・記録の状態");
  const first = files(0).onclick(), second = files(1).onclick();
  pending.get(42).resolve({items: []});
  await second;
  pending.get(41).resolve({items: [{name: "表示しない合成添付"}]});
  await first;
  assert.equal(files(0)["aria-expanded"], "false");
  assert.equal(files(1)["aria-expanded"], "true");
  assert.ok(replies[1].contains(info));
  assert.match(content(info), /添付 · 返信 42[\s\S]*合成の状態42[\s\S]*合成の背景42/);
  assert.doesNotMatch(content(info), /返信 41|表示しない合成添付/);
  assert.match(content(byId("detail-position")), /返信 42/);
  const abandoned = files(0).onclick();
  run("closeDetail()");
  pending.get(41).reject(new Error("合成の遅延エラー"));
  await abandoned;
  assert.equal(detail.children.length, 0);
  assert.doesNotMatch(content(byId("error")), /合成の遅延エラー/);
  // When the requested reply is older than the first page, it is still visible and only shown once.
  sandbox.api = async (kind, {message, cursor}) => {
    if (kind === "evidence") {assert.equal(message, 40); return {message: root};}
    if (kind === "thread") return cursor ? {items: [row(41), row(42)]} : {items: [row(43)], next_cursor: "older"};
    return {items: []};
  };
  await run("openDetail")(row(41));
  assert.match(content(detail), /選択した返信 41[\s\S]*合成の返信41/);
  const older = button(detail, "以前の返信を表示");
  older.focus();
  const reading = older.onclick();
  document.body.focus(); // A disabled button loses focus in the browser.
  byId("detail").scrollTop += 300;
  await reading;
  assert.equal(document.activeElement, document.body, "do not return to the new replies after a scroll");
  assert.equal(content(detail).split("合成の返信41").length, 2);
  assert.match(content(detail), /合成の返信42[\s\S]*合成の返信43/);
  run("closeDetail()");

  // An earlier page may fail without invalidating the replies already on screen.
  let fail = true;
  sandbox.api = async (kind, {cursor}) => {
    if (kind !== "thread") return {items: []};
    if (!cursor) return {items: [row(43)], next_cursor: "older"};
    if (fail) throw new Error("合成の返信取得エラー");
    return {items: [row(42)]};
  };
  await run("openDetail")(root, {fromEvidence: true});
  const previous = button(detail, "以前の返信を表示");
  previous.focus();
  await previous.onclick();
  const retry = button(detail, "もう一度読み込む");
  assert.equal(document.activeElement, retry);
  assert.match(content(detail), /合成の返信43/);
  fail = false;
  document.body.focus();
  await retry.onclick();
  assert.match(content(document.activeElement), /合成の返信42/);
  assert.equal(document.activeElement.scrollOptions.block, "start");
  run("closeDetail()");

  // A reply can arrive before its root. It must never draw without a matching, still open root.
  const posted = {...root, stored_replies: 1, attachments: []};
  for (const mode of ["wrongRoot", "closed", "wrongRoom", "threadFailed", "ok"]) {
    let release, tries = 0;
    const requests = [];
    sandbox.api = async (kind, params) => {
      requests.push([kind, params.project, params.message]);
      if (kind === "evidence") return new Promise(resolve => {release = resolve;});
      assert.equal(kind, "thread");
      tries++;
      if (mode === "threadFailed" && tries === 1) throw new Error("合成の返信取得エラー");
      return {project_id: mode === "wrongRoom" ? 102 : 101, items: [row(43)]};
    };
    const opening = run("openDetail")(posted);
    assert.deepEqual(requests, [["evidence", 101, 40], ["thread", 101, 40]]);
    await new Promise(setImmediate);
    assert.doesNotMatch(content(detail), /合成の返信43/);
    if (mode === "closed") run("closeDetail()");
    release({message: mode === "wrongRoot" ? {...posted, message_id: 44} : posted});
    await opening;
    if (mode === "threadFailed") {
      assert.match(content(detail), /合成の元の投稿[\s\S]*返信を取得できませんでした/);
      await button(detail, "もう一度読み込む").onclick();
      assert.equal(tries, 2);
    } else assert.equal(tries, 1);
    if (mode === "ok" || mode === "threadFailed") assert.equal(content(detail).split("合成の返信43").length, 2);
    else assert.doesNotMatch(content(detail), /合成の返信43/);
    if (mode === "wrongRoom") assert.match(content(detail), /返信の投稿先を確認できません/);
    run("closeDetail()");
  }
}
async function checkDatePagination() {
  vm.runInContext("state.project = 101; state.query = ''", sandbox);
  const row = (id, day) => ({project_id:101, message_id:id, posted_at_ts:day, body_state:"full", body_text:`合成 ${id}`});
  const day = 1793491200;
  const pages = [
    {items:[row(4, day + 40), row(3, day + 30)], next_cursor:"older"},
    {items:[row(2, day + 20), row(1, day + 10)], next_cursor:"oldest"},
    {items:[row(0, day - 86400)], next_cursor:null}
  ];
  sandbox.api = async () => ({project_id: 101, ...pages.shift()});
  await vm.runInContext("loadTimeline()", sandbox);
  document.getElementById("older").focus();
  await document.getElementById("older").onclick();
  assert.match(content(document.activeElement), /合成 2/, "after loading older messages, continue from the new post nearest to the previous range");
  assert.equal(document.activeElement.scrollOptions.block, "start", "show the sender and beginning of a long post");
  const timeline = document.getElementById("timeline");
  assert.equal(timeline.children.filter(node => node.className === "date-divider").length, 1);
  assert.equal(document.getElementById("timeline-status").textContent, "");
  assert.match(content(timeline), /合成 1[\s\S]*合成 2[\s\S]*合成 3[\s\S]*合成 4/);
  const panel = document.getElementById("timeline-panel"), anchor = timeline.querySelector(".post");
  anchor.getBoundingClientRect = () => ({top: 90 * timeline.children.indexOf(anchor) - panel.scrollTop});
  document.getElementById("older").focus();
  const reading = document.getElementById("older").onclick();
  document.body.focus();
  panel.scrollTop += 230;
  const top = anchor.getBoundingClientRect().top;
  await reading;
  assert.equal(anchor.getBoundingClientRect().top, top, "hold the post being read while an earlier page arrives");
  assert.equal(document.activeElement, document.body);
  assert.equal(timeline.children.filter(node => node.className === "date-divider").length, 2);
  assert.equal(document.getElementById("older").hidden, true);
  document.getElementById("jump-latest").click();
  assert.match(content(document.activeElement), /合成 4/);
  const select = new Element("SELECT");
  select.append(new Option("対象全体", ""), new Option("選択", "a"));
  select.options[0].selected = true; select.options[1].selected = false;
  assert.equal(vm.runInContext("dirtyInput", sandbox)(select), false);
  select.options[0].selected = false; select.options[1].selected = true;
  assert.equal(vm.runInContext("dirtyInput", sandbox)(select), true);
}
async function checkPatientContext() {
  const context = text => ({sections:[{label:"病名",items:[{subject:"patient",text,evidence:`根拠 ${text}`,posted_at_ts:1793491200}]}]});
  vm.runInContext("state.project = 101", sandbox);
  sandbox.api = async (kind, params) => {assert.equal(kind, "context"); assert.equal(params.project, 101); return context("合成疾患A");};
  await vm.runInContext("loadPatientContext(101)", sandbox);
  assert.match(content(document.getElementById("patient-context")), /合成疾患A/);
  assert.match(content(document.getElementById("patient-context")), /根拠 合成疾患A/);
  const records = Array.from({length: 65}, (_, i) => ({subject: i % 2 ? "family" : "patient",
    room_kind: i % 2 ? "patient" : "medical", text: "合成記録" + i, evidence: "合成の根拠" + i, posted_at_ts: 1793491200 - i}));
  sandbox.api = async () => ({sections: [{label: "合成の分類", items: records}]});
  await vm.runInContext("loadPatientContext(101)", sandbox);
  const full = document.getElementById("patient-context").querySelector(".context-records");
  assert.ok(full.querySelectorAll(".context-block").length > 1);
  assert.deepEqual(full.querySelectorAll("blockquote").map(node => node.textContent), records.map(row => row.evidence),
    "every record is available before expansion, in source order across block boundaries");
  assert.match(content(full.querySelectorAll(".detail-section")[15]), /患者側[\s\S]*対象: 家族[\s\S]*合成の根拠15/);
  assert.match(content(full.querySelectorAll(".detail-section")[16]), /医療者側[\s\S]*対象: 本人[\s\S]*合成の根拠16/);
  assert.match(content(full.firstChild), /65件/);
  let finishOld;
  sandbox.api = (kind, params) => params.project === 101 ? new Promise(resolve => {finishOld = resolve;}) : Promise.resolve(context("合成疾患B"));
  const old = vm.runInContext("loadPatientContext(101)", sandbox);
  assert.doesNotMatch(content(document.getElementById("patient-context")), /合成疾患A/);
  vm.runInContext("state.project = 102", sandbox);
  await vm.runInContext("loadPatientContext(102)", sandbox);
  finishOld(context("古い患者の合成記録")); await old;
  assert.match(content(document.getElementById("patient-context")), /合成疾患B/);
  assert.doesNotMatch(content(document.getElementById("patient-context")), /古い患者/);
  sandbox.api = async () => ({sections:[]});
  await vm.runInContext("loadPatientContext(102)", sandbox);
  const jump = document.getElementById("show-context");
  const info = document.getElementById("patient-context").querySelector(".context-records");
  assert.doesNotMatch(content(info), /まだ保存されていません|スナップショット/);
  assert.equal(info.dataset.compact, "1");
  assert.equal(jump.getAttribute("aria-expanded"), "false");
  jump.onclick(); info.ontoggle();
  assert.equal(info.open, true);
  assert.equal(jump.getAttribute("aria-expanded"), "true");
  assert.equal(document.activeElement, info.firstChild);
  info.onkeydown({key: "Escape", preventDefault() {}}); info.ontoggle();
  assert.equal(info.open, false);
  assert.equal(document.activeElement, jump);
  assert.equal(jump.getAttribute("aria-expanded"), "false");
  sandbox.api = async () => {throw new Error("合成の取得失敗");};
  await vm.runInContext("loadPatientContext(102)", sandbox);
  const background = document.getElementById("patient-context");
  assert.match(content(background), /背景情報を取得できません/);
  let complete;
  sandbox.api = () => new Promise(resolve => {complete = resolve;});
  const retry = background.querySelector("button").onclick();
  const waiting = background.querySelector(".context-records");
  assert.equal(waiting.open, true);
  assert.equal(document.activeElement, waiting.firstChild);
  complete({sections: []});
  await retry;
  assert.equal(waiting, background.querySelector(".context-records"));
  assert.equal(document.activeElement, waiting.firstChild);
  assert.doesNotMatch(content(waiting), /読み込んでいます/);
  waiting.onkeydown({key: "Escape", preventDefault() {}});
  vm.runInContext("state.openPatient = {project_id: 102, project_ids: [102, 103]}", sandbox);
  const pending = [], panel = document.getElementById("patient-context"), rail = document.getElementById("side-status");
  sandbox.api = async (kind, params) => {
    pending.push([kind, params.side]);
    return {...context("両室の背景"), project_ids: [102, 103], side: {
      signals: {items: [{text: "合成 右欄"}], more: true}, replies: null}};
  };
  await vm.runInContext("loadSideStatus(loadPatientContext(102, {side:true}))", sandbox);
  assert.deepEqual(pending, [["context", 1]]);
  assert.match(content(panel), /両室の背景/);
  assert.match(content(rail), /合成 右欄[\s\S]*続きは[\s\S]*取得できませんでした/);
  sandbox.api = async () => ({...context("別の組み合わせ"), project_ids: [102, 104],
    panel: {items: [{text: "別の部屋の投稿"}]}, side: {signals: {items: [{text: "別の部屋の投稿"}]}}});
  await vm.runInContext("loadSideStatus(loadPatientContext(102, {side:true}))", sandbox);
  assert.doesNotMatch(content(panel), /別の組み合わせ/);
  assert.match(content(panel), /選んだ患者の部屋と一致しません/);
  assert.doesNotMatch(content(rail), /別の部屋の投稿/);
  assert.match(content(rail), /取得できませんでした/);
  vm.runInContext("state.openPatient = null", sandbox);
  await checkPatientReadCancellation();
}
async function checkPatientReadCancellation() {
  const run = code => vm.runInContext(code, sandbox);
  const previous = {api: sandbox.api, AbortController: sandbox.AbortController, setTimeout: sandbox.setTimeout};
  const delays = [], sent = [];
  try {
    sandbox.AbortController = AbortController;
    sandbox.setTimeout = (callback, ms) => {assert.equal(ms, 50); delays.push(callback);};
    sandbox.api = (kind, params, {signal}) => {
      sent.push([kind, params.project]);
      if (kind === "timeline") return new Promise((resolve, reject) => {
        signal.addEventListener("abort", () => reject(signal.reason));
      });
      return Promise.resolve({project_id: params.project, sections: []});
    };
    run("startPatientReads()");
    const first = run('patientApi("timeline", {project:102})');
    assert.deepEqual(sent, [["timeline", 102]], "a normal click does not wait");
    run("startPatientReads()");
    const superseded = run('patientApi("timeline", {project:103})');
    run("startPatientReads(); state.project = 104");
    const latest = run('patientApi("counts", {project:104})');
    assert.equal(delays.length, 2);
    for (const next of delays.splice(0)) next();
    await assert.rejects(first, {name:"AbortError"});
    await assert.rejects(superseded, {name:"AbortError"});
    await latest;
    assert.deepEqual(sent, [["timeline", 102], ["counts", 104]]);
    const stalled = run("loadPatientContext(104, {firstPosts:new Promise(() => {})})");
    assert.equal(sent.length, 2);
    delays.shift()();
    await stalled;
    assert.deepEqual(sent.at(-1), ["context", 104], "a stalled timeline cannot hide the background");
    const leaving = run("loadPatientContext(104, {firstPosts:new Promise(() => {})})");
    run("stopPatientReads(); state.project = null");
    delays.shift()();
    await leaving;
    assert.equal(sent.length, 3, "leaving the page cancels even a deferred context");
    run("startPatientReads(); state.project = 102");
    await run('loadPatientContext(102, {firstPosts:Promise.reject(new Error("synthetic timeline failure"))})');
    assert.deepEqual(sent.at(-1), ["context", 102]);
  } finally {
    run("stopPatientReads(); state.project = 102");
    Object.assign(sandbox, previous);
  }
}
async function checkPanel() {
  const view = {title:"合成 — 訪問前の確認ノート", head:["見出し"], items:[{group:"新しい報告", quotes:["<b>合成の引用</b>"], source:"11/16 看護師 #1", message_id:5}], notes:["返信を含む全履歴の取得完了は未確認"], page:0, pages:2};
  const pages = [];
  const node = vm.runInContext("renderPanel", sandbox)(view, page => pages.push(page));
  const text = content(node);
  assert.match(text, /新しい報告[\s\S]*<b>合成の引用<\/b>[\s\S]*11\/16 看護師 #1/);
  assert.match(text, /投稿を開く/);
  assert.match(text, /返信を含む全履歴の取得完了は未確認/);
  const notes = vm.runInContext("panelNotes", sandbox);
  assert.ok(notes(["履歴取得: 完了記録あり", "両室とも　履歴取得: 完了記録あり"]).hidden);
  const mixed = notes(["履歴取得: 完了記録あり · 返信未取得 2件", "医療者側　履歴取得: 完了記録あり", "患者側　取得失敗"]);
  assert.equal(mixed.children.length, 3);
  assert.ok(!mixed.hidden);
  const pager = node.children.find(child => child.className === "panel-pager");
  pager.children.find(child => child.textContent === "次のページ").onclick();
  assert.deepEqual(pages, [1]);
  const empty = content(vm.runInContext("renderPanel", sandbox)({title:"合成", items:[], empty:"記録の有無は未確認です"}));
  assert.match(empty, /記録の有無は未確認です/);
  const summary = vm.runInContext("renderPanel", sandbox)({title:"まとめ", body:"■ 未完了タスク: なし\n履歴取得: 未完了"});
  assert.deepEqual(summary.children.slice(1).map(child => child.className), ["panel-group-head", "panel-line"]);
  assert.equal(summary.children[1].tagName, "h3");
  assert.equal(summary.children[1].textContent, "未完了タスク: なし");
  await checkPanelRetry();
}
async function checkPanelRetry() {
  const run = code => vm.runInContext(code, sandbox);
  const view = document.getElementById("panel-view"), active = document.activeElement;
  const calls = [];
  const oldApi = sandbox.api;
  sandbox.api = async (kind, params) => {
    calls.push([kind, params.section, params.page]);
    if (calls.length === 1 || calls.length === 3) throw new Error("合成のエラー");
    return kind === "registered" ? {collection_enabled: true, datasets: []} : {panel: {title: "合成の続き", items: []}};
  };
  run("state.project = 101; state.panel = 'summary'; state.panelPage = 2");
  await run("loadPanel(true)");
  const retry = button(view, "もう一度読み込む");
  assert.equal(document.activeElement, retry);
  await retry.onclick();
  assert.equal(document.activeElement, view.querySelector("h2"));
  assert.equal(document.activeElement.textContent, "合成の続き");
  assert.deepEqual(calls.slice(0, 2), [["panel", "summary", 2], ["panel", "summary", 2]]);
  run("state.panel = 'registered'; state.panelPage = 0");
  const elsewhere = new Element("button");
  elsewhere.focus();
  await run("loadPanel()");
  assert.equal(document.activeElement, elsewhere, "an initial failure keeps the selected tab in control");
  await button(view, "もう一度読み込む").onclick();
  assert.equal(document.activeElement.textContent, "MCS登録データ");
  assert.deepEqual(calls.slice(2), [["registered", undefined, undefined], ["registered", undefined, undefined]]);
  run("state.panel = ''");
  document.activeElement = active;
  sandbox.api = oldApi;
}
async function checkMedsOutOfOrder() {
  // Two presses on one panel: the first answer arriving last must not replace the second.
  vm.runInContext("state.project = 101", sandbox);
  const answers = {};
  sandbox.api = (kind, params) => new Promise(resolve => {answers[params.message] = resolve;});
  const target = new Element("div"), request = vm.runInContext("state.detailRequest", sandbox);
  const showMeds = vm.runInContext("showMeds", sandbox);
  const first = showMeds(target, 1, request), second = showMeds(target, 2, request);
  answers[2]({panel: {title: "返信の薬剤", items: []}}); await second;
  answers[1]({panel: {title: "元の投稿の薬剤", items: []}}); await first;
  assert.match(content(target), /返信の薬剤/);
  assert.doesNotMatch(content(target), /元の投稿の薬剤/);
  assert.equal(document.activeElement, target.querySelector("h2"));
  const third = showMeds(target, 3, request);
  const other = document.getElementById("close-detail");
  other.focus();
  answers[3]({panel: {title: "合成の追加", items: []}}); await third;
  assert.equal(document.activeElement, other, "keep focus when the reader moves elsewhere during loading");
}
function find(node, test) {if (test(node)) return node; for (const child of node.children || []) {const hit = find(child, test); if (hit) return hit;} return null;}
function findAll(node, test, out = []) {if (test(node)) out.push(node); for (const child of node.children || []) findAll(child, test, out); return out;}
const button = (node, text) => find(node, child => child.tagName === "button" && child.textContent === text);
const tick = () => new Promise(resolve => setImmediate(resolve));
function checkStateChips() {
  // Fetch states are chips in the heading; record states are chips in the post footer, none dropped.
  const fetchChips = vm.runInContext("fetchChips", sandbox);
  assert.equal(fetchChips({fetch_state: "complete", history_floor: -1}).length, 0);
  assert.equal(fetchChips({fetch_state: "failed", history_floor: null}).map(chip => chip.textContent).join("|"), "取得失敗|履歴全体の取得は未確認");
  assert.equal(fetchChips({fetch_state: "complete", history_floor: 5}).map(chip => chip.textContent).join("|"), "履歴全体の取得は未確認");
  assert.equal(fetchChips({fetch_state: "pending", history_floor: -1}).map(chip => chip.textContent).join("|"), "未取得");
  const row = {message_id: 9, sender_name: "合成 投稿者", body_text: "合成本文", body_state: "partial", body_complete: false, stamp_line: "スタンプ 未取得", reply_count: 3, stored_replies: 1, attachments: [{count: 2}], parent_id: 4};
  for (const detailed of [false, true]) {
    const node = vm.runInContext("post", sandbox)(row, detailed);
    const footer = find(node, child => child.className === "post-footer");
    const chips = footer.children.filter(child => child.className.startsWith("chip")).map(child => child.textContent);
    for (const text of ["スタンプ 未取得", "本文は一部未取得です", "未取得の返信があります"]) assert.ok(chips.includes(text), `${text} (detailed=${detailed})`);
    assert.equal(chips.includes("添付 2件"), !detailed);
    assert.equal(chips.includes("返信の検索結果"), !detailed);
    assert.equal(Boolean(button(footer, "詳細・返信 1件")), !detailed);
  }
}
async function checkPostNavigation() {
  // 投稿を開く keeps the open detail live until the new post has loaded; a failure leaves it usable.
  vm.runInContext("state.project = 101; document.getElementById('error').textContent = ''", sandbox);
  const open = {project_id: 101, message_id: 1, body_text: "合成の開いている投稿", body_state: "full", body_complete: true};
  sandbox.api = async kind => kind === "evidence" ? {message: open} : kind === "panel" ? {panel: {title: "合成の薬剤", items: []}} : {items: []};
  await vm.runInContext("openDetail({message_id: 1})", sandbox);
  const detail = vm.runInContext("state.detailRequest", sandbox);
  const meds = button(document.getElementById("detail-content"), "この投稿の薬剤を表示");
  const panel = vm.runInContext("renderPanel", sandbox)({title: "合成", items: [{text: "合成の項目", message_id: 5}]});
  const go = button(panel, "投稿を開く");
  sandbox.api = async () => {throw new Error("合成の取得失敗");};
  await go.onclick();
  assert.equal(vm.runInContext("state.detailRequest", sandbox), detail, "a failed navigation leaves the open detail's token alone");
  assert.equal(document.getElementById("error").textContent, "合成の取得失敗");
  sandbox.api = async () => ({panel: {title: "合成の薬剤", items: []}});
  meds.onclick(); await tick();
  assert.match(content(document.getElementById("detail-content")), /合成の薬剤/, "the open detail's buttons still work");
  // Late answers: after a close, a patient change or a newer navigation they open nothing.
  const realOpen = sandbox.openDetail, opened = [];
  sandbox.openDetail = message => opened.push(message.message_id);
  const answers = [];
  sandbox.api = () => new Promise(resolve => answers.push(resolve));
  const closed = go.onclick(); vm.runInContext("closeDetail()", sandbox); answers.shift()({message: {project_id: 101, message_id: 5}}); await closed;
  const moved = go.onclick(); vm.runInContext("state.project = 102", sandbox); answers.shift()({message: {project_id: 101, message_id: 5}}); await moved;
  vm.runInContext("state.project = 101", sandbox);
  const other = vm.runInContext("renderPanel", sandbox)({title: "合成", items: [{text: "別の項目", message_id: 6}]});
  const first = go.onclick(), second = button(other, "投稿を開く").onclick();
  const [answerFirst, answerSecond] = answers.splice(0);
  answerSecond({message: {project_id: 101, message_id: 6}}); await second;
  answerFirst({message: {project_id: 101, message_id: 5}}); await first;
  assert.deepEqual(opened, [6]);
  for (const message of [{project_id: 102, message_id: 5}, {project_id: 101, message_id: 6}, {message_id: 5}]) {
    const mismatched = go.onclick();
    answers.shift()({message}); await mismatched;
    assert.deepEqual(opened, [6], "a mismatched or incomplete result cannot replace the detail");
    assert.match(document.getElementById("error").textContent, /患者と投稿を確認できません/);
  }
  sandbox.openDetail = realOpen;
  await checkDetailCancellation();
}
async function checkDetailCancellation() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const previous = {api: sandbox.api, AbortController: sandbox.AbortController};
  const row = {project_id: 101, message_id: 7, body_state: "full", body_text: "合成の本文", reply_count: 0,
    stored_replies: 0, attachments: [], patient_context: []};
  const first = run("openPostButton")(7), second = run("openPostButton")(8), pending = [];
  try {
    sandbox.AbortController = AbortController;
    sandbox.api = (kind, params, {signal}) => new Promise(resolve => pending.push({kind, params, signal, resolve}));
    const earlier = first.onclick(); await first.onclick();
    assert.equal(pending.length, 1, "ignore a second press while verifying the same search result");
    assert.equal(first.getAttribute("aria-busy"), "true");
    const later = second.onclick();
    assert.equal(first.textContent, "投稿を開く");
    assert.equal(first.getAttribute("aria-disabled"), null);
    assert.equal(pending[0].signal.aborted, true);
    pending[0].resolve({message: row}); await earlier;
    assert.equal(second.getAttribute("aria-busy"), "true", "a late response cannot end the newer lookup");
    pending[1].resolve({message: {...row, message_id: 8}}); await later;
    assert.equal(second.getAttribute("aria-expanded"), "true");
    assert.equal(second.textContent, "投稿を開く");
    assert.equal(byId("detail-replies").hidden, true);
    assert.doesNotMatch(content(byId("detail-content")), /保存済みの返信はありません|投稿に記録された情報/);
    assert.equal(pending.length, 2);
    const origin = button(run("post")(row), "詳細・返信");
    const loading = origin.onclick();
    assert.equal(second.getAttribute("aria-expanded"), "false");
    assert.equal(origin.getAttribute("aria-expanded"), "true");
    run("closeDetail()");
    assert.equal(pending[2].signal.aborted, true);
    assert.equal(origin.getAttribute("aria-expanded"), "false");
    pending[2].resolve({message: row}); await loading;
    assert.equal(byId("detail-content").children.length, 0);
    await run("openDetail")({...row, reply_count: 1}, {fromEvidence: true});
    assert.match(content(byId("detail-content")), /未取得の返信があります/);
    assert.equal(byId("detail-replies").hidden, false);
    run("closeDetail()");
    const typing = first.onclick();
    run("stopPostSearch()");
    assert.equal(pending[3].signal.aborted, true);
    pending[3].resolve({message: row}); await typing;
    assert.equal(byId("detail-content").children.length, 0);
  } finally {
    run("closeDetail()");
    Object.assign(sandbox, previous);
  }
}
async function checkSideStatus() {
  // いまの状況: up to five items per card, a short failure line, and nothing drawn for a patient no longer selected.
  const rail = document.getElementById("side-status");
  const answers = {};
  sandbox.api = (kind, params) => new Promise((resolve, reject) => {assert.equal(kind, "panel"); answers[`${params.project}:${params.section}`] = {resolve, reject};});
  vm.runInContext("state.project = 101", sandbox);
  const stale = vm.runInContext("loadSideStatus()", sandbox);
  vm.runInContext("state.project = 102", sandbox);
  answers["101:signals"].resolve({panel: {items: [{text: "古い患者の合成シグナル"}]}});
  answers["101:replies"].reject(new Error("old"));
  await stale;
  assert.doesNotMatch(content(rail), /古い患者|取得できませんでした/);
  const fresh = vm.runInContext("loadSideStatus()", sandbox);
  const items = Array.from({length: 7}, (_, index) => ({text: `合成シグナル${index + 1}`, source: "11/16 看護師 #1"}));
  answers["102:signals"].resolve({panel: {items, notes: ["判定完了は未確認です。判定済みの分を表示しています。"]}});
  answers["102:replies"].reject(new Error("合成の失敗"));
  await fresh;
  const text = content(rail);
  assert.match(text, /いまの状況/);
  assert.match(text, /合成シグナル5/);
  assert.doesNotMatch(text, /合成シグナル6/);
  assert.match(text, /続きは「すべて見る」/);
  assert.match(text, /判定完了は未確認です。判定済みの分を表示しています。/);
  assert.match(text, /連絡・返答の確認[\s\S]*取得できませんでした/);
  sandbox.api = () => new Promise(() => {});
  button(rail, "すべて見る").onclick();
  assert.equal(vm.runInContext("state.panel", sandbox), "signals");
  vm.runInContext("state.panel = ''; state.project = null", sandbox);
  await vm.runInContext("loadSideStatus()", sandbox);
  assert.equal(rail.children.length, 0, "no patient, no rail");
}
async function checkReviewFixes() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  // Stamp tone: every non-complete wording of stamp_format is amber; actor names such as 氏名不明 are not.
  const tone = line => run("post")({message_id: 1, body_state: "full", body_complete: true, stamp_line: line}).children[1].children.find(node => node.className === "post-footer").children.find(node => node.textContent === line).className;
  for (const line of ["スタンプ 未取得", "スタンプ 未取得・再取得失敗", "スタンプ 👍2 · 押した人 取得失敗", "スタンプ 👍2 · 押した人 古い情報", "押した人（取得状態不明）: なし", "スタンプ 👍1 · 11-18 10:00時点・再取得失敗"]) assert.equal(tone(line), "chip chip-warn", line);
  for (const line of ["スタンプ なし · 11-18 10:00時点", "スタンプ 👍1 氏名不明 · 11-18 10:00時点", "スタンプ 👍1 · 投稿時点"]) assert.equal(tone(line), "chip chip-muted", line);
  // On phones the page scrolls, not the main column: the newest post is scrolled to on the page.
  const page = new Element("html"); page.scrollHeight = 900; document.scrollingElement = page;
  sandbox.getComputedStyle = node => ({overflowY: node === byId("timeline-panel") ? "visible" : "auto"});
  run("state.project = 101; state.panel = ''; state.query = ''");
  byId("timeline").hidden = false;
  sandbox.api = async () => ({project_id: 101, items: [{project_id: 101, message_id: 1, posted_at_ts: 1793491200, body_state: "full", body_text: "合成"}], next_cursor: null});
  await run("loadTimeline()");
  assert.equal(page.scrollTop, 900);
  // A long latest post starts under the sticky patient name. Header updates
  // must leave older content alone when the reader has already moved away.
  const entries = byId("timeline"), last = entries.lastElementChild, head = byId("page-head");
  let gap = 0;
  page.clientHeight = 300;
  head.getBoundingClientRect = () => ({height: 100});
  last.getBoundingClientRect = () => ({top: 560 + gap - page.scrollTop});
  entries.getBoundingClientRect = () => ({top: 120 + gap - page.scrollTop});
  run("showLatestPost()");
  assert.equal(page.scrollTop, 460);
  // A separate switcher is sticky only when the visible reading area is tall enough.
  const controls = byId("view-bar"), panel = byId("timeline-panel");
  // Keep the whole multiline field visible when the browser only scrolls to its caret.
  const reveals = [];
  for (const tag of ["textarea", "button", "input"]) {
    const field = new Element(tag);
    field.scrollIntoView = opts => reveals.push([tag, opts.block, opts.inline]);
    panel.listeners.focusin({target: field});
  }
  assert.deepEqual(reveals, [["textarea", "nearest", "nearest"]]);
  controls.offsetHeight = 56;
  run("keepReadingPosition")(() => controls.classList.add("pinned"));
  assert.equal(page.scrollTop, 404);
  panel.getBoundingClientRect = () => ({top: 380 - page.scrollTop});
  run("showPanelStart()");
  assert.equal(page.scrollTop, 224);
  controls.classList.remove("pinned");
  run("showPanelStart()");
  assert.equal(page.scrollTop, 280);
  delete panel.getBoundingClientRect;
  delete controls.offsetHeight;
  run("showLatestPost()");
  assert.equal(page.scrollTop, 460);
  page.scrollTop -= 125;
  run("keepReadingPosition")(() => {gap = 80;});
  assert.equal(page.scrollTop, 415);
  assert.equal(last.getBoundingClientRect().top, 225);
  // A rotation wraps the preceding posts before the resize listener runs.
  // Follow the same paragraph even when the visible post also changes height.
  const active = document.activeElement, article = new Element("article");
  article.className = "post";
  article.isConnected = true;
  article.getClientRects = () => [article.getBoundingClientRect()];
  entries.prepend(article);
  let height = 200, origin = 450;
  article.getBoundingClientRect = () => ({top: origin - page.scrollTop, height});
  document.activeElement = document.body;
  document.elementFromPoint = () => article;
  document.querySelector = () => null;
  page.scrollTop = 450;
  const marker = run("readingAnchor()"), restore = () => run("restoreReadingAnchor")(marker);
  origin = 320; height = 140;
  restore();
  assert.equal(page.scrollTop, 290);
  page.scrollTop = 330;
  const field = new Element("textarea");
  panel.append(field);
  document.activeElement = field;
  field.scrollIntoView = opts => reveals.push(["editor", opts.block, opts.inline]);
  restore(); assert.equal(page.scrollTop, 330, "keep an active editor visible");
  assert.deepEqual(reveals.pop(), ["editor", "nearest", "nearest"]);
  field.remove();
  document.activeElement = document.body;
  document.querySelector = () => new Element("dialog");
  restore(); assert.equal(page.scrollTop, 330, "leave an open dialog in control");
  document.querySelector = () => null;
  article.isConnected = false;
  restore(); assert.equal(page.scrollTop, 330, "ignore the previous tab");
  article.isConnected = true;
  run("++state.mainRequest");
  restore(); assert.equal(page.scrollTop, 330, "ignore the previous patient");
  article.remove();
  delete document.elementFromPoint; delete document.querySelector;
  document.activeElement = active;
  delete head.getBoundingClientRect; delete entries.getBoundingClientRect; delete last.getBoundingClientRect;
  sandbox.api = async () => ({panel: {title: "合成", items: []}});
  run("state.panel = 'summary'"); await run("loadPanel()");
  assert.equal(page.scrollTop, 0);
  delete sandbox.getComputedStyle; run("state.panel = ''");
  // A view tab keeps keyboard focus across the tablist rebuild.
  run("state.sections = [['', 'タイムライン'], ['summary', 'まとめ']]; viewTabs()");
  sandbox.api = () => new Promise(() => {});
  const summaryTab = byId("view-tabs").children[0].children[1];
  summaryTab.focus(); summaryTab.onclick();
  const rebuilt = byId("view-tabs").children[0].children[1];
  assert.notEqual(rebuilt, summaryTab); assert.equal(document.activeElement, rebuilt);
  run("state.panel = ''");
  // Esc closes the open detail and focus returns to the opener; with the sheet open, Esc closes the sheet first.
  const opener = new Element("button"); opener.focus();
  sandbox.api = async kind => kind === "evidence" ? {message: {project_id: 101, message_id: 1, body_state: "full", body_complete: true}} : {items: []};
  await run("openDetail({message_id: 1})");
  assert.equal(document.activeElement, byId("close-detail"));
  byId("detail").append(byId("close-detail")); byId("close-detail").focus();
  byId("detail").classList.add("open");
  run("shell.openList(true)");
  assert.equal(document.activeElement, byId("close-list"), "do not summon a keyboard just to open the drawer");
  assert.equal(byId("workspace").inert, true);
  assert.equal(byId("site-header").inert, true);
  assert.equal(byId("sidebar").role, "dialog");
  assert.equal(byId("sidebar")["aria-modal"], "true");
  byId("patient-search").focus();
  assert.ok(listeners.pointerdown?.length, "the drawer listens for an outside press");
  listeners.pointerdown.forEach(handler => handler({target: byId("workspace")}));
  assert.equal(document.body.classList.contains("list-open"), false, "an outside press closes the drawer");
  assert.equal(document.activeElement, byId("close-detail"), "the outside press restores the drawer's opener");
  run("shell.openList(true)");
  byId("patient-search").focus();
  listeners.keydown.forEach(handler => handler({key: "Escape"}));
  assert.equal(document.body.classList.contains("list-open"), false); assert.equal(byId("workspace").inert, false);
  assert.equal(byId("site-header").inert, false);
  assert.equal(byId("sidebar").role, undefined);
  assert.equal(byId("sidebar")["aria-modal"], undefined);
  assert.equal(byId("patients-toggle")["aria-expanded"], "false");
  assert.equal(document.activeElement, byId("close-detail"), "the sheet hands focus back to its opener");
  listeners.keydown.forEach(handler => handler({key: "Escape"}));
  assert.equal(byId("detail").classList.contains("open"), false);
  assert.equal(document.activeElement, opener, "the detail hands focus back to its opener");
  // A touch can leave a previous input focused until the drawer opens.
  const currentRow = new Element("button");
  currentRow.className = "patient selected";
  byId("patients").append(currentRow);
  byId("message-search").focus();
  byId("patients-toggle").click();
  assert.equal(document.activeElement, currentRow, "focus the active MCS row without editing");
  byId("close-list").click();
  assert.equal(document.activeElement, byId("patients-toggle"), "do not reopen the keyboard behind the drawer");
  currentRow.remove();
  // Context preview: the post date beside the label, the scope note on its own line.
  run("state.project = 101");
  sandbox.api = async () => ({sections: [{label: "アレルギー", items: [{subject: "patient", text: "合成", posted_at_ts: null, scope_note: "続きあり・分類範囲は未確認"}]}]});
  await run("loadPatientContext(101)");
  const brief = find(byId("patient-context"), node => node.className === "context-brief");
  assert.match(content(brief), /日付未取得/);
  assert.equal(brief.children.find(node => node.className === "context-scope").textContent, "続きあり・分類範囲は未確認");
  // The rail shows each item's kind.
  sandbox.api = async (kind, params) => ({panel: {items: params.section === "signals" ? [{group: "合成の種類", text: "合成の未解消"}] : []}});
  await run("loadSideStatus()");
  assert.match(content(byId("side-status")), /合成の種類[\s\S]*合成の未解消/);
}
function checkTabRow() {
  // The tab row scrolls sideways: fades mark only the sides with hidden tabs, the chosen tab is scrolled in.
  const run = code => vm.runInContext(code, sandbox), box = document.getElementById("view-tabs");
  run("state.sections = [['', 'タイムライン'], ['a', '合成A'], ['b', '合成B'], ['c', '合成C']]; state.panel = ''; viewTabs()");
  const strip = box.children[0];
  assert.equal(strip.role, "tablist");
  assert.ok(strip.children.every(tab => tab.role === "tab" && tab["aria-controls"] === "view-content"));
  assert.deepEqual(strip.children.map(tab => tab.tabIndex), [0, -1, -1, -1]);
  const key = (index, key) => {
    let handled = false;
    strip.onkeydown({key, target: strip.children[index], preventDefault() {handled = true;}});
    assert.ok(handled);
    return strip.children.indexOf(document.activeElement);
  };
  const rowClass = box.className;
  box.className = "pinned";
  assert.equal(key(0, "ArrowLeft"), 3);
  assert.equal(strip.children[3].scrollOptions, undefined, "a pinned tab must not move the page");
  box.className = rowClass;
  assert.equal(key(3, "ArrowRight"), 0);
  assert.equal(strip.children[0].scrollOptions.inline, "nearest");
  assert.equal(key(0, "End"), 3);
  assert.equal(key(3, "Home"), 0);
  assert.equal(key(0, "ArrowRight"), 1);
  assert.deepEqual(strip.children.map(tab => tab.tabIndex), [-1, 0, -1, -1]);
  assert.equal(run("state.panel"), "", "moving focus never opens a section");
  assert.equal(strip.children[0]["aria-selected"], "true");
  strip.listeners.focusout({relatedTarget: document.body});
  assert.deepEqual(strip.children.map(tab => tab.tabIndex), [0, -1, -1, -1]);
  assert.deepEqual(document.getElementById("all-views").options.map(option => option.value), ["", "a", "b", "c"]);
  Object.assign(strip, {scrollWidth: 500, clientWidth: 200, scrollLeft: 0});
  const fades = () => ["fade-start", "fade-end"].filter(name => box.classList.contains(name)).join(" ");
  strip.onscroll(); assert.equal(fades(), "fade-end");
  strip.scrollLeft = 120; strip.onscroll(); assert.equal(fades(), "fade-start fade-end");
  strip.scrollLeft = 300; strip.onscroll(); assert.equal(fades(), "fade-start");
  strip.clientWidth = 500; strip.scrollLeft = 0; strip.onscroll(); assert.equal(fades(), "", "no fade when every tab fits");
  // A vertical wheel scrolls the row only when it overflows.
  strip.clientWidth = 200; let prevented = false;
  strip.onwheel({deltaY: 60, deltaX: 0, preventDefault() {prevented = true;}});
  assert.equal(strip.scrollLeft, 60); assert.ok(prevented);
  strip.scrollLeft = 300;
  strip.onwheel({deltaY: 60, deltaX: 0, preventDefault() {assert.fail("the page must scroll at the end of the tabs");}});
  strip.scrollLeft = 0;
  strip.onwheel({deltaY: -60, deltaX: 0, preventDefault() {assert.fail("the page must scroll at the start of the tabs");}});
  // Scroll buttons expose hidden tabs without selecting them. At the edge
  // focus returns to a visible tab instead of disappearing with the arrow.
  const right = box.querySelector(".tab-forward"), left = box.querySelector(".tab-back");
  right.focus(); right.click();
  assert.equal(strip.scrollLeft, 120);
  right.click(); right.click();
  assert.equal(strip.scrollLeft, 300);
  assert.equal(document.activeElement, strip.lastElementChild);
  left.focus(); left.click(); left.click(); left.click();
  assert.equal(strip.scrollLeft, 0);
  assert.equal(document.activeElement, strip.firstElementChild);
  assert.equal(run("state.panel"), "");
  // revealTab brings the chosen tab in clear of the fade, from either side.
  const tab = {offsetLeft: 400, offsetWidth: 100};
  strip.scrollLeft = 0; run("revealTab")(strip, tab); assert.equal(strip.scrollLeft, 340);
  strip.scrollLeft = 450; run("revealTab")(strip, tab); assert.equal(strip.scrollLeft, 360);
  run("state.sections = [['', 'タイムライン']]; state.panel = ''");
}
async function checkDisplayGaps() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  // F1: a complete post with no text has no body; only an incomplete one is 未取得.
  const body = row => run("postBody")(row).textContent;
  assert.equal(body({body_state: "full", body_text: ""}), "本文なし");
  assert.equal(body({body_state: "full", body_text: null}), "本文なし");
  assert.equal(body({body_state: "snippet", body_text: ""}), "本文未取得");
  assert.equal(body({body_state: "unknown", body_text: null}), "本文未取得");
  assert.equal(body({body_state: "deleted", body_text: null}), "削除された投稿");
  assert.equal(body({body_state: "snippet", body_text: "合成の一部"}), "合成の一部");
  // F2: the attachment chip says what is missing and turns amber.
  const files = groups => {const node = run("attachmentChip")(groups); return node && `${node.className}|${node.textContent}`;};
  assert.equal(files([]), null);
  assert.equal(files([{state: "downloaded", count: 2}, {state: "pruned", count: 1}]), "chip chip-muted|添付 3件");
  assert.equal(files([{state: "downloaded", count: 1}, {state: "failed", count: 1}, {state: "pending", count: 2}]), "chip chip-warn|添付 4件（取得失敗 1・未取得 2）");
  // F2: every attachment state, reason, size, OCR state, page and finding is shown.
  const entry = file => content(run("attachmentEntry")(file));
  const failed = entry({attachment_id: 1, name: "合成.pdf", state: "failed", bytes: 0, error: "download_failed", ocr: {state: "unavailable", page_count: 0}});
  assert.match(failed, /ファイル: 取得失敗/); assert.match(failed, /理由: ダウンロードに失敗/); assert.match(failed, /原本を取得できていないため作成できません/);
  assert.doesNotMatch(failed, /0 B/);
  assert.match(entry({attachment_id: 2, state: "downloaded", bytes: 2048, error: "not_recorded", ocr: {state: "failed"}}), /文字記録: 作成に失敗[\s\S]*2 KB/);
  assert.match(entry({attachment_id: 3, state: "downloaded", bytes: 10, ocr: {state: "unsupported"}}), /対応していない形式/);
  const unknownError = entry({attachment_id: 4, state: "failed", error: "something_new", ocr: {}});
  assert.match(unknownError, /文字記録: 状態を確認できません/); assert.match(unknownError, /理由: 理由を判別できません/); assert.doesNotMatch(unknownError, /something_new/);
  assert.match(entry({attachment_id: 8, state: "failed", error: "http_404", ocr: {}}), /理由: MCS サーバーのエラー（HTTP 404）/);
  assert.match(entry({attachment_id: 9, state: "pending", error: "rate_limited", ocr: {}}), /理由: MCS サーバーから時間をおくよう求められました/);
  const rejected = run("attachmentEntry")({attachment_id: 5, state: "downloaded", bytes: 10, ocr: {state: "rejected_by_policy", original_project_url: "https://example.invalid/project/101"}});
  const link = find(rejected, node => node.tagName === "a");
  assert.equal(link.href, "https://example.invalid/project/101"); assert.equal(link.rel, "noreferrer noopener");
  assert.match(content(rejected), /表の読み取りが不確かなため除外/);
  const unsafe = run("attachmentEntry")({attachment_id: 6, state: "downloaded", ocr: {state: "rejected_by_policy", original_project_url: "file:///Users/synthetic/a.pdf"}});
  assert.equal(find(unsafe, node => node.tagName === "a"), null, "never a link to a local file");
  const read = run("attachmentEntry")({attachment_id: 7, state: "pruned", bytes: 3145728, ocr: {state: "complete", original_available: false,
    pages: [{page: 1, text: "合成の1ページ目"}, {page: 2, text: ""}, {page: 3, text: null}],
    medical: {sections: [{heading: "傷病名"}, {heading: "傷病名"}, {heading: null}], pump_candidates: [{page: 1, label: "持続量", raw_value: "1mL/h", status: "needs_review"}]}}});
  const readText = content(read);
  assert.match(readText, /3\.0 MB/); assert.match(readText, /保持期間を過ぎています/);
  assert.match(readText, /1ページ[\s\S]*合成の1ページ目[\s\S]*2ページ[\s\S]*（文字なし）[\s\S]*3ページ[\s\S]*記録されていません/);
  assert.match(readText, /文書の見出し: 傷病名\n/); assert.match(readText, /1ページ 持続量: 1mL\/h[\s\S]*要確認/);
  // An empty document whose only table could not be read is not shown as having nothing in it.
  const tables = content(run("attachmentEntry")({attachment_id: 10, state: "downloaded", bytes: 10, ocr: {state: "empty", tables_unrecovered: 2,
    pages: [{page: 1, text: "", tables_unrecovered: 2}]}}));
  assert.match(tables, /読み取れなかった表が 2件あり、文字記録に含まれていません。原本を確認してください。/);
  assert.match(tables, /1ページ[\s\S]*（文字なし）[\s\S]*このページの表 2件は読み取れなかったため含まれていません/);
  assert.doesNotMatch(content(run("attachmentEntry")({attachment_id: 11, state: "downloaded", ocr: {state: "complete", pages: [{page: 1, text: "合成"}]}})), /読み取れなかった表/);
  // F3: physicians' 見ました is 未観測 (never 未読); unknown says so, with the reason in the detail.
  const viewed = (value, detailed = false) => {const node = run("physicianChip")(value, detailed); return node && node.textContent;};
  assert.equal(viewed(null), null);
  assert.equal(viewed({state: "known", physicians: 2, viewed_observed: 1, not_observed: 1}), "医師 見ました未観測 1/2");
  assert.equal(viewed({state: "known", physicians: 0, not_observed: 0}), null);
  assert.equal(viewed({state: "unknown", reason: "care_team_not_current"}), "医師 見ました 確認できません");
  assert.equal(viewed({state: "unknown", reason: "care_team_not_current"}, true), "医師 見ました 確認できません（ケアチーム情報が最新ではありません）");
  const own = run("post")({message_id: 1, body_state: "full", body_complete: true, body_text: "合成", physician_viewed: {state: "known", physicians: 3, not_observed: 2}});
  assert.match(content(own), /医師 見ました未観測 2\/3/); assert.doesNotMatch(content(own), /未読/);
  // F3: the year appears when it is not the current one.
  assert.match(run("postTime")(1700000000), /2023/);
  assert.doesNotMatch(run("postTime")(Date.now() / 1000), new RegExp(String(new Date().getFullYear())));
  // F3: browser errors are worded for the reader.
  sandbox.api = realApi;
  sandbox.fetch = async () => {throw new TypeError("Failed to fetch");};
  await assert.rejects(run("api")("timeline"), error => error.code === "connection_failed" &&
    error.message === "通信できませんでした。電波やネットワークの状態を確かめてください。");
  sandbox.fetch = async () => ({ok: true, json: async () => {throw new SyntaxError("Unexpected token <");}});
  await assert.rejects(run("api")("timeline"), /応答を読み取れませんでした/);
  // F3: dates and routine coverage notes live in the background, not above and below each timeline.
  run("state.generation = null");
  sandbox.fetch = async () => ({ok: true, json: async () => ({snapshot: {generation_id: "g", generated_at: Date.now() / 1000 - 600}, warnings: ["history_completeness_unverified", "synthetic_new_warning"], items: []})});
  await run("api")("timeline");
  assert.equal(byId("refresh").classList.contains("stale"), false);
  assert.equal(byId("refresh").getAttribute("aria-description"), null);
  const dataNote = new Element("p"), background = new Element("details");
  dataNote.className = "context-data-time"; background.className = "context-records";
  background.append(dataNote);
  byId("patient-context").replaceChildren(background);
  run("snapshotNote()");
  assert.equal(dataNote.textContent, "");
  background.open = true;
  run("snapshotNote()");
  assert.match(dataNote.textContent, /表示データ.* JST（10分前）[\s\S]*すべて取得できたかは確認できていません[\s\S]*synthetic_new_warning/);
  assert.doesNotMatch(dataNote.textContent, /スナップショット/);
  const oldView = document.body.dataset.view;
  document.body.dataset.view = "mcs";
  run("state.snapshotAt -= 1800; snapshotNote()");
  assert.equal(byId("refresh").classList.contains("stale"), true);
  assert.match(byId("refresh").getAttribute("aria-description"), /40分前/);
  document.body.dataset.view = oldView;
  const refreshNode = nodes.get("refresh");
  nodes.set("refresh", null);
  try {assert.doesNotThrow(() => run("snapshotNote()"), "a discarded document leaves no refresh control");}
  finally {nodes.set("refresh", refreshNode);}
  // Never replace a detail under the reader. A pending generation must not
  // mask a second replacement, or trigger any patient read from the timer.
  let probes = 0;
  sandbox.fetch = async (url, init) => {
    assert.equal(url, "api/generation?");
    assert.equal(init.headers["If-None-Match"], '"g"');
    const generation_id = "next" + ++probes;
    return {ok: true, json: async () => ({generation_id, generated_at: 1797000000})};
  };
  byId("detail").classList.add("open");
  await run("checkSnapshotGeneration()");
  assert.equal(byId("snapshot-update").hidden, false);
  assert.equal(byId("refresh-label").hidden, true);
  assert.equal(run("state.generation"), "g");
  await run("checkSnapshotGeneration()");
  assert.equal(probes, 2);
  assert.equal(run("state.generation"), "g");
  byId("detail").classList.remove("open");
  run("usePendingSnapshot()");
  assert.equal(run("state.generation"), "next2");
  assert.doesNotMatch(dataNote.textContent, /synthetic_new_warning/);
  assert.equal(byId("snapshot-update").hidden, true);
  assert.equal(byId("refresh-label").hidden, false);
  sandbox.fetch = () => new Promise(() => {});
  // F4: a context item opens the full record at its group, by keyboard or touch.
  run("state.project = 101");
  sandbox.api = async () => ({sections: [{label: "合成の分類", items: [{subject: "patient", text: "合成の長い記録", posted_at_ts: 1793491200}]}]});
  await run("loadPatientContext(101)");
  const panel = byId("patient-context"), brief = find(panel, node => node.className === "context-brief");
  assert.equal(brief.tagName, "button");
  const details = find(panel, node => node.className === "context-records");
  const style = {};
  details.style = {setProperty(name, value) { style[name] = value; }};
  Object.defineProperty(details.firstChild, "offsetHeight", {get: () => details.open ? 86 : 0});
  brief.onclick();
  assert.equal(details.open, true);
  assert.equal(style["--context-summary-height"], "86px");
  assert.match(content(details.firstChild), /背景・根拠をすべて表示 · 1件/);
  assert.match(content(document.activeElement), /合成の分類[\s\S]*合成の長い記録/);
  details.onkeydown({key: "Escape", preventDefault() {}});
  assert.equal(details.open, false); assert.equal(document.activeElement, brief);
  sandbox.api = async () => ({sections: [], analysis_incomplete: true, karte_summary: {state: "present", failed_at: 100}});
  await run("loadPatientContext(101)");
  const status = find(panel, node => node.tagName === "summary");
  assert.doesNotMatch(content(status), /分類別の記録|背景情報の解析未完了|反映時点不明/);
  assert.match(content(status), /連携サマリーの取得に失敗[\s\S]*背景・取得状況/);
  assert.equal(status.parentNode.dataset.compact, undefined);
  assert.equal(byId("show-context").getAttribute("aria-expanded"), null);
  assert.match(content(panel.querySelector(".context-status")), /最新の取得に失敗[\s\S]*背景情報の解析未完了/);
  assert.equal(find(panel, node => node.className === "context-completeness"), null);
  const long = run("contextPreview")({label: "確認", items: [{subject: "family", text: "長い合成の記録".repeat(8)}]});
  assert.match(content(long), /家族.*記録を開く/);
  assert.doesNotMatch(content(long), /長い合成/, "no partial sentence in a narrow preview");
  assert.match(run("contextState")({analysis_incomplete: true, karte_summary: {state: "present", failed_at: 100}}), /最新の取得に失敗.*背景情報の解析未完了/);
}
async function checkMcsData() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const texts = nodes => nodes.map(node => node.textContent).join("|");
  // 1. Post row: urgency with reasons, summary state, self/own station, latest reply, observed flags and changes.
  const row = {message_id: 11, body_state: "full", body_complete: true, body_text: "合成", sender_name: "合成 看護", sender_self: true, sender_own_station: true,
    urgency: {level: "high", label: "至急", qc_note: "？", reasons: ["合成の根拠"], review_label: "要確認"}, summary_state_label: "要約 作成失敗", summary_state: "failed",
    last_reply: {posted_at_ts: 1793491200, sender_name: "合成 薬剤", profession: "薬剤師", complete: false},
    flags: {mention_self: {value: true}, pinned: {value: null, state: "not_fetched"}, bookmarked: {value: false}},
    change_observed_at: 1793491200, deleted_observed_at: null,
    stamps: {state: "observed", self: "👍", counts: [{emoji: "👍", count: 1}], actors: {state: "stale", items: [{emoji: "👍", name: "合成 医師", self: false}], observed_at: 1793491200}}};
  const plain = content(run("post")(row)), detailed = content(run("post")(row, true));
  assert.match(plain, /合成 看護（自分）/); assert.doesNotMatch(plain, /自事業所/, "self is not repeated as own station");
  assert.match(plain, /至急？/); assert.match(plain, /要確認/); assert.doesNotMatch(plain, /AI|判定/);
  assert.match(detailed, /緊急度の根拠: 「合成の根拠」/);
  assert.match(plain, /要約 作成失敗/); assert.doesNotMatch(plain, /要約なし/);
  assert.match(plain, /最新返信 .* 合成 薬剤・薬剤師（未取得の返信あり）/);
  assert.match(plain, /@自分宛て/); assert.doesNotMatch(plain, /ピン留め|ブックマーク/);
  assert.match(plain, /変更を検知（取得側の観測 /); assert.doesNotMatch(plain, /削除を観測/);
  assert.match(plain, /自分のスタンプ 👍/);
  assert.match(detailed, /押した人（古い情報）: 👍 合成 医師/);
  assert.equal(texts(run("urgencyChips")({level: "low", label: null, review_label: null})), "");
  const sourcePost = run("post")(row);
  const disclosure = sourcePost.querySelector(".chip-urgent"), reason = sourcePost.querySelector(".urgency-reasons");
  assert.equal(disclosure.tagName, "button"); assert.equal(reason.hidden, true);
  disclosure.click(); assert.equal(disclosure["aria-expanded"], "true"); assert.equal(reason.hidden, false);
  assert.match(content(reason), /合成の根拠/);
  disclosure.click(); assert.equal(reason.hidden, true);
  assert.equal(run("post")(row, true).querySelector(".urgency-reasons"), null, "detail already has the full reason");
  const other = content(run("post")({message_id: 12, body_state: "full", body_complete: true, body_text: "合成", sender_name: "合成 事務", sender_own_station: true, deleted_observed_at: 1793491200}));
  assert.match(other, /自事業所/); assert.match(other, /削除を観測（取得側の観測 /);
  assert.equal(run("lastReplyChip")({posted_at_ts: 1793491200, sender_name: "合成", complete: true}).className, "chip chip-muted");
  // 2. Stamps: each actor-list state is said in the detail.
  const actors = state => texts(run("stampDetail")({state: "observed", counts: [{emoji: "👍", count: 1}], actors: {state}}));
  assert.equal(actors("not_fetched"), "押した人: 未取得"); assert.equal(actors("failed"), "押した人: 取得失敗");
  assert.equal(texts(run("stampDetail")({state: "invalid"})), "スタンプの記録を読み取れませんでした。");
  // 3/4. Identity and freshness on the heading and list.
  assert.equal(run("patientTitle")({heading: "合成 花子（合成施設）", patient_name: "合成 花子", project_id: 1}), "合成 花子（合成施設）");
  assert.equal(run("placeNames")({heading: "合成 花子（合成施設）", station_name: "合成施設", group_name: "合成グループ"}).join("|"), "合成グループ");
  const fetch = patient => texts(run("fetchChips")({history_floor: -1, ...patient}));
  assert.equal(fetch({fetch_state: "complete"}), "");
  assert.equal(fetch({fetch_state: "incomplete", fetch_reason_label: "通信エラー"}), "一部未取得（通信エラー）");
  assert.equal(fetch({fetch_state: "forbidden"}), "閲覧権限なし");
  assert.equal(fetch({fetch_state: "complete", initial_import: "capturing"}), "初回取込中");
  assert.equal(fetch({fetch_state: "complete", initial_import: "held"}), "初回取込 保留");
  assert.equal(fetch({fetch_state: "complete", initial_import: "unknown"}), "初回取込 状態不明");
  assert.equal(fetch({fetch_state: "complete", history_floor: 5}), "履歴全体の取得は未確認");
  assert.match(run("fetchChips")({fetch_state: "failed", history_floor: -1, last_complete_fetch: null})[0].title, /完了した取得の記録なし/);
  // The same note is shown in the patient background for touch readers.
  assert.equal(run("fetchStateNote")({fetch_state: "failed", history_floor: 5, last_complete_fetch: null}), "取得状態: 取得失敗・履歴全体の取得は未確認 · 完了した取得の記録なし");
  assert.equal(run("fetchStateNote")({fetch_state: "complete", history_floor: -1}), "");
  {
    const savedProject = run("state.project"), savedPatient = run("state.openPatient");
    run("state.project = 77; state.openPatient = {project_id: 77, fetch_state: 'partial', history_floor: -1, last_complete_fetch: null}");
    const background = run("contextDisclosure")(() => true);
    background.show({sections: [], karte_summary: null, as_of: null});
    const line = find(background.details, node => node.className === "context-fetch-state");
    assert.equal(line?.textContent, "取得状態: 一部取得 · 完了した取得の記録なし");
    run("state").project = savedProject;
    run("state").openPatient = savedPatient;
  }
  assert.equal(run("mcsRoomLink")("https://example.invalid/projects/1")[0].rel, "noreferrer noopener");
  assert.equal(run("mcsRoomLink")("https://example.invalid/projects/1")[0].target, "_blank");
  assert.equal(run("mcsRoomLink")("file:///synthetic").length, 0); assert.equal(run("mcsRoomLink")("http://example.invalid").length, 0);
  // 5. Counts: partial is never 0件, failed is 取得できません; list badges likewise.
  const counts = data => texts(run("countChips")(data));
  assert.equal(counts({open_signals: {state: "confirmed", count: 2}, replies: {state: "observed", requests: 3, not_found: 1, unknown: 1}}), "未解消シグナル 2|依頼 3（返信記録なし 1・確認できない 1）");
  assert.equal(counts({open_signals: {state: "partial", count: 0}, replies: {state: "failed"}}), "未解消シグナル 判定途中の投稿あり|依頼 取得失敗");
  assert.equal(counts({open_signals: {state: "partial", count: 2}, replies: {state: "observed", requests: 0}}), "未解消シグナル 2以上（判定途中の投稿あり）|依頼 0");
  assert.equal(counts({open_signals: {state: "failed", count: null}, replies: {}}), "未解消シグナル 取得失敗|依頼 取得失敗");
  // Server values added in parallel: partial replies and the partial-signal reason; an unknown state is never read as confirmed.
  assert.equal(counts({open_signals: {state: "partial", count: 0, reason: "unreadable"}, replies: {state: "partial", requests: 2, not_found: 1}}), "未解消シグナル 一部読み取れません|依頼 2以上・判定途中の投稿あり（返信記録なし 1）");
  assert.equal(counts({open_signals: {state: "partial", count: 1, reason: "pending"}, replies: {state: "partial", requests: 0}}), "未解消シグナル 1以上（判定途中の投稿あり）|依頼 判定途中の投稿あり");
  // What a partial count covers is said on screen, at the top of the panel the chip opens, not in a hover-only title.
  const partial = run("countChips")({open_signals: {state: "partial", count: 0, reason: "unreadable"}, replies: {state: "partial", requests: 2}});
  assert.equal(partial[0].title, undefined);
  assert.equal(partial[0].className, "chip chip-muted count-chip");
  assert.equal(run("state.countNotes.signals"), "一部の投稿は状態を読み取れません。件数（0件）は読み取れた範囲の数です。");
  assert.equal(run("state.countNotes.replies"), "判定途中の投稿があります。件数（2件）は判定を終えた範囲の数です。");
  assert.equal(run("mcsRoomLink")("https://example.invalid/projects/1")[0].className, "chip chip-link mcs-open-link");
  {
    const savedPanel = run("state.panel"), savedApi = sandbox.api, savedNotes = run("state.countNotes");
    run("state.project = 101; state.countNotes = {project: 101, signals: '判定途中の投稿があります。件数（1件）は判定を終えた範囲の数です。'}");
    sandbox.api = async () => ({project_id: 101, panel: {title: "未解消のシグナル", head: ["合成の範囲"], items: []}});
    run("state.panel = 'signals'");
    await run("loadPanel()");
    const intro = find(byId("panel-view"), node => node.className === "panel-intro");
    assert.equal(texts(intro.children), "判定途中の投稿があります。件数（1件）は判定を終えた範囲の数です。|合成の範囲");
    run("state.panel = 'replies'");
    await run("loadPanel()");
    assert.equal(texts(find(byId("panel-view"), node => node.className === "panel-intro").children), "合成の範囲");
    sandbox.api = savedApi;
    run("state").panel = savedPanel;
    run("state").countNotes = savedNotes;
  }
  assert.equal(counts({open_signals: {state: "synthetic_new", count: 0}, replies: {state: "synthetic_new", requests: 0}}), "未解消シグナル 取得失敗|依頼 取得失敗");
  assert.equal(counts({open_signals: {state: "complete", count: 0}, replies: {}}), "未解消シグナル 取得失敗|依頼 取得失敗");
  const badge = signals => run("signalBadge")(signals)?.textContent ?? null;
  assert.equal(badge({state: "confirmed", count: 0}), null); assert.equal(badge({state: "confirmed", count: 3}), "シグナル 3");
  assert.equal(badge({state: "synthetic_new", count: 0}), "シグナル 取得失敗"); assert.equal(badge({state: "partial", count: 0, reason: "unreadable"}), "シグナル 一部読み取れません");
  assert.equal(badge({state: "partial", count: 0}), "シグナル 判定中"); assert.equal(badge({state: "partial", count: 1}), "シグナル 1+");
  assert.equal(badge({state: "failed", count: null}), "シグナル 取得失敗");
  run("state.project = 101; state.countBox = el('span'); state.countRequest = 0");
  let shown = null; run("showView = view => {globalThis.shownView = view;}"); // stubbed navigation
  sandbox.api = async kind => {assert.equal(kind, "counts"); return {open_signals: {state: "confirmed", count: 1}, replies: {state: "observed", requests: 1}};};
  await run("loadCounts()");
  const box = run("state.countBox");
  box.children[1].onclick(); shown = run("globalThis.shownView");
  assert.equal(shown, "replies"); assert.equal(box.children[0].tagName, "button");
  sandbox.api = async () => {throw new Error("x");};
  await run("loadCounts()");
  assert.equal(texts(box.children), "未解消シグナル 取得失敗|依頼 取得失敗");
  // Reply checks on the list row: partial is 判定中.
  const reply = replies => (run("replyBadge")(replies) || []).map(node => node.textContent).join("|") || null;
  assert.equal(reply({state: "observed", requests: 3, not_found: 0, unknown: 0}), null);
  assert.equal(reply({state: "observed", requests: 3, not_found: 1, unknown: 1}), "返信記録なし 1|確認できない 1");
  assert.equal(reply({state: "observed", requests: 3, not_found: 0, unknown: 1}), "確認できない 1");
  assert.equal(reply({state: "partial", requests: 1, not_found: 0, unknown: 0}), "依頼 判定中");
  assert.equal(reply({state: "partial", requests: 2, not_found: 1, unknown: 0}), "返信記録なし 1+");
  assert.equal(reply({state: "failed", requests: null}), "依頼 取得失敗"); assert.equal(reply({state: "synthetic_new", requests: 0}), "依頼 取得失敗");
  run("state.patients = [{project_id: 3, heading: '合成 三', message_count: 1, replies: {state: 'partial', requests: 0}, open_signals: {state: 'confirmed', count: 0}}]; state.openPatient = null; patientList()");
  assert.match(content(byId("patients")), /依頼 判定中/);
  // Summary states: attention and unknown are warnings next to pending/failed, on the row and in the detail.
  const summary = (value, label, detailed) => {const node = find(run("post")({message_id: 20, body_state: "full", body_complete: true, body_text: "合成", summary_state: value, summary_state_label: label}, detailed), node => node.textContent === label); return node && node.className;};
  assert.equal(summary("attention", "要約 要確認"), "chip chip-warn"); assert.equal(summary("unknown", "要約 状況不明", true), "chip chip-warn");
  assert.equal(summary("pending", "要約 処理待ち"), "chip chip-muted"); assert.equal(summary("failed", "要約 作成失敗", true), "chip chip-warn");
  // Attachment chip: OCR failed / unprocessed turn it amber; unreadable OCR settings stay off the row.
  const files = (groups, ocr) => {const node = run("attachmentChip")(groups, ocr); return node && `${node.className}|${node.textContent}`;};
  assert.equal(files([{state: "downloaded", count: 2}], [{state: "failed", count: 1}, {state: "unprocessed", count: 1}]), "chip chip-warn|添付 2件（OCR失敗 1・OCR未作成 1）");
  assert.equal(files([{state: "downloaded", count: 1}], [{state: "complete", count: 1}]), "chip chip-muted|添付 1件");
  assert.equal(files([{state: "downloaded", count: 2}], [{state: "complete", count: 1, tables_unrecovered: 1}, {state: "empty", count: 1, tables_unrecovered: 2}]), "chip chip-warn|添付 2件（読み取れなかった表 3）");
  assert.equal(files([{state: "downloaded", count: 1}], null), "chip chip-muted|添付 1件");
  assert.equal(files([{state: "downloaded", count: 1}]), "chip chip-muted|添付 1件");
  assert.equal(files([{state: "downloaded", count: 2}], [{state: "unknown", count: 2}]), "chip chip-muted|添付 2件", "unreadable settings are not an OCR failure");
  const unknownOcr = content(run("attachmentEntry")({attachment_id: 30, state: "downloaded", bytes: 10, ocr: {state: "unknown", reason: "config_unreadable"}}));
  assert.match(unknownOcr, /文字記録: 状態不明（設定を読み取れません）/); assert.doesNotMatch(unknownOcr, /失敗|未取得|未作成/);
  const unknownSummary = find(run("post")({message_id: 23, body_state: "full", body_complete: true, body_text: "合成", summary_state: "unknown", summary_state_label: "要約 状況不明"}), node => node.textContent === "要約 状況不明");
  assert.match(unknownSummary.title, /設定ファイルを読み取れない/);
  sandbox.api = async kind => kind === "attachments" ? {items: [], next_cursor: null} : {message: {}};
  run("state.detailRequest = 50; state.project = 101");
  await run("showMessageInfo({project_id: 101, message_id: 21, attachments_ocr: null}, 50, false)");
  assert.match(content(byId("message-info")), /OCR状態を読み取れません/);
  await run("showMessageInfo({project_id: 101, message_id: 22, attachments_ocr: []}, 50, false)");
  assert.doesNotMatch(content(byId("message-info")), /OCR状態/);
  // 7. 連携サマリー: the four states and a failed latest fetch.
  const karte = value => content(run("karteCard")(value));
  assert.match(karte({state: "present", comment: "合成の連携コメント", updated_at: "2026-11-01", updater_profession: "看護師"}), /あり[\s\S]*合成の連携コメント[\s\S]*MCS の更新 2026-11-01 · 更新した職種 看護師/);
  assert.match(karte({state: "present", comment: "合成", failed_at: 1793491200}), /前回取得した内容を表示しています/);
  assert.match(karte({state: "not_fetched"}), /未取得[\s\S]*まだ取得していません/);
  assert.match(karte({state: "failed", failed_at: 1793491200}), /取得失敗[\s\S]*一度も取得できていません/);
  assert.match(karte({state: "empty"}), /空（MCS に記載がありません）[\s\S]*空でした/);
  // A stored summary that cannot be confirmed for the current karte shows nothing, and a failed latest fetch
  // never claims the previous content is shown.
  const unconfirmed = karte({state: "unknown", comment: null, failed_at: 1793491200});
  assert.match(unconfirmed, /未確認[\s\S]*確認できないため、表示できる内容はありません[\s\S]*最新の取得に失敗しました/);
  assert.doesNotMatch(unconfirmed, /前回取得した内容/);
  assert.match(karte({state: "empty", failed_at: 1793491200}), /空でした[\s\S]*前回取得した内容を表示しています/);
  assert.match(karte(null), /取得できませんでした/);
  // 9. Search: source and page, notes, empty, 続きを検索, unavailable.
  run("state.project = 101; state.query = '合成'; state.panel = ''");
  const pages = [{state: "searched", title: "検索結果", head: [], items: [{source: "chat", text: "合成の本文", message_id: 1}, {source: "ocr", page: 2, text: "合成のOCR", message_id: 2}], notes: ["添付の一部は未処理です。"], next_cursor: "c1", range_complete: false},
    {state: "searched", items: [{source: "ocr", page: null, text: "合成の続き", message_id: 3}], notes: [], next_cursor: null, range_complete: true}];
  const cursors = [], senderCalls = [];
  const posts = [{items: [{message_id: 8, body_state: "full", body_complete: true, body_text: "合成の送信者の投稿", sender_name: "合成 太郎"}], next_cursor: "s1"},
    {items: [{message_id: 9, body_state: "full", body_complete: true, body_text: "合成の送信者の古い投稿", sender_name: "合成 太郎"}], next_cursor: null}];
  sandbox.api = async (kind, params) => {if (kind === "senders") {assert.equal(params.q, "合成"); senderCalls.push(params.cursor); return posts.shift();} assert.equal(kind, "sources"); cursors.push(params.cursor); return pages.shift();};
  await run("loadSearch()");
  let view = content(byId("panel-view"));
  assert.match(view, /合成の本文[\s\S]*本文[\s\S]*合成のOCR[\s\S]*添付OCR 2ページ/); assert.match(view, /添付の一部は未処理です/);
  assert.equal(run("state.search.more").hidden, false);
  assert.match(run("state.search.total").textContent, /2件表示（続きあり）/);
  await run("state.search.more.onclick()");
  assert.equal(cursors.join("|"), "|c1"); view = content(byId("panel-view"));
  assert.match(run("state.search.total").textContent, /3件表示/);
  assert.doesNotMatch(run("state.search.total").textContent, /続きあり/);
  const hit = run("searchItem")({source: "ocr", page: 3, message_id: 22, byline: "合成 薬剤師", excerpt: ["合成の前", "<照合>", "合成の後"], original_available: false});
  assert.equal(hit.querySelector("mark").textContent, "<照合>");
  assert.match(content(hit), /合成 薬剤師[\s\S]*合成の前[\s\S]*合成の後[\s\S]*添付OCR 3ページ[\s\S]*原本ファイルはローカル未保存/);
  const source = {source: "attachment_ocr", page: 2, artifact_id: 71, message_id: 22,
    source_span: [2, 5], excerpt: ["🙂前", "Ａ Ｂ", "後"]};
  const ocrHit = run("searchItem")(source);
  assert.match(content(ocrHit), /添付OCR 2ページ[\s\S]*添付を開く/);
  assert.doesNotMatch(content(ocrHit), /本文/);
  const raw = "🙂前Ａ\nＢ後";
  const target = new Element("p");
  target.textContent = raw;
  const mark = run("searchMark")(target, source);
  assert.equal(mark.textContent, "Ａ\nＢ");
  assert.equal(target.children.map(part => part.textContent).join(""), raw);
  for (const source_span of [null, {}, [1, 3], [-1, 2], [0, 7], [2, 5, 6]]) {
    const untouched = new Element("p");
    untouched.textContent = raw;
    assert.equal(run("searchMark")(untouched, {...source, source_span}), null);
    assert.equal(untouched.children.length, 0);
  }
  target.textContent = "🙂前Ａ\nＣ後";
  assert.equal(run("searchMark")(target, source), null);
  assert.match(view, /合成のOCR[\s\S]*合成の続き\n\n添付OCR\n/); assert.equal(run("state.search.more").hidden, true);
  // Sender matches come from api/senders, with their own 続きを表示.
  const senders = find(byId("panel-view"), node => node.className === "sender-matches");
  assert.match(content(senders), /投稿者名が一致する投稿[\s\S]*合成の送信者の投稿/);
  const senderMore = find(senders, node => node.textContent === "続きを表示");
  assert.equal(senderMore.hidden, false);
  await senderMore.onclick();
  assert.match(content(senders), /合成の送信者の投稿[\s\S]*合成の送信者の古い投稿/); assert.equal(senderMore.hidden, true);
  assert.equal(senderCalls.join("|"), "|s1", "senders pages on its own cursor, not on 続きを検索");
  // First results are usable in either order. Retry only the failed reader, without losing hits or focus.
  for (const slow of ["sources", "senders"]) {
    const fast = slow === "sources" ? "senders" : "sources";
    const seen = [], reply = kind => kind === "sources" ? {state: "searched", items: [{text: "合成の先行本文"}]}
      : {items: [{...row, body_text: "合成の先行投稿者"}]};
    let fail;
    sandbox.api = async kind => {
      seen.push(kind);
      if (kind === slow && seen.length <= 2) return new Promise((resolve, reject) => {fail = reject;});
      return reply(kind);
    };
    const both = run("loadSearch()");
    await new Promise(setImmediate);
    const search = run("state.search"), ready = () => fast === "sources" ? search.list.firstElementChild : search.senders;
    const first = ready();
    assert.ok(first);
    assert.match(content(first), fast === "sources" ? /先行本文/ : /先行投稿者/);
    assert.match(content(search.box), slow === "sources" ? /本文・添付を検索中/ : /投稿者名を検索中/);
    fail(new Error("合成の一時エラー"));
    await both;
    assert.equal(first, ready());
    assert.match(content(search.box), /合成の一時エラー/);
    const retry = find(search.box, node => node.textContent === "もう一度読み込む");
    await retry.onclick();
    assert.deepEqual(seen, ["sources", "senders", slow]);
    assert.equal(first, ready());
    assert.doesNotMatch(content(search.box), /合成の一時エラー/);
    assert.match(content(search.box), /先行本文[\s\S]*先行投稿者/);
    assert.equal(search.box.contains(document.activeElement), true);
  }
  // The previous search can still be in flight after a new submit, and after the linked room changes.
  {
    let finish;
    sandbox.api = async kind => kind === "senders" ? new Promise(resolve => {finish = resolve;})
      : {state: "searched", items: [{text: "合成の旧本文"}]};
    const old = run("loadSearch()");
    await new Promise(setImmediate);
    assert.match(content(byId("panel-view")), /合成の旧本文/);
    sandbox.api = async kind => kind === "senders" ? {items: []} : {state: "searched", items: [{text: "合成の新本文"}]};
    await run("loadSearch()");
    finish({items: [{...row, body_text: "合成の旧投稿者"}]});
    await old;
    assert.match(content(byId("panel-view")), /合成の新本文/);
    assert.doesNotMatch(content(byId("panel-view")), /合成の旧/);
    sandbox.api = async kind => kind === "senders" ? {project_ids: [101, 102], items: [{...row, body_text: "別の部屋の投稿"}]}
      : {state: "searched", items: [{project_id: 103, text: "別の部屋の本文"}]};
    await run("loadSearch()");
    assert.doesNotMatch(content(byId("panel-view")), /別の部屋/);
    assert.match(content(byId("panel-view")), /本文・添付を検索できません/);
    assert.match(content(byId("panel-view")), /投稿者名での検索はできません/);
  }
  // A source page may land while the sender list is loading. Keep each
  // cursor independent and the focused sender row under the same screen point.
  {
    const deferred = {}, reads = [], area = run("scroller()");
    const style = sandbox.getComputedStyle, bounds = area.getBoundingClientRect;
    sandbox.getComputedStyle = () => ({overflowY: "auto", scrollPaddingTop: "0px"});
    area.getBoundingClientRect = () => ({top: 0});
    sandbox.api = async (kind, {cursor}) => {
      if (!cursor) return kind === "senders" ? {items: [row], next_cursor: "authors"}
        : {state: "searched", items: [{text: "合成の初回"}], next_cursor: "hits"};
      reads.push(cursor);
      return new Promise((resolve, reject) => {deferred[kind] = {resolve, reject};});
    };
    await run("loadSearch()");
    const {more, list, senders, feedback} = run("state.search");
    const sender = find(senders, node => node.textContent === "続きを表示");
    senders.getBoundingClientRect = sender.getBoundingClientRect = () => ({top: 85 * list.children.length - area.scrollTop});
    const hitPage = more.onclick();
    await more.onclick();
    assert.equal(more.getAttribute("aria-disabled"), "true");
    const authorPage = sender.onclick();
    assert.deepEqual(reads, ["hits", "authors"]);
    const position = sender.getBoundingClientRect().top;
    deferred.sources.resolve({state: "searched", items: [{text: "合成の次の結果"}], next_cursor: "last"});
    await hitPage;
    assert.equal(document.activeElement, sender);
    assert.equal(sender.getBoundingClientRect().top, position);
    deferred.senders.resolve({items: [{...row, message_id: 12}], next_cursor: null});
    await authorPage;
    assert.equal(sender.hidden, true);
    assert.equal(document.activeElement, senders.children[1].lastElementChild);
    const fail = more.onclick();
    deferred.sources.reject(new Error("合成の切断"));
    await fail;
    assert.equal(document.activeElement, more);
    assert.equal(more.getAttribute("aria-disabled"), null);
    assert.match(content(feedback), /続きを検索できませんでした/);
    const another = more.onclick();
    list.firstElementChild.focus();
    deferred.sources.resolve({state: "searched", items: [{text: "合成の末尾"}], next_cursor: null});
    await another;
    assert.equal(document.activeElement, list.firstElementChild);
    assert.equal(list.children.length, 3);
    assert.deepEqual(reads.slice(-2), ["last", "last"]);
    assert.equal(feedback.children.length, 0);
    area.getBoundingClientRect = bounds;
    sandbox.getComputedStyle = style;
  }
  // Notes of every range searched so far: a running skipped total, the latest notes, earlier notes kept.
  const ranged = [{state: "searched", items: [], notes: ["まだ調べていない範囲があります。「続きを検索」で進めます。", "合成の前の範囲の注記"], skipped: {ocr_pending: 2, body_unavailable: 1, unclassified: 0}, next_cursor: "r1", range_complete: false},
    {state: "searched", items: [], notes: ["まだ調べていない範囲があります。「続きを検索」で進めます。"], skipped: {ocr_pending: 1, body_unavailable: null, unclassified: 3}, next_cursor: "r2", range_complete: false},
    {state: "searched", items: [], notes: ["合成の最後の注記"], skipped: null, next_cursor: null, range_complete: true}];
  sandbox.api = async kind => kind === "senders" ? {items: [], next_cursor: null} : ranged.shift();
  await run("loadSearch()");
  await run("state.search.more.onclick()");
  let notes = texts(run("state.search.notes").children);
  assert.match(notes, /ここまでの範囲で: OCR未完了 3件 \/ 本文未取得 1件（件数の報告がない範囲を除く） \/ 未分類 3件(\||$)/);
  assert.match(notes, /合成の前の範囲の注記/); assert.equal((notes.match(/まだ調べていない範囲/g) || []).length, 1);
  await run("state.search.more.onclick()");
  notes = texts(run("state.search.notes").children);
  assert.match(notes, /件数の報告がない範囲を除く/); assert.match(notes, /合成の最後の注記[\s\S]*合成の前の範囲の注記/);
  assert.doesNotMatch(notes, /以上/, "an unreported count is excluded, not a lower bound");
  // OCR not examined (settings unreadable): null in every range never reads as 「OCR未完了 0件」.
  const unexamined = [{state: "searched", items: [], notes: ["合成のOCR未確認の注記"], skipped: {ocr_pending: null, body_unavailable: 0, unclassified: 0}, next_cursor: null, range_complete: true}];
  sandbox.api = async kind => kind === "senders" ? {items: [], next_cursor: null} : unexamined.shift();
  await run("loadSearch()");
  notes = texts(run("state.search.notes").children);
  assert.match(run("state.search.scopeLabel").textContent, /添付の文字は未検索/);
  assert.match(notes, /ここまでの範囲で: 本文未取得 0件 \/ 未分類 0件(\||$)/); assert.doesNotMatch(notes, /OCR未完了/);
  assert.doesNotMatch(notes, /まだ調べていない範囲/, "only the latest range says a range is left");
  // A query with no sender word skips the block; other failures say so.
  sandbox.api = async kind => {if (kind === "senders") throw Object.assign(new Error("x"), {code: "bad_request"}); return {state: "searched", items: [], notes: [], next_cursor: null};};
  await run("loadSearch()");
  assert.equal(find(byId("panel-view"), node => node.className === "sender-matches"), null); assert.doesNotMatch(content(byId("panel-view")), /投稿者名での検索/);
  // 0 hits with a cursor, then hits: the empty line says "so far" and goes away when an item arrives.
  const later = [{state: "searched", items: [], notes: [], next_cursor: "c2", range_complete: false, empty: "合成の一致なし"},
    {state: "searched", items: [{source: "chat", text: "合成の後の一致", message_id: 4}], notes: [], next_cursor: null, range_complete: true}];
  sandbox.api = async kind => kind === "senders" ? {items: [], next_cursor: null} : later.shift();
  await run("loadSearch()");
  assert.match(content(byId("panel-view")), /ここまでに検索した範囲では見つかりませんでした/);
  assert.equal(find(byId("panel-view"), node => node.className === "sender-matches"), null);
  await run("state.search.more.onclick()");
  view = content(byId("panel-view"));
  assert.match(view, /合成の後の一致/); assert.doesNotMatch(view, /見つかりませんでした|合成の一致なし/); assert.equal(run("state.search.empty").hidden, true);
  sandbox.api = async kind => kind === "senders" ? {items: [], next_cursor: null} : {state: "searched", items: [], notes: [], next_cursor: null, range_complete: true, empty: "合成の一致なし。"};
  await run("loadSearch()");
  assert.match(content(byId("panel-view")), /合成の一致なし。見つからないことは、記録がないことを意味しません。/);
  sandbox.api = async kind => {if (kind === "senders") throw Object.assign(new Error("x"), {code: "cursor_scope_or_generation_changed"}); return {state: "searched", items: [], notes: [], next_cursor: null};};
  await run("loadSearch()");
  assert.match(content(byId("panel-view")), /投稿者名での検索はできませんでした/);
  // One lost connection fails both reads: one notice, one button that repeats both.
  sandbox.api = async () => {throw Object.assign(new Error("通信できませんでした。合成"), {code: "connection_failed"});};
  await run("loadSearch()");
  const lost = find(byId("panel-view"), node => node.className === "read-problem");
  assert.equal(findAll(byId("panel-view"), node => node.className === "read-problem").length, 1);
  assert.equal(content(lost).trim(), "検索できませんでした。\n通信できませんでした。合成\nもう一度読み込む");
  const retried = [];
  sandbox.api = async kind => {
    retried.push(kind);
    return kind === "senders" ? {items: [], next_cursor: null} : {state: "searched", items: [], notes: [], next_cursor: null, range_complete: true, empty: "合成の一致なし。"};
  };
  await lost.querySelector("button").onclick();
  assert.ok(retried.includes("senders"), "the retry reads the sender matches again");
  assert.ok(retried.includes("sources"), "and the matching posts again");
  assert.equal(findAll(byId("panel-view"), node => node.className === "read-problem").length, 0, "the one button repeated both reads");
  assert.match(content(byId("panel-view")), /合成の一致なし。/);
  // Punctuation is a search word: it is searched, not refused.
  run("state.query = '、。'");
  sandbox.api = async (kind, params) => {assert.equal(params.q, "、。"); return kind === "senders" ? {items: [], next_cursor: null} : {state: "searched", items: [], notes: [], next_cursor: null, range_complete: true, empty: "合成の一致なし。"};};
  await run("loadSearch()");
  assert.match(content(byId("panel-view")), /合成の一致なし。/); assert.doesNotMatch(content(byId("panel-view")), /語句を入れてください/);
  run("state.query = '合成'");
  sandbox.api = async kind => kind === "senders" ? {items: [], next_cursor: null} : {state: "unavailable", items: [], notes: [], empty: "合成の検索していない理由"};
  await run("loadSearch()");
  assert.match(content(byId("panel-view")), /合成の検索していない理由/);
  assert.equal(run("errorTexts.bad_search_filter").includes("検索の条件"), true);
  assert.equal(run("errorTexts.search_cursor_invalid").includes("もう一度検索"), true);
  assert.equal(run("errorTexts.config_unreadable"), "設定を読み取れないため表示できません。");
  sandbox.api = realApi;
  sandbox.fetch = async () => ({ok: false, json: async () => ({error: "bad_request"})});
  await assert.rejects(run("api")("senders"), error => error.code === "bad_request");
  sandbox.fetch = () => new Promise(() => {});
  assert.match(run("errorTexts.search_query_empty"), /語句[\s\S]*資料: 分類: 開始: 終了:/);
  // 8. MCS登録データ: separate record, states, compact rows and 他N件.
  const registered = data => content(run("renderRegistered")(data));
  assert.match(registered({state: "unavailable", collection_enabled: true}), /チャットの投稿とは別の記録[\s\S]*読み取れません/);
  assert.match(registered({state: "not_linked", collection_enabled: false, datasets: []}), /収集は設定で無効[\s\S]*取得していません/);
  const unreadable = registered({state: "not_linked", collection_enabled: null, config_state: "unreadable", datasets: []});
  assert.match(unreadable, /設定を読み取れません/); assert.doesNotMatch(unreadable, /無効/);
  const missing = registered({state: "not_linked", collection_enabled: false, collection_reason: "config_missing", config_state: "missing", datasets: []});
  assert.match(missing, /設定ファイルがないため、登録データは収集していません/); assert.doesNotMatch(missing, /無効/);
  const pending = run("renderRegistered")({state: "listed", collection_enabled: true, datasets: [
    {dataset: "observation_values", label: "観測値", state: "complete", state_label: "取得済み", item: {name: "合成値A", unit: "mg"}, rows: [{issued_at: "2026-01-01", scalar: 1}], rows_total: 1},
    {dataset: "observation_values", label: "観測値", state: "unknown", state_label: "未取得・未確認", item: {name: "合成値B", unit: "mmHg", reference: {upper_reference_limit_scalar: 9}}, rows: [], rows_total: 0},
    {dataset: "observation_values", label: "観測値", state: "unknown", state_label: "未取得・未確認", item: {name: "合成値C", unit: null, reference: {}}, rows: [], rows_total: 0}]});
  const pendingText = content(pending);
  assert.match(pendingText, /観測値（未取得の項目）[\s\S]*未取得 2項目[\s\S]*合成値B[\s\S]*mmHg[\s\S]*〜9[\s\S]*未取得[\s\S]*合成値C[\s\S]*未取得/);
  assert.equal(find(pending, node => node.className === "cards").children.length, 2, "unfetched items share one card");
  const values = run("registeredCard")({dataset: "observation_values", label: "観測値", state: "complete", state_label: "取得済み", item: {name: "合成値", unit: "mmHg"}, rows: [
    {issued_at: "2026-01-02", max: 102, min: 60, left: 0, right: null}, {issued_at: "2026-01-01", max: 100, min: 62, left: null, right: 35}]});
  assert.equal(values.querySelector("table")["aria-label"], "観測値　合成値 mmHg");
  const headings = values.querySelector("thead").querySelectorAll("th");
  assert.equal(headings.length, 5);
  assert.ok(headings.every(cell => cell.scope === "col" && cell.getAttribute("role") === "columnheader"));
  const instant = "2026-12-05T12:13:14.078+09:00";
  const datesFor = times => run("registeredDates")(times.map(issued_at => ({issued_at})));
  const shared = datesFor([instant, "2026-11-03T03:00:00+09:00"]);
  assert.equal(shared.zone, "+09:00");
  assert.equal(shared.dates[0].dateTime, instant);
  assert.equal(shared.dates[0].textContent, "2026-12-05 12:13:14.078");
  const mixed = datesFor([instant, "2026-12-05T01:02Z", "2026-12-05T08:00", "合成の日時", null]);
  assert.equal(mixed.zone, "");
  assert.equal(mixed.dates[0].textContent, "2026-12-05 12:13:14.078 +09:00");
  assert.equal(mixed.dates[1].textContent, "2026-12-05 01:02 Z");
  assert.equal(mixed.dates[2].textContent, "2026-12-05 08:00");
  assert.equal(mixed.dates[3], "合成の日時");
  assert.equal(mixed.dates[4], "日付未記録");
  const dates = values.querySelector("tbody").querySelectorAll("th");
  assert.equal(dates.length, 2);
  assert.ok(dates.every(cell => cell.scope === "row" && cell.getAttribute("role") === "rowheader"));
  const first = values.querySelector("tbody").firstElementChild;
  assert.equal(first.children[3].textContent, "0");
  assert.equal(first.children[4].textContent, "—");
  assert.equal(first.children[4]["aria-label"], "表示できる値なし");
  assert.equal(first.children[1].firstElementChild.textContent, "最高");
  const listed = run("renderRegistered")({state: "listed", collection_enabled: true, datasets: [
    {dataset: "medication_periods", label: "合成の服薬期間", state: "complete", state_label: "取得済み", rows: [{begin_date: "2026-01-01", end_date: null, medicines: ["合成薬A"]}], rows_total: 3},
    {dataset: "observation_values", label: "合成の測定値", state: "failed", state_label: "取得失敗", reason: "http_error", rows: [], rows_total: 0},
    {dataset: "observation_items", label: "合成の項目", state: "unknown", state_label: "未確認", reason: "synthetic_new_reason", rows: [], rows_total: 0}]});
  const listedText = content(listed);
  const chooser = listed.querySelector("select"); chooser.value = "1"; chooser.onchange();
  assert.equal(chooser.closest("form").querySelector("button").disabled, false);
  chooser.closest("form").onsubmit({preventDefault() {}});
  assert.equal(document.activeElement.textContent, "合成の測定値");
  assert.match(listedText, /合成の服薬期間[\s\S]*取得済み[\s\S]*開始[\s\S]*2026-01-01[\s\S]*未記録[\s\S]*合成薬A[\s\S]*他2件（先頭 1 件を表示）/);
  assert.match(listedText, /合成の測定値[\s\S]*取得失敗[\s\S]*行を表示できません（取得失敗）/);
  assert.ok(find(listed, node => node.tagName === "table"));
  assert.match(listedText, /理由: MCS がエラーを返しました/); assert.match(listedText, /理由: 理由を判別できません/);
  assert.doesNotMatch(listedText, /http_error|synthetic_new_reason|理由コード/);
  // 10. The open patient is remembered by #project=N and found even off the first page.
  sandbox.location.hash = "#project=205";
  run("state.patients = [{project_id: 1}]");
  sandbox.api = async (kind, params) => {assert.equal(params.q, "205"); return {items: [{project_id: 2050}, {project_id: 205, heading: "合成"}]};};
  assert.equal((await run("rememberedPatient()")).project_id, 205);
  sandbox.location.hash = "#other";
  assert.equal(await run("rememberedPatient()"), null);
  sandbox.location.hash = "";
  run("state.patients = [{project_id: 1, heading: '合成 一', message_count: 1}]; state.project = 205; state.openPatient = {project_id: 205, heading: '合成 二', message_count: 2}; patientList()");
  const listRows = byId("patients").children;
  assert.equal(listRows[0].className, "patient selected"); assert.match(content(listRows[0]), /合成 二/); assert.equal(listRows.length, 2);
  // 記録の状態 lists each flag, including the ones not fetched.
  const lines = texts(run("flagLines")({mention_self: {value: null, state: "self_unknown"}, pinned: {value: null, state: "not_fetched"}, bookmarked: {value: false, state: "observed"}}));
  assert.equal(lines, "@自分宛て: 自分のアカウントを特定できません|ピン留め: 未取得|ブックマーク: なし");
  assert.equal(texts(run("flagLines")({})), "@自分宛て: 状態不明|ピン留め: 状態不明|ブックマーク: 状態不明");
}

async function checkPatientRoomShortcut() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const previous = {api: sandbox.api, loadPatientContext: sandbox.loadPatientContext, loadSideStatus: sandbox.loadSideStatus,
    loadCounts: sandbox.loadCounts, refreshNavBadges: sandbox.refreshNavBadges};
  const calls = [], paired = {project_id: 11, project_ids: [11, 22]};
  const person = {...paired, patient_id: 8, link_kind: "patient_room", name: "合成 氏名"};
  const verified = {patient: {patient_id: 8}, mcs: {...paired, kind: "patient_room"},
    timeline: {...paired, items: [], next_cursor: "second"}};
  const listed = {items: [{...paired, heading: "合成 連携済み", message_count: 10}], next_cursor: null};
  const open = () => run("openPatientRoom")(8, person);
  try {
    run('hc.enabled = true; hc.mode = "patients"; hc.patientView = "unified"; hc.scope = "all"; hc.patient = null; state.project = null');
    for (const name of ["loadPatientContext", "loadSideStatus", "loadCounts", "refreshNavBadges"]) sandbox[name] = async () => {};
    let nextList, nextPage;
    sandbox.api = async (kind, params) => {
      calls.push([kind, params]);
      if (kind === "patients") return new Promise(resolve => {nextList = resolve;});
      if (kind === "hc/sheet-timeline") return new Promise(resolve => {nextPage = resolve;});
      if (kind === "timeline") return {...(params.project === 11 ? paired : {project_id: 33}), items: [], next_cursor: null};
      throw new Error("unexpected request " + kind);
    };
    byId("patient-filter").value = ""; byId("patient-station").value = "";
    byId("patient-search").value = "";
    run("renderHcPatients")([person], true, "");
    assert.equal(byId("patients").querySelector(".patient-room"), null);
    assert.match(content(byId("patients").querySelector(".hc-patient")), /患者情報/);
    assert.deepEqual(calls, [], "rendering a patient never requests their posts");
    const pending = open();
    assert.deepEqual(calls.map(([kind]) => kind).sort(), ["hc/sheet-timeline", "patients"]);
    const args = calls.find(([key]) => key === "hc/sheet-timeline")[1];
    assert.deepEqual([args.patient, args.project, args.shortcut], [8, 11, 1]);
    nextPage(verified);
    await new Promise(setImmediate);
    assert.equal(run("state.project"), null);
    assert.equal(run('hashParams().has("project")'), false, "reloading while verifying must not bypass the link check");
    nextList(listed); await pending;
    assert.equal(run("state.project"), 11);
    // A patient shortcut never becomes a bare room link: the hash keeps pointing at the
    // patient so a reload verifies the room's association again instead of bypassing it.
    assert.equal(run('hashParams().has("project")'), false, "a verified patient shortcut stays off the room link");
    assert.equal(run('hashParams().get("patient")'), "8", "the shortcut link re-verifies through the patient");
    assert.equal(calls.length, 2, "no extra first page after joint verification");
    await byId("older").onclick();
    assert.equal(calls[2][0], "timeline");
    assert.equal(calls[2][1].cursor, "second", "a supplied first page is consumed exactly once");

    for (const changed of [{...verified, patient: {patient_id: 9}}, {...verified, mcs: {project_id: null}},
      {...verified, mcs: {...verified.mcs, kind: "facility_group"}}, {...verified, timeline: {project_id: 11, items: []}},
      {...verified, timeline: {...paired, items: [{project_id: 33}]}}]) {
      const invalid = open();
      nextList(listed); nextPage(changed); await invalid;
      assert.equal(run("state.project"), null);
      assert.equal(run('hashParams().has("project")'), false);
      assert.match(content(byId("timeline-status")), /患者一覧で選び直す/);
      assert.doesNotMatch(content(byId("patient-name")), /連携済み/);
    }
    const stale = open();
    nextList(listed); await new Promise(setImmediate);
    const finish = nextPage;
    const replacement = run("openMcs(33)");
    nextList({items: [{project_id: 33, heading: "合成 次の患者", message_count: 1}], next_cursor: null});
    await replacement; finish(verified); await stale;
    assert.equal(run("state.project"), 33, "late link confirmation never reopens the previous patient");
    assert.match(content(byId("patient-name")), /次の患者/);
  } finally {Object.assign(sandbox, previous);}
}

// An MCS room confirmed on its information screen reads its first page together with the room lookup.
async function checkInfoRoomFirstPage() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const previous = {api: sandbox.api, loadPatientContext: sandbox.loadPatientContext, loadSideStatus: sandbox.loadSideStatus,
    loadCounts: sandbox.loadCounts, refreshNavBadges: sandbox.refreshNavBadges};
  const room = {project_id: 44, heading: "合成 情報の部屋", message_count: 3};
  try {
    run('hc.enabled = true; hc.mode = "patients"; hc.patientView = "unified"; hc.scope = "all"; hc.patient = null; state.project = null; state.patients = []');
    for (const name of ["loadPatientContext", "loadSideStatus", "loadCounts", "refreshNavBadges"]) sandbox[name] = async () => {};
    for (const [label, page, expectTimeline] of [
      ["first page reused", {project_id: 44, items: [], next_cursor: null}, 1],
      ["failed early read retried", new Error("合成の取得失敗"), 2],
      ["other room ignored", {project_id: 55, items: [], next_cursor: null}, 2]]) {
      const calls = [];
      let nextList;
      sandbox.api = async (kind, params) => {
        calls.push(kind);
        if (kind === "patients") return new Promise(resolve => {nextList = resolve;});
        if (kind === "timeline") {
          if (calls.filter(k => k === "timeline").length === 1) {
            if (page instanceof Error) throw page;
            return page;
          }
          return {project_id: 44, items: [], next_cursor: null};
        }
        throw new Error("unexpected request " + kind);
      };
      run("state.project = null; state.patients = []");
      const request = run("state.patientRequest");
      const pending = run("openRoomTarget")(44, {info: room, current: () => request === run("state.patientRequest") && !run("state.project")});
      assert.deepEqual(calls.slice().sort(), ["patients", "timeline"], label + ": both reads start together");
      nextList({items: [room], next_cursor: null});
      await pending;
      await new Promise(setImmediate);
      assert.equal(run("state.project"), 44, label);
      assert.equal(calls.filter(k => k === "timeline").length, expectTimeline, label);
    }
    {
      // The patient opens at once while the first page is still on its way.
      let nextList, nextPage;
      const calls = [];
      sandbox.api = async kind => {
        calls.push(kind);
        if (kind === "patients") return new Promise(resolve => {nextList = resolve;});
        return new Promise(resolve => {nextPage = resolve;});
      };
      run("state.project = null; state.patients = []");
      const pending = run("openRoomTarget")(44, {info: room, current: () => !run("state.project")});
      nextList({items: [room], next_cursor: null});
      await pending;
      assert.equal(run("state.project"), 44, "a slow first page never holds back the patient screen");
      nextPage({project_id: 44, items: [], next_cursor: null});
      await new Promise(setImmediate);
      assert.deepEqual(calls.filter(k => k === "timeline"), ["timeline"], "the early page is still used");
    }
    // A room that changed while the information screen was open is not shown.
    const calls = [];
    let nextList;
    sandbox.api = async kind => {
      calls.push(kind);
      if (kind === "patients") return new Promise(resolve => {nextList = resolve;});
      return {project_id: 44, items: [], next_cursor: null};
    };
    run("state.project = null; state.patients = []");
    const pending = run("openRoomTarget")(44, {info: room, current: () => !run("state.project")});
    nextList({items: [{...room, project_ids: [44, 66]}], next_cursor: null});
    await pending;
    assert.equal(run("state.project"), null);
    assert.match(content(byId("timeline-status")), /患者一覧で選び直す/);
  } finally {Object.assign(sandbox, previous);}
}

async function checkOpenMcsPatientSelection() {
  await checkIncrementalSearch();
  await checkPatientRoomShortcut();
  await checkInfoRoomFirstPage();
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const p11 = {project_id: 11, heading: "合成 十一", message_count: 1}, p22 = {project_id: 22, heading: "合成 二十二", message_count: 1}, p33 = {project_id: 33, heading: "合成 三十三", message_count: 1};
  const shortcut = ({patient, project, shortcut}) => {
    assert.equal(shortcut, 1);
    assert.equal(patient, project + 100);
    return {patient: {patient_id: patient}, mcs: {project_id: project, kind: "patient_room"},
      timeline: {project_id: project, items: [], next_cursor: null}};
  };
  run("hc.enabled = true; hc.meta = {qualifications: {}, roles: {}, visit_kinds: {}}; state.project = 11; state.openPatient = null", sandbox);
  run("loadMain = async () => {}; loadPatientContext = async () => {}; loadSideStatus = async () => {}; loadCounts = async () => {}", sandbox);
  run("state.patients = [{project_id: 22, heading: '合成 旧二十二', message_count: 1}]", sandbox);
  sandbox.api = async (kind, params) => ({items: params.q === "22" ? [] : [p11], next_cursor: null});
  await run("openMcs(22)");
  assert.equal(run("state.project", sandbox), null);
  assert.equal(byId("patient-name").textContent, "患者が見つかりません");
  assert.equal(byId("patient-meta").textContent, "ID 22");
  assert.match(byId("timeline-status").textContent, /見つかりません/);

  const cards = [p11, p22, p33].map(room => ({patient_id: room.project_id + 100, name: room.heading,
    project_id: room.project_id, link_kind: "patient_room"}));
  const card = run('mcsCard({project_id: 22, patient_name: "合成 二十二", kind: "patient_room"}, () => true, 122)');
  const secondCard = run('mcsCard({project_id: 33, patient_name: "合成 三十三", kind: "patient_room"}, () => true, 133)');
  const inside = name => button(name, "MCSの投稿・背景を開く").onclick();
  const search = byId("patient-search");
  search.value = "合成";
  let resolveRoom;
  sandbox.api = async (kind, params) => {
    if (kind === "hc/sheet-timeline") return shortcut(params);
    if (kind === "hc/participation") return {};
    if (kind === "people") return {items: cards};
    assert.equal(kind, "patients");
    if (params.q === "22") return new Promise(resolve => {resolveRoom = resolve;});
    return {items: [p33]};
  };
  await run('setMode("pharmacy")');
  assert.equal(byId("patient-name").textContent, "患者一覧");
  assert.equal(document.body.dataset.listKind, "unified");
  const firstChoice = byId("patients").querySelector(".hc-patient");
  const checking = inside(card);
  await inside(secondCard);
  assert.equal(run("state.project"), 33);
  resolveRoom({items: [p22]}); await checking;
  assert.equal(run("state.project"), 33);
  assert.equal(byId("patients").querySelector(".hc-patient"), firstChoice, "keep one scoped directory in the room");
  assert.equal(search.value, "合成");
  assert.equal(run("hc.patient"), 133);
  assert.ok(button(byId("heading-actions"), "患者情報へ戻る"));
  assert.equal(byId("more-patients").hidden, true);
  // A failed list must not hide a separately authorized exact room. A new search replaces it independently.
  let badList;
  const previous = sandbox.api;
  sandbox.api = async (kind, params) => {
    if (kind === "people") return new Promise((resolve, reject) => {badList = reject;});
    if (kind === "patients") return {items: [p22]};
    return previous(kind, params);
  };
  run("++hc.request");
  const independent = inside(card);
  badList(new Error("合成 一覧エラー"));
  await independent;
  assert.equal(run("state.project"), 22);
  assert.match(content(byId("patients")), /患者一覧を読み込めません/);
  assert.equal(byId("patient-name").textContent, p22.heading);
  sandbox.api = previous;
  await run('loadHcPatients({searchMode:"input"})');
  assert.doesNotMatch(content(byId("patients")), /一覧エラー/);
  assert.equal(run("state.project"), 22);
  // The standalone MCS reader still pages separately and pins a direct exact match.
  run('hc.enabled = false; state.lastProject = null');
  document.body.dataset.listKind = "mcs";
  const filtered = {project_id: 44, heading: "合成 旧検索", message_count: 1};
  byId("patient-search").value = "旧検索";
  sandbox.api = async () => ({items: [filtered], next_cursor: "old-search-page"});
  await run("loadPatients()");
  assert.match(content(byId("patients")), /旧検索/);
  sandbox.api = async (kind, params) => {
    if (kind === "hc/sheet-timeline") return shortcut(params);
    if (kind === "brief") return {sections: []};
    if (kind === "hc/patients") return {items: []};
    if (params.q === "22" && !params.cursor) return {items: [], next_cursor: "next"};
    if (params.q === "22" && params.cursor === "next") return {items: [{...p22, heading: "合成 新二十二"}], next_cursor: null};
    assert.equal(params.q, "");
    if (!params.cursor) return {items: [p11], next_cursor: "all-patients-page"};
    assert.equal(params.cursor, "all-patients-page", "an unfiltered page uses its own cursor");
    return {items: [p33], next_cursor: null};
  };
  await run("openMcs(22)");
  assert.equal(byId("patient-search").value, "");
  assert.equal(run("state.project"), 22);
  assert.equal(run("state.openPatient.heading"), "合成 新二十二");
  assert.match(content(byId("patients")), /合成 十一/);
  assert.doesNotMatch(content(byId("patients")), /合成 旧検索/);
  assert.equal(byId("more-patients").hidden, false);
  await byId("more-patients").onclick();
  assert.match(content(byId("patients")), /合成 三十三/);
  assert.equal(byId("more-patients").hidden, true);
  assert.equal(run("state.project"), 22);

  let answer22;
  sandbox.api = async (kind, params) => {
    if (kind === "hc/sheet-timeline") return shortcut(params);
    if (kind === "brief") return {sections: []};
    if (params.q === "22") return new Promise(resolve => {answer22 = resolve;});
    if (params.q === "33") return {items: [p33], next_cursor: null};
    return {items: [], next_cursor: null};
  };
  const first = run("openMcs(22)");
  for (let i = 0; i < 20 && !answer22; i++) await Promise.resolve();
  assert.equal(typeof answer22, "function");
  const second = run("openMcs(33)");
  await second;
  assert.equal(run("state.project", sandbox), 33);
  answer22({items: [p22], next_cursor: null});
  await first;
  assert.equal(run("state.project", sandbox), 33);

  // A later search owns the sidebar and selection even if the linked lookup then fails.
  let rejectOld;
  sandbox.api = async (kind, params) => {
    if (kind === "hc/sheet-timeline") return shortcut(params);
    if (kind === "brief") return {sections: []};
    if (params.q === "22") return new Promise((resolve, reject) => {rejectOld = reject;});
    return {items: params.q ? [p33] : [p11], next_cursor: params.q ? null : "new-page"};
  };
  const stale = run("openMcs(22)");
  for (let i = 0; i < 20 && !rejectOld; i++) await Promise.resolve();
  assert.equal(typeof rejectOld, "function");
  assert.equal(byId("more-patients").hidden, true, "the sidebar opens with its linked selection");
  assert.match(content(byId("patients")), /読み込んでいます/);
  assert.equal(byId("patient-count").textContent, "");
  byId("patient-search").value = "三十三";
  byId("patient-form").onsubmit({preventDefault() {}});
  for (let i = 0; i < 20 && run("state.project") !== 33; i++) await Promise.resolve();
  assert.equal(run("state.project"), 33);
  byId("error").hidden = true;
  rejectOld(new Error("合成 旧リンクの失敗"));
  await stale;
  assert.equal(byId("error").hidden, true);
  assert.match(content(byId("patients")), /合成 三十三/);

  // The first-page request can fail while the individually authorized linked patient opens.
  let rejectList;
  sandbox.api = async (kind, params) => {
    if (kind === "hc/sheet-timeline") return shortcut(params);
    if (params.q === "") return new Promise((resolve, reject) => {rejectList = reject;});
    return {items: params.q === "22" ? [p22] : [filtered], next_cursor: params.q === "22" ? null : "old-search-page"};
  };
  byId("patient-search").value = "旧検索";
  await run("loadPatients()");
  const linked = run("openMcs(22)");
  rejectList(new Error("合成 一覧エラー"));
  await linked;
  assert.equal(run("state.project"), 22);
  assert.equal(byId("patient-name").textContent, p22.heading);
  assert.equal(byId("patient-count").textContent, "");
  assert.match(content(byId("patients")), /患者一覧を取得できません/);
  assert.match(content(byId("patients")), /合成 二十二/);
  assert.doesNotMatch(content(byId("patients")), /旧検索|該当する患者はいません/);
  assert.equal(byId("more-patients").hidden, true);

  // A newer successful search replaces both the error and cursor, even if an earlier list fails late.
  const obsolete = run("openMcs(22)");
  byId("patient-search").value = "三十三";
  sandbox.api = async (kind, params) => {
    assert.equal(params.q, "三十三"); assert.equal(params.cursor, null);
    return {items: [p33], next_cursor: null};
  };
  byId("patient-form").onsubmit({preventDefault() {}});
  for (let i = 0; i < 20 && run("state.project") !== 33; i++) await Promise.resolve();
  rejectList(new Error("合成 古い一覧エラー"));
  await obsolete;
  assert.equal(run("state.project"), 33);
  assert.equal(byId("patient-count").textContent, "1");
  assert.match(content(byId("patients")), /合成 三十三/);
  assert.doesNotMatch(content(byId("patients")), /取得できません|旧検索|一覧エラー/);
  assert.equal(byId("error").hidden, true);
  sandbox.api = async () => ({items: [], next_cursor: null});
  await run("loadPatients()");
  assert.equal(byId("patient-count").textContent, "0");
  assert.match(content(byId("patients")), /該当する患者はいません/);

  // A search can identify a single patient, but page size, sort order and
  // clearing the field must never decide between several matches.
  run("state.project = null; state.openPatient = null");
  const input = byId("patient-search");
  input.value = "合成";
  sandbox.api = async () => ({items: [p11, p22], next_cursor: null});
  await run("loadPatients()");
  assert.equal(run("state.project"), null);
  assert.match(content(byId("patients")), /合成 十一[\s\S]*合成 二十二/);
  assert.match(content(byId("timeline-status")), /MCS ID/);
  sandbox.api = async () => ({items: [p11], next_cursor: "more"});
  await run("loadPatients()");
  assert.equal(run("state.project"), null);
  assert.equal(byId("more-patients").hidden, false);
  input.value = "";
  sandbox.api = async () => ({items: [p11], next_cursor: null});
  await run("loadPatients()");
  assert.equal(run("state.project"), null, "clearing a search only restores the list");

  let finish;
  sandbox.api = async () => new Promise(resolve => {finish = () => resolve({items: [p11], next_cursor: null});});
  input.value = "十一";
  const changing = run("loadPatients()");
  input.value = "二十二";
  finish(); await changing;
  assert.equal(run("state.project"), null, "do not open a result for a field that has since changed");
  document.body.classList.add("list-open");
  const closed = run("loadPatients()");
  document.body.classList.remove("list-open");
  finish(); await closed;
  assert.equal(run("state.project"), null, "dismissing a search cancels implicit selection");
  input.value = "十一";
  sandbox.api = async () => ({items: [p11], next_cursor: null});
  await run("loadPatients()");
  assert.equal(run("state.project"), 11);

  const reads = [], counts = [];
  sandbox.loadCounts = row => {counts.push(row?.project_id || null);};
  const pair = {...p11, project_ids: [11, 22], open_signals: {state: "confirmed", count: 0}, replies: {}};
  sandbox.api = async (kind, params) => {
    if (kind === "brief") return {sections: []};
    reads.push([kind, params.focus || null, params.cursor || null]);
    if (params.cursor) return {items: [pair], next_cursor: null};
    return {items: [p33], focused: pair, next_cursor: "all-2"};
  };
  await run("openMcs(22)");
  assert.deepEqual(reads, [["patients", 22, null]]);
  assert.deepEqual(counts, [11], "use the counts on the freshly authorized row");
  assert.equal(run("state.project"), 11);
  assert.equal(run("state.patients.length"), 1);
  assert.match(content(byId("patients")), /合成 十一/);
  await byId("more-patients").onclick();
  assert.deepEqual(reads[1], ["patients", null, "all-2"]);
  assert.equal(run("state.patients.length"), 2);
  assert.equal(content(byId("patients")).match(/合成 十一/g).length, 1);
  run("selectPatient(state.patients[1])");
  assert.deepEqual(counts, [11, null], "picking a saved row later needs fresh counts");

  const list = byId("patients"), [firstButton, secondButton] = list.children;
  firstButton.click();
  assert.equal(list.firstElementChild, firstButton, "clicking a listed patient leaves the loaded pages mounted");
  assert.equal(list.lastElementChild, secondButton);
  assert.equal(firstButton.getAttribute("aria-current"), "page");
  assert.equal(secondButton.getAttribute("aria-current"), "false");
  assert.equal(run("state.project"), 33);
  assert.equal(byId("more-patients").hidden, true);
  secondButton.click();
  assert.deepEqual(list.querySelectorAll(".selected"), [secondButton]);
  assert.equal(firstButton.getAttribute("aria-current"), "false");
  assert.equal(document.activeElement, byId("patient-name"));
  await run("openMcs(22)");
  const [pinned, ordinary] = list.children;
  assert.equal(pinned.dataset.pinned, "1");
  pinned.click();
  assert.equal(list.firstElementChild, pinned);
  ordinary.click();
  assert.equal(list.children.length, 1, "leaving a pinned result removes only that extra row");
  assert.equal(list.firstElementChild, ordinary);
  assert.equal(byId("more-patients").hidden, false);
  await byId("more-patients").onclick();
  assert.equal(list.firstElementChild, ordinary);
  assert.equal(list.lastElementChild.getAttribute("aria-current"), "false");
  assert.equal(list.children.length, 2);

  for (const focused of [p33, null, {...p11, project_ids: [22, 11]}]) {
    let calls = 0;
    sandbox.api = async () => {calls++; return {items: [p11], focused, next_cursor: null};};
    await run("openMcs(22)");
    assert.equal(calls, 1);
    assert.equal(run("state.project"), null);
    assert.equal(byId("patient-name").textContent, "患者が見つかりません");
  }
}

async function checkPatientSearchSelection() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const search = byId("patient-search"), rows = byId("patients"), more = byId("more-patients");
  const patient = id => ({project_id: id, heading: `合成 患者${id}`, message_count: 1});
  const submit = () => byId("patient-form").onsubmit({preventDefault() {}});
  let answer;
  const pages = [];
  sandbox.api = async (kind, {q, cursor}) => {
    if (kind === "hc/patients") return {items: []};
    if (q === "旧検索") return {items: [patient(11), patient(22)], next_cursor: "old-page"};
    pages.push([q, cursor]);
    if (cursor) return {items: [patient(55)], next_cursor: null};
    return new Promise(resolve => {answer = resolve;});
  };
  search.value = "旧検索"; submit(); await new Promise(setImmediate);
  search.value = "新検索"; submit();
  assert.equal(rows.getAttribute("aria-busy"), "true");
  assert.match(content(byId("directory-count")), /前の一覧/);
  rows.children.find(row => content(row).includes("合成 患者22")).onclick();
  assert.equal(byId("patient-name").textContent, "合成 患者22");
  assert.equal(more.hidden, true);
  answer({items: [patient(33)], next_cursor: "new-page"}); await new Promise(setImmediate);
  assert.match(content(rows), /合成 患者33/);
  assert.doesNotMatch(content(rows), /合成 患者11|合成 患者22/);
  assert.equal(more.hidden, false);
  assert.equal(rows.getAttribute("aria-busy"), null);
  assert.equal(content(byId("directory-count")), "");
  const kept = rows.firstElementChild;
  search.value = "";  // Editing the field does not submit another search.
  more.focus();
  const page = more.onclick();
  assert.equal(more.disabled, true);
  await more.onclick();
  await page;
  assert.equal(rows.firstElementChild, kept);
  assert.match(content(document.activeElement), /合成 患者55/);
  assert.equal(document.activeElement.scrollOptions.block, "start");
  assert.deepEqual(pages, [["新検索", null], ["新検索", "new-page"]]);
  assert.match(content(rows), /合成 患者33[\s\S]*合成 患者55/);
  assert.doesNotMatch(content(rows), /合成 患者22/);
  assert.equal(byId("patient-name").textContent, "合成 患者22");
  assert.equal(more.hidden, true);

  const load = sandbox.api;
  let fail = true;
  sandbox.api = async (kind, {cursor}) => {
    if (!cursor) return {items: [patient(66)], next_cursor: "another"};
    if (fail) throw new Error("合成 続きの取得失敗");
    return {items: [patient(77)]};
  };
  await run("loadPatients()");
  more.focus();
  await more.onclick();
  assert.match(content(rows), /合成 患者66/);
  assert.match(content(byId("directory-count")), /合成 続きの取得失敗/);
  assert.equal(more.disabled, false);
  assert.match(content(more), /もう一度/);
  fail = false;
  const retry = more.onclick();
  rows.firstElementChild.focus();
  await retry;
  assert.equal(document.activeElement, rows.firstElementChild);
  assert.match(content(rows), /合成 患者66[\s\S]*合成 患者77/);
  assert.equal(content(byId("directory-count")), "");
  // A pinned patient becomes an ordinary row once their own page arrives.
  sandbox.api = async (kind, {cursor}) => cursor ? {items: [patient(22)]} : {items: [patient(88)], next_cursor: "last"};
  await run("loadPatients()");
  assert.match(content(rows.firstElementChild), /合成 患者22/);
  more.focus();
  await more.onclick();
  assert.equal(rows.children.length, 2);
  assert.match(content(rows.firstElementChild), /合成 患者88/);
  assert.match(content(document.activeElement), /合成 患者22/);

  sandbox.api = load;
  search.value = "切替前"; submit();
  run("hc.enabled = true");
  sandbox.api = async kind => kind === "people" ? {items: []} : {};
  await run('setMode("pharmacy")');
  answer({items: [patient(66)], next_cursor: "abandoned-page"}); await new Promise(setImmediate);
  assert.equal(byId("patient-name").textContent, "患者一覧");
  assert.doesNotMatch(content(rows), /合成 患者66/);
  assert.equal(more.hidden, true);
}

async function checkIncrementalSearch() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const previous = {api: sandbox.api, setTimeout: sandbox.setTimeout, clearTimeout: sandbox.clearTimeout,
    AbortController: sandbox.AbortController};
  const list = byId("patients"), patient = byId("patient-search"), post = byId("message-search");
  const before = document.body.dataset.listKind, delays = new Set(), calls = [], pending = [];
  const edit = (input, value, isComposing = false) => {
    input.value = value;
    input.oninput({isComposing});
    input.listeners.input({isComposing});
  };
  const tick = async () => {
    for (const step of [...delays]) {delays.delete(step); step();}
    await new Promise(setImmediate);
  };
  const submit = form => byId(form).onsubmit({preventDefault() {}});
  try {
    sandbox.AbortController = AbortController;
    sandbox.setTimeout = step => {delays.add(step); return step;};
    sandbox.clearTimeout = step => delays.delete(step);
    sandbox.api = async (kind, params, {signal} = {}) => {
      calls.push([kind, params.q]);
      if (params.q === "旧") return new Promise(resolve => pending.push({signal, resolve}));
      if (kind === "patients") {
        assert.equal(params.cursor, null);
        return {items: [{project_id: 101, heading: "合成 候補", message_count: 1}], next_cursor: null};
      }
      if (kind === "senders") return {items: [{message_id: 5, sender_name: "合成 職員", body_text: "合成 投稿"}]};
      return {state: "searched", items: [], notes: ["合成の範囲"], skipped: {ocr_pending: null}, range_complete: true};
    };
    document.body.dataset.listKind = "mcs";
    list.replaceChildren();
    run('stopPatientListRead(); state.project = null; state.openPatient = null; state.panel = ""; hc.scope = "all"');
    patient.focus();
    edit(patient, "ご");
    patient.listeners.compositionstart();
    edit(patient, "ごうせい", true);
    submit("patient-form");
    await tick();
    assert.deepEqual(calls, [], "starting an IME conversion also cancels the previous timer");
    patient.value = "合成";
    patient.listeners.compositionend();
    await tick();
    assert.deepEqual(calls.splice(0), [["patients", "合成"]]);
    assert.equal(run("state.project"), null, "a single live match never opens a patient");
    assert.equal(document.activeElement, patient);
    edit(patient, "旧"); await tick();
    edit(patient, "新"); edit(patient, "新規"); await tick();
    assert.deepEqual(calls.splice(0), [["patients", "旧"], ["patients", "新規"]]);
    assert.ok(pending[0].signal.aborted);
    pending.shift().resolve({items: [], next_cursor: "stale"});
    await tick();
    assert.match(content(list), /合成 候補/);
    assert.equal(byId("more-patients").hidden, true);
    edit(patient, "");
    assert.deepEqual(calls.splice(0), [["patients", ""]], "clearing restores the list immediately");
    await tick();
    edit(patient, "０１");
    byId("partial-id").checked = true;
    await byId("partial-id").onchange();
    const submitButton = new Element("button");
    submitButton.className = "search-submit";
    byId("patient-form").append(submitButton);
    byId("sidebar").classList.add("fit-viewport");
    patient.focus();
    await submit("patient-form");
    assert.equal(document.activeElement, submitButton, "explicit Search releases the keyboard inside the drawer");
    assert.equal(patient.value, "０１");
    byId("sidebar").classList.remove("fit-viewport");
    submitButton.remove();
    patient.focus();
    await tick();
    assert.equal(run("state.patientPage.partial_id"), 1);
    assert.equal(run("state.project"), null, "a partial ID cannot implicitly open even a single candidate");
    edit(patient, "");
    await tick();
    assert.equal(run("state.patientPage.partial_id"), undefined);
    assert.equal(byId("partial-id").checked, false);
    calls.splice(0);
    run("state.project = 101; startPatientReads()");
    post.focus();
    edit(post, "途"); edit(post, "途中"); post.listeners.compositionstart();
    edit(post, "変換中", true); await tick();
    assert.deepEqual(calls, []);
    post.value = "旧"; post.listeners.compositionend(); await tick();
    submit("message-form");
    assert.deepEqual(calls.splice(0), [["sources", "旧"], ["senders", "旧"]], "Enter reuses the live request");
    edit(post, "職"); edit(post, "職員"); submit("message-form"); await tick();
    assert.deepEqual(calls.splice(0), [["sources", "職員"], ["senders", "職員"]], "Enter flushes a pending search once");
    for (const {signal, resolve} of pending.splice(0)) {
      assert.ok(signal.aborted);
      resolve({items: [{text: "旧結果"}]});
    }
    await tick();
    const current = run("state.search");
    assert.equal(document.activeElement, post);
    assert.match(content(current.senders), /合成 職員/);
    assert.equal(current.empty.hidden, true, "name hits do not announce that the search was empty");
    assert.equal(current.scope.open, false);
    assert.match(current.scopeLabel.textContent, /未検索/);
    assert.doesNotMatch(content(current.box), /旧結果/);
    edit(post, "旧"); await tick();
    edit(post, "別の患者"); run("stopPatientReads(); state.project = 202"); await tick();
    assert.deepEqual(calls, [["sources", "旧"], ["senders", "旧"]]);
    assert.equal(post.value, "");
    assert.equal(run("state.search"), null);
    for (const {signal, resolve} of pending) {assert.ok(signal.aborted); resolve({items: []});}
    await tick();
  } finally {
    run("stopPatientListRead(); stopPatientReads(); state.project = null");
    document.body.dataset.listKind = before;
    Object.assign(sandbox, previous);
  }
}



async function checkChatScreen() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const params = () => new URLSearchParams((sandbox.location.hash || "").replace(/^#/, ""));
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  const row = (id, project, name, day) => ({project_id: project, message_id: id, patient_name: name,
    posted_at_ts: day, body_state: "full", body_text: `合成 ${id}`, sender_name: "合成 職員"});
  const day = 1793491200;
  const calls = [];
  sandbox.api = async (kind, values) => {
    calls.push([kind, values?.project ?? null, values?.cursor ?? null]);
    if (kind === "chats") return {items: [row(3, 101, "合成 花子", day + 30), row(2, 102, "合成 次郎", day + 20), row(1, 101, "合成 花子", day + 10)], next_cursor: null};
    if (kind === "evidence") return {message: {project_id: values.project, message_id: values.message, body_state: "full",
      body_text: `合成 ${values.message}`, sender_name: "合成 職員", posted_at_ts: day, stored_replies: 0, reply_count: 0}};
    if (kind === "patients") return {items: [], next_cursor: null};
    return {items: [], next_cursor: null};
  };
  sandbox.location.hash = "";
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; state.chatCols = []');
  await run('setScreen("chats")');
  assert.equal(run("hc.mode"), "chats");
  assert.equal(document.body.dataset.listKind, "mcs", "the deck keeps the MCS patient list");
  assert.equal(byId("patient-name").textContent, "チャット");
  assert.ok(calls.some(([kind]) => kind === "chats"), "the feed reads the chats route");
  assert.ok(!calls.some(([kind]) => kind === "timeline"), "the feed never opens a single room timeline");
  const timeline = byId("timeline");
  const feedCol = timeline.querySelector(".chat-feed");
  assert.ok(feedCol, "the mixed feed is the permanent first column");
  assert.match(content(feedCol), /合成 3[\s\S]*合成 2[\s\S]*合成 1/, "posts stay in the newest-first order the server sent");
  assert.equal(feedCol.querySelectorAll(".chat-patient").length, 3, "every feed card names its patient");
  assert.equal(feedCol.querySelectorAll(".date-divider").length, 1, "one day, one divider");
  assert.equal(content(feedCol.querySelector(".chat-col-head").firstElementChild).trim(), "すべての患者", "the feed column never takes a patient name");
  assert.equal(params().get("screen"), "chats");
  assert.ok(timeline.querySelector(".chat-invite"), "the empty width invites opening patient columns");

  // The patient banner opens that patient's column beside the feed.
  calls.length = 0;
  const chips = feedCol.querySelectorAll(".chat-patient");
  await chips[1].onclick();
  assert.ok(calls.some(([kind, project]) => kind === "chats" && project === 102), "the banner opens a column for its patient");
  assert.equal(params().get("cols"), "102", "the open columns survive a reload through the hash");
  const col102 = timeline.querySelector('.chat-col[data-project="102"]');
  assert.ok(col102, "the patient column sits in the deck");
  assert.equal(col102.querySelectorAll(".chat-patient").length, 0, "no patient banners inside a patient column");
  assert.ok(col102.querySelector(".chat-col-close"), "a patient column closes");
  assert.match(content(col102.querySelector(".chat-col-head")), /タイムライン/);
  assert.ok(timeline.querySelector(".chat-invite"), "the invite stays at the end of the deck");

  // The sidebar row toggles a column in this screen, never the patient reader.
  calls.length = 0;
  run('state.patients = [{project_id: 101, patient_name: "合成 花子", message_count: 3}]');
  run("patientList()");
  const rowButton = byId("patients").querySelector(".patient");
  assert.ok(rowButton, "the list renders rows for the deck");
  await rowButton.onclick();
  assert.ok(calls.some(([kind, project]) => kind === "chats" && project === 101), "a list click opens the patient's column");
  assert.ok(!calls.some(([kind]) => kind === "timeline"), "a list click never opens the patient reader");
  assert.equal(rowButton.className, "patient selected", "an open column keeps its row marked");
  assert.equal(params().get("cols"), "102,101", "columns open in click order");

  // Clicking the marked patient again moves to the column; it never closes it.
  calls.length = 0;
  await rowButton.onclick();
  assert.ok(timeline.querySelector('.chat-col[data-project="101"]'), "the second click keeps the column open");
  assert.ok(timeline.querySelector('.chat-col[data-project="102"]'), "other columns stay open");
  assert.equal(params().get("cols"), "102,101", "focusing never rewrites the deck");
  assert.equal(rowButton.className, "patient selected", "the open column keeps its row marked");
  assert.equal(run('chatWorkspace.activeKey'), "p101", "the activation moves focus to the column");

  // Only the explicit close control removes a column.
  timeline.querySelector('.chat-col[data-project="101"]').querySelector('.chat-col-close').onclick();
  assert.ok(!timeline.querySelector('.chat-col[data-project="101"]'), "the close control removes the column");
  assert.ok(timeline.querySelector('.chat-col[data-project="102"]'), "other columns stay open");
  assert.equal(params().get("cols"), "102");
  assert.equal(rowButton.className, "patient", "a closed column clears its row mark");
  col102.querySelector('.chat-col-close').onclick();
  assert.equal(params().get("cols"), null);
  assert.ok(!timeline.querySelector('.chat-col[data-project="102"]'));

  // Detail reading opens from a chat card. The deck has no selected patient, so the
  // card's own verified project is the guard; without it the open used to be a no-op.
  assert.equal(run("state.project"), null, "the deck never selects a patient");
  await run("openDetail")({project_id: 101, message_id: 1, body_state: "full", body_text: "合成 1",
    sender_name: "合成 職員", posted_at_ts: day + 10, stored_replies: 0, reply_count: 0});
  assert.match(content(byId("detail-content")), /合成 1/, "detail content renders in the chat deck");
  assert.match(content(byId("detail-position")), /投稿 1/);
  run("closeDetail()");

  // 「前回の訪問からの変化」: the column reuses the visit sheet's read, and the evidence
  // post opens in the detail reader. hc.enabled is on in this harness.
  const visitPanel = {title: "前回の訪問からの変化", items: [
    {text: "合成の新しい報告", group: "new_report", message_id: 1},
    {text: "合成の編集", group: "edited", message_id: 2}], notes: [], page: 0, pages: 1};
  sandbox.api = async (kind, values) => {
    if (kind === "hc/sheet-brief") {
      assert.equal(values.project, 102, "the column asks by its room, not a ledger patient");
      return {patient_id: 55, mcs: {project_id: 102, kind: "patient_room", since: day},
        data: {section: "changes", panel: visitPanel, snapshot: {generation_id: "g1"}}};
    }
    if (kind === "evidence") return {message: {project_id: values.project, message_id: values.message, body_state: "full",
      body_text: `合成 ${values.message}`, sender_name: "合成 職員", posted_at_ts: day, stored_replies: 0, reply_count: 0}};
    if (kind === "chats") return {items: [row(2, 102, "合成 次郎", day + 20)], next_cursor: null};
    return {items: [], next_cursor: null};
  };
  await chips[1].onclick();
  const col = timeline.querySelector('.chat-col[data-project="102"]');
  const visitToggle = col.querySelector(".chat-visit-toggle");
  assert.ok(visitToggle, "a patient column offers the visit changes");
  visitToggle.onclick();
  assert.match(content(col), /変化を読込んでいます/, "the first open starts the read");
  for (let i = 0; i < 20 && !content(col).includes("合成の新しい報告"); i++) await new Promise(resolve => setTimeout(resolve, 0));
  assert.match(content(col), /合成の新しい報告/);
  assert.match(content(col), /合成の編集/);
  const jump = [...col.querySelectorAll("button")].find(node => node.textContent === "根拠の投稿を開く");
  assert.ok(jump, "every change item jumps to its evidence post");
  await jump.onclick();
  assert.match(content(byId("detail-content")), /合成 1/, "the evidence post opens in the detail reader");
  run("closeDetail()");
  col.querySelector(".chat-col-close").onclick();

  // The hash restores the deck; a single-project link opens the same column. A reload
  // drops the in-memory state, so the restored columns read again.
  calls.length = 0;
  sandbox.api = async (kind, values) => {
    calls.push([kind, values?.project ?? null, values?.cursor ?? null]);
    if (kind === "chats") return {items: [row(3, 101, "合成 花子", day + 30), row(2, 102, "合成 次郎", day + 20), row(1, 101, "合成 花子", day + 10)], next_cursor: null};
    if (kind === "patients") return {items: [], next_cursor: null};
    return {items: [], next_cursor: null};
  };
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; state.chatCols = []');
  sandbox.location.hash = "#screen=chats&cols=101,102";
  await run("restoreScreenFromHash()");
  assert.equal(run("hc.mode"), "chats");
  assert.ok(calls.some(([kind, project]) => kind === "chats" && project === 101));
  assert.ok(calls.some(([kind, project]) => kind === "chats" && project === 102));
  assert.equal(run("state.project"), null, "the deck never holds a single-patient selection");
  sandbox.location.hash = "#screen=chats&project=101";
  await run("restoreScreenFromHash()");
  assert.ok(timeline.querySelector('.chat-col[data-project="101"]'), "a single-project link opens the column");
  sandbox.location.hash = "";
  await run('setScreen("patients", {view: "mcs"})');
}

async function checkChatChannelIdentity() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const params = () => new URLSearchParams((sandbox.location.hash || "").replace(/^#/, ""));
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  const day = 1793491200;
  const post = (id, project, name) => ({project_id: project, message_id: id, patient_name: name,
    posted_at_ts: day + id, body_state: "full", body_text: `合成 ${id}`, sender_name: "合成 職員",
    summary_lines: [], confirmations: [], attachments: [], metadata_flags: [], patient_context: []});
  // chart 71: rooms 11 (medical) + 22 (patient) — one patient. Room 33 is a different chart
  // with the same patient name; room 44 is a shared facility room with no chart.
  const pair = {project_id: 11, project_ids: [11, 22], patient_name: "合成 あお", message_count: 3};
  const other = {project_id: 33, patient_name: "合成 あお", message_count: 1};
  sandbox.api = async (kind, values) => {
    if (kind === "chats") {
      if (values?.project == null) return {items: [post(4, 11, "合成 あお"), post(3, 22, "合成 あお"), post(2, 33, "合成 あお"), post(1, 44, "合成 施設")], next_cursor: null};
      return {items: [], next_cursor: null};
    }
    if (kind === "patients") return {items: [], next_cursor: null};
    return {items: [], next_cursor: null};
  };
  sandbox.location.hash = "";
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; state.chatCols = []');
  await run('setScreen("chats")');
  const timeline = byId("timeline");
  const feedCol = timeline.querySelector(".chat-feed");
  assert.ok(feedCol, "the feed mounted");

  // The patient list has not loaded yet: the banner for a post in the channel's second
  // room opens a column keyed by that room. Once the chart row arrives, the column migrates
  // to the channel's primary key — the same chart can never appear as two columns.
  const chips = feedCol.querySelectorAll(".chat-patient");
  assert.equal(chips.length, 4, "every feed card names its origin");
  await chips[1].onclick();
  assert.ok(timeline.querySelector('.chat-col[data-project="22"]'), "before the chart row is known, the column keys by the post's room");
  sandbox.pairRows = [pair, other];
  run("state.patients = pairRows");
  await run("patientList()");
  assert.equal(run('chatWorkspace.columns.join(",")'), "feed,p11", "the room-keyed column migrates to the channel primary");
  assert.ok(timeline.querySelector('.chat-col[data-project="11"]'), "the migrated column carries the primary id");
  assert.ok(!timeline.querySelector('.chat-col[data-project="22"]'), "no room-keyed column survives the migration");
  assert.equal(params().get("cols"), "11", "the hash records the stable primary id");

  // Opening either room of the same chart now focuses the one column — never a duplicate.
  await run("openOrFocusChatColumn(22)");
  assert.equal(run('chatWorkspace.columns.join(",")'), "feed,p11", "the second room focuses the same column");
  await run("openOrFocusChatColumn(11)");
  assert.equal(run('chatWorkspace.columns.length'), 2, "no duplicate column for the same chart");

  run("shell.openList(true)");
  const listFocus = document.activeElement;
  await run("focusChatColumn(11)");
  assert.equal(document.body.classList.contains("list-open"), true, "a wide drawer stays open for adding more columns");
  assert.equal(document.activeElement, listFocus, "focus stays in the open drawer");
  run("shell.openList(false)");

  // The migrated column closes and reopens through either id without ever duplicating.
  await run("closeChatColumn(11)");
  assert.equal(run('chatWorkspace.columns.join(",")'), "feed", "the migrated column closes by its primary id");
  await run("openOrFocusChatColumn(22)");
  assert.equal(run('chatWorkspace.columns.join(",")'), "feed,p11", "reopening either room restores the one column");

  // A same-named post from a different chart is a different person: it never joins the column.
  await chips[2].onclick();
  assert.ok(timeline.querySelector('.chat-col[data-project="33"]'), "the other chart opens its own column");
  assert.equal(run('chatWorkspace.columns.join(",")'), "feed,p11,p33", "same names never merge across charts");

  // A shared facility room keeps its own column labeled by the room, never a patient's.
  await chips[3].onclick();
  assert.ok(timeline.querySelector('.chat-col[data-project="44"]'), "the shared room opens as itself");
  assert.equal(run('chatWorkspace.columns.length'), 4, "the shared room never joins a patient column");
  const col44 = timeline.querySelector('.chat-col[data-project="44"]');
  assert.match(content(col44.querySelector(".chat-col-head")), /合成 施設/, "the column is labeled by the room, not a patient");

  // Rows mark by channel: the chart row shows open, the same-named other chart independent.
  const rows = [...byId("patients").querySelectorAll(".patient")];
  const mark = Object.fromEntries(rows.map(row => [row.dataset.project, row.className]));
  assert.equal(mark["11"], "patient open", "the chart row is marked open while its column is open");
  assert.equal(mark["33"], "patient open", "the other chart marks independently once open");
  assert.equal(run("chatWorkspace.activeKey"), "p44", "the last opened room is the selected column, so the rows only show open");

  // The patient grouping counts persons, not rooms: the chart's two rooms are one group,
  // while the same-named other chart and the shared room stay their own groups.
  const viewButton = [...feedCol.querySelectorAll(".chat-feed-view")].find(node => node.textContent === "患者別");
  assert.ok(viewButton, "the feed offers the patient grouping");
  viewButton.onclick();
  const groups = feedCol.querySelectorAll(".chat-group");
  assert.equal(groups.length, 3, "one group per person or place, never per room");
  const merged = [...groups].find(card => content(card).includes("投稿2"));
  assert.ok(merged, "the chart's rooms merge into one group");
  const lines = [...merged.querySelectorAll("button")].find(node => node.textContent === "患者チャットを開く");
  lines.onclick();
  assert.equal(run('chatWorkspace.columns.join(",")'), "feed,p11,p33,p44", "the merged group opens the chart column");
  const split = [...groups].filter(card => !content(card).includes("投稿2"));
  assert.equal(split.length, 2, "the other chart and the shared room never merge in");
  assert.ok(split.some(card => content(card).includes("合成 施設")), "the shared room groups under its own name");
  run('setScreen("patients", {view: "mcs"})');
}

// A4-1 (#1061): the separating side. A chart whose rooms split (the pair row loses a room,
// or the pair's row leaves the list while its other room lists on its own) is checked again:
// the column drops the posts of the room that left and reads its rooms afresh, and the room
// that left opens as its own column. No post of the old room set stays drawn.
async function checkChatChannelSeparation() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const params = () => new URLSearchParams((sandbox.location.hash || "").replace(/^#/, ""));
  const flush = async () => {for (let i = 0; i < 60; i++) await tick();};
  const saved = {api: sandbox.api};
  const day = 1793491200;
  const post = (id, project) => ({project_id: project, message_id: id, patient_name: "合成 あお",
    posted_at_ts: day + id, body_state: "full", body_text: `合成 ${project}-${id}`, sender_name: "合成 職員",
    summary_lines: [], confirmations: [], attachments: [], metadata_flags: [], patient_context: []});
  const pairRow = {project_id: 11, project_ids: [11, 22], patient_name: "合成 あお", message_count: 2};
  const single = project => ({project_id: project, patient_name: "合成 あお", message_count: 1});
  // The server pairs rooms 11 and 22 until the check separates them.
  let paired = true;
  const asked = [];
  sandbox.api = async (kind, values) => {
    if (kind === "patients") return {items: [], next_cursor: null};
    if (kind !== "chats") return {items: [], next_cursor: null};
    asked.push(values?.project ?? "feed");
    if (values?.project == null) return {items: [post(4, 11), post(3, 22)], next_cursor: null, replies: []};
    const rooms = paired && [11, 22].includes(values.project) ? [11, 22] : [values.project];
    return {items: rooms.map(room => post(room + 10, room)), next_cursor: null, replies: []};
  };
  const reads = project => asked.filter(entry => entry === project).length;
  const col = key => byId("timeline").querySelector(`.chat-col[data-chat-key="${key}"]`);
  const shown = key => col(key).querySelectorAll(".post").map(node => node.dataset.message).sort();
  const list = async rows => {
    sandbox.separationRows = rows;
    run("state.patients = separationRows.map(row => ({...row})); patientList()");
    await flush();
  };
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; hc.actor = null; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; chatWorkspace.epoch = null; chatWorkspace.maximized = null; chatWorkspace.restore = null; chatWorkspace.notice = null; state.chatCols = []; chatSavedPosts.clear()');
  try {
    sandbox.location.hash = "#screen=chats&cols=11";
    await run("restoreScreenFromHash()");
    await list([pairRow]);
    assert.equal(run('chatWorkspace.columns.join(",")'), "feed,p11");
    assert.deepEqual(shown("p11"), ["11:21", "22:32"], "the paired column shows both rooms");

    // The pair row loses a room: the column reads again and keeps only its own room.
    paired = false;
    let before = reads(11);
    await list([single(11), single(22)]);
    assert.equal(reads(11), before + 1, "a column whose chart was separated reads again");
    assert.deepEqual(shown("p11"), ["11:21"], "the separated room's posts leave the column");
    assert.equal(params().get("cols"), "11", "the column keeps its key");
    await run("openOrFocusChatColumn(22)");
    await flush();
    assert.equal(run('chatWorkspace.columns.join(",")'), "feed,p11,p22", "the separated room opens as its own column");
    assert.deepEqual(shown("p22"), ["22:32"]);
    await run("closeChatColumn(22)");

    // Paired again, then separated while the column's own row is no longer listed (a later
    // page or another search): the other room listing on its own is enough to read again.
    paired = true;
    await list([pairRow]);
    assert.deepEqual(shown("p11"), ["11:21", "22:32"], "a re-paired column reads both rooms again");
    paired = false;
    before = reads(11);
    await list([single(22)]);
    assert.equal(reads(11), before + 1, "a column whose other room now lists on its own reads again");
    assert.deepEqual(shown("p11"), ["11:21"], "no post of the room that left stays drawn");
    assert.equal(run('chatWorkspace.columns.join(",")'), "feed,p11", "the column stays open under its key");
  } finally {
    sandbox.api = saved.api;
    run('state.patients = []; chatWorkspace.maximized = null; chatWorkspace.restore = null');
    sandbox.location.hash = "";
    await run('setScreen("patients", {view: "mcs"})');
  }
}


// A4-2 (#1061): ten alternations that mix the open patient list with the feed's patient
// bands: the list's row of one patient and the band of the other room of a paired chart.
// Each patient keeps exactly one column, the selection follows, and nothing reads again.
async function checkChatAlternationWithListAndBand() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const flush = async () => {for (let i = 0; i < 60; i++) await tick();};
  const saved = {api: sandbox.api};
  const day = 1793491200;
  const post = (id, project, name) => ({project_id: project, message_id: id, patient_name: name,
    posted_at_ts: day + id, body_state: "full", body_text: `合成 ${project}-${id}`, sender_name: "合成 職員",
    summary_lines: [], confirmations: [], attachments: [], metadata_flags: [], patient_context: []});
  sandbox.alternationRows = [{project_id: 11, project_ids: [11, 22], patient_name: "合成 あお", message_count: 2},
    {project_id: 33, patient_name: "合成 たか", message_count: 1}];
  const asked = [];
  sandbox.api = async (kind, values) => {
    if (kind === "patients") return {items: sandbox.alternationRows, next_cursor: null};
    if (kind !== "chats") return {items: [], next_cursor: null};
    asked.push(values?.project ?? "feed");
    if (values?.project == null) return {items: [post(4, 11, "合成 あお"), post(3, 22, "合成 あお"), post(2, 33, "合成 たか")], next_cursor: null, replies: []};
    return {items: [post(10 + values.project, values.project, values.project === 33 ? "合成 たか" : "合成 あお")], next_cursor: null, replies: []};
  };
  const feed = () => byId("timeline").querySelector(".chat-feed");
  // The band of the feed card from room 22, the paired chart's second room.
  const band = () => feed().querySelectorAll(".post").find(node => node.dataset.message === "22:3").querySelector(".chat-patient");
  const rowOf = project => byId("patients").querySelector(`.patient[data-project="${project}"]`);
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; hc.actor = null; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; chatWorkspace.epoch = null; chatWorkspace.maximized = null; chatWorkspace.restore = null; chatWorkspace.notice = null; state.chatCols = []; chatSavedPosts.clear()');
  try {
    sandbox.location.hash = "#screen=chats";
    await run("restoreScreenFromHash()");
    run("state.patients = alternationRows.map(row => ({...row})); patientList()");
    await flush();
    await band().onclick();
    await rowOf(33).onclick();
    await flush();
    assert.equal(run('chatWorkspace.columns.join(",")'), "feed,p11,p33", "the band opens the chart's column, the row its own");
    const reads = asked.length;
    run("shell.openList(true)");
    for (let i = 0; i < 10; i++) {
      const viaBand = i % 2 === 0;
      await (viaBand ? band() : rowOf(33)).onclick();
      const key = viaBand ? "p11" : "p33";
      assert.equal(run('chatWorkspace.columns.join(",")'), "feed,p11,p33", `alternation ${i + 1}: one column per patient`);
      assert.equal(run("chatWorkspace.activeKey"), key, `alternation ${i + 1}: the ${viaBand ? "band" : "row"} selects its column`);
      assert.equal(document.body.classList.contains("list-open"), true, `alternation ${i + 1}: the wide list stays open`);
    }
    await flush();
    assert.equal(asked.length, reads, "ten mixed alternations read nothing again");
    // The tenth alternation was the row of 33; the band of room 22 then moves the selection back.
    assert.equal(rowOf(33).className, "patient selected");
    assert.equal(rowOf(11).className, "patient open");
    await band().onclick();
    await flush();
    assert.equal(asked.length, reads, "returning through the band reads nothing again");
    assert.equal(rowOf(11).className, "patient selected", "the chart's row shows the selection reached through its other room");
    assert.equal(rowOf(33).className, "patient open");
  } finally {
    sandbox.api = saved.api;
    run("shell.openList(false)");
    run('state.patients = []');
    sandbox.location.hash = "";
    await run('setScreen("patients", {view: "mcs"})');
  }
}

async function checkChatNewDiff() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  const day = 1793491200;
  const post = (id, ts, extra = {}) => ({project_id: 101, message_id: id, patient_name: "合成 花子",
    posted_at_ts: ts, body_state: "full", body_text: `合成 ${id}`, sender_name: "合成 職員",
    summary_lines: [], confirmations: [], attachments: [], metadata_flags: [], patient_context: [], ...extra});
  let items = [post(3, day + 30), post(2, day + 20), post(1, day + 10)];
  sandbox.api = async kind => ({items: kind === "chats" ? items : [], next_cursor: null, replies: []});
  sandbox.location.hash = "";
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; state.chatCols = []');
  await run('setScreen("chats")');
  for (let i = 0; i < 20 && !run('chatColumnState.get("feed").loaded'); i++) await new Promise(resolve => setTimeout(resolve, 0));
  const feedEl = byId("timeline").querySelector(".chat-feed");
  assert.ok(feedEl, "the feed mounted");
  assert.ok(!feedEl.querySelector(".chat-new-pill"), "no pill before anything changes");

  // A refresh with every kind of change: a new post, a new reply, a late-arriving record
  // and an edit. Scrolled away, the pill counts them all by kind.
  run('chatColumnState.get("feed").scrollTop = 200');
  items = [post(6, day + 60), post(5, day + 50, {parent_id: 3}), post(4, day + 5),
    post(3, day + 30, {body_text: "合成 3 編集"}), post(2, day + 20), post(1, day + 10)];
  await run("refreshChatDeck()");
  for (let i = 0; i < 20 && !feedEl.querySelector(".chat-new-pill"); i++) await new Promise(resolve => setTimeout(resolve, 0));
  const pill = feedEl.querySelector(".chat-new-pill");
  assert.ok(pill, "the pill appears after a refresh with news");
  assert.match(pill.textContent, /新しい投稿 1件/, "new posts counted");
  assert.match(pill.textContent, /返信 1件/, "replies counted");
  assert.match(pill.textContent, /あとから届いた記録 1件/, "late records counted");
  assert.match(pill.textContent, /編集 1件/, "edits counted");

  // New posts are visible at the top: reading there clears only their kinds, edits stay.
  run('chatColumnState.get("feed").scrollTop = 0');
  feedEl.querySelector(".chat-col-posts").scrollTop = 0;
  // the scroll listener is what clears them; the harness element keeps listeners — dispatch by hand
  feedEl.querySelector(".chat-col-posts").listeners.scroll({});
  const pillAfter = feedEl.querySelector(".chat-new-pill");
  assert.ok(pillAfter, "unseen edits keep the pill");
  assert.ok(!pillAfter.textContent.includes("新しい投稿"), "top-visible kinds clear");
  assert.match(pillAfter.textContent, /編集 1件/, "edits stay until acknowledged");

  // With only edits or late records left, the pill jumps to the first changed card in
  // reading order (here the late record, which sits above the edit).
  pillAfter.onclick();
  const lateCard = feedEl.querySelector('[data-message="101:4"]');
  assert.ok(lateCard?.scrollOptions, "the pill jumps to the first changed card");
  assert.ok(!feedEl.querySelector(".chat-new-pill"), "acknowledging clears the pill");

  // A refresh without changes never raises the pill.
  await run("refreshChatDeck()");
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.ok(!feedEl.querySelector(".chat-new-pill"), "no diff, no pill");
  run('setScreen("patients", {view: "mcs"})');
}

async function checkChatReadWindow() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  const day = 1793491200;
  const post = (id, ts) => ({project_id: 101, message_id: id, patient_name: "合成 花子",
    posted_at_ts: ts, body_state: "full", body_text: `合成 ${id}`, sender_name: "合成 職員",
    summary_lines: [], confirmations: [], attachments: [], metadata_flags: [], patient_context: []});
  // Two pages of history: ids 5..3 with cursor c1, then ids 2..1 with cursor c2 (exhausted
  // only after a third page would follow — c2 stays the live continuation here).
  const pages = {
    first: {items: [post(5, day + 50), post(4, day + 40), post(3, day + 30)], next_cursor: "c1", replies: []},
    second: {items: [post(2, day + 20), post(1, day + 10)], next_cursor: "c2", replies: []},
    third: {items: [], next_cursor: null, replies: []},
  };
  let firstPage = pages.first;
  const cursors = [];
  const savedGeneration = run("state.generation");
  let serverGeneration = "g-synthetic-1";
  run('state.generation = "g-synthetic-1"; pendingSnapshot(null)');
  sandbox.api = async (kind, values) => {
    if (kind === "generation") return {generation_id: serverGeneration, generated_at: 1797000000};
    if (kind !== "chats") return {items: [], next_cursor: null};
    if (!values?.cursor) return firstPage;
    cursors.push(values.cursor);
    return values.cursor === "c1" ? pages.second : pages.third;
  };
  sandbox.location.hash = "";
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; state.chatCols = []');
  await run('setScreen("chats")');
  for (let i = 0; i < 20 && !run('chatColumnState.get("feed").loaded'); i++) await new Promise(resolve => setTimeout(resolve, 0));
  const read = () => run('chatColumnState.get("feed")');
  assert.equal(read().items.length, 3, "the first page loaded");

  // Page deeper: the window grows and the continuation cursor advances.
  await run('chatReadColumn(chatColumnState.get("feed"), {page: true})');
  for (let i = 0; i < 20 && read().items.length < 5; i++) await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(read().items.length, 5, "paging extends the window");
  assert.equal(read().cursor, "c2", "the cursor sits at the window's end");

  // A refresh re-reads the first page only, with one new post at the top. The loaded
  // window and its paging position must survive the replacement.
  firstPage = {items: [post(6, day + 60), post(5, day + 50), post(4, day + 40)], next_cursor: "c1", replies: []};
  await run("refreshChatDeck()");
  for (let i = 0; i < 20 && read().items.length < 6; i++) await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(read().items.length, 6, "the refresh unions instead of discarding deeper pages");
  assert.equal(run('chatColumnState.get("feed").items.map(r => r.message_id).join(",")'), "6,5,4,3,2,1",
    "the union stays in chronological order");
  assert.equal(read().cursor, "c2", "paging continues from the window's end, not the top page");
  assert.ok(!read().exhausted, "the window end is still live");

  // Paging after the refresh consumes the window-end cursor exactly once, with no duplicates.
  await run('chatReadColumn(chatColumnState.get("feed"), {page: true})');
  for (let i = 0; i < 20 && !read().exhausted; i++) await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(cursors.join("|"), "c1|c2", "each continuation cursor is consumed exactly once");
  assert.equal(read().items.length, 6, "no duplicate rows re-enter the window");
  assert.equal(run('chatColumnState.get("feed").items.map(r => r.message_id).join(",")'), "6,5,4,3,2,1",
    "the stream stays whole and ordered");

  // The same in-place refresh on a new snapshot generation: the old window's cursors are void
  // there, so the window is replaced by the new first page and paging follows its cursor; the
  // saved tray of the previous generation is forgotten.
  assert.equal(read().generation, "g-synthetic-1", "the window belongs to the first generation");
  run('chatSavedPosts.set("101:5", chatSaveRef(chatColumnState.get("feed").items[1])); syncChatSavedBadge()');
  firstPage = {items: [post(7, day + 70), post(6, day + 60), post(5, day + 50)], next_cursor: "n1", replies: []};
  // The manual refresh itself is the generation check: the deck adopts the publication it finds,
  // rather than failing every column until the minute timer happens to run.
  serverGeneration = "g-synthetic-2";
  await run("refreshChatDeck()");
  for (let i = 0; i < 20 && read().generation !== "g-synthetic-2"; i++) await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(read().generation, "g-synthetic-2", "the column read the new generation");
  assert.equal(run('chatColumnState.get("feed").items.map(r => r.message_id).join(",")'), "7,6,5",
    "a new generation replaces the window instead of unioning it");
  assert.equal(read().cursor, "n1", "paging continues from the new first page's cursor");
  assert.equal(run("chatSavedPosts.size"), 1, "the saved references outlive the generation; they are checked when opened");
  await run('chatReadColumn(chatColumnState.get("feed"), {page: true})');
  for (let i = 0; i < 20 && !read().exhausted; i++) await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(cursors.join("|"), "c1|c2|n1", "the old generation's cursor is never sent again");
  run('setScreen("patients", {view: "mcs"})');
  run("state.generation = " + JSON.stringify(savedGeneration));
}

// The column loader: at most three reads at once, waiting reads ranked selected → in view →
// near, hidden columns never read, replaced or closed reads never drawn (the harness has no
// AbortController, so only the read token can tell), failures retried without a stuck queue.
async function checkChatLoader() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const saved = {api: sandbox.api, mobileColumns: sandbox.mobileColumns, ioIntersects: sandbox.ioIntersects,
    IntersectionObserver: sandbox.IntersectionObserver};
  const flush = async () => {for (let i = 0; i < 30; i++) await tick();};
  const day = 1793491200;
  const post = (id, project) => ({project_id: project, message_id: id, patient_name: `合成 ${project}`,
    posted_at_ts: day + id, body_state: "full", body_text: `合成 ${project}-${id}`, sender_name: "合成 職員",
    summary_lines: [], confirmations: [], attachments: [], metadata_flags: [], patient_context: []});
  const pending = [];
  const asked = [];
  sandbox.api = (kind, values) => {
    if (kind !== "chats") return Promise.resolve({items: [], next_cursor: null});
    asked.push(values?.project ?? "feed");
    return new Promise((resolve, reject) => pending.push({project: values?.project ?? "feed", values: {...values}, resolve, reject}));
  };
  const answer = async (project, items = null, error = null) => {
    const at = pending.findIndex(entry => entry.project === project);
    assert.ok(at >= 0, `a read for ${project} is out`);
    const [entry] = pending.splice(at, 1);
    if (error) entry.reject(error);
    else entry.resolve({items: items ?? [post(1, project === "feed" ? 101 : project)], next_cursor: null, replies: []});
    await flush();
  };
  const drain = async () => {while (pending.length) await answer(pending[0].project);};
  const col = key => byId("timeline").querySelector(`.chat-col[data-chat-key="${key}"]`);
  const fresh = () => {
    run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; state.chatCols = []; chatReadStats.requests = 0; chatReadStats.peak = 0');
    asked.length = 0;
  };
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; hc.actor = null; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  try {
    // PC, ten restored patient columns: feed, 101, 102 and 104 are in view, 103 is only near
    // (inside the prefetch margin), 105..110 are far away.
    const inView = new Set(["feed", "p101", "p102", "p104"]), near = new Set([...inView, "p103"]);
    sandbox.ioIntersects = (target, options) => (options.rootMargin === "0px" ? inView : near).has(target.dataset.chatKey);
    fresh();
    sandbox.location.hash = "#screen=chats&cols=" + Array.from({length: 10}, (_, i) => 101 + i).join(",");
    await run("restoreScreenFromHash()");
    await flush();
    assert.equal(run("chatWorkspace.columns.length"), 11, "every restored column has its frame");
    assert.deepEqual(asked, ["feed", 101, 102], "three reads start, in deck order");
    assert.equal(run("chatReadStats.peak"), 3, "never more than three at once");
    assert.equal(run("chatReadQueue.length"), 2, "the near and the in-view column wait");
    // A free slot goes to the in-view column before the merely near one, although it queued later.
    await answer("feed");
    assert.deepEqual(asked.slice(3), [104], "in view outranks near");
    // Selecting a far column puts it ahead of everything that waits.
    run('setActiveChatColumn("p107")');
    assert.equal(asked.length, 4, "a selection does not exceed the limit");
    await answer(101);
    assert.deepEqual(asked.slice(4), [107], "the selected column reads first");
    await drain();
    assert.deepEqual(asked.map(String).sort(), ["101", "102", "103", "104", "107", "feed"],
      "far columns never read: restored frames are not requests");
    assert.equal(run("chatReadStats.requests"), 6, "the counter matches the requests sent");
    assert.equal(run("chatReadStats.peak"), 3);
    assert.equal(run("chatReadsActive"), 0, "no slot is left taken");
    // Scrolling a far column near reads it; a later callback for a replaced element is ignored.
    const far = col("p108");
    ioFire(far, true);
    await flush();
    assert.equal(asked.at(-1), 108, "a column coming near reads");
    await answer(108);
    assert.equal(run('chatColumnState.get("p108").loaded'), true);

    // 「更新」: shown columns read again at once; a hidden one only takes a mark and reads when shown.
    ioFire(far, false);
    asked.length = 0;
    await run("refreshChatDeck()");
    await flush();
    assert.ok(!asked.includes(108), "a hidden column does not re-read on refresh");
    assert.ok(!asked.includes(109), "a never-read hidden column stays unread");
    assert.equal(col("p108").dataset.stale, "true", "the hidden column carries the refresh mark");
    assert.ok(asked.includes("feed") && asked.includes(101), "shown columns re-read");
    await drain();
    ioFire(col("p108"), true);
    await flush();
    assert.equal(asked.at(-1), 108, "the marked column reads when shown");
    assert.equal(col("p108").dataset.stale, undefined, "the mark clears when the read starts");
    await drain();

    // A replaced read answering late is never drawn, even without AbortController.
    assert.equal(run("globalThis.AbortController"), undefined, "the harness has no AbortController");
    run('chatReadColumn(chatColumnState.get("p101"), {restart: true})');
    run('chatReadColumn(chatColumnState.get("p101"), {restart: true})');
    await flush();
    const [older, newer] = pending.filter(entry => entry.project === 101);
    assert.ok(older && newer, "both reads went out");
    pending.splice(pending.indexOf(newer), 1);
    newer.resolve({items: [post(9, 101)], next_cursor: null, replies: []});
    await flush();
    pending.splice(pending.indexOf(older), 1);
    older.resolve({items: [post(5, 101)], next_cursor: null, replies: []});
    await flush();
    assert.ok(!run('chatColumnState.get("p101").items.some(row => row.message_id === 5)'), "the late, replaced answer is discarded");
    assert.ok(run('chatColumnState.get("p101").items.some(row => row.message_id === 9)'), "the current answer stays");
    assert.equal(run("chatReadsActive"), 0, "both slots came back");

    // Closing a column mid-read: its state is dropped and the late answer never revives it.
    run('globalThis.closedState = chatColumnState.get("p102")');
    run('chatReadColumn(closedState, {restart: true})');
    await flush();
    run("closeChatColumn(102)");
    assert.equal(run('chatColumnState.has("p102")'), false, "closing drops the column's state");
    await answer(102, [post(7, 102)]);
    assert.equal(run('chatColumnState.has("p102")'), false, "the late answer never recreates the state");
    assert.ok(!run('closedState.items.some(row => row.message_id === 7)'), "a closed column's late answer is discarded");

    // One column failing leaves the others and the queue alone; its retry reads again.
    run('chatReadColumn(chatColumnState.get("p103"), {restart: true})');
    run('chatReadColumn(chatColumnState.get("p104"), {restart: true})');
    await flush();
    await answer(103, null, Object.assign(new Error("合成 失敗"), {code: "read_timeout"}));
    await answer(104, [post(8, 104)]);
    assert.ok(run('chatColumnState.get("p104").items.some(row => row.message_id === 8)'), "the other column continues");
    assert.equal(run("chatReadsActive"), 0, "a failure frees its slot");
    const retry = find(col("p103"), node => node.tagName === "button" && /もう一度/.test(node.textContent));
    assert.ok(retry, "the failed column offers a retry");
    asked.length = 0;
    retry.onclick();
    await flush();
    assert.deepEqual(asked, [103], "the retry reads the failed column again");
    await answer(103, [post(6, 103)]);
    assert.ok(run('chatColumnState.get("p103").items.some(row => row.message_id === 6)'), "the retry fills the column");

    // A scope switch while a read is out: the old scope's rows are never drawn; the column
    // reads again in the new scope.
    run('chatReadColumn(chatColumnState.get("feed"), {restart: true})');
    await flush();
    asked.length = 0;
    run("hc.actor = 7");
    await answer("feed", [post(4, 199)]);
    assert.ok(!run('chatColumnState.get("feed").items.some(row => row.project_id === 199)'), "an answer from the previous scope is not drawn");
    assert.deepEqual(asked, ["feed"], "the column reads again in the new scope");
    await drain();
    run("hc.actor = null");
    await drain();
    await run('setScreen("patients", {view: "mcs"})');

    // Mobile: only the selected column reads. Fast A → B → A never duplicates a read, and a
    // waiting read for a column switched away from is dropped, not sent later.
    sandbox.ioIntersects = () => true;
    sandbox.mobileColumns = () => true;
    fresh();
    sandbox.location.hash = "#screen=chats&cols=201,202,203,204";
    await run("restoreScreenFromHash()");
    await flush();
    assert.deepEqual(asked, ["feed"], "mobile restores frames and reads only the selected column");
    run('setActiveChatColumn("p201")');
    run('setActiveChatColumn("p202")');
    run('setActiveChatColumn("p201")');
    await flush();
    assert.deepEqual(asked, ["feed", 201, 202], "A → B → A reads each column once");
    run('setActiveChatColumn("p203")');
    await flush();
    assert.equal(asked.length, 3, "a fourth column waits for a slot");
    run('setActiveChatColumn("p204")');
    await flush();
    assert.equal(run('Boolean(chatColumnState.get("p203").queued)'), false, "the column switched away from leaves the queue");
    await answer("feed");
    assert.deepEqual(asked.slice(3), [204], "the free slot goes to the selected column only");
    await drain();
    assert.ok(!asked.includes(203), "the dropped read is never sent");
    run('setActiveChatColumn("p203")');
    await flush();
    assert.equal(asked.at(-1), 203, "selecting it again reads it");
    await drain();
    assert.ok(run("chatReadStats.peak") <= 3);
    await run('setScreen("patients", {view: "mcs"})');

    // A PC without IntersectionObserver reads the columns it shows, three at a time.
    sandbox.mobileColumns = saved.mobileColumns;
    sandbox.IntersectionObserver = undefined;
    fresh();
    sandbox.location.hash = "#screen=chats&cols=301,302,303";
    await run("restoreScreenFromHash()");
    await flush();
    assert.deepEqual(asked, ["feed", 301, 302], "visible columns read without an observer");
    await drain();
    assert.deepEqual(asked, ["feed", 301, 302, 303], "every deck column reads in turn");
    assert.equal(run("chatReadStats.peak"), 3);
  } finally {
    await drain();
    Object.assign(sandbox, saved);
    sandbox.location.hash = "";
    await run('setScreen("patients", {view: "mcs"})');
  }
}

// Replies past the first window page separately (replies_cursor → replies_next_cursor): the
// parents' cursor never moves, merged rows never repeat, the reader stays on the same post
// when older replies land above it, a deleted root is named as deleted, and an older server
// without the key keeps the truncation note and offers no button.
async function checkChatRepliesContinuation() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const saved = sandbox.api;
  const flush = async () => {for (let i = 0; i < 30; i++) await tick();};
  const day = 1793491200;
  const base = {project_id: 101, patient_name: "合成 花子", body_state: "full", sender_name: "合成 職員",
    summary_lines: [], confirmations: [], attachments: [], metadata_flags: [], patient_context: []};
  const parent = id => ({...base, message_id: id, posted_at_ts: day + id * 10, body_text: `合成の親 ${id}`});
  const replyRow = (id, ts, card = {sender_name: "合成 職員", snippet: "合成の返信先", posted_at_ts: day, body_state: "full"}) =>
    ({...base, message_id: id, parent_id: 3, posted_at_ts: day + ts, body_text: `合成の返信 ${id}`, reply_card: card});
  let respond = null;
  const asked = [];
  sandbox.api = async (kind, values) => {
    if (kind !== "chats") return {items: [], next_cursor: null};
    asked.push({cursor: values?.cursor ?? null, replies_cursor: values?.replies_cursor ?? null});
    return respond(values || {});
  };
  const original = Element.prototype.getBoundingClientRect;
  try {
    const firstPage = {items: [parent(10), parent(9), parent(8)], next_cursor: "c1",
      replies: [replyRow(50, 95), replyRow(51, 85, {sender_name: "合成 職員", snippet: "合成の消えた本文", posted_at_ts: day, body_state: "deleted"})],
      replies_truncated: true, replies_next_cursor: "r1"};
    respond = () => firstPage;
    run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; hc.actor = null; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
    run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; state.chatCols = []');
    sandbox.location.hash = "";
    await run('setScreen("chats")');
    await flush();
    const feedEl = () => byId("timeline").querySelector(".chat-feed");
    const ids = () => run('chatColumnState.get("feed").items.map(row => row.message_id).join(",")');
    assert.equal(ids(), "10,50,9,51,8", "first-page replies merge by their own time");
    const button = () => feedEl().querySelector(".chat-replies-more");
    assert.ok(button() && !button().hidden, "a truncated window offers the earlier replies");
    assert.equal(button().textContent, "以前の返信を表示");
    assert.match(content(feedEl().querySelector(".chat-replies-note")), /以前の返信は、読み込むと/, "the note says where earlier replies land");
    const deleted = feedEl().querySelector('[data-message="101:51"]');
    assert.match(content(deleted), /削除された投稿への返信です/, "a deleted root is named as deleted");
    assert.ok(!content(deleted).includes("合成の消えた本文"), "the deleted root's text is not repeated");
    assert.ok(!content(deleted).includes("返信先の本文は未取得"), "a deleted root is not called unfetched");

    // Layout stub: cards stack 100px apart inside the column's scroll port.
    Element.prototype.getBoundingClientRect = function () {
      if (this.className.split(" ").includes("chat-col-posts")) return {top: 0, bottom: 600};
      const posts = this.closest(".chat-col-posts");
      if (!posts || !this.className.split(" ").includes("post")) return {top: 0, bottom: 0};
      const at = posts.querySelectorAll(".post").indexOf(this);
      return {top: at * 100 - posts.scrollTop, bottom: at * 100 + 100 - posts.scrollTop};
    };
    const postsEl = feedEl().querySelector(".chat-col-posts");
    postsEl.scrollTop = 250;
    run('chatColumnState.get("feed").scrollTop = 250');
    const anchorTop = () => feedEl().querySelector('[data-message="101:9"]').getBoundingClientRect().top;
    assert.equal(anchorTop(), -50, "the reader sits inside post 9");

    // Earlier replies: one lands above the reader, one repeats a row the column holds.
    respond = values => {
      assert.equal(values.replies_cursor, "r1", "the replies page asks with the replies cursor");
      assert.equal(values.cursor, undefined, "the replies page never sends the parents' cursor");
      return {items: [], next_cursor: null, replies: [replyRow(52, 97), replyRow(50, 95)], replies_next_cursor: "r2"};
    };
    button().onclick();
    await flush();
    assert.equal(ids(), "10,52,50,9,51,8", "the earlier reply merges once, in time order");
    assert.equal(run('chatColumnState.get("feed").cursor'), "c1", "the parents' cursor stays where it was");
    assert.equal(run('chatColumnState.get("feed").repliesCursor'), "r2", "the replies cursor advances");
    assert.equal(anchorTop(), -50, "the reader stays on the same post after rows land above it");

    // Paging parents keeps the replies position; the parents' page carries no replies.
    respond = values => {
      assert.equal(values.cursor, "c1");
      assert.equal(values.replies_cursor, undefined, "a parent page never sends the replies cursor");
      return {items: [parent(7)], next_cursor: null, replies: [], replies_next_cursor: null};
    };
    feedEl().querySelector(".chat-more").onclick();
    await flush();
    assert.equal(ids(), "10,52,50,9,51,8,7");
    assert.equal(run('chatColumnState.get("feed").repliesCursor'), "r2", "parent paging leaves the replies cursor");
    assert.ok(!button().hidden, "earlier replies are still offered");

    // The last replies page ends the continuation: no button, no note.
    respond = () => ({items: [], next_cursor: null, replies: [replyRow(53, 60)], replies_next_cursor: null});
    button().onclick();
    await flush();
    assert.equal(ids(), "10,52,50,9,51,8,7,53", "the last replies page lands in time order");
    assert.ok(button().hidden, "an exhausted continuation hides the button");
    assert.ok(!feedEl().querySelector(".chat-replies-note"), "and drops the note");
    // A refresh re-reads the first page; the reader's exhausted replies position survives.
    respond = () => firstPage;
    await run("refreshChatDeck()");
    await flush();
    assert.ok(button().hidden, "a refresh does not reopen replies already read to the end");
    delete Element.prototype.getBoundingClientRect;

    // A replies cursor from another generation restarts the column from its first page.
    run('chatColumnState.clear()');
    await run('setScreen("patients", {view: "mcs"})');
    await run('setScreen("chats")');
    await flush();
    assert.ok(!button().hidden);
    asked.length = 0;
    respond = values => {
      if (values.replies_cursor) throw Object.assign(new Error("合成 世代違い"), {code: "cursor_scope_or_generation_changed"});
      return firstPage;
    };
    button().onclick();
    await flush();
    assert.deepEqual(asked, [{cursor: null, replies_cursor: "r1"}, {cursor: null, replies_cursor: null}], "a stale replies cursor restarts from the first page");
    assert.equal(run('chatColumnState.get("feed").repliesCursor'), "r1", "the fresh first page sets the continuation again");

    // An older server: truncation without the continuation key keeps the note, no button.
    run('chatColumnState.clear()');
    respond = () => ({items: [parent(10)], next_cursor: null, replies: [replyRow(50, 95)], replies_truncated: true});
    await run('setScreen("patients", {view: "mcs"})');
    await run('setScreen("chats")');
    await flush();
    assert.ok(button().hidden, "no continuation button without the key");
    assert.match(content(feedEl().querySelector(".chat-replies-note")), /古い返信はここに並びきらない/, "the truncation note stays");
    const quote = feedEl().querySelector('[data-message="101:50"]');
    assert.match(content(quote), /合成の返信先/, "a live root still quotes its opening");
  } finally {
    if (original) Element.prototype.getBoundingClientRect = original;
    else delete Element.prototype.getBoundingClientRect;
    sandbox.api = saved;
    await run('setScreen("patients", {view: "mcs"})');
  }
}

async function checkChatSavedTray() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const flush = async () => {for (let i = 0; i < 60; i++) await tick();};
  const saved = {api: sandbox.api, generation: run("state.generation")};
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; hc.actor = null; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  run('state.generation = "g-tray-1"; pendingSnapshot(null)');
  const day = 1793491200;
  // Chart A has two rooms (101 medical, 102 patient side); 103 is another person with the same
  // name; 104 is a facility's shared room.
  const names = {101: "合成 花子", 102: "合成 花子", 103: "合成 花子", 104: "合成 施設"};
  const post = (id, project) => ({project_id: project, message_id: id, parent_id: null, patient_name: names[project],
    posted_at_ts: day + id, body_state: "full", body_text: `合成の本文 ${id}`, sender_name: "合成 職員", profession: "看護師",
    change_observed_at: null, deleted_observed_at: null,
    summary_lines: [], summary_zones: [{key: "condition", label: "🩺", total: 1, items: [{text: `状態 ${id}`}]}],
    confirmations: [], attachments: [], metadata_flags: [], patient_context: []});
  sandbox.trayRows = [
    {project_id: 101, project_ids: [101, 102], patient_name: names[101], message_count: 2},
    {project_id: 103, patient_name: names[103], message_count: 1},
    {project_id: 104, patient_name: names[104], is_group: true, group_name: "合成 施設", message_count: 1}];
  // What a fresh read of each post returns now; an Error is a refused read.
  const current = {"101:1": post(1, 101), "102:2": post(2, 102), "103:3": post(3, 103), "104:4": post(4, 104), "101:5": post(5, 101)};
  const evidence = [];
  sandbox.api = async (kind, values) => {
    // A patient column reads only its own rooms, as the server answers.
    if (kind === "chats") {
      const rows = [post(5, 101), post(4, 104), post(3, 103), post(2, 102), post(1, 101)];
      return {items: values?.project ? rows.filter(row => row.project_id === Number(values.project)) : rows, next_cursor: null, replies: []};
    }
    if (kind === "evidence") {
      evidence.push(`${values.project}:${values.message}`);
      const answer = current[`${values.project}:${values.message}`];
      if (answer instanceof Error) throw answer;
      return {message: {...answer}};
    }
    return {items: [], next_cursor: null};
  };
  sandbox.location.hash = "";
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; chatWorkspace.epoch = null; state.chatCols = []; chatSavedPosts.clear()');
  try {
    await run('setScreen("chats")');
    run("state.patients = trayRows.map(row => ({...row})); patientList()");
    await flush();
    const feedEl = byId("timeline").querySelector(".chat-feed");
    const save = key => feedEl.querySelectorAll(".chat-save").find(node => node.dataset.key === key);
    const tray = () => byId("chat-tray");
    const row = key => tray().querySelector(`.chat-tray-row[data-key="${key}"]`);
    const pick = key => row(key).querySelector(".chat-tray-pick");
    const opener = feedEl.querySelector(".chat-saved-open");
    const openTray = async () => {opener.focus(); opener.onclick(); await flush();};

    // Saving keeps a reference only: no text, no name.
    for (const key of ["101:1", "102:2", "103:3", "104:4"]) save(key).onclick();
    assert.equal(run("chatSavedPosts.size"), 4, "saves register in memory");
    assert.equal(save("101:1").getAttribute("aria-pressed"), "true", "the toggle reflects the state");
    assert.deepEqual(Object.keys(run('chatSavedPosts.get("101:1")')).sort(), ["changedAt", "generation", "message", "parent", "project", "savedAt"],
      "a saved post is a reference: room, post, parent, generation and the observed-change mark");
    assert.doesNotMatch(run("JSON.stringify([...chatSavedPosts.values()])"), /合成/, "no text or name is kept");
    assert.match(content(opener), /保存 4/, "the opener counts the saved posts");

    // Every opening reads each reference again; the tray says how long saves live.
    await openTray();
    assert.deepEqual([...evidence].sort(), ["101:1", "102:2", "103:3", "104:4"], "opening the tray reads every saved post again");
    assert.match(content(tray()), /このタブだけ[\s\S]*閉じると消え/, "the tray says the saves live in this tab only");
    assert.match(content(row("101:1")), /合成 花子[\s\S]*合成 職員[\s\S]*状態 1/, "rows show the patient, the sender and the zone line");
    const compare = tray().querySelector(".chat-tray-compare");
    assert.equal(compare.disabled, true, "comparison needs two picks");
    // Only two posts of one patient's own chat compare: rooms of one chart yes; a same-named other
    // person or a facility's shared room no.
    pick("101:1").onclick(); pick("103:3").onclick();
    assert.equal(compare.disabled, true, "a same-named other person never compares");
    assert.match(content(tray()), /比較できません/, "the tray says why");
    pick("103:3").onclick(); pick("104:4").onclick();
    assert.equal(compare.disabled, true, "a facility's shared room never compares");
    pick("104:4").onclick(); pick("102:2").onclick();
    assert.equal(compare.disabled, false, "the two rooms of one chart compare");
    evidence.length = 0;
    compare.onclick();
    await flush();
    const dialog = byId("chat-compare");
    assert.ok(dialog?.isConnected, "the comparison opens");
    assert.deepEqual([...evidence].sort(), ["101:1", "102:2"], "the comparison reads both posts again");
    const cards = dialog.querySelectorAll(".chat-compare-card");
    assert.equal(cards.length, 2, "two cards side by side");
    assert.match(content(cards[0]), /元の部屋: MCS ID 101[\s\S]*合成の本文 1/, "each card names its room and leads with the text");
    assert.match(content(cards[1]), /元の部屋: MCS ID 102/);
    for (const card of cards) {
      assert.ok(card.querySelector(".chat-compare-original"), "each card opens the original post");
      assert.ok(card.querySelector(".chat-compare-column"), "and the room's column");
    }
    dialog.querySelector(".chat-switcher-close").onclick();
    assert.equal(document.activeElement, opener, "closing the comparison returns focus to where the tray was opened");

    // A side that no longer holds is not compared; the valid side shows alone with the reason.
    await openTray();
    pick("101:1").onclick(); pick("102:2").onclick();
    current["102:2"] = {...post(2, 102), body_state: "deleted", body_text: null};
    tray().querySelector(".chat-tray-compare").onclick();
    await flush();
    assert.equal(byId("chat-compare").querySelectorAll(".chat-compare-card").length, 1, "only the valid side is shown");
    assert.match(content(byId("chat-compare")), /削除された投稿/, "the other side says why");
    run("closeChatCompare()");

    // An edit, a deletion and a refused read mark the references unusable without old text.
    current["101:1"] = {...post(1, 101), change_observed_at: day + 99, body_text: "合成の新しい本文 1"};
    current["103:3"] = Object.assign(new Error("合成の拒否"), {code: "project_not_allowed"});
    await openTray();
    assert.match(content(row("101:1")), /変更されたため/, "an edited post asks to be checked again");
    assert.equal(pick("101:1"), null, "an edited post cannot be picked");
    assert.match(content(row("102:2")), /削除された投稿/);
    assert.match(content(row("103:3")), /閲覧範囲の外/, "a refused read is out of scope");
    assert.doesNotMatch(content(tray()), /合成の本文 2|合成の本文 3/, "no old text of an unusable post shows");
    assert.ok(pick("104:4"), "a valid post can still be picked");

    // 「すべて外す」 empties the tray.
    tray().querySelector(".chat-tray-clear").onclick();
    assert.equal(run("chatSavedPosts.size"), 0, "clearing all drops every reference");
    assert.match(content(opener), /^[\s\S]*保存[\s\S]*$/);
    assert.doesNotMatch(content(opener), /保存 \d/, "the opener follows");
    run("closeChatSavedTray()");
    assert.equal(run("activeDialogs.size"), 0, "the tray does not leak as a modal");

    // A new generation keeps the references; closing the patient's column drops that patient's.
    current["101:1"] = post(1, 101); current["103:3"] = post(3, 103);
    for (const key of ["101:5", "103:3"]) save(key).onclick();
    await openTray();
    run('pendingSnapshot({generation_id: "g-tray-2", generated_at: "2026-11-07T00:00:00Z"})');
    await run("refreshChatDeck()");
    await flush();
    assert.equal(run("chatSavedPosts.size"), 2, "a new generation keeps the saved references");
    assert.ok(!tray()?.isConnected, "an open tray closes on a new generation");
    await run("openOrFocusChatColumn(101)");
    await flush();
    run("closeChatColumn(101)");
    assert.deepEqual([...run("[...chatSavedPosts.keys()]")], ["103:3"], "closing a column drops its patient's saves");
  } finally {
    sandbox.api = saved.api;
    run('closeChatSavedTray(); closeChatCompare(); chatSavedPosts.clear(); pendingSnapshot(null)');
    run("state.generation = " + JSON.stringify(saved.generation));
    await run('setScreen("patients", {view: "mcs"})');
  }
}


// Column navigation and reading state (#1061-#1063). Re-selecting an open column moves focus
// to its heading and reads nothing again; the list tells open from selected; a changed room
// set reads again; closing forgets the column and moves right → left → feed; patient and
// refused links; the phone switcher (すべて・開いている・患者検索); the reading position
// restored by post across a new generation (at most three pages, then an honest note, and a
// manual scroll stops it); and the forgetting of state on an operator, scope or generation change.
async function checkChatColumnNavigation() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const params = () => new URLSearchParams((sandbox.location.hash || "").replace(/^#/, ""));
  const saved = {api: sandbox.api, mobileColumns: sandbox.mobileColumns, generation: run("state.generation")};
  const flush = async () => {for (let i = 0; i < 60; i++) await tick();};
  const day = 1793491200;
  const names = {101: "合成 花子", 102: "合成 次郎", 103: "合成 三郎"};
  const post = (id, project = 101) => ({project_id: project, message_id: id, patient_name: names[project] || "合成 施設",
    posted_at_ts: day + id, body_state: "full", body_text: `合成 ${project}-${id}`, sender_name: "合成 職員",
    summary_lines: [], confirmations: [], attachments: [], metadata_flags: [], patient_context: []});
  const rows = {
    101: {project_id: 101, patient_name: names[101], station_name: "合成 ステーション", message_count: 3},
    102: {project_id: 102, patient_name: names[102], message_count: 2},
    103: {project_id: 103, patient_name: names[103], group_name: "合成 施設", message_count: 1},
  };
  sandbox.navRows = Object.values(rows);
  // Every chats read is recorded as "project|cursor". serve() answers it: an object at once,
  // an Error as a rejection, null holds it for the check to answer.
  const asked = [], held = [], searched = [], visits = [];
  const plain = values => ({items: [post(1, values.project ?? 101)], next_cursor: null, replies: []});
  let serve = plain;
  sandbox.api = (kind, values) => {
    if (kind === "patients") {
      searched.push(values?.q ?? null);
      return Promise.resolve({items: Object.values(rows).filter(row => !values?.q || row.patient_name.includes(values.q)), next_cursor: null});
    }
    if (kind === "hc/scope") return Promise.resolve({scope: values.scope, patients: [], projects: [101]});
    // 「前回の訪問からの変化」 reads wait for the check to answer them.
    if (kind === "hc/sheet-brief") return new Promise(resolve => visits.push({project: values.project, resolve}));
    if (kind !== "chats") return Promise.resolve({items: [], next_cursor: null});
    asked.push(`${values?.project ?? "feed"}|${values?.cursor ?? ""}`);
    const answer = serve(values || {});
    if (answer instanceof Error) return Promise.reject(answer);
    if (answer) return Promise.resolve(answer);
    return new Promise((resolve, reject) => held.push({values: {...values}, resolve, reject}));
  };
  const reads = project => asked.filter(entry => entry.startsWith(`${project}|`));
  const col = key => byId("timeline").querySelector(`.chat-col[data-chat-key="${key}"]`);
  const head = key => col(key).querySelector(".chat-col-title-button");
  const rowOf = project => byId("patients").querySelector(`.patient[data-project="${project}"]`);
  const sheet = () => document.body.querySelector(".chat-switcher");
  // Showing the screen reloads the patient list through another route; the check puts its rows back.
  const open = async hash => {
    sandbox.location.hash = hash;
    await run("restoreScreenFromHash()");
    run("state.patients = navRows.map(row => ({...row})); patientList()");
    await flush();
  };
  // Layout for the reading anchor: the posts port starts at 100px, every card is 50px tall.
  Element.prototype.getBoundingClientRect = function () {
    if (this.className.split(" ").includes("chat-col-posts")) return {top: 100, bottom: 600};
    const posts = this.closest(".chat-col-posts");
    if (!posts) return {top: 0, bottom: 0};
    const top = 100 + posts.querySelectorAll(".post").indexOf(this) * 50 - posts.scrollTop;
    return {top, bottom: top + 50};
  };
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; hc.actor = null; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  run('state.generation = "g-nav-1"; pendingSnapshot(null)');
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; chatWorkspace.epoch = null; chatWorkspace.deckLeft = 0; chatWorkspace.notice = null; state.chatCols = []; chatSavedPosts.clear()');
  try {
    // A link lists its columns in any order; the deck and the hash keep that order.
    await open("#screen=chats&cols=103,101,102");
    assert.equal(run('chatWorkspace.columns.join(",")'), "feed,p103,p101,p102", "a link's column order is kept as written");
    assert.equal(params().get("cols"), "103,101,102", "the hash keeps the same order");
    assert.match(content(head("p101")), /合成 花子[\s\S]*MCS ID 101 · 合成 ステーション/, "the heading names the MCS id and the station");
    assert.match(content(head("p103")), /合成 三郎[\s\S]*MCS ID 103 · 合成 施設/, "and the facility");

    // Ten alternations between open columns: selection and heading focus, no read again.
    const before = asked.length;
    for (let i = 0; i < 10; i++) {
      const project = i % 2 ? 102 : 101;
      await rowOf(project).onclick();
      assert.equal(run("chatWorkspace.activeKey"), `p${project}`, "the row selects its open column");
      assert.equal(document.activeElement, head(`p${project}`), "focus lands on the column's heading button");
    }
    await flush();
    assert.equal(asked.length, before, "ten alternations between open columns read nothing again");
    // The list tells the selected column from the merely open ones.
    assert.equal(rowOf(102).className, "patient selected", "the selected column's row is marked selected");
    assert.equal(rowOf(102).getAttribute("aria-current"), "true");
    assert.equal(rowOf(102).querySelector(".patient-open-mark").textContent, "表示中");
    assert.equal(rowOf(101).className, "patient open", "an open, unselected column's row is marked open");
    assert.equal(rowOf(101).getAttribute("aria-current"), "false");
    assert.equal(rowOf(101).querySelector(".patient-open-mark").textContent, "開いている");

    // The chart gains a room: the column's rows belong to the old set, so it reads again.
    const roomReads = reads(101).length;
    rows[101].project_ids = [101, 105];
    run("state.patients = navRows.map(row => ({...row})); patientList()");
    await flush();
    assert.equal(reads(101).length, roomReads + 1, "a column whose rooms changed reads again");
    run("patientList()");
    await flush();
    assert.equal(reads(101).length, roomReads + 1, "an unchanged room set reads nothing");
    assert.equal(run('chatWorkspace.columns.join(",")'), "feed,p103,p101,p102", "the column keeps its place");

    // Closing moves right, else left, else to the feed; focus follows to that heading.
    await rowOf(101).onclick();
    run("closeChatColumn(101)");
    assert.equal(run("chatWorkspace.activeKey"), "p102", "the right neighbour takes the selection");
    assert.equal(document.activeElement, head("p102"), "focus follows to its heading");
    assert.equal(run('chatColumnState.has("p101")'), false, "closing forgets the column");
    assert.equal(rowOf(101).className, "patient", "a closed column's row loses its mark");
    assert.equal(rowOf(101).querySelector(".patient-open-mark"), null);
    run("closeChatColumn(102)");
    assert.equal(run("chatWorkspace.activeKey"), "p103", "without a right neighbour the left one is selected");
    assert.equal(document.activeElement, head("p103"));
    run("closeChatColumn(103)");
    assert.equal(run("chatWorkspace.activeKey"), "feed", "the last patient column hands over to the feed");
    assert.equal(document.activeElement, head("feed"));
    // Closing also stops the column's 「前回の訪問からの変化」 read.
    await run("openOrFocusChatColumn(102)");
    await flush();
    run('globalThis.visitAborted = false; chatColumnState.get("p102").visitChanges = {controller: {abort() {visitAborted = true;}}}');
    run("closeChatColumn(102)");
    assert.equal(run("visitAborted"), true, "closing aborts the visit-change read");

    // A patient link selects that column; a column the server refuses closes to the feed.
    await open("#screen=chats&cols=101&project=103");
    assert.equal(run('chatWorkspace.columns.join(",")'), "feed,p101,p103");
    assert.equal(run("chatWorkspace.activeKey"), "p103", "a patient link selects that patient's column");
    serve = values => values.project === 999 ? Object.assign(new Error("合成の拒否"), {code: "project_not_allowed"}) : plain(values);
    await open("#screen=chats&cols=101,999&project=999");
    assert.equal(run('chatWorkspace.columns.join(",")'), "feed,p101", "the refused column closes");
    assert.equal(run("chatWorkspace.activeKey"), "feed", "the deck falls back to all patients");
    assert.match(content(col("feed")), /MCS ID 999 の列は開けないため閉じました。/, "the feed says which column closed");
    assert.equal(params().get("cols"), "101", "the refused id leaves the link");
    serve = plain;

    // Phone: only the selected column is operable; the switcher has three sections.
    sandbox.mobileColumns = () => true;
    await open("#screen=chats&cols=101,102&project=101");
    assert.equal(run("chatWorkspace.activeKey"), "p101");
    assert.equal(col("p101").inert, false, "the selected column stays operable");
    assert.equal(col("p102").inert, true, "hidden columns are inert on a phone");
    assert.equal(col("feed").inert, true);
    head("p101").focus();
    head("p101").onclick();
    assert.ok(sheet(), "the heading opens the switcher on a phone");
    assert.deepEqual(sheet().querySelectorAll("h3").map(node => node.textContent), ["すべて", "開いている患者", "患者検索"],
      "the switcher offers all patients, the open columns and a patient search");
    const openRows = sheet().querySelectorAll(".chat-switcher-section")[1].querySelectorAll(".chat-switcher-row");
    assert.equal(openRows.length, 2, "one row per open patient column");
    assert.match(content(openRows[0]), /合成 花子[\s\S]*MCS ID 101 \/ 105 · 合成 ステーション[\s\S]*表示中/, "rows carry the secondary identifiers");
    sheet().listeners.keydown({key: "Escape"});
    assert.equal(sheet(), null, "Esc closes the switcher");
    assert.equal(document.activeElement, head("p101"), "cancelling hands focus back to the opener");
    head("p101").onclick();
    sheet().querySelector(".chat-switcher-input").value = "三郎";
    await sheet().querySelector(".chat-switcher-search").onsubmit({preventDefault() {}});
    assert.deepEqual(searched.slice(-1), ["三郎"], "the search reuses the patients read");
    const found = sheet().querySelector(".chat-switcher-results").querySelectorAll(".chat-switcher-row");
    assert.equal(found.length, 1);
    assert.match(content(found[0]), /合成 三郎[\s\S]*MCS ID 103 · 合成 施設/, "search results carry the secondary identifiers");
    found[0].onclick();
    await flush();
    assert.equal(sheet(), null, "choosing closes the sheet");
    assert.equal(run("chatWorkspace.activeKey"), "p103", "the chosen patient's column opens and is selected");
    assert.equal(document.activeElement, head("p103"), "focus moves to the new column's heading");
    assert.equal(col("p101").inert, true, "the previous column hides");
    head("p103").onclick();
    sheet().querySelectorAll(".chat-switcher-section")[1].querySelectorAll(".chat-switcher-row")[0].onclick();
    assert.equal(run("chatWorkspace.activeKey"), "p101", "an open column is chosen from the sheet");
    assert.equal(document.activeElement, head("p101"), "focus moves to its heading");
    sandbox.mobileColumns = saved.mobileColumns;

    // An operator change forgets closed columns' state and the saved tray; open columns read again.
    await open("#screen=chats&cols=101");
    assert.equal(run('chatColumnState.has("p103")'), true, "a column left out of the link keeps its state until something forgets it");
    run('chatSavedPosts.set("101:1", chatSaveRef(chatColumnState.get("p101").items[0])); syncChatSavedBadge()');
    let opened = reads(101).length;
    run("hc.actor = 7; chatCheckEpoch()");
    await flush();
    assert.equal(run('chatColumnState.has("p103")'), false, "an operator change forgets closed columns");
    assert.equal(run("chatSavedPosts.size"), 0, "an operator change empties the saved tray");
    assert.equal(reads(101).length, opened + 1, "the open column reads again for the new operator");
    // The scope bar does the same; a column the new scope excludes is not read.
    await open("#screen=chats&cols=101,102,103");
    await open("#screen=chats&cols=101,102");
    run('chatSavedPosts.set("101:1", chatSaveRef(chatColumnState.get("p101").items[0]))');
    opened = reads(101).length;
    const outside = reads(102).length;
    await run('applyScope("合成範囲")');
    await flush();
    assert.equal(run("hc.scope"), "合成範囲");
    assert.equal(run('chatColumnState.has("p103")'), false, "a scope change forgets closed columns");
    assert.equal(run("chatSavedPosts.size"), 0, "a scope change empties the saved tray");
    assert.equal(reads(101).length, opened + 1, "the open column reads again in the new scope");
    assert.equal(reads(102).length, outside, "a column outside the new scope is not read");
    await run('applyScope("all")');
    await flush();

    // The reading position is a post: after a new generation the window restarts and the post
    // is searched for over the next pages, then the reader is put back at the same offset.
    run("closeChatColumn(101)");
    serve = values => values.project === 101 ? {items: [post(5), post(4), post(3)], next_cursor: "a1", replies: []} : plain(values);
    await open("#screen=chats&cols=101,102");
    await open("#screen=chats&cols=101");
    let posts = col("p101").querySelector(".chat-col-posts");
    posts.scrollTop = 50;
    posts.listeners.scroll({});
    assert.equal(run('chatColumnState.get("p101").anchor.message'), "101:4", "the anchor is the first post in view");
    run('chatSavedPosts.set("101:5", chatSaveRef(chatColumnState.get("p101").items[0]))');
    const pagesOf = {"": [[9, 8, 7], "b1"], b1: [[6, 5], "b2"], b2: [[4, 3], null]};
    serve = values => {
      if (values.project !== 101) return plain(values);
      const [ids, next] = pagesOf[values.cursor ?? ""];
      return {items: ids.map(id => post(id)), next_cursor: next, replies: []};
    };
    opened = asked.length;
    run('pendingSnapshot({generation_id: "g-nav-2", generated_at: "2026-11-03T00:00:00Z"})');
    await run("refreshChatDeck()");
    await flush();
    assert.deepEqual(asked.slice(opened).filter(entry => entry.startsWith("101|")), ["101|", "101|b1", "101|b2"],
      "the old cursor is dropped and the post is searched for page by page");
    assert.equal(run('chatColumnState.get("p101").items.map(row => row.message_id).join(",")'), "9,8,7,6,5,4,3");
    assert.equal(run('chatColumnState.get("p101").seek'), null, "the search ends where the post was found");
    assert.equal(posts.scrollTop, 250, "the post is back at the same distance from the top");
    assert.equal(posts.querySelector(".chat-restore-note"), null);
    assert.equal(run('chatColumnState.has("p102")'), false, "a new generation forgets closed columns");
    assert.equal(run("chatSavedPosts.size"), 1, "the saved references stay across a generation");

    // Not found within three pages: the newest posts and an honest note; the reader's own
    // scroll clears the note.
    posts.scrollTop = 100;
    posts.listeners.scroll({});
    assert.equal(run('chatColumnState.get("p101").anchor.message'), "101:7");
    const farPages = {"": [[20, 19], "c1"], c1: [[18], "c2"], c2: [[17], "c3"], c3: [[16], "c4"], c4: [[7], null]};
    serve = values => {
      if (values.project !== 101) return plain(values);
      const [ids, next] = farPages[values.cursor ?? ""];
      return {items: ids.map(id => post(id)), next_cursor: next, replies: []};
    };
    opened = asked.length;
    run('pendingSnapshot({generation_id: "g-nav-3", generated_at: "2026-11-04T00:00:00Z"})');
    await run("refreshChatDeck()");
    await flush();
    assert.deepEqual(asked.slice(opened).filter(entry => entry.startsWith("101|")), ["101|", "101|c1", "101|c2", "101|c3"],
      "the search reads at most three more pages");
    posts = col("p101").querySelector(".chat-col-posts");
    assert.match(content(posts.querySelector(".chat-restore-note")), /元の位置を復元できません/, "a lost position says so");
    assert.equal(posts.scrollTop, 0, "and shows the newest posts");
    posts.listeners.wheel({});
    assert.equal(posts.querySelector(".chat-restore-note"), null, "the reader's own move clears the note");

    // A manual scroll during the search stops it: the pending page is drawn, nothing more is read.
    posts.listeners.scroll({});
    assert.equal(run('chatColumnState.get("p101").anchor.message'), "101:20");
    serve = values => {
      if (values.project !== 101) return plain(values);
      return values.cursor ? null : {items: [post(30), post(29)], next_cursor: "d1", replies: []};
    };
    opened = asked.length;
    run('pendingSnapshot({generation_id: "g-nav-4", generated_at: "2026-11-05T00:00:00Z"})');
    await run("refreshChatDeck()");
    await flush();
    assert.deepEqual(asked.slice(opened).filter(entry => entry.startsWith("101|")), ["101|", "101|d1"], "the search asked for the next page");
    posts = col("p101").querySelector(".chat-col-posts");
    assert.ok(run('chatColumnState.get("p101").seek'), "the search is pending");
    posts.scrollTop = 37;  // a scrollbar drag: no wheel, touch or key event
    posts.listeners.scroll({});
    assert.equal(run('chatColumnState.get("p101").seek'), null, "a scroll the page did not make stops the search");
    held.shift().resolve({items: [post(28)], next_cursor: "d2", replies: []});
    await flush();
    assert.ok(!asked.includes("101|d2"), "no further page is read after the reader took over");
    assert.equal(run('chatColumnState.get("p101").restoreFailed'), false, "a stopped search is not a failure");

    // An open 「前回の訪問からの変化」 panel reads again after an operator change and once after a
    // new generation; a stopped read's late answer never lands (the harness has no AbortController).
    serve = plain;
    const toggle = () => col("p101").querySelector(".chat-visit-toggle");
    const panel = (text, project = 101) => ({patient_id: 55, mcs: {project_id: project, kind: "patient_room", since: day},
      data: {section: "changes", panel: {title: "前回の訪問からの変化", items: [{text, group: "new_report", message_id: 1}], notes: [], page: 0, pages: 1}}});
    visits.length = 0;
    toggle().onclick();
    assert.equal(visits.length, 1, "opening the panel reads it");
    visits[0].resolve(panel("合成の変化A"));
    await flush();
    assert.match(content(col("p101")), /合成の変化A/);
    run("hc.actor = 8; chatCheckEpoch()");
    await flush();
    assert.equal(visits.length, 2, "an operator change reads the open panel again");
    assert.doesNotMatch(content(col("p101")), /合成の変化A/, "the previous operator's changes are gone");
    run('pendingSnapshot({generation_id: "g-nav-5", generated_at: "2026-11-06T00:00:00Z"})');
    await run("refreshChatDeck()");
    await flush();
    assert.equal(visits.length, 3, "a refresh with a new generation reads the open panel exactly once");
    visits[1].resolve(panel("合成の古い変化"));
    await flush();
    assert.doesNotMatch(content(col("p101")), /合成の古い変化/, "a stopped read's late answer never lands");
    visits[2].resolve(panel("合成の変化C"));
    await flush();
    assert.match(content(col("p101")), /合成の変化C/, "the current read fills the panel");

    // The deck's horizontal position comes back when the screen is shown again.
    const deck = byId("timeline");
    deck.scrollLeft = 320;
    deck.listeners.scroll({});
    await run('setScreen("patients", {view: "mcs"})');
    deck.scrollLeft = 0;  // a browser resets it when the deck is emptied
    await run('setScreen("chats")');
    await flush();
    assert.equal(deck.scrollLeft, 320, "the deck scrolls back to where it was");
  } finally {
    delete Element.prototype.getBoundingClientRect;
    sandbox.api = saved.api;
    sandbox.mobileColumns = saved.mobileColumns;
    for (const entry of held.splice(0)) entry.resolve({items: [], next_cursor: null, replies: []});
    for (const entry of visits.splice(0)) entry.resolve({});
    run('hc.actor = null; hc.scope = "all"; chatWorkspace.notice = null; chatWorkspace.deckLeft = 0; pendingSnapshot(null); chatSavedPosts.clear()');
    run("state.generation = " + JSON.stringify(saved.generation));
    sandbox.location.hash = "";
    await run('setScreen("patients", {view: "mcs"})');
  }
}

// A4-3 (#1062): crossing the 899/900px breakpoint goes through chat.js's own media-query
// listener (the harness answers that one query), not a replaced mobileColumns(): at 899px
// only the selected column shows and the others leave focus and reading; back at 900px every
// column shows again in the same order with the same link, and nothing already read reads again.
async function checkChatMobileBreakpoint() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const params = () => new URLSearchParams((sandbox.location.hash || "").replace(/^#/, ""));
  const flush = async () => {for (let i = 0; i < 60; i++) await tick();};
  const saved = {api: sandbox.api, mobileColumns: sandbox.mobileColumns};
  const names = {101: "合成 花子", 102: "合成 次郎"};
  sandbox.breakpointRows = Object.entries(names).map(([id, name]) => ({project_id: Number(id), patient_name: name, message_count: 1}));
  const asked = [];
  sandbox.api = (kind, values) => {
    if (kind === "patients") return Promise.resolve({items: sandbox.breakpointRows, next_cursor: null});
    if (kind !== "chats") return Promise.resolve({items: [], next_cursor: null});
    asked.push(values?.project ?? "feed");
    const project = values?.project ?? 101;
    return Promise.resolve({items: [{project_id: project, message_id: 1, patient_name: names[project], posted_at_ts: 1793491200,
      body_state: "full", body_text: "合成", sender_name: "合成 職員", summary_lines: [], confirmations: [], attachments: [],
      metadata_flags: [], patient_context: []}], next_cursor: null, replies: []});
  };
  const col = key => byId("timeline").querySelector(`.chat-col[data-chat-key="${key}"]`);
  const hidden = key => col(key).classList.contains("chat-col-hidden");
  const order = () => byId("timeline").querySelectorAll(".chat-col").map(node => node.dataset.chatKey).join(",");
  sandbox.mobileColumns = originalMobileColumns;
  chatBreakpoint.matches = false;
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; hc.actor = null; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; chatWorkspace.epoch = null; chatWorkspace.maximized = null; chatWorkspace.restore = null; chatWorkspace.feedCollapsed = false; chatWorkspace.notice = null; state.chatCols = []; chatSavedPosts.clear()');
  try {
    assert.equal(chatBreakpoint.listeners.size > 0, true, "chat.js listens to the 899px media query");
    sandbox.location.hash = "#screen=chats&cols=101,102";
    await run("restoreScreenFromHash()");
    run("state.patients = breakpointRows.map(row => ({...row})); patientList()");
    await flush();
    await run("focusChatColumn(101)");
    await flush();
    assert.equal(order(), "feed,p101,p102");
    assert.deepEqual(["feed", "p101", "p102"].map(hidden), [false, false, false], "at 900px every column shows");
    const reads = asked.length;

    chatBreakpoint.change(true);
    await flush();
    assert.equal(document.body.classList.contains("chat-mobile"), true, "899px is the phone layout");
    assert.deepEqual(["feed", "p101", "p102"].map(hidden), [true, false, true], "only the selected column shows");
    assert.equal(col("p102").inert, true, "a hidden column leaves focus and reading");
    assert.equal(col("p101").inert, false);
    assert.equal(params().get("cols"), "101,102", "the link keeps every column");

    chatBreakpoint.change(false);
    await flush();
    assert.equal(document.body.classList.contains("chat-mobile"), false, "900px is the PC layout again");
    assert.deepEqual(["feed", "p101", "p102"].map(hidden), [false, false, false], "every column shows again");
    assert.equal(col("p102").inert, false);
    assert.equal(order(), "feed,p101,p102", "the column order survives the round trip");
    assert.equal(params().get("cols"), "101,102");
    assert.equal(run("chatWorkspace.activeKey"), "p101", "the selection survives the round trip");
    assert.equal(asked.length, reads, "crossing the breakpoint and back reads nothing already read");
  } finally {
    chatBreakpoint.matches = false;
    sandbox.api = saved.api;
    sandbox.mobileColumns = saved.mobileColumns;
    run('state.patients = []; document.body.classList.remove("chat-mobile")');
    sandbox.location.hash = "";
    await run('setScreen("patients", {view: "mcs"})');
  }
}


// A4-4 (#1063): an operator change made through the account menu's select (its own
// onchange, wired when the staff session starts) forgets the previous operator's deck state
// exactly like the scope bar: closed columns and the saved tray go, the open column reads
// again; choosing the same operator again changes nothing.
async function checkChatActorSelect() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const flush = async () => {for (let i = 0; i < 60; i++) await tick();};
  // The notification center restarts on the same change; it has its own checks and is held still here.
  const saved = {api: sandbox.api, actor: run("hc.actor"), notifications: sandbox.startNotificationCenter};
  sandbox.startNotificationCenter = () => {};
  const names = {101: "合成 花子", 102: "合成 次郎"};
  sandbox.actorRows = Object.entries(names).map(([id, name]) => ({project_id: Number(id), patient_name: name, message_count: 1}));
  const asked = [];
  sandbox.api = (kind, values) => {
    if (kind === "patients") return Promise.resolve({items: sandbox.actorRows, next_cursor: null});
    if (kind !== "chats") return Promise.resolve({items: [], next_cursor: null});
    asked.push(values?.project ?? "feed");
    const project = values?.project ?? 101;
    return Promise.resolve({items: [{project_id: project, message_id: 1, patient_name: names[project], posted_at_ts: 1793491200,
      body_state: "full", body_text: "合成", sender_name: "合成 職員", summary_lines: [], confirmations: [], attachments: [],
      metadata_flags: [], patient_context: []}], next_cursor: null, replies: []});
  };
  const reads = project => asked.filter(entry => entry === project).length;
  const open = async hash => {
    sandbox.location.hash = hash;
    await run("restoreScreenFromHash()");
    run("state.patients = actorRows.map(row => ({...row})); patientList()");
    await flush();
  };
  const select = byId("hc-actor");
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; hc.actor = null; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; chatWorkspace.epoch = null; chatWorkspace.maximized = null; chatWorkspace.restore = null; chatWorkspace.notice = null; state.chatCols = []; chatSavedPosts.clear()');
  select.value = "";
  try {
    assert.equal(typeof select.onchange, "function", "the staff session start wires the operator select");
    await open("#screen=chats&cols=101,102");
    await open("#screen=chats&cols=101");
    assert.equal(run('chatColumnState.has("p102")'), true, "a column left out of the link keeps its state until something forgets it");
    run('chatSavedPosts.set("101:1", chatSaveRef(chatColumnState.get("p101").items[0])); syncChatSavedBadge()');
    let opened = reads(101);
    select.value = "7";
    await select.onchange();
    await flush();
    assert.equal(run("hc.actor"), 7, "the select sets the operator");
    assert.equal(run('chatColumnState.has("p102")'), false, "an operator change from the select forgets closed columns");
    assert.equal(run("chatSavedPosts.size"), 0, "and empties the saved tray");
    assert.equal(reads(101), opened + 1, "the open column reads again for the new operator");
    opened = reads(101);
    select.value = "7";
    await select.onchange();
    await flush();
    assert.equal(reads(101), opened, "choosing the same operator again reads nothing");
    select.value = "";
    await select.onchange();
    await flush();
    assert.equal(run("hc.actor"), null, "clearing the select leaves no operator");
    assert.equal(reads(101), opened + 1, "the open column reads again without an operator");
  } finally {
    sandbox.api = saved.api;
    sandbox.startNotificationCenter = saved.notifications;
    select.value = "";
    run(`hc.actor = ${JSON.stringify(saved.actor)}; state.patients = []; chatSavedPosts.clear()`);
    sandbox.location.hash = "";
    await run('setScreen("patients", {view: "mcs"})');
  }
}

// Refresh differences and the visit-change panel (#1067). The pill counts by kind — new posts,
// replies, late records, posts without a known time, edits, deletions, summaries made again —
// and claims no number when the old newest post is no longer on the first page; that window
// restarts instead of keeping a hole. The visit panel names its start and rule, pages through
// the same generation, reads a chosen period through the room's panel route, and says what it
// cannot link or count.
async function checkChatChangeKinds() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const flush = async () => {for (let i = 0; i < 60; i++) await tick();};
  const saved = {api: sandbox.api};
  const day = 1793491200;
  const post = (id, ts = day + id, extra = {}) => ({project_id: 101, message_id: id, parent_id: null, patient_name: "合成 花子",
    posted_at_ts: ts, body_state: "full", body_text: `合成 ${id}`, sender_name: "合成 職員",
    summary_lines: [`要約 ${id}`], summary_zones: [], confirmations: [], attachments: [], metadata_flags: [], patient_context: [], ...extra});
  const reply = (id, ts) => ({...post(id, ts), parent_id: 1});
  const range = (hi, lo) => Array.from({length: hi - lo + 1}, (_, i) => hi - i);
  let page = null;
  const calls = [];
  sandbox.api = async (kind, values) => {
    calls.push([kind, {...values}]);
    if (kind === "chats") return typeof page === "function" ? page(values) : page;
    if (kind === "hc/sheet-brief" || kind === "panel") return sandbox.visitAnswer(kind, values);
    return {items: [], next_cursor: null};
  };
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; hc.actor = null; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; chatWorkspace.epoch = null; state.chatCols = []');
  sandbox.location.hash = "";
  try {
    // Fifty posts 100..51 and the newest reply 400; more lies beyond both. Post 96 has no summary
    // yet and post 95 no body yet: their first summary and first body are neither re-analysis nor edit.
    const early = id => id === 96 ? post(96, day + 96, {summary_lines: [], summary_state: "pending"})
      : id === 95 ? post(95, day + 95, {body_state: "missing", body_text: null}) : post(id);
    page = {items: range(100, 51).map(early), next_cursor: "c1", replies: [reply(400, day + 400)],
      replies_truncated: true, replies_next_cursor: "r1"};
    await run('setScreen("chats")');
    await flush();
    const feed = () => run('chatColumnState.get("feed")');
    const pill = () => byId("timeline").querySelector(".chat-feed").querySelector(".chat-new-pill");
    const ids = () => run('chatColumnState.get("feed").items.filter(row => !row.parent_id).map(row => row.message_id).join(",")');
    assert.equal(feed().items.length, 51);
    run('chatColumnState.get("feed").scrollTop = 500');  // the reader is down the column

    // The old newest post is on the new page: exact counts, one per kind.
    page = {items: [post(101), post(200, null), post(100), post(99, day + 99, {body_text: "合成 99 訂正"}),
      post(98, day + 98, {body_state: "deleted", body_text: null}), post(97, day + 97, {summary_lines: ["要約 97 再解析"]}),
      post(40), ...range(96, 54).map(id => post(id))], next_cursor: "c1", replies: [reply(401, day + 401), reply(400, day + 400)],
      replies_truncated: true, replies_next_cursor: "r1"};
    await run("refreshChatDeck()");
    await flush();
    assert.equal(content(pill()).trim(),
      "↑ 新しい投稿 1件・返信 1件・あとから届いた記録 1件・投稿日時が不明な記録 1件・編集 1件・削除 1件・要約の更新 1件",
      "every kind is counted apart; a re-analysis and an unknown time are never new posts");
    assert.equal(feed().cursor, "c1", "a joined window keeps paging from its end");
    // A second refresh before the pill is read counts each post once: 99 edited again stays one edit.
    page = {...page, items: page.items.map(row => row.message_id === 99 ? {...row, body_text: "合成 99 再訂正"} : row)};
    await run("refreshChatDeck()");
    await flush();
    assert.equal(content(pill()).trim(),
      "↑ 新しい投稿 1件・返信 1件・あとから届いた記録 1件・投稿日時が不明な記録 1件・編集 1件・削除 1件・要約の更新 1件",
      "a post changed twice before acknowledging counts once");
    run("chatClearDiff(chatColumnState.get('feed')); syncChatNewPill(chatColumnState.get('feed'))");

    // More than a page arrived: the old newest post is gone from the first page.
    page = {items: range(300, 251).map(id => post(id)), next_cursor: "c9", replies: [reply(401, day + 401)],
      replies_truncated: true, replies_next_cursor: "r1"};
    await run("refreshChatDeck()");
    await flush();
    assert.equal(content(pill()).trim(), "↑ 更新あり（件数は確認できません）", "no number is claimed when the old head is not found");
    assert.equal(ids(), range(300, 251).join(","), "the window restarts from the new page instead of keeping a hole");
    assert.equal(feed().cursor, "c9", "paging continues from the new page");
    // At the top the reader sees the news; the uncertain mark clears like new posts do.
    const postsEl = byId("timeline").querySelector(".chat-feed").querySelector(".chat-col-posts");
    postsEl.scrollTop = 0;
    postsEl.listeners.scroll({});
    assert.equal(pill(), null, "reaching the top acknowledges the update");

    // The newest reply page no longer holds the old newest reply: replies are unknown too.
    run('chatColumnState.get("feed").scrollTop = 500');
    page = {items: range(300, 251).map(id => post(id)), next_cursor: "c9", replies: range(460, 431).map(id => reply(id, day + id)),
      replies_truncated: true, replies_next_cursor: "r7"};
    await run("refreshChatDeck()");
    await flush();
    assert.equal(content(pill()).trim(), "↑ 更新あり（件数は確認できません）", "more replies than a page: no number either");
    assert.equal(feed().repliesCursor, "r7", "the replies continue from the new page's cursor");
    run('setScreen("patients", {view: "mcs"})');

    // The visit panel: start, rule, hold, pages of the same generation, unlinkable items.
    const panelItems = (from, count, extra = {}) => Array.from({length: count}, (_, i) =>
      ({text: `合成の変化 ${from + i}`, group: "新しい報告", message_id: from + i, ...extra}));
    sandbox.visitAnswer = (kind, values) => {
      if (kind === "panel") {
        return {snapshot: {generation_id: "g-visit"}, section: "changes",
          panel: {title: "変化", head: ["前回の訪問: 合成の見出し"], items: [{text: "合成の期間の変化", group: "新しい報告"}], notes: [], page: 0, pages: 1}};
      }
      const pageNo = Number(values.page);
      return {patient_id: 55, snapshot: {generation_id: values.page === 1 && sandbox.visitMoved ? "g-other" : "g-visit"},
        mcs: {project_id: 101, kind: "patient_room", since: day, on_hold: true},
        data: {section: "changes", snapshot: {generation_id: "g-visit"},
          panel: {title: "変化", head: [], items: pageNo ? panelItems(9, 2) : [...panelItems(1, 7), {text: "合成の出典なし", group: "編集"}],
            notes: [], page: pageNo, pages: 2}}};
    };
    sandbox.location.hash = "#screen=chats&cols=101";
    page = values => ({items: [post(1)], next_cursor: null, replies: []});
    await run("restoreScreenFromHash()");
    await flush();
    const column = () => byId("timeline").querySelector('.chat-col[data-project="101"]');
    const visit = () => column().querySelector(".chat-visit");
    visit().querySelector(".chat-visit-toggle").onclick();
    await flush();
    assert.match(content(visit()), /起点: 前回の訪問（/, "the panel names its start");
    assert.match(content(visit()), /取得側の時刻/, "and how a change is judged");
    assert.match(content(visit()), /対応付けは保留中/, "a held link says so");
    assert.match(content(visit()), /根拠の投稿を特定できない項目が1件/, "items without a post say where to look");
    assert.match(content(visit().querySelector(".chat-visit-pager")), /1 \/ 2/, "the panel pages");
    calls.length = 0;
    visit().querySelector(".chat-visit-pager").querySelectorAll("button").find(node => node.textContent === "次のページ").onclick();
    await flush();
    assert.deepEqual(calls.map(([kind, values]) => [kind, values.page]), [["hc/sheet-brief", 1]], "the next page reads the same brief");
    assert.match(content(visit()), /合成の変化 9/, "the ninth change is reachable");
    assert.match(content(visit().querySelector(".chat-visit-pager")), /2 \/ 2/);
    // A page from another generation is not mixed in.
    sandbox.visitMoved = true;
    visit().querySelector(".chat-visit-pager").querySelectorAll("button").find(node => node.textContent === "前のページ").onclick();
    await flush();
    sandbox.visitMoved = false;
    assert.doesNotMatch(content(visit()), /続きを確認できませんでした/, "page 0 of the same generation is fine");
    sandbox.visitAnswer = ((inner) => (kind, values) => {
      const answer = inner(kind, values);
      if (kind === "hc/sheet-brief" && Number(values.page) === 1) answer.snapshot.generation_id = "g-other";
      return answer;
    })(sandbox.visitAnswer);
    visit().querySelector(".chat-visit-pager").querySelectorAll("button").find(node => node.textContent === "次のページ").onclick();
    await flush();
    assert.match(content(visit()), /変化の続きを確認できませんでした/, "a page of another generation is refused");
    assert.doesNotMatch(content(visit()), /合成の変化 9/);

    // A chosen period reads the room's panel route with that start and no scope argument.
    calls.length = 0;
    const select = visit().querySelector(".chat-visit-period");
    select.value = "day";
    select.onchange();
    await flush();
    const [kind, values] = calls.at(-1);
    assert.equal(kind, "panel", "a period reads the panel route");
    assert.equal(values.section, "changes");
    assert.ok(Number.isSafeInteger(values.since) && Math.abs(values.since - (Math.floor(Date.now() / 1000) - 86400)) < 120, "since is the period's start");
    assert.equal(values.scope, undefined, "the room route takes no scope argument");
    assert.match(content(visit()), /起点: .*（直近24時間）/, "the start names the chosen period");
    assert.doesNotMatch(content(visit()), /前回の訪問: 合成の見出し/, "the route's visit heading is not shown for a period");
    assert.match(content(visit()), /変化 1件/, "a personal room counts its changes");

    // A facility's shared room is not counted as the patient's changes.
    sandbox.visitAnswer = () => ({patient_id: 55, snapshot: {generation_id: "g-visit"},
      mcs: {project_id: 101, kind: "facility_group", since: null},
      data: {section: "changes", panel: {title: "変化", head: [], items: [{text: "合成の共有室の変化", group: "新しい報告", message_id: 3}], notes: [], page: 0, pages: 1}}});
    select.value = "visit";
    select.onchange();
    await flush();
    assert.match(content(visit()), /起点: 訪問の記録がないため直近7日/, "no visit on record says the fallback");
    assert.match(content(visit()), /件数としては数えません/, "a shared room is not counted as the patient's");
    assert.doesNotMatch(content(visit()), /変化 1件/);

    for (const [code, text] of [["patient_not_linked", /患者台帳と対応付いていないため/],
      ["patient_link_ambiguous", /複数の患者が対応付いているため、誰の訪問を基準にするか決められません/]]) {
      sandbox.visitAnswer = () => {throw Object.assign(new Error(code), {code});};
      select.value = "visit";
      select.onchange();
      await flush();
      assert.match(content(visit()), text);
      assert.match(content(visit()), /期間を選ぶと、その期間の変化を表示します/);
    }
  } finally {
    sandbox.api = saved.api;
    delete sandbox.visitAnswer; delete sandbox.visitMoved;
    sandbox.location.hash = "";
    await run('setScreen("patients", {view: "mcs"})');
  }
}

// The patient grouping (#1068): one group per chart across its rooms, 「投稿4・返信3」, the
// first three brief lines with the rest one key press away (what it holds is named), every
// report of a repeated sentence kept with its time, sender and room, shared and unresolved
// rooms labelled, the loaded range always stated, and each arrangement keeping its place.
async function checkChatPatientBrief() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const flush = async () => {for (let i = 0; i < 60; i++) await tick();};
  const saved = {api: sandbox.api};
  const day = 1793491200;
  const zone = (key, text) => ({key, label: key, total: 1, items: [{text}]});
  const post = (id, project, sender, zones = [], extra = {}) => ({project_id: project, message_id: id, parent_id: null,
    patient_name: "合成 花子", posted_at_ts: day + id * 60, body_state: "full", body_text: `合成 ${id}`, sender_name: sender,
    summary_lines: zones.length ? ["合成の要約"] : [], summary_zones: zones, confirmations: [], attachments: [], metadata_flags: [],
    patient_context: [], ...extra});
  const rows = [
    post(1, 101, "合成 職員A", [zone("action", "合成 依頼1"), zone("condition", "残薬あり")]),
    post(2, 101, "合成 職員B", [zone("action", "合成 依頼2")]),
    post(3, 102, "合成 職員C", [zone("action", "合成 依頼3"), zone("condition", "残薬あり")]),
    post(4, 101, "合成 職員A", [zone("action", "合成 依頼4（条件つき）"), zone("unverified", "合成 確かめる")], {urgency: {review: true, review_label: "要確認"}}),
    {...post(5, 101, "合成 職員B"), parent_id: 1}, {...post(6, 102, "合成 職員C"), parent_id: 1}, {...post(7, 101, "合成 職員A"), parent_id: 1},
    {...post(8, 103, "合成 職員D"), patient_name: "合成 不明"}, {...post(9, 104, "合成 職員E"), patient_name: "合成 施設"}];
  sandbox.briefRows = [{project_id: 101, project_ids: [101, 102], patient_name: "合成 花子", message_count: 7},
    {project_id: 104, patient_name: "合成 施設", is_group: true, group_name: "合成 施設", message_count: 1}];
  sandbox.api = async kind => kind === "chats"
    ? {items: rows.filter(row => !row.parent_id).reverse(), replies: rows.filter(row => row.parent_id).reverse(), next_cursor: "c1", replies_next_cursor: null}
    : {items: [], next_cursor: null};
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; hc.actor = null; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; chatWorkspace.epoch = null; state.chatCols = []');
  sandbox.location.hash = "";
  try {
    await run('setScreen("chats")');
    run("state.patients = briefRows.map(row => ({...row})); patientList()");
    await flush();
    const feedEl = () => byId("timeline").querySelector(".chat-feed");
    const posts = () => feedEl().querySelector(".chat-col-posts");
    const view = mode => feedEl().querySelectorAll(".chat-feed-view").find(node => node.dataset.feedView === mode);
    posts().scrollTop = 120;
    posts().listeners.scroll({});
    view("patient").onclick();
    assert.equal(posts().scrollTop, 0, "the grouping opens at its own top");
    assert.match(content(feedEl().querySelector(".chat-group-scope")), /読込み済みの範囲（投稿6件・返信3件）[\s\S]*続きは投稿順の表示で/,
      "the loaded range is always stated, parents and replies apart");
    const groups = feedEl().querySelectorAll(".chat-group");
    const chart = groups.find(card => content(card).includes("合成 依頼4"));
    assert.ok(chart, "the chart's two rooms are one group");
    assert.match(content(chart.querySelector(".chat-group-meta")), /投稿4・返信3/, "parents and replies are counted apart");
    assert.match(content(chart.querySelector(".chat-group-meta")), /緊急・要確認 1件/, "posts marked for review are counted");
    assert.match(content(chart), /うち3件は要約を確認できません/, "replies without a confirmed summary are counted too");
    let lines = chart.querySelectorAll(".chat-group-line");
    assert.equal(lines.length, 3, "three brief lines lead");
    const more = chart.querySelector(".chat-group-more");
    assert.equal(more.tagName, "button", "the rest is a button, reachable by keyboard");
    assert.equal(more.textContent, "ほか3件の要点を表示（依頼 1件・原文で確かめる 1件）", "the hidden lines name the requests and checks they hold");
    assert.equal(more.getAttribute("aria-expanded"), "false");
    more.onclick();
    const chartNow = () => feedEl().querySelectorAll(".chat-group").find(card => content(card).includes("合成 依頼4"));
    lines = chartNow().querySelectorAll(".chat-group-line");
    assert.equal(lines.length, 6, "every brief line is reachable");
    const repeated = lines.find(line => content(line).includes("残薬あり"));
    assert.match(content(repeated.querySelector(".chat-group-jump")), /MCS ID 102/, "the newest report names its time, sender and room");
    assert.match(content(repeated.querySelector(".chat-group-jump")), /合成 職員C/);
    const older = repeated.querySelectorAll(".chat-group-ref");
    assert.equal(older.length, 1, "the same sentence from another post keeps its own reference");
    assert.match(older[0].textContent, /合成 職員A · MCS ID 101/, "with its own sender and room");
    assert.equal(chartNow().querySelector(".chat-group-more").getAttribute("aria-expanded"), "true");
    // The related posts open as the seven separate posts, none merged away.
    chartNow().querySelectorAll("button").find(node => /関連投稿7件/.test(node.textContent)).onclick();
    const keys = chartNow().querySelectorAll(".post").map(card => card.dataset.message).sort();
    assert.deepEqual(keys, ["101:1", "101:2", "101:4", "101:5", "101:7", "102:3", "102:6"], "all seven posts stay reachable");
    // Shared and unresolved rooms are their own groups and say so.
    assert.match(content(feedEl().querySelectorAll(".chat-group").find(card => content(card).includes("合成 施設"))), /施設の共有部屋/);
    assert.match(content(feedEl().querySelectorAll(".chat-group").find(card => content(card).includes("合成 不明"))), /患者を確認できない部屋/);
    const timeless = run('chatPatientGroups([{project_id: 999, message_id: 99, patient_name: "合成 時刻不明", posted_at_ts: null, body_state: "full"}])');
    assert.equal(timeless[0].latest, null, "a group with no known post time has no epoch-zero latest time");
    // Each arrangement keeps its place.
    posts().scrollTop = 40;
    posts().listeners.scroll({});
    view("time").onclick();
    assert.equal(posts().scrollTop, 120, "the time order returns to where the reader was");
    view("patient").onclick();
    assert.equal(posts().scrollTop, 40, "and the grouping to its own place");
  } finally {
    sandbox.api = saved.api;
    run('chatColumnState.get("feed").feedView = "time"');
    await run('setScreen("patients", {view: "mcs"})');
  }
}

async function checkChatFilters() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const flush = async () => {for (let i = 0; i < 60; i++) await tick();};
  const saved = {api: sandbox.api};
  const day = 1793491200;
  const zone = (key, text) => ({key, label: key, total: 1, items: [{text}]});
  const post = (id, zones = [], extra = {}) => ({project_id: 101, message_id: id, parent_id: null, patient_name: "合成 花子",
    posted_at_ts: day + id * 60, body_state: "full", body_text: `合成 ${id}`, sender_name: "合成 職員", summary_state: "done",
    summary_lines: zones.length ? ["合成の要約"] : [], summary_zones: zones, confirmations: [], attachments: [], metadata_flags: [],
    patient_context: [], ...extra});
  const rows = [
    post(1, [zone("action", "合成 依頼")], {flags: {mention_self: {value: true}}, sender_own_station: true, sender_self: false}),
    post(2, [zone("medication", "合成 薬剤")], {urgency: {review: true, review_label: "要確認"}, flags: {mention_self: {value: false}}}),
    post(3, [], {summary_state: "pending"}),
    post(4, [], {body_state: "missing", summary_state: null}),
    post(5, [], {body_state: "deleted", summary_state: null}),
    // 6 answers every condition (none true); 8 has a summary but cannot say whom it was for.
    post(6, [], {flags: {mention_self: {value: false}}, sender_own_station: false, mention_own_station: false}),
    post(7, [zone("condition", "合成 状態")], {parent_id: 1}),
    post(8)];
  const keysOf = posts => posts.querySelectorAll(".post").map(card => card.dataset.message).sort();
  sandbox.api = async kind => kind === "chats"
    ? {items: rows.filter(row => !row.parent_id).reverse(), replies: rows.filter(row => row.parent_id), next_cursor: null, replies_next_cursor: null}
    : {items: [], next_cursor: null};
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; hc.actor = null; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; chatWorkspace.epoch = null; state.chatCols = []');
  sandbox.location.hash = "";
  try {
    await run('setScreen("chats")');
    await flush();
    const feedEl = () => byId("timeline").querySelector(".chat-feed");
    const posts = () => feedEl().querySelector(".chat-col-posts");
    const bar = () => feedEl().querySelector(".chat-filters");
    const button = key => bar().querySelectorAll(".chat-filter").find(node => node.dataset.filter === key);
    const count = key => button(key).querySelector(".chat-filter-count").textContent;
    const toggle = feedEl().querySelector(".chat-filter-toggle");
    assert.equal(bar().hidden, true, "the bar starts folded");
    toggle.onclick();
    // The first row is the hierarchy すべて・依頼・薬剤・返信・その他; the rest waits behind その他.
    const firstRow = bar().querySelector(".chat-filter-row");
    assert.deepEqual(firstRow.querySelectorAll(".chat-filter").map(node => node.querySelector("span")?.textContent || node.textContent),
      ["すべて", "依頼", "薬剤", "返信", "その他"]);
    assert.equal(bar().querySelector(".chat-filter-more-row").hidden, true, "the other conditions start folded");
    assert.equal(button("all").getAttribute("aria-pressed"), "true");
    assert.equal(count("action"), "1", "each condition counts its loaded matches");
    assert.equal(count("reply"), "1");
    const before = keysOf(posts());
    posts().scrollTop = 77;
    posts().listeners.scroll({});
    // Conditions combine with OR, and a post counts once.
    button("action").onclick();
    button("medication").onclick();
    assert.deepEqual(keysOf(posts()), ["101:1", "101:2"], "either condition keeps a post");
    const note = posts().querySelector(".chat-filter-note");
    assert.match(content(note), /「依頼・薬剤」のいずれかに当たる投稿2件/);
    assert.match(content(note), /判定できない投稿 2件（解析待ち 1件・本文未取得 1件）/, "undecidable posts are counted apart by reason");
    assert.match(content(note), /削除された投稿1件は絞込みの対象外/, "deleted posts are outside every condition");
    const active = feedEl().querySelector(".chat-filter-active");
    assert.equal(active.hidden, false, "the head names what is applied");
    assert.match(content(active), /絞込み: 依頼・薬剤/);
    assert.equal(button("all").getAttribute("aria-pressed"), "false");
    posts().querySelector(".chat-filter-note").querySelector(".chat-filter-undecided").onclick();
    assert.deepEqual(keysOf(posts()), ["101:1", "101:2", "101:3", "101:4"], "undecidable posts can be read on request");
    // One tap clears everything and returns to where the reader was.
    feedEl().querySelector(".chat-filter-active").querySelector(".chat-filter-clear").onclick();
    assert.deepEqual(keysOf(posts()), before, "clearing shows the whole window again");
    assert.equal(posts().scrollTop, 77, "and returns to the place before filtering");
    assert.equal(feedEl().querySelector(".chat-filter-active").hidden, true);
    // The other conditions: three-valued, and a condition nothing loaded can decide is disabled.
    bar().querySelector(".chat-filter-more").onclick();
    assert.equal(bar().querySelector(".chat-filter-more-row").hidden, false);
    assert.equal(count("mention_self"), "1", "自分宛て reads the mention flag");
    assert.equal(count("review"), "1", "要確認 reads urgency.review");
    assert.equal(count("own_station"), "1", "自事業所発 reads the sender's station");
    run('(function(){const cs = chatColumnState.get("feed"); cs.items.forEach(row => delete row.mention_own_station); syncChatFilterBar(cs);})()');
    assert.equal(button("own_station_mention").disabled, true, "no loaded post can say whether it was for the station");
    assert.match(button("own_station_mention").title, /判定できる情報がありません/);
    run('(function(){const cs = chatColumnState.get("feed"); cs.items.find(row => row.message_id === 6).mention_own_station = false; syncChatFilterBar(cs);})()');
    assert.equal(button("own_station_mention").disabled, false, "one post that can say enables it");
    button("uncovered").onclick();
    assert.deepEqual(keysOf(posts()), ["101:6"], "only a post every condition answers can match none of them");
    assert.match(content(posts().querySelector(".chat-filter-note")), /判定できない投稿 3件（解析待ち 1件・本文未取得 1件・判定に必要な情報なし 1件）/,
      "a post some condition cannot decide is undecided, not uncovered");
    button("uncovered").onclick();
    button("attachment").onclick();
    assert.match(content(posts().querySelector(".chat-filter-note")), /本文未取得 1件/, "an unfetched body cannot say it has no attachment");
    button("attachment").onclick();
    button("measurements").onclick();
    assert.equal(keysOf(posts()).length, 0);
    const status = posts().querySelector(".empty");
    assert.equal(status.hidden, false);
    assert.match(status.textContent, /この範囲で一致なし/, "no match says so in words");
    feedEl().querySelector(".chat-filter-active").querySelector(".chat-filter-clear").onclick();
  } finally {
    sandbox.api = saved.api;
    run('const feedCol = chatColumnState.get("feed"); if (feedCol) {feedCol.filters = new Set(); feedCol.filtersMore = false;}');
    await run('setScreen("patients", {view: "mcs"})');
  }
}

async function checkChatArrangement() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const params = () => new URLSearchParams((sandbox.location.hash || "").replace(/^#/, ""));
  const flush = async () => {for (let i = 0; i < 60; i++) await tick();};
  const saved = {api: sandbox.api};
  const names = {101: "合成 花子", 102: "合成 次郎", 103: "合成 三郎", 104: "合成 四郎"};
  sandbox.arrangeRows = Object.entries(names).map(([id, name]) => ({project_id: Number(id), patient_name: name, message_count: 1}));
  const asked = [];
  sandbox.api = (kind, values) => {
    if (kind === "patients") return Promise.resolve({items: sandbox.arrangeRows, next_cursor: null});
    if (kind !== "chats") return Promise.resolve({items: [], next_cursor: null});
    asked.push(values?.project ?? "feed");
    const project = values?.project ?? 101;
    return Promise.resolve({items: [{project_id: project, message_id: 1, patient_name: names[project], posted_at_ts: 1793491200,
      body_state: "full", body_text: "合成", sender_name: "合成 職員", summary_lines: [], confirmations: [], attachments: [],
      metadata_flags: [], patient_context: []}], next_cursor: null, replies: []});
  };
  // The open-patients section sits next to the list, so the list needs its parent here.
  byId("patient-browser").append(byId("patients"));
  const deck = () => byId("timeline");
  const col = key => deck().querySelector(`.chat-col[data-chat-key="${key}"]`);
  const order = () => deck().querySelectorAll(".chat-col").map(node => node.dataset.chatKey).join(",");
  const tool = (key, cls) => col(key).querySelector(`.${cls}`);
  const move = (key, dir) => col(key).querySelectorAll(".chat-col-move")[dir < 0 ? 0 : 1];
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; hc.actor = null; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; chatWorkspace.epoch = null; chatWorkspace.maximized = null; chatWorkspace.feedCollapsed = false; state.chatCols = []; chatSavedPosts.clear()');
  try {
    sandbox.location.hash = "#screen=chats&cols=101,102,103,104";
    await run("restoreScreenFromHash()");
    run("state.patients = arrangeRows.map(row => ({...row})); patientList()");
    await flush();
    assert.equal(order(), "feed,p101,p102,p103,p104");
    const reads = asked.length;
    // Pinning moves the column to the end of the pinned run, right after the feed.
    tool("p103", "chat-col-pin").onclick();
    assert.equal(order(), "feed,p103,p101,p102,p104", "a pinned column joins the pinned run");
    assert.equal(tool("p103", "chat-col-pin").getAttribute("aria-pressed"), "true");
    assert.equal(params().get("cols"), "103,101,102,104", "the hash follows the order");
    // A pinned column moves only inside the pinned run; the others never cut in front of it.
    assert.equal(move("p103", -1).disabled, true);
    assert.equal(move("p103", 1).disabled, true, "a lone pinned column has nowhere to go");
    assert.equal(move("p101", -1).disabled, true, "the first unpinned column cannot pass the boundary");
    run('chatMoveColumn("p104", 0)');
    assert.equal(order(), "feed,p103,p104,p101,p102", "a move stops at the boundary");
    // Buttons, keys and drag go through the same reorder.
    move("p104", 1).onclick();
    assert.equal(order(), "feed,p103,p101,p104,p102", "the button moves one place");
    let prevented = false;
    col("p104").listeners.keydown({altKey: true, key: "ArrowRight", target: tool("p104", "chat-col-title-button"), preventDefault() {prevented = true;}});
    assert.equal(order(), "feed,p103,p101,p102,p104", "Alt+→ moves one place");
    assert.ok(prevented);
    const field = new Element("input");
    field.tagName = "INPUT";
    col("p104").listeners.keydown({altKey: true, key: "ArrowLeft", target: field, preventDefault() {}});
    assert.equal(order(), "feed,p103,p101,p102,p104", "a key in a text field is left to the field");
    col("p104").querySelector(".chat-col-head").listeners.dragstart({dataTransfer: {setData() {}}});
    col("p101").listeners.drop({preventDefault() {}});
    assert.equal(order(), "feed,p103,p104,p101,p102", "a drop puts the column where the target was");
    // Releasing the pin returns the column to the start of the others.
    tool("p103", "chat-col-pin").onclick();
    assert.equal(order(), "feed,p103,p104,p101,p102");
    assert.equal(tool("p103", "chat-col-pin").getAttribute("aria-pressed"), "false");
    tool("p101", "chat-col-pin").onclick();
    assert.equal(order(), "feed,p101,p103,p104,p102");
    await flush();
    assert.equal(asked.length, reads, "arranging columns reads nothing again");

    // Maximize: one column alone, Esc closes the detail first, then restores the deck.
    col("p104").querySelector(".chat-col-posts").scrollTop = 30;
    col("p104").querySelector(".chat-col-posts").listeners.scroll({});
    deck().scrollLeft = 200;
    deck().listeners.scroll({});
    tool("p102", "chat-col-maximize").onclick();
    assert.equal(run("chatWorkspace.maximized"), "p102");
    assert.equal(col("p104").classList.contains("chat-col-hidden"), true, "the other columns are hidden");
    assert.equal(col("p102").classList.contains("chat-col-max"), true);
    assert.equal(tool("p102", "chat-col-maximize").getAttribute("aria-pressed"), "true");
    assert.equal(params().get("cols"), "101,103,104,102", "the hash holds only the column order");
    assert.equal([...params().keys()].some(name => /max|width/.test(name)), false, "no width or maximized state in the URL");
    assert.equal((sandbox.location.hash || "").includes("合成"), false, "no patient name in the URL");
    run('$("detail").classList.add("open")');
    listeners.keydown.forEach(handler => handler({key: "Escape", target: document.body}));
    assert.equal(run('$("detail").classList.contains("open")'), false, "Esc closes the detail first");
    assert.equal(run("chatWorkspace.maximized"), "p102", "and keeps the column maximized");
    listeners.keydown.forEach(handler => handler({key: "Escape", target: document.body}));
    assert.equal(run("chatWorkspace.maximized"), null, "the next Esc restores the deck");
    assert.equal(col("p104").classList.contains("chat-col-hidden"), false);
    assert.equal(deck().scrollLeft, 200, "the deck returns to where it was");
    assert.equal(col("p104").querySelector(".chat-col-posts").scrollTop, 30, "each column keeps its reading place");
    assert.equal(order(), "feed,p101,p103,p104,p102", "and the order is unchanged");
    // Choosing another patient while maximized restores first, then moves there.
    tool("p102", "chat-col-maximize").onclick();
    await run("focusChatColumn(103)");
    assert.equal(run("chatWorkspace.maximized"), null, "selecting another patient leaves the maximized view");
    assert.equal(run("chatWorkspace.activeKey"), "p103");
    assert.equal(col("p102").classList.contains("chat-col-hidden"), false);
    await flush();
    assert.equal(asked.length, reads, "maximizing and restoring read nothing again");

    // 「開いている患者」 lists the open columns in deck order and moves to one.
    const openList = byId("chat-open-list");
    assert.ok(openList && !openList.hidden, "the list shows the open patients");
    const openRows = openList.querySelectorAll(".chat-open-row");
    assert.deepEqual(openRows.map(row => row.dataset.chatKey), ["p101", "p103", "p104", "p102"]);
    assert.match(content(openRows[0]), /固定/, "a pinned column says so");
    openRows[2].onclick();
    assert.equal(run("chatWorkspace.activeKey"), "p104", "a row moves to its column");

    // The feed folds to its heading and stops reading; closing the last column brings it back.
    feedFold().onclick();
    function feedFold() {return col("feed").querySelector(".chat-feed-fold");}
    assert.equal(col("feed").classList.contains("chat-col-collapsed"), true);
    assert.equal(feedFold().getAttribute("aria-expanded"), "false", "the fold keeps a way back");
    assert.equal(run('chatColumnShown(chatColumn("feed"))'), false, "a folded feed is not read");
    for (const project of [101, 103, 104]) await run(`closeChatColumn(${project})`);
    assert.equal(run("chatWorkspace.feedCollapsed"), true);
    await run("closeChatColumn(102)");
    assert.equal(run("chatWorkspace.feedCollapsed"), false, "closing the last column unfolds the feed");
    assert.equal(col("feed").classList.contains("chat-col-collapsed"), false);
    assert.equal(byId("chat-open-list").hidden, true, "no open patients, no section");
  } finally {
    sandbox.api = saved.api;
    run('$("detail").classList.remove("open"); chatWorkspace.maximized = null; chatWorkspace.restore = null; chatWorkspace.feedCollapsed = false; chatWorkspace.deckLeft = 0');
    sandbox.location.hash = "";
    await run('setScreen("patients", {view: "mcs"})');
  }
}

// A4-7 (#1072): the maximized view under a scope change and Esc from a field or a dialog.
// A maximized column the new scope excludes does not stay maximized or selected (the deck
// falls back to what the scope allows, and a later Esc does not bring it back). Esc in a text
// field is left to the field, and Esc in a dialog closes the dialog first; only a free Esc
// leaves the maximized column.
async function checkChatMaximizeScopeAndEsc() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const flush = async () => {for (let i = 0; i < 60; i++) await tick();};
  const saved = {api: sandbox.api};
  const names = {101: "合成 花子", 102: "合成 次郎"};
  sandbox.maximizeRows = Object.entries(names).map(([id, name]) => ({project_id: Number(id), patient_name: name, message_count: 1}));
  const asked = [];
  sandbox.api = (kind, values) => {
    if (kind === "patients") return Promise.resolve({items: sandbox.maximizeRows, next_cursor: null});
    if (kind === "hc/scope") return Promise.resolve({scope: values.scope, patients: [], projects: [101]});
    if (kind !== "chats") return Promise.resolve({items: [], next_cursor: null});
    asked.push(values?.project ?? "feed");
    const project = values?.project ?? 101;
    return Promise.resolve({items: [{project_id: project, message_id: 1, patient_name: names[project], posted_at_ts: 1793491200,
      body_state: "full", body_text: "合成", sender_name: "合成 職員", summary_lines: [], confirmations: [], attachments: [],
      metadata_flags: [], patient_context: []}], next_cursor: null, replies: []});
  };
  const reads = project => asked.filter(entry => entry === project).length;
  const col = key => byId("timeline").querySelector(`.chat-col[data-chat-key="${key}"]`);
  const tool = (key, cls) => col(key).querySelector(`.${cls}`);
  const escape = event => {for (const handler of listeners.keydown) handler(event);};
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; hc.actor = null; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; chatWorkspace.epoch = null; chatWorkspace.maximized = null; chatWorkspace.restore = null; chatWorkspace.feedCollapsed = false; chatWorkspace.notice = null; state.chatCols = []; chatSavedPosts.clear()');
  try {
    sandbox.location.hash = "#screen=chats&cols=101,102";
    await run("restoreScreenFromHash()");
    run("state.patients = maximizeRows.map(row => ({...row})); patientList()");
    await flush();
    tool("p102", "chat-col-maximize").onclick();
    assert.equal(run("chatWorkspace.maximized"), "p102");
    const outside = reads(102);
    await run('applyScope("合成範囲")');
    await flush();
    assert.equal(run("hc.scope"), "合成範囲");
    assert.notEqual(run("chatWorkspace.maximized"), "p102", "a column the new scope excludes does not stay maximized");
    assert.notEqual(run("chatWorkspace.activeKey"), "p102", "nor selected: the deck falls back to what the scope allows");
    assert.equal(col("p101").classList.contains("chat-col-hidden"), false, "the allowed column shows again");
    assert.equal(reads(102), outside, "the excluded column is not read");
    escape({key: "Escape", target: document.body});
    assert.notEqual(run("chatWorkspace.maximized"), "p102", "a later Esc never returns to the excluded column");
    assert.notEqual(run("chatWorkspace.activeKey"), "p102");
    await run('applyScope("all")');
    await flush();

    // Esc in a text field belongs to the field.
    run('$("detail").classList.remove("open"); shell.openList(false)');
    tool("p101", "chat-col-maximize").onclick();
    assert.equal(run("chatWorkspace.maximized"), "p101");
    const field = new Element("input");
    field.tagName = "INPUT";
    col("p101").append(field);
    escape({key: "Escape", target: field});
    assert.equal(run("chatWorkspace.maximized"), "p101", "Esc in a text field leaves the maximized column alone");
    field.remove();
    // Esc in a dialog closes the dialog and nothing else.
    run("openChatSavedTray()");
    const tray = document.body.querySelector(".chat-tray");
    assert.ok(tray, "the saved tray opens over the maximized column");
    const inDialog = {key: "Escape", target: tray.querySelector(".chat-switcher-close"), defaultPrevented: false,
      preventDefault() {this.defaultPrevented = true;}};
    tray.listeners.keydown(inDialog);
    escape(inDialog);
    assert.equal(document.body.querySelector(".chat-tray"), null, "Esc closes the dialog");
    assert.equal(run("chatWorkspace.maximized"), "p101", "and leaves the maximized column alone");
    escape({key: "Escape", target: document.body});
    assert.equal(run("chatWorkspace.maximized"), null, "a free Esc then restores the deck");
  } finally {
    sandbox.api = saved.api;
    run('closeChatSavedTray(); chatWorkspace.maximized = null; chatWorkspace.restore = null; hc.scope = "all"; state.patients = []');
    sandbox.location.hash = "";
    await run('setScreen("patients", {view: "mcs"})');
  }
}

async function checkChatVisitFlow() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const flush = async () => {for (let i = 0; i < 60; i++) await tick();};
  const saved = {api: sandbox.api, hcPost: sandbox.hcPost, actor: run("hc.actor"), readOnly: run("hc.readOnly"), resident: run("hc.resident"),
    setScreen: sandbox.setScreen, mobileColumns: sandbox.mobileColumns, quick: sandbox.openQuickMessageDialog};
  const date = run("siteToday()");
  // A visit is named by its day and time as the visit list shows them, never by its internal ID.
  const when = time => run(`visitWhen({visit_date: ${JSON.stringify(date)}, start_time: ${JSON.stringify(time)}})`);
  const visit = (id, patient, name, time, staff, extra = {}) => ({visit_id: id, patient_id: patient, patient_name: name, start_time: time,
    staff_id: staff, staff_name: `合成 職員${staff}`, status: "planned", kind: null, visit_date: date, ...extra});
  let visits = [visit(11, 1, "合成 一郎", "09:00", 7), visit(12, 2, "合成 次郎", "10:00", 8), visit(13, 3, "合成 三郎", "11:00", 7),
    visit(14, 1, "合成 一郎", "15:00", 7), visit(15, 2, "合成 次郎", "16:00", 8, {status: "cancelled"})];
  const people = [{patient_id: 1, project_id: 201, mcs_state: "in_scope"}, {patient_id: 2, project_id: 202, mcs_state: "in_scope"},
    {patient_id: 3, project_id: null, mcs_state: "on_hold"}, {patient_id: 4, project_id: null, mcs_state: "missing"}];
  const asked = [];
  let writes = 0;
  // A read held open until released, to move elsewhere while it runs.
  let hold = null;
  const holdRead = kind => {let release; hold = {kind, wait: new Promise(resolve => {release = resolve;})}; return () => {hold = null; release();};};
  sandbox.hcPost = async () => {writes += 1; return {};};
  sandbox.api = async (kind, values) => {
    asked.push(kind);
    if (hold?.kind === kind) {const wait = hold.wait; hold.kind = null; await wait;}  // only the first such read waits
    if (kind === "people") return {items: people};
    if (kind === "hc/schedule") return {visits: visits.map(row => ({...row})), events: []};
    if (kind === "hc/rounds") return {items: [{facility_name: "合成 施設", unit_name: "1階", round_date: date,
      visits: [visit(21, 4, "合成 四郎", null, 7, {room_label: "101号"})]}]};
    if (kind === "chats") return {items: [], next_cursor: null, replies: []};
    return {items: [], next_cursor: null};
  };
  // Normal mode: a signed-in staff session (hc.resident) is where visits are made, so the flow is offered there.
  run('hc.enabled = true; hc.routes = false; hc.resident = true; hc.readOnly = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; hc.actor = 7; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; chatWorkspace.epoch = null; chatWorkspace.notice = null; chatWorkspace.feedCollapsed = false; state.chatCols = []; chatFlow = null; chatFlowEnded = null; chatPeopleCache = null');
  sandbox.location.hash = "";
  const sheet = () => document.body.querySelector(".chat-flow");
  const picks = () => sheet().querySelectorAll(".chat-flow-pick");
  const pick = id => picks().find(node => node.dataset.visit === String(id));
  const kindButton = key => sheet().querySelectorAll(".chat-feed-view").find(node => node.dataset.kind === key);
  const col = key => byId("timeline").querySelector(`.chat-col[data-chat-key="${key}"]`);
  const bar = () => byId("timeline").querySelectorAll(".chat-flow-bar");
  try {
    await run('setScreen("chats")');
    await flush();
    const opener = byId("timeline").querySelector(".chat-feed").querySelector(".chat-flow-open");
    assert.ok(opener, "the feed offers the visit flow");
    opener.onclick();
    await flush();
    // Today's visits in schedule order; unopenable ones stay listed with the reason and next step.
    assert.deepEqual(picks().map(node => node.dataset.visit), ["11", "12", "14"], "only openable visits can be chosen");
    const invalid = sheet().querySelectorAll(".chat-flow-row").filter(row => row.className.includes("invalid"));
    assert.equal(invalid.length, 2);
    assert.match(content(invalid[0]), /合成 三郎[\s\S]*連携を保留/, "a held link says so");
    assert.match(content(invalid[1]), /中止の訪問/, "a cancelled visit says so");
    assert.doesNotMatch(content(sheet().querySelector(".chat-flow-list")), /訪問番号/, "the picker shows no visit ID");
    kindButton("mine").onclick();
    assert.deepEqual(picks().map(node => node.dataset.visit), ["11", "14"], "自分の担当 keeps the operator's visits");
    kindButton("facility").onclick();
    assert.match(content(sheet().querySelector(".chat-flow-list")), /合成 施設 \/ 1階[\s\S]*合成 四郎[\s\S]*101号[\s\S]*連携していません/,
      "rounds list by facility, with the room and the reason");
    kindButton("today").onclick();
    // The order is the order chosen.
    pick(14).onclick();
    pick(12).onclick();
    assert.equal(pick(14).querySelector(".chat-flow-order").textContent, "1");
    assert.equal(pick(12).querySelector(".chat-flow-order").textContent, "2");
    const start = sheet().querySelector(".chat-flow-start");
    assert.equal(start.textContent, "選んだ2人を順に開く");
    start.onclick();
    await flush();
    assert.equal(sheet(), null);
    assert.equal(run("chatWorkspace.activeKey"), "p201", "the first chosen patient opens");
    assert.equal(bar().length, 1, "one flow bar, in the current column");
    assert.ok(col("p201").querySelector(".chat-flow-bar"));
    assert.ok(/訪問 1\/2\s*$/m.test(content(bar()[0]).split(when("15:00"))[0] || "") && content(bar()[0]).includes(when("15:00")), "the bar names the step and the visit's day and time");
    assert.doesNotMatch(content(bar()[0]), /訪問番号/, "the bar shows no visit ID");
    assert.match(content(bar()[0].querySelector(".chat-flow-next")), /次の患者へ[\s\S]*合成 次郎（患者ID 2）/, "the next patient by name and ID");
    assert.ok(bar()[0].querySelector(".chat-flow-memo").title.includes(`${when("15:00")}の訪問の行でメモを書けます`),
      "the memo lead names the row by day and time");
    assert.ok(bar()[0].querySelector(".chat-flow-message"), "a message inside the office");
    const quick = [];
    sandbox.openQuickMessageDialog = preset => {quick.push(preset);};
    bar()[0].querySelector(".chat-flow-message").onclick();
    sandbox.openQuickMessageDialog = saved.quick;
    assert.equal(quick[0].contextNote, `${when("15:00")}の訪問`, "the office message names the visit by day and time");
    assert.equal(run(`chatFlowWhen({time: null}, ${JSON.stringify(date)})`), run(`dayLabel(${JSON.stringify(date)})`), "no time: the day only");
    assert.ok(bar()[0].querySelector(".chat-flow-task"));
    assert.match(byId("timeline").querySelector(".chat-feed").querySelector(".chat-flow-open").textContent, /訪問の順 1\/2/);
    // 訪問メモ opens the patient's 訪問・業務 tab; coming back keeps the step and the focus.
    const memo = bar()[0].querySelector(".chat-flow-memo");
    assert.equal(memo.textContent, "訪問メモを開く", "the label says what it does: it opens the tab, not a memo");
    memo.onclick();
    await flush();
    assert.equal(run("hc.mode"), "patients", "the memo lead leaves the chat screen for the patient");
    await run('setScreen("chats")');
    await flush();
    assert.equal(run("chatFlow?.at"), 0, "the flow keeps its step across screens");
    assert.equal(bar().length, 1, "the bar is back on return");
    assert.equal(document.activeElement, bar()[0].querySelector(".chat-flow-memo"), "focus returns to the lead that left");
    // 訪問の予定へ goes back to the day the flow was built from.
    const screens = [];
    sandbox.setScreen = (mode, options) => {screens.push([mode, options?.date]);};
    bar()[0].querySelector(".chat-flow-schedule").onclick();
    sandbox.setScreen = saved.setScreen;
    assert.deepEqual(screens, [["visits", date]], "the schedule lead opens the flow's day");
    run("chatFlow.back = null");
    bar()[0].querySelector(".chat-flow-next").onclick();
    await flush();
    assert.equal(run("chatWorkspace.activeKey"), "p202");
    assert.ok(col("p202").querySelector(".chat-flow-bar"), "the bar moves with the flow");
    assert.equal(col("p201").querySelector(".chat-flow-bar"), null);
    assert.match(content(bar()[0]), /選んだ患者はこれで最後です/);
    bar()[0].querySelector(".chat-flow-end").onclick();
    assert.equal(run("chatFlow"), null);
    assert.equal(bar().length, 0);

    // One patient visited twice: one column, each step keeps its own visit ID.
    await run(`startChatFlow([{visitId: 11, patientId: 1, name: "合成 一郎"}, {visitId: 14, patientId: 1, name: "合成 一郎"}], {sig: chatScopeSig(), date: ${JSON.stringify(date)}})`);
    await flush();
    assert.ok(content(bar()[0]).includes(when("09:00")));
    bar()[0].querySelector(".chat-flow-next").onclick();
    await flush();
    assert.equal(byId("timeline").querySelectorAll(".chat-col").filter(node => node.dataset.chatKey === "p201").length, 1, "the column is reused");
    assert.ok(/2\/2\s*$/m.test(content(bar()[0]).split(when("15:00"))[0] || "") && content(bar()[0]).includes(when("15:00")), "the second visit keeps its own day and time");

    // A visit cancelled since it was chosen ends the flow and asks to choose again.
    await run(`startChatFlow([{visitId: 11, patientId: 1, name: "合成 一郎"}, {visitId: 12, patientId: 2, name: "合成 次郎", time: "10:00"}], {sig: chatScopeSig(), date: ${JSON.stringify(date)}})`);
    await flush();
    visits = visits.map(row => row.visit_id === 12 ? {...row, status: "cancelled"} : row);
    bar()[0].querySelector(".chat-flow-next").onclick();
    await flush();
    assert.equal(run("chatFlow"), null, "a changed visit ends the flow");
    // The reason shows where the reader is (the current column), with the way on focused.
    const ended = col("p201").querySelector(".chat-flow-ended");
    assert.ok(ended, "the ended flow says why in the current column");
    assert.ok(content(ended).includes(`合成 次郎（${when("10:00")}の訪問）の予定が変わった`), "the ended note names the visit by day and time");
    assert.match(content(ended), /選び直して/);
    assert.equal(document.activeElement, ended.querySelector(".chat-flow-repick"), "focus moves to 選び直す");
    ended.querySelector(".chat-flow-repick").onclick();
    await flush();
    assert.ok(sheet(), "選び直す opens the picker");
    run("closeChatFlow({restore: false})");
    assert.equal(bar().length, 0, "the ended note goes once acted on");
    // A folded feed still shows the ended note (the CSS keeps .chat-flow-bar visible there).
    run('chatFlowEnded = "合成の終了理由"; setActiveChatColumn("feed"); syncChatFlowBars()');
    assert.ok(byId("timeline").querySelector(".chat-feed").querySelector(".chat-flow-ended"));
    byId("timeline").querySelector(".chat-flow-dismiss").onclick();
    assert.equal(bar().length, 0, "閉じる removes the note");
    // Closing the column the flow is on ends the flow.
    await run(`startChatFlow([{visitId: 11, patientId: 1, name: "合成 一郎"}, {visitId: 12, patientId: 2, name: "合成 次郎"}], {sig: chatScopeSig(), date: ${JSON.stringify(date)}})`);
    await flush();
    run("closeChatColumn(201)");
    assert.equal(run("chatFlow"), null, "closing the current patient's column ends the flow");
    assert.equal(byId("timeline").querySelector(".chat-feed").querySelector(".chat-flow-open").textContent, "訪問の順に開く",
      "the feed's button stops counting steps");
    // A folded feed unfolds on the phone (no fold control there) and folds back on the PC.
    run('chatWorkspace.feedCollapsed = true; syncChatArrangement()');
    const feedEl = byId("timeline").querySelector(".chat-feed");
    assert.ok(feedEl.classList.contains("chat-col-collapsed"));
    sandbox.mobileColumns = () => true;
    run('setActiveChatColumn("feed"); (function(){const cs = chatColumnState.get("feed"); chatCancelRead(cs); chatResetWindow(cs); cs.loaded = false; cs.error = null;})()');
    const readsBefore = asked.filter(kind => kind === "chats").length;
    run('syncChatMobileVisibility(); chatEnsureRead(chatColumn("feed"))');
    assert.equal(feedEl.classList.contains("chat-col-collapsed"), false, "the phone shows the feed unfolded");
    assert.equal(run('chatColumnShown(chatColumnState.get("feed"))'), true, "the unfolded feed counts as shown");
    assert.ok(asked.filter(kind => kind === "chats").length > readsBefore, "and it reads");
    await flush();
    sandbox.mobileColumns = saved.mobileColumns;
    run("syncChatMobileVisibility()");
    assert.ok(feedEl.classList.contains("chat-col-collapsed"), "the PC folds it again");
    run("chatWorkspace.feedCollapsed = false; syncChatArrangement()");
    // A link put on hold after choosing is caught at the step (the people list is read again).
    await run(`startChatFlow([{visitId: 11, patientId: 1, name: "合成 一郎"}, {visitId: 14, patientId: 1, name: "合成 一郎"}], {sig: chatScopeSig(), date: ${JSON.stringify(date)}})`);
    await flush();
    people[0] = {...people[0], project_id: null, mcs_state: "on_hold"};
    bar()[0].querySelector(".chat-flow-next").onclick();
    await flush();
    people[0] = {...people[0], project_id: 201, mcs_state: "in_scope"};
    assert.equal(run("chatFlow"), null, "a link held since choosing ends the flow");
    assert.ok(byId("timeline").querySelector(".chat-flow-ended"));
    // The ended note names a patient of the old scope: a scope change takes it away.
    run('chatForgetState("scope")');
    assert.equal(run("chatFlowEnded"), null, "a scope change forgets the ended note");
    assert.equal(byId("timeline").querySelector(".chat-flow-ended"), null);
    // A scope or operator change ends it too.
    await run(`startChatFlow([{visitId: 11, patientId: 1, name: "合成 一郎"}], {sig: chatScopeSig(), date: ${JSON.stringify(date)}})`);
    await flush();
    run('chatForgetState("scope")');
    assert.equal(run("chatFlow"), null, "a scope change ends the flow");

    // Leaving the chat screen while the next step reads the schedule: no pull back, the flow stops and says why.
    await run(`startChatFlow([{visitId: 11, patientId: 1, name: "合成 一郎"}, {visitId: 12, patientId: 2, name: "合成 次郎"}], {sig: chatScopeSig(), date: ${JSON.stringify(date)}})`);
    await flush();
    let release = holdRead("hc/schedule");
    bar()[0].querySelector(".chat-flow-next").onclick();
    await flush();
    await run('setScreen("patients", {view: "mcs"})');
    release();
    await flush();
    assert.equal(run("hc.mode"), "patients", "the reader who left is not pulled back to the chats");
    assert.equal(run("chatFlow"), null, "the flow stops");
    assert.match(run("chatFlowEnded"), /画面を移ったため、次の患者を開かずに訪問の流れを止めました/);
    await run('setScreen("chats")');
    await flush();
    assert.match(content(byId("timeline").querySelector(".chat-flow-ended")), /画面を移ったため/, "the reason shows in the flow's bar on return");
    byId("timeline").querySelector(".chat-flow-dismiss").onclick();
    // The pressed 次の患者へ gone from the screen while reading: the next patient does not open.
    await run(`startChatFlow([{visitId: 11, patientId: 1, name: "合成 一郎"}, {visitId: 12, patientId: 2, name: "合成 次郎"}], {sig: chatScopeSig(), date: ${JSON.stringify(date)}})`);
    await flush();
    release = holdRead("hc/schedule");
    const nextButton = bar()[0].querySelector(".chat-flow-next");
    nextButton.onclick();
    await flush();
    nextButton.remove();
    release();
    await flush();
    assert.equal(run("chatWorkspace.activeKey"), "p201", "a button no longer shown does not open the next patient");
    assert.equal(run("chatFlow"), null);
    run("chatFlowEnded = null; syncChatFlowBars()");

    // From the schedule's screens: a linked patient opens the chat, an unlinked one says why.
    const held = run('chatOpenButton(3, "合成 三郎")');
    await held.querySelector(".chat-open-chat").onclick();
    assert.match(held.querySelector(".chat-open-note").textContent, /連携を保留/);
    // Moving on while the link is read keeps the reader there (same screen re-entered, or the button gone).
    await run('setScreen("patients", {view: "mcs"})');
    for (const leave of ['setScreen("patients", {view: "mcs"})', null]) {
      const moved = run('chatOpenButton(2, "合成 次郎")');
      run("chatPeopleCache = null");
      release = holdRead("people");
      const pressed = moved.querySelector(".chat-open-chat").onclick();
      await flush();
      if (leave) await run(leave); else moved.querySelector(".chat-open-chat").remove();
      release();
      await pressed;
      await flush();
      assert.equal(run("hc.mode"), "patients", `no move to the chats after ${leave ? "moving on" : "the button went"}`);
    }
    const linked = run('chatOpenButton(2, "合成 次郎")');
    await run('setScreen("patients", {view: "mcs"})');
    await linked.querySelector(".chat-open-chat").onclick();
    await flush();
    assert.equal(run("hc.mode"), "chats");
    assert.equal(run("chatWorkspace.activeKey"), "p202", "the schedule opens the patient's column");

    visits = visits.map(row => row.visit_id === 12 ? {...row, status: "planned"} : row);
    people[1] = {...people[1], project_id: 203, mcs_state: "in_scope", link_kind: "facility_group"};
    run('state.patients = [{project_id: 203, patient_name: "合成 施設 共有部屋"}]');
    await run(`startChatFlow([{visitId: 12, patientId: 2, name: "合成 次郎", time: "10:00"}], {sig: chatScopeSig(), date: ${JSON.stringify(date)}})`);
    await flush();
    assert.equal(run("chatWorkspace.activeKey"), "p203");
    assert.equal(col("p203").querySelector(".chat-col-name").textContent, "合成 施設 共有部屋");
    assert.doesNotMatch(content(col("p203").querySelector(".chat-col-head")), /合成 次郎/);
    people[2] = {...people[2], project_id: 203, mcs_state: "in_scope", link_kind: "facility_group"};
    await run('openOrFocusChatColumn(203, {name: "合成 次郎"})');
    await run(`startChatFlow([{visitId: 13, patientId: 3, name: "合成 三郎", time: "11:00"}], {sig: chatScopeSig(), date: ${JSON.stringify(date)}})`);
    await flush();
    assert.equal(run("chatWorkspace.activeKey"), "p203");
    assert.equal(col("p203").querySelector(".chat-col-name").textContent, "合成 施設 共有部屋");
    assert.doesNotMatch(content(col("p203").querySelector(".chat-col-head")), /合成 次郎|合成 三郎/);
    await run("closeChatColumn(203)");

    assert.equal(writes, 0, "the flow writes nothing");
    assert.ok(asked.every(kind => ["people", "hc/schedule", "hc/rounds", "chats", "hc/sheet-brief", "patients", "hc/days", "hc/meetings-on"].includes(kind) || !/post|write/.test(kind)));
  } finally {
    sandbox.api = saved.api;
    sandbox.hcPost = saved.hcPost;
    sandbox.setScreen = saved.setScreen;
    sandbox.mobileColumns = saved.mobileColumns;
    sandbox.openQuickMessageDialog = saved.quick;
    hold = null;
    run(`chatFlow = null; chatFlowEnded = null; closeChatFlow({restore: false}); chatPeopleCache = null; chatWorkspace.notice = null; chatWorkspace.feedCollapsed = false; hc.actor = ${JSON.stringify(saved.actor)}; hc.readOnly = ${JSON.stringify(saved.readOnly)}; hc.resident = ${JSON.stringify(saved.resident)}`);
    sandbox.location.hash = "";
    await run('setScreen("patients", {view: "mcs"})');
  }
}

// Review fixes over C1–C5: focus after in-column toggles, saved posts of a column opened before
// the list, no visit read off the chat screen, the pill across a remount, paging while another
// read runs, the hash after the scope closes a column, focus in the saved tray, and the patient
// grouping holding its order until the news is accepted.
// A4-6 (#1070): a visit flow started from 施設の巡回. The round's visits are visits of the
// day, so every step checks them against the day's schedule like any visit; the flow opens
// each resident's column in the order chosen, keeps the facility and room on the step,
// writes nothing, and a facility-group link opens the shared room.
async function checkChatFlowFromFacilityRounds() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const flush = async () => {for (let i = 0; i < 60; i++) await tick();};
  const saved = {api: sandbox.api, hcPost: sandbox.hcPost, opsPost: sandbox.opsPost, actor: run("hc.actor"),
    readOnly: run("hc.readOnly"), resident: run("hc.resident")};
  const date = run("siteToday()");
  const visit = (id, patient, name, room) => ({visit_id: id, patient_id: patient, patient_name: name, start_time: null,
    staff_id: 7, staff_name: "合成 職員7", status: "planned", kind: null, visit_date: date, round_id: 1, room_label: room});
  const round = [visit(31, 5, "合成 五郎", "201号"), visit(32, 6, "合成 六郎", "202号")];
  const people = [{patient_id: 5, project_id: 205, mcs_state: "in_scope"},
    {patient_id: 6, project_id: 206, mcs_state: "in_scope", link_kind: "facility_group"}];
  const asked = [];
  let writes = 0;
  sandbox.hcPost = async () => {writes += 1; return {};};
  sandbox.opsPost = async () => {writes += 1; return {};};
  sandbox.api = async kind => {
    asked.push(kind);
    if (kind === "people") return {items: people};
    if (kind === "hc/schedule") return {visits: round.map(row => ({...row})), events: []};
    if (kind === "hc/rounds") return {items: [{facility_name: "合成 施設", unit_name: "2階", round_date: date,
      visits: round.map(row => ({...row}))}]};
    if (kind === "chats") return {items: [], next_cursor: null, replies: []};
    return {items: [], next_cursor: null};
  };
  const sheet = () => document.body.querySelector(".chat-flow");
  const pick = id => sheet().querySelectorAll(".chat-flow-pick").find(node => node.dataset.visit === String(id));
  const kindButton = key => sheet().querySelectorAll(".chat-feed-view").find(node => node.dataset.kind === key);
  const col = key => byId("timeline").querySelector(`.chat-col[data-chat-key="${key}"]`);
  const bar = () => byId("timeline").querySelectorAll(".chat-flow-bar");
  run('hc.enabled = true; hc.routes = false; hc.resident = true; hc.readOnly = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; hc.actor = 7; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; chatWorkspace.epoch = null; chatWorkspace.maximized = null; chatWorkspace.restore = null; chatWorkspace.notice = null; chatWorkspace.feedCollapsed = false; state.chatCols = []; chatFlow = null; chatFlowEnded = null; chatPeopleCache = null');
  sandbox.location.hash = "";
  try {
    await run('setScreen("chats")');
    await flush();
    byId("timeline").querySelector(".chat-feed").querySelector(".chat-flow-open").onclick();
    await flush();
    kindButton("facility").onclick();
    assert.match(content(sheet().querySelector(".chat-flow-list")), /合成 施設 \/ 2階[\s\S]*合成 五郎[\s\S]*201号[\s\S]*合成 六郎[\s\S]*202号/,
      "the round lists its residents by facility and room");
    pick(31).onclick();
    pick(32).onclick();
    const checks = asked.filter(kind => kind === "hc/schedule").length;
    sheet().querySelector(".chat-flow-start").onclick();
    await flush();
    assert.equal(sheet(), null, "starting closes the picker");
    assert.equal(run("chatWorkspace.activeKey"), "p205", "the first chosen resident opens");
    assert.equal(asked.filter(kind => kind === "hc/schedule").length, checks + 1, "the step checks the day's schedule again");
    assert.equal(run("chatFlow.steps[0].place"), "合成 施設 / 2階", "the step keeps its facility");
    assert.equal(run("chatFlow.steps[0].room"), "201号", "and its room");
    assert.equal(bar().length, 1);
    assert.ok(col("p205").querySelector(".chat-flow-bar"), "the bar sits in the resident's column");
    assert.match(content(bar()[0]), /訪問 1\/2/);
    assert.match(content(bar()[0].querySelector(".chat-flow-next")), /合成 六郎（患者ID 6）/, "the next resident by name and ID");
    bar()[0].querySelector(".chat-flow-next").onclick();
    await flush();
    assert.equal(run("chatWorkspace.activeKey"), "p206", "a facility-group link opens the shared room");
    assert.equal(asked.filter(kind => kind === "hc/schedule").length, checks + 2, "every step checks again");
    assert.ok(col("p206").querySelector(".chat-flow-bar"), "the bar moves with the flow");
    assert.match(content(bar()[0]), /選んだ患者はこれで最後です/);
    bar()[0].querySelector(".chat-flow-end").onclick();
    assert.equal(run("chatFlow"), null);
    assert.equal(writes, 0, "a flow started from the rounds writes nothing");
  } finally {
    sandbox.api = saved.api;
    sandbox.hcPost = saved.hcPost;
    sandbox.opsPost = saved.opsPost;
    run(`closeChatFlow({restore: false}); chatFlow = null; chatFlowEnded = null; chatPeopleCache = null; hc.actor = ${JSON.stringify(saved.actor)}; hc.readOnly = ${JSON.stringify(saved.readOnly)}; hc.resident = ${JSON.stringify(saved.resident)}`);
    sandbox.location.hash = "";
    await run('setScreen("patients", {view: "mcs"})');
  }
}

async function checkChatReviewFixes() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const params = () => new URLSearchParams((sandbox.location.hash || "").replace(/^#/, ""));
  const flush = async () => {for (let i = 0; i < 60; i++) await tick();};
  const saved = {api: sandbox.api};
  const day = 1793491200;
  const post = (id, project = 300, extra = {}) => ({project_id: project, message_id: id, parent_id: null, patient_name: "合成 花子",
    posted_at_ts: day + id * 60, body_state: "full", body_text: `合成 ${id}`, sender_name: "合成 職員", summary_state: "done",
    summary_lines: ["合成の要約"], summary_zones: [{key: "action", label: "依頼", items: [{text: `合成 依頼 ${id}`}]}],
    confirmations: [], attachments: [], metadata_flags: [], patient_context: [], ...extra});
  let answer = () => ({items: [post(2, 301), post(1)], next_cursor: "c1", replies: [], replies_next_cursor: "r1"});
  const held = [], kinds = [];
  sandbox.api = (kind, values) => {
    kinds.push(kind);
    if (kind === "chats") {
      const result = answer(values || {});
      return result ? Promise.resolve(result) : new Promise(resolve => held.push(resolve));
    }
    if (kind === "evidence") return Promise.resolve({message: post(Number(values.message), Number(values.project))});
    return Promise.resolve({items: [], next_cursor: null});
  };
  const reset = () => run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; chatWorkspace.epoch = null; chatWorkspace.notice = null; state.chatCols = []; chatSavedPosts.clear(); chatFlow = null');
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; hc.scopeResolved = null; hc.actor = null; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  reset();
  try {
    // A column opened before the patient list knows its chart: closing it still drops the
    // saved posts of every room it read.
    sandbox.location.hash = "#screen=chats&cols=300";
    await run("restoreScreenFromHash()");
    await flush();
    run('chatSavedPosts.set("301:2", {project: 301, message: 2, parent: null, generation: null, changedAt: null, savedAt: 1})');
    await run("closeChatColumn(300)");
    assert.equal(run("chatSavedPosts.size"), 0, "the saved post of the other room read by the column is dropped");

    // A toggle inside the posts keeps focus on itself after the re-render.
    const feed = () => run('chatColumnState.get("feed")');
    run('chatColumnState.get("feed").items.push({...chatColumnState.get("feed").items[0], message_id: 9, summary_state: "pending", summary_lines: [], summary_zones: []}); chatSetFilters(chatColumnState.get("feed"), new Set(["action"]))');
    const postsEl = () => byId("timeline").querySelector(".chat-feed").querySelector(".chat-col-posts");
    const undecided = postsEl().querySelector(".chat-filter-undecided");
    undecided.focus();
    undecided.onclick();
    assert.equal(document.activeElement.dataset.focusKey, "undecided", "focus returns to the same toggle");
    assert.ok(postsEl().contains(document.activeElement), "on the re-rendered control");
    run('chatSetFilters(chatColumnState.get("feed"), new Set())');

    // While one read runs, both paging buttons wait and say which is reading.
    answer = () => null;
    run('chatReadColumn(chatColumnState.get("feed"), {replies: true})');
    await flush();
    assert.equal(postsEl().querySelector(".chat-more").disabled, true, "older posts wait while replies read");
    assert.equal(postsEl().querySelector(".chat-replies-more").disabled, true);
    assert.equal(postsEl().querySelector(".chat-replies-more").textContent, "読込中…");
    held.splice(0).forEach(resolve => resolve({items: [], replies: [], next_cursor: null, replies_next_cursor: null}));
    await flush();
    assert.equal(postsEl().querySelector(".chat-more").disabled, false, "and are free again afterwards");
    answer = () => ({items: [post(2, 301), post(1)], next_cursor: "c1", replies: []});

    // The news pill survives a trip away and back.
    run('chatDiffAdd(chatColumnState.get("feed").pendingDiff, "300:1", "edits"); syncChatNewPill(chatColumnState.get("feed"))');
    await run('setScreen("patients", {view: "mcs"})');
    await run('setScreen("chats")');
    await flush();
    assert.ok(byId("timeline").querySelector(".chat-feed").querySelector(".chat-new-pill"), "the pill comes back with the column");
    run("chatClearDiff(chatColumnState.get('feed'))");

    // Off the chat screen a scope change reads no visit panel.
    sandbox.location.hash = "#screen=chats&cols=300";
    await run("restoreScreenFromHash()");
    await flush();
    run('chatColumnState.get("p300").visitChangesOpen = true; chatColumnState.get("p300").visitChanges = null');
    await run('setScreen("patients", {view: "mcs"})');
    kinds.length = 0;
    run('chatForgetState("scope")');
    await flush();
    assert.equal(kinds.filter(kind => kind === "hc/sheet-brief").length, 0, "no visit read while the chat screen is not shown");

    // A scope that closes a column also takes it out of the hash.
    reset();
    run('chatWorkspace.columns = ["feed", "p101", "p102"]; hc.scope = "mine"; hc.scopeResolved = {scope: "mine", projects: [101], patients: []}');
    await run('setScreen("chats")');
    await flush();
    assert.equal(params().get("cols"), "101", "the hash names only the columns still open");
    run('hc.scope = "all"; hc.scopeResolved = null');
    reset();

    const fullDeck = ["feed", ...Array.from({length: 20}, (_, index) => `p${1000 + index}`)];
    const capped = run(`chatCapColumns(${JSON.stringify([...fullDeck, "p2000", "p2001"])})`);
    assert.equal(capped.keys.length, 21, "the hash keeps at most twenty patient columns");
    assert.equal(capped.omitted, 2, "and says how many it did not open");
    run(`chatWorkspace.columns = ${JSON.stringify(fullDeck)}`);
    await run("openOrFocusChatColumn(999)");
    assert.equal(run('chatWorkspace.columns.includes("p999")'), false, "the twenty-first patient column does not open");
    assert.match(run("chatWorkspace.notice"), /患者の列は20人までです/);
    reset();

    // A loaded window stops at five hundred posts; per-post references outside it are dropped.
    await run('setScreen("chats")');
    await flush();
    const limited = run(`(function(){
      const cs = chatColumnState.get("feed");
      cs.items = Array.from({length: 510}, (_, index) => ({project_id: 300, message_id: 1000 - index}));
      cs.cursor = "deep"; cs.loaded = true;
      cs.expandedPosts.add("300:501"); cs.expandedPosts.add("300:500");
      cs.expandedPostsTouched.add("300:501"); cs.expandedPostsTouched.add("300:500");
      cs.openReplies.add("300:501"); cs.openReplies.add("300:500");
      cs.inlineThreads.set("300:500", {thread: {remove() {cs.threadRemoved = (cs.threadRemoved || 0) + 1;}}});
      chatDiffAdd(cs.pendingDiff, "300:500", "edits");
      cs.anchor = {message: "300:500", delta: 0}; cs.reviewedKey = "300:500";
      chatEnforcePostLimit(cs);
      syncChatColumnTail(cs);
      return {length: cs.items.length, last: cs.items[cs.items.length - 1].message_id,
        keptExpansion: cs.expandedPosts.has("300:501"), droppedExpansion: cs.expandedPosts.has("300:500"),
        keptTouched: cs.expandedPostsTouched.has("300:501"), droppedTouched: cs.expandedPostsTouched.has("300:500"),
        keptReplies: cs.openReplies.has("300:501"), droppedReplies: cs.openReplies.has("300:500"),
        keptThread: cs.inlineThreads.has("300:501"), droppedThread: cs.inlineThreads.has("300:500"), threadRemoved: cs.threadRemoved || 0,
        diff: cs.pendingDiff.kinds.has("300:500"), anchor: cs.anchor, reviewed: cs.reviewedKey};
    })()`);
    assert.equal(limited.length, 500, "the window keeps only five hundred posts");
    assert.equal(limited.last, 501, "the newest five hundred stay");
    assert.equal(limited.keptExpansion, true, "an expansion inside the window stays");
    assert.equal(limited.droppedExpansion, false, "an expansion outside it is dropped");
    assert.equal(limited.keptTouched, true);
    assert.equal(limited.droppedTouched, false);
    assert.equal(limited.keptReplies, true);
    assert.equal(limited.droppedReplies, false);
    assert.equal(limited.droppedThread, false, "the cached thread outside the window is dropped");
    assert.equal(limited.threadRemoved, 1, "and its DOM is detached");
    assert.equal(limited.diff, false, "a pending diff outside the window is dropped");
    assert.equal(limited.anchor, null, "a reading anchor outside the window is dropped");
    assert.equal(limited.reviewed, null, "a review mark outside the window is dropped");
    assert.equal(postsEl().querySelector(".chat-more").hidden, true, "paging stops at the window limit");
    assert.match(content(postsEl().querySelector(".chat-post-limit")), /読込みは500件までです/, "the limit and the search route are explicit");
    run('(function(){const cs = chatColumnState.get("feed"); cs.items = []; cs.cursor = "deep"; syncChatColumnTail(cs);})()');
    assert.equal(postsEl().querySelector(".chat-more").hidden, false, "paging resumes below the window limit");
    assert.ok(!postsEl().querySelector(".chat-post-limit"), "the limit note leaves with the limit");
    run('(function(){const cs = chatColumnState.get("feed"); cs.threadRemoved = 0; chatResetWindow(cs); renderChatPosts(cs); chatReadColumn(cs, {restart: true});})()');
    await flush();

    // The saved tray: removing a row moves focus to the next row, clearing all to 閉じる.
    run('chatSavedPosts.set("300:1", chatSaveRef(chatColumnState.get("feed").items.find(row => row.message_id === 1))); chatSavedPosts.set("301:2", chatSaveRef(chatColumnState.get("feed").items.find(row => row.message_id === 2)))');
    run("openChatSavedTray()");
    await flush();
    const tray = () => document.body.querySelector(".chat-tray");
    const rows = tray().querySelectorAll(".chat-tray-row");
    const trayList = tray().querySelector(".chat-tray-list");
    const realQuerySelectorAll = trayList.querySelectorAll;
    trayList.querySelectorAll = selector => {
      const found = realQuerySelectorAll.call(trayList, selector);
      const nodeList = {length: found.length};
      found.forEach((node, index) => {nodeList[index] = node;});
      Object.defineProperty(nodeList, Symbol.iterator, {value: found[Symbol.iterator].bind(found)});
      return nodeList;
    };
    rows[0].querySelectorAll("button").find(node => node.textContent === "外す").onclick();
    assert.ok(rows[1].contains(document.activeElement), "focus moves to the next row");
    tray().querySelector(".chat-tray-clear").focus();
    tray().querySelector(".chat-tray-clear").onclick();
    assert.equal(document.activeElement, tray().querySelector(".chat-switcher-close"), "clearing all lands on 閉じる");
    run("closeChatSavedTray({restore: false})");

    // The patient grouping keeps its order until the news is accepted.

    sandbox.groupRows = [{project_id: 300, patient_name: "合成 花子", message_count: 1}, {project_id: 400, patient_name: "合成 次郎", message_count: 1}];
    run("state.patients = groupRows.map(row => ({...row})); patientList()");
    answer = () => ({items: [post(5, 300, {patient_name: "合成 花子"}), post(1, 400, {patient_name: "合成 次郎"})], next_cursor: null, replies: []});
    run('(function(){const cs = chatColumnState.get("feed"); chatResetWindow(cs); renderChatPosts(cs); chatReadColumn(cs, {});})()');
    await flush();
    byId("timeline").querySelector(".chat-feed").querySelectorAll(".chat-feed-view").find(node => node.dataset.feedView === "patient").onclick();
    const order = () => byId("timeline").querySelector(".chat-feed").querySelectorAll(".chat-group").map(card => card.querySelector("h3").textContent);
    assert.deepEqual(order(), ["合成 花子", "合成 次郎"]);
    run('chatColumnState.get("feed").scrollTop = 300');
    answer = () => ({items: [post(9, 400, {patient_name: "合成 次郎"}), post(5, 300, {patient_name: "合成 花子"}), post(1, 400, {patient_name: "合成 次郎"})], next_cursor: null, replies: []});
    await run("refreshChatDeck()");
    await flush();
    assert.deepEqual(order(), ["合成 花子", "合成 次郎"], "a refresh does not move the patients under the reader");
    assert.match(content(byId("timeline").querySelector(".chat-feed").querySelector(".chat-group-scope")), /並びは更新前のまま/);
    postsEl().scrollTo = () => {};  // the harness has no scrolling
    byId("timeline").querySelector(".chat-feed").querySelector(".chat-new-pill").onclick();
    assert.deepEqual(order(), ["合成 次郎", "合成 花子"], "accepting the news re-sorts");
    // Reading up to the top accepts the news too, and the order follows.
    run('chatColumnState.get("feed").scrollTop = 300');
    answer = () => ({items: [post(11, 300, {patient_name: "合成 花子"}), post(9, 400, {patient_name: "合成 次郎"}), post(5, 300, {patient_name: "合成 花子"}), post(1, 400, {patient_name: "合成 次郎"})], next_cursor: null, replies: []});
    await run("refreshChatDeck()");
    await flush();
    assert.deepEqual(order(), ["合成 次郎", "合成 花子"], "held again under the reader");
    postsEl().scrollTop = 0;
    postsEl().listeners.scroll({});
    assert.equal(run('chatDiffCount(chatColumnState.get("feed"))'), 0);
    assert.deepEqual(order(), ["合成 花子", "合成 次郎"], "reaching the top re-sorts once nothing is left to accept");
  } finally {
    sandbox.api = saved.api;
    held.splice(0).forEach(resolve => resolve({items: [], replies: [], next_cursor: null}));
    run('hc.scope = "all"; hc.scopeResolved = null; chatSavedPosts.clear(); closeChatSavedTray({restore: false}); (function(){const cs = chatColumnState.get("feed"); if (cs) {cs.feedView = "time"; cs.filters = new Set(); chatClearDiff(cs);}})()');
    sandbox.location.hash = "";
    await run('setScreen("patients", {view: "mcs"})');
  }
}

async function checkChatColumnWidth() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  sandbox.api = async kind => kind === "chats" ? {items: [], next_cursor: null, replies: []} : {items: [], next_cursor: null};
  sandbox.location.hash = "";
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; state.chatCols = []; chatSavedPosts.clear()');
  await run('setScreen("chats")');
  for (let i = 0; i < 20 && !run('chatColumnState.get("feed").loaded'); i++) await new Promise(resolve => setTimeout(resolve, 0));
  const feedEl = byId("timeline").querySelector(".chat-feed");

  // The grip is a labelled window splitter on every column.
  const grip = feedEl.querySelector(".chat-col-grip");
  assert.ok(grip, "the column carries a width grip");
  assert.equal(grip.getAttribute("role"), "separator", "the grip is a separator");
  assert.equal(grip.getAttribute("aria-orientation"), "vertical", "the separator is vertical");
  assert.equal(grip.getAttribute("aria-valuemin"), "280");
  assert.equal(grip.getAttribute("aria-valuemax"), "640");

  // Arrow keys step the width inside the clamp; the column and the grip follow.
  const key = name => grip.listeners.keydown({key: name, preventDefault() {}});
  key("ArrowRight");
  assert.equal(run('chatColumnState.get("feed").width'), 384, "a step widens from the default");
  assert.equal(feedEl.style.flexBasis, "384px", "the column width applies");
  assert.equal(grip.getAttribute("aria-valuenow"), "384", "the grip reports the width");
  key("ArrowLeft"); key("ArrowLeft");
  assert.equal(run('chatColumnState.get("feed").width'), 336, "steps run both ways");
  for (let i = 0; i < 20; i++) key("ArrowLeft");
  assert.equal(run('chatColumnState.get("feed").width'), 280, "the width never goes below the floor");

  // The width is column state: it survives a round trip away and back.
  await run('setScreen("patients", {view: "mcs"})');
  await run('setScreen("chats")');
  const back = byId("timeline").querySelector(".chat-feed");
  assert.equal(back.style.flexBasis, "280px", "the width reapplies on remount");
  assert.equal(back.querySelector(".chat-col-grip").getAttribute("aria-valuenow"), "280", "the grip follows on remount");
  await run('setScreen("patients", {view: "mcs"})');
}

async function checkChatReviewedMarker() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.staff = []; hc.scope = "all"; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  const day = 1793491200;
  const post = id => ({project_id: 101, message_id: id, patient_name: "合成 花子",
    posted_at_ts: day + id, body_state: "full", body_text: `合成の本文 ${id}`, sender_name: "合成 職員",
    summary_lines: [], summary_zones: [], confirmations: [], attachments: [], metadata_flags: [], patient_context: []});
  sandbox.api = async kind => kind === "chats" ? {items: [post(3), post(2), post(1)], next_cursor: null, replies: []} : {items: [], next_cursor: null};
  sandbox.location.hash = "";
  run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; state.chatCols = []; chatSavedPosts.clear()');
  await run('setScreen("chats")');
  for (let i = 0; i < 20 && !run('chatColumnState.get("feed").loaded'); i++) await new Promise(resolve => setTimeout(resolve, 0));
  const feedEl = byId("timeline").querySelector(".chat-feed");
  const toggles = () => feedEl.querySelectorAll(".chat-reviewed-toggle");
  assert.equal(toggles().length, 3, "every card offers the review marker");

  // One tap marks the frontier: the strip names it and no other card carries it.
  toggles()[1].onclick();
  assert.equal(run('chatColumnState.get("feed").reviewedKey'), "101:2", "the mark lands on the tapped card");
  assert.equal(feedEl.querySelectorAll(".chat-reviewed").length, 1, "one card carries the mark");
  const strip = feedEl.querySelector(".chat-reviewed-strip");
  assert.ok(strip, "the strip shows at the frontier");
  assert.match(content(strip), /ここまで確認済み/, "the strip says what it means");
  assert.equal(strip.parentNode.dataset.message, "101:2", "the strip sits on the marked card");
  assert.equal(toggles()[1].getAttribute("aria-pressed"), "true", "the toggle reflects the mark");
  assert.equal(toggles()[0].getAttribute("aria-pressed"), "false", "other cards stay unmarked");

  // Tapping another card moves the frontier; tapping it again clears it.
  toggles()[0].onclick();
  assert.equal(run('chatColumnState.get("feed").reviewedKey'), "101:3", "the frontier moves");
  assert.equal(feedEl.querySelector(".chat-reviewed-strip").parentNode.dataset.message, "101:3", "the strip follows");
  toggles()[0].onclick();
  assert.equal(run('chatColumnState.get("feed").reviewedKey'), null, "a second tap clears the mark");
  assert.ok(!feedEl.querySelector(".chat-reviewed-strip"), "the strip leaves with the mark");

  // The mark survives leaving the screen and coming back, like the rest of the deck state.
  toggles()[2].onclick();
  await run('setScreen("patients", {view: "mcs"})');
  await run('setScreen("chats")');
  const back = byId("timeline").querySelector(".chat-feed");
  assert.equal(back.querySelector(".chat-reviewed-strip")?.parentNode?.dataset.message, "101:1", "the frontier survives the round trip");
  await run('setScreen("patients", {view: "mcs"})');
}

async function checkChatCardTiers() {
  const run = code => vm.runInContext(code, sandbox);
  run('hc.enabled = true; hc.mode = "chats"; state.project = null');
  // A card with an explicit request zone: the request line leaves the summary and sits
  // right under the heading; warnings never fold in compact density.
  sandbox.row = {project_id: 101, message_id: 50, sender_name: "合成 職員", posted_at_ts: 1793491200,
    body_state: "full", body_complete: true, body_text: "合成の長めの本文".repeat(20),
    summary_lines: ["記録"], summary_zones: [
      {key: "action", label: "📌", total: 1, items: [{text: "合成の依頼"}]},
      {key: "condition", label: "🩺", total: 1, items: [{text: "合成の状態"}]}],
    summary_state: "done", stamp_line: "", confirmations: [], attachments: [], metadata_flags: [],
    stamps: null, flags: null, urgency: null, patient_context: []};
  run('chatWorkspace.density = "standard"');
  const standard = run('chatPost(row, chatColumn("feed"), {feed: false})');
  const heading = standard.querySelector(".post-heading");
  const requestLine = heading.nextElementSibling;
  assert.ok(requestLine && content(requestLine).includes("合成の依頼"), "the request zone is hoisted directly under the heading");
  assert.equal(content(standard).split("合成の依頼").length - 1, 1, "no duplicated request line in the summary");
  const summaryText = content(standard.querySelector(".post-summary"));
  assert.ok(!summaryText.includes("合成の依頼"), "the summary no longer carries the request line");
  assert.match(summaryText, /合成の状態/, "other zones stay in the summary");

  run('chatWorkspace.density = "compact"');
  sandbox.rowWarn = {...sandbox.row, message_id: 51, body_text: "x", reply_count: 3, stored_replies: 1,
    stamp_line: "既読 2/5", summary_state_label: "要約の対象外"};
  const compact = run('chatPost(rowWarn, chatColumn("feed"), {feed: false})');
  const fold = compact.querySelector(".chat-tiers");
  assert.ok(fold, "compact folds tier-2/3");
  assert.match(content(fold), /状態・確認・操作/);
  assert.match(content(fold), /既読 2\/5/, "the stamp state folds into tier-2/3");
  assert.match(content(fold), /要約の対象外/, "the summary state folds into tier-2/3");
  // the missing-reply warning stays outside the fold
  assert.ok(!content(fold).includes("未取得の返信があります"), "warnings never fold");
  assert.match(content(compact), /未取得の返信があります/);
  assert.ok(compact.querySelector(".reply-link"), "the detail link stays visible");
  run('chatWorkspace.density = "standard"');
}

// Post cards in the chat deck: the 80-character / two-line short rule, no summary restating a
// short post, three densities with a per-column override, observed edits never folded,
// sender-key runs, replies opened in place, and density changes that send nothing.
async function checkChatCardDensity() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const saved = {api: sandbox.api, opsPost: sandbox.opsPost, hcPost: sandbox.hcPost};
  const flush = async () => {for (let i = 0; i < 30; i++) await tick();};
  const day = 1793491200;
  const row = (id, text, extra = {}) => ({project_id: 101, message_id: id, patient_name: "合成 花子", sender_name: "合成 職員",
    posted_at_ts: day + id, body_state: "full", body_complete: true, body_text: text, summary_state: "done",
    summary_lines: ["合成の要約"], summary_zones: [{key: "condition", label: "🩺", total: 1, items: [{text: "合成の状態"}]}],
    stamp_line: "", confirmations: [], attachments: [], metadata_flags: [], patient_context: [], ...extra});
  const calls = [];
  let writes = 0;
  sandbox.opsPost = async () => {writes += 1; return {};};
  sandbox.hcPost = async () => {writes += 1; return {};};
  let feedItems = [];
  sandbox.api = async (kind, values) => {
    calls.push(kind);
    if (kind === "chats") return {items: values?.project == null ? feedItems : feedItems.filter(item => item.project_id === values.project), next_cursor: null, replies: []};
    if (kind === "thread") return {project_id: values.project, items: [
      {...row(301, "合成の返信 一"), parent_id: values.message, posted_at_ts: day + 400},
      {...row(302, "合成の返信 二"), parent_id: values.message, posted_at_ts: day + 500}], next_cursor: null};
    return {items: [], next_cursor: null};
  };
  try {
    run('hc.enabled = true; hc.routes = false; hc.mode = "chats"; hc.scope = "all"; hc.actor = null; state.project = null; chatWorkspace.density = "standard"; chatColumnState.clear()');
    const card = (data, cs = 'chatColumn("feed")') => {sandbox.cardRow = data; return run(`chatPost(cardRow, ${cs}, {feed: false})`);};
    const isOpen = node => Boolean(node.querySelector(".post-original")?.open);
    // 79 / 80 / 81 characters on one line; two and three short lines.
    const text = n => "合".repeat(n);
    for (const [n, short] of [[79, true], [80, true], [81, false]]) {
      const node = card(row(n, text(n)));
      assert.equal(isOpen(node), short, `${n} characters ${short ? "are" : "are not"} short`);
      assert.equal(Boolean(node.querySelector(".post-summary")), !short, `${n} characters: the summary ${short ? "leaves" : "stays"}`);
      assert.match(content(node), new RegExp(text(n)), "the original text is always there");
    }
    for (const [body, short] of [["合成の一行目\n合成の二行目", true], ["合成の一行目\n合成の二行目\n合成の三行目", false], ["合成の一行目\n合成の二行目\n", true]]) {
      const node = card(row(90, body));
      assert.equal(isOpen(node), short, `${body.split("\n").length} lines: short=${short}`);
    }
    // A short post keeps the qualifiers its text alone does not flag; the restating lines go.
    const qualified = card(row(91, "母が食べられないと本人が話した", {summary_zones: [
      {key: "condition", label: "🩺", total: 1, items: [{text: "食べられない"}]},
      {key: "others", label: "👪", total: 1, items: [{text: "ご家族の状態"}]},
      {key: "conditional", label: "📎", total: 1, items: [{text: "本人が希望した場合のみ連絡"}]}]}));
    const kept = content(qualified.querySelector(".post-summary"));
    assert.match(kept, /ご家族の状態/, "the family qualifier stays");
    assert.match(kept, /本人が希望した場合のみ連絡/, "a conditional request stays");
    assert.ok(!kept.includes("食べられない"), "the line restating the text leaves");
    // The request line stays tier-1 above a short post's text.
    const request = card(row(92, "合成の依頼です", {summary_zones: [{key: "action", label: "📌", total: 1, items: [{text: "合成の依頼"}]}]}));
    assert.match(content(request), /合成の依頼/, "the hoisted request survives the trim");
    assert.ok(!request.querySelector(".post-summary"), "and nothing else restates the short text");
    // The shared card is unchanged outside the chat deck.
    const plain = run("post")(row(93, text(20)), false);
    assert.ok(plain.querySelector(".post-summary"), "post() keeps its summary for short posts");
    assert.equal(plain.querySelector(".post-original").open, false, "post() keeps the original closed");

    // Three densities on a long post with an observed edit and a missing reply.
    const long = row(94, text(200), {change_observed_at: day, reply_count: 3, stored_replies: 1, stamp_line: "既読 2/5"});
    run('chatWorkspace.density = "standard"');
    const standard = card(long);
    assert.equal(isOpen(standard), false, "standard keeps a long original closed");
    assert.ok(standard.querySelector(".post-summary"), "standard leads with the summary");
    assert.ok(!standard.querySelector(".chat-tiers"), "standard folds nothing");
    run('chatWorkspace.density = "compact"');
    const compact = card(long);
    const fold = compact.querySelector(".chat-tiers");
    assert.ok(fold, "compact folds tier-2/3");
    assert.match(content(fold), /既読 2\/5/, "the stamp state folds");
    assert.ok(!content(fold).includes("変更を検知"), "an observed edit never folds");
    assert.match(content(compact), /変更を検知/);
    assert.ok(!content(fold).includes("未取得の返信があります"), "warnings never fold");
    assert.ok(!content(fold).includes("ここで開く"), "the in-place replies stay outside the fold");
    run('chatWorkspace.density = "original"');
    assert.equal(isOpen(card(long)), true, "原文重視 opens the original");
    run('chatWorkspace.density = "standard"');

    // The deck: same-sender runs by sender key within one room and thread.
    feedItems = [
      row(10, "合成 十", {sender_key: "k1"}), row(9, "合成 九", {sender_key: "k1"}),
      row(8, "合成 八", {sender_key: "k2"}), row(7, "合成 七", {sender_key: null}), row(6, "合成 六", {sender_key: null}),
      row(5, "合成 五", {sender_key: "k2", parent_id: 1}), row(4, "合成 四", {sender_key: "k2", parent_id: 1}),
      row(3, "合成 三", {sender_key: "k2", stored_replies: 2, reply_count: 2})].map(item => ({...item, posted_at_ts: day + item.message_id}));
    sandbox.location.hash = "";
    run('chatColumnState.clear(); chatWorkspace.columns = []; chatWorkspace.activeKey = "feed"; state.chatCols = []');
    await run('setScreen("chats")');
    await flush();
    const feedEl = () => byId("timeline").querySelector(".chat-feed");
    const cont = id => feedEl().querySelector(`[data-message="101:${id}"]`).classList.contains("chat-post-cont");
    assert.equal(cont(9), true, "the same sender key continues the run");
    assert.equal(cont(8), false, "another sender breaks it, even with the same display name");
    assert.equal(cont(6), false, "missing sender keys never match");
    assert.equal(cont(4), true, "replies to the same parent by the same sender continue");
    assert.equal(cont(3), false, "a root after replies starts a new run");

    // Replies open in place, survive re-renders without a second read, and close.
    const root = () => feedEl().querySelector('[data-message="101:3"]');
    const toggle = root().querySelector(".chat-inline-replies-toggle");
    assert.ok(toggle, "a root with stored replies offers them in place");
    assert.equal(toggle.textContent, "返信2件をここで開く");
    assert.equal(toggle.getAttribute("aria-expanded"), "false");
    calls.length = 0;
    toggle.onclick();
    await flush();
    assert.deepEqual(calls, ["thread"], "opening reads the thread once");
    assert.match(content(root()), /合成の返信 一[\s\S]*合成の返信 二/, "the replies show inside the card, oldest first");
    assert.equal(toggle.getAttribute("aria-expanded"), "true");

    // Open the patient column, then change densities: nothing is sent or re-read.
    await run("openOrFocusChatColumn(101)");
    await flush();
    const patientEl = () => byId("timeline").querySelector('.chat-col[data-chat-key="p101"]');
    calls.length = 0; writes = 0;
    const patientSelect = patientEl().querySelector(".chat-density");
    assert.equal(patientSelect.getAttribute("aria-label"), "この列のカードの表示密度");
    assert.equal(patientSelect.children[0].textContent, "全体と同じ（標準）", "a column follows the deck by default");
    patientSelect.value = "original";
    patientSelect.onchange();
    assert.equal(isOpen(patientEl().querySelector('[data-message="101:10"]')), true, "the column override opens its originals");
    assert.equal(isOpen(feedEl().querySelector('[data-message="101:10"]')), true, "a short post is open everywhere");
    const longIn = el => el.querySelector('[data-message="101:3"]');
    const feedSelect = feedEl().querySelector(".chat-density");
    assert.deepEqual(feedSelect.children.map(node => node.textContent), ["標準", "コンパクト", "原文重視"], "the deck-wide labels");
    feedSelect.value = "compact";
    feedSelect.onchange();
    assert.equal(run("chatWorkspace.density"), "compact");
    assert.equal(patientEl().querySelector(".chat-density").children[0].textContent, "全体と同じ（コンパクト）", "the follow option names the deck density");
    assert.equal(longIn(feedEl()).dataset.density, "compact", "the feed follows the deck");
    assert.equal(longIn(patientEl()).dataset.density, "original", "the overridden column keeps its own");
    assert.match(content(root()), /合成の返信 一/, "an opened thread survives the re-render");
    patientEl().querySelector(".chat-density").value = "";
    patientEl().querySelector(".chat-density").onchange();
    assert.equal(longIn(patientEl()).dataset.density, "compact", "「全体と同じ」 follows the deck again");
    assert.deepEqual(calls, [], "density changes read nothing again");
    assert.equal(writes, 0, "density changes send nothing");
    feedSelect.value = "standard";
    feedSelect.onchange();
    root().querySelector(".chat-inline-replies-toggle").onclick();
    assert.ok(!content(root()).includes("合成の返信 一"), "closing removes the replies");
    assert.equal(root().querySelector(".chat-inline-replies-toggle").textContent, "返信2件をここで開く");
  } finally {
    Object.assign(sandbox, saved);
    run('chatWorkspace.density = "standard"');
    await run('setScreen("patients", {view: "mcs"})');
  }
}

// A4-5 (#1066, F6): three sentences mixed in one post — a family member's state told by the
// patient, a conditional request and a dated negation — in a short and a long post at each of
// the three densities, checked against a truth table: every sentence stays readable without
// opening anything, the family's state never reads as the patient's own change, the condition
// and the qualifier keep their own lines outside any fold, and 「なし」「本日」 are never cut off.
async function checkChatDensityTruthTable() {
  const run = code => vm.runInContext(code, sandbox);
  const saved = {api: sandbox.api, opsPost: sandbox.opsPost, hcPost: sandbox.hcPost};
  const day = 1793491200;
  let writes = 0;
  sandbox.opsPost = async () => {writes += 1; return {};};
  sandbox.hcPost = async () => {writes += 1; return {};};
  sandbox.api = async () => ({items: [], next_cursor: null});
  // who / condition / negation and time, one row per sentence
  const truth = [
    {sentence: "母が食べられないと本人が話した", zone: "others", label: "👪", line: "母が食べられない（本人の話・家族の状態）", tone: "aside", qualifier: true},
    {sentence: "本人が希望した場合のみ連絡", zone: "conditional", label: "📎", line: "本人が希望した場合のみ連絡", tone: "act", qualifier: true},
    {sentence: "本日は発熱なし", zone: "condition", label: "🩺", line: "本日は発熱なし", tone: "change", qualifier: false},
  ];
  const short = truth.map(row => row.sentence).join("。") + "。";
  const long = short + "\n" + "合成の経過記録".repeat(14);
  const row = (id, text) => ({project_id: 101, message_id: id, patient_name: "合成 花子", sender_name: "合成 職員",
    posted_at_ts: day + id, body_state: "full", body_complete: true, body_text: text, summary_state: "done",
    summary_lines: ["合成の要約"], summary_zones: truth.map(item => ({key: item.zone, label: item.label, total: 1, items: [{text: item.line}]})),
    stamp_line: "既読 1/3", confirmations: [], attachments: [], metadata_flags: [], patient_context: []});
  const card = data => {sandbox.cardRow = data; return run('chatPost(cardRow, chatColumn("feed"), {feed: false})');};
  const outsideFold = (node, line) => !node.querySelector(".chat-tiers")?.contains(line);
  const readable = (node, text) => {
    const original = node.querySelector(".post-original");
    if (original?.open && content(original).includes(text)) return true;
    return node.querySelectorAll(".zone").some(line => outsideFold(node, line) && content(line).includes(text));
  };
  try {
    run('hc.enabled = true; hc.routes = false; hc.mode = "chats"; hc.scope = "all"; hc.actor = null; state.project = null; chatColumnState.clear()');
    assert.ok(Array.from(short).length <= 80 && Array.from(long).length > 80, "one short and one long post");
    for (const density of ["standard", "compact", "original"]) {
      run(`chatWorkspace.density = ${JSON.stringify(density)}`);
      for (const [variant, text, id] of [["short", short, 501], ["long", long, 502]]) {
        const node = card(row(id, text));
        const where = `${density}/${variant}`;
        for (const item of truth) {
          assert.ok(readable(node, item.sentence) || readable(node, item.line), `${where}: 「${item.sentence}」 reads without opening anything`);
          if (item.qualifier) {
            const line = node.querySelectorAll(`.zone-${item.tone}`).find(zone => content(zone).includes(item.line));
            assert.ok(line, `${where}: 「${item.line}」 keeps its own line`);
            assert.ok(outsideFold(node, line), `${where}: 「${item.line}」 never folds`);
          }
        }
        assert.ok(!node.querySelectorAll(".zone-change").some(zone => content(zone).includes("食べられない")),
          `${where}: the family's state never reads as the patient's own change`);
        for (const zone of node.querySelectorAll(".zone").filter(zone => content(zone).includes("発熱"))) {
          assert.match(content(zone), /本日[\s\S]*なし/, `${where}: the negation and the day stay with 発熱`);
        }
        assert.match(content(node), /本日は発熱なし/, `${where}: the original sentence is kept`);
      }
    }
    assert.equal(writes, 0, "showing the densities sends nothing");
  } finally {
    Object.assign(sandbox, saved);
    run('chatWorkspace.density = "standard"; chatColumnState.clear()');
    await run('setScreen("patients", {view: "mcs"})');
  }
}

async function checkScreenRegistryAndHash() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const params = () => new URLSearchParams((sandbox.location.hash || "").replace(/^#/, ""));
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.day = null; hc.staff = []; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
  // Pharmacy episode tab must be hidden when the pharmacy module is not active.
  run('hc.meta = {...(hc.meta || {}), modules: []}');
  assert.equal(run('hcScreens.definition("pharmacy.episode")'), null, "pharmacy episode tab stays hidden without pharmacy module");
  run('hc.meta = {...(hc.meta || {}), modules: [{name: "pharmacy"}]}');
  sandbox.api = async kind => {
    if (kind === "hc/patients") return {items: []};
    if (kind === "hc/visits" || kind === "hc/days") throw new Error("合成 読込失敗");
    if (kind === "hc/sheet") throw new Error("合成 台帳読込失敗");
    return {items: [], next_cursor: null};
  };
  sandbox.location.hash = "";
  await run('setScreen("visits", {date: "2026-12-01"})');
  assert.equal(run("hc.mode"), "visits");
  assert.equal(params().get("screen"), "visits");
  assert.equal(params().get("date"), "2026-12-01");
  assert.equal(document.body.dataset.view, "");
  const expectedModes = ["チャット", "今日", "患者", "連絡・タスク", "訪問"];
  const navButtons = byId("hc-modes").children.filter(node => node.tagName === "button");
  assert.deepEqual(navButtons.filter(node => !node.className).map(node => node.textContent.replace(/\u200b/g, "")), expectedModes);
  assert.equal(byId("hc-scope-bar").parentElement, byId("hc-tools"), "the reading scope is one of the global controls");
  const globalControls = byId("hc-tools").children;
  assert.ok(globalControls.indexOf(byId("hc-modes")) < globalControls.indexOf(byId("hc-scope-bar")), "scope follows navigation");
  assert.ok(globalControls.indexOf(byId("hc-scope-bar")) < globalControls.indexOf(byId("hc-account")), "operator and settings follow scope");
  assert.equal(byId("hc-actor").closest("label").parentElement.className, "hc-account-menu", "operator choice lives in the account menu");
  run('hc.resident = true; hc.user = {staff_id: 2, name: "合成 看護師"}; hc.device = {mode: "personal"}; updateAccountMenu()');
  assert.equal(byId("hc-account-name").textContent, "合成 看護師");
  assert.equal(byId("account-login").hidden, false, "personal devices keep login settings in the account menu");
  assert.equal(byId("account-logout").hidden, false, "signed-in staff can always find logout in the account menu");
  assert.equal(byId("account-logout").children.at(-1).textContent, "ログアウト");
  run('hc.device = {mode: "shared"}; updateAccountMenu()');
  assert.equal(byId("account-logout").children.at(-1).textContent, "職員切替", "shared terminals label the same lock action honestly");
  assert.equal(byId("account-login").hidden, true, "shared terminals keep one staff-switch action rather than duplicate login settings");
  run('hc.resident = false; hc.user = null; hc.device = null; updateAccountMenu()');
  assert.ok(byId("hc-scope-bar").querySelector(".scope-icon"), "compact widths still identify the patient scope");
  assert.equal(byId("scope-outside").parentElement, byId("site-header"), "exceptional scope status does not squeeze the menu");
  assert.equal(byId("page-head").contains(byId("hc-scope-bar")), false, "the patient header keeps its width for patient identity");
  // Module and master-data screens stay under その他 at every width, keeping the bar to daily work.
  const overflow = byId("hc-modes").children.find(node => node.tagName === "details");
  const extraKeys = overflow ? overflow.querySelectorAll("button").map(node => node.screenKey) : [];
  assert.deepEqual(navButtons.map(node => node.screenKey), ["chats", "today", "patients", "collab", "visits"], "secondary screens never crowd the top-level bar");
  assert.ok(!run('hcScreens.items["pharmacy.episode"]') || extraKeys.includes("pharmacy.episode"), "module screens stay reachable");
  const path = require("node:path");
  const markup = fs.readFileSync(path.join(path.dirname(process.argv[2]), "index.html"), "utf8");
  assert.doesNotMatch(markup, /hc-patient-view|統合一覧/);
  // The bell announces a dialog. The panel is one, named by its heading. A static aria-modal
  // would match `[aria-modal="true"]` while hidden and stop page scrolling and reading restores.
  const drawerTag = markup.match(/<[a-z]+ id="notif-drawer"[^>]*>/)[0];
  assert.match(drawerTag, /^<div /);
  assert.match(drawerTag, /role="dialog"/);
  assert.match(drawerTag, /aria-labelledby="notif-drawer-title"/);
  assert.doesNotMatch(drawerTag, /aria-modal/);

  sandbox.location.hash = "#screen=missing";
  await run("restoreScreenFromHash()");
  assert.equal(run("hc.mode"), "chats");
  assert.equal(params().get("screen"), "chats");
  assert.equal(params().get("view"), null);
  for (const view of ["unified", "register", "mcs"]) {
    sandbox.location.hash = "#screen=patients&view=" + view;
    await run("restoreScreenFromHash()");
    assert.equal(byId("patient-name").textContent, "患者一覧");
    assert.equal(document.body.dataset.listKind, "unified");
    assert.equal(params().get("view"), null);
  }

  sandbox.location.hash = "#screen=visits&date=2026-12-02";
  await run("restoreScreenFromHash()");
  assert.equal(run("hc.mode"), "visits");
  assert.equal(run("hc.day"), "2026-12-02");

  sandbox.location.hash = "#mode=staff";
  await run("restoreScreenFromHash()");
  assert.equal(run("hc.mode"), "office");
  assert.equal(params().get("section"), "staff");

  sandbox.location.hash = "#screen=patients&view=register&patient=12";
  await run("restoreScreenFromHash()");
  assert.equal(run("hc.mode"), "patients");
  assert.equal(run("hc.patientView"), "unified");
  assert.equal(run("hc.patient"), 12);
  assert.equal(params().get("patient"), "12");

  sandbox.location.hash = "#project=205";
  await run("restoreScreenFromHash()");
  assert.equal(run("hc.mode"), "patients");
  assert.equal(params().get("project"), "205");

  sandbox.location.hash = "#screen=patients&view=mcs&project=205";
  assert.equal(run("rememberedId()"), 205);

  run("state.lastProject = null");
  run("selectPatient")({project_id: 222, heading: "合成 患者222", message_count: 1});
  assert.equal(run("state.lastProject"), 222);
  assert.equal(params().get("project"), "222");
  await run('setScreen("visits", {date: "2026-12-03"})');
  assert.equal(params().get("project"), null);
  await run('setScreen("patients", {view: "mcs"})');
  assert.equal(params().get("project"), "222");

  await run('setScreen("visits", {date: "2026-12-04"})');
  await run('setScreen("office", {section: "closing"})');
  assert.equal(params().get("section"), "closing", "the office link names the screen just opened");
  assert.equal(byId("panel-view").querySelector(".office-switch").querySelector("select").value, "closing");
  assert.equal(byId("panel-view").querySelector(".tabs").children.length, 9, "navigation also works without a staff session");
  await run('setScreen("office", {section: "staff"})');
  assert.equal(params().get("section"), "staff");
  assert.equal(document.body.dataset.listKind, "none", "the staff directory does not need a patient list");
  await run("loadHcPatients()");
  await button(byId("patients"), "＋ 患者を登録").onclick();
  assert.equal(run("hc.mode"), "patients");
  assert.equal(run("hc.patientView"), "unified");
  assert.equal(params().get("screen"), "patients");
  assert.equal(byId("patient-name").textContent, "新しい患者");

  sandbox.api = async kind => kind === "session" ? {csrf: "", homecare: false, routes: false, resident: false, user: null, stamps: {}, vocabulary: {}} : {items: [], next_cursor: null};
  byId("hc-modes").replaceChildren(); byId("hc-tools").hidden = true;
  await run("initHomecare()");
  assert.equal(byId("hc-tools").hidden, true);
  assert.equal(byId("hc-modes").children.length, 0);

  sandbox.location.hash = "#screen=patients&scope=facility%3A999";
  byId("hc-tools").hidden = true;
  run('hc.enabled = true; hc.scope = "all"; hc.scopeResolved = null; hc.user = null; hc.actor = null; hc.navLoaded = true');
  assert.equal(await run("loadScopeBar({items: []})"), false);
  assert.equal(byId("hc-tools").hidden, false, "scope recovery keeps the global controls visible");
  assert.equal(byId("hc-scope-bar").hidden, false);
  assert.equal(byId("hc-scope").value, "");
  assert.equal(byId("scope-name").textContent, "範囲を選択");
  assert.ok(byId("hc-modes").children.length > 0, "scope recovery still offers the main screens");
  assert.match(content(byId("panel-view")), /選び直してください/);
  const beforeSession = [];
  let answer, finishMeta;
  sandbox.api = async kind => {
    if (kind === "session") return new Promise(resolve => {answer = resolve;});
    beforeSession.push(kind);
    if (kind === "hc/meta") return new Promise(resolve => {finishMeta = resolve;});
    return {items: [], next_cursor: null};
  };
  sandbox.location.hash = "#screen=today";
  run('state.startupHash = "#screen=today"');
  const starting = run("initHomecare()");
  assert.deepEqual(beforeSession, []);
  answer({csrf: "", homecare: true, resident: false, summary: false});
  await new Promise(resolve => setImmediate(resolve));
  for (const kind of ["hc/meta", "hc/facilities", "hc/staff"]) assert.ok(beforeSession.includes(kind));
  assert.ok(!beforeSession.includes("hc/patients"), "do not load patient rows before installing the scope");
  finishMeta({qualifications: {}, roles: {}, visit_kinds: {}});
  await starting;
  assert.equal(run("hc.mode"), "today");
  assert.equal(beforeSession.includes("patients"), false, "no implicit MCS patient on the work list");
  assert.equal(beforeSession.includes("people"), false, "nor the linked-people read");
  assert.equal(beforeSession.includes("timeline"), false);

  sandbox.api = async kind => {
    if (kind === "session") return {csrf: "", homecare: true, routes: false, resident: false, user: null, stamps: {}, vocabulary: {}};
    if (kind === "hc/meta") return {qualifications: {}, roles: {}, visit_kinds: {}};
    return {items: [], next_cursor: null};
  };
  run('hc.mode = "patients"; hc.patientView = "mcs"; hc.staff = []; hc.enabled = false; state.project = null; state.lastProject = null; state.startupHash = "#project=205"');
  sandbox.location.hash = "#project=205";
  await run("initHomecare()");
  assert.equal(run("hc.mode"), "patients");
  assert.equal(params().get("project"), "205");
  run('hc.mode = "patients"; hc.patientView = "mcs"; hc.staff = []; hc.enabled = false; state.startupHash = ""');
  await run("initHomecare()");
  assert.equal(run("hc.mode"), "office", "a project hash written after startup must not cancel first-run staff setup");
  const firstStaff = byId("panel-view").querySelector(".staff-form");
  assert.ok(content(firstStaff).includes("最初の職員は在籍中の管理者"));
  assert.equal(firstStaff.querySelector('[name="admin"]'), null, "administration is compulsory on first registration");
  assert.equal(firstStaff.querySelector('[name="active"]'), null);
  assert.equal(run('directoryKey("ごうせい　Ａ")'), run('directoryKey("ゴウセイa")'));
  assert.equal(run('assignmentText("duty",{start_min: 1260, end_min: 480})'), "毎日 21:00〜翌日 08:00");
  assert.equal(run('assignmentText("duty",{start_min: 360, end_min: 900})'), "毎日 06:00〜15:00");
  assert.equal(run('staffCanManage()'), false);
  run('hc.mode = "patients"; hc.patientView = "mcs"; hc.staff = []; hc.enabled = false; state.startupHash = ""');
  sandbox.location.hash = "";
  await run("initHomecare()");
  assert.equal(run("hc.mode"), "office");
  sandbox.location.hash = "";
}


async function checkBulkLinkReview() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  run('hc.enabled = true; hc.actor = 1; hc.csrf = "synthetic"; hc.mode = "patients"; hc.patientView = "unified"; hc.patientSection = "links"; hc.patients = []');
  sandbox.api = async kind => {
    if (kind === "hc/link-candidates") return {
      patients: [{patient_id: 7, name: "合成 花子", kana: "ゴウセイ ハナコ", candidates: [
        {project_id: 11, patient_name: "合成 花子"}, {project_id: 12, patient_name: "合成　花子"}]}],
      rooms: [{project_id: 11, patient_name: "合成 花子"}, {project_id: 12, patient_name: "合成　花子"}, {project_id: 13, patient_name: "合成 太郎"}]};
    if (kind === "hc/patients") return {items: []};
    return {items: [], next_cursor: null};
  };
  await run("showLinkReview()");
  const panel = byId("panel-view");
  assert.match(content(panel), /氏名が一致する候補だけを並べています。自動では対応付けません/);
  assert.match(content(panel), /結ぶ 0 件・結ばない 0 件・後で 1 件/);
  const table = panel.querySelector("table");
  const linkButton = find(table, node => node.textContent === "結ぶ");
  const confirm = find(panel, node => node.textContent === "選んだ内容を確認");
  assert.equal(confirm.disabled, true);
  const select = table.querySelector("select");
  assert.equal(linkButton.disabled, true, "no implicit choice for two rooms with the same name");
  select.value = "12"; select.onchange();
  assert.equal(linkButton.disabled, false);
  linkButton.onclick();
  select.value = "11"; select.onchange();
  assert.equal(confirm.disabled, true, "changing the room discards a decision made for another ID");
  linkButton.onclick();
  assert.match(content(panel), /結ぶ 1 件・結ばない 0 件・後で 0 件/);
  assert.equal(confirm.disabled, false);
  const previous = sandbox.reviewAction;
  let posted, review;
  sandbox.reviewAction = async options => {review = options; return false;};
  sandbox.fetch = async (_route, options) => {
    posted = JSON.parse(options.body);
    return {ok: true, json: async () => ({results: [{patient: 7, project: 11, ok: true}], linked: 1})};
  };
  await confirm.onclick();
  assert.equal(posted, undefined, "cancelling the review sends no link");
  assert.match(JSON.stringify(review.fields), /職員ID 1.*患者ID 7.*MCS ID 11/);
  sandbox.reviewAction = async () => {run("hc.actor = 2"); return true;};
  await confirm.onclick();
  assert.equal(posted, undefined, "the operator must still match the review");
  run("hc.actor = 1");
  sandbox.reviewAction = async () => true;
  await confirm.onclick();
  sandbox.reviewAction = previous;
  assert.equal(posted.actor, 1);
  assert.deepEqual(posted.rows, [{patient: 7, project: 11}]);
  assert.match(content(panel), /対応付けました/);
  sandbox.api = () => {throw new Error("must not read all candidates in a narrower scope");};
  run('hc.scope = "home"'); await run("showLinkReview()");
  assert.match(content(panel), /全体に切り替えて候補を見る/);
  assert.equal(panel.querySelector("table"), null);
  run('hc.scope = "all"');
}

// Individual preferences and a shared end date must survive the form/confirmation boundary.
async function checkMcsProfessionals() {
  const run = code => vm.runInContext(code, sandbox);
  const priorReview = sandbox.reviewAction, priorApi = sandbox.api, priorFetch = sandbox.fetch;
  const patient = {name: "合成 患者", patient_id: 7, version: 2};
  const mcs = {kind: "patient_room", project_id: 11, project_ids: [11, 22]};
  const first = {name: "合成 そら", profession: "看護師", organization: "合成 訪問室", sender_id: "51",
    observed_at: 1764900001, revision: "choice-one"};
  const second = {...first, organization: "合成 相談室", sender_id: "52", revision: "choice-two"};
  const data = {projects: [11, 22], patient_version: 2, items: [first, second]};
  let reads = 0, dialog, accept = false, linked = [], source = data;
  const posts = [];
  try {
    run("hc.actor = 1");
    sandbox.api = async (route, params) => {
      assert.equal(params.patient, 7);
      if (route === "hc/patient-organizations") {
        assert.equal(params.professionals, 1);
        return {items: [], professionals: linked};
      }
      assert.equal(route, "hc/professional-candidates"); reads++;
      return source;
    };
    sandbox.reviewAction = async review => {dialog = review; return accept;};
    sandbox.fetch = async (route, options) => {
      posts.push([route, JSON.parse(options.body)]);
      if (route.endsWith(".link")) {
        linked = [{...second, revision: null, professional_id: 41}];
        source = {...data, items: [first]};
        return reply({record: {patient_id: 7, professional_id: 41}});
      }
      linked = []; source = data;
      return reply({done: true});
    };
    const section = run("organizationSection")(patient, () => true, mcs); await settle();
    assert.equal(reads, 0, "only read posts when the operator opens the choices");
    button(section, "MCSの所属から選ぶ").click(); await settle();
    assert.equal(reads, 1);
    const picker = section.querySelector(".professional-picker");
    assert.match(content(picker), /候補 2件/);
    const field = picker.querySelector("input");
    field.value = "相談"; field.oninput();
    assert.match(content(picker), /候補 1件/); assert.doesNotMatch(content(picker), /合成 訪問室/);
    button(picker, "紐付ける").click(); await settle();
    assert.equal(posts.length, 0);
    assert.match(dialog.fields[0][1], /患者ID 7/);
    assert.deepEqual(Array.from(dialog.fields[3]), ["所属", second.organization]);
    accept = true; button(picker, "紐付ける").click(); await settle();
    assert.deepEqual(posts[0], ["api/hc/patient-professional.link", {patient: 7, revision: "choice-two", actor: 1}]);
    assert.match(content(section), /MCS送信者ID 52/);
    const summary = content(run("professionalSummary")([first, second]));
    assert.match(summary, /MCS送信者ID 51/); assert.match(summary, /MCS送信者ID 52/);
    assert.doesNotMatch(content(run("professionalSummary")([first])), /送信者ID/);
    button(section, "候補を閉じる").click();
    button(section, "紐付けを解除").click(); await settle();
    assert.deepEqual(posts[1], ["api/hc/patient-professional.end", {patient: 7, id: 41, actor: 1}]);
    source = {...data, patient_version: 3};
    button(section, "MCSの所属から選ぶ").click(); await settle();
    assert.match(content(picker), /患者情報を更新/);
    assert.equal(button(picker, "紐付ける"), null);
    const group = run("organizationSection")(patient, () => true, {project_id: 33, kind: "facility_group"});
    await settle(); assert.equal(group.querySelector(".professional-contacts").hidden, true);
  } finally {
    sandbox.reviewAction = priorReview; sandbox.api = priorApi; sandbox.fetch = priorFetch;
  }
}

async function checkPatientOrganizations() {
  const run = code => vm.runInContext(code, sandbox);
  const patient = {name: "合成 患者", patient_id: 7}, today = "2026-12-10";
  const row = {link_id: 14, relation: "physician", relation_label: "主治医", organization_id: 3, organization_name: "合成 医院",
    organization_phone: "000-0000-0000", contact: {contact_id: 21, role: "窓口", hours: "平日"}, started_on: "2026-12-05", version: 4};
  const ended = {...row, ended_on: today};
  assert.equal(run("relationState")(ended, "2026-12-04"), "開始予定");
  assert.equal(run("relationState")(ended, row.started_on), "現在");
  assert.equal(run("relationState")(ended, today), "現在");
  assert.equal(run("relationState")(ended, "2026-12-11"), "終了");
  assert.equal(run("overlappingRelation")([ended], {...row, started_on: today}), ended);
  assert.equal(run("overlappingRelation")([ended], {...row, started_on: "2026-12-11"}), undefined);
  assert.equal(run("overlappingRelation")([ended], {...row, relation: "nursing"}), undefined);
  const display = run("relatedOrganization")(patient, ended, today, () => {});
  assert.equal(display.querySelector(".tel").href, "tel:00000000000");
  assert.match(content(display), /窓口.*平日/);
  assert.equal(button(display, "終了日を記録"), null);
  const priorReview = sandbox.reviewAction, priorFetch = sandbox.fetch, priorApi = sandbox.api;
  const posted = [];
  let question, accept = false, reads = 0;
  try {
    run("hc.actor = 1");
    sandbox.reviewAction = async review => {
      question = review;
      if (!accept) return null;
      const date = review.controls[0].querySelector("input");
      assert.equal(date.min, row.started_on);
      date.value = today;
      return review.collect();
    };
    sandbox.fetch = async (url, options) => {
      posted.push([url, JSON.parse(options.body)]);
      return reply({done: true});
    };
    const entry = run("relatedOrganization")(patient, row, today, () => {reads++;});
    const end = button(entry, "終了日を記録");
    end.click(); await tick();
    assert.match(question.fields[0][1], /患者ID 7/);
    assert.match(question.fields[1][1], /事業所ID 3/);
    assert.match(question.fields[2][1], /担当者ID 21/);
    assert.equal(posted.length, 0);
    accept = true; end.click(); await tick();
    assert.deepEqual(posted, [["api/hc/patient-organization.end", {id: 14, expected_version: 4, ended_on: today, actor: 1}]]);
    assert.equal(reads, 1);

    // A mismatching success response must not select a different directory entry.
    const choices = [], requests = [];
    const fixture = {name: "合成 事業所", facility_id: null, kind: "other", kana: "", phone: "000", fax: "", address: ""};
    const found = {...fixture, organization_id: 6, version: 1};
    let items = [{...found, phone: "111"}], pick = "";
    sandbox.fetch = async url => {requests.push(url); return reply({record: items[0]});};
    sandbox.api = async (kind, params) => {requests.push([kind, params.picker]); return {items};};
    sandbox.reviewAction = async review => {
      if (!review.collect) return true;
      const select = review.controls[0].querySelector("select");
      assert.equal(select.required, true);
      assert.equal(select.options[0].value, "");
      select.value = pick;
      return review.collect();
    };
    const form = run("directoryForm")({items: [], facilities: [], kinds: {other: "その他"}}, null,
      (item, context) => choices.push([item.organization_id, context.existing]));
    const input = key => form.querySelector(`[name="${key}"]`);
    input("name").value = " 合成 事業所 ";
    input("phone").value = "000";
    input("kind").value = "other";
    const save = () => form.onsubmit({preventDefault() {}});
    await save();
    assert.equal(input("name").readOnly, true);
    assert.equal(input("kind").disabled, true);
    const compare = button(form, "最新の記録と比べる");
    await save(); await compare.onclick();
    assert.match(content(form), /同じ内容の機関は確認できません/);
    assert.equal(input("name").value, " 合成 事業所 ");
    items = [found, {...found, organization_id: 8}];
    await compare.onclick();
    assert.deepEqual(choices, [], "an identical name and phone cannot silently decide an ID");
    pick = "8"; await compare.onclick();
    assert.deepEqual(choices, [[8, true]]);
    assert.deepEqual(requests, ["api/hc/organization.create", ...Array(3).fill(["hc/organizations", 1])]);
    sandbox.api = async (kind, params) => {
      assert.deepEqual([kind, params.id, params.contacts_only], ["hc/organization", 8, 1]);
      return {contacts: [{organization_id: 6, contact_id: 21, role: "窓口"}]};
    };
    const check = run("chooseSharedEntry");
    const other = await check(items[1], {role: "窓口"}, [], () => true);
    assert.match(other.notice, /同じ内容の担当者は確認できません/);
    assert.equal(await check(items[1], {role: "窓口"}, [], () => false), null);
  } finally {
    sandbox.reviewAction = priorReview; sandbox.fetch = priorFetch; sandbox.api = priorApi;
  }
}

async function checkCoordination() {
  const run = code => vm.runInContext(code, sandbox);
  const previousFetch = sandbox.fetch, posted = [];
  run('hc.enabled = true; hc.actor = 1; hc.csrf = "synthetic"; hc.meta = {modules: [], qualifications: {}, roles: {}, visit_kinds: {}}; hc.staff = []');
  const patient = {name: "合成 例", patient_id: 7};
  const initial = {patient_id: 7, preferred_weekdays: "0,4", preferred_start: "10:00", preferred_end: "12:00", avoid_note: "", version: 5};
  const form = run("preferenceForm")(initial, () => {});
  const days = form.querySelectorAll('[name="weekday"]');
  assert.equal(days.length, 7);
  assert.deepEqual(days.map(item => item.checked), [true, false, false, false, true, false, false]);
  days[1].checked = true; days[4].checked = false;
  sandbox.fetch = async (url, options) => {
    const body = JSON.parse(options.body);
    posted.push({url, body});
    return reply({done: true, record: {...initial, ...body.values, version: 6}});
  };
  await form.onsubmit({preventDefault() {}});
  assert.deepEqual(posted, [{url: "api/hc/patient-preferences.update", body: {
    patient: 7, expected_version: 5, actor: 1, values: {preferred_weekdays: "0,1", preferred_start: "10:00", preferred_end: "12:00", avoid_note: ""},
  }}]);
  sandbox.fetch = previousFetch;
  const row = {external_id: 8, kind: "house_call", start_date: "2099-02-01", start_time: "10:10",
    facility_name: "合成施設", facility_id: 9, from_facility: true, version: 3};
  const shared = run("externalEnd")(patient, row, "往診", "合成医院", true);
  assert.match(shared.review.title, /施設共通/);
  assert.match(shared.review.fields[1][1], /合成施設.*施設ID 9/);
  assert.match(shared.review.description, /ほかの入居者/);
  assert.deepEqual(JSON.parse(JSON.stringify(shared.body(shared.review.collect()))), {
    id: 8, patient: 7, expected_version: 3, values: {active: 0},
  });
  const personal = {...row, patient_id: 7, facility_id: null, from_facility: false, facility_name: ""};
  const make = run("externalEntry");
  const entry = make(patient, personal, {kinds: {house_call: "往診"}}, [], () => {}, () => {});
  assert.equal(Boolean(button(entry, "同行の訪問を予定する")), false, "no accompanying visits without an enabled module");
  run('hc.meta.modules = [{name:"pharmacy"}]');
  const facility = make(patient, row, {kinds: {house_call: "往診"}}, [], () => {}, () => {});
  assert.equal(Boolean(button(facility, "同行の訪問を予定する")), false);
  assert.ok(button(facility, "施設共通の予定を取り下げる"));
  assert.equal(Boolean(button(make(patient, personal, {kinds: {house_call: "往診"}}, [], () => {}, () => {}), "同行の訪問を予定する")),
    run("Boolean(hc.modules.pharmacy)"));
}

// ---------- Absences: bulk cancel preview and result, undo of a batch, and the same-address candidate card ----------
async function checkAbsenceCancelAndUndo() {
  const run = code => vm.runInContext(code, sandbox);
  run('hc.enabled = true; hc.actor = 1; hc.csrf = "synthetic"; hc.meta = {qualifications: {}, roles: {}, visit_kinds: {}}; hc.staff = []');
  const patient = {name: "合成 例", patient_id: 7};
  const absence = {absence_id: 3, kind: "hospital", started_on: "2026-12-10", ended_on: null, version: 4, note: ""};
  const visits = [{visit_id: 1, visit_date: "2026-12-11", start_time: "10:15"}, {visit_id: 2, visit_date: "2026-12-20"}];
  let preview = {absence, visits, count: 2, first_date: visits[0].visit_date, last_date: visits[1].visit_date,
    open_ended: true, digest: "d".repeat(64)};
  let batches = {items: [{absence_id: 3, batch_id: 9, at: 1793491200, item_count: 2, status: "confirmed"}]};
  const plan = {absence, digest: "a".repeat(64), items: [
    {...visits[0], revertible: true}, {...visits[1], revertible: false, skip_reason: "round_not_planned"}]};
  const asked = [];
  sandbox.api = async (kind, params) => {
    asked.push([kind, params]);
    if (kind === "hc/patient") return {patient, absences: [absence]};
    if (kind === "hc/visit-batches") {if (!batches) throw new Error("x"); return batches;}
    if (kind === "hc/absence-visits") return preview;
    if (kind === "hc/visit-batch") return plan;
    throw new Error(`unexpected ${kind}`);
  };
  const body = run('el("div")');
  const reload = () => run("patientAbsences")(body, 7, reload, () => true);
  await reload();
  assert.equal(JSON.stringify(asked.find(([kind]) => kind === "hc/visit-batches")[1]), JSON.stringify({patient: 7, kind: "core.absence"}));
  const priorReview = sandbox.reviewAction, posted = [];
  let question = null, accept = false;
  sandbox.reviewAction = async options => {
    question = options;
    return accept && (options.collect ? options.collect() : true);
  };
  const send = async (route, options) => {
    posted.push([route, JSON.parse(options.body)]);
    return reply({record: route.endsWith("absence.cancel-visits") ? {count: 2} : {reverted: [{}], skipped: [{}]}});
  };
  sandbox.fetch = send;
  const cancel = () => button(body, "期間内の予定を取り消す").onclick();
  await cancel();
  assert.match(question.title, /訪問予定を2件取り消します/);
  assert.match(question.fields[0][1], /合成 例.*患者ID 7/);
  assert.match(question.fields.at(-1)[1], /12\/11.*〜.*12\/20/);
  assert.match(question.description, /以降の訪問予定がすべて対象/);
  assert.equal(question.controls[0].children.length, 2);
  assert.match(content(question.controls[0]), /10:15/);
  assert.deepEqual(posted, [], "returning from the review writes nothing");
  accept = true;
  await cancel();
  assert.deepEqual(posted[0], ["api/hc/absence.cancel-visits", {id: 3, expected_digest: "d".repeat(64), actor: 1}]);
  assert.match(run("hc.notice.text"), /2件取り消しました。/, "the result survives the section reload");
  for (const code of ["batch_stale", "invalid_fields"]) {
    sandbox.fetch = async () => reply({error: code, fields: code === "invalid_fields" ? ["expected_digest"] : []}, false, 409);
    await cancel();
    assert.match(content(body), /最新の記録を読み直してください/, code);
    assert.ok(button(body, "画面を読み直す"));
    await reload();
  }
  sandbox.fetch = async () => reply({error: "invalid_fields", fields: ["id"]}, false, 400);
  await cancel();
  assert.match(content(body), /入力を確認してください/, "another refused field is not reported as a stale preview");
  sandbox.fetch = send;
  question = null; posted.length = 0;
  preview = {...preview, absence: {...absence, version: 5}};
  await cancel();
  assert.equal(question, null); assert.deepEqual(posted, []);
  assert.match(content(body), /不在の記録が変わりました/);
  await reload();
  preview = {absence, count: 0, first_date: null, last_date: null, open_ended: true};
  await cancel();
  assert.equal(question, null); assert.deepEqual(posted, []);
  assert.match(content(body), /対象となる訪問予定はありません/);
  const undo = () => button(body, "元に戻す").onclick();
  accept = false;
  await undo();
  assert.match(question.title, /訪問予定を1件元に戻します/);
  assert.match(content(question.controls[0]), /10:15/);
  assert.match(content(question.controls[2]), /12\/20.*巡回が実施済みか取り消し済みです/);
  assert.deepEqual(posted, [], "the plan alone writes nothing");
  accept = true;
  await undo();
  assert.deepEqual(posted[0], ["api/hc/visit-batch.revert", {id: 9, expected_digest: "a".repeat(64), actor: 1}]);
  assert.match(run("hc.notice.text"), /1件元に戻しました。1件は戻していません。/);
  plan.items = plan.items.map(row => ({...row, revertible: false, skip_reason: "changed_after_batch"}));
  question = null; posted.length = 0;
  await undo();
  assert.match(content(body), /元に戻せる訪問予定はありません/);
  assert.equal(question, null); assert.deepEqual(posted, []);
  plan.items[0].skip_reason = "restore_staff_unavailable";
  plan.items[1].skip_reason = "restore_kind_unavailable";
  await undo();
  assert.match(content(body), /12\/11.*元の担当者が在籍していません/);
  assert.match(content(body), /12\/20.*元の訪問の種類は現在使えません/);
  assert.equal(question, null); assert.deepEqual(posted, []);
  // Ending and correcting carry the version that the operator saw.
  await button(body, "最終日を記録").onclick();
  assert.equal(posted[0][0], "api/hc/absence.end"); assert.equal(posted[0][1].expected_version, 4);
  assert.ok(posted[0][1].ended_on >= absence.started_on);
  button(body, "訂正").onclick();
  const edit = body.querySelector("form");
  assert.ok(edit.classList.contains("absence-form"));
  edit.querySelector('[name="ended_on"]').value = "2026-12-24";
  await edit.onsubmit({preventDefault() {}});
  assert.equal(posted[1][0], "api/hc/absence.update");
  assert.deepEqual(posted[1][1], {id: 3, expected_version: 4, values: {kind: "hospital", started_on: "2026-12-10", ended_on: "2026-12-24", note: ""}, actor: 1});
  batches = null;
  await reload();
  assert.match(content(body), /取り消し履歴を読み込めませんでした/);
  assert.ok(button(body, "訂正"), "failed history does not hide the period");
  sandbox.reviewAction = priorReview;
}
async function checkParticipationCard() {
  const run = code => vm.runInContext(code, sandbox), panel = document.getElementById("panel-view");
  run('hc.enabled = true; hc.scope = "all"; hc.scopeResolved = null; hc.mode = "patients"; hc.patientView = "unified"; hc.patient = null');
  const prior = sandbox.api;
  sandbox.api = async kind => {
    if (kind === "hc/participation") return {
      window_days: 30,
      unlinked: [{patient_id: 7, name: "合成 未参加", kana: "ゴウセイ ミサンカ", next_visit: {visit_date: "2026-12-11", start_time: "09:00"}}],
      narrow: [{patient_id: 8, name: "合成 偏り", kana: "ゴウセイ カタヨリ", project_id: 11, profession: "医師", posts: 4},
               ...Array.from({length: 11}, (_, i) => ({patient_id: 20 + i, name: `合成 偏り${i + 2}`, kana: "", project_id: 20 + i, profession: "薬剤師", posts: 2}))],
      unmeasured: {out_of_scope: 0, incomplete: 1, no_posts: 0, profession_unknown: 0, shared_room: 0},
      projects: [11]};
    return {items: [], next_cursor: null};
  };
  try {
    await run("showPatientsScreen({})");
    await new Promise(resolve => setTimeout(resolve, 0));
    assert.ok(panel.querySelector(".directory"), "the patient directory still renders with the card");
    const participation = panel.querySelector(".hc-participation");
    const details = participation.querySelector("details");
    assert.match(content(details), /MCS未連携 1人[\s\S]*投稿が1職種 12人/);
    assert.equal(details.querySelectorAll(".item-row").length, 0);
    assert.match(content(panel), /取得未完了1件/);
    details.open = true;
    details.ontoggle();
    assert.match(content(details), /合成 未参加（患者ID 7）/);
    assert.match(content(details), /直近30日　医師のみ 4件/);
    assert.equal(details.querySelectorAll(".item-row").length, 11);
    const next = details.querySelectorAll("button").find(b => b.textContent === "さらに表示（残り2人）");
    next.onclick();
    assert.equal(next.hidden, true);
    assert.match(content(document.activeElement), /合成 偏り11/);
    assert.match(content(panel), /合成 偏り12/);
    details.ontoggle();
    assert.equal(details.querySelectorAll(".item-row").length, 13, "reopening the summary keeps a single list");
    assert.doesNotMatch(content(panel), /未対応|見ていない/);
  } finally {sandbox.api = prior;}
}
function checkSelectEnterKeepsForm() {
  const prior = sandbox.HTMLSelectElement;
  class Select extends Element {}
  sandbox.HTMLSelectElement = Select;
  try {
    const press = target => {
      let blocked = false;
      listeners.keydown.forEach(handler => handler({key: "Enter", target, preventDefault() {blocked = true;}}));
      return blocked;
    };
    const form = new Element("form"), select = new Select("select"), input = new Element("input");
    form.append(select, input); select.form = input.form = form;
    assert.equal(press(select), true, "Enter in a select inside a form does not submit it");
    assert.equal(press(input), false, "Enter in a text field keeps its usual submit");
    assert.equal(press(new Select("select")), false, "a select outside a form is left alone");
  } finally {if (prior === undefined) delete sandbox.HTMLSelectElement; else sandbox.HTMLSelectElement = prior;}
}
async function checkFacilityCandidateCard() {
  const run = code => vm.runInContext(code, sandbox), errors = document.getElementById("error");
  run('hc.enabled = true; hc.actor = 1; hc.csrf = "synthetic"');
  const group = {address: "合成県見本市1-2-3", residence_prefix: "見本ホーム", patients: [
    {patient_id: 7, name: "合成 花子", residence: "見本ホーム 101", room_label: "101"},
    {patient_id: 8, name: "合成 太郎", residence: "見本ホーム 102", room_label: "102"},
    {patient_id: 9, name: "合成 次郎", residence: "合成マンション", room_label: ""}]};
  const form = run("facilityCandidateCard")(group);
  const priorReview = sandbox.reviewAction;
  let reviewed;
  sandbox.reviewAction = async options => {reviewed = options; return true;};
  const checks = form.querySelectorAll("input").filter(node => node.type === "checkbox");
  assert.deepEqual(checks.map(check => check.checked), [false, false, false]);
  let posted = null;
  sandbox.fetch = async (_route, options) => {posted = JSON.parse(options.body); return reply({error: "already_resident", fields: ["residents.8"]}, false, 409);};
  await form.onsubmit({preventDefault() {}});
  assert.equal(posted, null);
  checks[0].checked = checks[1].checked = true;
  await form.onsubmit({preventDefault() {}});
  assert.match(reviewed.controls.map(content).join(" "), /合成 花子[\s\S]*患者ID 7[\s\S]*合成 太郎/);
  assert.doesNotMatch(reviewed.controls.map(content).join(" "), /合成 次郎/);
  sandbox.reviewAction = priorReview;
  assert.deepEqual(posted.values.residents, [{patient_id: 7, room_label: "101"}, {patient_id: 8, room_label: "102"}]);
  assert.equal(posted.values.facility.name, "見本ホーム");
  assert.match(content(form), /合成 太郎（患者ID 8）　この患者はその日にほかの入居が続いています/);
  // A failed candidate read is said so on the facility screen, never shown as no candidates.
  sandbox.api = async kind => {if (kind === "hc/facility-candidates") throw new Error("x"); return {items: []};};
  await run("showFacilities()");
  const page = document.getElementById("panel-view");
  page.querySelectorAll("button").find(node => node.textContent === "同じ住所の患者から登録").onclick();
  await tick();
  assert.match(content(page), /同じ住所の候補を読み込めませんでした/);
  errors.textContent = "";
}

async function checkRouteStaffRace() {
  const run = code => vm.runInContext(code, sandbox);
  run('hc.enabled = true; hc.routes = true; hc.actor = 1; hc.csrf = "synthetic"; hc.staff = [{staff_id:1,name:"合成 一",active:true},{staff_id:2,name:"合成 二",active:true}]; hc.meta = {qualifications:{},roles:{},visit_kinds:{}}', sandbox);
  const route = run('routeCard("2026-11-27")', sandbox), form = route.card.querySelector("form"), select = form.querySelector("select"), result = route.card.querySelector(".route-result");
  assert.ok(form && select && result);
  assert.match(content(form), /施設の住所が未登録の場合は、複数の入居者の住所を送ることがあります/);
  let answer1, answer2;
  sandbox.fetch = (_url, options) => {
    const body = JSON.parse(options.body);
    return new Promise(resolve => {if (body.staff === 1) answer1 = resolve; else answer2 = resolve;})
      .then(plan => ({ok: true, json: async () => plan}));
  };
  select.value = "1";
  const first = form.onsubmit({preventDefault() {}});
  for (let i = 0; i < 20 && !answer1; i++) await Promise.resolve();
  select.value = "2";
  select.listeners.change();
  answer1({stops: [{patient_name: "合成一の患者", start_time: "10:00", arrival: "09:50"}], unscheduled: [], unlocated: []});
  await first;
  assert.doesNotMatch(content(result), /合成一の患者/);
  const second = form.onsubmit({preventDefault() {}});
  for (let i = 0; i < 20 && !answer2; i++) await Promise.resolve();
  answer2({stops: [
    {patient_name: "合成二の患者", patient_id: 12, visits: 1, start_time: "11:00", arrival: "10:50"},
    {patient_name: "合成二の患者", patient_id: 13, facility_id: 5, round_id: null, visits: 2, arrival: "11:30"},
    {patient_name: "合成施設", patient_id: null, facility_id: 5, round_id: null, visits: 3, arrival: "12:30"},
    {patient_name: "合成巡回先", patient_id: null, facility_id: 6, round_id: 4, visits: 2, arrival: "14:00"}
  ], unscheduled: [], unlocated: []});
  await second;
  assert.deepEqual(result.querySelectorAll(".route-stop").map(stop => stop.querySelector("b").textContent),
    ["合成二の患者（患者ID 12）", "合成二の患者（患者ID 13）（2件）", "合成施設（3件）", "合成巡回先（2件）"]);
  assert.match(content(result), /予定 11:00/);
  assert.doesNotMatch(content(result), /合成一の患者/);
  route.pick("none");
  assert.equal(form.querySelector("button").disabled, true);
  assert.doesNotMatch(content(result), /合成二の患者/);
  route.pick(1, "合成 一");
  run('hc.scope = "facility:5"');
  let sent;
  sandbox.fetch = async (url, options) => {
    sent = JSON.parse(options.body);
    return {ok: true, json: async () => ({stops: [], unscheduled: [], unlocated: [31, 32]})};
  };
  await form.onsubmit({preventDefault() {}});
  assert.match(content(result), /訪問が2件あり、ルートに入れていません。施設や患者の住所/);
  assert.doesNotMatch(content(result), /前後15分/);
  assert.deepEqual(sent, {date: "2026-11-27", staff: 1, patient_scope: "facility:5", actor: 1});
  run('hc.scope = "all"');
}

// ---------- Day screen: staff events, failed rounds, saved warnings and the print list (schedule.js and homecare.js) ----------
async function checkHistoryPages() {
  const run = code => vm.runInContext(code, sandbox);
  const body = new Element("tbody"), previous = document.activeElement, offsets = [];
  const render = id => run("expandRow")([String(id)], () => new Element("form"), 1);
  const fetch = async offset => {
    offsets.push(offset);
    if (offsets.length === 1) throw new Error("合成の失敗");
    return {items: [offset + 1], more: offset < 3};
  };
  const footer = run("historyPages")(body, {items: [1, 2], more: true}, render, fetch, "以前の訪問を表示", () => true);
  const more = button(footer, "以前の訪問を表示");
  await more.onclick();
  assert.match(content(footer), /以前の記録を読み込めませんでした/);
  assert.equal(document.activeElement, more);
  await more.onclick();
  assert.equal(body.children.length, 6, "each visit has a row and an editor");
  assert.ok(body.children[4].contains(document.activeElement), "the first new row receives focus after its fragment is consumed");
  assert.doesNotMatch(content(footer), /以前の記録を読み込めませんでした/);
  const older = more.onclick();
  body.children[0].querySelector("button").focus();
  await older;
  assert.ok(body.children[0].contains(document.activeElement));
  assert.equal(body.children.length, 8);
  assert.deepEqual(offsets, [2, 2, 3], "the offset counts records, not table rows");
  assert.equal(button(footer, "以前の訪問を表示"), null);
  document.activeElement = previous;
}
async function checkPatientVisitReview() {
  const run = code => vm.runInContext(code, sandbox);
  const previous = {reviewAction: sandbox.reviewAction, api: sandbox.api};
  const hc = run("hc"), before = hc.actor;
  hc.actor = 2;
  const person = {patient_id: 4, name: "合成 太郎"};
  const current = {patient_id: 4, visit_id: 17, visit_date: "2026-12-17", start_time: null, staff_id: 2,
    status: "planned", kind: "home", version: 1, round_id: 2};
  const form = run('el("form")');
  let shown = 0, checks = 0;
  sandbox.api = async (path, params) => {
    assert.equal(path, "hc/visit-move-preview");
    assert.equal(params.id, current.visit_id);
    assert.equal(params.note, undefined);
    assert.equal(params.start_time, "none");
    checks++;
    return {preview: {...current, visit_date: params.visit_date}, absence_kind: "hospital", warnings: [],
      same_day: [{visit_id: 20, staff_id: 2, kind: "home", status: "planned"}]};
  };
  sandbox.reviewAction = async ({fields, controls}) => {
    shown++;
    assert.match(fields[0][1], /患者ID 4/);
    const text = controls.map(content).join("");
    assert.match(text, /入院中/); assert.match(text, /巡回から外れ/); assert.match(text, /同じ日のほかの訪問 1件/);
    return null;
  };
  try {
    const review = run("reviewPatientVisit");
    assert.equal(await review(person, {...current, start_time: "", note: "申し送り"}, current, form), true);
    assert.equal(checks, 0); assert.equal(shown, 0);
    await assert.rejects(review(person, {...current, staff_id: null, status: "done"}, current, form), {code: "invalid_fields"});
    assert.equal(await review(person, {...current, visit_date: "2026-12-18", note: "合成"}, current, form), null);
    assert.equal(checks, 1); assert.equal(shown, 1);
  } finally {
    hc.actor = before; Object.assign(sandbox, previous);
  }
}
function checkPatientLabels() {
  const people = [3, 7].map(id => ({patient_name: "合成 ひかり", patient_id: id, visit_id: id + 10,
    start_time: "13:00", staff_id: 2, kind: "visit", status: "planned"}));
  const output = sandbox.dayOutputForm("2026-12-04"), warning = output.box.querySelector(".output-warning");
  output.pick("all", "全員", [people[0], {...people[1], patient_name: "合成　ひかり"}]);
  assert.equal(warning.hidden, false);
  assert.match(content(warning), /同じ氏名.*患者IDは入りません/);
  output.pick(2, "合成 二", [people[0], {...people[0], visit_id: 21}]);
  assert.equal(warning.hidden, true);
  output.pick("none", "未定", people);
  assert.equal(warning.hidden, true);
  const notes = sandbox.roundNotes({warnings: [...people, people[0]].map(row => ({...row, code: "patient_has_visit"}))});
  assert.match(notes, /患者ID 3.*患者ID 7/);
  assert.equal(notes.split("患者ID 3").length, 2);
  const grid = sandbox.timeGrid("2026-12-04", people, [], []);
  const links = grid.querySelectorAll(".time-grid-visit");
  assert.equal(links.length, 2);
  for (const [i, person] of people.entries()) {
    const id = "患者ID " + person.patient_id;
    assert.ok(content(links[i]).includes(id));
    assert.ok(content(sandbox.visitCard(person)).includes(id));
    const notice = sandbox.noticeRow(new Element("section"), {...person, patient: person.patient_name, detail: "予定"}, false);
    assert.ok(content(notice.querySelector(".notice-patient")).includes(id));
    assert.ok(notice.querySelector(".notice-action").getAttribute("aria-label").includes(id));
    const project = person.patient_id + 100;
    const who = sandbox.patientIdentity(project, {project_id: project, patient_name: person.patient_name});
    assert.equal(who, person.patient_name + "　MCS ID " + project);
  }
  assert.equal(sandbox.patientIdentity(101, {project_id: 102, patient_name: "別の人"}), "MCS ID 101");
  assert.equal(sandbox.patientIdentity(101, {project_id: 101}), "MCS ID 101");
}

async function checkVisitMove() {
  const run = code => vm.runInContext(code, sandbox);
  const previous = {api: sandbox.api, hcPost: sandbox.hcPost, reviewAction: sandbox.reviewAction};
  run('hc.actor = 1; hc.staff = [{staff_id: 1, name: "合成 一", active: true}]');
  const visit = {visit_id: 11, patient_id: 3, patient_name: "合成 三", visit_date: "2026-12-04",
    staff_id: 9, staff_name: "合成 旧担当", start_time: "13:00", version: 2, status: "planned", kind: "visit"};
  const wrap = () => run("visitMoveWrap")(visit, () => {});
  assert.match(wrap().querySelector(".visit-move-toggle").getAttribute("aria-label"), /合成 三.*患者ID 3.*13:00/);
  const checks = [], writes = [];
  let stale = false, back = true, unknown = false;
  sandbox.api = async (path, query) => {
    assert.equal(path, "hc/visit-move-preview");
    checks.push(query);
    return {preview: {...visit, version: stale ? 3 : 2, start_time: query.start_time === "none" ? null : query.start_time,
      staff_id: query.staff_id === "none" ? null : query.staff_id}, warnings: [{code: "outside_working_hours", label: "稼働の時間帯の外です"}]};
  };
  sandbox.reviewAction = async ({collect, controls}) => {
    if (!collect) {
      assert.match(content(controls[0]), /稼働の時間帯の外です/);
      if (back) {back = false; return null;}
      return true;
    }
    const box = controls[0], staff = box.querySelector("select"), time = box.querySelector('[name="start_time"]');
    if (back) {
      assert.equal(staff.value, "9", "the current assignee remains selected even if absent from the active list");
      assert.equal(collect(), null, "an unchanged visit cannot be saved");
      time.value = ""; staff.value = "";
    } else {
      if (checks.length === 1) assert.equal(time.value, "", "returning from the review retains the edit");
      time.value = "08:00"; staff.value = "1";
    }
    return collect();
  };
  sandbox.hcPost = async (op, body) => {
    writes.push({op, body});
    if (unknown) throw Object.assign(new Error("結果不明"), {code: "outcome_unknown"});
    return {record: body.values, warnings: []};
  };
  try {
    await button(wrap(), "変更").onclick();
    assert.equal(checks[0].staff_id, "none"); assert.equal(checks[0].start_time, "none");
    assert.equal(checks.length, 2, "the corrected appointment needs a fresh preview");
    assert.equal(writes.length, 1);
    assert.deepEqual(JSON.parse(JSON.stringify(writes[0])), {op: "visit.update", body: {id: 11, expected_version: 2,
      values: {visit_date: "2026-12-04", staff_id: 1, start_time: "08:00"}}});
    stale = true;
    const conflict = wrap();
    await button(conflict, "変更").onclick();
    assert.equal(writes.length, 1);
    assert.ok(button(conflict, "変更").disabled && button(conflict, "予定を読み直す"));
    stale = false; unknown = true;
    const lost = wrap();
    await button(lost, "変更").onclick(); await button(lost, "変更").onclick();
    assert.equal(writes.length, 2, "no automatic retry after an unknown write");
    assert.ok(button(lost, "予定を読み直す"));
  } finally {
    Object.assign(sandbox, previous);
    run("hc.notice = null");
  }
}
async function checkDayScheduleAndOutput() {
  const run = code => vm.runInContext(code, sandbox), page = () => document.getElementById("panel-view");
  run('hc.enabled = true; hc.routes = false; hc.actor = 1; hc.csrf = "synthetic"; hc.notice = null; hc.mode = "visits"; hc.staff = [{staff_id:1,name:"合成 一",active:true},{staff_id:2,name:"合成 二",active:true}]; hc.meta = {qualifications:{},roles:{},visit_kinds:{},event_kinds:{"core.meeting":"会議","core.leave":"休み"}}');
  const visit = (id, time, round) => ({visit_id: id, patient_id: id, patient_name: `合成 患者${id}`, kind: "pharmacy.home_visit", status: "planned", staff_id: 1, staff_name: "合成 一", start_time: time, round_id: round});
  const events = [{event_id: 9, staff_id: 2, staff_name: "合成 二", kind: "core.leave", all_day: 1, start_time: null, end_time: null, title: "合成の休み", note: "", version: 1}];
  sandbox.api = async kind => {
    if (kind === "hc/schedule") return {visits: [visit(1, "10:00", 5), visit(2, null, null)], events};
    if (kind === "hc/rounds") throw new Error("rounds unavailable");
    return {days: Array.from({length: 7}, (_, i) => ({date: `2026-06-${16 + i}`, planned: 2, done: 0, cancelled: i === 3 ? 1 : 0}))};
  };
  // A disabled retry loses focus in browsers. Keep the day open, ignore a
  // second activation and restore the selected day only if the user waited.
  const scheduleApi = sandbox.api;
  // The day is usable even while its week is pending. Keep keyboard focus on the week
  // across this earlier paint unless the reader has already moved into the day.
  for (const move of [false, true]) {
    let release;
    sandbox.api = async kind => {
      if (kind === "hc/days") await new Promise(done => {release = done;});
      return scheduleApi(kind);
    };
    const loading = run('showDay("2026-06-16", {focus: "week-day", weekOpen: true})');
    for (let i = 0; i < 12; i++) await Promise.resolve();
    const day = page().querySelector(".visit-card"), bar = page().querySelector(".day-week-content");
    assert.ok(day, "the selected day is not blocked by the seven-day count");
    assert.equal(document.activeElement, bar);
    const prev = page().querySelector(".day-prev");
    if (move) prev.focus();
    release(); await loading;
    assert.equal(page().querySelector(".visit-card"), day);
    assert.equal(document.activeElement, move ? prev : bar.querySelector(".week-selected"));
  }
  for (const move of ["stay", "focus", "scroll"]) {
    let attempts = 0, finish;
    sandbox.api = async kind => {
      if (kind !== "hc/days") return scheduleApi(kind);
      if (!attempts++) throw new Error("合成の取得失敗");
      await new Promise(done => {finish = done;});
      return scheduleApi(kind);
    };
    await run('showDay("2026-06-16")');
    const button = page().querySelector(".day-week-content").querySelector("button");
    const previous = page().querySelector(".day-prev"), card = page().querySelector(".visit-card");
    const pending = button.onclick();
    assert.equal(document.activeElement, button);
    assert.ok(!button.disabled);
    assert.equal(button.getAttribute("aria-busy"), "true");
    assert.equal(button.getAttribute("aria-disabled"), "true");
    await button.onclick();
    assert.equal(attempts, 2);
    if (move === "focus") previous.focus();
    if (move === "scroll") run("scroller()").scrollTop += 300;
    finish(); await pending;
    if (move === "scroll") assert.notEqual(document.activeElement, page().querySelector(".week-selected"));
    else assert.equal(document.activeElement, move === "focus" ? previous : page().querySelector(".week-selected"));
    assert.equal(page().querySelector(".visit-card"), card);
    assert.equal(button.getAttribute("aria-busy"), null);
    assert.equal(button.getAttribute("aria-disabled"), null);
  }
  sandbox.api = scheduleApi;
  // The order is checked across everyone: the operator chose 全員 (by default the filter starts on the operator).
  run('hc.dayStaff = {actor: hc.actor, key: "all"}');
  await run('showDay("2026-06-16")');
  const text = content(page());
  // Rounds that could not be read are said so, and their visits stay listed one by one.
  assert.match(text, /巡回を読み込めませんでした/);
  assert.match(text, /合成 患者1/);
  assert.doesNotMatch(text, /この日の訪問は登録されていません/);
  // The all-day event sorts first, an untimed visit last; staff with only events can be picked.
  assert.match(text, /合成の休み[\s\S]*合成 患者1[\s\S]*合成 患者2/);
  const pick = page().querySelectorAll("button").find(node => node.className === "chip chip-filter" && node.textContent === "合成 二");
  assert.ok(pick, "a staff member with only events is in the filter");
  const week = page().querySelectorAll(".week-day");
  assert.equal(week.length, 7);
  assert.equal(week[0].getAttribute("aria-current"), "date");
  assert.match(week[3].getAttribute("aria-label"), /中止1件/);
  assert.match(content(week[3].querySelector(".week-cancelled")), /1/);
  week[0].onkeydown({key: "End", preventDefault() {}});
  assert.equal(document.activeElement, week[6]);
  week[6].onkeydown({key: "ArrowLeft", preventDefault() {}});
  assert.equal(document.activeElement, week[5]);
  week[5].onkeydown({key: "ArrowUp", preventDefault() {}});
  assert.equal(document.activeElement, week[4]);
  week[4].onkeydown({key: "ArrowDown", preventDefault() {}});
  assert.equal(document.activeElement, week[5]);
  const missing = run("weekStrip")("2026-11-23", [{date: "2026-11-23", planned: null, done: 0}], () => {});
  assert.match(missing.querySelector(".week-day").getAttribute("aria-label"), /予定未取得 実施0件/);
  const axis = page().querySelector(".day-tools").querySelectorAll("button")[0];
  axis.onclick();
  assert.equal(axis.getAttribute("aria-expanded"), "true");
  assert.equal(page().querySelector(".day-grid").hidden, false);
  const formBefore = page().querySelector(".event-add").querySelector("form");
  pick.focus(); pick.onclick();
  assert.equal(document.activeElement, pick);
  assert.equal(pick.getAttribute("aria-pressed"), "true");
  assert.equal(page().querySelector(".event-add").querySelector("form"), formBefore);
  assert.equal(page().querySelector(".day-grid").hidden, false);
  assert.equal(page().querySelectorAll(".time-grid-visit").length, 0);
  assert.match(content(page()), /対象: 合成 二/);
  assert.doesNotMatch(content(page().querySelector(".day-visits")), /合成 患者1/);
  const grid = run("timeGrid")("2026-06-16", [visit(3, "05:58"), visit(4, "20:26"), visit(5, null)], [],
    [...events, {...events[0], title: "会議", all_day: 0, start_time: "12:09", end_time: "13:05"}]);
  const rows = grid.querySelector("tbody").querySelectorAll("tr");
  assert.match(content(rows[0]), /終日.*合成の休み/s);
  assert.match(content(rows[1]), /05:30.*05:58.*合成 患者3/s);
  assert.ok(rows.some(row => /12:00.*12:09〜13:05.*会議/s.test(content(row))));
  assert.match(content(rows.at(-2)), /20:00.*20:26.*合成 患者4/s);
  assert.match(content(rows.at(-1)), /未定.*合成 患者5/s);
  const failed = run("dayBoard")("2026-06-16", null, null);
  assert.match(content(failed), /この日の訪問と職員の予定を読み込めませんでした/);
  assert.equal(failed.querySelector(".output-form"), null, "a failed daily read must not offer output for all staff");
  const many = run("dayBoard")("2026-06-16", {items: [1, 2, 3, 4].map(id => ({...visit(id, "12:00"), staff_id: id, staff_name: `合成職員${id}`}))}, {items: []});
  const chosen = many.querySelector(".day-staff").querySelector("select");
  chosen.selectedIndex = 3; chosen.onchange();
  assert.match(content(many.querySelector(".output-target")), /対象: 合成職員3/);
  assert.equal(many.querySelectorAll(".time-grid-visit").length, 1);
  assert.equal(many.querySelectorAll(".visit-card").length, 1);
  // The event form: date editable, 終日 clears and locks the times, a switched-off kind stays selectable as held.
  const form = run('staffEventForm("2026-06-16", {event_id: 3, version: 1, staff_id: 1, kind: "pharmacy.counter_shift", event_date: "2026-06-16", all_day: 0, start_time: "09:00", end_time: "10:00", title: "合成", note: ""}, () => {})');
  const kind = form.querySelector('[name="kind"]'), held = kind.options.find(option => option.value === "pharmacy.counter_shift");
  assert.ok(held && held.disabled && /今は使えない種類/.test(held.textContent));
  assert.equal(kind.value, "pharmacy.counter_shift");
  assert.equal(form.querySelector('[name="event_date"]').value, "2026-06-16");
  const allDay = form.querySelector('[name="all_day"]'), start = form.querySelector('[name="start_time"]');
  assert.equal(start.value, "09:00"); assert.equal(start.disabled, false);
  allDay.checked = true; allDay.onchange();
  assert.equal(start.value, ""); assert.equal(start.disabled, true);
  assert.equal(run('staffEventForm("2026-06-17", null, () => {})').querySelector('[name="event_date"]').value, "2026-06-17");
  // A saved write's warnings stay at the top of the screen through the rebuild, until closed.
  let posted = [];
  sandbox.fetch = async (route, options) => {
    posted.push([route, JSON.parse(options.body)]);
    return reply({record: {event_id: 10, version: 1, event_date: "2026-06-16"}, warnings: [{code: "visit_overlap", visit_id: 1, start_time: "10:00", label: "訪問", title: "合成 患者1"}]});
  };
  const create = run('staffEventForm("2026-06-16", null, () => showDay("2026-06-16"))');
  await create.onsubmit({preventDefault() {}}); await settle();
  assert.equal(posted[0][0], "api/hc/staff-event.create");
  assert.equal(posted[0][1].values.event_date, "2026-06-16");
  const notice = page().querySelector(".hc-page").children[0];
  assert.match(notice.className, /hc-notice/);
  assert.match(content(notice), /保存しました。10:00の訪問（合成 患者1・訪問）と重なります。時間を確かめてください。/);
  notice.querySelectorAll("button").find(node => node.textContent === "閉じる").onclick();
  await run('showDay("2026-06-16")');
  assert.equal(page().querySelector(".hc-notice"), null);
  // An overnight event is refused with a message that says how to enter it: two rows split at midnight.
  sandbox.fetch = async () => reply({error: "event_crosses_midnight", fields: ["end_time", "start_time"]}, false);
  const overnight = run('staffEventForm("2026-06-16", null, () => {})');
  await overnight.onsubmit({preventDefault() {}}); await settle();
  assert.match(content(overnight), /日付をまたぐ予定は1件では登録できません。その日の23:59までの予定と、翌日の00:00からの予定の2件に分けて登録してください。/);
  // eventCard deletes at the version it shows, after confirmation.
  sandbox.window = {print: () => printed++};
  let printed = 0;
  posted = [];
  sandbox.fetch = async (route, options) => {posted.push([route, JSON.parse(options.body)]); return reply({deleted: events[0]});};
  const card = run("eventCard")(events[0], "2026-06-16");
  const remove = card.querySelectorAll("button").find(node => node.textContent === "予定を削除");
  const priorReview = sandbox.reviewAction;
  let removal;
  sandbox.reviewAction = async options => {removal = options; return false;};
  await remove.onclick();
  assert.equal(posted.length, 0);
  assert.match(JSON.stringify(removal.fields), /合成の休み.*2026年6月16日.*終日.*合成 二/);
  sandbox.reviewAction = async () => true;
  await remove.onclick();
  sandbox.reviewAction = priorReview;
  run("hc.notice = null");
  assert.deepEqual(posted[0], ["api/hc/staff-event.delete", {id: 9, expected_version: 1, actor: 1}]);
  // The print list is built on the page from rows, follows the staff filter, and opens the browser's print.
  const output = run('dayOutputForm("2026-06-16")');
  output.pick(2, "合成 二");
  assert.match(content(output.box), /個人情報/);
  posted = [];
  sandbox.fetch = async (route, options) => {posted.push([route, JSON.parse(options.body)]); return reply({title: "その日の訪問の一覧", date: "2026-06-16", columns: ["時刻", "患者"], rows: [["10:00", "<b>合成 患者1</b>"]], count: 1});};
  await output.box.querySelectorAll("button").find(node => node.textContent === "印刷する").onclick(); await settle();
  assert.equal(posted[0][0], "api/hc/output");
  assert.deepEqual(posted[0][1].scope, {date: "2026-06-16", staff_id: 2});
  assert.equal(printed, 1);
  const sheet = document.body.children.find(node => node.className === "print-sheet");
  assert.ok(sheet, "the print list is a section of the page");
  assert.equal(sheet["aria-modal"], "true");
  assert.equal(document.getElementById("workspace").inert, true);
  assert.equal(document.activeElement.textContent, "閉じる");
  assert.match(content(sheet), /その日の訪問の一覧[\s\S]*合成 二[\s\S]*1件/);
  assert.equal(sheet.querySelector("td").textContent, "10:00");
  assert.ok(sheet.querySelectorAll("td").some(cell => cell.textContent === "<b>合成 患者1</b>"), "row text stays text");
  sheet.querySelectorAll("button").find(node => node.textContent === "閉じる").onclick();
  assert.ok(!document.body.children.includes(sheet));
  assert.equal(document.getElementById("workspace").inert, false);
  assert.equal(document.activeElement.textContent, "印刷する");
  // A footer may include the page URL. Mask the capability and current patient until the user returns.
  const savedHistory = sandbox.history, savedLocation = sandbox.location, savedURL = sandbox.URL;
  const sourceAddress = "http://127.0.0.1:5000/synthetic/#project=205";
  const addresses = [];
  sandbox.location = new URL(sourceAddress);
  sandbox.URL = URL;
  sandbox.history = {replaceState: (base, title, url) => addresses.push(url)};
  try {
    assert.equal(run("concealPrintAddress()"), true);
    assert.deepEqual(addresses, ["/"]);
    assert.equal(run("rememberedId()"), 205);
    assert.equal(run("workspaceRequest('api/generation')"), "http://127.0.0.1:5000/synthetic/api/generation");
    run("restorePrintAddress()");
    assert.deepEqual(addresses, ["/", sourceAddress]);
    sandbox.history.replaceState = () => {throw Error("not allowed");};
    assert.equal(run("concealPrintAddress()"), false);
    assert.equal(run("workspaceRequest('api/generation')"), "api/generation");
  } finally {
    sandbox.location = savedLocation; sandbox.history = savedHistory; sandbox.URL = savedURL;
  }
  // The scope travels with both the staff filter and the request. Clicking twice cannot make two records.
  run('hc.scope = "unit:4"');
  let complete;
  posted = [];
  sandbox.fetch = async (route, options) => {
    posted.push(JSON.parse(options.body));
    return new Promise(resolve => {complete = resolve;});
  };
  const button = output.box.querySelectorAll("button").find(node => node.textContent === "印刷する");
  const request = button.onclick();
  await button.onclick();
  await settle();
  assert.equal(posted.length, 1);
  assert.equal(button.disabled, true);
  assert.deepEqual(posted[0].scope, {date: "2026-06-16", staff_id: 2, patient_scope: "unit:4"});
  output.pick(1, "合成 一");
  complete(reply({title: "その日の訪問の一覧", date: "2026-06-16", columns: ["患者"], rows: [["先ほどの患者"]], count: 1}));
  await request;
  assert.equal(button.disabled, false);
  assert.equal(printed, 1, "a stale selection cannot open a print window");
  assert.match(content(output.box), /対象が変わったため/);
  run('hc.scope = "all"');
  output.pick("none", "未定");
  posted = [];
  await output.box.querySelectorAll("button").find(node => node.textContent === "CSVを出力").onclick();
  assert.equal(posted.length, 0);
  assert.match(content(output.box), /担当未定の訪問だけを出力することはできません/);
  delete sandbox.window;
  sandbox.api = realApi;
}

// ---------- Facility rounds and the facility card (schedule.js roundCard, round_planner.js roundForm and facilities.js facilityCard) ----------
async function checkFacilityRounds() {
  const run = code => vm.runInContext(code, sandbox), tick = async () => {for (let i = 0; i < 30; i++) await Promise.resolve();};
  run('hc.enabled = true; hc.actor = 1; hc.csrf = "synthetic"; hc.staff = [{staff_id:1,name:"合成 薬剤師",active:true}]; hc.meta = {qualifications:{},roles:{},visit_kinds:{"pharmacy.home_visit":"訪問"}}');
  const sent = [];
  sandbox.api = realApi;
  run("hc.navLoaded = false");  // the badge read after a write is checked in checkNavBadges
  const answer = data => async (url, options) => {sent.push({url, body: options?.body ? JSON.parse(options.body) : null}); return typeof data === "function" ? data(url) : data;};
  // The round card shows a child's absence and sends the version it shows; a refusal names the resident.
  sandbox.round = {round_id: 7, version: 3, visits_digest: "a".repeat(64), status: "planned", facility_id: 2, unit_id: 5, round_date: "2026-11-24", staff_id: null, start_time: "10:00",
    facility_name: "見本ホーム", unit_name: "北棟", note: "", visits: [
      {visit_id: 1, patient_id: 11, patient_name: "合成 花子", kind: "pharmacy.home_visit", status: "planned", room_label: "201", absence_kind: "hospital"},
      {visit_id: 2, patient_id: 12, patient_name: "合成 太郎", kind: "pharmacy.home_visit", status: "planned", room_label: "202", absence_kind: null}]};
  const roundBox = run("roundCard(round)");
  assert.match(content(roundBox), /合成 花子[\s\S]*入院中/);
  const buttons = roundBox.querySelectorAll("button").map(node => node.textContent);
  assert.ok(buttons.includes("巡回を実施済みにする") && buttons.includes("巡回を取り消す") && buttons.includes("巡回を保存"));
  const priorReview = sandbox.reviewAction;
  let decision;
  const finish = roundBox.querySelectorAll("button").find(node => node.textContent === "巡回を実施済みにする");
  sandbox.reviewAction = async options => {decision = options; return false;};
  await finish.onclick();
  assert.equal(sent.length, 0);
  assert.match(JSON.stringify(decision.fields), /見本ホーム.*北棟.*2026年11月24日.*2件/);
  assert.match(decision.controls.map(content).join(" "), /不在[\s\S]*合成 花子[\s\S]*患者ID 11[\s\S]*入院中[\s\S]*合成 太郎/);
  sandbox.reviewAction = async () => {run("hc.actor = 2"); return true;};
  await finish.onclick();
  assert.equal(sent.length, 0, "do not submit for a different actor");
  run("hc.actor = 1");
  sandbox.reviewAction = async () => true;
  sandbox.fetch = answer({ok: false, status: 400, json: async () => ({error: "visit_not_qualified", fields: ["patient:12"]})});
  roundBox.querySelectorAll("button").find(node => node.textContent === "巡回を実施済みにする").onclick();
  await tick();
  assert.deepEqual([sent.at(-1).url, sent.at(-1).body.id, sent.at(-1).body.expected_version], ["api/hc/round.complete", 7, 3]);
  assert.equal(sent.at(-1).body.expected_digest, sandbox.round.visits_digest);
  assert.match(content(roundBox), /必要な資格[\s\S]*（合成 太郎）/);
  sandbox.fetch = answer({ok: false, status: 400, json: async () => ({error: "invalid_fields", fields: ["staff_id"]})});
  roundBox.querySelectorAll("button").find(node => node.textContent === "巡回を実施済みにする").onclick();
  await tick();
  assert.match(content(roundBox), /担当を決めてから実施済みに/);
  sandbox.fetch = answer({ok: true, status: 200, json: async () => ({record: {}, warnings: [{code: "staff_unavailable", title: "合成会議", label: "会議"}]})});
  await roundBox.querySelector("form").onsubmit({preventDefault() {}});
  await tick();
  assert.deepEqual([sent.at(-1).url, sent.at(-1).body.expected_version, sent.at(-1).body.values.start_time], ["api/hc/round.update", 3, "10:00"]);
  assert.match(content(roundBox), /保存しました。担当には「合成会議」（会議）があるため/);
  // A round write shows its warnings on the card only, not a second time as the screen's note.
  assert.equal(run("hc.notice"), null);
  // Every warning the server can return has its own wording; an unknown code adds nothing.
  assert.equal(run('warningText({round_date: "2026-12-07"}, [{code: "patient_has_visit", patient_name: "合成 花子"}, {code: "unknown"}])'),
    `${run('dayLabel("2026-12-07")')}の予定を保存しました。合成 花子には、この日にほかの訪問も登録されています。時間を確かめてください。`);
  assert.equal(run('warningText({}, [{code: "unknown"}])'), null);
  const savedWrites = sent.length;
  await finish.onclick();
  assert.equal(sent.length, savedWrites, "an old version cannot be reused after saving");
  sandbox.fetch = async () => {sent.push({url: "unknown"}); throw new Error("offline");};
  const uncertain = run("roundCard(round)");
  const stop = uncertain.querySelectorAll("button").find(node => node.textContent === "巡回を取り消す");
  await stop.onclick(); await stop.onclick();
  assert.equal(sent.length, savedWrites + 1);
  assert.match(content(uncertain), /結果を確認できませんでした[\s\S]*画面を読み直す/);
  sandbox.reviewAction = priorReview;
  // The round form lists the chosen unit's residents on the chosen day and re-reads them when the unit changes.
  sandbox.facility = {facility_id: 2, name: "見本ホーム", active: 1, version: 1, residents: 3, absent: 1, units: [
    {unit_id: 5, name: "北棟", active: 1}, {unit_id: 6, name: "南棟", active: 1}, {unit_id: 9, name: "旧棟", active: 0}],
    contacts: [], residencies: [
      {residency_id: 1, version: 2, patient_id: 11, name: "合成 花子", birth_date: "1940-01-02", unit_id: 5, started_on: "2026-01-01", ended_on: null, room_label: "201", absence_kind: "hospital"},
      {residency_id: 2, version: 1, patient_id: 13, name: "合成 花子", birth_date: "1942-03-04", unit_id: 6, started_on: "2026-01-01", ended_on: null, room_label: "301", absence_kind: null},
      {residency_id: 3, version: 1, patient_id: 12, name: "合成 太郎", birth_date: null, unit_id: 5, started_on: "2026-01-01", ended_on: null, room_label: "202", absence_kind: null}]};
  const residents = {5: [{patient_id: 11, name: "合成 花子", birth_date: "1940-01-02", room_label: "201", absence_kind: "hospital"}, {patient_id: 12, name: "合成 太郎", room_label: "202", absence_kind: null},
                         {patient_id: 14, name: "合成 次郎", room_label: "203", absence_kind: null, patient_status: "ended"}],
                     6: [{patient_id: 13, name: "合成 花子", birth_date: "1942-03-04", room_label: "301", absence_kind: null}]};
  sandbox.fetch = answer(url => {
    const params = new URLSearchParams(url.split("?")[1]), unit = params.get("unit");
    return {ok: true, status: 200, json: async () => ({items: residents[unit], facility_id: 2, facility_name: "見本ホーム",
      unit_id: Number(unit), unit_name: unit === "5" ? "北棟" : "南棟", round_date: params.get("date"), digest: "snapshot-" + unit})};
  });
  const form = run("roundForm(facility)");
  await tick();
  const unitPick = form.querySelector("select");
  assert.deepEqual(unitPick.options.map(node => node.textContent), ["北棟", "南棟"], "an ended unit is not offered");
  const checks = () => form.querySelectorAll("input").filter(node => node.type === "checkbox").map(node => [node.value, node.checked]);
  // A resident whose service has ended starts unticked and says so, as the default round leaves them out.
  assert.deepEqual(checks(), [["11", false], ["12", true], ["14", false]]);
  assert.match(content(form), /合成 花子・201[\s\S]*入院中/);
  assert.match(content(form), /合成 次郎・203\s*利用終了/);
  assert.equal(run('roundNotes({record: {skipped: [{name: "合成 花子", absence_kind: "hospital", patient_status: "active"}, {name: "合成 次郎", absence_kind: null, patient_status: "ended"}]}})'),
    "入院・外泊・休止中の1名は含めていません（合成 花子・入院）。利用が休止・終了の1名は含めていません（合成 次郎・終了）。");
  unitPick.value = "6"; unitPick.listeners.change(); await tick();
  assert.deepEqual(checks(), [["13", true]]);
  sandbox.reviewAction = async options => {decision = options; return false;};
  const beforeCreate = sent.length;
  await form.onsubmit({preventDefault() {}});
  assert.equal(sent.length, beforeCreate);
  assert.match(JSON.stringify(decision.fields), /見本ホーム.*南棟/);
  assert.match(decision.controls.map(content).join(" "), /合成 花子・301[\s\S]*患者ID 13/);
  sandbox.reviewAction = async () => true;
  sandbox.fetch = answer({ok: false, status: 409, json: async () => ({error: "version_conflict"})});
  await form.onsubmit({preventDefault() {}});
  assert.deepEqual([sent.at(-1).url, sent.at(-1).body.expected_candidates, sent.at(-1).body.values.patient_ids],
    ["api/hc/round.create", "snapshot-6", [13]]);
  assert.match(content(form), /確認中に内容が変わりました/);
  sandbox.fetch = answer({ok: false, status: 503, json: async () => ({error: "storage_unavailable"})});
  unitPick.listeners.change(); await tick();
  assert.match(content(form), /入居者を読み込めませんでした/);
  assert.equal(form.querySelectorAll("button").find(node => node.textContent === "巡回内容を確認").disabled, true);
  assert.ok(form.dataset.unsaved, "a failed read keeps the round draft guarded");
  form.isConnected = false;
  run("editingControls(document.body)"); // Simulate the observer after the test unmounts this form.
  // The facility card counts absent residents, names who is away today, and tells same-name residents apart.
  sandbox.fetch = answer({ok: true, status: 200, json: async () => ({items: []})});
  const box = run("facilityCard(facility, [])");
  await tick();
  const text = content(box);
  assert.match(text, /入居中 3人[\s\S]*今日不在 1人/);
  assert.match(text, /今日不在　合成 花子（1940\/01\/02）（入院中）/);
  assert.match(text, /合成 花子（1942\/03\/04）/);
  const button = label => box.querySelectorAll("button").find(node => node.textContent === label);
  assert.equal(box.querySelectorAll("form").length, 0, "the directory doesn't render editors for every resident");
  await button("施設情報").onclick();
  assert.match(content(box), /施設の情報を編集/);
  await button("ユニット").onclick();
  assert.ok(button("ユニットを終える"));
  await button("入居者").onclick();
  button("入居の変更").onclick();
  const edit = box.querySelector("form");
  assert.equal(edit.querySelectorAll("button").some(node => node.textContent.includes("退去")), false);
  sandbox.fetch = answer({ok: false, status: 409, json: async () => ({error: "version_conflict"})});
  await edit.onsubmit({preventDefault() {}});
  assert.deepEqual([sent.at(-1).url, sent.at(-1).body.expected_version], ["api/hc/residency.update", 2]);
  button("退去の記録").onclick();
  const leave = box.querySelectorAll("form").find(node => node.querySelector('[name="ended_on"]'));
  const beforeLeave = sent.length;
  await leave.onsubmit({preventDefault() {}});
  assert.equal(sent.length, beforeLeave, "no implicit last day");
  leave.querySelector('[name="ended_on"]').value = "2026-11-24";
  sandbox.reviewAction = async options => {decision = options; return false;};
  await leave.onsubmit({preventDefault() {}});
  assert.equal(sent.length, beforeLeave);
  assert.match(JSON.stringify(decision.fields), /合成 花子.*患者ID 11.*見本ホーム.*201.*2026年11月24日/);
  sandbox.reviewAction = async () => true;
  await leave.onsubmit({preventDefault() {}});
  assert.deepEqual([sent.at(-1).url, sent.at(-1).body.expected_version, sent.at(-1).body.ended_on], ["api/hc/residency.end", 2, "2026-11-24"]);
  sandbox.reviewAction = priorReview;
  sandbox.fetch = () => new Promise(() => {});
}

// ---------- Settings change history (settings.js) ----------
function checkSettingsHistory() {
  // One stored change must render as a row; the history once threw and left the settings tab loading.
  const card = vm.runInContext(`settingsHistoryCard({items: [{at: 1766000000, actor: "管理 花子", key: "k", label: "通知の時間", before: 1, after: 2, reason: "合成の理由"}], more: false}, {}, () => true)`, sandbox);
  const rows = card.querySelectorAll("tbody")[0].querySelectorAll("tr");
  assert.equal(rows.length, 1);
  assert.match(content(rows[0]), /管理 花子[\s\S]*通知の時間[\s\S]*合成の理由/);
  const denied = vm.runInContext('settingsHistoryCard({admin_required: true, items: [], more: false}, {}, () => true)', sandbox);
  assert.match(content(denied), /設定の変更履歴は管理者のみ確認できます/);
  assert.equal(denied.querySelector("tbody"), null);
}

// ---------- Facility board and the facility directory's waiting counts and next round (facilities.js) ----------
async function checkFacilityBoard() {
  const run = code => vm.runInContext(code, sandbox), tick = async () => {for (let i = 0; i < 30; i++) await Promise.resolve();};
  const days = ["2026-10-28", "2026-10-29", "2026-10-30", "2026-10-31", "2026-11-01", "2026-11-02", "2026-11-03"];
  const cells = state => days.map(date => ({date, state, marks: []}));
  sandbox.boardData = {days, today: "2026-11-03", facility: {facility_id: 2, name: "見本ホーム"}, open_computed: true, outside: 1, not_selected: 0,
    totals: {residents: 4, waiting: 2, waiting_people: 1, uncounted: 2, absent: 1},
    units: [{unit_id: 5, name: "北棟", residents: 2, waiting: 2, waiting_people: 1, uncounted: 0, absent: 0, patient_ids: [11, 12]},
            {unit_id: 6, name: "南棟", residents: 1, waiting: 0, waiting_people: 0, uncounted: 1, absent: 1, patient_ids: [13]},
            {unit_id: null, name: "ユニット未設定", residents: 1, waiting: 0, waiting_people: 0, uncounted: 1, absent: 0, patient_ids: [14]}],
    items: [
      {patient_id: 11, name: "合成 花子", display_name: "合成 花子（201）", room_label: "201", unit_id: 5, state: "ok", project_id: 1, waiting: 2, complete: true, open: {task: 1, urgent: 1}, status: "緊急1・依頼1", next_visit: "2026-11-05", absence_kind: null, days: cells("complete")},
      {patient_id: 12, name: "合成 太郎", display_name: "合成 太郎（202）", room_label: "202", unit_id: 5, state: "ok", project_id: 2, waiting: 0, complete: true, open: {}, status: "", absence_kind: null, days: cells("complete")},
      {patient_id: 13, name: "見本 次郎", display_name: "見本 次郎", room_label: "301", unit_id: 6, state: "ok", project_id: 3, waiting: 0, complete: false, open: {}, status: "", absence_kind: "hospital", days: cells("incomplete")},
      {patient_id: 14, name: "見本 三郎", display_name: "見本 三郎", room_label: "", unit_id: null, state: "unlinked", project_id: null, waiting: null, complete: false, open: null, status: "", absence_kind: null, days: []}]};
  run("hc.facilityView = null; hc.facilityReturn = null");
  const view = run("facilityBoardView(boardData)");
  const text = content(view);
  assert.match(text, /北棟[\s\S]*入居 2人・確認項目あり 1人（2件）/);
  // A unit with an uncounted resident never claims "なし".
  assert.match(text, /南棟[\s\S]*入居 1人・不在 1人・未集計 1人/);
  assert.doesNotMatch(text, /確認項目あり 0人/);
  assert.match(text, /合成 花子（201）[\s\S]*確認項目 2件[\s\S]*合成 太郎（202）[\s\S]*確認項目なし/);
  // The row breaks its open items down by kind in the inbox's words, urgent first and emphasised.
  const kinds = view.querySelector(".facility-kind-list");
  assert.deepEqual(kinds.children.map(node => [node.textContent, node.className]), [["緊急 1", "chip chip-urgent"], ["依頼 1", "facility-kinds"]]);
  assert.match(text, /合成 花子（201）[\s\S]*次回訪問 11\/5/);
  assert.doesNotMatch(text, /緊急1・依頼1/, "the server's status string is not repeated beside the breakdown");
  // Kinds this version does not know never show their internal name, and are added up under one label.
  assert.equal(run('itemKindLabel("synthetic_kind")'), "その他の確認項目");
  assert.deepEqual([...run('facilityOpenKinds({synthetic_a: 2, task: 1, synthetic_b: 1, urgent: 1})')].map(node => node.textContent),
    ["緊急 1", "依頼 1・その他の確認項目 3"]);
  // One line for the whole facility; no next round without the directory's facility.
  const summary = content(view.querySelector(".facility-board-summary"));
  assert.match(summary, /確認項目あり 1人（2件）[\s\S]*うち緊急 1人[\s\S]*未集計 2人[\s\S]*不在 1人/);
  assert.doesNotMatch(summary, /次の施設訪問/);
  // The meaning of 取得不足 shows because a resident has it; 未確認 does not appear on this board.
  assert.match(text, /「取得不足」は一部または全部が未取得です。未集計の方は確認項目の件数に含みません。/);
  assert.doesNotMatch(text, /「未確認」/);
  assert.doesNotMatch(text, /MCS集計/, "no snapshot time is invented when the answer has none");
  // An incomplete fetch or a missing room is never a zero.
  assert.match(text, /見本 次郎[\s\S]*入院中[\s\S]*確認項目 未確定（取得不足）/);
  assert.match(text, /見本 三郎[\s\S]*居室未登録[\s\S]*確認項目 未集計（MCSの部屋が未連携）/);
  assert.doesNotMatch(text.split("見本 三郎")[1], /確認項目 0件|確認項目なし/);
  assert.match(text, /MCSの部屋が表示範囲の外の入居者　1人/);
  const residentRows = () => view.querySelectorAll("tbody").flatMap(body => body.querySelectorAll("tr"));
  const rowsOf = () => residentRows().filter(row => !row.hidden);
  const [unitPick, waitingPick] = view.querySelectorAll("select");
  assert.deepEqual(waitingPick.options.map(option => option.textContent), ["全員", "確認項目あり　1人", "緊急あり　1人"]);
  waitingPick.value = "waiting"; waitingPick.onchange();
  const sections = view.querySelectorAll("section");
  assert.deepEqual(sections.map(node => node.hidden), [false, true, true]);
  assert.deepEqual(rowsOf().filter(row => !row.parentNode?.parentNode?.parentNode?.hidden).map(row => row.querySelector("b").textContent), ["合成 花子（201）"]);
  // A zero from an incomplete fetch is not known either, so it is counted among the excluded.
  assert.match(content(view), /確認項目が未集計の2人は含みません/);
  // 緊急あり: an unread or incomplete row is not known to have no urgent item either.
  waitingPick.value = "urgent"; waitingPick.onchange();
  assert.deepEqual(sections.map(node => node.hidden), [false, true, true]);
  assert.match(content(view), /緊急あり　1人を表示　確認項目が未集計の2人は含みません/);
  // The filter counts follow the selected unit.
  waitingPick.value = "all"; unitPick.value = "6"; unitPick.onchange();
  assert.deepEqual(sections.map(node => node.hidden), [true, false, true]);
  assert.deepEqual(waitingPick.options.map(option => option.textContent), ["全員", "確認項目あり　0人", "緊急あり　0人"]);
  // The unit and filter are kept for the same facility's next board (another panel, or the return from a chart).
  waitingPick.value = "waiting"; waitingPick.onchange();
  const again = run("facilityBoardView(boardData)");
  assert.deepEqual(again.querySelectorAll("select").map(select => select.value), ["6", "waiting"]);
  const elsewhere = run("facilityBoardView({...boardData, facility: {facility_id: 3, name: \"別ホーム\"}})").querySelectorAll("select");
  assert.ok(elsewhere[0].value !== "6" && elsewhere[1].value !== "waiting", "another facility's board starts unfiltered");
  waitingPick.value = "all"; waitingPick.onchange();
  unitPick.value = ""; unitPick.onchange();
  assert.ok(rowsOf().length >= 4);
  // Every unit table names its columns: the resident, then the seven days.
  const heads = view.querySelectorAll("thead")[0].querySelectorAll("th").map(cell => cell.textContent);
  assert.equal(heads.length, 8);
  assert.equal(heads[0], "入居者");
  assert.equal(heads[7], "11/3");
  // Seven day cells per linked resident; the unlinked one gets one cell that names the reason.
  assert.equal(residentRows()[0].querySelectorAll("td").length, 7);
  assert.equal(residentRows()[3].querySelectorAll("td").length, 1);
  // A snapshot without the item table says the counts are not yet tallied, once above the units.
  run("hc.facilityView = null");
  sandbox.bareItems = sandbox.boardData.items.map(row => ({...row, waiting: null, open: null, days: row.days.length ? cells("complete") : []}));
  const bare = run("facilityBoardView({...boardData, open_computed: false, outside: 0, items: bareItems})");
  const uncounted = content(bare);
  assert.match(uncounted, /まだ集計されていません。0件ではありません/);
  assert.match(uncounted, /入居 2人・確認項目 未集計/);
  assert.match(content(bare.querySelector(".facility-board-summary")), /^確認項目 未集計/m);
  assert.doesNotMatch(content(bare.querySelector(".facility-board-summary")), /人（|なし/);
  assert.equal((uncounted.match(/集計されていません/g) || []).length, 1, "the reason is not repeated on every row");
  assert.match(uncounted, /合成 花子（201）[\s\S]*確認項目 未集計\n/);
  assert.deepEqual(bare.querySelectorAll("select")[1].options.map(option => option.textContent), ["全員", "確認項目あり　未集計", "緊急あり　未集計"]);
  // No incomplete or unverified day and nothing uncounted to explain: no meaning note at all.
  assert.ok(!bare.querySelector(".board-help"));
  assert.doesNotMatch(uncounted, /表示範囲の外/);
  // Directory chips: a failed MCS read is 未取得, and the next round names its day.
  assert.equal(run("facilityWaitingChip(null)").textContent, "確認項目 未取得");
  assert.equal(run("facilityWaitingChip({residents: 3, waiting: 3, waiting_people: 1, uncounted: 0, incomplete: 1})").textContent, "確認項目あり 1人（3件）・取得不足あり");
  // A linked room whose count was not tallied says so instead of calling it unfetched.
  assert.equal(run("facilityRowWaiting({state: \"ok\", waiting: null})"), "確認項目 未集計");
  assert.equal(run("facilityWaitingChip({residents: 3, waiting: 3, waiting_people: 1, uncounted: 1})").textContent, "確認項目あり 1人（3件）・未集計 1人");
  assert.equal(run("facilityWaitingChip({residents: 2, waiting: 0, waiting_people: 0, uncounted: 2})").textContent, "未集計 2人");
  assert.equal(run("facilityWaitingChip({residents: 0})"), null);
  assert.equal(run('nextRoundLabel(null)'), "次の施設訪問　予定なし");
  assert.equal(run('nextRoundLabel({round_date: "2026-11-20", start_time: "09:00", unit_name: "北棟"})'), `次の施設訪問　${run('dayLabel("2026-11-20")')} 09:00　北棟`);
  // The board tab reads api/facility-board for this facility and the selected scope.
  const asked = [];
  sandbox.api = async (kind, values) => {asked.push([kind, {...values}]); return sandbox.boardData;};
  run('hc.scope = "unit:5"');
  const card = run('facilityCard({...facility, next_round: null}, [], "board", {residents: 3, waiting: 2, waiting_people: 1, uncounted: 1})');
  await tick();
  assert.deepEqual(asked, [["facility-board", {facility: 2, scope: "unit:5", actor: 1}]]);
  const cardText = content(card);
  assert.match(cardText, /確認項目あり 1人（2件）・未集計 1人[\s\S]*次の施設訪問　予定なし/);
  assert.match(cardText, /合成 花子（201）/);
  assert.ok(card.querySelector(".board-panel"), "the board reuses the patient board's one-person-per-row phone layout");
  // The heading reads out the facility and its waiting count only.
  assert.equal(card.querySelector("summary").getAttribute("aria-label"), "見本ホーム　確認項目あり 1人（2件）・未集計 1人");
  // The board's snapshot time, and the next round as plain text when none is planned.
  assert.match(content(card.querySelector(".facility-board-summary")), /次の施設訪問　予定なし/);
  assert.ok(!card.querySelector(".facility-next-round"));
  // From the board: a resident's chart, with a way back that lasts only for that chart.
  const moves = [], savedSetScreen = sandbox.setScreen;
  sandbox.setScreen = (key, options = {}) => {run("++state.patientRequest"); moves.push([key, {...options}]);};
  run("scroller().scrollTop = 640");
  card.querySelector('.board-person[data-patient-id="11"]').onclick();
  assert.deepEqual(moves.pop(), ["patients", {patient: 11, fromPatient: true}]);
  assert.deepEqual(run("JSON.stringify(hc.facilityView.back)"), JSON.stringify({facility_id: 2, patient_id: 11, scroll: 640}));
  assert.equal(run("facilityReturnAction(11)")[0].textContent, "見本ホームのボードへ戻る");
  assert.equal(run("facilityReturnAction(12)").length, 0, "another patient's chart has no way back");
  // The patient heading itself carries the button (homecare.js patientHeading).
  run('patientHeading({patient_id: 11, name: "合成 花子", kana: "", birth_date: null, status: "active"}, "sheet")');
  const headingButtons = () => document.getElementById("patient-chips").querySelectorAll(".facility-return").length +
    document.getElementById("heading-actions").querySelectorAll(".facility-return").length;
  assert.equal(headingButtons(), 1);
  run("facilityReturnAction(11)")[0].onclick();
  assert.deepEqual(moves.pop(), ["facilities", {}]);
  assert.equal(run("hc.facilityView.returning"), true, "only the return button marks the trip back");
  assert.equal(run("facilityReturnAction(11)").length, 0, "the way back ends with the next screen change");
  run('patientHeading({patient_id: 11, name: "合成 花子", kana: "", birth_date: null, status: "active"}, "sheet")');
  assert.equal(headingButtons(), 0);
  // An unlinked resident's row says what to do next and opens that chart's 登録内容.
  const guide = card.querySelector(".facility-row-guide");
  assert.match(content(guide), /MCSの部屋が未連携[\s\S]*「登録内容」でMCSの部屋を対応付けると、確認項目を数えられます。[\s\S]*登録内容を開く/);
  guide.querySelector("button").onclick();
  assert.deepEqual(moves.pop(), ["patients", {patient: 14, fromPatient: true, tab: "edit"}]);
  // With a planned round, the summary opens that day's visits.
  const planned = run('facilityCard({...facility, next_round: {round_date: "2026-11-20", start_time: "10:00", unit_name: "北棟"}}, [], "board", null)');
  await tick();
  const round = planned.querySelector(".facility-next-round");
  assert.equal(round.textContent, `次の施設訪問　${run('dayLabel("2026-11-20")')} 10:00　北棟`);
  round.onclick();
  assert.deepEqual(moves.pop(), ["visits", {date: "2026-11-20"}]);
  sandbox.setScreen = savedSetScreen;
  sandbox.boardData.snapshot = {generation_id: "g", generated_at: 1793664600};
  assert.match(content(run("facilityBoardView(boardData)").querySelector(".board-tools")), new RegExp(`MCS集計 ${run("postTime(1793664600)")}時点`));
  delete sandbox.boardData.snapshot;
  sandbox.api = async () => {throw new Error("合成の失敗");};
  const failed = run('facilityCard(facility, [], "board", null)');
  await tick();
  assert.match(content(failed), /確認項目 未取得[\s\S]*施設ボードを読み込めませんでした/);
  // The directory draws before the whole-scope waiting read answers, then fills each card in.
  run('hc.scope = "all"');
  let answer;
  const pending = new Promise(resolve => {answer = resolve;});
  sandbox.api = async (kind, values) => {
    if (kind === "hc/facilities") return {items: [{...sandbox.facility, next_round: {round_date: "2026-11-20", start_time: null, unit_name: "北棟"}}]};
    if (kind === "hc/patients") return {items: []};
    if (kind === "facility-board") return values?.facility ? sandbox.boardData : pending;
    throw new Error(`unexpected ${kind}`);
  };
  await run("showFacilities()");
  await tick();
  const page = document.getElementById("panel-view");
  assert.match(content(page), /確認項目 読み込み中[\s\S]*次の施設訪問/);
  assert.match(content(page), /合成 花子（201）/, "a single facility opens on its board");
  answer({items: [{facility_id: 2, residents: 3, waiting: 2, waiting_people: 1, uncounted: 0}]});
  await tick();
  assert.match(content(page), /確認項目あり 1人（2件）/);
  assert.doesNotMatch(content(page), /確認項目 読み込み中/);
  // Back from a resident's chart: the same facility, panel, unit and filter, the scroll, and focus on that resident.
  const others = [{...sandbox.facility, facility_id: 7, name: "合成荘", next_round: null},
                  {...sandbox.facility, facility_id: 8, name: "見本の里", next_round: {round_date: "2026-11-10", start_time: "09:00", unit_name: null}},
                  {...sandbox.facility, facility_id: 2, name: "見本ホーム", next_round: {round_date: "2026-11-20", start_time: null, unit_name: "北棟"}},
                  {...sandbox.facility, facility_id: 9, name: "終了ホーム", active: 0, next_round: null}];
  let counts;
  const counted = new Promise(resolve => {counts = resolve;});
  sandbox.api = async (kind, values) => {
    if (kind === "hc/facilities") return {items: others};
    if (kind === "hc/patients") return {items: []};
    if (kind === "facility-board") return values?.facility ? sandbox.boardData : counted;
    throw new Error(`unexpected ${kind}`);
  };
  run('hc.facilityView = {id: 2, panel: "board", board: {facility_id: 2, unit: "5", filter: "waiting"}, back: {facility_id: 2, patient_id: 11, scroll: 480}}');
  run('hc.facilityReturn = {facility_id: 2, name: "見本ホーム", patient_id: 11, request: state.patientRequest}');
  run("scroller().scrollTop = 0; hc.facilitySort = 'name'");
  // The real order: the screen change moves the request counter on, then the board draws.
  const realSetScreen = sandbox.setScreen;
  sandbox.setScreen = key => {assert.equal(key, "facilities"); run("++state.patientRequest; scroller().scrollTop = 0"); return run("showFacilities()");};
  await run("facilityReturnAction(11)")[0].onclick();
  sandbox.setScreen = realSetScreen;
  await tick();
  const names = () => page.querySelectorAll(".facility-card").map(node => node.querySelector("strong").textContent);
  const opened = page.querySelectorAll(".facility-card").filter(node => node.open);
  assert.deepEqual(opened.map(node => node.querySelector("strong").textContent), ["見本ホーム"]);
  assert.deepEqual(opened[0].querySelector(".facility-board").querySelectorAll("select").map(select => select.value), ["5", "waiting"]);
  assert.equal(run("scroller().scrollTop"), 480);
  assert.equal(document.activeElement, opened[0].querySelector('.board-person[data-patient-id="11"]'));
  assert.equal(run("hc.facilityView.back"), null, "the scroll comes back once");
  // The directory orders: by next round (none last), and by waiting once the counts arrive (unknown last).
  const sortPick = page.querySelectorAll("select")[0];
  assert.deepEqual(names(), ["合成荘", "見本の里", "見本ホーム", "終了ホーム"]);
  sortPick.value = "next"; sortPick.onchange();
  assert.deepEqual(names(), ["見本の里", "見本ホーム", "合成荘", "終了ホーム"]);
  sortPick.value = "waiting"; sortPick.onchange();
  assert.deepEqual(names(), ["合成荘", "見本の里", "見本ホーム", "終了ホーム"], "all still reading: the name order");
  counts({items: [{facility_id: 7, residents: 2, waiting: 0, waiting_people: 0, uncounted: 2},
                  {facility_id: 8, residents: 3, waiting: 1, waiting_people: 1, uncounted: 0},
                  {facility_id: 2, residents: 3, waiting: 5, waiting_people: 2, uncounted: 0}]});
  await tick();
  assert.deepEqual(names(), ["見本ホーム", "見本の里", "合成荘", "終了ホーム"]);
  assert.equal(run("hc.facilitySort"), "waiting");
  // Arriving by the navigation while that chart was shown: the facility and panel open again, but neither the
  // scroll nor the focus comes back.
  run('hc.facilityView.back = {facility_id: 2, patient_id: 11, scroll: 480}');
  run('hc.facilityReturn = {facility_id: 2, name: "見本ホーム", patient_id: 11, request: state.patientRequest}');
  document.activeElement = null;
  run("++state.patientRequest; scroller().scrollTop = 0");
  await run("showFacilities()");
  await tick();
  assert.equal(run("scroller().scrollTop"), 0, "the navigation does not restore the board's scroll");
  assert.equal(document.activeElement, null, "nor the focus on the resident");
  assert.deepEqual(page.querySelectorAll(".facility-card").filter(node => node.open).map(node => node.querySelector("strong").textContent), ["見本ホーム"]);
  assert.equal(run("hc.facilityView.back"), null);
  run("hc.facilitySort = 'name'; hc.facilityView = null");
  sandbox.api = realApi;
}

function checkPostSummaryFrame() {
  // The same summary leads both timelines. Missing text, stamps and state chips are never folded.
  const row = {message_id: 10, sender_name: "合成 看護師", profession: "看護師", organization: "合成事業所", posted_at_ts: 1759270800, body_text: "合成本文", body_state: "full", body_complete: true, summary_lines: ["合成要約A", "合成要約B"], summary_state: "done", summary_state_label: "要約済", stamp_line: "スタンプ 👍1"};
  const node = vm.runInContext("post", sandbox)(row, false);
  const contentBox = find(node, child => child.className === "post-content");
  const summary = find(contentBox, child => child.className === "post-summary");
  const footer = find(contentBox, child => child.className === "post-footer");
  assert.equal(contentBox.children[0].className, "post-heading");
  assert.match(content(contentBox.children[0]), /合成 看護師/);
  assert.equal(contentBox.children[1], summary);
  assert.equal(summary.tagName, "div");
  assert.deepEqual(summary.children.map(child => [child.tagName, child.textContent]), [["div", "記録の要約"], ["p", "合成要約A"], ["p", "合成要約B"]]);
  assert.equal(contentBox.children[2], footer);
  const original = footer.children[0];
  assert.equal(original.tagName, "details");
  assert.equal(original.open, false);
  assert.equal(original.children[0].textContent, "原文（4字）");
  assert.equal(content(original.children[1]), "合成本文");
  assert.equal(footer.children[1].className, "reply-link");
  // A direct activation can happen right above the mobile toolbar. Wait for
  // the browser to open the text, and do not scroll a post that has gone away.
  original.firstElementChild.onclick();
  assert.equal(original.scrollOptions, undefined);
  original.open = true;
  original.listeners.toggle();
  assert.equal(original.scrollOptions.block, "nearest");
  original.open = false;
  original.scrollOptions = null;
  original.firstElementChild.onclick();
  original.open = true;
  original.isConnected = false;
  original.listeners.toggle();
  assert.equal(original.scrollOptions, null);
  const render = vm.runInContext("post", sandbox);
  assert.equal(render(row, false, {project_id: 1}).querySelector(".post-original").open, false);
  assert.equal(render(row, false, null, {expandOriginal: true}).querySelector(".post-original").open, true);
  const detail = render(row, true).querySelector(".post-content");
  assert.equal(detail.children[2].className, "post-original");
  assert.equal(detail.children[2].open, true);
  assert.match(content(render({...row, body_text: "🙂合成"})), /原文（3字）/);
  for (const status of ["pending", "failed", "attention", "unknown"]) {
    const pending = render({...row, summary_state: status, summary_lines: []});
    assert.ok(!pending.querySelector(".post-original"));
    assert.match(content(pending), /合成本文/);
  }
  const absent = render({...row, body_text: null, body_state: "unknown", body_complete: false});
  assert.ok(!absent.querySelector(".post-original"));
  assert.match(content(absent), /本文未取得/);
  const partial = render({...row, body_complete: false, body_state: "partial"});
  assert.match(content(partial.querySelector(".post-footer")), /一部未取得/);
  assert.doesNotMatch(content(partial.querySelector(".post-original")), /一部未取得/);
  assert.match(content(render({...row, body_text: ""})), /本文なし/);
  const removed = render({...row, body_state: "deleted"});
  assert.match(content(removed), /削除された投稿/);
  assert.doesNotMatch(content(removed), /合成本文|合成要約/);
  assert.match(content(footer), /要約済/);
  assert.match(content(footer), /スタンプ 👍1/);
}
function checkPostSummaryZones() {
  // A quoted item opens just its own post and highlights the repeated UTF-16 span.
  const text = "🙂合成本文。咳がある。体温は37.1℃。";
  const at = quote => [text.indexOf(quote), text.indexOf(quote) + quote.length];
  const row = {message_id: 11, sender_name: "合成 看護師", posted_at_ts: 1759270800, body_text: text, body_state: "full", body_complete: true,
    summary_lines: ["合成の概要", "🌡 測定: 体温 37.1℃", "🩺 状態: 咳"], summary_state: "done",
    summary_zones: [{key: "headline", label: "", more: 0, items: [{text: "合成の概要", inline: false, spans: []}]},
      {key: "measurements", label: "🌡 測定", more: 0, items: [{text: "体温 37.1℃", inline: true, spans: [at("37.1℃")]}]},
      {key: "others", label: "👪 ご家族・ほかの方", more: 2, items: [{text: "咳", inline: true, spans: [at("咳がある")]}]},
      {key: "unverified", label: "🔎 本文で確認が必要", more: 0, total: 3,
       items: [{text: "ほか: 介護・受診/検査・訪問の記載 3件", inline: false, spans: []}]}]};
  const node = vm.runInContext("post", sandbox)(row, false);
  const summary = node.querySelector(".post-summary"), original = node.querySelector(".post-original");
  const body = original.querySelector(".post-body");
  assert.equal(original.open, false);
  assert.deepEqual(summary.querySelectorAll(".zone-count").map(child => [child.textContent, child.className]),
    [["🌡 1", "zone-count zone-change"], ["👪 3", "zone-count zone-aside"], ["🔎 3", "zone-count zone-aside"]]);
  assert.deepEqual(summary.querySelectorAll(".zone").map(child => child.className),
    ["zone zone-head", "zone zone-change", "zone zone-aside", "zone zone-aside"]);
  assert.equal(summary.querySelectorAll(".summary-rule").length, 1);
  assert.match(content(summary), /ほか2件/);
  assert.equal(summary.querySelectorAll(".zone-source").length, 2);   // the headline quotes nothing, so it is not a button
  const [reading, cough] = summary.querySelectorAll(".zone-source");
  reading.onclick();
  assert.equal(original.open, true);
  assert.deepEqual(body.children.map(child => [child.tagName, child.textContent]), [["#text", "🙂合成本文。咳がある。体温は"], ["mark", "37.1℃"], ["#text", "。"]]);
  cough.onclick();
  assert.deepEqual(body.querySelectorAll("mark").map(child => child.textContent), ["咳がある"]);
  original.open = false;
  original.ontoggle();
  assert.equal(body.querySelectorAll("mark").length, 0);
  cough.onclick();
  assert.equal(original.open, true);
  assert.equal(body.querySelectorAll("mark").length, 1);
  cough.onclick();                                       // pressing the marked item again clears the marks
  assert.deepEqual(body.children.map(child => [child.tagName, child.textContent]), [["#text", text]]);
}

// ---------- Resident-screen write paths (ops.js): stamps, requests and their receipts ----------
const settle = async () => {for (let i = 0; i < 30; i++) await tick();};
const runTimers = async () => {for (const step of timers.splice(0)) step(); await settle();};
const reply = (data, ok = true, status = ok ? 200 : 400) => ({ok, status, json: async () => data});
// Answers whose outcome the page cannot know: no connection, a bare 5xx from a proxy in front, an unreadable 200.
const lostAnswers = () => [async () => {throw new TypeError("Failed to fetch");},
  async () => ({ok: false, status: 502, json: async () => {throw new SyntaxError("not JSON");}}),
  async () => ({ok: true, status: 200, json: async () => {throw new SyntaxError("not JSON");}})];
const buttonTexts = node => node.children.filter(child => child.tagName === "button").map(child => child.textContent);
function residentSession() {
  vm.runInContext('hc.resident = true; hc.user = {staff_id: 1, name: "合成 職員"}; hc.stamps = true; hc.csrf = "synthetic"; hc.vocabulary = {}', sandbox);
  timers.splice(0);
}
async function checkResidentExpiry() {
  const run = code => vm.runInContext(code, sandbox);
  const {fetch, location, window} = sandbox, {title, documentElement} = document;
  const paths = [];
  residentSession();
  const saved = run("state.generation");
  try {
    document.documentElement = {hidden: false};
    sandbox.window = {removeEventListener: () => {}};
    sandbox.location = {replace: path => paths.push(path)};
    const denied = required => ({status: 403, ok: false,
      headers: {get: key => required && key === "X-MCS-Session" ? "required" : null},
      json: async () => {throw new SyntaxError("not JSON");}});
    run('state.generation = "g"');
    sandbox.fetch = async () => denied(false);
    await run("checkSnapshotGeneration()");
    sandbox.fetch = async () => {throw new Error("offline");};
    await run("checkSnapshotGeneration()");
    assert.deepEqual(paths, []);
    assert.equal(document.documentElement.hidden, false);
    sandbox.fetch = async () => denied(true);
    await run("checkSnapshotGeneration()");
    assert.equal(document.documentElement.hidden, true);
    const result = await run('csrfPost("api/hc/patient.update", {}, hc.csrf)');
    assert.equal(result.unknown, false);
    assert.deepEqual(paths, ["./enroll#expired"], "concurrent refusals close the screen once");
    run("closingSession = false; state.generation = null");
    paths.length = 0;
    sandbox.fetch = async () => ({status: 200, ok: true, json: async () => ({resident: true, authenticated: false})});
    await run("checkSnapshotGeneration()");
    assert.deepEqual(paths, ["./enroll#expired"], "check staff even without an open snapshot");
    // On a shared PC, the server's answer that the login ended also drops the local unlock value.
    const {history, clearTimeout} = sandbox, {cookie, body} = document, empty = body.replaceChildren;
    try {
      sandbox.history = {replaceState() {}};
      sandbox.clearTimeout = () => {};
      body.replaceChildren = () => {};
      run('closingSession = false; state.generation = "g"; hc.device = {mode: "shared", session: "s1", idle_seconds: 300}');
      paths.length = 0;
      document.cookie = "__Host-mcs_unlocked=s1.proof";
      sandbox.fetch = async () => denied(true);
      await run("checkSnapshotGeneration()");
      assert.match(document.cookie, /Max-Age=0/);
      assert.deepEqual(paths, ["./enroll#expired"]);
    } finally {
      Object.assign(sandbox, {history, clearTimeout});
      Object.assign(document, {cookie});
      body.replaceChildren = empty;
      run("hc.device = null; state.generation = null");
    }
  } finally {
    Object.assign(sandbox, {fetch, location, window});
    Object.assign(document, {title, documentElement});
    run("closingSession = false");
    run("state").generation = saved;
  }
}
async function checkWriteDestinations() {
  const run = code => vm.runInContext(code, sandbox);
  const {fetch} = sandbox;
  const sent = [];
  try {
    sandbox.fetch = async (path, init) => {
      sent.push(path);
      assert.equal(init.mode, init.method === "POST" ? "cors" : "same-origin");
      assert.equal(init.referrerPolicy, "no-referrer");
      assert.equal(init.credentials, "same-origin");
      assert.equal(init.redirect, "error");
      assert.equal(init.cache, "no-store");
      return {ok: true, status: 200};
    };
    const reader = run("workspaceFetch");
    for (const path of ["https://other.invalid/api/hc/file.upload", "//other.invalid/", "/api/hc/output",
      "../api/hc/output", "api/hc/../output", "api/ops/%2e%2e/output", "api/hc/patient.update?target=1",
      "api/hc/a\\b", "api/other/action", "api/session", ["api/hc/output"]]) {
      await assert.rejects(reader(path, {method: "POST"}), /操作先/);
    }
    await assert.rejects(reader("api/hc/output", {method: "PUT"}), /操作先/);
    assert.equal(sent.length, 0);
    const paths = ["api/hc/file.upload", "api/hc/pharmacy/usage.preview", "api/hc/patient-organization.link", "api/ops/request.preview"];
    for (const path of paths) await reader(path, {method: "POST", redirect: "follow", credentials: "include"});
    await reader("api/generation");
    assert.deepEqual(sent, [...paths, "api/generation"]);
  } finally {
    sandbox.fetch = fetch;
  }
}

// The first publish reaches the screen however it is seen first, and a failed probe is retried.
async function checkFirstSnapshotProbe() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const {fetch, pollNotifications} = sandbox;
  residentSession();
  const member = run("hc"), before = {...member}, saved = {...run("state")};
  const profile = {resident: true, login: "staff@example.invalid", user: member.user, read_only: false,
    personal_viewer: false, staff_admin: false, homecare: true, csrf: "synthetic"};
  const answer = payload => ({status: 200, ok: true, headers: {get: () => null}, json: async () => payload});
  const probes = [];
  let ready = false, probe = "fail";
  try {
    Object.assign(member, {login: profile.login, readOnly: false, personalViewer: false, staffAdmin: false,
      enabled: true, device: undefined, mode: "patients", patientView: "unified", snapshotReady: null});
    sandbox.pollNotifications = () => {};
    run("state.generation = null; state.snapshotReady = null; state.awaitingFirstSnapshot = false; pendingSnapshot(null)");
    sandbox.fetch = async path => {
      if (path.startsWith("api/session?")) return answer({...profile, snapshot_ready: ready});
      assert.equal(path, "api/generation?");
      probes.push(probe);
      if (probe === "fail") throw new TypeError("Failed to fetch");
      return answer({generation_id: "first", generated_at: 1797000000});
    };
    await run("checkSnapshotGeneration()");
    assert.deepEqual(probes, [], "no probe before the first publish");
    assert.equal(run("state.awaitingFirstSnapshot"), true);
    // Another check (a tab switch, another tab, a renewal) sees the publish before the timer.
    ready = true;
    await run('api("session")');
    assert.equal(run("initialSnapshotPending()"), false);
    await run("checkSnapshotGeneration()");
    assert.deepEqual(probes, ["fail"], "the timer still probes after another check saw the publish");
    assert.equal(byId("snapshot-update").hidden, true);
    probe = "ok";
    await run("checkSnapshotGeneration()");
    assert.deepEqual(probes, ["fail", "ok"], "a failed probe is retried on the next tick");
    assert.equal(byId("snapshot-update").hidden, false);
    assert.equal(run("state.awaitingFirstSnapshot"), false);
    await run("checkSnapshotGeneration()");
    assert.equal(probes.length, 2, "a seen first publish stops the extra probes");
    // A ledger fault is never worded as the first-day wait; the server's first-day code is.
    run("state.snapshotReady = false; hc.snapshotReady = false");
    sandbox.fetch = async () => ({status: 503, ok: false, headers: {get: () => null}, json: async () => ({error: "closing_unavailable"})});
    const fault = await run('api("ops/closing.history")').catch(error => error);
    assert.equal(fault.initialSnapshotPending, false);
    assert.equal(fault.code, "closing_unavailable");
    sandbox.fetch = async () => ({status: 503, ok: false, headers: {get: () => null}, json: async () => ({error: "closing_not_ready"})});
    const firstDay = await run('api("ops/closing.history")').catch(error => error);
    assert.equal(firstDay.initialSnapshotPending, true);
    assert.equal(firstDay.message, run("INITIAL_SNAPSHOT_NOTE"));
  } finally {
    Object.assign(sandbox, {fetch, pollNotifications});
    Object.assign(member, before);
    Object.assign(run("state"), saved);
    run("pendingSnapshot(null)");
  }
}
async function checkResidentRenewal() {
  const run = code => vm.runInContext(code, sandbox);
  const {fetch, history, location, window, BroadcastChannel} = sandbox, {title, documentElement} = document;
  residentSession();
  const member = run("hc"), before = {...member};
  const profile = {resident: true, login: "staff@example.invalid", user: member.user,
    read_only: false, personal_viewer: false, staff_admin: true, homecare: true, csrf: "replacement"};
  const paths = [], requests = [];
  let info = profile;
  try {
    document.documentElement = {hidden: false};
    sandbox.window = {removeEventListener: () => {}};
    sandbox.history = {replaceState: (_state, _title, path) => paths.push(path)};
    sandbox.location = {reload: () => paths.push("reloaded")};
    Object.assign(member, {login: profile.login, readOnly: false, personalViewer: false, staffAdmin: true, enabled: true});
    const reply = (status, payload, signal = null) => ({status, ok: status === 200,
      headers: {get: key => key === "X-MCS-Session" ? signal : null}, json: async () => payload});
    sandbox.fetch = async (path, init) => {
      const token = init.headers?.["X-MCS-CSRF"];
      requests.push([path, init.method || "GET", token]);
      if (path.startsWith("api/session?")) return reply(200, info);
      if (token === "replacement") return reply(200, {ok: true});
      return reply(403, {error: "screen_changed"}, "refresh");
    };
    const result = await run('csrfPost("api/hc/patient.update", {}, hc.csrf)');
    assert.equal(result.unknown, false);
    assert.equal(result.data.error, "screen_changed");
    assert.deepEqual(requests, [["api/hc/patient.update", "POST", "synthetic"], ["api/session?", "GET", undefined]]);
    assert.equal(member.csrf, profile.csrf);
    assert.equal((await run('csrfPost("api/hc/patient.update", {}, hc.csrf)')).ok, true);
    requests.length = 0;
    member.csrf = "old";
    await Promise.all([run('workspaceFetch("api/hc/staff")'), run('workspaceFetch("api/generation")')]);
    assert.equal(requests.length, 5);
    assert.equal(requests.filter(([url]) => url === "api/session?").length, 1);
    assert.equal(requests.filter(([, method, token]) => method === "GET" && token === "replacement").length, 2);
    // Another tab's message and a restored page must use the cookie after that event.
    const pending = [], previous = sandbox.fetch;
    let show;
    sandbox.fetch = path => {
      assert.equal(path, "api/session?");
      return new Promise(resolve => pending.push(value => resolve(reply(200, value))));
    };
    sandbox.window.addEventListener = (event, fn) => {if (event === "pageshow") show = fn;};
    sandbox.BroadcastChannel = class {};
    run("watchResidentSession()");
    const old = run("checkResidentSession()");
    const recent = run('sessionChannel.onmessage({data: "registered"})');
    assert.equal(pending.length, 2);
    pending[1]({...profile, csrf: "current"});
    assert.equal(await recent, true, "a hint alone never ends a valid session");
    pending[0]({authenticated: false});
    assert.equal(await old, false);
    assert.equal(member.csrf, "current");
    assert.equal(document.documentElement.hidden, false);
    const earlier = run("checkResidentSession()");
    show({persisted: false});
    assert.equal(pending.length, 3);
    show({persisted: true});
    pending[2](profile);
    assert.equal(await earlier, false);
    const latest = run("checkResidentSession()");
    assert.equal(pending.length, 4, "the old check must not clear the one after restore");
    pending[3]({...profile, csrf: "restored"});
    assert.equal(await latest, true);
    assert.equal(member.csrf, "restored");
    sandbox.fetch = previous;
    member.csrf = "still-old";
    info = {resident: true, user: profile.user, csrf: "incomplete"};
    assert.equal(await run("checkResidentSession()"), false);
    assert.equal(member.csrf, "still-old");
    assert.deepEqual(paths, []);
    for (const change of [{staff_admin: false}, {personal_viewer: true}, {read_only: true}, {homecare: false},
                          {login: "other@example.invalid"}, {user: {staff_id: 2}}]) {
      info = {...profile, ...change};
      run("closingSession = false");
      paths.length = 0;
      document.documentElement.hidden = false;
      assert.equal(await run("checkResidentSession()"), false);
      assert.equal(document.documentElement.hidden, true);
      assert.deepEqual(paths, ["./", "reloaded"]);
      assert.equal(member.csrf, "still-old");
    }
  } finally {
    Object.assign(sandbox, {fetch, history, location, window, BroadcastChannel});
    Object.assign(document, {title, documentElement});
    run("closingSession = false; sessionChannel = null");
    for (const key of Object.keys(member)) if (!(key in before)) delete member[key];
    Object.assign(member, before);
  }
}
async function checkSharedWorkstation() {
  // Each tab owns a separate document. A failed sign-out must still close both patient views.
  const code = fs.readFileSync(process.argv.slice(2).find(path => path.endsWith("resident_session.js")), "utf8");
  const delays = new Map(), writes = [], visited = [];
  let time = 100000, notify;
  function tab() {
    const body = new Element("body"), events = {};
    body.append("合成 投稿");
    const doc = {body, documentElement: new Element("html"), cookie: "__Host-mcs_unlocked=one.proof",
      addEventListener: (name, fn) => {events[name] = fn;}};
    const state = {resident: true, user: {staff_id: 1}, csrf: "synthetic", device: {mode: "shared", session: "one", idle_seconds: 300}};
    const context = vm.createContext({document: doc, hc: state, Date: {now: () => time}, AbortController, el: sandbox.el, URLSearchParams,
      location: {replace: path => visited.push(path)}, history: {replaceState() {}},
      setTimeout: (fn, ms) => {delays.set(fn, ms); return fn;}, clearTimeout: id => delays.delete(id),
      window: {removeEventListener() {}, addEventListener() {}}, guardPageLeave() {},
      BroadcastChannel: class {postMessage(data) {notify?.(data);}},
      leaveEditors: (_root, proceed) => proceed(),
      csrfPost: async (route, body, token) => {
        writes.push([route, body.delay_ms, token]);
        return {ok: true, data: {idle_seconds: 300 - body.delay_ms / 1000}};
      },
      csrfPostRaw: async (route, body, token, options) => {
        assert.equal(doc.documentElement.hidden, true);
        assert.match(doc.cookie, /Max-Age=0/);
        writes.push([route, options.keepalive, token]);
        return {ok: false, unknown: true};
      }});
    vm.runInContext(code, context);
    context.installDeviceButton = () => {};
    context.watchResidentSession();
    return {doc, events, context, channel: vm.runInContext("sessionChannel", context)};
  }
  {
    // The lock warning shows a countdown to the eye but speaks only twice: at 30 and at 10 seconds.
    const warned = tab(), start = time;
    time = start + 275000;
    warned.context.updateSharedWarn();
    const banner = warned.doc.body.children[0];
    assert.equal(banner.className, "shared-idle-warning");
    assert.equal(banner.hidden, false);
    const [text, count, voice] = banner.children;
    assert.match(text.textContent, /まもなく画面をロックします。続けるには画面に触れてください/);
    assert.equal(count.textContent, "あと25秒");
    assert.equal(count.getAttribute("aria-hidden"), "true");
    assert.match(voice.textContent, /まもなく画面をロック/);
    voice.textContent = "heard";
    for (const remain of [24000, 15000, 11000]) {
      time = start + 300000 - remain;
      warned.context.updateSharedWarn();
      assert.equal(voice.textContent, "heard", "the countdown itself is not announced");
    }
    assert.equal(count.textContent, "あと11秒");
    time = start + 291000;
    warned.context.updateSharedWarn();
    assert.match(voice.textContent, /あと10秒で画面をロック/);
    voice.textContent = "heard";
    time = start + 295000;
    warned.context.updateSharedWarn();
    assert.equal(voice.textContent, "heard");
    warned.context.stopSharedClock();
    assert.equal(banner.hidden, true);
    time = start;
  }
  const other = tab(), active = tab();
  notify = data => other.channel.onmessage({data});
  assert.equal(delays.get(active.context.verifySharedScreen), 300000);
  active.events.click({isTrusted: false});
  assert.deepEqual(writes, [], "a synthetic event cannot extend the login");
  active.events.pointerdown({isTrusted: true});
  await new Promise(resolve => setImmediate(resolve));
  time += 1000;
  active.events.keydown({isTrusted: true});
  const delayed = [...delays].find(([_fn, delay]) => delay === 9000);
  assert.ok(delayed, "a burst should produce one delayed confirmation");
  time += 9000;
  await delayed[0]();
  assert.deepEqual(writes, [["api/hc/session.activity", 0, "synthetic"], ["api/hc/session.activity", 9000, "synthetic"]]);
  assert.equal(delays.get(active.context.verifySharedScreen), 291000);
  active.doc.hidden = true;
  active.events.visibilitychange();
  assert.equal(active.doc.documentElement.hidden, true);
  active.events.click({isTrusted: true});
  assert.equal(writes.length, 2);
  active.doc.hidden = false;
  active.context.api = async () => ({...active.context.hc, login: "shared", read_only: false,
    staff_admin: false, personal_viewer: false, homecare: true, csrf: "renewed"});
  Object.assign(active.context.hc, {login: "shared", readOnly: false, staffAdmin: false, personalViewer: false, enabled: true});
  await active.events.visibilitychange();
  assert.equal(active.doc.documentElement.hidden, false);
  const fresh = active.context.api;
  let stale;
  active.context.api = () => new Promise(resolve => {stale = resolve;});
  const oldVerification = active.context.verifySharedScreen();
  active.context.api = fresh;
  await active.context.verifySharedScreen();
  stale({authenticated: false});
  await oldVerification;
  assert.equal(active.doc.documentElement.hidden, false, "a stale failure must not hide the verified session");
  assert.equal(active.doc.cookie, "__Host-mcs_unlocked=one.proof");
  assert.deepEqual(visited, []);
  await active.context.switchStaff();
  assert.deepEqual(writes.at(-1), ["api/hc/session.signout", true, "renewed"]);
  assert.deepEqual(visited, ["./enroll#expired", "./enroll#signed-out"]);
  for (const view of [active, other]) {
    assert.equal(view.doc.documentElement.hidden, true);
    assert.equal(view.doc.body.children.length, 0);
  }
  const restored = tab();
  restored.doc.cookie = "__Host-mcs_unlocked=two.other";
  restored.context.api = async () => ({authenticated: false, resident: true});
  await restored.context.verifySharedScreen();
  assert.equal(restored.doc.body.children.length, 0);
  assert.equal(restored.doc.cookie, "__Host-mcs_unlocked=two.other", "a stale page cannot lock the next user");
  // An update restart or a stalled reply is not a sign-out: stay hidden, keep the unlock value and ask again.
  const stalled = tab();
  stalled.doc.title = "合成 | ケアボード";
  stalled.context.api = (_kind, _args, {signal}) => new Promise((_resolve, reject) => {
    signal.addEventListener("abort", () => reject(Error("session timeout")));
  });
  visited.length = 0;
  const verification = stalled.context.verifySharedScreen();
  assert.equal(stalled.doc.documentElement.hidden, true);
  const timeout = [...delays].find(([_fn, delay]) => delay === 10000);
  assert.ok(timeout, "a stalled shared screen check must have a deadline");
  timeout[0]();
  await verification;
  assert.equal(stalled.doc.cookie, "__Host-mcs_unlocked=one.proof", "no answer must not erase the unlock value");
  assert.equal(stalled.doc.documentElement.hidden, true);
  assert.equal(stalled.doc.body.children.length, 1);
  // Body (the patient content) stays hidden; only a note outside body, without any patient text, is shown.
  const waitRoot = stalled.doc.documentElement;
  assert.equal(waitRoot.classList.contains("connection-waiting"), true);
  const waitNote = waitRoot.children.find(node => node.className === "connection-wait");
  assert.ok(waitNote, "the waiting shared PC tells the operator what is happening");
  assert.match(content(waitNote), /サーバーとの接続を待っています。つながると自動で戻ります/);
  assert.match(content(waitNote), /事業所のネットワークを確認/);
  assert.doesNotMatch(content(waitNote), /合成/);
  assert.equal(stalled.doc.title, "接続を待っています | ケアボード");
  assert.deepEqual(visited, []);
  assert.equal(delays.get(stalled.context.verifySharedScreen), 5000, "the hidden screen asks again by itself");
  stalled.context.api = async () => {throw Error("offline");};
  await stalled.context.verifySharedScreen();
  assert.equal(stalled.doc.cookie, "__Host-mcs_unlocked=one.proof");
  assert.equal(delays.get(stalled.context.verifySharedScreen), 5000);
  Object.assign(stalled.context.hc, {login: "shared", readOnly: false, staffAdmin: false, personalViewer: false, enabled: true});
  stalled.context.api = async () => ({...stalled.context.hc, login: "shared", read_only: false,
    staff_admin: false, personal_viewer: false, homecare: true, csrf: "after-restart"});
  await stalled.context.verifySharedScreen();
  assert.equal(stalled.doc.documentElement.hidden, false, "a valid login reappears after the restart");
  assert.equal(waitRoot.classList.contains("connection-waiting"), false);
  assert.equal(waitRoot.children.length, 0);
  assert.equal(stalled.doc.title, "合成 | ケアボード");
  assert.equal(stalled.context.hc.csrf, "after-restart");
  assert.equal(delays.get(stalled.context.verifySharedScreen), 300000);
  // If the outage lasts past the shared-PC idle deadline, the browser lock cannot wait for the server:
  // the unlock value and the rendered patient document are discarded locally.
  const offlineExpired = tab();
  time += 300001;
  offlineExpired.context.api = async () => {throw Error("offline");};
  await offlineExpired.context.verifySharedScreen();
  assert.match(offlineExpired.doc.cookie, /Max-Age=0/);
  assert.equal(offlineExpired.doc.body.children.length, 0, "the previous member's document is discarded");
  assert.equal(offlineExpired.doc.documentElement.classList.contains("connection-waiting"), true);
  const lockedNote = offlineExpired.doc.documentElement.children.find(node => node.className === "connection-wait");
  assert.match(content(lockedNote), /画面をロックしました/);
  assert.match(content(lockedNote), /もう一度ログイン/);
  assert.doesNotMatch(content(lockedNote), /合成/);
  assert.equal(offlineExpired.doc.title, "画面をロックしました | ケアボード");
  // Only the server's answer that the login ended erases the unlock value before that deadline.
  const ended = tab();
  ended.context.api = async () => {throw Error("offline");};
  await ended.context.verifySharedScreen();
  assert.equal(ended.doc.cookie, "__Host-mcs_unlocked=one.proof");
  assert.equal(ended.doc.documentElement.classList.contains("connection-waiting"), true);
  ended.context.api = async () => ({authenticated: false, resident: true});
  await ended.context.verifySharedScreen();
  assert.match(ended.doc.cookie, /Max-Age=0/);
  assert.equal(ended.doc.documentElement.classList.contains("connection-waiting"), false);
  assert.equal(ended.doc.documentElement.children.length, 0);
  assert.equal(ended.doc.body.children.length, 0);
  assert.deepEqual(visited, ["./enroll#expired"]);
  {
    // An expired screen hands its position (screen keys only, no free text) and its member to the sign-in page.
    const kept = tab();
    kept.context.location.hash = "#screen=patients&patient=12&station=合成の地名&scope=unit:3&patient=13";
    kept.context.api = async () => ({authenticated: false, resident: true});
    visited.length = 0;
    await kept.context.verifySharedScreen();
    assert.deepEqual(visited, ["./enroll#expired&back=" + encodeURIComponent("#screen=patients&patient=12&scope=unit%3A3") + "&staff=1"]);
    const left = tab();
    left.context.location.hash = "#screen=patients&patient=12";
    visited.length = 0;
    await left.context.switchStaff();
    assert.deepEqual(visited, ["./enroll#signed-out"], "a staff switch starts the next member from the first screen");
    visited.length = 0;
  }
  // The server answered, even without X-MCS-Session or with a reply that is not JSON: lock as before, after an
  // earlier unanswered check too. Only a proxy's 502/504 while the board is stopped, or the board's 503 while
  // its ledger is briefly unavailable, counts as no answer.
  const answers = [Object.assign(Error("refused"), {code: "login_not_allowed", status: 403}),
                   Object.assign(Error("not JSON"), {status: 200}), Object.assign(Error("not JSON"), {status: 500})];
  for (const answer of answers) {
    const refused = tab();
    visited.length = 0;
    for (const status of [502, 503]) {
      refused.context.api = async () => {throw Object.assign(Error("unavailable"), {status});};
      await refused.context.verifySharedScreen();
      assert.equal(refused.doc.cookie, "__Host-mcs_unlocked=one.proof", `a ${status} does not end the session`);
      assert.equal(delays.get(refused.context.verifySharedScreen), 5000);
      assert.deepEqual(visited, []);
    }
    refused.context.api = async () => {throw answer;};
    await refused.context.verifySharedScreen();
    assert.match(refused.doc.cookie, /Max-Age=0/, answer.message);
    assert.equal(refused.doc.body.children.length, 0, answer.message);
    assert.deepEqual(visited, ["./enroll#expired"], answer.message);
  }
  // api() marks an error the server answered with its status; a lost connection carries none.
  const savedFetch = sandbox.fetch;
  try {
    for (const [answer, status, code] of [
      [{ok: false, status: 403, headers: {get: () => null}, json: async () => ({error: "login_not_allowed"})}, 403, "login_not_allowed"],
      [{ok: true, status: 200, headers: {get: () => null}, json: async () => {throw new SyntaxError("not JSON");}}, 200, undefined],
      // A body cut off mid-read is a lost connection: no status, so a shared PC keeps waiting instead of locking.
      [{ok: true, status: 200, headers: {get: () => null}, json: async () => {throw new TypeError("network error");}}, undefined, "connection_failed"]]) {
      sandbox.fetch = async () => answer;
      const error = await vm.runInContext('api("session")', sandbox).then(() => null, failure => failure);
      assert.deepEqual([error?.status, error?.code], [status, code]);
    }
    sandbox.fetch = async () => ({ok: true, status: 200, headers: {get: () => null},
                                  json: async () => {throw new DOMException("aborted", "AbortError");}});
    const cut = await vm.runInContext('api("session")', sandbox).then(() => null, failure => failure);
    assert.deepEqual([cut?.name, cut?.status], ["AbortError", undefined], "a cancelled body is not an answer");
  } finally {sandbox.fetch = savedFetch;}

  // Slow replies may span several input bursts. Send only the last real input, with its age.
  for (const outcome of ["active", "hidden", "idle"]) {
    const slow = tab(), ages = [];
    let finish;
    slow.context.csrfPost = async (_route, body) => {
      ages.push(body.delay_ms);
      if (ages.length === 1) await new Promise(resolve => {finish = resolve;});
      return {ok: true, data: {idle_seconds: 300 - body.delay_ms / 1000}};
    };
    slow.events.pointerdown({isTrusted: true});
    time += 230000;
    if (outcome !== "idle") slow.events.keydown({isTrusted: true});
    time += 9000;
    if (outcome !== "idle") slow.events.click({isTrusted: true});
    if (outcome === "hidden") {
      slow.doc.hidden = true;
      slow.events.visibilitychange();
    }
    assert.deepEqual(ages, [0], "activity requests must not overlap");
    time += 6000;
    finish();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(ages, outcome === "active" ? [0, 6000] : [0], outcome);
    assert.equal(delays.get(slow.context.verifySharedScreen), outcome === "active" ? 294000 : 55000);
  }
}
async function checkSignOutRecovery() {
  residentSession();
  const saved = {fetch: sandbox.fetch, reviewAction: sandbox.reviewAction,
    checkResidentSession: sandbox.checkResidentSession, closeResidentScreen: sandbox.closeResidentScreen};
  const button = document.createElement("button"), visits = [];
  let allow = 2;
  try {
    sandbox.reviewAction = async review => {visits.push(review.accept); return allow-- > 0;};
    sandbox.checkResidentSession = async () => {visits.push("checked"); return true;};
    sandbox.closeResidentScreen = reason => visits.push(reason);
    const signOut = () => sandbox.signOut({currentTarget: button});
    // A success-shaped reply alone must not lock or repeat an operation on a shared device.
    for (const data of [{ok: true}, {revoked: false}, null]) {
      visits.length = 0; allow = 2;
      sandbox.fetch = async () => {
        visits.push("sent");
        if (!data) throw new Error("offline");
        return {ok: true, status: 200, json: async () => data};
      };
      await signOut();
      assert.deepEqual(visits, ["ログアウト", "sent", "状態を確認", "checked", "ログアウト"]);
      assert.equal(button.disabled, false);
    }
    visits.length = 0; allow = 1;
    sandbox.fetch = async () => {visits.push("sent"); return {ok: true, status: 200, json: async () => ({revoked: true})};};
    await signOut();
    assert.deepEqual(visits, ["ログアウト", "sent", "signed-out"]);
  } finally {Object.assign(sandbox, saved);}
}
// An update restart: one band that waits and retries, a re-read once the server answers, and a reload offer for a newer build.
async function checkConnectionBand() {
  const run = code => vm.runInContext(code, sandbox);
  const saved = {fetch: sandbox.fetch, restoreScreenFromHash: sandbox.restoreScreenFromHash, readingSnapshot: sandbox.readingSnapshot,
    hasEditors: sandbox.hasEditors, leaveEditors: sandbox.leaveEditors, location: sandbox.location};
  const residentBefore = run("hc.resident"), mode = document.body.dataset.mode, rereads = [], reloads = [];
  const band = () => document.getElementById("connection-band");
  const session = build => async () => ({ok: true, status: 200, json: async () => ({authenticated: true, resident: false, build})});
  try {
    run("hc.resident = false; Object.assign(connection, {lost: false, missedRead: false, timer: null, build: null, newer: false, timeouts: 0})");
    timers.splice(0);
    document.body.dataset.mode = "patients";
    band().hidden = true;
    sandbox.restoreScreenFromHash = async () => {rereads.push("screen");};
    sandbox.readingSnapshot = () => false;
    sandbox.hasEditors = () => false;
    sandbox.location = {reload: () => reloads.push("reload")};
    sandbox.fetch = session("b1");
    await run('api("session")');
    assert.equal(band().hidden, true, "a healthy connection shows no band");
    sandbox.fetch = async () => {throw Object.assign(new Error("synthetic timeout"), {name: "TimeoutError"});};
    await assert.rejects(run('api("timeline")'), error => error?.name === "TimeoutError");
    assert.equal(band().hidden, true, "one bounded read timeout is not a stopped server");
    await assert.rejects(run("generationProbe()"), /generation_unavailable/);
    assert.equal(band().hidden, false, "repeated timeouts mean the connection is waiting");
    assert.match(content(band()), /接続を待っています/);
    run("Object.assign(connection, {lost: false, missedRead: false, timer: null, build: null, newer: false, timeouts: 0})");
    timers.splice(0);
    band().hidden = true;
    sandbox.fetch = async () => {throw new TypeError("Failed to fetch");};
    await assert.rejects(run('api("timeline")'));
    await assert.rejects(run('api("counts")'));
    assert.equal(band().hidden, false);
    assert.match(content(band()), /接続を待っています/);
    assert.deepEqual(buttonTexts(band()), ["今すぐ再試行"]);
    assert.equal(timers.length, 1, "one retry timer for any number of failed reads");
    await runTimers();
    assert.equal(timers.length, 1, "still away: try again later");
    sandbox.fetch = session("b1");
    await runTimers();
    assert.deepEqual(rereads, []);
    await runTimers();
    assert.deepEqual(rereads, ["screen"], "the failed reads are repeated once the server answers");
    assert.equal(band().hidden, true);
    // An offline browser is named, and the operator can ask at once instead of waiting for the timer.
    const savedNavigator = sandbox.navigator;
    try {
      sandbox.navigator = {onLine: false};
      sandbox.fetch = async () => {throw new TypeError("Failed to fetch");};
      await assert.rejects(run('api("timeline")'));
      assert.match(content(band()), /この端末がオフラインです。電波やWi-Fiを確認してください/);
      const retry = band().children.find(child => child.tagName === "button");
      assert.equal(retry.textContent, "今すぐ再試行");
      const attempt = retry.onclick();
      assert.equal(retry.disabled, true, "one retry at a time");
      await attempt;
      assert.match(content(band()), /オフライン/, "still away: the band stays and offers the retry again");
      sandbox.navigator = {onLine: true};
      sandbox.fetch = session("b1");
      await band().children.find(child => child.tagName === "button").onclick();
      await runTimers();
      assert.equal(band().hidden, true, "a retry that reaches the server needs no timer");
      assert.deepEqual(rereads, ["screen", "screen"]);
      rereads.splice(1);
    } finally {
      if (savedNavigator) sandbox.navigator = savedNavigator; else delete sandbox.navigator;
    }
    // An open entry is never re-read behind the operator's back.
    sandbox.hasEditors = () => true;
    sandbox.fetch = async () => {throw new TypeError("Failed to fetch");};
    await assert.rejects(run('api("timeline")'));
    sandbox.fetch = session("b1");
    await runTimers();
    await runTimers();
    assert.deepEqual(rereads, ["screen"]);
    assert.match(content(band()), /接続が戻りました。入力中の内容はそのまま残しています。/);
    assert.deepEqual(buttonTexts(band()), ["もう一度読み込む"]);
    // A newer build only offers a reload, through the unsaved-input guard.
    sandbox.fetch = session("b2");
    await run('api("session")');
    assert.match(content(band()), /新しい版に更新されました。「再読み込み」を押すと/);
    assert.deepEqual(buttonTexts(band()), ["再読み込み"]);
    assert.deepEqual(reloads, [], "never reload by itself");
    let guarded = 0;
    sandbox.leaveEditors = async (_root, proceed, options) => {guarded++; assert.equal(options.reloading, true); return proceed();};
    await band().children.find(child => child.tagName === "button").onclick();
    assert.equal(guarded, 1);
    assert.deepEqual(reloads, ["reload"]);
    sandbox.fetch = async () => {throw new TypeError("Failed to fetch");};
    await assert.rejects(run('api("timeline")'));
    assert.match(content(band()), /新しい版/, "the reload offer stays while the server is away again");
  } finally {
    Object.assign(sandbox, saved);
    run(`hc.resident = ${residentBefore}; Object.assign(connection, {lost: false, missedRead: false, timer: null, build: null, newer: false, timeouts: 0})`);
    timers.splice(0);
    document.body.dataset.mode = mode;
    band().hidden = true;
  }
}
async function checkLocalStampControls() {
  const run = code => vm.runInContext(code, sandbox);
  residentSession();
  const post = {project_id: 101, message_id: 5, body_state: "full"};
  const controls = self => run("localStampControls")({...post, stamps: {state: "observed", self}}).querySelector(".stamp-controls");
  assert.match(content(run("localStampControls")({...post, stamps: {state: "not_fetched"}})), /取得後に送信できます/);
  // The snapshot names one's own stamp by its emoji: that kind is not offered again, and it can be taken back.
  const viewed = buttonTexts(controls("👀"));
  assert.ok(viewed.includes("取り消し"), "own 見ました can be cancelled");
  assert.ok(!viewed.includes("見ました"), "own 見ました is not offered again");
  assert.deepEqual(buttonTexts(controls("")), ["見ました", "承知", "感謝", "いいね", "完了"]);
  assert.deepEqual(buttonTexts(controls(null)), ["見ました", "承知", "感謝", "いいね", "完了"]);
  assert.ok(buttonTexts(controls("❔")).includes("取り消し"), "an own stamp of a kind this page does not know can still be cancelled");
}
async function checkLocalStampSend() {
  const run = code => vm.runInContext(code, sandbox);
  residentSession();
  const previousReview = sandbox.reviewAction, previousApi = sandbox.api;
  run('state.project = 101; state.openPatient = {project_id: 101, heading: "合成 花子"}');
  sandbox.reviewAction = async ({fields}) => {
    assert.match(fields[0][1], /合成 花子.*MCS ID 101/);
    assert.equal(fields[1][0], "投稿 5");
    return "合成の理由";
  };
  sandbox.api = realApi;
  const row = {project_id: 101, message_id: 5, body_state: "full", stamps: {state: "observed", self: ""}};
  const statusOf = box => box.children.filter(child => child.className === "stamp-status");
  // Accepted: queued, the button stays pressed, and the poll reports the outcome.
  let box = run("localStampControls")(row), press = button(box, "見ました"), posted;
  sandbox.fetch = async (route, options) => {
    if (route === "api/hc/stamp") {posted = JSON.parse(options.body); return reply({command_id: "11111111-1111-4111-8111-111111111111", state: "queued"});}
    return reply({state: "rejected", error: "stamp_own_changed"});
  };
  await press.onclick(); await settle();
  assert.deepEqual([posted.op, posted.reaction_type, posted.reason], ["add", "viewed", "合成の理由"]);
  assert.equal(press.disabled, true, "an accepted stamp is not sent twice from the same button");
  assert.match(statusOf(box)[0].textContent, /拒否/);
  assert.doesNotMatch(statusOf(box)[0].textContent, /stamp_own_changed/, "staff read words, not error codes");
  assert.equal(button(run("localStampControls")(row), "承知").disabled, true, "a second view of this post shares the lock");
  // Lost answer: the stamp may have been queued, so it is 結果不明 and the button stays pressed.
  for (const lost of lostAnswers()) {
    run("stampAttempts.clear()");
    box = run("localStampControls")(row); press = button(box, "承知");
    sandbox.fetch = lost;
    await press.onclick();
    assert.match(statusOf(box)[0].textContent, /結果不明/);
    assert.equal(press.disabled, true);
    assert.equal(button(run("localStampControls")(row), "完了").disabled, true);
  }
  run("stampAttempts.clear()");
  // A refusal the server answered is definite: the button comes back, and a second refusal replaces the note.
  box = run("localStampControls")(row); press = button(box, "感謝");
  sandbox.fetch = async () => reply({error: "stamp_own_changed"}, false);
  await press.onclick(); await press.onclick();
  assert.equal(statusOf(box).length, 1, "refusals do not stack notes");
  assert.match(statusOf(box)[0].textContent, /自分のスタンプの状態が変わっています/);
  assert.equal(press.disabled, false);
  for (const [check, detail] of [["unverified", "本人IDを取得できません"], ["mismatch", "設定と異なります"],
                                  [undefined, "照合できませんでした"]]) {
    run("stampAttempts.clear()");
    box = run("localStampControls")(row);
    sandbox.fetch = async route => route === "api/hc/stamp"
      ? reply({command_id: "11111111-1111-4111-8111-111111111111"})
      : reply({state: "rejected", error: "stamp_account_mismatch", stamp_account_check: check});
    await button(box, "承知").onclick(); await settle();
    assert.ok(statusOf(box)[0].textContent.includes(detail));
  }
  run("stampAttempts.clear()");
  // 取り消し sends a cancel without a kind; the poll reports a confirmed send, and says when it stops following.
  box = run("localStampControls")({...row, stamps: {state: "observed", self: "👀"}}); press = button(box, "取り消し");
  let states = ["queued", "confirmed"];
  sandbox.fetch = async (route, options) => route === "api/hc/stamp"
    ? (posted = JSON.parse(options.body), reply({command_id: "11111111-1111-4111-8111-111111111111"}))
    : reply({state: states.shift()});
  await press.onclick(); await settle();
  assert.equal(posted.op, "cancel"); assert.equal("reaction_type" in posted, false);
  await runTimers();
  assert.equal(statusOf(box)[0].textContent, "送信確認済み");
  run("stampAttempts.clear()");
  box = run("localStampControls")(row); press = button(box, "いいね");
  states = [];
  await press.onclick(); await settle();
  for (let i = 0; i < 10 && timers.length; i++) await runTimers();
  assert.match(statusOf(box)[0].textContent, /結果不明（この送信結果の確認は終了しました/);
  run("stampAttempts.clear()");
  sandbox.reviewAction = previousReview;
  sandbox.api = previousApi;
}
function requestForm() {
  const view = document.getElementById("panel-view"), form = view.querySelector("form");
  const [title, reason] = form.querySelectorAll("textarea"), submit = form.querySelector("button");
  return {form, title, reason, submit, outcome: form.querySelector(".request-outcome"),
    send: async () => {form.onsubmit({preventDefault() {}}); await settle();}};
}
async function checkFeedbackConfirmNamesItsNotification() {
  // A notification's dismissal or error report is confirmed with the notification it was built from;
  // the task and off-MCS confirms keep their exact body.
  residentSession();
  const payload = {cmd: "ops.signal_dismiss", command_id: "44444444-4444-4444-8444-444444444444"};
  const calls = [];
  sandbox.fetch = async (route, options) => {
    calls.push([route, options?.body && JSON.parse(options.body)]);
    if (route.endsWith(".preview")) return reply({payload, payload_hash: "d".repeat(64)});
    return reply({receipt: {command_id: payload.command_id, payload_hash: "d".repeat(64), outcome: "queued"}});
  };
  sandbox.__body = {notification_id: 7, operation: "dismiss", signal_key: "synthetic-key"};
  await vm.runInContext('runOpsCommand("notification-retire", __body, null, async () => ({outcome: "applied"}))', sandbox);
  await vm.runInContext('runOpsCommand("external", __body, null, async () => ({outcome: "applied"}))', sandbox);
  delete sandbox.__body;
  assert.deepEqual(calls.filter(([route]) => route.endsWith(".confirm")), [
    ["api/ops/notification-retire.confirm", {notification_id: 7, payload, payload_hash: "d".repeat(64)}],
    ["api/ops/external.confirm", {payload, payload_hash: "d".repeat(64)}]]);
}
async function checkRequestCreate() {
  const run = code => vm.runInContext(code, sandbox);
  residentSession();
  run('state.project = 101; state.openPatient = {project_id: 101, heading: "合成 花子"}');
  const payload = {cmd: "request.create", command_id: "22222222-2222-4222-8222-222222222222",
    project_id: 101, source_message_id: 5, title: "合成の依頼", reason: "合成の理由"};
  let calls = [], confirmAnswer, dialog = "";
  const previousReview = sandbox.reviewAction;
  sandbox.reviewAction = async ({fields}) => {dialog = fields.map(([label, value]) => label + ": " + value).join("\n"); return true;};
  sandbox.fetch = async (route, options) => {
    calls.push([route, options?.body && JSON.parse(options.body)]);
    if (route === "api/ops/request.preview") return reply({payload, payload_hash: "a".repeat(64)});
    if (route === "api/ops/request.confirm") return confirmAnswer();
    return reply({receipt: {outcome: "not_processed"}});
  };
  run('requestFormPanel({mode: "create", project: 101, sourceMessageId: 5})');
  let page = requestForm();
  page.title.value = "合成の依頼"; page.reason.value = "合成の理由";
  // A stale preview has no path to a dialog. Its form was replaced before it arrived.
  let finish;
  const normalFetch = sandbox.fetch;
  sandbox.fetch = async () => new Promise(resolve => {finish = resolve;});
  const late = page.send();
  assert.equal(page.title.disabled, true, "preview keeps displayed and sent values together");
  run("shell.main()");
  finish(reply({payload, payload_hash: "a".repeat(64)})); await late;
  assert.equal(dialog, "");
  sandbox.fetch = normalFetch;
  // The confirm answer is lost: the outcome is unknown, never "not sent", and only the same payload may go again.
  for (const lost of lostAnswers().slice(1)) {
    run('requestFormPanel({mode: "create", project: 101, sourceMessageId: 5})');
    const other = requestForm(); other.title.value = "合成の依頼"; other.reason.value = "合成の理由";
    confirmAnswer = lost;
    await other.send();
    assert.match(other.outcome.textContent, /結果不明/); assert.equal(other.title.disabled, true);
    const check = button(other.form, "処理結果を確認");
    assert.equal(check.hidden, false);
    const previousApi = sandbox.api, before = calls.length;
    sandbox.api = async (kind, data) => {
      assert.equal(kind, "ops/receipt");
      assert.equal(data.command_id, payload.command_id);
      assert.equal(data.payload_hash, "a".repeat(64));
      return {receipt: {outcome: "applied"}};
    };
    await check.onclick();
    sandbox.api = previousApi;
    assert.match(other.outcome.textContent, /適用されました/);
    assert.equal(check.hidden, true); assert.equal(other.submit.disabled, true);
    assert.equal(calls.length, before, "reading a receipt never submits or confirms again");
  }
  run('requestFormPanel({mode: "create", project: 101, sourceMessageId: 5})');
  page = requestForm(); page.title.value = "合成の依頼"; page.reason.value = "合成の理由";
  confirmAnswer = async () => {throw new TypeError("Failed to fetch");};
  await page.send();
  assert.match(dialog, /MCS ID 101[\s\S]*起点の投稿: 5[\s\S]*担当: 未定[\s\S]*期限: 未設定[\s\S]*理由: 合成の理由/);
  assert.match(dialog, /合成 花子/, "the confirmation names the patient");
  assert.doesNotMatch(page.outcome.textContent, /送信できませんでした/);
  assert.match(page.outcome.textContent, /結果不明/);
  assert.equal(page.title.disabled, true, "the unconfirmed request is not edited into another one");
  assert.equal(page.submit.disabled, false);
  // A refused resend (a busy server, a changed session) settles nothing: the same payload may go again.
  for (const refused of [async () => reply({error: "access_log_unavailable"}, false, 503), async () => ({ok: false, status: 403, json: async () => {throw new SyntaxError("not JSON");}})]) {
    confirmAnswer = refused;
    await page.send();
    assert.match(page.outcome.textContent, /結果不明/);
    assert.equal(page.submit.disabled, false, "a resend of the same command id stays possible");
    assert.equal(page.title.disabled, true);
  }
  calls = [];
  confirmAnswer = async () => reply({receipt: {command_id: payload.command_id, payload_hash: "a".repeat(64), outcome: "queued"}});
  await page.send();
  assert.deepEqual(calls.map(([route]) => route).filter(route => route.includes("preview")), [], "a resend is not a new preview (a new command id)");
  assert.deepEqual(calls.find(([route]) => route === "api/ops/request.confirm")[1], {payload, payload_hash: "a".repeat(64)});
  assert.match(page.outcome.textContent, /受理/);
  assert.equal(page.submit.disabled, true, "a queued request is not sent twice");
  // A 200 whose enqueue durability is unknown is not 受理, and its last answer never becomes 受理（処理待ち）.
  run('requestFormPanel({mode: "create", project: 101, sourceMessageId: 5})');
  page = requestForm(); page.title.value = "合成の依頼"; page.reason.value = "合成の理由";
  confirmAnswer = async () => reply({receipt: {command_id: payload.command_id, payload_hash: "a".repeat(64), outcome: "unknown", error: "queue_durability_unknown"}});
  await page.send();
  assert.match(page.outcome.textContent, /結果不明/);
  assert.doesNotMatch(page.outcome.textContent, /受理/);
  for (let i = 0; i < 80 && timers.length; i++) await runTimers();
  assert.doesNotMatch(page.outcome.textContent, /受理/);
  // A refusal the server answered is definite and the form stays editable.
  run('requestFormPanel({mode: "create", project: 101, sourceMessageId: 5})');
  page = requestForm(); page.title.value = "合成の依頼"; page.reason.value = "合成の理由";
  confirmAnswer = async () => reply({error: "source_changed"}, false);
  await page.send();
  assert.match(page.outcome.textContent, /起点の投稿が変わっています/);
  assert.ok(!page.title.disabled); assert.equal(page.submit.disabled, false);
  // So is the gate's bare 403 (no JSON): the feature is unavailable, nothing was queued.
  confirmAnswer = async () => ({ok: false, status: 403, json: async () => {throw new SyntaxError("not JSON");}});
  await page.send();
  assert.match(page.outcome.textContent, /依頼の操作は今は使えません/);
  assert.ok(!page.title.disabled); assert.equal(page.submit.disabled, false);
  sandbox.reviewAction = previousReview;
}
async function checkRequestUpdateAndReceipt() {
  const run = code => vm.runInContext(code, sandbox);
  residentSession();
  run('state.project = 101; state.openPatient = {project_id: 101, heading: "合成 花子"}');
  const item = {request_id: 7, title: "合成の依頼", status: "open", revision: 3, current_source_hash: "b".repeat(64), assignee: null, due_date: null};
  sandbox.item = item;
  let dialog = "", receipts = [];
  const previousReview = sandbox.reviewAction;
  sandbox.reviewAction = async ({fields}) => {dialog = fields.map(([label, value]) => label + ": " + value).join("\n"); return true;};
  sandbox.fetch = async (route, options) => {
    const body = options?.body && JSON.parse(options.body);
    if (route === "api/ops/request.preview") return reply({payload: {cmd: "request.update", project_id: 101, request_id: 7, reason: body.reason, command_id: "33333333-3333-4333-8333-333333333333", patch: body.patch}, payload_hash: "c".repeat(64)});
    if (route === "api/ops/request.confirm") return reply({receipt: {command_id: "33333333-3333-4333-8333-333333333333", payload_hash: "c".repeat(64), outcome: "queued"}});
    const next = receipts.shift();
    if (next instanceof Error) throw next;
    return reply({receipt: next});
  };
  run('requestFormPanel({mode: "edit", project: 101, item})');
  let page = requestForm(); page.reason.value = "合成の理由";
  await page.send();
  assert.equal(page.outcome.textContent, "変更がありません。");
  const status = page.form.querySelector("select");
  status.value = "done";
  // The receipt poll keeps going through a slow or failed lookup until the runner answers.
  receipts = [{outcome: "not_processed"}, new TypeError("Failed to fetch"), {outcome: "result_unavailable"}, {outcome: "applied"}];
  await page.send();
  assert.match(dialog, /合成 花子/); assert.match(dialog, /状態: 受け入れ待ち → 完了/);
  for (let i = 0; i < 5 && timers.length; i++) await runTimers();
  assert.match(page.outcome.textContent, /適用されました/);
  // A refusal recorded by the runner is worded for staff.
  run('requestFormPanel({mode: "edit", project: 101, item})');
  page = requestForm(); page.reason.value = "合成の理由"; page.form.querySelector("select").value = "done";
  receipts = [{outcome: "rejected", error: "revision_conflict"}];
  await page.send();
  assert.match(page.outcome.textContent, /他の人が先に更新しています/);
  assert.doesNotMatch(page.outcome.textContent, /revision_conflict/);
  sandbox.reviewAction = previousReview;
}
async function checkRequestListFollowsPatient() {
  const run = code => vm.runInContext(code, sandbox), view = document.getElementById("panel-view");
  residentSession();
  run('state.project = 101');
  const answers = [];
  sandbox.fetch = () => new Promise(resolve => answers.push(resolve));
  sandbox.api = kind => kind === "requests" ? new Promise(resolve => answers.push(response => resolve(response.json()))) : new Promise(() => {});
  const old = run("openRequestsPanel")(101);
  run("selectPatient")({project_id: 102, heading: "合成 太郎", message_count: 1, fetch_state: "complete"});
  answers.shift()(reply({items: [{request_id: 1, title: "前の患者の合成依頼", status: "open", revision: 1, updated_at: 1793491200}]}));
  await old;
  assert.doesNotMatch(content(view), /前の患者の合成依頼/);
  // Beyond one page the list says so and loads the rest on demand.
  run('state.project = 101');
  const shown = run("openRequestsPanel")(101);
  answers.shift()(reply({items: [{request_id: 2, title: "合成依頼A", status: "open", revision: 1, updated_at: 1793491200}], next_cursor: "page2"}));
  await shown;
  const more = button(view, "さらに表示");
  assert.ok(more, "a list with more pages offers the rest");
  const loading = more.onclick();
  assert.equal(document.activeElement, more);
  assert.equal(more.getAttribute("aria-busy"), "true");
  await more.onclick();
  assert.equal(answers.length, 1, "ignore repeated activation while this page is in flight");
  const firstEdit = button(view, "編集");
  firstEdit.focus();
  answers.shift()(reply({items: [{request_id: 3, title: "合成依頼B", status: "open", revision: 1, updated_at: 1793491200}], next_cursor: "page3"}));
  await loading;
  assert.match(content(view), /合成依頼A[\s\S]*合成依頼B/);
  assert.equal(document.activeElement, firstEdit, "a late result must not steal focus from an earlier request");
  assert.equal(more.getAttribute("aria-disabled"), null);
  const last = more.onclick();
  answers.shift()(reply({items: [{request_id: 4, title: "合成依頼C", status: "open", revision: 1, updated_at: 1793491200}], next_cursor: null}));
  await last;
  assert.equal(button(view, "さらに表示"), null);
  assert.equal(document.activeElement.tagName, "article");
  assert.match(content(document.activeElement), /合成依頼C/);
  const another = run("openRequestsPanel")(101);
  answers.shift()(reply({items: [{request_id: 5, title: "合成依頼D", status: "open", revision: 1, updated_at: 1793491200}], next_cursor: "page2"}));
  await another;
  const end = button(view, "さらに表示").onclick();
  answers.shift()(reply({items: [], next_cursor: null}));
  await end;
  assert.equal(button(view, "さらに表示"), null);
  assert.match(content(document.activeElement), /表示できる依頼はここまで/);
}
async function checkRegisterReads() {
  const read = vm.runInContext("registerReader", sandbox);
  const original = sandbox.api;
  const direct = [];
  sandbox.api = async (route, params) => {direct.push([route, params]); return {source: "fresh"};};
  try {
    const prepared = {"visits": {params: {patient: "7"}, data: {source: "first"}},
      "pharmacy/requirements": {params: {patient: "7", month: "2026-12"}, data: {source: "month"}}};
    const first = read(prepared);
    assert.equal((await first("hc/visits", {patient: 7, on: ""})).source, "first");
    assert.equal((await first("hc/visits", {patient: 7})).source, "fresh", "edits always re-read");
    assert.equal((await first("hc/pharmacy/requirements", {month: "2027-01", patient: 7})).source, "fresh");
    assert.equal((await read(prepared)("hc/visits", {patient: 8})).source, "fresh", "no cross-patient reuse");
    assert.equal((await read(prepared)("hc/visits", {patient: 7, offset: 50})).source, "fresh");
    assert.equal((await read({})("hc/visits", {patient: 7})).source, "fresh");
    assert.equal(direct.length, 5);
  } finally {sandbox.api = original;}
}
async function checkBulkLinkConfirmOnce() {
  const run = code => vm.runInContext(code, sandbox), view = document.getElementById("panel-view");
  const previous = sandbox.reviewAction;
  let reviewed;
  sandbox.reviewAction = async review => {reviewed = review; return true;};
  run('hc.enabled = true; hc.scope = "all"; hc.actor = 1; hc.csrf = "synthetic"; hc.patients = []');
  sandbox.api = async kind => kind === "hc/link-candidates"
    ? {patients: [{patient_id: 7, name: "合成 花子", expected_history: 0, expected_patient_version: 3, candidates: [
                    {project_id: 11, project_ids: [11, 22], patient_name: "合成 花子", revision: "pair"}]},
                  {patient_id: 8, name: "合成 太郎", candidates: [{project_id: 12, patient_name: "合成 太郎"}]}], rooms: []}
    : {items: [], next_cursor: null};
  const open = async () => {
    await run("showLinkReview()");
    const table = view.querySelector("table"), confirm = find(view, node => node.textContent === "選んだ内容を確認");
    const links = table.querySelectorAll("button").filter(node => node.textContent === "結ぶ");
    links[0].onclick();
    return {table, confirm, links, message: () => content(view)};
  };
  // In flight: choosing another row does not re-enable 確定.
  let page = await open(), answer, submitted;
  assert.match(content(page.table), /MCS ID 11 \/ 22/);
  sandbox.fetch = (path, init) => new Promise(resolve => {submitted = JSON.parse(init.body); answer = resolve;});
  const sending = page.confirm.onclick();
  for (let i = 0; i < 10 && !answer; i++) await Promise.resolve();
  assert.equal(typeof answer, "function", "the reviewed batch reaches the write");
  assert.match(reviewed.fields[1][1], /MCS ID 11 \/ 22/);
  assert.match(content(reviewed.estimate), /合計.*[\s\S]+照合・保存.*[\s\S]+一覧の更新/);
  assert.match(page.message(), /1\/2　1件を照合して保存しています/);
  assert.deepEqual(submitted.rows, [{patient: 7, project: 11, expected_room: "pair",
    expected_history: 0, expected_patient_version: 3}]);
  assert.equal(page.links[1].disabled, true, "the table is locked before posting");
  page.links[1].click();
  assert.equal(page.confirm.disabled, true, "no second send while the first is in flight");
  answer(reply({results: [{patient: 7, project: 11, ok: true}], linked: 1}));
  await sending;
  // Done: a click anywhere in the table leaves 確定 off, so the shown result is never overwritten.
  page.links[0].click(); await page.confirm.onclick();
  assert.equal(page.confirm.disabled, true, "no resend after success");
  // A lost answer: the links may exist, so the screen says so and 確定 stays off until the candidates are read again.
  for (const lost of lostAnswers()) {
    page = await open();
    sandbox.fetch = lost;
    await page.confirm.onclick();
    page.links[0].click(); await page.confirm.onclick();
    assert.equal(page.confirm.disabled, true);
    assert.match(page.message(), /確認できませんでした/);
    assert.doesNotMatch(page.message(), /Failed to fetch/);
  }
  // A refusal the server answered is definite: 確定 comes back.
  page = await open();
  sandbox.fetch = async () => reply({error: "actor_required"}, false);
  await page.confirm.onclick();
  assert.match(page.message(), /操作者を選んでください/);
  assert.equal(page.confirm.disabled, false);
  // A conflicting room cannot silently produce a partial batch.
  sandbox.api = async () => ({patients: [7, 8].map(patient_id => ({patient_id, name: "合成 同名",
    candidates: [{project_id: 11, patient_name: "合成 同名"}]})), rooms: []});
  page = await open(); page.links[1].onclick();
  assert.equal(page.confirm.disabled, true);
  assert.match(page.message(), /同じMCS ID/);
  let sends = 0;
  sandbox.fetch = async () => {sends++; return reply({results: []});};
  await page.confirm.onclick();
  assert.equal(sends, 0);
  find(page.table.querySelectorAll("tr")[2], button => button.textContent === "後で").onclick();
  assert.equal(page.confirm.disabled, false);
  await page.confirm.onclick();
  assert.equal(sends, 1); assert.equal(page.confirm.disabled, true);
  assert.match(page.message(), /結果を確認できませんでした/);
  sandbox.reviewAction = previous;
}
async function checkPrescriptionReads() {
  const run = code => vm.runInContext(code, sandbox);
  if (run("typeof rxLineRow") !== "function") return;
  const prior = {api: sandbox.api, csrfPost: sandbox.csrfPost, Event: sandbox.Event};
  const row = run("rxLineRow")(), input = name => row.querySelector('[name="' + name + '"]');
  const edit = (name, value) => {input(name).value = value; input(name).listeners.input();};
  try {
    sandbox.Event = class {constructor(type) {this.type = type;}};
    row.dispatchEvent = () => {};
    input("days").validity = {valid: true};
    input("started_on").value = "2026-10-10";
    const pending = [];
    sandbox.api = (path, values) => {
      assert.equal(path, "hc/pharmacy/period-end");
      return new Promise(resolve => pending.push([values.days, resolve]));
    };
    edit("days", "2");
    const first = row.periodRead;
    edit("days", "20");
    assert.deepEqual(pending.map(([days]) => days), ["2", "20"]);
    pending[1][1]({ended_on: "2026-10-29"}); await row.periodRead;
    pending[0][1]({ended_on: "2026-10-11"}); await first;
    assert.equal(input("ended_on").value, "2026-10-29");
    edit("days", "3");
    assert.equal(input("ended_on").value, "");
    edit("ended_on", "2026-10-16");
    pending[2][1]({ended_on: "2026-10-12"}); await row.periodRead;
    assert.equal(input("ended_on").value, "2026-10-16");
    const reads = [];
    sandbox.csrfPost = (path, body) => {
      assert.equal(path, "api/hc/pharmacy/usage.preview");
      return new Promise(resolve => reads.push([body.usage, timing => resolve({ok: true,
        data: {read: {timings: [timing], line_kind: "regular", per_day: 1}}})]));
    };
    edit("usage", "朝食後"); input("usage").listeners.blur();
    const morning = row.usageRead;
    edit("usage", "昼食後"); input("usage").listeners.blur();
    reads[1][1]("noon"); await row.usageRead; reads[0][1]("morning"); await morning;
    assert.ok(input("timing-noon").checked && !input("timing-morning").checked);
    edit("usage", "夕食後");
    const done = row.settleReads();
    edit("per_day", "2");
    reads[2][1]("evening"); await done;
    assert.ok(!input("timing-noon").checked && input("timing-evening").checked);
    assert.equal(input("per_day").value, "2");
    assert.equal(input("usage_read").value, "manual");
    assert.deepEqual(reads.map(([text]) => text), ["朝食後", "昼食後", "夕食後"]);
  } finally {Object.assign(sandbox, prior);}
}


async function checkPrescriptionEntry() {
  // #629: typeahead master search with keyboard selection, line deletion undo, explicit over-limit,
  // 60-row editing that never rebuilds rows, and the three-operation copy flow.
  const run = code => vm.runInContext(code, sandbox);
  if (run("typeof rxForm") !== "function") return;
  const prior = {api: sandbox.api, fetch: sandbox.fetch, reviewAction: sandbox.reviewAction, csrfPost: sandbox.csrfPost,
    setTimeout: sandbox.setTimeout, clearTimeout: sandbox.clearTimeout, Event: sandbox.Event, AbortController: sandbox.AbortController};
  const model = run("hc"), modelBefore = {enabled: model.enabled, actor: model.actor, csrf: model.csrf,
    staff: model.staff, meta: model.meta, scope: model.scope, scopeResolved: model.scopeResolved,
    patient: model.patient, patientIdentity: model.patientIdentity, patients: model.patients, people: model.people};
  const lines = count => Array.from({length: count}, (_, i) => ({drug_name: `合成薬${i + 1}`, dose: "1錠", days: 7}));
  try {
    Object.assign(model, {enabled: true, actor: 1, csrf: "synthetic", staff: [], scope: "all", scopeResolved: null,
      patient: 1, patientIdentity: {patient_id: 1, name: "合成 患者"}, patients: [], people: [],
      meta: {qualifications: {}, roles: {}, visit_kinds: {}}});
    sandbox.Event = class {constructor(type, options = {}) {this.type = type; this.bubbles = Boolean(options.bubbles);}};
    sandbox.AbortController = AbortController;

    // ---- 1. Typeahead: candidates appear without the search button, after the 300ms debounce.
    const scheduled = [];
    const pendingTimers = new Map();
    let timerSerial = 0;
    sandbox.setTimeout = (callback, ms) => {
      const id = ++timerSerial;
      pendingTimers.set(id, [callback, ms]);
      scheduled.push(ms);
      return id;
    };
    sandbox.clearTimeout = id => {pendingTimers.delete(id);};
    const fireLastTimer = () => {
      const last = [...pendingTimers.entries()].at(-1);
      assert.ok(last, "a debounce timer is waiting");
      pendingTimers.delete(last[0]);
      last[1][0]();
    };
    const searches = [];
    sandbox.api = async (kind, params) => {
      if (kind === "drugs") return new Promise(resolve => searches.push([params.q, resolve]));
      if (kind === "hc/pharmacy/sources") return {items: [], patient_items: [], institutions: []};
      throw new Error(kind);
    };
    const row = run("rxLineRow")();
    row.dispatchEvent = () => {};
    const name = row.querySelector('[name="drug_name"]');
    name.dispatchEvent = () => {};
    const type = (input, value) => {input.value = value; input.listeners.input({isComposing: false});};
    const key = (input, keyName) => input.listeners.keydown({key: keyName, preventDefault() {}, stopPropagation() {}, isComposing: false});
    type(name, "合");
    type(name, "合成");
    assert.equal(searches.length, 0, "no search before the debounce");
    assert.equal(pendingTimers.size, 1, "typing again inside the delay resets the debounce instead of piling up timers");
    assert.equal(scheduled.at(-1), 300);
    fireLastTimer();
    assert.deepEqual(searches.map(([q]) => q), ["合成"], "only the latest input is searched, without any button");
    type(name, "合成薬");
    searches[0][1]({items: [{name: "合成薬A錠", code: "c1", code_system: "demo", unit: "錠"}], status: "active"});
    await settle();
    const stale = row.querySelector(".rx-choices");
    assert.equal(stale.children.length, 0, "a response for older input never appears");
    assert.equal(scheduled.at(-1), 300);
    fireLastTimer();
    searches[1][1]({items: [
      {name: "合成薬A錠5mg", generic_name: "合成一般名", code: "c1", code_system: "demo", unit: "錠"},
      {name: "合成薬B散", code: "c2", code_system: "demo", unit: "g"}], status: "active"});
    await settle();
    const choices = row.querySelector(".rx-choices");
    assert.equal(choices.children.length, 2);
    assert.equal(choices.children[0].getAttribute("role"), "option");
    assert.equal(name.getAttribute("aria-expanded"), "true");
    assert.match(row.querySelector(".rx-code").textContent, /候補2件/);

    // ---- 2. Keyboard selection: arrows move the active option, Enter adopts it with its master code.
    key(name, "ArrowDown");
    assert.equal(choices.children[0].getAttribute("aria-selected"), "true");
    assert.equal(name.getAttribute("aria-activedescendant"), choices.children[0].id);
    key(name, "ArrowDown");
    assert.equal(choices.children[1].getAttribute("aria-selected"), "true");
    key(name, "ArrowUp");
    key(name, "Enter");
    assert.equal(name.value, "合成薬A錠5mg");
    assert.equal(row.dataset.code, "c1");
    assert.equal(row.dataset.system, "demo");
    assert.equal(choices.children.length, 0, "selection closes the candidates");
    assert.match(row.querySelector(".rx-code").textContent, /マスターのコード　c1/);

    // ---- 3. Editing the name after a master choice clears the code for reconfirmation; free input stays.
    type(name, "合成薬A錠5mgの変更");
    assert.equal(row.dataset.code, "", "a hand-edited name is not silently kept under the old code");
    assert.equal(name.value, "合成薬A錠5mgの変更", "free input is never replaced");
    fireLastTimer();
    searches[2][1]({items: [{name: "別の合成薬", code: "c9", code_system: "demo"}], status: "active"});
    await settle();
    assert.equal(row.querySelector(".rx-choices").children.length, 1);
    key(name, "Escape");
    assert.equal(row.querySelector(".rx-choices").children.length, 0, "Escape closes without choosing");
    assert.equal(name.value, "合成薬A錠5mgの変更");

    // ---- 4. Deletion can be undone with its values, and the row count follows.
    sandbox.reviewAction = async () => true;
    const form = run("rxForm")(1, null, () => {});
    form.querySelector(".rx-medicines").lastElementChild.dispatchEvent = () => {};
    const drugInputs = () => [...form.querySelectorAll(".rx-line")].map(line => line.querySelector('[name="drug_name"]'));
    button(form, "薬剤を追加").onclick();
    const rows = () => form.querySelectorAll(".rx-line");
    assert.equal(rows().length, 2);
    type(drugInputs()[0], "合成薬い");
    type(drugInputs()[1], "合成薬ろ");
    searches.splice(0); pendingTimers.clear();
    const usageReads = [];
    sandbox.csrfPost = (readPath, body) => {
      assert.equal(readPath, "api/hc/pharmacy/usage.preview");
      return new Promise(resolve => usageReads.push([body, resolve]));
    };
    const second = rows()[1];
    second.dispatchEvent = () => {};
    second.querySelector('[name="comment"]').value = "合成のコメント";
    const usageInput = second.querySelector('[name="usage"]');
    type(usageInput, "朝食後服用");
    usageInput.listeners.blur();
    assert.equal(usageReads.length, 1, "leaving the usage field starts the read");
    const removeButton = find(second, node => node.tagName === "button" && node.textContent === "この薬剤を削除");
    const medicines = form.querySelector(".rx-medicines");
    await removeButton.onclick();
    assert.equal(rows().length, 1);
    assert.match(content(medicines), /合成薬ろを外しました/);
    usageReads[0][1]({ok: true, data: {read: {timings: ["morning"], line_kind: "regular", per_day: 1}}});
    await settle();
    const undo = find(medicines, node => node.tagName === "button" && node.textContent === "削除を取り消す");
    assert.ok(undo && !undo.disabled);
    undo.onclick();
    assert.equal(rows().length, 2);
    assert.equal(drugInputs()[1].value, "合成薬ろ", "the undone row keeps its input");
    assert.equal(rows()[1].querySelector('[name="comment"]').value, "合成のコメント");
    assert.equal(find(medicines, node => node.textContent === "削除を取り消す"), null, "the undo note leaves once restored");
    assert.match(content(form), /薬剤（2 \/ 60）/);
    assert.equal(usageReads.length, 2, "the undo restarts the read the deletion discarded");
    usageReads[1][1]({ok: true, data: {read: {timings: ["morning"], line_kind: "regular", per_day: 1}}});
    await settle();
    assert.ok(rows()[1].querySelector('[name="timing-morning"]').checked, "the restarted read fills the breakdown");
    assert.equal(rows()[1].querySelector('[name="usage_read"]').value, "rule");

    // ---- 5. Over the limit nothing is dropped silently: all rows stay and the shortage is spelled out.
    const big = run("rxForm")(1, {lines: lines(61)}, () => {});
    assert.equal(big.querySelectorAll(".rx-line").length, 61, "every row of an oversized record is shown");
    const problems = run("rxProblems")(big).map(item => item.text).join(" ");
    assert.match(problems, /薬剤は60行までです。1行分の空きが足りません/);
    assert.match(content(big.querySelector(".rx-medicines")), /61 \/ 60/);

    // ---- 6. Sixty rows: typing never rebuilds sibling rows, and building the form stays quick.
    const start = Date.now();
    const sixty = run("rxForm")(1, {lines: lines(60)}, () => {});
    const built = Date.now() - start;
    assert.equal(sixty.querySelectorAll(".rx-line").length, 60);
    const beforeRows = sixty.querySelectorAll(".rx-line");
    const first = beforeRows[0].querySelector('[name="drug_name"]');
    beforeRows[0].dispatchEvent = () => {};
    type(first, "合成薬1の変更");
    const typed = Date.now() - start - built;
    assert.ok(sixty.querySelectorAll(".rx-line").every((line, index) => line === beforeRows[index]),
      "input in one row never rebuilds the other 59 rows");
    assert.match(content(sixty.querySelector(".rx-medicines")), /60 \/ 60/);
    assert.match(content(sixty), /上限の60行です/);
    assert.equal(button(sixty, "薬剤を追加").disabled, true);
    assert.ok(built + typed < 3000, `60-row form build ${built}ms + input ${typed}ms must stay light`);
  } finally {
    Object.assign(sandbox, prior);
    Object.assign(model, modelBefore);
  }
}

async function checkPrescriptionCopyShortcut() {
  // #629 acceptance: a new prescription from the previous one saves in three operations
  // (choose the previous prescription, enter the issue date, confirm the registration).
  const run = code => vm.runInContext(code, sandbox);
  if (run("typeof rxDraftFrom") !== "function") return;
  const prior = {api: sandbox.api, fetch: sandbox.fetch, reviewAction: sandbox.reviewAction, Event: sandbox.Event};
  const model = run("hc"), modelBefore = {enabled: model.enabled, actor: model.actor, csrf: model.csrf,
    staff: model.staff, meta: model.meta, scope: model.scope, scopeResolved: model.scopeResolved,
    patient: model.patient, patientIdentity: model.patientIdentity, patients: model.patients, people: model.people};
  try {
    Object.assign(model, {enabled: true, actor: 1, csrf: "synthetic", staff: [], scope: "all", scopeResolved: null,
      patient: 1, patientIdentity: {patient_id: 1, name: "合成 患者"}, patients: [], people: [],
      meta: {qualifications: {}, roles: {}, visit_kinds: {}}});
    sandbox.Event = class {constructor(type, options = {}) {this.type = type; this.bubbles = Boolean(options.bubbles);}};
    const original = {prescription_id: 7, patient_id: 1, version: 3, issued_on: "2026-11-20",
      institution: "合成医院", department: "内科", prescription_kind: "regular", entry_method: "manual",
      received_at: "2026-11-20T10:00", note: "合成のメモ",
      lines: [{drug_name: "合成薬A", dose: "1錠", usage: "朝食後", days: 14, started_on: "2026-11-21", ended_on: "2026-12-04",
        line_kind: "regular", one_pack: true, comment: "合成のコメント"}],
      period_confirmed_at: 1, period_confirmed_by: 4};
    const patient = {patient_id: 1, name: "合成 患者", version: 2, allergies: {items: [{drug_name: "合成薬X"}]}};
    const reads = [];
    sandbox.api = async (kind, params) => {
      reads.push(kind);
      if (kind === "hc/patient") return {patient};
      if (kind === "hc/pharmacy/prescriptions") return {items: [original], more: false};
      if (kind === "hc/pharmacy/sources") return {items: [], patient_items: [], institutions: ["合成医院"]};
      throw new Error(kind);
    };
    const reviews = [];
    sandbox.reviewAction = async options => {
      reviews.push(options);
      const input = options.controls.map(node => find(node, child => child.tagName === "input" && child.type === "date")).filter(Boolean)[0];
      if (!input) return true;
      input.value = "2026-12-05";
      return options.collect ? options.collect() : true;
    };
    const writes = [];
    sandbox.fetch = async (url, init) => {
      writes.push([url, JSON.parse(init.body)]);
      return reply({record: {...original, ...JSON.parse(init.body).values, prescription_id: 8, patient_id: 1, version: 1,
        entry_method: "copy", copied_from: 7}});
    };
    const box = run("rxDraftFrom")(original, async () => {}, true);
    const go = find(box, node => node.tagName === "button" && node.textContent.includes("から作る"));
    assert.match(go.textContent, /^合成医院 ・ 内科 ・ (.\/)?11\/20\(.\) ・ 定期から作る$/);
    await go.onclick();  // operation 1: choose the previous prescription
    await settle();
    assert.equal(reviews.length, 1, "the copy review opens on its own, with the date still to enter");
    const [review] = reviews;
    assert.equal(review.title, "処方の登録を確認");
    const labels = review.fields.map(([label, value]) => [label, String(value)]);
    assert.ok(labels.some(([label, value]) => label === "登録方法" && value === "複製"));
    assert.ok(labels.some(([label]) => label === "写し元の処方"));
    assert.match(review.description, /処方日を入力し/);
    await settle();
    assert.equal(writes.length, 1, "operation 2 was the date input, operation 3 the confirm: the registration is already sent");
    const [url, body] = writes[0];
    assert.ok(url.endsWith("prescription.create"));
    assert.equal(body.values.issued_on, "2026-12-05");
    assert.equal(body.values.copied_from, 7);
    assert.equal(body.expected_source_version, 3);
    assert.equal(body.expected_patient_version, 2);
    assert.equal(body.values.received_at, "", "the reception time is never inherited");
    const copied = body.values.lines[0];
    assert.equal(copied.started_on, null);
    assert.equal(copied.ended_on, null, "periods are re-entered, never carried over");
    assert.equal(copied.one_pack, true, "instructions do carry over");
    assert.equal(copied.comment, "合成のコメント");
    const form = box.querySelector("form");
    assert.ok(form, "the draft editor stays for the next save");
    assert.equal(form.querySelector('[name="prescription_kind"]').value, "regular");
  } finally {
    Object.assign(sandbox, prior);
    Object.assign(model, modelBefore);
  }
}

async function checkPatientEditComparison() {
  const run = code => vm.runInContext(code, sandbox);

  const original = {fetch: sandbox.fetch, api: sandbox.api, reviewAction: sandbox.reviewAction};
  const before = {...Object.fromEntries(run("PATIENT_FORM").map(([key]) => [key, ""])), name: "合成 患者", patient_id: 1,
    version: 3, preferred_contact: "patient", phone: "000-001", status: "active", birth_date: null, caution_note: "変更前"};
  const saved = {...before, version: 4, phone: "000-002", address: "試験町", preferred_contact: "other", contact_phone: "000-005",
    caution_note: "保存済みの注意事項"};
  const writes = [], refreshed = [];
  let read = saved, proceed = false, reviews = 0;
  try {
    run('hc.scope = "all"; hc.enabled = true; hc.actor = 1; hc.csrf = "synthetic"');
    sandbox.fetch = async (url, init) => {
      assert.equal(url, "api/hc/patient.update");
      const body = JSON.parse(init.body);
      writes.push(body);
      if (body.expected_version !== 4) return reply({error: "version_conflict"}, false, 409);
      return reply({record: {...saved, ...body.values, version: 5}});
    };
    sandbox.api = async (path, params) => {
      assert.equal(path, "hc/patient"); assert.equal(params.patient, 1);
      return {patient: read};
    };
    sandbox.reviewAction = async options => {
      ++reviews;
      assert.match(options.fields[0][1], /患者ID 1/);
      const radios = options.controls[0].querySelectorAll("input");
      assert.equal(radios.length, 4);
      assert.ok(radios.every(item => item.required && !item.checked));
      if (!proceed) return null;
      for (const radio of radios) radio.validity = {valid: false};
      assert.equal(options.collect(), null);
      for (const radio of radios) {
        radio.validity.valid = true;
        radio.checked = radio.value === (radio.name === "compare-phone" ? "saved" : "draft");
      }
      return options.collect();
    };
    const form = run("recordForm")("patient", run("PATIENT_FORM"), before, record => refreshed.push(record),
      {groups: run("PATIENT_GROUPS"), compare: run("compareBasicInfo")});
    const input = key => form.querySelector(`[name="${key}"]`);
    const type = (key, value) => {input(key).value = value; form.listeners.input({target: input(key)});};
    const save = () => form.onsubmit({preventDefault() {}});
    const compare = () => button(form, "最新の記録と比べる").onclick();
    type("phone", "000-003"); type("contact_note", "この端末の入力"); type("caution_note", "");
    await save(); await save();
    assert.equal(writes.length, 1);
    assert.equal(writes[0].expected_version, 3);
    for (read of [null, {...saved, patient_id: 2}, {...saved, version: 2}, {...saved, phone: null}]) {
      await compare();
      assert.match(content(form), /最新の記録を確認できません/);
      assert.equal(input("phone").value, "000-003");
      assert.ok(form.dataset.unsaved);
    }
    assert.equal(reviews, 0);
    read = saved;
    await compare();
    assert.equal(reviews, 1); assert.equal(refreshed.length, 0);
    assert.equal(input("address").value, "");
    proceed = true;
    await compare();
    assert.equal(refreshed[0].version, 4);
    assert.equal(input("phone").value, "000-002"); assert.equal(input("caution_note").value, "");
    assert.equal(input("address").value, "試験町"); assert.equal(input("contact_note").value, "この端末の入力");
    assert.equal(input("contact_phone")["aria-required"], "true");
    assert.ok(form.dataset.unsaved);
    assert.equal(writes.length, 1, "review never writes");
    await save();
    assert.deepEqual(writes.map(row => [row.id, row.expected_version]), [[1, 3], [1, 4]]);
    assert.equal(writes[1].values.caution_note, "");
    assert.equal(refreshed[1].version, 5);
    assert.ok(!form.dataset.unsaved);
  } finally {Object.assign(sandbox, original);}
}

async function checkHomecareCreateOutcomeUnknown() {
  // A create whose answer is lost may have been stored: saving again could register it twice, so the form waits for a re-read.
  const run = code => vm.runInContext(code, sandbox);
  run('hc.enabled = true; hc.actor = 1; hc.csrf = "synthetic"; hc.meta = {qualifications: {}, roles: {}, visit_kinds: {}}; hc.staff = []');
  const forms = [["patient", () => run('recordForm("patient", PATIENT_FORM, null, () => {})'), () => run('recordForm("patient", PATIENT_FORM, {patient_id: 1, version: 1, name: "合成"}, () => {})')]];
  const previousReview = sandbox.reviewAction;
  const prescriptionEditor = existing => {
    const form = run("rxForm")(1, existing, () => {});
    form.querySelector('[name="issued_on"]').value = "2026-12-01";
    form.querySelector('[name="drug_name"]').value = "合成薬剤A";
    return form;
  };
  if (run("typeof rxForm") === "function") forms.push(["prescription", () => prescriptionEditor(null),
    () => prescriptionEditor({prescription_id: 1, version: 1, lines: []})]);
  const reviewed = [];
  sandbox.reviewAction = async options => {reviewed.push(options.title); return true;};
  for (const [kind, create, edit] of forms) {
    for (const [mode, make] of [["create", create], ["update", edit]]) {
      const key = kind === "patient" ? "patient_id" : "prescription_id";
      const bad = [false, [], {}, {ok: false}, {record: {}}, {record: {[key]: 1}}, {record: {[key]: 0, version: 2}},
        {record: {patient_id: 1, [key]: 1, version: 2}, warnings: [null]}];
      if (mode === "update") bad.push({record: {patient_id: 1, [key]: 2, version: 2}}, {record: {patient_id: 1, [key]: 1, version: 1}});
      if (kind === "prescription") bad.push({record: {patient_id: 2, prescription_id: 1, version: 2}});
      if (kind === "patient") bad.push({record: {patient_id: 1, version: 2, name: "基本情報不足"}});
      for (const [index, lost] of [...lostAnswers(), ...bad.map(data => async () => reply(data))].entries()) {
        const form = make(), save = form.querySelectorAll("button").find(node => node.textContent === (mode === "create" ? "登録" : "保存"));
        sandbox.fetch = lost;
        await form.onsubmit({preventDefault() {}});
        const message = content(form), label = `${kind} ${mode} answer ${index}`;
        assert.match(message, /確認できませんでした/, label);
        assert.doesNotMatch(message, /Failed to fetch/, label);
        assert.equal(save.disabled, mode === "create", `${label}: only an update is safe to send again`);
        // A malformed update must keep the original ID and version. A second submit can never be a create.
        const requests = [];
        sandbox.fetch = async (url, init) => {requests.push([url, JSON.parse(init.body)]); return reply({error: "version_conflict"}, false, 409);};
        await form.onsubmit({preventDefault() {}});
        assert.equal(requests.length, mode === "create" ? 0 : 1, label);
        if (requests.length) {
          const [[url, body]] = requests;
          assert.ok(url.endsWith(`${kind}.update`), label);
          assert.deepEqual([body.id, body.expected_version], [1, 1], label);
        }
      }
      // A 5xx the server answered with a code is definite: nothing was stored, so 登録 comes back.
      const form = make(), save = form.querySelectorAll("button").find(node => node.textContent === (mode === "create" ? "登録" : "保存"));
      sandbox.fetch = async () => reply({error: "not_found"}, false, 503);
      await form.onsubmit({preventDefault() {}});
      assert.match(content(form), /記録が見つかりません/, `${kind} ${mode}`);
      assert.equal(save.disabled, false, `${kind} ${mode}`);
      if (kind === "patient" && mode === "create") {
        // An access-log refusal of a create is handled as cautiously as a lost answer.
        const logged = make(), button = logged.querySelectorAll("button").find(node => node.textContent === "登録");
        sandbox.fetch = async () => reply({error: "access_log_unavailable"}, false, 503);
        await logged.onsubmit({preventDefault() {}});
        assert.match(content(logged), /登録できたか確認できませんでした/);
        assert.equal(button.disabled, true, "a create that may be stored is not offered again");
      }
    }
  }
  // With a request key the server stores a create once per key, so the same request can be resent as is.
  {
    const keys = ["synthetic-request-key-0001", "synthetic-request-key-0002"], sent = [], previousCrypto = sandbox.crypto;
    sandbox.crypto = {randomUUID: () => keys.shift()};
    run('hc.meta.request_key_ops = ["patient.create"]');
    const form = run('recordForm("patient", PATIENT_FORM, null, () => {})');
    form.querySelector('[name="name"]').value = "合成 花子";
    const save = form.querySelectorAll("button").find(node => node.textContent === "登録");
    const nameInput = form.querySelector('[name="name"]'), field = form.children.find(node => node.contains(nameInput));
    const capture = answer => async (url, init) => {sent.push([url, JSON.parse(init.body)]); return answer();};
    sandbox.fetch = capture(async () => {throw new TypeError("Failed to fetch");});
    await form.onsubmit({preventDefault() {}});
    assert.match(content(form), /登録できたか確認できませんでした。入力は残しています。通信が戻ったら「もう一度送信」を押してください。/);
    assert.equal(save.disabled, false);
    assert.equal(save.textContent, "もう一度送信");
    assert.equal(field.inert, true, "the sent values stay as they were sent");
    // Another lost answer and a stale screen keep the same key and body.
    sandbox.fetch = capture(async () => {throw new TypeError("Failed to fetch");});
    await form.onsubmit({preventDefault() {}});
    sandbox.fetch = capture(async () => ({...reply({error: "screen_changed"}, false, 403), headers: {get: () => null}}));
    await form.onsubmit({preventDefault() {}});
    assert.equal(save.textContent, "もう一度送信");
    assert.equal(sent.length, 3);
    assert.ok(sent.every(([url]) => url.endsWith("patient.create")));
    assert.equal(sent[0][1].request_key, "synthetic-request-key-0001");
    assert.deepEqual(sent[1][1], sent[0][1]);
    assert.deepEqual(sent[2][1], sent[0][1]);
    // An operator change does not resend under someone else's name.
    run("hc.actor = 2");
    await form.onsubmit({preventDefault() {}});
    assert.equal(sent.length, 3);
    assert.match(content(form), /操作者が変わったため、送り直していません/);
    run("hc.actor = 1");
    // A refusal that does not come from the create itself says nothing about the earlier attempt: storage, the
    // session, a gate's 400, or a key already taken by a stored create. The same key and body stay for the next try.
    const forbidden = {...reply({error: "login_not_allowed"}, false, 403), headers: {get: () => null}};
    for (const answer of [reply({error: "storage_unavailable"}, false, 503), forbidden, reply({error: "bad_request"}, false, 400),
                          reply({error: "invalid_fields", fields: ["request_key"]}, false, 400)]) {
      sandbox.fetch = capture(async () => answer);
      await form.onsubmit({preventDefault() {}});
      assert.equal(save.textContent, "もう一度送信", `${answer.status}`);
      assert.equal(field.inert, true, `${answer.status}`);
      assert.match(content(form), /前に送った登録はまだ確かめられていません/, `${answer.status}`);
    }
    assert.equal(sent.length, 7);
    assert.ok(sent.every(([, body]) => JSON.stringify(body) === JSON.stringify(sent[0][1])));
    // A refusal from the create itself stored nothing: the form opens again and the next try gets a new key.
    sandbox.fetch = capture(async () => reply({error: "invalid_fields", fields: ["name"], request_key_unused: true}, false, 400));
    await form.onsubmit({preventDefault() {}});
    assert.equal(save.textContent, "登録");
    assert.equal(field.inert, false);
    const record = {patient_id: 5, version: 1, ...run("formValues")(form, run("PATIENT_FORM")), status: "active", preferred_contact: "patient"};
    sandbox.fetch = capture(async () => reply({record}));
    await form.onsubmit({preventDefault() {}});
    assert.equal(sent.at(-1)[1].request_key, "synthetic-request-key-0002");
    assert.equal(save.textContent, "保存");
    // A first try refused for its access record keeps its key like a lost answer.
    keys.push("synthetic-request-key-0003");
    const again = run('recordForm("patient", PATIENT_FORM, null, () => {})');
    again.querySelector('[name="name"]').value = "合成 次郎";
    const retry = again.querySelectorAll("button").find(node => node.textContent === "登録");
    sandbox.fetch = capture(async () => reply({error: "access_log_unavailable"}, false, 503));
    await again.onsubmit({preventDefault() {}});
    assert.equal(retry.textContent, "もう一度送信");
    assert.equal(retry.disabled, false);
    sandbox.fetch = capture(async () => reply({record: {...record, patient_id: 6, name: "合成 次郎"}}));
    await again.onsubmit({preventDefault() {}});
    assert.equal(sent.at(-1)[1].request_key, "synthetic-request-key-0003");
    assert.deepEqual(sent.at(-1)[1], sent.at(-2)[1]);
    // The server keeps a create's answer for a day; well before that the form stops resending and asks for a re-read.
    keys.push("synthetic-request-key-0004");
    const late = run('recordForm("patient", PATIENT_FORM, null, () => {})');
    late.querySelector('[name="name"]').value = "合成 三郎";
    const lateSave = late.querySelectorAll("button").find(node => node.textContent === "登録");
    const realNow = run("Date.now");
    try {
      run("Date.now = () => 1_000_000_000_000");
      sandbox.fetch = capture(async () => {throw new TypeError("Failed to fetch");});
      await late.onsubmit({preventDefault() {}});
      assert.equal(lateSave.textContent, "もう一度送信");
      const before = sent.length;
      run("Date.now = () => 1_000_000_000_000 + 21 * 60 * 60 * 1000");
      await late.onsubmit({preventDefault() {}});
      assert.equal(sent.length, before, "no resend once the server may have forgotten the key");
      assert.equal(lateSave.disabled, true);
      assert.match(content(late), /最初の送信から時間がたったため、送り直していません/);
    } finally {sandbox.__realNow = realNow; run("Date.now = __realNow; delete globalThis.__realNow");}
    run("delete hc.meta.request_key_ops");
    sandbox.crypto = previousCrypto;
  }
  sandbox.reviewAction = previousReview;
  if (run("typeof rxForm") === "function") {
    assert.ok(reviewed.includes("処方の登録を確認") && reviewed.includes("処方の変更を確認"));
    const form = prescriptionEditor(null);
    form.querySelector('[name="drug_name"]').value = "";
    form.querySelector('[name="started_on"]').value = "2026-11-03";
    form.querySelector('[name="ended_on"]').value = "2026-11-01";
    assert.match(run("rxProblems")(form).map(item => item.text).join(" "), /薬剤名.*終了日/);
  }
}
async function checkDirectPatientTargets() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const row = project_id => ({project_id, heading: "合成 同名", message_count: 1});
  const asks = [];
  const previous = {api: sandbox.api, openDetail: sandbox.openDetail};
  let complete;
  try {
    run('hc.enabled = true; hc.scope = "all"; hc.mode = "office"; state.lastProject = 1');
    byId("patient-search").value = "";
    sandbox.api = async (kind, params = {}) => {
      asks.push([kind, params]);
      if (kind === "evidence") return new Promise(resolve => {complete = resolve;});
      if (kind === "patients" && params.q === "33") throw new Error("合成 照合失敗");
      return {items: [row(1), row(2), row(220)], next_cursor: null};
    };
    for (const project of ["22", "0", "1e4", "", "9007199254740993"]) {
      sandbox.location.hash = "#project=" + project;
      await run("restoreScreenFromHash()");
      assert.equal(run("state.project"), null, "an unavailable target never falls back to the first row");
      assert.match(byId("timeline-status").textContent, /見つかりません|選び直し/);
      assert.equal(new URLSearchParams(sandbox.location.hash.slice(1)).get("project"), project);
    }
    await run("openLinkedMessage(33, 1)");
    assert.equal(run("state.project"), null);
    assert.match(byId("timeline-status").textContent, /取得できません/);
    assert.equal(asks.some(([kind]) => kind === "evidence"), false);
    byId("error").hidden = true;
    run('hc.scope = "home"; hc.scopeResolved = {projects: [1], patients: []}');
    asks.length = 0;
    await run("openLinkedMessage(2, 4)");
    assert.equal(run("state.project"), null);
    assert.equal(asks.some(([kind]) => kind === "evidence"), false, "a link outside the selected scope must not open its post");
    assert.equal(asks.filter(([kind]) => kind === "patients").every(([, p]) => p.scope === "home"), true);
    run('hc.scope = "all"; hc.scopeResolved = null');
    const opened = [];
    sandbox.openDetail = message => opened.push(message);
    const pending = run("openLinkedMessage(1, 4)");
    await new Promise(setImmediate);
    assert.equal(run("state.project"), 1);
    await run("openLinkedPatient(2)");
    complete({message: {project_id: 1, message_id: 4}});
    await pending;
    assert.deepEqual(opened, [], "a late response must not open over another patient's record");
    assert.equal(run("state.project"), 2);
    assert.equal(byId("error").hidden, true);
  } finally {Object.assign(sandbox, previous);}
}

async function checkNotificationLinks() {
  const run = code => vm.runInContext(code, sandbox);
  const previous = {api: sandbox.api, openDetail: sandbox.openDetail, addEventListener: sandbox.addEventListener};
  const query = document.querySelector, location = sandbox.location;
  const tick = () => new Promise(setImmediate), opened = [], lookups = [], reads = [];
  const item = key => "#item=" + key.repeat(32);
  let finish, onChange;
  const visit = async hash => {
    sandbox.location = {hash, href: "https://example.invalid/" + hash};
    onChange({newURL: sandbox.location.href});
    await tick();
  };
  try {
    run('hc.enabled = true; hc.mode = "today"; hc.scope = "all"; hc.scopeResolved = null');
    document.querySelector = () => null;
    sandbox.addEventListener = (name, handler) => {if (name === "hashchange") onChange = handler;};
    run("watchScreenLinks()");
    sandbox.openDetail = row => opened.push([row.project_id, row.message_id]);
    sandbox.api = async (kind, params = {}) => {
      if (kind === "patients") return {items: [1, 2].map(project_id => ({project_id, heading: "合成 同名", message_count: 1}))};
      if (kind === "item") {
        const key = params.item[0];
        lookups.push(key);
        const project_id = key === "a" ? 1 : 2;
        const target = {item_id: params.item, project_id, message_id: project_id + 3};
        if (key === "c") return new Promise(resolve => {finish = () => resolve(target);});
        if (key === "d") target.item_id = "b".repeat(32);
        return target;
      }
      if (kind === "evidence") {
        reads.push(params.message);
        return {message: {project_id: params.project, message_id: params.message}};
      }
      return {items: []};
    };
    sandbox.location = {hash: item("a")};
    await run("restoreScreenFromHash()");
    await visit(item("b"));
    assert.deepEqual(opened, [[1, 4], [2, 5]]);
    assert.equal(new URLSearchParams(sandbox.location.hash.slice(1)).get("project"), "2");
    await visit(item("c"));
    assert.equal(run("state.project"), null, "the previous patient leaves the screen while the link is checked");
    await visit(item("a")); finish(); await tick();
    assert.equal(run("state.project"), 1);
    assert.deepEqual(opened, [[1, 4], [2, 5], [1, 4]], "the last link wins");
    for (const hash of [item("a") + "&project=2", item("a") + "&item=" + "b".repeat(32),
      "#item=123", "#project=1&project=2", "#screen=patients&view=register&patient=1&patient=2",
      "#screen=patients&view=register&patient=9007199254740993", "#project=1&patient=2"]) {
      await visit(hash);
      assert.equal(run("state.project ?? hc.patient"), null);
      assert.match(document.getElementById("timeline-status").textContent, /選び直し/);
    }
    assert.deepEqual(lookups, ["a", "b", "c", "a"], "ambiguous links are not looked up");
    await visit(item("d"));
    assert.equal(run("state.project"), null, "an answer for another item is rejected");
    run('hc.scope = "home"; hc.scopeResolved = {projects: [1], patients: []}');
    await visit(item("b"));
    assert.equal(run("state.project"), null);
    assert.match(document.getElementById("timeline-status").textContent, /表示範囲/);
    assert.deepEqual(reads, [4, 5, 4]);
    await visit(item("a"));
    assert.equal(run("state.project"), 1);
    assert.equal(new URLSearchParams(sandbox.location.hash.slice(1)).get("scope"), "home");
  } finally {
    run('hc.scope = "all"; hc.scopeResolved = null');
    sandbox.location = location; document.querySelector = query;
    Object.assign(sandbox, previous);
  }
}

async function checkOpenMcsMissingKeepsTarget() {
  // A patient not found keeps its own id in the address, so 更新 does not open the previous patient.
  const run = code => vm.runInContext(code, sandbox);
  run('hc.enabled = true; hc.meta = {qualifications: {}, roles: {}, visit_kinds: {}}; state.lastProject = 11');
  sandbox.api = async () => ({items: [], next_cursor: null});
  await run("openMcs(22)");
  assert.equal(new URLSearchParams(sandbox.location.hash.slice(1)).get("project"), "22");
}
// ---------- MCS links to a facility group room (homecare.js: chip, sheet card, link form) ----------
async function checkGroupLinkScreens() {
  const run = code => vm.runInContext(code, sandbox), chips = document.getElementById("patient-chips");
  run('hc.enabled = true; hc.actor = 1; hc.csrf = "synthetic"; state.project = 13');
  // A group room gets one chip with its resident count, never one chip per resident.
  const residents = [1, 2, 3].map(id => ({patient_id: id, name: `合成 入居者${id}`}));
  sandbox.api = async () => ({kind: "facility_group", patient: null, patients: residents});
  await run("showLinkedPharmacyPatient(13)");
  assert.deepEqual(chips.querySelectorAll(".hc-linked").map(node => node.textContent), ["施設グループ（入居者3名）"]);
  const originalScope = run("hc.scope"), resolved = run("hc.scopeResolved");
  run('hc.scope = "person:2"; hc.scopeResolved = {projects: [13], patients: [2]}');
  sandbox.api = async (kind, params) => {
    assert.equal(kind, "hc/linked");
    assert.equal(params.header, 1);
    assert.equal(params.scope, "person:2");
    return {kind: "facility_group", residents: 1};
  };
  await run("showLinkedPharmacyPatient(13)");
  assert.deepEqual(chips.querySelectorAll(".hc-linked").map(node => node.textContent), ["施設グループ（表示範囲内の入居者1名）"]);
  sandbox.api = async () => ({kind: "patient_room", patient: residents[0]});
  await run("showLinkedPharmacyPatient(13)");
  assert.equal(chips.querySelectorAll(".hc-linked").length, 0);
  Object.assign(run("hc"), {scope: originalScope, scopeResolved: resolved});
  sandbox.api = async () => ({kind: "patient_room", patient: residents[0], patients: [residents[0]]});
  await run("showLinkedPharmacyPatient(13)");
  assert.deepEqual(chips.querySelectorAll(".hc-linked").map(node => node.textContent), ["患者情報　合成 入居者1"]);
  sandbox.api = async () => ({kind: "patient_room", patient: null, patients: []});
  await run("showLinkedPharmacyPatient(13)");
  assert.equal(chips.querySelectorAll(".hc-linked").length, 0, "an unresolved room cannot retain its former patient's shortcut");
  const error = document.getElementById("error");
  error.hidden = true;
  let rejectLink;
  sandbox.api = () => new Promise((_, reject) => {rejectLink = reject;});
  const reading = run("showLinkedPharmacyPatient(13)");
  run("state.project = null");
  rejectLink(Error("合成 取得失敗"));
  await reading;
  assert.equal(error.hidden, true, "a late link error must not follow the reader to another screen");
  run("state.project = 13");
  const currentLink = run("showLinkedPharmacyPatient(13)");
  rejectLink(Error("合成 取得失敗"));
  await currentLink;
  assert.equal(error.hidden, false);
  error.hidden = true;
  // A resident's sheet shows a shared room's brief under a notice that other residents' posts are in it.
  sandbox.api = async () => ({sections: []});
  const shared = content(run('mcsCard({project_id: 13, patient_name: "見本ホーム", kind: "facility_group", residents: 3}, () => true)'));
  assert.match(shared, /見本ホーム（施設グループ（入居者3名））/);
  assert.match(shared, /施設グループ（入居者3名）で共有しています。ほかの入居者についての投稿も含まれます。/);
  assert.doesNotMatch(content(run('mcsCard({project_id: 11, patient_name: "合成 花子", kind: "patient_room"}, () => true)')), /共有/);
  // Confirm the room's name, the ledger ID and the room ID before sending a link.
  let posted = [], dialog = null;
  const originalReview = sandbox.reviewAction;
  sandbox.fetch = async (route, init) => {posted.push([route, JSON.parse(init.body)]); return reply({ok: true});};
  sandbox.api = async (kind, params) => {
    assert.equal(kind, "hc/linked"); assert.equal(params.preview, 1);
    return {kind: "facility_group", patient_name: "見本ホーム", revision: "preview", in_use: true};
  };
  const linkBox = run('el("div")');
  const ledger = {patient: {patient_id: 7, name: "合成 花子", version: 3}, mcs: {project_id: null}, history: [{link_id: 14}], candidates: []};
  run("mcsLink")(linkBox, ledger, async () => {});
  const form = linkBox.querySelector("form");
  for (const id of ["1.3e1", "0x0d", "-1", "1.5", "000", "", "9007199254740993"]) {
    form.querySelector("input").value = id;
    await form.onsubmit({preventDefault() {}});
    assert.match(content(linkBox), /部屋IDを数字で入力/);
  }
  form.querySelector("input").value = "１３";
  sandbox.reviewAction = async review => {dialog = review; return false;};
  await form.onsubmit({preventDefault() {}}); await settle();
  assert.match(dialog.description, /施設グループです。複数の入居者で同じ部屋を共有/);
  assert.match(dialog.fields[0][1], /合成 花子.*患者ID 7/);
  assert.equal(dialog.fields[1][1], "13");
  assert.equal(dialog.fields[2][1], "見本ホーム");
  assert.deepEqual(posted, [], "a refused confirmation links nothing");
  sandbox.reviewAction = async () => true;
  await form.onsubmit({preventDefault() {}}); await settle();
  assert.deepEqual(posted, [["api/hc/link", {patient: 7, project: 13, expected_history: 14, expected_patient_version: 3, expected_room: "preview", actor: 1}]]);
  const pair = {project_id: 11, project_ids: [11, 22], patient_name: "合成 花子"};
  sandbox.api = async () => ({...pair, kind: "patient_room", revision: "pair", in_use: false});
  sandbox.reviewAction = async review => {dialog = review; return false;};
  run("mcsLink")(linkBox, {...ledger, candidates: [pair]}, async () => {});
  assert.match(content(linkBox), /合成 花子（MCS ID 11 \/ 22）を確認/);
  linkBox.querySelector(".room-candidate").click(); await settle();
  assert.equal(dialog.fields[1][1], "11 / 22");
  assert.equal(dialog.fields[3][1], "医療者側と患者側の両方");
  assert.equal(posted.length, 1, "cancelling the paired preview writes nothing");
  const held = {kind: "patient_room", project_id: null, patient_name: null, on_hold: true, decision_projects: [11, 22]};
  assert.equal(run('directoryState({patient_id: 7, mcs_state: "on_hold"})'), "held");
  assert.match(content(run("mcsCard")(held, () => true)), /連携を保留/);
  run("mcsLink")(linkBox, {...ledger, mcs: {...held, decision_projects: undefined, restricted: true}}, async () => {});
  assert.match(content(linkBox), /この閲覧範囲では対応付けを変更できません/);
  assert.doesNotMatch(content(linkBox), /11|22|対応付けを解除|タイムラインを開く|MCSの投稿・背景を開く/);
  run("mcsLink")(linkBox, {...ledger, mcs: held}, async () => {});
  assert.match(content(linkBox), /連携を保留/);
  assert.deepEqual(linkBox.querySelectorAll("button").map(node => node.textContent), ["対応付けを解除"]);
  sandbox.reviewAction = async review => {dialog = review; return true;};
  linkBox.querySelector(".text-button").click(); await settle();
  assert.equal(dialog.fields[1][1], "11 / 22");
  assert.deepEqual(posted[1], ["api/hc/unlink", {patient: 7, project: 11, expected_projects: [11, 22],
    expected_history: 14, expected_patient_version: 3, actor: 1}]);
  const automatic = {kind: "patient_room", project_id: 11, project_ids: [11, 22], patient_name: "合成 検証", confirm_revision: "pair-rev"};
  run("mcsLink")(linkBox, {...ledger, history: [{link_id: -7}], mcs: automatic}, async () => {});
  const verify = linkBox.querySelectorAll("button").find(node => node.textContent === "対応付けを確認");
  assert.match(content(linkBox), /在宅協力/);
  sandbox.reviewAction = async review => {dialog = review; return false;};
  verify.click(); await settle();
  assert.equal(dialog.fields[1][1], "11 / 22");
  assert.match(dialog.description, /患者未確定/);
  assert.equal(posted.length, 2);
  sandbox.reviewAction = async () => true;
  verify.click(); await settle();
  assert.deepEqual(posted[2], ["api/hc/link", {patient: 7, project: 11, confirm_current: true, expected_room: "pair-rev",
    expected_history: -7, expected_patient_version: 3, actor: 1}]);
  sandbox.reviewAction = originalReview;
  // The linked state names the shared room as a group.
  run("mcsLink")(linkBox, {...ledger, mcs: {project_id: 13, patient_name: "見本ホーム", kind: "facility_group", residents: 3}}, async () => {});
  assert.match(content(linkBox), /見本ホーム（MCS ID 13）を施設グループ（入居者3名）として対応付けています。/);
  sandbox.confirm = () => false; sandbox.fetch = () => new Promise(() => {});
  run("hc.enabled = false; state.project = null");
}

function checkVocabularyFallbacks() {
  // A pre-restart server sends no vocabulary; the fallback labels must be the Python table.
  const vocabulary = JSON.parse(process.env.MCS_LOCAL_CHAT_VOCABULARY || "null");
  if (vocabulary === null) return;
  vm.runInContext("hc.vocabulary = {}", sandbox);
  for (const [fn, fallback, table] of [["followupKindLabel", "followupKindFallback", vocabulary.followup_kinds], ["itemKindLabel", "ITEM_KIND_LABELS", vocabulary.item_kinds], ["acquisitionLabel", "acquisitionFallback", vocabulary.acquisition_states], ["requestStatusLabel", "requestStatusFallback", vocabulary.request_statuses]]) {
    const label = vm.runInContext(fn, sandbox);
    for (const [key, expected] of Object.entries(table)) assert.equal(label(key), expected, `${fn}(${key})`);
    // no fallback label the Python table lacks (objects from the vm realm compare as JSON)
    assert.deepEqual(JSON.parse(vm.runInContext(`JSON.stringify(${fallback})`, sandbox)), table, fallback);
  }
  vm.runInContext("hc.vocabulary = undefined", sandbox);
}


async function checkSummaryScreen() {
  // まとめ配信: a rail of slots, count badges that filter the picked slot, and one list of posts ordered by section or by patient.
  const run = code => vm.runInContext(code, sandbox), panel = document.getElementById("panel-view");
  const all = (node, test, out = []) => {if (test(node)) out.push(node); for (const child of node.children || []) all(child, test, out); return out;};
  const cls = name => node => node.className.split(" ").includes(name);
  const entry = (pid, mid, name, summary) => ({project_id: pid, message_id: mid, posted_at: 1764910800 + mid, name, summary});
  const record = {id: 2, slot: "2026-12-05T14:00:00+09:00", since: 1764907200, until: 1764910800, upcoming: null, total: 7, other: 2, attachment_only: 0,
    unfetched: 1, skipped: 0, outside_scope: 0, sections: [
      {key: "med_change", title: "処方の変更", short: "処方変更", icon: "🔄", entries: [entry(2, 13, "見本 太郎", "合成薬Bを増量")]},
      {key: "pharmacy", title: "薬局に関係する内容", short: "薬局", icon: "💊", entries: [entry(1, 10, "合成 <b>花子</b>", "合成薬Aの残薬確認"), entry(2, 11, "見本 太郎", null)]},
      {key: "admission", title: "入院の連絡", short: "入院", icon: "🏥", entries: [entry(1, 12, "合成 <b>花子</b>", "合成病院へ入院")]}]};
  const quiet = {...record, id: 1, slot: "2026-12-05T13:00:00+09:00", total: 0, other: 0, unfetched: 0, sections: []};
  const morning = {...quiet, morning_brief: {date: "2026-12-05", rows: [
    {kind: "visit", project_id: 1, project_ids: [1, 3], name: "合成 花子", visit_time: "09:30", reason: "直近の投稿あり"},
    {kind: "action", project_id: 2, name: "見本 太郎", reason: "自分宛返信記録なし"}],
    counts: {ocr_unacknowledged: 2}, ocr_partial: true}};
  const asked = [], opened = [], realOpen = sandbox.openMcs, realMessage = sandbox.openLinkedMessage;
  sandbox.searchAnswer = {items: [], truncated: false, coverage: {range_complete: false, rooms_incomplete: 2, body_unavailable: 3, ocr_pending: 4}};
  sandbox.api = async (kind, values) => {
    if (kind === "search-all") return sandbox.searchAnswer;
    asked.push([kind, values.cursor]);
    return values.cursor ? {items: [quiet], next_cursor: null} : {items: [record], next_cursor: "2"};
  };
  sandbox.openMcs = async id => {opened.push([id]);};
  sandbox.openLinkedMessage = async (id, mid) => {opened.push([id, mid]);};
  try {
    await run("showSummaries()");
    const slots = () => all(panel, cls("summary-slot")), rows = () => all(panel, cls("summary-row"));
    const count = label => all(panel, cls("summary-count")).find(node => content(node).includes(label));
    const placed = () => rows().map(node => [node.dataset.section, find(node, cls("summary-who")).textContent]);
    assert.deepEqual(slots().map(node => node.children.map(child => child.textContent)), [["14:00", "7件", "🔄💊🏥"]]);
    // By section: the posts in the sections' order, each led by its section's icon; a rule marks where the section changes.
    assert.deepEqual(placed(), [["med_change", "見本 太郎"], ["pharmacy", "合成 <b>花子</b>"], ["pharmacy", "見本 太郎"], ["admission", "合成 <b>花子</b>"]]);
    assert.deepEqual(rows().map(node => cls("summary-row-break")(node)), [false, true, false, true]);
    // The icon alone is drawn, and its section's full name is the tooltip; the count badge pairs the icon with its short name.
    const badge = find(rows()[0], cls("summary-badge"));
    assert.equal(badge.textContent, "🔄"); assert.equal(badge.title, "処方の変更");
    assert.deepEqual(count("処方変更").children.map(child => child.textContent), ["🔄", "処方変更", "1"]); assert.equal(count("処方変更").title, "処方の変更");
    // Staff text is drawn as text; a missing summary says so and never reads as "nothing happened". What was not read is said.
    assert.match(content(rows()[2]), /要約なし（本文を確認してください）/);
    assert.match(content(find(panel, cls("summary-notes"))), /本文未取得 1件（内容は未確認）/);
    await find(rows()[2], cls("summary-who")).onclick(); assert.deepEqual(opened, [[2, 11]]);
    assert.match(content(rows()[2]), /MCS ID 2/);
    // Counts that list nothing are plain badges; the others narrow the list and release it again.
    assert.equal(count("その他").tagName, "span"); assert.equal(count("本文未取得").tagName, "span");
    count("入院").onclick(); assert.deepEqual(placed(), [["admission", "合成 <b>花子</b>"]]);
    count("入院").onclick(); assert.equal(rows().length, 4);
    // By patient: the same rows gathered patient by patient, in the order the sections first name each one.
    find(panel, node => node.className === "tab" && node.textContent === "患者ごと").onclick();
    assert.deepEqual(placed(), [["pharmacy", "見本 太郎"], ["med_change", "見本 太郎"], ["pharmacy", "合成 <b>花子</b>"], ["admission", "合成 <b>花子</b>"]]);
    assert.deepEqual(rows().map(node => cls("summary-row-break")(node)), [false, false, true, false]);
    // Older slots join the rail; the arrow keys move the pick, and an empty slot says nothing arrived.
    await find(panel, cls("load-more")).onclick();
    assert.deepEqual(asked, [["summaries", null], ["summaries", "2"]]);
    assert.equal(document.activeElement, slots()[1], "focus the first added slot without changing the picked summary");
    assert.deepEqual(slots().map(node => node.children[1].textContent), ["7件", "新着の記録なし"]);
    assert.equal(rows().length, 4, "loading more keeps the picked slot");
    // The arrows start from the slot that holds the focus, which Tab can move away from the picked one.
    find(panel, cls("summary-slots")).onkeydown({key: "ArrowUp", target: slots()[1], preventDefault() {}});
    assert.equal(document.activeElement, slots()[0]); assert.equal(rows().length, 4);
    find(panel, cls("summary-slots")).onkeydown({key: "ArrowDown", preventDefault() {}});
    assert.equal(document.activeElement, slots()[1]);
    assert.match(content(panel), /13:00 のまとめ[\s\S]*この時間帯に記録された新しい投稿はありません。/);
    assert.equal(count("新着").tagName, "span"); assert.equal(rows().length, 0);
    for (const [key, target] of [["Home", 0], ["End", 1]]) {
      find(panel, cls("summary-slots")).onkeydown({key, preventDefault() {}});
      assert.equal(document.activeElement, slots()[target]);
    }
    // Moving across the phone strip or picking a different time wins over a late page or retry.
    const more = () => find(panel, cls("load-more"));
    let resolve, reads = 0;
    sandbox.api = async (kind, values) => {
      if (!values.cursor) return {items: [record, quiet], next_cursor: "1"};
      reads += 1;
      return new Promise(done => {resolve = done;});
    };
    await run("showSummaries()");
    let left = 100;
    more().getBoundingClientRect = () => ({top: 50, left});
    const earlier = more().onclick();
    assert.equal(more().getAttribute("aria-busy"), "true");
    await more().onclick();
    assert.equal(reads, 1);
    left += 80;
    resolve({items: [{...quiet, slot: "2026-12-05T12:00:00+09:00"}], next_cursor: "0"});
    await earlier;
    assert.equal(slots().length, 3);
    assert.equal(document.activeElement, more(), "horizontal scrolling must not jump to an earlier slot");
    sandbox.api = async () => {throw new Error("合成の失敗");};
    const failed = more().onclick();
    slots()[1].focus(); slots()[1].onclick();
    await failed;
    assert.equal(document.activeElement, slots()[1]);
    assert.equal(slots()[1].getAttribute("aria-current"), "true");
    assert.equal(more().getAttribute("aria-busy"), null);
    assert.equal(all(panel, cls("read-problem")).length, 1);
    sandbox.api = async () => ({items: [], next_cursor: null});
    await more().onclick();
    assert.equal(more().hidden, true);
    assert.equal(all(panel, cls("read-problem")).length, 0);
    assert.match(content(document.activeElement), /表示できるまとめはここまで/);
    // The service can skip an entire page of unreadable records and still return a cursor.
    sandbox.api = async (_, query) => query.cursor ? {items: [quiet], next_cursor: null} : {items: [], next_cursor: "2"};
    await run("showSummaries()");
    assert.equal(find(panel, cls("summary-layout")).hidden, false);
    assert.equal(more().hidden, false);
    await more().onclick();
    assert.equal(slots()[0].getAttribute("aria-current"), "true");
    sandbox.api = async kind => kind === "search-all" ? sandbox.searchAnswer : ({items: [morning], next_cursor: null});
    await run("showSummaries()");
    const brief = find(panel, cls("summary-brief"));
    assert.equal(rows().length, 0);
    assert.match(content(brief), /朝の確認事項[\s\S]*09:30 訪問[\s\S]*直近の投稿あり[\s\S]*自分宛返信記録なし/);
    assert.match(content(brief), /配信全体[\s\S]*2件以上/);
    assert.match(content(brief), /MCS ID 1 \/ 3/);
    assert.match(find(brief, cls("summary-who")).getAttribute("aria-label"), /MCS ID 1 \/ 3/);
    await find(brief, cls("summary-who")).onclick(); assert.deepEqual(opened, [[2, 11], [1]]);

    find(panel, node => node.className.split(" ").includes("tab") && node.textContent === "全患者MCS検索").onclick();
    const searchBox = find(panel, cls("summary-search-all"));
    searchBox.querySelector("input").value = "合成";
    searchBox.querySelector("form").onsubmit({preventDefault() {}});
    await tick(); await tick();
    assert.match(content(searchBox), /一致する投稿・OCR記録は見つかりませんでした/);
    assert.match(content(searchBox), /検索できていない部分があります（取得が完了していない部屋2件、本文を取得できていない投稿3件、OCRで検索できない添付4件）。/);
    sandbox.searchAnswer = {items: [{source: "chat", project_id: 1, patient_name: "合成 花子", message_id: 10, sender_name: "合成 職員",
      posted_at_ts: 1764910800, excerpt: "合成の一致"}], truncated: false,
      coverage: {range_complete: false, rooms_incomplete: 0, body_unavailable: 1, ocr_pending: 0}};
    searchBox.querySelector("form").onsubmit({preventDefault() {}});
    await tick(); await tick();
    assert.match(content(searchBox), /1件表示[\s\S]*本文を取得できていない投稿1件/);
  } finally {sandbox.openMcs = realOpen; sandbox.openLinkedMessage = realMessage; delete sandbox.searchAnswer;}
}
async function checkPatientScope() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const select = byId("hc-scope"), outside = byId("scope-outside");
  select.replaceChildren(new Option("全体", "all"), new Option("担当", "mine"), new Option("個人宅", "home"));
  run('hc.enabled = true; hc.scope = "all"; hc.scopeResolved = null; hc.patient = 2; state.lastProject = 12; hc.actor = 8');
  let release;
  const badgeReads = [];
  sandbox.api = async (kind, {scope, badge, actor}) => {
    if (kind === "hc/scope") {
      if (scope === "home") return new Promise(resolve => {release = resolve;});
      return {scope: "mine", projects: [11], patients: [1]};
    }
    if (kind === "followups") {
      badgeReads.push([scope, badge, actor]);
      return {computed: true, counts: {}, outside: {urgent: 0, incomplete: 1}};
    }
  };
  const late = run('applyScope("home")');
  assert.equal(await run('applyScope("mine")'), true);
  release({scope: "home", projects: [12], patients: [2]});
  assert.equal(await late, false);
  assert.equal(byId("scope-name").textContent, "担当");
  select.replaceChildren(new Option("全体", "all"), new Option("施設: さくらホーム", "facility:1"), new Option("ユニット: さくらホーム 東棟", "unit:2"));
  run('syncScopeName("facility:1")');
  assert.equal(byId("scope-name").textContent, "さくらホーム", "the compact label spends its width on the facility name");
  assert.equal(byId("hc-scope").title, "患者の範囲: 施設: さくらホーム");
  run('syncScopeName("unit:2")');
  assert.equal(byId("scope-name").textContent, "さくらホーム 東棟");
  select.replaceChildren(new Option("全体", "all"), new Option("担当", "mine"), new Option("個人宅", "home"));
  run('syncScopeName("mine")');
  run('hc.mode = "patients"');
  await run("refreshNavBadges()");
  assert.deepEqual(badgeReads, [["mine", "counts", 8]], "outside totals share the scoped navigation read");
  assert.match(outside.textContent, /未確定（MCSの投稿に未取得がある部屋 1件）/);
  let staleCount;
  sandbox.api = async kind => kind === "followups"
    ? new Promise(resolve => {staleCount = resolve;}) : {days: []};
  const superseded = run("refreshNavBadges()");
  assert.equal(run('hc.patient == null && state.lastProject == null'), true);
  assert.equal(run('scopeParams().scope'), "mine");
  assert.equal(run('scopeParams().actor'), 8);
  sandbox.api = async () => {throw new Error("synthetic");};
  select.value = "home";
  assert.equal(await run('applyScope("home")'), false);
  assert.equal(select.value, "mine");
  staleCount({computed: true, counts: {}, outside: {urgent: 12, incomplete: 0}});
  await superseded;
  assert.match(outside.textContent, /切り替えられません/);
  run("showOutsideUrgent({computed:true, outside:{urgent:2110, incomplete:3}})");
  assert.match(outside.textContent, /緊急 2110件（MCSの投稿に未取得がある部屋 3件）/);
  run("showOutsideUrgent({computed:true, outside:{urgent:0, incomplete:0}})");
  assert.equal(outside.dataset.quiet, "1");
  run("showOutsideUrgent({computed:true, outside:{urgent:0}})");
  assert.match(outside.textContent, /数えられません/);
  assert.equal(outside.dataset.quiet, undefined);
  run("showOutsideUrgent({computed:false})");
  assert.match(outside.textContent, /集計されていません/);
  const visit = patient => ({visit_id: patient, patient_id: patient, patient_name: "合成患者" + patient, round_id: 12, staff_id: 8, status: "planned"});
  const visits = [visit(1), visit(2)];
  const board = run("dayBoard")("2026-06-16", {items: visits}, {items: [{round_id: 12, visits}]});
  assert.match(content(board), /一部の患者だけ/);
  assert.match(content(board), /合成患者1/);
  assert.doesNotMatch(content(board), /合成患者2/);
  assert.equal(board.querySelectorAll(".visit-card").length, 1);
  assert.equal(board.querySelectorAll(".visit-move-toggle").length, 0);
  const notices = new Element("div");
  sandbox.api = async () => ({items: visits, acked_items: [visits[1]]});
  run("loadNotices")(notices); await tick();
  assert.match(content(notices), /台帳のお知らせ 1件/);
  assert.doesNotMatch(content(notices), /確認済みのお知らせ|合成患者2/);
  await run('applyScope("all")');
  run('hc.actor = null; hc.enabled = false');
}

// A newer list, background or timeline read aborts the one it replaces, and the aborted read never shows as an error.
async function checkSupersededReadsAbort() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id), previousApi = sandbox.api;
  const reads = [], of = kind => reads.filter(read => read.kind === kind);
  const previous = run("JSON.stringify({project: state.project, patients: state.patients, enabled: hc.enabled, scope: hc.scope})");
  sandbox.AbortController = AbortController;
  sandbox.api = (kind, params, {signal = null} = {}) => new Promise((resolve, reject) => {
    reads.push({kind, signal, resolve});
    signal?.addEventListener("abort", () => reject(Object.assign(new Error("合成の中断"), {name: "AbortError"})));
  });
  try {
    run('hc.enabled = false; hc.scope = "all"; state.project = 101; state.patients = []; state.patientListError = null');
    const lists = [run("loadPatients()"), run("loadPatients()")];
    assert.equal(of("patients")[0].signal?.aborted, true, "a newer list read aborts the one in flight");
    assert.equal(of("patients")[1].signal?.aborted, false);
    of("patients")[1].resolve({items: [{project_id: 101, heading: "合成 百一", message_count: 1}], next_cursor: null});
    await Promise.all(lists); await tick();
    assert.equal(run("state.patientListError"), null, "an aborted read is not an error");
    assert.match(content(byId("patients")), /合成 百一/);
    const contexts = [run("loadPatientContext(101)"), run("loadPatientContext(101)")];
    assert.equal(of("context")[0].signal?.aborted, true, "a newer patient context read aborts the one in flight");
    of("context")[1].resolve({sections: []});
    await Promise.all(contexts); await tick();
    assert.doesNotMatch(content(byId("patient-context")), /背景情報を取得できませんでした/);
    const timeline = run("loadTimeline()");
    run("clearTimeline()");
    assert.equal(of("timeline")[0].signal?.aborted, true, "leaving the timeline aborts its read");
    await timeline; await tick();
    assert.doesNotMatch(content(byId("timeline-status")), /取得できませんでした/);
  } finally {
    sandbox.api = previousApi;
    delete sandbox.AbortController;
    byId("patients").replaceChildren();
    run(`({project: state.project, patients: state.patients, enabled: hc.enabled, scope: hc.scope} = ${previous})`);
  }
}

// The 今日 screen and the nav bar share one follow-ups read: the bar's count comes from the list's counts.
async function checkTodayCountFromList() {
  const run = code => vm.runInContext(code, sandbox), previousApi = sandbox.api, asked = [];
  const previous = run("JSON.stringify({mode: hc.mode, navLoaded: hc.navLoaded, navCounts: hc.navCounts})");
  run('hc.enabled = false; hc.todayKind = "task"; hc.mode = "today"; hc.navLoaded = false; hc.navCounts = {today: null, visits: null}');
  sandbox.api = async kind => {
    asked.push(kind);
    if (kind === "followups") return {items: [], next_cursor: null, not_counted: [], counts: {signal: 2, task: 1}};
    return {items: []};
  };
  try {
    run("renderScreenNav()");
    await run("showToday()");
    await tick();
    assert.deepEqual(asked.filter(kind => kind === "followups"), ["followups"], "the bar does not read the follow-ups a second time");
    const today = document.getElementById("hc-modes").children.find(node => node.screenKey === "today");
    assert.match(content(today), /確認項目 3件/, "the count is the scope's total, whatever the list's kind filter");
  } finally {
    sandbox.api = previousApi;
    run(`hc.todayKind = ""; ({mode: hc.mode, navLoaded: hc.navLoaded, navCounts: hc.navCounts} = ${previous})`);
  }
}

// Daily screens: patients are named by name (an ID only tells two same-named patients apart), unfinished reads say so,
// notices needing action are not buried, the list's place survives a return, and one name per recorded state.
async function checkDailyWorkUx() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id), previousApi = sandbox.api;
  residentSession();
  run('hc.enabled = true; hc.todayKind = ""; hc.actor = 1; hc.scope = "all"; hc.todayPlaces = new Map()');
  const item = id => ({item_id: id.repeat(32), kind: "task", project_id: 1, message_id: 100, patient_name: "合成 花子",
    reason: "合成の理由", first_seen_at: 1793491200, last_seen_at: 1793491200, opened_at: 1793491200});
  let carry = {items: [{project_id: 1, message_id: 100, patient_name: "合成 花子", posted_at_ts: 1793491200},
    {project_id: 3, message_id: 300, patient_name: "合成 太郎", posted_at_ts: 1793494800},
    {project_id: 4, message_id: 400, patient_name: "合成 次郎", posted_at_ts: null}]};
  // A second 合成 太郎 (another room) arrives with the work items, after the carried posts are drawn.
  const namesake = {...item("d"), project_id: 5, message_id: 500, patient_name: "合成 太郎"};
  let notices = {items: [{notice_id: 1, patient_id: 7, patient_name: "合成 一郎", priority: "high", label: "合成の知らせ"},
    {notice_id: 2, patient_id: 8, patient_name: "合成 二郎", priority: "normal", label: "合成の知らせ"}], acked_items: []};
  const reads = [];
  let failSecondPage = false;
  sandbox.api = async (kind, params = {}) => {
    reads.push([kind, params.cursor || null]);
    if (kind === "ops/closing.carryover") {if (carry instanceof Error) throw carry; return carry;}
    if (kind === "hc/notices") {if (notices instanceof Error) throw notices; return notices;}
    if (kind === "followups" && failSecondPage && params.cursor === "p2") throw new Error("合成の失敗");
    if (kind === "followups") return params.cursor === "p2" ? {items: [item("b")], next_cursor: "p3", not_counted: []}
      : params.cursor === "p3" ? {items: [item("c")], next_cursor: null, not_counted: []}
      : {items: [item("a"), namesake], next_cursor: "p2", not_counted: []};
    return {items: []};
  };
  try {
    await run("showToday()"); await tick(); await tick();
    const page = byId("panel-view");
    const carried = page.querySelectorAll("button").map(node => node.textContent).filter(text => /の投稿$/.test(text));
    assert.equal(carried.length, 3);
    assert.match(carried[0], /^合成 花子　.+の投稿$/);
    assert.doesNotMatch(carried[0], /MCS ID|#/);
    assert.match(carried[1], /^合成 太郎（MCS ID 3）　/, "a line drawn before its namesake arrived is named again");
    assert.equal(carried[2], "合成 次郎　投稿日時未取得の投稿");
    assert.match(content(page.querySelector(".today-items")), /合成 太郎（MCS ID 5）/);
    assert.doesNotMatch(content(page.querySelector(".today-items")), /MCS ID 1/);
    // Notices needing action are named above the list and lead to the notices.
    const band = page.querySelector(".today-notice-band");
    assert.equal(band.hidden, false);
    const toNotices = button(band, "要対応のお知らせ 1件");
    toNotices.onclick();
    assert.equal(document.activeElement.textContent, "台帳のお知らせ 2件");
    // Opening an item after reading three pages, then coming back, reads the same pages again and refocuses that item.
    await button(page, "さらに表示").onclick(); await tick();
    await button(page, "さらに表示").onclick(); await tick();
    const third = page.querySelectorAll(".work-item-head").at(-1);
    const opened = [];
    sandbox.openLinkedMessage = (project, message) => opened.push([project, message]);
    third.onclick();
    assert.deepEqual(opened, [[1, 100]]);
    reads.length = 0;
    await run("showToday()"); await tick();
    assert.deepEqual(reads.filter(([kind]) => kind === "followups").map(([, cursor]) => cursor), [null, "p2", "p3"]);
    const back = byId("panel-view").querySelectorAll(".work-item-head");
    assert.equal(back.length, 4);
    assert.equal(document.activeElement, back[3], "focus returns to the item that was opened");
    // The return is used once: a later redraw does not pull focus back to it.
    document.activeElement = null;
    await run("showToday()"); await tick();
    assert.equal(document.activeElement, null);
    // Opened from the statistics' unread notices: the notices, once drawn, take the focus like 「お知らせへ」.
    await run("showToday({focusNotices: true})"); await tick(); await tick();
    assert.equal(document.activeElement?.textContent, "台帳のお知らせ 2件");
    // A re-read that fails part way says so and offers to read again; the pages to read again are kept.
    failSecondPage = true;
    await run("showToday()"); await tick(); await tick();
    const reread = byId("panel-view").querySelectorAll(".read-problem").find(node => /続きを読み直せませんでした。/.test(content(node)));
    assert.ok(reread, "a failed re-read is not silent");
    assert.equal(run("todayPlace().pages"), 3);
    failSecondPage = false; reads.length = 0;
    await button(reread, "もう一度読み込む").onclick(); await tick(); await tick();
    assert.deepEqual(reads.filter(([kind]) => kind === "followups").map(([, cursor]) => cursor), [null, "p2", "p3"]);
    assert.ok(!byId("panel-view").querySelectorAll(".read-problem").some(node => /続きを読み直せませんでした/.test(content(node))));
    // One patient's two rooms are one patient by the room pair or the ledger patient; a ledger patient number never
    // matches a room number, and rooms with neither stay one person each.
    run("todayNames.clear(); todayLabels.clear()");
    run(`noteTodayNames([{project_id: 21, patient_id: 5, patient_name: "合成 二部屋"}, {project_id: 22, patient_id: 5, patient_name: "合成 二部屋"},
      {project_id: 5, patient_name: "合成 番号"}, {project_id: 23, patient_id: 5, patient_name: "合成 番号"},
      {project_id: 24, patient_name: "合成 部屋"}, {project_id: 25, patient_name: "合成 部屋"}])`);
    assert.equal(run('todayPatient({project_id: 22, patient_id: 5, patient_name: "合成 二部屋"})'), "合成 二部屋");
    assert.equal(run('todayPatient({project_id: 5, patient_name: "合成 番号"})'), "合成 番号（MCS ID 5）");
    assert.equal(run('todayPatient({project_id: 25, patient_name: "合成 部屋"})'), "合成 部屋（MCS ID 25）");
    // A failed carry-over read offers a retry, like the other sections; a failed notice read hides the band.
    carry = Object.assign(new Error("合成の失敗"), {});
    notices = new Error("合成の失敗");
    await run("showToday()"); await tick(); await tick();
    const problem = byId("panel-view").querySelector(".read-problem");
    assert.match(content(problem), /前の締めで未確認の投稿を読み込めませんでした。/);
    carry = {items: []};
    await button(problem, "もう一度読み込む").onclick(); await tick();
    assert.equal(byId("panel-view").querySelector(".read-problem")?.problemLabel?.textContent?.includes("前の締め") ?? false, false);
    assert.equal(byId("panel-view").querySelector(".today-notice-band").hidden, true);
    // One name per recorded state, in the list, the round and the closing review.
    assert.equal(run('workItemState({a: {action: "deferred", marked_at: 2}, b: {action: "confirmed", marked_at: 1}})'), "まとめへ移動済み");
    assert.equal(run('workItemState({a: {action: "external_done", marked_at: 1}})'), "MCSの外で対応済み");
    assert.equal(run('workItemState({a: {action: "confirmed", marked_at: 1}})'), "確認済み");
    assert.deepEqual(JSON.parse(JSON.stringify(run("closingFields")({confirmed: 1, assigned: 0, deferred: 2, external_done: 3, unconfirmed: 4}).map(([name]) => name))),
      ["確認済み", "担当あり", "まとめへ移動済み", "MCSの外で対応済み", "未確認"]);
  } finally {
    sandbox.api = previousApi;
    delete sandbox.openLinkedMessage;
    run('hc.resident = false; hc.user = null; hc.enabled = false; hc.actor = null; hc.todayPlaces = new Map()');
  }
  // The day's staff filter starts on the operator when they have something that day, and a choice carries to the next day.
  run('hc.actor = 2; hc.dayStaff = undefined');
  const visit = (id, staff) => ({visit_id: id, patient_id: id, patient_name: "合成患者" + id, staff_id: staff,
    staff_name: "合成職員" + staff, status: "planned", start_time: "10:00"});
  const day = run("dayBoard")("2026-06-16", {items: [visit(1, 1), visit(2, 2)]}, {items: []});
  assert.equal(day.querySelectorAll(".visit-card").length, 1);
  assert.match(content(day.querySelector(".day-visits")), /合成患者2/);
  assert.doesNotMatch(content(day.querySelector(".day-visits")), /合成患者1/);
  button(day.querySelector(".day-staff"), "合成職員1").onclick(); await tick();
  const next = run("dayBoard")("2026-06-17", {items: [visit(3, 1), visit(4, 2)]}, {items: []});
  assert.match(content(next.querySelector(".day-visits")), /合成患者3/);
  assert.doesNotMatch(content(next.querySelector(".day-visits")), /合成患者4/);
  const absent = run("dayBoard")("2026-06-18", {items: [visit(5, 2), visit(6, 3)]}, {items: []});
  assert.match(content(absent.querySelector(".day-visits")), /合成患者5[\s\S]*合成患者6/, "a chosen person absent that day shows everyone");
  run('hc.actor = 3');
  const other = run("dayBoard")("2026-06-18", {items: [visit(7, 2), visit(8, 3)]}, {items: []});
  assert.doesNotMatch(content(other.querySelector(".day-visits")), /合成患者7/, "another operator does not inherit the choice");
  run('hc.actor = null; hc.dayStaff = undefined');
  // The next visit leads the patient's visits, told apart from "none" and from an answer without it.
  const line = data => content(run("nextVisitLine")(data));
  assert.match(line({items: [], next_visit: {visit_date: "2026-06-20", start_time: "09:30"}}), /次の訪問[\s\S]*09:30/);
  assert.match(line({items: [], next_visit: {visit_date: "2026-06-20", start_time: null}}), /時刻未定/);
  assert.match(line({items: [], next_visit: null}), /予定なし/);
  assert.match(line({items: []}), /確認できませんでした/);
}
async function checkTodayScreen() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const asked = [];
  run('hc.enabled = false; hc.todayKind = ""; hc.resident = false; hc.user = null');
  const item = {item_id: "a".repeat(32), kind: "task", project_id: 1, message_id: 100, patient_name: "合成 花子", reason: "依頼の期限が近いか過ぎています", first_seen_at: 1793491200, last_seen_at: 1793491200, opened_at: 1793491200};
  sandbox.api = async (kind, params) => {
    asked.push([kind, params.cursor || null]);
    if (!params.cursor) return {items: [item], next_cursor: "next", not_counted: [{project_id: 2, patient_name: "合成 太郎", fetch_state: "incomplete", fetch_reason_label: "合成の理由", history_floor: -1, last_complete_fetch: null}]};
    return {items: [{...item, item_id: "b".repeat(32), patient_name: "合成 次郎"}], next_cursor: null, not_counted: []};
  };
  await run("showToday()");
  const page = byId("panel-view");
  const todayText = content(page);
  assert.ok(todayText.indexOf("依頼") < todayText.indexOf("合成 花子")
    && todayText.indexOf("合成 花子") < todayText.indexOf("場所:")
    && todayText.indexOf("場所:") < todayText.indexOf("理由:")
    && todayText.indexOf("理由:") < todayText.indexOf("経過:")
    && todayText.indexOf("経過:") < todayText.indexOf("状態:"), "work item fields keep their shared order");
  // Patients whose fetch is incomplete are listed apart with the patient list's fetch label, never as zero.
  assert.match(content(page), /MCSの投稿に未取得がある部屋 1件[\s\S]*確認項目の集計に含まれていない[\s\S]*合成 太郎[\s\S]*一部未取得（合成の理由）/);
  assert.equal(page.querySelector(".help-trigger").getAttribute("aria-label"), "MCSの確認項目の説明");
  const more = page.querySelectorAll("button").find(node => node.textContent === "さらに表示");
  const extra = more.onclick();
  assert.equal(more.getAttribute("aria-busy"), "true");
  assert.equal(more.textContent, "読み込み中…");
  await more.onclick();
  const reading = byId("followup-filter");
  reading.focus();
  await extra;
  assert.equal(document.activeElement, reading, "do not take focus back from the filter while appending work items");
  assert.deepEqual(asked, [["followups", null], ["followups", "next"]]);
  assert.match(content(page), /合成 次郎/);
  assert.equal((content(page).match(/MCSの投稿に未取得がある部屋/g) || []).length, 1, "a later page keeps the first page's uncounted list");
  reading.value = "urgent";
  reading.onchange();
  await tick();
  assert.equal(document.activeElement, byId("followup-filter"));
  assert.equal(byId("followup-filter").value, "urgent");
  run('hc.todayKind = ""');
  sandbox.api = async () => ({items: [], next_cursor: null, not_counted: []});
  await run("showToday()");
  assert.match(content(byId("panel-view")), /この条件に合う確認項目は見つかりませんでした。/);
  assert.doesNotMatch(content(byId("panel-view")), /MCSの投稿に未取得がある部屋|ありません/);
  const idle = [];
  sandbox.requestIdleCallback = step => idle.push(step);
  try {
    const sources = Array.from({length: 119}, (_, index) => ({project_id: index + 1,
      patient_name: "合成 記録" + index, fetch_state: "incomplete"}));
    sandbox.api = async () => ({items: [], not_counted: sources});
    await run("showToday()");
    const old = page.querySelector(".hc-today");
    const started = old.querySelectorAll(".uncounted-patient").length;
    assert.ok(started > 0 && started < sources.length);
    assert.match(content(old), /MCSの投稿に未取得がある部屋 119件/);
    old.isConnected = false;
    sandbox.api = async () => ({items: [], not_counted: sources.slice(0, 90)});
    await run("showToday()");
    while (idle.length) idle.shift()();
    assert.equal(old.querySelectorAll(".uncounted-patient").length, started);
    assert.equal(page.querySelectorAll(".uncounted-patient").length, 90);
    assert.equal(page.querySelector(".today-uncounted").getAttribute("aria-busy"), null);
  } finally {delete sandbox.requestIdleCallback;}
  // A snapshot from before the follow-up table existed says the follow-ups are not computed yet, not "none".
  sandbox.api = async () => ({items: [], next_cursor: null, computed: false, not_counted: []});
  await run("showToday()");
  assert.match(content(byId("panel-view")), /確認項目はまだ集計されていません。/);
  assert.doesNotMatch(content(byId("panel-view")), /見つかりませんでした/);
  // Without a resident staff session the write buttons do not appear, even when the ledger is on.
  run("hc.enabled = true");
  await run("showToday()");
  assert.equal(byId("panel-view").querySelectorAll("button").filter(node => node.textContent === "確認した").length, 0);
  // In a resident staff session, marks that cannot be read are said so; marks that were read disable their button.
  residentSession();
  let marksFail = true;
  sandbox.api = async kind => {
    if (kind === "followups") return {items: [item], next_cursor: null, not_counted: []};
    if (kind === "ops/round.marks") return {items: []};
    if (marksFail) throw new Error("x");
    return {items: [{item_id: item.item_id, action: "confirmed", marked_at: item.last_seen_at + 60}]};
  };
  await run("showToday()");
  assert.match(content(byId("panel-view")), /確認操作の記録を取得できませんでした。/);
  marksFail = false;
  await run("showToday()");
  const buttons = byId("panel-view").querySelectorAll("button").filter(node => /確認した|^確認済み$/.test(node.textContent));
  assert.deepEqual(buttons.map(node => [node.textContent, node.disabled]), [["確認済み", true]]);
  assert.doesNotMatch(content(byId("panel-view")), /取得できませんでした/);
  // A priority change (a due date passing) moves last_seen_at but not opened_at: the mark still counts.
  sandbox.api = async kind => kind === "followups"
    ? {items: [{...item, last_seen_at: item.last_seen_at + 86400}], next_cursor: null, not_counted: []}
    : kind === "ops/round.marks" ? {items: []}
    : {items: [{item_id: item.item_id, action: "confirmed", marked_at: item.last_seen_at + 60}]};
  await run("showToday()");
  const kept = byId("panel-view").querySelectorAll("button").filter(node => /確認した|^確認済み$/.test(node.textContent));
  assert.deepEqual(kept.map(node => [node.textContent, node.disabled]), [["確認済み", true]]);
  // The item id survives a close and reopen: a mark made before the latest reopen leaves the button usable.
  const reopened = {...item, last_seen_at: item.last_seen_at + 3600, opened_at: item.opened_at + 3600};
  sandbox.api = async kind => kind === "followups" ? {items: [reopened], next_cursor: null, not_counted: []}
    : kind === "ops/round.marks" ? {items: []}
    : {items: [{item_id: item.item_id, action: "confirmed", marked_at: item.last_seen_at + 60}]};
  await run("showToday()");
  const again = byId("panel-view").querySelectorAll("button").filter(node => /確認した|^確認済み$/.test(node.textContent));
  assert.deepEqual(again.map(node => [node.textContent, node.disabled]), [["確認した", false]]);
  assert.equal(byId("panel-view").querySelectorAll("button").some(node => node.textContent === "巡回をはじめる"), true);
  // The full-screen round is one item at a time, with progress at the top, actions at the bottom and one-step undo.
  const first = {...item}, second = {...item, item_id: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", message_id: 101};
  sandbox.api = async (kind, params) => {
    if (kind === "followups") return {items: [first, second], next_cursor: null, not_counted: [], snapshot: {generated_at: 0}};
    if (kind === "hc/followup-marks") return {items: []};
    if (kind === "ops/round.marks") return {items: []};
    if (kind === "ops/closing.carryover") return {count: 0, items: []};
    if (kind === "ops/closing.history") return {items: []};
    if (kind === "ops/receipt") return {receipt: {outcome: "applied"}};
    if (kind === "evidence") return {message: {message_id: params.message, project_id: params.project, patient_name: "合成 花子", body_text: "合成本文", body_state: "full", stamps: [], metadata_flags: []}};
    if (kind === "thread") return {items: []};
    return {items: []};
  };
  let command = 0;
  sandbox.opsPost = async (route, body) => route.endsWith("preview")
    ? {payload: {...body, command_id: `cmd-${++command}`}, payload_hash: "hash"}
    : {receipt: {command_id: body.payload.command_id, payload_hash: body.payload_hash}};
  await run("showToday()");
  button(byId("panel-view"), "巡回をはじめる").onclick();
  await tick(); await tick();
  let round = document.body.querySelector(".round-screen");
  assert.ok(round, "round overlay opens");
  assert.match(content(round), /残り 2 件（1\/2）/);
  assert.match(content(round), /合成本文/);
  assert.equal(round.children.at(-1).className, "round-actions");
  // A browser supplies a NodeList. It can be iterated but does not implement Array#map.
  const confirmOne = button(round, "確認した");
  const query = round.querySelectorAll.bind(round);
  round.querySelectorAll = selector => selector === "button" ? query(selector).values() : query(selector);
  confirmOne.onclick();
  round.querySelectorAll = query;
  await tick(); await tick(); await tick();
  assert.match(content(round), /残り 1 件（1\/1）/);
  const undo = button(round, "やり直す");
  assert.equal(undo.disabled, false);
  undo.onclick();
  await tick(); await tick(); await tick();
  round = document.body.querySelector(".round-screen");
  assert.match(content(round), /残り 2 件（1\/2）/);
  // The last item remains reversible. A targeted reply shows its root and the other replies only.
  const regular = sandbox.api;
  sandbox.api = async (kind, params) => {
    if (kind === "evidence" && params.message === second.message_id) {
      const answer = await regular(kind, params);
      Object.assign(answer.message, {parent_id: 700, parent_available: true});
      return answer;
    }
    if (kind === "thread" && params.message === 700) {
      const row = id => ({message_id: id, parent_id: 700, project_id: params.project, body_state: "full", body_text: "合成の返信" + id});
      return params.cursor ? {items: [row(701), row(second.message_id)]} : {items: [row(707)], next_cursor: "more"};
    }
    return regular(kind, params);
  };
  await button(round, "確認した").onclick(); await tick();
  assert.match(content(round), /確認する返信 · #101[\s\S]*元の投稿 · #700/);
  await button(round, "以前の返信を表示").onclick();
  assert.match(content(round), /合成の返信701[\s\S]*合成の返信707/);
  assert.doesNotMatch(content(round), /合成の返信101/);
  await button(round, "確認した").onclick(); await tick();
  assert.match(content(round), /残り 0 件[\s\S]*今回の巡回で2件を記録しました/);
  assert.doesNotMatch(content(round), /1\/0/);
  assert.ok(content(round.querySelector(".round-last")).includes("#101"));
  await button(round, "やり直す").onclick(); await tick();
  assert.match(content(round), /残り 1 件（1\/1）[\s\S]*確認する返信 · #101/);
  sandbox.api = regular;
  button(round, "巡回を終える").onclick();
  assert.equal(document.body.querySelector(".round-screen"), null);
  run('hc.resident = false; hc.user = null; hc.enabled = false');
}
async function checkLoopAdoptionCard() {
  const run = code => vm.runInContext(code, sandbox);
  residentSession();
  run('hc.enabled = true; hc.todayKind = ""; state.project = null');
  const loop = {item_id: "c".repeat(32), kind: "loop", project_id: 1, message_id: 100,
                patient_name: "合成 花子", reason: "合成の依頼候補があります", first_seen_at: 1793491200,
                last_seen_at: 1793491200, opened_at: 1793491200};
  sandbox.api = async (kind, params) => {
    if (kind === "followups") return {items: [loop], next_cursor: null, not_counted: [], snapshot: {generated_at: 0}};
    if (kind === "item") {
      assert.equal(params.id, loop.item_id);
      return {item: {project_id: 1, message_id: 100,
        loop_candidate: {artifact_id: 9, description: "合成の訪問確認", adoption_eligible: true},
        evidence: [{kind: "loop_evidence", source: "Loop候補の引用", text: "木曜の訪問日を確認してください"}]}};
    }
    if (kind === "patients") return {items: [{project_id: 1, heading: "合成 花子", message_count: 1}], next_cursor: null};
    if (kind === "evidence") {
      assert.equal(params.project, 1); assert.equal(params.message, 100);
      return {message: {project_id: 1, message_id: 100, sender_name: "合成 看護師", posted_at_ts: 1793491200,
        body_text: "木曜の訪問日を確認してください", body_state: "full", body_complete: true}};
    }
    if (kind === "ops/closing.carryover") return {count: 0, items: []};
    return {items: [], next_cursor: null};
  };
  await run("showToday()");
  const adopt = button(document.getElementById("panel-view"), "このやり取りを依頼にする");
  assert.ok(adopt, "loop cards expose the local adoption action");
  adopt.onclick({stopPropagation() {}});
  await settle();
  // The request form belongs to the patient's room, so adopting opens that room first.
  assert.equal(run("state.project"), 1);
  const form = requestForm();
  assert.equal(form.title.value, "合成の訪問確認");
  assert.match(content(form.form), /Loop候補の根拠/);
  assert.match(content(form.form), /木曜の訪問日を確認してください/);
  assert.match(content(form.form), /候補と元の投稿が同じ依頼であることを確認しました/);
  const source = find(form.form, child => child.className === "request-source");
  assert.ok(source, "the adoption form can open the source post without leaving the form");
  source.open = true;
  await source.listeners.toggle();
  await settle();
  assert.match(content(source), /合成 看護師/);
  assert.match(content(source), /木曜の訪問日を確認してください/);
  // Sending without the match confirmation is refused before any preview.
  const body = vm.runInContext("requestBody", sandbox);
  const request = {mode: "create", project: 1, sourceMessageId: 100, loop: {artifact_id: 9},
    loopConfirmed: {checked: false}, title: {value: "合成の訪問確認"}, assignee: {value: ""}, due: {value: ""}, reason: {value: "合成の理由"}};
  assert.throws(() => body(request), /loop_match_required/);
  request.loopConfirmed.checked = true;
  const sent = body(request);
  assert.equal(sent.loop_artifact_id, 9);
  assert.equal(sent.loop_match_confirmed, true);
  run('hc.resident = false; hc.user = null; hc.enabled = false; state.project = null');
}
async function checkCooperationScreens() {
  const run = code => vm.runInContext(code, sandbox), main = document.getElementById("panel-view");
  if (!run("Boolean(hc.modules.pharmacy)")) return;
  run('hc.enabled = true; hc.meta.modules = [{name: "pharmacy"}]');
  assert.equal(Boolean(run('hcScreens.items["pharmacy.cooperation"].available()')), true, "the cooperation screen is reachable with the module on");
  const requested = {case_id: 3, patient_id: 1, patient_name: "合成 花子", status: "requested", requested_at: "", reason: "合成の代行依頼"};
  sandbox.api = async (kind, params) => {
    if (kind === "hc/pharmacy/cooperation/enrollments") return {items: [{patient_id: 1, patient_name: "合成 花子", status: "preparing", management_no: "", profile_missing: ["管理番号"]}]};
    if (kind === "hc/pharmacy/cooperation/cases") return params.status === "requested" ? {items: [requested], more: false} : {items: [], more: false};
    if (kind === "hc/pharmacy/cooperation/events/unlinked") return {items: [], more: false};
    if (kind === "hc/pharmacy/cooperation/settlement") {
      assert.equal(params.month, "2026-11");
      return {items: [{case_id: 3, patient_id: 1, patient_name: "合成 花子", status: "reported", management_no: "K-1", base_amount: 5000,
        transport_amount: 300, settlement_amount: 7800, settlement_status: "unconfirmed", version: 1}],
        case_count: 1, settlement_total: 7800, transport_total: 300, unconfirmed: 1};
    }
    if (kind === "hc/pharmacy/cooperation/performance") {
      assert.deepEqual([params.month, params.months], ["2026-11", 3]);
      return {record: {active_patients: 1, medical_patients: 1, care_patients: 0, unknown_insurance_patients: 0, request_count: 1, accepted_count: 0,
        declined_count: 0, direct_contact_count: 0, nonbillable_count: 0, same_day_report_rate: null, incident_counts: {accident: 0}}, text: "合成の実績報告"};
    }
    throw new Error(`unexpected ${kind}`);
  };
  await run('showCooperationScreen({month: "2026-11"})'); await settle();
  const screen = content(main);
  assert.match(screen, /滞留の案件[\s\S]*患者未確定の投稿[\s\S]*制度利用の患者[\s\S]*手続き不足/);
  assert.match(screen, /合成の代行依頼/);
  assert.match(screen, /契約・患者説明・職種説明・初回文書・管理番号/);
  assert.match(screen, /合計 1件・精算額 7,800円（交通費 300円を含む）・未確認 1件/);
  assert.match(screen, /登録患者 1人（医療1・介護0・不明0）[\s\S]*合成の実績報告/);
  assert.deepEqual(main.querySelectorAll(".tab").map(node => node.textContent), ["対応", "利用患者", "精算・報告"]);
  // A patient name opens the register through the same screen change as other patient links.
  const savedSetScreen = sandbox.setScreen, moves = [];
  sandbox.setScreen = (key, options) => {moves.push([key, options]);};
  button(main, "合成 花子").onclick();
  assert.equal(JSON.stringify(moves), JSON.stringify([["patients", {patient: 1, tab: "edit", section: "cooperation"}]]));
  // A row outside the chosen patient range says so instead of offering a link that cannot open.
  run('hc.scope = "mine"; hc.scopeResolved = {patients: [], projects: []}');
  await run('showCooperationScreen({month: "2026-11"})'); await settle();
  assert.match(content(main), /合成 花子[\s\S]*（選んだ範囲の外）/);
  assert.ok(button(main, "全体に切り替えて開く"));
  assert.equal(button(main, "合成 花子"), null);
  run('hc.scope = "all"; hc.scopeResolved = null');
  sandbox.setScreen = savedSetScreen;
  // A refused clipboard write leaves the fetched text selectable by hand.
  const savedNavigator = sandbox.navigator, savedApi = sandbox.api;
  sandbox.navigator = {clipboard: {async writeText() {throw new Error("NotAllowedError");}}};
  sandbox.api = async (kind, params) => {
    assert.equal(kind, "hc/pharmacy/cooperation/template");
    assert.equal(JSON.stringify(params), JSON.stringify({kind: "settlement", month: "2026-11"}));
    return {text: "合成の照合文"};
  };
  const copyBox = run('coopTemplateButton("確認文を写す", {kind: "settlement", month: "2026-11"})');
  await button(copyBox, "確認文を写す").onclick(); await settle();
  const manual = copyBox.querySelector("textarea");
  assert.ok(manual, "a refused copy shows the text to copy by hand");
  assert.equal(manual.value, "合成の照合文");
  assert.match(content(copyBox), /クリップボードに入れられませんでした/);
  sandbox.navigator = {clipboard: {async writeText() {}}};
  await button(copyBox, "確認文を写す").onclick(); await settle();
  assert.equal(copyBox.querySelector("textarea"), null);
  assert.equal(button(copyBox, "写しました")?.textContent, "写しました");
  if (savedNavigator) sandbox.navigator = savedNavigator; else delete sandbox.navigator;
  sandbox.api = savedApi;
  // The patient register section: no enrollment yet offers the registration form; every list says when it is empty.
  sandbox.api = async (kind, params) => {
    assert.equal(params.patient, 1);
    if (kind === "hc/pharmacy/cooperation/enrollment") return {record: null};
    if (kind === "hc/pharmacy/cooperation/profile") return {record: null, missing: ["管理番号"], patient_proposals: [], patient_version: 1};
    if (kind === "hc/pharmacy/cooperation/cases" || kind === "hc/pharmacy/cooperation/events" ||
        kind === "hc/pharmacy/cooperation/contacts" || kind === "hc/pharmacy/cooperation/incidents") return {items: [], more: false};
    throw new Error(`unexpected ${kind}`);
  };
  const section = run("coopPatientSection(1, () => true)"); await settle();
  assert.equal(section.dataset.registerSection, "cooperation");
  const register = content(section);
  assert.match(register, /在宅協力薬局[\s\S]*制度利用はまだ登録されていません/);
  assert.match(register, /管理番号 未登録[\s\S]*不足: 管理番号/);
  assert.match(register, /直接連絡の記録はまだありません。[\s\S]*事故・ヒヤリハット・苦情の記録はまだありません。[\s\S]*代行案件はまだありません。/);
  assert.ok(section.querySelector('[name="backup_pharmacy_name"]'), "the enrollment form is offered before any enrollment");
  // The visit sheet carries the enrollment state and the shared cautions.
  const go = (key, label) => run("el")("button", label, key);
  const sheet = run("hc.modules.pharmacy.sheet")({label: "最近の処方", coverage: null, prescriptions: [],
    cooperation_enrollment: {status: "active", contracted: 1, patient_explained: 1, professions_explained: 1, initial_document_delivered: 1},
    cooperation_profile: {medical_narcotics: 1, narcotics_note: "合成の注意"}, cooperation_cases: [{status: "accepted", reason: "合成の代行"}],
    cooperation_events: []}, go);
  assert.match(content(sheet), /在宅協力薬局: 利用中（開始手続き済）[\s\S]*医療用麻薬あり（合成の注意）[\s\S]*代行案件: 引受け・合成の代行/);
  run("hc.meta.modules = []; hc.enabled = false");
}
function checkResidencyDisplay() {
  const run = code => vm.runInContext(code, sandbox);
  const rows = run(`contactPairs({postal_code:"1234567",address:"合成市1-2-3",residence:"旧入力 101",current_residency:{label:"合成施設 / 北棟 / 101"}}).slice(0,2).map(row => row[0] + "=" + row[1]).join("|")`);
  assert.equal(rows, "今の入居先=合成施設 / 北棟 / 101|本人の住所=〒1234567 合成市1-2-3");
  const legacy = run(`contactPairs({postal_code:"1234567",address:"合成市1-2-3",residence:"旧入力 101",current_residency:null}).slice(0,1).map(row => row[0] + "=" + row[1]).join("|")`);
  assert.equal(legacy, "住所=〒1234567 合成市1-2-3\n旧入力 101");
  const card = run("visitCard")({patient_id: 1, patient_name: "合成 花子", kind: "pharmacy.home_visit", status: "planned",
    address: "合成市1-2-3", residence: "旧入力 101", current_residency: {label: "合成施設 / 北棟 / 101"}});
  assert.match(content(card), /合成施設 \/ 北棟 \/ 101/);
  assert.doesNotMatch(content(card), /旧入力 101/);
  const homeCard = run("visitCard")({patient_id: 1, patient_name: "合成 花子", kind: "pharmacy.home_visit", status: "planned",
    address: "合成市1-2-3", residence: "旧入力 101", current_residency: null});
  assert.match(content(homeCard), /合成市1-2-3　旧入力 101/);
}
async function checkOfficeSystem() {
  // The ledger, MCS and period report remain independently accessible from the office statistics screen.
  sandbox.api = async kind => {
    if (kind === "hc/stats") return {
      date: "2026-11-03",
      visits: {today: {done: 2, planned: 3, cancelled: 1, timeless: 1, unassigned: 1, total: 6},
               week: {done: 5, planned: 4, cancelled: 2, total: 11},
               month: {done: 9, planned: 6, cancelled: 3, total: 18, by_kind: {"pharmacy.home_visit": 8}, emergency_done: 1, cancel_share: 0.25}},
      staff_load: {items: [{staff_id: 1, name: "合成 薬剤師", week_count: 6, week_target: 40}], over_weekly_guide: [], note: "週40回は目安"},
      patients: {active: 41, hospitalized: 1, no_location: 0, no_coverage: null, no_next: 2, no_team: 3, stale: []},
      records: {month_done: 9, memo_written: 8, memo_missing: 1},
      outputs: {schedules_issued_month: 2, handovers_month: 1, issued_without_handover: 0},
      notices: {open: 4, high: 1, acked: 2}};
    if (kind === "ops/statistics")
      return {snapshot: {generated_at: 1793491200}, counts: {open: 12, overdue: 0, median: null, p90: 150, concentrated: 0.325, capture_median: 17, stamp_received: 23},
              coop_labels: {enrollment: "在宅協力薬局の登録", settlement: "協力薬局への依頼と精算", unavailable: "協力薬局の台帳を参照できません。"}};
    throw new Error(`unexpected ${kind}`);
  };
  await vm.runInContext('showOffice({section: "stats"})', sandbox);
  const stats = content(document.getElementById("panel-view"));
  for (const label of ["訪問の数", "今日", "今週", "今月", "今日の時刻未定　1件", "職員の負荷", "患者と登録状況",
                       "利用中の患者", "41", "次の訪問予定がない患者", "担当職員がいない患者", "記録と文書（今月）",
                       "期限超過", "12件", "0件", "対象なし", "集計不可", "2.5分", "32.5%", "17秒", "23件",
                       "協力薬局の台帳を参照できません"]) assert.ok(stats.includes(label), label);
  // An unavailable open-signal count reads as not fetched, never as zero; a fetched one is office-wide.
  const signalRow = cards => [...cards.querySelectorAll("tr")].find(row => row.querySelector("th")?.textContent === "開いている候補");
  const signalCards = vm.runInContext("mcsStatsCards", sandbox);
  assert.match(content(signalCards({counts: {}})), /見直しの候補（シグナル）/);
  assert.doesNotMatch(content(signalCards({counts: {}})), /開いているシグナル/);
  assert.equal(signalRow(signalCards({counts: {}})).querySelector("td").textContent, "未取得");
  // An unreadable latest signal row withholds the count as not tallied, distinct from not fetched.
  assert.equal(signalRow(signalCards({counts: {signals_open_unreadable: 1}})).querySelector("td").textContent, "集計不可（読めない記録あり）");
  assert.equal(signalRow(signalCards({counts: {signals_open: 0}})).querySelector("td").textContent, "0件");
  assert.equal(signalRow(signalCards({counts: {signals_open: 5}})).querySelector("td").textContent, "5件");
  const statsPage = document.getElementById("panel-view");
  const overview = statsPage.querySelectorAll(".overview-table")[0];
  assert.deepEqual(overview.querySelectorAll("th").slice(0, 4).map(cell => cell.textContent), ["期間", "実施", "予定", "中止"]);
  assert.deepEqual(overview.querySelectorAll("tr")[1].querySelectorAll("td").map(cell => cell.textContent), ["2", "3", "1"]);
  assert.equal(statsPage.querySelector(".chat-statistics").hidden, true);
  statsPage.querySelector(".stats-nav").querySelectorAll("button")[1].onclick();
  assert.equal(statsPage.querySelector(".chat-statistics").hidden, false);
  assert.equal(statsPage.querySelector(".ledger-statistics").hidden, true);
  statsPage.querySelector(".stats-nav").querySelectorAll("button")[0].onclick();
  const blank = content(vm.runInContext("el('div', null, '', ...overviewCards({}))", sandbox));
  assert.match(blank, /未取得/);
  assert.doesNotMatch(blank, /(?:^|\D)0[件人]|すべての終了/);
  // The rolling-window ledger tallies are deduplicated into the one-pager and the period report: their sections are gone.
  assert.doesNotMatch(stats, /訪問と担当/);
  assert.doesNotMatch(stats, /患者と訪問実績/);
  assert.doesNotMatch(stats, /1\.75回/);
  // The period report panel is part of the same screen.
  assert.match(stats, /期間比較・月報・CSV/);
  sandbox.api = async kind => {
    assert.equal(kind, "ops/system.status");
    return {snapshot: {generated_at: 1793491200}, patients: {total: 3, not_complete: 1},
      operation: {recorded_at: 100, observed_at: 160, queues: {semantic_jobs: {pending: 2}, extract_qc_jobs: {pending: 1}, notify: {pending: 4}},
        last_interrupt: {count_24h: 0}, lines: ["運用記録: 正常", "  通知の記録上の待ち件数: 4"]}};
  };
  await vm.runInContext("showOfficeSystem()", sandbox);
  const text = content(document.getElementById("panel-view"));
  assert.match(text, /取得できていない患者/);
  assert.match(text, /1件（対象3件）/);
  assert.match(text, /要約・意味チェックの待ち/);
  assert.match(text, /訪問ルートの計算/);
  assert.doesNotMatch(text, /通知先の設定/);
  assert.match(text, /2件/);
  assert.match(text, /運用記録: 正常/);
  assert.doesNotMatch(text, /合成 花子/);
}
async function checkPatientDirectory() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  run('hc.enabled = true; hc.mode = "patients"; hc.patientView = "unified"; hc.scope = "all"; hc.patient = null');
  const list = byId("patients"), filters = byId("directory-filter"), search = byId("patient-search");
  let late;
  const rows = [
    {patient_id: 1, project_id: 101, project_ids: [101, 202], name: "合成 同名", kana: "ゴウセイ",
      mcs_names: ["合成 表記ゆれ"], next_visit: {visit_date: "2026-12-21"}},
    {patient_id: 2, project_id: null, name: "合成 同名"},
    {patient_id: 3, project_id: 999, name: "合成 範囲外", mcs_state: "out_of_scope"},
    {patient_id: null, project_id: 104, name: "合成 MCSのみ"},
  ];
  sandbox.api = async (kind, {q}) => {
    assert.equal(kind, "people");
    if (q === "先") return new Promise(resolve => {late = resolve;});
    if (q === "失敗") throw new Error("合成の取得失敗");
    return {items: q === "該当なし" ? [] : rows};
  };
  search.value = "先";
  const initial = run("loadHcPatients()");
  assert.equal(list.getAttribute("aria-busy"), "true");
  search.value = "";
  await run("loadHcPatients()");
  late({items: []}); await initial;
  assert.equal(list.getAttribute("aria-busy"), null);
  const visible = () => list.querySelectorAll(".patient").filter(b => !b.hidden);
  assert.equal(visible().length, 4, "the latest search wins");
  assert.match(content(visible()[0]), /患者ID 1[\s\S]*MCS ID 101/);
  assert.match(content(visible()[0]), /次回/);
  assert.match(content(visible()[1]), /患者ID 2[\s\S]*ケアボードのみ/);
  assert.match(content(visible()[2]), /MCS閲覧範囲外/);
  assert.doesNotMatch(content(list), /999/);
  assert.match(content(visible()[3]), /MCS ID 104[\s\S]*患者情報/);
  assert.equal(list.querySelectorAll(".patient-room").length, 0, "no room shortcut on a directory row");
  assert.ok(visible().every(button => content(button).includes("患者情報")));
  const select = filters.querySelector("select"), tabs = filters.querySelectorAll("button");
  const preview = (q, isComposing = false) => {search.value = q; return search.oninput({isComposing});};
  const ids = () => visible().map(b => b.dataset.patient);
  {
    const browser = byId("patient-browser"), [first, second] = visible();
    const arrow = (key, extra = {}) => {
      let handled = false;
      browser.listeners.keydown({target: document.activeElement, key, preventDefault() {handled = true;}, ...extra});
      return handled;
    };
    const kind = document.body.dataset.listKind, patient = run("hc.patient");
    document.body.dataset.listKind = "unified";
    search.focus();
    assert.equal(arrow("ArrowDown", {isComposing: true}), false);
    assert.equal(arrow("ArrowDown", {keyCode: 229}), false);
    assert.equal(arrow("ArrowDown", {altKey: true}), false);
    list.setAttribute("aria-busy", "true");
    assert.equal(arrow("ArrowDown"), false);
    list.removeAttribute("aria-busy");
    assert.equal(document.activeElement, search);
    assert.ok(arrow("ArrowDown"));
    assert.equal(document.activeElement, first);
    assert.ok(arrow("ArrowUp"));
    assert.equal(document.activeElement, search);
    arrow("ArrowDown"); arrow("ArrowDown");
    assert.equal(document.activeElement, second);
    assert.equal(run("hc.patient"), patient, "moving focus never opens a patient");
    const directory = document.body.dataset.directory;
    delete document.body.dataset.directory;
    const top = list.scrollTop, name = second.className;
    second.className += " selected";
    list.getBoundingClientRect = () => ({top: 100, bottom: 400, height: 300});
    second.getBoundingClientRect = () => ({top: 620, bottom: 680, height: 60});
    const sidebar = byId("sidebar"), filters = byId("patient-filters");
    const layout = [sidebar.scrollHeight, sidebar.clientHeight, sidebar.scrollTop, filters.open];
    filters.open = true;
    sidebar.scrollHeight = 560; sidebar.clientHeight = 390;
    sidebar.scrollTop = 0;
    sidebar.getBoundingClientRect = () => ({top: 0, bottom: 390});
    assert.equal(run("revealSidebarPatient()"), second);
    assert.equal(filters.open, false, "make room for the selected row on short screens");
    assert.equal(sidebar.scrollTop, 10, "keep the list inside the outer panel");
    assert.equal(list.scrollTop, top + 400, "the sidebar follows an off-screen record");
    second.getBoundingClientRect = () => ({top: 130, bottom: 190, height: 60});
    filters.open = true;
    filters.focus();
    run("revealSidebarPatient()");
    assert.ok(filters.open, "leave the filter in use open");
    second.focus(); sidebar.clientHeight = sidebar.scrollHeight;
    run("revealSidebarPatient()");
    assert.ok(filters.open, "leave filters open if they fit above the list");
    [sidebar.scrollHeight, sidebar.clientHeight, sidebar.scrollTop, filters.open] = layout;
    delete sidebar.getBoundingClientRect;
    assert.equal(list.scrollTop, top + 400, "leave a visible patient in place");
    delete list.getBoundingClientRect; delete second.getBoundingClientRect;
    second.className = name; list.scrollTop = top;
    if (directory) document.body.dataset.directory = directory;
    document.body.dataset.listKind = kind;
    search.focus();
  }
  preview("ごうせい", true);
  assert.equal(visible().length, 4, "IME composition leaves the list in place");
  search.listeners.compositionend({type: "compositionend"});
  assert.deepEqual(ids(), ["1"]);
  preview("ｺﾞｳｾｲ ２０２");
  assert.deepEqual(ids(), ["1"], "search the second visible room as a complete id");
  preview("表記 ２０２");
  assert.deepEqual(ids(), ["1"], "the visible room name and ID find the same patient");
  preview("20");
  assert.deepEqual(ids(), [], "an id fragment is not a patient match");
  const partial = byId("partial-id");
  assert.equal(byId("partial-id-option").hidden, false);
  partial.checked = true;
  preview("20");
  assert.deepEqual(ids(), ["1"], "explicitly opt in to part of the second visible ID");
  preview("ごうせい ０２");
  assert.deepEqual(ids(), ["1"]);
  preview("99");
  assert.deepEqual(ids(), [], "even part of a hidden room number cannot be searched");
  preview("999");
  assert.deepEqual(ids(), [], "a hidden link is not a search key");
  preview("104");
  assert.deepEqual(ids(), [""], "a room without a local patient can still be found");
  preview("同名");
  assert.equal(partial.checked, false);
  assert.equal(byId("partial-id-option").hidden, true);
  assert.deepEqual(ids(), ["1", "2"]);
  assert.match(content(byId("directory-count")), /一覧内.*2人/);
  assert.equal(tabs.find(b => b.dataset.link === "both").firstElementChild.textContent, "1");
  tabs.find(b => b.dataset.link === "ledger").onclick();
  assert.equal(select.value, "ledger");
  assert.deepEqual(visible().map(b => b.dataset.patient), ["2"]);
  preview("ごうせい");
  assert.deepEqual(ids(), [], "editing a query must not discard the selected linkage filter");
  button(list, "連携状態を問わず表示（1人）").onclick();
  assert.deepEqual(ids(), ["1"]);
  assert.equal(document.activeElement, visible()[0]);
  assert.equal(search.value, "ごうせい");
  assert.equal(select.value, "all");
  tabs.find(b => b.dataset.link === "ledger").onclick();
  await button(list, "検索を解除").onclick();
  assert.deepEqual(ids(), ["2"]);
  select.value = "outside"; select.onchange();
  assert.deepEqual(visible().map(b => b.dataset.patient), ["3"]);
  assert.equal(tabs.find(b => b.dataset.link === "outside").getAttribute("aria-pressed"), "true");
  assert.equal(byId("patient-count").textContent, "1");
  const idle = [];
  sandbox.requestIdleCallback = step => idle.push(step);
  try {
    const many = Array.from({length: 153}, (_, i) => ({patient_id: i + 1, name: "合成 患者" + (i + 1),
      project_id: i === 152 ? 700 : null}));
    run("renderHcPatients")(many, true, "");
    assert.equal(byId("patient-count").textContent, "153");
    assert.ok(visible().length > 0 && visible().length < 153, "paint the first rows before idle work");
    const batch = visible().length;
    idle.shift()({timeRemaining: () => 0});
    assert.equal(visible().length, batch * 2, "yield to input when the idle period is over");
    assert.equal(idle.length, 1);
    const filter = key => filters.querySelectorAll("button").find(b => b.dataset.link === key).onclick();
    preview("７００");
    while (idle.length) idle.shift()();
    assert.deepEqual(ids(), ["153"], "find unmounted patients immediately and discard previous idle work");
    preview("");
    filter("both");
    while (idle.length) idle.shift()();
    assert.deepEqual(visible().map(b => b.dataset.patient), ["153"], "filter includes rows not mounted yet");
    filter("all");
    while (idle.length) idle.shift()();
    assert.deepEqual(visible().map(b => b.dataset.patient), many.map(row => String(row.patient_id)));
    filter("ledger");
    run("++hc.request");
    const initial = visible().length;
    while (idle.length) idle.shift()();
    assert.equal(visible().length, initial, "an older render cannot append after a new search");

    // A return to a long list waits for the exact control, even beyond the first chunk.
    document.body.dataset.directory = "true";
    const scroll = run("scroller()");
    scroll.scrollTop = 0;
    const back = {patient: 153, project: 700};
    byId("patient-name").focus();
    run("renderHcPatients")(many, true, "", {position: back});
    assert.equal(document.activeElement, byId("patient-name"));
    while (idle.length) idle.shift()();
    assert.equal(document.activeElement, visible().find(item => item.dataset.patient === "153"));
    assert.equal(document.activeElement.scrollOptions.block, "center");
    assert.equal(run("hc.patient"), null, "focus does not reopen or select a patient");
    byId("patient-name").focus();
    run("renderHcPatients")(many, true, "", {position: back});
    search.focus();
    while (idle.length) idle.shift()();
    assert.equal(document.activeElement, search, "late rows never interrupt typing");
    byId("patient-name").focus();
    run("renderHcPatients")(many, true, "", {position: {...back, project: 701}});
    while (idle.length) idle.shift()();
    assert.equal(document.activeElement, byId("patient-name"), "a different link cannot inherit the shortcut focus");
    scroll.scrollTop = 900;
    document.body.classList.add("pin-directory");
    search.focus();
    preview("７００");
    assert.equal(list.scrollOptions.block, "start");
    assert.equal(document.activeElement, search);
    assert.deepEqual(ids(), ["153"]);
    document.body.classList.remove("pin-directory");
    scroll.scrollTop = 0;
    preview("");

    const go = run("patientListTransition");
    const previous = run("state.project"), actor = run("hc.actor");
    preview("合成 ７００");
    run('hc.patient = 153');
    assert.equal(go("patients", {openRoom: true}).keep, true, "a verified patient can keep the live directory");
    run('hc.patientView = "mcs"; state.project = 700');
    const resume = () => go("patients", {directory: true}).position;
    assert.equal(resume().patient, 153);
    assert.equal(resume().project, 700);
    assert.equal(resume().indexed, true);
    assert.equal(search.value, "合成 ７００");
    preview("別の検索");
    assert.equal(go("patients", {fromPatient: true}).keep, true);
    assert.equal(search.value, "別の検索");
    run("hc.actor = 501");
    assert.equal(resume(), undefined, "a different operator cannot inherit the return target");
    assert.equal(go("patients", {openRoom: true}).keep, undefined);
    Object.assign(run("hc"), {actor, patientView: "unified", patient: null});
    run("state").project = previous;
    search.value = "";
    delete document.body.dataset.directory;
  } finally {delete sandbox.requestIdleCallback;}
  const lookups = [];
  const directoryApi = sandbox.api;
  sandbox.api = async (kind, {q}) => {
    lookups.push([kind, q]);
    if (!q) return new Promise(resolve => {late = resolve;});
    return {items: rows.slice(0, 1)};
  };
  search.value = "101"; await run("loadHcPatients()");
  assert.deepEqual(ids(), ["1"]);
  const broader = preview("同名");
  preview("104"); late({items: rows}); await broader;
  assert.deepEqual(ids(), [""], "the latest input wins even while the complete list is coming back");
  preview("ごうせい"); preview("2"); preview("");
  assert.deepEqual(ids(), ["1", "2", "3", ""]);
  assert.deepEqual(lookups, [["people", "101"], ["people", ""]], "no requests for edits within a loaded list");
  {
    const position = {patient: 1, project: 101, indexed: true, filter: "both"};
    document.body.dataset.directory = "true";
    byId("patient-name").focus();
    preview("同名");
    const refreshing = run("loadHcPatients")({position});
    assert.equal(visible().length, 0, "no previous rows before the scoped read completes");
    late({items: rows}); await refreshing;
    assert.deepEqual(ids(), ["1"]);
    assert.equal(document.activeElement, visible()[0]);
    preview("表記");
    assert.deepEqual(ids(), ["1"]);
    assert.deepEqual(lookups.slice(2), [["people", ""]], "a return refreshes the index once, the next edit stays local");
    byId("patient-name").focus();
    const editing = run("loadHcPatients")({position});
    search.value = "同名";
    late({items: rows.slice(1)}); await editing;
    assert.deepEqual(ids(), [], "the old row cannot survive a change in access");
    assert.equal(document.activeElement, byId("patient-name"));
    delete document.body.dataset.directory;
    search.value = "";
    run("renderHcPatients")(rows, true, "");
  }
  const submit = () => run('loadHcPatients({searchMode: "submit"})');
  // A verified preview should not discard the complete, already scoped list or replace a focused row.
  {
    const submitted = [];
    sandbox.api = async (kind, {q}) => {
      submitted.push([kind, q]);
      return {items: q ? rows.slice(0, 2).map(row => ({...row})) : rows};
    };
    const first = visible()[0];
    preview("同名");
    assert.equal(visible()[0], first, "unchanged rows survive a narrower preview");
    first.focus();
    await submit();
    assert.equal(visible()[0], document.activeElement);
    assert.match(content(byId("directory-count")), /検索結果.*2人/);
    await preview("104");
    assert.deepEqual(ids(), [""]);
    assert.match(content(byId("directory-count")), /一覧内.*1人/);
    assert.deepEqual(submitted, [["people", "同名"]], "editing after confirmation needs no directory fetch");
    preview("");
    let fail;
    sandbox.api = () => new Promise((resolve, reject) => {fail = reject;});
    preview("同名");
    const waiting = submit();
    preview("104");
    fail(new Error("合成の古い失敗")); await waiting;
    assert.deepEqual(ids(), [""]);
    assert.doesNotMatch(content(list), /合成の古い失敗/);
    assert.equal(list.getAttribute("aria-busy"), null);
    // The same name and ID do not validate a changed pairing. Discard the old index on any change.
    const changed = {...rows[0], project_ids: [101, 404]};
    const reads = [];
    sandbox.api = async (kind, {q}) => {
      reads.push(q);
      return {items: q ? [changed, rows[1]] : [changed, ...rows.slice(1)]};
    };
    preview("同名"); await submit();
    assert.match(content(visible()[0]), /101 \/ 404/);
    await preview("202");
    assert.deepEqual(ids(), []);
    assert.deepEqual(reads, ["同名", ""]);
    preview("404"); assert.deepEqual(ids(), ["1"]);
    preview("");
    // Even an identical filtered reply cannot confirm that other patients are still in this scope.
    run('hc.scope = "mine"; hc.scopeResolved = {patients: [1, 2, 3], projects: [101, 404, 104]}');
    await run("loadHcPatients()");
    preview("同名"); await submit();
    sandbox.api = async (kind, {q}) => {
      reads.push(q);
      return {items: [changed, rows[1]]};
    };
    await preview("104");
    assert.deepEqual(ids(), []);
    assert.deepEqual(reads.slice(-3), ["", "同名", ""]);
    run('hc.scope = "all"; hc.scopeResolved = null');
    search.value = "";
    sandbox.api = directoryApi;
    await run("loadHcPatients()");
  }
  sandbox.api = async () => new Promise(resolve => {late = resolve;});
  const choose = key => filters.querySelectorAll("button").find(b => b.dataset.link === key).onclick();
  choose("ledger");
  preview("同名");
  const verified = submit();
  assert.equal(list.getAttribute("aria-busy"), "true");
  assert.deepEqual(ids(), ["2"], "a matching preview remains usable until verified");
  preview("範囲外");
  late({items: rows.slice(0, 2)}); await verified;
  assert.deepEqual(ids(), [], "ignore an earlier confirmation after typing again");
  choose("all");
  assert.deepEqual(ids(), ["3"]);
  choose("ledger");
  const noMatch = submit();
  late({items: rows.slice(2, 3)}); await noMatch;
  assert.deepEqual(ids(), [], "server confirmation preserves a selected filter with no matches");
  choose("all");
  assert.deepEqual(ids(), ["3"]);
  sandbox.api = async () => {throw new Error("合成の再検索失敗");};
  await submit();
  assert.equal(visible().length, 0);
  assert.equal(filters.children.length, 0, "buttons for the previous list cannot restore rejected rows");
  assert.match(content(list), /合成の再検索失敗/);
  sandbox.api = directoryApi;
  search.value = "失敗"; await run("loadHcPatients()");
  assert.equal(visible().length, 0, "a failed search does not leave selectable stale patients");
  assert.match(content(list), /合成の取得失敗/);
  search.value = "該当なし"; await list.querySelector(".read-problem").querySelector("button").onclick();
  assert.match(content(list), /条件に合う患者が見つかりません/);
  await list.querySelector("button").onclick();
  assert.equal(search.value, ""); assert.equal(visible().length, 4);

  // Shared input, different ID spaces and limits. Never truncate to a different name.
  search.value = "あ".repeat(101);
  await run("loadHcPatients()");
  assert.equal(visible().length, 4, "the combined list accepts 101 characters");
  run('hc.mode = "visits"');
  const queries = [];
  sandbox.api = async (kind, {q}) => {
    assert.equal(kind, "hc/patients");
    queries.push(q);
    return {items: q ? [] : rows.slice(0, 1)};
  };
  assert.equal(await run("loadHcPatients()"), false);
  assert.equal(search.value.length, 101);
  assert.equal(search.getAttribute("aria-invalid"), "true");
  assert.equal(search.getAttribute("aria-describedby"), "patient-query-error");
  assert.match(content(list), /100字以内/);
  assert.equal(list.getAttribute("aria-busy"), null);
  assert.equal(visible().length, 0);
  assert.equal(run("ledgerPatients().length"), 0);
  assert.deepEqual(queries, []);
  await list.querySelector("button").onclick();
  assert.equal(search.getAttribute("aria-invalid"), null);
  assert.equal(search.getAttribute("aria-describedby"), null);
  assert.equal(search.value, "");
  preview("101");
  assert.deepEqual(ids(), [], "the register never matches a room ID");
  preview("１");
  assert.deepEqual(ids(), ["1"]);
  preview("");
  search.value = "葛".repeat(99) + "𠮷";
  await run("loadHcPatients()");
  assert.deepEqual(queries, ["", search.value], "the API counts Unicode characters, not UTF-16 units");
  assert.match(content(list), /患者IDの全桁/);
  assert.doesNotMatch(content(list), /MCS ID/);
  run('hc.mode = "patients"; hc.patientView = "unified"');
  search.value = "";
}
async function checkPatientBoard() {
  const run = code => vm.runInContext(code, sandbox), panel = document.getElementById("panel-view");
  const day = "2026-11-03", otherDay = "2026-11-04";
  const urgent = {kind: "urgent", label: "緊", count: 1, refs: [{message_id: 100}]};
  const task = {kind: "task", label: "依", count: 1, refs: [{message_id: 101}]};
  const person = {project_id: 1, patient_name: "合成 花子", status: "緊急1・次回訪問 11/4", fetch_state: "complete",
    days: [{date: day, state: "unverified", marks: [urgent]}, {date: otherDay, state: "open", marks: [urgent, task]}]};
  const data = {computed: true, days: [day, otherDay], items: [person, {project_id: 2, patient_name: "合成 花子",
    fetch_state: "complete", days: [{date: day, state: "complete", marks: []}, {date: otherDay, state: "open", marks: []}]}]};
  sandbox.api = async kind => {assert.equal(kind, "board"); return data;};
  await run("showPatientBoard()");
  const board = panel.querySelector(".patient-board");
  assert.ok(board, "patient board renders");
  assert.match(content(board), /緊急1・次回訪問 11\/4/);
  assert.match(content(board), /未確認/);
  assert.match(content(board), /MCS ID 2/);
  const [cell, multiple] = board.querySelectorAll("td");
  assert.equal(cell.tabIndex, 0);
  assert.equal(typeof cell.onclick, "function");
  assert.notEqual(button(board, "緊急").disabled, true);
  assert.match(button(cell, "緊急").getAttribute("aria-label"), /MCS ID 1/);
  const open = sandbox.openLinkedMessage, calls = [];
  sandbox.openLinkedMessage = (project, id) => calls.push([project, id]);
  try {
    cell.onclick({target: cell});
    assert.ok(!multiple.onclick, "a cell with several posts cannot open the wrong post from a blank area");
    button(multiple, "依頼").click();
    assert.deepEqual(calls, [[1, 100], [1, 101]]);
    const choose = run("boardMark")(person, day, {...task, count: 4, ref_count: 25,
      refs: [{message_id: 120}, {message_id: 121}, {message_id: 120}, {message_id: 0}, {signal_key: "example"}]});
    choose.click();
    const detail = document.getElementById("detail-content");
    assert.match(content(detail), /25件のうち先頭5件/);
    assert.equal(detail.querySelectorAll("button").length, 2);
    button(detail, "投稿ID 121 を開く").click(); run("closeDetail()");
    assert.deepEqual(calls.pop(), [1, 121]);
    assert.equal(run("boardMark")(person, day, {kind: "signal", refs: [{signal_key: "sample"}]}).tagName, "span");
  } finally {sandbox.openLinkedMessage = open;}
  const select = panel.querySelector("select"), rows = board.querySelector("tbody").children;
  for (const value of ["marked", "uncertain", "all"]) {
    select.value = value; select.onchange();
    assert.equal(rows[0].hidden, false); assert.equal(rows[1].hidden, value !== "all");
  }
  sandbox.api = async () => ({computed: false, items: []});
  await run("showPatientBoard()"); assert.match(content(panel), /まだ集計されていません/);
  sandbox.api = async () => {throw Error("unavailable");};
  await run("showPatientBoard()"); assert.match(content(panel), /読み込めませんでした/);
  sandbox.api = async () => ({computed: true, items: []});
  await panel.querySelector(".read-problem").querySelector("button").onclick();
  assert.match(content(panel), /この範囲で表示できるMCSの患者はいません/);

  let finish;
  sandbox.api = () => new Promise(resolve => {finish = resolve;});
  const late = run("showPatientBoard()");
  run("clearTimeline()");
  finish(data); await late;
  assert.equal(panel.querySelector(".patient-board"), null, "a board cannot draw after a new view took over");
  const deferred = [];
  const originalIdle = sandbox.requestIdleCallback;
  sandbox.requestIdleCallback = callback => deferred.push(callback);
  const count = run("DIRECTORY_CHUNK") + 1;
  sandbox.api = async () => ({...data, items: Array.from({length: count}, (_, i) =>
    ({...(i === count - 1 ? person : data.items[1]), project_id: i + 1}))});
  try {
    await run("showPatientBoard()");
    const tbody = panel.querySelector("tbody"), filter = panel.querySelector("select");
    assert.equal(tbody.children.length, count - 1);
    assert.equal(tbody.getAttribute("aria-busy"), "true");
    assert.match(content(filter), /印あり　1人/);
    filter.value = "marked"; filter.onchange();
    assert.equal(panel.querySelector(".patient-board").hidden, false, "the last patient matches");
    deferred.shift()();
    assert.equal(tbody.children.length, count);
    assert.equal(tbody.getAttribute("aria-busy"), null);
    assert.equal(tbody.children.filter(node => !node.hidden).length, 1);
    assert.equal(tbody.lastElementChild.hidden, false);
    await run("showPatientBoard()");
    const previous = panel.querySelector("tbody");
    run("clearTimeline()");
    deferred.shift()();
    assert.equal(previous.children.length, count - 1);
  } finally {
    if (originalIdle) sandbox.requestIdleCallback = originalIdle;
    else delete sandbox.requestIdleCallback;
  }
}
async function checkLedgerTimeline() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const older = byId("older"), timeline = byId("timeline"), patient = {patient_id: 1, name: "合成 花子", status: "active"};
  const item = (id, project = 101) => ({
    project_id: project, message_id: id, posted_at_ts: 1793491200 + id, body_state: "full", body_text: `合成投稿 ${id}`
  });
  let problem = "", requests = 0;
  sandbox.api = async (kind, args) => {
    assert.equal(kind, "hc/sheet-timeline");
    assert.equal(args.patient, 1, "every page goes through the patient's current link");
    requests++;
    const mcs = {project_id: 101};
    if (!args.cursor) return {patient, mcs, timeline: {project_id: 101, items: [item(4), item(3)], next_cursor: "earlier"}};
    assert.equal(args.project, 101);
    assert.equal(args.cursor, "earlier");
    return {patient, mcs, timeline: {project_id: problem === "page" ? 102 : 101,
      items: [item(2), item(1, problem === "item" ? 102 : 101)], next_cursor: null}};
  };
  await run('showHcPatient(1, "timeline")');
  assert.equal(timeline.hidden, false);
  assert.equal(older.hidden, false);
  assert.match(content(timeline), /合成投稿 3[\s\S]*合成投稿 4/);
  for (problem of ["item", "page"]) {
    older.focus();
    const job = older.onclick();
    assert.equal(older.getAttribute("aria-disabled"), "true");
    older.onclick();
    await job;
    assert.equal(older.getAttribute("aria-disabled"), null);
    assert.equal(document.activeElement, older);
    assert.doesNotMatch(content(timeline), /合成投稿 [12]/);
    assert.match(content(byId("timeline-status")), /以前の投稿を取得できませんでした/);
  }
  problem = "";
  await older.onclick();
  assert.equal(requests, 4, "one page per action even on a repeated click");
  assert.equal(older.hidden, true);
  assert.match(content(timeline), /合成投稿 1[\s\S]*合成投稿 2[\s\S]*合成投稿 3[\s\S]*合成投稿 4/);
  assert.equal(timeline.children.filter(n => n.className === "date-divider").length, 1);
  assert.match(content(document.activeElement), /合成投稿 2/);
  await checkSheetPost(patient);
  await checkChartTabSwitch(patient);
}
async function checkChartTabSwitch(patient) {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const previous = {api: sandbox.api, AbortController: sandbox.AbortController};
  const bar = byId("heading-actions"), timeline = byId("timeline"), mcs = {project_id: 101};
  let late, signal, result = 1;
  try {
    sandbox.AbortController = AbortController;
    sandbox.api = (kind, params, options) => {
      if (kind === "hc/sheet") return new Promise(resolve => {late = resolve; signal = options.signal;});
      if (kind === "hc/sheet-brief") return Promise.resolve(null);
      assert.equal(kind, "hc/sheet-timeline");
      const row = {project_id: 101, message_id: result, body_text: "合成の投稿 " + result, body_state: "full"};
      return Promise.resolve({patient, mcs, timeline: {...mcs, items: [row]}});
    };
    await run('showHcPatient(1, "timeline")');
    const strip = bar.firstElementChild, sheet = button(strip, "患者情報"), posts = button(strip, "MCS投稿");
    sheet.focus();
    const waiting = sheet.onclick();
    assert.equal(strip, bar.firstElementChild, "a slow tab does not replace the navigation");
    assert.equal(sheet.getAttribute("aria-selected"), "true");
    assert.equal(sheet.tabIndex, 0);
    assert.equal(posts.tabIndex, -1);
    assert.equal(timeline.children.length, 0);
    assert.equal(button(byId("patient-chips"), "投稿を検索"), null);
    assert.equal(signal.aborted, false);
    result = 2;
    posts.focus();
    const newer = posts.onclick();
    assert.ok(signal.aborted, "changing tabs cancels the previous patient read");
    await newer;
    // A response may have won the race with abort. It still cannot redraw or refocus.
    late({patient: {...patient, name: "古い合成名"}}); await waiting;
    assert.equal(bar.firstElementChild, strip);
    assert.equal(document.activeElement, posts);
    assert.equal(posts.getAttribute("aria-selected"), "true");
    assert.match(content(timeline), /合成の投稿 2/);
    assert.doesNotMatch(content(byId("patient-name")), /古い合成名/);
    run("patientHeading")(patient, "visits", null);
    assert.equal(button(bar, "MCS投稿"), null, "losing a room removes its tab");
    const changed = run('showHcPatient(2, "sheet")');
    assert.equal(bar.children.length, 0, "a different patient cannot inherit the previous tabs");
    assert.doesNotMatch(content(byId("patient-name")), /合成 花子/);
    byId("patients-toggle").click();
    byId("patient-search").focus();
    late({patient}); await changed;
    assert.ok(byId("panel-view").querySelector(".read-problem"));
    assert.equal(byId("sidebar")["aria-modal"], "true", "a late result must not dismiss a newer search");
    assert.equal(document.activeElement, byId("patient-search"));
    run("hcScreen()");
    assert.equal(byId("sidebar")["aria-modal"], undefined, "navigation still dismisses the drawer");
  } finally {
    run("stopPatientReads()");
    Object.assign(sandbox, previous);
  }
}
async function checkSheetPost(patient) {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const room = {project_id: 101, project_ids: [101, 102], patient_name: patient.name};
  const post = {project_id: 102, message_id: 23, posted_at_ts: 1793491230, body_text: "合成の投稿",
    body_state: "full", patient_context: [], stored_replies: 0, reply_count: 1, attachments: []};
  const answer = data => ({patient_id: patient.patient_id, mcs: room, data: {project_id: 102, ...data}});
  const timeline = byId("timeline"), detail = byId("detail-content"), requests = [];
  const previous = run("state.project");
  let change = "", unblock;
  sandbox.api = async (kind, params) => {
    assert.equal(params.patient, patient.patient_id);
    if (kind === "hc/sheet-timeline") return {patient, mcs: room, timeline: {...room, items: [post]}};
    assert.equal(kind, "hc/sheet-post");
    assert.equal(params.project, 102, "the original post belongs to the second room");
    requests.push([params.part, params.message]);
    if (params.part === "thread") return answer({items: [
      {...post, message_id: 27, parent_id: 23, body_text: "合成の返信", attachments: [{state: "failed", count: 1}]}
    ]});
    if (params.part === "attachments") return answer({items: [
      {attachment_id: 30, message_id: params.message, state: "failed", name: "合成の添付.pdf"}
    ]});
    if (params.part === "meds") return answer({panel: {title: "返信の薬剤", items: []}});
    const data = answer({message: {...post, body_text: "照合済みの投稿"}});
    if (change === "patient") data.patient_id++;
    if (change === "room") data.mcs = {project_id: 101, project_ids: [101, 103]};
    if (change === "source") data.data.project_id = 101;
    if (change === "late") await new Promise(resolve => {unblock = resolve;});
    return data;
  };
  try {
    await run('showHcPatient(1, "timeline")');
    assert.ok(button(byId("heading-actions"), "患者情報"));
    assert.ok(button(byId("heading-actions"), "MCS投稿"));
    assert.ok(button(byId("patient-chips"), "患者背景"));
    assert.ok(button(byId("patient-chips"), "投稿を検索"));
    const opener = button(timeline, "詳細・返信");
    opener.focus();
    await opener.onclick();
    assert.deepEqual(requests.splice(0), [["evidence", 23]], "confirmed empty lists need no second request");
    assert.equal(run("state.project"), previous, "keep the current patient view");
    assert.match(content(byId("detail-position")), /MCS ID 102/);
    assert.match(content(detail), /照合済みの投稿/);
    assert.match(content(detail), /未取得の返信があります/);
    assert.match(content(detail), /保存済みの添付はありません/);
    assert.ok(button(detail, "MCSの詳細で開く"));
    run("closeDetail()");
    for (change of ["patient", "room", "source"]) {
      await opener.onclick();
      assert.doesNotMatch(content(detail), /照合済みの投稿/);
      assert.match(content(detail), /投稿を取得できませんでした/);
    }
    assert.deepEqual(requests.splice(0), Array(3).fill(["evidence", 23]));
    change = "";
    post.stored_replies = 1;
    await detail.querySelector(".read-problem").querySelector("button").onclick();
    const reply = detail.querySelector(".thread-reply");
    assert.match(content(reply), /合成の返信/);
    await button(reply, "添付・記録の状態").onclick();
    assert.match(content(byId("message-info")), /合成の添付.pdf/);
    await button(reply, "この返信の薬剤").onclick();
    assert.match(content(reply), /返信の薬剤/);
    assert.deepEqual(requests.splice(0), [["evidence", 23], ["thread", 23], ["attachments", 27], ["meds", 27]]);
    change = "late";
    const delayed = opener.onclick();
    run("closeDetail()");
    unblock(); await delayed;
    assert.doesNotMatch(content(detail), /照合済みの投稿/);
    assert.deepEqual(requests, [["evidence", 23]], "a closed detail cannot trigger further reads");
    checkPostReference(post, room);
  } finally {run("closeDetail()");}
}
function checkPostReference(post, room) {
  const {notifEnabled, openQuickMessageDialog, openQuickTaskDialog} = sandbox;
  const presets = [];
  try {
    sandbox.notifEnabled = () => true;
    sandbox.openQuickMessageDialog = data => presets.push(data);
    sandbox.openQuickTaskDialog = data => presets.push(data);
    for (const control of sandbox.postCollabButtons(post, room).querySelectorAll("button")) control.click();
    assert.deepEqual(presets.map(preset => [preset.projectId, preset.mcsMessageId]), [[102, 23], [102, 23]]);
  } finally {Object.assign(sandbox, {notifEnabled, openQuickMessageDialog, openQuickTaskDialog});}
}
async function checkPatientChannel() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const previous = run("({project: state.project, openPatient: state.openPatient, patients: state.patients})");
  const room = {project_id: 101, project_ids: [101, 102], patient_name: "合成 統合"};
  const post = (id, project) => ({project_id: project, room_kind: project === 101 ? "medical" : "patient",
    message_id: id, posted_at_ts: 1793491200 + id, body_state: "full", body_complete: true,
    body_text: `合成記録 ${id}`, patient_context: []});
  const original = post(23, 102), timeline = byId("timeline"), reads = [];
  run("Object.assign")(run("state"), {project: 101, openPatient: room, patients: [room]});
  try {
    assert.equal(await run("rememberedPatient(102)"), room);
    assert.equal(run("inCurrentChannel(103)"), false);
    assert.equal(run("inCurrentChannel(102)"), true);
    assert.equal(run("sameChannel")({...room, project_ids: [101, 103]}, room), false);
    assert.match(run("patientIdentity(102)"), /合成 統合.*MCS ID 102/);
    const refs = run("boardMessages")({...room}, [{refs: [{project_id: 102, message_id: 23},
      {project_id: 103, message_id: 12}]}]);
    assert.deepEqual(JSON.parse(JSON.stringify(refs)), [[23, 102]]);
    sandbox.api = async (kind, args) => {
      if (kind === "timeline") return {...room, items: [original, post(17, 101)], next_cursor: null};
      reads.push([kind, args.project, args.message]);
      if (kind === "evidence") return {message: original};
      if (kind === "thread") return {items: [{...post(25, 102), parent_id: 23}]};
      return {items: []};
    };
    await run("loadTimeline()");
    assert.match(content(timeline), /医療者側[\s\S]*合成記録 17[\s\S]*患者側[\s\S]*合成記録 23/);
    await run("openPost(102, 23)");
    assert.deepEqual(reads, [["evidence", 102, 23], ["thread", 102, 23], ["attachments", 102, 23]]);
    assert.match(content(byId("detail-position")), /MCS ID 102/);
    assert.match(content(byId("detail-content")), /合成記録 25/);
    await assert.rejects(run("readEvidence(101, 23)"), /指定された患者と投稿/);
    sandbox.api = async () => ({...room, project_ids: [101, 103], items: [post(88, 103)]});
    await run("loadTimeline()");
    assert.doesNotMatch(content(timeline), /合成記録 88/);
    await checkParallelSheetBrief();
  } finally {
    run("closeDetail()");
    Object.assign(run("state"), previous);
  }
}
async function checkParallelSheetBrief() {
  const run = code => vm.runInContext(code, sandbox);
  const box = run('el("div")');
  const link = {project_id: 11, project_ids: [11, 22], since: 123, kind: "patient_room"};
  const card = {title: "前回から変わったこと", key: "changes", items: [{text: "合成 前回からの変化"}], page: 0, pages: 2};
  const data = {sections: [card], since: 123, project_ids: [11, 22], snapshot: {generation_id: "a"}};
  const answer = {patient_id: 3, mcs: link, data};
  const apiCalls = [];
  let generation = "a";
  sandbox.api = async (kind, params) => {
    apiCalls.push([kind, params.patient, params.project, params.section, params.page]);
    return {...answer, data: {snapshot: {generation_id: generation}, project_ids: [11, 22], section: params.section,
      panel: {...card, items: [{text: "合成 続き"}], page: params.page}}};
  };
  const show = (value, current = () => true) => run("sheetBrief")(box, link, current, 3,
    {project: 11, result: Promise.resolve(value)});
  await show(answer);
  assert.deepEqual(apiCalls, [], "consume the overlapping read exactly once");
  assert.match(content(box), /前回の訪問からの変化/);
  assert.match(content(box), /合成 前回からの変化/);
  await button(box, "次のページ").onclick();
  assert.match(content(box), /合成 続き/);
  assert.match(content(box), /前回の訪問からの変化/);
  generation = "b";
  await button(box, "前のページ").onclick();
  assert.match(content(box), /記録の続きを確認できません/);
  assert.deepEqual(apiCalls, [["hc/sheet-brief", 3, 11, "changes", 1], ["hc/sheet-brief", 3, 11, "changes", 0]]);
  for (const invalid of [null, {...answer, patient_id: 4}, {...answer, mcs: {...link, project_ids: [11, 33]}},
    {...answer, mcs: {...link, since: 456}}, {...answer, data: {...data, since: 456}},
    {...answer, data: {...data, project_ids: [11, 33]}}]) {
    await show(invalid);
    assert.match(content(box), /記録を確認できません/);
    assert.doesNotMatch(content(box), /合成 前回からの変化/);
  }
  await show(answer, () => false);
  assert.doesNotMatch(content(box), /合成 前回からの変化/);
  const first = {...link, since: null};
  const sections = ["previsit", "changes", "background", "replies"].map(key =>
    ({...card, key, title: key, notes: ["両室とも　解析未完了", ...(key === "replies" ? ["患者側　取得失敗"] : [])]}));
  sections.push({...card, key: "signals", title: "確認", notes: ["判定未確認"]});
  await run("sheetBrief")(box, first, () => true, 3, {project: 11, result: Promise.resolve(
    {...answer, mcs: first, data: {...data, sections, since: null}})});
  assert.match(content(box), /直近7日の変化/);
  assert.doesNotMatch(content(box), /実施済みの訪問がないため/);
  assert.equal(content(box).match(/両室とも　解析未完了/g)?.length, 1);
  assert.match(content(box), /患者側　取得失敗/);
  assert.match(content(box), /判定未確認/);
}
async function checkModulePatientTab() {
  const run = code => vm.runInContext(code, sandbox), main = document.getElementById("panel-view");
  run(`hc.enabled = true; hc.meta.modules = [{name: "synthetic"}];
       hc.modules.synthetic = {patientTab: {key: "modulex", label: "職種の記録", render: async (patientId, current, data) => {
         const box = el("section", null, "card"); box.append(el("h3", "職種の記録"), el("p", data.patient.name)); return box;
       }}}`);
  sandbox.api = async kind => kind === "hc/patient"
    ? {patient: {patient_id: 1, name: "合成 花子", status: "active"}, mcs: {project_id: null}, team: []}
    : {items: []};
  const patientApi = sandbox.api;
  const actions = document.getElementById("heading-actions");
  sandbox.api = async () => {throw Error("非表示の内部情報");};
  await run('showHcPatient(1, "modulex")');
  assert.doesNotMatch(content(main), /非表示の内部情報|合成 花子/);
  const retry = main.querySelector(".read-problem").querySelector("button");
  assert.equal(retry.textContent, "もう一度読み込む");
  sandbox.api = async (kind, values) => {
    if (kind === "hc/patient") assert.equal(values.patient, 1);
    return patientApi(kind);
  };
  await retry.onclick(); await settle();
  assert.ok(actions && content(actions).includes("職種の記録"), "an enabled module can add a patient tab");
  assert.match(content(main), /職種の記録[\s\S]*合成 花子/);
  const mode = run("hc.mode");
  run('hc.mode = "modulex"');
  sandbox.api = async () => ({patient: {patient_id: 2, name: "別の合成患者", status: "active"}});
  await run("showHcPatient(1)");
  assert.doesNotMatch(content(main), /別の合成患者|合成 花子/);
  assert.equal(run("hc.patientIdentity"), null);
  assert.ok(main.querySelector(".read-problem"));
  sandbox.api = patientApi;
  await run("showHcPatient(1)"); await settle();
  const view = run("hc.view");
  await retry.onclick();
  assert.equal(run("hc.view"), view, "a previous error cannot reopen a tab");
  assert.match(content(main), /職種の記録[\s\S]*合成 花子/);
  assert.equal(actions.querySelector(".tab").textContent, "職種の記録");
  sandbox.hcModeForTest = mode;
  run('hc.mode = hcModeForTest; delete hc.modules.synthetic; hc.meta.modules = []; state.project = null');
  delete sandbox.hcModeForTest;
}

async function checkFacilityKindForm() {
  const run = code => vm.runInContext(code, sandbox);
  run('hc.meta.facility_kinds = {group_home: "認知症対応型グループホーム", paid_home: "有料老人ホーム", other: "その他"};' +
      'hc.meta.specified_labels = {yes: "あり", no: "なし", unknown: "不明"}; hc.meta.specified_kinds = ["paid_home", "serviced_housing"];');
  const form = document.createElement("form");
  const buildField = vm.runInContext("field", sandbox);
  for (const item of run("facilitySpec()")) form.append(buildField(item, null, "facility-add"));
  vm.runInContext("wireFacilityKind", sandbox)(form);
  const code = form.querySelector('[name="kind_code"]'), detail = form.querySelector('[name="kind"]'), answer = form.querySelector('[name="specified"]');
  const change = () => code.listeners.change();
  assert.equal(code.options[0].value, "");
  assert.equal(code.options[0].textContent, "（未登録）");
  assert.equal(detail.closest(".hc-field").hidden, true, "the detail is hidden until その他 is chosen");
  assert.equal(answer.closest(".hc-field").hidden, true, "the answer is hidden until a housing kind is chosen");
  code.value = "other"; change();
  assert.equal(detail.closest(".hc-field").hidden, false, "その他 shows the detail");
  assert.equal(answer.closest(".hc-field").hidden, true);
  code.value = "paid_home"; change();
  assert.equal(detail.closest(".hc-field").hidden, true);
  assert.equal(answer.closest(".hc-field").hidden, false, "有料老人ホーム shows the designated-facility answer");
  detail.value = "合成の注"; answer.value = "yes";
  code.value = "group_home"; change();
  assert.equal(answer.closest(".hc-field").hidden, true);
  assert.equal(answer.value, "", "a hidden answer is cleared");
  assert.equal(detail.value, "", "a hidden detail is cleared");
}

async function checkKeypersonContacts() {
  const run = code => vm.runInContext(code, sandbox);
  // The first person is the contact of record; several people fold into a details that lists everyone in order.
  const one = run(`contactPairs({preferred_contact: "keyperson", phone: "", contact_note: "", keypersons: [
    {keyperson_id: 1, active: 1, contact_order: 1, name: "合成 一夫", relation: "夫", phone: "111-1111", roles: ["urgent"]},
    {keyperson_id: 2, active: 1, contact_order: 2, name: "合成 長女", relation: "長女", phone: "222-2222", roles: []}]});`);
  assert.equal(typeof one, "object");
  const text = node => [node.textContent, ...node.children.map(text)].join("\n");
  const pairs = one.filter(([, value]) => value);
  const keyperson = pairs.find(([label]) => label === "優先連絡先");
  assert.ok(keyperson, "the preferred contact row is present");
  assert.match(keyperson[1].textContent + keyperson[1].children.map(text).join(""), /合成 一夫/);
  const detail = keyperson[1].tagName === "details" ? keyperson[1] : keyperson[1].querySelector?.("details");
  assert.ok(detail, "several key persons fold into a details");
  const full = text(detail);
  assert.ok(full.indexOf("合成 一夫") < full.indexOf("合成 長女"), "the contact order is kept");
  assert.match(full, /急ぎの連絡先/);
  const single = run(`contactPairs({preferred_contact: "patient", phone: "000", keypersons: [
    {keyperson_id: 1, active: 1, contact_order: 1, name: "合成 一夫", relation: "夫", phone: "111", roles: []}]});`);
  const row = single.find(([label]) => label === "キーパーソン");
  assert.ok(row && !row[1].querySelector?.("details"), "one person needs no details");
  const preview = run("contactChange"), patient = {name: "合成 花子", preferred_contact: "keyperson", patient_id: 2};
  const people = [{keyperson_id: 10, version: 3, name: "合成 一夫", phone: "000"}, {keyperson_id: 11, version: 4, name: "合成 次郎", phone: ""}];
  assert.match(preview(patient, people, 0, 0).notice, /電話番号/);
  assert.match(preview(patient, people, 1, -1).notice, /電話番号/);
  people[1].phone = "111";
  const change = preview(patient, people, 1, -1);
  assert.deepEqual([...change.body.keypersons], [11, 10]);
  assert.deepEqual(JSON.parse(JSON.stringify(change.body.expected_contacts)), {preferred: "keyperson", order: [[10, 3], [11, 4]]});
  assert.match(content(change.review.fields.find(([label]) => label === "変更後の1番")[1]), /合成 次郎[\s\S]*111/);
  // The patient registration form carries the add-row keyperson editor.
  const editor = run("keypersonsEditor()");
  assert.ok(editor.collect, "the editor collects rows");
  const form = document.createElement("form");
  form.append(editor.node);
  const values = {};
  // Real HTMLCollection instances are iterable but have no Array.map method.
  const grid = editor.node.querySelector("div");
  grid.children.map = undefined;
  editor.collect(form, values);
  assert.equal(values.keypersons, undefined, "empty rows are not sent");
  editor.node.querySelector("button").onclick();
  editor.node.querySelectorAll('[name="kp-name"]')[0].value = "合成 一夫";
  editor.node.querySelectorAll('[name="kp-phone"]')[0].value = "111";
  editor.collect(form, values);
  assert.deepEqual(values.keypersons.length, 1);
  assert.deepEqual([values.keypersons[0].name, values.keypersons[0].phone], ["合成 一夫", "111"]);
}

function checkInitialConditions() {
  const editor = vm.runInContext("patientConditionsEditor()", sandbox), form = document.createElement("form");
  form.append(editor.node);
  const add = editor.node.querySelector("button");
  add.onclick(); add.onclick();
  const values = {}, collect = () => editor.collect(form, values);
  assert.equal(collect().length, 0);
  assert.equal(values.initial_conditions, undefined, "an empty row is not a condition");
  const [first, second] = editor.node.querySelectorAll('[name="condition-name"]');
  second.value = "合成病名";
  assert.equal(collect()[0].input.name, "condition-source");
  const [source1, source2] = editor.node.querySelectorAll('[name="condition-source"]');
  source2.value = "patient_family";
  assert.equal(collect().length, 0);
  assert.equal(editor.problems({code: "invalid_fields", batchIndex: 1, fields: ["initial_condition_name"]})[0].input, second);
  first.value = second.value; source1.value = "other";
  assert.equal(collect()[0].input, second);
  first.value = "合成既往";
  const [p1, p2] = editor.node.querySelectorAll('[name="condition-primary"]');
  editor.node.querySelector('[name="condition-ended_on"]').value = "2026-12-01";
  p1.checked = true; p1.onchange();
  assert.equal(collect()[0].input, p1);
  p2.checked = true; p2.onchange();
  assert.equal(collect().length, 0);
  assert.deepEqual(Array.from(values.initial_conditions, row => row.primary), [false, true]);
  assert.equal(form.querySelector('[name="name"]'), null, "no duplicate patient fields");
}

async function checkPatientProfile() {
  const run = code => vm.runInContext(code, sandbox);
  const patient = {patient_id: 9, version: 1, name: "合成患者", birth_date: null, status: "active", preferred_contact: "patient",
    conditions: [{patient_id: 9, condition_id: 5, version: 3, name: "合成病名", primary_flag: 1, source: "doctor_document"}],
    profile: {course: "合成経過", preparations: ["sterile"]}};
  for (const [key] of run("PATIENT_FORM")) if (!Object.hasOwn(patient, key)) patient[key] = "";
  const conditions = run("patientConditionsEditor")(patient);
  const original = conditions.node.querySelector('[name="condition-primary"]');
  const previousEvent = sandbox.Event;
  try {
    sandbox.Event = Event;
    conditions.node.dispatchEvent = event => {assert.equal(event.type, "change");};
    const draft = () => {
      conditions.node.querySelectorAll("button").find(button => content(button).includes("病名・疾患名を追加")).onclick();
      const row = conditions.node.querySelector(".initial-condition-rows").lastElementChild;
      const primary = row.querySelector('[name="condition-primary"]');
      primary.checked = true;
      primary.onchange();
      return {primary, remove: () => row.lastElementChild.onclick()};
    };
    const first = draft(), second = draft();
    assert.equal(original.checked, false);
    second.remove();
    assert.equal(first.primary.checked, true);
    first.remove();
    assert.equal(original.checked, true);
    const values = {};
    assert.equal(conditions.collect(null, values).length, 0);
    assert.equal(values.condition_changes, undefined, "no implicit demotion on save");
    const third = draft(), fourth = draft();
    third.remove(); fourth.remove();
    assert.equal(original.checked, true);
    original.checked = false;
    original.onchange();
    draft().remove();
    assert.equal(original.checked, false, "explicit clearing survives a discarded draft");
    original.checked = true;
    original.onchange();
    const last = draft();
    conditions.node.querySelector('[name="condition-ended_on"]').value = "2026-12-01";
    last.remove();
    assert.equal(original.checked, false, "a past condition cannot become primary");
    const restored = run("patientConditionsEditor")({...patient, conditions: [
      patient.conditions[0], {...patient.conditions[0], condition_id: 6, primary_flag: 0, name: "合成別名"},
    ]});
    restored.node.dispatchEvent = conditions.node.dispatchEvent;
    const checked = () => restored.node.querySelectorAll('[name="condition-primary"]').map(control => control.checked);
    const removeTemporary = () => {
      restored.node.querySelectorAll("button").find(button => content(button).includes("病名・疾患名を追加")).onclick();
      const row = restored.node.querySelector(".initial-condition-rows").lastElementChild;
      const control = row.querySelector('[name="condition-primary"]');
      control.checked = true; control.onchange(); row.lastElementChild.onclick();
    };
    for (const primary of [true, false]) {
      restored.restore({"condition-5": {primary: false}, "condition-6": {primary}}, []);
      removeTemporary();
      assert.deepEqual(checked(), [false, primary], "keep the selection chosen during conflict review");
    }
  } finally {
    sandbox.Event = previousEvent;
  }
  const site = run("hc"), prior = {enabled: site.enabled, readOnly: site.readOnly, patientIdentity: site.patientIdentity};
  const oldApi = sandbox.api, open = sandbox.openPatientTab;
  const pages = ["basic", "clinical", "medication", "living", "team", "request"].map(key => ({
    key, title: key, groups: [{title: key, rows: [[{key, kind: "text", label: key, limit: 30}]]}],
  }));
  pages[1].groups[0].rows.push([{key: "course", label: "病状・経過", kind: "textarea", limit: 100}]);
  pages[2].groups[0].rows.push([{key: "preparations", label: "特別な準備", kind: "multi",
    options: {sterile: "無菌調剤", none: "なし", unknown: "不明"}, exclusive: ["none", "unknown"]}]);
  const apiCalls = [];
  let target;
  try {
    sandbox.api = async kind => {apiCalls.push(kind); return {pages};};
    sandbox.openPatientTab = (...where) => {target = where;};
    Object.assign(site, {enabled: true, readOnly: false});
    const header = run("patientHeading"), edit = document.getElementById("patient-edit");
    header(patient, "sheet");
    assert.equal(edit.hidden, false);
    edit.click();
    assert.deepEqual(target, [patient.patient_id, "profile"]);
    assert.doesNotMatch(content(document.getElementById("heading-actions")), /電話受付/);
    header(patient, "visits");
    assert.equal(edit.hidden, true); assert.equal(edit.onclick, null);
    site.readOnly = true; header(patient, "sheet");
    assert.equal(edit.hidden, true, "a read-only sheet has no edit action");
    site.readOnly = false;
    const schema = await run("loadProfileFields()");
    assert.equal(await run("loadProfileFields()"), schema);
    assert.deepEqual(apiCalls, ["hc/patient-profile-fields"], "only field definitions are cached");
    assert.equal(run("profileMatches")(patient, schema), true);
    assert.equal(run("profileMatches")({...patient, patient_id: 10}, schema), false);
    assert.equal(run("profileMatches")({...patient, profile: {otherPatient: "unknown"}}, schema), false);
    const editor = run("profileEditor")(schema, patient.profile);
    const draft = {};
    editor.collect(null, draft);
    assert.deepEqual(draft, {}, "unmodified fields stay off the wire");
    const course = editor.entries.get("course");
    course.input.value = "";
    const boxes = editor.entries.get("preparations").box.querySelectorAll("input");
    boxes[1].checked = true; boxes[1].onchange();
    assert.equal(boxes[0].checked, false);
    editor.collect(null, draft);
    assert.deepEqual(JSON.parse(JSON.stringify(draft.profile)), {course: "", preparations: ["none"]});
    assert.equal(editor.problems({fields: ["profile_course"]})[0].input, course.input);
    const condition = run("patientConditionsEditor")(patient), changes = {};
    condition.collect(null, changes); assert.deepEqual(changes, {});
    condition.node.querySelector('[name="condition-name"]').value = "合成病名の訂正";
    condition.collect(null, changes);
    assert.deepEqual(JSON.parse(JSON.stringify(changes.condition_changes)),
      [{condition_id: 5, expected_version: 3, name: "合成病名の訂正"}]);
    const alerts = run("patientAlerts")(patient, [{key: "clinical", items: [
      {key: "allergy", code: "present", text: "あり"}, {key: "allergy_details", text: "合成申告"},
      {key: "reaction", code: "none", text: "なし"},
    ]}]);
    assert.match(content(alerts), /合成病名/);
    assert.match(content(alerts), /アレルギー（申告）/);
    assert.match(content(alerts), /合成申告/);
    assert.doesNotMatch(content(alerts), /副作用/);
    const diff = run("patientDifferences")({care: ["a"]}, {care: ["b"]}, {care: []},
      [["care", "選択項目", "multi", {a: "合成A", b: "合成B"}]]);
    assert.equal(diff.choices.length, 2, "a conflicting clear needs an explicit choice");
    assert.match(content(diff.node), /合成B/); assert.match(content(diff.node), /空欄/);
  } finally {
    run("profileSchema = null");
    sandbox.api = oldApi; sandbox.openPatientTab = open; Object.assign(site, prior);
  }
}

function checkPatientFiles() {
  const run = code => vm.runInContext(code, sandbox), site = run("hc");
  const prior = {resident: site.resident, user: site.user, enabled: site.enabled, device: site.device};
  const patient = {patient_id: 78, name: "合成 一郎"}, rules = {limit: 20, kinds: {document: "書類", other: "その他"},
    types: {jpeg: "image/jpeg", pdf: "application/pdf"}, max_bytes: 10485760};
  const rows = [{file_id: 2, title: "合成の写真", kind: "other", format: "jpeg", size: 700, orientation: 6},
    {file_id: 3, title: "合成の書類", kind: "document", format: "pdf", size: 620}];
  const draw = () => run("filesCard")(patient, rows, rules, () => true);
  try {
    Object.assign(site, {enabled: true, resident: false, user: null});
    let sheet = draw();
    assert.match(content(sheet), /職員認証付きのケアボード/);
    assert.equal(button(sheet, "写真・書類を登録"), null);
    assert.equal(button(sheet, "写真を見る"), null);
    assert.equal(sheet.querySelector("a"), null);
    assert.ok(button(sheet, "取り下げる"));
    site.resident = true;
    assert.equal(button(draw(), "写真・書類を登録"), null);
    site.user = {staff_id: 1};
    sheet = draw();
    assert.ok(button(sheet, "写真を見る"));
    assert.equal(sheet.querySelector("img"), null);
    const pdf = sheet.querySelector("a");
    assert.equal(pdf.href, "api/hc/file?id=3");
    assert.equal(pdf.rel, "noopener noreferrer");
    assert.doesNotMatch(content(sheet), /交代前にPDF/);
    site.device = {mode: "shared"};
    assert.match(content(draw()), /交代前にPDFのタブを閉じてください/);
    site.device = prior.device;
    button(sheet, "写真・書類を登録").click();
    const form = sheet.querySelector("form");
    const issues = file => run("fileProblems")(file, form, rules).map(row => row.input.name).join(",");
    assert.equal(issues(null), "content,kind,title");
    form.querySelector('[name="title"]').value = "合成書類";
    form.querySelector('[name="kind"]').value = "other";
    const file = {type: "application/pdf", size: 400, name: "sample.pdf"};
    assert.equal(issues(file), "kind");
    form.querySelector('[name="kind"]').value = "document";
    assert.equal(issues(file), "");
    assert.equal(issues({...file, size: rules.max_bytes + 1}), "content");
  } finally {
    Object.assign(site, prior);
  }
}
// The pharmacy office screen: nothing is dropped silently, a cut list says so, and every row names a prescription the
// way the office reads it. Out-of-range rows keep the name hidden and offer the way back after switching to 全体.
async function checkPharmacyOfficeScreen() {
  const run = code => vm.runInContext(code, sandbox), main = document.getElementById("panel-view");
  if (!run("Boolean(hc.modules.pharmacy)")) return;
  const prior = {api: sandbox.api, setScreen: sandbox.setScreen, applyScope: sandbox.applyScope};
  const scope = run("({scope: hc.scope, resolved: hc.scopeResolved, mode: hc.mode, enabled: hc.enabled, modules: hc.meta.modules})");
  const reads = [], moves = [], applied = [];
  const section = title => find(main, node => node.tagName === "section" && node.children[0]?.children[0]?.textContent === title);
  let overdue, prep, missing, usage;
  try {
    run('hc.enabled = true; hc.meta.modules = [{name: "pharmacy"}]; hc.mode = "pharmacy.office"; hc.scope = "mine"; hc.scopeResolved = {patients: [1, 2], projects: []}');
    sandbox.api = async (kind, params) => {
      reads.push([kind, {...params}]);
      if (kind === "hc/pharmacy/expected-overdue") return overdue;
      if (kind === "hc/pharmacy/holiday-prep") return {prep: {...prep, start: params.start, end: params.end}};
      if (kind === "hc/pharmacy/missing-starts") return missing;
      if (kind === "hc/pharmacy/usage-review") return usage;
      throw new Error(`unexpected ${kind}`);
    };
    overdue = {overdue: {today: "2026-12-19", patients: [
      {patient_id: 2, name: "合成 古い", expected: "2026-11-15", adjusted: null, label: "遅く来ることが多い", days_past: 34},
      {patient_id: 1, name: "合成 花子", expected: "2026-12-10", adjusted: "2026-12-08", label: "早く来ることが多い", days_past: 11}],
      uncomputable: [{patient_id: 3, name: null}]}};
    prep = {patients: [], uncomputable: [{patient_id: 3, name: "範囲外 患者"}]};
    missing = {items: [{patient_id: 1, name: "合成 花子", prescription_id: 41, issued_on: "2026-11-02", institution: "合成医院"},
      {patient_id: 3, name: "範囲外 患者", prescription_id: 42, issued_on: "2026-11-01", institution: ""}], truncated: false, limit: 200};
    usage = {items: [{patient_id: 1, name: "合成 花子", prescription_id: 41, position: 2, issued_on: "2026-11-02", institution: "合成医院",
      usage: "朝食後", read: {line_kind: "", per_day: 1, timings: []}, readable: true}], truncated: true, limit: 200};
    run("showPharmacyOfficeScreen")({start: "2026-12-28", end: "2027-01-04"});
    const status = find(section("休日準備"), node => node.role === "status");
    assert.ok(status, "the holiday card has its live region before the read");
    assert.equal(status.textContent, "休日準備を読み込んでいます…");
    await settle();
    assert.equal(find(section("休日準備"), node => node.role === "status"), status, "the same live region carries the result");
    assert.equal(status.textContent, "");
    const screen = content(main);
    assert.match(screen, /次回処方の見込み日を過ぎた患者[\s\S]*休日準備[\s\S]*服用開始の未入力[\s\S]*用法の確認/);
    assert.match(content(section("次回処方の見込み日を過ぎた患者")),
      /合成 古い[\s\S]*服用期間からの計算日[\s\S]*これまでの傾向・遅く来ることが多い[\s\S]*34日[\s\S]*合成 花子[\s\S]*見込み日（傾向で補正）[\s\S]*服用期間からの計算日[\s\S]*早く来ることが多い[\s\S]*11日/);
    // The days past count from the trend-adjusted day, and the patients without a computable day are listed apart.
    assert.match(content(section("次回処方の見込み日を過ぎた患者")), /過ぎた日数は、傾向で補正した見込み日から数えています/);
    assert.match(content(section("次回処方の見込み日を過ぎた患者")),
      /見込み日を計算できない患者が 1 人います。この表には含まれていません。[\s\S]*見込み日を計算できない患者（1人）[\s\S]*患者ID 3/);
    assert.match(content(section("休日準備")), /この期間に見込み日が来る患者はいません。ただし見込み日を計算できない患者が 1 人います/);
    assert.match(content(section("休日準備")), /見込み日を計算できない患者（1人）/);
    assert.doesNotMatch(screen, /処方ID/);
    assert.match(content(section("服用開始の未入力")), /11\/2[\s\S]*合成医院[\s\S]*医療機関の登録なし/);
    assert.match(content(section("用法の確認")), /合成医院・2行目/);
    assert.doesNotMatch(screen, /範囲外 患者/, "a row outside the chosen range keeps the name hidden");
    assert.match(content(section("服用開始の未入力")), /患者ID 3[\s\S]*（選んだ範囲の外）/);
    assert.ok(button(section("用法の確認"), "合成 花子"), "a row inside the range is named");
    assert.match(content(section("用法の確認")), /新しい順に200件を表示中。ほかにもあります。/);
    assert.doesNotMatch(content(section("服用開始の未入力")), /ほかにもあります/);
    assert.match(content(section("用法の確認")), /内服・頓服などの種類が未入力の行[\s\S]*用法から読み取った内容（保存されません）/);
    // The period stays when the screen opens again without one.
    run("showPharmacyOfficeScreen")({}); await settle();
    const periods = reads.filter(([kind]) => kind === "hc/pharmacy/holiday-prep").map(([, params]) => `${params.start}~${params.end}`);
    assert.deepEqual(periods, ["2026-12-28~2027-01-04", "2026-12-28~2027-01-04"]);
    // A reply that does not say whether it was cut is a failed read, not an empty list.
    missing = {items: []}; prep = {patients: []};
    const listed = overdue;
    overdue = {overdue: {today: "2026-12-19", patients: []}};
    run("showPharmacyOfficeScreen")({}); await settle();
    assert.match(content(section("次回処方の見込み日を過ぎた患者")), /次回処方の見込み日を過ぎた患者を読み込めませんでした/);
    // With no row past its day but some patients not computable, the card does not say there are none.
    overdue = {overdue: {today: "2026-12-19", patients: [], uncomputable: [{patient_id: 3, name: null}]}};
    run("showPharmacyOfficeScreen")({}); await settle();
    assert.match(content(section("次回処方の見込み日を過ぎた患者")),
      /見込み日を計算できた患者の中には、見込み日を過ぎた患者はいません。見込み日を計算できない患者が 1 人います/);
    assert.doesNotMatch(content(section("次回処方の見込み日を過ぎた患者")), /(?<!中には、)見込み日を過ぎた患者はいません/);
    overdue = listed;
    assert.match(content(section("服用開始の未入力")), /服用開始の未入力を読み込めませんでした/);
    assert.doesNotMatch(content(section("服用開始の未入力")), /未入力はありません/);
    assert.match(content(section("休日準備")), /休日準備を読み込めませんでした/);
    // Switching to 全体 to open an out-of-range row offers the way back to the earlier range and list.
    missing = {items: [{patient_id: 3, name: "範囲外 患者", prescription_id: 42, issued_on: "2026-11-01", institution: ""}], truncated: false, limit: 200};
    run("showPharmacyOfficeScreen")({}); await settle();
    sandbox.applyScope = async next => {applied.push(next); run(`hc.scope = ${JSON.stringify(next)}`); return true;};
    sandbox.setScreen = async (key, options) => {moves.push([key, options]); run('hcMain(el("p", "合成の登録内容"))');};
    await button(section("服用開始の未入力"), "全体に切り替えて開く").onclick();
    const page = run("hc.page");
    assert.match(content(page), /範囲を「全体」に切り替えて開きました[\s\S]*合成の登録内容/);
    await button(page, "範囲を元に戻す").onclick();
    assert.deepEqual(applied, ["all", "mine"]);
    assert.equal(JSON.stringify(moves), JSON.stringify([["patients", {patient: 3, tab: "edit", section: "prescriptions"}], ["pharmacy.office", null]]));
  } finally {
    Object.assign(sandbox, prior);
    sandbox.__scope = scope;
    run("hc.scope = __scope.scope; hc.scopeResolved = __scope.resolved; hc.mode = __scope.mode; hc.enabled = __scope.enabled; hc.meta.modules = __scope.modules");
    delete sandbox.__scope;
  }
}
// The one-page review and the visit candidates: a failed trend read says so and can be read again; a candidate only
// opens that day's schedule.
async function checkPharmacyExpectationAndCandidates() {
  const run = code => vm.runInContext(code, sandbox);
  if (!run("Boolean(hc.modules.pharmacy)")) return;
  const prior = {api: sandbox.api, setScreen: sandbox.setScreen};
  const sheet = {prescription_diff: {state: "none", evidence: [], items: []}, carryover: {state: "none", evidence: [], items: []},
    expected_next: "2026-12-29"};
  let width = null;
  const readPart = async kind => {
    if (kind === "hc/pharmacy/previsit-sheet") return {sheet};
    if (kind === "hc/pharmacy/expected-next") {if (width instanceof Error) throw width; return {expected: width};}
    throw new Error(`unexpected ${kind}`);
  };
  const moves = [];
  try {
    width = new Error("合成の失敗");
    let review = run("previsitReview")(1, () => true, readPart); await settle();
    assert.match(content(review.node), /服用期間からの計算日[\s\S]*傾向による目安を読み込めませんでした/);
    assert.ok(button(review.node, "もう一度読み込む"), "the failed trend read can be read again");
    width = {expected: "2026-12-29", adjusted: "2026-12-27", label: "早く来ることが多い"};
    review = run("previsitReview")(1, () => true, readPart); await settle();
    assert.match(content(review.node), /見込み日（傾向で補正）[\s\S]*服用期間からの計算日[\s\S]*早く来ることが多い/);
    assert.doesNotMatch(content(review.node), /読み込めませんでした|訪問前に準備内容を確認/);
    sandbox.setScreen = (key, options) => {moves.push([key, options]);};
    let candidates = [{date: "2026-12-22", start: "10:00", staff_id: null}];
    sandbox.api = async (kind, params) => {
      assert.equal(kind, "hc/pharmacy/visit-candidates");
      return {candidates: {prescription_id: 5, patient_id: 1, first_dosing_day: "2099-01-05", candidates, patient_absent: false}};
    };
    let box = run("rxVisitCandidates")({prescription_id: 5, patient_id: 1}); await settle();
    button(box, "この日で予定表を開く").onclick();
    candidates = [];
    box = run("rxVisitCandidates")({prescription_id: 5, patient_id: 1}); await settle();
    assert.match(content(box), /空きの候補はありませんでした/);
    button(box, "予定表で別の日を探す").onclick();
    assert.equal(JSON.stringify(moves), JSON.stringify([["visits", {date: "2026-12-22"}], ["visits", {date: "2099-01-05"}]]));
  } finally {Object.assign(sandbox, prior);}
}
function checkSheetPrescriptions() {
  const run = code => vm.runInContext(code, sandbox);
  if (!run("Boolean(hc.modules.pharmacy)")) return;
  const go = (key, label) => run("el")("button", label, key);
  const sheet = prescriptions => run("hc.modules.pharmacy.sheet")({label: "最近の処方", coverage: null, prescriptions}, go);
  assert.match(content(sheet([])), /保険: 未登録[\s\S]*処方の登録はありません/);
  const row = {issued_on: "2026-10-02", lines: [{drug_name: "合成薬", line_kind: "daily", one_pack: true, mixing: true,
    comment: "合成のコメント"}], note: "説明の補足", prescription_kind: "regular", entry_method: "copy", received_at: "2026-10-02T09:30"};
  const view = sheet([{...row, prescription_id: 4}, {...row, prescription_id: 3},
    {...row, prescription_id: 2, issued_on: "2026-10-01"}]);
  const entries = view.querySelectorAll(".rx-record");
  assert.deepEqual(entries.map(item => item.open), [true, true, false]);
  assert.match(content(entries[0]), /10\/2[\s\S]*確定待ち[\s\S]*合成薬[\s\S]*説明の補足/);
  // #629: the visit sheet shows the instructions, the comment, the kind and the entry method of each prescription.
  assert.match(content(entries[0]), /指示　一包化・混合/);
  assert.match(content(entries[0]), /コメント　合成のコメント/);
  assert.match(content(entries[0]), /定期・臨時　定期/);
  assert.match(content(entries[0]), /登録方法　複製/);
  assert.match(content(entries[0]), /受付　2026-10-02 09:30（日本時間）/);
  const unclassified = sheet([{...row, prescription_id: 5, prescription_kind: "", entry_method: "", received_at: null, lines: [{drug_name: "合成薬"}]}]);
  assert.match(content(unclassified.querySelector(".rx-record")), /定期・臨時　未入力[\s\S]*登録方法　未入力/);
  assert.doesNotMatch(content(unclassified.querySelector(".rx-record")), /受付　/);
  assert.doesNotMatch(content(view), /処方ID/, "a prescription is named by its date and origin, not an internal number");
  assert.equal(view.querySelectorAll("button").length, 1);
  assert.equal(view.querySelector(".prescriptions").textContent, "処方歴を開く");
}
function checkRegisterNavigation() {
  const run = code => vm.runInContext(code, sandbox);
  const page = run('registerIndex([["本人", [card("基本情報", []), card("キーパーソン", [])]], ["その他", []]])');
  const summary = page.querySelector("summary"), menu = page.querySelector("details");
  const links = page.querySelectorAll(".ledger-link");
  assert.equal(links.length, 2);
  menu.open = true;
  links[1].click();
  assert.equal(menu.open, false);
  assert.equal(document.activeElement.textContent, "キーパーソン");
  page.querySelector(".ledger-back").click();
  assert.equal(menu.open, true);
  assert.equal(document.activeElement, summary);
  menu.onkeydown({key: "Escape", preventDefault() {}, stopPropagation() {}});
  assert.equal(menu.open, false);
}

async function checkRecordProblems() {
  const run = code => vm.runInContext(code, sandbox), before = sandbox.fetch;
  try {
    const form = run('recordForm("patient", PATIENT_FORM, null, () => {}, {groups: PATIENT_GROUPS, keypersons: keypersonsEditor()})');
    const post = () => form.onsubmit({preventDefault() {}});
    const field = key => form.querySelector(`[name="${key}"]`);
    field("preferred_contact").value = "patient"; field("preferred_contact").listeners.change();
    assert.equal(field("phone").getAttribute("aria-required"), "true");
    const imported = run('recordForm("patient", PATIENT_FORM, {patient_id: 88, name: "合成 新規", preferred_contact: "patient", awaiting_phone: true}, () => {})');
    assert.equal(imported.querySelector('[name="phone"]').getAttribute("aria-required"), "false");
    const contact = imported.querySelector('[name="preferred_contact"]');
    contact.value = "facility"; contact.listeners.change();
    assert.equal(imported.querySelector('[name="contact_phone"]').getAttribute("aria-required"), "true");
    field("preferred_contact").value = "keyperson"; field("preferred_contact").listeners.change();
    assert.equal(field("kp-phone").getAttribute("aria-required"), "true");
    assert.equal(field("phone").getAttribute("aria-required"), "false");
    field("name").value = "合成 患者";
    field("kp-name").value = "合成 太郎"; field("kp-phone").value = "000";
    form.querySelector(".hc-keyperson-editor").querySelectorAll("button").at(-1).onclick();
    const second = key => form.querySelectorAll(`[name="kp-${key}"]`)[1];
    second("note").value = "合成 メモ";
    let writes = 0;
    sandbox.fetch = async (route, options) => {
      writes += 1;
      assert.equal(JSON.parse(options.body).values.keypersons[1].note, "合成 メモ");
      return reply({error: "invalid_fields", batch_index: 2, fields: ["phone"]}, false);
    };
    const summary = form.querySelector(".form-problems");
    await post();
    assert.equal(writes, 0, "a note-only row cannot disappear from a successful creation");
    assert.equal(document.activeElement, summary);
    assert.equal(second("name").getAttribute("aria-invalid"), "true");
    second("name").value = "合成 次郎"; second("phone").value = "abc";
    await post();
    assert.equal(writes, 1);
    assert.equal(second("name").getAttribute("aria-invalid"), null);
    assert.equal(field("phone").getAttribute("aria-invalid"), null);
    assert.equal(second("phone").getAttribute("aria-invalid"), "true");
    assert.ok(second("phone").getAttribute("aria-describedby"));
    assert.match(content(summary), /キーパーソン2番/);
    summary.querySelector("button").click();
    assert.equal(document.activeElement, second("phone"));
    second("phone").value = "111"; form.listeners.input({target: second("phone")});
    assert.equal(summary.hidden, true);
    assert.equal(second("phone").getAttribute("aria-describedby"), null);
    let release;
    sandbox.fetch = () => {writes += 1; return new Promise((_, reject) => {release = reject;});};
    const sending = post();
    await post(); release(new Error("lost answer")); await sending; await post();
    assert.equal(writes, 2, "busy and unknown registration cannot be resubmitted");
    assert.match(content(form), /二重に登録しない/);
    assert.ok(form.dataset.unsaved, "the uncertain registration retains its draft");
    form.isConnected = false;
    run("editingControls(document.body)");
  } finally {sandbox.fetch = before;}
}

async function checkMeetingForms() {
  const run = code => vm.runInContext(code, sandbox), before = sandbox.api;
  const prior = run("({staff: hc.staff, meta: hc.meta})");
  try {
    run('hc.staff = [{staff_id: 7, name: "合成", active: true}, {staff_id: 9, name: "合成", active: false}];' +
        'hc.meta = {...hc.meta, meeting_kinds: {"core.care_team_meeting": "サービス担当者会議", "core.discharge_conference": "退院前カンファレンス"},' +
        'meeting_attendance: {attend: "出席"}, meeting_reasons: {new: "新規"}, visit_kinds: {"core.other": "その他の訪問"}}');
    sandbox.api = async () => {throw new Error("synthetic");};
    const form = run('meetingForm(1, {staff_ids: [9], caremanager_organization_id: 2, kind: "core.care_team_meeting"}, () => {})');
    await settle();
    const field = name => form.querySelector(`[name="${name}"]`);
    assert.equal(field("discharge_planned_on").closest(".hc-group").hidden, true);
    assert.equal(field("attendance").closest(".hc-group").hidden, false);
    assert.equal(field("caremanager_organization_id").value, "2");
    assert.equal(field("caremanager_organization_id").disabled, true);
    field("attendance").value = "attend";
    field("kind").value = "core.discharge_conference"; field("kind").onchange();
    assert.equal(field("discharge_planned_on").closest(".hc-group").hidden, false);
    assert.equal(field("attendance").closest(".hc-group").hidden, false);
    assert.match(content(form), /職員ID 7/);
    field("attendee").checked = true;
    const values = run("formValues")(form, [["staff_ids", "", "attendees"], ["caremanager_organization_id", "", "organization"]]);
    assert.deepEqual([...values.staff_ids], [7, 9]);
    assert.equal(values.caremanager_organization_id, 2);
    const review = run('firstVisitReview([], "2026-01-10", [{staff_id: 7, start_time: "09:30", status: "planned", kind: "core.other"}])');
    assert.equal(review.accept, "別の訪問を追加");
    assert.match(review.fields[1][1], /09:30.*合成/);
    assert.equal(review.collect().staff_id, null, "the first staff member is never chosen by default");
    assert.equal(review.controls[0].querySelector('[name="kind"]').required, true);
  } finally {
    run("hc").staff = prior.staff; run("hc").meta = prior.meta;
    sandbox.api = before;
  }
}
async function checkConditionAllergyDisplay() {
  const run = code => vm.runInContext(code, sandbox);
  // Active rows show their causes; a checked-and-none kind says so with its day; unregistered kinds say nothing.
  const allergies = {items: [{kind: "allergy", cause: "合成ペニシリン", symptom: "発疹"}],
                     none: {side_effect: {confirmed_on: "2026-01-15"}}};
  sandbox.__a = allergies;
  const lines = run("allergyLines(__a)");
  assert.match(lines.join(" "), /合成ペニシリン/);
  assert.match(lines.join(" "), /副作用：確認してなし/);
  const empty = run("allergyLines({items: [], none: {}})");
  assert.equal(empty.length, 0, "unregistered never claims なし");
  const patient = {name: "合成 恵", patient_id: 12};
  const groups = run("renderAllergies")(patient, allergies, () => {});
  assert.match(content(groups[0]), /合成ペニシリン/);
  assert.doesNotMatch(content(groups[0]), /確認してなし/);
  assert.match(content(groups[1]), /確認してなし/);
  const prior = sandbox.api;
  let resolve;
  try {
    sandbox.api = () => new Promise(done => {resolve = done;});
    const notice = run("prescriptionAllergies(12)");
    notice.updateFor(13, allergies);
    assert.doesNotMatch(content(notice), /合成ペニシリン/, "copying to another patient never shares the original warning");
    notice.updateFor(12, allergies);
    resolve({patient: {allergies: {items: [], none: {}}}});
    await settle();
    assert.match(content(notice), /合成ペニシリン/, "a slower initial read cannot erase a saved cause");
    notice.updateFor(12, undefined);
    assert.match(content(notice), /読み込めません/);
    assert.doesNotMatch(content(notice), /確認してなし/);
    notice.updateFor(12, {items: [], none: {}});
    assert.match(content(notice), /アレルギー：確認の記録なし/);
    assert.doesNotMatch(content(notice), /合成ペニシリン/);
  } finally {sandbox.api = prior;}
  // The visit card carries the primary condition and the allergy causes where staff look first.
  const card = run(`visitCard({patient_id: 1, patient_name: "合成 花子", kind: "pharmacy.home_visit", status: "planned",
    staff_name: "", start_time: "10:00", primary_condition: "合成型糖尿病",
    allergies: {items: [{kind: "allergy", cause: "合成ペニシリン", symptom: ""}], none: {}}})`);
  const flat = node => [node.textContent, ...node.children.map(flat)].join("\n");
  const text = flat(card);
  assert.match(text, /主な病名 合成型糖尿病/);
  assert.match(text, /合成ペニシリン/);
}

function checkReviewKeyboard() {
  const saved = {visualViewport: sandbox.visualViewport, innerHeight: sandbox.innerHeight, AbortController: sandbox.AbortController};
  const view = Object.assign(new EventTarget(), {height: 844, offsetTop: 0, scale: 1});
  const dialog = new Element("dialog");
  const sidebar = document.getElementById("sidebar"), style = sidebar.style;
  dialog.style = {setProperty(key, value) {this[key] = value;}, removeProperty(key) {delete this[key];}};
  try {
    Object.assign(sandbox, {visualViewport: view, innerHeight: 844, AbortController});
    assert.equal(sandbox.fitReviewViewport(dialog), undefined, "no keyboard tracking without fields");
    dialog.append(new Element("textarea"));
    const watch = sandbox.fitReviewViewport(dialog);
    const resize = (height, offsetTop, scale = 1) => {
      Object.assign(view, {height, offsetTop, scale});
      view.dispatchEvent(new Event("resize"));
    };
    resize(417, 186);
    assert.equal(dialog.style["--review-space"], "409px");
    assert.equal(dialog.style.insetBlock, "186px 241px");
    view.offsetTop = 500;
    view.dispatchEvent(new Event("scroll"));
    assert.equal(dialog.style.insetBlock, "427px 0px", "ignore rubber-band overscroll");
    resize(417, 12, 2);
    assert.equal(dialog.style.insetBlock, "", "do not jump under pinch zoom");
    assert.equal(dialog.style["--review-space"], undefined);
    resize(417, 0);
    resize(844, 0);
    assert.equal(dialog.style.insetBlock, "");
    assert.equal(dialog.style["--review-space"], undefined);
    watch.abort();
    resize(345, 30);
    assert.equal(dialog.style.insetBlock, "", "no tracking after close");
    sidebar.style = {...dialog.style};
    sandbox.fitPatientViewport(true);
    assert.equal(sidebar.classList.contains("fit-viewport"), true);
    assert.equal(sidebar.style["--list-height"], "345px", "opening above an existing keyboard");
    assert.equal(sidebar.style["--list-top"], "30px");
    view.offsetTop = 800;
    view.dispatchEvent(new Event("scroll"));
    assert.equal(sidebar.style["--list-top"], "499px");
    resize(300, 24, 2);
    assert.equal(sidebar.classList.contains("fit-viewport"), false, "pinch zoom stays native");
    assert.equal(sidebar.style["--list-height"], undefined);
    resize(300, 24);
    sandbox.fitPatientViewport(false);
    resize(240, 10);
    assert.equal(sidebar.style["--list-height"], undefined, "no residual keyboard height after close");
    assert.equal(sidebar.style["--list-top"], undefined);
  } finally {
    sandbox.fitPatientViewport(false);
    sidebar.style = style;
    Object.assign(sandbox, saved);
  }
}

function checkReviewViewport() {
  const saved = sandbox.ResizeObserver, focused = document.activeElement;
  const observed = [], details = new Element("div"), header = new Element("div");
  const identity = new Element("p"), evidence = new Element("div"), input = new Element("input");
  identity.className = "review-subject";
  details.append(header, evidence); header.append(identity); evidence.append(input);
  details.style = {}; header.style = {};
  let update, revealed = 0;
  input.scrollIntoView = () => {revealed++;};
  sandbox.ResizeObserver = class {
    constructor(step) {update = step;}
    observe(node) {observed.push(node);}
  };
  try {
    details.clientHeight = 500; details.scrollHeight = 500;
    header.offsetHeight = 144; identity.offsetHeight = 58;
    sandbox.fitReview(details, header, evidence);
    assert.deepEqual(observed, [details, header, evidence]);
    assert.equal(details.tabIndex, -1);
    assert.equal(header.style.top, "0px");
    input.focus();
    details.clientHeight = 200; update();
    assert.equal(details.tabIndex, 0, "a keyboard user can scroll after rotation");
    assert.equal(header.style.top, "-86px", "keep the patient in view");
    assert.equal(details.style.scrollPaddingBlockStart, "62px");
    assert.equal(revealed, 1);
    details.clientHeight = 136; update();
    assert.equal(header.style.top, "-144px", "allow all content to scroll on very short screens");
    details.clientHeight = 500; update();
    assert.equal(header.style.top, "0px");
    assert.equal(details.tabIndex, -1);
    const reason = new Element("textarea");
    reason.offsetHeight = 158; reason.style = {}; evidence.append(reason);
    details.clientHeight = 260;
    sandbox.fitReview(details, header, evidence);
    assert.equal(header.style.top, "-86px", "the reason has room when only the patient stays visible");
    assert.equal(reason.style.maxHeight, "188px");
    details.clientHeight = 200; update();
    assert.equal(reason.style.maxHeight, "128px", "the caret can reach both ends above the actions");
  } finally {
    document.activeElement = focused;
    if (saved) sandbox.ResizeObserver = saved; else delete sandbox.ResizeObserver;
  }
}

async function checkPrescriptionRecipient() {
  const run = code => vm.runInContext(code, sandbox);
  if (run("typeof rxDraftFrom") !== "function") return;
  const model = run("hc"), previous = {...model}, api = sandbox.api;
  const source = {patient_id: 1, name: "合成 元"};
  const rows = [source, {patient_id: 2, name: "合成 同名", kana: "ゴウセイ"},
    {patient_id: 12, name: "合成 同名", kana: "ゴウセイ"}, {patient_id: 3, name: "合成 範囲外"}];
  const requests = [];
  try {
    Object.assign(model, {enabled: true, mode: "patients", patientView: "unified", patient: 1, actor: 4,
      patientIdentity: source, patients: [], people: [], scope: "mine", scopeResolved: {patients: [1, 2, 12], projects: []}});
    assert.match(run("rxPatient(1)[1]"), /合成 元.*患者ID 1/);
    sandbox.api = async (kind, args) => {
      requests.push([kind, args.q, args.scope, args.actor]);
      if (requests.length === 1) throw new Error("合成の取得失敗");
      if (kind === "hc/patients") return {items: rows};
      if (kind === "hc/patient") return {patient: {...rows[1], name: "合成 変更後"}};
      throw new Error(kind);
    };
    const box = run("rxDraftFrom")({patient_id: 1, void_kind: "wrong_patient"}, () => {});
    const pick = box.querySelector("select"), search = box.querySelector("input"), go = button(box, "写す先を確認");
    await new Promise(setImmediate);
    assert.ok(go.disabled && pick.disabled);
    assert.match(content(box), /写す先の患者を読み込めません/);
    await button(box, "もう一度読み込む").onclick();
    assert.deepEqual(requests, Array(2).fill(["hc/patients", "", "mine", 4]));
    assert.deepEqual(pick.options.map(option => option.value), ["", "2", "12"]);
    assert.deepEqual(pick.options.slice(1).map(option => option.textContent), ["合成 同名（患者ID 2）", "合成 同名（患者ID 12）"]);
    assert.ok(go.disabled, "a patient must be deliberately selected");
    pick.value = "12"; pick.onchange();
    assert.equal(go.disabled, false);
    search.value = "ごうせい ２"; search.oninput();
    assert.deepEqual(pick.options.map(option => option.value), ["", "2"]);
    assert.ok(go.disabled && !pick.value, "editing the search clears the previous selection");
    pick.value = "2"; pick.onchange();
    await go.onclick();
    assert.match(content(box), /患者の情報が変わりました/);
    assert.equal(box.querySelector("form"), null);
    assert.equal(model.patients.length, 0, "recipient lookup does not change the sidebar");
    assert.equal(model.people.length, 0, "recipient lookup does not replace the shared patient directory");
    run("hcScreen()");
    assert.equal(run("rxPatient(1)[1]"), "患者ID 1", "leaving the chart drops its identity");
  } finally {
    Object.assign(model, previous);
    sandbox.api = api;
  }
}

// el(tag, text, cls, attrs) sets the properties the forms are read from: a select posts the option's value, not its label.
async function checkElementAttributes() {
  const run = code => vm.runInContext(code, sandbox);
  run('hc.meta = {qualifications: {}, roles: {}, visit_kinds: {"pharmacy.home_visit": "訪問"}}; hc.staff = [{staff_id: 4, name: "合成 職員", active: true}, {staff_id: 9, name: "退職済み", active: false}]');
  const series = run("seriesForm({patient_id: 5}, async () => {})");
  const selects = series.querySelectorAll("select");
  assert.ok(selects.some(select => select.options.some(option => option.value === "pharmacy.home_visit" && option.textContent === "訪問")), "visit kind posts its code");
  assert.ok(selects.some(select => select.options.map(option => option.value).join() === ",4"), "staff posts its id; the empty choice stays empty");
  assert.deepEqual(series.querySelectorAll("input").map(input => input.type), ["date", "date", "time", "date", "hidden"]);
  const rule = series.querySelector('[name="rule"]');
  rule.value = "monthly"; rule.listeners.change();
  assert.equal(series.querySelector('[name="weekday"]').closest(".hc-field").hidden, true);
  assert.equal(run('recurrenceText({rule: "monthly", start_date: "2028-01-31", weekday: 0})'), "毎月31日（短い月は月末）");
  assert.ok(button(series, "訪問日を確認"));
  assert.equal(series.querySelectorAll("input")[0].required, true);
  if (typeof sandbox.rxVoidForm === "function") {
    const overrides = {reviewAction: sandbox.reviewAction, api: sandbox.api, hcPost: sandbox.hcPost,
      showPrintPreview: sandbox.showPrintPreview};
    const issued = [], printed = [];
    let shownId = 2;
    const documentFor = id => ({patient_id: 1, plan_id: id, version: 4, confirmed: false, watermark: "下書き",
      title: "合成の計画書", fields: [["管理", "<合成>"]], digest: "合成の照合値"});
    try {
      run("hc.actor = 1");
      sandbox.api = async (path, query) => {
        assert.equal(path, "hc/pharmacy/care-plan-document");
        assert.equal(query.plan_id, 1);
        assert.equal(query.version, 4);
        return {document: documentFor(shownId)};
      };
      sandbox.reviewAction = async review => {assert.match(review.fields[1][1], /計画 1 .*第4版.*下書き/); return true;};
      sandbox.hcPost = async (path, body) => {issued.push([path, body]); return {document: documentFor(1)};};
      sandbox.showPrintPreview = (title, trigger, paper) => printed.push(content(paper));
      const preview = () => run('planDocumentAction(1, {plan_id: 1, version: 4, status: "draft"}, () => {})');
      await button(preview(), "下書きの書面を確認").onclick();
      assert.equal(issued.length, 0, "a different plan must not be issued");
      shownId = 1;
      await button(preview(), "下書きの書面を確認").onclick();
      assert.deepEqual(JSON.parse(JSON.stringify(issued)), [["pharmacy/care-plan-document.issue",
        {patient: 1, plan_id: 1, expected_version: 4, draft: true, expected_digest: "合成の照合値"}]]);
      assert.match(printed[0], /下書き[\s\S]*<合成>/);
    } finally {Object.assign(sandbox, overrides);}
    const report = {report_id: 3, record_id: 4, patient_id: 1, version: 2, status: "confirmed", provided_on: ""};
    assert.match(sandbox.reportState(report), /提供の記録なし/);
    assert.match(sandbox.reportState({...report, provided_on: "2026-11-15"}), /記録済み/);
    try {
      const doc = {...report, fields: [["宛先", "合成"]], source_version: 2, watermark: ""};
      sandbox.api = async (path, query) => {
        assert.equal(path, "hc/pharmacy/report-document");
        assert.deepEqual(JSON.parse(JSON.stringify(query)), {id: 3, patient_id: 1, version: 2});
        return {document: doc};
      };
      assert.equal(await sandbox.readReportDocument(report), doc);
      for (const patch of [{report_id: 5}, {record_id: 2}, {patient_id: 2}, {version: 3},
        {status: "draft"}, {watermark: "下書き"}, {source_version: null}]) {
        sandbox.api = async () => ({document: {...doc, ...patch}});
        await assert.rejects(() => sandbox.readReportDocument(report), /対象の報告/);
      }
    } finally {Object.assign(sandbox, overrides);}
    const changes = run(`planDiff({consent_on: "2026-10-10", guidance: "同じ値", management: "元の方法"},
      {guidance: "同じ値", management: "新 <b> & 注記"}, "第2版", "第3版")`);
    assert.match(content(changes), /第2版[\s\S]*元の方法[\s\S]*第3版[\s\S]*新 <b> & 注記/);
    assert.match(content(changes), /同意日[\s\S]*未入力/);
    assert.doesNotMatch(content(changes), /同じ値/);
    assert.match(content(run('planInfo({instruction_note: "医師の内容", consent_note: "同意の記録", emergency_doc_on: "2028-02-29"})')),
      /医師の内容[\s\S]*同意の記録[\s\S]*2028-02-29/);
    const record = run("pharmacyRecordContents({patient_specific: '見本の確認', leftover_none: 1, leftover: '見本の補足'})");
    assert.match(content(record), /見本の確認/);
    assert.match(content(record), /残薬なし/);
    assert.match(content(record), /見本の補足/);
    const voided = run("rxVoidForm({prescription_id: 1, version: 1, issued_on: '2026-12-01'}, () => {})");
    assert.equal(voided.querySelector("select").options[0].value, "", "a reason must be chosen deliberately");
    assert.deepEqual(voided.querySelector("select").options.map(item => item.value),
      ["", "wrong_patient", "entry_error", "reissued", "duplicate", "other"], "void kind posts the enum, not the Japanese label");
    const coverage = run(`periodEditor(1, () => {}, {kinds: {medical: "医療保険", care: "介護保険"},
      care_levels: [""], methods: {card: "被保険者証", online: "オンライン"}, items: []}, {insurance: true})`);
    assert.equal(coverage.querySelector('[name="confirmed_method"]').options[0].value, "");
    assert.equal(run("periodStatus({started_on: '2026-12-01', ended_on: '2026-12-15'}, '2026-12-15')"), "適用中");
    assert.equal(run("periodStatus({started_on: '2026-12-16', ended_on: ''}, '2026-12-15')"), "開始前");
    assert.equal(run("periodStatus({started_on: '2026-12-01', ended_on: '2026-12-14'}, '2026-12-15')"), "終了");
    assert.ok(run("periodConflict([{started_on:'2026-12-10',ended_on:'2026-12-12'}],null,'2026-12-12','')"));
    assert.equal(run("periodConflict([{started_on:'2026-12-10',ended_on:'2026-12-12'}],null,'2026-12-13','')"), undefined);
    assert.deepEqual(coverage.querySelector('[name="kind"]').options.map(option => option.value), ["", "medical", "care"]);
    assert.equal(coverage.querySelector('[name="started_on"]').type, "date");
  }
}
async function checkMemoEditor() {
  const run = code => vm.runInContext(code, sandbox), errors = document.getElementById("error");
  run('hc.enabled = true; hc.actor = 1; hc.csrf = "synthetic"');
  const added = new Set();
  sandbox.window = {addEventListener: (type, handler) => added.add(handler), removeEventListener: (type, handler) => added.delete(handler)};
  let reloaded = 0;
  sandbox.reload = async () => {reloaded++;};
  const open = id => run(`memoEditor({visit_id: ${id}, status: "planned", memo: {latest: {body: "既存"}}}, reload)`);
  const first = open(1), second = open(2);
  // The save button and its state line are in the editor (they were built into an ignored argument once).
  assert.ok(button(first, "メモを保存"), "save button is present");
  const [area1, area2] = [first, second].map(box => box.querySelector("textarea"));
  const type = (area, text) => {area.value = text; area.listeners.input();};
  type(area1, "合成の新しい文"); type(area2, "合成の別の文");
  assert.equal(added.size, 1, "one shared leave guard, however many editors are dirty");
  // A failed save keeps the typed text and the 未保存 state.
  sandbox.fetch = async () => reply({error: "invalid_fields", fields: []}, false, 400);
  await button(first, "メモを保存").onclick();
  assert.equal(area1.value, "合成の新しい文", "the input survives a failed save");
  assert.match(content(first), /未保存/);
  assert.ok(!button(first, "メモを保存").disabled, "the save can be pressed again");
  assert.equal(errors.hidden, false);
  assert.equal(reloaded, 0);
  errors.hidden = true; errors.textContent = "";
  // One save does not drop the guard while the other editor is still dirty; the last save does.
  sandbox.fetch = async (_url, init) => {
    const {body, visit} = JSON.parse(init.body);
    return reply({record: {memo_id: visit, visit_id: visit, body}, warnings: []});
  };
  await button(first, "メモを保存").onclick();
  assert.match(content(first), /保存済み/);
  assert.equal(added.size, 1, "the other editor is still dirty");
  await button(second, "メモを保存").onclick();
  assert.equal(added.size, 0, "no editor is dirty: no leave prompt");
  assert.equal(reloaded, 2);
  // A late response confirms only the submitted text. Later input is a separate unsaved draft.
  let release;
  sandbox.fetch = (_url, init) => new Promise(resolve => {
    const {expected_memo_id, visit, body} = JSON.parse(init.body);
    assert.equal(expected_memo_id, 1);
    release = () => resolve(reply({record: {memo_id: 3, visit_id: visit, body}, warnings: []}));
  });
  type(area1, "送った文");
  const pending = button(first, "メモを保存").onclick();
  assert.ok(button(first, "メモを保存").disabled);
  type(area1, "送信後の追記");
  release(); await pending;
  assert.equal(area1.value, "送信後の追記");
  assert.match(content(first), /未保存/);
  assert.equal(added.size, 1);
  sandbox.fetch = async () => reply({error: "version_conflict"}, false, 409);
  await button(first, "メモを保存").onclick();
  assert.equal(area1.value, "送信後の追記");
  assert.ok(button(first, "メモを保存").disabled);
  assert.ok(button(first, "最新のメモを確認"));
  assert.equal(reloaded, 3);
  type(area1, "送った文");
  const previous = sandbox.api;
  let checked;
  try {
    sandbox.api = async (kind, options) => {
      checked = [kind, options.visit];
      return {items: [{visit_id: 1, status: "planned", memo: {latest: {memo_id: 8, body: "送信後の追記"}}}]};
    };
    await button(first, "最新のメモを確認").onclick();
  } finally {sandbox.api = previous;}
  assert.deepEqual(checked, ["hc/visits", 1]);
  assert.equal(area1.value, "送った文", "reading back must not replace edits made during a conflict");
  type(area1, "送信後の追記");
  assert.equal(added.size, 0);
  delete sandbox.window;
}
async function checkNavBadgesAndPatientView() {
  const run = code => vm.runInContext(code, sandbox);
  run('hc.enabled = true; hc.actor = 1; hc.csrf = "synthetic"; hc.navLoaded = false; hc.navCounts = {today: null, visits: null}');
  let counts = {signal: 2, task: 1}, reads = 0;
  sandbox.api = async kind => {
    if (kind === "followups") {reads++; return {items: [{item_id: "a"}], counts};}
    if (kind === "hc/days") return {days: [{planned: 1, done: 1}]};
    throw new Error(`unexpected ${kind}`);
  };
  const requestBefore = run("hc.request");
  run("renderScreenNav()");
  await run("refreshNavBadges()");
  const today = () => document.getElementById("hc-modes").children.find(node => node.screenKey === "today");
  assert.match(content(today()), /今日[\s\S]*確認項目 3件/, "the badge counts open follow-ups from the response's counts");
  assert.doesNotMatch(content(today()), /未確認|対応待ち|未対応/);
  const visits = () => document.getElementById("hc-modes").children.find(node => node.screenKey === "visits");
  assert.match(content(visits()), /本日 2件/);
  assert.match(visits().querySelector(".nav-badge").title, /予定と実施の合計 2件（中止を除く）/);
  assert.equal(run("hc.request"), requestBefore, "the badge read does not share the patient list's stale-response counter");
  // Redrawing the bar does not read again; a write does.
  const before = reads;
  run("renderScreenNav()");
  await Promise.resolve();
  assert.equal(reads, before, "no re-read on a redraw");
  counts = {signal: 5};
  sandbox.fetch = async () => reply({record: {}, warnings: []});
  await run('hcPost("check.dismiss", {})');
  for (let i = 0; i < 30; i++) await Promise.resolve();
  assert.equal(run("hc.navCounts.today"), 5, "re-read after a write");
  // No honest number, no badge.
  counts = undefined;
  await run("refreshNavBadges()");
  assert.equal(run("hc.navCounts.today"), null);
  assert.doesNotMatch(content(today()), /確認項目|対応待ち/);
  const navApi = sandbox.api, finishes = [], weekReads = [];
  sandbox.api = async (kind, params) => {
    if (kind === "followups") {
      if (params.kinds) return {items: [], counts: {signal: 7}, not_counted: []};
      return new Promise(resolve => finishes.push(n => resolve({items: [], counts: {signal: n}, not_counted: []})));
    }
    if (kind === "hc/days") {
      weekReads.push(params.from);
      return {days: [{date: params.from, planned: 2, done: 1}]};
    }
    return {items: []};
  };
  run('invalidateNavBadges(); hc.mode = "today"; hc.todayKind = ""');
  const initial = run("refreshNavBadges()"), view = run("showToday()");
  const week = run("showDay(siteToday())");
  await week;
  assert.equal(weekReads.length, 1, "today's visits join the pending week summary");
  assert.equal(run("hc.navCounts.visits"), 3, "today's follow-ups are still pending");
  run("renderScreenNav()");
  assert.equal(finishes.length, 1, "the unfiltered landing screen shares the first page with its badge");
  run('hc.todayKind = "signal"');
  await run("showToday()");
  assert.match(content(document.getElementById("panel-view")), /すべて（7件）/);
  run('hc.todayKind = ""; navBadgesStale()');
  assert.equal(finishes.length, 2, "a write cannot share a read started before the write");
  finishes[1](9); await run("pendingBadges.done");
  finishes[0](2); await Promise.all([initial, view]);
  assert.equal(run("hc.navCounts.today"), 9, "late first load cannot overwrite a newer count");
  assert.equal(run("pendingBadges"), null);
  const requests = [];
  sandbox.api = async (kind, params) => {
    if (kind !== "followups") return {items: [], days: []};
    requests.push([params.badge, params.kinds]);
    if (params.badge === "counts") return {computed: true, counts: {urgent: 4}};
    return {computed: true, counts: {urgent: 4}, items: [], not_counted: []};
  };
  run('invalidateNavBadges(); hc.mode = "patients"; hc.todayKind = ""');
  const numberOnly = run("refreshNavBadges()");
  run('hc.mode = "today"');
  await Promise.all([numberOnly, run("showToday()")]);
  assert.deepEqual(requests, [["counts", undefined], [undefined, undefined]], "counts cannot take the place of a page");
  assert.match(content(document.getElementById("panel-view")), /すべて（4件）/);
  run('invalidateNavBadges(); hc.todayKind = "urgent"');
  await Promise.all([run("refreshNavBadges()"), run("showToday()")]);
  assert.deepEqual(requests.slice(2), [["page", "urgent"]], "the selected kind shares only its own first page");
  run('hc.todayKind = ""');
  sandbox.api = navApi;
  // The unified list's selected patient survives a reload, and its ledger rows serve the heading and the picker.
  run('hc.mode = "patients"; hc.patientView = "unified"; hc.patient = 7; hc.scope = "all"; hc.patients = []; hc.people = [{patient_id: null, name: "合成 MCSのみ"}, {patient_id: 7, name: "合成 台帳あり"}]');
  assert.equal(run('currentScreenHash().get("patient")'), "7");
  assert.equal(run("JSON.stringify(ledgerPatients().map(row => row.patient_id))"), "[7]");
  run('hc.patientView = "mcs"');
  assert.equal(run('currentScreenHash().get("patient")'), null, "the MCS view names a project, not a ledger patient");
  run('hc.patientView = "unified"; hc.patient = null; hc.people = []');
  // Without the home-care ledger the patient screen is the MCS list: the unified one would ask the ledger for people.
  sandbox.api = async kind => {
    if (kind === "session") return {csrf: "x", homecare: false, routes: false, resident: false, user: null, summary: false};
    throw new Error(`unexpected ${kind}`);
  };
  await run("initHomecare()");
  assert.equal(run("hc.patientView"), "mcs");
  run('hc.patientView = "unified"; hc.enabled = true');
  sandbox.api = realApi;
}
async function checkPeriodReport() {
  const run = code => vm.runInContext(code, sandbox);
  run('hc.enabled = true; hc.actor = 1; hc.csrf = "synthetic"; hc.printSheet = null; hc.staff = []');
  const rows = (a, b) => [["訪問", a], ["中止", b]];
  const payload = {
    selected: {start: "2026-12-01", end: "2026-12-07", missing: [], series: {},
               sections: {"訪問日別の実績": rows(10, 2), "患者の増減": [["新規登録", 1, "人"]], "投稿・削除済みを除く": [["投稿", 20]]}},
    previous: {start: "2026-11-24", end: "2026-11-30", missing: [], series: {},
               sections: {"訪問日別の実績": rows(8, 1), "患者の増減": [["新規登録", 2, "人"]], "投稿・削除済みを除く": [["投稿", 12]]}},
    current: {start: "2026-12-14", end: "2026-12-14", missing: [], series: {},
              sections: {"利用中の患者・現在": [["利用中", 5, "人"]], "訪問予定・今日を除く": [["今後7日間", 4]]}},
    choices: {}, favorites: ["投稿・削除済みを除く"], snapshot: {generation_id: "g1", generated_at: 1797000000}};
  sandbox.api = async kind => {
    if (kind === "ops/statistics.period") return payload;
    throw new Error(`unexpected ${kind}`);
  };
  sandbox.window = {print: () => printed++};
  const blobs = [];
  sandbox.Blob = class {constructor(parts) {this.parts = parts; blobs.push(this);}};
  sandbox.URL = {createObjectURL: () => "blob:fake", revokeObjectURL() {}};
  let printed = 0;
  const output = run('el("div")');
  await run("renderPeriod")(output, payload, "");
  const text = content(output);
  assert.match(text, /業務月報　2026-12-01 〜 2026-12-07/);
  // The delta is the selected value minus the comparison one.
  const cardOf = title => output.querySelectorAll(".card").find(node => node.querySelector("h3").textContent === title);
  const visitTds = cardOf("訪問日別の実績").querySelectorAll("tr")[1].querySelectorAll("td").map(node => node.textContent);
  assert.deepEqual(visitTds, ["10", "8", "+2"]);
  // A pinned section leads its group, ahead of the unpinned ones; the current sections render after their heading.
  const titles = () => output.querySelectorAll(".card").map(node => node.querySelector("h3").textContent);
  assert.ok(titles().indexOf("投稿・削除済みを除く") < titles().indexOf("訪問日別の実績"), `favorites first: ${titles()}`);
  assert.ok(titles().includes("利用中の患者・現在") && titles().includes("訪問予定・今日を除く"), "current sections render");
  assert.match(text, /現在の状況と今後の予定　2026-12-14/);
  // Starring a section posts the office-shared favorite and reorders the group without a reload.
  const posted = [];
  sandbox.fetch = async (route, options) => {posted.push([route, JSON.parse(options.body)]); return reply({done: true});};
  const star = cardOf("訪問日別の実績").querySelectorAll("button").find(node => node.textContent === "☆ お気に入り");
  await star.onclick(); await settle();
  assert.equal(posted[0][0], "api/hc/statistics.favorite");
  assert.deepEqual(posted[0][1], {section: "訪問日別の実績", favorite: true, actor: 1});
  assert.equal(star.textContent, "★ 登録済み");
  assert.ok(titles().indexOf("訪問日別の実績") < titles().indexOf("患者の増減"), "new favorite pinned without a reload");
  // The monthly report prints from an in-page sheet: the app hides behind the body class, no buttons on paper.
  output.querySelectorAll("button").find(node => node.textContent === "月報を印刷").onclick();
  assert.equal(printed, 1);
  const sheet = document.body.children.find(node => node.className === "print-sheet");
  assert.ok(sheet, "the report prints as a page section");
  assert.equal(document.body.classList.contains("printing"), true);
  const copy = sheet.querySelector(".hc-period");
  assert.equal(copy.querySelectorAll("button").length, 0, "no interactive control reaches the paper");
  assert.match(content(copy), /訪問（件）/);
  assert.match(content(sheet), /個人の名前は出ません/);
  sheet.querySelectorAll("button").find(node => node.textContent === "閉じる").onclick();
  assert.equal(document.body.classList.contains("printing"), false);
  // The CSV carries only aggregate values and fixed labels, quoted, one row per metric.
  output.querySelectorAll("button").find(node => node.textContent === "集計CSV").onclick();
  assert.equal(blobs.length, 1, "the download is one blob");
  const csvText = blobs[0].parts[0];
  assert.match(csvText, /^\uFEFF"集計期間","比較期間","分類","項目","単位","対象","比較","差"/);
  assert.match(csvText, /"訪問日別の実績","訪問","件","10","8","2"/);
  assert.match(csvText, /\r\n/);
  assert.doesNotMatch(csvText, /合成 患者|合成 薬剤師/);
  // Small monetary differences are significant when the source reports six decimal places.
  const precision = run('el("div")');
  run("renderPeriod")(precision, {...payload,
    selected: {...payload.selected, sections: {"公開月": [["金額", 0.000128, "USD"]]}},
    previous: {...payload.previous, sections: {"公開月": [["金額", 0.000125, "USD"]]}}}, "");
  const money = precision.querySelector(".period-table");
  assert.ok(money.classList.contains("period-large"));
  assert.deepEqual(money.querySelectorAll("td").map(td => td.textContent),
    ["0.000128", "0.000125", "+0.000003"]);
  // The period panel validates its range before it asks the server.
  sandbox.api = async () => {throw new Error("must not be called");};
  const panel = run("periodReport(() => true)");
  const start = panel.querySelectorAll("input")[0], end = panel.querySelectorAll("input")[1];
  start.value = "2026-12-31"; end.value = "2026-12-01";
  await panel.querySelectorAll("button").find(node => node.textContent === "集計する").onclick();
  await settle();
  assert.match(content(panel), /366日以内の期間を指定してください/);
  delete sandbox.window; delete sandbox.Blob; delete sandbox.URL;
}
async function checkAdminUx() {
  const run = code => vm.runInContext(code, sandbox);
  const text = node => content(node);
  // Trends: a bin with no record inside the verified range is said to be treated as zero, never drawn as a measured
  // zero; a bin past the range is not fetched; a series without a verified range is never padded; partial bins name their days.
  const trend = (series, coverage, start = "2026-12-01", end = "2026-12-31", unit = "週") => {
    const box = run("periodTrends")({投稿: series}, {}, {start, end}, coverage);
    const [metricPick, unitPick] = box.querySelectorAll("select");
    metricPick.value = "投稿"; unitPick.value = unit; unitPick.onchange();
    return box.querySelector(".hc-period-trend");
  };
  const lines = list => list.children.filter(node => node.tagName === "div");
  const covered = trend({"2026-12-02": 3, "2026-12-30": 1}, {投稿: "2026-12-20"});
  const rows = lines(covered).map(text);
  assert.equal(rows.length, 5, rows.join("|"));
  assert.match(rows[0], /2026-11-30（12\/1〜12\/6のみ）[\s\S]*3件/);
  assert.match(rows[1], /2026-12-07\n記録なし（0件として扱っています）/);
  assert.equal(lines(covered)[1].querySelector("meter"), null, "a padded bin draws no meter");
  assert.match(rows[3], /2026-12-21\n未取得（取得範囲より後の期間です）/);
  assert.match(rows[4], /2026-12-28（12\/28〜12\/31のみ）[\s\S]*1件[\s\S]*未取得の可能性/);
  // A partial last bin is checked only for the days the period holds.
  assert.doesNotMatch(text(trend({"2026-12-30": 1}, {投稿: "2026-12-31"})), /未取得/);
  const unknown = trend({"2026-12-02": 3, "2026-12-30": 1}, {});
  assert.equal(lines(unknown).length, 2, "no verified range: only bins with records");
  assert.match(text(unknown), /取得範囲を確認できないため、記録のある区分だけ/);
  assert.doesNotMatch(text(unknown), /0件として扱って|(?:^|\D)0件/);
  // The period table says why a value is blank and signs every difference.
  const output = run('el("div")');
  const report = (sections, extra = {}) => ({start: "2026-12-01", end: "2026-12-07", missing: [], series: {}, sections, ...extra});
  run("renderPeriod")(output, {
    selected: report({"通知": [["カード", null], ["中央値", null, "時間"], ["減った", 2]]}, {unavailable: {"通知": ["カード"]},
      tables: {staff_load: [{staff_id: null, visits: 2, emergency: 0, records_confirmed: null, tasks_done: null}]}}),
    previous: report({"通知": [["カード", 3], ["中央値", null, "時間"], ["減った", 5]]}),
    current: report({}), choices: {}, favorites: [], snapshot: {generation_id: "g", generated_at: 1797000000}}, "");
  const cells = label => output.querySelectorAll("tr").find(row => row.querySelector("th")?.textContent.startsWith(label))
    .querySelectorAll("td").map(cell => cell.textContent);
  assert.deepEqual(cells("カード"), ["取得できない", "3", "計算できない"]);
  assert.deepEqual(cells("中央値"), ["対象なし", "対象なし", "計算できない"]);
  assert.deepEqual(cells("減った"), ["2", "5", "−3"]);
  assert.deepEqual(cells("担当未定"), ["2", "0", "対象なし", "対象なし"]);
  assert.doesNotMatch(text(output), /—/);
  {
    const files = [], saved = {Blob: sandbox.Blob, downloadBlob: sandbox.downloadBlob};
    sandbox.Blob = class {constructor(parts) {this.parts = parts;}};
    sandbox.downloadBlob = blob => files.push(blob.parts.join(""));
    try {output.querySelectorAll("button").find(node => node.textContent === "集計CSV").onclick();}
    finally {Object.assign(sandbox, saved);}
    const rows = files[0].replace(/^\uFEFF/, "").split("\r\n");
    const row = label => rows.find(line => line.includes(`"${label}"`));
    assert.match(row("カード"), /"件","取得できない","3","計算できない"$/);
    assert.match(row("中央値"), /"時間","対象なし","対象なし","計算できない"$/);
    assert.match(row("減った"), /"件","2","5","'-3"$/, "a number stays a number");
  }
  // Choosing a section only selects it; the move button moves the focus.
  const lookup = output.querySelector(".stats-lookup");
  const pick = lookup.querySelector("select"), go = lookup.querySelector("button");
  document.activeElement = pick; pick.value = "0"; pick.onchange?.();
  assert.equal(document.activeElement, pick, "selecting keeps the focus on the list");
  assert.equal(go.textContent, "移動");
  go.onclick();
  assert.equal(document.activeElement.textContent, "通知");
  // Office figures open the list behind them; an unread figure stays plain text.
  const opened = [], saved = {setScreen: sandbox.setScreen, openPatient: sandbox.openPatient, openTaskView: sandbox.openTaskView};
  sandbox.setScreen = (key, options) => opened.push([key, options || null]);
  sandbox.openPatient = id => opened.push(["patient", id]);
  sandbox.openTaskView = view => opened.push(["tasks", view]);
  try {
    const cards = run("el")("div", null, "", ...run("overviewCards")({
      patients: {no_next: 2, no_team: 1, no_next_patients: [{patient_id: 8, name: "合成 予定なし"}, {patient_id: 9, name: "合成 予定なし二"}],
                 no_team_patients: [{patient_id: 10, name: "合成 担当なし"}],
                 stale: [{patient_id: 7, name: "合成 患者", days_since: 15, has_planned: false}]},
      notices: {open: 4}, collaboration: {tasks: {overdue: 3}},
      staff_load: {items: [{staff_id: 1, name: "合成 薬剤師", week_count: 45, week_target: 40}],
                   over_weekly_guide: [{staff_id: 1, name: "合成 薬剤師", week_count: 41}]}}));
    const button = label => cards.querySelectorAll("button").find(node => (node["aria-label"] || node.textContent).startsWith(label));
    // A patient count opens the list of the same patients, each opening that patient's page.
    const listOf = summary => cards.querySelectorAll("details").find(node => node.querySelector("summary").textContent === summary);
    button("次の訪問予定がない患者の一覧").onclick();
    assert.equal(listOf("次の訪問予定がない患者の一覧").open, true);
    assert.equal(document.activeElement, listOf("次の訪問予定がない患者の一覧").querySelector("summary"));
    button("担当職員がいない患者の一覧").onclick();
    assert.equal(listOf("担当職員がいない患者の一覧").open, true);
    button("期限超過のタスク").onclick();
    button("今日の画面でお知らせ").onclick();
    button("合成 予定なし二").onclick();
    button("合成 担当なし").onclick();
    button("合成 患者").onclick();
    assert.deepEqual(JSON.parse(JSON.stringify(opened)), [["tasks", "overdue"], ["today", {focusNotices: true}], ["patient", 9], ["patient", 10], ["patient", 7]]);
    const quiet = run("el")("div", null, "", ...run("overviewCards")({notices: {open: null}, patients: {no_next: 0, no_team: null}}));
    assert.equal(quiet.querySelectorAll("button").filter(node => node["aria-label"]).length, 0, "an unread or zero count is not a link");
    const load = text(cards);
    assert.match(load, /45件\n目安超/);
    assert.doesNotMatch(load, /週40件超/);
    assert.match(load, /週40件の確認（対象の種類の訪問だけを数えた件数）: 合成 薬剤師（41件）/);
  } finally {Object.assign(sandbox, saved);}
  // A configuration error leads the system page; the cloud mode is said in words.
  const [head, sections] = run("systemDetails")({operation: {status: "ok", recorded_at: 100, observed_at: 160},
    config_summary: {available: true, validation_errors: 2, validation_warnings: 5, cloud_llm_budget: {mode: "dry_run", monthly_cost_limit_usd: 150}}});
  assert.equal(head.querySelector("h2").textContent, "運用構成にエラーがあります");
  assert.match(text(head), /エラーが2件[\s\S]*構成チェック/);
  const config = sections.querySelectorAll(".card").at(-1);
  assert.deepEqual(config.querySelectorAll("dt").slice(0, 2).map(node => node.textContent), ["構成チェックのエラー", "構成チェックの警告"]);
  assert.match(text(config), /送信せずに試すだけ（月次 \$150）/);
  assert.doesNotMatch(text(config), /dry_run/);
  // Attachments: the original opens in a new tab, and one that cannot be opened here points to its MCS room.
  const entry = file => run("attachmentEntry")(file, 1);
  const linkOf = node => find(node, item => item.tagName === "a");
  assert.equal(linkOf(entry({attachment_id: 1, state: "downloaded", ocr: {}})).textContent, "原本を開く（新しいタブ）");
  for (const state of ["failed", "pending", "pruned"]) {
    const link = linkOf(entry({attachment_id: 2, state, mcs_url: "https://example.invalid/projects/medical/1", ocr: {}}));
    assert.equal(link?.textContent, "MCS で原本を確認する（新しいタブ）", state);
    assert.equal(link.href, "https://example.invalid/projects/medical/1");
  }
  assert.equal(linkOf(entry({attachment_id: 3, state: "failed", mcs_url: null, ocr: {}})), null, "a group room has no derived address");
  assert.doesNotMatch(text(entry({attachment_id: 4, state: "downloaded", ocr: {state: "unknown", reason: "config_unreadable"}})), /OCR/);
  const mcsText = text(run("mcsStatsCards")({counts: {}}));
  assert.doesNotMatch(mcsText, /構成要素|投稿者ID不明/);
  assert.match(mcsText, /通知を分けて送った部分（合計）[\s\S]*観測済み・投稿者を特定できない投稿|観測済み・投稿者を特定できない投稿[\s\S]*通知を分けて送った部分（合計）/);
  // Office settings speak Japanese: no setting key, raw choice value or internal badge reaches the staff.
  const priorApi = sandbox.api;
  sandbox.api = async kind => kind === "hc/settings" ? {settings: {"core.security.normal_mode_write_level": {module: "core",
    label: "通常起動で許す操作の範囲", type: "enum", enum: ["read_only", "nonclinical_write", "clinical_draft"], value: "read_only",
    default: "nonclinical_write", version: 1, resident_required: true, security_sensitive: true}}} : {items: [], more: false};
  try {
    await run('showOffice({section: "settings"})');
    const settingsText = text(document.getElementById("panel-view"));
    assert.match(settingsText, /事業所の画面でのみ変更/);
    assert.match(settingsText, /既定値: 非臨床の記録まで/);
    assert.doesNotMatch(settingsText, /キー:|read_only|nonclinical_write|常駐必須/);
  } finally {sandbox.api = priorApi;}
}
async function checkRoundBatches() {
  const run = code => vm.runInContext(code, sandbox);
  const group = run("roundBatch"), send = run("submitRoundBatch");
  const previous = {api: sandbox.api, opsPost: sandbox.opsPost, reviewAction: sandbox.reviewAction};
  const limits = {max_items: 100, entry_bytes: 155, budget: 16148};
  const items = Array.from({length: 104}, (_, i) => ({item_id: String(i), project_id: 23456789,
    message_id: 10000000 + i, kind: "mention", patient_name: "合成 患者"}));
  const extra = [{...items[1], kind: "urgent"}, {...items[1], project_id: 8}];
  const first = group([...extra, ...items], items[0], limits);
  const last = group(items, items.at(-1), limits);
  assert.equal(first.rows.length, 99);
  assert.equal(first.remaining, 5);
  assert.deepEqual([...first.rows, ...last.rows], items);
  assert.equal(group(items, items[0], null).rows.length, 100);
  assert.equal(group(extra, extra[0], limits).rows.length, 0);
  assert.equal(run("batchDuration(850)"), "1秒未満");
  assert.equal(run("batchDuration(61300)"), "約1分2秒");
  assert.equal(run("batchDuration(60000, false)"), "1分");
  const posts = items.slice(0, 2), project = posts[0].project_id;
  const data = posts.map(item => ({project_id: project, message_id: item.message_id, body_state: "full",
    body_complete: true, body_text: "合成本文 " + item.item_id, posted_at_ts: 1700000000}));
  const payload = {command_id: "synthetic", project_id: project,
    entries: posts.map(row => ({entry_command_id: "entry" + row.item_id, message_id: row.message_id}))};
  const digest = "a".repeat(64);
  let reads = 0, approvals = 0, writes = 0, receipts = 0, valid = true, ok = false, response, elapsed = 0;
  const buttonNode = run('el("button", "まとめて確認")'), output = run('el("div")');
  const frame = {status: output, current: () => valid};
  let timer = null;
  sandbox.performance = {now: () => elapsed};
  sandbox.setInterval = callback => {timer = callback; return 1;};
  sandbox.clearInterval = () => {timer = null;};
  sandbox.opsPost = async route => {
    if (route.endsWith(".preview")) return {payload, payload_hash: digest};
    writes++;
    throw Object.assign(new Error("response lost"), {unknown: true});
  };
  sandbox.api = async (route, params) => {
    if (route === "ops/receipt") {
      receipts++;
      return {receipt: {outcome: receipts > 1 ? "applied" : "unknown"}};
    }
    assert.equal(route, "evidence");
    assert.equal(params.project, project);
    assert.equal(params.messages, "10000000,10000001");
    reads++;
    return {project_id: project, items: response};
  };
  sandbox.reviewAction = async options => {
    approvals++;
    assert.match(content(options.estimate), /記録の反映/);
    assert.match(content(options.controls[0]), /合成本文 0/);
    assert.match(content(options.controls[1]), /合成本文 1/);
    assert.equal(options.controls[2].querySelector("input").required, true);
    return ok;
  };
  try {
    for (response of [[data[0]], [...data].reverse(), [data[0], {...data[1], project_id: 12}],
                     [data[0], {...data[1], body_complete: false}], [data[0], {...data[1], body_state: "deleted"}]]) {
      assert.equal(await send(posts, buttonNode, frame), false);
      assert.equal(buttonNode.disabled, false);
    }
    assert.equal(approvals, 0);
    response = data;
    assert.equal(await send(posts, buttonNode, frame), false);
    assert.equal(approvals, 1);
    assert.equal(reads, 6, "one evidence read per preview");
    assert.equal(writes, 0, "cancellation does not send the command");
    valid = false;
    assert.equal(await send(posts, buttonNode, frame), false);
    assert.equal(reads, 6);
    valid = ok = true;
    let release;
    const fetch = sandbox.api;
    sandbox.api = async (route, params) => {
      if (route === "evidence") await new Promise(resolve => {release = resolve;});
      return fetch(route, params);
    };
    const pending = send(posts, buttonNode, frame);
    await tick();
    elapsed = 65000; timer();
    assert.match(content(output), /1分5秒経過/);
    release(); await tick();
    assert.equal(timer, null, "do not keep a timer after a request finishes");
    assert.equal(buttonNode.disabled, true);
    assert.equal(writes, 1);
    await button(output, "処理結果を確認").onclick();
    assert.equal((await pending).applied, true);
    assert.equal(writes, 1, "a receipt recheck cannot send a second batch");
    assert.equal(receipts, 2);
    assert.equal(reads, 7);
    assert.equal(approvals, 2);
  } finally {
    Object.assign(sandbox, previous);
    delete sandbox.setInterval; delete sandbox.clearInterval; delete sandbox.performance;
    run("delete batchTimes.roundLoad; delete batchTimes.roundReceipt");
  }
}

async function checkTodayApprovalAndReceipt() {
  await checkRoundBatches();
  const run = code => vm.runInContext(code, sandbox);
  const previous = {api: sandbox.api, opsPost: sandbox.opsPost, reviewAction: sandbox.reviewAction};
  const payload = {command_id: "synthetic", project_id: 4, message_id: 9, state: "confirmed"};
  const digest = "b".repeat(64);
  let finish, applies = 0, status = "unknown", reads = 0;
  sandbox.opsPost = async (route, body) => {
    if (route.endsWith(".preview")) return {payload, payload_hash: digest};
    applies++;
    assert.equal(body.payload, payload);
    assert.equal(body.payload_hash, digest);
    throw Object.assign(new Error("response lost"), {unknown: true});
  };
  sandbox.api = async (name, params) => {
    assert.equal(name, "ops/receipt");
    assert.equal(params.command_id, payload.command_id);
    assert.equal(params.payload_hash, digest);
    reads++;
    return {receipt: {outcome: status}};
  };
  const submit = run('el("button", "確認した")'), output = run('el("div")');
  sandbox.testAction = {kind: "round", body: {project_id: 4, message_id: 9, state: "confirmed"},
    button: submit, status: output, applied: "確認済み", failure: "失敗",
    approve: () => new Promise(resolve => {finish = resolve;})};
  try {
    const aborted = run("recordToday(testAction)");
    await tick();
    assert.equal(submit.disabled, true);
    assert.equal(applies, 0, "a pending review does not approve anything");
    finish(null);
    assert.equal(await aborted, false);
    assert.equal(applies, 0);
    assert.equal(submit.disabled, false);
    const detached = run("recordToday(testAction)");
    await tick(); submit.isConnected = false; finish(true);
    assert.equal(await detached, false, "leaving the screen dismisses its pending review");
    assert.equal(applies, 0);
    submit.isConnected = true;
    const confirmed = run("recordToday(testAction)");
    await tick(); finish(true); await tick();
    assert.equal(submit.disabled, true, "an unknown result keeps the original action locked");
    assert.equal(applies, 1); assert.equal(reads, 1);
    const check = button(output, "処理結果を確認");
    await check.onclick();
    assert.equal(submit.disabled, true); assert.equal(reads, 2);
    status = "applied";
    await check.onclick();
    assert.equal((await confirmed).commandId, payload.command_id);
    assert.equal(submit.textContent, "確認済み"); assert.equal(reads, 3);
    assert.equal(applies, 1, "receipt reads never enqueue a second command");
    await assert.rejects(run('runOpsCommand("round", {project_id: 5})'), /snapshot_changed/);
    assert.equal(applies, 1);
    // A closing has no patient room. Match its durable, same-day row, including the exact input.
    const saved = {command_id: "close", close_date: "2026-11-21", input_hash: "input", version: 1};
    let items = [];
    sandbox.api = async (route, query) => {
      assert.equal(route, "ops/closing.history"); assert.equal(query.date, saved.close_date);
      return {items};
    };
    const read = () => run('closingReceipt({command_id: "close"}, {payload: {close_date: "2026-11-21", input_hash: "input"}})');
    assert.equal((await read()).outcome, "unknown");
    items = [{...saved, command_id: "other"}, {...saved, input_hash: "different"}, {...saved, version: 0},
      {...saved, close_date: "2026-11-20"}];
    assert.equal((await read()).outcome, "unknown");
    items.push(saved);
    assert.equal((await read()).outcome, "applied");
    sandbox.api = async () => {throw new Error("cannot read");};
    assert.equal((await read()).outcome, "result_unavailable");
  } finally {
    delete sandbox.testAction;
    Object.assign(sandbox, previous);
  }
}

async function checkRoundFailures() {
  const run = code => vm.runInContext(code, sandbox), tick = async () => {for (let i = 0; i < 40; i++) await Promise.resolve();};
  run('hc.enabled = true; hc.csrf = "synthetic"; hc.resident = true; hc.user = "u"; hc.navLoaded = true');
  const mark = (index, id) => ({item_id: `i${index}`, project_id: id, message_id: 10 + index, patient_name: `合成 ${index}`, kind: "mention", reason: "合成", first_seen_at: 1});
  sandbox.queue = [mark(1, 1), mark(2, 2)];
  let refuse = false;
  sandbox.api = async (kind, params) => {
    if (kind === "ops/receipt") return {receipt: {outcome: "applied"}};
    throw new Error("no evidence");
  };
  sandbox.fetch = async (route, options) => {
    if (refuse) return reply({error: "stale"}, false, 409);
    return reply(route.endsWith(".preview") ? {payload: {...JSON.parse(options.body), command_id: "c"}, payload_hash: "h"} : {receipt: {command_id: "c", payload_hash: "h"}});
  };
  sandbox.opsPost = realOpsPost;
  const before = document.body.children.length;
  const remaining = overlay => Number(/残り (\d+) 件/.exec(content(overlay))?.[1]);
  await run('showRoundScreen(queue, {mention: "言及"}, {confirmed: "確認した", deferred: "まとめへ回す"})');
  await tick();
  const overlay = document.body.children.at(-1);
  assert.ok(document.body.children.length > before && overlay.className === "round-screen");
  assert.ok(overlay.querySelector("h2"), "the heading is there for focus");
  assert.equal(document.activeElement, overlay.querySelector("h2"), "focus moves to the item heading");
  // The post could not be read: 確認した would confirm what was not seen, so it cannot be pressed.
  assert.match(content(overlay), /投稿を読み込めませんでした/);
  assert.equal(button(overlay, "確認した").disabled, true);
  assert.ok(!button(overlay, "まとめへ回す").disabled);
  // One applied action: the item leaves the queue and 「やり直す」 becomes available.
  await button(overlay, "まとめへ回す").onclick();
  await tick();
  assert.equal(remaining(overlay), 1);
  assert.ok(!button(overlay, "やり直す").disabled);
  // A refused withdrawal keeps the entry and the queue, says why, and can be pressed again.
  refuse = true;
  await button(overlay, "やり直す").onclick();
  assert.equal(remaining(overlay), 1, "the item is not back in the queue");
  assert.match(content(overlay), /やり直せませんでした/);
  assert.ok(!button(overlay, "やり直す").disabled, "the entry is still on the stack");
  // Pressing twice while the write is pending undoes once.
  refuse = false;
  const first = button(overlay, "やり直す").onclick(), second = button(overlay, "やり直す").onclick();
  await Promise.all([first, second]); await tick();
  assert.equal(remaining(overlay), 2, "one withdrawal restores one item");
  assert.equal(button(overlay, "やり直す").disabled, true, "nothing left to undo");
  overlay.remove();
  // Round screen "MCSの外で対応済み" must pass frame.status as status and frame as 4th argument.
  const externalItem = {...mark(3, 3), external_target: {target_kind: "message", message_id: 13}};
  sandbox.queue = [externalItem];
  const prevSubmitExternal = sandbox.submitExternalDoneAction;
  let capturedExternal = null;
  sandbox.submitExternalDoneAction = async (item, btn, statusNode, frameObj) => {
    capturedExternal = {item, btn, statusNode, frameObj};
    return {applied: true, commandId: "ext-1"};
  };
  try {
    await run('showRoundScreen(queue, {mention: "言及"}, {confirmed: "確認した", external_done: "MCSの外で対応済み"})');
    await tick();
    const extOverlay = document.body.children.at(-1);
    const extBtn = button(extOverlay, "MCSの外で対応済み");
    assert.ok(extBtn, "external_done button is rendered on round screen");
    await extBtn.onclick();
    await tick();
    assert.ok(capturedExternal, "submitExternalDoneAction was called");
    assert.equal(capturedExternal.item.item_id, "i3");
    assert.ok(capturedExternal.frameObj && capturedExternal.statusNode === capturedExternal.frameObj.status,
      "frame.status and frame must be passed in order");
    extOverlay.remove();
  } finally {
    sandbox.submitExternalDoneAction = prevSubmitExternal;
  }
}
// The member's login list, the revoke-all result and the administrator's audit log, all on synthetic records.
async function checkStaffSecurityScreens() {
  const run = code => vm.runInContext(code, sandbox);
  const workspace = run("hc");
  const saved = {api: sandbox.api, hcPost: sandbox.hcPost, reviewAction: sandbox.reviewAction, downloadBlob: sandbox.downloadBlob,
    Blob: sandbox.Blob, closeResidentScreen: sandbox.closeResidentScreen, fetch: sandbox.fetch,
    user: workspace.user, actor: workspace.actor, staff: workspace.staff, device: workspace.device};
  const reviews = [], posts = [], reads = [], closed = [];
  const plain = value => JSON.parse(JSON.stringify(value));
  try {
    const admin = {staff_id: 17, name: "合成 管理者", active: true, admin: true};
    const member = {staff_id: 18, name: "合成 職員", active: true, admin: false, version: 2, tailscale_login: "member@example.invalid"};
    Object.assign(workspace, {user: admin, actor: 17, staff: [admin, member], device: {mode: "personal"}});
    const security = {
      devices: [{device_key: "a".repeat(64), label: "合成 新しい端末", mode: "personal", last_used_at: 2000},
        {device_key: "b".repeat(64), label: "合成 古い端末", mode: "shared", last_used_at: 1000},
        {device_key: "c".repeat(64), label: null, mode: "personal", last_used_at: null}],
      passkeys: [{passkey_id: 4, label: null, created_at: 1000, last_used_at: 1500}],
      sessions: [{session_id: 9, device_label: "合成 手元", shared: false, created_at: 1000, last_used_at: 1200, current: true},
        {session_id: 10, device_label: "合成 別端末", shared: false, created_at: 1100, last_used_at: null, current: false}]};
    sandbox.api = async (kind, params) => {reads.push([kind, params]); return structuredClone(security);};
    sandbox.reviewAction = async review => {reviews.push(review); return false;};
    sandbox.closeResidentScreen = reason => closed.push(reason);
    const panel = sandbox.staffSessions(admin, () => {});
    await tick(); await tick();
    const text = content(panel);
    // The longest-unused device first, each with the ID the office Mac's --revoke takes.
    const order = ["cccccccccccccccc", "合成 古い端末", "合成 新しい端末"].map(name => text.indexOf(name));
    assert.ok(order.every(at => at >= 0) && order[0] < order[1] && order[1] < order[2], text);
    assert.match(text, /端末ID: \n?bbbbbbbbbbbbbbbb/);
    assert.match(text, /ログイン中の端末（2件）/);
    assert.equal(text.match(/（この端末）/g).length, 1);
    assert.match(text, /合成 手元（個人）（この端末）/);
    assert.doesNotMatch(text, /セッション|null/);
    const passkey = panel.querySelectorAll("button").find(node => node.textContent === "失効");
    assert.equal(passkey.getAttribute("aria-label"), "パスキー #4を失効");
    await passkey.onclick();
    const keyReview = reviews.at(-1);
    assert.deepEqual(plain(keyReview.fields.slice(1).map(([label]) => label)), ["パスキー", "登録日時", "最終利用"]);
    assert.equal(keyReview.fields[1][1], "パスキー #4");
    const logouts = panel.querySelectorAll("button").filter(node => node.textContent === "ログアウト");
    assert.equal(logouts.length, 2);
    await logouts[0].onclick();
    assert.match(reviews.at(-1).title, /この端末をログアウトしますか/);
    assert.match(reviews.at(-1).description, /この操作で、いま使っている画面もログアウトします/);
    await logouts[1].onclick();
    assert.doesNotMatch(reviews.at(-1).description, /いま使っている画面/);
    // Ending this screen's own login closes the screen instead of waiting for the next refusal.
    sandbox.reviewAction = async review => {reviews.push(review); return "合成の理由";};
    sandbox.hcPost = async (op, body) => {posts.push([op, body]); return {revoked: true};};
    await logouts[0].onclick();
    assert.deepEqual(plain(posts.at(-1)), ["session.revoke", {id: 9, reason: "合成の理由"}]);
    assert.deepEqual(closed, ["signed-out"]);

    // Revoking every login of another member says what was ended and reads the list again.
    sandbox.reviewAction = async review => {reviews.push(review); return true;};
    sandbox.hcPost = async (op, body) => {posts.push([op, body]); return {revoked: 3};};
    const other = sandbox.staffSessions(member, () => {});
    await tick(); await tick();
    reads.length = 0;
    await button(other, "全端末のログアウトを確認").onclick();
    await tick(); await tick();
    assert.match(reviews.at(-1).title, /この職員の全端末をログアウトしますか/);
    assert.doesNotMatch(reviews.at(-1).description, /いま使っている画面/);
    assert.deepEqual(plain(posts.at(-1)), ["session.revoke_staff", {staff_id: 18, expected_version: 2}]);
    assert.match(content(other), /合成 職員のログイン3件を終了し、パスキーと未使用の登録コードを無効にしました。/);
    assert.deepEqual(reads.map(([kind]) => kind), ["hc/staff-security"], "the list is read again");

    // The audit log: labelled period, a reversed period is caught, raw codes stay off the screen, CSV of this page.
    const root = new Element("div");
    const audit = {tab: "audit", items: [{at: 1000, kind: "session.revoke_staff", kind_label: "全端末ログアウト", actor: "合成 管理者",
      entity_id: 18, summary: "終了したログイン: 3件"}], kinds: [{label: "全端末ログアウト"}, {label: "その他の操作"}],
      more: false, through: 5};
    const device = {tab: "device", items: [{at: 1000, device_key: "d".repeat(64), device_label: null, mode: "shared",
      staff_name: null, source: "local"}], more: false, through: 3};
    const output = {tab: "output", items: [{at: 1000, actor: "合成 管理者", report: "daily-visits", format: "csv",
      fieldset: "contact", row_count: 4, scope_json: "{}"}], more: false, through: 2};
    sandbox.api = async (kind, params) => {
      reads.push([kind, params]);
      return structuredClone(params.tab === "device" ? device : params.tab === "output" ? output : audit);
    };
    reads.length = 0;
    sandbox.renderAuditLog(root, () => true);
    await tick(); await tick();
    const form = root.querySelector("form");
    const labels = form.children.filter(node => node.tagName === "label");
    assert.deepEqual(plain(labels.map(node => node.children.find(child => child.tagName === "#text")?.textContent || node.textContent.trim()),
      ), ["期間（開始）", "期間（終了）"]);
    const [from, to] = labels.map(node => node.children.find(child => child.tagName === "input"));
    const kinds = form.children.find(node => node.tagName === "select");
    assert.deepEqual(plain(kinds.children.map(option => option.textContent)), ["すべての種別", "全端末ログアウト", "その他の操作"]);
    const csv = form.children.find(node => node.tagName === "button" && /CSV/.test(node.textContent));
    assert.equal(csv.textContent, "表示中の1件をCSV出力");
    const files = [];
    sandbox.Blob = class {constructor(parts) {this.parts = parts;}};
    sandbox.downloadBlob = (blob, name) => files.push([blob.parts.join(""), name]);
    from.value = "2026-12-01"; to.value = "2026-12-10";
    await form.onsubmit({preventDefault() {}});
    await tick();
    from.value = "2026-12-31";
    csv.onclick();
    const [body, name] = files.at(-1);
    const head = body.replace(/^\uFEFF/, "").split("\r\n")[0];
    assert.match(head, /監査イベント（表示中の1〜1件目） ／ 種別: すべて ／ 操作者: すべて ／ 期間: 2026-12-01〜2026-12-10/,
      "the conditions of the page on screen, not the edited form");
    assert.match(name, /^audit-audit-2026-12-01_2026-12-10-1-1\.csv$/);
    // A kind is chosen by its name: every kind under that name is read, and no internal code is sent or named.
    from.value = "";
    kinds.value = "その他の操作";
    await form.onsubmit({preventDefault() {}});
    await tick();
    assert.equal(reads.at(-1)[1].kind_label, "その他の操作");
    assert.equal(reads.at(-1)[1].kind, undefined);
    csv.onclick();
    assert.match(files.at(-1)[0].replace(/^\uFEFF/, "").split("\r\n")[0], /種別: その他の操作/);
    assert.match(files.at(-1)[1], /^audit-audit-start_2026-12-10-1-1\.csv$/);
    kinds.value = "";
    from.value = "2026-12-31";
    const before = reads.length;
    await form.onsubmit({preventDefault() {}});
    assert.equal(reads.length, before, "a reversed period reads nothing");
    const problem = form.querySelector("#audit-range-problem") || form.children.find(node => node.id === "audit-range-problem");
    assert.equal(problem.hidden, false);
    assert.match(problem.textContent, /期間（開始）が期間（終了）より後の日付です/);
    assert.equal(from.getAttribute("aria-invalid"), "true");
    from.value = "";
    await form.onsubmit({preventDefault() {}});
    assert.equal(problem.hidden, true);
    for (const [label, pattern, raw] of [["端末イベント", /経路: 事業所のMacで操作/, /local/], ["出力履歴", /その日の訪問の一覧（CSV）[\s\S]*項目: 連絡先つき/, /daily-visits|contact/]]) {
      await root.querySelectorAll("button").find(node => node.textContent === label).onclick();
      await tick(); await tick();
      assert.match(content(root.children.find(node => node.className === "audit-log-list")), pattern);
      assert.doesNotMatch(content(root.children.find(node => node.className === "audit-log-list")), raw);
    }

    // A refused room read names the reason instead of the generic sentence.
    sandbox.fetch = async () => ({ok: false, status: 403, headers: {get: () => null}, json: async () => ({error: "project_not_allowed"})});
    sandbox.api = saved.api;
    await assert.rejects(run('api("timeline", {project: 101})'),
      {message: "この患者を見る権限がありません。必要なら管理者に担当の追加を依頼してください。"});
  } finally {
    for (const key of ["api", "hcPost", "reviewAction", "downloadBlob", "Blob", "closeResidentScreen", "fetch"]) {
      if (saved[key] === undefined) delete sandbox[key]; else sandbox[key] = saved[key];
    }
    Object.assign(workspace, {user: saved.user, actor: saved.actor, staff: saved.staff, device: saved.device});
  }
}
async function checkDeviceGuide() {
  const person = {staff_id: 17, name: "合成 職員"};
  const guidance = options => content(sandbox.deviceSteps(person, options)).replaceAll("\n", "");
  assert.match(guidance({personal: true}), /remote-enroll --me --qr.*remote-enroll --me/);
  assert.match(guidance({manage: true}), /mcs setup remote-enroll --staff-id 17/);
  assert.doesNotMatch(guidance({}), /remote-enroll/);
  assert.doesNotMatch(content(sandbox.deviceSteps({staff_id: "invalid"}, {manage: true})), /remote-enroll/);

  const workspace = vm.runInContext("hc", sandbox);
  const previous = {user: workspace.user, personalViewer: workspace.personalViewer, device: workspace.device};
  const guide = sandbox.showDeviceGuide;
  try {
    Object.assign(workspace, {user: person, personalViewer: true});
    let steps;
    sandbox.showDeviceGuide = (member, options) => {steps = content(sandbox.deviceSteps(member, options)).replaceAll("\n", "");};
    sandbox.deviceGuideButton(person, true).click();
    assert.match(steps, /remote-enroll --me --qr/);
    assert.doesNotMatch(steps, /--staff-id/);
    const other = {staff_id: 18, name: "合成 管理者"};
    const panel = sandbox.staffSessions(other, () => {});
    assert.doesNotMatch(content(panel), /この職員の端末を追加/);
    assert.match(content(panel), /全端末のログアウトを確認/);
    workspace.personalViewer = false;
    button(sandbox.staffSessions(other, () => {}), "この職員の端末を追加").click();
    assert.match(steps, /--staff-id 18/);
    workspace.device = {mode: "personal", can_register: true, has_passkey: true};
    assert.match(guidance({manage: true}), /remote-device --shared 端末名.*remote-device --personal 端末名.*--staff-id 17 --device 端末名/);
    const loginNodes = sandbox.loginSettings(() => {});
    const passkeyBtn = button(loginNodes[1], "パスキーを追加");
    assert.ok(passkeyBtn && passkeyBtn.className.split(" ").includes("button-primary"),
      "passkey button uses button-primary class");
    assert.doesNotMatch(guidance({}), /remote-enroll|--shared|--personal/);
    assert.match(sandbox.loginSettings(() => {})[0].textContent, /登録済み/);
    workspace.device.can_register = false;
    assert.equal(sandbox.loginSettings(() => {})[1].children[0].hidden, true);
  } finally {
    sandbox.showDeviceGuide = guide;
    Object.assign(workspace, previous);
  }

  const location = sandbox.location, saved = sandbox.navigator, copied = [];
  const origin = "https://demo.example-tailnet.ts.net:8443";
  try {
    sandbox.location = {protocol: "http:", origin: "http://127.0.0.1:1234"};
    assert.equal(sandbox.deviceBookmark(), null);
    sandbox.location = {protocol: "https:", origin, href: origin + "/?example#item=" + "f".repeat(32)};
    sandbox.navigator = {clipboard: {async writeText(value) {copied.push(value);}}};
    const box = sandbox.deviceBookmark();
    const copy = box.querySelector("button");
    assert.deepEqual(copied, []);
    await copy.onclick();
    assert.deepEqual(copied, [origin + "/"]);
    assert.doesNotMatch(content(box), /example#item|#item=/);
    sandbox.navigator = {};
    await copy.onclick();
    assert.match(content(box), /コピーできません/);
  } finally {
    sandbox.location = location;
    if (saved) sandbox.navigator = saved;
    else delete sandbox.navigator;
  }
}

function enrollmentHistory(location, visits) {
  const origin = location.origin || "https://site.example";
  const target = path => {
    const next = new URL(path, origin + location.pathname);
    assert.equal(next.origin, origin);
    assert.equal(next.search, "");
    return next;
  };
  location.replace = path => {
    const next = target(path);
    assert.equal(location.pathname, "/enroll");
    assert.equal(next.pathname, "/", "a new navigation must fetch the protected page, not just change the hash");
    visits.push(next.pathname + next.hash);
  };
  return {replaceState(_state, _title, path) {
    const next = target(path);
    assert.equal(next.hash, "");
    location.pathname = next.pathname;
    location.hash = "";
  }};
}

async function checkPasskeyLogin(source, item) {
  for (const device of ["personal", "shared"]) {
    const fields = {}, calls = [], visits = [], shared = device === "shared";
    const document = {documentElement: {dataset: {device}}, getElementById: id => fields[id] ||= new Element("input")};
    const location = {hash: item, search: "", pathname: "/"};
    const history = enrollmentHistory(location, visits);
    let cancel = true, failure = null, prompts = 0, signedIn = false;
    const answer = {type: "public-key", id: "test", authenticatorAttachment: "cross-platform",
      response: {clientDataJSON: [1], signature: [2], authenticatorData: [3], userHandle: [4], attestationObject: [5]}};
    const navigator = {credentials: {create: async ({publicKey}) => {
      assert.deepEqual([...publicKey.excludeCredentials[0].id], [3]);
      return answer;
    }, get: async () => {
      prompts++;
      if (cancel) throw Object.assign(Error("cancelled"), {name: "NotAllowedError"});
      return answer;
    }}};
    const fetch = async (path, options) => {
      const body = options.body && JSON.parse(options.body);
      calls.push({path, body, options});
      if (failure && path.endsWith(failure.step)) return {ok: false, json: async () => ({error: failure.error})};
      if (path === "api/session" || path === "api/session?resume") return {ok: true, json: async () => signedIn
        ? {resident: true, user: {staff_id: 5}} : {resident: true, authenticated: false}};
      if (path.endsWith(".begin")) return {ok: true, json: async () => ({publicKey: {challenge: "AQ", user: {id: "Ag"},
        excludeCredentials: [{type: "public-key", id: "Aw"}]}})};
      return {ok: true, json: async () => body.credential.attestationObject
        ? {ok: true, registered: true} : {ok: true, user: {staff_id: 5}}};
    };
    vm.runInNewContext(source, {document, location, history, fetch, navigator, PublicKeyCredential: class {},
      URLSearchParams, atob: value => Buffer.from(value, "base64").toString("binary"),
      btoa: value => Buffer.from(value, "binary").toString("base64"), sessionStorage: memoryStorage()});
    await new Promise(setImmediate);
    // Without an active session the personal page only asks the server once and stays on the login.
    assert.deepEqual(calls.map(req => req.path), shared ? [] : ["api/session?resume"]);
    calls.length = 0;
    signedIn = true;
    assert.equal(fields["remember-row"].hidden, shared);
    assert.equal(fields.f.hidden, true);
    assert.equal(fields.passkey.textContent, "パスキーでログイン");
    document.getElementById("remember").checked = true;
    if (shared) {
      fields.alternate.onclick();
      fields.t.value = "fixture";
      await fields.f.onsubmit({preventDefault() {}});
      assert.deepEqual(visits, [], "registration alone cannot open a shared PC");
      assert.match(fields.notice.textContent, /続けてログイン/);
      assert.equal(fields.t.value, "");
      assert.equal(calls[0].body.code, "fixture");
      assert.equal(calls[1].body.remember, false);
      calls.length = 0;
    }
    await fields.passkey.onclick();
    assert.match(fields.m.textContent, /本人確認が完了しませんでした/);
    assert.equal(fields.passkey.disabled, false);
    assert.deepEqual(visits, []);
    cancel = false;
    await fields.passkey.onclick();
    assert.deepEqual(calls.map(req => req.path), ["api/hc/passkey.begin", "api/hc/passkey.begin", "api/hc/passkey.finish", "api/session"]);
    assert.equal(calls[2].body.remember, !shared);
    assert.equal(calls[2].body.credential.userHandle, "BA");
    assert.equal(calls[2].options.credentials, "same-origin");
    assert.equal(calls[2].options.redirect, "error");
    assert.deepEqual(visits, ["/" + item]);
    visits.length = calls.length = 0;
    failure = {step: ".finish", error: "screen_changed"};
    await fields.passkey.onclick();
    assert.deepEqual(visits, [], "never replace a failed assertion with a login");
    assert.match(fields.m.textContent, /ログイン状態が変わり/);
    failure = {step: ".begin", error: "passkey_invalid"};
    await fields.passkey.onclick();
    assert.deepEqual(visits, []);
    assert.match(fields.m.textContent, /パスキーを確認できません/);
    calls.length = 0;
    failure = {step: ".begin", error: "screen_changed"};
    await fields.passkey.onclick();
    assert.deepEqual(calls.map(req => req.path), ["api/hc/passkey.begin"]);
    assert.equal(prompts, 3);
    assert.deepEqual(visits, shared ? [] : ["/" + item]);
    if (shared) assert.match(fields.m.textContent, /ログイン状態が変わり/);
    else assert.equal(fields.m.textContent, "");
  }
}

function memoryStorage(fail = false) {
  const values = new Map();
  return {getItem(key) {if (fail) throw Error("blocked"); return values.has(key) ? values.get(key) : null;},
    setItem(key, value) {if (fail) throw Error("blocked"); values.set(key, String(value));}};
}

// A link from another app (and its reload) can reach / without the SameSite=Strict cookie.
// The login page asks the server with a same-origin request and reopens a still valid personal session.
async function checkLoginResume(source, item) {
  // The server memory behind the api/session?resume verdict: it allows one reopen per session
  // and minute, and only an allowed reopen extends the record.
  const newServer = () => ({marks: {}});
  const load = async ({device = "personal", hash = "", session = {resident: true, user: {staff_id: 5},
    device: {mode: "personal"}}, server = newServer(), fail = false, pending = null} = {}) => {
    const fields = {}, calls = [], visits = [];
    const document = {documentElement: {dataset: {device}}, getElementById: id => fields[id] ||= new Element("input")};
    const location = {hash, search: "", pathname: "/"};
    const history = enrollmentHistory(location, visits);
    const fetch = async (path, options) => {
      calls.push([path, options.method, options.mode]);
      if (pending) await pending;
      if (fail) throw Error("offline");
      if (path === "api/session?resume" && session.user && session.device?.mode === "personal") {
        const now = Date.now(), last = server.marks[session.user.staff_id];
        if (last && now - last < 60000) return {ok: true, json: async () => ({...session, resume: false})};
        server.marks[session.user.staff_id] = now;
        return {ok: true, json: async () => ({...session, resume: true})};
      }
      return {ok: true, json: async () => session};
    };
    vm.runInNewContext(source, {document, location, history, fetch, sessionStorage: memoryStorage(), URLSearchParams,
      PublicKeyCredential: class {}, navigator: {credentials: {create() {}, get() {}}}});
    return {fields, calls, visits, settle: () => new Promise(setImmediate)};
  };
  {
    const server = newServer(), page = await load({hash: item, server});
    await page.settle();
    assert.deepEqual(page.calls, [["api/session?resume", "GET", "same-origin"]]);
    assert.deepEqual(page.visits, ["/" + item], "a valid personal session reopens the notification target");
    const again = await load({server});
    await again.settle();
    assert.deepEqual(again.visits, [], "a page that comes back within a minute shows the regular login");
    assert.equal(again.fields.passkey.disabled, false);
    assert.equal(again.fields.passkey.hidden, false);
  }
  {
    const page = await load({hash: "#expired"});
    await page.settle();
    assert.deepEqual(page.visits, ["/"], "a screen closed while the session stayed valid reopens");
  }
  let release;
  const pending = new Promise(resolve => {release = resolve;});
  const waiting = await load({pending, session: {resident: true, authenticated: false}});
  assert.equal(waiting.fields.passkey.disabled, true, "no second sign-in starts while the check is pending");
  assert.match(waiting.fields.intro.textContent, /ログイン状態を確認しています/);
  release();
  await waiting.settle();
  assert.deepEqual(waiting.visits, []);
  assert.equal(waiting.fields.passkey.disabled, false);
  assert.match(waiting.fields.intro.textContent, /顔認証や指紋認証/);
  for (const [label, options] of [
    ["signed out", {hash: "#signed-out"}], ["shared PC", {device: "shared"}], ["new device", {device: "new"}],
    ["registration link", {hash: "#t=fixture"}], ["passkey setup", {hash: "#passkey"}],
    ["unauthenticated", {session: {resident: true, authenticated: false}}],
    ["shared session", {session: {resident: true, user: {staff_id: 5}, device: {mode: "shared"}}}],
    ["offline", {fail: true}]]) {
    const page = await load(options);
    await page.settle();
    assert.deepEqual(page.visits, [], label);
    const asked = !["signed out", "shared PC", "new device", "registration link"].includes(label);
    assert.equal(page.calls.length, asked ? 1 : 0, label);
  }
}

async function checkEnrollmentRecovery(source, item) {
  for (const sessionCreated of [true, false]) {
    const fields = {}, requests = [], navigations = [];
    const document = {getElementById: id => fields[id] ||= new Element("input")};
    const origin = "https://desk.example:8443";
    const location = {origin, hash: item, search: "", pathname: "/"};
    const history = enrollmentHistory(location, navigations);
    const fetch = async (url, options) => {
      requests.push([url, options.method || "GET", options.body && JSON.parse(options.body)]);
      if (requests.length === 1) throw Error("response lost");
      if (url === "api/session") {
        const session = sessionCreated || requests.length >= 4 ? {user: {staff_id: 5}} : {authenticated: false};
        return {ok: true, json: async () => ({resident: true, ...session})};
      }
      return {ok: true, json: async () => ({ok: true, user: {staff_id: 5}})};
    };
    vm.runInNewContext(source, {document, location, history, fetch, URL, URLSearchParams});
    const submit = () => fields.f.onsubmit({preventDefault() {}});
    for (const bad of [origin + "/", "https://elsewhere.example/enroll#t=test", origin + "/other#t=test",
      origin + "/enroll?t=test#t=other", origin + "/enroll#t=test&project=9"]) {
      fields.t.value = bad;
      await submit();
      assert.equal(requests.length, 0);
      assert.equal(fields.t.getAttribute("aria-invalid"), "true");
      assert.doesNotMatch(fields["code-error"].textContent, /test|elsewhere/);
    }
    fields.t.value = origin + "/enroll" + (sessionCreated ? "#t=fixture" : "?t=fixture");
    fields.t.oninput();
    assert.equal(fields.t.getAttribute("aria-invalid"), null);
    await submit();
    assert.equal(fields.submit.textContent, "登録状態を確認");
    assert.equal(fields.t.readOnly, true);
    await submit();
    assert.deepEqual(requests, [["api/hc/enroll", "POST", {token: "fixture", name: ""}], ["api/session", "GET", undefined]]);
    if (!sessionCreated) {
      assert.equal(fields.t.readOnly, false);
      assert.equal(fields.submit.textContent, "登録して開く");
      assert.deepEqual(navigations, []);
      await submit();
      assert.deepEqual(requests.slice(2), requests.slice(0, 2));
    }
    assert.deepEqual(navigations, ["/" + item]);
    assert.equal(fields.t.value, "");
  }
}

async function checkEnrollmentSession(source) {
  const origin = "https://desk.example:8443", hash = "#t=example", member = {staff_id: 17};
  const registered = {resident: true, user: member};
  for (const issue of ["no-cookie", "changed", "timeout", "malformed"]) {
    const fields = {}, calls = [], pages = [];
    const document = {getElementById: id => fields[id] ||= new Element("input")};
    const location = {origin, hash, search: "", pathname: "/enroll"};
    const history = enrollmentHistory(location, pages);
    const fetch = async (url, options) => {
      if (options.method === "POST") {
        assert.equal(url, "api/hc/enroll");
        assert.equal(options.mode, "cors");
        assert.equal(options.referrerPolicy, "no-referrer");
        assert.equal(options.credentials, "same-origin");
      } else assert.equal(options.mode, "same-origin");
      assert.equal(options.redirect, "error");
      calls.push([url, options.method]);
      const reply = data => ({ok: true, json: async () => data});
      if (url === "api/hc/enroll") return reply({ok: true, user: member});
      assert.equal(options.body, undefined);
      assert.equal(fields.t.value + fields.n.value, "", "the code and name leave the form before verification");
      if (calls.length > 2) return reply(registered);
      if (issue === "no-cookie") return reply({resident: true, authenticated: false});
      if (issue === "changed") return reply({resident: true, user: {staff_id: 42}});
      if (issue === "malformed") return reply({resident: true, user: {staff_id: "17"}});
      throw Error("lost session reply");
    };
    vm.runInNewContext(source, {document, location, history, fetch, URL, URLSearchParams});
    const submit = () => fields.f.onsubmit({preventDefault() {}});
    assert.deepEqual(calls, []);
    fields.n.value = "合成職員";
    await submit();
    assert.deepEqual(calls, [["api/hc/enroll", "POST"], ["api/session", "GET"]]);
    assert.deepEqual(pages, []);
    assert.doesNotMatch(fields.m.textContent, /example|合成職員/);
    if (issue === "no-cookie") {
      assert.match(fields.m.textContent, /使用済み.*データ保存.*新しい/);
      assert.equal(fields.t.readOnly, false);
      await submit();
      assert.equal(calls.length, 2);
      fields.t.value = "newCode";
      fields.t.oninput();
    } else {
      if (issue === "changed") assert.match(fields.m.textContent, /職員が異なります/);
      assert.equal(fields.t.readOnly, true);
      assert.equal(fields.submit.textContent, "登録状態を確認");
    }
    await submit();
    assert.deepEqual(calls.slice(2), issue === "no-cookie" ? calls.slice(0, 2) : [["api/session", "GET"]]);
    assert.deepEqual(pages, ["/"]);
  }
}

// A screen that closed for an expired login (or left for passkey registration) passes its position in this
// page's fragment. Only a checked position opens, only for the same member, and only through "/" again.
async function checkEnrollmentReturn(source) {
  const position = "#screen=patients&patient=12&section=info";
  const back = (hash, staff = 5) => `&back=${encodeURIComponent(hash)}&staff=${staff}`;
  const load = async ({device = "personal", hash, member = 5, signedIn = true, setup = null}) => {
    const fields = {}, calls = [], visits = [];
    const document = {documentElement: {dataset: {device}}, getElementById: id => fields[id] ||= new Element("input")};
    const location = {hash, search: "", pathname: "/"};
    const history = enrollmentHistory(location, visits);
    let loggedIn = signedIn, cancel = false;
    const session = () => loggedIn ? {resident: true, user: {staff_id: member}, csrf: "synthetic",
      device: {mode: device, ...(setup || {})}} : {resident: true, authenticated: false};
    const fetch = async (path, options) => {
      calls.push(path);
      if (path === "api/session?resume") return {ok: true, json: async () => ({...session(), resume: loggedIn})};
      if (path === "api/session") return {ok: true, json: async () => session()};
      if (path.endsWith(".begin")) return {ok: true, json: async () => ({publicKey: {challenge: "AQ", user: {id: "Ag"}}})};
      loggedIn = true;
      return {ok: true, json: async () => JSON.parse(options.body).credential.attestationObject
        ? {ok: true, registered: true} : {ok: true, user: {staff_id: member}}};
    };
    const answer = {type: "public-key", id: "test", authenticatorAttachment: "platform",
      response: {clientDataJSON: [1], signature: [2], authenticatorData: [3], userHandle: [4], attestationObject: [5]}};
    const navigator = {credentials: {create: async () => answer, get: async () => {
      if (cancel) throw Object.assign(Error("cancelled"), {name: "NotAllowedError"});
      return answer;
    }}};
    vm.runInNewContext(source, {document, location, history, fetch, navigator, PublicKeyCredential: class {},
      URLSearchParams, atob: value => Buffer.from(value, "base64").toString("binary"),
      btoa: value => Buffer.from(value, "binary").toString("base64")});
    await new Promise(setImmediate);
    return {fields, calls, visits, cancel: on => {cancel = on;}};
  };
  {
    const page = await load({hash: "#expired" + back(position)});
    assert.deepEqual(page.visits, ["/" + position], "a still valid login returns to the closed screen");
  }
  for (const [label, options] of [
    ["another member", {hash: "#expired" + back(position, 6)}],
    ["free text kept out", {hash: "#expired" + back("#screen=patients&station=合成の地名")}],
    ["unknown key", {hash: "#expired" + back("#screen=patients&name=x")}],
    ["repeated key", {hash: "#expired" + back("#patient=12&patient=13")}],
    ["not a position", {hash: "#expired" + back("#t=fixture")}],
    ["absolute address", {hash: "#expired" + back("https://elsewhere.example/#screen=patients")}],
    ["extra field", {hash: "#expired" + back(position) + "&next=1"}],
    ["after a sign-out", {hash: "#signed-out" + back(position), signedIn: false}]]) {
    const page = await load(options);
    if (label === "after a sign-out") {
      page.fields.passkey.onclick();
      await new Promise(setImmediate);
    }
    assert.deepEqual(page.visits, ["/"], label);
  }
  {
    // An expired login is said as such, and the passkey login returns to the screen.
    const page = await load({hash: "#expired" + back(position), signedIn: false});
    assert.equal(page.fields.notice.textContent, "ログインの有効期限が切れました。パスキーでもう一度ログインしてください。");
    assert.equal(page.fields.destination.hidden, false);
    page.cancel(true);
    await page.fields.passkey.onclick();
    assert.match(page.fields.m.textContent, /パスキーが未登録なら「登録コードを使う」を押してください/);
    page.cancel(false);
    await page.fields.passkey.onclick();
    assert.deepEqual(page.visits, ["/" + position]);
  }
  {
    const page = await load({device: "shared", hash: "#expired" + back(position), signedIn: false});
    assert.match(page.fields.notice.textContent, /職員画面をロックしました/);
    page.cancel(true);
    await page.fields.passkey.onclick();
    assert.match(page.fields.m.textContent, /パスキーが未登録なら「初めて使う方のパスキー登録」を押してください/);
    page.cancel(false);
    await page.fields.passkey.onclick();
    assert.deepEqual(page.visits, ["/" + position], "the same member on a shared PC returns too");
  }
  {
    // A screen address opened before sign-in opens after it; the workspace checks the scope.
    const page = await load({hash: "#screen=visits&date=2026-12-01", signedIn: false});
    assert.match(page.fields.destination.textContent, /閲覧範囲を確認してから、開こうとした画面を開きます/);
    await page.fields.passkey.onclick();
    assert.deepEqual(page.visits, ["/#screen=visits&date=2026-12-01"]);
  }
  {
    // Passkey registration from the login settings returns to the screen it was opened from.
    const page = await load({hash: "#passkey" + back(position), setup: {can_register: true, has_passkey: false}});
    assert.equal(page.fields.heading.textContent, "パスキーを登録");
    await page.fields.passkey.onclick();
    assert.deepEqual(page.visits, ["/" + position]);
    const late = await load({hash: "#passkey" + back(position), setup: {can_register: false}});
    assert.equal(late.fields.alternate.textContent, "ケアボードに戻る");
    late.fields.alternate.onclick();
    assert.deepEqual(late.visits, ["/" + position]);
    const other = await load({hash: "#passkey" + back(position, 6), setup: {can_register: false}});
    other.fields.alternate.onclick();
    assert.deepEqual(other.visits, ["/"]);
  }
}

async function checkEnrollmentFromNotification() {
  const path = require("node:path"), directory = path.dirname(process.argv[2]);
  const source = fs.readFileSync(path.join(directory, "enroll.html"), "utf8").split("<script>")[1].split("</script>")[0];
  const item = "#item=" + "d".repeat(32);
  await checkEnrollmentRecovery(source, item);
  await checkEnrollmentSession(source);
  await checkPasskeyLogin(source, item);
  await checkLoginResume(source, item);
  await checkEnrollmentReturn(source);
  {
    const fields = {}, listeners = {};
    const document = {getElementById: id => fields[id] ||= new Element("input")};
    const location = {hash: "#t=first", search: "", pathname: "/enroll"};
    const history = {replaceState(_state, _title, url) {assert.equal(url, "/enroll"); location.hash = "";}};
    const addEventListener = (name, callback) => {listeners[name] = callback;};
    vm.runInNewContext(source, {document, location, history, addEventListener, URLSearchParams});
    assert.equal(fields.t.value, "first");
    fields.n.value = "合成職員";
    const visit = hash => {location.hash = hash; listeners.hashchange(); assert.equal(location.hash, "");};
    visit("#t=second");
    assert.equal(fields.t.value, "second");
    assert.equal(fields.n.value, "");
    visit("#t=third&other=1");
    assert.equal(fields.t.value, "");
    assert.equal(fields.t.getAttribute("aria-invalid"), "true");
    visit("#t=last");
    assert.equal(fields.t.getAttribute("aria-invalid"), null);
    fields.t.readOnly = true;
    visit("#t=late");
    assert.equal(fields.t.value, "last", "a link received during verification cannot replace an ongoing exchange");
  }
  for (const [hash, search] of [["#t=example&project=9", ""], ["#t=example&t=second", ""],
    ["#t=example", "?t=second"], ["", "?ref=bad&t=example"]]) {
    const fields = {}, scrubbed = [];
    const document = {getElementById: id => fields[id] ||= new Element("input")};
    const location = {hash, search, pathname: "/enroll"};
    const history = {replaceState(_state, _title, url) {scrubbed.push(url);}};
    vm.runInNewContext(source, {document, location, history, URLSearchParams});
    assert.deepEqual(scrubbed, ["/enroll"]);
    assert.equal(fields.t.value, "");
    assert.equal(fields.t.getAttribute("aria-invalid"), "true");
    assert.doesNotMatch(fields["code-error"].textContent, /example|second/);
  }
  for (const fragment of [item, item + "&project=1", "#item=123", "#t=example", "#project=9", ""]) {
    const fields = {}, navigations = [], attempts = [];
    const document = {getElementById: id => fields[id] ||= new Element("input")};
    const location = {pathname: fragment.startsWith("#t=") ? "/enroll" : "/", hash: fragment, search: ""};
    const history = enrollmentHistory(location, navigations);
    const fetch = async (url, options) => {
      if (url === "api/session") {
        assert.equal(attempts.length, 2);
        assert.equal(options.method, "GET");
        return {ok: true, json: async () => ({resident: true, user: {staff_id: 5}})};
      }
      assert.equal(url, "api/hc/enroll");
      assert.equal(options.method, "POST");
      attempts.push(JSON.parse(options.body));
      const ok = attempts.length === 2;
      return {ok, json: async () => ok ? {ok, user: {staff_id: 5}} : {ok, error: "enrollment_invalid"}};
    };
    vm.runInNewContext(source, {document, location, history, fetch, URLSearchParams});
    // A checked screen address (here a room ID) is kept like a notification item; anything else is dropped.
    const kept = fragment === item || fragment === "#project=9";
    assert.equal(fields.destination.hidden, !kept);
    if (fragment.startsWith("#t=")) {
      assert.equal(location.hash, "");
      assert.match(fields.intro.textContent, /コードを読み込みました/);
    }
    else fields.t.value = "example";
    await fields.f.onsubmit({preventDefault() {}});
    assert.deepEqual(navigations, []);
    await fields.f.onsubmit({preventDefault() {}});
    assert.deepEqual(attempts, Array(2).fill({token: "example", name: ""}));
    assert.deepEqual(navigations, [kept ? "/" + fragment : "/"]);
    assert.equal(fields.t.value, "");
  }
}

async function checkNotificationOperationsScreen() {
  const run = code => vm.runInContext(code, sandbox);
  const tick = async () => {for (let i = 0; i < 40; i++) await Promise.resolve();};
  const prevFetch = sandbox.fetch, prevOpsPost = sandbox.opsPost;
  const prevPrompt = sandbox.prompt, prevConfirm = sandbox.confirm, prevAlert = sandbox.alert;
  const prevReviewAction = sandbox.reviewAction;
  const prevSetTimeout = sandbox.setTimeout;
  try {
    run('hc.resident = true; hc.csrf = "op-csrf"; hc.user = {staff_id: 3, admin: true}');
    const definition = run('hcScreens.definition("operations")');
    assert.equal(definition.label, "運用");
    assert.equal(definition.listKind, "none");
    assert.equal(Boolean(run('hcScreens.items.operations.available()')), true);
    run('hc.user = null');
    assert.equal(Boolean(run('hcScreens.items.operations.available()')), false);
    assert.equal(run('hcScreens.definition("operations")'), null);
    run('hc.user = {staff_id: 3, admin: true}');
    const row = run(`operationHoldRow({event_id: 12, kind: "run_failed", created_at: 1793491200,
      updated_at: 1793491260, attempts: 2, retirable: true}, () => {})`);
    const text = content(row);
    assert.match(text, /収集処理の失敗/);
    assert.match(text, /送信結果不明/);
    assert.match(text, /通知 12/);
    assert.match(text, /試行 2回/);
    assert.match(text, /実際に届いたかどうかは断定せず/);
    assert.doesNotMatch(text, /synthetic_crash/);
    assert.ok(button(row, "確認して取り下げる"));
    const unavailable = run(`operationHoldRow({event_id: 13, kind: "run_failed", created_at: 1793491200,
      updated_at: 1793491260, attempts: 1, retirable: false}, () => {})`);
    assert.equal(button(unavailable, "確認して取り下げる"), null);
    assert.match(content(unavailable), /取り下げ不可/);

    // operationsGet uses workspaceFetch (sends X-MCS-CSRF in resident mode) and showOperations renders holds.
    const fetched = [];
    run("hc.staffAdmin = true");
    sandbox.fetch = async (route, options = {}) => {
      fetched.push({route, headers: options.headers || {}});
      return reply({items: [{event_id: 12, kind: "run_failed", created_at: 1793491200,
        updated_at: 1793491260, attempts: 2, retirable: true}], more: false});
    };
    await run("showOperations()");
    assert.equal(fetched.length, 1);
    assert.equal(fetched[0].route, "api/ops/notification-holds");
    assert.equal(fetched[0].headers["X-MCS-CSRF"], "op-csrf", "operationsGet must pass X-MCS-CSRF via workspaceFetch");

    fetched.length = 0;
    run("hc.staffAdmin = false");
    await run("showOperations()");
    assert.equal(fetched.length, 0, "a non-administrator does not read operational holds");
    assert.match(content(run("hc.page")), /システム通知の保留は管理者のみ確認できます/);
    run("hc.staffAdmin = true");

    // retireOperationHold uses reviewAction (never prompt/alert/confirm), reuses a single status node, and guards setTimeout redraw.
    sandbox.prompt = () => {throw new Error("prompt must not be used");};
    sandbox.confirm = () => {throw new Error("confirm must not be used");};
    sandbox.alert = () => {throw new Error("alert must not be used");};
    const reviews = [];
    const scheduled = [];
    sandbox.setTimeout = fn => {scheduled.push(fn);};
    let shouldFail = true;
    sandbox.reviewAction = async opts => {
      reviews.push(opts);
      return opts.reason ? "運用確認済みのため取り下げ" : true;
    };
    sandbox.opsPost = async (route, body) => {
      if (shouldFail) throw new Error("stale_plan");
      if (route.endsWith(".preview")) return {command_id: "cmd-1", plan: {action: "retire_operational_alert", event_id: body.event_id}};
      return {receipt: {outcome: "applied"}};
    };
    let redraws = 0;
    let activeScreen = true;
    const retireRow = sandbox.operationHoldRow(
      {event_id: 12, kind: "run_failed", created_at: 1793491200, updated_at: 1793491260, attempts: 2, retirable: true},
      () => {redraws += 1;},
      () => activeScreen);
    // First attempt fails -> creates one .operation-status, but does not schedule a redraw.
    await button(retireRow, "確認して取り下げる").onclick();
    await tick();
    assert.equal(retireRow.querySelectorAll(".operation-status").length, 1);
    assert.match(content(retireRow), /状態が変わっています/);
    const scheduledAfterFailure = scheduled.length;
    assert.equal(scheduledAfterFailure, 0, "a stale plan is not redrawn automatically");
    // Second attempt succeeds -> reuses the same single .operation-status node (no proliferation)
    shouldFail = false;
    await button(retireRow, "確認して取り下げる").onclick();
    await tick();
    assert.equal(retireRow.querySelectorAll(".operation-status").length, 1, "status element must not proliferate");
    assert.match(content(retireRow), /取り下げました/);
    assert.equal(reviews.length, 3, "reason dialog + reason dialog + confirm dialog via reviewAction");
    assert.ok(reviews[0].reason && reviews[2].accept === "取り下げる");
    assert.ok(scheduled.length > scheduledAfterFailure, "a successful retire schedules the redraw");
    // Navigating away before setTimeout fires must suppress redraw.
    activeScreen = false;
    for (const fn of scheduled) fn();
    assert.equal(redraws, 0, "guarded setTimeout must not redraw after leaving the screen");
  } finally {
    sandbox.fetch = prevFetch;
    sandbox.opsPost = prevOpsPost;
    sandbox.prompt = prevPrompt;
    sandbox.confirm = prevConfirm;
    sandbox.alert = prevAlert;
    sandbox.reviewAction = prevReviewAction;
    sandbox.setTimeout = prevSetTimeout;
  }
}

async function checkCollabComposer(run) {
  const api = sandbox.api, post = sandbox.hcPost, oldScope = run("hc.scope");
  const oldShow = Element.prototype.showModal, oldClose = Element.prototype.close;
  const input = (composer, name) => composer.querySelector('[name="' + name + '"]');
  const fill = (node, value) => {node.value = value; node.listeners.input({});};
  const submit = composer => composer.querySelector("form").onsubmit({preventDefault() {}});
  const build = run("buildComposer");
  const searches = [], sends = [];
  const row = id => ({name: "合成 同名", kana: "ゴウセイ ドウメイ", patient_id: id, status: "active"});
  try {
    run('hc.scope = "mine"');
    Element.prototype.showModal = function() {this.open = true;};
    Element.prototype.close = function() {this.open = false; this.onclose?.();};
    sandbox.api = async (route, params) => {
      assert.equal(route, "hc/patients");
      searches.push({...params});
      if (params.id) return {items: [row(12)], more: false};
      if (params.offset) return {items: [row(13)], more: false};
      return {items: [row(12)], more: true};
    };
    sandbox.hcPost = async (op, data, options) => {
      sends.push({op, ...data});
      assert.equal(options.verify({ok: true}), false, "a missing record is not a receipt");
      assert.equal(options.verify({record: {task_id: 91}}), true);
      throw Object.assign(new Error(), {code: "outcome_unknown"});
    };
    run('collabState.taskDraftsByActor.set(hc.actor, {...freshTaskDraft(), dueDate: "2000-01-01"})');
    const message = build("message", {}), task = build("task", {});
    assert.equal(input(task, "due_date").value, run("siteToday()"));
    assert.equal(searches.length, 0, "opening either form never fetches a patient roster");
    message.open = true;
    const channel = input(message, "channel");
    channel.value = "patient"; channel.onchange();
    fill(input(message, "body"), "合成の連絡");
    await submit(message);
    assert.match(content(message), /関連患者を選んでください/);
    assert.equal(sends.length, 0);
    task.open = true;
    fill(input(task, "title"), "合成の手順");
    assert.equal(run("pageDrafts.has(collabState.taskDraftsByActor.get(hc.actor))"), true);
    assert.equal(run("pageDrafts.has(collabState.msgDraftsByActor.get(hc.actor))"), true);
    let prevented = false;
    run("guardPageLeave")({preventDefault() {prevented = true;}});
    assert.ok(prevented);
    fill(input(task, "checklist"), "先に書いた手順");
    const template = task.querySelector(".compose-templates");
    template.value = "0"; template.onchange();
    assert.match(input(task, "checklist").value, /^先に書いた手順\n./);
    task.querySelector(".compose-pick").click(); await tick();
    const list = task.querySelector(".lookup-list");
    list.lastElementChild.click(); await tick();
    assert.deepEqual(searches.map(p => [p.choices, p.scope, p.actor, p.offset]), [[1, "mine", 1, 0], [1, "mine", 1, 1]]);
    list.lastElementChild.click();
    assert.match(content(task.querySelector(".compose-pick")), /患者ID 13/);
    await submit(task);
    assert.equal(sends.length, 1);
    assert.equal(sends[0].values.patient_id, 13);
    assert.equal(sends[0].values.checklist[0], "先に書いた手順");
    assert.match(content(task), /作成結果を確認できません/);
    fill(input(task, "title"), "合成の手順  ");
    await submit(task);
    assert.equal(sends.length, 1, "trailing spaces do not permit an unknown write to be replayed");
    // A keyed uncertain send owns the draft until the same key resolves it (covered in
    // checkCollabWriteSafety); the patient verification below is independent of that state.
    run(`const d = collabState.taskDraftsByActor.get(hc.actor);
      d.uncertain = null; d.uncertainKey = null; d.uncertainAt = null;`);
    fill(input(task, "title"), "合成の手順  ");
    run("hc.actor = 2");
    assert.equal(input(build("task", {}), "title").value, "");
    assert.equal(input(build("message", {}), "body").value, "");
    run("hc.actor = 1");
    const back = build("task", {});
    await tick();
    assert.equal(input(back, "title").value, "合成の手順  ");
    assert.equal(searches.length, 3);
    assert.equal(searches[2].id, 13);
    assert.match(content(back.querySelector(".compose-pick")), /患者ID 13 を確認できません/);
    fill(input(back, "title"), "別件");
    await submit(back);
    assert.match(content(back), /関連患者を確認してください/);
    assert.equal(sends.length, 1, "a mismatch must block submission");
  } finally {
    sandbox.api = api; sandbox.hcPost = post;
    Element.prototype.showModal = oldShow; Element.prototype.close = oldClose;
    run("hc").scope = oldScope;
    run("hc.actor = 1; pageDrafts.clear(); collabState.taskDraftsByActor.clear(); collabState.msgDraftsByActor.clear(); getActorMessageDraft()");
  }
}

async function checkCollabWriteSafety(run) {
  const post = sandbox.hcPost, changed = sandbox.collabChanged, review = sandbox.reviewAction;
  const host = document.createElement("div");
  document.body.append(host);
  const flush = () => new Promise(resolve => setImmediate(resolve));
  const staffName = (id, name) => name || "合成職員";
  try {
    sandbox.collabChanged = () => {};
    // The harness context has no WebCrypto; keyed writes need a deterministic stand-in.
    let keyCounter = 0;
    sandbox.crypto = {randomUUID: () => "00000000-0000-4000-8000-" + String(++keyCounter).padStart(12, "0")};
    run(`hc.meta = {...(hc.meta || {}), request_key_ops: ["message.create", "task.comment", "task.create"]}`);

    // ---- Reply form: no double submit in flight, keyed uncertain owns the form ----
    const msg = {
      message_id: 77, channel: "general", priority: "normal", body: "合成本文",
      author_staff_id: 2, author_name: "合成花子", created_at: 1793491200, mentions: [], replies: [],
    };
    const msgCard = run("buildMessageCard")(msg, {staffName, onRefreshSingle: () => {}});
    host.append(msgCard);
    const replyInput = msgCard.querySelector("textarea");
    const replyForm = msgCard.querySelector("form");
    assert.ok(replyForm, "the reply form is reachable");
    const buttons = msgCard.querySelectorAll("button");
    const replySubmit = buttons.find(b => content(b).trim() === "返信を送信");
    const replyResend = buttons.find(b => content(b).trim() === "同じ内容で再送");
    assert.ok(replySubmit && replyResend, "reply form controls exist");
    assert.equal(replyResend.hidden, true);

    let rejectFirst, calls = [];
    sandbox.hcPost = (op, body) => {
      calls.push({op, body});
      if (calls.length === 1) return new Promise((resolve, reject) => {rejectFirst = reject;});
      return Promise.resolve({record: {message_id: 991}});
    };
    replyInput.value = "返信1";
    replyInput.listeners.input({});
    const firstSend = replyForm.onsubmit({preventDefault() {}});
    await flush();
    assert.equal(calls.length, 1, "the first reply is in flight");
    assert.equal(replySubmit.disabled, true, "submit stays busy in flight");
    replyInput.value = "返信1追記";
    replyInput.listeners.input({});
    assert.equal(replySubmit.disabled, true, "typing must not re-enable submit in flight");
    await replyForm.onsubmit({preventDefault() {}});
    assert.equal(calls.length, 1, "no second send while the first is unanswered");
    rejectFirst(Object.assign(new Error("lost"), {code: "outcome_unknown"}));
    await firstSend.catch(() => {});
    await flush();
    assert.equal(replySubmit.disabled, true, "a keyed uncertain send owns the form");
    assert.equal(replyResend.hidden, false, "the resend stays visible for changed input");
    replyInput.value = "別の返信";
    replyInput.listeners.input({});
    await replyForm.onsubmit({preventDefault() {}});
    assert.equal(calls.length, 1, "different content cannot be sent before resolving");
    assert.equal(replyResend.hidden, false, "resend remains offered even when input differs");
    const firstKey = calls[0].body.request_key;
    assert.ok(firstKey, "the first send carried a request key");
    replyResend.onclick();
    await flush();
    assert.equal(calls.length, 2, "the resend goes out");
    assert.equal(calls[1].body.request_key, firstKey, "the resend reuses the same key");
    assert.equal(calls[1].body.values.body, "返信1", "the resend sends the original body, not the edited input");
    await flush();
    msgCard.remove();

    // ---- Checklist: a clear rejection cancels only queued toggles; retry works ----
    const task = {
      task_id: 88, title: "合成タスク", version: 1, priority: "normal", status: "in_progress",
      assignee_staff_id: 1, checklist: [
        {id: 1, text: "手順A", done: true},
        {id: 2, text: "手順B", done: true},
      ], checklist_done: 2, checklist_total: 2, comments: [],
    };
    const patches = [];
    const buildTask = run("buildTaskCard");
    const record = (version, aDone, bDone) => ({
      ...task, version, checklist: [
        {id: 1, text: "手順A", done: aDone},
        {id: 2, text: "手順B", done: bDone},
      ], checklist_done: (aDone ? 1 : 0) + (bDone ? 1 : 0), checklist_total: 2,
    });
    let plan = [];
    sandbox.hcPost = (op, body) => {
      calls.push({op, body});
      const step = plan.shift();
      if (!step) return Promise.resolve({record: null});
      if (step instanceof Error) return Promise.reject(step);
      return Promise.resolve(step);
    };
    const taskCard = buildTask(task, {staffName, onRecordPatched: (id, rec) => patches.push(rec)});
    host.append(taskCard);
    const rowsOf = node => node.querySelector(".collab-checklist").querySelectorAll(".collab-check-item").map(row => row.querySelector("input"));
    const checkboxes = rowsOf(taskCard);
    assert.equal(checkboxes.length, 2);
    plan = [Object.assign(new Error("保存できませんでした"), {})];
    checkboxes[0].checked = false;
    checkboxes[0].onchange();
    await flush(); await flush();
    assert.equal(checkboxes[0].checked, true, "a rejected toggle reverts");
    assert.equal(checkboxes[0].disabled, false, "a clearly rejected toggle is operable again");
    plan = [{record: record(2, false, true)}];
    checkboxes[0].checked = false;
    checkboxes[0].onchange();
    await flush(); await flush();
    const toggles = calls.filter(c => c.op === "task.toggle-check");
    assert.equal(toggles.length, 2, "a clear failure does not dead-end the checklist");
    assert.equal(toggles[1].body.done, false);
    assert.deepEqual(patches.map(r => r && r.version), [2], "the success record patches the card");
    taskCard.remove();
    patches.length = 0;

    // ---- Checklist: an uncertain toggle re-fetches instead of rebuilding from a stale record ----
    calls = [];
    const task2 = {...task, version: 1};
    const taskCard2 = buildTask(task2, {staffName, onRecordPatched: (id, rec) => patches.push(rec === null ? "refetch" : rec)});
    host.append(taskCard2);
    const boxes2 = rowsOf(taskCard2);
    plan = [{record: record(2, false, true)}, Object.assign(new Error("lost"), {code: "outcome_unknown"})];
    boxes2[0].checked = false;
    boxes2[0].onchange();
    boxes2[1].checked = false;
    boxes2[1].onchange();
    await flush(); await flush(); await flush();
    assert.deepEqual(patches, ["refetch"], "an uncertain outcome re-fetches rather than reusing the pre-unknown record");
    const posts2 = calls.filter(c => c.op === "task.toggle-check");
    assert.equal(posts2.length, 2, "the second toggle was attempted before its answer was lost");
    boxes2[0].checked = true;
    boxes2[0].onchange();
    await flush();
    assert.equal(calls.filter(c => c.op === "task.toggle-check").length, 2, "a blocked section never sends again");

    // ---- Completion waits for the checklist save and judges with the live state ----
    calls = [];
    patches.length = 0;
    let reviewSeen = null;
    sandbox.reviewAction = async options => {reviewSeen = options; return {note: ""};};
    const task3 = {...task, version: 1};
    const taskCard3 = buildTask(task3, {staffName, onRecordPatched: () => {}});
    host.append(taskCard3);
    const boxes3 = rowsOf(taskCard3);
    let releaseToggle;
    sandbox.hcPost = (op, body) => {
      calls.push({op, body});
      if (op === "task.toggle-check") return new Promise(resolve => {releaseToggle = resolve;});
      return Promise.resolve({record: {...task3, version: body.values.version + 1, status: body.values.status || "in_progress"}});
    };
    boxes3[0].checked = false;
    boxes3[0].onchange();
    await flush();
    const doneBtn = taskCard3.querySelectorAll("button").find(b => content(b).trim() === "完了にする");
    const completion = doneBtn.onclick();
    await flush();
    assert.equal(calls.some(c => c.op === "task.update"), false, "completion waits for the toggle save");
    assert.match(content(taskCard3), /手順の保存を確認しています/);
    releaseToggle({record: record(2, false, true)});
    await flush(); await flush(); await flush();
    assert.ok(reviewSeen, "the confirmation appears once saving settles");
    assert.match(JSON.stringify(reviewSeen.fields), /1件/, "the live unchecked count rules the confirmation");
    await completion;
    const doneWrites = calls.filter(c => c.op === "task.update" && c.body.values.status === "done");
    assert.equal(doneWrites.length, 1, "completion is written after the checklist settles");
    assert.equal(doneWrites[0].body.values.version, 2, "completion uses the version the toggle advanced");
    taskCard3.remove();

    // ---- Edit mode locks the checklist; cancel restores it ----
    calls = [];
    const task4 = {...task, version: 3};
    const taskCard4 = buildTask(task4, {staffName, onRecordPatched: () => {}});
    host.append(taskCard4);
    const boxes4 = rowsOf(taskCard4);
    const editBtn = taskCard4.querySelectorAll("button").find(b => content(b).trim() === "編集");
    await editBtn.onclick();
    await flush();
    assert.ok(taskCard4.querySelector(".collab-edit-form"), "the edit form opens");
    assert.equal(boxes4[0].disabled, true, "checklist is locked while editing");
    boxes4[0].checked = false;
    boxes4[0].onchange();
    await flush();
    assert.equal(calls.filter(c => c.op === "task.toggle-check").length, 0, "locked toggles never write");
    const cancelBtn = taskCard4.querySelectorAll("button").find(b => content(b).trim() === "キャンセル");
    if (cancelBtn) {
      cancelBtn.onclick();
      await flush();
      assert.equal(boxes4[0].disabled, false, "cancelling the edit unlocks the checklist");
    }
    taskCard4.remove();
  } finally {
    host.remove();
    sandbox.hcPost = post;
    sandbox.collabChanged = changed;
    delete sandbox.crypto;
    if (review) sandbox.reviewAction = review;
    else delete sandbox.reviewAction;
  }
}

async function checkFeedWriteOrder(run) {
  const api = sandbox.api, post = sandbox.hcPost, changed = sandbox.collabChanged;
  const state = run("collabState"), previous = {...state};
  const host = document.createElement("div");
  document.body.append(host);
  try {
    sandbox.collabChanged = () => {};
    for (const [section, reset] of [["tasks", false], ["tasks", true], ["messages", false]]) {
      const task = section === "tasks";
      const row = {title: "合成の記録", version: 1, priority: "normal", ...(task
        ? {task_id: 88, status: "in_progress", assignee_staff_id: 1, checklist: [], comments: []}
        : {message_id: 77, author_staff_id: 1, channel: "general", body: "合成本文", created_at: 1793491200})};
      Object.assign(state, {tab: section, focusId: null, msgChannel: "", msgQuery: ""});
      run("resetTaskFilters()");
      const views = [];
      let saved = false, releaseWrite, releaseRead;
      sandbox.hcPost = async (op, body, options) => {
        assert.equal(op, task ? "task.update" : "message.archive");
        await new Promise(resolve => {releaseWrite = resolve;});
        saved = true;
        const result = {record: {...row, version: 2, status: "done"}};
        if (task) assert.ok(options.verify(result));
        return result;
      };
      sandbox.api = async (path, params) => {
        if (path !== "hc/" + section || params.overview) return {items: [], counts: {}};
        views.push(params.view);
        const items = saved ? [{...row, task_id: 89, title: "切り替え後の合成タスク"}] : [row];
        // Resolve the pre-write snapshot last even if its signal has been aborted.
        if (views.length === 2) await new Promise(resolve => {releaseRead = resolve;});
        return {items, counts: {total_open: items.length}};
      };
      await run("mountCollabFeed")(host, section);
      const label = task ? "完了にする" : "アーカイブ";
      const write = host.querySelectorAll("button").find(b => content(b).trim() === label).onclick();
      if (reset) {
        const filters = host.querySelector(".feed-filters").querySelectorAll("button");
        filters.find(b => content(b).trim().startsWith("すべて")).onclick();
      } else state.reloadList({background: true});
      assert.equal(typeof releaseRead, "function");
      releaseWrite();
      await write;
      if (!task) timers.pop()(); // archive exit animation
      releaseRead();
      await new Promise(resolve => setImmediate(resolve));
      assert.doesNotMatch(content(host), /合成の記録/, "a delayed read must not restore a completed or archived row");
      if (reset) {
        assert.deepEqual(views, ["mine", "all", "all"]);
        assert.match(content(host), /切り替え後の合成タスク/);
      } else {
        assert.equal(views.length, 2, "an in-place update needs no extra list read");
        assert.match(content(host), /該当する.+はありません/);
      }
    }
  } finally {
    host.remove();
    sandbox.api = api; sandbox.hcPost = post; sandbox.collabChanged = changed;
    Object.assign(state, previous);
  }
}

async function checkTenantCollabAndNotifications() {
  const run = code => vm.runInContext(code, sandbox);
  const prevApi = sandbox.api, prevHcPost = sandbox.hcPost;
  try {
    run(`hc.enabled = true; hc.readOnly = false; hc.actor = 1;
      hc.staff = [
        {staff_id: 1, name: "合成太郎", kana: "ゴウセイタロウ", active: true},
        {staff_id: 2, name: "合成花子", kana: "ゴウセイハナコ", active: true}
      ];
      collabState.taskDraftsByActor = new Map();`);

    await checkCollabComposer(run);
    await checkCollabWriteSafety(run);
    await checkFeedWriteOrder(run);

    // The notification count has its own poll. Do not wait for the task counters or reuse another actor's unread.
    const saves = run("({page:hc.page, actor:notifState.actor, unread:notifState.unreadTotal})");
    let finish;
    sandbox.api = (route, params) => {
      assert.equal(route, "hc/handover");
      assert.equal(params.overview, 1);
      return new Promise(resolve => {finish = resolve;});
    };
    const slot = run(`hc.page = el("div"); notifState.actor = 1; notifState.unreadTotal = 0;
      attachTodayCollabStrip(hc.page); hc.page.querySelector(".today-collab-slot")`);
    assert.equal(slot.hidden, true);
    run("notifState.unreadTotal = 12; updateBellBadge()");
    assert.equal(slot.hidden, false);
    assert.match(content(slot), /未読通知\s*12件/);
    assert.equal(run('navBadge("collab").dataset.count'), "12");
    finish({counts: {open_tasks: 4, overdue_tasks: 1, unacked_messages: 2}});
    await new Promise(setImmediate);
    assert.match(content(slot), /期限超過タスク\s*1件[\s\S]*未完了タスク\s*4件[\s\S]*未確認の連絡\s*2件/);
    run("notifState.unreadTotal = 0; updateBellBadge()");
    assert.equal(slot.querySelector(".today-metric").hidden, true);
    assert.equal(slot.hidden, false);
    run("notifState.unreadTotal = 15; hc.actor = 2");
    const stale = slot.refreshActor();
    const late = finish;
    assert.equal(run('navBadge("collab")'), null);
    run("hc.actor = null");
    await slot.refreshActor();
    late({counts: {open_tasks: 99}});
    await stale;
    assert.equal(slot.children.length, 0);
    Object.assign(run("notifState"), {actor: saves.actor, unreadTotal: saves.unread});
    Object.assign(run("hc"), {page: saves.page, actor: 1});

    // 1. Skeleton & rich message body (zero innerHTML, quote block + @mention pills)
    const skel = run('buildLoadingSkeleton(2, {compact: true})');
    assert.equal(skel.getAttribute("role"), "status");
    assert.equal(skel.getAttribute("aria-busy"), "true");
    assert.equal(skel.querySelectorAll(".skel-card").length, 2);

    const rich = run('renderRichMessageBody("> 合成の引用\\n@当番 @合成花子 ご確認ください")');
    const quote = rich.querySelector(".collab-quote-block");
    assert.equal(quote?.tagName, "blockquote");
    assert.match(content(quote), /合成の引用/);
    const pills = rich.querySelectorAll(".collab-mention-pill");
    assert.equal(pills.length, 2);
    assert.equal(pills[0].textContent, "@当番");
    assert.equal(pills[1].textContent, "@合成花子");

    // A duplicate name in the roster or its compact spelling needs an explicit ID.
    const staff = run("hc.staff");
    staff.push({staff_id: 3, name: "合成 花子", active: true});
    try {
      const options = run('buildMentionCandidates("合成花子")');
      assert.equal(options[0].token, "@合成花子（職員ID 2）");
      assert.equal(options[1].token, "@合成 花子（職員ID 3）");
      assert.match(content(run('mentionQuickBar(el("textarea"))')), /@合成 花子（職員ID 3）/);
      const examine = run("line => textMentions(line, buildMentionMatcher())");
      assert.equal(examine("＠合成花子様。")[0].ambiguous, true);
      assert.equal(examine("@合成花子（職員ID 2）")[0].ambiguous, false);
      assert.equal(examine("@合成花子（職員ID 9）")[0].ambiguous, true);
      assert.equal(examine("@全員 旧名（職員ID 9）")[0].ambiguous, true);
      assert.equal(examine("@全員 旧名！（職員ID 9）")[0].ambiguous, true);
      assert.equal(examine("@合成花子 元。担当（職員ID 9）")[0].ambiguous, true);
      assert.equal(examine("＠合成 花子 旧名（職員ID 9）")[0].ambiguous, true);
      assert.equal(examine("@当番 に連絡。合成 花子（職員ID 3）を参照。")[0].ambiguous, false);
      assert.equal(examine("  ＞ @全員 @当番").length, 0);
      assert.equal(examine("user@all @alliance @全員で").length, 0);
      assert.equal(examine("＠ALL、@合成花子（職員ID 2）")[0].all, true);
      const message = run("renderRichMessageBody")("  > @当番\n@合成 花子（職員ID 3）さん、確認");
      const recipients = message.querySelectorAll(".collab-mention-pill");
      assert.equal(recipients.length, 1);
      assert.equal(recipients[0].textContent, "@合成 花子（職員ID 3）");
    } finally {staff.pop();}

    // 2. @mention autocomplete popup on textarea
    const ta = document.createElement("textarea");
    const acWrap = run("attachMentionAutocomplete")(ta);
    ta.value = "連絡 @当";
    ta.selectionStart = ta.selectionEnd = ta.value.length;
    ta.listeners.input({});
    const popup = acWrap.querySelector(".mention-suggest");
    assert.equal(popup.hidden, false);
    assert.match(content(popup), /@当番/);
    ta.listeners.keydown({key: "Enter", preventDefault() {}});
    assert.equal(popup.hidden, true);
    assert.match(ta.value, /@当番 /);

    // 3. Messages tab: zero-GET reaction update, quote-reply, and single-card in-place ack refresh
    let listCalls = 0, singleCalls = 0;
    const baseMsg = {
      message_id: 501, channel: "general", priority: "important", pinned: false,
      needs_resolution: true, resolved: false, title: "合成の相談連絡",
      body: "@合成花子 訪問時刻の調整をお願いします", author_staff_id: 2, author_name: "合成花子",
      created_at: 1793491200, updated_at: 1793491200, version: 1,
      mentions: [{staff_id: 2, name: "合成花子"}], acks: [], ack_count: 0,
      acked_by_me: false, mentioned_me: false, bookmarked: false,
      reactions: [], linked_tasks: [], replies: [],
    };
    sandbox.api = async (kind, params) => {
      if (kind === "hc/messages") {
        listCalls += 1;
        return {items: [{...baseMsg}], next_before: 450, active_staff_count: 2};
      }
      if (kind === "hc/message") {
        singleCalls += 1;
        assert.equal(params.id, 501);
        return {record: {...baseMsg, acked_by_me: true, ack_count: 1, acks: [{staff_id: 1, name: "合成太郎"}]}};
      }
      if (kind === "hc/notifications.poll") {
        return {latest_id: 1, unread_total: 0, unread_urgent: 0, snoozed_total: 0, bookmarked_total: 0, new_items: []};
      }
      return {items: []};
    };
    let stampCalls = 0;
    sandbox.hcPost = async (op, body, options) => {
      if (op === "message.react") {
        stampCalls++;
        assert.equal(body.message_id, 501);
        assert.equal(body.version, 1);
        assert.equal(body.reaction, "understood");
        assert.equal(body.active, stampCalls === 1);
        const receipt = {
          message_id: 501, staff_id: 1, version: 1, reaction: "understood", added: body.active,
          reactions: body.active ? [{kind: "understood", label: "承知", count: 1, mine: true, actors: ["合成太郎"]}] : [],
        };
        assert.equal(options.verify(receipt), true);
        for (const mismatch of [{message_id: 502}, {staff_id: 2}, {version: 2}, {added: !body.active},
          {reaction: "checked"}, {reactions: [null]}, {reactions: [{kind: "understood", count: 1, actors: []}]}]) {
          assert.equal(options.verify({...receipt, ...mismatch}), false);
        }
        if (!body.active) throw Object.assign(new Error("timeout"), {code: "outcome_unknown"});
        return receipt;
      }
      if (op === "message.ack") {
        const record = {message_id: 501, staff_id: 1, acked_at: 1793491200};
        assert.equal(options.verify({record}), true);
        for (const mismatch of [{message_id: 502}, {staff_id: 2}, {acked_at: 0}, {acked_at: null}]) {
          assert.equal(options.verify({record: {...record, ...mismatch}}), false);
        }
        return {record};
      }
      return {ok: true};
    };

    await run('setScreen("collab", {section: "messages"})');
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));

    const panelView = document.getElementById("panel-view");
    const findBtn = (root, label) => root.querySelectorAll("button").find(b => content(b).replace(/\s+/g, " ").trim() === label);
    assert.equal(listCalls, 1);
    assert.match(content(panelView), /合成の相談連絡/);
    assert.ok(findBtn(panelView, "過去の連絡をさらに表示"));

    // Preserve composer draft across single-card updates
    const composerInputs = panelView.querySelector(".collab-composer").querySelectorAll("textarea");
    composerInputs[0].value = "書きかけの下書き";
    composerInputs[0].listeners.input({});

    // Zero-GET reaction stamp update
    const stampBtn = findBtn(panelView, "承知");
    await Promise.all([stampBtn.onclick(), stampBtn.onclick()]);
    assert.equal(stampCalls, 1, "a busy reaction bar must ignore repeated clicks");
    assert.equal(listCalls, 1, "reaction stamp must not refetch the full message list");
    assert.equal(singleCalls, 0, "reaction stamp updates directly from POST receipt");
    const stamped = findBtn(panelView, "承知 1");
    assert.equal(stamped.getAttribute("aria-pressed"), "true");
    assert.match(content(stamped.parentNode.querySelector(".help-bubble")), /承知.*合成太郎/);
    await stamped.onclick();
    assert.equal(stamped.disabled, true);
    assert.ok(findBtn(stamped.parentNode, "再読み込み"));
    await stamped.onclick();
    assert.equal(stampCalls, 2, "never toggle an uncertain result again");

    // Quote reply populates thread reply box
    const quoteReplyBtn = findBtn(panelView, "引用返信");
    quoteReplyBtn.onclick();
    const cardNode = panelView.querySelector(".collab-msg-card");
    const replyBox = cardNode.querySelector(".collab-reply-textarea");
    assert.equal(cardNode.querySelector(".collab-thread").open, true);
    assert.match(replyBox.value, /^> 合成花子:/);

    // Single-card in-place ack preserves open thread, reply draft, and composer draft without full list reload
    const ackBtn = findBtn(cardNode, "確認しました");
    await ackBtn.onclick();
    assert.equal(listCalls, 1, "acknowledging a card must patch in place without reloading all cards");
    assert.equal(singleCalls, 1);
    const patchedCard = panelView.querySelector(".collab-msg-card");
    assert.match(content(patchedCard), /確認済み 1名（合成太郎）/);
    assert.equal(patchedCard.querySelector(".collab-thread").open, true);
    assert.match(patchedCard.querySelector(".collab-reply-textarea").value, /^> 合成花子:/);
    assert.equal(collabState_draftBody(run), "書きかけの下書き");

    // The index and detail operate on the same record even with matching patient names.
    // A stale notification must never select another patient's first visible record.
    const {api: messageAPI} = sandbox;
    const previews = [
      {...baseMsg, message_id: 510, title: "合成の連絡1", patient_name: "同名", patient_id: 31},
      {...baseMsg, message_id: 511, title: "合成の連絡2", patient_name: "同名", patient_id: 32},
    ];
    sandbox.api = async (kind, params) => {
      if (kind === "hc/messages") return {items: previews, active_staff_count: 2};
      if (kind === "hc/message" && params.id === 599) throw new Error("not_found");
      return messageAPI(kind, params);
    };
    await run('setScreen("collab", {section: "messages", id: 599})');
    await new Promise(r => setImmediate(r));
    assert.match(content(panelView), /指定のメッセージを開けません/);
    assert.equal(panelView.querySelector(".collab-msg-card"), null);
    const indexRows = panelView.querySelectorAll(".feed-row");
    assert.equal(indexRows.length, 2);
    assert.match(content(indexRows[1]), /患者ID 32/);
    indexRows[0].onclick();
    assert.equal(panelView.querySelectorAll(".collab-msg-card").length, 1);
    assert.match(content(panelView.querySelector(".feed-context")), /患者ID 31/);
    const draftText = panelView.querySelector(".collab-reply-textarea");
    draftText.value = "台帳31だけの返信下書き";
    draftText.listeners.input({});
    indexRows[0].onkeydown({key: "ArrowDown", preventDefault() {}});
    assert.equal(document.activeElement, indexRows[1]);
    indexRows[1].onclick();
    assert.equal(panelView.querySelector(".collab-msg-card").dataset.messageId, "511");
    assert.match(content(panelView.querySelector(".feed-context")), /患者ID 32/);
    assert.equal(panelView.querySelector(".collab-reply-textarea").value, "");
    panelView.querySelector(".feed-prev").onclick();
    assert.equal(panelView.querySelector(".collab-reply-textarea").value, "台帳31だけの返信下書き");
    panelView.querySelector(".feed-back").onclick();
    assert.equal(document.activeElement, indexRows[0]);
    assert.equal(run("collabState.focusId"), null);
    assert.equal(singleCalls, 1, "selecting and navigating visible rows needs no extra GET");
    sandbox.api = messageAPI;

    // 4. Navigating to a targeted task excluded from active/mine filter still fetches and renders it via hc/task,
    //    and adding a comment (which returns a comment record, not a task) re-fetches hc/task instead of dropping the card.
    let targetedTaskFetched = false;
    let taskComments = [];
    sandbox.hcPost = async (op, body) => {
      if (op === "task.comment") {
        const rec = {comment_id: 77, task_id: body.task_id, author_staff_id: 1, author_name: "合成太郎", body: body.body, created_at: 1800000500};
        taskComments = [rec];
        return {record: rec};
      }
      if (op === "message.create") {
        return {record: {message_id: 601, channel: "general", title: body.values.title, body: body.values.body}};
      }
      return {ok: true};
    };
    sandbox.api = async (kind, params) => {
      if (kind === "hc/tasks") return {items: [], counts: {mine_open: 1, unassigned_open: 0, overdue: 0, due_today: 0}};
      if (kind === "hc/task") {
        targetedTaskFetched = true;
        if (Number(params.id) === 888) {
          return {
            record: {
              task_id: 888, title: "自分担当の進行中合成タスク", status: "in_progress", priority: "normal",
              assignee_staff_id: 1, assignee_name: "合成太郎", created_by: 2, creator_name: "合成花子",
              checklist: [], checklist_done: 0, checklist_total: 0, comments: taskComments, version: 1,
            },
          };
        }
        assert.equal(params.id, 999);
        return {
          record: {
            task_id: 999, title: "他職員が完了した合成タスク", status: "done", priority: "normal",
            assignee_staff_id: 2, assignee_name: "合成花子", created_by: 1, creator_name: "合成太郎",
            checklist: [], checklist_done: 0, checklist_total: 0, comments: [], version: 2,
          },
        };
      }
      if (kind === "hc/notifications.poll") {
        return {latest_id: 1, unread_total: 0, unread_urgent: 0, snoozed_total: 0, bookmarked_total: 0, new_items: []};
      }
      if (kind === "hc/messages") {
        return {items: [], active_staff_count: 2};
      }
      return {items: []};
    };
    await run('setScreen("collab", {section: "tasks", id: 999})');
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    assert.equal(targetedTaskFetched, true);
    assert.match(content(panelView), /他職員が完了した合成タスク/);

    // Commenting on an active mine task keeps the card mounted and renders the newly added comment
    sandbox.api = async (kind, params) => {
      if (kind === "hc/tasks") {
        return {
          items: [{
            task_id: 888, title: "自分担当の進行中合成タスク", status: "in_progress", priority: "normal",
            assignee_staff_id: 1, assignee_name: "合成太郎", created_by: 2, creator_name: "合成花子",
            checklist: [], checklist_done: 0, checklist_total: 0, comments: taskComments, version: 1,
          }],
          counts: {mine_open: 1, unassigned_open: 0, overdue: 0, due_today: 0},
        };
      }
      if (kind === "hc/task") {
        return {
          record: {
            task_id: 888, title: "自分担当の進行中合成タスク", status: "in_progress", priority: "normal",
            assignee_staff_id: 1, assignee_name: "合成太郎", created_by: 2, creator_name: "合成花子",
            checklist: [], checklist_done: 0, checklist_total: 0, comments: taskComments, version: 1,
          },
        };
      }
      return {items: []};
    };
    await run('setScreen("collab", {section: "tasks"})');
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    const activeTaskCard = panelView.querySelector(".collab-task-card");
    assert.ok(activeTaskCard, "active task card is rendered");
    const commentForm = activeTaskCard.querySelector(".collab-reply-form");
    const commentTextarea = commentForm.querySelector("textarea");
    commentTextarea.value = "合成の経過メモ追記";
    await commentForm.onsubmit({preventDefault() {}});
    const updatedTaskCard = panelView.querySelector(".collab-task-card");
    assert.ok(updatedTaskCard, "task card remains mounted after adding a comment");
    assert.match(content(updatedTaskCard), /合成の経過メモ追記/);

    // Task list pagination appends page 2 via next_before cursor, and cross-tab BroadcastChannel poll-sync refreshes open collab feed
    let taskListCursorSeen = null;
    let taskListLoads = 0;
    sandbox.api = async (kind, params) => {
      if (kind === "hc/tasks") {
        taskListLoads += 1;
        taskListCursorSeen = params?.before || null;
        if (params?.before) {
          return {
            items: [{
              task_id: 777, title: "2ページ目の追加合成タスク", status: "open", priority: "normal",
              assignee_staff_id: 1, assignee_name: "合成太郎", created_by: 2, creator_name: "合成花子",
              checklist: [], checklist_done: 0, checklist_total: 0, comments: [], version: 1,
            }],
            next_before: null,
            counts: {mine_open: 2, unassigned_open: 0, overdue: 0, due_today: 0},
          };
        }
        return {
          items: [{
            task_id: 888, title: "自分担当の進行中合成タスク", status: "in_progress", priority: "normal",
            assignee_staff_id: 1, assignee_name: "合成太郎", created_by: 2, creator_name: "合成花子",
            checklist: [], checklist_done: 0, checklist_total: 0, comments: taskComments, version: 1,
          }],
          next_before: "4:9999-12-31:1800000000.0:888",
          counts: {mine_open: 2, unassigned_open: 0, overdue: 0, due_today: 0},
        };
      }
      if (kind === "hc/notifications.poll") {
        return {latest_id: 10, unread_total: 0, unread_urgent: 0, snoozed_total: 0, bookmarked_total: 0, new_items: []};
      }
      return {items: []};
    };
    await run('setScreen("collab", {section: "tasks"})');
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    const page1Card = panelView.querySelector(".collab-task-card");
    const page1Details = page1Card.querySelector("details");
    if (page1Details) page1Details.open = true;
    const page1MemoBox = page1Card.querySelector(".collab-reply-form").querySelector("textarea");
    page1MemoBox.value = "訪問先に再確認する";
    const moreTasksBtn = findBtn(panelView, "残りのタスクをさらに表示");
    assert.ok(moreTasksBtn, "task list renders load-more button when next_before is returned");
    await moreTasksBtn.onclick();
    await new Promise(r => setImmediate(r));
    assert.equal(taskListCursorSeen, "4:9999-12-31:1800000000.0:888");
    assert.match(content(panelView), /自分担当の進行中合成タスク/);
    assert.match(content(panelView), /2ページ目の追加合成タスク/);
    assert.equal(panelView.querySelector(".collab-task-card"), page1Card, "existing page-1 task card node is preserved on append");
    if (page1Details) assert.equal(page1Details.open, true, "existing task card open state is preserved on append");
    assert.equal(page1Card.querySelector(".collab-reply-form").querySelector("textarea").value, "訪問先に再確認する", "unsent progress memo is preserved on append");
    assert.equal(findBtn(panelView, "残りのタスクをさらに表示"), undefined);

    const prevBC = sandbox.BroadcastChannel;
    try {
      sandbox.BroadcastChannel = class {
        constructor(name) { this.name = name; this.onmessage = null; }
        postMessage() {}
      };
      run("notifState.channel = null; notifState.initialized = true; notifState.latestId = 10; startNotificationCenter();");
      await new Promise(r => setImmediate(r));
      const loadsBeforeBroadcast = taskListLoads;
      run('notifState.channel.onmessage({data: {kind: "poll-sync", actor: 1, hasNewAlerts: false, summary: {latest_id: 11, unread_total: 1, unread_urgent: 0, snoozed_total: 0, bookmarked_total: 0}}})');
      await new Promise(r => setImmediate(r));
      assert.equal(taskListLoads, loadsBeforeBroadcast, "background cross-tab refresh defers while unsent memo draft is non-empty");
      page1MemoBox.value = "";
      run('notifState.channel.onmessage({data: {kind: "poll-sync", actor: 1, hasNewAlerts: false, summary: {latest_id: 12, unread_total: 2, unread_urgent: 0, snoozed_total: 0, bookmarked_total: 0}}})');
      await new Promise(r => setImmediate(r));
      assert.equal(taskListLoads, loadsBeforeBroadcast + 1, "visible collab tab refreshes automatically when sibling tab advances latest_id");
    } finally {
      sandbox.BroadcastChannel = prevBC;
      run("notifState.channel = null;");
    }

    // Refreshing a filtered notifications tab must NOT advance the poll delivery cursor (`notifState.latestId`),
    // so an unread alert excluded from that filter is still delivered on the next poll.
    let pollAfterIdSeen = null;
    sandbox.api = async (kind, params) => {
      if (kind === "hc/notifications") {
        return {
          items: [], next_before: null,
          unread_total: 1, unread_urgent: 1, snoozed_total: 0, bookmarked_total: 0, latest_id: 55,
        };
      }
      if (kind === "hc/notifications.poll") {
        pollAfterIdSeen = Number(params.after_id);
        return {
          latest_id: 55, unread_total: 1, unread_urgent: 1, snoozed_total: 0, bookmarked_total: 0,
          new_items: [{notification_id: 55, category: "mention", severity: "urgent", title: "未配信だった緊急メンション"}],
        };
      }
      return {items: []};
    };
    run("notifState.initialized = true; notifState.latestId = 10; notifState.listLatestId = 10; collabState.notifCategory = 'task_assigned';");
    await run('setScreen("collab", {section: "notifications"})');
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    assert.equal(run("notifState.latestId"), 10, "filtered notification list refresh preserves poll delivery cursor");
    assert.equal(run("notifState.listLatestId"), 55, "listLatestId tracks list snapshot separately for bulk read-all");
    await run("pollNotifications({force: true})");
    assert.equal(pollAfterIdSeen, 10, "next poll still requests from the last delivered poll cursor");
    assert.equal(run("notifState.latestId"), 55);

    // 4+ new items deliver urgent OS notifications beyond the 3-toast cap,
    // hidden polls mark pendingViewRefresh and refresh the open collab feed when visibility returns,
    // and starting an unclaimed task from a notification card claims `assignee_staff_id = hc.actor`.
    const osAlertsSeen = [];
    let collabTaskRefreshes = 0;
    let taskQuickPatch = null;
    const prevHidden2 = document.hidden;
    const prevNotif2 = sandbox.Notification;
    try {
      sandbox.Notification = class {
        static permission = "granted";
        constructor(title, opts) { osAlertsSeen.push({title, tag: opts?.tag}); }
        close() {}
      };
      sandbox.api = async (kind, params) => {
        if (kind === "hc/tasks") {
          collabTaskRefreshes += 1;
          return {items: [], next_before: null, counts: {mine_open: 0, unassigned_open: 0, overdue: 0, due_today: 0}};
        }
        if (kind === "hc/task") {
          return {record: {task_id: 321, title: "未割当の高優先タスク", status: "open", assignee_staff_id: null, version: 1}};
        }
        if (kind === "hc/notifications.poll") {
          if (Number(params?.after_id) >= 60) {
            return {
              latest_id: 60, unread_total: 4, unread_urgent: 1, snoozed_total: 0, bookmarked_total: 0,
              browser_notify: true, new_items: [],
            };
          }
          return {
            latest_id: 60, unread_total: 4, unread_urgent: 1, snoozed_total: 0, bookmarked_total: 0,
            browser_notify: true,
            new_items: [
              {notification_id: 56, category: "message", severity: "normal", title: "連絡1", os_title: "通常1"},
              {notification_id: 57, category: "message", severity: "normal", title: "連絡2", os_title: "通常2"},
              {notification_id: 58, category: "message", severity: "normal", title: "連絡3", os_title: "通常3"},
              {notification_id: 59, category: "mcs_urgent", severity: "urgent", title: "緊急4", os_title: "緊急4"},
            ],
          };
        }
        return {items: []};
      };
      sandbox.hcPost = async (op, body, options) => {
        if (op === "task.update") {
          taskQuickPatch = body;
          const record = {task_id: body.task_id, ...body.values, version: body.values.version + 1};
          assert.ok(options.verify({record}));
          for (const wrong of [{task_id: 999}, {status: "open"}, {version: 1}, {assignee_staff_id: 3}]) {
            assert.equal(options.verify({record: {...record, ...wrong}}), false);
          }
          return {record};
        }
        return {ok: true};
      };
      await run('setScreen("collab", {section: "tasks"})');
      await new Promise(r => setImmediate(r));
      await new Promise(r => setImmediate(r));
      const beforeHiddenRefreshes = collabTaskRefreshes;
      document.hidden = true;
      run("notifState.initialized = true; notifState.actor = 1; notifState.latestId = 55; notifState.browserNotify = true; notifState.lastSyncedAt = 0;");
      await run("pollNotifications({force: true})");
      assert.deepEqual(
        osAlertsSeen.map(a => a.title),
        ["緊急4", "通常1", "通常2", "通常3"],
        "4th urgent item is never dropped from browser notifications",
      );
      assert.equal(collabTaskRefreshes, beforeHiddenRefreshes, "hidden poll defers collab DOM refresh");
      assert.equal(run("notifState.pendingViewRefresh"), true);
      document.hidden = false;
      listeners.visibilitychange.forEach(fn => fn());
      await new Promise(r => setImmediate(r));
      assert.equal(collabTaskRefreshes, beforeHiddenRefreshes + 1, "returning to visible refreshes the open collab tab");

      const quickCard = run(`buildNotificationCard({notification_id: 70, recipient_staff_id: 1,
        category: "task_assigned", severity: "important", title: "未割当タスク", entity_type: "tenant_task",
        entity_id: 321, quick_task: {task_id: 321, version: 1, status: "open", assignee_staff_id: null,
        checklist_total: 0}, read: false})`);
      panelView.append(quickCard);
      const quickStartBtn = findBtn(quickCard, "着手");
      run("hc.actor = 2");
      await quickStartBtn.onclick();
      assert.equal(taskQuickPatch, null, "an earlier operator's visible button is inert");
      run("hc.actor = 1");
      await quickStartBtn.onclick();
      assert.equal(taskQuickPatch.values.status, "in_progress");
      assert.equal(taskQuickPatch.notification_id, 70);
      assert.equal(taskQuickPatch.values.version, 1);
      assert.equal(taskQuickPatch.values.assignee_staff_id, 1, "starting an unclaimed task from notification assigns it to actor");

      const checklistCard = run(`buildNotificationCard({notification_id: 71, recipient_staff_id: 1,
        category: "task_assigned", title: "手順あり", entity_type: "tenant_task", entity_id: 322,
        quick_task: {task_id: 322, version: 4, status: "in_progress", checklist_total: 1}})`);
      assert.equal(findBtn(checklistCard, "完了"), undefined);
      assert.ok(findBtn(checklistCard, "手順 1件"));
      assert.throws(() => run('notificationRows({items:[{notification_id:1, recipient_staff_id:2}]}, 1)'), /宛先/);
      const bulk = run("notificationReadAllButton(() => {})");
      panelView.append(bulk);
      const ids = [];
      sandbox.hcPost = async (op, body, options) => {
        assert.equal(op, "notification.read-all");
        ids.push(body.up_to_id);
        assert.equal(body.category, "mention");
        assert.ok(options.verify({updated: 0, read_at: 1800000000}));
        assert.equal(options.verify({updated: 1}), false);
        return {updated: 1, read_at: 1800000000};
      };
      bulk.bindPage("all", "mention", {latest_id: 90, unread_by_category: {mention: 1},
        items: [{recipient_staff_id: 1, category: "mention", notification_id: 72}]});
      run("notifState.latestId=95; notifState.listLatestId=99;");
      await bulk.onclick();
      assert.deepEqual(ids, [72], "a poll and a different inbox cannot advance this page's boundary");
      bulk.bindPage("all", "mention", {unread_by_category: {mention: 3}, items: []});
      await bulk.onclick();
      assert.deepEqual(ids, [72], "an empty page cannot mark unshown notices read");
      run("notifState.latestId=60; notifState.listLatestId=55;");
    } finally {
      document.hidden = prevHidden2;
      sandbox.Notification = prevNotif2;
    }

    // Bookmarking/patching a task card preserves an unsent comment draft,
    // and switching operators refreshes `patientCollabCard` and drops previous operator's private titles.
    let bmState = false;
    sandbox.hcPost = async (op) => {
      if (op === "bookmark.toggle") {
        bmState = !bmState;
        return {bookmarked: bmState};
      }
      return {ok: true};
    };
    sandbox.api = async (kind, params) => {
      if (kind === "hc/tasks" || kind === "hc/task") {
        const rec = {
          task_id: 888, title: "しおり操作対象タスク", status: "in_progress", priority: "normal",
          assignee_staff_id: 1, assignee_name: "合成太郎", created_by: 2, creator_name: "合成花子",
          checklist: [], checklist_done: 0, checklist_total: 0, comments: [], bookmarked: bmState, version: 1,
        };
        return kind === "hc/task" ? {record: rec} : {items: [rec], next_before: null, counts: {mine_open: 1, unassigned_open: 0, overdue: 0, due_today: 0}};
      }
      if (kind === "hc/patient-collab") {
        if (Number(params.actor) === 1) {
          return {patient_id: 77, tasks: [], messages: [{patient_id: 77, message_id: 901, channel: "direct",
            title: "職員1だけの秘密の個別連絡", body: "本文", author_name: "合成花子", author_staff_id: 2,
            created_at: 1800000000, acked_by_me: false, reply_count: 0}]};
        }
        return {patient_id: 77, tasks: [], messages: []};
      }
      return {items: []};
    };
    await run('setScreen("collab", {section: "tasks"})');
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    const tCardBefore = panelView.querySelector(".collab-task-card");
    tCardBefore.querySelector(".collab-reply-form").querySelector("textarea").value = "しおり前後で保持される経過メモ";
    const bmBtn = findBtn(tCardBefore, "しおり");
    await bmBtn.onclick();
    await new Promise(r => setImmediate(r));
    const tCardAfter = panelView.querySelector(".collab-task-card");
    assert.equal(
      tCardAfter.querySelector(".collab-reply-form").querySelector("textarea").value,
      "しおり前後で保持される経過メモ",
      "replacing a task card preserves unsent progress comment draft",
    );

    // Typing a second task comment draft while the first comment POST is still in-flight preserves the newer draft
    let resolveCommentPost = null;
    sandbox.hcPost = (op) => {
      if (op === "task.comment") {
        return new Promise(resolve => { resolveCommentPost = () => resolve({record: {comment_id: 91}}); });
      }
      return Promise.resolve({ok: true});
    };
    const pendingCommentForm = tCardAfter.querySelector(".collab-reply-form");
    const pendingCommentTa = pendingCommentForm.querySelector("textarea");
    pendingCommentTa.value = "送信する1件目のメモ";
    const submitPromise = pendingCommentForm.onsubmit({preventDefault() {}});
    pendingCommentTa.value = "送信待ち中に書き始めた2件目のメモ";
    resolveCommentPost();
    await submitPromise;
    assert.equal(
      panelView.querySelector(".collab-task-card").querySelector(".collab-reply-form").querySelector("textarea").value,
      "送信待ち中に書き始めた2件目のメモ",
      "newer draft typed while task.comment POST was pending is preserved",
    );

    // A bulk change is confirmed on the list of tasks it covers, with the tasks whose steps are not done counted and a
    // required check for them (the server completes them regardless). Assignee and due date changes are confirmed too.
    // After the change the list is read again and focus returns next to the last changed row.
    {
      const bulkTask = (task_id, title, done, total) => ({task_id, title, status: "open", priority: "normal",
        assignee_staff_id: 1, assignee_name: "合成太郎", created_by: 2, creator_name: "合成花子",
        checklist: [], checklist_done: done, checklist_total: total, comments: [], version: 1});
      let bulkRows = [bulkTask(31, "合成の手順残りタスク", 1, 3), bulkTask(32, "合成の手順なしタスク", 0, 0),
        bulkTask(33, "合成の次のタスク", 0, 0)];
      const posted = [], reviews = [];
      const savedReview = sandbox.reviewAction, savedPost = sandbox.hcPost, savedApi = sandbox.api;
      sandbox.api = async kind => kind === "hc/tasks"
        ? {items: bulkRows, next_before: null, counts: {mine_open: bulkRows.length, unassigned_open: 0, overdue: 0, due_today: 0}}
        : {items: []};
      sandbox.hcPost = async (op, body) => {posted.push([op, body]); return {ok: true};};
      try {
        await run('setScreen("collab", {section: "tasks"})');
        await tick(); await tick();
        const pick = title => {
          const box = panelView.querySelectorAll(".feed-row-check").find(node => node["aria-label"] === `一括操作で選択: ${title}`);
          box.checked = true; box.onchange();
        };
        pick("合成の手順残りタスク"); pick("合成の手順なしタスク");
        sandbox.reviewAction = async options => {reviews.push(options); return false;};
        await findBtn(panelView, "まとめて完了").onclick();
        let review = reviews.at(-1);
        assert.match(JSON.stringify(review.fields), /対象.*2件.*手順が未完了のタスク.*1件/);
        assert.match(content(review.controls[0]), /合成の手順残りタスク　担当: 合成太郎[\s\S]*合成の手順なしタスク/);
        const check = review.controls.at(-1);
        assert.match(content(check), /手順が終わっていないタスクも完了にすること/);
        assert.equal(check.children[0].required, true, "completing unfinished steps needs an explicit check");
        assert.equal(posted.length, 0, "a cancelled review sends nothing");
        const due = panelView.querySelectorAll("input").find(node => node["aria-label"] === "選択したタスクの期限日を一括変更");
        due.value = "2026-12-24"; due.oninput();
        await findBtn(panelView, "期限を変更").onclick();
        review = reviews.at(-1);
        assert.match(JSON.stringify(review.fields), /対象.*2件.*変更後の期限/);
        assert.match(content(review.controls[0]), /合成の手順残りタスク/);
        assert.equal(review.controls.length, 1, "a due date change has no step check");
        const who = panelView.querySelectorAll("select").find(node => node["aria-label"] === "選択したタスクの担当を一括変更");
        who.value = "none"; who.onchange();
        await findBtn(panelView, "担当を適用").onclick();
        assert.match(JSON.stringify(reviews.at(-1).fields), /変更後の担当.*未割当/);
        assert.equal(posted.length, 0);
        sandbox.reviewAction = async options => {reviews.push(options); return true;};
        // the list read after the change no longer has the two completed tasks
        sandbox.hcPost = async (op, body) => {posted.push([op, body]); bulkRows = [bulkRows[2]]; return {ok: true};};
        await findBtn(panelView, "まとめて完了").onclick();
        await tick(); await tick();
        assert.deepEqual(JSON.parse(JSON.stringify(posted.at(-1))),
          ["task.bulk-update", {items: [{task_id: 31, version: 1}, {task_id: 32, version: 1}], values: {status: "done"}}]);
        assert.match(content(document.activeElement), /合成の次のタスク/, "focus returns to the row after the last changed one");
      } finally {
        sandbox.reviewAction = savedReview; sandbox.hcPost = savedPost; sandbox.api = savedApi;
      }
    }

    const pWidget = run('patientCollabCard({patient_id: 77, name: "合成患者"}, () => true)');
    await new Promise(r => setImmediate(r));
    assert.ok(pWidget.classList.contains("actor-restricted"));
    assert.match(content(pWidget), /職員1だけの秘密の個別連絡/);
    run("hc.actor = 2");
    pWidget.refreshActor();
    assert.doesNotMatch(content(pWidget), /職員1だけの秘密の個別連絡/, "previous operator contents clear immediately on switch");
    await new Promise(r => setImmediate(r));
    assert.match(content(pWidget), /メッセージ・未完了タスクなし/);
    run("hc.actor = 1");

    // A mismatched patient must never appear in either summary or scoped feed.
    const previousBriefAPI = sandbox.api;
    const previousBriefPost = sandbox.hcPost;
    let badPatient = true, posted = 0;
    const sample = {...baseMsg, patient_id: 77, patient_name: "同名", author_staff_id: 2, message_id: 991};
    const checked = {task_id: 497, patient_id: 77, title: "手順を確認", status: "open",
      priority: "normal", version: 1, checklist_total: 2, assignee_staff_id: 1, assignee_name: "合成太郎"};
    let listPatient;
    sandbox.api = async (route, params) => {
      if (route === "hc/patient-collab") return {patient_id: 77, more_tasks: true, tasks: [checked],
        messages: [badPatient ? {...sample, patient_id: 78} : sample]};
      if (route === "hc/messages") {
        listPatient = params.patient;
        return {items: [badPatient ? {...sample, patient_id: 78} : sample], active_staff_count: 2};
      }
      return previousBriefAPI(route, params);
    };
    sandbox.hcPost = async (op, body, options) => {
      posted++;
      assert.equal(op, "message.ack");
      const record = {message_id: 991, staff_id: 1, acked_at: 1800000000};
      assert.equal(body.message_id, record.message_id);
      assert.ok(options.verify({record}));
      for (const wrong of [{message_id: 992}, {staff_id: 2}, {acked_at: null}]) {
        assert.equal(options.verify({record: {...record, ...wrong}}), false);
      }
      throw Object.assign(new Error("保存結果が不明です"), {code: "outcome_unknown"});
    };
    pWidget.refreshActor();
    await new Promise(r => setImmediate(r));
    assert.ok(pWidget.querySelector(".read-problem"));
    assert.equal(pWidget.querySelector(".brief-row"), null);
    badPatient = false;
    pWidget.refreshActor();
    await new Promise(r => setImmediate(r));
    const summaryRows = pWidget.querySelectorAll(".brief-row");
    assert.equal(summaryRows.length, 2);
    assert.match(content(pWidget), /手順 2件/);
    assert.doesNotMatch(content(pWidget), /undefined/);
    assert.equal(summaryRows[1].querySelector(".brief-action"), null, "a checklist opens before completion");
    const confirmBtn = summaryRows[0].querySelector(".brief-action");
    await confirmBtn.onclick();
    await confirmBtn.onclick();
    assert.equal(posted, 1, "an unknown result requires a read instead of another write");
    assert.equal(confirmBtn.disabled, true);
    assert.match(content(summaryRows[0]), /保存結果が不明です[\s\S]*再読み込み/);
    badPatient = true;
    await summaryRows[0].querySelector(".feed-row").onclick();
    await new Promise(r => setImmediate(r));
    assert.equal(listPatient, 77);
    assert.ok(panelView.querySelector(".feed-scope"));
    assert.equal(panelView.querySelector(".feed-row"), null);
    assert.match(content(panelView), /一覧の患者を照合できませんでした/);
    badPatient = false;
    await panelView.querySelector(".feed-notice").querySelector("button").onclick();
    await new Promise(r => setImmediate(r));
    assert.ok(panelView.querySelector(".feed-row"));
    panelView.querySelector(".feed-scope").onclick();
    await new Promise(r => setImmediate(r));
    assert.equal(listPatient, undefined);
    assert.equal(panelView.querySelector(".feed-scope"), null);
    sandbox.api = previousBriefAPI;
    sandbox.hcPost = previousBriefPost;

    // An initial-load poll-sync from a newly opened sibling tab (`isInitial: true`) must NOT advance
    // an already-initialized tab's delivery cursor, and instead triggers delivery from the existing cursor.
    const prevBC2 = sandbox.BroadcastChannel;
    let forcedAfterId = null;
    try {
      sandbox.BroadcastChannel = class {
        constructor(name) { this.name = name; this.onmessage = null; }
        postMessage() {}
      };
      sandbox.api = async (kind, params) => {
        if (kind === "hc/notifications.poll") {
          forcedAfterId = Number(params.after_id);
          return {
            latest_id: 75, unread_total: 1, unread_urgent: 1, snoozed_total: 0, bookmarked_total: 0,
            new_items: forcedAfterId === 70
              ? [{notification_id: 75, category: "mention", severity: "urgent", title: "新タブ起動中に届いた緊急通知"}]
              : [],
          };
        }
        return {items: []};
      };
      run("notifState.channel = null; notifState.initialized = true; notifState.actor = 1; notifState.latestId = 70; startNotificationCenter();");
      await new Promise(r => setImmediate(r));
      // Reset cursor back to 70 after startNotificationCenter's own initial force-poll, then simulate sibling's initial broadcast
      run("notifState.latestId = 70;");
      forcedAfterId = null;
      run('notifState.channel.onmessage({data: {kind: "poll-sync", actor: 1, isInitial: true, hasNewAlerts: false, summary: {latest_id: 75, unread_total: 1, unread_urgent: 1, snoozed_total: 0, bookmarked_total: 0}}})');
      await new Promise(r => setImmediate(r));
      assert.equal(forcedAfterId, 70, "initialized tab keeps cursor 70 and delivers unseen notification 75");
      assert.equal(run("notifState.latestId"), 75);

      // 1) Newer composer text typed while message.create POST is pending is preserved,
      // 2) Pinning/reordering messages preserves unsent reply drafts across list rebuilds,
      // 3) Clearing the last visible unread notification card while `next_before` exists reloads the remaining unread page.
      let resolveMsgCreate = null;
      let pinnedFlag = false;
      sandbox.hcPost = (op) => {
        if (op === "message.create") {
          return new Promise(resolve => {
            resolveMsgCreate = () => resolve({record: {message_id: 702, channel: "general", title: "送信済み", body: "1通目"}});
          });
        }
        if (op === "message.pin") {
          pinnedFlag = true;
          return Promise.resolve({message_id: 701, pinned: true});
        }
        if (op === "notification.read") {
          return Promise.resolve({ok: true});
        }
        return Promise.resolve({ok: true});
      };
      let unreadPageCalls = 0;
      sandbox.api = async (kind) => {
        if (kind === "hc/messages") {
          return {
            items: [{
              ...baseMsg, message_id: 701, pinned: pinnedFlag,
              title: "ピン留め並び替え対象連絡", body: "本文",
            }],
            next_before: null, active_staff_count: 2,
          };
        }
        if (kind === "hc/notifications") {
          unreadPageCalls += 1;
          if (unreadPageCalls === 1) {
            return {
              items: [{notification_id: 81, recipient_staff_id: 1, category: "message", severity: "normal", title: "1ページ目最後の未読", read: false}],
              next_before: 80, unread_total: 2, unread_urgent: 0, snoozed_total: 0, bookmarked_total: 0, latest_id: 81,
            };
          }
          return {
            items: [{notification_id: 79, recipient_staff_id: 1, category: "message", severity: "normal", title: "次ページから補充された未読", read: false}],
            next_before: null, unread_total: 1, unread_urgent: 0, snoozed_total: 0, bookmarked_total: 0, latest_id: 81,
          };
        }
        if (kind === "hc/notifications.poll") {
          return {latest_id: 81, unread_total: 1, unread_urgent: 0, snoozed_total: 0, bookmarked_total: 0, new_items: []};
        }
        return {items: []};
      };
      await run('setScreen("collab", {section: "messages"})');
      await new Promise(r => setImmediate(r));
      await new Promise(r => setImmediate(r));
      const msgComp = panelView.querySelector(".collab-composer");
      msgComp.open = true;
      const msgCompForm = msgComp.querySelector("form");
      const msgCompBody = msgComp.querySelector("textarea");
      msgCompBody.value = "送信中の1通目";
      msgCompBody.listeners.input({});
      const pendingMsgSend = msgCompForm.onsubmit({preventDefault() {}});
      msgCompBody.value = "送信待ち中に書き始めた次の連絡";
      msgCompBody.listeners.input({});
      resolveMsgCreate();
      await pendingMsgSend;
      await new Promise(r => setImmediate(r));
      assert.equal(msgCompBody.value, "送信待ち中に書き始めた次の連絡", "newer composer draft typed during pending POST is preserved");
      assert.equal(collabState_draftBody(run), "送信待ち中に書き始めた次の連絡");

      const msgCardForPin = panelView.querySelector(".collab-msg-card");
      msgCardForPin.querySelector(".collab-reply-textarea").value = "ピン留め前後で保持される返信下書き";
      const pinBtn = findBtn(msgCardForPin, "ピン留め");
      await pinBtn.onclick();
      await new Promise(r => setImmediate(r));
      assert.equal(
        panelView.querySelector(".collab-msg-card").querySelector(".collab-reply-textarea").value,
        "ピン留め前後で保持される返信下書き",
        "pin reorder reload preserves unsent reply draft",
      );

      run("collabState.notifFilter = 'unread'; collabState.notifCategory = '';");
      await run('setScreen("collab", {section: "notifications"})');
      await new Promise(r => setImmediate(r));
      await new Promise(r => setImmediate(r));
      assert.match(content(panelView), /1ページ目最後の未読/);
      const markReadBtn = findBtn(panelView.querySelector(".notif-item"), "既読");
      await markReadBtn.onclick();
      timers.pop()?.();
      await new Promise(r => setImmediate(r));
      await new Promise(r => setImmediate(r));
      assert.match(content(panelView), /次ページから補充された未読/, "clearing page 1 loads remaining unread page instead of empty state");

      // Quick dialogs lock fields while submitting and keep newer edits if mutated before POST resolves
      let resolveQuickMsg = null;
      sandbox.hcPost = (op) => {
        if (op === "message.create") {
          return new Promise(resolve => { resolveQuickMsg = () => resolve({ok: true}); });
        }
        return Promise.resolve({ok: true});
      };
      const prevShowModal = Element.prototype.showModal;
      const prevClose = Element.prototype.close;
      Element.prototype.showModal = function() { this.open = true; };
      Element.prototype.close = function() { this.closed = true; this.open = false; this.onclose?.(); };
      try {
        run("openQuickMessageDialog({channel: 'general'})");
        const qDlg = document.body.querySelectorAll("dialog").slice(-1)[0];
        assert.ok(qDlg, "quick message dialog opened");
        const qForm = qDlg.querySelector("form");
        const qBody = qDlg.querySelector("textarea");
        qBody.value = "クイック連絡1通目";
        const qSubmit = qForm.onsubmit({preventDefault() {}});
        assert.equal(qBody.disabled, true, "quick dialog locks form fields while POST is pending");
        qBody.value = "送信中に変更された2通目の下書き";
        resolveQuickMsg();
        await qSubmit;
        assert.notEqual(qDlg.closed, true, "quick dialog stays open when newer edits exist");
        assert.equal(qBody.disabled, false);
        assert.equal(qBody.value, "送信中に変更された2通目の下書き");
        qDlg.remove();
      } finally {
        Element.prototype.showModal = prevShowModal;
        Element.prototype.close = prevClose;
      }

      // Same-ID initial sync that released a due snooze (`hasNewAlerts: true`, `latest_id === 75`) while this tab is hidden
      // marks `pendingViewRefresh` so returning to this tab refreshes the open collaboration list.
      let snoozeRefreshLoads = 0;
      const prevHidden3 = document.hidden;
      try {
        sandbox.api = async (kind) => {
          if (kind === "hc/notifications") {
            snoozeRefreshLoads += 1;
            return {items: [], next_before: null, unread_total: 1, unread_urgent: 0, snoozed_total: 0, bookmarked_total: 0, latest_id: 75};
          }
          if (kind === "hc/notifications.poll") {
            return {latest_id: 75, unread_total: 1, unread_urgent: 0, snoozed_total: 0, bookmarked_total: 0, new_items: []};
          }
          return {items: []};
        };
        await run('setScreen("collab", {section: "notifications"})');
        await new Promise(r => setImmediate(r));
        await new Promise(r => setImmediate(r));
        const beforeSnoozeSync = snoozeRefreshLoads;
        document.hidden = true;
        run("notifState.pendingViewRefresh = false; notifState.latestId = 75;");
        run('notifState.channel.onmessage({data: {kind: "poll-sync", actor: 1, isInitial: true, hasNewAlerts: true, summary: {latest_id: 75, unread_total: 1, unread_urgent: 0, snoozed_total: 0, bookmarked_total: 0}}})');
        assert.equal(run("notifState.pendingViewRefresh"), true);
        document.hidden = false;
        listeners.visibilitychange.forEach(fn => fn());
        await new Promise(r => setImmediate(r));
        assert.equal(snoozeRefreshLoads, beforeSnoozeSync + 1, "returning to tab refreshes open list after sibling initial snooze release");
      } finally {
        document.hidden = prevHidden3;
      }
    } finally {
      sandbox.BroadcastChannel = prevBC2;
      run("notifState.channel = null;");
    }

    // Composer stays bound to the active operator's draft after sending the first message, and isolates drafts across operators
    await run('setScreen("collab", {section: "messages"})');
    await new Promise(r => setImmediate(r));
    sandbox.hcPost = async (op, {values}) => {
      assert.equal(op, "message.create");
      return {record: {message_id: 703, ...values}};
    };
    const comp2 = panelView.querySelector(".collab-composer");
    comp2.open = true;
    const compForm = comp2.querySelector("form");
    const compBody = comp2.querySelector("textarea");
    compBody.value = "1通目の連絡";
    compBody.listeners.input({});
    await compForm.onsubmit({preventDefault() {}});
    assert.equal(compBody.value, "", "a successful send clears the first draft");
    comp2.open = true;
    compBody.value = "2通目の下書き";
    compBody.listeners.input({});
    assert.equal(collabState_draftBody(run), "2通目の下書き", "second draft after send stays bound to collabState.msgDraft");
    run("hc.actor = 2");
    await run('setScreen("collab", {section: "messages"})');
    await new Promise(r => setImmediate(r));
    assert.equal(collabState_draftBody(run), "", "switching operator does not leak previous operator's draft");
    run("hc.actor = 1");
    await run('setScreen("collab", {section: "messages"})');
    await new Promise(r => setImmediate(r));
    assert.equal(collabState_draftBody(run), "2通目の下書き", "returning to original operator restores their draft");

    // 5. Background polling respects browserNotify + Notification.permission, and loopback mode still polls when navigator.onLine === false
    let bgPolls = 0;
    sandbox.api = async (kind) => {
      if (kind === "hc/notifications.poll") {
        bgPolls += 1;
        return {latest_id: 1, unread_total: 1, unread_urgent: 0, snoozed_total: 0, bookmarked_total: 0,
          browser_notify: true, new_items: []};
      }
      return {items: []};
    };
    const prevHidden = document.hidden;
    const prevNotif = sandbox.Notification;
    const prevNav = sandbox.navigator;
    try {
      document.hidden = true;
      sandbox.Notification = {permission: "denied"};
      run("notifState.initialized = true; notifState.actor = 1; notifState.lastSyncedAt = 0; notifState.browserNotify = false;");
      await run("pollNotifications()");
      assert.equal(bgPolls, 0, "hidden tab without OS notifications skips polling to save battery");
      run("notifState.browserNotify = true; notifState.lastSyncedAt = 0;");
      await run("pollNotifications()");
      assert.equal(bgPolls, 0, "hidden tab with OS permission denied does not swallow due snoozes");
      sandbox.Notification = {permission: "granted"};
      await run("pollNotifications()");
      assert.equal(bgPolls, 1, "hidden tab with OS notifications granted keeps polling");
      document.hidden = false;
      sandbox.navigator = {onLine: false};
      run("hc.resident = false; notifState.lastSyncedAt = 0;");
      await run("pollNotifications()");
      assert.equal(bgPolls, 2, "local loopback mode continues polling even when browser reports offline");
    } finally {
      document.hidden = prevHidden;
      sandbox.Notification = prevNotif;
      sandbox.navigator = prevNav;
    }
  } finally {
    sandbox.api = prevApi;
    sandbox.hcPost = prevHcPost;
  }
}
function collabState_draftBody(run) {return run("collabState.msgDraft.body");}

// The chat wave-0 checks (A4-1〜A4-7) run through collectCheck: a failure prints its name at once
// and is collected, the later checks still run, and main() fails the whole run at its end when
// any was collected. The earlier checks keep their plain awaits.
const collectedFailures = [];
async function collectCheck(name, check) {
  try {
    await check();
  } catch (error) {
    collectedFailures.push(`${name}: ${error?.message || error}`);
    console.error(`DOM check failed: ${name}\n${error?.stack || error}`);
  }
}

async function main() {await checkDeviceGuide(); await checkStaffSecurityScreens(); await checkEnrollmentFromNotification(); checkVocabularyFallbacks(); await checkReplyRecords(); await checkOrphanReply(); await checkReplyDetailSelection(); await checkDatePagination(); await checkPatientContext(); await checkSupersededReadsAbort(); await checkPanel(); await checkMedsOutOfOrder(); checkStateChips(); checkPostSummaryFrame(); checkPostSummaryZones(); await checkPostNavigation(); await checkSideStatus(); await checkReviewFixes(); checkTabRow(); await checkDisplayGaps(); await checkMcsData(); await checkOpenMcsPatientSelection(); await checkPatientSearchSelection(); await checkScreenRegistryAndHash(); await checkChatScreen(); await checkChatCardTiers(); await checkChatCardDensity(); await checkChatChannelIdentity(); await checkChatNewDiff(); await checkChatReadWindow(); await checkChatLoader(); await checkChatRepliesContinuation(); await checkChatSavedTray(); await checkChatColumnNavigation(); await checkChatChangeKinds(); await checkChatPatientBrief(); await checkChatFilters(); await checkChatArrangement(); await checkChatVisitFlow(); await checkChatReviewFixes();
  await checkChatReviewedMarker();
  await collectCheck("A4-1 checkChatChannelSeparation", checkChatChannelSeparation); await collectCheck("A4-2 checkChatAlternationWithListAndBand", checkChatAlternationWithListAndBand); await collectCheck("A4-3 checkChatMobileBreakpoint", checkChatMobileBreakpoint); await collectCheck("A4-4 checkChatActorSelect", checkChatActorSelect); await collectCheck("A4-5 checkChatDensityTruthTable", checkChatDensityTruthTable); await collectCheck("A4-6 checkChatFlowFromFacilityRounds", checkChatFlowFromFacilityRounds); await collectCheck("A4-7 checkChatMaximizeScopeAndEsc", checkChatMaximizeScopeAndEsc);
  await checkChatColumnWidth(); await checkBulkLinkReview(); await checkRouteStaffRace(); await checkDayScheduleAndOutput(); await checkHistoryPages(); await checkPatientVisitReview(); checkPatientLabels(); await checkVisitMove(); await checkFacilityRounds(); await checkFacilityBoard(); checkSettingsHistory();
  await checkWriteDestinations(); await checkResidentExpiry(); await checkFirstSnapshotProbe(); await checkResidentRenewal(); await checkSharedWorkstation(); await checkSignOutRecovery(); await checkConnectionBand();
  await checkLocalStampControls(); await checkLocalStampSend(); await checkFeedbackConfirmNamesItsNotification(); await checkRequestCreate(); await checkRequestUpdateAndReceipt(); await checkRequestListFollowsPatient();
  await checkRegisterReads(); await checkBulkLinkConfirmOnce(); await checkHomecareCreateOutcomeUnknown(); await checkPatientEditComparison(); await checkPrescriptionReads(); await checkPrescriptionEntry(); await checkPrescriptionCopyShortcut(); await checkOpenMcsMissingKeepsTarget(); await checkDirectPatientTargets(); await checkNotificationLinks(); await checkSummaryScreen(); await checkPatientScope(); await checkTodayScreen(); await checkTodayCountFromList(); await checkLoopAdoptionCard(); await checkCooperationScreens(); await checkPharmacyOfficeScreen(); await checkPharmacyExpectationAndCandidates();
  await checkGroupLinkScreens();
  await checkMcsProfessionals();
  await checkCoordination(); await checkPatientOrganizations(); await checkAbsenceCancelAndUndo(); await checkFacilityCandidateCard(); await checkParticipationCard(); checkSelectEnterKeepsForm(); checkResidencyDisplay(); await checkOfficeSystem(); await checkPatientDirectory(); await checkPatientBoard(); await checkLedgerTimeline(); await checkPatientChannel(); await checkModulePatientTab(); await checkFacilityKindForm(); await checkKeypersonContacts(); await checkRecordProblems(); await checkMeetingForms(); checkInitialConditions(); await checkPatientProfile(); checkPatientFiles(); checkSheetPrescriptions(); checkRegisterNavigation(); await checkConditionAllergyDisplay();
  checkReviewKeyboard(); checkReviewViewport(); await checkPrescriptionRecipient(); await checkElementAttributes(); await checkMemoEditor(); await checkNavBadgesAndPatientView(); await checkPeriodReport(); await checkAdminUx(); await checkRoundFailures(); await checkTodayApprovalAndReceipt(); await checkDailyWorkUx();
  await checkNotificationOperationsScreen();
  await checkTenantCollabAndNotifications();
  assert.deepEqual(collectedFailures, [], "collected DOM checks failed");
  assert.deepEqual(storageUses, [], "browser storage used");
  console.log("local chat DOM contracts passed");}
// Node can exit while a stubbed request is still pending and no handles are live.
process.exitCode = 1;
main().then(() => {process.exitCode = 0;}, error => {console.error(error);});
