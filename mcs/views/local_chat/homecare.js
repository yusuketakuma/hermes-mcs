"use strict";
// Home-care core screens (staff, patient register, visit day board, MCS links). Shares $, el, api, fail, state and the UI kit with app.js.
// Occupation modules add their own sections; the core only reads their declared qualifications, roles and visit kinds from api/hc/meta.
const hc = {enabled: false, notice: null, page: null, printSheet: null, routes: false, csrf: "", actor: null, resident: false, user: null, meta: {qualifications: {}, roles: {}, visit_kinds: {}}, staff: [], patients: [], people: [], patient: null, patientIdentity: null, day: null, mode: "patients", patientView: "unified", patientSection: null, infoProject: null, request: 0, view: 0, linkRequest: 0, scope: "all", scopeResolved: null,
  // Occupation modules register their own register section and visit-sheet card here (see pharmacy.js).
  modules: {}, navCounts: {today: null, visits: null}, navRequest: 0, navLoaded: false};
const VISIT_STATUS = {planned: "予定", done: "実施", cancelled: "中止"};
// Enter in a select chooses from that control; it must not accidentally submit the long form around it.
document.addEventListener("keydown", event => {
  if (event.key === "Enter" && event.target instanceof HTMLSelectElement && event.target.form) event.preventDefault();
});
const CONTACTS = {patient: "本人", keyperson: "キーパーソン", facility: "施設", other: "その他"};
const KEYPERSON_ROLES = {urgent: "急ぎの連絡先", medication: "薬の受け取り・管理", payment: "支払い", cohabiting: "同居", contract: "契約や同意の相手"};
const KEYPERSON_FORM = [["name", "氏名（必須）"], ["relation", "続柄"], ["phone", "電話", "tel"],
  ["roles", "役割（複数選べます）", "keyperson-roles"], ["note", "連絡しやすい時間など"]];
const PATIENT_STATUS = {active: "利用中", suspended: "休止", ended: "終了"};
// The patient form is grouped by meaning; the flat spec is what is read back and sent.
const PATIENT_GROUPS = [
  ["本人", [["name", "氏名（必須）"], ["kana", "フリガナ"], ["birth_date", "生年月日", "date"],
    ["status", "利用状態", "select", PATIENT_STATUS]]],
  ["連絡先", [["phone", "本人電話", "tel"], ["preferred_contact", "優先連絡先", "select", CONTACTS],
    ["contact_phone", "優先連絡先の電話（施設・その他）", "tel"], ["contact_note", "連絡しやすい時間など"]]],
  ["訪問先", [["postal_code", "郵便番号"], ["address", "住所"], ["residence", "施設・部屋"],
    ["access_note", "訪問先へのアクセス", "textarea"], ["caution_note", "注意事項", "textarea"]]]];
const PATIENT_FORM = PATIENT_GROUPS.flatMap(([, fields]) => fields);
const HC_ERRORS = {screen_changed: screenChanged, version_conflict: "この記録はすでに更新されています。入力した内容は残しています。最新の記録を確認してください。",
  already_linked: "この患者か MCS の患者は、すでに別の相手と対応付けられています。", identity_already_linked: "この外部の利用者IDは、すでに別の職員に登録されています。", not_linked: "対応付けが見つかりません。読み直してください。",
  already_assigned: "この職員はすでにこの役割の担当です。", admin_required: "この操作は管理者だけができます。",
  not_qualified: "この役割に必要な資格を持つ在籍中の職員を選んでください。", visit_cancelled: "取消しになった訪問には書けません。", role_not_allowed: "この役割は今は使えません。", still_assigned: "担当を持っています。先に担当を交代するか外してください。", team_changed: "ほかの人が先に担当を変えました。最新のケアチームを読み直してください。",
  visit_not_qualified: "この種類の訪問を「実施」にできるのは、必要な資格を持つ職員だけです。記録する人と訪問した職員を確かめてください。",
  event_crosses_midnight: "日付をまたぐ予定は1件では登録できません。その日の23:59までの予定と、翌日の00:00からの予定の2件に分けて登録してください。",
  mention_target: "メンション先を特定できません。@ に続けて氏名を入力し、職員IDを確認して候補を選び直してください。",
  actor_required: "操作者を選んでください。", invalid_fields: "入力を確認してください。", not_found: "記録が見つかりません。",
  bad_format: "このファイルは JPEG・PNG・PDF として読めません。形式を確かめてください。",
  file_too_large: "ファイルが大きすぎます。10MBまでにしてください。",
  pdf_document_only: "PDFは埋め込みの情報を落とせないため、区分「書類」だけで登録できます。",
  too_many_files: "1人に登録できるファイルは20件までです。いらないものを取り下げてください。",
  file_missing: "ファイルの実体が見つかりません。写しから戻す必要があるかもしれません。事業所の画面で件数を確かめてください。",
  disk_full: "保存する場所の空きが足りません。いらないファイルを減らしてからやり直してください。",
  unknown_setting: "その設定はありません。",
  module_disabled: "その設定の機能はいま使われていません。",
  resident_required: "この設定は、事業所の画面からしか変えられません。",
  reason_required: "理由を入力してください。",
  project_not_allowed: "この患者を見る権限がありません。必要なら管理者に担当の追加を依頼してください。",
  bad_request: "この操作は受け付けられませんでした。画面を読み直してから、もう一度やり直してください。", bad_scope: "この範囲は選べません。",
  already_resident: "この患者はその日にほかの入居が続いています。先に退去を記録してください。",
  already_absent: "すでに登録されている不在期間と重なっています。開始日と最終日を確認してください。",
  already_decided: "この候補はすでに採用か不採用が決まっています。読み直してください。",
  no_open_absence: "終了日を移せる入院の期間が見つかりません。患者の入院の記録を確かめてください。",
  round_not_planned: "この巡回はすでに実施か取り消しになっています。読み直してください。",
  round_has_done_visits: "実施済みの訪問がある巡回は取り消せません。",
  round_already_planned: "同じ施設・ユニット・日付・開始時刻の巡回がすでに登録されています。画面を読み直して確かめてください。",
  round_has_no_visits: "この巡回の訪問はすべて中止になっているため、実施済みにできません。取り消すか、入居者を追加してください。",
  unit_in_use: "このユニットにはまだ入居者がいます。先にユニットを移すか退去を記録してください。",
  facility_in_use: "この施設にはまだ入居者がいます。先に退去を記録してください。",
  batch_stale: "確認のあとで予定が変わりました。読み直してから、もう一度確かめてください。",
  batch_already_reverted: "このまとめ操作は、すでに元に戻されています。",
  batch_revert_not_allowed: "このまとめ操作は元に戻せません。",
  batch_nothing_to_revert: "元に戻せる訪問予定が残っていません。読み直して確かめてください。",
  route_unavailable: "訪問ルートは設定されていません。", route_failed: "地図サービスからルートを受け取れませんでした。時間をおいてやり直してください。",
  too_many_stops: "1日の訪問が多すぎてルートを作れません。職員ごとに分けてください。",
  keyperson_required: "優先連絡先がキーパーソンの患者では、連絡の順が1番の人に電話番号が要ります。先にキーパーソンを登録するか、優先連絡先を変えてください。",
  allergy_rows_exist: "この種類に登録があります。「確認してなし」は保存していません。最新の内容を読み直してください。",
  too_many_keypersons: "キーパーソンは1人の患者につき10人までです。",
  output_unknown: "この帳票・形式・項目の組は出力できません。", output_unencodable: "選んだ文字コードでは表せない字があります。UTF-8を選ぶか、字を確かめてください。"};
// A write whose outcome csrfPost cannot know is outcome_unknown: it may have been stored.
async function hcPost(op, body, {quiet = false, verify = null} = {}) {
  const upload = op === "file.upload";
  const {ok, unknown, data, status} = await csrfPost(`api/hc/${op}`, upload ? body : {...body, actor: hc.actor}, hc.csrf, {binary: upload});
  if (unknown || ok && ((upload && (!data.ok || !data.record?.file_id)) || (verify && !verify(data)))) {
    throw Object.assign(new Error("保存結果を確認できませんでした。画面を読み直して、記録を確かめてください。"),
      {code: "outcome_unknown", fields: []});
  }
  if (!ok) {
    if (upload && status === 413) data.error = "file_too_large";
    if (!upload && status === 413) throw Object.assign(new Error("入力の合計が上限を超えています。長いメモを短くして、もう一度保存してください。"),
      {code: "payload_too_large", fields: []});
    const code = data.error === "invalid_fields" && data.fields?.includes?.("mention_target") ? "mention_target" : data.error;
    const error = new Error(HC_ERRORS[code] || "保存できませんでした。");
    error.fields = Array.isArray(data.fields) ? data.fields : [];
    error.batchIndex = data.batch_index; error.code = data.error; error.requestKeyUnused = data.request_key_unused === true;
    throw error;
  }
  // A saved write replaces the note of the one before it; ``quiet`` callers show the warnings beside their own result.
  if (!quiet) showNotice(warningText(data.record, data.warnings || []));
  if (op !== "session.signout") navBadgesStale();
  return data;
}
// A saved write that overlaps a staff member's other plans is kept, and says so at the top of the screen: the form that
// saved closes or redraws, so the note lives on the page (and is re-attached when the screen is rebuilt) until closed.
const WARNING_TEXT = {
  visit_overlap: row => `${row.start_time || "時刻未定"}の訪問（${row.title}・${row.label}）と重なります`,
  staff_unavailable: row => `担当職員に「${row.title}」（${row.label}）が入っています`,
  patient_has_visit: row => `${row.patient_name}には、この日にほかの訪問も登録されています`};
function visitWarning(row) {
  if (Object.hasOwn(WARNING_TEXT, row.code)) return WARNING_TEXT[row.code](row);
  if (row.code === "over_daily_target") return `1日の目安${row.target}件に対し、予定が${row.count}件あります`;
  return row.label;
}
function warningText(record, warnings) {
  const day = record?.visit_date || record?.event_date || record?.round_date;
  const parts = warnings.map(visitWarning).filter(Boolean);
  return parts.length ? `${day ? dayLabel(day) + "の予定を" : ""}保存しました。${parts.join("。")}。時間を確かめてください。` : null;
}
function noticeBar() {
  const box = el("div", null, "hc-notice state-note"), close = el("button", "閉じる", "text-button"); close.type = "button";
  box.dataset.tone = hc.notice.tone;
  box.setAttribute("role", "status"); close.onclick = () => {hc.notice = null; box.remove();};
  box.append(el("span", hc.notice.text), close);
  return box;
}
function showNotice(text, tone = "warn") {
  hc.notice = text ? {text, tone} : null;
  hc.page?.querySelector(".hc-notice")?.remove();
  if (text) hc.page?.prepend(noticeBar());
}

// ---------- Labels and dates ----------
const qualificationLabel = code => hc.meta.qualifications[code] || code;
const kindLabel = kind => hc.meta.visit_kinds[kind] || kind;
const roleLabel = role => hc.meta.roles[role]?.label || role;
const visitChip = visit => chip(VISIT_STATUS[visit.status] || visit.status, visit.status in VISIT_STATUS ? visit.status : "");
const WEEKDAYS = "日月火水木金土";
const WEEKDAY_LABELS = ["月", "火", "水", "木", "金", "土", "日"];
const dayOf = date => new Date(`${date}T00:00:00Z`);
// The office works in Japan time; dates are calendar days, so they are computed in UTC to avoid the browser's zone.
const siteToday = () => new Date(Date.now() + 9 * 3600e3).toISOString().slice(0, 10);
const shiftDay = (date, days) => {const day = dayOf(date); day.setUTCDate(day.getUTCDate() + days); return day.toISOString().slice(0, 10);};
function monthDates(date, step = 0) {
  const day = dayOf(date);
  day.setUTCMonth(day.getUTCMonth() + step, 1);
  const start = day.toISOString().slice(0, 10);
  day.setUTCMonth(day.getUTCMonth() + 1, 0);
  return {start, end: day.toISOString().slice(0, 10)};
}
// Short dates name the year only when it is not this year (in Japan time), so older records are not ambiguous.
const dayLabel = date => {
  const day = dayOf(date), year = day.getUTCFullYear() === Number(siteToday().slice(0, 4)) ? "" : `${day.getUTCFullYear()}/`;
  return `${year}${day.getUTCMonth() + 1}/${day.getUTCDate()}(${WEEKDAYS[day.getUTCDay()]})`;
};
const longDay = date => {const day = dayOf(date); return `${day.getUTCFullYear()}年${day.getUTCMonth() + 1}月${day.getUTCDate()}日(${WEEKDAYS[day.getUTCDay()]})`;};
const visitWhen = visit => `${dayLabel(visit.visit_date)}${visit.start_time ? " " + visit.start_time : ""}`;
function age(birth) {
  const now = dayOf(siteToday()), born = dayOf(birth);
  if (Number.isNaN(born.getTime())) return null;
  const years = now.getUTCFullYear() - born.getUTCFullYear();
  return now.getUTCMonth() * 100 + now.getUTCDate() < born.getUTCMonth() * 100 + born.getUTCDate() ? years - 1 : years;
}
// Only a value that is one plain number becomes a tel: link; free text (内線, two numbers, notes) stays text as entered.
function telLink(phone) {
  const digits = phone.replace(/\D/g, "");
  const plain = /^\+?[\d\-()]+$/.test(phone.trim()) || /^\+[\d\-() ]+$/.test(phone.trim());
  if (!plain || digits.length < 3 || digits.length > 15) return el("span", phone);
  const link = el("a", phone, "tel"); link.href = `tel:${phone.trim().startsWith("+") ? "+" : ""}${digits}`;
  return link;
}
// A label followed by its number, for the contact list on the visit sheet; a missing number reads 未登録.
function withPhone(text, phone) {
  const node = el("span", null, "hc-contact");
  node.append(el("span", text), phone ? telLink(phone) : el("span", "電話未登録", "hc-quiet"));
  return node;
}
function ledgerIdentity(name, id) {
  const label = name || "氏名未取得";
  return id == null ? label : `${label}（患者ID ${id}）`;
}
function patientRef(patient) {return ["患者", ledgerIdentity(patient.name, patient.patient_id)];}
const personText = (name, relation) => name ? `${name}${relation ? `（${relation}）` : ""}` : "";

async function refreshAfterWrite(reload, saved = true) {
  // A change that was saved stays saved; a failed re-read says so instead of looking like a failed change.
  try {await reload();} catch (error) {fail(saved ? {message: "保存しました。画面を読み直せませんでした。更新して確認してください。"} : error);}
}

// One write per decision. A lost response or stale version leaves only the read-back action available.
function recordActions(label, reload) {
  const controls = el("fieldset", null, "record-actions", {"aria-label": label});
  const message = el("div", null, "record-result", {role: "status", tabIndex: -1});
  const box = el("div", null, "record-operations", controls, message);
  const readBack = () => {
    message.append(el("button", "画面を読み直す", "text-button", {type: "button", onclick: () => refreshAfterWrite(reload, false)}));
    message.focus();
  };
  let busy = false;
  const submit = async decision => {
    if (busy || controls.disabled || !box.isConnected) return;
    if (!hc.actor) {message.textContent = HC_ERRORS.actor_required; $("hc-actor").focus(); return;}
    const actor = hc.actor;
    busy = true;
    try {
      let request = decision;
      if (typeof decision === "function") {
        controls.inert = true;
        message.textContent = "最新の記録を確認しています…";
        try {
          request = await decision();
        } catch {
          if (box.isConnected) message.textContent = "最新の記録を確認できませんでした。変更はありません。もう一度お試しください。";
          return;
        }
        controls.inert = false;
        if (!box.isConnected || actor !== hc.actor) return;
        message.textContent = request.notice || "";
        if (request.notice) {
          if (request.stale) {controls.disabled = true; readBack();}
          return;
        }
      }
      const {op, body, review, saved, warning, failure, onResult} = request;
      const choice = await reviewAction(review);
      if (!choice || !box.isConnected || actor !== hc.actor) return;
      controls.disabled = true;
      message.textContent = request.progress || "保存しています…";
      box.closest("form")?.setAttribute("aria-busy", "true");
      let data;
      try {
        data = await hcPost(op, typeof body === "function" ? body(choice) : body, {quiet: true, verify: request.verify});
      } catch (error) {
        if (!box.isConnected || actor !== hc.actor) return;
        const stale = ["version_conflict", "team_changed", "already_linked", "not_linked", "already_assigned",
          "round_not_planned", "already_reversed", "not_reversible", "not_found", "allergy_rows_exist", "batch_stale",
          "batch_already_reverted", "batch_nothing_to_revert", "already_ended", "already_decided", "overlapping_period",
          "already_confirmed", "not_confirmed", "already_provided"].includes(error.code) ||
          error.code === "invalid_fields" && error.fields.includes("expected_digest");
        message.textContent = stale ? request.staleNotice || "確認中に内容が変わりました。変更は保存していません。最新の記録を読み直してください。" :
          failure ? failure(error) : error.message;
        if (stale || error.code === "outcome_unknown") readBack();
        else controls.disabled = false;
        return;
      }
      if (!box.isConnected || actor !== hc.actor) return;
      if (onResult) {
        controls.disabled = false;
        message.textContent = "";
        await onResult(data);
        return;
      }
      request.clearDraft?.();
      const note = warning?.(data);
      if (note) {
        message.textContent = `保存しました。${note}`;
        readBack();
        return;
      }
      showNotice(saved, "done");
      await refreshAfterWrite(reload);
    } finally {
      box.closest("form")?.removeAttribute("aria-busy");
      controls.inert = false;
      busy = false;
      if (box.isConnected && actor !== hc.actor) {
        message.textContent = controls.disabled ? "操作者が変わりました。最新の記録を読み直して結果を確認してください。" :
          "操作者が変わったため、変更を中止しました。";
        if (controls.disabled) readBack();
      }
    }
  };
  return {box, controls, message, submit};
}

// ---------- Shared layout: expandable record tables and "＋ …" forms ----------
const emptyRow = (text, span) => {const row = el("tr", null, "hc-empty"), cell = el("td", text); cell.colSpan = span; row.append(cell); return row;};
// One record per row; opening it shows its edit form on the row below, built when first opened.
function expandRow(cells, makeForm, span, onToggle) {
  const row = el("tr", null, "hc-open"), formRow = el("tr", null, "hc-form-row"), holder = el("td");
  holder.colSpan = span; formRow.append(holder); formRow.hidden = true;
  cells.forEach((value, index) => {
    const cell = el("td", null, index === 0 ? "hc-key" : null);
    const content = index === 0 ? el("button", null, "hc-toggle") : cell;
    if (value instanceof Node) content.append(value); else content.textContent = value == null || value === "" ? "—" : String(value);
    if (index === 0) {content.type = "button"; content.setAttribute("aria-expanded", "false"); cell.append(content);}
    if (value === "" || value == null) cell.classList.add("hc-none");
    row.append(cell);
  });
  const toggle = row.querySelector(".hc-toggle");
  row.onclick = event => {
    if (event.target.closest("a")) return;
    const open = formRow.hidden;
    if (open && !holder.firstChild) holder.append(makeForm());
    formRow.hidden = !open; row.classList.toggle("open", open); toggle.setAttribute("aria-expanded", String(open));
    if (onToggle) onToggle(open);
  };
  const pair = document.createDocumentFragment(); pair.append(row, formRow);
  pair.open = () => {if (formRow.hidden) row.onclick({target: row});};
  return pair;
}
const clipped = text => text ? el("span", text.split("\n")[0], "hc-clip") : "";
// A "＋ …" button and its new-record form. The form is built on first open; collapsing only hides it, so a draft
// survives; a successful save (close) or 「取り消す」 discards it.
function adder(label, makeForm, open = false) {
  const area = el("div", null, "hc-adder"), button = el("button", label, "button"); button.type = "button";
  const show = visible => {
    if (visible && !area.firstChild) {
      const discard = el("button", "取り消す", "text-button", {type: "button"});
      discard.onclick = () => leaveEditors(area, () => {close(); button.focus();}, {closing: true});
      area.append(makeForm(), discard);
    }
    area.hidden = !visible; button.setAttribute("aria-expanded", String(visible));
  };
  const close = () => {area.replaceChildren(); show(false);};
  area.reveal = () => show(true);
  button.onclick = () => show(area.hidden);
  show(open);
  return {button, area, close};
}
// A register section: a wide card whose list redraws itself after a write; "＋ …" opens a new-record form above the list.
// fill(body, reload, initial) can reuse data from the initial read; reload re-reads it after an existing record is saved and leaves the add form
// (and any draft in it) alone. add.form(added) builds the new-record form; `added` re-reads and then discards that form.
function registerSection(title, fill, add = null) {
  const body = el("div", null, "hc-section-body");
  let addForm = null;
  const reload = () => {if (!preserveEditors(body, reload, title)) return fill(body, reload, false);};
  const added = async () => {await reload(); addForm.close();};
  if (add) {
    addForm = adder(add.label, () => add.form(added));
    // A section can mark its create entries (e.g. to keep new registration off narrow screens).
    if (add.cls) {addForm.button.className += " " + add.cls; addForm.area.className += " " + add.cls;}
  }
  fill(body, reload, true);
  return card(title, addForm ? [addForm.area, body] : [body], {wide: true, actions: addForm ? [addForm.button] : []});
}
function historyPages(list, first, render, fetchPage, label, current) {
  const box = el("div", null, "hc-more");
  const feedback = el("div"), more = el("button", label, "load-more");
  list.append(...first.items.map(item => render(item)));
  if (!first.more) return box;
  let shown = first.items.length;
  box.append(feedback, more);
  listContinuation({more, feedback, valid: current}, () => fetchPage(shown), page => {
    // A visit expands into two table rows. Count records for the API, but
    // locate the first new row in the list after its fragment has been inserted.
    const offset = list.children.length;
    list.append(...page.items.map(item => render(item)));
    shown += page.items.length;
    if (!page.more) more.remove();
    const entry = list.children[offset];
    if (entry) return entry.querySelector("summary, button:not(:disabled)") || entry;
    return page.more ? more : listEnd(feedback, "表示できる履歴はここまでです。");
  }, "以前の記録を読み込めませんでした。");
  return box;
}

// ---------- Screens ----------
// Each screen takes a turn when it starts; a screen whose answer comes back after another one started draws nothing,
// and a save made on a screen refreshes or moves on only while that screen is still the one shown.
function hcScreen() {
  // Navigation closes the drawer. A later paint of this screen must not
  // interrupt a search that the reader has opened in the meantime.
  shell.openList(false);
  const turn = ++hc.view;
  hc.patientIdentity = null;
  return () => turn === hc.view;
}
function hcMain(...nodes) {const page = el("div", null, "hc-page"); hc.page = page; page.append(...(hc.notice ? [noticeBar()] : []), ...nodes); shell.main(page);}
function chooseOperator() {
  const actor = $("hc-actor");
  actor.focus();
  try {actor.showPicker?.();} catch {} // Some browsers only allow opening the focused select directly.
}
function operatorPrompt() {
  return restrictToActor(el("button", null, "button choose-operator", {type: "button", onclick: chooseOperator},
    icon("user"), el("span", "操作者を選ぶ")), () => !hc.resident && !hc.actor);
}
function markPatient(patientId) {
  for (const button of $("patients").querySelectorAll(".patient")) {
    const picked = patientId != null ? button.dataset.patient === String(patientId)
      : hc.infoProject != null && button.dataset.infoProject === String(hc.infoProject);
    if (button.getAttribute("aria-current") === (picked ? "page" : "false")) continue;
    button.classList.toggle("selected", picked); button.setAttribute("aria-current", picked ? "page" : "false");
  }
}
// The same registry supplies deep links, keyboard tabs and the compact screen picker.
const OFFICE_SECTIONS = new Map([
  ["staff", ["職員", showStaff]], ["suggestions", ["候補", showSuggestions]], ["checks", ["予定チェック", showScheduleChecks]],
  ["urgent", ["急な訪問", showUrgentStaffing]], ["outputs", ["出力・実績", showOutputs]], ["stats", ["統計", showStats]],
  ["closing", ["締めの履歴", showClosingHistory]], ["settings", ["設定", showOfficeSettings]], ["system", ["システムの状態", showOfficeSystem]],
]);
function officeSection(key) {
  const requested = key || hc.officeSection;
  return OFFICE_SECTIONS.has(requested) ? requested : "staff";
}
function officePage(current, ...nodes) {
  const page = el("div", null, "office-page");
  const choices = [...OFFICE_SECTIONS].map(([key, [label]]) => [key, label]);
  const go = async key => {
    if (key === current) return;
    const focus = () => {
      if (hc.mode !== "office" || hc.officeSection !== key || document.activeElement !== document.body) return;
      const root = hc.page?.querySelector(".office-page");
      const compact = root?.querySelector(".office-switch select");
      const target = compact?.getClientRects().length ? compact : root?.querySelector('.tab[aria-selected="true"]');
      target?.focus({preventScroll: true});
    };
    const moving = setScreen("office", {section: key});
    focus();
    await moving;
    focus();
  };
  const strip = tabs(choices, current, go, {label: "事業所の画面", controls: "office-content"});
  const select = pickList(choices);
  select.value = current;
  select.onchange = () => {
    const next = select.value;
    select.value = current;  // The current name stays put if a draft prevents navigation.
    return go(next);
  };
  const picker = el("label", null, "office-switch", el("span", "事業所"), select);
  const body = el("div", null, "office-content", {id: "office-content", role: "tabpanel",
    "aria-label": OFFICE_SECTIONS.get(current)[0]}, ...nodes);
  page.append(strip, picker, body);
  return page;
}
function officeLoading(key) {
  const name = OFFICE_SECTIONS.get(key)[0];
  hcMain(officePage(key, el("p", `${name}を読み込んでいます…`, "state-note", {role: "status"})));
}
function officeReadProblem(key) {
  const [name, reload] = OFFICE_SECTIONS.get(key);
  hcMain(officePage(key, readProblem(`${name}を読み込めませんでした。`, null, reload)));
}

function showOffice(options = {}) {
  hc.officeSection = officeSection(options.section);
  return OFFICE_SECTIONS.get(hc.officeSection)[1]();
}

// One renderer for the directory and its compact sidebar. The register deliberately
// exposes only the existence of a link. Only the unified response supplies a visible room ID.
const DIRECTORY_STATES = {both: "連携済み", ledger: "ケアボードのみ", mcs: "MCSのみ", outside: "MCS閲覧範囲外", held: "MCS連携保留"};
function directoryState(person) {
  if (person.patient_id == null) return "mcs";
  if (person.mcs_state === "out_of_scope") return "outside";
  if (person.mcs_state === "on_hold") return "held";
  return person.project_id == null ? "ledger" : "both";
}
function patientChoice(person, unified) {
  const id = person.patient_id, picked = id != null ? id === hc.patient : person.project_id === hc.infoProject;
  const button = el("button", null, "patient hc-patient" + (picked ? " selected" : ""));
  button.type = "button";
  button.dataset.patient = id == null ? "" : String(id);
  if (id == null) button.dataset.infoProject = String(person.project_id);
  button.dataset.link = directoryState(person);
  button.setAttribute("aria-current", picked ? "page" : "false");
  const label = el("span", null, "patient-label", el("span", person.name, "patient-title"));
  if (person.kana) label.append(el("small", person.kana));
  if (unified && person.mcs_names?.length && visibleChannel(person)) {
    label.append(el("small", "MCS　" + person.mcs_names.join(" / ")));
  }
  const numbers = el("span", null, "patient-numbers");
  if (id != null) numbers.append(el("span", `患者ID ${id}`));
  if (unified && visibleChannel(person) && button.dataset.link !== "outside") numbers.append(el("span", mcsIds(person)));
  const notes = el("span", null, "chips hc-side-chips");
  const kind = button.dataset.link;
  notes.append(chip(DIRECTORY_STATES[kind], kind === "both" ? "info" : "muted"));
  if (person.link_kind === "facility_group") notes.append(chip("施設グループ", "info"));
  if (person.next_visit) notes.append(chip(`次回 ${dayLabel(person.next_visit.visit_date)}`, "planned"));
  if (person.status && person.status !== "active" && PATIENT_STATUS[person.status]) notes.append(chip(PATIENT_STATUS[person.status], "muted"));
  if (person.activity) {
    const {latest_at, message_count, waiting} = person.activity;
    if (latest_at != null) notes.append(chip(`最終投稿 ${shortDate(latest_at)}`, "muted"));
    else if (message_count) notes.append(chip("投稿日時不明", "muted"));
    if (waiting !== undefined) notes.append(chip(waiting == null ? "確認件数不明" : `確認 ${waiting}件`, waiting ? "warn" : "muted"));
  }
  const action = el("span", hc.mode.includes(".") ? hcScreens.definition(hc.mode)?.label : "患者情報",
    "patient-go", icon("chevron"));
  button.append(label, numbers, notes, action);
  button.onclick = () => {
    const opening = id == null ? openRoomInfo(person)
      : ledgerPatientScreen() ? showHcPatient(id) : openPatient(id);
    $("patient-name").focus({preventScroll: true});
    return opening;
  };
  return button;
}
function directoryActions(compact = false) {
  const add = el("button", "＋ 患者を登録", compact ? "sidebar-more" : "button button-primary");
  const bulk = el("button", compact ? "MCS との対応付けをまとめて確認" : "MCSの対応付け", compact ? "sidebar-more" : "button");
  const board = el("button", "直近7日の変化", "button", {type: "button",
    onclick: () => setScreen("patients", {section: "board"})});
  if (!compact) for (const [button, symbol, short] of [[add, "plus", "登録"], [bulk, "link", "対応付け"], [board, "visits", "7日間"]]) {
    const label = button === add ? "患者を登録" : button.textContent;
    button.setAttribute("aria-label", label);
    button.replaceChildren(icon(symbol), el("span", label, "long-action"), el("span", short, "short-action"));
  }
  add.type = bulk.type = "button";
  add.onclick = () => openNewHcPatient();
  bulk.onclick = () => setScreen("patients", {section: "links"});
  return compact ? [add, bulk] : [board, bulk, add];
}
const LEDGER_SEARCH_LIMIT = 100;
const DIRECTORY_CHUNK = 48;
// Keep the first paint small. Between frames, use spare time for more than one
// chunk so returning to a patient near the end doesn't cost one frame per chunk.
function continuePatientRows(next) {
  function resume(deadline) {
    const until = batchNow() + 6;
    do {
      if (!next()) return;
    } while (batchNow() < until && (!deadline || deadline.timeRemaining() > 2));
    continuePatientRows(next);
  }
  if (typeof requestIdleCallback === "function") requestIdleCallback(resume, {timeout: 150});
  else setTimeout(resume, 16);
}
function patientDirectoryIndex(rows, unified) {
  // Only names and IDs already visible in this directory, never a hidden link.
  return rows.map(person => {
    const kind = directoryState(person);
    const ids = person.patient_id == null ? [] : [String(person.patient_id)];
    const names = [directoryKey(person.name + " " + (person.kana || ""))];
    if (unified && (kind === "both" || kind === "mcs") && visibleChannel(person)) {
      ids.push(...channelIds(person).map(String));
      for (const alias of person.mcs_names || []) names.push(directoryKey(alias));
    }
    return {person, ids, names};
  });
}
// Keep the existing search on a trip into a patient record. A return to the full
// directory still refreshes the data. No name or search term goes into the URL.
function patientListTransition(screen, options) {
  if (screen !== "patients" || hc.mode !== "patients" || !hc.enabled || options.invalidTarget || closingSession) return {};
  const directory = $("patients").querySelector(".directory-feedback")?.directory;
  if (!directory?.unified || !directory.current() || !directory.sameReader()) return {};
  if (options.openRoom || options.openInfo || options.fromPatient || options.section === "board") {
    return {keep: !$("patients").getAttribute("aria-busy") && directory.matches($("patient-search").value.trim())};
  }
  if (options.patient != null || options.project != null || options.section || options.newPatient || options.item) return {};
  return {position: {patient: hc.patient, project: hc.patient == null ? hc.infoProject : state.project,
    filter: directory.filter(), indexed: directory.indexed}};
}
function returnToDirectoryRow(target) {
  // A reader may already have started typing or scrolling while the next batch was being drawn.
  const active = document.activeElement;
  if (!target || !document.body.dataset.directory || scroller().scrollTop > 2 ||
      (active && active !== document.body && active !== $("patient-name"))) return;
  target.focus({preventScroll: true});
  target.scrollIntoView({block: "center", inline: "nearest"});
}
function renderHcPatients(loaded, unified, query, {typed = query, selected = "all", position = null} = {}) {
  const filters = $("directory-filter"), count = $("directory-count");
  const pick = el("select"); pick.setAttribute("aria-label", "連携状態で絞り込み");
  const scope = hc.scopeResolved, user = hc.user, groups = new Map(), controls = [];
  const source = state.generation, actor = hc.actor;
  const index = query ? null : patientDirectoryIndex(loaded, unified);
  let rows = loaded, text = query, confirmed = Boolean(query), partialId = partialPatientId(query);
  function groupRows() {
    groups.clear();
    groups.set("all", rows);
    for (const person of rows) {
      const key = directoryState(person);
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(person);
    }
  }
  groupRows();
  const entry = person => patientChoice(person, unified);
  const empty = el("div", null, "empty directory-feedback");
  const current = () => directory.request === hc.request && scope === hc.scopeResolved && user === hc.user &&
    !closingSession && empty.isConnected;
  const directory = {request: hc.request, preview, confirm, current, unified, indexed: !!index, filter: () => pick.value || "all",
    sameReader: () => actor === hc.actor && source === state.generation && !pendingSnapshotGeneration,
    matches: value => value === text && partialId === partialPatientId(value)};
  empty.directory = directory;
  const reset = clearPatientSearch(() => query ? loadHcPatients() : preview(""));
  const mounted = [];
  let shown = [], generation = 0;
  function updateCount(which) {
    const prefix = which === "all" ? "" : DIRECTORY_STATES[which] + "　";
    const label = confirmed ? "検索結果　" : text ? "一覧内　" : "";
    const visible = groups.get(which)?.length || 0;
    count.textContent = `${label}${prefix}${visible}人`;
    $("patient-count").textContent = String(visible);
  }
  // A submit still checks the live directory. Keep the current index and focus only
  // when the entire answer (including links and visits) matches the preview in order.
  function confirm(value, result) {
    // A constrained scope can lose members outside the submitted result.
    if (!index || !current() || hc.scope !== "all" || !directory.sameReader() ||
        !directory.matches(value) || result.length !== rows.length || JSON.stringify(result) !== JSON.stringify(rows)) return false;
    confirmed = true;
    updateCount(directory.filter());
    return true;
  }
  const show = which => {
    if (!current()) return;
    for (const filter of filters.querySelectorAll("button")) filter.setAttribute("aria-pressed", String(filter.dataset.link === which));
    pick.value = which;
    filters.dataset.filtered = String(which !== "all");
    const matches = groups.get(which) || [];
    const visible = matches.length, turn = ++generation;
    let keep = 0;
    while (keep < mounted.length && shown[keep] === matches[keep]) ++keep;
    while (mounted.length > keep) mounted.pop().remove();
    shown = matches;
    $("patients").scrollTop = 0;
    // Make the first screen interactive now. Prepare the rest between interactions, with
    // no more server requests. A filter, search, sign-out or screen change supersedes this pass.
    function next() {
      if (turn !== generation || !current()) return;
      const people = matches.slice(mounted.length, mounted.length + DIRECTORY_CHUNK);
      const items = people.map(entry);
      empty.before(...items);
      mounted.push(...items);
      if (turn === 1 && !document.body.dataset.directory && document.body.classList.contains("list-open") &&
          items.some(item => item.getAttribute("aria-current") === "page") && !$("patients").scrollTop) {
        revealSidebarPatient();
      }
      if (position && turn === 1 && directory.matches($("patient-search").value.trim())) {
        const row = people.findIndex(person => person.patient_id === position.patient &&
          (position.project == null ? position.patient != null : person.project_id === position.project));
        if (row >= 0) returnToDirectoryRow(items[row]);
      }
      return mounted.length < visible;
    }
    if (mounted.length < visible && next()) continuePatientRows(next);
    updateCount(which);
    empty.hidden = visible > 0;
    if (!visible) {
      if (which !== "all" && rows.length) {
        const include = el("button", `連携状態を問わず表示（${rows.length}人）`, "button", {type: "button"});
        include.onclick = () => {
          if (!current() || turn !== generation) return;
          show("all");
          mounted[0]?.focus();
        };
        empty.replaceChildren(el("p", `「${DIRECTORY_STATES[which]}」に該当する患者はいません。`), include);
      } else {
        const ids = unified ? "患者ID・MCS ID" : "患者ID";
        const hint = hasIdTerm(text) ? (partialId ? `${ids}を確認してください。` : "IDの一部で探すには「ID部分一致」を選んでください。")
          : `氏名・フリガナの一部か、${ids}の全桁で検索してください。`;
        empty.replaceChildren(el("p", text ? "条件に合う患者が見つかりません。" + hint
          : "この範囲に該当する患者はいません。"));
      }
      if (text) empty.append(reset);
    } else if (empty.firstChild) empty.replaceChildren();
    if (turn > 1 && document.body.dataset.directory && document.body.classList.contains("pin-directory") && scroller().scrollTop > 2) {
      $("patients").scrollIntoView({block: "start", inline: "nearest"});
    }
  };
  // The callback belongs to these rows. Replacing the list also discards the index.
  function preview(value) {
    if (directory.matches(value) || !current()) return;
    // A submitted search may only contain a subset. On the next edit get the scoped directory once.
    if (!index) return loadHcPatients({searchMode: "input"});
    confirmed = false;
    text = value;
    partialId = partialPatientId(value);
    const terms = text.split(/\s+/).filter(Boolean).map(directoryKey);
    rows = terms.length ? index.filter(({names, ids}) =>
      terms.every(term => names.some(name => name.includes(term)) || (partialId ? ids.some(id => id.includes(term)) : ids.includes(term)))
    ).map(item => item.person) : loaded;
    groupRows();
    for (const {key, badge, option, label} of controls) {
      const n = groups.get(key)?.length || 0;
      badge.textContent = String(n);
      option.textContent = `${label} ${n}人`;
    }
    show(directory.filter());
  }
  filters.replaceChildren();
  for (const [key, label] of [["all", "すべて"], ...Object.entries(DIRECTORY_STATES)]) {
    const n = groups.get(key)?.length || 0;
    const keep = selected !== "all" && (key === "all" || key === selected);
    if (!keep && (!n || (key !== "all" && n === rows.length))) continue;
    const badge = el("span", String(n)), filter = el("button", label, "directory-choice", badge);
    filter.type = "button"; filter.dataset.link = key;
    filter.onclick = () => show(key);
    filters.append(filter);
    const short = key === "outside" ? "範囲外" : label, option = new Option(`${short} ${n}人`, key);
    controls.push({key, badge, option, label: short});
    pick.append(option);
  }
  if (filters.children.length < 2) filters.replaceChildren();
  else {pick.onchange = () => show(pick.value); filters.append(pick);}
  $("patients").replaceChildren(empty, ...directoryActions(true));
  pick.value = selected;
  if (typed !== query) preview(typed);
  else show(selected);
}
// Each caller chooses its own search terms. A form on an open patient
// must never inherit a filter entered in the sidebar.
async function readPatientRows({unified = false, q = "", partialId = false, onImport = null, filters = null} = {}) {
  const params = unified ? {q} : {q, directory: "1"};
  if (unified && filters) {
    if (filters.sort !== "name") params.sort = filters.sort;
    if (filters.filter) params.filter = filters.filter;
    if (filters.station) params.station = filters.station;
  }
  if (partialId) params.partial_id = 1;
  const data = await api(unified ? "people" : "hc/patients", scopeParams(params));
  if (!Array.isArray(data?.items)) throw new Error("患者一覧の応答を読み取れませんでした。");
  if (!unified) return scopedRows(data.items, "patient");
  onImport?.(data.patient_import);
  // A shared MCS room may include patients outside the selected unit.
  return data.items.filter(row => row.patient_id != null ? scopeAllowsPatient(row.patient_id) : scopeAllowsProject(row.project_id));
}
async function loadHcPatients({searchMode, position = null} = {}) {
  const unified = hc.enabled && hc.mode === "patients";
  const search = $("patient-search"), initial = search.value.trim(), initialPartial = partialPatientId(initial);
  // Returning to an indexed directory refreshes that same scoped list once.
  // Apply the current text locally instead of needing a second GET on the next edit.
  const q = searchMode === "input" || position?.indexed ? "" : initial;
  const partialId = partialPatientId(q);
  const queryChanged = () => search.value.trim() !== q || partialPatientId(q) !== partialId;
  const active = searchMode && $("patients").querySelector(".directory-feedback")?.directory;
  const directory = active?.unified === unified && active.current() ? active : null;
  // Keep matching rows on screen during an explicit submit. Other reads discard them immediately.
  const confirming = searchMode === "submit" && q && directory?.matches(q);
  const request = ++hc.request;
  clearSearchError(search);
  if (confirming) directory.request = request;
  else {
    $("patients").replaceChildren(el("p", "患者一覧を読み込んでいます。", "empty"));
    $("patient-count").textContent = "";
    $("directory-filter").replaceChildren();
  }
  $("patients").setAttribute("aria-busy", "true");
  $("directory-count").textContent = confirming ? "検索中…" : "読み込み中…";
  $("more-patients").hidden = true;
  try {
    // Switching from MCS or the combined list changes maxlength without
    // changing the text already in the field. Never submit a shortened name.
    if (!unified && [...q].length > LEDGER_SEARCH_LIMIT) {
      hc.patients = [];
      $("directory-count").textContent = "";
      const hint = el("p", `患者情報の検索語は${LEDGER_SEARCH_LIMIT}字以内にしてください。`,
        "", {id: "patient-query-error", role: "alert"});
      search.setAttribute("aria-invalid", "true");
      search.setAttribute("aria-describedby", hint.id);
      $("patients").replaceChildren(el("div", null, "empty", hint, clearPatientSearch(loadHcPatients)), ...directoryActions(true));
      return false;
    }
    let imported;
    const rows = await readPatientRows({unified, q, partialId, filters: unified ? patientFilters() : null,
      onImport: status => {imported = status;}});
    if (request !== hc.request) return;
    const typed = search.value.trim();
    if (q && queryChanged()) return confirming ? false : loadHcPatients({searchMode: "input"});
    if (!confirming || imported?.state === "unavailable" || imported?.deferred || !directory.confirm(q, rows)) {
      if (unified) hc.people = rows;
      else hc.patients = rows;
      const unchanged = typed === initial && partialPatientId(typed) === initialPartial;
      renderHcPatients(rows, unified, q, {typed, selected: directory?.filter() || position?.filter,
        position: unchanged ? position : null});
    }
    $("patients").querySelector(".directory-import")?.remove();
    if (imported?.state === "unavailable") {
      $("patients").prepend(el("p", "MCSからの患者登録を確認できません。自動で再試行します。", "state-note directory-import", {role: "status"}));
    } else if (imported?.deferred && hc.scope === "all" && !q) {
      $("patients").prepend(el("p", `MCSからの自動登録を${imported.deferred}件保留しています。カルテID、氏名、対応付けを確認してください。`, "state-note directory-import", {role: "status"}));
    }
    return true;
  } catch (error) {
    if (request !== hc.request) return;
    if (confirming && directory.current() && (queryChanged() || !directory.matches(q))) return false;
    if (unified) hc.people = [];
    else hc.patients = [];
    $("directory-filter").replaceChildren();
    $("patient-count").textContent = ""; $("directory-count").textContent = "";
    $("patients").replaceChildren(readProblem("患者一覧を読み込めませんでした。", error, loadHcPatients), ...directoryActions(true));
    return false;
  } finally {
    if (request === hc.request) $("patients").removeAttribute("aria-busy");
  }
}
// Other modules use a care-board-only picker. The patient screen always uses the shared directory.
const ledgerPatients = () => hc.enabled && hc.mode === "patients"
  ? hc.people.filter(person => person.patient_id != null) : hc.patients;
// The open chart and the latest sidebar search can name different people.
function ledgerPatient(id) {
  if (!scopeAllowsPatient(id)) return null;
  if (hc.patient === id && hc.patientIdentity?.patient_id === id) return hc.patientIdentity;
  return ledgerPatients().find(row => row.patient_id === id);
}
// A room and a patient record share a sidebar but have different detail controls.
const ledgerPatientScreen = () => hc.mode.includes(".") || (hc.mode === "patients" && hc.patientView !== "mcs");
function openNewHcPatient() {
  if (ledgerPatientScreen()) return showHcPatient(null);
  return setScreen("patients", {newPatient: true});
}
// Module screens can open their own chart tab. The patient directory still opens the sheet.
function defaultPatientTab() {
  return modulePatientTabs().find(([key]) => key === hc.mode)?.[0] || "sheet";
}
function showHcPatient(patientId, tab = defaultPatientTab(), section = "", onShown = null) {
  if (hasEditors(hc.page)) return leaveEditors(hc.page, () => showHcPatient(patientId, tab, section, onShown));
  const current = hcScreen();
  if (patientId == null || patientId !== hc.patient || tab === "profile" && hc.notice?.tone === "done") hc.notice = null;
  if (patientId != null && (!Number.isSafeInteger(patientId) || patientId <= 0 || !scopeAllowsPatient(patientId))) {
    stopPatientReads();
    hc.patient = null; closeDetail(); markPatient(null);
    shell.heading("患者を確認できません");
    const open = el("button", "患者の一覧を開く", "button hc-phone-only");
    open.type = "button"; open.onclick = () => shell.openList(true, open);
    hcMain(el("p", "指定された患者は選んだ範囲に見つかりません。患者の範囲を確かめるか、一覧から選び直してください。", "state-note"), open);
    return;
  }
  if (patientId == null) stopPatientReads();
  else startPatientReads({defer: patientId !== hc.patient});
  hc.patient = patientId; hc.patientSection = null; hc.infoProject = null; closeDetail(); markPatient(patientId);
  scroller().scrollTop = 0;
  if (ledgerPatientScreen()) writeScreenHash();
  if (patientId == null) return newPatient(current);
  if (tab === "profile" && (hc.readOnly || !hc.enabled)) tab = "sheet";
  // Keep navigation usable on the same chart. Drop the old content and all
  // actions tied to a particular response, even when the tab strip survives.
  const listed = ledgerPatients().find(row => row.patient_id === patientId);
  const strip = $("heading-actions").firstElementChild;
  const keep = strip?.selectPatientTab?.(patientId, tab);
  const name = keep ? $("patient-name").textContent : listed?.name || "患者";
  shell.heading(name, keep ? $("patient-meta").textContent : "患者情報", [], keep ? [strip] : [], `患者ID ${patientId}`);
  hcMain(el("p", "読込中…", "empty", {role: "status"}));
  return drawPatient(patientId, tab, current, section, listed).catch(() => {
    if (!current()) return;
    if (!hc.patientIdentity) shell.heading(listed?.name || "患者", "患者情報", [], [patientTabs(patientId, tab)], `患者ID ${patientId}`);
    const subject = tab === "timeline" ? "MCSの投稿" : "患者情報";
    hcMain(readProblem(`${subject}を読み込めませんでした。`, null,
      () => current() && openPatientTab(patientId, tab, section)));
  }).then(() => {
    if (current() && hc.patient === patientId) onShown?.(tab);
  });
}
function modulePatientTabs() {
  const enabled = name => hc.meta.modules?.some(module => module.name === name);
  return Object.entries(hc.modules)
    .filter(([name]) => enabled(name))
    .map(([, view]) => view.patientTab)
    .filter(tab => tab?.key && tab?.label && tab?.render)
    .map(tab => [tab.key, tab.label, tab.render])
    .filter(([key]) => !["timeline", "sheet", "visits", "edit"].includes(key));
}
function openPatientTab(patientId, tab, section = "") {
  return showHcPatient(patientId, tab, section, focusPatientTab);
}
function focusPatientTab(tab) {
  const active = $("heading-actions").querySelector(".tab[aria-selected=true]");
  if (document.activeElement !== document.body && document.activeElement !== active) return;
  const retry = hc.page?.querySelector(":scope > .read-problem > button");
  const target = retry || (tab === "profile" ? hc.page?.querySelector(".tab[aria-selected=true]") : active);
  if (!target) return;
  // On a short screen the tabs can scroll away when the latest post opens.
  const last = tab === "timeline" && $("timeline").lastElementChild;
  if (last && target.getBoundingClientRect?.().bottom <= 0) return focusPostStart(last);
  target.focus({preventScroll: true});
  if (retry || !$("page-sub").classList.contains("pinned")) {
    target.scrollIntoView({block: "nearest", inline: "nearest"});
  }
}
function patientTabs(patientId, tab, projectId = null) {
  const modules = modulePatientTabs().map(([key, label]) => [key, label]);
  const items = [
    ...modules.filter(([key]) => key === hc.mode),
    ["sheet", "患者情報"],
    ...(projectId || tab === "timeline" ? [["timeline", "MCS投稿"]] : []),
    ["visits", "訪問・業務"], ["edit", "登録内容"],
    ...modules.filter(([key]) => key !== hc.mode),
  ];
  const existing = $("heading-actions").firstElementChild;
  if (existing?.selectPatientTab?.(patientId, tab, items)) return existing;
  const strip = tabs(items, tab, key => {
    if (key !== tab) return openPatientTab(patientId, key);
  }, {label: "患者情報の切り替え"});
  const {mode, scopeResolved, user, actor} = hc, generation = state.generation;
  strip.selectPatientTab = (id, next, choices) => {
    if (id !== patientId || mode !== hc.mode || scopeResolved !== hc.scopeResolved || user !== hc.user ||
        actor !== hc.actor || generation !== state.generation || closingSession || !items.some(([key]) => key === next)) return false;
    // A newly verified room or a change in available modules can change the
    // tab set. Never preserve a link that the current response no longer offers.
    if (choices && (items.length !== choices.length ||
        items.some(([key, label], i) => key !== choices[i][0] || label !== choices[i][1]))) return false;
    if (tab !== next) {
      tab = next;
      items.forEach(([key], i) => {
        const button = strip.children[i];
        button.setAttribute("aria-selected", String(key === tab));
        button.tabIndex = key === tab ? 0 : -1;
      });
    }
    return true;
  };
  strip.classList.add("patient-tabs");
  strip.addEventListener("focusin", event => revealTab(strip, event.target, 8));
  return strip;
}
function patientHeading(patient, tab, projectId = null) {
  hc.patientIdentity = {patient_id: patient.patient_id, name: patient.name};
  const years = patient.birth_date ? age(patient.birth_date) : null;
  const meta = [patient.kana, patient.birth_date && `${patient.birth_date}生${years == null ? "" : `（${years}歳）`}`].filter(Boolean).join(" · ");
  if (tab === "profile") {
    const back = el("button", null, "button", {type: "button", onclick: () => openPatientTab(patient.patient_id, "sheet")},
      icon("close"), el("span", "患者情報へ戻る"));
    shell.heading(patient.name, meta, [], [el("h2", "患者情報を編集", "profile-heading"), back], `患者ID ${patient.patient_id}`);
    shell.fitReadingArea?.();
    return;
  }
  const chips = patient.status !== "active" && PATIENT_STATUS[patient.status] ? [chip(PATIENT_STATUS[patient.status], "muted")] : [];
  chips.push(...facilityReturnAction(patient.patient_id));
  if (tab !== "sheet" && typeof patientComposeAction === "function" && hc.enabled && !hc.readOnly) {
    for (const task of [false, true]) chips.push(restrictToActor(patientComposeAction(task, patient), notifEnabled));
  }
  shell.heading(patient.name, meta, chips, [patientTabs(patient.patient_id, tab, projectId)], `患者ID ${patient.patient_id}`);
  if (tab === "sheet" && hc.enabled && !hc.readOnly) {
    const edit = $("patient-edit");
    edit.hidden = false;
    edit.title = "患者情報を編集";
    edit.onclick = () => openPatientTab(patient.patient_id, "profile");
  }
  shell.fitReadingArea?.();
}
function showPatientTimeline(patientId, room, current, first) {
  hcMain();
  const linked = channel => current() && hc.patient === patientId && sameChannel(channel, room) &&
    channelIds(room).every(scopeAllowsProject);
  const action = (target, label) => el("button", label, "button", {type: "button",
    onclick: () => linked(room) && openPatientRoom(patientId, room, target).catch(fail)});
  $("patient-chips").prepend(action("context", "患者背景"), action("search", "投稿を検索"));
  if (room.kind === "facility_group") $("patient-chips").prepend(chip("施設で共有する部屋", "warn"));
  async function readPage(cursor) {
    if (!cursor) return first;
    const data = await patientApi("hc/sheet-timeline", scopeParams({patient: patientId, project: room.project_id, cursor}));
    if (!current()) return null;
    if (data.patient?.patient_id === patientId && linked(data.mcs)) return data.timeline;
    showNotice("MCSとの紐付けを確認できないため、患者情報に戻りました。");
    await openPatientTab(patientId, "sheet");
    return null;
  }
  // Details live on this timeline. Even a later page of attachments must go through the patient link.
  async function readPost(kind, {project, message, cursor, section, page}, signal) {
    const part = kind === "panel" ? section : kind;
    if (!linked(room) || !channelIds(room).includes(project)) throw new Error("患者の部屋を確認できません。");
    const result = await patientApi("hc/sheet-post", scopeParams({patient: patientId, project, message, part, cursor, page}), signal);
    if (result.patient_id !== patientId || !linked(result.mcs) || result.data?.project_id !== project) {
      throw new Error("患者と投稿元を照合できませんでした。タイムラインを開き直してください。");
    }
    return result.data;
  }
  return loadTimeline({room, current, readPage, readPost});
}
// Draws one patient within the screen turn `current`; a failed read throws so the caller decides how to say so.
async function drawPatient(patientId, tab, current, section = "", listed = null) {
  const params = {patient: patientId};
  if (["profile", "edit", "visits"].includes(tab)) params[tab === "edit" ? "register" : tab] = "1";
  const primary = tab === "timeline" ? patientApi("hc/sheet-timeline", scopeParams(params))
    : patientApi(tab === "sheet" ? "hc/sheet" : "hc/patient", params);
  // Only the selected patient's known room. A long MCS history must never block the basic sheet.
  const pending = tab === "sheet" && listed?.project_id && scopeAllowsProject(listed.project_id)
    ? {project: listed.project_id, result: readSheetBrief(patientId, listed.project_id)} : null;
  const [data, schema] = await Promise.all([
    primary,
    tab === "profile" ? loadProfileFields() : null,
  ]);
  if (!current()) return;
  if (data.patient?.patient_id !== patientId) throw new Error("患者を照合できませんでした。");
  const ids = channelIds(data.mcs);
  const room = ids.length && ids.every(scopeAllowsProject) ? data.mcs : null;
  if (tab === "profile" && !profileMatches(data.patient, schema)) throw new Error("患者情報を照合できませんでした。");
  if (tab === "timeline" && !room) return drawPatient(patientId, "sheet", current);
  patientHeading(data.patient, tab, room?.project_id);
  if (tab === "timeline") return showPatientTimeline(patientId, room, current, data.timeline);
  const moduleTab = modulePatientTabs().find(([key]) => key === tab)?.[2];
  const content = tab === "sheet" ? sheetView(data, current, pending)
       : tab === "profile" ? patientEditor(data.patient, schema, current, section)
       : tab === "visits" ? patientVisitSection(data.patient, current, "訪問・業務", registerReader(data.register)).card
       : moduleTab ? await moduleTab(patientId, current, data) : registerView(patientId, data, current);
  if (!current()) return;
  hcMain(content);
  hc.page.reloadForActor = () => showHcPatient(patientId, tab, section);
  if (tab === "edit" && section) focusRegisterSection(content.querySelector(`[data-register-section="${section}"]`));
}
async function newPatient(current) {
  shell.heading("新しい患者", "患者情報");
  hcMain(el("p", "読込中…", "empty"));
  const schema = await loadProfileFields().catch(() => null);
  if (!current()) return;
  if (!schema) {
    hcMain(readProblem("登録項目を読み込めませんでした。", null, () => showHcPatient(null)));
    return;
  }
  hcMain(patientEditor(null, schema, current));
  hc.page.reloadForActor = () => showHcPatient(null);
}

// ---------- キーパーソン ----------
// The active key persons in contact order; the ledger keeps ended rows but the screens order by actives.
function keypersonEntries(patient) {
  return (patient.keypersons || []).filter(row => row.active).sort((a, b) => a.contact_order - b.contact_order);
}
function keypersonNode(row) {
  return withPhone(personText(row.name, row.relation) || "キーパーソン（氏名未登録）", row.phone);
}
// The first person is the contact; when there are several, opening the entry lists everyone in order.
function keypersonContact(patient) {
  const entries = keypersonEntries(patient);
  if (!entries.length) return null;
  if (entries.length === 1) return keypersonNode(entries[0]);
  const detail = el("details", null, "hc-keypersons"), summary = el("summary");
  summary.append(keypersonNode(entries[0]));
  detail.append(summary);
  entries.forEach((row, index) => {
    const line = el("p", null, "hc-keyperson-line");
    line.append(el("span", `${index + 1}番 `, "hc-quiet"), keypersonNode(row));
    const roles = (row.roles || []).map(code => KEYPERSON_ROLES[code] || code);
    if (roles.length) line.append(el("span", `（${roles.join("・")}）`, "hc-quiet"));
    detail.append(line);
  });
  return detail;
}
// Rows you can add to inside the patient registration form; collect() reads the filled rows in order.
// Inputs are prefixed so they never collide with the patient's own fields.
function keypersonsEditor() {
  const box = el("fieldset", null, "hc-group hc-keyperson-editor"), grid = el("div");
  const add = el("button", null, "button", {type: "button"}, icon("plus"), el("span", "キーパーソンを追加"));
  const hint = el("p", null, "hc-quiet", {role: "status"});
  box.append(el("legend", "キーパーソン"), hint, grid, add,
    actionHelp("キーパーソン", "連絡する順に追加します。優先連絡先に選ぶと、1番の人の電話番号を使います。"));
  let preferred = false, submitted = [];
  function renumber() {
    const rows = [...grid.children];
    rows.forEach((line, index) => {
      line.firstChild.textContent = `連絡順　${index + 1}番`;
      const drop = line.querySelector("button"), first = preferred && index === 0;
      drop.setAttribute("aria-label", `キーパーソン${index + 1}番を外す`);
      drop.disabled = first && rows.length === 1;
      requiredField(line.querySelector('[name="kp-phone"]'), first);
    });
    add.disabled = rows.length >= 10;
    hint.textContent = (preferred ? "1番の人の氏名と電話番号が必要です。" : "")
      + (add.disabled ? "登録できるのは10人までです。" : "");
  }
  function addRow(focus) {
    if (add.disabled) return;
    const line = el("fieldset", null, "hc-keyperson-row hc-group-fields", el("legend"));
    for (const item of KEYPERSON_FORM) {
      const node = field(item, null, "keyperson");
      if (item[2] !== "keyperson-roles") node.querySelector("input").name = `kp-${item[0]}`;
      line.append(node);
    }
    const drop = el("button", "この人を外す", "text-button", {type: "button"});
    drop.onclick = () => {
      const next = line.nextElementSibling;
      line.remove(); renumber();
      box.dispatchEvent(new Event("change", {bubbles: true}));
      (next?.querySelector('[name="kp-name"]') || add).focus();
    };
    line.append(drop); grid.append(line); renumber();
    if (focus) line.querySelector('[name="kp-name"]').focus();
  }
  add.onclick = () => addRow(true);
  function prefer(enabled) {
    preferred = enabled;
    if (preferred && !grid.firstChild) addRow(false);
    else renumber();
  }
  function collect(form, values) {
    const issues = [], entries = [];
    submitted = [];
    for (const line of grid.children) {
      const entry = formValues(line, KEYPERSON_FORM, "kp-");
      const hasValue = Object.values(entry).some(value => Array.isArray(value) ? value.length : value.trim());
      if (!hasValue && !preferred && grid.children.length === 1) continue;
      entries.push(entry); submitted.push(line);
      const prefix = `キーパーソン${entries.length}番　`;
      if (!entry.name.trim()) issues.push({prefix, input: line.querySelector('[name="kp-name"]'), text: "氏名を入力してください。"});
      if (preferred && entries.length === 1 && !entry.phone.trim()) {
        issues.push({prefix, input: line.querySelector('[name="kp-phone"]'), text: "優先連絡先の電話番号を入力してください。"});
      }
    }
    if (entries.length) values.keypersons = entries;
    return issues;
  }
  return {node: box, collect, prefer, row: index => submitted[index - 1]};
}
// One patient's key persons on the ledger tab: add rows, edit, reorder by one step, deactivate. No row is deleted.
function contactLabel(row, position = null) {
  if (!row) return "登録なし";
  const name = personText(row.name, row.relation) || "氏名未登録";
  return el("span", null, "review-contact", el("span", position ? `${position}番　${name}` : name),
    el("bdi", row.phone || "電話未登録"));
}
function contactChange(patient, entries, index, shift) {
  const row = entries[index], next = [...entries];
  const remove = !shift;
  if (remove) next.splice(index, 1);
  else [next[index], next[index + shift]] = [next[index + shift], next[index]];
  const preferred = patient.preferred_contact === "keyperson";
  const fields = [patientRef(patient)];
  if (index || !remove) fields.push(["対象", contactLabel(row, index + 1)]);
  if (entries[0] !== next[0]) {
    if (preferred && !/[0-9０-９]/.test(next[0]?.phone || "")) {
      return {notice: next.length ? "1番の人に電話番号が必要です。先に繰り上がる人の電話番号を登録してください。" :
        "この人が優先連絡先です。電話番号のある人を追加するか、基本情報で優先連絡先を変更してください。"};
    }
    fields.push(["現在の1番", contactLabel(entries[0])], ["変更後の1番", contactLabel(next[0])]);
  } else fields.push(["変更後の1番", contactLabel(next[0])]);
  if (!remove) fields.push(["変更後の順番", el("ol", null, "review-contacts",
    next.map((item, i) => el("li", null, "", contactLabel(item, i + 1))))]);
  const impact = preferred && entries[0] !== next[0] ? "1番の人が優先連絡先になります。" : "";
  const expected_contacts = {preferred: patient.preferred_contact, order: entries.map(item => [item.keyperson_id, item.version])};
  return {
    op: remove ? "keyperson.deactivate" : "keyperson.reorder",
    body: remove ? {id: row.keyperson_id, expected_version: row.version, expected_contacts} :
      {patient: patient.patient_id, keypersons: next.map(item => item.keyperson_id), expected_contacts},
    review: {title: remove ? "キーパーソンの登録を終了しますか" : "連絡する順番を変えますか", fields,
      description: impact + (remove ? "連絡先の一覧から外れます。記録は残ります。" : ""), accept: remove ? "登録を終了" : "順番を変更"},
    saved: remove ? "キーパーソンの登録を終了しました。" : "連絡する順番を変更しました。",
  };
}
function renderKeypersons(patient, contacts, reload) {
  const entries = keypersonEntries({keypersons: contacts}), ended = contacts.filter(row => !row.active);
  const rows = entries.map((row, index) => {
    const title = el("h4", null, "", chip(`${index + 1}番`, index ? "muted" : "info"), keypersonNode(row));
    const item = el("article", null, index ? "contact-entry" : "contact-entry contact-first", title);
    const roles = (row.roles || []).map(code => KEYPERSON_ROLES[code] || code);
    if (roles.length) item.append(el("p", roles.join("・"), "hc-quiet"));
    if (row.note) item.append(el("p", row.note, "hc-note"));
    const edit = adder("編集", () => {
      const form = recordForm("keyperson", KEYPERSON_FORM, row, reload);
      if (!index) requiredField(form.querySelector('[name="phone"]'), patient.preferred_contact === "keyperson");
      return form;
    });
    const actions = recordActions(`${index + 1}番の連絡先の操作`, reload);
    const change = (amount, text) => {
      const btn = el("button", text, "text-button", {type: "button"});
      btn.onclick = () => actions.submit(() => contactChange(patient, entries, index, amount));
      actions.controls.append(btn);
    };
    actions.controls.append(edit.button);
    if (index) change(-1, "1つ前へ");
    if (index < entries.length - 1) change(1, "1つ後へ");
    change(0, "登録を終了");
    item.append(actions.box, edit.area);
    return item;
  });
  if (!entries.length) rows.push(el("p", "現在のキーパーソンは未登録です。", "hc-quiet"));
  if (entries.length === 10) rows.push(el("p", "登録上限の10人に達しました。", "hc-quiet"));
  if (ended.length) rows.push(el("details", null, "clinical-history", el("summary", `登録を終了した人　${ended.length}人`),
    ended.map(row => el("p", personText(row.name, row.relation) || "氏名未登録"))));
  return rows;
}
function keypersonSection(patient, current) {
  return patientRecordSection(patient, current, {key: "keypersons", title: "キーパーソン", label: "＋ キーパーソンを登録する",
    render: renderKeypersons, limit: entries => entries.filter(row => row.active).length >= 10,
    sync: (saved, latest) => {saved.preferred_contact = latest.preferred_contact;},
    makeForm: saved => recordForm("keyperson", KEYPERSON_FORM, null, saved, {fixed: {patient_id: patient.patient_id}})});
}

// ---------- 訪問時の情報 ----------
function preferredContact(patient, keyperson = keypersonContact(patient)) {
  const preferred = patient.preferred_contact;
  // The preferred contact is the entry it names, never another entry's number: 施設・その他 alone use contact_phone.
  return preferred === "patient" ? withPhone("本人", patient.phone)
    : preferred === "keyperson" ? keyperson || el("span", "キーパーソン 未登録", "hc-quiet")
    : CONTACTS[preferred] ? withPhone(CONTACTS[preferred], patient.contact_phone) : null;
}
function contactPairs(patient) {
  const preferred = patient.preferred_contact, keyperson = keypersonContact(patient);
  const reach = preferredContact(patient, keyperson);
  const place = [patient.postal_code && `〒${patient.postal_code}`, patient.address].filter(Boolean).join(" ");
  const residency = patient.current_residency;
  const placeRows = residency?.label
    ? [["今の入居先", residency.label], ["本人の住所", place]]
    : [["住所", [place, patient.residence].filter(Boolean).join("\n")]];
  return [...placeRows, ["優先連絡先", reach],
    ["本人電話", preferred !== "patient" && patient.phone ? telLink(patient.phone) : null],
    ["キーパーソン", preferred !== "keyperson" ? keyperson : null],
    ["連絡しやすい時間", patient.contact_note], ["アクセス", patient.access_note]];
}
function visitItem(visit, big = false) {
  const item = el("div", null, big ? "sheet-visit sheet-visit-next" : "sheet-visit"), head = el("div", null, "sheet-visit-head");
  head.append(el("span", big ? longDay(visit.visit_date) : dayLabel(visit.visit_date), "sheet-visit-date"));
  if (visit.start_time) head.append(el("span", visit.start_time, "sheet-visit-time"));
  head.append(visitChip(visit));
  item.append(head, el("p", [kindLabel(visit.kind), visit.staff_name ? `訪問担当 ${visit.staff_name}` : "訪問担当 未定"].join(" · "), "hc-quiet"));
  if (visit.note) item.append(el("p", visit.note, "hc-note"));
  return item;
}

// Only show what the visit audit captured. In particular, notes never appear in this history.
function visitChangeValue(label, value) {
  if (value == null || value === "") return "登録なし";
  if (label === "種類") return kindLabel(value);
  if (label === "状態") return VISIT_STATUS[value] || value;
  if (label === "担当") return `職員ID ${value}`;
  if (label === "患者") return `患者ID ${value}`;
  if (label === "巡回") return `巡回番号 ${value}`;
  return String(value);
}
function visitHistoryEntry(item) {
  const when = item.visit_date ? visitWhen(item) : null;
  const row = el("details", null, "visit-change");
  const head = el("summary", null, "",
    el("b", item.kind_label),
    el("span", [when, `訪問番号 ${item.entity_id}`].filter(Boolean).join(" ・ ")),
    el("span", [postTime(item.at), item.actor].filter(Boolean).join(" ・ "), "hc-quiet"));
  row.append(head);
  row.ontoggle = () => {
    if (!row.open || row.childElementCount > 1) return;
    const changes = [];
    const names = {series_id: "繰り返し番号", staff_name: "担当者名"};
    for (const part of item.fields) {
      if (["created_at", "visit_id"].includes(part.field)) continue;
      if (item.kind === "visit.create" && !part.changed && (part.after == null || part.after === "")) continue;
      const title = names[part.field] || part.field;
      const value = visitChangeValue(part.field, part.after);
      const before = visitChangeValue(part.field, part.before);
      changes.push([title, part.changed ? (item.kind === "visit.create" ? "記入あり" : "変更あり") :
        item.kind === "visit.create" ? value : `${before} → ${value}`]);
    }
    for (const batch of item.batches || []) changes.push(["まとめ操作", `${batch.kind_label}（操作番号 ${batch.batch_id}）`]);
    row.append(changes.length ? kv(changes) : el("p", "変更項目の記録はありません。", "hc-quiet"));
  };
  return row;
}
function historyCard(patientId, current) {
  const title = "訪問予定の変更履歴";
  const box = el("div");
  const show = async () => {
    box.replaceChildren(el("p", "変更履歴を読み込んでいます…", "hc-quiet", {role: "status"}));
    try {
      const first = await api("hc/history/patient", {patient: patientId});
      if (!current() || !box.isConnected) return;
      const list = el("div", null, "visit-changes");
      if (!first.items.length) {
        box.replaceChildren(el("p", "訪問予定の変更履歴はまだありません。", "hc-quiet", {role: "status"}));
        return;
      }
      const pages = historyPages(list, first, visitHistoryEntry,
        offset => api("hc/history/patient", {patient: patientId, offset, through: first.through}),
        "以前の変更を表示", current);
      box.replaceChildren(list, pages);
      if (document.activeElement === document.body) list.querySelector("summary").focus({preventScroll: true});
    } catch (error) {
      if (current() && box.isConnected) box.replaceChildren(readProblem("訪問予定の変更履歴を読み込めませんでした。", error, show));
    }
  };
  const button = el("button", null, "text-button", {type: "button", onclick: () => {
    button.hidden = true;
    show();
  }}, icon("list"), el("span", "履歴を読む"));
  box.classList.add("sheet-history");
  return card(title, [box], {actions: [button]});
}

function sheetView(data, current, pending) {
  const patient = data.patient, grid = el("div", null, "cards hc-sheet");
  const alerts = patientAlerts(patient, data.profile_sections || []);
  if (alerts) grid.append(alerts);
  grid.append(...patientProfileSections(patient, data.profile_sections || []));
  const overview = el("div", null, "sheet-overview");
  const go = (section, label) => el("button", label, "text-button",
    {type: "button", onclick: () => showHcPatient(patient.patient_id, "edit", section)});
  const contact = contactPairs(patient);
  const contacts = contact.some(([, value]) => value) ? [kv(contact)] : [];
  overview.append(card("連絡と訪問先", contacts, {actions: [
    !contacts.length ? chip("未登録", "muted") : null, go("basic", "登録内容を開く"),
  ].filter(Boolean)}));
  const visits = [];
  if (data.next_visits.length) {
    visits.push(el("h4", "次の予定"));
    data.next_visits.forEach((visit, index) => visits.push(visitItem(visit, index === 0)));
  }
  if (data.recent_visits.length) {
    visits.push(el("h4", "最近の実施"));
    for (const visit of data.recent_visits) visits.push(visitItem(visit));
  }
  const missing = [!data.next_visits.length && "予定", !data.recent_visits.length && "実施記録"].filter(Boolean);
  overview.append(card("訪問", visits, {actions: [
    ...(missing.length ? [chip(missing.join("・") + "なし", "muted")] : []),
    el("button", "訪問・業務", "text-button", {type: "button", onclick: () => openPatientTab(patient.patient_id, "visits")}),
  ]}));
  const team = data.team.length ? kv(data.team.map(member => [roleLabel(member.role), teamMemberLabel(member)]))
    : el("p", "事業所の担当未登録", "hc-quiet");
  const teamNotes = [team];
  if (data.professionals?.length) teamNotes.push(el("h4", "連携する他職種"), professionalSummary(data.professionals));
  overview.append(card("担当と連携", teamNotes, {actions: [
    go("team", "担当職員"), go("organizations", "関係機関"),
    actionHelp("担当と連携", "訪問担当は訪問ごとに表示します。主治医・訪問看護・ケアマネジャーは「関係機関」で確認できます。"),
  ]}));
  grid.append(overview, mcsCard(data.mcs, current, patient.patient_id, pending));
  if (typeof patientCollabCard === "function") {
    const collab = patientCollabCard(patient, current);
    if (collab) grid.append(collab);
  }
  const related = el("div", null, "sheet-related");
  for (const [name, part] of Object.entries(data.modules)) {
    if (hc.modules[name]?.sheet) related.append(hc.modules[name].sheet(part, go));
  }
  const tools = el("div", null, "sheet-tools",
    filesCard(patient, data.files, data.file_rules, current), historyCard(patient.patient_id, current));
  related.append(tools);
  grid.append(related);
  return grid;
}
// A facility group room is shared by its residents: it is never drawn as one person's own room.
const groupLabel = residents => `施設グループ（入居者${residents}名）`;
function mcsCard(link, current, patientId, pending) {
  const ids = channelIds(link);
  if (!ids.length || !ids.every(scopeAllowsProject)) return card("MCS のやりとり", [el("p", link.on_hold
    ? "MCSでこの患者の部屋を確認できないため、連携を保留しています。"
    : "MCS の患者と対応付けていないか、閲覧範囲の外です。", "hc-quiet")], {wide: true});
  const open = el("button", "MCSの投稿・背景を開く", "button"); open.type = "button";
  open.onclick = () => current() && openPatientRoom(patientId, link).catch(fail);
  const brief = el("div", null, "sheet-brief"); brief.append(el("p", "MCS の記録を読み込んでいます。", "state-note"));
  sheetBrief(brief, link, current, patientId, pending);
  const group = link.kind === "facility_group";
  const notice = group ? [el("p", `この MCS の部屋は${groupLabel(link.residents)}で共有しています。ほかの入居者についての投稿も含まれます。`, "state-note")] : [];
  if (link.on_hold) notice.push(el("p", "もう一方の部屋は患者を確認できないため、確認できた部屋の記録だけを表示します。", "state-note"));
  return card(`MCS のやりとり · ${link.patient_name}${group ? `（${groupLabel(link.residents)}）` : ""}`, [...notice, brief], {wide: true, actions: [open]});
}
function readSheetBrief(patient, project, section, page) {
  return patientApi("hc/sheet-brief", scopeParams({patient, project, section, page})).catch(() => null);
}
async function sheetBrief(box, link, current, patientId, pending) {
  // The two requests may straddle a room reassignment or a completed visit.
  const matches = result => {
    if (!result?.data) return false;
    // The render names its rooms only for a paired channel; an absent key is the single room.
    const rendered = {project_id: link.project_id};
    if (Object.hasOwn(result.data, "project_ids")) rendered.project_ids = result.data.project_ids;
    return result.patient_id === patientId && result.mcs &&
      sameChannel(result.mcs, link) && result.mcs.kind === link.kind && result.mcs.since === link.since &&
      sameChannel(rendered, link) && channelIds(link).every(scopeAllowsProject);
  };
  const result = await (pending?.project === link.project_id ? pending.result : readSheetBrief(patientId, link.project_id));
  if (!current() || !box.isConnected) return;
  const data = matches(result) ? result.data : null;
  if (!Array.isArray(data?.sections) || data.since !== link.since) {
    box.replaceChildren(readProblem("MCS の記録を確認できませんでした。", null,
      () => current() && openPatientTab(patientId, "sheet")));
    return;
  }
  const grid = el("div", null, "brief-grid");
  // The visit panels share coverage for a single read. Signals have their own
  // status. Keep room-specific warnings and any new notes on the page they concern.
  const panels = data.sections.filter(section => section.key !== "signals");
  const common = new Set(panels.length > 1 ? panels[0].notes?.filter(note =>
    panels.every(section => section.notes?.includes(note))) : []);
  box.replaceChildren();
  if (common.size) box.append(panelNotes(common));
  box.append(grid);
  // Posts open from the timeline: the sheet does not carry the chat's selected patient.
  const changes = data.since == null ? "直近7日の変化" : "前回の訪問からの変化";
  const unlinked = view => ({...view, title: view.key === "changes" ? changes : view.title,
    notes: view.key === "signals" ? view.notes : view.notes?.filter(note => !common.has(note)),
    items: view.items.map(item => ({...item, message_id: null}))});
  for (const section of data.sections) {
    // Later pages come from the same snapshot route, counted from the same last visit.
    const show = (target, view) => target.replaceChildren(renderPanel(unlinked(view), async page => {
      const next = await readSheetBrief(patientId, link.project_id, section.key, page);
      if (!current() || !target.isConnected) return;
      if (!matches(next) || next.data?.section !== section.key ||
          next.data.snapshot?.generation_id !== data.snapshot?.generation_id || !next.data.panel) {
        target.replaceChildren(readProblem("MCS の記録の続きを確認できませんでした。", null,
          () => current() && openPatientTab(patientId, "sheet")));
        return;
      }
      show(target, {...next.data.panel, key: section.key});
    }));
    const target = el("div", null, "brief-item"); show(target, section); grid.append(target);
  }
}

// ---------- 患者情報を編集 ----------
// Keep every section mounted. Moving through the index must not discard a draft or request new data.
function focusRegisterSection(section) {
  const target = section?.querySelector("h3");
  if (!target) return;
  target.tabIndex = -1;
  target.focus({preventScroll: true});
  target.scrollIntoView({block: "start"});
  // Sections above this one finish reading independently. Keep the chosen
  // heading in view only until the reader interacts or leaves the register.
  if (!globalThis.ResizeObserver) return;
  const register = target.closest(".hc-register");
  if (!register) return;
  const top = target.getBoundingClientRect().top;
  const changes = new AbortController();
  const stop = () => {observer.disconnect(); changes.abort();};
  const observer = new ResizeObserver(() => {
    if (!target.isConnected || document.activeElement !== target) return stop();
    if (Math.abs(target.getBoundingClientRect().top - top) > 1) target.scrollIntoView({block: "start"});
  });
  const options = {signal: changes.signal, capture: true, passive: true};
  for (const event of ["pointerdown", "touchstart", "wheel", "keydown"]) document.addEventListener(event, stop, options);
  target.addEventListener("blur", stop, options);
  observer.observe(register);
}
function registerIndex(groups) {
  const page = el("div", null, "hc-register");
  const menu = el("details", null, "ledger-index");
  const rows = el("nav", null, "ledger-links", {"aria-label": "登録内容の目次"});
  const toggle = el("summary", null, "", icon("list"), el("span", "登録内容の目次"));
  menu.append(toggle, rows); page.append(menu);
  let size = 0;
  const returnToIndex = () => {
    menu.open = true;
    toggle.focus({preventScroll: true});
    toggle.scrollIntoView({block: "start"});
  };
  menu.ontoggle = () => {
    if (menu.open) toggle.scrollIntoView({block: "start"});
  };
  menu.onkeydown = event => {
    if (event.key === "Escape" && menu.open) {
      event.preventDefault(); event.stopPropagation(); menu.open = false; toggle.focus();
    }
  };
  for (const [title, entries] of groups) {
    if (!entries.length) continue;
    const links = el("div", null, "ledger-group", el("strong", title));
    for (const section of entries) {
      const label = section.querySelector("h3").textContent.replace(/（.*）$/, "");
      const button = el("button", label, "ledger-link", {type: "button"});
      button.onclick = () => {
        menu.open = false;
        focusRegisterSection(section);
      };
      links.append(button);
      const back = el("button", null, "ledger-back text-button", {type: "button", "aria-label": `${label}から目次に戻る`},
        icon("list"), el("span", "目次"));
      back.onclick = returnToIndex;
      const entry = el("div", null, "ledger-section", section, size ? back : null);
      page.append(entry); size++;
    }
    rows.append(links);
  }
  toggle.append(el("span", `${size}項目`, "ledger-size"), icon("chevron"));
  return page;
}
// Compare only the scalar fields shown in 基本情報. Related sections have their own versions and drafts.
function patientFields(row) {
  if (!row?.name || typeof row.name !== "string" || !row.name.trim()) return null;
  const values = {};
  for (const [key, , type, options] of PATIENT_FORM) {
    const value = row[key] === null && key === "birth_date" ? "" : row[key];
    if (typeof value !== "string" || (type === "select" && !Object.hasOwn(options, value))) return null;
    values[key] = value.replace(/\r\n?/g, "\n");
  }
  return values;
}

function patientDifferences(before, saved, draft, spec = PATIENT_FORM) {
  const node = el("div", null, "patient-differences"), values = {...saved}, choices = [];
  for (const [key, label, type, options] of spec) {
    const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
    if (same(draft[key], saved[key])) continue;
    const show = value => {
      if (!value || Array.isArray(value) && !value.length) return "（空欄）";
      if (typeof type === "function") return type(value);
      if (type === "multi") return value.map(code => options[code]).join("・");
      return type === "select" ? options[value] : value;
    };
    const local = !same(draft[key], before[key]), remote = !same(saved[key], before[key]);
    const item = el("fieldset", null, "patient-difference", el("legend", label.replace(/（必須）$/, "")));
    if (local && remote) {
      item.firstChild.textContent += "（選択必須）";
      // A change on both devices has no default. Selecting a label chooses the whole value, including a deletion.
      const group = el("div", null, "difference-choices");
      for (const [source, title, value] of [["saved", "保存済み", saved[key]], ["draft", "この画面の入力", draft[key]]]) {
        const radio = el("input", null, "", {type: "radio", name: `compare-${key}`, value: source, required: true});
        choices.push({key, radio, value});
        group.append(el("label", null, "", radio, el("span", null, "", el("strong", title), el("span", show(value)))));
      }
      item.append(group);
    } else {
      if (local) values[key] = draft[key];
      item.append(el("strong", local ? "入力を残す" : "保存済みの内容に更新"), el("span", show(values[key])));
    }
    node.append(item);
  }
  return {node, values, choices};
}

async function compareBasicInfo(record, draft, active) {
  const id = record.patient_id, before = patientFields(record);
  if (!active() || !scopeAllowsPatient(id)) return null;
  const {patient} = await api("hc/patient", {patient: id});
  if (!active() || !scopeAllowsPatient(id)) return null;
  const saved = patient && patientFields(patient);
  if (!before || !saved || patient.patient_id !== id || !Number.isSafeInteger(patient.version)
      || patient.version < record.version || (patient.version === record.version && JSON.stringify(before) !== JSON.stringify(saved))) {
    throw new Error("invalid patient version");
  }
  const values = await confirmPatientDifferences(record, patientDifferences(before, saved, draft), "基本情報");
  if (!values || !active() || !scopeAllowsPatient(id)) return null;
  return {record: {...saved, birth_date: saved.birth_date || null, patient_id: id, version: patient.version}, saved, values};
}

async function confirmPatientDifferences(record, {node, values, choices}, title) {
  const changed = node.children.length > 0;
  const description = changed ? (choices.length ? `両方で変更した${choices.length / 2}項目は、使う内容を選んでください。` : "") +
    "入力欄に反映したあと、「保存」を押すまで記録は変わりません。" :
    `${title}は最新の記録と同じです。もう一度保存する必要はありません。`;
  const accepted = await reviewAction({title: changed ? `${title}の違いを確認` : "保存済みの内容と一致しました",
    fields: [patientRef(record)], description, controls: changed ? [node] : [], accept: changed ? "入力欄に反映" : "確認しました",
    collect: () => {
      if (choices.some(({radio}) => !radio.validity.valid)) return null;
      for (const {key, radio, value} of choices) if (radio.checked) values[key] = value;
      return true;
    }});
  return accepted ? values : null;
}

// Only the exact first page can use the response prepared for this render. Pagination,
// edits and retries always read again. No patient data is held across screen changes.
function registerReader(pages) {
  const initial = new Map(Object.entries(pages || {}).map(([route, page]) => ["hc/" + route, page]));
  return (route, values = {}) => {
    const page = initial.get(route);
    initial.delete(route);
    const fields = Object.entries(values).filter(([, value]) => value != null && value !== "");
    if (page?.params && page.data && Object.keys(page.params).length === fields.length &&
        fields.every(([key, value]) => page.params[key] === String(value))) return Promise.resolve(page.data);
    return api(route, values);
  };
}

function registerView(patientId, data, current) {
  const readPart = registerReader(data.register);
  // Saving the basic form refreshes only the heading and the list, so open visit or prescription forms keep their input.
  const basic = card("基本情報", [recordForm("patient", PATIENT_FORM, data.patient, async saved => {
    if (!current()) return;
    await loadHcPatients();
    if (current()) {
      Object.assign(data.patient, saved);
      const first = keypersonBody.querySelector('.contact-first [name="phone"]');
      if (first) requiredField(first, saved.preferred_contact === "keyperson");
      patientHeading(saved, "edit", data.mcs.project_id);
    }
  }, {groups: PATIENT_GROUPS, compare: (record, draft, active) =>
    compareBasicInfo(record, draft, () => current() && active())})], {wide: true});
  const team = relationshipSection("ケアチーム（この事業所の担当）", data, current, careTeam);
  const organizations = organizationSection(data.patient, current, data.mcs, readPart);
  const link = relationshipSection("MCS の患者", data, current, mcsLink, {linked: true});
  const visits = patientVisitSection(data.patient, current, "訪問", readPart);
  const reloadVisits = visits.reload;
  let reloadAbsences = null;
  let periodRead = 0;
  const absences = registerSection("入院・外泊・休止", (box, reload, initial) => {
    const turn = ++periodRead;
    reloadAbsences = reload;
    return patientAbsences(box, patientId, reload, () => current() && turn === periodRead, initial ? data : null, () => reloadVisits?.());
  }, {label: "＋ 不在期間を登録する", form: added => absenceForm(patientId, added)});
  const preferences = preferenceSection(data.patient, current, readPart);
  const externalVisits = externalVisitSection(data.patient, current, () => reloadVisits?.(), readPart);
  const meetings = meetingSection(data.patient, current, () => reloadAbsences?.(), () => reloadVisits?.(), readPart);
  const seriesSec = registerSection("繰り返しの訪問", (box, reload) => patientSeries(box, data.patient, async () => {await reload(); await reloadVisits?.();}, current, readPart),
    {label: "＋ 繰り返しを作る", form: added => seriesForm(data.patient, async () => {await added(); await reloadVisits?.();})});
  const parts = hc.meta.modules.filter(module => hc.modules[module.name]?.patient)
    .map(module => [module.label, hc.modules[module.name].patient(patientId, current, readPart)]);
  const keypersonBody = keypersonSection(data.patient, current);
  const [conditionBody, allergyBody] = clinicalSections(data.patient, current);
  basic.dataset.registerSection = "basic";
  team.dataset.registerSection = "team";
  organizations.dataset.registerSection = "organizations";
  return registerIndex([
    ["本人・連携", [basic, keypersonBody, team, organizations, link]],
    ["療養・生活", [conditionBody, allergyBody, absences, preferences]],
    ["訪問・会議", [visits.card, seriesSec, externalVisits, meetings]],
    ...parts,
  ]);
}
// CSV comes back as bytes to download; the print list comes back as rows the page lays out itself (no server-built page).
async function hcOutput(body) {
  const {ok, unknown, reply} = await csrfPostRaw("api/hc/output", {...body, actor: hc.actor}, hc.csrf);
  if (unknown) throw new Error("サーバーの応答を確かめられず、出力を確認できませんでした。");
  if (!ok) {
    const data = await reply.json().catch(() => ({}));
    const error = new Error(HC_ERRORS[data.error] || "出力できませんでした。"); error.fields = data.fields || []; error.code = data.error;
    throw error;
  }
  return {blob: await reply.blob(), disposition: reply.headers.get("Content-Disposition") || ""};
}
function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob), link = el("a");
  link.href = url; link.download = filename; document.body.append(link); link.click(); link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
// Lists and monthly reports start printing immediately. An issued document opens for review first.
function showPrintSheet(label, trigger, ...parts) {
  if (showPrintPreview(label, trigger, ...parts)) window.print();
}
function showPrintPreview(label, trigger, ...parts) {
  if (hc.printSheet) return;
  if (!concealPrintAddress()) {
    showNotice("アドレスを隠せなかったため印刷を中止しました。発行記録は取り消されません。");
    return;
  }
  const sheet = el("section", null, "print-sheet"), tools = el("div", null, "hc-inline print-tools");
  sheet.setAttribute("aria-label", label);
  sheet.dataset.keepSnapshot = "1";
  const again = el("button", "印刷する", "button button-primary"), close = el("button", "閉じる", "button");
  again.type = close.type = "button"; again.onclick = () => window.print();
  const restore = () => close.focus();
  const escape = event => {
    if (event.key !== "Escape" || event.isComposing || event.defaultPrevented) return;
    event.preventDefault(); close.click();
  };
  close.onclick = () => {
    document.removeEventListener("keydown", escape);
    window.removeEventListener?.("afterprint", restore);
    restorePrintAddress();
    setModal(sheet, false);
    sheet.remove(); hc.printSheet = null; document.body.classList.remove("printing");
    if (trigger?.isConnected) trigger.focus();
    sheet.dispatchEvent?.(new Event("close"));
  };
  document.addEventListener("keydown", escape);
  window.addEventListener?.("afterprint", restore);
  tools.append(again, close);
  sheet.append(tools, ...parts);
  hc.printSheet = sheet; document.body.append(sheet); document.body.classList.add("printing");
  setModal(sheet, true); close.focus();
  return sheet;
}
function printSheet(result, staffName, patientScope, trigger) {
  const {table, body} = rowTable(result.columns, {label: result.title, className: "output-table"});
  for (const values of result.rows) {
    const row = el("tr"); row.setAttribute("role", "row");
    for (const [index, value] of values.entries()) {
      const cell = el("td", value || "—");
      cell.setAttribute("role", "cell"); cell.dataset.label = result.columns[index];
      row.append(cell);
    }
    body.append(row);
  }
  if (!result.rows.length) body.append(emptyRow("この条件に該当する訪問はありません。", result.columns.length));
  showPrintSheet("印刷用の一覧", trigger, el("h1", result.title),
    el("p", longDay(result.date), "print-head"),
    el("p", null, "print-selection", el("span", `患者の範囲　${patientScope}`), el("span", `担当　${staffName}`), el("b", `${result.count}件`)), table,
    el("p", "個人情報を含みます。印刷した紙は置き忘れず、使い終えたら回収・廃棄してください。", "hc-quiet"));
}
function patientFilter() {
  return hc.enabled && hc.scope !== "all" ? {patient_scope: hc.scope} : {};
}
function scopeLabel() {
  if (!hc.enabled || hc.scope === "all") return "全体";
  return [...$("hc-scope").options].find(option => option.value === hc.scope)?.textContent || "範囲を選択";
}
// ---------- Screen registry and hash navigation ----------
const hcScreens = {
  items: {},
  register(key, definition) {
    if (this.items[key]) throw new Error(`duplicate screen: ${key}`);
    this.items[key] = {nav: true, available: () => true, listKind: "none", ...definition, key};
  },
  definition(key) {
    const definition = this.items[key];
    if (!definition) return null;
    try {return definition.available() ? definition : null;} catch {return null;}
  },
  visible() {
    return Object.values(this.items).filter(definition => definition.nav && this.definition(definition.key))
      .sort((a, b) => a.order - b.order || a.key.localeCompare(b.key));
  }
};
function showMissingScreen(place) {
  shell.heading(place);
  hcMain(el("p", "この場所はまだ使えません。機能が入った版で表示されます。", "empty"));
}
hcScreens.register("today", {label: "今日", order: 20, show: options => showToday(options), available: () => true, listKind: "none"});

async function openLinkedPatient(projectId) {
  if (!pendingSnapshotGeneration && hc.mode === "patients" && hc.patientView === "mcs" && scopeAllowsProject(projectId)) {
    const row = state.patients.find(patient => channelIds(patient).includes(projectId));
    if (row) return selectPatient(row);
  }
  return openMcs(projectId);
}

async function openLinkedMessage(projectId, messageId, fromPatient = null) {
  if (hasEditors(hc.page)) return leaveEditors(hc.page, () => openLinkedMessage(projectId, messageId, fromPatient));
  const opening = fromPatient ? openPatientRoom(fromPatient.patient, fromPatient.room) : openLinkedPatient(projectId);
  const request = state.patientRequest;
  await opening;
  if (request === state.patientRequest) return openPost(projectId, messageId);
}

// One select of ``[value, label]`` pairs, the first entry chosen.
const pickList = pairs => {const select = el("select"); for (const [value, text] of pairs) {const option = el("option", text); option.value = String(value); select.append(option);} return select;};

hcScreens.register("patients", {label: "患者", order: 40, show: options => showPatientsScreen(options), available: () => true,
  listKind: () => hc.enabled ? "unified" : "mcs"});
hcScreens.register("facilities", {label: "施設", order: 60, show: () => showFacilities(), available: () => hc.enabled, listKind: "hc"});
hcScreens.register("visits", {label: "訪問", order: 50, show: options => showDay(options.date || hc.day || siteToday()),
  available: () => hc.enabled, listKind: "hc"});
hcScreens.register("office", {label: "事業所", order: 80, show: showOffice, available: () => hc.enabled});

const LEGACY_MODE_MAP = {
  mcs: {screen: "patients", view: "mcs"}, pharmacy: {screen: "patients", view: "register"},
  day: {screen: "visits"}, staff: {screen: "office", section: "staff"}
};
function defaultScreenKey() {return hcScreens.definition("chats") ? "chats" : "patients";}
function screenListKind(definition) {
  return typeof definition.listKind === "function" ? definition.listKind() : definition.listKind;
}
function screenRequest(key, options = {}) {
  const legacy = LEGACY_MODE_MAP[key];
  if (legacy) options = {...legacy, ...options, screen: legacy.screen};
  const requested = options.screen || key;
  const definition = hcScreens.definition(requested);
  const screen = definition ? requested : defaultScreenKey();
  return {screen, options: {...options, screen}, definition: hcScreens.definition(screen)};
}
function currentScreenHash() {
  const params = new URLSearchParams();
  params.set("screen", hc.mode);
  if (hc.scope !== "all") params.set("scope", hc.scope);
  if (hc.mode === "patients") {
    if (hc.patientView !== "mcs" && hc.patient != null) params.set("patient", String(hc.patient));
    if (hc.patientSection) params.set("section", hc.patientSection);
    if (hc.patientSection === "info" && hc.infoProject != null) params.set("project", String(hc.infoProject));
    if (hc.patientView === "mcs" && state.project != null) {
      // A room reached through a patient shortcut or its information screen keeps that origin in
      // the link, so a reload verifies the room's association again instead of opening it on its own.
      if (hc.patient != null) params.set("patient", String(hc.patient));
      else if (hc.infoProject != null) {params.set("section", "info"); params.set("project", String(hc.infoProject));}
      else params.set("project", String(state.project));
    }
    const filter = $("patient-filter")?.value || "";
    const station = $("patient-station")?.value.trim() || "";
    if (filter) params.set("filter", filter);
    if (station) params.set("station", station);
  } else if (hc.mode === "visits") {
    params.set("date", hc.day || siteToday());
  } else if (hc.mode === "office") {
    params.set("section", hc.officeSection || "staff");
  } else if (hc.mode === "chats") {
    if (state.chatCols?.length) params.set("cols", state.chatCols.join(","));
  } else if (hc.mode === "collab" && typeof collabState !== "undefined") {
    params.set("section", collabState.tab || "notifications");
    if (collabState.focusId != null) params.set("id", String(collabState.focusId));
  } else if (hc.mode.includes(".") && hc.patient != null) {
    params.set("id", String(hc.patient));
  }
  return params;
}
function writeScreenHash(extra = {}) {
  const params = currentScreenHash();
  for (const [key, value] of Object.entries(extra)) {
    if (value == null) params.delete(key); else params.set(key, String(value));
  }
  writeHashParams(params);
}
function hashScreenRequest(params = hashParams()) {
  if (params.has("item")) {
    const item = /^#item=[0-9a-f]{32}$/.test(location.hash) ? params.get("item") : null;
    return screenRequest("patients", {view: "mcs", directory: true, item, invalidTarget: !item});
  }
  const raw = params.get("screen") || params.get("mode");
  const legacy = raw && LEGACY_MODE_MAP[raw] ? LEGACY_MODE_MAP[raw] : null;
  const options = legacy ? {...legacy} : {};
  if (legacy) options.screen = legacy.screen;
  else if (raw) options.screen = raw;
  const view = params.get("view");
  if (["mcs", "register", "unified"].includes(view)) options.view = view;
  for (const key of ["patient", "id", "project"]) {
    if (!params.has(key)) continue;
    const value = linkedId(params, key);
    if (value == null) options.invalidTarget = true;
    else options[key] = value;
  }
  if (!options.screen) options.screen = params.has("project") ? "patients" : defaultScreenKey();
  const patients = options.screen === "patients", moduleScreen = options.screen.includes(".");
  if (patients) {
    options.directory = !params.has("project") && !params.has("patient");
    if (params.has("project") && !options.view) options.view = "mcs";
    if (params.has("patient") && !options.view) options.view = "unified";
  }
  const conflict = ["screen", "mode", "view", "scope"].some(key => params.getAll(key).length > 1) ||
    (params.has("screen") && params.has("mode")) ||
    (params.has("project") && options.screen !== "chats" && (!patients || options.view !== "mcs")) ||
    (params.has("patient") && (!hc.enabled || !moduleScreen && (!patients || options.view === "mcs"))) ||
    (params.has("id") && (!moduleScreen && options.screen !== "collab" || params.has("patient") && options.patient !== options.id));
  if (conflict) return screenRequest("patients", {view: "mcs", invalidTarget: true});
  const filter = params.get("filter");
  if (["waiting", "mine", "unlinked", "summary_missing", "summary_stale"].includes(filter)) options.filter = filter;
  const station = params.get("station");
  if (station) options.station = station.slice(0, 120);
  const date = params.get("date");
  if (/^\d{4}-\d{2}-\d{2}$/.test(date || "")) options.date = date;
  const section = params.get("section");
  if (section) options.section = section;
  if (options.screen === "chats") {
    // The deck travels in the link: every listed patient column, plus a single-project one.
    const raw = params.get("cols") || "";
    const ids = raw.split(",").filter(part => /^\d+$/.test(part)).map(Number).filter(n => Number.isSafeInteger(n) && n > 0);
    if (Number.isSafeInteger(options.project) && !ids.includes(options.project)) ids.push(options.project);
    options.cols = [...new Set(ids)];
  }
  return screenRequest(options.screen, options);
}
// A badge states what the number counts and never shows one that was not read: today = open follow-ups in the caller's scope.
function navBadge(key) {
  const count = key === "collab" ? typeof notifEnabled === "function" && notifEnabled()
    && notifState.actor === hc.actor && notifState.unreadTotal : hc.navCounts[key];
  if (!count) return null;
  const label = key === "collab" ? `未読 ${count}件` : key === "today" ? `確認項目 ${count}件` : `本日 ${count}件`;
  const badge = el("span", ` ${label}`, "nav-badge");
  badge.dataset.count = key === "collab" && count > 99 ? "99+" : String(count);
  badge.title = key === "visits" ? `本日の訪問予定と実施の合計 ${count}件（中止を除く）` : label;
  badge.setAttribute("aria-label", badge.title);
  return badge;
}
const primaryIcons = {today: "today", patients: "patients", visits: "visits", facilities: "facilities", office: "office", summary: "summary", collab: "task", chats: "chat"};
function navButton(definition) {
  const button = el("button");
  button.type = "button"; button.screenKey = definition.key;
  button.textContent = definition.label.replace("・", "・\u200b");
  button.prepend(icon(primaryIcons[definition.key] || "notes"));
  const badge = navBadge(definition.key);
  if (badge) button.append(badge);
  button.onclick = () => {
    const shown = setScreen(definition.key, definition.key === "patients" && hc.enabled ? {directory: true} : {});
    $("patient-name").focus({preventScroll: true});
    return shown;
  };
  return button;
}
function renderScreenNav() {
  const box = $("hc-modes");
  box.replaceChildren();
  const primaryKeys = ["chats", "today", "patients", "collab", "visits"];
  const visible = hcScreens.visible();
  // Short navigation (e.g. the viewer without a ledger) fits in the bar without an extra menu.
  const primary = visible.length <= 5 ? visible : primaryKeys.map(key => visible.find(definition => definition.key === key)).filter(Boolean);
  const extras = visible.filter(definition => !primary.includes(definition));
  for (const definition of primary) box.append(navButton(definition));
  if (extras.length) {
    const other = el("details", null, "nav-other"), summary = el("summary", "その他");
    summary.prepend(icon("more"));
    const list = el("div", null, "nav-other-list");
    if (extras.some(definition => definition.key === hc.mode)) summary.setAttribute("aria-current", "page");
    for (const definition of extras) list.append(navButton(definition));
    other.append(summary, list);
    box.append(other);
  }
  markMode(hc.mode);
  if (!hc.navLoaded) refreshNavBadges();
}

function accountDisplayName() {
  if (hc.user?.name) return hc.user.name;
  if (hc.actor) {
    const person = hc.staff.find(staff => staff.staff_id === hc.actor);
    if (person) return person.name;
  }
  return "操作者";
}

function updateAccountMenu() {
  const account = $("hc-account");
  if (!account) return;
  const viewer = $("viewer-tools") && !$("viewer-tools").hidden;
  account.hidden = !hc.enabled || viewer;
  const name = accountDisplayName();
  $("hc-account-name").textContent = name;
  account.querySelector("summary")?.setAttribute("aria-label", name === "操作者" ? "操作者と設定" : `${name}: 操作者と設定`);
  const actor = $("hc-actor");
  const row = actor?.closest("label");
  if (row) row.hidden = Boolean(hc.resident);
  const shared = typeof isSharedPC === "function" && isSharedPC();
  $("account-login").hidden = shared || !(hc.resident && hc.user && hc.device);
  const logout = $("account-logout");
  logout.hidden = !(hc.resident && hc.user);
  const logoutLabel = shared ? "職員切替" : "ログアウト";
  if (logout.dataset.label !== logoutLabel) {
    logout.dataset.label = logoutLabel;
    logout.replaceChildren(icon("logout"), el("span", logoutLabel));
  }
}

function openMenuScreen(key, options) {
  const shown = setScreen(key, options);
  Promise.resolve(shown).then(() => {
    if (hc.mode === key) $("patient-name").focus({preventScroll: true});
  });
  return shown;
}
function installAccountMenu() {
  const account = $("hc-account");
  if (!account || account.dataset.wired) return updateAccountMenu();
  account.dataset.wired = "1";
  const close = () => {account.open = false;};
  $("account-settings").onclick = () => {close(); return openMenuScreen("office", {section: "settings"});};
  $("account-system").onclick = () => {close(); return openMenuScreen("office", {section: "system"});};
  $("account-logout").onclick = event => {close(); return signOut(event);};
  updateAccountMenu();
}
// The counts are read once and again after a write, not on every redraw of the bar.
let pendingBadges = null;
function navBadgesStale() {
  // A write can finish before the initial counts. Supersede those reads too.
  if (hc.navLoaded || pendingBadges) refreshNavBadges(true);
}
// data.counts: open follow-ups per kind in the scope, whatever the page's kinds filter, cursor or items hold.
function followupTotal(data) {
  if (data?.computed === false || !data?.counts || typeof data.counts !== "object" || Array.isArray(data.counts)) return null;
  const totals = Object.values(data.counts);
  return totals.every(n => Number.isSafeInteger(n) && n >= 0) ? totals.reduce((sum, n) => sum + n, 0) : null;
}
function showFollowupCount(data) {
  hc.navCounts.today = followupTotal(data);
  renderNavBadges("today");
}
function refreshNavBadges(options = false) {
  const force = options === true || Boolean(options?.force);
  const followups = options?.followups !== false;
  if (!force && pendingBadges?.current()) return pendingBadges.done;
  const request = ++hc.navRequest, {user, scope, scopeResolved, actor} = hc;
  const current = () => request === hc.navRequest && !closingSession && user === hc.user &&
    scope === hc.scope && scopeResolved === hc.scopeResolved && (scope === "all" || actor === hc.actor);
  // The landing screen may join the matching request only while it is in flight.
  const from = hc.enabled ? siteToday() : null;
  const scopeTurn = scopeRequest;
  const todayPage = !force && hc.mode === "today";
  const todayKind = hc.todayKind || "";
  const pending = {current, from, todayPage, todayKind};
  pendingBadges = pending;
  async function update(key, read, total) {
    let data, count = null;
    try {
      pending[key] = read();
      data = await pending[key];
      if (data) count = total(data);
    } catch {}  // No honest number on a failed read.
    pending[key] = null;
    if (!current()) return;
    if (key === "today" && scope !== "all" && scopeTurn === scopeRequest) showOutsideUrgent(data);
    hc.navCounts[key] = count;
    renderNavBadges(key);
  }
  const tasks = [];
  if (followups) tasks.push(update("today", () => api("followups", scopeParams(todayPage ? {badge: "page", kinds: todayKind} : {badge: "counts"})), followupTotal));
  tasks.push(update("visits", () => from && api("hc/days", scopeParams({from})), data => {
    const today = data.days?.[0];
    return Number.isInteger(today?.planned) && Number.isInteger(today.done) ? today.planned + today.done : null;
  }));
  pending.done = Promise.all(tasks).finally(() => {
    if (pendingBadges === pending) pendingBadges = null;
    if (current()) hc.navLoaded = true;
  });
  return pending.done;
}
function renderNavBadges(key = null) {
  for (const button of ($("hc-modes")?.querySelectorAll("button") || [])) {
    if (key && button.screenKey !== key) continue;
    button.querySelectorAll(".nav-badge").forEach(node => node.remove());
    const badge = navBadge(button.screenKey);
    if (badge) button.append(badge);
  }
}

let scopeRequest = 0;
function scopeNote(text = "", quiet = false) {
  const note = $("scope-outside");
  note.textContent = text;
  if (quiet) note.dataset.quiet = "1"; else delete note.dataset.quiet;
  note.hidden = !text;
}
function invalidateNavBadges() {
  ++hc.navRequest;
  pendingBadges = null;
  hc.navLoaded = false;
  hc.navCounts = {today: null, visits: null};
}
function scopeChoices(facilities) {
  const options = [new Option("全体", "all")];
  if (!hc.enabled) return options;
  if (hc.user?.staff_id != null) options.push(new Option("自分の担当", "mine"));
  options.push(new Option("個人宅", "home"));
  const count = new Map();
  for (const row of facilities) count.set(row.name, (count.get(row.name) || 0) + 1);
  for (const facility of facilities) {
    const label = facility.name + (count.get(facility.name) > 1 ? `（ID ${facility.facility_id}）` : "");
    options.push(new Option(`施設: ${label}`, `facility:${facility.facility_id}`));
    for (const unit of facility.units || []) if (unit.active) options.push(
      new Option(`ユニット: ${label} ${unit.name}`, `unit:${unit.unit_id}`));
  }
  return options;
}
function syncScopeName(scope) {
  const select = $("hc-scope"), bar = $("hc-scope-bar"), choice = bar.querySelector(".scope-choice");
  const label = [...select.options].find(option => option.value === scope)?.textContent || (scope === "all" ? "全体" : "範囲を選択");
  $("scope-name").textContent = label.replace(/^(施設|ユニット): /, "");
  const title = `患者の範囲: ${label}`;
  select.title = title;
  if (choice) choice.title = title;
  const use = bar.querySelector(".scope-icon use");
  const kind = scope === "mine" ? "user" : /^(facility|unit):/.test(scope) ? "facilities" : "patients";
  use?.setAttribute("href", `#i-${kind}`);
  bar.dataset.filtered = scope && scope !== "all" ? "true" : "false";
}
async function loadScopeBar(facilities = null) {
  const select = $("hc-scope"), params = hashParams();
  const requested = params.getAll("scope").length > 1 ? "" : params.get("scope") ?? "all";
  $("hc-scope-bar").hidden = !hc.enabled && requested === "all";
  if (!hc.enabled && requested === "all") return true;
  const unavailable = hc.enabled && !facilities;
  const options = scopeChoices(facilities?.items || []);
  select.replaceChildren(...options);
  syncScopeName(options.some(option => option.value === requested) ? requested : "");
  if (!options.some(option => option.value === requested) || !await applyScope(requested)) {
    // A missing option (including an unavailable ledger or staff session) must not
    // turn a narrowed deep link into an all-patient view.
    const missing = new Option("範囲を選択", ""); missing.disabled = true;
    select.prepend(missing); select.value = "";
    syncScopeName("");
    shell.setMode("scope"); document.body.dataset.listKind = "none";
    select.onchange = () => {
      if (!select.value) return;
      params.set("scope", select.value);
      writeHashParams(params);
      location.reload();
    };
    scopeNote();
    $("hc-tools").hidden = false;
    renderScreenNav();
    installAccountMenu();
    shell.heading("範囲を選んでください");
    hcMain(el("p", "リンクの範囲を確認できませんでした。「更新」で読み直すか、表示する患者の範囲を選び直してください。", "state-note"));
    return false;
  }
  if (unavailable) scopeNote("施設の一覧は取得できませんでした。「更新」で読み直せます。");
  select.onchange = async () => {
    if (!await applyScope(select.value)) return;
    await setScreen(hc.mode, hc.mode === "patients" ? {view: hc.patientView, section: hc.patientSection} : {});
  };
  return true;
}
// Resolve before changing the displayed scope. A late lookup or a failed read
// cannot relabel a previous list. The outside count is advisory and never blocks navigation.
async function applyScope(scope) {
  const request = ++scopeRequest, select = $("hc-scope");
  let resolved = null;
  if (scope !== "all") {
    scopeNote("切り替え中です。表示は変更前の範囲です。");
    try {
      resolved = await api("hc/scope", {scope, actor: hc.actor});
      if (!Array.isArray(resolved.patients) || !Array.isArray(resolved.projects) || resolved.scope !== scope) throw new Error();
    } catch {
      if (request === scopeRequest) {
        select.value = hc.scope;
        scopeNote("範囲を切り替えられませんでした。選び直してください。");
      }
      return false;
    }
  }
  if (request !== scopeRequest) return false;
  if (hasEditors(hc.page)) {
    select.value = hc.scope;
    const proceed = await leaveEditors(hc.page, () => true);
    if (request !== scopeRequest) return false;
    if (!proceed) {scopeNote(); return false;}
  }
  hc.scope = scope; hc.scopeResolved = resolved;
  // The chat deck drops every patient's reading state, closed columns and saved posts.
  if (typeof chatCheckEpoch === "function") chatCheckEpoch();
  select.value = scope;
  syncScopeName(scope);
  if (hc.patient != null && !scopeAllowsPatient(hc.patient)) hc.patient = null;
  if (state.lastProject != null && !scopeAllowsProject(state.lastProject)) state.lastProject = null;
  hc.patients = []; hc.people = [];
  invalidateNavBadges();
  scopeNote(resolved ? "範囲外の緊急を数えています…" : "");
  return true;
}
function showOutsideUrgent(data) {
  if (data?.computed === false) return scopeNote("範囲外の緊急はまだ集計されていません");
  const {urgent, incomplete} = data?.outside || {};
  if (![urgent, incomplete].every(n => Number.isSafeInteger(n) && n >= 0)) {
    return scopeNote("範囲外の緊急は数えられませんでした");
  }
  // The two source rooms of one channel may both be incomplete.
  const note = incomplete ? `（MCSの投稿に未取得がある部屋 ${incomplete}件）` : "";
  if (!urgent && incomplete) return scopeNote("範囲外の緊急は未確定" + note);
  scopeNote(`範囲外の緊急 ${urgent}件` + note, !urgent);
}
function scopeAllowsProject(project) {
  return !hc.enabled || hc.scope === "all" || Boolean(hc.scopeResolved?.projects.includes(Number(project)));
}
function scopeAllowsPatient(patient) {
  return !hc.enabled || hc.scope === "all" || Boolean(hc.scopeResolved?.patients.includes(Number(patient)));
}
function scopedRows(rows, key) {
  if (!hc.enabled || hc.scope === "all") return rows;
  return rows.filter(row => key === "project" ? scopeAllowsProject(row.project_id) : scopeAllowsPatient(row.patient_id));
}
// A selection belongs to a specific pair. Switching the room requires a fresh decision.
function linkChoice(row, onChange) {
  const tr = el("tr"), person = el("td", null, "hc-key"), room = el("td"), decision = el("td");
  tr.setAttribute("role", "row");
  for (const cell of [person, room, decision]) cell.setAttribute("role", "cell");
  const id = row.patient_id, who = `${row.name}（患者ID ${id}）`;
  const identity = [`患者ID ${id}`, row.kana, row.birth_date && `${row.birth_date}生`].filter(Boolean).join(" · ");
  person.append(el("b", row.name), el("small", identity));
  const select = el("select"), choice = el("div", null, "hc-link-choice");
  choice.setAttribute("role", "group"); choice.setAttribute("aria-label", `${who} の対応付け`);
  const note = el("p", null, "hc-link-result");
  const multiple = row.candidates.length > 1;
  const item = {patient: id, room: multiple ? null : row.candidates[0], action: "later", note,
    expected_history: row.expected_history, expected_patient_version: row.expected_patient_version};
  const roomLabel = candidate => `${mcsIds(candidate)}　${candidate.patient_name}`;
  const choose = action => {
    if (action === "link" && !item.room) return;
    item.action = action;
    for (const button of choice.children) {
      button.setAttribute("aria-pressed", String(button.value === action));
      button.disabled = button.value === "link" && !item.room;
    }
    tr.dataset.link = action;
  };
  const decide = action => {choose(action); onChange();};
  if (multiple) {
    select.setAttribute("aria-label", `${who} と対応付けるMCSの候補`);
    select.append(new Option(`候補${row.candidates.length}件から選択`, ""));
    for (const candidate of row.candidates) select.append(new Option(roomLabel(candidate), String(candidate.project_id)));
    select.onchange = () => {
      if (select.disabled) return;
      item.room = row.candidates.find(candidate => candidate.project_id === Number(select.value)) || null;
      decide("later");
    };
    room.append(select);
  } else room.append(el("span", roomLabel(item.room)));
  for (const [action, label] of [["link", "結ぶ"], ["reject", "結ばない"], ["later", "後で"]]) {
    const button = el("button", label, "chip chip-filter");
    button.type = "button"; button.value = action;
    button.onclick = () => {if (!button.disabled) decide(action);};
    choice.append(button);
  }
  choose("later");
  decision.append(choice, note);
  tr.append(person, room, decision);
  item.tr = tr;
  item.lock = locked => {
    select.disabled = locked;
    for (const button of choice.children) button.disabled = locked || (button.value === "link" && !item.room);
  };
  item.review = () => [`患者ID ${id}`, [row.name, row.kana, row.birth_date && `${row.birth_date}生`, roomLabel(item.room)].filter(Boolean).join("\n")];
  return item;
}

function linkReviewForm(patients, current, loadTime) {
  const {table, body} = rowTable(["ケアボードの患者", "MCSの候補", "対応付け"], {label: "MCSとの対応付け候補", className: "hc-table hc-link-table"});
  const items = patients.map(row => linkChoice(row, redraw));
  body.append(...items.map(item => item.tr));
  const reason = el("input"); reason.placeholder = "例　導入時の名簿確認"; reason.maxLength = 200; reason.autocomplete = "off";
  const summary = el("p", null, "hc-quiet"), message = el("p", null, "state-note");
  // The first estimate uses the just-completed read of the candidates. Later ones use actual save and reload times.
  const save = batchTimes.linkSave ?? loadTime, reload = batchTimes.linkReload ?? loadTime;
  const estimate = () => batchEstimate(`目安　合計${batchDuration(save + reload)}`,
    `照合・保存 ${batchDuration(save)}`, `一覧の更新 ${batchDuration(reload)}`);
  const timing = estimate();
  timing.id = "hc-link-estimate";
  summary.setAttribute("role", "status"); message.setAttribute("role", "alert");
  const confirm = el("button", "選んだ内容を確認", "button button-primary"); confirm.type = "button";
  confirm.setAttribute("aria-describedby", timing.id);
  const form = el("div", null, "hc-link-confirm", el("label", null, "", el("span", "対応付けの理由（任意）"), reason), confirm);
  // Never offer the same batch after success (even partial), or after an uncertain reply.
  let sending = false, settled = false;
  const chosen = () => items.filter(item => item.action === "link" && item.room);
  function redraw() {
    if (sending || settled) return;
    const selected = chosen(), count = selected.length;
    const rejected = items.filter(item => item.action === "reject").length;
    const seen = new Set(), duplicate = new Set();
    for (const {room} of selected) {
      if (seen.has(room.project_id)) duplicate.add(room.project_id);
      seen.add(room.project_id);
    }
    for (const item of items) {
      const conflict = item.action === "link" && duplicate.has(item.room.project_id);
      item.note.textContent = conflict ? "同じMCS IDを別の患者にも選んでいます。" : "";
    }
    message.textContent = duplicate.size ? "同じMCS IDに結ぶ患者は1人だけ選んでください。"
      : count > 200 ? "一度に対応付けられるのは200件までです。選ぶ人数を減らしてください。" : "";
    summary.textContent = `結ぶ ${count} 件・結ばない ${rejected} 件・後で ${items.length - count - rejected} 件`;
    confirm.disabled = !count || count > 200 || duplicate.size > 0;
    timing.hidden = confirm.disabled;
  }
  const lock = locked => {
    sending = locked;
    confirm.disabled = reason.disabled = locked;
    for (const item of items) item.lock(locked);
    if (!locked) redraw();
  };
  redraw();
  confirm.onclick = async () => {
    if (sending || settled || confirm.disabled || !current() || hc.scope !== "all") return;
    const actor = hc.actor;
    if (actor == null) {
      message.textContent = hc.resident ? "職員としてログインしてから確認してください。" : "画面上部で操作者を選んでから、もう一度確認してください。";
      if (!hc.resident) $("hc-actor").focus();
      return;
    }
    const selected = chosen(), rows = selected.map(item => ({
      patient: item.patient, project: item.room.project_id, expected_room: item.room.revision,
      expected_history: item.expected_history, expected_patient_version: item.expected_patient_version,
    }));
    const staff = hc.staff.find(s => s.staff_id === actor), why = reason.value;
    message.textContent = "";
    const ok = await reviewAction({title: `${rows.length}件の対応付けを確認`,
      estimate: estimate(),
      fields: [["操作者", `${staff?.name || "職員"}\n職員ID ${actor}`], ...selected.map(item => item.review()), ["理由", why.trim()]],
      description: "患者ごとに氏名、患者IDとMCS IDの組み合わせを確かめてください。", accept: `${rows.length}件を対応付ける`});
    if (!ok || !current() || hc.scope !== "all" || sending || settled) return;
    if (hc.actor !== actor || reason.value !== why || selected.length !== chosen().length ||
        selected.some((item, i) => item.action !== "link" || item.room?.project_id !== rows[i].project)) {
      message.textContent = "確認中に内容が変わりました。もう一度確認してください。"; return;
    }
    lock(true); timing.hidden = true;
    try {
      const started = batchNow();
      const result = await batchStep(summary, `1/2　${rows.length}件を照合して保存しています…`,
        () => hcPost("link.bulk", {rows, reason: why}, {quiet: true}));
      if (!current()) return;
      settled = true;
      batchTimes.linkSave = batchNow() - started;
      const results = new Map((Array.isArray(result.results) ? result.results : []).map(row => [row?.patient, row]));
      for (const item of selected) {
        const row = results.get(item.patient);
        const known = row?.project === item.room.project_id && typeof row.ok === "boolean";
        if (!known || !row.ok) item.tr.dataset.link = "failed";
        item.note.textContent = !known ? "結果を確認できませんでした。"
          : row.ok ? "対応付けました。" : `対応付けできませんでした。${HC_ERRORS[row.error] || "読み直して確認してください。"}`;
      }
      const complete = rows.every(({patient, project}) => {
        const row = results.get(patient);
        return row?.project === project && typeof row.ok === "boolean";
      });
      const linked = rows.filter(row => results.get(row.patient)?.ok).length;
      const outcome = complete ? `${linked} 件を対応付けました。` + (linked < rows.length ? `${rows.length - linked} 件は失敗しました。各行で理由を確認してください。` : "")
        : "結果を確認できませんでした。「更新」で候補を読み直して確かめてください。";
      const refreshing = batchNow();
      const loaded = await batchStep(summary, `${outcome}　2/2　患者一覧を更新しています…`, loadHcPatients);
      if (!current()) return;
      summary.textContent = outcome;
      if (loaded === false) message.textContent = "患者一覧は読み直せませんでした。";
      else batchTimes.linkReload = batchNow() - refreshing;
    } catch (error) {
      if (!current()) return;
      settled ||= error.code === "outcome_unknown";
      if (!settled) lock(false);
      else summary.textContent = "";
      message.textContent = settled ? "対応付けできたか確認できませんでした。「更新」で候補を読み直して確かめてください。" : error.message;
    }
  };
  return [table, summary, timing, form, message];
}

async function showLinkReview() {
  const current = hcScreen(); markPatient(null);
  shell.heading("MCSとの対応付け", "患者情報");
  if (hc.scope !== "all") {
    const all = el("button", "全体に切り替えて候補を見る", "button");
    all.type = "button"; all.onclick = async () => {
      if (await applyScope("all") && current()) return setScreen("patients", {section: "links"});
    };
    hcMain(card("患者の範囲を確認", [el("p", "対応付け前のMCSの部屋は施設や担当が分からないため、候補は「全体」で確認できます。"), all]));
    return;
  }
  hcMain(el("p", "対応付けの候補を読み込んでいます。", "empty"));
  const started = batchNow();
  let data;
  try {data = await api("hc/link-candidates");} catch (error) {
    if (current()) hcMain(readProblem("対応付けの候補を読み込めませんでした。", error, showLinkReview));
    return;
  }
  if (!current()) return;
  const candidates = data.patients.filter(row => row.candidates.length);
  const matched = new Set(candidates.flatMap(row => row.candidates.map(item => item.project_id)));
  const unmatched = data.rooms.filter(room => !matched.has(room.project_id));
  const pieces = [];
  if (candidates.length) {
    pieces.push(el("p", "氏名が一致する候補だけを並べています。自動では対応付けません。", "hc-quiet"),
      el("p", "「結ぶ」だけを保存します。「結ばない」「後で」は画面を離れると消えます。", "hc-quiet"),
      ...linkReviewForm(candidates, current, batchNow() - started));
  } else pieces.push(el("p", "氏名が一致する未連携の患者はいません。"));
  pieces.push(el("p", "施設のグループは候補に含みません。", "hc-quiet"));
  if (unmatched.length) {
    const list = el("details", null, "hc-link-unmatched", el("summary", `ケアボードに同じ氏名の患者がいないMCSの部屋（${unmatched.length}件）`));
    for (const room of unmatched) list.append(el("p", `${room.patient_name || "名前未取得"}（${mcsIds(room)}）`));
    pieces.push(list);
  }
  hcMain(card(`対応付けの候補　${candidates.length}人`, pieces, {wide: true}));
}
function participationList(rows, title, describe) {
  const section = el("section", null, "hc-participation-section", el("h3", `${title} ${rows.length}人`));
  const list = el("div", null, "hc-card-list"), more = el("button", null, "text-button", {type: "button"});
  let offset = 0;
  function appendPage() {
    const start = offset;
    for (const row of rows.slice(start, start + 10)) {
      const name = `${row.name}（患者ID ${row.patient_id}）`;
      list.append(itemRow({...row, patient_name: name}, {
        meta: [row.kana, describe(row)].filter(Boolean).join(" · "),
        onOpen: () => openPatient(row.patient_id),
      }));
      ++offset;
    }
    more.hidden = offset >= rows.length;
    more.textContent = `さらに表示（残り${rows.length - offset}人）`;
    if (start) list.children[start].focus();
  }
  more.onclick = appendPage;
  section.append(list, more);
  appendPage();
  return section;
}
function unlinkedPatientsCard() {
  const host = el("div", null, "hc-participation");
  const load = async () => {
    host.replaceChildren(el("span", "MCSの連携状況を確認中…", "hc-quiet"));
    try {
      const data = await api("hc/participation");
      if (!host.isConnected) return;
      const unlinked = scopedRows(data.unlinked, "patient"), narrow = scopedRows(data.narrow, "patient");
      const counts = data.unmeasured;
      const missing = [[counts.incomplete, "取得未完了"], [counts.no_posts, "直近の記録なし"],
        [counts.profession_unknown, "職種不明"], [counts.shared_room, "共用ルーム"], [counts.out_of_scope, "閲覧範囲外"]]
        .filter(([count]) => count).map(([count, label]) => `${label}${count}件`);
      const expandable = unlinked.length || narrow.length;
      const summary = el(expandable ? "summary" : "div", null, "participation-summary",
        chip(`MCS未連携 ${unlinked.length}人`, unlinked.length ? "warn" : "muted"),
        chip(`投稿が1職種 ${narrow.length}人`, narrow.length ? "warn" : "muted"));
      // The API reports exclusions for the entire directory, without identifiers to re-filter by unit.
      if (missing.length) summary.append(el("span", `${hc.scope === "all" ? "" : "全体の"}集計外　${missing.join("・")}`));
      const help = actionHelp("MCSの連携状況",
        `MCS未連携は、MCSと対応付けていない患者です。投稿の職種は直近${data.window_days || 30}日間の記録で集計します。`);
      if (!expandable) {host.replaceChildren(summary, help); return;}
      summary.append(el("span", "対象者", "participation-label", icon("chevron")));
      const details = el("details", null, "", summary);
      details.ontoggle = () => {
        if (!details.open || details.children.length > 1) return;
        const groups = el("div", null, "participation-groups");
        if (unlinked.length) groups.append(participationList(unlinked, "MCS未連携", patient => {
          const visit = patient.next_visit;
          return visit ? `次の訪問 ${dayLabel(visit.visit_date)}${visit.start_time ? " " + visit.start_time : ""}` : "";
        }));
        if (narrow.length) groups.append(participationList(narrow, "投稿が1職種", patient =>
          `直近${data.window_days || 30}日　${patient.profession}のみ ${patient.posts}件`));
        details.append(groups);
      };
      host.replaceChildren(details, help);
    } catch (error) {
      host.replaceChildren(readProblem("MCSの連携状況を取得できませんでした。", error, load));
    }
  };
  load();
  return host;
}
function showDirectory() {
  const host = el("section", null, "directory");
  host.setAttribute("aria-label", "患者一覧");
  $("directory-actions").replaceChildren(...directoryActions());
  shell.heading("患者一覧");
  hcMain(unlinkedPatientsCard(), host);
  shell.placePatients(host);
}
// Only the mark the reader selected may open a post. Some marks represent a
// signal or a visit and do not point to a message at all.
const BOARD_LABELS = {rx_change: "薬の変更", admission: "入院", discharge: "退院", transfer: "転院・移動", fall: "転倒",
  visit: "訪問予定"};
function boardMessages(person, marks) {
  const sources = channelIds(person), messages = new Map();
  for (const mark of marks) for (const ref of mark.refs || []) {
    const id = ref?.message_id, project = ref?.project_id ?? person.project_id;
    if (Number.isSafeInteger(id) && id > 0 && sources.includes(project)) messages.set(id, project);
  }
  return [...messages];
}
function boardMark(person, date, mark) {
  const ids = boardMessages(person, [mark]);
  const label = (ITEM_KIND_LABELS[mark.kind] && itemKindLabel(mark.kind)) || BOARD_LABELS[mark.kind] || hc.vocabulary?.followup_kinds?.[mark.kind] || followupKindFallback[mark.kind] || mark.label || "記録";
  const text = mark.count > 1 ? `${label} ${mark.count}` : label;
  const visit = mark.kind === "visit" && (mark.refs || []).some(ref => ref?.visit_id);
  const node = el(ids.length || visit ? "button" : "span", text, "board-mark");
  node.dataset.kind = mark.kind;
  if (!ids.length && !visit) return node;
  node.type = "button";
  const subject = `${person.patient_name || "患者"}（${mcsIds(person)}）`;
  const action = visit ? "訪問予定を開く" : ids.length === 1 ? "投稿を開く" : "投稿を選択";
  node.setAttribute("aria-label", `${text}　${subject}　${longDay(date)}　${action}`);
  node.title = `${dayLabel(date)}　${action}`;
  node.onclick = () => {
    if (visit) return setScreen("visits", {date});
    if (ids.length === 1) return openLinkedMessage(ids[0][1], ids[0][0]);
    const list = el("div", null, "board-posts");
    for (const [id, project] of ids) {
      const source = person.project_ids ? (project === person.project_id ? "医療者側　" : "患者側　") : "";
      const go = el("button", `${source}投稿ID ${id} を開く`, "button", icon("chevron"));
      go.type = "button";
      go.onclick = () => openLinkedMessage(project, id);
      list.append(go);
    }
    if (mark.ref_count > mark.refs.length) list.append(el("p", `参照${mark.ref_count}件のうち先頭${mark.refs.length}件から、投稿に移動できるものを表示しています。`, "hc-quiet"));
    $("detail-title").textContent = `${label}の投稿を選択`;
    $("detail-position").textContent = dayLabel(date);
    openItemPanel(card(subject, [list]));
  };
  return node;
}
function boardDay(person, day) {
  const cell = el("td", null, day.marks.length ? "board-day" : "board-day board-day-empty");
  cell.setAttribute("role", "cell");
  cell.append(el("span", dayLabel(day.date), "board-date"));
  const marks = el("div", null, "board-marks");
  if (day.state === "incomplete" || day.state === "unverified") {
    const missing = day.state === "unverified" ? "未確認" : "取得不足";
    marks.append(el("span", missing, "board-missing"));
  } else if (!day.marks.length) {
    marks.append(el("span", "—", "board-none"));
    cell.setAttribute("aria-label", `${dayLabel(day.date)}　表示する印はありません`);
  }
  for (const mark of day.marks) marks.append(boardMark(person, day.date, mark));
  cell.append(marks);
  const targets = boardMessages(person, day.marks);
  if (targets.length === 1) {
    cell.tabIndex = 0;
    cell.classList.add("board-cell-linked");
    const [message, project] = targets[0];
    const open = () => openLinkedMessage(project, message);
    cell.setAttribute("aria-label", `${person.patient_name || "患者"}　${mcsIds(person)}　${longDay(day.date)}　投稿を開く`);
    cell.onclick = event => {if (event.target === cell || event.target === marks) open();};
    cell.onkeydown = event => {
      if (event.target === cell && (event.key === "Enter" || event.key === " ")) {
        event.preventDefault(); return open();
      }
    };
  }
  return cell;
}
function boardStatus(person) {
  const incomplete = person.days.some(day => day.state === "incomplete");
  const missing = person.days.filter(day => day.state === "unverified").map(day => day.date);
  const marked = person.days.some(day => day.marks.length);
  return {person, marked, incomplete, missing, uncertain: incomplete || missing.length > 0};
}
function boardRow({person, marked, incomplete, missing}) {
  const row = el("tr"), name = el("th");
  row.setAttribute("role", "row"); name.scope = "row"; name.setAttribute("role", "rowheader");
  const patient = el("button", null, "board-person", el("b", person.patient_name || "氏名未取得"), el("span", `MCS ID ${person.project_id}`));
  patient.type = "button";
  patient.onclick = () => openLinkedPatient(person.project_id);
  name.append(patient);
  if (person.is_archived) name.append(chip("アーカイブ", "muted"));
  if (person.status) name.append(el("div", person.status, "board-status"));
  if (incomplete) name.append(chip(fetchStateLabel(person.fetch_state), "warn"));
  if (missing.length) {
    const start = dayLabel(missing[0]), end = dayLabel(missing[missing.length - 1]);
    const period = missing.length === 1 ? start : `${start}〜${end}`;
    name.append(el("p", `${period}は取得未確認`, "board-coverage board-compact"));
  }
  if (!incomplete && !missing.length && !marked) name.append(el("p", "この期間に表示する印はありません。", "hc-quiet board-compact"));
  row.append(name, ...person.days.map(day => boardDay(person, day)));
  return row;
}
// The column heads of a seven-day board: the person column, then one column per day.
function boardHeader(days, label, note) {
  const head = el("thead"), header = el("tr");
  head.setAttribute("role", "rowgroup"); header.setAttribute("role", "row");
  const column = (text, sub) => {
    const cell = el("th", text);
    cell.scope = "col"; cell.setAttribute("role", "columnheader");
    if (sub) cell.append(el("span", sub));
    header.append(cell);
  };
  column(label, note);
  for (const date of days) {
    const day = dayOf(date);
    column(`${day.getUTCMonth() + 1}/${day.getUTCDate()}`, `${WEEKDAYS[day.getUTCDay()]}曜`);
  }
  head.append(header);
  return head;
}
async function showPatientBoard() {
  state.panel = "";
  shell.heading("直近7日の変化", "MCSの患者");
  const host = el("div", null, "board-panel");
  hcMain(host);
  const request = state.mainRequest;
  const current = () => request === state.mainRequest && host.isConnected;
  host.append(el("p", "直近7日の変化を読み込んでいます。", "empty"));
  let data;
  try {data = await api("board", scopeParams());}
  catch (error) {
    if (current()) host.replaceChildren(readProblem("直近7日の変化を読み込めませんでした。", error, showPatientBoard));
    return;
  }
  if (!current()) return;
  if (data.computed === false) {
    host.replaceChildren(el("p", "日ごとの変化はまだ集計されていません。次の更新の後に表示されます。", "empty"));
    return;
  }
  const people = scopedRows(data.items || [], "project");
  if (!people.length) {
    host.replaceChildren(el("p", "この範囲で表示できるMCSの患者はいません。", "empty"));
    return;
  }
  const table = el("table", null, "patient-board"), body = el("tbody");
  table.setAttribute("role", "table"); table.setAttribute("aria-label", "患者ごとの直近7日の変化");
  body.setAttribute("role", "rowgroup");
  table.append(boardHeader(data.days, "患者", "確認項目・次回訪問"), body);
  // Filter totals cover the whole response, even before later rows have been drawn.
  const rows = people.map(boardStatus);
  const count = key => rows.filter(item => item[key]).length;
  const tools = el("div", null, "board-tools"), filter = pickList([["all", `全員　${rows.length}人`],
    ["marked", `印あり　${count("marked")}人`], ["uncertain", `取得の確認が必要　${count("uncertain")}人`]]);
  filter.setAttribute("aria-label", "表示する患者を絞り込み");
  const empty = el("p", "条件に合う患者はいません。", "empty");
  empty.setAttribute("role", "status"); empty.hidden = true;
  let drawn = 0;
  const hidden = item => Boolean(filter.value && filter.value !== "all" && !item[filter.value]);
  filter.onchange = () => {
    for (const item of rows) if (item.row) item.row.hidden = hidden(item);
    table.hidden = rows.every(hidden);
    empty.hidden = !table.hidden;
  };
  function next() {
    if (!current()) return;
    const batch = rows.slice(drawn, drawn + DIRECTORY_CHUNK);
    for (const item of batch) {
      item.row = boardRow(item);
      item.row.hidden = hidden(item);
    }
    body.append(...batch.map(item => item.row));
    drawn += batch.length;
    if (drawn < rows.length) continuePatientRows(next);
    else body.removeAttribute("aria-busy");
  }
  tools.append(el("strong", `${dayLabel(data.days[0])} 〜 ${dayLabel(data.days[data.days.length - 1])}`), filter);
  host.replaceChildren(tools, el("p", "「取得不足」は一部または全部が未取得、「未確認」はその日の終わりまで取得できたか不明です。", "board-help"), table, empty);
  body.setAttribute("aria-busy", "true");
  next();
}

// An MCS-only entry may be a pending import or a shared room. It has no care-board
// record to edit. Confirm the exact channel before showing the read-only information.
function openRoomInfo(room) {
  if (!visibleChannel(room)) return;
  return setScreen("patients", {section: "info", project: room.project_id, openInfo: room});
}
async function showRoomInfo(project, expected) {
  const current = hcScreen();
  shell.heading("患者情報", "", [], [], `MCS ID ${project}`);
  hcMain(el("p", "患者情報を確認しています…", "state-note", {role: "status"}));
  try {
    const room = await rememberedPatient(project, current);
    if (!current()) return;
    if (!room || !visibleChannel(room) || expected && !sameChannel(room, expected)) {
      hcMain(el("p", "MCSの部屋や閲覧範囲が変わりました。患者一覧で選び直してください。", "state-note"));
      return;
    }
    const chips = [chip("閲覧専用", "muted"), ...fetchChips(room)];
    if (room.is_archived) chips.push(chip("アーカイブ", "muted"));
    shell.heading(patientTitle(room), "患者情報", chips, [], mcsIds(room));
    const details = kv([["ステーション", room.station_name], ["グループ", room.group_name],
      ["疾患", room.disease], ["保存済みの投稿", `${room.message_count}件`],
      ["最終投稿", room.latest_at != null ? postTime(room.latest_at) : null]]);
    const open = el("button", "MCSの投稿・背景を開く", "button button-primary", {type: "button",
      onclick: () => current() && setScreen("patients", {project: room.project_id, openRoom: true, info: room})});
    const nodes = room.is_group ? [el("p", "施設で共有する部屋です。複数の入居者の投稿が含まれます。", "state-note"), details] : [details];
    hcMain(card("MCSの情報", nodes, {wide: true, actions: [open]}));
  } catch (error) {
    if (current()) hcMain(readProblem("患者情報を読み込めませんでした。", error, () => showRoomInfo(project, expected)));
  }
}
async function showPatientsScreen(options = {}) {
  if (options.invalidTarget && hc.patientView !== "mcs") {
    hc.patient = null;
    return patientUnavailable("リンクを確認してください", "患者の指定を読み取れません。一覧から選び直してください。");
  }
  if (hc.patientView === "mcs") {
    if (options.item) shell.heading("通知の投稿を確認しています…");
    else if (options.project != null) shell.heading("患者を確認しています…", "", [], [], `MCS ID ${options.project}`);
    else shell.heading("患者を選んでください");
    ++state.contextRequest; abortRead("context"); clearTimeline();
    $("patient-context").replaceChildren(); $("panel-view").replaceChildren();
    $("timeline-status").textContent = "患者を選ぶと投稿を表示します。";
    $("panel-view").hidden = !state.panel; $("timeline").hidden = false; $("timeline-status").hidden = false;
    if (options.invalidTarget) return patientUnavailable("リンクを確認してください", "患者または投稿の指定を読み取れません。一覧から選び直してください。");
    if (options.item) {
      $("timeline-status").textContent = "患者と投稿を照合しています。";
      return loadNotification(options.item);
    }
    if (options.project != null) {
      $("timeline-status").textContent = "指定された患者を確認しています…";
      if (hc.enabled) {
        const request = state.patientRequest;
        return openRoomTarget(options.project, {linked: options.linked, info: options.info,
          current: () => request === state.patientRequest && !state.project && !closingSession});
      }
    }
    return;
  }
  if (hc.patientSection === "info") return showRoomInfo(options.project, options.openInfo);
  if (hc.patientSection === "board") return showPatientBoard();
  if (hc.patientSection === "links") return showLinkReview();
  if (options.newPatient) return showHcPatient(null);
  if (options.patient != null) return showHcPatient(options.patient, options.tab, options.section);
  showDirectory();
}
function preparePatientScreen(options) {
  // Old bookmarks may name a list tab. Only a concrete room or notification opens the MCS reader.
  const info = hc.enabled && options.section === "info" && options.project != null;
  const reading = !hc.enabled || !info && (options.item || options.project != null ||
    options.view === "mcs" && !options.directory && state.lastProject != null);
  hc.patientView = reading ? "mcs" : "unified";
  hc.patientSection = !reading && options.patient == null && !options.invalidTarget &&
    (info || ["links", "board"].includes(options.section)) ? options.section : null;
  hc.patient = reading || options.invalidTarget ? null : options.patient ?? null;
  hc.infoProject = info && !options.invalidTarget ? options.project : null;
  if (options.openRoom || options.item) state.panel = "";
  if ("filter" in options) $("patient-filter").value = options.filter || "";
  if ("station" in options) $("patient-station").value = options.station || "";
  for (const option of $("patient-filter").options || []) {
    if (option.value === "mine") option.hidden = !hc.user;
    if (option.value === "unlinked") option.hidden = !hc.enabled;
  }
}
function setScreen(key, options = {}) {
  if (hasEditors(hc.page)) return leaveEditors(hc.page, () => setScreen(key, options));
  const resolved = screenRequest(key, options);
  if (pendingSnapshotGeneration) invalidateNavBadges();
  usePendingSnapshot();
  key = resolved.screen; options = resolved.options;
  const {keep, position} = patientListTransition(key, options);
  const definition = resolved.definition || hcScreens.definition(key);
  if (hc.mode !== key) hc.notice = null;  // a saved write's note belongs to the screen that saved it
  hc.mode = key;
  if (key === "patients") preparePatientScreen(options);
  if (key.includes(".")) hc.patient = options.invalidTarget ? null : options.patient ?? options.id ?? hc.patient;
  if (key === "visits") hc.day = options.date || hc.day || siteToday();
  if (key === "office") hc.officeSection = officeSection(options.section);
  ++state.patientRequest; ++hc.linkRequest; hcScreen();
  livePatientSearch.cancel(); stopPatientListRead(); stopPatientReads();
  state.project = null; closeDetail();
  scroller().scrollTop = 0;
  const view = key === "patients" ? hc.patientView : "";
  shell.setMode(key, view);
  const kind = definition ? screenListKind(definition) : "none";
  const project = options.invalidTarget || options.item ? null :
    options.project ?? (view === "mcs" && !options.directory ? state.lastProject : null);
  state.openPatient = null; state.patients = [];
  if (!keep) {
    ++hc.request;
    $("patients").replaceChildren(el("p", "患者一覧を読み込んでいます。", "empty"));
    $("patient-count").textContent = ""; $("more-patients").hidden = true;
    $("directory-filter").replaceChildren(); $("directory-count").textContent = "";
    $("patients").removeAttribute("aria-busy");
  } else markPatient(hc.patient);
  document.body.dataset.listKind = kind;
  const sortPick = $("patient-sort");
  if (["activity", "name"].includes(sortPick.value)) sortPick.value = kind === "unified" ? "name" : "activity";
  const search = $("patient-search");
  clearSearchError(search);
  if (options.openRoom && !hc.enabled) search.value = "";
  search.maxLength = kind === "hc" ? LEDGER_SEARCH_LIMIT : 200;
  syncPatientIdOption();
  search.placeholder = kind === "mcs" ? "患者名・MCS ID" :
    kind === "unified" ? "氏名・かな・患者ID・MCS ID" : "氏名・かな・患者ID";
  search.setAttribute("aria-label", search.placeholder + "で検索");
  if (hc.enabled || hc.summary) renderScreenNav();
  if (options.item && hc.scope === "all") writeHashParams(new URLSearchParams({item: options.item}));
  // A reload must not turn an unverified patient shortcut into an independent room link.
  else if (!options.invalidTarget) writeScreenHash({project: options.linked || options.info ? null : project});
  let listed;
  if (kind === "mcs" && !options.item) {
    const reading = key !== "chats";
    listed = loadPatients(false, {project: reading ? project : null,
      selection: !reading || options.invalidTarget ? "none" : "first"});
  }
  else if (!keep && (kind === "hc" || kind === "unified")) listed = loadHcPatients({position}).catch(fail);
  const shown = definition.show({...options, project});
  return Promise.all([listed, shown]);
}
// Compatibility for the one-release-old mode names used inside existing cards and tests.
function setMode(mode) {
  const legacy = LEGACY_MODE_MAP[mode] || {screen: mode};
  return setScreen(legacy.screen, legacy);
}
async function loadNotification(item) {
  const request = state.patientRequest, detail = state.detailRequest;
  const current = () => request === state.patientRequest && detail === state.detailRequest && !closingSession;
  let target, message = "通知の投稿を確認できません。元の通知を開き直すか、一覧から患者を選んでください。";
  try {
    target = await api("item", {item});
  } catch (error) {
    message = error.message || message;
  }
  if (!current()) return;
  if (target?.item_id === item && Number.isSafeInteger(target.project_id) && target.project_id > 0 &&
      Number.isSafeInteger(target.message_id) && target.message_id > 0) {
    if (scopeAllowsProject(target.project_id)) return openLinkedMessage(target.project_id, target.message_id);
    message = "現在の表示範囲にはありません。範囲を確かめてから、元の通知を開き直してください。";
  }
  patientUnavailable("通知の投稿を開けませんでした", message);
  if (!hc.enabled) return loadPatients(false, {selection: "none"});
}
// A notification opened in the current tab, or Back to its previous screen, only
// changes the fragment. Our own replaceState calls never emit hashchange.
function watchScreenLinks() {
  globalThis.addEventListener?.("hashchange", event => {
    if (event.newURL === location.href) restoreScreenFromHash({sameTab: true}).catch(fail);
  });
}
async function restoreScreenFromHash({sameTab = false} = {}) {
  if (closingSession || printReturn) return;
  const params = hashParams();
  if (sameTab && !["item", "screen", "mode", "project", "patient", "id"].some(key => params.has(key))) return;
  const {screen, options} = hashScreenRequest(params);
  if (sameTab) {
    const editing = hasEditors(hc.page);
    let problem;
    if (document.querySelector("dialog[open]")) problem = "確認画面を閉じてから、リンクを開き直してください。";
    else if (params.has("scope") && (params.getAll("scope").length !== 1 || params.get("scope") !== hc.scope)) {
      problem = "表示範囲が異なります。範囲を確かめてから、リンクを開き直してください。";
    } else if (editing && options.invalidTarget) problem = "リンクの指定を確認できません。入力中の画面を残しました。";
    if (problem || editing) writeScreenHash();
    if (problem) {fail(new Error(problem)); return;}
    shell.openList(false);
  }
  return setScreen(screen, options);
}
function openPatientRoom(patient, room, target = "") {
  // Mirror the server's omission: a single room carries no project_ids key at all, so channelIds
  // can tell an omitted key apart from a corrupt one.
  const linked = {patient, target, project_id: room.project_id, kind: room.link_kind || room.kind};
  if (Object.hasOwn(room, "project_ids")) linked.project_ids = room.project_ids;
  return openMcs(room.project_id, linked);
}
async function readPatientRoom(linked) {
  // This is a patient shortcut, not an independent MCS room selection. The link may have changed.
  if (!Number.isSafeInteger(linked.patient) || linked.patient <= 0 ||
      !visibleChannel(linked) || !scopeAllowsPatient(linked.patient)) return null;
  const data = await api("hc/sheet-timeline", scopeParams({patient: linked.patient, project: linked.project_id, shortcut: 1}));
  if (data.patient?.patient_id !== linked.patient || !sameChannel(data.mcs, linked) ||
      data.mcs.kind !== linked.kind || !timelineMatches(linked, data.timeline)) return null;
  return data.timeline;
}
function openMcs(projectId, linked = null) {
  // Open the exact room on its timeline, even after a search or a different patient view.
  return setScreen("patients", {view: "mcs", project: projectId, linked, openRoom: true});
}
// Patient links always open the same information shown from the directory.
function openPatient(patientId) {
  return setScreen("patients", {patient: patientId, fromPatient: true});
}
// The selected screen is shown by style and exposed to assistive technology.
function markMode(mode) {
  for (const button of ($("hc-modes")?.querySelectorAll("button") || [])) {
    const picked = button.screenKey === mode;
    button.classList.toggle("selected", picked);
    button.setAttribute("aria-current", picked ? "page" : "false");
  }
}
async function showLinkedPharmacyPatient(projectId) {
  if (!hc.enabled) return;
  // Only the latest selection draws its chip, even when the same patient is selected twice in a row.
  const request = ++hc.linkRequest;
  const current = () => request === hc.linkRequest && state.project === projectId;
  if (current()) $("patient-chips").querySelectorAll(".hc-linked").forEach(node => node.remove());
  try {
    const data = await patientApi("hc/linked", scopeParams({project: projectId, header: 1}));
    if (!current()) return;
    const patients = (data.patients || (data.patient ? [data.patient] : [])).filter(person => scopeAllowsPatient(person.patient_id));
    if (data.kind === "facility_group") {
      // One chip for the whole group, however many residents share the room.
      const count = data.residents ?? patients.length;
      if (!Number.isSafeInteger(count) || count < 1) return;
      const label = hc.scope === "all" ? groupLabel(count) : `施設グループ（表示範囲内の入居者${count}名）`;
      const chip = el("span", label, "chip chip-info hc-linked");
      chip.title = "施設グループで共有するMCSの部屋です。ほかの入居者の投稿が含まれることがあります。";
      $("patient-chips").append(chip);
      return;
    }
    for (const patient of patients) {
      const link = el("button", `患者情報　${patient.name}`, "chip chip-info hc-linked"); link.type = "button";
      link.title = "患者情報で開く"; link.onclick = () => openPatient(patient.patient_id);
      $("patient-chips").append(link);
    }
  } catch (error) {if (current()) fail(error);}
}
async function initHomecare() {
  try {
    const sent = Date.now();
    const session = await api("session");
    hc.csrf = session.csrf; hc.enabled = session.homecare; hc.routes = session.routes; hc.resident = session.resident; hc.user = session.user; hc.login = session.login;
    hc.stamps = session.stamps; hc.vocabulary = session.vocabulary || {}; hc.summary = session.summary;
    hc.roundBatch = session.round_batch;
    if (hc.resident && session.authenticated === false) {closeResidentScreen(); return;}
    hc.readOnly = session.read_only === true;
    if (hc.resident && hc.user) {
      hc.staffAdmin = session.staff_admin;
      hc.personalViewer = session.personal_viewer;
      hc.device = session.device || null;
      watchResidentSession(sent);
    }
    const tools = $("viewer-tools");
    tools.hidden = !(hc.readOnly && hc.resident && hc.user);
    if (!tools.hidden) {
      hc.actor = hc.user.staff_id;
      $("viewer-name").replaceChildren(icon("user"), el("span", hc.user.name), icon("chevron"));
      $("viewer-session").onclick = signOut;
      $("viewer-devices").onclick = () => showDeviceGuide(hc.user, {personal: session.personal_viewer === true});
    }
    $("read-only").hidden = Boolean(opsAvailable());
    $("local-badge").hidden = Boolean(hc.resident);
    loadSections();
    if (!hc.enabled) {
      hc.patientView = "mcs";
      if (!await loadScopeBar()) return;
      watchScreenLinks();
      $("hc-tools").hidden = !hc.summary;
      const params = hashParams();
      if (!params.has("item") && !params.has("project") && (params.has("patient") || params.has("id"))) {
        await setScreen("patients", {view: "mcs", invalidTarget: true});
      } else if (!hc.summary && !params.has("item") && !params.has("project")) {
        await setScreen("chats");
      } else await restoreScreenFromHash();
      return;
    }
    // Only after session verification. These independent reads share no state until all three settle.
    const [meta, staff, places] = await Promise.all([
      api("hc/meta"), api("hc/staff"), api("hc/facilities").catch(() => null),
    ]);
    if (closingSession) return;
    hc.meta = meta;
    installStaff(staff.items);
    if (!await loadScopeBar(places)) return;
    watchScreenLinks();
    $("hc-tools").hidden = false;
    installAccountMenu();
    updateAccountMenu();
    $("hc-actor").onchange = () => {
      const next = $("hc-actor").value;
      if (String(hc.actor || "") === next) return;
      const reloadPatient = hc.actor && hc.page?.reloadForActor && hasEditors(hc.page) ? hc.page.reloadForActor : null;
      const change = () => {
        $("hc-actor").value = next;
        hc.actor = next ? Number(next) : null;
        updateAccountMenu();
        // Another operator: the chat deck forgets what the previous one read and saved.
        if (typeof chatCheckEpoch === "function") chatCheckEpoch();
        if (typeof startNotificationCenter === "function") startNotificationCenter();
        for (const control of $("patient-chips").querySelectorAll(".actor-restricted")) control.refreshActor();
        if (reloadPatient) return reloadPatient();
        if (hc.mode === "office") showOffice();
        else if (hc.mode === "collab" && typeof showCollab === "function") showCollab({section: collabState.tab});
        else for (const control of hc.page?.querySelectorAll(".actor-restricted") || []) control.refreshActor();
      };
      if (reloadPatient || hc.mode === "office" && hasEditors(hc.page)) {
        $("hc-actor").value = hc.actor || "";
        return leaveEditors(hc.page, change);
      }
      change();
    };
    if (typeof startNotificationCenter === "function") startNotificationCenter();
    state.onSelect = showLinkedPharmacyPatient;
    state.onSearch = () => {
      switch (document.body.dataset.listKind) {
        case "mcs": return loadPatients();
        case "unified":
        case "hc": return loadHcPatients({searchMode: "submit"}).catch(fail);
      }
    };
    const startupHash = startupHashParams();
    if (!hc.staff.length && !startupHash.get("screen") && !startupHash.get("mode") && !startupHash.has("project") && !startupHash.has("item")) await setScreen("office", {section: "staff"});
    else await restoreScreenFromHash();
  } catch (error) {
    patientUnavailable("画面を開けませんでした", "「更新」で読み直してください。");
    fail(error);
  }
}
// Deferred screen scripts (pharmacy.js, summary.js) register after this one, and the session request
// can answer in between: start once every screen is registered.
document.addEventListener("DOMContentLoaded", () => initHomecare());
