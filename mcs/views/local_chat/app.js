"use strict";
// App shell: state, page frame, patient list and selection, the timeline and the post detail. Needs ui_kit.js; init runs in boot.js.
const state = {startupHash: globalThis.location?.hash || "", patients: [], patientPage: {q: "", cursor: null}, patientListError: "", project: null, lastProject: null, sections: [["", "タイムライン"]], cursor: null, query: "", panel: "", panelPage: 0, generation: null, mainRequest: 0, detailRequest: 0, navRequest: 0, patientRequest: 0, contextRequest: 0, sideRequest: 0, sideProject: null, countRequest: 0, countBox: null, openPatient: null, listOpener: null, detailOpener: null, onSelect: null, onSearch: null};
const subjectLabels = {patient: "本人", family: "家族", other: "他者", unspecified: "対象未確認"};
const followupKindFallback = {urgent: "緊急", request: "依頼", unanswered: "返信記録なし", silence: "沈黙", unusual: "いつもと違う", handoff: "伝達の確認", unknown_resident: "入居者不明", rx_deadline: "処方の期限", acceptance: "受け入れ待ち", work: "作業"};
function followupKindLabel(kind) {
  return (typeof hc === "undefined" ? null : hc.vocabulary)?.followup_kinds?.[kind] || followupKindFallback[kind] || kind;
}
const acquisitionFallback = {not_fetched: "未取得", fetch_failed: "取得失敗", pending: "判定中"};
function acquisitionLabel(state) {
  return (typeof hc === "undefined" ? null : hc.vocabulary)?.acquisition_states?.[state] || acquisitionFallback[state] || state;
}
const shell = {
  setMode(mode, view = "") {document.body.dataset.mode = mode; document.body.dataset.view = view;},
  heading(title, meta = "", chips = [], actions = []) {
    $("patient-name").textContent = title; $("patient-meta").textContent = meta;
    $("patient-chips").replaceChildren(...chips); $("heading-actions").replaceChildren(...actions);
  },
  main(...nodes) {
    // A screen that takes the main area ends any timeline load still on its way.
    ++state.mainRequest;
    for (const id of ["older", "timeline", "timeline-status"]) $(id).hidden = true;
    $("panel-view").hidden = false; $("panel-view").replaceChildren(...nodes);
    shell.openList(false);
  },
  openList(open = true) {
    // The phone sheet is modal: the page behind is inert, focus moves into the sheet and back to the opener.
    const wasOpen = document.body.classList.contains("list-open");
    if (open === wasOpen) return;
    if (open) state.listOpener = document.activeElement;
    document.body.classList.toggle("list-open", open);
    $("patients-toggle").setAttribute("aria-expanded", String(open));
    $("workspace").inert = open;
    if (open) $("patient-search").focus();
    else if ($("sidebar").contains(document.activeElement) || !document.activeElement || document.activeElement === document.body) restoreFocus(state.listOpener, $("patients-toggle"));
  },
};
function restoreFocus(opener, fallback) {(opener?.isConnected && !opener.hidden ? opener : fallback)?.focus({preventScroll: true});}
// The element that scrolls the main column: the column itself, or the page on phones where the page scrolls.
function scroller() {
  const panel = $("timeline-panel"), style = globalThis.getComputedStyle?.(panel);
  return !style || /auto|scroll/.test(style.overflowY) ? panel : document.scrollingElement || document.documentElement;
}
async function api(kind, values = {}) {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(values)) if (value != null && value !== "") params.set(key, value);
  // Browser errors (offline, a stopped server, a non-JSON reply) are worded for the reader, not passed through.
  let reply, data;
  try {reply = await fetch(`api/${kind}?${params}`, {cache: "no-store", credentials: "same-origin", referrerPolicy: "no-referrer"});}
  catch {throw new Error("ローカルのサーバーに接続できませんでした。サーバーが動いているか確かめて「更新」してください。");}
  try {data = await reply.json();}
  catch {throw new Error("サーバーの応答を読み取れませんでした。「更新」で読み直してください。");}
  if (!reply.ok) throw Object.assign(new Error(errorTexts[data.error] || "データを表示できません。公開スナップショットと閲覧範囲を確認してください。"), {code: data.error});
  if (!data.snapshot) return data;
  if (state.generation && data.snapshot.generation_id !== state.generation) throw new Error("スナップショットが更新されました。「更新」で読み直してください。");
  state.generation = data.snapshot.generation_id; state.snapshotAt = data.snapshot.generated_at;
  if (Array.isArray(data.warnings)) state.snapshotWarnings = data.warnings;
  snapshotNote();
  return data;
}
const errorTexts = {
  cursor_scope_or_generation_changed: "スナップショットが更新されました。「更新」で読み直してください。",
  bad_search_filter: "検索の条件を読み取れませんでした。語句を変えて検索してください。",
  search_cursor_invalid: "検索の続きの位置が使えなくなりました。もう一度検索してください。",
  search_query_empty: "検索する語句を入れてください。資料: 分類: 開始: 終了: は絞り込みの指定なので、それだけでは検索できません。",
  config_unreadable: "設定を読み取れないため表示できません。",
};
const warningLabels = {
  history_completeness_unverified: "MCS の履歴をすべて取得できたかは確認できていません。",
  snapshot_may_lag_live_state: "MCS の現在の状態より遅れている場合があります。",
};
function ageText(seconds) {
  const minutes = Math.floor(Math.max(0, seconds) / 60);
  return minutes < 1 ? "1分以内" : minutes < 60 ? `${minutes}分前` : minutes < 48 * 60 ? `${Math.floor(minutes / 60)}時間前` : `${Math.floor(minutes / 1440)}日前`;
}
// How old the data is: in the heading, and as a line under the posts with the snapshot's own warnings.
function snapshotNote() {
  if (state.snapshotAt == null) return;
  const ageSeconds = Date.now() / 1000 - state.snapshotAt;
  const at = fmt(state.snapshotAt, {year: "numeric", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit"}), age = ageText(ageSeconds);
  $("snapshot-time").textContent = `スナップショット ${at} JST · ${age}`;
  $("snapshot-time").classList.toggle("stale", ageSeconds > 30 * 60);
  const warnings = (state.snapshotWarnings || []).map(code => warningLabels[code] || `スナップショットの注意事項があります（${code}）。`);
  $("snapshot-note").textContent = [`表示は ${at} JST（${age}）時点のスナップショットです。`, ...warnings].join("");
}
globalThis.setInterval?.(snapshotNote, 60000);
// The generation probe is the only periodic read: it carries no patient data and, when the generation is unchanged,
// the server answers 304 without reading any patient's rows. A changed generation refreshes only the open snapshot-backed place.
let pendingSnapshotGeneration = null, generationCheckBusy = false;
async function generationProbe() {
  const headers = {};
  if (state.generation) headers["If-None-Match"] = `"${state.generation}"`;
  let reply;
  try {reply = await fetch("api/generation", {cache: "no-store", credentials: "same-origin", referrerPolicy: "no-referrer", headers});}
  catch {throw new Error("generation_unavailable");}
  if (reply.status === 304) return null;
  const data = await reply.json().catch(() => null);
  if (!reply.ok || !data?.generation_id) throw new Error("generation_unavailable");
  return data;
}
function dirtyInput(input) {
  if (input.type === "checkbox" || input.type === "radio") return input.checked !== input.defaultChecked;
  if (input.tagName === "select") return [...input.options].some(option => option.selected !== option.defaultSelected);
  return input.value !== input.defaultValue;
}
function markSnapshotInput(event) {
  const input = event.target;
  if (input?.matches?.("input, textarea, select")) input.dataset.snapshotDirty = "1";
}
document.addEventListener?.("input", markSnapshotInput, true);
document.addEventListener?.("change", markSnapshotInput, true);
function snapshotEditing() {
  return [...document.querySelectorAll("#panel-view input, #panel-view textarea, #panel-view select")]
    .some(input => input.dataset.snapshotDirty === "1" && dirtyInput(input));
}
async function reloadMcsSnapshotData() {
  await loadPatients();
  if (!state.project) return;
  await Promise.all([loadPatientContext(state.project), loadSideStatus(), loadCounts()]);
  loadMain();
}
async function reloadSnapshotData() {
  if (typeof hc !== "undefined" && hc.enabled) {
    if (hc.mode === "today") return showToday();
    if (hc.mode === "summary" && typeof showSummaries === "function") return showSummaries();
    if (hc.mode !== "patients" || hc.patientView !== "mcs") return;  // ledger-backed places do not change with the MCS generation
  }
  return reloadMcsSnapshotData();
}
async function checkSnapshotGeneration() {
  if (generationCheckBusy || document.hidden || !state.generation) return;
  generationCheckBusy = true;
  try {
    const latest = pendingSnapshotGeneration || await generationProbe();
    if (!latest || latest.generation_id === state.generation) return;
    if (snapshotEditing()) {
      pendingSnapshotGeneration = latest;
      $("snapshot-update").hidden = false;
      return;
    }
    const previous = state.generation;
    state.generation = latest.generation_id;
    try {
      await reloadSnapshotData();
      pendingSnapshotGeneration = null;
      state.snapshotAt = latest.generated_at;
      $("snapshot-update").hidden = true;
      snapshotNote();
    } catch (error) {
      state.generation = previous;
      pendingSnapshotGeneration = latest;
      $("snapshot-update").hidden = false;
    }
  } catch {
    // A probe failure must not replace the open data or create patient reads; the next tick tries again.
  } finally {generationCheckBusy = false;}
}
const pollSnapshotGeneration = () => {checkSnapshotGeneration();};
globalThis.setInterval?.(pollSnapshotGeneration, 60000);
document.addEventListener?.("visibilitychange", () => {if (!document.hidden) pollSnapshotGeneration();});
// The room's own heading (same names carry facility and ID; group rooms their group name).
const patientTitle = patient => patient.heading || patient.patient_name || `患者 ${patient.project_id}`;
// Facility and group names, unless the heading already carries them.
const placeNames = patient => [patient.station_name, patient.group_name].filter(name => name && !patientTitle(patient).includes(name));
function signalBadge(signals) {
  // Open signals on the list row: a partial count is a lower bound and a failed one is unknown, never 0.
  if (!signals) return null;
  const {count, state: status} = signals;
  if (status === "confirmed") {
    const badge = count ? chip(`シグナル ${count}`, "warn") : null;
    if (badge) badge.title = `未解消のシグナル ${count} 件`;
    return badge;
  }
  if (status !== "partial" || count == null) {const badge = chip(`シグナル ${acquisitionLabel("fetch_failed")}`, "muted"); badge.title = "未解消のシグナルを取得できません"; return badge;}
  const unreadable = signals.reason === "unreadable";
  const badge = count ? chip(`シグナル ${count}+`, "warn") : chip(unreadable ? "シグナル 一部読み取れません" : `シグナル ${acquisitionLabel("pending")}`, "muted");
  badge.title = `${unreadable ? "一部状態不明" : "判定未完了"}。判定済み範囲で未解消のシグナル ${count} 件`;
  return badge;
}
function replyBreakdown(replies, lowerBound = false) {
  const suffix = lowerBound ? "+" : "";
  return [replies.not_found && `${followupKindLabel("unanswered")} ${replies.not_found}${suffix}`,
    replies.unknown && `確認できない ${replies.unknown}${suffix}`].filter(Boolean);
}
function replyBadge(replies) {
  // Reply checks on the list row: nothing open is no chip; partial is a lower bound.
  if (!replies) return [];
  const missing = replies.not_found || 0, unknown = replies.unknown || 0, open = missing + unknown;
  let badges;
  if (replies.state === "observed" && replies.requests != null) {
    if (!open) return [];
    badges = [];
    if (missing) badges.push(chip(`${followupKindLabel("unanswered")} ${missing}`, "warn"));
    if (unknown) badges.push(chip(`確認できない ${unknown}`, "muted"));
  } else if (replies.state === "partial" && replies.requests != null) {
    badges = replyBreakdown(replies, true).map((text, index) => chip(text, index === 0 && missing ? "warn" : "muted"));
    if (!badges.length) badges = [chip(`${followupKindLabel("request")} ${acquisitionLabel("pending")}`, "muted")];
  }
  else badges = [chip(`${followupKindLabel("request")} ${acquisitionLabel("fetch_failed")}`, "muted")];
  const title = replies.requests == null ? "依頼の返信確認を取得できません"
    : `依頼 ${replies.requests} 件のうち、返信記録なし ${replies.not_found ?? "?"} 件・確認できない ${replies.unknown ?? "?"} 件${replies.state === "partial" ? "（解析未完了の投稿あり）" : ""}`;
  for (const badge of badges) badge.title = title;
  return badges;
}
function patientList() {
  let selected = null;
  $("patients").replaceChildren();
  // A remembered patient that is not on the loaded pages still shows, first, so the selection is visible.
  const open = state.openPatient, rows = open && !state.patientPage.q && !state.patients.some(row => row.project_id === open.project_id) ? [open, ...state.patients] : state.patients;
  for (const patient of rows) {
    const button = el("button", null, "patient" + (patient.project_id === state.project ? " selected" : ""));
    button.setAttribute("aria-current", patient.project_id === state.project ? "page" : "false");
    const label = el("span", null, "patient-label"), top = el("span", null, "patient-top");
    top.append(el("span", patientTitle(patient), "patient-title"));
    if (patient.is_archived) top.append(chip("アーカイブ", "muted"));
    const badges = [signalBadge(patient.open_signals), ...replyBadge(patient.replies)].filter(Boolean);
    label.append(top, el("small", [`ID ${patient.project_id}`, ...placeNames(patient), patient.latest_at != null && `最終投稿 ${shortDate(patient.latest_at)}`].filter(Boolean).join(" · ")));
    // The disease and the signal/reply badges share a line, so the name keeps the full width.
    if (patient.disease || badges.length) {const sub = el("span", null, "patient-sub"); sub.append(...badges); if (patient.disease) sub.append(el("small", patient.disease, "patient-disease")); label.append(sub);}
    const count = el("span", patient.message_count, "count"); count.title = `保存済み ${patient.message_count} 件`;
    button.append(label, count);
    button.onclick = () => selectPatient(patient);
    $("patients").append(button);
    if (patient.project_id === state.project) selected = button;
  }
  // The list is ordered by latest activity, so the open patient may move: keep its row in view.
  selected?.scrollIntoView({block: "nearest"});
  if (state.patientListError) {
    const note = el("p", state.patientListError, "state-note"); note.setAttribute("role", "status");
    $("patients").append(note);
  } else if (!rows.length) $("patients").append(el("p", "該当する患者はいません", "empty"));
  $("patient-count").textContent = state.patientListError ? "" : `${state.patients.length}${state.patientPage.cursor ? "+" : ""}`;
  $("more-patients").hidden = !state.patientPage.cursor;
}
// The open patient survives 「更新」 (a page reload) through the address hash, not browser storage.
function hashParams() {return new URLSearchParams((globalThis.location?.hash || "").replace(/^#/, ""));}
function writeHashParams(params) {
  const text = params.toString(), hash = text ? `#${text}` : "";
  if (globalThis.history?.replaceState) {
    const base = `${globalThis.location?.pathname || ""}${globalThis.location?.search || ""}`;
    globalThis.history.replaceState(null, "", hash || base || "./");
  } else if (globalThis.location) globalThis.location.hash = hash;
}
function startupHashParams() {return new URLSearchParams(state.startupHash.replace(/^#/, ""));}
function rememberedId() {const value = hashParams().get("project"); return /^\d+$/.test(value || "") ? Number(value) : null;}
function mcsScopeParams(values = {}) {
  if (typeof hc !== "undefined" && hc.enabled && hc.scope !== "all") {
    values.scope = hc.scope;
    if (hc.actor != null) values.actor = hc.actor;
  }
  return values;
}
async function rememberedPatient() {
  const id = rememberedId();
  if (id == null) return null;
  return state.patients.find(row => row.project_id === id)
    || (await api("patients", mcsScopeParams({q: String(id)})).catch(() => ({items: []}))).items.find(row => row.project_id === id) || null;
}
async function loadPatients(more = false, {deferSelection = false} = {}) {
  if (!more) {
    state.patientPage = {q: $("patient-search").value.trim(), sort: $("patient-sort")?.value || "activity", filter: $("patient-filter")?.value || "", station: $("patient-station")?.value.trim() || "", cursor: null};
    $("more-patients").hidden = true;
  } else if (!state.patientPage.cursor) return;
  const request = ++state.patientRequest;
  if (!state.project) loadSideStatus();
  let data;
  try {
    const params = {...state.patientPage};
    if (!params.filter) delete params.filter;
    if (!params.station) delete params.station;
    data = await api("patients", mcsScopeParams(params));
  } catch (error) {
    if (request !== state.patientRequest) return;
    if (more) {fail(error); return;}
    state.patients = [];
    state.patientListError = "患者一覧を取得できませんでした。" + (error.message || "");
    patientList(); return;
  }
  if (request !== state.patientRequest) return;
  try {
    state.patientListError = "";
    const rows = typeof scopeAllowsProject === "function" ? data.items.filter(row => scopeAllowsProject(row.project_id)) : data.items;
    state.patients = more ? state.patients.concat(rows) : rows;
    state.patientPage.cursor = data.next_cursor;
    // A linked navigation draws this page when it selects its patient.
    if (deferSelection && !state.project) return;
    patientList();
    if (!state.project && state.patients.length) {
      const chosen = await rememberedPatient() || state.patients[0];
      if (request === state.patientRequest && !state.project) selectPatient(chosen);
    }
    if (!state.project && !state.patients.length) {shell.heading("患者タイムライン"); $("timeline-status").textContent = "閲覧範囲に保存済みの患者がいません。";}
  } catch (error) {if (request === state.patientRequest) fail(error);}
}
function closeDetail() {
  ++state.detailRequest;
  // Focus inside the closing detail goes back to whatever opened it.
  const hadFocus = $("detail").contains(document.activeElement);
  $("detail").classList.remove("open"); $("close-detail").hidden = true; $("detail-content").replaceChildren(el("p", "一覧から項目を選ぶと詳細を確認できます。", "empty"));
  if (hadFocus) restoreFocus(state.detailOpener, $("timeline-panel"));
}
function openItemPanel(node) {
  ++state.detailRequest;
  if (!$("detail").contains(document.activeElement)) state.detailOpener = document.activeElement;
  $("detail").classList.add("open"); $("close-detail").hidden = false;
  $("detail-content").replaceChildren(node);
  $("close-detail").focus({preventScroll: true});
}
function selectPatient(patient) {
  shell.openList(false);
  state.project = patient.project_id; state.lastProject = patient.project_id; state.openPatient = patient; state.query = ""; $("message-search").value = ""; $("clear-search").hidden = true;
  const meta = [`ID ${patient.project_id}`, ...placeNames(patient), patient.disease, `保存済み ${patient.message_count} 件`,
    patient.latest_at != null && `最終投稿 ${shortDate(patient.latest_at)}`, patient.last_complete_fetch != null && `最終取得 ${postTime(patient.last_complete_fetch)}`];
  state.countBox = el("span", null, "count-chips");
  const actions = [];
  if (typeof hc !== "undefined" && hc.resident && hc.user) {
    const requestsButton = el("button", "依頼", "chip chip-link");
    requestsButton.type = "button";
    requestsButton.onclick = () => openRequestsPanel(patient.project_id);
    actions.push(requestsButton);
  }
  shell.heading(patientTitle(patient), meta.filter(Boolean).join(" · "), [...(patient.is_archived ? [chip("アーカイブ", "muted")] : []), ...fetchChips(patient), state.countBox, ...mcsRoomLink(patient.mcs_url)], actions);
  const hash = hashParams();
  hash.set("project", String(patient.project_id));
  writeHashParams(hash);
  state.panelPage = 0; closeDetail(); patientList(); loadPatientContext(patient.project_id); loadSideStatus(); loadCounts(); loadMain();
  state.onSelect?.(patient.project_id);
}
function fetchChips(patient) {
  // Only an incomplete fetch is called out; a complete fetch with the history end on record shows nothing.
  const labels = {pending: acquisitionLabel("not_fetched"), incomplete: "一部未取得", partial: "一部取得", failed: acquisitionLabel("fetch_failed"), forbidden: "閲覧権限なし"};
  const imports = {capturing: ["初回取込中", "info"], held: ["初回取込 保留", "warn"], unknown: ["初回取込 状態不明", "warn"]};
  const chips = [];
  if (patient.fetch_state !== "complete") {
    const label = labels[patient.fetch_state] || "取得状況を要確認", reason = patient.fetch_reason_label;
    chips.push(chip(reason && reason !== label ? `${label}（${reason}）` : label, "warn"));
  }
  if (patient.history_floor !== -1) chips.push(chip("履歴全体の取得は未確認", "warn"));
  for (const item of chips) item.title = `取得状態: ${item.textContent}${patient.last_complete_fetch != null ? ` · 最終取得 ${postTime(patient.last_complete_fetch)}` : " · 完了した取得の記録なし"}`;
  if (imports[patient.initial_import]) chips.push(chip(...imports[patient.initial_import]));
  return chips;
}
// The MCS room, as a plain external link: https only, nothing from the local machine.
function externalLink(url, text, cls) {
  if (!/^https:\/\//.test(url || "")) return null;
  const link = el("a", text, cls);
  link.href = url; link.target = "_blank"; link.rel = "noreferrer noopener";
  return link;
}
const mcsRoomLink = url => {const link = externalLink(url, "MCSで開く ↗", "chip chip-link"); return link ? [link] : [];};
async function loadCounts() {
  // Heading counts for the open patient: open signals and reply checks, each a way into its tab.
  const request = ++state.countRequest, project = state.project, box = state.countBox;
  const current = () => request === state.countRequest && project === state.project && box.isConnected;
  try {
    const data = await api("counts", {project});
    if (current()) box.replaceChildren(...countChips(data));
  } catch {
    if (current()) box.replaceChildren(countChip(`未解消シグナル ${acquisitionLabel("fetch_failed")}`, "muted", "signals"), countChip(`${followupKindLabel("request")} ${acquisitionLabel("fetch_failed")}`, "muted", "replies"));
  }
}
function countChip(text, tone, view) {
  const button = el("button", text, `chip chip-${tone}`);
  button.type = "button"; button.onclick = () => showView(view);
  return button;
}
function countChips({open_signals: signals = {}, replies = {}}) {
  let signal;
  if (signals.state === "confirmed" && signals.count != null) signal = countChip(`未解消シグナル ${signals.count}`, signals.count ? "warn" : "muted", "signals");
  else if (signals.state === "partial" && signals.count != null) {
    // Partial is never 0件: either still being judged, or partly unreadable.
    const unreadable = signals.reason === "unreadable";
    signal = countChip(signals.count ? `未解消シグナル ${signals.count}以上（${unreadable ? "一部読み取れません" : acquisitionLabel("pending")}）` : unreadable ? "未解消シグナル 一部読み取れません" : `未解消シグナル ${acquisitionLabel("pending")}`, signals.count ? "warn" : "muted", "signals");
    signal.title = `${unreadable ? "一部状態不明" : "判定未完了の投稿あり"}。判定済み範囲で ${signals.count} 件`;
  } else signal = countChip(`未解消シグナル ${acquisitionLabel("fetch_failed")}`, "muted", "signals");
  let reply;
  const open = replyBreakdown(replies);
  if (replies.state === "observed" && replies.requests != null) reply = countChip(`${followupKindLabel("request")} ${replies.requests}${open.length ? `（${open.join("・")}）` : ""}`, open.length ? "warn" : "muted", "replies");
  else if (replies.state === "partial" && replies.requests != null) {
    reply = countChip(`${followupKindLabel("request")} ${replies.requests}以上・${acquisitionLabel("pending")}${open.length ? `（${open.join("・")}）` : ""}`, open.length ? "warn" : "muted", "replies");
    reply.title = "解析未完了の投稿あり。数は解析済みの範囲です。";
  } else reply = countChip(`${followupKindLabel("request")} ${acquisitionLabel("fetch_failed")}`, "muted", "replies");
  return [signal, reply];
}
async function loadPatientContext(project) {
  const request = ++state.contextRequest, panel = $("patient-context");
  panel.replaceChildren(el("h2", "患者コンテキスト"), el("p", "背景情報を読込中…", "context-empty"));
  try {
    const data = await api("context", {project});
    if (request !== state.contextRequest || project !== state.project) return;
    const groups = data.sections.filter(group => group.items.length);
    panel.replaceChildren(el("h2", "患者コンテキスト"));
    const preview = el("div", null, "context-preview"), details = el("details", null, "context-records"), sections = new Map();
    if (!groups.length) preview.append(el("p", "表示できる患者コンテキストはまだ保存されていません。", "context-empty"));
    for (const group of groups.slice(0, 4)) {
      // Each item opens the full record below (keyboard and touch, not only the tooltip).
      const item = group.items[0], entry = el("button", null, "context-brief"), label = el("span", null, "context-label");
      entry.type = "button";
      entry.onclick = () => {details.open = true; const target = sections.get(group); target.scrollIntoView({block: "nearest"}); target.focus({preventScroll: true});};
      const text = `${subjectLabels[item.subject] || "対象未確認"}: ${item.text || item.evidence || ""}`, line = el("span", text, "context-text");
      line.title = text; label.append(el("b", group.label), el("small", item.posted_at_ts == null ? "日付未取得" : shortDate(item.posted_at_ts), "context-date"));
      entry.append(label, line);
      if (item.scope_note) entry.append(el("small", item.scope_note, "context-scope"));
      preview.append(entry);
    }
    const total = groups.reduce((count, group) => count + group.items.length, 0);
    details.append(el("summary", total ? `背景・根拠をすべて表示 · ${total}件` : "連携サマリーと取得状況を表示"));
    // The expansion starts with the MCS 連携サマリー, the context summary and how complete the reading is.
    const overview = el("section", null, "context-overview"); overview.tabIndex = -1;
    overview.append(karteCard(data.karte_summary));
    if (data.summary?.length) {const summary = el("div", null, "context-summary"); summary.append(el("h3", "まとめ"), ...data.summary.map(item => el("p", item.text))); overview.append(summary);}
    if (data.status?.length) {const status = el("div", null, "context-status"); status.append(el("h3", "取得・解析の状況"), ...data.status.map(line => el("p", line))); overview.append(status);}
    details.append(overview);
    for (const group of groups) {
      const section = el("section"); section.tabIndex = -1; sections.set(group, section); section.append(el("h3", group.label));
      for (const item of group.items) {
        const record = contextSection({patient_context: [item]});
        record.firstElementChild.textContent = fmt(item.posted_at_ts, {year:"numeric", month:"numeric", day:"numeric"});
        section.append(record);
      }
      details.append(section);
    }
    // One line saying how complete the reading is; it opens the overview above for the full text.
    const line = [data.karte_summary?.line, data.as_of == null ? "反映時点は記録されていません" : null, ...(data.status || [])].filter(Boolean).join(" · ");
    const completeness = el("button", line, "context-completeness");
    completeness.type = "button"; completeness.title = line;
    completeness.onclick = () => {details.open = true; overview.scrollIntoView({block: "nearest"}); overview.focus({preventScroll: true});};
    panel.append(preview, details, completeness);
  } catch (error) {
    if (request === state.contextRequest && project === state.project) panel.replaceChildren(el("h2", "患者コンテキスト"), el("p", "背景情報を取得できませんでした。「更新」で読み直してください。", "context-empty"));
  }
}
const karteStates = () => ({not_fetched: acquisitionLabel("not_fetched"), unknown: "未確認", failed: acquisitionLabel("fetch_failed"), empty: "空（MCS に記載がありません）", present: "あり"});
function karteCard(karte) {
  // MCS 患者連携サマリー: the whole comment when present, otherwise exactly which of 未取得 / 取得失敗 / 空 it is.
  if (!karte) return card("連携サマリー（MCS）", [el("p", "連携サマリーの状態を取得できませんでした。", "state-note")]);
  const box = card("連携サマリー（MCS）", [], {actions: [chip(karteStates()[karte.state] || "状態不明", ["present", "empty"].includes(karte.state) ? "muted" : "warn")]});
  const absent = {not_fetched: "MCS の連携サマリーはまだ取得していません。", failed: "MCS の連携サマリーを取得できませんでした。", empty: "MCS の連携サマリーは空でした。",
    unknown: "保存済みの連携サマリーを確認できないため、表示できる内容はありません。"};
  if (karte.comment) box.append(el("p", karte.comment, "karte-comment"));
  else if (!(karte.state === "failed" && karte.failed_at != null)) box.append(el("p", absent[karte.state] || "連携サマリーの状態を確認できません。", "state-note"));
  const meta = [karte.updated_at && `MCS の更新 ${karte.updated_at}`, karte.updater_profession && `更新した職種 ${karte.updater_profession}`].filter(Boolean);
  if (meta.length) box.append(el("p", meta.join(" · "), "karte-meta"));
  // 「前回取得した内容」 only when the card shows what the last fetch obtained (its comment, or that it was empty).
  const failed = karte.failed_at != null && `最新の取得に失敗しました（${postTime(karte.failed_at)}）。`;
  if (failed) box.append(el("p", failed + (karte.state === "failed" ? "一度も取得できていません。"
    : karte.comment || karte.state === "empty" ? "前回取得した内容を表示しています。" : ""), "state-note"));
  return box;
}
function post(row, detailed = false) {
  const article = el("article", null, "post");
  const name = row.sender_name || "投稿者未取得";
  article.append(el("span", Array.from(name)[0], "avatar"));
  const content = el("div", null, "post-content"), heading = el("div", null, "post-heading");
  heading.append(el("span", row.sender_self ? `${name}（自分）` : name, "sender"));
  if (row.profession || row.organization) heading.append(el("span", [row.profession, row.organization].filter(Boolean).join(" · "), "post-role"));
  heading.append(el("time", postTime(row.posted_at_ts), "timestamp"));
  // Urgency stays on the first line of the post; its reasons are in the detail.
  const marks = [...(row.sender_own_station && !row.sender_self ? [chip("自事業所", "muted")] : []), ...urgencyChips(row.urgency)];
  if (marks.length) {const box = el("span", null, "post-marks"); box.append(...marks); heading.append(box);}
  const body = postBody(row);
  content.append(heading, body);
  if (detailed && row.urgency) content.append(...urgencyDetail(row.urgency));
  if (row.summary_lines?.length) content.append(postSummary(row, body, detailed));
  // One footer row: the actions on the post, then its record states as chips (shown in the detail too).
  const footer = el("div", null, "post-footer");
  if (!detailed) {
    const button = el("button", `詳細・返信${row.stored_replies ? ` ${row.stored_replies}件` : ""}`, "reply-link");
    button.onclick = () => openDetail(row);
    footer.append(button);
    const files = attachmentChip(row.attachments, row.attachments_ocr);
    if (files) footer.append(files);
    if (row.parent_id) footer.append(chip("返信の検索結果", "info"));
    const latest = lastReplyChip(row.last_reply);
    if (latest) footer.append(latest);
  }
  if (row.summary_state_label) {
    const summary = chip(row.summary_state_label, ["failed", "attention", "unknown"].includes(row.summary_state) ? "warn" : "muted");
    // unknown: the settings file exists but cannot be read, so whether the summary is due cannot be decided.
    if (row.summary_state === "unknown") summary.title = "設定ファイルを読み取れないため、要約の状況を判定できません。";
    footer.append(summary);
  }
  footer.append(...flagChips(row.flags), ...observedChanges(row));
  for (const item of confirmationChips(row)) footer.append(item);
  if (row.stamp_line) footer.append(chip(row.stamp_line, stampIncomplete.test(row.stamp_line) ? "warn" : "muted"));
  if (row.stamps?.self) footer.append(chip(`自分のスタンプ ${row.stamps.self}`, "info"));
  const stampBox = localStampControls(row);
  if (stampBox) footer.append(stampBox);
  const requestButton = requestCreateButton(row);
  if (requestButton) footer.append(requestButton);
  if (!row.body_complete && row.body_state !== "deleted") footer.append(chip("本文は一部未取得です", "warn"));
  if (row.reply_count > row.stored_replies) footer.append(chip("未取得の返信があります", "warn"));
  const viewed = physicianChip(row.physician_viewed, detailed);
  if (viewed) footer.append(viewed);
  if (footer.children.length) content.append(footer);
  if (detailed && row.stamps) content.append(...stampDetail(row.stamps));
  article.append(content); return article;
}
function confirmationActor(actor) {
  if (typeof actor !== "string" || !actor) return "記録者不明";
  if (actor.startsWith("homecare:")) {
    const id = Number(actor.slice("homecare:".length));
    const staff = hc.staff?.find(row => row.staff_id === id);
    return staff?.name || `職員ID ${id}`;
  }
  const [kind, ...rest] = actor.split(":");
  const tail = rest.join(":").slice(-4);
  const service = {slack: "Slack", discord: "Discord", lineworks: "LINE WORKS"}[kind];
  return service ? `${service} …${tail}` : "外部の記録者";
}
function confirmationChips(row) {
  const latest = new Map();
  for (const record of row.confirmations || []) {
    const kind = record.source === "card_assign" || record.state === "assigned" ? "assigned"
      : record.state === "deferred_to_summary" || record.state === "deferred" ? "deferred"
      : record.source === "outside" || record.state === "external_done" ? "outside" : "confirmed";
    latest.set(kind, record);
  }
  const labels = {confirmed: "確認の記録", assigned: "担当", deferred: "まとめ", outside: "MCSの外で対応"};
  return [...latest.entries()].map(([kind, record]) => {
    const item = chip(`${labels[kind]}: ${confirmationActor(record.actor_ref)}（${postTime(record.at)}）`, kind === "assigned" ? "info" : "muted");
    item.title = "記録の種類: " + (record.source || "不明");
    return item;
  });
}
function urgencyChips(urgency) {
  if (!urgency) return [];
  const chips = [];
  if (urgency.label) {
    const mark = chip(`${urgency.label}${urgency.qc_note || ""}`, "urgent");
    mark.title = urgency.reasons?.length ? `根拠: ${urgency.reasons.join(" / ")}` : "根拠は投稿の詳細にあります";
    chips.push(mark);
  }
  if (urgency.review_label) chips.push(chip(urgency.review_label, "warn"));
  return chips;
}
function urgencyDetail(urgency) {
  const lines = [];
  if (urgency.reasons?.length) lines.push(el("p", `緊急度の根拠: ${urgency.reasons.map(reason => `「${reason}」`).join(" ")}`, "post-note"));
  else if (urgency.level) lines.push(el("p", "緊急度の根拠の記載は記録されていません。", "post-note"));
  return lines;
}
function lastReplyChip(reply) {
  if (!reply) return null;
  const who = [reply.sender_name ? `${reply.sender_name}${reply.self ? "（自分）" : ""}` : "投稿者未取得", reply.profession].filter(Boolean).join("・");
  const text = `最新返信 ${reply.posted_at_ts == null ? "時刻未取得" : postTime(reply.posted_at_ts)} ${who}`;
  return chip(reply.complete ? text : `${text}（未取得の返信あり）`, reply.complete ? "muted" : "warn");
}
function flagChips(flags) {
  // Only what was observed as set is a chip; 未取得 states are listed in the detail (記録の状態).
  if (!flags) return [];
  return [["mention_self", "@自分宛て", "info"], ["pinned", "ピン留め", "muted"], ["bookmarked", "ブックマーク", "muted"]]
    .filter(([key]) => flags[key]?.value === true).map(([, text, tone]) => chip(text, tone));
}
const flagStates = () => ({not_fetched: acquisitionLabel("not_fetched"), failed: acquisitionLabel("fetch_failed"), invalid: "読み取れません", self_unknown: "自分のアカウントを特定できません"});
function flagLines(flags) {
  // 記録の状態: each of @自分宛て / ピン留め / ブックマーク, including the ones not fetched.
  return [["mention_self", "@自分宛て"], ["pinned", "ピン留め"], ["bookmarked", "ブックマーク"]].map(([key, label]) => {
    const flag = flags[key] || {};
    const text = flag.state === "observed" && typeof flag.value === "boolean" ? (flag.value ? "あり" : "なし") : flagStates()[flag.state] || "状態不明";
    return el("p", `${label}: ${text}`, flag.state === "observed" ? null : "state-note");
  });
}
function observedChanges(row) {
  // Times are when the collector saw the change, not when the author made it; earlier text is not kept.
  const chips = [];
  if (row.change_observed_at != null) chips.push(chip(`変更を検知（取得側の観測 ${postTime(row.change_observed_at)}）`, "info"));
  if (row.deleted_observed_at != null) chips.push(chip(`削除を観測（取得側の観測 ${postTime(row.deleted_observed_at)}）`, "muted"));
  for (const item of chips) item.title = "MCS の投稿者が変更・削除した時刻ではなく、取得側がそれを見つけた時刻です。以前の本文は保存していません。";
  return chips;
}
const actorStates = () => ({stale: "古い情報", failed: acquisitionLabel("fetch_failed"), not_fetched: acquisitionLabel("not_fetched")});
function stampDetail(stamps) {
  // Who pressed which stamp, and whether that list is complete, current, failed or not fetched.
  const lines = [];
  const actors = stamps.actors || {};
  if (stamps.state === "observed" && stamps.counts?.length) {
    if (actors.state === "complete" || actors.state === "stale") {
      const names = actors.items.map(actor => `${actor.emoji} ${actor.name || "氏名不明"}${actor.profession ? `（${actor.profession}）` : ""}${actor.self ? "（自分）" : ""}`);
      lines.push(el("p", `押した人${actors.state === "stale" ? "（古い情報）" : ""}: ${names.join(" / ") || "氏名の記録なし"}${actors.observed_at != null ? ` · ${postTime(actors.observed_at)} 時点` : ""}`, "post-note"));
    } else lines.push(el("p", `押した人: ${actorStates()[actors.state] || "状態不明"}`, "post-note state-note"));
  }
  if (stamps.state === "invalid") lines.push(el("p", "スタンプの記録を読み取れませんでした。", "post-note state-note"));
  return lines;
}
// Every non-complete wording of stamp_format.thread_stamp_line / actor_line (not actor names such as 氏名不明).
const stampIncomplete = {test: line => new RegExp(`^スタンプ ${acquisitionLabel("not_fetched")}|再${acquisitionLabel("fetch_failed")}|押した人 (?:${acquisitionLabel("not_fetched")}|${acquisitionLabel("fetch_failed")}|古い情報)|取得状態不明`).test(line)};
// The summary's zones, in three tones: what to do, what changed, and what is not a confirmed statement about the patient.
const ZONE_TONE = {urgent: "urgent", headline: "head", action: "act", conditional: "act", hearsay: "aside", others: "aside", unverified: "aside"};
// The two request zones are a bare mark in the chat card's lines; the screen has room to name them.
const ZONE_NAME = {action: "依頼", conditional: "条件つき"};
// The collapsible summary of one post. With zones, its heading counts each zone's items (so a closed summary still says
// what the post holds) and an item that quotes the post is a button that marks those words in the post's own text.
function postSummary(row, body, open) {
  const box = el("details", null, "post-summary"), head = el("summary", "記録の要約");
  box.open = open;
  box.append(head);
  const zones = row.summary_zones || [];
  if (!zones.length) {for (const line of row.summary_lines) box.append(el("p", line)); return box;}
  const legend = el("span", null, "zone-legend");
  let picked = null;
  for (const zone of zones) {
    if (zone.key === "unverified" && box.children.length > 1) box.append(el("hr", null, "summary-rule"));
    const tone = ZONE_TONE[zone.key] || "change", line = el("div", null, `zone zone-${tone}`), items = el("span", null, "zone-items");
    if (zone.label) {
      legend.append(el("span", `${Array.from(zone.label)[0]} ${zone.total ?? zone.items.length + zone.more}`, `zone-count zone-${tone}`));
      line.append(el("span", ZONE_NAME[zone.key] ? `${zone.label} ${ZONE_NAME[zone.key]}` : zone.label, "zone-label"));
    }
    for (const item of zone.items) {
      if (!item.spans.length) {items.append(el("span", item.text, "zone-item")); continue;}
      const button = el("button", item.text, "zone-item zone-source");
      button.type = "button";
      button.setAttribute("aria-pressed", "false");
      button.onclick = () => {
        // one item at a time; pressing the marked item again clears the marks
        if (picked) picked.setAttribute("aria-pressed", "false");
        picked = picked === button ? null : button;
        if (picked) picked.setAttribute("aria-pressed", "true");
        markBody(body, row.body_text, picked ? item.spans : []);
      };
      items.append(button);
    }
    if (zone.more) items.append(el("span", `ほか${zone.more}件`, "zone-item zone-more"));
    line.append(items);
    box.append(line);
  }
  head.append(legend);
  return box;
}
// Redraws the post's text with the given [start, end) ranges marked; the text itself never changes.
function markBody(node, text, spans) {
  const parts = [];
  let at = 0;
  for (const [start, end] of spans) {parts.push(text.slice(at, start), el("mark", text.slice(start, end), "source-mark")); at = end;}
  node.replaceChildren(...parts, text.slice(at));
  node.querySelector("mark")?.scrollIntoView({block: "nearest"});
}
function postBody(row) {
  // A complete post with no text (a file-only post) has no body; only an incomplete one is 未取得.
  if (row.body_state === "deleted") return el("p", "削除された投稿", "post-body post-body-missing");
  if (row.body_text) return el("p", row.body_text, "post-body");
  return el("p", row.body_state === "full" ? "本文なし" : "本文未取得", "post-body post-body-missing");
}
function attachmentChip(groups = [], ocr = []) {
  // File states, then OCR states that left text unread; unreadable OCR settings (null) are said in the detail only.
  const sum = (list, states) => (list || []).filter(item => states.includes(item.state)).reduce((total, item) => total + item.count, 0);
  const total = sum(groups, groups.map(item => item.state)), failed = sum(groups, ["failed"]), pending = sum(groups, ["pending"]);
  if (!total) return null;
  const ocrFailed = sum(ocr, ["failed"]), ocrPending = sum(ocr, ["unprocessed"]);
  const ocrTables = (ocr || []).reduce((total, item) => total + (item.tables_unrecovered || 0), 0);
  const missing = [failed && `${acquisitionLabel("fetch_failed")} ${failed}`, pending && `${acquisitionLabel("not_fetched")} ${pending}`, ocrFailed && `OCR失敗 ${ocrFailed}`, ocrPending && `OCR未作成 ${ocrPending}`, ocrTables && `読み取れなかった表 ${ocrTables}`].filter(Boolean);
  return chip(`添付 ${total}件${missing.length ? `（${missing.join("・")}）` : ""}`, missing.length ? "warn" : "muted");
}
const viewedReasons = {care_team_not_current: "ケアチーム情報が最新ではありません", reactors_not_current: "スタンプを押した人の情報が最新ではありません", care_team_profession_unknown: "職種の分からない担当者がいます"};
function physicianChip(viewed, detailed) {
  // 医師の「見ました」は観測できたかどうかだけを示す（未観測は未読ではない）。
  if (!viewed) return null;
  if (viewed.state === "known") return viewed.physicians ? chip(`医師 見ました未観測 ${viewed.not_observed}/${viewed.physicians}`, viewed.not_observed ? "warn" : "muted") : null;
  const reason = viewedReasons[viewed.reason];
  return chip(`医師 見ました 確認できません${detailed && reason ? `（${reason}）` : ""}`, "muted");
}
function chronological(rows) {return rows.slice().sort((a,b) => (a.posted_at_ts ?? -Infinity) - (b.posted_at_ts ?? -Infinity) || a.message_id - b.message_id);}
async function loadTimeline(more = false) {
  if (!state.project) return;
  const request = ++state.mainRequest;
  $("error").hidden = true; $("older").disabled = true;
  if (!more) {state.cursor = null; $("timeline").replaceChildren(); $("timeline-status").textContent = "投稿を読込中…"; $("timeline-status").hidden = false; $("older").hidden = true;}
  try {
    const data = await api("timeline", {project: state.project, cursor: more ? state.cursor : null});
    if (request !== state.mainRequest) return;
    state.cursor = data.next_cursor;
    const fragment = document.createDocumentFragment(); let lastDay = null;
    for (const row of chronological(data.items)) {
      const day = fmt(row.posted_at_ts, {year:"numeric", month:"long", day:"numeric", weekday:"short"});
      if (day !== lastDay) {fragment.append(el("div", day, "date-divider")); lastDay = day;}
      fragment.append(post(row));
    }
    const panel = scroller(), height = panel.scrollHeight;
    if (more) {
      const first = $("timeline").firstElementChild;
      if (first?.className === "date-divider" && first.textContent === lastDay) first.remove();
      $("timeline").prepend(fragment); panel.scrollTop += panel.scrollHeight - height;
    }
    else {$("timeline").replaceChildren(fragment); panel.scrollTop = panel.scrollHeight;}
    $("older").hidden = !state.cursor;
    const empty = !$("timeline").children.length;
    $("timeline-status").hidden = !empty;
    $("timeline-status").textContent = empty ? "保存済みの投稿はありません。" : "";
  } catch (error) {if (request === state.mainRequest) {fail(error); $("timeline-status").hidden = true;}}
  finally {if (request === state.mainRequest) $("older").disabled = false;}
}
function section(title) {const node = el("section", null, "detail-section"); node.append(el("h3", title)); return node;}
function contextSection(row) {
  const context = section("投稿に記録された情報");
  for (const item of row.patient_context || []) {
    context.append(el("p", `対象: ${subjectLabels[item.subject] || "対象未確認"}`, "context-subject"));
    context.append(el("p", item.text || item.evidence || item.category));
    if (item.evidence) context.append(el("blockquote", item.evidence));
    if (item.scope_note) context.append(el("p", item.scope_note, "context-scope"));
    if (item.source_evidence) {
      const source = el("details", null, "context-source");
      source.append(el("summary", "原文全体（分類範囲は未確認）"), el("blockquote", item.source_evidence));
      if (item.record_text) source.append(el("p", "保存された記載（分類範囲は未確認）"), el("p", item.record_text));
      context.append(source);
    }
    for (const detail of item.details || []) {
      context.append(el("p", `${detail.key}: ${detail.value || detail.text || ""}`));
      if (detail.evidence) context.append(el("blockquote", detail.evidence));
    }
  }
  if (!row.patient_context?.length) context.append(el("p", "表示できる構造化記録はまだありません。"));
  return context;
}
async function openDetail(row) {
  const request = ++state.detailRequest, project = state.project;
  const root = row.parent_id && row.parent_available !== false ? row.parent_id : row.message_id;
  if (!$("detail").contains(document.activeElement)) state.detailOpener = document.activeElement;
  $("detail").classList.add("open"); $("close-detail").hidden = false; $("detail-content").replaceChildren(el("p", "詳細を読込中…", "empty"));
  $("close-detail").focus({preventScroll: true});
  try {
    const [source, replies] = await Promise.all([api("evidence", {project, message: root}), api("thread", {project, message: root})]);
    if (request !== state.detailRequest) return;
    const original = section("元の投稿"); original.append(post(source.message, true));
    if (row.parent_id && row.parent_available === false) original.prepend(el("p", "元の投稿は未取得です。保存済みの返信を表示しています。", "state-note"));
    const flags = section("記録の状態");
    if (source.message.flags) flags.append(...flagLines(source.message.flags));
    else for (const text of source.message.metadata_flags || []) flags.append(el("p", text));
    const context = contextSection(source.message);
    const meds = section("薬剤"), medsBody = el("div");
    // Each post has its own medication view: the original, the selected reply and every listed reply.
    const medsFor = (messageId, label) => {const button = el("button", label, "text-button"); button.onclick = () => {showMeds(medsBody, messageId, request); medsBody.scrollIntoView({block: "nearest"});}; return button;};
    meds.append(medsFor(root, row.message_id === root ? "この投稿の薬剤を表示" : "元の投稿の薬剤を表示"));
    if (row.message_id !== root) meds.append(" ", medsFor(row.message_id, "選択した返信の薬剤を表示"));
    meds.append(medsBody);
    const thread = section("返信"), older = el("button", "以前の返信を表示", "load-more"), list = el("div");
    let cursor = replies.next_cursor;
    const appendReplies = (data, prepend) => {const fragment = document.createDocumentFragment(); for (const reply of chronological(data.items)) {fragment.append(post(reply, true)); const files = el("button", "添付・記録の状態", "text-button"); files.onclick = () => showMessageInfo(reply, request); fragment.append(files, medsFor(reply.message_id, "この返信の薬剤"));} prepend ? list.prepend(fragment) : list.append(fragment);};
    appendReplies(replies, false);
    older.hidden = !cursor;
    older.onclick = async () => {older.disabled = true; try {const page = await api("thread", {project, message: root, cursor}); if (request !== state.detailRequest) return; appendReplies(page, true); cursor = page.next_cursor; older.hidden = !cursor;} catch(error) {if (request === state.detailRequest) fail(error);} finally {older.disabled = false;}};
    thread.append(older, list);
    if (!replies.items.length) thread.append(el("p", "保存済みの返信はありません。"));
    if (source.message.reply_count > source.message.stored_replies) thread.append(el("p", "未取得の返信があります。", "state-note"));
    const info = el("div"); info.id = "message-info";
    $("detail-content").replaceChildren(original, flags, context, meds, thread, info);
    await showMessageInfo(row, request, row.message_id !== root);
  } catch (error) {if (request === state.detailRequest) {$("detail-content").replaceChildren(el("p", "詳細を取得できませんでした。", "empty")); fail(error);}}
}
async function showMessageInfo(row, request, withContext = true) {
  try {
    const [data, source] = await Promise.all([
      api("attachments", {project: state.project, message: row.message_id}),
      api("evidence", {project: state.project, message: row.message_id})
    ]);
    if (request !== state.detailRequest) return;
    const files = section(`添付 · 投稿 ${row.message_id}`);
    const appendFiles = items => {for (const file of items) files.append(attachmentEntry(file));};
    appendFiles(data.items);
    let cursor = data.next_cursor;
    const more = el("button", "添付をさらに表示", "text-button"); more.hidden = !cursor;
    more.onclick = async () => {more.disabled = true; try {const page = await api("attachments", {project: row.project_id, message: row.message_id, cursor}); if (request !== state.detailRequest || !files.isConnected) return; appendFiles(page.items); cursor = page.next_cursor; more.hidden = !cursor;} catch(error) {fail(error);} finally {more.disabled = false;}};
    files.append(more);
    if (!data.items.length) files.append(el("p", "保存済みの添付はありません。"));
    if (row.attachments_ocr === null) files.append(el("p", "設定を読み取れないため、この投稿の添付のOCR状態を読み取れません。", "state-note"));
    if (row.parent_id) {files.append(el("h3", "この返信の状態")); for (const text of row.metadata_flags || []) files.append(el("p", text));}
    const replyMeds = [];
    if (row.parent_id) {
      const meds = section("この返信の薬剤"), body = el("div"), button = el("button", "この返信の薬剤を表示", "text-button");
      button.onclick = () => showMeds(body, row.message_id, request);
      meds.append(button, body); replyMeds.push(meds);
    }
    $("message-info").replaceChildren(files, ...replyMeds, ...(withContext ? [contextSection(source.message)] : []));
  } catch (error) {if (request === state.detailRequest) fail(error);}
}
const fileStates = () => ({downloaded: "取得済み", pending: acquisitionLabel("not_fetched"), failed: acquisitionLabel("fetch_failed"), pruned: "原本保持期間終了"});
const ocrStates = {complete: "作成済み", empty: "文字なし（読み取れる文字がありませんでした）", unprocessed: "未作成", failed: "作成に失敗", unsupported: "対応していない形式のため作成していません", unavailable: "原本を取得できていないため作成できません", rejected_by_policy: "表の読み取りが不確かなため除外しました", original_pruned: "原本の保持期間が過ぎたため作成できません"};
const fileErrors = {download_failed: "ダウンロードに失敗", download_too_large: "サイズの上限を超えています", download_empty: "空のファイルでした", disk_full: "保存領域が不足しています", url_not_allowed: "許可されていない取得先です", deadline_exceeded: "時間内に終わりませんでした", network_error: "通信エラー", http_error: "MCS サーバーのエラー", session_expired: "ログインの期限切れ", no_token: "ログインしていません", forbidden: "閲覧が許可されていません", response_too_large: "応答が大きすぎます", db_write_failed: "保存に失敗", rate_limited: "MCS サーバーから時間をおくよう求められました"};
// Collector error codes in Japanese; an HTTP status keeps its number, anything else is never shown raw.
const fileErrorText = code => fileErrors[code] || (/^http_\d{3}$/.test(code) ? `MCS サーバーのエラー（HTTP ${code.slice(5)}）` : "理由を判別できません");
function fileSize(bytes) {return bytes >= 1048576 ? `${(bytes / 1048576).toFixed(1)} MB` : bytes >= 1024 ? `${Math.round(bytes / 1024)} KB` : `${bytes} B`;}
function attachmentEntry(file) {
  // Every recorded attachment fact: file state and reason, size, OCR state, OCR pages and what was found in them.
  const entry = el("details"), ocr = file.ocr || {}, stored = ["downloaded", "pruned"].includes(file.state);
  entry.append(el("summary", file.name || `添付 ${file.attachment_id}`));
  entry.open = !(ocr.pages || []).length;  // only long OCR text starts folded
  const states = el("div", null, "file-states");
  states.append(chip(`ファイル: ${fileStates()[file.state] || "状態を確認できません"}`, ["failed", "pending"].includes(file.state) ? "warn" : "muted"),
    ocr.state === "unknown" && ocr.reason === "config_unreadable" ? chip("OCR 状態不明（設定を読み取れません）", "muted")
      : chip(`文字記録: ${ocrStates[ocr.state] || "状態を確認できません"}`, ["failed", "rejected_by_policy", "unprocessed"].includes(ocr.state) ? "warn" : "muted"));
  if (stored && file.bytes > 0) states.append(chip(fileSize(file.bytes), "muted"));
  entry.append(states);
  if (file.state !== "downloaded" && file.error && file.error !== "not_recorded") entry.append(el("p", `理由: ${fileErrorText(file.error)}`, "state-note"));
  if (ocr.state === "rejected_by_policy" && /^https:\/\//.test(ocr.original_project_url || "")) {
    const link = el("a", "MCS で原本を確認する", "text-button");
    link.href = ocr.original_project_url; link.target = "_blank"; link.rel = "noreferrer noopener";
    entry.append(link);
  }
  if (ocr.state === "complete" && ocr.original_available === false) entry.append(el("p", "原本ファイルは保持期間を過ぎています。文字記録だけが残っています。", "state-note"));
  if (ocr.tables_unrecovered) entry.append(el("p", `読み取れなかった表が ${ocr.tables_unrecovered}件あり、文字記録に含まれていません。原本を確認してください。`, "state-note"));
  for (const page of ocr.pages || []) {
    entry.append(el("h4", `${page.page}ページ`, "ocr-page"));
    entry.append(el("p", page.text == null ? "このページの文字は記録されていません" : page.text || "（文字なし）", page.text ? "ocr-text" : page.text == null ? "state-note" : "ocr-empty"));
    if (page.tables_unrecovered) entry.append(el("p", `このページの表 ${page.tables_unrecovered}件は読み取れなかったため含まれていません`, "state-note"));
  }
  const medical = ocr.medical || {};
  const headings = [...new Set((medical.sections || []).map(item => item.heading).filter(Boolean))];
  if (headings.length) entry.append(el("p", `文書の見出し: ${headings.join("・")}`, "ocr-found"));
  for (const item of medical.pump_candidates || []) {
    const line = el("p", `${item.page}ページ ${item.label}: ${item.raw_value || "値なし"}`, "ocr-found");
    if (item.status === "needs_review") line.append(" ", chip("要確認", "warn"));
    entry.append(line);
  }
  return entry;
}
