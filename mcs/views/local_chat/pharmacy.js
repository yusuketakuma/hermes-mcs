"use strict";
// Pharmacy module screens: prescription history in the patient register and on the visit sheet.
// Uses the core's el, api, hcPost and hc from homecare.js; routes live under api/hc/pharmacy/.
const RX_LINE = [["drug_name", "薬剤名（必須）"], ["dose", "用量"], ["usage", "用法"], ["days", "日数", "number"], ["started_on", "配薬開始", "date"], ["ended_on", "配薬終了", "date"]];
function rxLineRow(line = {}) {
  const row = el("div", null, "rx-line"), inputs = el("div", null, "hc-inline"), picked = el("p", null, "hc-note"), choices = el("div", null, "rx-choices");
  for (const [key, label, type] of RX_LINE) {
    const input = el("input"); input.name = key; input.placeholder = label; input.setAttribute("aria-label", label); input.type = type || "text"; input.autocomplete = "off";
    input.value = line[key] ?? ""; if (type === "number") {input.min = "1"; input.max = "365";}
    // A date field shows no placeholder, so its name stays visible beside it.
    if (type === "date") {const labelled = el("label", null, "rx-date"); labelled.append(el("span", label), input); inputs.append(labelled);}
    else inputs.append(input);
  }
  const name = inputs.querySelector('[name="drug_name"]');
  // The master code stays with the line it was chosen for; typing a different name drops it.
  const pick = item => {
    row.dataset.code = item.code || ""; row.dataset.system = item.code_system || ""; row.dataset.name = item.name || "";
    picked.textContent = item.code ? `薬剤マスター: ${item.code}` : "";
  };
  pick({code: line.drug_code, code_system: line.code_system, name: line.drug_name});
  name.addEventListener("input", () => {picked.hidden = row.dataset.name !== name.value.trim();});
  const search = el("button", "マスターから選ぶ", "text-button"); search.type = "button";
  search.onclick = async () => {
    const query = name.value.trim();
    if (!query) {choices.replaceChildren(el("p", "薬剤名の一部を入力してから選んでください。", "hc-note")); return;}
    search.disabled = true;
    try {
      const data = await api("drugs", {q: query});
      if (name.value.trim() !== query) return;
      choices.replaceChildren();
      for (const item of data.items) {
        const choice = el("button", [item.name, item.generic_name, item.unit].filter(Boolean).join(" · "), "text-button"); choice.type = "button";
        choice.onclick = () => {name.value = item.name; pick(item); picked.hidden = false; choices.replaceChildren();};
        choices.append(choice);
      }
      if (!data.items.length) choices.append(el("p", data.status === "active" ? "薬剤マスターに一致する薬剤がありません。" : "薬剤マスターが有効になっていないため選べません。薬剤名だけで登録できます。", "hc-note"));
    } catch (error) {choices.replaceChildren(el("p", "薬剤マスターを検索できませんでした。", "hc-note"));}
    finally {search.disabled = false;}
  };
  const remove = el("button", "削除", "text-button"); remove.type = "button"; remove.onclick = () => row.remove();
  inputs.append(search, remove); row.append(inputs, picked, choices);
  return row;
}
function rxLines(form) {
  return [...form.querySelectorAll(".rx-line")].map(row => {
    const value = name => row.querySelector(`[name="${name}"]`).value.trim();
    const line = {drug_name: value("drug_name"), dose: value("dose"), usage: value("usage"), days: value("days") ? Number(value("days")) : null,
                  started_on: value("started_on") || null, ended_on: value("ended_on") || null};
    if (row.dataset.code && row.dataset.name === line.drug_name) {line.code_system = row.dataset.system; line.drug_code = row.dataset.code;}
    return line;
  });
}
function rxForm(patientId, record, onSaved) {
  const form = el("form", null, "hc-form"), message = el("p", null, "state-note"), lines = el("div");
  for (const [key, label, type] of [["issued_on", "処方日（必須）", "date"], ["institution", "医療機関"], ["prescriber", "処方医"], ["note", "メモ", "textarea"]]) form.append(field([key, label, type], record?.[key], "rx"));
  for (const line of record?.lines || [{}]) lines.append(rxLineRow(line));
  const more = el("button", "薬剤を追加", "text-button"); more.type = "button"; more.onclick = () => lines.append(rxLineRow());
  const save = el("button", record ? "保存" : "登録", "button button-primary");
  form.append(el("h4", "薬剤"), lines, more, save, message);
  let current = record;
  form.onsubmit = async event => {
    event.preventDefault(); save.disabled = true; message.textContent = "";
    for (const node of form.querySelectorAll(".invalid")) node.classList.remove("invalid");
    const values = {issued_on: form.querySelector('[name="issued_on"]').value, institution: form.querySelector('[name="institution"]').value,
                    prescriber: form.querySelector('[name="prescriber"]').value, note: form.querySelector('[name="note"]').value, lines: rxLines(form)};
    let data;
    try {
      data = current ? await hcPost("pharmacy/prescription.update", {id: current.prescription_id, values, expected_version: current.version})
                     : await hcPost("pharmacy/prescription.create", {values: {...values, patient_id: patientId}});
    } catch (error) {
      saveFailed(error, save, message, !current);
      for (const name of error.fields || []) {
        const [top, index, key] = name.split(".");
        const target = top === "lines" && index ? lines.children[Number(index) - 1]?.querySelector(`[name="${key || "drug_name"}"]`) : form.querySelector(`[name="${top}"]`);
        (target?.closest(".hc-field") || target)?.classList.add("invalid");
      }
      return;
    }
    current = data.record;
    await afterSave(save, message, onSaved);
  };
  return form;
}
function rxTable(lines) {
  // One 配薬期間 column holds both dates, so the headings match the cells.
  const labels = [...RX_LINE.slice(0, 4).map(([, label]) => label.replace("（必須）", "")), "配薬期間"];
  const {table, body} = rowTable(labels);
  for (const line of lines) {
    const row = el("tr");
    // Each cell names its field, which phones show in place of the hidden column headings.
    const period = line.started_on || line.ended_on ? `${line.started_on ? dayLabel(line.started_on) : ""}〜${line.ended_on ? dayLabel(line.ended_on) : ""}` : "";
    [line.drug_name, line.dose, line.usage, line.days ? `${line.days}日分` : "", period].forEach((value, index) => {
      const cell = el("td", value || "—", value ? null : "hc-none"); cell.dataset.label = labels[index]; row.append(cell);
    });
    body.append(row);
  }
  table.classList.add("rx-table");
  return table;
}
function rxSummary(rx) {
  const box = el("div", null, "rx-summary"), head = el("div", null, "rx-head");
  head.append(el("b", dayLabel(rx.issued_on)), el("span", [rx.institution, rx.prescriber].filter(Boolean).join(" · ") || "医療機関・処方医は未登録", "hc-quiet"));
  box.append(head, rxTable(rx.lines));
  if (rx.note) box.append(el("p", rx.note, "hc-note"));
  return box;
}


// ---------- 在宅協力薬局 ----------
const COOP_STATUS = {preparing: "準備中", active: "利用中", suspended: "休止", ended: "終了"};
const COOP_CASE_STATUS = {requested: "依頼中", accepted: "引受け", declined: "辞退", reported: "報告済", settled: "精算済", cancelled: "取消"};
const COOP_SETTLEMENT_STATUS = {unconfirmed: "未確認", confirmed: "確認済", invoiced: "請求済", paid: "支払済"};
const COOP_URGENCY = {unknown: "不明", low: "低", medium: "中", high: "高"};
const COOP_ENROLLMENT_FORM = [
  ["status", "制度の利用状態", "select", COOP_STATUS], ["contracted", "患者との契約", "checkbox", false], ["contracted_on", "契約日", "date"],
  ["patient_explained", "患者・家族への説明と事前同意", "checkbox", false],
  ["professions_explained", "関係職種への説明", "checkbox", false],
  ["initial_document_delivered", "初回交付文書を交付", "checkbox", false],
  ["backup_pharmacy_name", "協力薬局"], ["note", "メモ", "textarea"]];
const COOP_CASE_FORM = [
  ["status", "状態", "select", COOP_CASE_STATUS], ["requested_at", "依頼日時"], ["needed_by", "希望日時"],
  ["reason", "依頼理由", "textarea"], ["request_details", "依頼内容", "textarea"],
  ["visitor_name", "訪問者"], ["planned_visit_at", "訪問予定・実施日時"], ["reported_at", "報告日時"],
  ["report_summary", "報告要約", "textarea"], ["urgency", "緊急性", "select", COOP_URGENCY],
  ["settlement_month", "精算月", "month"], ["base_amount", "10割相当額（円）", "number"],
  ["transport_amount", "交通費（円）", "number"], ["rate_percent", "精算率（%）", "number"],
  ["settlement_status", "精算状態", "select", COOP_SETTLEMENT_STATUS], ["note", "メモ", "textarea"]];
function coopCaseValues(values) {
  for (const key of ["base_amount", "transport_amount", "rate_percent"]) {
    if (values[key] === "") values[key] = key === "base_amount" ? null : key === "transport_amount" ? 0 : 150;
    else values[key] = Number(values[key]);
  }
  return values;
}
function coopCaseForm(patientId, record, onSaved) {
  const shaped = record ? {...record,
    base_amount: record.base_amount ?? "", transport_amount: record.transport_amount ?? 0, rate_percent: record.rate_percent ?? 150} : null;
  return recordForm("pharmacy/cooperation/case", COOP_CASE_FORM, shaped, onSaved,
    {fixed: {patient_id: patientId}, idField: "case_id", transform: coopCaseValues});
}
function coopEnrollmentForm(patientId, record, onSaved) {
  const form = el("form", null, "hc-form"), message = el("p", null, "state-note");
  for (const item of COOP_ENROLLMENT_FORM) form.append(field(item, record?.[item[0]], "cooperation"));
  if (!record) form.querySelector('[name="backup_pharmacy_name"]').value = "八幡薬剤師会薬局";
  const save = el("button", record ? "保存" : "制度利用を登録", "button button-primary");
  form.append(save, message);
  form.onsubmit = async event => {
    event.preventDefault(); save.disabled = true; message.textContent = "";
    try {
      const values = formValues(form, COOP_ENROLLMENT_FORM);
      values.patient_id = patientId;
      await hcPost("pharmacy/cooperation/enrollment.save", {values, expected_version: record?.version ?? null});
      await afterSave(save, message, onSaved);
    } catch (error) {
      saveFailed(error, save, message, !record);
      for (const name of error.fields || []) form.querySelector(`[name="${name}"]`)?.closest(".hc-field")?.classList.add("invalid");
    }
  };
  return form;
}
async function copyCoopTemplate(button, params) {
  button.disabled = true;
  const old = button.textContent;
  try {
    const data = await api("hc/pharmacy/cooperation/template", params);
    if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(data.text);
    else {
      const area = el("textarea"); area.value = data.text; area.style.position = "fixed"; area.style.opacity = "0";
      document.body.append(area); area.select(); document.execCommand("copy"); area.remove();
    }
    button.textContent = "写しました";
    setTimeout(() => {button.textContent = old;}, 1600);
  } catch (error) {
    button.textContent = old;
    fail(error);
  } finally {button.disabled = false;}
}
function coopTemplateButton(label, params) {
  const button = el("button", label, "text-button"); button.type = "button";
  button.onclick = () => copyCoopTemplate(button, params);
  return button;
}
function coopChecklist(record) {
  const missing = [];
  if (!record?.contracted && !record?.contracted_on) missing.push("契約");
  if (!record?.patient_explained) missing.push("患者説明");
  if (!record?.professions_explained) missing.push("職種説明");
  if (!record?.initial_document_delivered) missing.push("初回文書");
  return missing;
}
function coopElapsed(row) {
  const started = Date.parse(row.requested_at || "");
  if (!Number.isFinite(started)) return "";
  const hours = Math.max(0, Math.floor((Date.now() - started) / 3600000));
  if (hours >= 48) return `${Math.floor(hours / 24)}日経過`;
  if (hours >= 1) return `${hours}時間経過`;
  return "1時間未満";
}
function coopStateText(row) {
  const base = COOP_CASE_STATUS[row.status] || row.status, elapsed = coopElapsed(row);
  return elapsed && (row.status === "requested" || row.status === "accepted") ? `${base}・${elapsed}` : base;
}

function coopCaseSummary(row) {
  const amount = row.settlement_amount == null ? "" : `${row.settlement_amount.toLocaleString()}円`;
  return [coopStateText(row), row.requested_at ? row.requested_at.slice(0, 16).replace("T", " ") : "手入力",
          clipped(row.reason || row.request_details), amount];
}
const COOP_EVENT_KIND = {plan_share: "計画共有", request: "依頼", availability: "可否回答", report: "訪問報告",
  plan_change: "変更共有", urgent: "急変連絡", settlement_confirmation: "精算確認"};
function coopEventList(caseId, holder) {
  api("hc/pharmacy/cooperation/case", {id: caseId}).then(data => {
    if (!holder.isConnected) return;
    if (!data.events.length) {holder.replaceChildren(el("p", "この案件に対応付いたMCS投稿はありません。", "hc-quiet")); return;}
    const list = el("ul", null, "hc-identity-list");
    for (const event of data.events) {
      const item = el("li");
      item.append(el("span", `テンプレート${event.template_no}・${COOP_EVENT_KIND[event.event_kind] || event.event_kind}`),
        el("span", ` ${event.posted_at ? event.posted_at.slice(0, 16).replace("T", " ") : "日時不明"}・${event.organization || event.sender_name || "送信者不明"}`, "hc-quiet"));
      if (event.project_id) {
        const open = el("button", "部屋を開く", "reply-link"); open.type = "button"; open.onclick = () => openMcs(event.project_id).catch(fail);
        item.append(" ", open);
      }
      list.append(item);
    }
    holder.replaceChildren(el("h4", "取り込んだMCS投稿"), list);
  }).catch(() => {if (holder.isConnected) holder.replaceChildren(el("p", "MCS投稿の対応付けを読み込めませんでした。", "state-note"));});
}

function coopCaseEditor(patientId, row, reload) {
  const wrap = el("div");
  const tools = el("div", null, "hc-inline");
  tools.append(coopTemplateButton("依頼文を写す", {kind: "request", patient: patientId, case: row.case_id}),
               coopTemplateButton("返信文を写す", {kind: "availability", patient: patientId, case: row.case_id}),
               coopTemplateButton("報告文を写す", {kind: "report", patient: patientId, case: row.case_id}));
  const events = el("div"); coopEventList(row.case_id, events);
  wrap.append(tools, events, coopCaseForm(patientId, row, reload));
  return wrap;
}
function coopPatientSection(patientId, current) {
  return registerSection("在宅協力薬局", async (box, reload) => {
    const [enrollmentAnswer, caseAnswer, eventAnswer] = await Promise.all([
      api("hc/pharmacy/cooperation/enrollment", {patient: patientId}).catch(() => null),
      api("hc/pharmacy/cooperation/cases", {patient: patientId}).catch(() => null),
      api("hc/pharmacy/cooperation/events", {patient: patientId}).catch(() => null)]);
    if (!current()) return;
    if (!enrollmentAnswer || !caseAnswer || !eventAnswer) {box.replaceChildren(el("p", "在宅協力薬局の記録を読み込めませんでした。", "state-note")); return;}
    const enrollment = enrollmentAnswer.record, nodes = [];
    const summary = el("div", null, "hc-inline");
    if (enrollment) {
      summary.append(chip(COOP_STATUS[enrollment.status] || enrollment.status, enrollment.status === "active" ? "info" : "muted"));
      const missing = coopChecklist(enrollment);
      summary.append(el("span", missing.length ? `未完了: ${missing.join("・")}` : "開始手続きはそろっています", missing.length ? "visit-caution" : "hc-quiet"));
      const edit = el("button", "制度利用を編集", "text-button"); edit.type = "button";
      const holder = el("div"); edit.onclick = () => {
        holder.hidden = !holder.hidden;
        if (!holder.hidden && !holder.firstChild) holder.append(coopEnrollmentForm(patientId, enrollment, reload));
      };
      nodes.push(summary, edit, holder);
    } else {
      nodes.push(el("p", "制度利用はまだ登録されていません。契約・説明・初回文書の進捗をここで管理します。", "hc-quiet"),
                 coopEnrollmentForm(patientId, null, reload));
    }
    const tools = el("div", null, "hc-inline");
    tools.append(coopTemplateButton("計画共有文を写す", {kind: "plan_share", patient: patientId}),
                 coopTemplateButton("変更共有文を写す", {kind: "plan_change", patient: patientId}),
                 coopTemplateButton("急変連絡文を写す", {kind: "urgent", patient: patientId}));
    nodes.push(tools);
    const notices = (eventAnswer.items || []).filter(event => !event.case_id).slice(0, 3);
    for (const event of notices)
      nodes.push(el("p", `${COOP_EVENT_KIND[event.event_kind] || "MCS投稿"}・${event.posted_at ? event.posted_at.slice(0, 16).replace("T", " ") : "日時不明"}`, event.event_kind === "urgent" ? "visit-caution" : "hc-note"));
    if (caseAnswer.items.length)
      nodes.push(el("p", `過去の代行案件 ${caseAnswer.items.length}${caseAnswer.more ? "件以上" : "件"}。同一患者への頻回代行はできないため、今回も臨時の事情があるか確認してください。`, "hc-note"));
    const {table, body} = rowTable(["状態", "依頼日時", "内容", "精算"]);
    const caseRow = row => expandRow(coopCaseSummary(row), () => coopCaseEditor(patientId, row, reload), 4);
    if (!caseAnswer.items.length) body.append(emptyRow("代行案件はまだありません。", 4));
    box.replaceChildren(...nodes, table,
      historyPages(body, caseAnswer, caseRow, offset => api("hc/pharmacy/cooperation/cases", {patient: patientId, offset}), "以前の代行案件を表示", current));
  }, {label: "＋ 代行案件を登録する", form: added => coopCaseForm(patientId, null, added)});
}
async function markCoopSettlement(row, settlementStatus, reload) {
  await hcPost("pharmacy/cooperation/case.update", {
    id: row.case_id, values: {settlement_status: settlementStatus}, expected_version: row.version});
  await reload();
}
function settlementActions(row, reload) {
  const box = el("span", null, "hc-inline");
  for (const [status, label] of [["confirmed", "確認"], ["invoiced", "請求"], ["paid", "支払"]]) {
    if (row.settlement_status === status) continue;
    const button = el("button", label, "reply-link"); button.type = "button";
    button.onclick = async event => {
      event.stopPropagation(); button.disabled = true;
      try {await markCoopSettlement(row, status, reload);} catch (error) {button.disabled = false; fail(error);}
    };
    box.append(button);
  }
  return box;
}

function monthValue(date = new Date()) {
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}`;
}
async function showCooperationScreen(options = {}) {
  const current = hcScreen(); markPatient(null);
  shell.heading("在宅協力薬局", "案件と精算");
  hcMain(el("p", "読込中…", "empty"));
  const [enrollments, requested, accepted, unlinked] = await Promise.all([
    api("hc/pharmacy/cooperation/enrollments").catch(() => null),
    api("hc/pharmacy/cooperation/cases", {status: "requested"}).catch(() => null),
    api("hc/pharmacy/cooperation/cases", {status: "accepted"}).catch(() => null),
    api("hc/pharmacy/cooperation/events/unlinked").catch(() => null)]);
  if (!current()) return;
  if (!enrollments || !requested || !accepted || !unlinked) {
    hcMain(el("p", "在宅協力薬局の記録を読み込めませんでした。「更新」で読み直してください。", "empty state-note")); return;
  }
  const page = el("div", null, "cards");
  const preparing = enrollments.items.filter(row => coopChecklist(row).length && row.status !== "ended");
  const enrollmentRows = rowTable(["患者", "状態", "未完了"]);
  for (const row of enrollments.items) {
    const line = el("tr"), open = el("button", row.patient_name, "hc-toggle"); open.type = "button";
    open.onclick = () => {hc.patientView = "register"; showHcPatient(row.patient_id, "edit");};
    const missing = coopChecklist(row);
    const first = el("td"); first.append(open);
    line.append(first, el("td", COOP_STATUS[row.status] || row.status), el("td", missing.length ? missing.join("・") : "完了", missing.length ? "visit-caution" : null));
    enrollmentRows.body.append(line);
  }
  if (!enrollments.items.length) enrollmentRows.body.append(emptyRow("制度利用の患者はまだいません。", 3));
  page.append(card(`制度利用 ${enrollments.items.length}件${preparing.length ? `・手続き不足 ${preparing.length}件` : ""}`, [enrollmentRows.table], {wide: true}));
  const workRows = rowTable(["患者", "状態", "依頼日時", "内容"]);
  const openRows = [...requested.items, ...accepted.items];
  for (const row of openRows) {
    const line = el("tr"), open = el("button", row.patient_name || `患者${row.patient_id}`, "hc-toggle"); open.type = "button";
    open.onclick = () => {hc.patientView = "register"; showHcPatient(row.patient_id, "edit");};
    const first = el("td"); first.append(open);
    line.append(first, el("td", coopStateText(row)), el("td", row.requested_at ? row.requested_at.slice(0, 16).replace("T", " ") : "—"),
                el("td", row.reason || row.request_details || "—"));
    workRows.body.append(line);
  }
  if (!openRows.length) workRows.body.append(emptyRow("回答待ち・訪問後報告待ちの案件はありません。", 4));
  page.append(card("滞留の確認", [el("p", "依頼中は可否回答、引受け済は訪問後報告を確認してください。MCSで緊急度が高いものは電話連絡も確認します。", "hc-note"), workRows.table], {wide: true}));
  const unlinkedRows = rowTable(["種類", "日時", "投稿元", "内容"]);
  for (const event of unlinked.items) {
    const line = el("tr");
    const first = el("td"), open = el("button", `テンプレート${event.template_no}`, "hc-toggle"); open.type = "button";
    open.onclick = () => openMcs(event.project_id).catch(fail); first.append(open);
    const excerpt = el("td"); excerpt.append(clipped((event.body_excerpt || "").replace(/\n/g, " ")));
    line.append(first, el("td", event.posted_at ? event.posted_at.slice(0, 16).replace("T", " ") : "—"),
                el("td", event.organization || event.sender_name || "—"), excerpt);
    unlinkedRows.body.append(line);
  }
  if (!unlinked.items.length) unlinkedRows.body.append(emptyRow("患者未確定のMCS投稿はありません。", 4));
  const linkReview = el("button", "MCSとの対応付けを確認", "text-button"); linkReview.type = "button";
  linkReview.onclick = () => setScreen("patients", {view: "register", section: "links"});
  page.append(card("患者未確定のMCS投稿", [el("p", "患者の部屋と対応付くと、次の定期処理で案件へ反映します。施設共用部屋には自動で患者を割り当てません。", "hc-note"), unlinkedRows.table, linkReview], {wide: true}));
  const month = el("input"); month.type = "month"; month.value = options.month || monthValue(); month.setAttribute("aria-label", "精算月");
  const settlementBox = el("div");
  const loadSettlement = async () => {
    settlementBox.replaceChildren(el("p", "読込中…", "hc-quiet"));
    const data = await api("hc/pharmacy/cooperation/settlement", {month: month.value}).catch(() => null);
    if (!current()) return;
    if (!data) {settlementBox.replaceChildren(el("p", "精算の集計を読み込めませんでした。", "state-note")); return;}
    const rows = rowTable(["患者", "状態", "10割相当", "交通費", "精算額", "精算状態"]);
    for (const row of data.items) {
      const line = el("tr"), open = el("button", row.patient_name || `患者${row.patient_id}`, "hc-toggle"); open.type = "button";
      open.onclick = () => {hc.patientView = "register"; showHcPatient(row.patient_id, "edit");};
      const first = el("td"); first.append(open);
      line.append(first, el("td", COOP_CASE_STATUS[row.status] || row.status), el("td", row.base_amount == null ? "未入力" : `${row.base_amount.toLocaleString()}円`),
                  el("td", `${row.transport_amount.toLocaleString()}円`), el("td", row.settlement_amount == null ? "—" : `${row.settlement_amount.toLocaleString()}円`));
      const state = el("td"); state.append(el("span", COOP_SETTLEMENT_STATUS[row.settlement_status] || row.settlement_status), " ", settlementActions(row, loadSettlement));
      line.append(state);
      rows.body.append(line);
    }
    if (!data.items.length) rows.body.append(emptyRow("この月の精算対象はありません。", 6));
    const copy = coopTemplateButton("確認文を写す", {kind: "settlement", month: month.value});
    const confirmAll = el("button", "未確認をすべて確認済にする", "text-button"); confirmAll.type = "button";
    confirmAll.disabled = !data.unconfirmed;
    confirmAll.onclick = async () => {
      confirmAll.disabled = true;
      try {
        for (const row of data.items.filter(item => item.settlement_status === "unconfirmed"))
          await hcPost("pharmacy/cooperation/case.update", {id: row.case_id, values: {settlement_status: "confirmed"}, expected_version: row.version});
        await loadSettlement();
      } catch (error) {confirmAll.disabled = false; fail(error);}
    };
    settlementBox.replaceChildren(el("p", `合計 ${data.case_count}件・精算額 ${data.settlement_total.toLocaleString()}円（交通費 ${data.transport_total.toLocaleString()}円を含む）・未確認 ${data.unconfirmed}件`, "hc-note"), rows.table, copy, confirmAll);
  };
  month.onchange = loadSettlement;
  loadSettlement();
  page.append(card("月次精算", [month, settlementBox], {wide: true}));
  hcMain(page);
}
hcScreens.register("pharmacy.cooperation", {
  label: "在宅協力", order: 46, nav: true, available: () => hc.enabled && hc.meta.modules?.some(module => module.name === "pharmacy"),
  listKind: "none", show: options => showCooperationScreen(options)
});

hcScreens.register("pharmacy.episode", {
  label: "訪問記録", order: 45, nav: true, available: () => hc.enabled,
  listKind: "hc", usesPatientSheet: true,
  show(options) {
    const patientId = options.patient ?? options.id ?? hc.patient;
    if (patientId != null) return showHcPatient(patientId, "sheet");
    shell.heading("訪問記録", "患者を選んでください");
    const open = el("button", "患者の一覧を開く", "button hc-phone-only"); open.type = "button"; open.onclick = () => shell.openList(true);
    const hint = el("div", null, "hc-start"); hint.append(el("p", "患者の一覧から選ぶと、訪問時の情報を表示します。", "hc-quiet"), open);
    hcMain(hint);
  }
});

hc.modules.pharmacy = {
  // The register section: prescriptions as rows that open to their edit form, newest first.
  patient(patientId, current) {
    const prescriptions = registerSection("処方", async (box, reload) => {
      const data = await api("hc/pharmacy/prescriptions", {patient: patientId}).catch(error => {if (box.childElementCount) throw error; return null;});
      if (!current()) return;
      if (!data) {box.replaceChildren(el("p", "処方の記録を読み込めませんでした。", "state-note")); return;}
      const {table, body} = rowTable(["処方日", "医療機関", "処方医", "薬剤"]);
      const rxRow = rx => expandRow([dayLabel(rx.issued_on), rx.institution, rx.prescriber, el("span", rx.lines.map(line => line.drug_name).join("、"), "hc-clip")],
        () => rxForm(patientId, rx, reload), 4);
      if (!data.items.length) body.append(emptyRow("処方の記録はまだありません。", 4));
      box.replaceChildren(table, historyPages(body, data, rxRow, offset => api("hc/pharmacy/prescriptions", {patient: patientId, offset}), "以前の処方を表示", current));
    }, {label: "＋ 処方を登録する", form: added => rxForm(patientId, null, added)});
    const wrap = el("div");
    wrap.append(prescriptions, coopPatientSection(patientId, current));
    return wrap;
  },
  // The visit-sheet card: the latest prescriptions with their drugs as a table.
  sheet(part) {
    const nodes = [];
    if (part.cooperation_enrollment) {
      const enrollment = part.cooperation_enrollment, missing = coopChecklist(enrollment);
      const note = el("p", null, missing.length ? "visit-caution" : "hc-note");
      note.textContent = `在宅協力薬局: ${COOP_STATUS[enrollment.status] || enrollment.status}` +
        (missing.length ? `（開始手続き 未完了: ${missing.join("・")}）` : "（開始手続き済）");
      nodes.push(note);
    }
    for (const row of part.cooperation_cases || [])
      nodes.push(el("p", `代行案件: ${COOP_CASE_STATUS[row.status] || row.status}・${row.reason || row.request_details || "内容未入力"}`, "visit-caution"));
    for (const event of (part.cooperation_events || []).filter(item => !item.case_id && (item.event_kind === "urgent" || item.event_kind === "plan_change")))
      nodes.push(el("p", `${COOP_EVENT_KIND[event.event_kind] || "MCS投稿"}・${event.posted_at ? event.posted_at.slice(0, 16).replace("T", " ") : "日時不明"}`, event.event_kind === "urgent" ? "visit-caution" : "hc-note"));
    nodes.push(...part.prescriptions.map(rxSummary));
    return card(part.label, nodes.length ? nodes : [el("p", "処方の記録はまだありません。", "hc-quiet")]);
  },
};
