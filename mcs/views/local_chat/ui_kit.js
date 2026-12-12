"use strict";
// Shared UI kit: DOM builders, time formatting, the CSRF POST and the polling loop. Loaded first; every other script uses it.
const $ = id => document.getElementById(id);
const fmt = (ts, options = {}) => ts == null ? "時刻未取得" : new Date(ts * 1000).toLocaleString("ja-JP", {timeZone: "Asia/Tokyo", ...options});
// A date without the year when it falls in the current JST year: 11/18, otherwise 2025/11/18.
const jstYear = ms => new Date(ms + 9 * 3600e3).getUTCFullYear();
// Times carry the year only when it is not the current JST year.
const postTime = ts => fmt(ts, {...(ts != null && jstYear(ts * 1000) !== jstYear(Date.now()) ? {year: "numeric"} : {}), month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit"});
const shortDate = ts => fmt(ts, jstYear(ts * 1000) === jstYear(Date.now()) ? {month: "numeric", day: "numeric"} : {year: "numeric", month: "numeric", day: "numeric"});
function el(tag, text, cls) {const node = document.createElement(tag); if (text != null) node.textContent = text; if (cls) node.className = cls; return node;}
// Shared UI kit: every screen builds its chips, cards, key-value lists and tab strips from these.
function chip(text, tone = "") {return el("span", text, tone ? `chip chip-${tone}` : "chip");}
function card(title, nodes = [], {wide = false, tone = "", actions = []} = {}) {
  const box = el("section", null, ["card", wide && "card-wide", tone && `card-${tone}`].filter(Boolean).join(" "));
  const head = el("div", null, "card-head");
  head.append(el("h3", title));
  if (actions.length) {const tools = el("div", null, "card-actions"); tools.append(...actions); head.append(tools);}
  box.append(head, ...nodes);
  return box;
}
function kv(pairs) {
  const list = el("dl", null, "kv");
  for (const [label, value] of pairs) {
    if (value == null || value === "") continue;
    const item = el("div");
    const dd = el("dd");
    if (typeof value === "object") dd.append(value); else dd.textContent = String(value);
    item.append(el("dt", label), dd);
    list.append(item);
  }
  return list;
}
function tabs(items, current, onPick) {
  const strip = el("div", null, "tabs");
  strip.setAttribute("role", "tablist");
  for (const [key, label] of items) {
    const tab = el("button", label, "tab");
    tab.type = "button";
    tab.setAttribute("role", "tab");
    tab.setAttribute("aria-selected", String(key === current));
    tab.onclick = () => onPick(key);
    strip.append(tab);
  }
  return strip;
}
// One work/communication item as a compact row. Screens fill `badges`, `meta` and `actions` with their own words;
// the shape (patient, reason, time, actions, one activation path) stays the same so rows do not diverge by source.
function itemRow(item, {title = "", reason = "", time = null, badges = [], place = "", meta = "", actions = [], onOpen = null} = {}) {
  const row = el("article", null, "item-row");
  row.dataset.item = item?.item_id || item?.id || "";
  const head = el("div", null, "item-row-head"), patient = item?.patient_name || title || "患者不明";
  head.append(el("b", patient, "item-patient"), ...badges);
  if (place) head.append(el("span", place, "item-place"));
  const when = time == null ? "" : postTime(time);
  if (when) head.append(el("time", when, "item-time"));
  row.append(head);
  const text = reason || item?.reason || item?.summary || item?.body_text || "";
  if (text) row.append(el("p", text, "item-reason"));
  if (meta) row.append(el("p", meta, "item-meta"));
  if (actions.length) {const tools = el("div", null, "item-actions"); tools.append(...actions); row.append(tools);}
  if (onOpen) {
    row.tabIndex = 0; row.setAttribute("role", "button"); row.setAttribute("aria-label", `${patient}の詳細を開く`);
    const open = event => {
      for (let node = event.target; node && node !== row; node = node.parentNode) if (["button", "a", "input", "select", "textarea"].includes(node.tagName?.toLowerCase())) return;
      onOpen(item);
    };
    row.onclick = open;
    row.onkeydown = event => {if (event.key === "Enter" || event.key === " ") {event.preventDefault(); open(event);}};
  }
  return row;
}
// The right-hand detail of one item. Missing or unfetched fields are said as such; nothing is invented.
function itemDetail(item, {title = "詳細", rows = [], evidence = [], actions = [], note = ""} = {}) {
  const box = el("section", null, "item-detail");
  box.append(el("h2", title));
  const pairs = [];
  if (item?.patient_name) pairs.push(["患者", item.patient_name]);
  if (item?.project_id != null) pairs.push(["MCS ID", item.project_id]);
  pairs.push(...rows);
  box.append(kv(pairs));
  if (item?.reason) box.append(el("p", item.reason, "item-detail-reason"));
  for (const line of evidence) {
    const quote = el("blockquote", line.text || line);
    if (line.source) quote.append(el("small", line.source));
    box.append(quote);
  }
  if (!evidence.length && note) box.append(el("p", note, "state-note"));
  if (actions.length) {const tools = el("div", null, "item-actions"); tools.append(...actions); box.append(tools);}
  return box;
}
// Peer groups of related content. Panels stay in the DOM when hidden, so an unfinished form is not discarded by switching tabs.
function tabbedPanels(items, initial) {
  const wrap = el("div", null, "tabbed-panels"), panels = new Map();
  let current = initial;
  const select = key => {
    current = key;
    [...strip.children].forEach((button, index) => button.setAttribute("aria-selected", String(items[index][0] === key)));
    for (const [name, panel] of panels) panel.hidden = name !== key;
  };
  const strip = tabs(items.map(([key, label]) => [key, label]), initial, select);
  wrap.append(strip);
  for (const [key, , nodes] of items) {
    const panel = el("div", null, "tabbed-panel");
    panel.setAttribute("role", "tabpanel");
    panel.append(...nodes);
    panels.set(key, panel);
    wrap.append(panel);
  }
  select(initial);
  return {node: wrap, select, current: () => current};
}
// The page frame: mode, one-line heading, the main area and (on phones) the patient sheet.
function fail(error) {$("error").textContent = error.message || "表示できませんでした。更新して再度お試しください。"; $("error").hidden = false;}
// A same-origin JSON POST that carries the staff session's CSRF token. Resolves to {ok, unknown, status, data}; data is {} when
// the reply is not JSON. A refusal the server answered (a code, or a bare 4xx from its gate) is definite. No connection, a bare
// 5xx (a proxy in front) or an unreadable success is `unknown`: the write may have happened, so the caller must not offer a new one.
async function csrfPost(route, body, csrf) {
  let reply;
  try {
    reply = await fetch(route, {method: "POST", cache: "no-store", credentials: "same-origin", referrerPolicy: "no-referrer",
      headers: {"Content-Type": "application/json", "X-MCS-CSRF": csrf}, body: JSON.stringify(body)});
  } catch {
    return {ok: false, unknown: true, status: 0, data: {}};
  }
  const data = await reply.json().catch(() => null);
  const unknown = reply.ok ? data === null : !data?.error && reply.status >= 500;
  return {ok: reply.ok && !unknown, unknown, status: reply.status, data: data || {}};
}
// The same write channel for a non-JSON answer; the caller decides whether the body is bytes or JSON.
async function csrfPostRaw(route, body, csrf) {
  let reply;
  try {
    reply = await fetch(route, {method: "POST", cache: "no-store", credentials: "same-origin", referrerPolicy: "no-referrer",
      headers: {"Content-Type": "application/json", "X-MCS-CSRF": csrf}, body: JSON.stringify(body)});
  } catch {
    return {ok: false, unknown: true, status: 0, reply: null};
  }
  return {ok: reply.ok, unknown: false, status: reply.status, reply};
}

// Runs step(attempt) now and again every `interval` ms until a step returns true. A step ends its own polling (a result, or running out of attempts).
function pollUntil(step, interval = 4000, attempt = 0) {
  Promise.resolve(step(attempt)).then(done => {if (!done) setTimeout(() => pollUntil(step, interval, attempt + 1), interval);});
}
