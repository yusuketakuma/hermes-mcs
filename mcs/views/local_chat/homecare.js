"use strict";
// Home-care core screens (staff, patient register, visit day board, MCS links). Shares $, el, api, fail, state and the UI kit with app.js.
// Occupation modules add their own sections; the core only reads their declared qualifications, roles and visit kinds from api/hc/meta.
const hc = {enabled: false, notice: null, page: null, printSheet: null, routes: false, csrf: "", actor: null, resident: false, user: null, meta: {qualifications: {}, roles: {}, visit_kinds: {}}, staff: [], identityCandidates: [], patients: [], patient: null, day: null, mode: "patients", patientView: "mcs", patientSection: null, request: 0, view: 0, linkRequest: 0, scope: "all", scopeResolved: null,
  // Occupation modules register their own register section and visit-sheet card here (see pharmacy.js).
  modules: {}};
const VISIT_STATUS = {planned: "予定", done: "実施", cancelled: "中止"};
// Enter in a select chooses from that control; it must not accidentally submit the long form around it.
document.addEventListener("keydown", event => {
  if (event.key === "Enter" && event.target instanceof HTMLSelectElement && event.target.form) event.preventDefault();
});
const CONTACTS = {patient: "本人", keyperson: "キーパーソン", facility: "施設", other: "その他"};
const PATIENT_STATUS = {active: "利用中", suspended: "休止", ended: "終了"};
const visitForm = () => [["visit_date", "訪問日（必須）", "date"], ["start_time", "開始時刻", "time"],
  ["kind", "種類", "select", hc.meta.visit_kinds], ["staff_id", "訪問する職員", "staff"],
  ["status", "状態", "select", VISIT_STATUS], ["note", "記録・申し送り", "textarea"]];
// The patient form is grouped by meaning; the flat spec is what is read back and sent.
const PATIENT_GROUPS = [
  ["本人", [["name", "氏名（必須）"], ["kana", "フリガナ"], ["birth_date", "生年月日", "date"]]],
  ["連絡先", [["phone", "本人電話", "tel"], ["preferred_contact", "優先連絡先", "select", CONTACTS],
    ["contact_phone", "優先連絡先の電話（施設・その他）", "tel"], ["keyperson_name", "キーパーソン氏名"], ["keyperson_relation", "続柄"],
    ["keyperson_phone", "キーパーソン電話", "tel"], ["contact_note", "連絡しやすい時間など"]]],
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
  not_qualified: "この役割に必要な資格を持つ在籍中の職員を選んでください。", role_not_allowed: "この役割は今は使えません。", still_assigned: "担当を持っています。先に担当を交代するか外してください。", team_changed: "ほかの人が先に担当を変えました。最新のケアチームを読み直しました。",
  visit_not_qualified: "この種類の訪問を「実施」にできるのは、必要な資格を持つ職員だけです。記録する人と訪問した職員を確かめてください。",
  event_crosses_midnight: "日付をまたぐ予定は1件では登録できません。その日の23:59までの予定と、翌日の00:00からの予定の2件に分けて登録してください。",
  actor_required: "操作者を選んでください。", invalid_fields: "入力を確認してください。", not_found: "記録が見つかりません。",
  project_not_allowed: "この MCS の患者は閲覧範囲の外です。",
  bad_request: "この操作は受け付けられませんでした。画面を読み直してから、もう一度やり直してください。", bad_scope: "この範囲は選べません。",
  already_resident: "この患者はその日にほかの入居が続いています。先に退去を記録してください。",
  already_absent: "この期間に重なる入院・外泊・休止が、すでに登録されています。",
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
  output_unknown: "この帳票・形式・項目の組は出力できません。", output_unencodable: "選んだ文字コードでは表せない字があります。UTF-8を選ぶか、字を確かめてください。"};
// A write whose outcome csrfPost cannot know is outcome_unknown: it may have been stored.
async function hcPost(op, body, {quiet = false} = {}) {
  const {ok, unknown, data} = await csrfPost(`api/hc/${op}`, {...body, actor: hc.actor}, hc.csrf);
  if (unknown) throw Object.assign(new Error("サーバーの応答を確かめられず、結果を確認できませんでした。画面を読み直して確かめてください。"), {code: "outcome_unknown", fields: []});
  if (!ok) {const error = new Error(HC_ERRORS[data.error] || "保存できませんでした。"); error.fields = data.fields || []; error.code = data.error; throw error;}
  // A saved write replaces the note of the one before it; ``quiet`` callers show the warnings beside their own result.
  if (!quiet) showNotice(warningText(data.record, data.warnings || []));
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
  } else if (type === "textarea") {input = el("textarea"); input.value = value ?? "";}
  else if (type === "checkbox") {input = el("input"); input.type = "checkbox"; input.checked = value == null ? option : Boolean(value); wrap.classList.add("hc-check");}
  else {input = el("input"); input.type = type || "text"; input.value = value ?? ""; input.autocomplete = "off";}
  input.id = id; input.name = key; wrap.append(input);
  return wrap;
}
function formValues(form, spec) {
  const values = {};
  for (const [key, , type] of spec) {
    if (type === "qualifications") {values[key] = [...form.querySelectorAll('[name="qualification"]')].filter(box => box.checked).map(box => box.value); continue;}
    const input = form.querySelector(`[name="${key}"]`);
    values[key] = type === "checkbox" ? input.checked : type === "staff" ? (input.value ? Number(input.value) : null) : input.value;
  }
  return values;
}
// Rearranges a flat record specification into meaning groups without changing what is read back or sent.
function specGroups(spec, groups) {
  return groups.map(([title, keys]) => [title, keys.map(key => {
    const item = spec.find(fieldSpec => fieldSpec[0] === key);
    if (!item) throw new Error(`unknown form field: ${key}`);
    return item;
  })]);
}
function recordForm(kind, spec, record, onSaved, {fixed = {}, groups = null, idField = null, transform = null} = {}) {
  const form = el("form", null, groups ? "hc-form hc-form-grouped" : "hc-form"), message = el("p", null, "state-note");
  if (groups) for (const [title, fields] of groups) {
    const set = el("fieldset", null, "hc-group"), grid = el("div", null, "hc-group-fields");
    grid.append(...fields.map(item => field(item, record?.[item[0]], kind))); set.append(el("legend", title), grid);
    form.append(set);
  }
  else for (const item of spec) form.append(field(item, record?.[item[0]], kind));
  const save = el("button", record ? "保存" : "登録", "button button-primary");
  form.append(save, message);
  let current = record;
  form.onsubmit = async event => {
    event.preventDefault(); save.disabled = true; message.textContent = "";
    for (const node of form.querySelectorAll(".invalid")) node.classList.remove("invalid");
    let data;
    try {
      let values = {...formValues(form, spec), ...(current ? {} : fixed)};
      if (transform) values = transform(values);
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
    const revokes = hc.staff.filter(s => s.active && s.tailscale_login);
    if (me?.admin && revokes.length) {
      const sessionBox = el("details", null, "hc-details");
      sessionBox.append(el("summary", `セッション管理（${revokes.length}件）`));
      for (const person of revokes) {
        const revoke = el("button", `${person.name}のセッションを失効`, "reply-link");
        revoke.onclick = async () => {
          if (!globalThis.confirm(`${person.name}のすべてのセッションを失効します。`)) return;
          await hcPost("session.revoke_staff", {staff_id: person.staff_id}).catch(error => globalThis.alert(error.message || "失効できませんでした"));
          location.reload();
        };
        sessionBox.append(revoke);
      }
      intro.push(sessionBox);
    }
  }
  hcMain(card(`職員 ${hc.staff.length}人`, [...intro, add.area, ...(firstRun ? [] : [table])], {wide: true, actions: sessionActions}));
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
  if ((hc.mode === "patients" && hc.patientView === "register") || hc.mode.includes(".")) writeScreenHash();
  if (patientId == null) return newPatient(current);
  // Until this patient's record arrives the page shows only its name from the list, never the previous patient's record.
  const name = hc.patients.find(row => row.patient_id === patientId)?.name || "患者";
  shell.heading(name, "患者台帳"); hcMain(el("p", "読込中…", "empty"));
  return drawPatient(patientId, tab, current).catch(() => {
    if (!current()) return;
    shell.heading(name, "患者台帳", [], [patientTabs(patientId, tab)]);
    hcMain(el("p", tab === "sheet" ? "訪問時の情報を読み込めませんでした。「更新」で読み直してください。" : "台帳を読み込めませんでした。「更新」で読み直してください。", "empty state-note"));
  });
}
const patientTabs = (patientId, tab) => tabs([["sheet", "訪問時の情報"], ["edit", "台帳を編集"]], tab, key => {if (key !== tab) showHcPatient(patientId, key);});
function patientHeading(patient, tab) {
  const years = patient.birth_date ? age(patient.birth_date) : null;
  const meta = [patient.kana || "フリガナ未登録", patient.birth_date && `${patient.birth_date}生${years == null ? "" : `（${years}歳）`}`].filter(Boolean).join(" · ");
  const chips = patient.status !== "active" && PATIENT_STATUS[patient.status] ? [chip(PATIENT_STATUS[patient.status], "muted")] : [];
  shell.heading(patient.name, meta, chips, [patientTabs(patient.patient_id, tab)]);
}
// Draws one patient within the screen turn `current`; a failed read throws so the caller decides how to say so.
async function drawPatient(patientId, tab, current) {
  const data = await api(tab === "sheet" ? "hc/sheet" : "hc/patient", {patient: patientId});
  if (!current()) return;
  patientHeading(data.patient, tab);
  hcMain(tab === "sheet" ? sheetView(data, current) : registerView(patientId, data, current));
}
function newPatient(current) {
  shell.heading("新しい患者", "患者台帳");
  hcMain(card("患者の登録", [recordForm("patient", PATIENT_FORM, null, async saved => {
    if (!current()) return;
    hc.patient = saved.patient_id; writeScreenHash(); await loadHcPatients();
    if (current()) await drawPatient(saved.patient_id, "edit", current);
  }, {groups: PATIENT_GROUPS})], {wide: true}));
}

// ---------- 訪問時の情報 ----------
function contactPairs(patient) {
  const preferred = patient.preferred_contact;
  const keyperson = patient.keyperson_name || patient.keyperson_phone
    ? withPhone(personText(patient.keyperson_name, patient.keyperson_relation) || "キーパーソン（氏名未登録）", patient.keyperson_phone) : null;
  // The preferred contact is the entry it names, never another entry's number: 施設・その他 alone use contact_phone.
  const reach = preferred === "patient" ? withPhone("本人", patient.phone)
    : preferred === "keyperson" ? keyperson || el("span", "キーパーソン 未登録", "hc-quiet")
    : CONTACTS[preferred] ? withPhone(CONTACTS[preferred], patient.contact_phone) : null;
  const place = [patient.postal_code && `〒${patient.postal_code}`, patient.address].filter(Boolean).join(" ");
  return [["住所", [place, patient.residence].filter(Boolean).join("\n")], ["優先連絡先", reach],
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
function sheetView(data, current) {
  const patient = data.patient, grid = el("div", null, "cards hc-sheet");
  if (patient.caution_note) grid.append(card("注意事項", [el("p", patient.caution_note, "hc-caution")], {wide: true, tone: "warn"}));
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
  const visits = registerSection("訪問", (box, reload) => {reloadVisits = withList(reload); return patientVisits(box, patientId, reloadVisits, current);},
    {label: "＋ 訪問を予定する", form: added => recordForm("visit", visitForm(), null, withList(added), {fixed: {patient_id: patientId}})});
  const enabled = name => hc.meta.modules.some(module => module.name === name);
  const activeModules = hc.meta.modules.filter(module => enabled(module.name) && hc.modules[module.name]?.patient);
  const parts = activeModules.map(module => hc.modules[module.name].patient(patientId, current));
  const moduleLabel = activeModules.map(module => module.label || module.name).join("・") || "職種別";
  const groups = [
    ["basic", "基本", [basic, card("ケアチーム（この事業所の担当）", [teamBody], {wide: true}), absences]],
    ["visits", "訪問", [visits]],
    ...(parts.length ? [["modules", moduleLabel, parts]] : []),
    ["mcs", "MCS", [card("MCS の患者", [linkBody], {wide: true})]]];
  const page = el("div", null, "hc-register");
  page.append(tabbedPanels(groups, "basic").node);
  return page;
}
async function patientVisits(box, patientId, reload, current) {
  const data = await api("hc/visits", {patient: patientId}).catch(error => {if (box.childElementCount) throw error; return null;});
  if (!current()) return;
  if (!data) {box.replaceChildren(el("p", "訪問の記録を読み込めませんでした。", "state-note")); return;}
  const {table, body} = rowTable(["訪問日", "種類", "状態", "職員", "記録・申し送り"]);
  const visitRow = visit => expandRow([visitWhen(visit), kindLabel(visit.kind), visitChip(visit), visit.staff_name || "未定", clipped(visit.note)],
    () => recordForm("visit", visitForm(), visit, reload), 5);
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
  const place = [visit.address, visit.residence].filter(Boolean).join("　");
  if (place) body.append(el("span", place, "visit-line visit-place"));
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
  box.append(target, form,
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
function dayBoard(date, data, roundsData) {
  if (data) data = {...data, items: scopedRows(data.items, "patient")};
  if (roundsData) roundsData = {...roundsData, items: (roundsData.items || []).filter(roundInScope)};
  const board = el("div", null, "day-board"), list = el("section", null, "day-visits"), rail = el("aside", null, "day-rail"), route = routeCard(date), output = dayOutputForm(date);
  rail.append(route.card, card("印刷・CSV出力", [output.box]));
  list.setAttribute("aria-label", "この日の訪問と職員の予定");
  const addEvent = el("details", null, "card event-add"), summary = el("summary", "＋ 会議・研修・休みなどを登録");
  addEvent.append(summary, staffEventForm(date, null, async () => showDay(date)));
  board.append(list, rail);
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
      ...shown.filter(visit => roundsFailed || !visit.round_id).map(visit => ({time: visit.start_time, card: visitCard(visit)})),
      ...shownEvents.map(event => ({time: event.all_day ? "" : event.start_time, card: eventCard(event, date)}))];
    entries.sort((a, b) => (a.time ?? "99:99").localeCompare(b.time ?? "99:99"));
    const cards = entries.map(entry => entry.card);
    list.replaceChildren(bar, ...roundNote, addEvent, ...(cards.length ? cards : [el("p", data.items.length || roundsData?.items?.length || events.length ? "この職員の訪問はこの日に登録されていません。" : "この日の訪問は登録されていません。", "empty")]));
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

function projectPlace(context) {
  if (!context) return "";
  const residents = context.residents || [];
  const keys = ["facility_name", "unit_name", "room_label"];
  const parts = [];
  for (const key of keys) {
    const values = new Set(residents.map(row => row[key] || ""));
    if (values.size !== 1) break;
    const value = values.values().next().value;
    if (value) parts.push(value);
  }
  const place = parts.join(" / ");
  if (!place) return context.kind === "facility_group" ? "施設の場所は未登録" : "個人宅";
  return residents.length > 1 ? `${place}（${residents.length}人）` : place;
}

async function loadProjectPlaces(items) {
  if (!hc.enabled) return {};
  const ids = [...new Set(items.map(item => item.project_id).filter(Boolean))].slice(0, 200);
  if (!ids.length) return {};
  try {return (await api("hc/mcs-context", {projects: ids.join(",")})).projects || {};}
  catch {return {};}
}

function detailActionCopies(actions) {
  return actions.map(button => {
    const copy = el("button", button.textContent, button.className);
    copy.type = "button"; copy.disabled = button.disabled;
    if (button.dataset.followupAction) copy.dataset.followupAction = button.dataset.followupAction;
    copy.onclick = button.onclick;
    return copy;
  });
}

function openFollowupItemDetail(item, {title, openSource, actions = []} = {}) {
  const fallback = () => itemDetail(item, {
    title,
    rows: [["種類", title], ["最初に検出", postTime(item.first_seen_at)]],
    evidence: item.body_text ? [{text: item.body_text, source: "根拠の投稿"}] : [],
    note: item.message_id ? "根拠の本文は未取得です。元の投稿を開いて確認してください。" : "根拠の投稿は特定されていません。",
    actions: [openSource, ...detailActionCopies(actions)]
  });
  openItemPanel(fallback());
  if (!item.item_id) return;
  const request = state.detailRequest;
  api("item", {id: item.item_id}).then(data => {
    if (request !== state.detailRequest || !data.item) return;
    const detail = data.item, facts = detail.facts || {}, missing = detail.missing || [];
    const rows = [
      ["種類", detail.title || title], ["状態", detail.state === "closed" ? "閉じています" : "開いています"],
      ["最初に検出", postTime(detail.first_seen_at)], ["依頼", facts.request_title], ["担当", facts.assignee],
      ["期限", facts.due_date], ["見つかっていないこと", missing.join("、")]
    ].filter(pair => pair[1] != null && pair[1] !== "");
    const evidence = (detail.evidence || []).map(line => ({
      text: line.text, source: [line.source, line.sender_name, line.posted_at != null ? postTime(line.posted_at) : ""].filter(Boolean).join(" — ")
    }));
    const node = itemDetail({...item, ...detail}, {
      title: detail.title || title, rows, evidence,
      note: missing.length ? missing.join("。") : "根拠の投稿は特定されていません。",
      actions: [openSource, ...detailActionCopies(actions)]
    });
    $("detail-content").replaceChildren(node);
  }).catch(() => {
    if (request === state.detailRequest) $("detail-content").replaceChildren(fallback());
  });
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
  filter.setAttribute("aria-label", "対応の種類で絞り込む");
  filter.onchange = () => {hc.todayKind = filter.value; showToday();};
  const filterBar = el("div", null, "hc-inline");
  filterBar.append(el("span", "種類", "hc-quiet"), filter);
  host.append(filterBar);
  const list = el("div", null, "hc-card-list");
  host.append(list);
  let marksFailed = false;  // said once per screen, however many pages are loaded

  async function appendItems(data) {
    const itemIds = data.items.map(item => item.item_id).filter(Boolean);
    // Marks that could not be read are said so: an unmarked button must not look like "nobody handled this".
    let marks = {items: []};
    if (hc.enabled && itemIds.length) {
      try {marks = await api("hc/followup-marks", {items: itemIds.join(",")});}
      catch {if (!marksFailed) list.append(el("p", "確認操作の記録を取得できませんでした。ボタンの表示は記録を反映していません。", "hc-quiet state-note")); marksFailed = true;}
    }
    const marksByItem = {};
    for (const mark of marks.items) (marksByItem[mark.item_id] ||= {})[mark.action] = mark;
    const places = await loadProjectPlaces(data.items);
    for (const item of data.items) {
      const actions = [];
      if (hc.enabled && item.item_id) {
        for (const [action, label] of Object.entries(actionLabels)) {
          if (action === "external_done" && (!hc.resident || !hc.user || !item.external_target)) continue;
          // The item id survives a close and reopen, so a mark made before the item's latest (re)open is
          // about the earlier occurrence: only a mark at or after ``opened_at`` counts as done now. A priority
          // change (a due date passing) moves last_seen_at but not opened_at, so it keeps the mark.
          const recorded = marksByItem[item.item_id]?.[action];
          const opened = item.opened_at ?? item.last_seen_at ?? item.first_seen_at ?? 0;
          const mark = recorded && typeof recorded.marked_at === "number" && !(recorded.marked_at < opened) ? recorded : null;
          const button = el("button", mark ? `${label}済み` : label, "text-button");
          button.disabled = Boolean(mark);
          button.dataset.followupAction = `${item.item_id}:${action}`;
          button.onclick = async event => {
            event.stopPropagation();
            const nodes = document.querySelectorAll(`[data-followup-action="${button.dataset.followupAction}"]`);
            for (const node of nodes) node.disabled = true;
            if (action === "external_done") {
              const channelNames = {"電話": "phone", "FAX": "fax", "対面": "in_person", "その他": "other"};
              const channelInput = globalThis.prompt("MCSの外での対応手段を入力してください（電話・FAX・対面・その他）");
              if (channelInput === null) {for (const node of nodes) node.disabled = false; return;}
              const channel = channelNames[channelInput.trim()];
              if (!channel) {globalThis.alert("手段は 電話・FAX・対面・その他 から選んでください。"); for (const node of nodes) node.disabled = false; return;}
              const reason = globalThis.prompt("対応内容と理由（必須・記録に残ります）");
              if (reason === null) {for (const node of nodes) node.disabled = false; return;}
              if (!reason.trim()) {globalThis.alert("理由は必須です。"); for (const node of nodes) node.disabled = false; return;}
              try {
                const preview = await opsPost("api/ops/external.preview", {item: item.item_id, channel, reason: reason.trim(), ...item.external_target});
                const target = preview.payload.target_kind === "signal" ? "シグナル" : preview.payload.target_kind === "task" ? "期限のある作業" : "Loop候補";
                if (!globalThis.confirm(`${target}をMCSの外で対応済みとして記録します。\n手段: ${channelInput.trim()}\n理由: ${reason.trim()}\n\nこの内容で送信しますか？`)) {
                  for (const node of nodes) node.disabled = false;
                  return;
                }
                const answer = await opsPost("api/ops/external.confirm", {payload: preview.payload, payload_hash: preview.payload_hash});
                const receipt = answer.receipt || {};
                button.textContent = "記録を受理";
                if (receipt.command_id) pollOpsReceipt(receipt.command_id, receipt.payload_hash, button, receipt.outcome === "queued");
                closeDetail();
              } catch (error) {
                for (const node of nodes) node.disabled = false;
                fail(error);
              }
              return;
            }
            try {await hcPost("followup.mark", {item: item.item_id, action}); closeDetail(); await showToday();}
            catch (error) {
              if (error.code !== "outcome_unknown") for (const node of nodes) node.disabled = false;
              fail(error);
            }
          };
          actions.push(button);
        }
      }
      const badges = [chip(labels[item.kind] || item.kind, item.kind === "urgent" ? "warn" : "info")];
      if (item.is_archived) badges.push(chip("アーカイブ済み", "muted"));
      const openSource = el("button", item.message_id ? "元の投稿を開く" : "患者を開く", "text-button");
      openSource.type = "button";
      openSource.onclick = event => {
        event.stopPropagation();
        if (item.message_id) openLinkedMessage(item.project_id, item.message_id); else openLinkedPatient(item.project_id);
      };
      const row = itemRow(item, {
        badges, place: projectPlace(places[item.project_id]), time: item.first_seen_at, actions, meta: `検出 ${postTime(item.first_seen_at)}`,
        onOpen: () => openFollowupItemDetail(item, {title: labels[item.kind] || item.kind, openSource, actions})
      });
      list.append(row);
    }
  }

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
    const addBox = el("div", null, "card"), addBoxDetails = el("details", null, "hc-details"), add = el("form", null, "hc-form");
    const spec = [["name", "施設名"], ["kind", "種別"], ["postal_code", "郵便番号"], ["address", "住所"],
                  ["visit_cycle", "訪問周期"], ["note", "メモ", "textarea"]];
    const submit = el("button", "施設を登録", "button button-primary"); submit.type = "submit";
    add.append(...spec.map(item => field(item, null, "facility-add")), submit);
    addBoxDetails.append(el("summary", "＋ 施設を登録"), add);
    addBox.append(addBoxDetails);
    add.onsubmit = async event => {
      event.preventDefault();
      try {await hcPost("facility.create", {values: formValues(add, spec)}); await showFacilities();}
      catch (error) {fail(error);}
    };
    host.append(addBox);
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

const FACILITY_FORM = [["name", "施設名（必須）"], ["kind", "種別"], ["postal_code", "郵便番号"], ["address", "住所"],
  ["visit_cycle", "訪問周期"], ["note", "メモ", "textarea"]];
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
  const details = [facility.kind, facility.postal_code, facility.address, facility.visit_cycle].filter(Boolean).join("・");
  if (details) box.append(el("p", details, "hc-quiet"));
  if (facility.note) box.append(el("p", facility.note, "hc-note"));
  const edit = el("details", null, "facility-edit"), ending = el("button", facility.active ? "施設の利用を終える" : "施設の利用を再開する", "text-button");
  ending.type = "button";
  ending.onclick = () => {
    if (facility.active && !globalThis.confirm("この施設を利用終了にします。入居者がいる間は終了できません。")) return;
    facilityWrite("facility.update", {id: facility.facility_id, values: {active: facility.active ? 0 : 1}, expected_version: facility.version});
  };
  edit.append(el("summary", "施設の情報を編集"), recordForm("facility", FACILITY_FORM, facility, () => showFacilities()), ending);
  box.append(edit);
  if (!facility.active) return box;
  const composition = el("details", null, "hc-details");
  composition.append(el("summary", `ユニット・連絡先（${facility.units.length}件）`), unitList(facility));
  box.append(composition);
  for (const contact of facility.contacts || []) {
    const item = el("details", null, "facility-contact");
    item.append(el("summary", `連絡先: ${[contact.role, contact.name, contact.phone, contact.time_band].filter(Boolean).join("・")}`),
                recordForm("facility-contact", CONTACT_FORM, contact, () => showFacilities(), {idField: "contact_id"}));
    composition.append(item);
  }
  const residents = el("details", null, "hc-details");
  residents.open = facility.residencies.length <= 8;
  residents.append(el("summary", `入居者（${facility.residencies.length}件）`));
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
    residents.append(row);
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
  residents.append(moveIn);
  composition.append(contactForm);
  const roundBox = el("details", null, "hc-details");
  roundBox.append(el("summary", "巡回を作成"), roundForm(facility));
  box.append(residents, roundBox);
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
  listKind: () => hc.patientView === "register" ? "hc" : "mcs", usesPatientSheet: true});
hcScreens.register("facilities", {label: "施設", order: 30, show: () => showFacilities(), available: () => hc.enabled, listKind: "hc"});
hcScreens.register("visits", {label: "訪問", order: 40, show: options => showDay(options.date || hc.day || siteToday()),
  available: () => hc.enabled, listKind: "hc", usesPatientSheet: true});
hcScreens.register("office", {label: "事業所", order: 50, show: () => showStaff(), available: () => hc.enabled,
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
    if (hc.patientView === "register" && hc.patient != null) params.set("patient", String(hc.patient));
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
    params.set("section", "staff");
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
  if (view === "mcs" || view === "register") options.view = view;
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
function renderScreenNav() {
  const box = $("hc-modes");
  box.replaceChildren();
  for (const definition of hcScreens.visible()) {
    const button = el("button", definition.label); button.type = "button"; button.screenKey = definition.key;
    button.onclick = () => setScreen(definition.key);
    box.append(button);
  }
  markMode(hc.mode);
}
function renderPatientViewSwitch() {
  const box = $("hc-patient-view");
  if (!box) return;
  box.replaceChildren();
  if (!hc.enabled || hc.mode !== "patients") {box.hidden = true; return;}
  box.hidden = false;
  for (const [view, label] of [["mcs", "MCS"], ["register", "患者台帳"]]) {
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
  const box = card("MCSへの参加を確かめる患者", [body]);
  body.append(el("p", "読込中…", "empty"));
  const addRows = (rows, sectionTitle, emptyText, rowFor) => {
    const section = el("section", null, "hc-participation-section");
    section.append(el("h3", sectionTitle));
    if (!rows.length) {
      section.append(el("p", emptyText, "empty"));
      return section;
    }
    const list = el("div", null, "hc-card-list");
    for (const patient of rows.slice(0, 10)) list.append(rowFor(patient));
    section.append(list);
    if (rows.length > 10) section.append(el("p", `ほか ${rows.length - 10} 件は患者一覧で確認してください。`, "hc-quiet"));
    return section;
  };
  api("hc/participation").then(data => {
    body.replaceChildren();
    body.append(addRows(scopedRows(data.unlinked || [], "patient"), "MCS 未参加", "MCS と対応付いていない患者はいません。", patient => {
      const visit = patient.next_visit;
      return itemRow({...patient, patient_name: patient.name}, {
        badges: [chip("MCS なし", "warn")],
        reason: "MCS のグループとの紐づけがありません",
        meta: [patient.kana || "", visit ? `次の訪問 ${dayLabel(visit.visit_date)}${visit.start_time ? " " + visit.start_time : ""}` : ""].filter(Boolean).join(" · "),
        onOpen: () => openPatient(patient.patient_id)
      });
    }));
    body.append(addRows(scopedRows(data.narrow || [], "patient"), "投稿が偏っている", "投稿が1職種だけの患者はいません。", patient => itemRow({...patient, patient_name: patient.name}, {
      badges: [chip("要確認", "warn")],
      reason: `直近${data.window_days || 30}日の投稿の記録は${patient.profession}のみです`,
      meta: `${patient.kana || ""}${patient.kana ? " · " : ""}${patient.posts}件`,
      onOpen: () => openPatient(patient.patient_id)
    })));
    const counts = data.unmeasured || {};
    const parts = [[counts.incomplete, "取得未完了"], [counts.no_posts, "直近の記録なし"], [counts.profession_unknown, "職種不明"], [counts.shared_room, "共用ルーム"], [counts.out_of_scope, "閲覧範囲外"]]
      .filter(([count]) => count).map(([count, label]) => `${label}${count}件`);
    if (parts.length) body.append(el("p", `判定できない患者: ${parts.join("・")}。投稿が偏っているとは表示しません。`, "hc-quiet"));
  }).catch(() => body.replaceChildren(el("p", "MCSへの参加状況を読み込めませんでした。", "state-note")));
  return box;
}
function showPatientsScreen(options = {}) {
  if (hc.patientView === "mcs") {
    shell.heading("患者を選んでください");
    ++state.contextRequest; ++state.mainRequest; $("patient-context").replaceChildren(); $("older").hidden = true;
    $("timeline").replaceChildren(); $("panel-view").replaceChildren();
    $("timeline-status").textContent = "患者を選ぶと投稿を表示します。";
    $("panel-view").hidden = !state.panel; $("timeline").hidden = false; $("timeline-status").hidden = false;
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
    hc.patientView = options.view === "register" ? "register" : options.view === "mcs" ? "mcs" : hc.patientView;
    hc.patientSection = options.section === "links" && hc.patientView === "register" ? "links" : null;
    if (hc.patientView === "register" && options.patient != null) hc.patient = options.patient;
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
  const shown = definition.show(options);
  return Promise.all([listed, shown]);
}
// Compatibility for the one-release-old mode names used inside existing cards and tests.
function setMode(mode, listOptions) {
  const legacy = LEGACY_MODE_MAP[mode] || {screen: mode};
  return setScreen(legacy.screen, {...legacy, listOptions});
}
async function restoreScreenFromHash() {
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
      // Without the home-care ledger the switch carries only 患者 and まとめ配信, and only when まとめ配信 is on.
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
      if (hc.mode === "office") showStaff();
      if (hc.scope !== "all") applyScope().then(() => setScreen(hc.mode, hc.mode === "patients" ? {view: hc.patientView} : {})).catch(fail);
    };
    state.onSelect = showLinkedPharmacyPatient;
    state.onSearch = () => (hc.mode === "patients" && hc.patientView === "mcs" ? loadPatients() : loadHcPatients().catch(fail));
    const startupHash = startupHashParams();
    if (!hc.staff.length && !startupHash.get("screen") && !startupHash.get("mode") && !startupHash.get("project")) setScreen("office", {section: "staff"});
    else restoreScreenFromHash().catch(fail);
  } catch (error) {fail(error);}
}
// Deferred screen scripts (pharmacy.js, summary.js) register after this one, and the session request
// can answer in between: start once every screen is registered.
document.addEventListener("DOMContentLoaded", () => initHomecare());
