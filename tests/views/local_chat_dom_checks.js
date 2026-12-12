"use strict";
// Dependency-free DOM contract checks, run by the Python test when Node is available.
const fs = require("node:fs"), vm = require("node:vm"), assert = require("node:assert/strict");
class Element {
  constructor(tag) {this.tagName = tag; this.children = []; this.className = ""; this.textContent = ""; this.hidden = false; this.value = ""; this.scrollTop = 0; this.scrollHeight = 0; this.dataset = {}; this.isConnected = true; const names = new Set(); this.classList = {add: name => names.add(name), remove: name => names.delete(name), toggle: (name, on) => on ? names.add(name) : names.delete(name), contains: name => names.has(name)};}
  append(...nodes) {for (let node of nodes) {if (typeof node === "string") {const text = new Element("#text"); text.textContent = node; node = text;} if (node.tagName === "fragment") this.append(...node.children); else {node.parentNode = this; this.children.push(node);}}}
  prepend(node) {const items = node.tagName === "fragment" ? node.children : [node]; for (const item of items) item.parentNode = this; this.children.unshift(...items);}
  replaceChildren(...nodes) {this.children = []; this.append(...nodes);}
  get firstElementChild() {return this.children[0];}
  get firstChild() {return this.children[0];}
  get nextElementSibling() {const siblings = this.parentNode?.children || []; return siblings[siblings.indexOf(this) + 1] || null;}
  remove() {this.parentNode.children = this.parentNode.children.filter(node => node !== this);}
  after(node) {const siblings = this.parentNode.children; node.parentNode = this.parentNode; siblings.splice(siblings.indexOf(this) + 1, 0, node);}
  closest(selector) {for (let node = this; node; node = node.parentNode) if (node.matches?.(selector)) return node; return null;}
  set id(value) {nodes.set(value, this);}
  setAttribute(name, value) {this[name] = value;}
  scrollIntoView() {}
  focus() {document.activeElement = this;}
  contains(node) {for (; node; node = node.parentNode) if (node === this) return true; return false;}
  get options() {return this.children.filter(node => node.tagName === "option");}
  matches(selector) {return selector === this.tagName || (selector.startsWith(".") && this.className.split(" ").includes(selector.slice(1))) || (selector.startsWith('[name="') && this.name === selector.slice(7, -2));}
  querySelector(selector) {return this.querySelectorAll(selector)[0] || null;}
  querySelectorAll(selector) {const out = []; const walk = node => {for (const child of node.children) {if (child.matches && child.matches(selector)) out.push(child); walk(child);}}; walk(this); return out;}
  addEventListener(type, handler) {(this.listeners ||= {})[type] = handler;}
  // patient text reaches the page only as textContent, never parsed as HTML
  set innerHTML(value) {throw new Error("innerHTML is not allowed in the local chat UI");}
}
const nodes = new Map();
const listeners = {};
const document = {body: Object.assign(new Element("body"), {dataset: {}}), activeElement: null, addEventListener(type, handler) {(listeners[type] ||= []).push(handler);}, removeEventListener() {}, getElementById(id) {if (!nodes.has(id)) nodes.set(id, new Element("div")); return nodes.get(id);}, querySelectorAll: () => [], createElement: tag => new Element(tag), createDocumentFragment: () => new Element("fragment")};
// Polls wait on timers the checks step by hand; dialogs answer what each check sets.
const timers = [];
function Option(text, value) {const option = new Element("option"); option.textContent = text; option.value = value; return option;}
const sandbox = {document, URLSearchParams, Option, location: {}, fetch: () => new Promise(() => {}), setTimeout: step => timers.push(step),
  prompt: () => null, confirm: () => false, alert: () => {}};
// the page keeps no patient data in browser storage; a swallowed throw is still recorded
const storageUses = [];
for (const name of ["localStorage", "sessionStorage"]) {
  const deny = (use, key) => {storageUses.push(`${name} ${use} ${String(key)}`); throw new Error(`${name} is not allowed in the local chat UI`);};
  sandbox[name] = new Proxy({}, {get: (_, key) => deny("get", key), set: (_, key) => deny("set", key), has: (_, key) => deny("has", key)});
}
vm.createContext(sandbox);
const source = process.argv.slice(2).map(path => fs.readFileSync(path, "utf8")
  .replace(/loadPatients\(\);\s*$/, "").replace(/initHomecare\(\);\s*$/, "")).join("\n");
vm.runInContext(source, sandbox);
const realApi = sandbox.api, realOpsPost = sandbox.opsPost;
function content(node) {return [node.textContent, ...node.children.map(content)].join("\n");}
const section = vm.runInContext('contextSection({patient_context:[{text:"糖尿病",subject:"family",evidence:"母に糖尿病の既往あり",details:[]}]})', sandbox);
assert.match(content(section), /対象: 家族/);
assert.match(content(section), /母に糖尿病の既往あり/);
assert.equal(section.children.find(node => node.tagName === "blockquote").textContent, "母に糖尿病の既往あり");
const unknown = vm.runInContext('contextSection({patient_context:[{text:"合成記録",subject:"unspecified",evidence:"合成記録"}]})', sandbox);
assert.match(content(unknown), /対象未確認/);
const mixed = vm.runInContext('contextSection({patient_context:[{text:"アレルギー：なし",subject:"unspecified",evidence:"アレルギー：なし",source_evidence:"アレルギー：なし\\n訪問しました。体温36.5℃。",scope_note:"続きあり・分類範囲は未確認"}]})', sandbox);
assert.equal(mixed.children.find(node => node.tagName === "blockquote").textContent, "アレルギー：なし");
assert.doesNotMatch(mixed.children.filter(node => node.tagName === "p").map(content).join("\n"), /訪問しました/);
assert.match(content(mixed.children.find(node => node.className === "context-source")), /原文全体（分類範囲は未確認）[\s\S]*訪問しました/);
async function checkReplyRecords() {
  sandbox.reply = {project_id: 101, message_id: 3, parent_id: 1};
  sandbox.api = async (kind, params) => {
    assert.equal(params.message, 3);
    return kind === "attachments" ? {items: []} : {message: {patient_context:[{text:"合成の返信の記録",subject:"family",evidence:"合成の家族情報"}]}};
  };
  await vm.runInContext("showMessageInfo(reply, state.detailRequest)", sandbox);
  const text = content(document.getElementById("message-info"));
  assert.match(text, /合成の返信の記録/);
  assert.match(text, /対象: 家族/);
  assert.match(text, /合成の家族情報/);
}
async function checkOrphanReply() {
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
async function checkDatePagination() {
  vm.runInContext("state.project = 101; state.query = ''", sandbox);
  const row = (id, day) => ({message_id:id, posted_at_ts:day, body_state:"full", body_text:`合成 ${id}`});
  const day = 1793491200;
  const pages = [
    {items:[row(4, day + 40), row(3, day + 30)], next_cursor:"older"},
    {items:[row(2, day + 20), row(1, day + 10)], next_cursor:"oldest"},
    {items:[row(0, day - 86400)], next_cursor:null}
  ];
  sandbox.api = async () => pages.shift();
  await vm.runInContext("loadTimeline()", sandbox);
  await vm.runInContext("loadTimeline(true)", sandbox);
  const timeline = document.getElementById("timeline");
  assert.equal(timeline.children.filter(node => node.className === "date-divider").length, 1);
  assert.equal(document.getElementById("timeline-status").textContent, "");
  assert.match(content(timeline), /合成 1[\s\S]*合成 2[\s\S]*合成 3[\s\S]*合成 4/);
  await vm.runInContext("loadTimeline(true)", sandbox);
  assert.equal(timeline.children.filter(node => node.className === "date-divider").length, 2);
}
async function checkPatientContext() {
  const context = text => ({sections:[{label:"病名",items:[{subject:"patient",text,evidence:`根拠 ${text}`,posted_at_ts:1793491200}]}]});
  vm.runInContext("state.project = 101", sandbox);
  sandbox.api = async (kind, params) => {assert.equal(kind, "context"); assert.equal(params.project, 101); return context("合成疾患A");};
  await vm.runInContext("loadPatientContext(101)", sandbox);
  assert.match(content(document.getElementById("patient-context")), /合成疾患A/);
  assert.match(content(document.getElementById("patient-context")), /根拠 合成疾患A/);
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
  assert.match(content(document.getElementById("patient-context")), /まだ保存されていません/);
}
async function checkPanel() {
  const view = {title:"合成 — 訪問前の確認ノート", head:["見出し"], items:[{group:"新しい報告", quotes:["<b>合成の引用</b>"], source:"11/16 看護師 #1", message_id:5}], notes:["履歴の取得は未完了"], page:0, pages:2};
  const pages = [];
  const node = vm.runInContext("renderPanel", sandbox)(view, page => pages.push(page));
  const text = content(node);
  assert.match(text, /新しい報告[\s\S]*<b>合成の引用<\/b>[\s\S]*11\/16 看護師 #1/);
  assert.match(text, /投稿を開く/);
  assert.match(text, /履歴の取得は未完了/);
  const pager = node.children.find(child => child.className === "panel-pager");
  pager.children.find(child => child.textContent === "次のページ").onclick();
  assert.deepEqual(pages, [1]);
  const empty = content(vm.runInContext("renderPanel", sandbox)({title:"合成", items:[], empty:"記録の有無は未確認です"}));
  assert.match(empty, /記録の有無は未確認です/);
  const summary = vm.runInContext("renderPanel", sandbox)({title:"まとめ", body:"■ 未完了タスク: なし\n履歴取得: 未完了"});
  assert.deepEqual(summary.children.slice(1).map(child => child.className), ["panel-group", "panel-line"]);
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
}
function find(node, test) {if (test(node)) return node; for (const child of node.children || []) {const hit = find(child, test); if (hit) return hit;} return null;}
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
  const open = {message_id: 1, body_text: "合成の開いている投稿", body_state: "full", body_complete: true};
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
  const closed = go.onclick(); vm.runInContext("closeDetail()", sandbox); answers.shift()({message: {message_id: 5}}); await closed;
  const moved = go.onclick(); vm.runInContext("state.project = 102", sandbox); answers.shift()({message: {message_id: 5}}); await moved;
  vm.runInContext("state.project = 101", sandbox);
  const other = vm.runInContext("renderPanel", sandbox)({title: "合成", items: [{text: "別の項目", message_id: 6}]});
  const first = go.onclick(), second = button(other, "投稿を開く").onclick();
  const [answerFirst, answerSecond] = answers.splice(0);
  answerSecond({message: {message_id: 6}}); await second;
  answerFirst({message: {message_id: 5}}); await first;
  assert.deepEqual(opened, [6]);
  sandbox.openDetail = realOpen;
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
  answers["102:signals"].resolve({panel: {items, notes: ["判定済み分のみ表示。"]}});
  answers["102:replies"].reject(new Error("合成の失敗"));
  await fresh;
  const text = content(rail);
  assert.match(text, /いまの状況/);
  assert.match(text, /合成シグナル5/);
  assert.doesNotMatch(text, /合成シグナル6/);
  assert.match(text, /続きは「すべて見る」/);
  assert.match(text, /判定済み分のみ表示。/);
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
  run("state.project = 101; state.query = ''");
  sandbox.api = async () => ({items: [{message_id: 1, posted_at_ts: 1793491200, body_state: "full", body_text: "合成"}], next_cursor: null});
  await run("loadTimeline()");
  assert.equal(page.scrollTop, 900);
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
  sandbox.api = async kind => kind === "evidence" ? {message: {message_id: 1, body_state: "full", body_complete: true}} : {items: []};
  await run("openDetail({message_id: 1})");
  assert.equal(document.activeElement, byId("close-detail"));
  byId("detail").append(byId("close-detail")); byId("close-detail").focus();
  byId("detail").classList.add("open");
  run("shell.openList(true)");
  assert.equal(document.activeElement, byId("patient-search")); assert.equal(byId("workspace").inert, true);
  byId("sidebar").append(byId("patient-search"));
  listeners.keydown.forEach(handler => handler({key: "Escape"}));
  assert.equal(document.body.classList.contains("list-open"), false); assert.equal(byId("workspace").inert, false);
  assert.equal(document.activeElement, byId("close-detail"), "the sheet hands focus back to its opener");
  listeners.keydown.forEach(handler => handler({key: "Escape"}));
  assert.equal(byId("detail").classList.contains("open"), false);
  assert.equal(document.activeElement, opener, "the detail hands focus back to its opener");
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
  await assert.rejects(run("api")("timeline"), /ローカルのサーバーに接続できませんでした/);
  sandbox.fetch = async () => ({ok: true, json: async () => {throw new SyntaxError("Unexpected token <");}});
  await assert.rejects(run("api")("timeline"), /応答を読み取れませんでした/);
  // F3: snapshot age and warnings.
  run("state.generation = null");
  sandbox.fetch = async () => ({ok: true, json: async () => ({snapshot: {generation_id: "g", generated_at: Date.now() / 1000 - 600}, warnings: ["history_completeness_unverified", "synthetic_new_warning"], items: []})});
  await run("api")("timeline");
  assert.match(byId("snapshot-time").textContent, /スナップショット .* JST · 10分前/);
  assert.match(byId("snapshot-note").textContent, /（10分前）時点[\s\S]*すべて取得できたかは確認できていません[\s\S]*synthetic_new_warning/);
  sandbox.fetch = () => new Promise(() => {});
  // F4: a context item opens the full record at its group, by keyboard or touch.
  run("state.project = 101");
  sandbox.api = async () => ({sections: [{label: "合成の分類", items: [{subject: "patient", text: "合成の長い記録", posted_at_ts: 1793491200}]}]});
  await run("loadPatientContext(101)");
  const panel = byId("patient-context"), brief = find(panel, node => node.className === "context-brief");
  assert.equal(brief.tagName, "button");
  brief.onclick();
  const details = find(panel, node => node.className === "context-records");
  assert.equal(details.open, true);
  assert.match(content(document.activeElement), /合成の分類[\s\S]*合成の長い記録/);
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
  assert.equal(run("mcsRoomLink")("https://example.invalid/projects/1")[0].rel, "noreferrer noopener");
  assert.equal(run("mcsRoomLink")("https://example.invalid/projects/1")[0].target, "_blank");
  assert.equal(run("mcsRoomLink")("file:///synthetic").length, 0); assert.equal(run("mcsRoomLink")("http://example.invalid").length, 0);
  // 5. Counts: partial is never 0件, failed is 取得できません; list badges likewise.
  const counts = data => texts(run("countChips")(data));
  assert.equal(counts({open_signals: {state: "confirmed", count: 2}, replies: {state: "observed", requests: 3, not_found: 1, unknown: 1}}), "未解消シグナル 2|依頼 3（返信記録なし 1・確認できない 1）");
  assert.equal(counts({open_signals: {state: "partial", count: 0}, replies: {state: "failed"}}), "未解消シグナル 判定中|依頼 取得失敗");
  assert.equal(counts({open_signals: {state: "partial", count: 2}, replies: {state: "observed", requests: 0}}), "未解消シグナル 2以上（判定中）|依頼 0");
  assert.equal(counts({open_signals: {state: "failed", count: null}, replies: {}}), "未解消シグナル 取得失敗|依頼 取得失敗");
  // Server values added in parallel: partial replies and the partial-signal reason; an unknown state is never read as confirmed.
  assert.equal(counts({open_signals: {state: "partial", count: 0, reason: "unreadable"}, replies: {state: "partial", requests: 2, not_found: 1}}), "未解消シグナル 一部読み取れません|依頼 2以上・判定中（返信記録なし 1）");
  assert.equal(counts({open_signals: {state: "partial", count: 1, reason: "pending"}, replies: {state: "partial", requests: 0}}), "未解消シグナル 1以上（判定中）|依頼 0以上・判定中");
  assert.match(run("countChips")({open_signals: {state: "partial", count: 0, reason: "unreadable"}, replies: {}})[0].title, /一部状態不明/);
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
  assert.match(unknownOcr, /OCR 状態不明（設定を読み取れません）/); assert.doesNotMatch(unknownOcr, /失敗|未取得|未作成/);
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
  await run("state.search.more.onclick()");
  assert.equal(cursors.join("|"), "|c1"); view = content(byId("panel-view"));
  assert.match(view, /合成のOCR[\s\S]*合成の続き\n\n添付OCR\n/); assert.equal(run("state.search.more").hidden, true);
  // Sender matches come from api/senders, with their own 続きを表示.
  const senders = find(byId("panel-view"), node => node.className === "sender-matches");
  assert.match(content(senders), /投稿者名が一致する投稿[\s\S]*合成の送信者の投稿/);
  const senderMore = find(senders, node => node.textContent === "続きを表示");
  assert.equal(senderMore.hidden, false);
  await senderMore.onclick();
  assert.match(content(senders), /合成の送信者の投稿[\s\S]*合成の送信者の古い投稿/); assert.equal(senderMore.hidden, true);
  assert.equal(senderCalls.join("|"), "|s1", "senders pages on its own cursor, not on 続きを検索");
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
  const listed = run("renderRegistered")({state: "listed", collection_enabled: true, datasets: [
    {dataset: "medication_periods", label: "合成の服薬期間", state: "complete", state_label: "取得済み", rows: [{begin_date: "2026-01-01", end_date: null, medicines: ["合成薬A"]}], rows_total: 3},
    {dataset: "observation_values", label: "合成の測定値", state: "failed", state_label: "取得失敗", reason: "http_error", rows: [], rows_total: 0},
    {dataset: "observation_items", label: "合成の項目", state: "unknown", state_label: "未確認", reason: "synthetic_new_reason", rows: [], rows_total: 0}]});
  const listedText = content(listed);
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

async function checkOpenMcsPatientSelection() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const p11 = {project_id: 11, heading: "合成 十一", message_count: 1}, p22 = {project_id: 22, heading: "合成 二十二", message_count: 1}, p33 = {project_id: 33, heading: "合成 三十三", message_count: 1};
  run("hc.enabled = true; hc.meta = {qualifications: {}, roles: {}, visit_kinds: {}}; state.project = 11; state.openPatient = null", sandbox);
  run("loadMain = async () => {}; loadPatientContext = async () => {}; loadSideStatus = async () => {}; loadCounts = async () => {}", sandbox);
  run("state.patients = [{project_id: 22, heading: '合成 旧二十二', message_count: 1}]", sandbox);
  sandbox.api = async (kind, params) => ({items: params.q === "22" ? [] : [p11], next_cursor: null});
  await run("openMcs(22)");
  assert.equal(run("state.project", sandbox), null);
  assert.equal(byId("patient-name").textContent, "患者が見つかりません");
  assert.equal(byId("patient-meta").textContent, "ID 22");
  assert.match(byId("timeline-status").textContent, /見つかりません/);

  const filtered = {project_id: 44, heading: "合成 旧検索", message_count: 1};
  byId("patient-search").value = "旧検索";
  sandbox.api = async () => ({items: [filtered], next_cursor: "old-search-page"});
  await run("loadPatients()");
  assert.match(content(byId("patients")), /旧検索/);
  sandbox.api = async (kind, params) => {
    if (kind === "brief") return {sections: []};
    if (kind === "hc/patients") return {items: []};
    if (params.q === "22" && !params.cursor) return {items: [], next_cursor: "next"};
    if (params.q === "22" && params.cursor === "next") return {items: [{...p22, heading: "合成 新二十二"}], next_cursor: null};
    assert.equal(params.q, "");
    if (!params.cursor) return {items: [p11], next_cursor: "all-patients-page"};
    assert.equal(params.cursor, "all-patients-page", "an unfiltered page uses its own cursor");
    return {items: [p33], next_cursor: null};
  };
  await run('setMode("pharmacy")');
  const card = run('mcsCard({project_id: 22, patient_name: "合成 二十二"}, () => true)');
  await button(card, "タイムラインを開く").onclick();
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
    if (kind === "brief") return {sections: []};
    if (params.q === "22") return new Promise(resolve => {answer22 = resolve;});
    if (params.q === "33") return {items: [p33], next_cursor: null};
    return {items: [], next_cursor: null};
  };
  const first = button(card, "タイムラインを開く").onclick();
  for (let i = 0; i < 20 && !answer22; i++) await Promise.resolve();
  assert.equal(typeof answer22, "function");
  const secondCard = run('mcsCard({project_id: 33, patient_name: "合成 三十三"}, () => true)');
  const second = button(secondCard, "タイムラインを開く").onclick();
  await second;
  assert.equal(run("state.project", sandbox), 33);
  answer22({items: [p22], next_cursor: null});
  await first;
  assert.equal(run("state.project", sandbox), 33);

  // A later search owns the sidebar and selection even if the linked lookup then fails.
  let rejectOld;
  sandbox.api = async (kind, params) => {
    if (kind === "brief") return {sections: []};
    if (params.q === "22") return new Promise((resolve, reject) => {rejectOld = reject;});
    return {items: params.q ? [p33] : [p11], next_cursor: params.q ? null : "new-page"};
  };
  const stale = button(card, "タイムラインを開く").onclick();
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
    if (params.q === "") return new Promise((resolve, reject) => {rejectList = reject;});
    return {items: params.q === "22" ? [p22] : [filtered], next_cursor: params.q === "22" ? null : "old-search-page"};
  };
  byId("patient-search").value = "旧検索";
  await run("loadPatients()");
  const linked = button(card, "タイムラインを開く").onclick();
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
  const obsolete = button(card, "タイムラインを開く").onclick();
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
  rows.children.find(row => content(row).includes("合成 患者22")).onclick();
  assert.equal(byId("patient-name").textContent, "合成 患者22");
  assert.equal(more.hidden, true);
  answer({items: [patient(33)], next_cursor: "new-page"}); await new Promise(setImmediate);
  assert.match(content(rows), /合成 患者33/);
  assert.doesNotMatch(content(rows), /合成 患者11|合成 患者22/);
  assert.equal(more.hidden, false);
  search.value = "";  // Editing the field does not submit another search.
  await more.onclick();
  assert.deepEqual(pages, [["新検索", null], ["新検索", "new-page"]]);
  assert.match(content(rows), /合成 患者33[\s\S]*合成 患者55/);
  assert.doesNotMatch(content(rows), /合成 患者22/);
  assert.equal(byId("patient-name").textContent, "合成 患者22");
  assert.equal(more.hidden, true);

  search.value = "切替前"; submit();
  await run('setMode("pharmacy")');
  answer({items: [patient(66)], next_cursor: "abandoned-page"}); await new Promise(setImmediate);
  assert.equal(byId("patient-name").textContent, "患者台帳");
  assert.doesNotMatch(content(rows), /合成 患者66/);
  assert.equal(more.hidden, true);
}



async function checkScreenRegistryAndHash() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  const params = () => new URLSearchParams((sandbox.location.hash || "").replace(/^#/, ""));
  run('hc.enabled = true; hc.routes = false; hc.mode = "patients"; hc.patientView = "mcs"; hc.patient = null; hc.day = null; hc.staff = []; state.project = null; state.patients = []; state.patientPage = {q: "", cursor: null}');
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
  const expectedModes = ["今日", "患者", "施設", "訪問", "事業所"];
  const navButtons = byId("hc-modes").children.filter(node => node.tagName === "button");
  assert.deepEqual(navButtons.filter(node => !node.className).map(node => node.textContent), expectedModes);
  // Module screens are their own buttons on wide pages (nav-extra) and the same screens sit under その他 on phones.
  const overflow = byId("hc-modes").children.find(node => node.tagName === "details");
  const extraKeys = navButtons.filter(node => node.className === "nav-extra").map(node => node.screenKey);
  assert.ok(!run('hcScreens.items["pharmacy.episode"]') || (overflow && extraKeys.includes("pharmacy.episode")), "module screens stay reachable");
  if (overflow) assert.deepEqual(overflow.querySelectorAll("button").map(node => node.screenKey), extraKeys);
  assert.equal(byId("hc-patient-view").hidden, true);

  sandbox.location.hash = "#screen=missing";
  await run("restoreScreenFromHash()");
  assert.equal(run("hc.mode"), "today");
  assert.equal(params().get("screen"), "today");
  assert.equal(params().get("view"), null);
  assert.deepEqual(byId("hc-patient-view").children.map(node => node.textContent), []);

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
  assert.equal(run("hc.patientView"), "register");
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
  await run('setScreen("office", {section: "staff"})');
  await run("loadHcPatients()");
  await button(byId("patients"), "＋ 患者を登録").onclick();
  assert.equal(run("hc.mode"), "patients");
  assert.equal(run("hc.patientView"), "register");
  assert.equal(params().get("screen"), "patients");
  assert.equal(byId("patient-name").textContent, "新しい患者");

  sandbox.api = async kind => kind === "session" ? {csrf: "", homecare: false, routes: false, resident: false, user: null, stamps: {}, vocabulary: {}} : {items: [], next_cursor: null};
  byId("hc-modes").replaceChildren(); byId("hc-tools").hidden = true;
  await run("initHomecare()");
  assert.equal(byId("hc-tools").hidden, true);
  assert.equal(byId("hc-modes").children.length, 0);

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
  run('hc.mode = "patients"; hc.patientView = "mcs"; hc.staff = []; hc.enabled = false; state.startupHash = ""');
  sandbox.location.hash = "";
  await run("initHomecare()");
  assert.equal(run("hc.mode"), "office");
  sandbox.location.hash = "";
}


async function checkBulkLinkReview() {
  const run = code => vm.runInContext(code, sandbox), byId = id => document.getElementById(id);
  run('hc.enabled = true; hc.actor = 1; hc.csrf = "synthetic"; hc.mode = "patients"; hc.patientView = "register"; hc.patientSection = "links"; hc.patients = []');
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
  const confirm = find(panel, node => node.textContent === "選んだ行を対応付ける");
  assert.equal(confirm.disabled, true);
  linkButton.onclick(); table.listeners.click();
  assert.match(content(panel), /結ぶ 1 件・結ばない 0 件・後で 0 件/);
  assert.equal(confirm.disabled, false);
  let posted;
  sandbox.fetch = async (_route, options) => {
    posted = JSON.parse(options.body);
    return {ok: true, json: async () => ({results: [{patient: 7, project: 11, ok: true}], linked: 1})};
  };
  await confirm.onclick();
  assert.equal(posted.actor, 1);
  assert.deepEqual(posted.rows, [{patient: 7, project: 11}]);
  assert.match(content(panel), /対応付けました/);
}

// ---------- Absences: bulk cancel preview and result, undo of a batch, and the same-address candidate card ----------
async function checkAbsenceCancelAndUndo() {
  const run = code => vm.runInContext(code, sandbox), errors = document.getElementById("error");
  run('hc.enabled = true; hc.actor = 1; hc.csrf = "synthetic"; hc.meta = {qualifications: {}, roles: {}, visit_kinds: {}}; hc.staff = []');
  const absence = {absence_id: 3, kind: "hospital", started_on: "2026-12-10", ended_on: null, version: 4, note: ""};
  let preview = {count: 2, first_date: "2026-12-11", last_date: "2026-12-20", open_ended: true, digest: "d".repeat(64)}, batches = {items: [{batch_id: 9, at: 1793491200, item_count: 2, status: "confirmed"}]};
  const plan = {items: [{visit_id: 1, revertible: true, visit_date: "2026-12-11"}, {visit_id: 2, revertible: false, skip_reason: "round_not_planned", visit_date: "2026-12-12"}]};
  const asked = [];
  sandbox.api = async (kind, params) => {
    asked.push([kind, params]);
    if (kind === "hc/patient") return {absences: [absence]};
    if (kind === "hc/visit-batches") {if (!batches) throw new Error("x"); return batches;}
    if (kind === "hc/absence-visits") return preview;
    if (kind === "hc/visit-batch") return plan;
    throw new Error(`unexpected ${kind}`);
  };
  const body = vm.runInContext('el("div")', sandbox);
  const reload = () => run("patientAbsences")(body, 7, reload, () => true);
  await reload();
  assert.equal(JSON.stringify(asked.find(([kind]) => kind === "hc/visit-batches")[1]), JSON.stringify({absence: 3, kind: "core.absence"}));
  // The confirmation names how many visits and which days, and says an open period takes every later visit.
  let question = null, posted = [];
  sandbox.confirm = text => {question = text; return true;};
  sandbox.fetch = async (route, options) => {posted.push([route, JSON.parse(options.body)]); return reply(route.endsWith("absence.cancel-visits") ? {record: {count: 2}} : {record: {reverted: [{}], skipped: [{}]}});};
  await button(body, "期間内の予定を取り消す").onclick();
  assert.match(question, /2件（.*〜.*）の訪問予定を取り消します/);
  assert.match(question, /以降のすべての予定済みの訪問が対象/);
  // The confirm sends back the preview's digest, so visits planned after the question are not cancelled unseen.
  assert.deepEqual(posted[0], ["api/hc/absence.cancel-visits", {id: 3, expected_digest: "d".repeat(64), actor: 1}]);
  assert.match(content(body), /2件取り消しました。/, "the result survives the section reload");
  // A refused confirm (the plan changed, or the preview it sent back is not accepted) asks to confirm again.
  for (const code of ["batch_stale", "invalid_fields"]) {
    errors.textContent = ""; errors.hidden = true;
    sandbox.fetch = async () => reply({error: code, fields: code === "invalid_fields" ? ["expected_digest"] : []}, false, 409);
    await button(body, "期間内の予定を取り消す").onclick();
    assert.match(errors.textContent, /読み直してから、もう一度確かめてください/, code);
  }
  errors.textContent = ""; errors.hidden = true;
  sandbox.fetch = async () => reply({error: "invalid_fields", fields: ["id"]}, false, 400);
  await button(body, "期間内の予定を取り消す").onclick();
  assert.match(errors.textContent, /入力を確認してください/, "another refused field is not reported as a stale preview");
  sandbox.fetch = async (route, options) => {posted.push([route, JSON.parse(options.body)]); return reply(route.endsWith("absence.cancel-visits") ? {record: {count: 2}} : {record: {reverted: [{}], skipped: [{}]}});};
  // Nothing to cancel: no question and no write, and the screen says so.
  preview = {count: 0, first_date: null, last_date: null, open_ended: true}; question = null; posted = [];
  await button(body, "期間内の予定を取り消す").onclick();
  assert.equal(question, null); assert.deepEqual(posted, []);
  assert.match(content(body), /対象の訪問予定はありません/);
  // Undo shows its plan with each skipped visit's reason first, then reverts and reports what it did.
  await button(body, "元に戻す").onclick();
  assert.match(content(body), /1件の訪問予定を元に戻します/);
  assert.match(content(body), /戻さない: .*巡回が実施済みか取り消し済みです/);
  assert.deepEqual(posted, [], "the plan alone writes nothing");
  await button(body, "この内容で元に戻す").onclick();
  assert.deepEqual(posted[0], ["api/hc/visit-batch.revert", {id: 9, actor: 1}]);
  assert.match(content(body), /1件を元に戻しました。1件は戻していません。/);
  // A plan with nothing left offers no write.
  plan.items = plan.items.map(row => ({...row, revertible: false, skip_reason: "changed_after_batch"}));
  await button(body, "元に戻す").onclick();
  assert.match(content(body), /元に戻せる訪問予定はありません/);
  assert.equal(button(body, "この内容で元に戻す"), null);
  // The end and the correction carry the version they edit.
  posted = [];
  await body.querySelector("form").onsubmit({preventDefault() {}});
  assert.equal(posted[0][0], "api/hc/absence.end"); assert.equal(posted[0][1].expected_version, 4);
  button(body, "訂正").onclick();
  const edit = body.querySelectorAll("form").find(form => !form.hidden && button(form, "訂正を保存"));
  edit.querySelector('[name="ended_on"]').value = "2026-12-24";
  await edit.onsubmit({preventDefault() {}});
  assert.equal(posted[1][0], "api/hc/absence.update");
  assert.deepEqual(posted[1][1], {id: 3, expected_version: 4, values: {kind: "hospital", started_on: "2026-12-10", ended_on: "2026-12-24", note: ""}, actor: 1});
  // A batch list that cannot be read is said so, never shown as no batches.
  batches = null;
  await reload();
  assert.match(content(body), /まとめて取り消した記録を読み込めませんでした/);
  sandbox.confirm = () => false; errors.textContent = "";
}
async function checkFacilityCandidateCard() {
  const run = code => vm.runInContext(code, sandbox), errors = document.getElementById("error");
  run('hc.enabled = true; hc.actor = 1; hc.csrf = "synthetic"');
  const group = {address: "合成県見本市1-2-3", residence_prefix: "見本ホーム", patients: [
    {patient_id: 7, name: "合成 花子", residence: "見本ホーム 101", room_label: "101"},
    {patient_id: 8, name: "合成 太郎", residence: "見本ホーム 102", room_label: "102"},
    {patient_id: 9, name: "合成 次郎", residence: "合成マンション", room_label: ""}]};
  const card = run("facilityCandidateCard")(group), form = card.querySelector("form");
  const checks = form.querySelectorAll("input").filter(node => node.type === "checkbox");
  checks[2].checked = false;
  let posted = null;
  sandbox.fetch = async (_route, options) => {posted = JSON.parse(options.body); return reply({error: "already_resident", fields: ["residents.8"]}, false, 409);};
  await form.onsubmit({preventDefault() {}});
  assert.deepEqual(posted.values.residents, [{patient_id: 7, room_label: "101"}, {patient_id: 8, room_label: "102"}]);
  assert.equal(posted.values.facility.name, "見本ホーム");
  assert.match(errors.textContent, /^合成 太郎: この患者はその日にほかの入居が続いています/);
  // A failed candidate read is said so on the facility screen, never shown as no candidates.
  sandbox.api = async kind => {if (kind === "hc/facility-candidates") throw new Error("x"); return {items: []};};
  await run("showFacilities()");
  assert.match(content(document.getElementById("panel-view")), /同じ住所の患者の候補を読み込めませんでした/);
  errors.textContent = "";
}

async function checkRouteStaffRace() {
  const run = code => vm.runInContext(code, sandbox);
  run('hc.enabled = true; hc.routes = true; hc.actor = 1; hc.csrf = "synthetic"; hc.staff = [{staff_id:1,name:"合成 一",active:true},{staff_id:2,name:"合成 二",active:true}]; hc.meta = {qualifications:{},roles:{},visit_kinds:{}}', sandbox);
  const route = run('routeCard("2026-11-27")', sandbox), form = route.card.querySelector("form"), select = form.querySelector("select"), result = route.card.querySelector(".route-result");
  assert.ok(form && select && result);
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
  answer2({stops: [{patient_name: "合成二の患者", start_time: "11:00", arrival: "10:50"}], unscheduled: [], unlocated: []});
  await second;
  assert.match(content(result), /合成二の患者/);
  assert.doesNotMatch(content(result), /合成一の患者/);
}

// ---------- Day screen: staff events, failed rounds, saved warnings and the print list (homecare.js) ----------
async function checkDayScheduleAndOutput() {
  const run = code => vm.runInContext(code, sandbox), page = () => document.getElementById("panel-view");
  run('hc.enabled = true; hc.routes = false; hc.actor = 1; hc.csrf = "synthetic"; hc.notice = null; hc.mode = "visits"; hc.staff = [{staff_id:1,name:"合成 一",active:true},{staff_id:2,name:"合成 二",active:true}]; hc.meta = {qualifications:{},roles:{},visit_kinds:{},event_kinds:{"core.meeting":"会議","core.leave":"休み"}}');
  const visit = (id, time, round) => ({visit_id: id, patient_id: id, patient_name: `合成 患者${id}`, kind: "pharmacy.home_visit", status: "planned", staff_id: 1, staff_name: "合成 一", start_time: time, round_id: round});
  const events = [{event_id: 9, staff_id: 2, staff_name: "合成 二", kind: "core.leave", all_day: 1, start_time: null, end_time: null, title: "合成の休み", note: "", version: 1}];
  sandbox.api = async kind => {
    if (kind === "hc/schedule") return {visits: [visit(1, "10:00", 5), visit(2, null, null)], events};
    if (kind === "hc/rounds") throw new Error("rounds unavailable");
    return {days: []};
  };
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
  pick.onclick();
  assert.match(content(page()), /対象: 合成 二/);
  assert.doesNotMatch(content(page().querySelector(".day-visits")), /合成 患者1/);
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
  sandbox.window = {confirm: () => true, print: () => printed++};
  let printed = 0;
  posted = [];
  sandbox.fetch = async (route, options) => {posted.push([route, JSON.parse(options.body)]); return reply({deleted: events[0]});};
  const card = run("eventCard")(events[0], "2026-06-16");
  await card.querySelectorAll("button").find(node => node.textContent === "予定を削除").onclick();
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
  assert.match(content(sheet), /その日の訪問の一覧[\s\S]*合成 二[\s\S]*1件/);
  assert.equal(sheet.querySelector("td").textContent, "10:00");
  assert.ok(sheet.querySelectorAll("td").some(cell => cell.textContent === "<b>合成 患者1</b>"), "row text stays text");
  sheet.querySelectorAll("button").find(node => node.textContent === "閉じる").onclick();
  assert.ok(!document.body.children.includes(sheet));
  output.pick("none", "未定");
  posted = [];
  await output.box.querySelectorAll("button").find(node => node.textContent === "CSVを出力").onclick();
  assert.equal(posted.length, 0);
  assert.match(content(output.box), /担当未定の訪問だけを出力することはできません/);
  delete sandbox.window;
  sandbox.api = realApi;
}

// ---------- Facility rounds and the facility card (homecare.js roundCard, roundForm, facilityCard) ----------
async function checkFacilityRounds() {
  const run = code => vm.runInContext(code, sandbox), tick = async () => {for (let i = 0; i < 30; i++) await Promise.resolve();};
  run('hc.enabled = true; hc.actor = 1; hc.csrf = "synthetic"; hc.staff = [{staff_id:1,name:"合成 薬剤師",active:true}]; hc.meta = {qualifications:{},roles:{},visit_kinds:{"pharmacy.home_visit":"訪問"}}');
  const sent = [];
  sandbox.api = realApi;
  run("hc.navLoaded = false");  // the badge read after a write is checked in checkNavBadges
  const answer = data => async (url, options) => {sent.push({url, body: options?.body ? JSON.parse(options.body) : null}); return typeof data === "function" ? data(url) : data;};
  // The round card shows a child's absence and sends the version it shows; a refusal names the resident.
  sandbox.round = {round_id: 7, version: 3, status: "planned", facility_id: 2, unit_id: 5, round_date: "2026-11-24", staff_id: null, start_time: "10:00",
    facility_name: "見本ホーム", unit_name: "北棟", note: "", visits: [
      {visit_id: 1, patient_id: 11, patient_name: "合成 花子", kind: "pharmacy.home_visit", status: "planned", room_label: "201", absence_kind: "hospital"},
      {visit_id: 2, patient_id: 12, patient_name: "合成 太郎", kind: "pharmacy.home_visit", status: "planned", room_label: "202", absence_kind: null}]};
  const roundBox = run("roundCard(round)");
  assert.match(content(roundBox), /合成 花子[\s\S]*入院中/);
  const buttons = roundBox.querySelectorAll("button").map(node => node.textContent);
  assert.ok(buttons.includes("巡回を実施済みにする") && buttons.includes("巡回を取り消す") && buttons.includes("巡回を保存"));
  sandbox.confirm = () => true;
  sandbox.fetch = answer({ok: false, status: 400, json: async () => ({error: "visit_not_qualified", fields: ["patient:12"]})});
  roundBox.querySelectorAll("button").find(node => node.textContent === "巡回を実施済みにする").onclick();
  await tick();
  assert.deepEqual([sent.at(-1).url, sent.at(-1).body.id, sent.at(-1).body.expected_version], ["api/hc/round.complete", 7, 3]);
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
  sandbox.confirm = () => false;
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
  sandbox.fetch = answer(url => {const unit = new URLSearchParams(url.split("?")[1]).get("unit"); return {ok: true, status: 200, json: async () => ({items: residents[unit]})};});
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
  sandbox.fetch = answer({ok: false, status: 503, json: async () => ({error: "storage_unavailable"})});
  unitPick.listeners.change(); await tick();
  assert.match(content(form), /入居者を読み込めませんでした/);
  assert.equal(form.querySelectorAll("button").find(node => node.textContent === "このユニットの巡回を登録").disabled, true);
  // The facility card counts absent residents, names who is away today, and tells same-name residents apart.
  sandbox.fetch = answer({ok: true, status: 200, json: async () => ({items: []})});
  const box = run("facilityCard(facility, [])");
  await tick();
  const text = content(box);
  assert.match(text, /現在の入居者 3 件（うち入院・外泊・休止中 1 件）/);
  assert.match(text, /今日不在: 合成 花子（1940\/01\/02）（入院中）/);
  assert.match(text, /合成 花子（1942\/03\/04）/);
  assert.match(text, /施設の情報を編集/);
  assert.ok(box.querySelectorAll("button").some(node => node.textContent === "ユニットを終える"));
  const leave = box.querySelectorAll("form").find(node => node.querySelectorAll("button").some(button => button.textContent === "退去を記録"));
  sandbox.fetch = answer({ok: false, status: 409, json: async () => ({error: "version_conflict"})});
  await leave.onsubmit({preventDefault() {}});
  assert.deepEqual([sent.at(-1).url, sent.at(-1).body.expected_version], ["api/hc/residency.end", 2]);
  sandbox.fetch = () => new Promise(() => {});
}

function checkPostSummaryFrame() {
  // The summary is a collapsible block between body and footer; the fixed
  // surrounding frame carries sender, original text, stamps, and state chips.
  const row = {message_id: 10, sender_name: "合成 看護師", profession: "看護師", organization: "合成事業所", posted_at_ts: 1759270800, body_text: "合成本文", body_state: "full", body_complete: true, summary_lines: ["合成要約A", "合成要約B"], summary_state: "done", summary_state_label: "要約済", stamp_line: "スタンプ 👍1"};
  const node = vm.runInContext("post", sandbox)(row, false);
  const contentBox = find(node, child => child.className === "post-content");
  const summary = find(contentBox, child => child.className === "post-summary");
  const footer = find(contentBox, child => child.className === "post-footer");
  assert.equal(contentBox.children[0].className, "post-heading");
  assert.match(content(contentBox.children[0]), /合成 看護師/);
  assert.equal(content(contentBox.children[1]), "合成本文");
  assert.equal(summary.tagName, "details");
  assert.deepEqual(summary.children.map(child => [child.tagName, child.textContent]), [["summary", "記録の要約"], ["p", "合成要約A"], ["p", "合成要約B"]]);
  assert.ok(contentBox.children.indexOf(summary) > 0);
  assert.ok(contentBox.children.indexOf(summary) < contentBox.children.indexOf(footer));
  assert.match(content(footer), /要約済/);
  assert.match(content(footer), /スタンプ 👍1/);
}
function checkPostSummaryZones() {
  // With zones the closed heading counts each zone, and an item that quotes the post marks those words in the body.
  const text = "🙂合成本文。咳がある。体温は37.1℃。";
  const at = quote => [text.indexOf(quote), text.indexOf(quote) + quote.length];
  const row = {message_id: 11, sender_name: "合成 看護師", posted_at_ts: 1759270800, body_text: text, body_state: "full", body_complete: true,
    summary_lines: ["合成の概要", "🌡 測定: 体温 37.1℃", "🩺 状態: 咳"], summary_state: "done",
    summary_zones: [{key: "headline", label: "", more: 0, items: [{text: "合成の概要", inline: false, spans: []}]},
      {key: "measurements", label: "🌡 測定", more: 0, items: [{text: "体温 37.1℃", inline: true, spans: [at("37.1℃")]}]},
      {key: "others", label: "👪 ご家族・ほかの方", more: 2, items: [{text: "咳", inline: true, spans: [at("咳がある")]}]},
      {key: "unverified", label: "🔎 本文で確認が必要", more: 0, total: 3,
       items: [{text: "ほか: 介護・受診/検査・訪問の記載 3件", inline: false, spans: []}]}]};
  const node = vm.runInContext("post", sandbox)(row, true);
  const contentBox = find(node, child => child.className === "post-content");
  const summary = find(contentBox, child => child.className === "post-summary"), body = contentBox.children[1];
  assert.equal(summary.open, true);                       // the detail opens the summary; the timeline keeps it closed
  assert.equal(vm.runInContext("post", sandbox)(row, false).querySelector(".post-summary").open, false);
  assert.deepEqual(summary.querySelectorAll(".zone-count").map(child => [child.textContent, child.className]),
    [["🌡 1", "zone-count zone-change"], ["👪 3", "zone-count zone-aside"], ["🔎 3", "zone-count zone-aside"]]);
  assert.deepEqual(summary.querySelectorAll(".zone").map(child => child.className),
    ["zone zone-head", "zone zone-change", "zone zone-aside", "zone zone-aside"]);
  assert.equal(summary.querySelectorAll(".summary-rule").length, 1);
  assert.match(content(summary), /ほか2件/);
  assert.equal(summary.querySelectorAll(".zone-source").length, 2);   // the headline quotes nothing, so it is not a button
  const [reading, cough] = summary.querySelectorAll(".zone-source");
  reading.onclick();
  assert.deepEqual(body.children.map(child => [child.tagName, child.textContent]), [["#text", "🙂合成本文。咳がある。体温は"], ["mark", "37.1℃"], ["#text", "。"]]);
  cough.onclick();
  assert.deepEqual(body.querySelectorAll("mark").map(child => child.textContent), ["咳がある"]);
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
async function checkLocalStampControls() {
  const run = code => vm.runInContext(code, sandbox);
  residentSession();
  const controls = self => run("localStampControls")({project_id: 101, message_id: 5, body_state: "full", stamps: {state: "observed", self}});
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
  sandbox.prompt = () => "合成の理由";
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
  // Lost answer: the stamp may have been queued, so it is 結果不明 and the button stays pressed.
  for (const lost of lostAnswers()) {
    box = run("localStampControls")(row); press = button(box, "承知");
    sandbox.fetch = lost;
    await press.onclick();
    assert.match(statusOf(box)[0].textContent, /結果不明/);
    assert.equal(press.disabled, true);
  }
  // A refusal the server answered is definite: the button comes back, and a second refusal replaces the note.
  box = run("localStampControls")(row); press = button(box, "感謝");
  sandbox.fetch = async () => reply({error: "stamp_own_changed"}, false);
  await press.onclick(); await press.onclick();
  assert.equal(statusOf(box).length, 1, "refusals do not stack notes");
  assert.match(statusOf(box)[0].textContent, /自分のスタンプの状態が変わっています/);
  assert.equal(press.disabled, false);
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
  box = run("localStampControls")(row); press = button(box, "いいね");
  states = [];
  await press.onclick(); await settle();
  for (let i = 0; i < 10 && timers.length; i++) await runTimers();
  assert.match(statusOf(box)[0].textContent, /結果不明（この送信結果の確認は終了しました/);
  sandbox.prompt = () => null;
}
function requestForm() {
  const view = document.getElementById("panel-view"), form = view.querySelector("form");
  const [title, reason] = form.querySelectorAll("textarea"), submit = form.querySelector("button");
  return {form, title, reason, submit, outcome: form.querySelector(".request-outcome"),
    send: async () => {form.onsubmit({preventDefault() {}}); await settle();}};
}
async function checkRequestCreate() {
  const run = code => vm.runInContext(code, sandbox);
  residentSession();
  run('state.project = 101; state.openPatient = {project_id: 101, heading: "合成 花子"}');
  const payload = {cmd: "request.create", command_id: "22222222-2222-4222-8222-222222222222", title: "合成の依頼"};
  let calls = [], confirmAnswer, dialog = "";
  sandbox.confirm = text => {dialog = text; return true;};
  sandbox.fetch = async (route, options) => {
    calls.push([route, options?.body && JSON.parse(options.body)]);
    if (route === "api/ops/request.preview") return reply({payload, payload_hash: "a".repeat(64)});
    if (route === "api/ops/request.confirm") return confirmAnswer();
    return reply({receipt: {outcome: "not_processed"}});
  };
  run('requestFormPanel({mode: "create", project: 101, sourceMessageId: 5})');
  let page = requestForm();
  page.title.value = "合成の依頼"; page.reason.value = "合成の理由";
  // The confirm answer is lost: the outcome is unknown, never "not sent", and only the same payload may go again.
  for (const lost of lostAnswers().slice(1)) {
    run('requestFormPanel({mode: "create", project: 101, sourceMessageId: 5})');
    const other = requestForm(); other.title.value = "合成の依頼"; other.reason.value = "合成の理由";
    confirmAnswer = lost;
    await other.send();
    assert.match(other.outcome.textContent, /結果不明/); assert.equal(other.title.disabled, true);
  }
  confirmAnswer = async () => {throw new TypeError("Failed to fetch");};
  await page.send();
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
  sandbox.confirm = () => false;
}
async function checkRequestUpdateAndReceipt() {
  const run = code => vm.runInContext(code, sandbox);
  residentSession();
  run('state.project = 101; state.openPatient = {project_id: 101, heading: "合成 花子"}');
  const item = {request_id: 7, title: "合成の依頼", status: "open", revision: 3, current_source_hash: "b".repeat(64), assignee: null, due_date: null};
  sandbox.item = item;
  let dialog = "", receipts = [];
  sandbox.confirm = text => {dialog = text; return true;};
  sandbox.fetch = async (route, options) => {
    const body = options?.body && JSON.parse(options.body);
    if (route === "api/ops/request.preview") return reply({payload: {cmd: "request.update", command_id: "33333333-3333-4333-8333-333333333333", patch: body.patch}, payload_hash: "c".repeat(64)});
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
  sandbox.confirm = () => false;
}
async function checkRequestListFollowsPatient() {
  const run = code => vm.runInContext(code, sandbox), view = document.getElementById("panel-view");
  residentSession();
  run('state.project = 101');
  const answers = [];
  sandbox.fetch = () => new Promise(resolve => answers.push(resolve));
  sandbox.api = () => new Promise(() => {});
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
  answers.shift()(reply({items: [{request_id: 3, title: "合成依頼B", status: "open", revision: 1, updated_at: 1793491200}], next_cursor: null}));
  await loading;
  assert.match(content(view), /合成依頼A[\s\S]*合成依頼B/);
  assert.equal(button(view, "さらに表示"), null);
}
async function checkBulkLinkConfirmOnce() {
  const run = code => vm.runInContext(code, sandbox), view = document.getElementById("panel-view");
  run('hc.enabled = true; hc.actor = 1; hc.csrf = "synthetic"; hc.patients = []');
  sandbox.api = async kind => kind === "hc/link-candidates"
    ? {patients: [{patient_id: 7, name: "合成 花子", candidates: [{project_id: 11, patient_name: "合成 花子"}]},
                  {patient_id: 8, name: "合成 太郎", candidates: [{project_id: 12, patient_name: "合成 太郎"}]}], rooms: []}
    : {items: [], next_cursor: null};
  const open = async () => {
    await run("showLinkReview()");
    const table = view.querySelector("table"), confirm = find(view, node => node.textContent === "選んだ行を対応付ける");
    const links = table.querySelectorAll("button").filter(node => node.textContent === "結ぶ");
    links[0].onclick(); table.listeners.click();
    return {table, confirm, links, message: () => content(view)};
  };
  // In flight: choosing another row does not re-enable 確定.
  let page = await open(), answer;
  sandbox.fetch = () => new Promise(resolve => {answer = resolve;});
  const sending = page.confirm.onclick();
  page.links[1].onclick(); page.table.listeners.click();
  assert.equal(page.confirm.disabled, true, "no second send while the first is in flight");
  answer(reply({results: [{patient: 7, project: 11, ok: true}], linked: 1}));
  await sending;
  // Done: a click anywhere in the table leaves 確定 off, so the shown result is never overwritten.
  page.table.listeners.click();
  assert.equal(page.confirm.disabled, true, "no resend after success");
  // A lost answer: the links may exist, so the screen says so and 確定 stays off until the candidates are read again.
  for (const lost of lostAnswers()) {
    page = await open();
    sandbox.fetch = lost;
    await page.confirm.onclick();
    page.table.listeners.click();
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
}
async function checkHomecareCreateOutcomeUnknown() {
  // A create whose answer is lost may have been stored: saving again could register it twice, so the form waits for a re-read.
  const run = code => vm.runInContext(code, sandbox);
  run('hc.enabled = true; hc.actor = 1; hc.csrf = "synthetic"; hc.meta = {qualifications: {}, roles: {}, visit_kinds: {}}; hc.staff = []');
  const forms = [["patient", () => run('recordForm("patient", PATIENT_FORM, null, () => {})'), () => run('recordForm("patient", PATIENT_FORM, {patient_id: 1, version: 1, name: "合成"}, () => {})')]];
  if (run("typeof rxForm") === "function") forms.push(["prescription", () => run("rxForm(1, null, () => {})"), () => run('rxForm(1, {prescription_id: 1, version: 1, lines: []}, () => {})')]);
  for (const [kind, create, edit] of forms) {
    for (const [mode, make] of [["create", create], ["update", edit]]) {
      for (const [index, lost] of lostAnswers().entries()) {
        const form = make(), save = form.querySelectorAll("button").find(node => node.textContent === (mode === "create" ? "登録" : "保存"));
        sandbox.fetch = lost;
        await form.onsubmit({preventDefault() {}});
        const message = content(form), label = `${kind} ${mode} answer ${index}`;
        assert.match(message, /確認できませんでした/, label);
        assert.doesNotMatch(message, /Failed to fetch/, label);
        assert.equal(save.disabled, mode === "create", `${label}: only an update is safe to send again`);
      }
      // A 5xx the server answered with a code is definite: nothing was stored, so 登録 comes back.
      const form = make(), save = form.querySelectorAll("button").find(node => node.textContent === (mode === "create" ? "登録" : "保存"));
      sandbox.fetch = async () => reply({error: "not_found"}, false, 503);
      await form.onsubmit({preventDefault() {}});
      assert.match(content(form), /記録が見つかりません/, `${kind} ${mode}`);
      assert.equal(save.disabled, false, `${kind} ${mode}`);
    }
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
  sandbox.api = async () => ({kind: "patient_room", patient: residents[0], patients: [residents[0]]});
  await run("showLinkedPharmacyPatient(13)");
  assert.deepEqual(chips.querySelectorAll(".hc-linked").map(node => node.textContent), ["台帳: 合成 入居者1"]);
  // A resident's sheet shows a shared room's brief under a notice that other residents' posts are in it.
  sandbox.api = async () => ({sections: []});
  const shared = content(run('mcsCard({project_id: 13, patient_name: "見本ホーム", kind: "facility_group", residents: 3}, () => true)'));
  assert.match(shared, /見本ホーム（施設グループ（入居者3名））/);
  assert.match(shared, /施設グループ（入居者3名）で共有しています。ほかの入居者についての投稿も含まれます。/);
  assert.doesNotMatch(content(run('mcsCard({project_id: 11, patient_name: "合成 花子", kind: "patient_room"}, () => true)')), /共有/);
  // Linking a group room by its ID asks first; a refusal sends nothing.
  let posted = [], dialog = "";
  sandbox.fetch = async (route, init) => {posted.push([route, JSON.parse(init.body)]); return reply({ok: true});};
  sandbox.api = async kind => kind === "hc/linked" ? {kind: "facility_group", patient: null, patients: []}
    : kind === "hc/patients" ? {items: []} : {mcs: {project_id: null}, candidates: []};
  const linkBox = run('el("div")');
  run("mcsLink")(linkBox, 7, {mcs: {project_id: null}, candidates: []}, async () => {}, () => true);
  const form = linkBox.querySelector("form");
  form.querySelector("input").value = "13";
  sandbox.confirm = text => {dialog = text; return false;};
  await form.onsubmit({preventDefault() {}}); await settle();
  assert.match(dialog, /施設グループです。複数の入居者で同じ部屋を共有/);
  assert.deepEqual(posted, [], "a refused confirmation links nothing");
  sandbox.confirm = () => true;
  await form.onsubmit({preventDefault() {}}); await settle();
  assert.deepEqual(posted.map(([route, body]) => [route, body.patient, body.project]), [["api/hc/link", 7, 13]]);
  // The linked state names the shared room as a group.
  run("mcsLink")(linkBox, 7, {mcs: {project_id: 13, patient_name: "見本ホーム", kind: "facility_group", residents: 3}, candidates: []}, async () => {}, () => true);
  assert.match(content(linkBox), /見本ホーム（MCS ID 13）を施設グループ（入居者3名）として対応付けています。/);
  sandbox.confirm = () => false; sandbox.fetch = () => new Promise(() => {});
  run("hc.enabled = false; state.project = null");
}

function checkVocabularyFallbacks() {
  // A pre-restart server sends no vocabulary; the fallback labels must be the Python table.
  const vocabulary = JSON.parse(process.env.MCS_LOCAL_CHAT_VOCABULARY || "null");
  if (vocabulary === null) return;
  vm.runInContext("hc.vocabulary = {}", sandbox);
  for (const [fn, fallback, table] of [["followupKindLabel", "followupKindFallback", vocabulary.followup_kinds], ["acquisitionLabel", "acquisitionFallback", vocabulary.acquisition_states], ["requestStatusLabel", "requestStatusFallback", vocabulary.request_statuses]]) {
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
  const asked = [], opened = [], realOpen = sandbox.openMcs;
  sandbox.api = async (kind, values) => {asked.push([kind, values.cursor]); return values.cursor ? {items: [quiet], next_cursor: null} : {items: [record], next_cursor: "2"};};
  sandbox.openMcs = async id => {opened.push(id);};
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
    find(rows()[2], cls("summary-who")).onclick(); assert.deepEqual(opened, [2]);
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
    assert.deepEqual(slots().map(node => node.children[1].textContent), ["7件", "新着の記録なし"]);
    assert.equal(rows().length, 4, "loading more keeps the picked slot");
    // The arrows start from the slot that holds the focus, which Tab can move away from the picked one.
    find(panel, cls("summary-slots")).onkeydown({key: "ArrowUp", target: slots()[1], preventDefault() {}});
    assert.equal(document.activeElement, slots()[0]); assert.equal(rows().length, 4);
    find(panel, cls("summary-slots")).onkeydown({key: "ArrowDown", preventDefault() {}});
    assert.equal(document.activeElement, slots()[1]);
    assert.match(content(panel), /13:00 のまとめ[\s\S]*この時間帯に記録された新しい投稿はありません。/);
    assert.equal(count("新着").tagName, "span"); assert.equal(rows().length, 0);
  } finally {sandbox.openMcs = realOpen;}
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
  assert.ok(todayText.indexOf("期限のある作業") < todayText.indexOf("合成 花子")
    && todayText.indexOf("合成 花子") < todayText.indexOf("場所:")
    && todayText.indexOf("場所:") < todayText.indexOf("理由:")
    && todayText.indexOf("理由:") < todayText.indexOf("経過:")
    && todayText.indexOf("経過:") < todayText.indexOf("状態:"), "work item fields keep their shared order");
  // Patients whose fetch is incomplete are listed apart with the patient list's fetch label, never as zero.
  assert.match(content(page), /流入を数えられていない患者 1人[\s\S]*合成 太郎[\s\S]*一部未取得（合成の理由）/);
  const more = page.querySelectorAll("button").find(node => node.textContent === "さらに表示");
  await more.onclick();
  assert.deepEqual(asked, [["followups", null], ["followups", "next"]]);
  assert.match(content(page), /合成 次郎/);
  assert.equal((content(page).match(/流入を数えられていない患者/g) || []).length, 1, "a later page keeps the first page's uncounted list");
  sandbox.api = async () => ({items: [], next_cursor: null, not_counted: []});
  await run("showToday()");
  assert.match(content(byId("panel-view")), /対応待ちの記録は見つかりませんでした。/);
  assert.doesNotMatch(content(byId("panel-view")), /流入を数えられていない|ありません/);
  // A snapshot from before the follow-up table existed says the follow-ups are not computed yet, not "none".
  sandbox.api = async () => ({items: [], next_cursor: null, computed: false, not_counted: []});
  await run("showToday()");
  assert.match(content(byId("panel-view")), /対応待ちはまだ集計されていません。/);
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
  const buttons = byId("panel-view").querySelectorAll("button").filter(node => /確認した/.test(node.textContent));
  assert.deepEqual(buttons.map(node => [node.textContent, node.disabled]), [["確認した済み", true]]);
  assert.doesNotMatch(content(byId("panel-view")), /取得できませんでした/);
  // A priority change (a due date passing) moves last_seen_at but not opened_at: the mark still counts.
  sandbox.api = async kind => kind === "followups"
    ? {items: [{...item, last_seen_at: item.last_seen_at + 86400}], next_cursor: null, not_counted: []}
    : kind === "ops/round.marks" ? {items: []}
    : {items: [{item_id: item.item_id, action: "confirmed", marked_at: item.last_seen_at + 60}]};
  await run("showToday()");
  const kept = byId("panel-view").querySelectorAll("button").filter(node => /確認した/.test(node.textContent));
  assert.deepEqual(kept.map(node => [node.textContent, node.disabled]), [["確認した済み", true]]);
  // The item id survives a close and reopen: a mark made before the latest reopen leaves the button usable.
  const reopened = {...item, last_seen_at: item.last_seen_at + 3600, opened_at: item.opened_at + 3600};
  sandbox.api = async kind => kind === "followups" ? {items: [reopened], next_cursor: null, not_counted: []}
    : kind === "ops/round.marks" ? {items: []}
    : {items: [{item_id: item.item_id, action: "confirmed", marked_at: item.last_seen_at + 60}]};
  await run("showToday()");
  const again = byId("panel-view").querySelectorAll("button").filter(node => /確認した/.test(node.textContent));
  assert.deepEqual(again.map(node => [node.textContent, node.disabled]), [["確認した", false]]);
  assert.equal(byId("panel-view").querySelectorAll("button").some(node => node.textContent === "巡回をはじめる"), true);
  // The full-screen round is one item at a time, with progress at the top, actions at the bottom and one-step undo.
  const first = {...item}, second = {...item, item_id: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", message_id: 101};
  sandbox.api = async kind => {
    if (kind === "followups") return {items: [first, second], next_cursor: null, not_counted: [], snapshot: {generated_at: 0}};
    if (kind === "hc/followup-marks") return {items: []};
    if (kind === "ops/round.marks") return {items: []};
    if (kind === "ops/closing.carryover") return {count: 0, items: []};
    if (kind === "ops/closing.history") return {items: []};
    if (kind === "ops/receipt") return {receipt: {outcome: "applied"}};
    if (kind === "evidence") return {message: {message_id: 100, patient_name: "合成 花子", body_text: "合成本文", body_state: "full", stamps: [], metadata_flags: []}};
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
  button(round, "確認した").onclick();
  await tick(); await tick(); await tick();
  assert.match(content(round), /残り 1 件（1\/1）/);
  const undo = button(round, "やり直す");
  assert.equal(undo.disabled, false);
  undo.onclick();
  await tick(); await tick(); await tick();
  round = document.body.querySelector(".round-screen");
  assert.match(content(round), /残り 2 件（1\/2）/);
  button(round, "巡回を終える").onclick();
  assert.equal(document.body.querySelector(".round-screen"), null);
  run('hc.resident = false; hc.user = null; hc.enabled = false');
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
  assert.match(text, /2件/);
  assert.match(text, /運用記録: 正常/);
  assert.doesNotMatch(text, /合成 花子/);
}
async function checkPatientBoard() {
  const day = "2026-11-03";
  sandbox.api = async kind => {
    assert.equal(kind, "board");
    return {computed: true, days: [day], items: [{project_id: 1, patient_name: "合成 花子", status: "緊急1・次回訪問 11/4",
      days: [{date: day, state: "unverified", marks: [{kind: "urgent", label: "緊", count: 1, refs: [{message_id: 100}]}]}]}]}};
  await vm.runInContext("showPatientBoard()", sandbox);
  const board = document.getElementById("panel-view").querySelector(".patient-board");
  assert.ok(board, "patient board renders");
  assert.match(content(board), /緊急1・次回訪問 11\/4/);
  assert.match(content(board), /未/);
  const cell = board.querySelectorAll("td")[0];
  assert.equal(cell.tabIndex, 0);
  assert.equal(typeof cell.onclick, "function");
  assert.notEqual(button(board, "緊").disabled, true);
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
  await run('showHcPatient(1, "modulex")'); await settle();
  const actions = document.getElementById("heading-actions");
  assert.ok(actions && content(actions).includes("職種の記録"), "an enabled module can add a patient tab");
  assert.match(content(main), /職種の記録[\s\S]*合成 花子/);
  run('delete hc.modules.synthetic; hc.meta.modules = []; state.project = null');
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
  // The patient registration form carries the add-row keyperson editor.
  const editor = run("keypersonsEditor()");
  assert.ok(editor.collect, "the editor collects rows");
  const form = document.createElement("form");
  form.append(editor.node);
  const values = {};
  editor.collect(form, values);
  assert.equal(values.keypersons, undefined, "empty rows are not sent");
  editor.node.querySelectorAll('[name="kp-name"]')[0].value = "合成 一夫";
  editor.node.querySelectorAll('[name="kp-phone"]')[0].value = "111";
  editor.collect(form, values);
  assert.deepEqual(values.keypersons.length, 1);
  assert.deepEqual([values.keypersons[0].name, values.keypersons[0].phone], ["合成 一夫", "111"]);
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
  // The visit card carries the primary condition and the allergy causes where staff look first.
  const card = run(`visitCard({patient_id: 1, patient_name: "合成 花子", kind: "pharmacy.home_visit", status: "planned",
    staff_name: "", start_time: "10:00", primary_condition: "合成型糖尿病",
    allergies: {items: [{kind: "allergy", cause: "合成ペニシリン", symptom: ""}], none: {}}})`);
  const flat = node => [node.textContent, ...node.children.map(flat)].join("\n");
  const text = flat(card);
  assert.match(text, /主な病名 合成型糖尿病/);
  assert.match(text, /合成ペニシリン/);
}

// el(tag, text, cls, attrs) sets the properties the forms are read from: a select posts the option's value, not its label.
async function checkElementAttributes() {
  const run = code => vm.runInContext(code, sandbox);
  run('hc.meta = {qualifications: {}, roles: {}, visit_kinds: {"pharmacy.home_visit": "訪問"}}; hc.staff = [{staff_id: 4, name: "合成 職員"}]');
  const series = run("seriesForm(5, async () => {})");
  const selects = series.querySelectorAll("select");
  assert.ok(selects.some(select => select.options.some(option => option.value === "pharmacy.home_visit" && option.textContent === "訪問")), "visit kind posts its code");
  assert.ok(selects.some(select => select.options.map(option => option.value).join() === ",4"), "staff posts its id; the empty choice stays empty");
  assert.deepEqual(series.querySelectorAll("input").map(input => input.type), ["date", "date", "time", undefined]);
  assert.equal(series.querySelectorAll("input")[0].required, true);
  if (typeof sandbox.rxVoidForm === "function") {
    const voided = run("rxVoidForm({prescription_id: 1, version: 1, issued_on: '2026-12-01'}, () => {})");
    assert.equal(voided.querySelector("select").options[0].value, "wrong_patient", "void kind posts the enum, not the Japanese label");
    const coverage = run("coverageForm(1, () => {})");
    assert.deepEqual(coverage.querySelector('[name="kind"]').options.map(option => option.value), ["medical", "care"]);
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
  sandbox.fetch = async () => reply({record: {}, warnings: []});
  await button(first, "メモを保存").onclick();
  assert.match(content(first), /保存済み/);
  assert.equal(added.size, 1, "the other editor is still dirty");
  await button(second, "メモを保存").onclick();
  assert.equal(added.size, 0, "no editor is dirty: no leave prompt");
  assert.equal(reloaded, 2);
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
  assert.match(content(today()), /今日[\s\S]*対応待ち 3/, "the badge counts open follow-ups from the response's counts");
  assert.doesNotMatch(content(today()), /未確認/);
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
  assert.doesNotMatch(content(today()), /対応待ち/);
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
  sandbox.fetch = async route => {
    if (refuse) return reply({error: "stale"}, false, 409);
    return reply(route.endsWith(".preview") ? {payload: {entries: []}, payload_hash: "h"} : {receipt: {command_id: "c", payload_hash: "h"}});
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
}
async function main() {checkVocabularyFallbacks(); await checkReplyRecords(); await checkOrphanReply(); await checkDatePagination(); await checkPatientContext(); await checkPanel(); await checkMedsOutOfOrder(); checkStateChips(); checkPostSummaryFrame(); checkPostSummaryZones(); await checkPostNavigation(); await checkSideStatus(); await checkReviewFixes(); checkTabRow(); await checkDisplayGaps(); await checkMcsData(); await checkOpenMcsPatientSelection(); await checkPatientSearchSelection(); await checkScreenRegistryAndHash(); await checkBulkLinkReview(); await checkRouteStaffRace(); await checkDayScheduleAndOutput(); await checkFacilityRounds();
  await checkLocalStampControls(); await checkLocalStampSend(); await checkRequestCreate(); await checkRequestUpdateAndReceipt(); await checkRequestListFollowsPatient();
  await checkBulkLinkConfirmOnce(); await checkHomecareCreateOutcomeUnknown(); await checkOpenMcsMissingKeepsTarget(); await checkSummaryScreen(); await checkTodayScreen();
  await checkGroupLinkScreens();
  await checkAbsenceCancelAndUndo(); await checkFacilityCandidateCard(); checkResidencyDisplay(); await checkOfficeSystem(); await checkPatientBoard(); await checkModulePatientTab(); await checkFacilityKindForm(); await checkKeypersonContacts(); await checkConditionAllergyDisplay();
  await checkElementAttributes(); await checkMemoEditor(); await checkNavBadgesAndPatientView(); await checkRoundFailures();
  assert.deepEqual(storageUses, [], "browser storage used");
  console.log("local chat DOM contracts passed");}
main().catch(error => {console.error(error); process.exitCode = 1;});
