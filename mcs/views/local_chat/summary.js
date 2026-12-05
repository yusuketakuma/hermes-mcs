"use strict";
// まとめ配信: the stored periodic summaries. A rail lists the slots by day; the pane shows the picked slot with count tiles
// that filter it and a switch between its sections and its patients. Only the posts of patients in this staff member's
// scope are listed. Nothing is kept between visits. Needs app.js and homecare.js.
const SUMMARY_TONES = {pharmacy: "info", own: "planned", admission: "warn", eol: "", unsummarized: "muted"};
const summaryDay = ts => fmt(ts, {year: "numeric", month: "numeric", day: "numeric"});
const summaryClock = ts => fmt(ts, {hour: "2-digit", minute: "2-digit"});
// A time on the same JST day as `base` is shown without its date.
const summaryWhen = (ts, base) => ts != null && summaryDay(ts) === summaryDay(base) ? summaryClock(ts) : postTime(ts);
const summarySlot = record => Date.parse(record.slot) / 1000;
function summaryDayLabel(ts) {
  const now = Date.now() / 1000, label = fmt(ts, {month: "numeric", day: "numeric", weekday: "short"});
  const near = summaryDay(ts) === summaryDay(now) ? "今日" : summaryDay(ts) === summaryDay(now - 86400) ? "昨日" : "";
  return near ? `${near}　${label}` : label;
}
function summaryOpen(entry) {
  const who = el("button", entry.name || `患者 ${entry.project_id}`, "text-button summary-who"); who.type = "button";
  who.title = "この患者の投稿を開く"; who.onclick = () => openMcs(entry.project_id).catch(fail);
  return who;
}
// One post: its time, then `lead` (the patient under a section, the section under a patient), then the summary.
function summaryRow(entry, section, base, lead) {
  const row = el("li", null, "summary-row");
  const text = entry.summary ? el("span", entry.summary, "summary-text")
    : el("span", section.key === "unsummarized" ? "要約はまだありません（本文を確認してください）" : "要約なし（本文を確認してください）", "summary-text summary-none");
  row.append(el("time", summaryWhen(entry.posted_at, base), "summary-time"), lead, text);
  return row;
}
function summaryGroup(title, count, rows, key, actions = []) {
  const list = el("ul", null, "summary-rows"); list.append(...rows);
  const box = card(title, [list], {wide: true, actions: [...actions, chip(`${count}件`, SUMMARY_TONES[key] || "")]});
  box.className += " summary-group"; box.dataset.section = key;
  return box;
}
function summarySections(sections, base) {
  return sections.map(section => summaryGroup(`${section.icon} ${section.title}`, section.entries.length,
    section.entries.map(entry => summaryRow(entry, section, base, summaryOpen(entry))), section.key));
}
// The same posts gathered by patient, in the order the sections first name each patient.
function summaryPatients(sections, base) {
  const groups = new Map();
  for (const section of sections) for (const entry of section.entries) {
    if (!groups.has(entry.project_id)) groups.set(entry.project_id, []);
    groups.get(entry.project_id).push({entry, section});
  }
  return [...groups.values()].map(found => {
    const first = found[0].entry;
    const open = el("button", "投稿を開く", "text-button"); open.type = "button"; open.onclick = () => openMcs(first.project_id).catch(fail);
    return summaryGroup(first.name || `患者 ${first.project_id}`, found.length, found.map(({entry, section}) =>
      summaryRow(entry, section, base, chip(`${section.icon} ${section.short}`, SUMMARY_TONES[section.key] || ""))), "patient", [open]);
  });
}
// A count tile. With `onPick` it is a filter button whose pressed state says whether it narrows the list.
function summaryTile(label, count, {tone = "", pressed = false, onPick = null, key = ""} = {}) {
  const tile = el(onPick ? "button" : "div", null, ["summary-tile", tone && `summary-tile-${tone}`].filter(Boolean).join(" "));
  if (onPick) {tile.type = "button"; tile.dataset.tile = key; tile.setAttribute("aria-pressed", String(pressed)); tile.onclick = onPick;}
  tile.append(el("span", label, "summary-tile-label"), el("b", String(count)));
  return tile;
}
function summaryNotes(record) {
  return [
    record.outside_scope && `閲覧範囲外の患者の投稿が${record.outside_scope}件あります（ここには表示していません）。`,
    record.other && `薬局に関係しない投稿は${record.other}件でした。`,
    record.attachment_only && `添付だけの投稿は${record.attachment_only}件ありました（添付の中身は読んでいません）。`,
    record.unfetched && `本文をまだ取得できていない投稿が${record.unfetched}件あります（内容は確認できていません）。`,
    record.skipped && `前回のまとめから24時間以上あいたため、それより前の${record.skipped}件は対象にしていません。`,
    record.upcoming && `${summaryClock(record.until)}以降の投稿は、次回（${postTime(Date.parse(record.upcoming) / 1000)}）のまとめで確認します。`,
  ].filter(Boolean).map(text => el("p", text, "hc-quiet"));
}
// The picked slot. `view` is {filter, by}: the section the tiles narrow to (or null) and "section" | "patient".
// A control that redraws names itself by selector, so the keyboard focus stays on its new copy.
function summaryPane(record, view, latest, redraw) {
  const slot = summarySlot(record), base = record.until ?? slot, nodes = [];
  const narrow = (key, tile = key || "all") => {view.filter = key; redraw(`[data-tile="${tile}"]`);};
  if (!record.sections.some(section => section.key === view.filter)) view.filter = null;
  const head = el("div", null, "summary-head"), title = el("h2", `${summaryClock(slot)} のまとめ`);
  head.append(title, el("span", `${postTime(record.since)}〜${summaryWhen(record.until, record.since)} に届いた投稿`, "summary-period"));
  if (latest) head.append(chip("最新", "info"));
  nodes.push(head);
  const tiles = el("div", null, "summary-tiles");
  tiles.setAttribute("role", "group"); tiles.setAttribute("aria-label", "件数と絞り込み");
  tiles.append(summaryTile("新着", record.total, {key: "all", pressed: !view.filter, onPick: record.sections.length ? () => narrow(null) : null}));
  for (const section of record.sections) {
    tiles.append(summaryTile(`${section.icon} ${section.short}`, section.entries.length, {key: section.key, tone: SUMMARY_TONES[section.key],
      pressed: view.filter === section.key, onPick: () => narrow(view.filter === section.key ? null : section.key, section.key)}));
  }
  if (record.other) tiles.append(summaryTile("その他", record.other, {tone: "quiet"}));
  if (record.unfetched) tiles.append(summaryTile("本文未取得", record.unfetched, {tone: "warn"}));
  nodes.push(tiles);
  const shown = record.sections.filter(section => !view.filter || section.key === view.filter);
  if (shown.length) {
    nodes.push(tabs([["section", "区分ごと"], ["patient", "患者ごと"]], view.by, by => {view.by = by; redraw('.tab[aria-selected="true"]');}));
    const groups = el("div", null, "summary-groups");
    groups.append(...(view.by === "patient" ? summaryPatients : summarySections)(shown, base));
    nodes.push(groups);
  } else {
    nodes.push(el("p", record.total ? "この時間帯に、一覧へ載せる投稿はありませんでした。" : "この時間帯に新しい投稿はありませんでした。", "empty"));
  }
  const notes = el("div", null, "summary-notes"); notes.append(...summaryNotes(record));
  if (notes.children.length) nodes.push(notes);
  return nodes;
}
// The rail's slots: one button per slot under its day, newest first. Returns the buttons by record so the pick can be marked.
function summaryRail(rail, records, onPick) {
  const buttons = new Map();
  let day = null;
  rail.replaceChildren();
  for (const record of records) {
    const slot = summarySlot(record);
    if (summaryDay(slot) !== day) {day = summaryDay(slot); rail.append(el("h3", summaryDayLabel(slot), "summary-day"));}
    const button = el("button", null, record.total ? "summary-slot" : "summary-slot summary-slot-empty"); button.type = "button";
    button.append(el("b", summaryClock(slot)), el("span", record.total ? `${record.total}件` : "新着なし", "summary-slot-count"),
      el("span", record.sections.map(section => section.icon).join(" "), "summary-slot-marks"));
    button.onclick = () => onPick(record);
    buttons.set(record, button); rail.append(button);
  }
  return buttons;
}
async function showSummaries() {
  const current = hcScreen(); markPatient(null);
  shell.heading("まとめ配信", "決めた時刻ごとに、前回のまとめ以降の新着をまとめています");
  const rail = el("nav", null, "summary-rail"), slots = el("div", null, "summary-slots"), pane = el("section", null, "summary-pane"), layout = el("div", null, "summary-layout");
  rail.setAttribute("aria-label", "まとめの一覧");
  const more = el("button", "以前のまとめを表示", "load-more"); more.type = "button"; more.hidden = true;
  rail.append(slots, more);
  const status = el("p", "読込中…", "empty");
  layout.append(rail, pane); layout.hidden = true;
  hcMain(status, layout);
  const records = [], view = {filter: null, by: "section"};
  let cursor = null, picked = null, buttons = new Map();
  const draw = focus => {
    pane.replaceChildren(...summaryPane(picked, view, picked === records[0], draw));
    if (focus) pane.querySelector(focus)?.focus();
  };
  function pick(record, {focus = false} = {}) {
    picked = record;
    for (const [item, button] of buttons) button.setAttribute("aria-current", String(item === record));
    if (focus) buttons.get(record).focus();
    draw();
  }
  // ↑↓ (←→ on the phone strip) move between slots without leaving the rail.
  slots.onkeydown = event => {
    const step = {ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1}[event.key];
    const next = step && records[records.indexOf(picked) + step];
    if (next) {event.preventDefault(); pick(next, {focus: true});}
  };
  async function load() {
    // A disabled button gives up the keyboard focus, so whether it held it is read first.
    const held = document.activeElement === more;
    more.disabled = true;
    let data;
    try {data = await api("summaries", {cursor});} catch (error) {
      if (!current()) return;
      status.hidden = false; status.textContent = "まとめを読み込めませんでした。「更新」で読み直してください。"; fail(error);
      return;
    }
    if (!current()) return;
    records.push(...data.items);
    cursor = data.next_cursor;
    more.hidden = !cursor; more.disabled = false;
    buttons = summaryRail(slots, records, pick);
    // The focus returns to the button, or to the first slot it added when the last page hides it.
    if (held) (cursor ? more : buttons.get(data.items[0] || picked))?.focus();
    layout.hidden = !records.length; status.hidden = records.length > 0;
    status.textContent = "まだまとめはありません。設定した時刻になると、ここに表示します。";
    if (records.length) pick(picked || records[0]);
  }
  more.onclick = load;
  await load();
}
hcScreens.register("summary", {label: "まとめ配信", order: 45, show: () => showSummaries(), available: () => Boolean(hc.summary), listKind: "none"});
