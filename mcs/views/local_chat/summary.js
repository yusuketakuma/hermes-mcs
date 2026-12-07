"use strict";
// まとめ配信: the stored periodic summaries. A rail lists the slots by day; the pane shows the picked slot as one dense list.
// Every post carries the icon badge of the place it is reported under. One row of count badges names the icons and narrows
// the list, and a switch beside the title orders it by patient. Only the posts of patients in this staff member's scope are listed. Nothing is
// kept between visits. Needs app.js and homecare.js.
const SUMMARY_TONES = {med_change: "planned", adherence: "done", pharmacy: "info", own: "", admission: "warn", discharge: "warn", eol: "", unsummarized: "muted"};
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
  const name = entry.name || `患者 ${entry.project_id}`, who = el("button", name, "text-button summary-who"); who.type = "button";
  // a long name is cut to its column, so the tooltip carries it whole
  who.title = `${name}（この患者の投稿を開く）`; who.onclick = () => openMcs(entry.project_id).catch(fail);
  return who;
}
// A section's icon as a badge: the icon alone is shown, and the section's full name is its tooltip and its spoken name.
function summaryBadge(section) {
  const badge = chip(section.icon, SUMMARY_TONES[section.key] || "");
  badge.className += " summary-badge"; badge.title = section.title;
  badge.setAttribute("role", "img"); badge.setAttribute("aria-label", section.title);
  return badge;
}
// One post on one line: its section's badge, its time, the patient, the summary.
function summaryRow(entry, section, base) {
  const row = el("li", null, "summary-row"); row.dataset.section = section.key;
  const text = entry.summary ? el("span", entry.summary, "summary-text")
    : el("span", section.key === "unsummarized" ? "要約はまだありません（本文を確認してください）" : "要約なし（本文を確認してください）", "summary-text summary-none");
  row.append(summaryBadge(section), el("time", summaryWhen(entry.posted_at, base), "summary-time"), summaryOpen(entry), text);
  return row;
}
// The posts as one list, in the sections' order or — `by` "patient" — patient by patient in the order the sections first
// name each one. A thin rule marks where the section or the patient changes.
function summaryList(sections, base, by) {
  let posts = sections.flatMap(section => section.entries.map(entry => ({entry, section})));
  if (by === "patient") {
    const order = new Map();
    for (const {entry} of posts) if (!order.has(entry.project_id)) order.set(entry.project_id, order.size);
    posts = posts.sort((a, b) => order.get(a.entry.project_id) - order.get(b.entry.project_id) || a.entry.posted_at - b.entry.posted_at);
  }
  const list = el("ul", null, "summary-rows");
  let last = null;
  for (const {entry, section} of posts) {
    const group = by === "patient" ? entry.project_id : section.key, row = summaryRow(entry, section, base);
    if (last !== null && group !== last) row.className += " summary-row-break";
    last = group; list.append(row);
  }
  return list;
}
// A count badge: icon, short name, count. With `onPick` it is a filter button whose pressed state says whether it narrows
// the list. The spoken name is the full one, since a narrow screen shows only the icon and the count.
function summaryCount(label, count, {icon = "", tone = "", title = label, pressed = false, onPick = null, key = ""} = {}) {
  const badge = el(onPick ? "button" : "span", null, ["chip", tone && `chip-${tone}`, "summary-count"].filter(Boolean).join(" "));
  if (onPick) {badge.type = "button"; badge.dataset.tile = key; badge.setAttribute("aria-pressed", String(pressed)); badge.onclick = onPick;}
  else badge.setAttribute("role", "img");
  badge.title = title; badge.setAttribute("aria-label", `${title} ${count}件`);
  if (icon) badge.append(el("span", icon, "summary-count-icon"));
  badge.append(el("span", label, "summary-count-label"), el("b", String(count)));
  return badge;
}
// What the list leaves out, on one line. What was not read is said so, never left out.
function summaryNotes(record) {
  return [
    record.outside_scope && `閲覧範囲外の患者 ${record.outside_scope}件（表示していません）`,
    record.attachment_only && `添付のみ ${record.attachment_only}件（中身は未読）`,
    record.unfetched && `本文未取得 ${record.unfetched}件（内容は未確認）`,
    record.skipped && `24時間より前の${record.skipped}件は対象外`,
    record.upcoming && `${summaryClock(record.until)}以降は次回（${postTime(Date.parse(record.upcoming) / 1000)}）`,
  ].filter(Boolean).join(" ／ ");
}
// The picked slot. `view` is {filter, by}: the section the count badges narrow to (or null) and "section" | "patient".
// A control that redraws names itself by selector, so the keyboard focus stays on its new copy.
function summaryPane(record, view, latest, redraw) {
  const slot = summarySlot(record), base = record.until ?? slot, nodes = [];
  const narrow = (key, tile = key || "all") => {view.filter = key; redraw(`[data-tile="${tile}"]`);};
  if (!record.sections.some(section => section.key === view.filter)) view.filter = null;
  const head = el("div", null, "summary-head"), title = el("h2", `${summaryClock(slot)} のまとめ`);
  head.append(title, el("span", `${postTime(record.since)}〜${summaryWhen(record.until, record.since)} に届いた投稿`, "summary-period"));
  if (latest) head.append(chip("最新", "info"));
  nodes.push(head);
  const shown = record.sections.filter(section => !view.filter || section.key === view.filter);
  if (shown.length) head.append(tabs([["section", "区分ごと"], ["patient", "患者ごと"]], view.by, by => {view.by = by; redraw('.tab[aria-selected="true"]');}));
  const counts = el("div", null, "summary-counts");
  counts.setAttribute("role", "group"); counts.setAttribute("aria-label", "件数と絞り込み");
  counts.append(summaryCount("新着", record.total, {key: "all", pressed: !view.filter, onPick: record.sections.length ? () => narrow(null) : null}));
  for (const section of record.sections) {
    counts.append(summaryCount(section.short, section.entries.length, {icon: section.icon, key: section.key, tone: SUMMARY_TONES[section.key], title: section.title,
      pressed: view.filter === section.key, onPick: () => narrow(view.filter === section.key ? null : section.key, section.key)}));
  }
  if (record.other) counts.append(summaryCount("その他", record.other, {tone: "muted", title: "薬局に関係しない投稿（一覧には載せていません）"}));
  if (record.unfetched) counts.append(summaryCount("本文未取得", record.unfetched, {tone: "warn", title: "本文をまだ取得できていない投稿（内容は確認できていません）"}));
  nodes.push(counts);
  nodes.push(shown.length ? summaryList(shown, base, view.by)
    : el("p", record.total ? "この時間帯に、一覧へ載せる投稿はありませんでした。" : "この時間帯に記録された新しい投稿はありません。", "empty"));
  const notes = summaryNotes(record);
  if (notes) nodes.push(el("p", notes, "hc-quiet summary-notes"));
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
    button.append(el("b", summaryClock(slot)), el("span", record.total ? `${record.total}件` : "新着の記録なし", "summary-slot-count"),
      el("span", record.sections.map(section => section.icon).join(""), "summary-slot-marks"));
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
  // ↑↓ (←→ on the phone strip) move between slots without leaving the rail: from the slot that holds the focus, which Tab
  // can move away from the picked one.
  slots.onkeydown = event => {
    const step = {ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1}[event.key];
    const focused = records.findIndex(record => buttons.get(record) === event.target);
    const next = step && records[(focused >= 0 ? focused : records.indexOf(picked)) + step];
    if (next) {event.preventDefault(); pick(next, {focus: true});}
  };
  async function load() {
    // A disabled button gives up the keyboard focus, so whether it held it is read first.
    const held = document.activeElement === more;
    more.disabled = true;
    let data;
    const query = {cursor};
    if (hc.enabled && hc.scope !== "all") {
      query.scope = hc.scope;
      if (hc.actor != null) query.actor = hc.actor;
    }
    try {data = await api("summaries", query);} catch (error) {
      if (!current()) return;
      status.hidden = false; status.textContent = "まとめを読み込めませんでした。「更新」で読み直してください。"; fail(error);
      // the slots shown so far stay, and the same page can be asked for again
      more.disabled = false;
      if (held) more.focus();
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
