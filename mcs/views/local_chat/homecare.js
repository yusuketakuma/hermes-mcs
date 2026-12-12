"use strict";
// Home-care core screens (staff, patient register, visit day board, MCS links). Shares $, el, api, fail, state and the UI kit with app.js.
// Occupation modules add their own sections; the core only reads their declared qualifications, roles and visit kinds from api/hc/meta.
const hc = {enabled: false, notice: null, page: null, printSheet: null, routes: false, csrf: "", actor: null, resident: false, user: null, meta: {qualifications: {}, roles: {}, visit_kinds: {}}, staff: [], identityCandidates: [], patients: [], people: [], patient: null, day: null, mode: "patients", patientView: "unified", patientSection: null, request: 0, view: 0, linkRequest: 0, scope: "all", scopeResolved: null,
  // Occupation modules register their own register section and visit-sheet card here (see pharmacy.js).
  modules: {}, navCounts: {today: null, visits: null}, navRequest: 0, navLoaded: false};
const VISIT_STATUS = {planned: "予定", done: "実施", cancelled: "中止"};
const CONTACTS = {patient: "本人", keyperson: "キーパーソン", facility: "施設", other: "その他"};
const KEYPERSON_ROLES = {urgent: "急ぎの連絡先", medication: "薬の受け取り・管理", payment: "支払い", cohabiting: "同居", contract: "契約や同意の相手"};
// Condition names are plain text (never diagnoses); the source of every registration is required so that stays visible.
const CONDITION_SOURCES = {prescription: "処方箋", doctor_document: "医師の指示・情報提供の文書", patient_family: "本人や家族", mcs_post: "MCS の投稿", other: "その他"};
const ALLERGY_KINDS = {allergy: "アレルギー", side_effect: "副作用"};
const CONDITION_FORM = [["name", "病名（必須）"], ["source", "出どころ（必須）", "select", CONDITION_SOURCES], ["confirmed_on", "確かめた日", "date"],
  ["started_on", "始まり", "date"], ["note", "メモ", "textarea"]];
const ALLERGY_FORM = [["kind", "種類（必須）", "select", ALLERGY_KINDS], ["cause", "原因（必須）"], ["symptom", "症状", "textarea"],
  ["timing", "時期"], ["source", "出どころ（必須）", "select", CONDITION_SOURCES], ["confirmed_on", "確かめた日", "date"], ["note", "メモ", "textarea"]];
const KEYPERSON_FORM = [["name", "氏名（必須）"], ["relation", "続柄"], ["phone", "電話", "tel"],
  ["roles", "役割（複数選べます）", "keyperson-roles"], ["note", "連絡しやすい時間など"]];
const PATIENT_STATUS = {active: "利用中", suspended: "休止", ended: "終了"};
const visitForm = () => [["visit_date", "訪問日（必須）", "date"], ["start_time", "開始時刻", "time"],
  ["kind", "種類", "select", hc.meta.visit_kinds], ["staff_id", "訪問する職員", "staff"],
  ["status", "状態", "select", VISIT_STATUS], ["note", "記録・申し送り", "textarea"]];
// The patient form is grouped by meaning; the flat spec is what is read back and sent.
const PATIENT_GROUPS = [
  ["本人", [["name", "氏名（必須）"], ["kana", "フリガナ"], ["birth_date", "生年月日", "date"]]],
  ["連絡先", [["phone", "本人電話", "tel"], ["preferred_contact", "優先連絡先", "select", CONTACTS],
    ["contact_phone", "優先連絡先の電話（施設・その他）", "tel"], ["contact_note", "連絡しやすい時間など"]]],
  ["訪問先", [["postal_code", "郵便番号"], ["address", "住所"], ["residence", "施設・部屋"],
    ["access_note", "訪問先へのアクセス", "textarea"], ["caution_note", "注意事項", "textarea"]]],
  ["利用状態", [["status", "利用状態", "select", PATIENT_STATUS]]]];
const PATIENT_FORM = PATIENT_GROUPS.flatMap(([, fields]) => fields);
const STAFF_FORM = [
  ["name", "氏名（必須）"], ["kana", "フリガナ"], ["qualifications", "資格", "qualifications"],
  ["tailscale_login", "Tailscale のログイン名"], ["admin", "管理者（職員の登録・変更ができる）", "checkbox", false],
  ["active", "在籍", "checkbox", true]];
const HC_ERRORS = {version_conflict: "ほかの人が先に更新しました。最新を読み直してから、もう一度やり直してください。入力した内容は残しています。",
  already_linked: "この患者か MCS の患者は、すでに別の相手と対応付けられています。", identity_already_linked: "この外部の利用者IDは、すでに別の職員に登録されています。", not_linked: "対応付けが見つかりません。読み直してください。",
  already_assigned: "この職員はすでにこの役割の担当です。", admin_required: "この操作は管理者だけができます。",
  not_qualified: "この役割に必要な資格を持つ在籍中の職員を選んでください。", visit_cancelled: "取消しになった訪問には書けません。", role_not_allowed: "この役割は今は使えません。", still_assigned: "担当を持っています。先に担当を交代するか外してください。", team_changed: "ほかの人が先に担当を変えました。最新のケアチームを読み直しました。",
  visit_not_qualified: "この種類の訪問を「実施」にできるのは、必要な資格を持つ職員だけです。記録する人と訪問した職員を確かめてください。",
  event_crosses_midnight: "日付をまたぐ予定は1件では登録できません。その日の23:59までの予定と、翌日の00:00からの予定の2件に分けて登録してください。",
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
  project_not_allowed: "この MCS の患者は閲覧範囲の外です。",
  bad_request: "この操作は受け付けられませんでした。画面を読み直してから、もう一度やり直してください。", bad_scope: "この範囲は選べません。",
  already_resident: "この患者はその日にほかの入居が続いています。先に退去を記録してください。",
  already_absent: "この期間に重なる入院・外泊・休止が、すでに登録されています。",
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
  allergy_rows_exist: "アレルギー・副作用歴の登録があるので「確認してなし」にはできません。先に登録の方を登録終了にしてください。",
  too_many_keypersons: "キーパーソンは1人の患者につき10人までです。",
  output_unknown: "この帳票・形式・項目の組は出力できません。", output_unencodable: "選んだ文字コードでは表せない字があります。UTF-8を選ぶか、字を確かめてください。"};
// A write whose outcome csrfPost cannot know is outcome_unknown: it may have been stored.
async function hcPost(op, body, {quiet = false} = {}) {
  const {ok, unknown, data} = await csrfPost(`api/hc/${op}`, {...body, actor: hc.actor}, hc.csrf);
  if (unknown) throw Object.assign(new Error("サーバーの応答を確かめられず、結果を確認できませんでした。画面を読み直して確かめてください。"), {code: "outcome_unknown", fields: []});
  if (!ok) {const error = new Error(HC_ERRORS[data.error] || "保存できませんでした。"); error.fields = data.fields || []; error.code = data.error; throw error;}
  // A saved write replaces the note of the one before it; ``quiet`` callers show the warnings beside their own result.
  if (!quiet) showNotice(warningText(data.record, data.warnings || []));
  navBadgesStale();
  return data;
}
// A saved write that overlaps a staff member's other plans is kept, and says so at the top of the screen: the form that
// saved closes or redraws, so the note lives on the page (and is re-attached when the screen is rebuilt) until closed.
const WARNING_TEXT = {
  visit_overlap: row => `${row.start_time || "時刻未定"}の訪問（${row.title}・${row.label}）と重なります`,
  staff_unavailable: row => `担当職員に「${row.title}」（${row.label}）が入っています`,
  patient_has_visit: row => `${row.patient_name}には、この日にほかの訪問も登録されています`};
function warningText(record, warnings) {
  const day = record?.visit_date || record?.event_date || record?.round_date;
  const parts = warnings.filter(row => WARNING_TEXT[row.code]).map(row => WARNING_TEXT[row.code](row));
  return parts.length ? `${day ? dayLabel(day) + "の予定を" : ""}保存しました。${parts.join("。")}。時間を確かめてください。` : null;
}
function noticeBar() {
  const box = el("div", null, "hc-notice state-note"), close = el("button", "閉じる", "text-button"); close.type = "button";
  box.setAttribute("role", "status"); close.onclick = () => {hc.notice = null; box.remove();};
  box.append(el("span", hc.notice), close);
  return box;
}
function showNotice(text) {
  hc.notice = text;
  hc.page?.querySelector(".hc-notice")?.remove();
  if (text) hc.page?.prepend(noticeBar());
}

// ---------- Labels and dates ----------
const qualificationLabel = code => hc.meta.qualifications[code] || code;
const kindLabel = kind => hc.meta.visit_kinds[kind] || kind;
const roleLabel = role => hc.meta.roles[role]?.label || role;
const visitChip = visit => chip(VISIT_STATUS[visit.status] || visit.status, visit.status in VISIT_STATUS ? visit.status : "");
const WEEKDAYS = "日月火水木金土";
const dayOf = date => new Date(`${date}T00:00:00Z`);
// The office works in Japan time; dates are calendar days, so they are computed in UTC to avoid the browser's zone.
const siteToday = () => new Date(Date.now() + 9 * 3600e3).toISOString().slice(0, 10);
const shiftDay = (date, days) => {const day = dayOf(date); day.setUTCDate(day.getUTCDate() + days); return day.toISOString().slice(0, 10);};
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
const personText = (name, relation) => name ? `${name}${relation ? `（${relation}）` : ""}` : "";

// ---------- Forms ----------
function field([key, label, type, option], value, form) {
  if (type === "keyperson-roles") {
    const set = el("fieldset", null, "hc-field hc-checks"), held = value || [];
    set.name = key; set.append(el("legend", label));
    for (const [code, text] of Object.entries(KEYPERSON_ROLES)) {
      const item = el("label"), box = el("input"); box.type = "checkbox"; box.name = "keyperson-role"; box.value = code; box.checked = held.includes(code);
      item.append(box, el("span", text)); set.append(item);
    }
    return set;
  }
  if (type === "qualifications") {
    const set = el("fieldset", null, "hc-field hc-checks"), held = value || [];
    set.name = key; set.append(el("legend", label));
    for (const code of [...new Set([...Object.keys(hc.meta.qualifications), ...held])]) {
      const item = el("label"), box = el("input"); box.type = "checkbox"; box.name = "qualification"; box.value = code; box.checked = held.includes(code);
      item.append(box, el("span", qualificationLabel(code))); set.append(item);
    }
    return set;
  }
  const wrap = el("label", null, "hc-field"), id = `hc-${form}-${key}`;
  wrap.append(el("span", label));
  let input;
  if (type === "staff") {
    input = el("select"); input.append(el("option", "未定")); input.firstChild.value = "";
    for (const person of hc.staff.filter(s => s.active || s.staff_id === value)) {const node = el("option", person.name); node.value = String(person.staff_id); input.append(node);}
    input.value = value == null ? "" : String(value);
  } else if (type === "select") {
    input = el("select");
    for (const [choice, text] of Object.entries(option)) {const node = el("option", text); node.value = choice; input.append(node);}
    if (value != null) input.value = String(value);
  } else if (type === "textarea") {input = el("textarea"); input.value = value || "";}
  else if (type === "checkbox") {input = el("input"); input.type = "checkbox"; input.checked = value == null ? option : Boolean(value); wrap.classList.add("hc-check");}
  else {input = el("input"); input.type = type || "text"; input.value = value || ""; input.autocomplete = "off";}
  input.id = id; input.name = key; wrap.append(input);
  return wrap;
}
function formValues(form, spec) {
  const values = {};
  for (const [key, , type] of spec) {
    if (type === "qualifications") {values[key] = [...form.querySelectorAll('[name="qualification"]')].filter(box => box.checked).map(box => box.value); continue;}
    if (type === "keyperson-roles") {values[key] = [...form.querySelectorAll('[name="keyperson-role"]')].filter(box => box.checked).map(box => box.value); continue;}
    const input = form.querySelector(`[name="${key}"]`);
    values[key] = type === "checkbox" ? input.checked : type === "staff" ? (input.value ? Number(input.value) : null) : input.value;
  }
  return values;
}
function recordForm(kind, spec, record, onSaved, {fixed = {}, groups = null, idField = null, extra = null, collect = null} = {}) {
  const form = el("form", null, groups ? "hc-form hc-form-grouped" : "hc-form"), message = el("p", null, "state-note");
  if (groups) for (const [title, fields] of groups) {
    const set = el("fieldset", null, "hc-group"), grid = el("div", null, "hc-group-fields");
    grid.append(...fields.map(item => field(item, record?.[item[0]], kind))); set.append(el("legend", title), grid);
    form.append(set);
  }
  else for (const item of spec) form.append(field(item, record?.[item[0]], kind));
  if (extra) form.append(extra);
  const save = el("button", record ? "保存" : "登録", "button button-primary");
  form.append(save, message);
  let current = record;
  form.onsubmit = async event => {
    event.preventDefault(); save.disabled = true; message.textContent = "";
    for (const node of form.querySelectorAll(".invalid")) node.classList.remove("invalid");
    let data;
    try {
      const values = {...formValues(form, spec), ...(current ? {} : fixed)};
      if (collect) collect(form, values);
      data = current ? await hcPost(`${kind}.update`, {id: current[idField || `${kind}_id`], values, expected_version: current.version})
                     : await hcPost(`${kind}.create`, {values});
    } catch (error) {
      saveFailed(error, save, message, !current);
      for (const name of error.fields || []) form.querySelector(`[name="${name}"]`)?.closest(".hc-field")?.classList.add("invalid");
      return;
    }
    current = data.record;
    await afterSave(save, message, () => onSaved(data.record));
  };
  return form;
}
// A create whose answer was lost may be stored: saving again could register it twice, so 登録 waits for a re-read.
// An update carries its version, so a second try is refused rather than applied twice.
function saveFailed(error, save, message, creating) {
  const unsure = creating && error.code === "outcome_unknown";
  message.textContent = unsure ? "登録できたか確認できませんでした。二重に登録しないよう、画面を読み直して記録を確かめてください。" : error.message;
  save.disabled = unsure;
}
async function afterSave(save, message, refresh) {
  // From here the form edits the stored record, so a retry after a failed refresh never creates it twice.
  save.textContent = "保存"; save.disabled = false;
  try {await refresh();} catch {message.textContent = "保存しました。画面を読み直せませんでした。もう一度保存しても二重には登録されません。";}
}
async function refreshAfterWrite(reload, saved = true) {
  // A change that was saved stays saved; a failed re-read says so instead of looking like a failed change.
  try {await reload();} catch (error) {fail(saved ? {message: "保存しました。画面を読み直せませんでした。更新して確認してください。"} : error);}
}

// ---------- Shared layout: expandable record tables and "＋ …" forms ----------
function rowTable(headers) {
  const table = el("table", null, "rows hc-table"), head = el("tr"), body = el("tbody");
  for (const text of headers) head.append(el("th", text));
  const thead = el("thead"); thead.append(head); table.append(thead, body);
  return {table, body};
}
const emptyRow = (text, span) => {const row = el("tr", null, "hc-empty"), cell = el("td", text); cell.colSpan = span; row.append(cell); return row;};
// A row that only reads: no form behind it.
function plainRow(cells) {
  const row = el("tr");
  for (const value of cells) {
    const cell = el("td");
    if (value instanceof Node) cell.append(value); else cell.textContent = value == null || value === "" ? "—" : String(value);
    row.append(cell);
  }
  return row;
}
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
      const discard = el("button", "取り消す", "text-button"); discard.type = "button"; discard.onclick = () => close();
      area.append(makeForm(), discard);
    }
    area.hidden = !visible; button.setAttribute("aria-expanded", String(visible));
  };
  const close = () => {area.replaceChildren(); show(false);};
  button.onclick = () => show(area.hidden);
  show(open);
  return {button, area, close};
}
// A register section: a wide card whose list redraws itself after a write; "＋ …" opens a new-record form above the list.
// fill(body, reload) draws the history; reload re-reads it after an existing record is saved and leaves the add form
// (and any draft in it) alone. add.form(added) builds the new-record form; `added` re-reads and then discards that form.
function registerSection(title, fill, add = null) {
  const body = el("div", null, "hc-section-body");
  let addForm = null;
  const reload = () => fill(body, reload);
  const added = async () => {await reload(); addForm.close();};
  if (add) addForm = adder(add.label, () => add.form(added));
  fill(body, reload);
  return card(title, addForm ? [addForm.area, body] : [body], {wide: true, actions: addForm ? [addForm.button] : []});
}
function historyPages(list, first, render, fetchPage, label, current) {
  // Older entries load a page at a time below the ones shown; the place they go is kept apart from the form below.
  const more = el("div", null, "hc-more"); let shown = 0;
  const append = page => {
    for (const item of page.items) list.append(render(item));
    shown += page.items.length; more.replaceChildren();
    if (!page.more) return;
    const button = el("button", label, "load-more"); button.type = "button";
    button.onclick = async () => {
      button.disabled = true;
      let failed = null;
      const next = await fetchPage(shown).catch(error => {failed = error; return null;});
      if (!current() || !more.isConnected) return;
      if (next) {append(next); return;}
      // A repeated failure replaces the note rather than stacking another one.
      button.disabled = false; more.querySelector(".state-note")?.remove();
      more.append(el("p", "以前の記録を読み込めませんでした。", "state-note")); fail(failed);
    };
    more.append(button);
  };
  append(first);
  return more;
}

// ---------- Screens ----------
// Each screen takes a turn when it starts; a screen whose answer comes back after another one started draws nothing,
// and a save made on a screen refreshes or moves on only while that screen is still the one shown.
function hcScreen() {const turn = ++hc.view; return () => turn === hc.view;}
function hcMain(...nodes) {const page = el("div", null, "hc-page"); hc.page = page; page.append(...(hc.notice ? [noticeBar()] : []), ...nodes); shell.main(page);}
function markPatient(patientId) {
  for (const button of $("patients").querySelectorAll(".patient")) {
    const picked = button.dataset.patient === String(patientId);
    button.classList.toggle("selected", picked); button.setAttribute("aria-current", picked ? "page" : "false");
  }
}
async function loadStaff() {
  hc.staff = (await api("hc/staff")).items;
  try {hc.identityCandidates = (await api("hc/identity-candidates")).items;} catch {hc.identityCandidates = [];}
  const select = $("hc-actor"); select.replaceChildren(el("option", "操作者を選択"));
  select.firstChild.value = "";
  for (const person of hc.staff.filter(s => s.active)) {const option = el("option", person.name); option.value = String(person.staff_id); select.append(option);}
  if (hc.actor && hc.staff.some(s => s.staff_id === hc.actor && s.active)) select.value = String(hc.actor); else hc.actor = null;
  if (hc.resident) {
    // On the tailnet the server knows who is writing from the Tailscale login; the choice is shown, not made.
    hc.actor = hc.user?.staff_id ?? null; select.value = hc.actor == null ? "" : String(hc.actor); select.disabled = true;
  }
}
const IDENTITY_KINDS = {slack_user: "Slack", discord_user: "Discord", lineworks_user: "LINE WORKS", mcs_sender: "MCS"};
function dutyManager(person) {
  const section = el("section", null, "hc-duties");
  const fmt = min => `${String(Math.floor(min / 60)).padStart(2, "0")}:${String(min % 60).padStart(2, "0")}`;
  const parse = value => {
    const match = /^(\d{1,2}):(\d{2})$/.exec(value || "");
    if (!match) return null;
    const min = Number(match[1]) * 60 + Number(match[2]);
    return min >= 0 && min <= 1439 && Number(match[1]) < 24 && Number(match[2]) < 60 ? min : null;
  };
  const render = () => {
    section.replaceChildren(el("h3", "当番の時間帯"));
    const me = hc.staff.find(x => x.staff_id === hc.actor), canManage = Boolean(me?.admin);
    const active = (person.duties || []).filter(row => !row.ended_at);
    if (!active.length) section.append(el("p", "登録されている当番はありません。", "state-note"));
    const list = el("ul", null, "hc-identity-list");
    for (const row of active) {
      const item = el("li"), end = el("button", "終了", "reply-link");
      item.append(`${fmt(row.start_min)}〜${fmt(row.end_min)}${row.start_min >= row.end_min ? "（日またぎ）" : ""}`);
      if (canManage) {
        end.type = "button";
        end.onclick = async () => {
          if (!globalThis.confirm(`${person.name}の当番 ${fmt(row.start_min)}〜${fmt(row.end_min)} を終了します。`)) return;
          try {
            const answer = await hcPost("duty.end", {id: row.duty_id}, {quiet: true});
            person.duties = (person.duties || []).map(x => x.duty_id === row.duty_id ? answer.record : x);
            render();
          } catch (error) {globalThis.alert(error.message || "終了できませんでした");}
        };
        item.append(" ", end);
      }
      list.append(item);
    }
    if (active.length) section.append(list);
    if (!canManage) {
      if (active.length) section.append(el("p", "当番の登録・終了は管理者だけができます。", "state-note"));
      return;
    }
    const formNode = el("form", null, "hc-form"), start = el("input"), endInput = el("input"), save = el("button", "当番を登録", "button button-primary"), message = el("p", null, "state-note");
    start.type = "time"; start.name = "start"; endInput.type = "time"; endInput.name = "end";
    const startLabel = el("label", null, "hc-field"), endLabel = el("label", null, "hc-field");
    startLabel.append(el("span", "開始"), start);
    endLabel.append(el("span", "終了"), endInput);
    formNode.append(startLabel, endLabel, save, message);
    section.append(el("p", "当番の時間帯は、この職員の経路にも通知が届きます。開始が終了より遅い指定（例: 20:00〜08:00）は日をまたぐ当番です。", "state-note"), formNode);
    formNode.onsubmit = async event => {
      event.preventDefault(); message.textContent = "";
      const startMin = parse(start.value), endMin = parse(endInput.value);
      if (startMin === null || endMin === null || startMin === endMin) {
        message.textContent = "開始と終了を違う時刻で入力してください。";
        return;
      }
      save.disabled = true;
      try {
        const answer = await hcPost("duty.create", {values: {staff_id: person.staff_id, start_min: startMin, end_min: endMin}}, {quiet: true});
        person.duties = [answer.record, ...(person.duties || [])];
        render();
      } catch (error) {
        message.textContent = error.message || "登録できませんでした"; save.disabled = false;
      }
    };
  };
  render();
  return section;
}
function identityManager(person, refresh) {
  const wrap = el("div"), form = recordForm("staff", STAFF_FORM, person, refresh), section = el("section", null, "hc-identities");
  wrap.append(form, section, dutyManager(person));
  const render = () => {
    section.replaceChildren(el("h3", "外部の利用者ID"));
    const me = hc.staff.find(s => s.staff_id === hc.actor), canManage = Boolean(me?.admin);
    const active = (person.identities || []).filter(row => !row.ended_at);
    if (!active.length) section.append(el("p", "登録されている外部IDはありません。", "state-note"));
    const list = el("ul", null, "hc-identity-list");
    for (const row of active) {
      const item = el("li"), end = el("button", "終了", "reply-link");
      item.append(`${IDENTITY_KINDS[row.kind] || row.kind}: ${row.external_id}`);
      if (canManage) {
        end.type = "button";
        end.onclick = async () => {
          if (!globalThis.confirm(`${person.name}の${IDENTITY_KINDS[row.kind] || row.kind} IDの対応を終了します。`)) return;
          try {
            const answer = await hcPost("identity.end", {id: row.identity_id}, {quiet: true});
            person.identities = (person.identities || []).map(x => x.identity_id === row.identity_id ? answer.record : x);
            render();
          } catch (error) {globalThis.alert(error.message || "終了できませんでした");}
        };
        item.append(" ", end);
      }
      list.append(item);
    }
    if (active.length) section.append(list);
    if (!canManage) {
      section.append(el("p", "外部IDの登録・終了は管理者だけができます。", "state-note"));
      return;
    }
    const formNode = el("form", null, "hc-form"), kind = el("select"), external = el("input"), picker = el("select"), save = el("button", "IDを登録", "button button-primary"), message = el("p", null, "state-note");
    for (const [value, label] of Object.entries(IDENTITY_KINDS)) {const option = el("option", label); option.value = value; kind.append(option);}
    external.name = "external_id"; external.maxLength = 200; external.autocomplete = "off";
    const sourceLabel = row => row.sources?.includes("mcs_roster") ? "MCS名簿" : "通知操作";
    const fillCandidates = () => {
      picker.replaceChildren(el("option", "観測候補から選ぶ"));
      picker.firstChild.value = "";
      const linked = new Set(active.filter(row => row.kind === kind.value).map(row => row.external_id));
      const rows = (hc.identityCandidates || []).filter(row => row.kind === kind.value && !linked.has(row.external_id));
      for (const row of rows) {
        const option = el("option", `${row.label || row.external_id}（${sourceLabel(row)}）`);
        option.value = row.external_id; picker.append(option);
      }
      picker.disabled = !rows.length;
    };
    let picked = false;
    kind.onchange = () => {
      if (picked) external.value = "";
      picked = false;
      fillCandidates();
    };
    picker.onchange = () => {
      picked = Boolean(picker.value);
      if (picker.value) external.value = picker.value;
    };
    external.oninput = () => {picked = false;};
    fillCandidates();
    const kindLabel = el("label", null, "hc-field"), pickerLabel = el("label", null, "hc-field"), externalLabel = el("label", null, "hc-field");
    kindLabel.append(el("span", "種類"), kind);
    pickerLabel.append(el("span", "観測候補"), picker);
    externalLabel.append(el("span", "外部ID"), external);
    formNode.append(kindLabel, pickerLabel, externalLabel, save, message);
    section.append(el("p", "候補はMCS名簿と通知操作で観測されたIDです。氏名だけでは結ばず、管理者が利用者IDを確認して登録します。Slackは teamID:userID、LINE WORKSは teamID:userID、DiscordはユーザーID、MCSは送信者IDです。", "state-note"), formNode);
    formNode.onsubmit = async event => {
      event.preventDefault(); save.disabled = true; message.textContent = "";
      try {
        const answer = await hcPost("identity.create", {values: {staff_id: person.staff_id, kind: kind.value, external_id: external.value}}, {quiet: true});
        person.identities = [answer.record, ...(person.identities || [])];
        render();
      } catch (error) {
        message.textContent = error.message || "登録できませんでした"; save.disabled = false;
      }
    };
  };
  render();
  return wrap;
}
function officeTabBar(current) {
  return tabs([["staff", "職員"], ["suggestions", "候補"], ["checks", "予定チェック"], ["urgent", "急な訪問"], ["outputs", "出力・実績"], ["closing", "締めの履歴"], ["system", "システムの状態"]], current,
    key => setScreen("office", {section: key}));
}

function officePage(current, ...nodes) {
  const page = el("div", null, "hc-page");
  page.append(officeTabBar(current), ...nodes);
  return page;
}

function showStaff() {
  const current = hcScreen(); closeDetail(); markPatient(null);
  shell.heading("職員", "操作者と担当職員の名簿");
  const refresh = async () => {await loadStaff(); if (current()) showStaff();};
  const firstRun = !hc.staff.length;
  const add = adder("＋ 職員を追加", () => recordForm("staff", STAFF_FORM, null, async saved => {
    if (hc.resident && !hc.user) {location.reload(); return;}
    if (!hc.actor) hc.actor = saved.staff_id;
    await refresh();
  }), firstRun);
  const {table, body} = rowTable(["氏名", "資格", "管理者", "Tailscale のログイン名", "在籍"]);
  for (const person of hc.staff) {
    const name = el("span", person.name); if (person.kana) name.append(el("small", person.kana));
    const held = el("span", null, "chips"); held.append(...person.qualifications.map(code => chip(qualificationLabel(code), "info")));
    const pair = expandRow([name, held, person.admin ? chip("管理者", "warn") : "", person.tailscale_login,
      person.active ? chip("在籍", "done") : chip("退職", "muted")], () => identityManager(person, refresh), 5,
      open => {if (open) hc.openStaffId = person.staff_id; else if (hc.openStaffId === person.staff_id) hc.openStaffId = null;});
    body.append(pair);
    if (hc.openStaffId === person.staff_id) pair.open();
  }
  const intro = firstRun ? [el("p", hc.resident ? `最初に自分を職員として登録してください。今の Tailscale のログイン（${hc.login}）がこの人に結び付き、管理者になります。` : "最初に自分を職員として登録してください。登録した人がそのまま操作者と管理者になります。", "state-note")] : [];
  const sessionActions = [add.button];
  if (hc.resident && hc.user) {
    const out = el("button", "サインアウト", "reply-link");
    out.onclick = async () => {
      if (!globalThis.confirm("この端末のセッションを終了します。再度使うには登録リンクが必要です。")) return;
      await hcPost("session.signout", {}).catch(() => {});
      location.reload();
    };
    sessionActions.push(out);
    const me = hc.staff.find(s => s.staff_id === hc.user.staff_id);
    if (me?.admin) {
      for (const person of hc.staff.filter(s => s.active && s.tailscale_login)) {
        const revoke = el("button", `${person.name}のセッションを失効`, "reply-link");
        revoke.onclick = async () => {
          if (!globalThis.confirm(`${person.name}のすべてのセッションを失効します。`)) return;
          await hcPost("session.revoke_staff", {staff_id: person.staff_id}).catch(error => globalThis.alert(error.message || "失効できませんでした"));
          location.reload();
        };
        sessionActions.push(revoke);
      }
    }
  }
  hcMain(officePage("staff", card(`職員 ${hc.staff.length}人`, [...intro, add.area, ...(firstRun ? [] : [table])], {wide: true, actions: sessionActions})));
}
async function showClosingHistory() {
  const current = hcScreen(); closeDetail(); markPatient(null);
  shell.heading("締めの履歴", "1日1回の締めの記録");
  hcMain(el("p", "締めの履歴を読込中…", "empty"));
  if (!opsAvailable()) {
    hcMain(el("p", "締めの履歴は職員セッションのある常駐画面で表示できます。", "empty"));
    return;
  }
  let data;
  try {data = await api("ops/closing.history");}
  catch {
    if (current()) hcMain(el("p", "締めの履歴を読み込めませんでした。", "empty"));
    return;
  }
  if (!current()) return;
  const latest = new Map();
  for (const row of data.items || []) if (!latest.has(row.close_date)) latest.set(row.close_date, row);
  const {table, body} = rowTable(["日付", "版", "確認済み", "担当", "まとめ", "外部対応", "未確認", "数えられなかった部屋"]);
  const today = siteToday();
  for (let offset = 0; offset < 14; offset++) {
    const iso = shiftDay(today, -offset), row = latest.get(iso);
    const counts = row?.counts || {};
    body.append(plainRow(row
      ? [iso, row.version, counts.confirmed || 0, counts.assigned || 0, counts.deferred || 0, counts.external_done || 0, counts.unconfirmed || 0, (row.uncounted || []).length]
      : [iso, el("span", "記録なし", "hc-quiet"), "", "", "", "", "", ""]));
  }
  hcMain(officePage("closing", card("直近14日の締め", [table, el("p", "締めの記録は、臨床的な対応が完了したことを意味しません。", "state-note")], {wide: true})));
}


function fileRows(info) {
  if (!info || info.available !== true) return [];
  const rows = [["ファイルの写し", info.last_backup ? `${info.last_backup.slice(0, 4)}-${info.last_backup.slice(4, 6)}-${info.last_backup.slice(6)} 以降のもの` : "まだありません"]];
  const missing = (info.missing_content || 0) + (info.size_mismatch || 0);
  rows.push(["ファイルを取得できていない", missing === 0 ? "なし" : `${missing}件`]);
  if ((info.orphan_content || 0) > 0) rows.push(["台帳にない実体", `${info.orphan_content}件`]);
  return rows;
}

async function showOfficeSystem() {
  const current = hcScreen(); closeDetail(); markPatient(null);
  shell.heading("システムの状態", "患者名を出さない動作状態");
  hcMain(el("p", "システムの状態を読込中…", "empty"));
  let data = null, failed = false;
  try {data = await api("ops/system.status");}
  catch {failed = true;}
  if (!current()) return;
  if (failed) {hcMain(el("p", "システムの状態を読み込めませんでした。", "empty state-note")); return;}
  const operation = data?.operation || {}, queues = operation.queues || {};
  const queueCount = key => queues[key]?.pending == null ? "未確認" : `${queues[key].pending}件`;
  const healthAge = operation.recorded_at == null || operation.observed_at == null ? null
    : Math.max(0, Math.round(operation.observed_at - operation.recorded_at));
  const rows = [
    ["常駐画面", hc.resident ? "有効" : "無効"],
    ["職員セッション", hc.user ? `${hc.user.name}で利用中` : "なし"],
    ["スナップショット", data?.snapshot?.generated_at ? postTime(data.snapshot.generated_at) : acquisitionLabel("not_fetched")],
    ["取得できていない患者", data?.patients ? `${data.patients.not_complete}件（対象${data.patients.total}件）` : "未確認"],
    ["要約・意味チェックの待ち", queueCount("semantic_jobs")],
    ["抽出品質チェックの待ち", queueCount("extract_qc_jobs")],
    ["通知の待ち", queueCount("notify")],
    ["運用記録", healthAge == null ? "未確認" : `${healthAge}秒前`],
    ["前回未完了の検出", operation.last_interrupt?.count_24h == null ? "未確認" : `24時間で${operation.last_interrupt.count_24h}件`],
    ["スタンプ送信", hc.stamps === true ? "利用可" : "利用不可"],
    ["まとめ配信", hc.summary ? "有効" : "無効"],
    ["通知先の設定", hc.routes ? "あり" : "なし"],
    ...fileRows(data?.homecare_files),
  ];
  const {table, body} = rowTable(["項目", "状態"]);
  for (const row of rows) {
    const line = el("tr");
    line.append(el("th", row[0]), el("td", row[1]));
    body.append(line);
  }
  const notes = (operation.lines || []).map(line => el("p", line, "hc-quiet"));
  hcMain(officePage("system", card("システムの状態", [table], {wide: true}),
    card("運用のお知らせ", notes.length ? notes : [el("p", "運用のお知らせはありません。", "hc-quiet")], {wide: true})));
}

const CHECK_RULES = {
  staff_time_overlap: "同じ職員の時間の重なり", patient_same_day: "同じ患者の同じ日の重複",
  during_absence: "入院・外泊に当たる予定", staff_event_overlap: "不在・ほかの予定との重なり",
  availability_outside_working_day: "稼働の曜日ではない予定", availability_outside_working_hours: "稼働の時間帯の外の予定",
  availability_over_daily_target: "1日の目安を超える予定", unassigned: "担当のいない予定",
  no_visits_in_period: "期間内に予定がない患者", pharmacy_weekly_limit: "週の回数の目安の超過",
  pharmacy_no_coverage: "保険の別が未登録", pharmacy_spacing_medical_weekly: "訪問の間隔（医療: 週1まで・目安）",
  pharmacy_spacing_care_six_days: "訪問の間隔（介護: 6日以上・目安）", pharmacy_spacing_six_days: "訪問の間隔（6日以上・目安）",
  pharmacy_spacing_exception: "訪問の間隔（回数の例外: 週2まで・目安）"
};
async function showScheduleChecks() {
  hcScreen(); closeDetail(); markPatient(null);
  shell.heading("予定チェック", "期間の予定の重なり・入れ忘れをまとめて確かめる");
  const data = await api("hc/schedule-checks", {}).catch(() => null);
  if (!data || !data.check) {hcMain(officePage("checks", el("p", "読み込めませんでした。", "state-note"))); return;}
  const check = data.check;
  const lines = [];
  lines.push(el("p", `${check.start} 〜 ${check.end}（既定は来月）` +
    (check.undecidable?.no_start_time ? `。時刻の決まっていない予定 ${check.undecidable.no_start_time} 件は重なりを判定できません` : ""), "hc-quiet"));
  if (!check.findings.length) lines.push(el("p", "該当はありません。", "state-note"));
  const byRule = {};
  for (const finding of check.findings) (byRule[finding.rule] = byRule[finding.rule] || []).push(finding);
  for (const [rule, items] of Object.entries(byRule)) {
    const rows = [];
    for (const finding of items) {
      const row = el("div", null, "hc-line");
      const detail = finding.detail || {};
      const text = [detail.date, detail.week, detail.staff_id ? `職員 ${detail.staff_id}` : "", detail.patient_id ? `患者 ${detail.patient_id}` : "",
        detail.count ? `${detail.count}件（目安 ${detail.limit}）` : "", detail.note || ""].filter(part => part).join("・");
      row.append(el("span", text || `対象 ${finding.target_key}`),
        el("span", `（予定 ${finding.visits.filter(id => id).length} 件）`, "hc-quiet"));
      const dismissButton = el("button", "このままでよい", "reply-link");
      dismissButton.onclick = async () => {
        dismissButton.disabled = true;
        try {
          await hcPost("check.dismiss", {rule: finding.rule, target_key: finding.target_key, fingerprint: finding.fingerprint, note: ""});
          showScheduleChecks();
        } catch (error) {dismissButton.disabled = false; fail(error);}
      };
      row.append(" ", dismissButton);
      rows.push(row);
    }
    lines.push(card(CHECK_RULES[rule] || rule, rows));
  }
  lines.push(el("p", "数の根拠を一次資料で確かめるまで、職種ごとの規則は目安として出します。所要時間が決まるまでは同じ60分の枠を重なりとみなします。", "hc-quiet"));
  hcMain(officePage("checks", ...lines));
}

const SUGGESTION_KINDS = {core_visit_done: "実施済みにする", core_visit_cancelled: "取消にする"};
function suggestionKindLabel(kind) {
  if (kind === "core.visit_done_from_post") return "実施済みにする";
  if (kind === "core.visit_cancelled_from_post") return "取消にする";
  return kind;
}

async function showSuggestions() {
  hcScreen(); closeDetail(); markPatient(null);
  shell.heading("候補", "台帳や部屋の投稿から出た確認待ちの提案。採用も不採用も人が決めます");
  const data = await api("hc/suggestions", {}).catch(() => null);
  const lines = [];
  const generate = el("button", "部屋の投稿から候補を作る", "btn");
  const state = el("span", "", "hc-quiet");
  generate.onclick = async () => {
    generate.disabled = true; state.textContent = "読んでいます…";
    try {
      const result = await hcPost("visit-suggestions.generate", {});
      state.textContent = `新しい候補 ${result.made} 件（部屋なし ${result.no_room} 件・未取得 ${result.missing} 件）`;
      if (result.made) showSuggestions();
    } catch (error) {state.textContent = error.message;}
    generate.disabled = false;
  };
  lines.push(el("p", null, "hc-actions", generate, " ", state));
  if (!data) {lines.push(el("p", "読み込めませんでした。", "state-note")); hcMain(officePage("suggestions", ...lines)); return;}
  if (!data.items.length) lines.push(el("p", "確認待ちの候補はありません。", "state-note"));
  for (const item of data.items) {
    const card = el("div", null, "hc-card");
    const title = el("strong", suggestionKindLabel(item.kind));
    card.append(title);
    if (item.patient_name) card.append(el("span", ` ${item.patient_name}`, "hc-quiet"));
    const evidence = item.evidence || {};
    if (evidence.post_id) card.append(el("p", `根拠: 部屋の投稿（${evidence.post_date || "日付不明"}）。「投稿に訪問の記載があります」`, "hc-quiet"));
    const payload = item.payload || {};
    if (payload.body && payload.body.values) {
      const values = payload.body.values;
      const bits = Object.entries(values).map(([key, value]) => `${key}: ${value}`);
      card.append(el("p", `採用すると: ${bits.join("、")}`, "hc-quiet"));
    }
    const accept = el("button", "採用する", "btn primary");
    const reject = el("button", "不採用にする", "btn");
    const outcome = el("span", "", "hc-quiet");
    accept.onclick = async () => {
      accept.disabled = reject.disabled = true;
      try {
        await hcPost("suggestion.accept", {id: item.suggestion_id, expected_version: item.version});
        outcome.textContent = "採用しました"; card.classList.add("hc-decided");
      } catch (error) {outcome.textContent = error.message; accept.disabled = reject.disabled = false;}
    };
    reject.onclick = async () => {
      const reasons = data.reject_reasons || {};
      const keys = Object.keys(reasons);
      const choice = prompt(`不採用の理由を選んでください（${keys.map((key, index) => `${index + 1}: ${reasons[key]}`).join("、")}）`, "1");
      const picked = keys[parseInt(choice, 10) - 1];
      if (!picked) return;
      accept.disabled = reject.disabled = true;
      try {
        await hcPost("suggestion.reject", {id: item.suggestion_id, expected_version: item.version, reason: picked});
        outcome.textContent = "不採用にしました"; card.classList.add("hc-decided");
      } catch (error) {outcome.textContent = error.message; accept.disabled = reject.disabled = false;}
    };
    card.append(el("p", null, "hc-actions", accept, " ", reject, " ", outcome));
    lines.push(card);
  }
  hcMain(officePage("suggestions", ...lines));
}

async function showUrgentStaffing() {
  hcScreen(); closeDetail(); markPatient(null);
  shell.heading("急な訪問の人員", "空いている職員を早い順に。提案は読取りだけで、連絡は人が行います");
  const lines = [];
  const dayInput = el("input"); dayInput.type = "date"; dayInput.value = siteToday();
  const minutesInput = el("input"); minutesInput.type = "number"; minutesInput.min = 15; minutesInput.max = 240; minutesInput.value = 60;
  minutesInput.setAttribute("aria-label", "必要な時間（分）");
  const body = el("div");
  const load = async () => {
    const data = await api("hc/urgent-staffing", {day: dayInput.value, minutes: minutesInput.value || 60}).catch(() => null);
    if (!data) {body.replaceChildren(el("p", "読み込めませんでした。", "state-note")); return;}
    if (!data.proposals.length) {body.replaceChildren(el("p", `${dayLabel(data.day)}に${data.minutes}分の空きのある職員はいません。`, "state-note")); return;}
    const rows = data.proposals.map(person => el("div", null, "hc-inline",
      el("span", person.name),
      el("span", `${person.free_from || "—"}〜${person.free_until || "—"}`, "hc-quiet"),
      el("span", `その日の訪問 ${person.visits_that_day} 件`, "hc-quiet")));
    body.replaceChildren(el("p", "どなたに連絡するかは人が決めます。回数の確認は予定チェックを確かめてください。", "hc-quiet"), ...rows);
  };
  dayInput.onchange = load; minutesInput.onchange = load;
  lines.push(el("p", null, "hc-inline", dayInput, el("span", "の"), minutesInput, el("span", "分の訪問に出られる職員")), body);

  // 訪問の並びの提案（#658）: 直線の距離による順で、道の時間ではない
  lines.push(el("h3", "訪問の並びの提案"));
  lines.push(el("p", "直線の距離による並びです。道の時間ではありません。確かめてから、人が「予定にする」を押したときだけ書き込まれます。", "hc-quiet"));
  const propDay = el("input"); propDay.type = "date"; propDay.value = siteToday();
  const propStaff = el("select");
  for (const person of hc.staff.filter(s => s.active)) {const node = el("option", person.name); node.value = String(person.staff_id); propStaff.append(node);}
  const propKind = el("select");
  for (const [code, label] of Object.entries(hc.meta.visit_kinds || {})) {const node = el("option", label); node.value = code; propKind.append(node);}
  const patientPicker = el("select");
  patientPicker.append(el("option", "患者を足す", null, {value: ""}));
  const chosen = [];
  const chosenBox = el("span", null, "hc-inline");
  const redrawChosen = () => {
    chosenBox.replaceChildren(...chosen.map((entry, index) => {
      const chipNode = el("span", null, "hc-inline");
      const remove = el("button", `× ${entry.name}`, "text-button"); remove.type = "button";
      remove.onclick = () => {chosen.splice(index, 1); redrawChosen();};
      chipNode.append(remove);
      return chipNode;
    }));
  };
  api("hc/patients", {}).then(data => {
    for (const entry of data.items || []) patientPicker.append(el("option", entry.name, null, {value: entry.patient_id}));
  }).catch(() => {});
  patientPicker.onchange = () => {
    const id = parseInt(patientPicker.value, 10);
    const entry = patientPicker.selectedOptions[0];
    if (id && !chosen.some(item => item.patient_id === id)) {chosen.push({patient_id: id, name: entry.textContent}); redrawChosen();}
    patientPicker.value = "";
  };
  const proposeButton = el("button", "並びを提案する", "btn"); proposeButton.type = "button";
  const propState = el("span", "", "hc-quiet");
  const propResult = el("div");
  proposeButton.onclick = async () => {
    if (!chosen.length) {propState.textContent = "患者を足してください。"; return;}
    const data = await api("hc/visit-proposal", {day: propDay.value, patients: chosen.map(item => item.patient_id).join(","),
      staff: propStaff.value, kind: propKind.value}).catch(() => null);
    if (!data) {propState.textContent = "提案を読み込めませんでした。"; return;}
    const proposal = data.proposal, nodes = [];
    if (!proposal.items || !proposal.items.length) {propResult.replaceChildren(el("p", "提案できる並びはありませんでした。", "state-note")); return;}
    const nameOf = id => (chosen.find(item => item.patient_id === id) || {}).name || `患者 ${id}`;
    for (const item of proposal.items)
      nodes.push(el("p", `${item.start_time || "—"}〜${item.end_time || "—"} ${nameOf(item.patient_id)}`, "hc-quiet"));
    for (const left of proposal.unplaceable || [])
      nodes.push(el("p", `${nameOf(left.patient_id)}: ${(left.reasons || []).map(reason => reason.label).join("・")}`, "hc-caution"));
    if (proposal.ordering_note) nodes.push(el("p", proposal.ordering_note, "hc-quiet"));
    const confirm = el("button", "この並びで予定にする", "btn primary"); confirm.type = "button";
    const confirmState = el("span", "", "hc-quiet");
    confirm.onclick = async () => {
      if (!confirm("提案どおりに訪問の予定を書き込みます。よろしいですか？")) return;
      try {
        const written = await hcPost("visit-proposal.confirm", {proposal});
        confirmState.textContent = `${(written.visits || []).length} 件の予定を書き込みました`;
        confirm.disabled = true;
      } catch (error) {confirmState.textContent = error.message;}
    };
    nodes.push(el("p", null, "hc-actions", confirm, confirmState));
    propResult.replaceChildren(...nodes);
  };
  lines.push(el("div", null, "hc-inline", propDay, propStaff, propKind, patientPicker, chosenBox),
             el("div", null, "hc-actions", proposeButton, propState), propResult);
  await load();
  hcMain(officePage("urgent", ...lines));
}

async function showOutputs() {
  hcScreen(); closeDetail(); markPatient(null);
  shell.heading("出力・実績", "相手ごとの予定表・渡した記録・月の実績。事実だけで、請求の判断は人が行います");
  const lines = [];
  const monthInput = el("input"); monthInput.type = "month"; monthInput.value = siteToday().slice(0, 7);
  lines.push(el("p", null, "hc-inline", el("span", "月: "), monthInput));

  // 月次実績
  const reviewBox = el("div");
  const loadReview = async () => {
    const data = await api("hc/monthly-review", {month: monthInput.value}).catch(() => null);
    if (!data) {reviewBox.replaceChildren(el("p", "実績を読み込めませんでした。", "state-note")); return;}
    const review = data.review, nodes = [];
    const anomalies = review.anomalies || [];
    if (anomalies.length) {
      nodes.push(el("h4", `先に確かめること（${anomalies.length}件）`));
      const labels = {still_planned: "期限を過ぎて予定のまま", unassigned: "担当なし", same_day_overlap: "同じ日に重複"};
      for (const item of anomalies.slice(0, 20))
        nodes.push(el("p", `${dayLabel(item.date)}: ${labels[item.code] || item.code}`, "hc-caution"));
    }
    const tallies = review.tallies || {};
    const bits = [];
    for (const [key, value] of Object.entries(tallies.by_kind || {})) bits.push(`${key}: ${value}`);
    const split = review.ledger_split || {};
    if (split.home != null) bits.unshift(`個人宅 ${split.home}・施設 ${split.facility}（台帳の区分）`);
    if (bits.length) nodes.push(el("p", bits.join("・"), "hc-quiet"));
    if (review.reviewed) nodes.push(el("p", "今の内容で確かめた記録があります。", "hc-quiet"));
    if (review.changed_since_review) nodes.push(el("p", "確かめた後で対象が変わっています。もう一度確かめてください。", "hc-caution"));
    nodes.push(el("p", `患者ごとの行: ${(review.patients || []).length} 人。台帳の今の記録から数えた数です。`, "hc-quiet"));
    const mark = el("button", "この内容を確かめた記録を残す", "btn"); mark.type = "button";
    const state = el("span", "", "hc-quiet");
    mark.onclick = async () => {
      if (!confirm(`${monthInput.value} の実績を今の内容で確かめた記録を残します。対象が変わると記録は無効になります。`)) return;
      try {
        await hcPost("monthly-review.mark", {month: monthInput.value, hash: review.hash || ""});
        state.textContent = "確かめた記録を残しました";
      } catch (error) {state.textContent = error.message;}
    };
    nodes.push(el("p", null, "hc-actions", mark, state));
    reviewBox.replaceChildren(...nodes);
  };
  monthInput.onchange = loadReview;
  lines.push(el("h3", "月の実績"), reviewBox);

  // 予定表の発行
  const issueBox = el("div");
  const typePicker = el("select");
  typePicker.append(el("option", "患者・家族向け", null, {value: "patient"}), el("option", "施設向け", null, {value: "facility"}));
  const idInput = el("input"); idInput.type = "number"; idInput.placeholder = "相手の番号"; idInput.setAttribute("aria-label", "相手の番号");
  const issueButton = el("button", "予定表を作る", "btn"); issueButton.type = "button";
  const issueState = el("span", "", "hc-quiet");
  const tableBox = el("div");
  issueButton.onclick = async () => {
    if (!idInput.value) {issueState.textContent = "相手の番号を入れてください。"; return;}
    try {
      const result = await hcPost("recipient-schedule.issue", {recipient_type: typePicker.value,
        recipient_id: parseInt(idInput.value, 10), month: monthInput.value});
      issueState.textContent = `出した記録を残しました（${result.issued.rows.length}件。出した版は氏名なしのハッシュで台帳に残ります）`;
      const {table, body} = rowTable(result.issued.fields || []);
      for (const row of result.issued.rows) {
        const line = el("tr");
        for (const field of result.issued.fields || []) line.append(el("td", String(row[field] == null ? "" : row[field])));
        body.append(line);
      }
      tableBox.replaceChildren(table);
    } catch (error) {issueState.textContent = error.message;}
  };
  issueBox.append(el("div", null, "hc-inline", typePicker, idInput, issueButton), issueState, tableBox);
  lines.push(el("h3", "相手ごとの予定表"), issueBox);

  // 渡した記録
  const handoverBox = el("div");
  const handType = el("select");
  handType.append(el("option", "患者・家族向け", null, {value: "patient"}), el("option", "施設向け", null, {value: "facility"}));
  const handId = el("input"); handId.type = "number"; handId.placeholder = "相手の番号"; handId.setAttribute("aria-label", "相手の番号");
  const methodPicker = el("select");
  for (const [code, label] of Object.entries({hand: "手渡し", mail: "郵送", fax: "FAX", phone: "電話", noticeboard: "掲示"}))
    methodPicker.append(el("option", label, null, {value: code}));
  const handDate = el("input"); handDate.type = "date"; handDate.value = siteToday();
  const handNote = el("input"); handNote.placeholder = "メモ（200字まで。電話で伝えた場合は内容を書くと「変わった相手」の一覧から消えます）"; handNote.maxLength = 200;
  const handButton = el("button", "渡した記録を残す", "btn"); handButton.type = "button";
  const handState = el("span", "", "hc-quiet");
  handButton.onclick = async () => {
    if (!handId.value) {handState.textContent = "相手の番号を入れてください。"; return;}
    try {
      await hcPost("handover.record", {values: {recipient_type: handType.value, recipient_id: parseInt(handId.value, 10),
        month: monthInput.value, method: methodPicker.value, handed_on: handDate.value, note: handNote.value}});
      handState.textContent = "渡した記録を残しました（その時点の予定のハッシュとともに）";
      handId.value = handNote.value = "";
    } catch (error) {handState.textContent = error.message;}
  };
  handoverBox.append(el("p", "渡した事実だけを追記で残します。誤りは打ち消しの行で直します。届いた・読まれたは記録しません。", "hc-quiet"),
                     el("div", null, "hc-inline", handType, handId, methodPicker, handDate), handNote,
                     el("div", null, "hc-actions", handButton, handState));
  lines.push(el("h3", "渡した記録"), handoverBox);
  await loadReview();
  hcMain(officePage("outputs", ...lines));
}

function showOffice(options = {}) {
  const section = options.section || hc.officeSection || "staff";
  hc.officeSection = section;
  if (section === "outputs") return showOutputs();
  if (section === "urgent") return showUrgentStaffing();
  if (section === "suggestions") return showSuggestions();
  if (section === "checks") return showScheduleChecks();
  if (section === "closing") return showClosingHistory();
  if (section === "system") return showOfficeSystem();
  return showStaff();
}

async function loadUnifiedPatients() {
  const request = ++hc.request;
  const data = await api("people", {q: $("patient-search").value.trim()});
  if (request !== hc.request) return;
  hc.people = data.items;
  $("patients").replaceChildren();
  for (const person of hc.people) {
    const picked = person.patient_id != null && person.patient_id === hc.patient;
    const button = el("button", null, "patient hc-patient" + (picked ? " selected" : ""));
    button.setAttribute("aria-current", picked ? "page" : "false");
    const label = el("span", null, "patient-label"), notes = el("span", null, "chips hc-side-chips");
    label.append(person.name);
    if (person.kana) label.append(el("small", person.kana));
    if (!person.ledger) notes.append(chip("台帳なし", "muted"));
    if (!person.mcs) notes.append(chip(person.mcs_state === "out_of_scope" ? "MCS 範囲外" : "MCS なし", "muted"));
    if (person.link_kind === "facility_group") notes.append(chip("施設グループ", "info"));
    if (person.status && person.status !== "active" && PATIENT_STATUS[person.status]) notes.append(chip(PATIENT_STATUS[person.status], "muted"));
    label.append(notes);
    button.append(label);
    button.dataset.patient = person.patient_id == null ? "" : String(person.patient_id);
    button.onclick = () => selectUnifiedPatient(person);
    $("patients").append(button);
  }
  const add = el("button", "＋ 患者を登録", "sidebar-more"); add.onclick = () => openNewHcPatient();
  const bulk = el("button", "MCS との対応付けをまとめて確認", "sidebar-more"); bulk.onclick = () => setScreen("patients", {view: "register", section: "links"});
  $("patients").append(add, bulk);
  $("patient-count").textContent = String(hc.people.length);
  $("more-patients").hidden = true;
}
// The ledger patients the sidebar has listed: the register list, or the unified list's ledger-backed rows.
const ledgerPatients = () => hc.patients.length ? hc.patients : hc.people.filter(person => person.patient_id != null);
// Screens whose patient is a ledger patient: the register and unified views, and the patient-bound module screens.
const ledgerPatientScreen = () => hc.mode.includes(".") || (hc.mode === "patients" && hc.patientView !== "mcs");
function selectUnifiedPatient(person) {
  if (person.patient_id != null) return showHcPatient(person.patient_id);
  if (person.project_id != null) return openMcs(person.project_id);
}
async function loadHcPatients() {
  const request = ++hc.request;
  const data = await api("hc/patients", {q: $("patient-search").value.trim()});
  if (request !== hc.request) return;
  hc.patients = scopedRows(data.items, "patient");
  $("patients").replaceChildren();
  for (const patient of hc.patients) {
    const picked = patient.patient_id === hc.patient;
    const button = el("button", null, "patient hc-patient" + (picked ? " selected" : ""));
    button.setAttribute("aria-current", picked ? "page" : "false");
    const label = el("span", null, "patient-label"), notes = el("span", null, "chips hc-side-chips");
    label.append(patient.name);
    if (patient.kana) label.append(el("small", patient.kana));
    if (patient.next_visit) notes.append(chip(`次 ${dayLabel(patient.next_visit.visit_date)}`, "planned"));
    if (patient.project_id) notes.append(chip("MCS あり", "info"));
    if (patient.status !== "active" && PATIENT_STATUS[patient.status]) notes.append(chip(PATIENT_STATUS[patient.status], "muted"));
    label.append(notes);
    button.append(label);
    button.dataset.patient = String(patient.patient_id);
    button.onclick = () => selectHcPatient(patient.patient_id);
    $("patients").append(button);
  }
  const add = el("button", "＋ 患者を登録", "sidebar-more"); add.onclick = () => openNewHcPatient();
  const bulk = el("button", "MCS との対応付けをまとめて確認", "sidebar-more"); bulk.onclick = () => setScreen("patients", {view: "register", section: "links"});
  $("patients").append(add, bulk);
  $("patient-count").textContent = String(hc.patients.length);
  $("more-patients").hidden = true;
}
function selectHcPatient(patientId) {
  if ((hc.mode === "patients" && hc.patientView === "register") || hc.mode.includes(".")) return showHcPatient(patientId);
  return openPatient(patientId);
}
function openNewHcPatient() {
  if ((hc.mode === "patients" && hc.patientView === "register") || hc.mode.includes(".")) return showHcPatient(null);
  hc.patient = null;
  return setScreen("patients", {view: "register", newPatient: true});
}
// A patient opens on the visit sheet (訪問時の情報); 台帳を編集 is the second tab. A new patient opens on the form.
function showHcPatient(patientId, tab = "sheet") {
  const current = hcScreen(); hc.patient = patientId; hc.patientSection = null; closeDetail(); markPatient(patientId);
  if (ledgerPatientScreen()) writeScreenHash();
  if (patientId == null) return newPatient(current);
  // Until this patient's record arrives the page shows only its name from the list, never the previous patient's record.
  const name = ledgerPatients().find(row => row.patient_id === patientId)?.name || "患者";
  shell.heading(name, "患者台帳"); hcMain(el("p", "読込中…", "empty"));
  return drawPatient(patientId, tab, current).catch(() => {
    if (!current()) return;
    shell.heading(name, "患者台帳", [], [patientTabs(patientId, tab)]);
    hcMain(el("p", tab === "sheet" ? "訪問時の情報を読み込めませんでした。「更新」で読み直してください。" : "台帳を読み込めませんでした。「更新」で読み直してください。", "empty state-note"));
  });
}
function modulePatientTabs() {
  const enabled = name => hc.meta.modules?.some(module => module.name === name);
  return Object.entries(hc.modules)
    .filter(([name, view]) => enabled(name) && view.patientTab?.key && view.patientTab?.label && view.patientTab?.render)
    .map(([, view]) => [view.patientTab.key, view.patientTab.label, view.patientTab.render])
    .filter(([key]) => !["timeline", "sheet", "visits", "edit"].includes(key));
}
const patientTabs = (patientId, tab, projectId = null) => tabs([
  ...(projectId ? [["timeline", "タイムライン"]] : []),
  ["sheet", "患者シート"], ["visits", "訪問・業務"], ["edit", "台帳"],
  ...modulePatientTabs().map(([key, label]) => [key, label])], tab, key => {if (key !== tab) showHcPatient(patientId, key);});
function patientHeading(patient, tab, projectId = null) {
  const years = patient.birth_date ? age(patient.birth_date) : null;
  const meta = [patient.kana || "フリガナ未登録", patient.birth_date && `${patient.birth_date}生${years == null ? "" : `（${years}歳）`}`].filter(Boolean).join(" · ");
  const chips = patient.status !== "active" && PATIENT_STATUS[patient.status] ? [chip(PATIENT_STATUS[patient.status], "muted")] : [];
  shell.heading(patient.name, meta, chips, [patientTabs(patient.patient_id, tab, projectId)]);
}
async function timelineTabView(link, current) {
  const box = el("div", null, "hc-page");
  if (!link?.project_id) {
    box.append(el("p", "MCS の患者と対応付けていないか、閲覧範囲の外です。", "empty"));
    return box;
  }
  box.append(el("p", "タイムラインを読み込んでいます。", "empty"));
  const data = await api("timeline", {project: link.project_id}).catch(() => null);
  if (!current()) return box;
  box.replaceChildren();
  if (!data) {
    box.append(el("p", "タイムラインを読み込めませんでした。「更新」で読み直してください。", "empty state-note"));
    return box;
  }
  const list = el("div", null, "timeline-embed");
  for (const row of data.items || []) list.append(post(row));
  box.append(list);
  if (!(data.items || []).length) box.append(el("p", "保存済みの投稿はありません。", "empty"));
  return box;
}
async function visitsTabView(patientId, current) {
  const body = el("div");
  const add = el("button", "＋ 訪問を予定する", "button"); add.type = "button";
  const host = el("div");
  const page = card("訪問・業務", [add, body, host], {wide: true});
  const reload = async () => patientVisits(host, patientId, reload, current);
  add.onclick = () => {
    body.replaceChildren(recordForm("visit", visitForm(), null, async () => {body.replaceChildren(); await reload();}, {fixed: {patient_id: patientId}}));
  };
  await reload();
  return page;
}
// Draws one patient within the screen turn `current`; a failed read throws so the caller decides how to say so.
async function drawPatient(patientId, tab, current) {
  const data = await api(tab === "sheet" ? "hc/sheet" : "hc/patient", {patient: patientId});
  if (!current()) return;
  const projectId = data.mcs?.project_id ?? null;
  if (tab === "timeline" && !projectId) tab = "sheet";
  patientHeading(data.patient, tab, projectId);
  const moduleTab = modulePatientTabs().find(([key]) => key === tab)?.[2];
  hcMain(tab === "timeline" ? await timelineTabView(data.mcs, current)
       : tab === "sheet" ? sheetView(data, current)
       : tab === "visits" ? await visitsTabView(patientId, current)
       : moduleTab ? await moduleTab(patientId, current, data) : registerView(patientId, data, current));
}
function newPatient(current) {
  shell.heading("新しい患者", "患者台帳");
  const keypersons = keypersonsEditor();
  hcMain(card("患者の登録", [recordForm("patient", PATIENT_FORM, null, async saved => {
    if (!current()) return;
    hc.patient = saved.patient_id; writeScreenHash(); await loadHcPatients();
    if (current()) await drawPatient(saved.patient_id, "edit", current);
  }, {groups: PATIENT_GROUPS, extra: keypersons.node, collect: keypersons.collect})], {wide: true}));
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
  box.append(el("legend", "キーパーソン（連絡の順に並べてください）"), grid);
  const addRow = () => {
    const line = el("div", null, "hc-keyperson-row");
    for (const item of KEYPERSON_FORM) {
      const node = field(item, null, "keyperson");
      const input = node.querySelector("input") || node.querySelector("textarea");
      if (input && item[3] !== "keyperson-roles" && item[2] !== "keyperson-roles") input.name = `kp-${item[0]}`;
      line.append(node);
    }
    const drop = el("button", "この行を外す", "text-button"); drop.type = "button";
    drop.onclick = () => line.remove();
    line.append(drop);
    grid.append(line);
  };
  const add = el("button", "＋ キーパーソンの行を足す", "button"); add.type = "button";
  add.onclick = addRow;
  box.append(el("p", "優先連絡先にキーパーソンを選ぶときは、1番の人に電話番号が要ります。", "hc-quiet"), add);
  addRow();
  const collect = (form, values) => {
    const entries = grid.children.map(line => {
      const entry = {};
      for (const [key, , type] of KEYPERSON_FORM) {
        entry[key] = type === "keyperson-roles"
          ? [...line.querySelectorAll('[name="keyperson-role"]')].filter(node => node.checked).map(node => node.value)
          : line.querySelector(`[name="kp-${key}"]`)?.value || "";
      }
      return entry;
    }).filter(entry => entry.name || entry.relation || entry.phone);
    if (entries.length) values.keypersons = entries;
  };
  return {node: box, collect};
}
// One patient's key persons on the ledger tab: add rows, edit, reorder by one step, deactivate. No row is deleted.
function keypersonSection(patientId, keypersons, reload) {
  const body = el("div");
  const entries = keypersons.filter(row => row.active).sort((a, b) => a.contact_order - b.contact_order);
  const ended = keypersons.filter(row => !row.active);
  if (!entries.length && !ended.length) body.append(el("p", "キーパーソンはまだ登録されていません。", "hc-quiet"));
  entries.forEach((row, index) => {
    const item = el("details", null, "keyperson-item");
    const roles = (row.roles || []).map(code => KEYPERSON_ROLES[code] || code);
    const summary = el("summary");
    summary.append(el("span", `${index + 1}番: ${personText(row.name, row.relation) || "氏名未登録"}${row.phone ? ` ${row.phone}` : ""}${roles.length ? `（${roles.join("・")}）` : ""}`));
    item.append(summary);
    item.append(recordForm("keyperson", KEYPERSON_FORM, row, async () => {await reload();}, {idField: "keyperson_id"}));
    const tools = el("div", null, "hc-keyperson-tools");
    const move = (direction, label) => {
      const button = el("button", label, "text-button"); button.type = "button";
      button.onclick = async () => {
        const order = entries.map(entry => entry.keyperson_id);
        const other = index + direction;
        [order[index], order[other]] = [order[other], order[index]];
        try {await hcPost("keyperson.reorder", {patient: patientId, keypersons: order}); await reload();}
        catch (error) {fail(error);}
      };
      return button;
    };
    if (index > 0) tools.append(move(-1, "ひとつ前へ"));
    if (index < entries.length - 1) tools.append(move(1, "ひとつ後へ"));
    const drop = el("button", "登録を終える", "text-button"); drop.type = "button";
    drop.onclick = async () => {
      if (!globalThis.confirm(`${row.name || "このキーパーソン"}の登録を終えます。一覧から外れますが、記録は残ります。`)) return;
      try {await hcPost("keyperson.deactivate", {id: row.keyperson_id, expected_version: row.version}); await reload();}
      catch (error) {fail(error);}
    };
    tools.append(drop);
    item.append(tools);
    body.append(item);
  });
  if (ended.length) {
    const note = el("p", `登録を終えた人: ${ended.map(row => row.name || "氏名未登録").join("、")}`, "hc-quiet");
    body.append(note);
  }
  const adder2 = adder("＋ キーパーソンを登録する",
    () => recordForm("keyperson", KEYPERSON_FORM, null, async () => {adder2.close(); await reload();}, {fixed: {patient_id: patientId}}));
  body.append(adder2.button, adder2.area);
  return card("キーパーソン", [body], {wide: true});
}

// ---------- 病名・既往歴とアレルギー ----------
function conditionText(row) {
  const period = row.started_on || row.ended_on ? `（${row.started_on ? dayLabel(row.started_on) : ""}〜${row.ended_on ? dayLabel(row.ended_on) : ""}）` : "";
  return `${row.primary_flag ? "主な病名：" : ""}${row.name}${period}`;
}
function allergyText(row) {
  return [ALLERGY_KINDS[row.kind] || row.kind, row.cause, row.symptom].filter(Boolean).join("：");
}
// What visiting staff must see without opening anything: the causes of active rows, or the checked-and-none marks.
// Rows never say 病名なし; a patient without registrations is simply unregistered.
function allergyLines(allergies) {
  if (!allergies) return [];
  const lines = (allergies.items || []).map(allergyText);
  for (const kind of ["allergy", "side_effect"]) if (!lines.some((_, index) => allergies.items[index]?.kind === kind) && allergies.none?.[kind])
    lines.push(`${ALLERGY_KINDS[kind]}：確認してなし（${dayLabel(allergies.none[kind].confirmed_on)}確かめ）`);
  return lines;
}
function allergyNotice(allergies, cls = "hc-caution") {
  const lines = allergyLines(allergies);
  return lines.length ? el("p", lines.join("　／　"), cls) : null;
}
function conditionSection(patientId, conditions, refresh) {
  const box = el("div");
  const current = conditions.filter(row => !row.ended_on), ended = conditions.filter(row => row.ended_on);
  const {table, body} = rowTable(["病名", "出どころ", "確かめた日", "期間", ""]);
  for (const row of current) {
    const tools = el("div", null, "hc-inline");
    const primary = el("button", row.primary_flag ? "主な病名をはずす" : "主な病名にする", "text-button"); primary.type = "button";
    primary.onclick = async () => {
      primary.disabled = true;
      try { await hcPost("condition.set-primary", {patient: patientId, id: row.primary_flag ? "" : row.condition_id}); await refresh(); }
      catch (error) { fail(error); primary.disabled = false; }
    };
    const end = el("button", "終了する", "text-button"); end.type = "button";
    end.onclick = async () => {
      const day = prompt("終わった日（この日を含む。例 2026-12-11）", todayLocal());
      if (day === null) return;
      end.disabled = true;
      try { await hcPost("condition.end", {id: row.condition_id, ended_on: day, expected_version: row.version}); await refresh(); }
      catch (error) { fail(error); end.disabled = false; }
    };
    tools.append(primary, end);
    body.append(expandRow([el("span", `${row.primary_flag ? "◆ " : ""}${row.name}`, "hc-clip"), CONDITION_SOURCES[row.source] || row.source,
      row.confirmed_on ? dayLabel(row.confirmed_on) : "未記入",
      row.started_on ? dayLabel(row.started_on) : "未記入", tools],
      () => recordForm("condition", CONDITION_FORM, {...row, ended_on: undefined}, refresh), 5));
  }
  if (!current.length) body.append(emptyRow("病名はまだ登録されていません。", 5));
  box.append(table);
  if (ended.length) {
    const list = el("details", null, "hc-note");
    list.append(el("summary", `既往歴（終わった病名）${ended.length}件`));
    for (const row of ended) list.append(el("p", `${conditionText(row)} ${CONDITION_SOURCES[row.source] || ""}`));
    box.append(list);
  }
  const added = adder("＋ 病名を登録する", () => recordForm("condition", CONDITION_FORM, null, async () => {added.close(); await refresh();}, {fixed: {patient_id: patientId}}));
  box.append(added.button, added.area);
  return card("病名", [box], {wide: true});
}
function allergySection(patientId, allergies, refresh) {
  const box = el("div");
  const {table, body} = rowTable(["種類", "原因", "症状", "出どころ", ""]);
  for (const row of allergies.items || []) {
    const tools = el("div", null, "hc-inline");
    const end = el("button", "登録終了", "text-button"); end.type = "button";
    end.onclick = async () => {
      if (!confirm(`${allergyText(row)} を登録終了にしますか？記録は残ります。`)) return;
      end.disabled = true;
      try { await hcPost("allergy.end", {id: row.allergy_id, expected_version: row.version}); await refresh(); }
      catch (error) { fail(error); end.disabled = false; }
    };
    tools.append(end);
    body.append(expandRow([ALLERGY_KINDS[row.kind] || row.kind, el("span", row.cause, "hc-clip"), clipped(row.symptom), CONDITION_SOURCES[row.source] || row.source, tools],
      () => recordForm("allergy", ALLERGY_FORM, row, refresh), 5));
  }
  if (!(allergies.items || []).length) body.append(emptyRow("アレルギー・副作用歴はまだ登録されていません。", 5));
  box.append(table);
  const noneBox = el("div", null, "hc-inline");
  for (const kind of ["allergy", "side_effect"]) {
    const marker = allergies.none?.[kind];
    const note = el("span", marker ? `${ALLERGY_KINDS[kind]}は「確認してなし」（${dayLabel(marker.confirmed_on)}確かめ）` : `${ALLERGY_KINDS[kind]}：未確認`, marker ? "hc-quiet" : "hc-none");
    const set = el("button", marker ? "確かめた日を更新" : "「確認してなし」にする", "text-button"); set.type = "button";
    set.onclick = async () => {
      const day = prompt(`${ALLERGY_KINDS[kind]}を確認した日（例 2026-12-11）`, todayLocal());
      if (day === null) return;
      set.disabled = true;
      try { await hcPost("allergy.none", {patient: patientId, kind, confirmed_on: day}); await refresh(); }
      catch (error) { fail(error); set.disabled = false; }
    };
    noneBox.append(note, set);
  }
  box.append(noneBox);
  const added = adder("＋ アレルギー・副作用歴を登録する", () => recordForm("allergy", ALLERGY_FORM, null, async () => {added.close(); await refresh();}, {fixed: {patient_id: patientId}}));
  box.append(added.button, added.area);
  return card("アレルギー・副作用歴", [box], {wide: true});
}
// ---------- 訪問時の情報 ----------
function contactPairs(patient) {
  const preferred = patient.preferred_contact;
  const keyperson = keypersonContact(patient);
  // The preferred contact is the entry it names, never another entry's number: 施設・その他 alone use contact_phone.
  const reach = preferred === "patient" ? withPhone("本人", patient.phone)
    : preferred === "keyperson" ? keyperson || el("span", "キーパーソン 未登録", "hc-quiet")
    : CONTACTS[preferred] ? withPhone(CONTACTS[preferred], patient.contact_phone) : null;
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
  item.append(head, el("p", [kindLabel(visit.kind), visit.staff_name || "職員未定"].join(" · "), "hc-quiet"));
  if (visit.note) item.append(el("p", visit.note, "hc-note"));
  return item;
}

// 変更の履歴 (#696): 読むだけで台帳には何も書かない。束で動いた予定には束の種類を添える。
function historyLines(items) {
  return items.map(item => {
    const head = el("div", null, "hc-inline");
    const when = item.at ? new Date(item.at * 1000).toLocaleString("ja-JP", {month: "numeric", day: "numeric", hour: "numeric", minute: "numeric"}) : "";
    head.append(el("span", `${when} ${item.kind_label} — ${item.actor}`));
    const box = el("div");
    box.append(head);
    const details = item.fields.map(field => {
      if (field.changed) return el("p", `${field.field}が変わりました`, "hc-quiet");
      return el("p", `${field.field}: ${field.before ?? "（なし）"} → ${field.after ?? "（なし）"}`, "hc-quiet");
    });
    for (const line of details) box.append(line);
    for (const batch of item.batches || []) {
      const link = el("button", `${batch.kind_label}のまとめての操作を見る`, "text-button"); link.type = "button";
      link.onclick = async () => {
        try {
          const data = await api("hc/history/batch", {id: batch.batch_id});
          alert(`${batch.kind_label}: 訪問${data.visits.length}件のまとめての操作です`);
        } catch (error) { fail(error); }
      };
      box.append(link);
    }
    return box;
  });
}

function historyCard(patientId, current) {
  const box = el("div");
  const more = el("button", "変更の履歴を読む", "text-button"); more.type = "button";
  more.onclick = async () => {
    more.disabled = true;
    try {
      const data = await api("hc/history/patient", {patient: patientId});
      if (!current()) return;
      const lines = historyLines(data.items);
      more.replaceWith(...(lines.length ? lines : [el("p", "変更の履歴はまだありません。", "hc-quiet")]));
    } catch (error) { fail(error); more.disabled = false; }
  };
  box.append(el("h4", "予定の変更の履歴"), more);
  return card("変更の履歴", [box]);
}


// 繰り返しの訪問 (#441): 系列の一覧・停止。生成は系列を作ったときと「生成する」ときに行う。
const SERIES_RULES = {weekly: "毎週", biweekly: "隔週", monthly: "月1"};
const SERIES_WEEKDAYS = ["月", "火", "水", "木", "金", "土", "日"];

async function patientSeries(box, patientId, reload, current) {
  const data = await api("hc/series", {patient: patientId}).catch(() => null);
  if (!current() || !data) return;
  if (!data.items.length) {box.append(el("p", "繰り返しの予定はありません。", "hc-quiet")); return;}
  for (const row of data.items) {
    const line = el("div", null, "hc-inline");
    const state = row.stopped_at ? "（止めた）" : "";
    line.append(el("span", `${SERIES_RULES[row.rule] || row.rule}・${SERIES_WEEKDAYS[row.weekday]}曜${row.start_time ? ` ${row.start_time}` : ""}・${kindLabel(row.kind)}${state} ${row.start_date}〜${row.end_date || "（続く）"}`));
    if (!row.stopped_at) {
      const gen = el("button", "生成する", "text-button"); gen.type = "button";
      gen.onclick = async () => {
        gen.disabled = true;
        try {
          const out = await hcPost("series.generate", {id: row.series_id});
          if (out?.record?.created) await reload(); else {gen.disabled = false; status_text(gen, "新しく入った予定はありません");}
        } catch (error) { fail(error); gen.disabled = false; }
      };
      const stop = el("button", "止める", "text-button"); stop.type = "button";
      stop.onclick = async () => {
        if (!confirm("この繰り返しを止めます。先の予定は取り消され、過去の実績は変わりません。よろしいですか？")) return;
        stop.disabled = true;
        try {
          await hcPost("series.stop", {id: row.series_id, expected_version: row.version});
          await reload();
        } catch (error) { fail(error); stop.disabled = false; }
      };
      line.append(gen, stop);
    }
    box.append(line);
  }
}

function status_text(near, text) {
  const note = el("span", text, "hc-quiet");
  near.after(note);
  setTimeout(() => note.remove(), 4000);
}

function seriesForm(patientId, onSaved) {
  const form = el("form", null, "hc-form");
  const rule = el("select"), weekday = el("select"), kind = el("select"), staff = el("select");
  for (const [value, label] of Object.entries(SERIES_RULES)) rule.append(el("option", label, null, {value}));
  SERIES_WEEKDAYS.forEach((label, index) => weekday.append(el("option", `${label}曜`, null, {value: index})));
  for (const [value, label] of Object.entries(hc.meta.visit_kinds)) kind.append(el("option", label, null, {value}));
  staff.append(el("option", "（決めない）", null, {value: ""}));
  for (const person of hc.staff || []) staff.append(el("option", person.name, null, {value: person.staff_id}));
  const start = el("input", null, null, {type: "date", required: true});
  const end = el("input", null, null, {type: "date"});
  const timeInput = el("input", null, null, {type: "time"});
  const exceptions = el("input", null, null, {placeholder: "例外の日（YYYY-MM-DD を空白区切り、任意）"});
  const submit = el("button", "登録する", "primary"); submit.type = "submit";
  const row1 = el("div", null, "hc-inline"), row2 = el("div", null, "hc-inline"), row3 = el("div", null, "hc-inline");
  row1.append(el("label", "間隔"), rule, el("label", "曜日"), weekday, el("label", "種類"), kind);
  row2.append(el("label", "担当"), staff, el("label", "開始"), start, el("label", "終了"), end, el("label", "時刻"), timeInput);
  row3.append(exceptions, submit);
  form.append(el("h4", "繰り返しの訪問"), row1, row2, row3);
  form.onsubmit = async event => {
    event.preventDefault();
    submit.disabled = true;
    const values = {patient_id: patientId, kind: kind.value, rule: rule.value, weekday: Number(weekday.value),
                    start_date: start.value, end_date: end.value || "", start_time: timeInput.value || "",
                    exceptions: exceptions.value.trim() ? exceptions.value.trim().split(/\s+/) : []};
    if (staff.value) values.staff_id = Number(staff.value);
    try {
      await hcPost("series.create", {values});
      await onSaved();
    } catch (error) { fail(error); submit.disabled = false; }
  };
  return form;
}

function sheetView(data, current) {
  const patient = data.patient, grid = el("div", null, "cards hc-sheet");
  if (patient.caution_note) grid.append(card("注意事項", [el("p", patient.caution_note, "hc-caution")], {wide: true, tone: "warn"}));
  const allergyLines = allergyNotice(patient.allergies);
  const primary = (patient.conditions || []).find(row => row.primary_flag && !row.ended_on);
  if (allergyLines || primary) {
    const lines = [];
    if (primary) lines.push(el("p", `主な病名 ${primary.name}`, "hc-caution"));
    if (allergyLines) lines.push(allergyLines);
    grid.append(card("アレルギー・主な病名", lines, {wide: true, tone: "warn"}));
  }
  const contact = contactPairs(patient);
  grid.append(card("連絡と訪問先", [contact.some(([, value]) => value) ? kv(contact) : el("p", "連絡先・訪問先は台帳に登録されていません。", "hc-quiet")]));
  const visits = [el("h4", "次の予定")];
  data.next_visits.forEach((visit, index) => visits.push(visitItem(visit, index === 0)));
  if (!data.next_visits.length) visits.push(el("p", "登録されている予定はありません。", "hc-quiet"));
  visits.push(el("h4", "最近の実施"));
  for (const visit of data.recent_visits) visits.push(visitItem(visit));
  if (!data.recent_visits.length) visits.push(el("p", "実施の記録はまだありません。", "hc-quiet"));
  grid.append(card("訪問", visits));
  grid.append(card("ケアチーム", [data.team.length ? kv(data.team.map(member => [roleLabel(member.role), member.staff_name])) : el("p", "担当者はまだ登録されていません。", "hc-quiet")]));
  grid.append(filesCard(data.patient.patient_id, data.files, current));
  grid.append(historyCard(data.patient.patient_id, current));
  for (const [name, part] of Object.entries(data.modules)) if (hc.modules[name]?.sheet) grid.append(hc.modules[name].sheet(part));
  grid.append(mcsCard(data.mcs, current));
  return grid;
}
// A facility group room is shared by its residents: it is never drawn as one person's own room.
const groupLabel = residents => `施設グループ（入居者${residents}名）`;
function mcsCard(link, current) {
  if (!link.project_id) return card("MCS のやりとり", [el("p", "MCS の患者と対応付けていないか、閲覧範囲の外です。", "hc-quiet")], {wide: true});
  const open = el("button", "タイムラインを開く", "button"); open.type = "button"; open.onclick = () => openMcs(link.project_id).catch(fail);
  const brief = el("div", null, "sheet-brief"); brief.append(el("p", "MCS の記録を読み込んでいます。", "state-note"));
  sheetBrief(brief, link, current);
  const group = link.kind === "facility_group";
  const notice = group ? [el("p", `この MCS の部屋は${groupLabel(link.residents)}で共有しています。ほかの入居者についての投稿も含まれます。`, "state-note")] : [];
  return card(`MCS のやりとり · ${link.patient_name}${group ? `（${groupLabel(link.residents)}）` : ""}`, [...notice, brief], {wide: true, actions: [open]});
}
async function sheetBrief(box, link, current) {
  // The MCS views as of the published snapshot; 前回から変わったこと counts from the last visit that took place.
  const data = await api("brief", {project: link.project_id, since: link.since}).catch(() => null);
  if (!current() || !box.isConnected) return;
  if (!data) {box.replaceChildren(el("p", "MCS の記録を読み込めませんでした。タイムラインから確認してください。", "state-note")); return;}
  const grid = el("div", null, "brief-grid");
  box.replaceChildren(el("p", data.since ? "「前回から変わったこと」は最後に実施した訪問からの変化です。" : "実施済みの訪問がないため、「前回から変わったこと」は直近7日の変化です。", "hc-quiet"), grid);
  // Posts open from the timeline: the sheet does not carry the chat's selected patient.
  const unlinked = view => ({...view, items: view.items.map(item => ({...item, message_id: null}))});
  for (const section of data.sections) {
    // Later pages come from the same snapshot route, counted from the same last visit.
    const show = (target, view) => target.replaceChildren(renderPanel(unlinked(view), async page => {
      const next = await api("panel", {project: link.project_id, section: section.key, page, since: data.since}).catch(error => {if (current()) fail(error); return null;});
      if (next && current() && target.isConnected) show(target, {...next.panel, key: section.key});
    }));
    const target = el("div", null, "brief-item"); show(target, section); grid.append(target);
  }
}


// ---------- 患者ファイル（#649） ----------
const FILE_KINDS = {directions: "行き方", document: "書類", other: "その他"};
// Exif orientation → the css turn that restores the picture the way it was taken.
const FILE_TURNS = {3: "rotate(180deg)", 6: "rotate(90deg)", 8: "rotate(270deg)"};

function fileOpenLink(row) {
  const open = el("a", `${FILE_KINDS[row.kind] || row.kind}: ${row.title}`, "text-button");
  open.href = `api/hc/file?id=${row.file_id}`;
  open.target = "_blank";
  open.rel = "noopener";
  return open;
}

function filesCard(patientId, rows, current) {
  const lines = [];
  for (const row of rows || []) {
    const line = el("div", null, "work-item-line");
    line.append(fileOpenLink(row),
      el("p", `${row.taken_on || "日付なし"}・${row.format}${FILE_TURNS[row.orientation] ? "・向きあり" : ""}`, "hc-quiet"));
    const withdraw = el("button", "取り下げる", "text-button hc-quiet");
    withdraw.type = "button";
    withdraw.onclick = async () => {
      if (!confirm(`「${row.title}」を取り下げますか。画面から外れますが記録は残ります。`)) return;
      withdraw.disabled = true;
      try {
        await hcPost("file.withdraw", {id: row.file_id});
        if (current()) drawPatient(patientId, "sheet", current).catch(fail);
      } catch (error) {withdraw.disabled = false; fail(error);}
    };
    line.append(withdraw);
    lines.push(line);
  }
  if (!lines.length) lines.push(el("p", "登録されているファイルはありません。", "hc-quiet"));
  lines.push(el("p", "PDFは埋め込みの情報を落とせないため「書類」だけで登録できます。スマホで撮って上げた場合、端末の写真フォルダに残るかは端末の設定によります。", "hc-quiet"));
  const form = el("div", null, "hc-file-upload");
  const kind = el("select");
  for (const [code, label] of Object.entries(FILE_KINDS)) kind.append(new Option(label, code));
  const title = el("input");
  title.type = "text"; title.maxLength = 100; title.placeholder = "題（例: 玄関の写真）";
  const taken = el("input");
  taken.type = "date";
  const input = el("input");
  input.type = "file"; input.accept = "image/jpeg,image/png,application/pdf"; input.setAttribute("capture", "environment");
  const up = el("button", "ファイルを登録", "button");
  up.type = "button";
  const status = el("span", null, "hc-quiet");
  up.onclick = async () => {
    if (!input.files.length) {status.textContent = "ファイルを選んでください。"; return;}
    if (!title.value.trim()) {status.textContent = "題を入れてください。"; return;}
    up.disabled = true; status.textContent = "登録しています…";
    try {
      const bytes = await input.files[0].arrayBuffer();
      const params = new URLSearchParams({patient: String(patientId), kind: kind.value, title: title.value.trim(), taken_on: taken.value || ""});
      const response = await fetch(`api/hc/file.upload?${params}`, {method: "POST",
        headers: {"Content-Type": "application/octet-stream", "X-MCS-CSRF": hc.csrf}, body: bytes, credentials: "same-origin"});
      const result = await response.json().catch(() => ({}));
      if (response.ok && result.ok) {
        if (current()) drawPatient(patientId, "sheet", current).catch(fail);
      } else {
        status.textContent = HC_ERRORS[result.error] || "登録できませんでした。";
        up.disabled = false;
      }
    } catch {
      status.textContent = "登録できませんでした。通信を確かめてください。";
      up.disabled = false;
    }
  };
  form.append(el("h4", "ファイルを登録"),
    el("label", "区分 ", "hc-quiet"), kind, " ",
    el("label", "撮影・受領の日 ", "hc-quiet"), taken, " ", title, " ", input, up, status);
  lines.push(form);
  return card("写真・書類", lines);
}

const ABSENCE_KINDS = {hospital: "入院", overnight: "外泊", short_stay: "短期入所", pause: "休止"};
const ABSENCE_FIELDS = [["kind", "種類", "select", ABSENCE_KINDS], ["started_on", "開始日", "date"], ["ended_on", "最終日（未定なら空欄）", "date"], ["note", "メモ"]];
const absenceValues = form => Object.fromEntries(ABSENCE_FIELDS.map(([key]) => [key, form.querySelector(`[name="${key}"]`).value]));
function absenceForm(patientId, added) {
  const form = el("form", null, "hc-form");
  const submit = el("button", "期間を登録", "button button-primary"); submit.type = "submit";
  const start = {kind: "hospital", started_on: siteToday()};
  form.append(...ABSENCE_FIELDS.map(spec => field(spec, start[spec[0]], "absence")), submit);
  form.onsubmit = async event => {
    event.preventDefault();
    try {await hcPost("absence.start", {values: {patient_id: patientId, ...absenceValues(form)}}); await added();}
    catch (error) {fail(error);}
  };
  return form;
}
// Corrects a wrongly entered kind, period or note of one absence; the version read with the list guards the edit.
function absenceEdit(absence, reload) {
  const form = el("form", null, "hc-form"); form.hidden = true;
  const save = el("button", "訂正を保存", "button button-primary"); save.type = "submit";
  form.append(...ABSENCE_FIELDS.map(spec => field(spec, absence[spec[0]], `absence-${absence.absence_id}`)), save);
  form.onsubmit = async event => {
    event.preventDefault();
    try {await hcPost("absence.update", {id: absence.absence_id, expected_version: absence.version, values: absenceValues(form)}); await refreshAfterWrite(reload);}
    catch (error) {fail(error);}
  };
  return form;
}
const BATCH_SKIPS = {changed_after_batch: "まとめ操作のあとで変更されています", already_done: "実施済みです", round_not_planned: "巡回が実施済みか取り消し済みです"};
// One bulk cancel of an absence: its date, size and state, and an undo that shows what it would restore before it writes.
function absenceBatch(batch, box, reload) {
  const item = el("div", null, "hc-absence-batch"), line = el("div", null, "hc-inline"), plan = el("div");
  line.append(el("span", `${postTime(batch.at)} にまとめて取り消し ${batch.item_count}件`, "hc-quiet"),
              chip(batch.status === "reverted" ? "元に戻し済み" : "取り消し済み"));
  if (batch.status === "confirmed") {
    const undo = el("button", "元に戻す", "text-button"); undo.type = "button";
    undo.onclick = async () => {
      const read = await api("hc/visit-batch", {id: batch.batch_id, plan: 1}).catch(() => null);
      if (!read) {plan.replaceChildren(el("p", "戻せる予定を読み込めませんでした。", "state-note")); return;}
      const restore = read.items.filter(row => row.revertible), skipped = read.items.filter(row => !row.revertible);
      const nodes = [el("p", restore.length ? `${restore.length}件の訪問予定を元に戻します。` : "元に戻せる訪問予定はありません。", "hc-note")];
      for (const row of skipped) nodes.push(el("p", `戻さない: ${dayLabel(row.visit_date)}・${BATCH_SKIPS[row.skip_reason] || "戻せない状態です"}`, "hc-quiet"));
      if (restore.length) {
        const run = el("button", "この内容で元に戻す", "button button-primary"); run.type = "button";
        run.onclick = async () => {
          run.disabled = true;
          try {
            const {record} = await hcPost("visit-batch.revert", {id: batch.batch_id});
            await refreshAfterWrite(reload);
            box.prepend(el("p", `${record.reverted.length}件を元に戻しました。${record.skipped.length ? `${record.skipped.length}件は戻していません。` : ""}`, "hc-note"));
          } catch (error) {run.disabled = error.code === "outcome_unknown"; fail(error);}
        };
        nodes.push(run);
      }
      plan.replaceChildren(...nodes);
    };
    line.append(undo);
  }
  item.append(line, plan);
  return item;
}
function meetingFormSpec() {
  const kinds = Object.fromEntries(Object.entries(hc.meta.meeting_kinds || {}));
  return MEETING_FIELDS.map(([key, label, type, option]) => {
    if (key === "kind") return [key, label, "select", kinds];
    if (key === "meeting_reason") return [key, label, "select", {"": "—", ...MEETING_REASON_LABELS}];
    if (key === "attendance") return [key, label, "select", {"": "未定", ...MEETING_ATTENDANCE_LABELS}];
    return [key, label, type, option];
  });
}

const WEEKDAY_LABELS = ["月", "火", "水", "木", "金", "土", "日"];

async function patientPreferences(box, patientId, reload, current) {
  const data = await api("hc/patient-preferences", {patient: patientId}).catch(() => null);
  if (!current()) return;
  if (!data) {box.replaceChildren(el("p", "患者の都合を読み込めませんでした。", "state-note")); return;}
  const prefs = data.preferences;
  const held = new Set((prefs.preferred_weekdays || "").split(",").filter(x => x !== "").map(Number));
  const summary = [];
  if (held.size) summary.push(`希望の曜日: ${[...held].sort().map(day => WEEKDAY_LABELS[day]).join("・")}`);
  if (prefs.preferred_start || prefs.preferred_end) summary.push(`時間帯: ${prefs.preferred_start || ""}〜${prefs.preferred_end || ""}`);
  if (prefs.avoid_note) summary.push(prefs.avoid_note);
  const wrap = el("div");
  wrap.append(el("p", summary.length ? summary.join("。") : "都合の登録はまだありません。希望に合わない予定は警告として出ます（強制はしません）。", "hc-quiet"));
  const editButton = el("button", summary.length ? "変更する" : "登録する", "btn"); editButton.type = "button";
  const form = el("form", null, "hc-form"); form.hidden = true;
  const dayBoxes = WEEKDAY_LABELS.map((label, index) => {
    const item = el("label", null, "hc-inline"), boxInput = el("input");
    boxInput.type = "checkbox"; boxInput.checked = held.has(index);
    item.append(boxInput, el("span", label));
    return {boxInput, item, index};
  });
  const daysRow = el("div", null, "hc-inline", el("span", "希望の曜日: "), ...dayBoxes.map(entry => entry.item));
  const startInput = el("input"); startInput.type = "time"; startInput.value = prefs.preferred_start || "";
  const endInput = el("input"); endInput.type = "time"; endInput.value = prefs.preferred_end || "";
  const noteInput = el("input"); noteInput.maxLength = 200; noteInput.value = prefs.avoid_note || ""; noteInput.placeholder = "避けたいこと・補足（200字まで）";
  const save = el("button", "保存する", "btn primary"); save.type = "button";
  const state = el("span", "", "hc-quiet");
  save.onclick = async () => {
    const days = dayBoxes.filter(entry => entry.boxInput.checked).map(entry => entry.index).join(",");
    try {
      await hcPost("patient-preferences.update", {patient: patientId, expected_version: prefs.version,
        values: {preferred_weekdays: days, preferred_start: startInput.value, preferred_end: endInput.value, avoid_note: noteInput.value}});
      await refreshAfterWrite(reload);
    } catch (error) {state.textContent = error.message;}
  };
  form.append(daysRow, el("div", null, "hc-inline", el("span", "時間帯: "), startInput, el("span", "〜"), endInput), noteInput,
             el("div", null, "hc-actions", save, state));
  editButton.onclick = () => {form.hidden = !form.hidden;};
  wrap.append(editButton, form);
  box.replaceChildren(wrap);
}

async function patientExternalVisits(box, patientId, reload, current) {
  const [data, organizations] = await Promise.all([
    api("hc/external-visits", {patient: patientId}).catch(() => null),
    api("hc/organizations", {}).catch(() => ({items: []}))]);
  if (!current()) return;
  if (!data) {box.replaceChildren(el("p", "他の事業所の訪問の予定を読み込めませんでした。", "state-note")); return;}
  const orgNames = Object.fromEntries((organizations.items || []).map(org => [org.organization_id, org.name]));
  const rows = [];
  for (const item of data.items) {
    const row = el("div", null, "hc-inline");
    const rule = data.rules[item.rule] || item.rule;
    const weekday = item.weekday != null && item.rule ? `（${WEEKDAY_LABELS[item.weekday]}）` : "";
    row.append(el("span", `${data.kinds[item.kind] || item.kind}${item.from_facility ? "（施設の予定）" : ""}`),
               el("span", `${orgNames[item.organization_id] || "事業所 未入力"}・${rule}${weekday}・${dayLabel(item.start_date)}から${item.end_date ? `${dayLabel(item.end_date)}まで` : ""}`, "hc-quiet"));
    if (item.start_time) row.append(el("span", `${item.start_time}${item.end_time ? `〜${item.end_time}` : ""}`, "hc-quiet"));
    if (item.note) row.append(el("span", item.note, "hc-quiet"));
    if (item.kind === "house_call" && !item.from_facility) {
      const join = el("button", "同行の訪問を予定する", "text-button"); join.type = "button";
      join.onclick = async () => {
        const dates = await api("hc/external-visit-occurrences", {id: item.external_id}).catch(() => null);
        const day = prompt(`同行する往診の日（YYYY-MM-DD）。予定のある日: ${(dates?.dates || []).slice(0, 6).join("・")}`, (dates?.dates || [])[0] || "");
        if (!day) return;
        const staffNames = hc.staff.filter(s => s.active).map((s, i) => `${i + 1}: ${s.name}`).join("、");
        const choice = prompt(`同行する職員（${staffNames}）`, "1");
        const person = hc.staff.filter(s => s.active)[parseInt(choice, 10) - 1];
        if (!person) return;
        try {
          await hcPost("pharmacy/external-visit.accompany", {id: item.external_id, date: day, staff_id: person.staff_id});
          await refreshAfterWrite(reload);
        } catch (error) {fail(error);}
      };
      row.append(join);
    }
    const end = el("button", "終わりにする", "text-button"); end.type = "button";
    end.onclick = async () => {
      const today = siteToday();
      if (!confirm(`${data.kinds[item.kind] || item.kind}の予定を${dayLabel(today) || "今日"}で終わりにします。よろしいですか？`)) return;
      try {
        await hcPost("external-visit.update", {id: item.external_id, expected_version: item.version,
          values: {...item, end_date: today}});
        await refreshAfterWrite(reload);
      } catch (error) {fail(error);}
    };
    row.append(end);
    rows.push(row);
  }
  if (!rows.length) rows.push(el("p", "他の事業所の訪問の予定はまだありません。", "state-note"));
  box.replaceChildren(...rows);
}

function externalVisitForm(patientId, added) {
  const KINDS = {house_call: "往診", nursing: "訪問看護", daycare: "デイサービス・ショートステイ", helper: "ヘルパー"};
  const RULES = {"": "1回だけ", weekly: "毎週", biweekly: "隔週", monthly: "月1"};
  const form = el("form", null, "hc-form");
  const kind = el("select"); for (const [code, label] of Object.entries(KINDS)) {const node = el("option", label); node.value = code; kind.append(node);}
  const org = el("select"); org.append(el("option", "事業所を選ぶ", null, {value: ""}));
  api("hc/organizations", {}).then(data => {
    for (const entry of data.items || []) {const node = el("option", entry.name); node.value = String(entry.organization_id); org.append(node);}
  }).catch(() => {});
  const rule = el("select"); for (const [code, label] of Object.entries(RULES)) {const node = el("option", label); node.value = code; rule.append(node);}
  const weekday = el("select"); weekday.append(el("option", "曜日（繰り返しのとき）", null, {value: ""}));
  WEEKDAY_LABELS.forEach((label, index) => {const node = el("option", label); node.value = String(index); weekday.append(node);});
  const startDate = el("input"); startDate.type = "date"; startDate.setAttribute("aria-label", "開始日");
  const endDate = el("input"); endDate.type = "date"; endDate.setAttribute("aria-label", "終了日");
  const startTime = el("input"); startTime.type = "time"; startTime.setAttribute("aria-label", "開始");
  const endTime = el("input"); endTime.type = "time"; endTime.setAttribute("aria-label", "終了");
  const note = el("input"); note.maxLength = 200; note.placeholder = "メモ（200字まで）";
  const save = el("button", "登録する", "btn primary"); save.type = "button";
  const state = el("span", "", "hc-quiet");
  save.onclick = async () => {
    const values = {patient_id: patientId, kind: kind.value, rule: rule.value, start_date: startDate.value,
                    end_date: endDate.value, start_time: startTime.value, end_time: endTime.value, note: note.value,
                    organization_id: org.value ? parseInt(org.value, 10) : null};
    if (rule.value && weekday.value !== "") values.weekday = parseInt(weekday.value, 10);
    try {
      await hcPost("external-visit.create", {values});
      state.textContent = "";
      await added();
    } catch (error) {state.textContent = error.message;}
  };
  form.append(el("div", null, "hc-inline", kind, org, rule, weekday),
              el("div", null, "hc-inline", startDate, el("span", "から"), endDate, el("span", "まで"), startTime, endTime),
              note, el("div", null, "hc-actions", save, state));
  return form;
}

async function patientMeetings(box, patientId, reload, current) {
  const data = await api("hc/meetings", {patient: patientId}).catch(() => null);
  if (!current()) return;
  if (!data) {box.replaceChildren(el("p", "会議の記録を読み込めませんでした。", "state-note")); return;}
  const kinds = hc.meta.meeting_kinds || {};
  const rows = [];
  for (const meeting of data.items) {
    const entry = el("div", null, "hc-absence"), row = el("div", null, "hc-inline"), note = el("div");
    row.append(el("span", `${kinds[meeting.kind] || meeting.kind}`),
               el("span", `${dayLabel(meeting.meeting_date)}${meeting.start_time ? ` ${meeting.start_time}` : ""}${meeting.end_time ? `〜${meeting.end_time}` : ""}`, "hc-quiet"));
    if (meeting.place) row.append(el("span", meeting.place, "hc-quiet"));
    if (meeting.attendance) row.append(el("span", MEETING_ATTENDANCE_LABELS[meeting.attendance] || meeting.attendance, "hc-quiet"));
    if (meeting.meeting_reason) row.append(el("span", MEETING_REASON_LABELS[meeting.meeting_reason] || meeting.meeting_reason, "hc-quiet"));
    const bits = [];
    if (meeting.discharge_planned_on) bits.push(`退院の予定日: ${dayLabel(meeting.discharge_planned_on)}`);
    if (meeting.first_visit_pref_date) bits.push(`最初の訪問の希望: ${dayLabel(meeting.first_visit_pref_date)}`);
    if (meeting.medication_handover) bits.push(`薬の管理の申し送り: ${meeting.medication_handover}`);
    if (meeting.next_steps) bits.push(`次にすること: ${meeting.next_steps}`);
    if (meeting.decided_note) bits.push(`決まったこと: ${meeting.decided_note}`);
    if (meeting.conveyed_note) bits.push(`伝えたこと: ${meeting.conveyed_note}`);
    if (meeting.careplan_received_on) bits.push(`ケアプラン: ${dayLabel(meeting.careplan_received_on)}`);
    if (meeting.note) bits.push(meeting.note);
    if (bits.length) row.append(el("div", bits.join("。"), "hc-quiet"));
    const actions = el("span", null, "hc-actions");
    if (meeting.discharge_planned_on) {
      const transfer = el("button", "退院の予定日を入院の終了日に移す", "text-button"); transfer.type = "button";
      transfer.onclick = async () => {
        if (!confirm(`${dayLabel(meeting.discharge_planned_on)}を、開いている入院の期間の終了日にします。よろしいですか？`)) return;
        try {
          await hcPost("meeting.transfer-discharge", {id: meeting.meeting_id, expected_version: meeting.version});
          note.replaceChildren(el("p", "入院の期間に移しました。", "hc-note"));
          await refreshAfterWrite(reload);
        } catch (error) {note.replaceChildren(el("p", error.message, "state-note"));}
      };
      actions.append(transfer);
    }
    if (meeting.first_visit_pref_date) {
      const make = el("button", "最初の訪問を予定する", "text-button"); make.type = "button";
      const picker = el("span");
      make.onclick = () => {
        picker.replaceChildren();
        const kindSelect = el("select");
        for (const [code, label] of Object.entries(hc.meta.visit_kinds || {})) {const node = el("option", label); node.value = code; kindSelect.append(node);}
        const staffSelect = el("select");
        for (const person of hc.staff.filter(s => s.active)) {const node = el("option", person.name); node.value = String(person.staff_id); staffSelect.append(node);}
        const go = el("button", "この内容で予定する", "btn"); go.type = "button";
        go.onclick = async () => {
          try {
            await hcPost("meeting.transfer-first-visit", {id: meeting.meeting_id, expected_version: meeting.version,
              values: {kind: kindSelect.value, staff_id: parseInt(staffSelect.value, 10)}});
            note.replaceChildren(el("p", "最初の訪問を予定しました。", "hc-note"));
            picker.replaceChildren();
            await refreshAfterWrite(reload);
          } catch (error) {note.replaceChildren(el("p", error.message, "state-note"));}
        };
        picker.append(" ", kindSelect, " ", staffSelect, " ", go);
      };
      actions.append(make, picker);
    }
    if (meeting.conveyed_note || meeting.attendance === "absent_with_reply") {
      const document = el("button", "回答の書類を出す", "text-button"); document.type = "button";
      document.onclick = async () => {
        try {
          const answer = await hcPost("meeting.answer-document", {id: meeting.meeting_id});
          const win = window.open("", "_blank");
          if (win) {win.document.write(answer.document.html || ""); win.document.close();}
        } catch (error) {note.replaceChildren(el("p", error.message, "state-note"));}
      };
      actions.append(document);
    }
    row.append(actions);
    entry.append(row, note);
    rows.push(entry);
  }
  if (!rows.length) rows.push(el("p", "会議の記録はまだありません。", "state-note"));
  box.replaceChildren(...rows);
}

async function patientAbsences(box, patientId, reload, current) {
  const data = await api("hc/patient", {patient: patientId}).catch(() => null);
  if (!current()) return;
  if (!data) {box.replaceChildren(el("p", "入院・休止の記録を読み込めませんでした。", "state-note")); return;}
  const absences = data.absences || [];
  const batches = await Promise.all(absences.map(absence => api("hc/visit-batches", {absence: absence.absence_id, kind: "core.absence"}).catch(() => null)));
  if (!current()) return;
  const rows = [];
  const today = siteToday();
  absences.forEach((absence, index) => {
    const entry = el("div", null, "hc-absence"), row = el("form", null, "hc-inline"), note = el("div"), edit = absenceEdit(absence, reload);
    const active = absence.started_on <= today && (!absence.ended_on || absence.ended_on >= today);
    row.append(el("span", `${ABSENCE_KINDS[absence.kind] || absence.kind}${active ? "（現在）" : ""}`),
               el("span", `${dayLabel(absence.started_on)}から${absence.ended_on ? `${dayLabel(absence.ended_on)}まで` : ""}`, "hc-quiet"));
    if (absence.note) row.append(el("span", absence.note, "hc-quiet"));
    const cancel = el("button", "期間内の予定を取り消す", "text-button"); cancel.type = "button";
    cancel.onclick = async () => {
      const preview = await api("hc/absence-visits", {absence: absence.absence_id}).catch(() => null);
      if (!preview) {note.replaceChildren(el("p", "取り消す予定を読み込めませんでした。", "state-note")); return;}
      if (!preview.count) {note.replaceChildren(el("p", "対象の訪問予定はありません。", "hc-note")); return;}
      const span = `${preview.count}件（${dayLabel(preview.first_date)}〜${dayLabel(preview.last_date)}）の訪問予定を取り消します。`;
      const open = preview.open_ended ? `最終日が未定のため、${dayLabel(absence.started_on)}以降のすべての予定済みの訪問が対象です。` : "";
      if (!confirm(`${span}${open}よろしいですか？`)) return;
      try {
        const {record} = await hcPost("absence.cancel-visits", {id: absence.absence_id, expected_digest: preview.digest});
        await refreshAfterWrite(reload);
        box.prepend(el("p", `${record.count}件取り消しました。`, "hc-note"));
      } catch (error) {
        // a refused preview digest means confirming again; any other refused field keeps its own message
        const stale = error.code === "invalid_fields" && (error.fields || []).includes("expected_digest");
        fail(stale ? Object.assign(new Error(HC_ERRORS.batch_stale), {code: error.code}) : error);
      }
    };
    const fix = el("button", "訂正", "text-button"); fix.type = "button"; fix.onclick = () => {edit.hidden = !edit.hidden;};
    row.append(cancel, fix);
    if (!absence.ended_on) {
      const end = el("input"); end.type = "date"; end.value = today; end.required = true; end.setAttribute("aria-label", "最終日");
      const button = el("button", "終了を記録"); button.type = "submit";
      row.append(end, button);
      row.onsubmit = async event => {
        event.preventDefault();
        try {await hcPost("absence.end", {id: absence.absence_id, ended_on: end.value, expected_version: absence.version}); await refreshAfterWrite(reload);}
        catch (error) {fail(error);}
      };
    }
    entry.append(row, note, edit);
    if (!batches[index]) entry.append(el("p", "まとめて取り消した記録を読み込めませんでした。", "state-note"));
    else for (const batch of batches[index].items) entry.append(absenceBatch(batch, box, reload));
    rows.push(entry);
  });
  box.replaceChildren(...(rows.length ? rows : [el("p", "入院・外泊・休止の記録はありません。", "hc-quiet")]));
}
// ---------- 台帳を編集 ----------
function registerView(patientId, data, current) {
  // Saving the basic form refreshes only the heading and the list, so open visit or prescription forms keep their input.
  const basic = card("基本情報", [recordForm("patient", PATIENT_FORM, data.patient, async saved => {
    if (!current()) return;
    await loadHcPatients();
    if (current()) patientHeading(saved, "edit");
  }, {groups: PATIENT_GROUPS})], {wide: true});
  // Team and link actions redraw only their own sections, so unsaved edits in the record form stay.
  const teamBody = el("div"), linkBody = el("div");
  const refreshTeam = async () => {
    const fresh = await api("hc/patient", {patient: patientId});
    if (current()) careTeam(teamBody, patientId, fresh.team, refreshTeam, current);
  };
  const refreshLink = async () => {
    const fresh = await api("hc/patient", {patient: patientId});
    if (current()) mcsLink(linkBody, patientId, fresh, refreshLink, current);
  };
  careTeam(teamBody, patientId, data.team, refreshTeam, current); mcsLink(linkBody, patientId, data, refreshLink, current);
  // A saved visit can change the patient's next visit, so the list's 「次 …」 chip is re-read too (it redraws only the list).
  const withList = reload => async () => {await reload(); if (current()) await loadHcPatients();};
  // An absence write can cancel or restore visits, so it re-reads the visit section (and through it the list) as well.
  let reloadVisits = null;
  const absences = registerSection("入院・休止", (box, reload) => patientAbsences(box, patientId, async () => {await reload(); await reloadVisits?.();}, current),
    {label: "＋ 入院・休止を登録する", form: added => absenceForm(patientId, added)});
  const preferences = registerSection("患者の都合", (box, reload) => patientPreferences(box, patientId, reload, current));
  const externalVisits = registerSection("他の事業所の訪問", (box, reload) => patientExternalVisits(box, patientId, reload, current),
    {label: "＋ 他の事業所の訪問を登録する", form: added => externalVisitForm(patientId, added)});
  const meetings = registerSection("会議", (box, reload) => patientMeetings(box, patientId, reload, current),
    {label: "＋ 会議を登録する", form: added => recordForm("meeting", meetingFormSpec(), null, added, {fixed: {patient: patientId}})});
  const visits = registerSection("訪問", (box, reload) => {reloadVisits = withList(reload); return patientVisits(box, patientId, reloadVisits, current);},
    {label: "＋ 訪問を予定する", form: added => recordForm("visit", visitForm(), null, withList(added), {fixed: {patient_id: patientId}})});
  const seriesSec = registerSection("繰り返しの訪問", (box, reload) => patientSeries(box, patientId, async () => {await reload(); await reloadVisits?.();}, current),
    {label: "＋ 繰り返しを作る", form: added => seriesForm(patientId, async () => {await added(); await reloadVisits?.();})});
  const enabled = name => hc.meta.modules.some(module => module.name === name);
  const parts = Object.entries(hc.modules).filter(([name, view]) => view.patient && enabled(name)).flatMap(([, view]) => view.patient(patientId, current));
  const keypersonBody = el("div");
  const drawKeypersons = async () => {
    const fresh = await api("hc/patient", {patient: patientId});
    if (!current()) return;
    keypersonBody.replaceChildren(keypersonSection(patientId, fresh.patient.keypersons || [], drawKeypersons));
  };
  keypersonBody.append(keypersonSection(patientId, data.patient.keypersons || [], drawKeypersons));
  const conditionBody = el("div");
  const drawConditions = async () => {
    const fresh = await api("hc/patient", {patient: patientId});
    if (!current()) return;
    conditionBody.replaceChildren(conditionSection(patientId, fresh.patient.conditions || [], drawConditions));
  };
  conditionBody.append(conditionSection(patientId, data.patient.conditions || [], drawConditions));
  const allergyBody = el("div");
  const drawAllergies = async () => {
    const fresh = await api("hc/patient", {patient: patientId});
    if (!current()) return;
    allergyBody.replaceChildren(allergySection(patientId, fresh.patient.allergies || {items: [], none: {}}, drawAllergies));
  };
  allergyBody.append(allergySection(patientId, data.patient.allergies || {items: [], none: {}}, drawAllergies));
  const sections = [basic, keypersonBody, conditionBody, allergyBody, card("ケアチーム（この事業所の担当）", [teamBody], {wide: true}), absences, preferences, meetings, externalVisits, visits, seriesSec, ...parts, card("MCS の患者", [linkBody], {wide: true})];
  const jumps = el("nav", null, "hc-jumps"); jumps.setAttribute("aria-label", "台帳の節");
  for (const section of sections) {
    const go = el("button", section.querySelector("h3").textContent.replace(/（.*）$/, ""), "chip"); go.type = "button";
    go.onclick = () => section.scrollIntoView({block: "start", behavior: "smooth"});
    jumps.append(go);
  }
  const page = el("div", null, "hc-register"); page.append(jumps, ...sections);
  return page;
}
// One beforeunload guard for every memo editor: the page asks before leaving while any editor still on screen holds unsaved text.
const dirtyMemos = new Set();
const memoLeaveGuard = event => {
  for (const area of dirtyMemos) if (!area.isConnected) dirtyMemos.delete(area);
  if (dirtyMemos.size) {event.preventDefault(); event.returnValue = "";}
};
function setMemoDirty(area, yes) {
  if (yes) dirtyMemos.add(area); else dirtyMemos.delete(area);
  if (dirtyMemos.size) window.addEventListener("beforeunload", memoLeaveGuard); else window.removeEventListener("beforeunload", memoLeaveGuard);
}
function memoEditor(visit, reload) {
  // One small write per save, no other read blocks it; a failed save keeps the text and the "未保存" state.
  if (visit.status === "cancelled") return el("span");
  const box = el("div", null, "hc-memo");
  const state = el("span", "", "hc-quiet");
  const area = el("textarea", null, "hc-memo-text");
  area.rows = 3; area.maxLength = 4000;
  area.placeholder = "訪問で気づいたことを書き留める欄です。";
  area.value = visit.memo?.latest?.body || "";
  let savedText = area.value, dirty = false;
  const markDirty = yes => {dirty = yes; setMemoDirty(area, yes);};
  const stateLine = () => { state.textContent = dirty ? "未保存" : (savedText ? "保存済み" : ""); };
  stateLine();
  area.addEventListener("input", () => { markDirty(area.value !== savedText); stateLine(); });
  const save = el("button", "メモを保存", "text-button"); save.type = "button";
  save.onclick = async () => {
    if (!area.value.trim()) return;
    save.disabled = true;
    try {
      await hcPost("visit_memo.add", {visit: visit.visit_id, body: area.value});
      savedText = area.value; markDirty(false); stateLine();
      if (reload) await reload();
    } catch (error) {
      // The input stays as typed; the person can press save again.
      markDirty(true); stateLine();
      fail(error);
    }
    save.disabled = false;
  };
  const actions = el("div", null, "hc-inline");
  actions.append(save, state);
  box.append(el("h4", "訪問のメモ"), area, actions);
  const versions = visit.memo?.versions || [];
  if (versions.length) {
    const details = el("details", null, "hc-expand");
    details.append(el("summary", "前の版（取り消されず残っています）"));
    for (const version of [...versions].reverse()) details.append(el("p", version.body, "hc-memo-old"));
    box.append(details);
  }
  return box;
}
async function patientVisits(box, patientId, reload, current) {
  const data = await api("hc/visits", {patient: patientId}).catch(error => {if (box.childElementCount) throw error; return null;});
  if (!current()) return;
  if (!data) {box.replaceChildren(el("p", "訪問の記録を読み込めませんでした。", "state-note")); return;}
  const {table, body} = rowTable(["訪問日", "種類", "状態", "職員", "記録・申し送り"]);
  const visitRow = visit => expandRow([visitWhen(visit), kindLabel(visit.kind), visitChip(visit), visit.staff_name || "未定", clipped(visit.note)],
    () => {const wrap = el("div"); wrap.append(recordForm("visit", visitForm(), visit, reload), memoEditor(visit, reload)); return wrap;}, 5);
  if (!data.items.length) body.append(emptyRow("訪問の記録はまだありません。", 5));
  box.replaceChildren(table, historyPages(body, data, visitRow, offset => api("hc/visits", {patient: patientId, offset}), "以前の訪問を表示", current));
}
function mcsLink(link, patientId, data, refresh, current) {
  // The pressed button stays disabled while its write is in flight, so a double tap sends once.
  const relink = async (op, project, button) => {
    if (!Number.isInteger(project) || project <= 0) return;
    button.disabled = true;
    try {
      // A facility group room is shared: the person confirms that several residents will see the same room.
      if (op === "link" && (await api("hc/linked", {project})).kind === "facility_group"
          && !confirm("この MCS の部屋は施設グループです。複数の入居者で同じ部屋を共有し、ほかの入居者の投稿もこの患者の画面に表示されます。対応付けますか？")) {button.disabled = false; return;}
      await hcPost(op, {patient: patientId, project});
    } catch (error) {fail(error); button.disabled = false; return;}
    await refreshAfterWrite(async () => {if (!current()) return; await loadHcPatients(); await refresh();});
    button.disabled = false;
  };
  link.replaceChildren();
  if (data.mcs.project_id) {
    const shared = data.mcs.kind === "facility_group" ? `を${groupLabel(data.mcs.residents)}として` : "と";
    link.append(el("p", `${data.mcs.patient_name || "閲覧範囲外の患者"}（MCS ID ${data.mcs.project_id}）${shared}対応付けています。`));
    const tools = el("div", null, "hc-inline");
    if (data.mcs.patient_name) {const open = el("button", "MCS のタイムラインを開く", "button"); open.onclick = () => openMcs(data.mcs.project_id).catch(fail); tools.append(open);}
    const undo = el("button", "対応付けを解除", "text-button");
    undo.onclick = () => relink("unlink", data.mcs.project_id, undo);
    tools.append(undo); link.append(tools);
  } else {
    link.append(el("p", "まだ MCS の患者と対応付けていません。氏名が同じでも自動では対応付けません。", "hc-quiet"));
    for (const candidate of data.candidates) {
      const pick = el("button", `${candidate.patient_name}（MCS ID ${candidate.project_id}）と対応付ける`, "text-button");
      pick.onclick = () => relink("link", candidate.project_id, pick);
      link.append(pick);
    }
    const manual = el("form", null, "hc-inline"), input = el("input"); input.placeholder = "MCS の部屋ID"; input.inputMode = "numeric";
    input.setAttribute("aria-label", "MCS の部屋ID");
    const submit = el("button", "この ID と対応付ける", "button");
    manual.append(input, submit);
    manual.onsubmit = event => {event.preventDefault(); relink("link", Number(input.value.trim()), submit);};
    link.append(manual);
  }
}
function careTeam(box, patientId, members, reload, current) {
  const refresh = () => refreshAfterWrite(async () => {if (current()) await reload();});
  box.replaceChildren();
  const list = el("div", null, "hc-team");
  for (const member of members) {
    const row = el("div", null, "hc-team-row"), stop = el("button", "担当を外す", "text-button");
    row.append(el("span", roleLabel(member.role), "hc-quiet"), el("b", member.staff_name), stop);
    stop.onclick = async () => {
      stop.disabled = true;
      try {await hcPost("team.end", {assignment: member.assignment_id});} catch (error) {fail(error); stop.disabled = false; return;}
      await refresh(); stop.disabled = false;
    };
    list.append(row);
  }
  if (!members.length) list.append(el("p", "担当者はまだ登録されていません。", "hc-quiet"));
  box.append(list);
  const roles = Object.entries(hc.meta.roles);
  if (!roles.length) return;
  const form = el("form", null, "hc-inline"), role = el("select"), person = el("select");
  role.setAttribute("aria-label", "担当の役割"); person.setAttribute("aria-label", "担当にする職員");
  for (const [code, spec] of roles) {const option = el("option", spec.label); option.value = code; role.append(option);}
  const assign = el("button", "担当にする", "button");
  const people = () => {
    const needs = hc.meta.roles[role.value].requires;
    person.replaceChildren(...hc.staff.filter(s => s.active && s.qualifications.some(q => needs.includes(q))).map(s => {const option = el("option", s.name); option.value = String(s.staff_id); return option;}));
    // With nobody qualified for the role there is no one to assign.
    if (!person.options.length) {const none = el("option", "資格のある在籍職員がいません"); none.value = ""; person.append(none);}
    assign.disabled = !person.value;
  };
  role.onchange = people; people();
  form.append(role, person, assign);
  form.onsubmit = async event => {
    event.preventDefault();
    if (!person.value || assign.disabled) return;
    assign.disabled = true;
    try {const assignments = members.filter(m => m.role === role.value).map(m => m.assignment_id); await hcPost("team.assign", {patient: patientId, staff: Number(person.value), role: role.value, assignments});}
    catch (error) {fail(error); assign.disabled = false; if (error.code === "team_changed") await refreshAfterWrite(async () => {if (current()) await reload();}, false); return;}
    await refresh(); assign.disabled = !person.value;
  };
  box.append(form);
}

// ---------- 訪問予定 ----------
async function showDay(date) {
  const current = hcScreen(); hc.day = date; closeDetail(); markPatient(null);
  if (hc.mode === "visits") writeScreenHash();
  shell.heading("訪問予定", longDay(date), date === siteToday() ? [chip("今日", "info")] : []);
  hcMain(dayNav(date), el("p", "読込中…", "empty"));
  const [scheduleData, week, rounds] = await Promise.all([api("hc/schedule", {date}).catch(() => null), api("hc/days", {from: date}).catch(() => null), api("hc/rounds", {date}).catch(() => null)]);
  const data = scheduleData?.visits ? {items: scheduleData.visits, events: scheduleData.events} : null;
  if (!current()) return;
  hcMain(dayNav(date), weekStrip(date, week), dayBoard(date, data, rounds));
}
function dayNav(date) {
  const bar = el("div", null, "day-nav"), step = (label, target, cls) => {const button = el("button", label, `button ${cls}`); button.type = "button"; button.onclick = () => showDay(target); return button;};
  const input = el("input"); input.type = "date"; input.value = date; input.setAttribute("aria-label", "表示する日");
  input.onchange = () => {if (input.value && input.value !== date) showDay(input.value);};
  bar.append(step("◀ 前日", shiftDay(date, -1), "day-prev"), step("今日", siteToday(), "day-today"), step("翌日 ▶", shiftDay(date, 1), "day-next"), input);
  return bar;
}
function weekStrip(date, week) {
  if (!week) return el("p", "7日分の件数を読み込めませんでした。", "state-note");
  const strip = el("div", null, "week-strip"), today = siteToday();
  strip.setAttribute("aria-label", "7日分の訪問");
  for (const day of week.days) {
    const button = el("button", null, "week-day" + (day.date === today ? " today" : "")); button.type = "button";
    button.setAttribute("aria-current", day.date === date ? "date" : "false");
    // Each count carries its word (予定) and, for the compact phone strip, its first letter (予); zero stays muted.
    const count = (word, n, tone) => {
      const node = el("span", null, n ? tone : "week-zero");
      node.append(el("span", word, "week-long"), el("span", word[0], "week-abbr"), el("b", String(n)));
      return node;
    };
    const counts = el("span", null, "week-counts"), when = dayOf(day.date), compact = el("span", null, "week-compact");
    counts.append(count("予定", day.planned, "week-planned"), count("実施", day.done, "week-done"));
    if (day.cancelled) counts.append(count("中止", day.cancelled, "week-cancelled"));
    compact.append(el("span", `${when.getUTCMonth() + 1}/${when.getUTCDate()}`, "week-md"), el("span", WEEKDAYS[when.getUTCDay()], "week-wd"));
    button.setAttribute("aria-label", `${longDay(day.date)}${day.date === today ? "（今日）" : ""} 予定${day.planned}件 実施${day.done}件${day.cancelled ? ` 中止${day.cancelled}件` : ""}`);
    button.append(el("span", dayLabel(day.date), "week-date"), compact, counts);
    button.onclick = () => {if (day.date !== date) showDay(day.date);};
    strip.append(button);
  }
  return strip;
}
function visitCard(visit) {
  const box = el("button", null, `visit-card visit-${visit.status}`); box.type = "button";
  const body = el("span", null, "visit-body"), top = el("span", null, "visit-top");
  top.append(el("b", visit.patient_name, "visit-name"), el("span", kindLabel(visit.kind), "visit-kind"), visitChip(visit));
  body.append(top, el("span", `担当 ${visit.staff_name || "未定"}`, "visit-line"));
  const place = visit.current_residency?.label || [visit.address, visit.residence].filter(Boolean).join("　");
  if (place) body.append(el("span", place, "visit-line visit-place"));
  if (visit.primary_condition) body.append(el("span", `主な病名 ${visit.primary_condition}`, "visit-line"));
  const allergy = allergyNotice(visit.allergies, "visit-caution");
  if (allergy) body.append(allergy);
  if (visit.absence_kind) body.append(el("span", {hospital: "入院中", overnight: "外泊中", short_stay: "短期入所中", pause: "休止中"}[visit.absence_kind] || "不在期間", "visit-caution"));
  if (visit.caution_note) body.append(el("span", `⚠ ${visit.caution_note.split("\n")[0]}`, "visit-caution"));
  if (visit.note) body.append(el("span", visit.note.split("\n")[0], "visit-note"));
  box.append(el("span", visit.start_time || "時刻未定", visit.start_time ? "visit-time" : "visit-time visit-time-none"), body);
  box.onclick = () => openPatient(visit.patient_id);
  return box;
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
// The print list sits on the page itself; while it is open, printing shows only it (homecare.css @media print).
function printSheet(result, staffName) {
  hc.printSheet?.remove();
  const sheet = el("section", null, "print-sheet"), tools = el("div", null, "hc-inline print-tools"), {table, body} = rowTable(result.columns);
  sheet.setAttribute("aria-label", "印刷用の一覧");
  const again = el("button", "印刷する", "button button-primary"), close = el("button", "閉じる", "text-button");
  again.type = close.type = "button"; again.onclick = () => window.print();
  // The body class, not :has(), tells the print rules to hide the app, so an older browser never prints the screens behind.
  close.onclick = () => {sheet.remove(); hc.printSheet = null; document.body.classList.remove("printing");};
  tools.append(again, close);
  table.className = "output-table";
  for (const values of result.rows) {const row = el("tr"); row.append(...values.map(value => el("td", value))); body.append(row);}
  if (!result.rows.length) body.append(emptyRow("この日の訪問は登録されていません。", result.columns.length));
  sheet.append(tools, el("h1", result.title), el("p", `${longDay(result.date)}・${staffName}・${result.count}件`, "hc-quiet"), table,
               el("p", "個人情報を含みます。印刷した紙は置き忘れず、使い終えたら回収・廃棄してください。", "hc-quiet"));
  hc.printSheet = sheet; document.body.append(sheet); document.body.classList.add("printing");
  return sheet;
}
// The output follows the day screen's staff filter (pick), so the list on paper is the list on the screen.
function dayOutputForm(date) {
  const form = el("form", null, "hc-inline output-form"), target = el("p", null, "hc-quiet");
  let staff = {key: "all", name: "全員"};
  const fieldset = el("select"); fieldset.setAttribute("aria-label", "出力する項目");
  for (const [value, label] of [["standard", "基本"], ["address", "住所あり"], ["contact", "連絡先あり"]]) {
    const option = el("option", label); option.value = value; fieldset.append(option);
  }
  const encoding = el("select"); encoding.setAttribute("aria-label", "CSVの文字コード");
  for (const [value, label] of [["utf-8-sig", "UTF-8"], ["cp932", "Shift_JIS系"]]) {
    const option = el("option", label); option.value = value; encoding.append(option);
  }
  const message = el("p", null, "state-note");
  const run = async format => {
    message.textContent = "";
    if (staff.key === "none") {message.textContent = "担当未定の訪問だけを出力することはできません。「全員」か職員を選んでください。"; return;}
    const body = {report: "daily-visits", format, fieldset: fieldset.value, scope: {date, staff_id: staff.key === "all" ? null : staff.key}};
    try {
      if (format === "print") {printSheet(await hcPost("output", body), staff.name); window.print(); return;}
      const result = await hcOutput({...body, encoding: encoding.value}), found = /filename="([^"]+)"/.exec(result.disposition);
      downloadBlob(result.blob, found?.[1] || `daily-visits-${date}.csv`);
    } catch (error) {message.textContent = error.message;}
  };
  const print = el("button", "印刷する", "button"); print.type = "button"; print.onclick = () => run("print");
  const csv = el("button", "CSVを出力", "button"); csv.type = "button"; csv.onclick = () => run("csv");
  form.append(fieldset, encoding, print, csv);
  const box = el("div", null, "output-box");
  const pick = (key, name) => {staff = {key, name}; target.textContent = `対象: ${name}（訪問の一覧で選んだ職員）`;};
  pick("all", "全員");
  box.append(el("h4", "その日の訪問の一覧"), target, form,
             el("p", "出力した人・形式・項目の組と件数は台帳に記録されます。基本の組に住所と電話番号は含まれません。", "hc-quiet"),
             el("p", "印刷・出力した一覧は個人情報です。置き忘れず、使い終えたら回収・廃棄してください。", "hc-quiet"), message);
  return {box, pick};
}

// ---------- Facility rounds: the day card and its writes ----------
const absentLabel = kind => `${ABSENCE_KINDS[kind] || "不在"}中`;
// Same-name residents carry their birth date, so two people with one name are told apart.
function residentNamer(rows) {
  const count = new Map();
  for (const row of rows) count.set(row.name, (count.get(row.name) || 0) + 1);
  return row => count.get(row.name) > 1 ? `${row.name}（${row.birth_date ? row.birth_date.replaceAll("-", "/") : "生年月日未登録"}）` : row.name;
}
// A refusal names the residents it is about as "patient:<id>" fields; the screen shows who.
function roundFailure(error, names) {
  if (error.code === "invalid_fields" && error.fields.includes("staff_id")) return "担当を決めてから実施済みにしてください。「巡回を編集」で担当を選べます。";
  const who = (error.fields || []).filter(name => name.startsWith("patient:")).map(name => names.get(Number(name.slice(8))) || "台帳にない患者");
  return who.length ? `${error.message}（${who.join("、")}）` : error.message;
}
// What a round write left for a person to check: absent residents left out or included, other visits that day, staff events.
function roundNotes(data) {
  const record = data.record || {}, warnings = data.warnings || [], notes = [];
  const list = rows => rows.map(row => `${row.name}・${ABSENCE_KINDS[row.absence_kind] || "不在"}`).join("、");
  // A resident is left out for an absence or because the patient's service is suspended or ended.
  const away = (record.skipped || []).filter(row => row.absence_kind), inactive = (record.skipped || []).filter(row => !row.absence_kind);
  if (away.length) notes.push(`入院・外泊・休止中の${away.length}名は含めていません（${list(away)}）。`);
  if (inactive.length) notes.push(`利用が休止・終了の${inactive.length}名は含めていません（${inactive.map(row => `${row.name}・${PATIENT_STATUS[row.patient_status] || row.patient_status}`).join("、")}）。`);
  if (record.absent?.length) notes.push(`入院・外泊・休止中の入居者を含めています（${list(record.absent)}）。訪問できるか確かめてください。`);
  const busy = [...new Set(warnings.filter(row => row.code === "patient_has_visit").map(row => row.patient_name))];
  if (busy.length) notes.push(`${busy.join("、")}には、この日にほかの訪問も登録されています。`);
  const events = warnings.filter(row => row.code === "staff_unavailable");
  if (events.length) notes.push(`担当には${events.map(row => `「${row.title}」（${row.label}）`).join("・")}があるため、時間を確かめてください。`);
  return notes.join("");
}
function roundCard(round) {
  const box = el("article", null, `visit-card visit-${round.status} round-card`);
  const head = el("div", null, "visit-body"), title = el("span", null, "visit-top");
  title.append(el("b", [round.facility_name, round.unit_name].filter(Boolean).join(" / "), "visit-name"), el("span", "巡回", "visit-kind"));
  if (round.status !== "planned") title.append(visitChip(round));
  head.append(title, el("span", `担当 ${round.staff_name || "未定"}${round.start_time ? `・${round.start_time}` : "・時刻未定"}`, "visit-line"));
  if (round.note) head.append(el("span", round.note.split("\n")[0], "visit-note"));
  const rows = el("ol", null, "round-visits"), names = new Map(round.visits.map(visit => [visit.patient_id, visit.patient_name]));
  for (const visit of round.visits) {
    const item = el("li"), link = el("button", null, "text-button round-patient"); link.type = "button";
    link.append(el("b", visit.patient_name), el("span", [visit.room_label, kindLabel(visit.kind), VISIT_STATUS[visit.status] || visit.status].filter(Boolean).join("・"), "hc-quiet"));
    if (visit.absence_kind) link.append(el("span", absentLabel(visit.absence_kind), "visit-caution"));
    link.onclick = () => openPatient(visit.patient_id);
    item.append(link); rows.append(item);
  }
  box.append(head, rows);
  if (round.status !== "planned") return box;
  const message = el("p", null, "state-note"), reload = () => showDay(round.round_date);
  // Every round write carries the version this card shows; a write that leaves something to check keeps the card until 読み直す.
  const send = async (op, extra = {}) => {
    message.replaceChildren();
    let data;
    const again = el("button", "画面を読み直す", "text-button"); again.type = "button"; again.onclick = () => refreshAfterWrite(reload);
    try {data = await hcPost(op, {id: round.round_id, expected_version: round.version, ...extra}, {quiet: true});}
    catch (error) {message.append(el("span", roundFailure(error, names)), ...(error.code === "version_conflict" ? [again] : [])); return;}
    const notes = roundNotes(data);
    if (!notes) return refreshAfterWrite(reload);
    message.append(el("span", `保存しました。${notes}`), again);
  };
  const complete = el("button", "巡回を実施済みにする", "button"); complete.type = "button";
  complete.onclick = () => {if (globalThis.confirm("取り消されていない入居者の訪問をまとめて実施済みにします。")) send("round.complete");};
  const cancel = el("button", "巡回を取り消す", "text-button"); cancel.type = "button";
  cancel.onclick = () => {if (globalThis.confirm("この巡回と、まだ予定の入居者の訪問をまとめて中止にします。")) send("round.cancel");};
  const edit = el("details", null, "round-edit"), form = el("form", null, "hc-inline");
  const time = el("input"); time.type = "time"; time.value = round.start_time || ""; time.setAttribute("aria-label", "開始時刻");
  const staff = field(["staff_id", "担当", "staff"], round.staff_id, `round-edit-${round.round_id}`);
  const note = el("input"); note.value = round.note || ""; note.maxLength = 500; note.placeholder = "巡回メモ"; note.setAttribute("aria-label", "巡回メモ");
  const save = el("button", "巡回を保存", "button"); save.type = "submit";
  form.append(staff, time, note, save);
  form.onsubmit = event => {
    event.preventDefault();
    const picked = staff.querySelector("select").value;
    send("round.update", {values: {staff_id: picked ? Number(picked) : null, start_time: time.value || null, note: note.value}});
  };
  edit.append(el("summary", "巡回を編集（担当・時刻・メモ）"), form, el("p", "予定のままの入居者の訪問も、同じ担当と時刻に変わります。", "hc-quiet"));
  box.append(complete, cancel, edit, roundAdder(round, send), message);
  return box;
}
// A late resident joins a planned round as one more visit; the list is that day's residents not yet in it.
function roundAdder(round, send) {
  const area = el("details", null, "round-add"), form = el("form", null, "hc-inline"), who = el("select"), status = el("p", null, "hc-quiet");
  who.setAttribute("aria-label", "追加する入居者");
  const add = el("button", "巡回に追加", "button"); add.type = "submit"; add.disabled = true;
  form.append(who, add);
  area.append(el("summary", "入居者を巡回に追加"), status, form);
  area.addEventListener("toggle", async () => {
    if (!area.open || add.dataset.loaded) return;
    status.textContent = "入居者を読込中…";
    let data;
    try {data = await api("hc/round-candidates", {facility: round.facility_id, unit: round.unit_id ?? "", date: round.round_date});}
    catch {status.textContent = "この日の入居者を読み込めませんでした。"; return;}
    const inRound = new Set(round.visits.filter(visit => visit.status !== "cancelled").map(visit => visit.patient_id));
    const left = data.items.filter(row => !inRound.has(row.patient_id)), name = residentNamer(data.items);
    who.replaceChildren(...left.map(row => {const option = el("option", `${name(row)}${row.absence_kind ? `（${absentLabel(row.absence_kind)}）` : ""}`); option.value = String(row.patient_id); return option;}));
    status.textContent = left.length ? "" : "この巡回に入っていない入居者はいません。";
    add.dataset.loaded = "1"; add.disabled = !left.length;
  });
  form.onsubmit = event => {event.preventDefault(); if (who.value) send("round.add", {values: {patient_id: Number(who.value)}});};
  return area;
}

function staffEventForm(date, record, saved) {
  const kinds = hc.meta.event_kinds || {};
  const spec = [["staff_id", "職員", "staff"], ["kind", "種類", "select", kinds], ["event_date", "日付", "date"],
                ["all_day", "終日", "checkbox"], ["start_time", "開始", "time"], ["end_time", "終了", "time"],
                ["title", "題", "text"], ["note", "メモ", "textarea"]];
  const form = recordForm("staff-event", spec, record, saved, {idField: "event_id"});
  if (!record) form.querySelector('[name="event_date"]').value = date;
  // A kind whose module is switched off stays on its row, shown and kept, so the rest of the row can still be saved.
  if (record && !(record.kind in kinds)) {
    const select = form.querySelector('[name="kind"]'), held = el("option", `${record.kind}（今は使えない種類）`);
    held.value = record.kind; held.disabled = true; select.append(held); select.value = record.kind;
  }
  // 終日 has no times: the time inputs are cleared and locked while it is checked.
  const allDay = form.querySelector('[name="all_day"]'), times = ["start_time", "end_time"].map(name => form.querySelector(`[name="${name}"]`));
  const sync = () => {for (const input of times) {input.disabled = allDay.checked; if (allDay.checked) input.value = "";}};
  allDay.onchange = sync; sync();
  form.append(el("p", "患者に結ばない予定です。題とメモには患者の名前や個人情報を書かないでください。", "hc-quiet"));
  return form;
}
function eventCard(event, date) {
  const box = el("article", null, "visit-card event-card");
  const body = el("div", null, "visit-body"), top = el("span", null, "visit-top");
  top.append(el("b", event.title, "visit-name"), el("span", (hc.meta.event_kinds || {})[event.kind] || event.kind, "visit-kind"));
  body.append(top, el("span", `${event.staff_name}${event.all_day ? "・終日" : `・${event.start_time}〜${event.end_time}`}`, "visit-line"));
  if (event.note) body.append(el("span", event.note.split("\n")[0], "visit-note"));
  const edit = el("button", "予定を編集", "text-button"), remove = el("button", "予定を削除", "text-button");
  edit.type = remove.type = "button";
  const holder = el("div"); holder.hidden = true;
  edit.onclick = () => {holder.hidden = !holder.hidden;};
  // Removing a wrongly entered event names the version it saw; a changed row is refused, not removed.
  remove.onclick = async () => {
    if (!window.confirm(`「${event.title}」を削除します。`)) return;
    remove.disabled = true;
    try {await hcPost("staff-event.delete", {id: event.event_id, expected_version: event.version});}
    catch (error) {fail(error); remove.disabled = false; return;}
    await refreshAfterWrite(() => showDay(date));
  };
  holder.append(staffEventForm(date, event, async () => showDay(date)));
  box.append(el("span", event.all_day ? "終日" : event.start_time, "visit-time"), body, edit, remove, holder);
  return box;
}
function roundInScope(round) {
  if (!hc.enabled || hc.scope === "all" || !hc.scopeResolved) return true;
  if (hc.scope.startsWith("facility:")) return Number(round.facility_id) === Number(hc.scope.slice(9));
  if (hc.scope.startsWith("unit:")) return Number(round.unit_id) === Number(hc.scope.slice(5));
  return (round.visits || []).some(visit => scopeAllowsPatient(visit.patient_id));
}
// 予定の移動（#694）: 空きの検索と警告の読取りを確かめてから、版つきで書き込む
function visitMoveWrap(visit, reload) {
  const wrap = el("div", null, "visit-wrap");
  wrap.append(visitCard(visit));
  if (visit.status !== "planned") return wrap;
  const toggle = el("button", "移す", "text-button visit-move-toggle"); toggle.type = "button";
  const formBox = el("div", null, "visit-move"); formBox.hidden = true;
  toggle.onclick = event => {event.stopPropagation(); formBox.hidden = !formBox.hidden;};
  wrap.append(toggle, formBox);
  const dayInput = el("input"); dayInput.type = "date"; dayInput.value = visit.visit_date;
  const timeInput = el("input"); timeInput.type = "time"; timeInput.value = visit.start_time || "";
  const staffPick = el("select");
  for (const person of hc.staff.filter(s => s.active)) {const node = el("option", person.name); node.value = String(person.staff_id); staffPick.append(node);}
  if (visit.staff_id) staffPick.value = String(visit.staff_id);
  const slotsButton = el("button", "空きを検索", "btn"); slotsButton.type = "button";
  const checkButton = el("button", "警告を確かめる", "btn"); checkButton.type = "button";
  const moveButton = el("button", "この先に移す", "btn primary"); moveButton.type = "button"; moveButton.disabled = true;
  const state = el("span", "", "hc-quiet");
  const slotsBox = el("div", null, "visit-move-slots");
  const warningsBox = el("div", null);
  slotsButton.onclick = async () => {
    state.textContent = "";
    const data = await api("hc/free-slots", {day: dayInput.value, minutes: 60, kind: visit.kind}).catch(() => null);
    if (!data) {state.textContent = "空きを読み込めませんでした。"; return;}
    const buttons = [];
    for (const [staffId, windows] of Object.entries(data.slots || {})) {
      const person = hc.staff.find(s => String(s.staff_id) === String(staffId));
      for (const window of windows) {
        const pick = el("button", `${person ? person.name : staffId} ${window.start}〜`, "btn"); pick.type = "button";
        pick.onclick = () => {staffPick.value = String(staffId); timeInput.value = window.start; state.textContent = "";};
        buttons.push(pick);
      }
    }
    slotsBox.replaceChildren(...(buttons.length ? buttons : [el("span", "入る時間帯はありませんでした。", "hc-quiet")]));
  };
  checkButton.onclick = async () => {
    state.textContent = "";
    const data = await api("hc/visit-move-preview", {id: visit.visit_id, visit_date: dayInput.value,
      staff_id: staffPick.value, start_time: timeInput.value}).catch(() => null);
    if (!data) {state.textContent = "警告を読み込めませんでした。"; return;}
    const notes = (data.warnings || []).map(w => el("p", w.label || w.code, "hc-caution"));
    warningsBox.replaceChildren(...(notes.length ? notes : [el("p", "警告はありません。", "hc-quiet")]));
    moveButton.disabled = false;
  };
  moveButton.onclick = async () => {
    moveButton.disabled = true;
    try {
      const answer = await hcPost("visit.update", {id: visit.visit_id, expected_version: visit.version,
        values: {visit_date: dayInput.value, start_time: timeInput.value || null, staff_id: Number(staffPick.value)}});
      state.textContent = "移しました。";
      const notes = (answer.warnings || []).map(w => el("p", w.label || w.code, "hc-caution"));
      if (notes.length) warningsBox.replaceChildren(...notes);
      setTimeout(() => reload(), 600);
    } catch (error) {
      state.textContent = error.code === "version_conflict"
        ? "先に変わりました。面を読み直して、もう一度確かめてください。"
        : error.message;
      moveButton.disabled = false;
    }
  };
  formBox.append(el("div", null, "hc-inline", dayInput, timeInput, staffPick),
                 el("div", null, "hc-actions", slotsButton, checkButton, moveButton),
                 slotsBox, warningsBox, el("div", null, "hc-inline", state));
  return wrap;
}
// 時間の軸（#694）: 30分刻みの表に職員ごとの列。時刻のない予定は下の行にまとめる
function timeGrid(data, roundsData, events, who) {
  const staffEntries = [...new Map([...data.items.map(v => [v.staff_id ?? "none", v.staff_name || "担当なし"]),
    ...(roundsData?.items || []).map(r => [r.staff_id ?? "none", r.staff_name || "担当なし"]),
    ...events.map(e => [e.staff_id, e.staff_name])])]
    .filter(([key]) => who === "all" || key === who);
  if (!staffEntries.length) return null;
  const grid = el("table", null, "time-grid");
  const head = el("tr");
  head.append(el("th", "時刻", "time-grid-hour"));
  for (const [, name] of staffEntries) head.append(el("th", name));
  grid.append(head);
  const place = (row, visit, label) => {
    const col = staffEntries.findIndex(([key]) => key === (visit.staff_id ?? "none"));
    if (col < 0) return;
    const cell = row.children[col + 1];
    if (!cell) return;
    if (visit.patient_id) {
      const mini = el("button", `${visit.start_time || ""} ${label}`, "time-grid-visit"); mini.type = "button";
      mini.onclick = () => openPatient(visit.patient_id);
      cell.append(mini);
    } else {
      cell.append(el("span", label, "time-grid-event"));
    }
  };
  const rows = {};
  for (let hour = 7; hour <= 19; hour++) {
    for (const half of ["00", "30"]) {
      const key = `${String(hour).padStart(2, "0")}:${half}`;
      const row = el("tr");
      row.append(el("th", half === "00" ? key : "", "time-grid-hour"));
      for (const _ of staffEntries) row.append(el("td"));
      rows[key] = row; grid.append(row);
    }
  }
  const untimed = el("tr");
  untimed.append(el("th", "未定", "time-grid-hour"));
  for (const _ of staffEntries) untimed.append(el("td"));
  const slotOf = time => {
    if (!time) return null;
    const [hour, minute] = time.split(":").map(Number);
    if (hour < 7 || hour >= 20) return null;
    return `${String(hour).padStart(2, "0")}:${minute < 30 ? "00" : "30"}`;
  };
  for (const visit of data.items) {
    const key = slotOf(visit.start_time);
    place(key ? rows[key] : untimed, visit, visit.patient_name || "訪問");
  }
  for (const round of roundsData?.items || []) {
    const key = slotOf(round.start_time);
    place(key ? rows[key] : untimed, {staff_id: round.staff_id}, `${round.start_time || ""} 巡回 ${round.facility_name || ""}`.trim());
  }
  for (const event of events) {
    if (event.all_day) {place(untimed, event, `終日 ${event.title}`); continue;}
    const key = slotOf(event.start_time);
    place(key ? rows[key] : untimed, event, event.title);
  }
  grid.append(untimed);
  return grid;
}

function dayBoard(date, data, roundsData) {
  if (data) data = {...data, items: scopedRows(data.items, "patient")};
  if (roundsData) roundsData = {...roundsData, items: (roundsData.items || []).filter(roundInScope)};
  const board = el("div", null, "day-board"), list = el("section", null, "day-visits"), route = routeCard(date), output = dayOutputForm(date);
  route.card.append(output.box);
  list.setAttribute("aria-label", "この日の訪問と職員の予定");
  const addEvent = el("details", null, "card event-add"), summary = el("summary", "＋ 会議・研修・休みなどを登録");
  addEvent.append(summary, staffEventForm(date, null, async () => showDay(date)));
  board.append(list, route.card);
  if (!data) {list.append(el("p", "この日の訪問を読み込めませんでした。", "state-note")); return board;}
  // Without the rounds, a round's visits are listed on their own rather than hidden inside a round that cannot be shown.
  const events = data.events || [], roundsFailed = !roundsData, roundNote = roundsFailed ? [el("p", "巡回を読み込めませんでした。巡回の訪問は1件ずつ表示しています。", "state-note")] : [];
  // Filtering by staff only narrows what is shown; the counts follow the filter.
  let who = "all";
  const staff = new Map([...data.items.map(visit => [visit.staff_id ?? "none", visit.staff_name || "未定"]),
    ...(roundsData?.items || []).map(round => [round.staff_id ?? "none", round.staff_name || "未定"]),
    ...events.map(event => [event.staff_id, event.staff_name])]);
  const draw = () => {
    const shown = data.items.filter(visit => who === "all" || (visit.staff_id ?? "none") === who);
    const bar = el("div", null, "day-filters"), counts = el("span", null, "chips"), people = el("span", null, "chips day-staff");
    // 予定 and 実施 always show their count; 中止 only when there is one.
    for (const status of Object.keys(VISIT_STATUS)) {
      const count = shown.filter(visit => visit.status === status).length;
      if (count || status !== "cancelled") counts.append(chip(`${VISIT_STATUS[status]} ${count}`, status));
    }
    if (staff.size > 1) for (const [key, name] of [["all", "全員"], ...staff]) {
      const pick = el("button", name, "chip chip-filter"); pick.type = "button"; pick.setAttribute("aria-pressed", String(key === who));
      pick.onclick = () => {who = key; route.pick(key); output.pick(key, name); draw();};
      people.append(pick);
    }
    if (data.items.length || events.length) bar.append(counts, people);
    const rounds = roundsData?.items?.filter(round => who === "all" || (round.staff_id ?? "none") === who) || [];
    const shownEvents = events.filter(event => who === "all" || event.staff_id === who);
    // One order with the server's events: all-day first (""), then by time, untimed last.
    const entries = [
      ...rounds.map(round => ({time: round.start_time, card: roundCard(round)})),
      ...shown.filter(visit => roundsFailed || !visit.round_id).map(visit => ({time: visit.start_time, card: visitMoveWrap(visit, () => showDay(date))})),
      ...shownEvents.map(event => ({time: event.all_day ? "" : event.start_time, card: eventCard(event, date)}))];
    entries.sort((a, b) => (a.time ?? "99:99").localeCompare(b.time ?? "99:99"));
    const cards = entries.map(entry => entry.card);
    const axisDetails = el("details", null, "card");
    axisDetails.append(el("summary", "時間の軸"));
    const grid = timeGrid({items: shown}, roundsData ? {items: rounds} : null, shownEvents, "all");
    if (grid) axisDetails.append(grid);
    else axisDetails.append(el("p", "この日の予定はありません。", "hc-quiet"));
    list.replaceChildren(bar, ...roundNote, axisDetails, addEvent, ...(cards.length ? cards : [el("p", data.items.length || roundsData?.items?.length || events.length ? "この職員の訪問はこの日に登録されていません。" : "この日の訪問は登録されていません。", "empty")]));
  };
  draw();
  return board;
}
function routeCard(date) {
  if (!hc.routes) return {card: card("訪問ルート", [el("p", "訪問ルートは設定されていません。設定すると、住所だけを地図サービスへ送って回る順番を作ります。", "hc-quiet")]), pick() {}};
  const form = el("form", null, "hc-inline route-form"), staffPick = field(["staff", "職員", "staff"], null, "route"), result = el("div", null, "route-result"), hint = el("p", null, "hc-quiet");
  let request = 0;
  hint.hidden = true;
  form.append(staffPick, el("button", "ルートを作る（住所を地図サービスへ送ります）", "button button-primary"));
  form.onsubmit = async event => {
    event.preventDefault(); result.replaceChildren(el("p", "作成中…", "hc-quiet"));
    const current = ++request;
    try {
      const staff = form.querySelector('[name="staff"]').value, plan = await hcPost("route.plan", {date, staff: staff ? Number(staff) : null});
      if (current !== request) return;
      result.replaceChildren();
      if (plan.stops.length) {
        const stops = el("ol", null, "route-list");
        plan.stops.forEach((stop, index) => {
          const item = el("li"), who = el("span", null, "route-stop");
          who.append(el("b", stop.visits > 1 ? `${stop.patient_name}（${stop.visits}件）` : stop.patient_name));
          if (stop.start_time) who.append(el("small", `予定 ${stop.start_time}`));
          item.append(el("span", String(index + 1), "route-num"), el("time", stop.arrival, "route-time"), who);
          stops.append(item);
        });
        result.append(el("p", "左の時刻は訪問開始の見込みです。", "hc-quiet"), stops);
      }
      if (!plan.stops.length) result.append(el("p", "ルートに入れられる予定の訪問がありません。"));
      if (plan.unscheduled.length) result.append(el("p", `予定の時刻の前後15分に着けない訪問が${plan.unscheduled.length}件あり、ルートに入れていません。時刻か担当を見直してください。`, "state-note"));
      if (plan.unlocated.length) result.append(el("p", `住所から場所を1か所に決められなかった訪問が${plan.unlocated.length}件あり、ルートに入れていません。台帳の住所を番地まで確かめてください。`, "state-note"));
    } catch (error) {if (current === request) result.replaceChildren(el("p", error.message, "state-note"));}
  };
  const select = staffPick.querySelector("select");
  select.options[0].textContent = "全員";  // no staff filter on a route means every visit of the day, not 未定
  // A route belongs to the staff it was built for: any change of staff clears the shown result.
  select.addEventListener("change", () => {++request; result.replaceChildren();});
  return {card: card("訪問ルート", [form, hint, result]), pick(key) {
    // The day's staff filter carries over: 全員 → every visit, a staff member → that person; 未定 has no route of its own.
    hint.hidden = key !== "none";
    hint.textContent = key === "none" ? "担当未定の訪問だけのルートは作れません。ルートの職員は変えていません。" : "";
    if (key === "none") return;
    const value = key === "all" ? "" : String(key);
    if (![...select.options].some(option => option.value === value) || select.value === value) return;
    ++request; select.value = value; result.replaceChildren();
  }};
}

// ---------- Screen registry and hash navigation ----------
const hcScreens = {
  items: {},
  register(key, definition) {
    if (this.items[key]) throw new Error(`duplicate screen: ${key}`);
    this.items[key] = {nav: true, available: () => true, listKind: "none", usesPatientSheet: false, ...definition, key};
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
hcScreens.register("today", {label: "今日", order: 10, show: options => showToday(options), available: () => true, listKind: "none"});

const roundStates = {confirmed: "confirmed", assigned: "assigned", deferred: "deferred_to_summary", external_done: "external_done"};

const RECEIPT_WAITING = "送信待ちです。まだ確認済みではありません。記録を確認しています。";
const receiptRejected = result => `拒否されました（${result.error || "理由不明"}）。操作は記録されていません。`;
const SEND_FAILED_UNKNOWN = "通信結果が不明です。記録されたか確認してください。";

async function submitRoundAction(item, action, button, status) {
  button.disabled = true;
  status.textContent = "";
  try {
    const run = await runOpsCommand("round", {project_id: item.project_id, message_id: item.message_id, state: roundStates[action]});
    button.textContent = `${button.textContent} — 送信待ち`;
    status.textContent = RECEIPT_WAITING;
    const result = await run.receipt;
    if (result.outcome === "applied") {
      button.textContent = button.textContent.replace(" — 送信待ち", "済み");
      status.textContent = "記録されました。";
      return {applied: true, commandId: run.answer.receipt.command_id};
    }
    button.disabled = false;
    status.textContent = result.outcome === "rejected" ? receiptRejected(result) : "結果不明です。操作が記録されたか確認してから再度実行してください。";
    return false;
  } catch (error) {
    button.disabled = false;
    status.textContent = error.unknown ? SEND_FAILED_UNKNOWN : `送信できませんでした（${error.message}）。`;
    return false;
  }
}

async function submitExternalDoneAction(item, button, status) {
  const channelNames = {"電話": "phone", "FAX": "fax", "対面": "in_person", "その他": "other"};
  const channelInput = globalThis.prompt("MCSの外での対応手段を入力してください（電話・FAX・対面・その他）");
  if (channelInput === null) return false;
  const channel = channelNames[channelInput.trim()];
  if (!channel) {globalThis.alert("手段は 電話・FAX・対面・その他 から選んでください。"); return false;}
  const reason = globalThis.prompt("対応内容と理由（必須・記録に残ります）");
  if (reason === null) return false;
  if (!reason.trim()) {globalThis.alert("理由は必須です。"); return false;}
  button.disabled = true;
  if (status) status.textContent = "";
  const approve = preview => {
    const target = {signal: "シグナル", task: "期限のある作業", loop: "Loop候補", message: "投稿"}[preview.payload.target_kind] || "対象";
    return globalThis.confirm(`${target}をMCSの外で対応済みとして記録します。\n手段: ${channelInput.trim()}\n理由: ${reason.trim()}\n\nこの内容で送信しますか？`);
  };
  try {
    const run = await runOpsCommand("external", {item: item.item_id, channel, reason: reason.trim(), ...item.external_target}, approve);
    if (!run) {button.disabled = false; return false;}
    button.textContent = `${button.textContent} — 送信待ち`;
    if (status) status.textContent = RECEIPT_WAITING;
    const result = await run.receipt;
    if (result.outcome === "applied") {
      button.textContent = button.textContent.replace(" — 送信待ち", "済み");
      if (status) status.textContent = "記録されました。";
      return {applied: true, commandId: run.answer.receipt.command_id};
    }
    button.disabled = false;
    if (status) status.textContent = result.outcome === "rejected" ? receiptRejected(result) : "結果不明です。操作が記録されたか確認してから再度実行してください。";
    return false;
  } catch (error) {
    button.disabled = false;
    const message = error.unknown ? SEND_FAILED_UNKNOWN : `送信できませんでした（${error.message}）。`;
    if (status) status.textContent = message;
    else fail(error);
    return false;
  }
}

async function submitRoundBatch(projectId, batchItems, status) {
  status.textContent = "";
  try {
    const run = await runOpsCommand("round", {project_id: projectId, item_ids: batchItems.map(item => item.item_id)});
    status.textContent = "まとめて確認は送信待ちです。まだ確認済みではありません。記録を確認しています。";
    const result = await run.receipt;
    if (result.outcome === "applied") {
      status.textContent = `${batchItems.length}件をまとめて確認しました。`;
      return {applied: true, entries: run.preview.payload.entries};
    }
    status.textContent = result.outcome === "rejected" ? receiptRejected(result) : "結果不明です。記録を確認してください。";
    return false;
  } catch (error) {
    status.textContent = error.unknown ? SEND_FAILED_UNKNOWN : `まとめて確認できませんでした（${error.message}）。`;
    return false;
  }
}

// Throws when the withdrawal could not be sent; otherwise resolves to whether the server applied it.
async function withdrawRoundAction(item, commandId, status) {
  const run = await runOpsCommand("round", {project_id: item.project_id, message_id: item.message_id, confirmation_command_id: commandId});
  status.textContent = "やり直しを受理しました。記録を確認しています。";
  const result = await run.receipt;
  if (result.outcome === "applied") {status.textContent = "やり直しました。"; return true;}
  status.textContent = result.outcome === "rejected" ? `やり直せませんでした（${result.error || "理由不明"}）。` : "結果不明です。記録を確認してください。";
  return false;
}

async function submitClosing(button, status) {
  button.disabled = true;
  status.textContent = "";
  const approve = preview => {
    const counts = preview.closing.counts || {};
    const lines = [`確認済み ${counts.confirmed || 0}件`, `担当あり ${counts.assigned || 0}件`,
      `まとめ済み ${counts.deferred || 0}件`, `MCSの外で対応済み ${counts.external_done || 0}件`,
      `未確認 ${counts.unconfirmed || 0}件`];
    if (preview.closing.uncounted_count) lines.push(`数えられなかった部屋 ${preview.closing.uncounted_count}件`);
    lines.push("締めの記録は、臨床的な対応が完了したことを意味しません。");
    return globalThis.confirm(`今日を締めますか？\n${lines.join("\n")}`);
  };
  try {
    const run = await runOpsCommand("closing", {}, approve);
    if (!run) {button.disabled = false; return;}
    status.textContent = "締めを受理しました。記録を確認しています。";
    const result = await run.receipt;
    if (result.outcome === "applied") {status.textContent = "今日を締めました。"; return;}
    button.disabled = false;
    status.textContent = result.outcome === "rejected" ? `締められませんでした（${result.error || "理由不明"}）。` : "結果不明です。締めの履歴で確認してください。";
  } catch (error) {
    button.disabled = false;
    status.textContent = error.unknown ? "通信結果が不明です。締めの履歴で確認してください。" : `締められませんでした（${error.message}）。`;
  }
}

// Generic full-screen one-at-a-time stepper: it owns progress, keyboard/back/close and the
// sticky action area; callers draw the current item and its write buttons.
function stepScreen(title, count, draw, closed) {
  const overlay = el("section", null, "round-screen");
  overlay.setAttribute("role", "dialog");
  overlay.setAttribute("aria-modal", "true");
  overlay.setAttribute("aria-label", title);
  document.body.append(overlay);
  const state = {index: 0, count, closed: false, turn: 0, locked: false};
  const close = () => {
    if (state.closed) return;
    state.closed = true;
    document.removeEventListener("keydown", keys);
    overlay.remove();
    closed?.();
  };
  // While a write is pending the person cannot move on, step back or leave; the write's own result moves the screen.
  const back = () => {if (!state.locked && state.index > 0) {state.index--; render();}};
  const forward = () => {if (!state.locked && state.index < state.count - 1) {state.index++; render();}};
  const go = index => {if (index >= 0 && index < state.count) {state.index = index; render();}};
  const keys = event => {
    if (event.key === "Escape" && !state.locked) close();
    if (event.key === "ArrowLeft") back();
    if (event.key === "ArrowRight") forward();
  };
  document.addEventListener("keydown", keys);
  async function render() {
    const turn = ++state.turn;
    overlay.replaceChildren();
    const head = el("header", null, "round-head");
    const exit = el("button", `${title}を終える`, "button");
    exit.onclick = () => {if (!state.locked) close();};
    head.append(exit, el("strong", `残り ${state.count - state.index} 件（${state.index + 1}/${state.count}）`));
    const body = el("div", null, "round-body");
    const status = el("p", null, "hc-quiet round-status");
    const actions = el("footer", null, "round-actions");
    const previous = el("button", "戻る", "button");
    previous.disabled = state.index === 0;
    previous.onclick = back;
    actions.append(previous);
    overlay.append(head, body, status, actions);
    const api = {body, status, actions, close, back, forward, go, render, guard,
                 current: () => turn === state.turn && overlay.isConnected && !state.closed,
                 syncCount: count => {state.count = count; state.index = Math.min(state.index, Math.max(0, count - 1));}};
    const drawing = draw(state.index, api);
    // The reader lands on the new item's heading (the draw's first, synchronous part has built it).
    const heading = body.querySelector("h2");
    if (heading) {heading.tabIndex = -1; heading.focus();}
    await drawing;
  }
  // Runs one write with every button of the screen off; a second tap while it is pending is ignored. The buttons return to
  // what they were unless the write moved the screen (which draws a fresh set), and one that must stay off keeps `data-hold`.
  async function guard(write) {
    if (state.locked) return undefined;
    state.locked = true;
    const buttons = overlay.querySelectorAll("button"), before = buttons.map(button => button.disabled);
    buttons.forEach(button => {button.disabled = true;});
    try {return await write();}
    finally {
      state.locked = false;
      buttons.forEach((button, index) => {button.disabled = before[index] || Boolean(button.dataset.hold);});
    }
  }
  render();
  return {close, forward, back};
}

async function showRoundScreen(items, labels, actionLabels) {
  const queue = items.filter(item => item.message_id);
  if (!queue.length) return;
  const undoStack = [];
  const batchableKinds = new Set(["mention"]);
  stepScreen("巡回", queue.length, async (index, frame) => {
    const item = queue[index];
    frame.body.append(el("h2", `${item.patient_name || `患者ID ${item.project_id}`} — ${labels[item.kind] || item.kind}`));
    frame.body.append(el("p", `${item.reason} — 検出 ${postTime(item.first_seen_at)}`, "hc-quiet"));
    const evidence = el("div", null, "round-evidence");
    evidence.append(el("p", "投稿を読込中…", "empty"));
    frame.body.append(evidence);
    const batchItems = queue.filter(candidate => candidate.project_id === item.project_id && candidate.item_id && candidate.message_id && batchableKinds.has(candidate.kind));
    if (batchItems.length) {
      const batch = el("button", `この患者の新着${batchItems.length}件をまとめて確認`, "button round-batch");
      batch.onclick = () => frame.guard(async () => {
        const result = await submitRoundBatch(item.project_id, batchItems, frame.status);
        if (result?.applied) {
          const position = queue.indexOf(item);
          const removedBefore = batchItems.filter(candidate => queue.indexOf(candidate) < position).length;
          for (const entry of result.entries || []) {
            const done = batchItems.find(candidate => candidate.message_id === entry.message_id);
            if (done) undoStack.push({item: done, commandId: entry.entry_command_id, position: queue.indexOf(done)});
          }
          for (const done of batchItems) queue.splice(queue.indexOf(done), 1);
          frame.syncCount(queue.length);
          if (!queue.length) frame.close();
          else frame.go(Math.min(position - removedBefore, queue.length - 1));
        }
      });
      frame.actions.append(batch);
    }
    for (const [action, label] of Object.entries(actionLabels)) {
      if (action === "external_done" && (!hc.resident || !hc.user || !item.external_target)) continue;
      const button = el("button", label, "button round-action");
      button.dataset.roundAction = action;
      button.onclick = () => frame.guard(async () => {
        const result = action === "external_done"
          ? await submitExternalDoneAction(item, button, frame.status)
          : await submitRoundAction(item, action, button, frame.status);
        if (result?.applied) {
          const position = queue.indexOf(item);
          // 外部対応の記録（handled_outside）には取消しの経路がないので、やり直しの積み残しは巡回確認だけ
          if (action !== "external_done") undoStack.push({item, commandId: result.commandId, position});
          queue.splice(position, 1);
          frame.syncCount(queue.length);
          if (!queue.length) frame.close();
          else frame.go(Math.min(position, queue.length - 1));
        }
      });
      frame.actions.append(button);
    }
    const undo = el("button", "やり直す", "button");
    undo.disabled = !undoStack.length;
    undo.onclick = () => frame.guard(async () => {
      // The entry leaves the stack only once the withdrawal is applied, so a failure can be tried again.
      const last = undoStack.at(-1);
      if (!last) return;
      let withdrawn;
      try {withdrawn = await withdrawRoundAction(last.item, last.commandId, frame.status);}
      catch (error) {
        frame.status.textContent = error.unknown ? "通信結果が不明です。やり直せたか記録を確認してください。" : `やり直せませんでした（${error.message}）。`;
        return;
      }
      if (!withdrawn) return;
      undoStack.pop();
      if (!queue.includes(last.item)) queue.splice(Math.min(last.position ?? queue.length, queue.length), 0, last.item);
      frame.syncCount(queue.length);
      frame.go(queue.indexOf(last.item));
    });
    frame.actions.append(undo);
    try {
      const [source, replies] = await Promise.all([
        api("evidence", {project: item.project_id, message: item.message_id}),
        api("thread", {project: item.project_id, message: item.message_id})
      ]);
      if (!frame.current() || queue[index] !== item) return;
      evidence.replaceChildren(section("本文と根拠"));
      evidence.append(post(source.message, true));
      const thread = section("前後の投稿・返信");
      if (replies.items?.length) for (const reply of chronological(replies.items).slice(-5)) thread.append(post(reply, true));
      else thread.append(el("p", "保存済みの返信はありません。"));
      if (source.message.reply_count > source.message.stored_replies) thread.append(el("p", "未取得の返信があります。", "state-note"));
      evidence.append(thread);
    } catch {
      if (frame.current() && queue[index] === item) {
        evidence.replaceChildren(el("p", "投稿を読み込めませんでした。", "empty"));
        // Without the post in view, 確認した would confirm what was not read.
        for (const button of frame.actions.querySelectorAll("button")) {
          if (button.dataset.roundAction === "confirmed" || button.className.includes("round-batch")) {button.dataset.hold = "1"; button.disabled = true;}
        }
      }
    }
  }, () => showToday());
}

function elapsedLabel(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "経過未取得";
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}分`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return minutes % 60 ? `${hours}時間${minutes % 60}分` : `${hours}時間`;
  const days = Math.floor(hours / 24);
  return hours % 24 ? `${days}日${hours % 24}時間` : `${days}日`;
}
function workItemState(marks) {
  const latest = Object.values(marks || {}).sort((a, b) => (b.marked_at || 0) - (a.marked_at || 0))[0];
  if (!latest) return "記録なし";
  return {confirmed: "確認の記録あり", assigned: "担当あり", deferred: "まとめへ", external_done: "MCSの外で対応"}[latest.action] || "記録あり";
}
function workItemLine(item, state, onclick) {
  const kind = el("span", item.kindLabel, "chip"), patient = el("strong", item.patient);
  const head = el("button", null, "text-button work-item-head");
  head.type = "button";
  head.append(kind, " ", patient);
  head.onclick = onclick;
  const line = el("div", null, "work-item-line");
  line.append(head,
    el("p", `場所: ${item.place || "場所未登録"}`, "hc-quiet"),
    el("p", `理由: ${item.reason}`, "hc-quiet"),
    el("p", `経過: ${elapsedLabel(item.age_s)}`, "hc-quiet"),
    el("p", `状態: ${state}`, "hc-quiet"));
  return line;
}


// Ledger notices (#626): computed rows of the home-care ledger, acknowledged with an end date or a reason.
function renderNoticeRows(card, data, showAcked) {
  const rows = showAcked ? (data.acked_items || []) : data.items;
  const wrap = el("div", null, "hc-notice-list");
  for (const row of rows) {
    const line = el("div", null, "work-item-line");
    const head = el("button", null, "text-button work-item-head");
    head.type = "button";
    head.append(el("span", row.priority === "high" ? "要対応" : "要確認", "chip"), " ",
      el("strong", row.patient || `患者${row.patient_id}`));
    head.onclick = () => showHcPatient(row.patient_id);
    line.append(head,
      el("p", `${row.label}: ${row.detail}`, "hc-quiet"),
      row.due ? el("p", `予定日: ${row.due}`, "hc-quiet") : "");
    if (showAcked) {
      const ack = row.ack || {};
      line.append(el("p", `確認: ${ack.note || "期限つき"}${ack.until ? `（${ack.until}まで）` : ""}`, "hc-quiet"));
      const undo = el("button", "確認を取り消す", "button");
      undo.type = "button";
      undo.onclick = async () => {
        undo.disabled = true;
        try {
          await hcPost("notice.unack", {id: ack.ack_id});
          loadNotices(card);
        } catch (error) {undo.disabled = false; line.append(el("p", error.message || "取り消せませんでした。", "hc-quiet state-note"));}
      };
      line.append(undo);
    } else {
      const ackButton = el("button", "確認した", "button");
      ackButton.type = "button";
      ackButton.onclick = async () => {
        const until = prompt("いつまで隠しますか（例: 2026-12-31）。理由だけでも構いません。", "");
        if (until === null) return;
        const note = until && !/^\d{4}-\d{2}-\d{2}$/.test(until.trim()) ? until.trim() : prompt("理由（任意）", "") || "";
        const date = /^\d{4}-\d{2}-\d{2}$/.test(until.trim()) ? until.trim() : "";
        ackButton.disabled = true;
        try {
          await hcPost("notice.ack", {values: {notice_id: row.notice_id, until: date, note: typeof note === "string" ? note : ""}});
          loadNotices(card);
        } catch (error) {ackButton.disabled = false; line.append(el("p", error.message || "記録できませんでした。", "hc-quiet state-note"));}
      };
      line.append(ackButton);
    }
    wrap.append(line);
  }
  return wrap;
}

function loadNotices(card) {
  api("hc/notices", {acked: "1"}).then(data => {
    card.replaceChildren();
    const total = data.counts.high + data.counts.normal;
    if (!total && !data.counts.acked) {card.hidden = true; return;}
    card.hidden = false;
    card.append(el("h3", `台帳のお知らせ ${total}件`));
    if (!total) card.append(el("p", "いま出ているお知らせはありません。", "hc-quiet"));
    else card.append(renderNoticeRows(card, data, false));
    if (data.counts.acked) {
      const toggle = el("button", null, "text-button hc-quiet");
      toggle.type = "button";
      let open = false;
      const render = () => {
        toggle.textContent = open ? "確認済みのお知らせを閉じる" : `確認済みのお知らせ ${data.counts.acked}件`;
        for (const node of card.querySelectorAll(".hc-acked-notices")) node.remove();
        if (open) {
          const box = el("div", null, "hc-acked-notices");
          box.append(renderNoticeRows(card, data, true));
          card.append(box);
        }
      };
      toggle.onclick = render;
      render();
      card.append(toggle);
    }
  }).catch(() => {
    card.hidden = false;
    card.replaceChildren(el("h3", "台帳のお知らせ"),
      el("p", "お知らせを読み込めませんでした。通信か台帳を確認してください。", "hc-quiet state-note"));
  });
}

function noticesCard() {
  const card = el("article", null, "card hc-notices");
  card.hidden = true;
  loadNotices(card);
  return card;
}

async function showToday() {
  shell.heading("今日の対応");
  const host = el("div", null, "hc-page");
  hcMain(host);
  const labels = {mention: "宛先の確認", signal: "シグナル", urgent: "緊急", task: "期限のある作業", rx_period: "処方期間", own_unreacted: "自分の投稿の反応", loop: "Loop候補", notify_review: "通知レベルの見直し"};
  const actionLabels = {confirmed: "確認した", assigned: "自分が担当する", deferred: "まとめへ回す", external_done: "MCSの外で対応済み"};
  const filter = el("select");
  filter.append(new Option("すべて", ""));
  for (const [kind, label] of Object.entries(labels)) filter.append(new Option(label, kind));
  filter.value = hc.todayKind || "";
  filter.onchange = () => {hc.todayKind = filter.value; showToday();};
  host.append(el("label", "種類 ", "hc-quiet"), filter);
  const carry = el("section", null, "hc-card-list");
  host.append(carry);
  if (opsAvailable()) {
    api("ops/closing.carryover").then(data => {
      carry.replaceChildren();
      if (!data.count) return;
      const card = el("article", null, "card");
      card.append(el("h3", `前日からの残り ${data.count}件`));
      const list = el("div", null, "card-actions");
      for (const item of data.items || []) {
        const open = el("button", `投稿 #${item.message_id}`, "button");
        open.type = "button";
        open.onclick = () => openLinkedMessage(item.project_id, item.message_id);
        list.append(open);
      }
      card.append(list, el("p", "前日の締めで未確認のまま残った件です。臨床的な対応が残っているとは限りません。", "hc-quiet"));
      carry.append(card);
    }).catch(() => {
      carry.replaceChildren(el("p", "前日からの残りを読み込めませんでした。通信か締めの記録を確認してください。", "empty state-note"));
    });
  }
  const roundStart = el("button", "巡回をはじめる", "button");
  roundStart.hidden = !opsAvailable();
  host.append(" ", roundStart);
  const closeButton = el("button", "今日を締める", "button");
  closeButton.hidden = !opsAvailable();
  const closeStatus = el("span", null, "hc-quiet");
  closeButton.onclick = () => submitClosing(closeButton, closeStatus);
  host.append(" ", closeButton, closeStatus);
  const carryover = el("p", null, "hc-quiet state-note");
  host.append(carryover);
  if (opsAvailable()) {
    api("ops/closing.history").then(data => {
      const latest = (data.items || []).find(row => (row.unconfirmed || []).length);
      if (latest) carryover.textContent = `前日からの残り ${(latest.unconfirmed || []).length}件`;
    }).catch(() => {});
  }
  if (hc.enabled) host.append(noticesCard());
  const list = el("div", null, "hc-card-list");
  host.append(list);
  let marksFailed = false;  // said once per screen, however many pages are loaded

  async function appendItems(data) {
    const itemIds = data.items.map(item => item.item_id).filter(Boolean);
    const messageIds = data.items.map(item => item.message_id).filter(Boolean);
    // Marks that could not be read are said so: an unmarked button must not look like "nobody handled this".
    let marks = {items: []}, rounds = {items: []};
    if (hc.enabled && itemIds.length) {
      try {marks = await api("hc/followup-marks", {items: itemIds.join(",")});}
      catch {if (!marksFailed) list.append(el("p", "確認操作の記録を取得できませんでした。ボタンの表示は記録を反映していません。", "hc-quiet state-note")); marksFailed = true;}
    }
    if (opsAvailable() && messageIds.length) {
      try {rounds = await api("ops/round.marks", {message_ids: messageIds.join(","), since: data.snapshot?.generated_at ?? 0});}
      catch {if (!marksFailed) list.append(el("p", "巡回の記録を取得できませんでした。ボタンの表示は記録を反映していません。", "hc-quiet state-note")); marksFailed = true;}
    }
    const marksByItem = {};
    for (const mark of marks.items) (marksByItem[mark.item_id] ||= {})[mark.action] = mark;
    const roundsByMessage = {};
    const snapshotAt = data.snapshot?.generated_at ?? Number.POSITIVE_INFINITY;
    for (const row of rounds.items || []) {
      for (const confirmation of row.confirmations || []) {
        if (confirmation.at <= snapshotAt) continue;
        const action = confirmation.state === "deferred_to_summary" ? "deferred" : confirmation.state;
        const current = (roundsByMessage[row.message_id] ||= {})[action];
        if (!current || confirmation.at > current.marked_at) {
          (roundsByMessage[row.message_id] ||= {})[action] = {action, marked_at: confirmation.at, actor: confirmation.actor};
        }
      }
    }
    for (const item of data.items) {
      const card = el("article", null, "card");
      const mergedMarks = {...(marksByItem[item.item_id] || {}), ...(roundsByMessage[item.message_id] || {})};
      const title = workItemLine({
        kindLabel: labels[item.kind] || item.kind,
        patient: `${item.patient_name || `患者ID ${item.project_id}`}${item.is_archived ? "（アーカイブ済み）" : ""}`,
        place: [item.station_name, item.group_name].filter(Boolean).join(" / "),
        reason: item.reason,
        age_s: item.age_s,
      }, workItemState(mergedMarks), () => {if (item.message_id) openLinkedMessage(item.project_id, item.message_id); else openLinkedPatient(item.project_id);});
      card.append(title);
      if (opsAvailable() && item.item_id && item.message_id) {
        const actions = el("div", null, "card-actions");
        for (const [action, label] of Object.entries(actionLabels)) {
          if (action === "external_done" && (!hc.resident || !hc.user || !item.external_target)) continue;
          // The item id survives a close and reopen, so a mark made before the item's latest (re)open is
          // about the earlier occurrence: only a mark at or after ``opened_at`` counts as done now. A priority
          // change (a due date passing) moves last_seen_at but not opened_at, so it keeps the mark.
          const recorded = marksByItem[item.item_id]?.[action] || roundsByMessage[item.message_id]?.[action];
          const opened = item.opened_at ?? item.last_seen_at ?? item.first_seen_at ?? 0;
          const mark = recorded && typeof recorded.marked_at === "number" && !(recorded.marked_at < opened) ? recorded : null;
          if (mark && action === "confirmed") confirmedItems.add(item);
          const button = el("button", mark ? `${label}済み` : label, "button");
          button.disabled = Boolean(mark);
          button.dataset.followupAction = `${item.item_id}:${action}`;
          const status = el("span", null, "hc-quiet");
          button.onclick = async event => {
            event.stopPropagation();
            if (action === "external_done") {
              const nodes = document.querySelectorAll(`[data-followup-action="${button.dataset.followupAction}"]`);
              for (const node of nodes) node.disabled = true;
              const result = await submitExternalDoneAction(item, button, status);
              if (!result?.applied) for (const node of nodes) node.disabled = false;
              return;
            }
            await submitRoundAction(item, action, button, status);
          };
          actions.append(button, status);
        }
        card.append(actions);
      }
      list.append(card);
    }
  }

  // The round walks the open items; those whose 確認 is already on record are not offered again.
  let roundItems = [];
  const confirmedItems = new Set();
  roundStart.onclick = () => showRoundScreen(roundItems.filter(item => !confirmedItems.has(item)), labels, actionLabels);

  async function load(cursor=null) {
    const params = {};
    if (hc.todayKind) params.kinds = hc.todayKind;
    if (cursor) params.cursor = cursor;
    if (hc.scope !== "all") {
      params.scope = hc.scope;
      if (hc.actor != null) params.actor = hc.actor;
    }
    const data = await api("followups", params);
    if (!cursor && data.counts) {
      const total = Object.values(data.counts).reduce((sum, count) => sum + count, 0);
      filter.options[0].textContent = `すべて（${total}件）`;
      for (const option of filter.options) {
        if (option.value) option.textContent = `${labels[option.value]}（${data.counts[option.value] || 0}件）`;
      }
    }
    if (!cursor) {roundItems = data.items || []; confirmedItems.clear();}
    await appendItems(data);
    // A snapshot from before the follow-up table existed has not computed them yet: that is not "none found".
    if (!cursor && data.computed === false) list.append(el("p", "対応待ちはまだ集計されていません。次の更新の後に表示されます。", "empty"));
    else if (!cursor && !data.items.length) list.append(el("p", "対応待ちの記録は見つかりませんでした。", "empty"));
    if (data.next_cursor) {
      const more = el("button", "さらに表示", "button");
      more.onclick = async () => {
        more.remove();
        try {await load(data.next_cursor);}
        catch (error) {fail(error);}
      };
      list.append(more);
    }
    if (!cursor) showUncounted(data.not_counted || []);
  }

  // Patients whose fetch is not complete: their follow-ups may be missing, so they are listed apart, never as none.
  const uncounted = el("section", null, "hc-card-list");
  function showUncounted(rows) {
    uncounted.replaceChildren();
    if (!rows.length) return;
    uncounted.append(el("h3", `流入を数えられていない患者 ${rows.length}人`));
    for (const row of rows) {
      const card = el("article", null, "card");
      const title = el("button", row.patient_name || `患者ID ${row.project_id}`, "text-button");
      title.onclick = () => openLinkedPatient(row.project_id);
      const chips = el("div", null, "chips");
      chips.append(...fetchChips(row));
      card.append(title, chips);
      uncounted.append(card);
    }
  }
  host.append(uncounted);

  try {await load();}
  catch (error) {host.append(el("p", error.message || "対応待ちを読めませんでした。", "empty"));}
}

async function openLinkedPatient(projectId) {
  const row = state.patients?.find(patient => patient.project_id === projectId);
  if (row) selectPatient(row);
  else await openMcs(projectId);
}

async function openLinkedMessage(projectId, messageId) {
  await openLinkedPatient(projectId);
  try {
    const source = await api("evidence", {project: projectId, message: messageId});
    openDetail(source.message);
  } catch (error) {fail(error);}
}

// One select of ``[value, label]`` pairs, the first entry chosen.
const pickList = pairs => {const select = el("select"); for (const [value, text] of pairs) {const option = el("option", text); option.value = String(value); select.append(option);} return select;};

async function showFacilities() {
  shell.heading("施設");
  const host = el("div", null, "hc-page");
  hcMain(host);
  try {
    const [data, register, candidates] = await Promise.all([api("hc/facilities"), api("hc/patients"), api("hc/facility-candidates").catch(() => null)]);
    const add = el("form", null, "card");
    const spec = facilitySpec();
    const submit = el("button", "施設を登録", "button button-primary"); submit.type = "submit";
    add.append(el("h3", "施設を登録"), ...spec.map(item => field(item, null, "facility-add")), submit);
    wireFacilityKind(add);
    add.onsubmit = async event => {
      event.preventDefault();
      try {await hcPost("facility.create", {values: formValues(add, spec)}); await showFacilities();}
      catch (error) {fail(error);}
    };
    host.append(add);
    // A failed read is said so, never shown as "no candidates".
    if (!candidates) host.append(el("p", "同じ住所の患者の候補を読み込めませんでした。", "empty state-note"));
    else for (const group of candidates.items) host.append(facilityCandidateCard(group));
    const list = el("div", null, "hc-card-list");
    for (const facility of data.items) list.append(facilityCard(facility, register.items));
    host.append(list);
  } catch (error) {host.append(el("p", error.message || "施設を読めませんでした。", "empty"));}
}


function facilityCandidateCard(group) {
  const box = el("article", null, "card");
  const form = el("form", null, "hc-form");
  const name = el("input"); name.placeholder = "施設名"; name.value = group.residence_prefix || ""; name.required = true; name.maxLength = 100; name.setAttribute("aria-label", "施設名");
  const unit = el("input"); unit.placeholder = "ユニット名（任意）"; unit.maxLength = 100; unit.setAttribute("aria-label", "ユニット名（任意）");
  const first = el("input"); first.type = "date"; first.value = siteToday(); first.required = true; first.setAttribute("aria-label", "入居開始日");
  const rows = el("div", null, "hc-checks"), picks = [];
  for (const patient of group.patients) {
    const line = el("label", null, "hc-inline"), check = el("input"), room = el("input");
    check.type = "checkbox"; check.checked = true; check.setAttribute("aria-label", `${patient.name}を入居者に含める`);
    room.value = patient.room_label || ""; room.placeholder = "居室"; room.maxLength = 30; room.setAttribute("aria-label", `${patient.name}の居室`);
    line.append(check, el("span", `${patient.name}（${patient.residence || "施設・部屋の記入なし"}）`), room);
    rows.append(line); picks.push({patient, check, room});
  }
  const submit = el("button", "確認して施設と入居を登録", "button button-primary"); submit.type = "submit";
  form.append(el("h3", "同じ住所の患者"), el("p", `${group.address} の ${group.patients.length} 人。施設とは限らないため、外す患者はチェックを外してください。`, "hc-quiet"),
              name, unit, first, rows, submit);
  form.onsubmit = async event => {
    event.preventDefault();
    const residents = picks.filter(pick => pick.check.checked).map(pick => ({patient_id: pick.patient.patient_id, room_label: pick.room.value}));
    if (!residents.length) return;
    try {await hcPost("facility.import", {values: {facility: {name: name.value, address: group.address},
                                                   unit_name: unit.value, started_on: first.value, residents}});
         await showFacilities();}
    catch (error) {
      // A refusal about one patient (since placed or no longer in use) names that patient.
      const named = picks.find(pick => (error.fields || []).includes(`residents.${pick.patient.patient_id}`));
      fail(named ? Object.assign(new Error(`${named.patient.name}: ${error.code === "invalid_fields" ? "利用中ではなくなりました。チェックを外してください。" : error.message}`), {code: error.code}) : error);
    }
  };
  box.append(form);
  return box;
}

// The facility-kind choices come from api/hc/meta. The free text is the detail of "other" and the
// designated-facility answer belongs to the two housing kinds only; the wiring hides and clears both elsewhere.
function facilitySpec() {
  return [["name", "施設名（必須）"],
          ["kind_code", "種別", "select", {"": "（未登録）", ...hc.meta.facility_kinds}],
          ["kind", "種別の内容（その他のときだけ）"],
          ["specified", "特定施設の指定", "select", {"": "（未回答）", ...hc.meta.specified_labels}],
          ["postal_code", "郵便番号"], ["address", "住所"], ["visit_cycle", "訪問周期"], ["note", "メモ", "textarea"]];
}
function wireFacilityKind(form) {
  const code = form.querySelector('[name="kind_code"]'), text = form.querySelector('[name="kind"]'), answer = form.querySelector('[name="specified"]');
  if (!code || !text || !answer) return;
  const apply = () => {
    const other = code.value === "other", housing = (hc.meta.specified_kinds || []).includes(code.value);
    text.closest(".hc-field").hidden = !other; if (!other) text.value = "";
    answer.closest(".hc-field").hidden = !housing; if (!housing) answer.value = "";
  };
  code.addEventListener("change", apply); apply();
}
const FACILITY_FORM = facilitySpec;
const CONTACT_FORM = [["role", "役割（必須）"], ["name", "連絡先名"], ["phone", "電話番号（必須）", "tel"], ["time_band", "時間帯"],
  ["note", "メモ"], ["active", "この連絡先を使う（外すと一覧から消えます）", "checkbox", true]];
// One write from the facility screen: success redraws the screen, a refusal shows its message.
async function facilityWrite(op, body) {
  try {await hcPost(op, body);} catch (error) {fail(error); return;}
  await refreshAfterWrite(showFacilities);
}
// A facility with its units, contacts, dated room placements and the round form that uses them.
function facilityCard(facility, patients) {
  const box = el("article", null, "card facility-card");
  const unitName = new Map(facility.units.map(unit => [unit.unit_id, unit.name])), activeUnits = facility.units.filter(unit => unit.active);
  const today = siteToday(), name = residentNamer(facility.residencies);
  box.append(el("h3", facility.active ? facility.name : `${facility.name}（利用終了）`),
             el("p", `現在の入居者 ${facility.residents} 件${facility.absent ? `（うち入院・外泊・休止中 ${facility.absent} 件）` : ""}`, "hc-quiet"));
  const away = facility.residencies.filter(stay => stay.absence_kind && stay.started_on <= today);
  if (away.length) box.append(el("p", `今日不在: ${away.map(stay => `${name(stay)}（${absentLabel(stay.absence_kind)}）`).join("、")}`, "visit-caution"));
  const kindText = facility.kind_code === "other" ? (facility.kind ? `その他（${facility.kind}）` : "その他")
    : hc.meta.facility_kinds?.[facility.kind_code] || "";
  const specifiedText = facility.specified ? `特定施設の指定: ${hc.meta.specified_labels?.[facility.specified] || facility.specified}` : "";
  const details = [kindText, specifiedText, facility.postal_code, facility.address, facility.visit_cycle].filter(Boolean).join("・");
  if (details) box.append(el("p", details, "hc-quiet"));
  if (facility.note) box.append(el("p", facility.note, "hc-note"));
  const edit = el("details", null, "facility-edit"), ending = el("button", facility.active ? "施設の利用を終える" : "施設の利用を再開する", "text-button");
  ending.type = "button";
  ending.onclick = () => {
    if (facility.active && !globalThis.confirm("この施設を利用終了にします。入居者がいる間は終了できません。")) return;
    facilityWrite("facility.update", {id: facility.facility_id, values: {active: facility.active ? 0 : 1}, expected_version: facility.version});
  };
  const editForm = recordForm("facility", FACILITY_FORM(), facility, () => showFacilities());
  wireFacilityKind(editForm);
  edit.append(el("summary", "施設の情報を編集"), editForm, ending);
  box.append(edit);
  if (!facility.active) return box;
  box.append(unitList(facility));
  for (const contact of facility.contacts || []) {
    const item = el("details", null, "facility-contact");
    item.append(el("summary", `連絡先: ${[contact.role, contact.name, contact.phone, contact.time_band].filter(Boolean).join("・")}`),
                recordForm("facility-contact", CONTACT_FORM, contact, () => showFacilities(), {idField: "contact_id"}));
    box.append(item);
  }
  for (const stay of facility.residencies) {
    const row = el("form", null, "hc-inline");
    const when = `${dayLabel(stay.started_on)}${stay.started_on > today ? " から入居予定" : " から"}`
      + (stay.ended_on ? `・${dayLabel(stay.ended_on)} まで` : "");
    row.append(el("span", name(stay)), el("span", [unitName.get(stay.unit_id), stay.room_label, when].filter(Boolean).join("・"), "hc-quiet"));
    if (stay.absence_kind) row.append(el("span", absentLabel(stay.absence_kind), "visit-caution"));
    if (!stay.ended_on) {
      const unitEdit = pickList([["", "ユニットなし"], ...facility.units.filter(unit => unit.active || unit.unit_id === stay.unit_id).map(unit => [unit.unit_id, unit.name])]);
      unitEdit.value = stay.unit_id == null ? "" : String(stay.unit_id); unitEdit.setAttribute("aria-label", "ユニット");
      const roomEdit = el("input"); roomEdit.value = stay.room_label || ""; roomEdit.placeholder = "居室"; roomEdit.maxLength = 30; roomEdit.setAttribute("aria-label", "居室");
      const orderEdit = el("input"); orderEdit.type = "number"; orderEdit.min = "1"; orderEdit.max = "9999"; orderEdit.value = stay.round_order || ""; orderEdit.placeholder = "巡回順"; orderEdit.setAttribute("aria-label", "巡回順");
      const save = el("button", "入居を保存", "text-button"); save.type = "button";
      save.onclick = () => facilityWrite("residency.update", {id: stay.residency_id, expected_version: stay.version, values: {
        unit_id: unitEdit.value ? Number(unitEdit.value) : null, room_label: roomEdit.value, round_order: orderEdit.value ? Number(orderEdit.value) : null}});
      const last = el("input"); last.type = "date"; last.value = today; last.required = true; last.setAttribute("aria-label", "入居の最終日");
      const leave = el("button", "退去を記録"); leave.type = "submit";
      row.append(unitEdit, roomEdit, orderEdit, save, last, leave);
      row.onsubmit = event => {
        event.preventDefault();
        facilityWrite("residency.end", {id: stay.residency_id, ended_on: last.value, expected_version: stay.version});
      };
    }
    box.append(row);
  }
  const moveIn = el("form", null, "hc-inline");
  const who = pickList([["", "入居する患者"], ...patients.map(row => [row.patient_id, row.name])]); who.required = true;
  const unit = pickList([["", "ユニットなし"], ...activeUnits.map(row => [row.unit_id, row.name])]);
  const first = el("input"); first.type = "date"; first.value = today; first.required = true; first.setAttribute("aria-label", "入居の開始日");
  const room = el("input"); room.placeholder = "居室"; room.maxLength = 30; room.setAttribute("aria-label", "居室");
  const order = el("input"); order.type = "number"; order.min = "1"; order.max = "9999"; order.placeholder = "巡回順"; order.setAttribute("aria-label", "巡回順");
  const moveInSubmit = el("button", "入居を登録"); moveInSubmit.type = "submit";
  moveIn.append(who, unit, first, room, order, moveInSubmit);
  moveIn.onsubmit = event => {
    event.preventDefault();
    const values = {patient_id: Number(who.value), facility_id: facility.facility_id, started_on: first.value,
                    room_label: room.value, round_order: order.value ? Number(order.value) : null};
    if (unit.value) values.unit_id = Number(unit.value);
    facilityWrite("residency.start", {values});
  };
  const contactForm = el("form", null, "hc-inline");
  const contactFields = Object.fromEntries([["name", "連絡先名"], ["role", "役割"], ["phone", "電話番号"], ["time_band", "時間帯"]].map(([key, label]) => {
    const input = el("input"); input.placeholder = label; input.setAttribute("aria-label", label); input.name = key; input.maxLength = key === "phone" ? 20 : 60;
    return [key, input];
  }));
  contactFields.role.required = true; contactFields.phone.required = true;
  const contactSubmit = el("button", "連絡先を登録"); contactSubmit.type = "submit";
  contactForm.append(contactFields.role, contactFields.name, contactFields.phone, contactFields.time_band, contactSubmit);
  contactForm.onsubmit = event => {
    event.preventDefault();
    const values = {facility_id: facility.facility_id};
    for (const input of Object.values(contactFields)) values[input.name] = input.value;
    facilityWrite("facility-contact.create", {values});
  };
  box.append(moveIn, contactForm, roundForm(facility));
  return box;
}
// The facility's units in display order: rename, reorder, end or reopen each; a new one is added below.
function unitList(facility) {
  const box = el("div", null, "facility-units");
  box.append(el("h4", "ユニット・棟・フロア"));
  for (const row of facility.units) {
    const form = el("form", null, "hc-inline");
    const name = el("input"); name.value = row.name; name.maxLength = 100; name.required = true; name.setAttribute("aria-label", "ユニット名");
    const order = el("input"); order.type = "number"; order.min = "1"; order.max = "9999"; order.value = row.sort_order || ""; order.placeholder = "表示順"; order.setAttribute("aria-label", "ユニットの表示順");
    const save = el("button", "ユニットを保存", "text-button"); save.type = "submit";
    const toggle = el("button", row.active ? "ユニットを終える" : "ユニットを再開する", "text-button"); toggle.type = "button";
    toggle.onclick = () => facilityWrite("unit.update", {id: row.unit_id, values: {active: row.active ? 0 : 1}});
    form.append(name, order, save, toggle);
    if (!row.active) form.append(el("span", "利用終了", "hc-quiet"));
    form.onsubmit = event => {
      event.preventDefault();
      facilityWrite("unit.update", {id: row.unit_id, values: {name: name.value, sort_order: order.value ? Number(order.value) : null}});
    };
    box.append(form);
  }
  const unitForm = el("form", null, "hc-inline");
  const newUnit = el("input"); newUnit.placeholder = "ユニット・棟・フロア名"; newUnit.maxLength = 100; newUnit.setAttribute("aria-label", "新しいユニット名");
  const unitOrder = el("input"); unitOrder.type = "number"; unitOrder.min = "1"; unitOrder.max = "9999"; unitOrder.placeholder = "表示順"; unitOrder.setAttribute("aria-label", "ユニットの表示順");
  const unitSubmit = el("button", "ユニットを登録"); unitSubmit.type = "submit";
  unitForm.append(newUnit, unitOrder, unitSubmit);
  unitForm.onsubmit = event => {
    event.preventDefault();
    facilityWrite("facility-unit.create", {values: {facility_id: facility.facility_id, name: newUnit.value,
                                                    sort_order: unitOrder.value ? Number(unitOrder.value) : null}});
  };
  box.append(unitForm);
  return box;
}

// The residents shown are those of the chosen unit on the chosen date, re-read whenever either changes;
// residents absent that day start unchecked and carry the absence kind.
function roundForm(facility) {
  const units = facility.units.filter(row => row.active);
  if (!units.length) return el("p", "ユニットを登録すると、その日に訪問診療するユニットごとの巡回を作れます。", "hc-quiet");
  const form = el("form", null, "hc-form round-form"), grid = el("div", null, "hc-inline"), message = el("p", null, "state-note");
  const date = el("input"); date.type = "date"; date.value = siteToday(); date.required = true; date.setAttribute("aria-label", "巡回日");
  const time = el("input"); time.type = "time"; time.setAttribute("aria-label", "開始時刻");
  const unit = pickList(units.map(row => [row.unit_id, row.name])); unit.value = String(units[0].unit_id); unit.required = true; unit.setAttribute("aria-label", "巡回するユニット");
  const staff = field(["staff", "担当", "staff"], null, `round-${facility.facility_id}`).querySelector("select"); staff.setAttribute("aria-label", "担当");
  const kindChoices = Object.fromEntries(Object.entries(hc.meta.visit_kinds || {}).map(([key, label]) => [key, label]));
  const kind = field(["kind", "訪問種別", "select", kindChoices], Object.keys(kindChoices)[0], `round-${facility.facility_id}`).querySelector("select"); kind.setAttribute("aria-label", "訪問種別");
  const note = el("input"); note.placeholder = "巡回メモ"; note.maxLength = 500; note.setAttribute("aria-label", "巡回メモ");
  grid.append(unit, date, time, staff, kind, note);
  const choices = el("div", null, "hc-checks round-residents");
  const submit = el("button", "このユニットの巡回を登録", "button button-primary"); submit.type = "submit";
  let request = 0, names = new Map();
  const residents = async () => {
    const turn = ++request; submit.disabled = true; names = new Map();
    if (!date.value) {choices.replaceChildren(el("p", "巡回日を選んでください。", "hc-quiet")); return;}
    choices.replaceChildren(el("p", "入居者を読込中…", "hc-quiet"));
    let data;
    try {data = await api("hc/round-candidates", {facility: facility.facility_id, unit: unit.value, date: date.value});}
    catch {if (turn === request) choices.replaceChildren(el("p", "この日の入居者を読み込めませんでした。ユニットか日付を選び直してください。", "state-note")); return;}
    if (turn !== request) return;
    const label = residentNamer(data.items);
    names = new Map(data.items.map(row => [row.patient_id, row.name]));
    choices.replaceChildren(...(data.items.length ? data.items.map(row => {
      // Absent residents and those whose service is suspended or ended start unticked, as the default round leaves them out.
      const inactive = row.patient_status && row.patient_status !== "active";
      const item = el("label"), check = el("input"); check.type = "checkbox"; check.value = String(row.patient_id); check.checked = !row.absence_kind && !inactive;
      item.append(check, el("span", [label(row), row.room_label].filter(Boolean).join("・")));
      if (row.absence_kind) item.append(el("span", absentLabel(row.absence_kind), "visit-caution"));
      if (inactive) item.append(el("span", `利用${PATIENT_STATUS[row.patient_status] || row.patient_status}`, "visit-caution"));
      return item;
    }) : [el("p", "この日にこのユニットに入居している人はいません。", "hc-quiet")]));
    submit.disabled = !data.items.length;
  };
  unit.addEventListener("change", residents); date.addEventListener("change", residents);
  form.append(el("h4", "ユニットごとの訪問診療"), grid, choices, submit, message);
  form.onsubmit = async event => {
    event.preventDefault(); message.replaceChildren();
    const patientIds = [...choices.querySelectorAll("input")].filter(input => input.checked).map(input => Number(input.value));
    if (!patientIds.length) {message.textContent = "巡回に含める入居者を選んでください。"; return;}
    const values = {facility_id: facility.facility_id, unit_id: Number(unit.value), round_date: date.value,
                    start_time: time.value || null, staff_id: staff.value ? Number(staff.value) : null,
                    kind: kind.value, note: note.value, patient_ids: patientIds};
    let data;
    try {data = await hcPost("round.create", {values}, {quiet: true});}
    catch (error) {
      if (error.code === "outcome_unknown") saveFailed(error, submit, message, true);
      else message.textContent = roundFailure(error, names);
      return;
    }
    const open = el("button", "この日の訪問を見る", "text-button"); open.type = "button"; open.onclick = () => showDay(values.round_date);
    message.append(el("span", `巡回を登録しました。${roundNotes(data)}`), open);
  };
  residents();
  return form;
}

hcScreens.register("patients", {label: "患者", order: 20, show: options => showPatientsScreen(options), available: () => true,
  listKind: () => hc.patientView === "register" ? "hc" : hc.patientView === "unified" ? "unified" : "mcs", usesPatientSheet: true});
hcScreens.register("facilities", {label: "施設", order: 30, show: () => showFacilities(), available: () => hc.enabled, listKind: "hc"});
hcScreens.register("visits", {label: "訪問", order: 40, show: options => showDay(options.date || hc.day || siteToday()),
  available: () => hc.enabled, listKind: "hc", usesPatientSheet: true});
hcScreens.register("office", {label: "事業所", order: 50, show: options => showOffice(options), available: () => hc.enabled,
  listKind: "hc", usesPatientSheet: true});

const LEGACY_MODE_MAP = {
  mcs: {screen: "patients", view: "mcs"}, pharmacy: {screen: "patients", view: "register"},
  day: {screen: "visits"}, staff: {screen: "office", section: "staff"}
};
function defaultScreenKey() {return hcScreens.definition("today") ? "today" : "patients";}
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
    params.set("view", hc.patientView);
    if (hc.patientView !== "mcs" && hc.patient != null) params.set("patient", String(hc.patient));
    if (hc.patientView === "register" && hc.patientSection === "links") params.set("section", "links");
    if (hc.patientView === "mcs" && state.project != null) params.set("project", String(state.project));
    if (hc.patientView === "mcs") {
      const filter = $("patient-filter")?.value || "";
      const station = $("patient-station")?.value.trim() || "";
      if (filter) params.set("filter", filter);
      if (station) params.set("station", station);
    }
  } else if (hc.mode === "visits") {
    params.set("date", hc.day || siteToday());
  } else if (hc.mode === "office") {
    params.set("section", hc.officeSection || "staff");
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
function hashScreenRequest() {
  const params = hashParams(), raw = params.get("screen") || params.get("mode");
  const legacy = raw && LEGACY_MODE_MAP[raw] ? LEGACY_MODE_MAP[raw] : null;
  const options = legacy ? {...legacy} : {};
  if (legacy) options.screen = legacy.screen;
  else if (raw) options.screen = raw;
  const view = params.get("view");
  if (["mcs", "register", "unified"].includes(view)) options.view = view;
  const patient = params.get("patient");
  if (/^\d+$/.test(patient || "")) options.patient = Number(patient);
  const id = params.get("id");
  if (/^\d+$/.test(id || "")) options.id = Number(id);
  const project = params.get("project");
  if (/^\d+$/.test(project || "")) {
    options.project = Number(project);
    if (!options.view) options.view = "mcs";
  }
  const filter = params.get("filter");
  if (["waiting", "mine", "unlinked", "summary_missing", "summary_stale"].includes(filter)) options.filter = filter;
  const station = params.get("station");
  if (station) options.station = station.slice(0, 120);
  const date = params.get("date");
  if (/^\d{4}-\d{2}-\d{2}$/.test(date || "")) options.date = date;
  const section = params.get("section");
  if (section) options.section = section;
  if (!options.screen) options.screen = params.get("project") ? "patients" : defaultScreenKey();
  return screenRequest(options.screen, options);
}
// A badge states what the number counts and never shows one that was not read: today = open follow-ups in the caller's scope.
function navBadge(key) {
  const count = hc.navCounts[key];
  if (!count) return null;
  const label = key === "today" ? `対応待ち ${count}` : `停車 ${count}`;
  const badge = el("span", ` ${label}`, "nav-badge");
  badge.setAttribute("aria-label", label);
  return badge;
}
// A button for the screen. `extra` marks a module screen: shown as its own button on wide pages, under その他 on phones.
function navButton(definition, extra = false) {
  const button = el("button", null, extra ? "nav-extra" : null);
  button.type = "button"; button.screenKey = definition.key;
  button.textContent = definition.label;
  const badge = navBadge(definition.key);
  if (badge) button.append(badge);
  button.onclick = () => setScreen(definition.key);
  return button;
}
function renderScreenNav() {
  const box = $("hc-modes");
  box.replaceChildren();
  const primaryKeys = ["today", "patients", "facilities", "visits", "office"];
  const visible = hcScreens.visible();
  const primary = primaryKeys.map(key => visible.find(definition => definition.key === key)).filter(Boolean);
  const extras = visible.filter(definition => !primary.includes(definition));
  for (const definition of primary) box.append(navButton(definition));
  // Module screens keep their own buttons on wide pages; on phones they fold into その他 so the bar keeps five places.
  for (const definition of extras) box.append(navButton(definition, true));
  if (extras.length) {
    const other = el("details", null, "nav-other"), summary = el("summary", "その他");
    const list = el("div", null, "nav-other-list");
    for (const definition of extras) list.append(navButton(definition));
    other.append(summary, list);
    box.append(other);
  }
  markMode(hc.mode);
  if (!hc.navLoaded) refreshNavBadges();
}
// The counts are read once and again after a write, not on every redraw of the bar.
function navBadgesStale() {
  if (hc.navLoaded) refreshNavBadges();
}
async function refreshNavBadges() {
  const request = ++hc.navRequest;
  const updates = {today: null, visits: null};  // a count that could not be read is no number, not the last one
  try {
    // data.counts: open follow-ups per kind, whatever the page of items holds.
    const followups = await api("followups");
    if (followups.counts && typeof followups.counts === "object") updates.today = Object.values(followups.counts).reduce((sum, count) => sum + count, 0);
  } catch {}
  if (hc.enabled) {
    try {
      const days = await api("hc/days", {from: siteToday()});
      const today = (days.days || [])[0] || {};
      updates.visits = (today.planned || 0) + (today.done || 0);
    } catch {}
  }
  if (request !== hc.navRequest) return;
  hc.navLoaded = true;
  Object.assign(hc.navCounts, updates);
  for (const button of ($("hc-modes")?.querySelectorAll("button") || [])) {
    button.querySelectorAll(".nav-badge").forEach(node => node.remove());
    const badge = navBadge(button.screenKey);
    if (badge) button.append(badge);
  }
}
function renderPatientViewSwitch() {
  const box = $("hc-patient-view");
  if (!box) return;
  box.replaceChildren();
  if (!hc.enabled || hc.mode !== "patients") {box.hidden = true; return;}
  box.hidden = false;
  for (const [view, label] of [["unified", "患者"], ["mcs", "MCS"], ["register", "患者台帳"]]) {
    const button = el("button", label); button.type = "button";
    const picked = hc.patientView === view;
    button.classList.toggle("selected", picked); button.setAttribute("aria-pressed", String(picked));
    button.onclick = () => {if (!picked) setScreen("patients", {view});};
    box.append(button);
  }
}
function placeScopeBar() {
  const bar = $("hc-scope-bar"), dock = $("scope-dock"), tools = $("hc-tools");
  if (!bar || !dock || !tools) return;
  const mobile = Boolean(globalThis.matchMedia?.("(max-width: 699px)")?.matches);
  if (mobile) {dock.append(bar); dock.hidden = !hc.enabled;}
  else {tools.append(bar); dock.hidden = true;}
}
globalThis.matchMedia?.("(max-width: 699px)")?.addEventListener?.("change", placeScopeBar);
function validScope(value) {
  return value === "all" || value === "mine" || value === "home" || /^facility:\d+$/.test(value || "") || /^unit:\d+$/.test(value || "");
}
async function loadScopeBar() {
  const select = $("hc-scope");
  const label = select.closest("label") || select.parentNode;
  if (!hc.enabled) {if (label) label.hidden = true; $("scope-outside").hidden = true; placeScopeBar(); return;}
  if (label) label.hidden = false;
  placeScopeBar();
  const startup = hashParams().get("scope");
  if (validScope(startup)) hc.scope = startup;
  let facilities = [];
  try {facilities = (await api("hc/facilities")).items || [];} catch {}
  const options = [new Option("全体", "all")];
  if (hc.user) options.push(new Option("自分の担当", "mine"));
  options.push(new Option("個人宅", "home"));
  select.replaceChildren(...options);
  for (const facility of facilities) {
    select.append(new Option(`施設: ${facility.name}`, `facility:${facility.facility_id}`));
    for (const unit of facility.units || []) if (unit.active) select.append(new Option(`ユニット: ${facility.name} ${unit.name}`, `unit:${unit.unit_id}`));
  }
  if (![...select.options].some(option => option.value === hc.scope)) hc.scope = "all";
  select.value = hc.scope;
  select.onchange = () => {hc.scope = select.value; applyScope().then(() => setScreen(hc.mode, hc.mode === "patients" ? {view: hc.patientView} : {})).catch(fail);};
  await applyScope();
}
async function applyScope() {
  if (!hc.enabled || hc.scope === "all") {hc.scopeResolved = null; $("scope-outside").hidden = true; return;}
  if (hc.scope === "mine" && hc.actor == null) {
    hc.scopeResolved = {projects: [], patients: [], unlinked: [], unlinked_mcs: [], as_of: null};
    $("scope-outside").hidden = false;
    $("scope-outside").textContent = "自分の担当を表示するには操作者を選んでください";
    return;
  }
  hc.scopeResolved = await api("hc/scope", {scope: hc.scope, actor: hc.actor ?? ""});
  $("scope-outside").hidden = false;
  $("scope-outside").textContent = "範囲外の緊急を数えています…";
  let outside = 0, cursor = null, truncated = false, failed = false;
  try {
    for (let pages = 0; pages < 20; pages += 1) {
      const params = {kinds: "urgent"};
      if (cursor) params.cursor = cursor;
      const data = await api("followups", params);
      outside += (data.items || []).filter(item => !scopeAllowsProject(item.project_id)).length;
      cursor = data.next_cursor;
      if (!cursor) break;
      if (pages === 19) truncated = true;
    }
  } catch {failed = true;}
  $("scope-outside").textContent = failed ? "範囲外の緊急は数えられませんでした"
    : outside ? `範囲外に緊急 ${outside}${truncated ? "件以上" : "件"}` : "範囲外の緊急はありません";
}
function scopeAllowsProject(project) {
  return !hc.enabled || hc.scope === "all" || !hc.scopeResolved || hc.scopeResolved.projects.includes(Number(project));
}
function scopeAllowsPatient(patient) {
  return !hc.enabled || hc.scope === "all" || !hc.scopeResolved || hc.scopeResolved.patients.includes(Number(patient));
}
function scopedRows(rows, key) {
  if (!hc.enabled || hc.scope === "all" || !hc.scopeResolved) return rows;
  return rows.filter(row => key === "project" ? scopeAllowsProject(row.project_id) : scopeAllowsPatient(row.patient_id));
}
async function showLinkReview() {
  const current = hcScreen(); markPatient(null);
  shell.heading("MCS との対応付け", "患者台帳");
  hcMain(el("p", "読込中…", "empty"));
  let data;
  try {data = await api("hc/link-candidates");} catch (error) {
    if (!current()) return;
    hcMain(el("p", "対応付けの候補を読み込めませんでした。「更新」で読み直してください。", "empty state-note"));
    return;
  }
  if (!current()) return;
  const selections = new Map();
  const rowNotes = new Map();
  const matched = new Set();
  for (const row of data.patients) for (const candidate of row.candidates) matched.add(candidate.project_id);
  const unmatchedRooms = data.rooms.filter(room => !matched.has(room.project_id));
  const {table, body} = rowTable(["台帳の患者", "MCS の候補", "確認"]);
  let candidateRows = 0;
  for (const row of data.patients) {
    if (!row.candidates.length) continue;
    candidateRows += 1;
    const state = {action: "later", project: row.candidates[0].project_id};
    selections.set(row.patient_id, state);
    const select = el("select");
    select.setAttribute("aria-label", `${row.name} と対応付ける MCS の患者`);
    for (const candidate of row.candidates) {
      const option = el("option", `${candidate.patient_name}（MCS ID ${candidate.project_id}）`);
      option.value = String(candidate.project_id); select.append(option);
    }
    select.onchange = () => {
      rowNotes.delete(`${row.patient_id}:${state.project}`);
      state.project = Number(select.value);
      rowNotes.set(`${row.patient_id}:${state.project}`, note);
    };
    const choice = el("div", null, "hc-link-choice");
    for (const [action, label] of [["link", "結ぶ"], ["reject", "結ばない"], ["later", "後で"]]) {
      const pick = el("button", label, "chip chip-filter"); pick.type = "button"; pick.setAttribute("aria-pressed", String(action === state.action));
      pick.onclick = () => {
        state.action = action;
        for (const other of choice.children) other.setAttribute("aria-pressed", String(other === pick));
      };
      choice.append(pick);
    }
    const note = el("p", null, "state-note hc-link-result");
    note.hidden = true;
    rowNotes.set(`${row.patient_id}:${state.project}`, note);
    const patientCell = el("span"); patientCell.append(el("b", row.name));
    patientCell.append(el("small", [`台帳ID ${row.patient_id}`, row.kana, row.birth_date && `${row.birth_date}生`].filter(Boolean).join(" · ")));
    // The table helper only accepts strings; build this row directly to keep the select and buttons interactive.
    const tr = el("tr"), nameTd = el("td", null, "hc-key"), candidateTd = el("td"), choiceTd = el("td");
    nameTd.append(patientCell); candidateTd.append(select); choiceTd.append(choice, note);
    tr.append(nameTd, candidateTd, choiceTd); body.append(tr);
  }
  if (!candidateRows) body.append(emptyRow("氏名が一致する対応付けしていない候補はありません。", 3));
  const reason = el("input"); reason.placeholder = "確認の理由（例: 導入時の名簿確認）"; reason.maxLength = 200;
  reason.setAttribute("aria-label", "対応付けの理由");
  const summary = el("p", null, "hc-quiet"), message = el("p", null, "state-note");
  const confirm = el("button", "選んだ行を対応付ける", "button button-primary"); confirm.type = "button";
  // One send at a time, and none after a result (or a lost answer) is shown: a resend would report the
  // rows it already linked as failures.
  let sending = false, settled = false;
  const redrawSummary = () => {
    const count = [...selections.values()].filter(row => row.action === "link").length;
    const rejected = [...selections.values()].filter(row => row.action === "reject").length;
    summary.textContent = `結ぶ ${count} 件・結ばない ${rejected} 件・後で ${selections.size - count - rejected} 件。結ばないはこの画面を離れると覚えていません。`;
    confirm.disabled = sending || settled || !count || hc.actor == null;
  };
  table.addEventListener("click", redrawSummary);
  redrawSummary();
  confirm.onclick = async () => {
    const rows = [...selections.entries()].filter(([, row]) => row.action === "link")
      .map(([patient, row]) => ({patient, project: row.project}));
    message.textContent = "";
    if (rows.length > 200) {
      message.textContent = "一度に確定できるのは200件までです。200件以内に分けて確定してください。";
      return;
    }
    sending = true; confirm.disabled = true;
    try {
      const result = await hcPost("link.bulk", {rows, reason: reason.value});
      settled = true;
      const failed = result.results.filter(row => !row.ok);
      for (const row of result.results) {
        const note = rowNotes.get(`${row.patient}:${row.project}`);
        if (note) {note.hidden = false; note.textContent = row.ok ? "対応付けました。" : `対応付けできませんでした: ${HC_ERRORS[row.error] || "読み直して確認してください。"}`;}
      }
      for (const control of table.querySelectorAll("button,select")) control.disabled = true;
      reason.disabled = true;
      message.textContent = failed.length
        ? `${result.linked} 件を対応付けました。${failed.length} 件は失敗しました。成功した行はそのまま残ります。`
        : `${result.linked} 件を対応付けました。`;
      try {await loadHcPatients();} catch {message.textContent += " 患者一覧は読み直せませんでした。";}
    } catch (error) {
      const unsure = error.code === "outcome_unknown";
      settled ||= unsure;
      message.textContent = unsure ? "対応付けできたか確認できませんでした。「更新」で候補を読み直して確かめてください。" : error.message;
    } finally {
      sending = false; redrawSummary();
    }
  };
  const form = el("div", null, "hc-link-confirm");
  form.append(reason, confirm);
  const pieces = [
    el("p", "氏名が一致する候補だけを並べています。自動では対応付けません。施設のグループはここに出ません。", "hc-quiet"),
    table, form, summary, message];
  if (unmatchedRooms.length) {
    const names = unmatchedRooms.slice(0, 20).map(room => `${room.patient_name || "名前未取得"}（MCS ID ${room.project_id}）`).join("、");
    pieces.push(el("p", `候補が見つからない MCS の患者: ${names}${unmatchedRooms.length > 20 ? ` ほか ${unmatchedRooms.length - 20} 件` : ""}`, "hc-quiet"));
  }
  hcMain(card("MCS との対応付け候補", pieces, {wide: true}));
}
function unlinkedPatientsCard() {
  const body = el("div");
  const box = card("MCS に参加していない患者", [body]);
  body.append(el("p", "読込中…", "empty"));
  api("hc/patients", {link: "unlinked"}).then(data => {
    const rows = scopedRows(data.items || [], "patient");
    body.replaceChildren();
    if (!rows.length) {
      body.append(el("p", "MCS と対応付いていない患者はいません。", "empty"));
      return;
    }
    const list = el("div", null, "hc-card-list");
    for (const patient of rows.slice(0, 20)) {
      const row = itemRow({...patient, patient_name: patient.name}, {
        badges: [chip("MCS なし", "warn")], meta: patient.kana || "",
        onOpen: () => openPatient(patient.patient_id)
      });
      list.append(row);
    }
    body.append(list);
    if (rows.length > 20) body.append(el("p", `ほか ${rows.length - 20} 件は患者一覧で確認してください。`, "hc-quiet"));
  }).catch(() => body.replaceChildren(el("p", "MCS に参加していない患者を読み込めませんでした。", "state-note")));
  return box;
}
async function showPatientBoard() {
  shell.heading("患者", "直近7日の変化");
  const host = el("div", null, "hc-page");
  hcMain(host);
  host.append(el("p", "患者ボードを読込中…", "empty"));
  let data;
  try {data = await api("board");}
  catch (error) {host.replaceChildren(el("p", error.message || "患者ボードを読み込めませんでした。", "empty")); return;}
  host.replaceChildren();
  if (data.computed === false) {
    host.append(el("p", "日ごとの変化はまだ集計されていません。次の更新の後に表示されます。", "empty"));
    return;
  }
  const table = el("table", null, "patient-board"), head = el("thead"), headRow = el("tr");
  headRow.append(el("th", "患者"));
  for (const day of data.days || []) headRow.append(el("th", day.slice(5).replace("-", "/")));
  head.append(headRow); table.append(head);
  const body = el("tbody");
  for (const patient of data.items || []) {
    const row = el("tr", null, patient.days.every(day => !day.marks.length) ? "board-quiet" : null);
    const name = el("th"), button = el("button", patient.patient_name || `患者ID ${patient.project_id}`, "text-button");
    button.onclick = () => openLinkedPatient(patient.project_id);
    name.append(button);
    if (patient.status) name.append(el("div", patient.status, "board-status"));
    row.append(name);
    for (const day of patient.days || []) {
      const cell = el("td");
      if (day.state === "incomplete") cell.append(el("span", "？", "board-missing"));
      if (day.state === "unverified") cell.append(el("span", "未", "board-missing"));
      for (const mark of day.marks || []) {
        const chipNode = el("button", `${mark.label}${mark.count > 1 ? mark.count : ""}`, `board-mark board-${mark.kind}`);
        chipNode.type = "button";
        const ref = (mark.refs || []).find(item => item.message_id);
        if (ref) chipNode.onclick = () => openLinkedMessage(patient.project_id, ref.message_id);
        else chipNode.disabled = true;
        cell.append(chipNode);
      }
      const first = (day.marks || []).flatMap(mark => mark.refs || []).find(item => item.message_id);
      if (first) {
        cell.tabIndex = 0;
        cell.classList.add("board-cell-linked");
        const open = () => openLinkedMessage(patient.project_id, first.message_id);
        cell.onclick = event => {if (event.target === cell) open();};
        cell.onkeydown = event => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault(); open();
          }
        };
      }
      row.append(cell);
    }
    body.append(row);
  }
  table.append(body);
  host.append(table, el("p", "印: 宛=宛先の確認 シ=シグナル 緊=緊急 依=期限のある作業 薬=処方 入=入院 退=退院 移=移動 倒=転倒 返=反応待ち 訪=訪問予定。? は流入を数えられていない患者、未 はその日までを確かめられない過去の日です。", "hc-quiet"));
}


async function showPatientsScreen(options = {}) {
  if (hc.patientView === "unified") {
    if (options.patient != null) return showHcPatient(options.patient);
    shell.heading("患者", "一覧から患者を選ぶか、登録してください");
    const add = el("button", "＋ 患者を登録", "button button-primary"); add.type = "button"; add.onclick = () => showHcPatient(null);
    const bulk = el("button", "MCS との対応付けをまとめて確認", "button"); bulk.type = "button"; bulk.onclick = () => setScreen("patients", {view: "register", section: "links"});
    const open = el("button", "患者の一覧を開く", "button hc-phone-only"); open.type = "button"; open.onclick = () => shell.openList(true);
    const hint = el("div", null, "hc-start"); hint.append(el("p", "MCS の患者と台帳の患者は1つの一覧です。片方だけの患者には印が付きます。", "hc-quiet"), open, add, bulk);
    hcMain(hint);
    return;
  }
  if (hc.patientView === "mcs") {
    shell.heading("患者を選んでください");
    ++state.contextRequest; ++state.mainRequest; $("patient-context").replaceChildren(); $("older").hidden = true;
    $("timeline").replaceChildren(); $("panel-view").replaceChildren();
    $("timeline-status").textContent = "患者を選ぶと投稿を表示します。";
    $("panel-view").hidden = !state.panel; $("timeline").hidden = false; $("timeline-status").hidden = false;
    if (!options.project) return showPatientBoard();
    return;
  }
  if (options.newPatient) return showHcPatient(null);
  if (options.section === "links") return showLinkReview();
  const wanted = options.patient ?? hc.patient;
  if (wanted != null) return showHcPatient(wanted);
  shell.heading("患者台帳", "一覧から患者を選ぶか、登録してください");
  const add = el("button", "＋ 患者を登録", "button button-primary"); add.type = "button"; add.onclick = () => showHcPatient(null);
  const bulk = el("button", "MCS との対応付けをまとめて確認", "button"); bulk.type = "button"; bulk.onclick = () => setScreen("patients", {view: "register", section: "links"});
  const open = el("button", "患者の一覧を開く", "button hc-phone-only"); open.type = "button"; open.onclick = () => shell.openList(true);
  const hint = el("div", null, "hc-start"); hint.append(el("p", "患者の一覧から選ぶと、訪問時の情報を表示します。", "hc-quiet"), open, add, bulk);
  hcMain(hint, unlinkedPatientsCard());
}
function setScreen(key, options = {}) {
  const resolved = screenRequest(key, options);
  key = resolved.screen; options = resolved.options;
  const definition = resolved.definition || hcScreens.definition(key);
  if (hc.mode !== key) hc.notice = null;  // a saved write's note belongs to the screen that saved it
  hc.mode = key;
  if (key === "patients") {
    hc.patientView = ["register", "mcs", "unified"].includes(options.view) ? options.view : hc.patientView;
    hc.patientSection = options.section === "links" && hc.patientView === "register" ? "links" : null;
    if (hc.patientView !== "mcs" && options.patient != null) hc.patient = options.patient;
    if (hc.patientView === "mcs") {
      if ("filter" in options && $("patient-filter")) $("patient-filter").value = options.filter || "";
      if ("station" in options && $("patient-station")) $("patient-station").value = options.station || "";
      const mine = [...($("patient-filter")?.options || [])].find(option => option.value === "mine");
      if (mine) mine.hidden = !hc.user;
    }
  }
  if (key.includes(".") && options.id != null) hc.patient = options.id;
  if (key === "visits") hc.day = options.date || hc.day || siteToday();
  ++state.patientRequest; ++hc.request; hcScreen(); state.project = null; closeDetail();
  const view = key === "patients" ? hc.patientView : "";
  shell.setMode(key, view);
  const kind = definition ? screenListKind(definition) : "none";
  const project = key === "patients" && hc.patientView === "mcs" ? options.project ?? state.lastProject : undefined;
  document.body.dataset.listKind = kind;
  document.body.dataset.patientSheet = definition?.usesPatientSheet ? "true" : "false";
  renderScreenNav(); renderPatientViewSwitch(); writeScreenHash({project});
  let listed = Promise.resolve();
  if (kind === "mcs") listed = loadPatients(false, options.listOptions);
  else if (kind === "hc") listed = loadHcPatients().catch(fail);
  else if (kind === "unified") listed = loadUnifiedPatients().catch(fail);
  const shown = definition.show(options);
  return Promise.all([listed, shown]);
}
// Compatibility for the one-release-old mode names used inside existing cards and tests.
function setMode(mode, listOptions) {
  const legacy = LEGACY_MODE_MAP[mode] || {screen: mode};
  return setScreen(legacy.screen, {...legacy, listOptions});
}
async function restoreScreenFromHash() {
  const params = hashParams(), item = params.get("item");
  if (/^[0-9a-f]{32}$/.test(item || "")) {
    try {
      const target = await api("item", {item});
      await setScreen("patients", {view: "mcs", project: target.project_id});
      return openLinkedMessage(target.project_id, target.message_id);
    } catch (error) {
      fail(error);
      return setScreen(defaultScreenKey());
    }
  }
  const request = hashScreenRequest();
  return setScreen(request.screen, request.options);
}
async function openMcs(projectId) {
  // The way back from a visit sheet always opens the timeline, not whichever view was last chosen.
  $("patient-search").value = ""; state.panel = "";
  state.openPatient = null; state.patients = [];
  $("patients").replaceChildren(el("p", "患者一覧を読み込んでいます。", "empty"));
  $("patient-count").textContent = "";
  // Refresh the unfiltered sidebar without opening the first or remembered patient.
  const loading = setScreen("patients", {view: "mcs", listOptions: {deferSelection: true}});
  const request = state.patientRequest;
  const current = () => request === state.patientRequest && state.project === null;
  await loading;
  if (!current()) return;
  let cursor = null, patient = null;
  do {
    const query = {q: String(projectId)};
    if (cursor) query.cursor = cursor;
    let data;
    try {data = await api("patients", query);}
    catch (error) {
      if (!current()) return;
      patientList(); throw error;
    }
    if (!current()) return;
    patient = data.items.find(row => row.project_id === projectId) || patient;
    cursor = data.next_cursor;
  } while (!patient && cursor);
  if (patient) {
    selectPatient(patient);
    return;
  }
  state.project = null; state.openPatient = null;
  // The address names the patient asked for, so 更新 asks again instead of opening the previous one.
  writeScreenHash({project: projectId});
  shell.heading("患者が見つかりません", `ID ${projectId}`);
  $("timeline-status").textContent = "指定された患者は閲覧範囲に見つかりませんでした。";
  $("timeline-status").hidden = false;
  patientList();
}
// Opening a patient from elsewhere (the day board, the MCS heading) moves to the register with that patient selected.
function openPatient(patientId) {
  return setScreen("patients", {view: "register", patient: patientId});
}
// The selected screen is shown by style and exposed to assistive technology.
function markMode(mode) {
  for (const button of ($("hc-modes")?.children || [])) {
    const picked = button.screenKey === mode;
    button.classList.toggle("selected", picked); button.setAttribute("aria-pressed", String(picked));
  }
}
async function showLinkedPharmacyPatient(projectId) {
  if (!hc.enabled) return;
  // Only the latest selection draws its chip, even when the same patient is selected twice in a row.
  const request = ++hc.linkRequest;
  try {
    const data = await api("hc/linked", {project: projectId});
    const patients = data.patients || (data.patient ? [data.patient] : []);
    if (request !== hc.linkRequest || !patients.length || state.project !== projectId) return;
    $("patient-chips").querySelectorAll(".hc-linked").forEach(node => node.remove());
    if (data.kind === "facility_group") {
      // One chip for the whole group, however many residents share the room.
      const chip = el("span", groupLabel(patients.length), "chip chip-info hc-linked");
      chip.title = "この MCS の部屋は施設グループで、台帳の入居者と共有しています";
      $("patient-chips").append(chip);
      return;
    }
    for (const patient of patients) {
      const link = el("button", `台帳: ${patient.name}`, "chip chip-info hc-linked"); link.type = "button";
      link.title = "患者台帳で開く"; link.onclick = () => openPatient(patient.patient_id);
      $("patient-chips").append(link);
    }
  } catch (error) {if (request === hc.linkRequest) fail(error);}
}
async function initHomecare() {
  try {
    const session = await api("session");
    hc.csrf = session.csrf; hc.enabled = session.homecare; hc.routes = session.routes; hc.resident = session.resident; hc.user = session.user; hc.login = session.login;
    hc.stamps = session.stamps; hc.vocabulary = session.vocabulary || {}; hc.summary = session.summary;
    if (!hc.enabled) {
      // Without the home-care ledger only the MCS patient list exists (the unified list would ask the ledger for people).
      hc.patientView = "mcs";
      // The switch then carries only 患者 and まとめ配信, and only when まとめ配信 is on.
      if (!hc.summary) return;
      $("hc-actor").closest("label").hidden = true; $("hc-tools").hidden = false; renderScreenNav();
      if (hashScreenRequest().screen === "summary") setScreen("summary").catch(fail);
      return;
    }
    // The toolbar appears only once the modules and staff it relies on have loaded.
    hc.meta = await api("hc/meta");
    await loadStaff();
    await loadScopeBar();
    $("hc-tools").hidden = false; renderScreenNav(); renderPatientViewSwitch();
    $("hc-actor").onchange = () => {
      hc.actor = $("hc-actor").value ? Number($("hc-actor").value) : null;
      if (hc.mode === "office") showOffice();
      if (hc.scope !== "all") applyScope().then(() => setScreen(hc.mode, hc.mode === "patients" ? {view: hc.patientView} : {})).catch(fail);
    };
    state.onSelect = showLinkedPharmacyPatient;
    state.onSearch = () => (hc.mode === "patients" && hc.patientView === "mcs" ? loadPatients() : hc.patientView === "unified" ? loadUnifiedPatients().catch(fail) : loadHcPatients().catch(fail));
    const startupHash = startupHashParams();
    if (!hc.staff.length && !startupHash.get("screen") && !startupHash.get("mode") && !startupHash.get("project") && !startupHash.get("item")) setScreen("office", {section: "staff"});
    else restoreScreenFromHash().catch(fail);
  } catch (error) {fail(error);}
}
// Deferred screen scripts (pharmacy.js, summary.js) register after this one, and the session request
// can answer in between: start once every screen is registered.
document.addEventListener("DOMContentLoaded", () => initHomecare());
