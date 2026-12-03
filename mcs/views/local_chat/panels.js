"use strict";
// Patient views: section tabs, panels, the side status rail, search and the registered-data views.
async function loadSections() {
  try {
    const data = await api("sections");
    state.sections = [["", "タイムライン"], ...data.items.map(item => [item.key, item.label]), ["registered", "MCS登録データ"]];
    viewTabs();
  } catch (error) {fail(error);}
}
function showView(key) {state.panel = key; state.panelPage = 0; closeDetail(); loadMain();}
function viewTabs() {
  const strip = tabs(state.sections, state.panel, showView), hadFocus = $("view-tabs").contains(document.activeElement);
  $("view-tabs").replaceChildren(strip);
  // The row scrolls sideways; a vertical wheel scrolls it too, and fades mark the sides with hidden tabs.
  strip.onscroll = tabFades;
  strip.onwheel = event => {
    if (Math.abs(event.deltaY) <= Math.abs(event.deltaX) || strip.scrollWidth <= strip.clientWidth) return;
    strip.scrollLeft += event.deltaY; event.preventDefault();
  };
  // The chosen tab is scrolled into the row (never the page) and keeps keyboard focus across the rebuild.
  const selected = strip.children[state.sections.findIndex(([key]) => key === state.panel)];
  if (selected) revealTab(strip, selected);
  tabFades();
  if (hadFocus) selected?.focus({preventScroll: true});
}
const tabFadeWidth = 40;
function revealTab(strip, tab) {
  const start = tab.offsetLeft - tabFadeWidth, end = tab.offsetLeft + tab.offsetWidth + tabFadeWidth - strip.clientWidth;
  if (strip.scrollLeft > start) strip.scrollLeft = Math.max(0, start);
  else if (strip.scrollLeft < end) strip.scrollLeft = end;
}
function tabFades() {
  const box = $("view-tabs"), strip = box.firstElementChild;
  const hidden = strip ? strip.scrollWidth - strip.clientWidth : 0;
  box.classList.toggle("fade-start", hidden > 1 && strip.scrollLeft > 1);
  box.classList.toggle("fade-end", hidden > 1 && strip.scrollLeft < hidden - 1);
}
// Width changes (window, rail, returning to the MCS screens) change which tabs are hidden.
if (globalThis.ResizeObserver) new ResizeObserver(tabFades).observe($("view-tabs"));
function loadMain() {
  // A chosen tab wins; without one, a post search shows its results instead of the timeline.
  const timeline = !state.panel && !state.query;
  viewTabs();
  for (const id of ["older", "timeline", "timeline-status"]) if (!timeline) $(id).hidden = true;
  $("panel-view").hidden = timeline;
  if (timeline) {$("timeline").hidden = false; loadTimeline();}
  else if (state.panel === "registered") loadRegistered();
  else if (state.panel) loadPanel();
  else loadSearch();
}
function renderPanel(view, onPage) {
  const box = el("div", null, "panel");
  box.append(el("h2", view.title || ""));
  for (const line of view.head || []) box.append(el("p", line, "panel-head"));
  if (view.body != null) for (const line of view.body.split("\n")) box.append(el("p", line, line.startsWith("■") ? "panel-group" : "panel-line"));
  let group;
  for (const item of view.items || []) {
    if (item.group && item.group !== group) {group = item.group; box.append(el("h3", group, "panel-group-head"));}
    box.append(panelItem(item));
  }
  if (!view.items?.length && view.body == null) box.append(el("p", view.empty || "表示できる記録はありません。", "empty"));
  if (view.more) box.append(el("p", `他${view.more}件`, "panel-head"));
  for (const note of view.notes || []) box.append(el("p", note, "state-note"));
  if (onPage && view.pages > 1) {
    const pager = el("div", null, "panel-pager");
    if (view.page > 0) {const back = el("button", "前のページ", "text-button"); back.onclick = () => onPage(view.page - 1); pager.append(back);}
    pager.append(el("span", `${view.page + 1} / ${view.pages}`));
    if (view.page + 1 < view.pages) {const next = el("button", "次のページ", "text-button"); next.onclick = () => onPage(view.page + 1); pager.append(next);}
    box.append(pager);
  }
  return box;
}
function panelItem(item) {
  const row = el("div", null, "panel-item");
  if (item.quotes?.length) for (const quote of item.quotes) row.append(el("blockquote", quote));
  else row.append(el("p", item.text || ""));
  if (!item.source && !item.message_id) return row;
  const meta = el("div", null, "panel-item-meta");
  if (item.source) meta.append(el("small", item.source));
  if (item.message_id) meta.append(openPostButton(item.message_id));
  row.append(meta);
  return row;
}
function openPostButton(message) {
  // A navigation has its own token: the open detail (and its buttons) stays live until the post has
  // loaded and openDetail replaces it. A close, another patient or a newer navigation drops the answer.
  const open = el("button", "投稿を開く", "text-button"), project = state.project;
  open.onclick = async () => {
    const nav = ++state.navRequest, detail = state.detailRequest;
    const current = () => nav === state.navRequest && detail === state.detailRequest && project === state.project;
    try {const source = await api("evidence", {project, message}); if (current()) openDetail(source.message);}
    catch (error) {if (current()) fail(error);}
  };
  return open;
}
// いまの状況: open signals and reply checks beside the timeline, only while the wide right column shows.
const sideViews = [["signals", "未解消のシグナル"], ["replies", "連絡・返答の確認"]], sideLimit = 5;
const wideRail = globalThis.matchMedia?.("(min-width: 1200px)");
function loadSideStatus() {
  const request = ++state.sideRequest, project = state.project, rail = $("side-status");
  if (!project || (wideRail && !wideRail.matches)) {state.sideProject = null; rail.replaceChildren(); return Promise.resolve();}
  state.sideProject = project;
  const cards = sideViews.map(([key, title]) => sideCard(key, title, request, project));
  rail.replaceChildren(el("h2", "いまの状況"), ...cards.map(([box]) => box));
  return Promise.all(cards.map(([, loaded]) => loaded));
}
function sideCard(key, title, request, project) {
  const all = el("button", "すべて見る", "text-button"), body = el("div", null, "side-body");
  all.onclick = () => showView(key);
  body.append(el("p", "読込中…", "side-note"));
  const current = () => request === state.sideRequest && project === state.project;
  const loaded = api("panel", {project, section: key}).then(data => {
    if (!current()) return;
    const view = data.panel, items = view.items || [];
    // Each item keeps its kind (the signal type or reply group) as a small heading.
    let group;
    body.replaceChildren();
    for (const item of items.slice(0, sideLimit)) {
      if (item.group && item.group !== group) {group = item.group; body.append(el("h4", group, "side-group"));}
      body.append(panelItem(item));
    }
    if (!items.length) body.append(el("p", view.empty || "表示できる記録はありません。", "side-note"));
    if (items.length > sideLimit || view.more || view.pages > 1) body.append(el("p", "続きは「すべて見る」で表示します。", "side-note"));
    for (const note of view.notes || []) body.append(el("p", note, "state-note"));
  }, () => {if (current()) body.replaceChildren(el("p", "取得できませんでした。「すべて見る」か「更新」で読み直してください。", "state-note"));});
  return [card(title, [body], {actions: [all]}), loaded];
}
wideRail?.addEventListener?.("change", () => {if (wideRail.matches && state.project && state.sideProject !== state.project) loadSideStatus();});
async function loadPanel() {
  if (!state.project) return;
  const request = ++state.mainRequest, project = state.project, section = state.panel;
  $("error").hidden = true;
  $("panel-view").replaceChildren(el("p", "読込中…", "empty"));
  try {
    const data = await api("panel", {project, section, page: state.panelPage || null});
    if (request !== state.mainRequest) return;
    $("panel-view").replaceChildren(renderPanel(data.panel, page => {state.panelPage = page; loadPanel();}));
    scroller().scrollTop = 0;
  } catch (error) {if (request === state.mainRequest) {$("panel-view").replaceChildren(el("p", "表示できませんでした。", "empty")); fail(error);}}
}
async function loadSearch(more = false) {
  // Stored posts and attachment OCR text, with what was not searched; 「続きを検索」 pages on.
  // A search with no hit says only that nothing was found in what was searched, never that no record exists.
  if (!state.project) return;
  const request = ++state.mainRequest, project = state.project, query = state.query, view = $("panel-view");
  $("error").hidden = true;
  if (!more) {state.search = null; view.replaceChildren(el("p", "検索中…", "empty"));}
  const button = state.search?.more;
  if (button) button.disabled = true;
  try {
    const [data, senders] = await Promise.all([api("sources", {project, q: query, cursor: more ? state.search.cursor : null}), more ? null : senderMatches(project, query)]);
    if (request !== state.mainRequest) return;
    if (!more) {
      const box = el("div", null, "panel search-results"), list = el("div", null, "search-list"), empty = el("p", null, "empty"), notes = el("div"), next = el("button", "続きを検索", "load-more");
      next.onclick = () => loadSearch(true);
      box.append(el("h2", data.title || `「${query}」の検索結果`), ...(data.head || []).map(line => el("p", line, "panel-head")), list, empty, next, notes);
      if (senders) box.append(senders);
      state.search = {list, empty, notes, more: next, ranges: []};
      view.replaceChildren(box); scroller().scrollTop = 0;
    }
    const {list, empty, notes, more: next, ranges} = state.search;
    for (const item of data.items) list.append(searchItem(item));
    empty.textContent = list.children.length ? "" : data.next_cursor ? "ここまでに検索した範囲では見つかりませんでした。「続きを検索」で残りを検索できます。"
      : `${data.empty || "検索した範囲では見つかりませんでした。"}${data.state === "searched" ? "見つからないことは、記録がないことを意味しません。" : ""}`;
    empty.hidden = !empty.textContent;
    ranges.push({notes: data.notes || [], skipped: data.skipped ?? null});
    notes.replaceChildren(...searchNotes(ranges));
    if (data.state === "searched" && data.range_complete === false && !data.next_cursor) notes.append(el("p", "検索した範囲は記録の一部です。", "state-note"));
    state.search.cursor = data.next_cursor; next.hidden = !data.next_cursor;
  } catch (error) {
    if (request !== state.mainRequest) return;
    if (!more) view.replaceChildren(el("p", "検索できませんでした。", "empty"));
    fail(error);
  } finally {if (button && request === state.mainRequest) button.disabled = false;}
}
const skippedKinds = [["ocr_pending", "OCR未完了"], ["body_unavailable", "本文未取得"], ["unclassified", "未分類"]];
// The server's own note that a range is left; it is true only for the latest range.
const unsearchedNote = /まだ調べていない範囲/;
function searchNotes(ranges) {
  // What was not searched, over every range searched so far: a running total where the server reports it,
  // the latest range's notes, and earlier ranges' notes that the latest one does not repeat.
  // A count the server did not report (null: that source was not examined) is never read as 0: each kind sums the
  // ranges that reported it, says when some did not, and is left out when none did.
  const lines = [];
  const parts = skippedKinds.flatMap(([key, label]) => {
    const values = ranges.map(range => range.skipped?.[key]).filter(value => typeof value === "number");
    return values.length ? [`${label} ${values.reduce((sum, value) => sum + value, 0)}件${values.length < ranges.length ? "（件数の報告がない範囲を除く）" : ""}`] : [];
  });
  if (parts.length) lines.push(el("p", `ここまでの範囲で: ${parts.join(" / ")}`, "state-note"));
  const latest = ranges[ranges.length - 1].notes;
  lines.push(...latest.map(note => el("p", note, "state-note")));
  const earlier = [...new Set(ranges.slice(0, -1).flatMap(range => range.notes))].filter(note => !latest.includes(note) && !unsearchedNote.test(note));
  if (earlier.length) lines.push(el("p", "これまでに検索した範囲の注記:", "state-note"), ...earlier.map(note => el("p", note, "state-note search-earlier")));
  return lines;
}
async function senderMatches(project, query) {
  // Sources search covers text only: posts whose sender name contains every search word come from api/senders.
  const box = el("section", null, "sender-matches"), list = el("div"), more = el("button", "続きを表示", "load-more");
  let cursor = null;
  const page = async () => {
    const data = await api("senders", {project, q: query, cursor});
    list.append(...data.items.map(row => post(row)));
    cursor = data.next_cursor; more.hidden = !cursor;
    return data.items.length;
  };
  try {if (!await page()) return null;}
  catch (error) {return error.code === "bad_request" ? null : el("p", "投稿者名での検索はできませんでした。", "state-note");}
  more.onclick = async () => {
    const request = state.mainRequest;
    more.disabled = true;
    try {await page();} catch (error) {if (request === state.mainRequest) fail(error);} finally {more.disabled = false;}
  };
  box.append(el("h3", "投稿者名が一致する投稿"), list, more);
  return box;
}
function searchItem(item) {
  const row = el("div", null, "panel-item search-item"), meta = el("div", null, "panel-item-meta");
  meta.append(chip(item.source === "ocr" ? `添付OCR${item.page != null ? ` ${item.page}ページ` : ""}` : "本文", item.source === "ocr" ? "info" : "muted"));
  if (item.message_id != null) meta.append(openPostButton(item.message_id));
  row.append(el("p", item.text), meta);
  return row;
}
async function loadRegistered() {
  if (!state.project) return;
  const request = ++state.mainRequest, project = state.project;
  $("error").hidden = true;
  $("panel-view").replaceChildren(el("p", "読込中…", "empty"));
  try {
    const data = await api("registered", {project});
    if (request !== state.mainRequest) return;
    $("panel-view").replaceChildren(renderRegistered(data));
    scroller().scrollTop = 0;
  } catch (error) {if (request === state.mainRequest) {$("panel-view").replaceChildren(el("p", "MCS登録データを取得できませんでした。", "empty")); fail(error);}}
}
const registeredTones = {complete: "muted", empty: "muted", unknown: "warn", failed: "warn", stale: "warn"};
function renderRegistered(data) {
  // MCS registered data is its own record, apart from chat: every dataset says whether it was obtained.
  const box = el("div", null, "panel registered");
  box.append(el("h2", "MCS登録データ"), el("p", "MCS の患者情報に登録されたデータです。チャットの投稿とは別の記録です。", "panel-head"));
  if (data.collection_enabled === false && data.collection_reason === "config_missing") box.append(el("p", "設定ファイルがないため、登録データは収集していません。表示は以前に取得した記録だけです。", "state-note"));
  else if (data.collection_enabled === false) box.append(el("p", "登録データの収集は設定で無効になっています。表示は以前に取得した記録だけです。", "state-note"));
  else if (data.collection_enabled !== true) box.append(el("p", "登録データの収集の設定を読み取れません。表示は取得済みの記録だけです。", "state-note"));
  if (data.state === "unavailable") {box.append(el("p", "このスナップショットは古い形式のため、登録データを読み取れません。", "state-note")); return box;}
  if (data.state === "not_linked" || !data.datasets?.length) {
    box.append(el("p", "この患者の登録データは取得していません（MCS の医療記録との対応付けを確認できないか、グループのルームです）。", "state-note"));
    return box;
  }
  const cards = el("div", null, "cards");
  // Observation items whose values were never fetched are one table of 未取得 rows, not a card each.
  const unfetched = data.datasets.filter(dataset => dataset.dataset === "observation_values" && dataset.state === "unknown" && !dataset.rows?.length && dataset.item);
  for (const dataset of data.datasets) if (!unfetched.includes(dataset)) cards.append(registeredCard(dataset));
  if (unfetched.length) cards.append(unfetchedValues(unfetched));
  box.append(cards);
  return box;
}
const referenceParts = {scalar: "", max: "最高", min: "最低", left: "左", right: "右"};
function referenceText(reference = {}) {
  const parts = [];
  for (const [component, label] of Object.entries(referenceParts)) {
    const upper = reference[`upper_reference_limit_${component}`], lower = reference[`lower_reference_limit_${component}`];
    if (upper == null && lower == null) continue;
    parts.push(`${label}${lower ?? ""}〜${upper ?? ""}`);
  }
  return parts.join(" ");
}
const registeredReasons = {
  schema_error: "応答の形式を読み取れませんでした", http_error: "MCS がエラーを返しました", forbidden: "閲覧権限がありません",
  session_expired: "ログインの有効期限が切れていました", network_error: "通信エラー", deadline_exceeded: "時間内に終わりませんでした",
  capacity_limit: "取得件数の上限に達しました", scope_changed: "取得範囲が変わりました", fetch_error: "取得に失敗しました",
  snapshot_missing: "一部のデータを取得できませんでした", page_limit: "ページ数の上限で取得を止めました",
  association_unverified: "MCS の医療記録との対応付けを確認できません", cached_session_required: "ログイン情報がないため取得していません",
  definition_mapping_changed: "検査項目の定義が変わりました", run_lock_busy: "別の取得処理が実行中でした", restore_in_progress: "復元処理の実行中でした",
};
function unfetchedValues(datasets) {
  const box = card(`観測値（${acquisitionLabel("not_fetched")}の項目）`, [], {wide: true, actions: [chip(`${acquisitionLabel("not_fetched")} ${datasets.length}項目`, "warn")]});
  box.append(el("p", "観測項目の一覧にありますが、値をまだ取得していません。", "panel-head"));
  const table = el("table", null, "rows"), thead = el("thead"), head = el("tr"), body = el("tbody");
  head.append(...["項目", "単位", "基準", "値"].map(title => el("th", title))); thead.append(head);
  for (const {item} of datasets) {const tr = el("tr"); tr.append(el("td", item.name || "項目名未記録"), el("td", item.unit || ""), el("td", referenceText(item.reference)), el("td", acquisitionLabel("not_fetched"))); body.append(tr);}
  table.append(thead, body);
  const wrap = el("div", null, "table-wrap"); wrap.append(table); box.append(wrap);
  return box;
}
const registeredDate = value => typeof value === "number" ? postTime(value) : value || "日付未記録";
function registeredCard(dataset) {
  const actions = [chip(dataset.state_label || "未確認", registeredTones[dataset.state] || "warn"), ...(dataset.historical ? [chip("過去の記録", "muted")] : [])];
  const box = card(dataset.label, [], {wide: true, actions});
  const meta = [dataset.last_complete_at != null && `最終取得 ${postTime(dataset.last_complete_at)}`,
    dataset.attempted_at != null && dataset.attempted_at !== dataset.last_complete_at && `最終試行 ${postTime(dataset.attempted_at)}`,
    dataset.reason && `理由: ${registeredReasons[dataset.reason] || "理由を判別できません"}`].filter(Boolean);
  if (meta.length) box.append(el("p", meta.join(" · "), "panel-head"));
  if (dataset.item) box.append(el("p", [dataset.item.name || "項目名未記録", dataset.item.unit && `単位 ${dataset.item.unit}`, referenceText(dataset.item.reference) && `基準 ${referenceText(dataset.item.reference)}`].filter(Boolean).join(" · ")));
  const rows = dataset.rows || [];
  const columns = {
    medication_periods: [["開始", row => row.begin_date || "未記録"], ["終了", row => row.end_date || "未記録"], ["薬剤", row => (row.medicines || []).filter(Boolean).join("、") || "薬剤名未記録"]],
    observation_items: [["項目", row => row.name || "未記録"], ["単位", row => row.unit || ""], ["基準", row => referenceText(row.reference)]],
    observation_values: [["日時", row => registeredDate(row.issued_at)], ...["scalar", "max", "min", "left", "right"]
      .filter(key => rows.some(row => row[key] != null)).map(key => [referenceParts[key] || "値", row => row[key] ?? ""])],
  }[dataset.dataset];
  if (rows.length && columns) {
    const table = el("table", null, "rows"), head = el("tr"), body = el("tbody"), thead = el("thead");
    head.append(...columns.map(([title]) => el("th", title)));
    thead.append(head);
    for (const row of rows) {const tr = el("tr"); tr.append(...columns.map(([, value]) => el("td", String(value(row))))); body.append(tr);}
    table.append(thead, body);
    const wrap = el("div", null, "table-wrap"); wrap.append(table); box.append(wrap);
  } else if (!rows.length && dataset.state !== "empty") box.append(el("p", `行を表示できません（${dataset.state_label || "状態不明"}）。`, "state-note"));
  if (dataset.rows_total > rows.length) box.append(el("p", `他${dataset.rows_total - rows.length}件（先頭 ${rows.length} 件を表示）`, "panel-head"));
  return box;
}
async function showMeds(target, message, request, page = 0) {
  // Only the latest press for this panel may draw, whichever response arrives last.
  const token = target.medsToken = (target.medsToken || 0) + 1;
  const current = () => request === state.detailRequest && token === target.medsToken;
  target.replaceChildren(el("p", "薬剤を読込中…", "empty"));
  try {
    const data = await api("panel", {project: state.project, section: "meds", message, page});
    if (current()) target.replaceChildren(renderPanel(data.panel, next => showMeds(target, message, request, next)));
  } catch (error) {if (current()) {target.replaceChildren(); fail(error);}}
}
$("patient-form").onsubmit = event => {event.preventDefault(); (state.onSearch || loadPatients)();};
$("more-patients").onclick = () => loadPatients(true);
$("patients-toggle").onclick = () => shell.openList(!document.body.classList.contains("list-open"));
$("close-list").onclick = () => shell.openList(false);
