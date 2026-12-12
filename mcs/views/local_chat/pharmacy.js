"use strict";
// Pharmacy module screens: prescription history in the patient register and on the visit sheet.
// Uses the core's el, api, hcPost and hc from homecare.js; routes live under api/hc/pharmacy/.
// Occupation-specific error wording lives here, not in the core screen.
Object.assign(HC_ERRORS, {
  already_ended: "この期間はすでに終わっています。",
  pharmacist_required: "この確定は薬剤師が行います。薬剤師の資格のある職員でやり直してください。",
  prescription_voided: "取り消し済みの処方は直せません。先に取消しを戻してください。",
  source_merged: "この処方元はすでに別の処方元にまとめられています。まとめ先を選んでください。",
});
function carePlanForm(patientId, record, onSaved, revise = false) {
  const form = el("form", null, "hc-form");
  // 見直しの横並び（#795）: 前の版の内容と、処方の違い・前の版の後に入った訪問の記録の要点を隣に出す
  if (revise && record) {
    const panel = el("div", null, "hc-quiet careplan-review");
    api("hc/pharmacy/care-plan-review", {id: record.plan_id}).then(data => {
      if (!data) return;
      const bits = [];
      const diff = (data.prescription_diff || "").trim();
      const diffHead = el("p"); diffHead.append(el("b", "処方の違い")); bits.push(diffHead);
      for (const line of diff.split("\n").filter(Boolean)) bits.push(el("p", line));
      const notes = (data.record_highlights || []);
      const recHead = el("p"); recHead.append(el("b", "前の版の後に入った訪問の記録")); bits.push(recHead);
      if (!notes.length) bits.push(el("p", "まだありません。"));
      for (const note of notes) bits.push(el("p", `${note.summary}${note.status === "draft" ? "（下書き）" : ""}`));
      panel.replaceChildren(...bits);
    }).catch(() => {});
    const wrap = el("details", null, "card");
    wrap.append(el("summary", "前の版との違い"), panel);
    form.append(wrap);
  }
  const FIELDS = [["disease", "病名", 200], ["policy", "薬学的管理の方針", 500], ["instructed_by", "指示した医師", 100],
    ["instructed_on", "指示の日", "date"], ["instruction_note", "指示の内容", 500], ["consent_on", "同意の日", "date"],
    ["consent_note", "同意の記録", 200], ["first_explanation_on", "最初の説明の日", "date"],
    ["emergency_doc_on", "緊急時の文書の日", "date"], ["management", "管理の内容", 500], ["guidance", "指導の内容", 1000],
    ["frequency", "頻度", 100], ["valid_from", "有効な期間の始まり", "date"]];
  const inputs = {};
  for (const [key, label, kind] of FIELDS) {
    const wrap = el("label", null, "hc-field");
    wrap.append(el("span", label));
    let input;
    if (kind === "date") {input = el("input"); input.type = "date";}
    else {input = el("textarea"); input.rows = 2; input.maxLength = kind;}
    if (record && record[key]) input.value = record[key];
    inputs[key] = input;
    wrap.append(input);
    form.append(wrap);
  }
  const save = el("button", revise ? "見直しの版として保存する" : "保存する", "btn primary"); save.type = "button";
  const state = el("span", "", "hc-quiet");
  save.onclick = async () => {
    const values = Object.fromEntries(FIELDS.map(([key]) => [key, inputs[key].value || ""]));
    try {
      if (revise) {
        await hcPost("pharmacy/care-plan.revise", {id: record.plan_id, values, expected_version: record.version});
      } else if (record) {
        await hcPost("pharmacy/care-plan.update", {id: record.plan_id, values, expected_version: record.version});
      } else {
        await hcPost("pharmacy/care-plan.create", {values: {...values, patient_id: patientId}});
      }
      await onSaved();
    } catch (error) {state.textContent = error.message;}
  };
  form.append(el("div", null, "hc-actions", save, state));
  return form;
}

function visitRecordForm(patientId, record, onSaved, correct = false) {
  const LABELS = [["adherence", "服用の状況"], ["storage", "保管の状況"], ["leftover", "残薬"], ["concurrent", "併用している薬・食品"],
    ["condition_change", "体調の変化"], ["interactions", "相互作用の確かめ"], ["support", "服用の支援"], ["guidance", "指導の内容"],
    ["consultation", "相談・連絡"], ["points", "留意点"], ["patient_specific", "患者個別の確認結果（確定に必須）"]];
  const form = el("form", null, "hc-form");
  const inputs = {};
  if (!record) {
    const visitRow = el("div", null, "hc-inline"), picker = el("select");
    picker.append(el("option", "どの訪問の記録か選ぶ", null, {value: ""}));
    api("hc/visits", {patient: patientId}).then(data => {
      for (const visit of (data.items || []).filter(v => (v.kind || "").startsWith("pharmacy."))) {
        const node = el("option", `${dayLabel(visit.visit_date)}${visit.start_time ? ` ${visit.start_time}` : ""}（${visit.status}）`);
        node.value = String(visit.visit_id); picker.append(node);
      }
    }).catch(() => {});
    visitRow.append(picker);
    inputs.__visit = picker;
    form.append(visitRow);
  }
  for (const [key, label] of LABELS) {
    const wrap = el("label", null, "hc-field");
    wrap.append(el("span", label));
    const input = el("textarea"); input.rows = 2; input.maxLength = 1000;
    if (record) input.value = record[key] || "";
    inputs[key] = input;
    wrap.append(input);
    form.append(wrap);
  }
  const leftoverNone = el("input"); leftoverNone.type = "checkbox";
  if (record && record.leftover_none) leftoverNone.checked = true;
  const noneWrap = el("label", null, "hc-inline"); noneWrap.append(leftoverNone, el("span", "残薬はなかった"));
  form.append(noneWrap);
  let reasonInput = null;
  if (correct) {
    reasonInput = el("input"); reasonInput.placeholder = "訂正の理由（必須）"; reasonInput.maxLength = 200;
    form.append(el("div", null, "hc-inline", reasonInput));
  }
  const save = el("button", correct ? "訂正として保存する" : "保存する", "btn primary"); save.type = "button";
  const state = el("span", "", "hc-quiet");
  save.onclick = async () => {
    const values = Object.fromEntries(LABELS.map(([key]) => [key, inputs[key].value]));
    values.leftover_none = leftoverNone.checked ? 1 : 0;
    try {
      if (correct) {
        if (!reasonInput.value.trim()) {state.textContent = "訂正の理由を入れてください。"; return;}
        await hcPost("pharmacy/visit-record.correct", {id: record.record_id, values, reason: reasonInput.value.trim(),
          expected_version: record.version});
      } else if (record) {
        await hcPost("pharmacy/visit-record.update", {id: record.record_id, values, expected_version: record.version});
      } else {
        if (!inputs.__visit.value) {state.textContent = "どの訪問の記録か選んでください。"; return;}
        await hcPost("pharmacy/visit-record.create", {values: {...values, visit_id: parseInt(inputs.__visit.value, 10), patient_id: patientId}});
      }
      await onSaved();
    } catch (error) {state.textContent = error.message;}
  };
  form.append(el("div", null, "hc-actions", save, state));
  return form;
}


const RX_LINE = [["drug_name", "薬剤名（必須）"], ["dose", "用量"], ["usage", "用法"], ["days", "日数", "number"], ["started_on", "服用開始日", "date"], ["ended_on", "服用終了日", "date"]];
const RX_LINE_KINDS = {regular: "毎日使う薬", prn: "頓用", topical: "外用", injection: "注射", other: "その他"};
const RX_TIMINGS = {morning: "朝", noon: "昼", evening: "夕", bedtime: "眠前", waking: "起床時"};
function rxStructuredRow(line, row) {
  // What kind of medicine, when and how much: filled from the usage text by the server's rules, fixed by hand.
  const box = el("div", null, "rx-structured"), kind = el("select");
  kind.name = "line_kind"; kind.setAttribute("aria-label", "区分");
  kind.append(el("option", "区分（未設定）", null, {value: ""}));
  for (const [value, label] of Object.entries(RX_LINE_KINDS)) kind.append(el("option", label, null, {value}));
  kind.value = line.line_kind || "";
  const times = el("span", null, "rx-timings");
  for (const [value, label] of Object.entries(RX_TIMINGS)) {
    const wrap = el("label", null, "rx-timing"), check = el("input");
    check.type = "checkbox"; check.name = `timing-${value}`; check.checked = (line.timings || []).includes(value);
    wrap.append(check, el("span", label)); times.append(wrap);
  }
  const number = (name, label, value, step) => {
    const input = el("input"); input.type = "number"; input.name = name; input.min = name === "per_day" ? 1 : 0;
    if (step) input.step = step;
    input.placeholder = label; input.setAttribute("aria-label", label);
    if (value != null) input.value = value;
    return input;
  };
  const perDay = number("per_day", "1日の回数", line.per_day), quantity = number("daily_quantity", "1日の量", line.daily_quantity, "any");
  const unit = el("input"); unit.name = "quantity_unit"; unit.placeholder = "単位"; unit.setAttribute("aria-label", "単位"); unit.value = line.quantity_unit || "";
  const interval = number("interval_days", "間隔（日）", line.interval_days);
  const read = el("input"); read.type = "hidden"; read.name = "usage_read"; read.value = line.usage_read || "";
  for (const input of [kind, ...times.querySelectorAll("input"), perDay, quantity, unit, interval])
    input.addEventListener("input", () => { if ([kind, perDay, quantity, unit, interval].some(node => node.value) || times.querySelector("input:checked")) read.value = "manual"; });
  box.append(kind, times, perDay, quantity, unit, interval, read);
  row.append(box);
  return box;
}
async function rxReadUsage(row) {
  // The server reads the fixed spellings; the screen only shows what came back, and the person saves what they keep.
  const dose = row.querySelector('[name="dose"]')?.value || "", usageText = row.querySelector('[name="usage"]')?.value || "";
  if (!dose.trim() && !usageText.trim()) return;
  const data = await api("hc/pharmacy/usage", {dose, usage: usageText}).catch(() => null);
  if (!data || !row.isConnected) return;
  const read = data.read, kind = row.querySelector('[name="line_kind"]'), usageRead = row.querySelector('[name="usage_read"]');
  let filled = false;
  if (read.line_kind && kind && !kind.value) { kind.value = read.line_kind; filled = true; }
  for (const [value] of Object.entries(RX_TIMINGS)) {
    const check = row.querySelector(`[name="timing-${value}"]`);
    if (check && !check.checked && read.timings.includes(value)) { check.checked = true; filled = true; }
  }
  for (const [name, value] of [["per_day", read.per_day], ["daily_quantity", read.daily_quantity], ["interval_days", read.interval_days]]) {
    const input = row.querySelector(`[name="${name}"]`);
    if (input && !input.value && value != null) { input.value = value; filled = true; }
  }
  const unit = row.querySelector('[name="quantity_unit"]');
  if (unit && !unit.value && read.quantity_unit) { unit.value = read.quantity_unit; filled = true; }
  if (filled && usageRead) usageRead.value = "rule";
  const note = row.querySelector(".rx-unread");
  if (note) note.textContent = read.unread.length ? `読めなかった部分: ${read.unread.join("、")}` : "";
}
async function rxFillPeriodEnd(row) {
  // The server counts start + days - 1; the screen only shows what came back as the row's initial value.
  const started = row.querySelector('[name="started_on"]')?.value || "", days = row.querySelector('[name="days"]')?.value || "";
  const end = row.querySelector('[name="ended_on"]');
  if (!end || end.value || !started || !days) return;
  const kind = row.querySelector('[name="line_kind"]')?.value || "";
  if (["prn", "topical", "injection"].includes(kind)) return;  // lines outside the counting stay empty
  const data = await api("hc/pharmacy/period-end", {started_on: started, days}).catch(() => null);
  if (data?.ended_on && row.isConnected && !end.value) end.value = data.ended_on;
}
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
  const usageInput = inputs.querySelector('[name="usage"]');
  if (usageInput) usageInput.addEventListener("blur", () => rxReadUsage(row));
  for (const name of ["started_on", "days"]) {
    const input = inputs.querySelector(`[name="${name}"]`);
    if (input) input.addEventListener("input", () => rxFillPeriodEnd(row));
  }
  const unread = el("p", null, "hc-note rx-unread");
  row.append(unread);
  rxStructuredRow(line, row);
  const remove = el("button", "削除", "text-button"); remove.type = "button"; remove.onclick = () => row.remove();
  inputs.append(search, remove); row.append(inputs, picked, choices);
  return row;
}
function rxLines(form) {
  return [...form.querySelectorAll(".rx-line")].map(row => {
    const value = name => row.querySelector(`[name="${name}"]`).value.trim();
    const line = {drug_name: value("drug_name"), dose: value("dose"), usage: value("usage"), days: value("days") ? Number(value("days")) : null,
      line_kind: value("line_kind"),
      timings: [...row.querySelectorAll(".rx-timings input:checked")].map(check => check.name.replace("timing-", "")),
      per_day: value("per_day") ? Number(value("per_day")) : null,
      daily_quantity: value("daily_quantity") ? Number(value("daily_quantity")) : null,
      quantity_unit: value("quantity_unit"), interval_days: value("interval_days") ? Number(value("interval_days")) : null,
      usage_read: value("usage_read"),
                  started_on: value("started_on") || null, ended_on: value("ended_on") || null};
    if (row.dataset.code && row.dataset.name === line.drug_name) {line.code_system = row.dataset.system; line.drug_code = row.dataset.code;}
    return line;
  });
}
function rxForm(patientId, record, onSaved, copiedFrom = null) {
  const form = el("form", null, "hc-form"), message = el("p", null, "state-note"), lines = el("div");
  if (copiedFrom) {
    const notice = el("p", "処方の内容を写した下書きです。交付日は空いています。保存を押すまで台帳には何も書かれません。", "state-note");
    form.append(notice);
  }
  // The prescription input carries the patient's allergy causes where the entry happens.
  const notice = el("p", null, "hc-caution"); notice.hidden = true; form.append(notice);
  api("hc/patient", {patient: patientId}).then(data => {
    const lines = allergyLines(data.patient.allergies);
    if (lines.length) { notice.textContent = lines.join("　／　"); notice.hidden = false; }
  }).catch(() => {});
  // Picking a source the office already knows keeps spellings folded; free input still works.
  const wrap = el("div", null, "hc-field"), picked = el("div", null, "hc-inline");
  wrap.append(el("span", "過去の処方元から選ぶ", "hc-quiet"), picked); wrap.hidden = true;
  api("hc/pharmacy/sources", {patient: patientId}).then(data => {
    if (!form.isConnected) return;
    const seen = new Set(), ordered = [...(data.patient_items || []), ...(data.items || [])].filter(row => !row.merged_into && !seen.has(row.source_id) && seen.add(row.source_id));
    for (const source of ordered.slice(0, 12)) {
      const choice = el("button", [source.name, source.department].filter(Boolean).join(" · "), "text-button"); choice.type = "button";
      choice.onclick = () => {
        form.querySelector('[name="institution"]').value = source.name;
        form.querySelector('[name="department"]').value = source.department || "";
      };
      picked.append(choice);
    }
    if (picked.childElementCount) wrap.hidden = false;
  }).catch(() => {});
  for (const [key, label, type] of [["issued_on", "処方日（必須）", "date"], ["institution", "医療機関"], ["department", "診療科"], ["prescriber", "処方医"], ["note", "メモ", "textarea"]]) {
    form.append(field([key, label, type], record?.[key], "rx"));
    if (key === "department") form.append(wrap);
  }
  for (const line of record?.lines || [{}]) lines.append(rxLineRow(line));
  const more = el("button", "薬剤を追加", "text-button"); more.type = "button"; more.onclick = () => lines.append(rxLineRow());
  const save = el("button", record && !copiedFrom ? "保存" : "登録", "button button-primary");
  // One dosing start date for the sheet, copied into empty line rows; each line can differ afterwards.
  const masterWrap = el("div", null, "hc-field"), master = el("input");
  master.type = "date"; master.setAttribute("aria-label", "服用開始日（まとめて）");
  masterWrap.append(el("span", "服用開始日（入れると空の行すべてに入り、行ごとに変えられます）", "hc-quiet"), master);
  master.addEventListener("input", () => {
    for (const row of lines.querySelectorAll(".rx-line")) {
      const input = row.querySelector('[name="started_on"]');
      if (input && !input.value) { input.value = master.value; rxFillPeriodEnd(row); }
    }
  });
  form.append(el("h4", "薬剤"), masterWrap, lines, more, save, message);
  // The pharmacist confirms the dosing periods; editing dates or days afterwards drops the confirmation.
  if (record && !copiedFrom) {
    const state = el("div", null, "hc-inline");
    const label = el("span", record.period_confirmed_at ? "服用期間は確定済みです" : "服用期間は確定待ちです",
                     record.period_confirmed_at ? "hc-quiet" : "hc-caution");
    state.append(label);
    if (!record.period_confirmed_at && !record.voided_at) {
      const go = el("button", "服用期間を確定する（薬剤師）", "text-button"); go.type = "button";
      go.onclick = async () => {
        go.disabled = true;
        try {
          await hcPost("pharmacy/prescription.confirm-periods", {id: record.prescription_id, expected_version: record.version});
          await onSaved(record);
        } catch (error) { fail(error); go.disabled = false; }
      };
      state.append(go);
    }
    form.append(state);
  }
  let current = record && !copiedFrom ? record : null;
  form.onsubmit = async event => {
    event.preventDefault(); save.disabled = true; message.textContent = "";
    for (const node of form.querySelectorAll(".invalid")) node.classList.remove("invalid");
    const values = {issued_on: form.querySelector('[name="issued_on"]').value, institution: form.querySelector('[name="institution"]').value,
                    department: form.querySelector('[name="department"]').value,
                    prescriber: form.querySelector('[name="prescriber"]').value, note: form.querySelector('[name="note"]').value, lines: rxLines(form)};
    let data;
    try {
      data = current ? await hcPost("pharmacy/prescription.update", {id: current.prescription_id, values, expected_version: current.version})
                     : await hcPost("pharmacy/prescription.create", {values: {...values, patient_id: patientId, ...(copiedFrom ? {copied_from: copiedFrom} : {})}});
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
  // One 服用期間 column holds both dates, so the headings match the cells.
  const labels = [...RX_LINE.slice(0, 4).map(([, label]) => label.replace("（必須）", "")), "服用期間", "区分"];
  const {table, body} = rowTable(labels);
  for (const line of lines) {
    const row = el("tr");
    // Each cell names its field, which phones show in place of the hidden column headings.
    const period = line.started_on || line.ended_on ? `${line.started_on ? dayLabel(line.started_on) : ""}〜${line.ended_on ? dayLabel(line.ended_on) : ""}` : "";
    const kind = line.line_kind ? RX_LINE_KINDS[line.line_kind] || "" : "未設定";
    [line.drug_name, line.dose, line.usage, line.days ? `${line.days}日分` : "", period, kind].forEach((value, index) => {
      const cell = el("td", value || "—", value ? null : "hc-none"); cell.dataset.label = labels[index]; row.append(cell);
    });
    body.append(row);
  }
  table.classList.add("rx-table");
  return table;
}
function rxSummary(rx) {
  const box = el("div", null, "rx-summary"), head = el("div", null, "rx-head");
  head.append(el("b", dayLabel(rx.issued_on)), el("span", [rx.institution, rx.department, rx.prescriber].filter(Boolean).join(" · ") || "医療機関・処方医は未登録", "hc-quiet"));
  if (rx.voided_at) head.append(el("span", `取消し（${RX_VOID_KINDS[rx.void_kind] || rx.void_kind}）`, "hc-caution"));
  box.append(head, rxTable(rx.lines));
  if (rx.note) box.append(el("p", rx.note, "hc-note"));
  return box;
}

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

// A void keeps the row readable: the reason and the actor are part of the history, and undoing needs a note too.
const RX_VOID_KINDS = {wrong_patient: "患者の取り違え", entry_error: "入力の誤り", reissued: "出し直しで不要", duplicate: "二重の登録", other: "その他"};
function rxVoidForm(rx, refresh) {
  const box = el("div", null, "hc-inline"), kind = el("select");
  for (const [value, label] of Object.entries(RX_VOID_KINDS)) kind.append(el("option", label, null, {value}));
  const note = el("input"); note.placeholder = "理由のメモ（「その他」では必須）"; note.setAttribute("aria-label", "理由のメモ");
  const go = el("button", "取消しを確定", "button"); go.type = "button";
  go.onclick = async () => {
    if (!confirm(`${dayLabel(rx.issued_on)}の処方を取り消しますか？行は残り、見込み日やお知らせの計算から外れます。`)) return;
    go.disabled = true;
    try {
      await hcPost("pharmacy/prescription.void", {id: rx.prescription_id, kind: kind.value, note: note.value.trim(), expected_version: rx.version});
      await refresh();
    } catch (error) { fail(error); go.disabled = false; }
  };
  box.append(kind, note, go);
  return box;
}
function rxRestore(rx, refresh) {
  const box = el("div", null, "hc-inline"), note = el("input");
  note.placeholder = "戻す理由（必須）"; note.setAttribute("aria-label", "戻す理由");
  const go = el("button", "取消しを戻す", "button"); go.type = "button";
  go.onclick = async () => {
    go.disabled = true;
    try {
      await hcPost("pharmacy/prescription.restore", {id: rx.prescription_id, note: note.value.trim(), expected_version: rx.version});
      await refresh();
    } catch (error) { fail(error); go.disabled = false; }
  };
  box.append(note, go);
  return box;
}
async function rxCopy(rx, format, position) {
  // The server writes the output record first; without the record no text comes back.
  const data = await hcPost("pharmacy/prescription.copy-text", {id: rx.prescription_id, format, position});
  const text = data.record.text;
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return text;  // browsers that refuse the clipboard get a selectable box instead
  }
}
function rxCopyButtons(rx, refresh) {
  const box = el("div", null, "hc-inline");
  const copy = async (format, position, button) => {
    button.disabled = true;
    try {
      const copied = await rxCopy(rx, format, position);
      if (copied === true) { button.textContent = "写しました"; setTimeout(() => { button.textContent = button.dataset.label; button.disabled = false; }, 1500); }
      else {
        const area = el("textarea", null, "hc-copybox"); area.value = copied; area.rows = 6; area.readOnly = true;
        box.append(el("p", "クリップボードに入れられませんでした。枠の文字を選んで写してください。", "state-note"), area);
        area.focus(); area.select();
        button.disabled = false;
      }
    } catch (error) { fail(error); button.disabled = false; }
  };
  for (const [format, label] of [["full", "全体を写す"], ["diff", "前回との違いを写す"]]) {
    const button = el("button", label, "text-button"); button.type = "button"; button.dataset.label = label;
    button.onclick = () => copy(format, null, button);
    box.append(button);
  }
  (rx.lines || []).forEach((line, index) => {
    const button = el("button", `「${line.drug_name}」だけ写す`, "text-button"); button.type = "button"; button.dataset.label = `「${line.drug_name}」だけ写す`;
    button.onclick = () => copy("line", index + 1, button);
    box.append(button);
  });
  return box;
}
function rxDraftFrom(rx, patientId, refresh) {
  // Any row of the history opens as a draft with an empty issue date; nothing is saved until the person saves it.
  const box = el("div", null, "hc-inline");
  const go = el("button", "この処方から作る", "text-button"); go.type = "button";
  go.onclick = () => {
    const area = el("div");
    const draft = {...rx, issued_on: "", prescription_id: undefined, version: undefined, voided_at: null, copied_from: rx.prescription_id};
    area.append(rxForm(patientId, {...draft, lines: rx.lines.map(line => ({...line}))}, refresh, rx.prescription_id));
    box.replaceChildren(area);
  };
  box.append(go);
  return box;
}
const COVERAGE_METHODS = {card: "被保険者証", online: "オンラインの資格確認", hearing: "本人や家族から聞いた", facility: "施設からの情報", other: "その他"};
function coverageForm(patientId, onSaved) {
  // Clerk-level staff register it; the kind and period decide the insurance of each day, never an assumption.
  const form = el("form", null, "hc-form"), message = el("p", null, "state-note");
  const kind = el("select", null, null, {name: "kind"});
  kind.append(el("option", "医療保険", null, {value: "medical"}), el("option", "介護保険", null, {value: "care"}));
  kind.value = "care";
  const level = el("select", null, null, {name: "care_level"});
  for (const value of ["", "要支援1", "要支援2", "要介護1", "要介護2", "要介護3", "要介護4", "要介護5"])
    level.append(el("option", value || "（介護の区分なし）", null, {value}));
  const method = el("select", null, null, {name: "confirmed_method"});
  for (const [value, label] of Object.entries(COVERAGE_METHODS)) method.append(el("option", label, null, {value}));
  const fields = [["started_on", "適用の開始日（必須）", "date"], ["ended_on", "適用の終了日（続いているなら空）", "date"],
                  ["cert_valid_until", "認定の有効期間の終了日（任意）", "date"], ["confirmed_on", "確認した日（必須）", "date"]];
  const inputs = {};
  form.append(el("h4", "保険の登録"));
  const row1 = el("div", null, "hc-inline");
  row1.append(el("label", "保険の別"), kind, el("label", "介護の区分"), level, el("label", "確認の方法"), method);
  form.append(row1);
  for (const [name, label, type] of fields) {
    const input = el("input", null, null, {type, name}); inputs[name] = input;
    form.append(el("label", label), input);
  }
  const note = el("input", null, null, {type: "text", name: "note", maxlength: 200, placeholder: "メモ（任意）"});
  form.append(note);
  const save = el("button", "登録", "button button-primary"); save.type = "submit";
  form.append(save, message);
  form.onsubmit = async event => {
    event.preventDefault();
    save.disabled = true;
    try {
      const values = {patient_id: patientId, kind: kind.value, care_level: kind.value === "care" ? level.value : "",
                      confirmed_method: method.value, note: note.value.trim()};
      for (const name of Object.keys(inputs)) values[name] = inputs[name].value;
      await hcPost("pharmacy/coverage.create", {values});
      form.remove();
      if (onSaved) await onSaved();
    } catch (error) { fail(error); message.textContent = error.message; save.disabled = false; }
  };
  return form;
}
async function coverageBlock(patientId, reload, current) {
  const box = el("div", null, "hc-coverage");
  const data = await api("hc/pharmacy/coverages", {patient: patientId}).catch(() => null);
  if (!current() || !data) return box;
  box.append(el("h4", "保険"));
  if (!data.items.length) box.append(el("p", "保険の登録はまだありません。登録がない日は「未登録」のまま出し、決め込みません。", "hc-quiet"));
  for (const row of data.items) {
    const line = el("div", null, "hc-inline");
    const period = `${row.started_on} 〜 ${row.ended_on || "（続いている）"}`;
    const level = row.care_level ? `・${row.care_level}` : "";
    line.append(el("span", `${data.kinds[row.kind] || row.kind}${level}：${period}`));
    if (row.cert_valid_until) line.append(el("span", `認定は${row.cert_valid_until}まで`, "hc-quiet"));
    if (!row.ended_on) {
      const end = el("button", "終了日を入れる", "text-button"); end.type = "button";
      end.onclick = async () => {
        const day = prompt("適用の終了日（YYYY-MM-DD）");
        if (day === null) return;
        end.disabled = true;
        try {
          await hcPost("pharmacy/coverage.update", {id: row.coverage_id, values: {ended_on: day.trim()}, expected_version: row.version});
          await reload();
        } catch (error) { fail(error); end.disabled = false; }
      };
      line.append(end);
    }
    box.append(line);
  }
  const add = el("button", "＋ 保険の期間を登録する", "text-button"); add.type = "button";
  add.onclick = () => { add.replaceWith(coverageForm(patientId, reload)); };
  box.append(add);
  box.append(await countExceptionBlock(patientId, reload, current));
  return box;
}

// 「回数の例外: あり」の印（末期の悪性腫瘍等で医療保険の週2回・月8回の例外がある人）。病名からは判定しない。
async function countExceptionBlock(patientId, reload, current) {
  const box = el("div");
  const data = await api("hc/pharmacy/count-exceptions", {patient: patientId}).catch(() => null);
  if (!current() || !data) return box;
  box.append(el("h4", "回数の例外"));
  const open = data.items.filter(row => !row.ended_on);
  if (!open.length) box.append(el("p", "回数の例外の印はありません。", "hc-quiet"));
  for (const row of data.items) {
    const line = el("div", null, "hc-inline");
    line.append(el("span", `回数の例外: あり（${row.started_on} 〜 ${row.ended_on || "（続いている）"}）${row.note ? ` — ${row.note}` : ""}`));
    if (!row.ended_on) {
      const end = el("button", "終了日を入れる", "text-button"); end.type = "button";
      end.onclick = async () => {
        const day = prompt("例外の終了日（YYYY-MM-DD）");
        if (day === null) return;
        end.disabled = true;
        try {
          await hcPost("pharmacy/count-exception.end", {id: row.exception_id, ended_on: day.trim(), expected_version: row.version});
          await reload();
        } catch (error) { fail(error); end.disabled = false; }
      };
      line.append(end);
    }
    box.append(line);
  }
  const add = el("button", "＋ 回数の例外を付ける", "text-button"); add.type = "button";
  add.onclick = async () => {
    const started = prompt("例外の開始日（YYYY-MM-DD）。末期の悪性腫瘍・麻薬注射・中心静脈栄養など、医療保険で週2回かつ月8回までの例外がある人だけに付けます");
    if (started === null) return;
    const note = prompt("根拠のメモ（任意）") || "";
    add.disabled = true;
    try {
      await hcPost("pharmacy/count-exception.create", {patient: patientId, values: {started_on: started.trim(), ended_on: "", note: note.trim()}});
      await reload();
    } catch (error) { fail(error); add.disabled = false; }
  };
  box.append(add);
  return box;
}

hc.modules.pharmacy = {
  // The register section: prescriptions as rows that open to their edit form, newest first.
  patient(patientId, current) {
    const previsit = registerSection("訪問前の1枚", async (box, reload) => {
      const data = await api("hc/pharmacy/previsit-sheet", {patient: patientId}).catch(() => null);
      if (!current()) return;
      if (!data) {box.replaceChildren(el("p", "訪問前の1枚を読み込めませんでした。", "state-note")); return;}
      const sheet = data.sheet, nodes = [];
      const diff = sheet.prescription_diff || {};
      const diffStates = {none: "処方の記録がまだありません", first_only: "最初の処方だけがあります。前回との違いはまだ出ません",
                          no_change: "前回の処方から変わりはありません", ok: ""};
      nodes.push(el("h4", "前回の処方との違い"));
      if (diff.state !== "ok") nodes.push(el("p", diffStates[diff.state] || "", "hc-quiet"));
      for (const item of diff.items || [])
        nodes.push(el("p", typeof item === "string" ? item : JSON.stringify(item), "hc-quiet"));
      nodes.push(el("h4", "次の予定の目安"));
      nodes.push(el("p", sheet.expected_next ? `${sheet.expected_next}` : "目安はまだ出ません", "hc-quiet"));
      nodes.push(el("h4", "前回からの持ち越し"));
      const carry = sheet.carryover || {};
      if (!carry.items || !carry.items.length) nodes.push(el("p", carry.state === "none" ? "確定した訪問の記録がまだありません" : "該当なし", "hc-quiet"));
      for (const item of carry.items || []) nodes.push(el("p", `${item.label}: ${item.text}`, "hc-quiet"));
      if (sheet.note) nodes.push(el("p", sheet.note, "hc-quiet"));
      box.replaceChildren(...nodes);
    });
    const prescriptions = registerSection("処方", async (box, reload) => {
      const data = await api("hc/pharmacy/prescriptions", {patient: patientId}).catch(error => {if (box.childElementCount) throw error; return null;});
      if (!current()) return;
      if (!data) {box.replaceChildren(el("p", "処方の記録を読み込めませんでした。", "state-note")); return;}
      const {table, body} = rowTable(["処方日", "医療機関", "処方医", "薬剤"]);
      const rxRow = rx => {
        const cells = [dayLabel(rx.issued_on), rx.institution, rx.prescriber, el("span", rx.lines.map(line => line.drug_name).join("、"), "hc-clip")];
        if (rx.voided_at) {
          cells[0] = `${dayLabel(rx.issued_on)}（取消し：${RX_VOID_KINDS[rx.void_kind] || rx.void_kind}）`;
          return expandRow(cells, () => {
            const box = el("div");
            box.append(el("p", `取消し：${RX_VOID_KINDS[rx.void_kind] || rx.void_kind}${rx.void_note ? ` — ${rx.void_note}` : ""}`, "hc-caution"), rxSummary(rx), rxCopyButtons(rx, reload), rxRestore(rx, reload));
            if (rx.void_kind === "wrong_patient") {
              // Re-entry to the right patient: both names are confirmed side by side before the draft opens.
              const row = el("div", null, "hc-inline"), picker = el("select");
              picker.append(el("option", "正しい患者を選ぶ", null, {value: ""}));
              for (const entry of ledgerPatients()) if (entry.patient_id !== patientId)
                picker.append(el("option", entry.name, null, {value: entry.patient_id}));
              const open = el("button", "この患者へ下書きを作る", "text-button"); open.type = "button";
              open.onclick = () => {
                const target = ledgerPatients().find(entry => entry.patient_id === Number(picker.value));
                if (!target) return;
                const source = ledgerPatients().find(entry => entry.patient_id === patientId);
                if (!confirm(`元の患者: ${source?.name || patientId}（ID ${patientId}）\n写す先の患者: ${target.name}（ID ${target.patient_id}）\nこの2人で合っていますか？`)) return;
                box.append(rxForm(target.patient_id, {...rx, issued_on: ""}, reload, rx.prescription_id));
                open.disabled = true;
              };
              row.append(picker, open);
              box.append(el("h4", "患者の取り違え: 正しい患者へ写し直す"), row);
            }
            return box;
          }, 4);
        }
        return expandRow(cells, () => {
          const box = el("div");
          box.append(rxForm(patientId, rx, reload), el("h4", "写す・下書きに使う"), rxCopyButtons(rx, reload), rxDraftFrom(rx, patientId, reload),
                     el("h4", "この処方を取り消す"), rxVoidForm(rx, reload));
          return box;
        }, 4);
      };
      if (!data.items.length) body.append(emptyRow("処方の記録はまだありません。", 4));
      // Folded-spelling candidates only ever list: merging is a deliberate write with a reason, and can be undone.
      const merging = api("hc/pharmacy/sources").then(found => {
        if (!(found.candidates || []).length) return null;
        const detail = el("details", null, "hc-note");
        detail.append(el("summary", `同じ処方元かもしれない表記が${found.candidates.length}組あります`));
        for (const pair of found.candidates) {
          const line = el("div", null, "hc-inline");
          const go = el("button", "1つにまとめる", "text-button"); go.type = "button";
          go.onclick = async () => {
            const note = prompt(`「${pair.from.name}」を「${pair.into.name}」にまとめる理由（必須）`);
            if (note === null) return;
            go.disabled = true;
            try {
              await hcPost("pharmacy/source.merge", {from: pair.from.source_id, into: pair.into.source_id, note: note.trim(), expected_version: pair.from.version});
              await reload();
            } catch (error) { fail(error); go.disabled = false; }
          };
          line.append(el("span", `${pair.from.name}${pair.from.department ? `（${pair.from.department}）` : ""} → ${pair.into.name}${pair.into.department ? `（${pair.into.department}）` : ""}`), go);
          detail.append(line);
        }
        return detail;
      }).catch(() => null);
      const coverage = await coverageBlock(patientId, reload, current);
      const mergeCandidates = await merging;
      if (!current()) return;
      box.replaceChildren(...[mergeCandidates, coverage].filter(Boolean), table, historyPages(body, data, rxRow, offset => api("hc/pharmacy/prescriptions", {patient: patientId, offset}), "以前の処方を表示", current));
    }, {label: "＋ 処方を登録する", form: added => rxForm(patientId, null, added)});
    const requirements = registerSection("算定の確認", async (box, reload) => {
      const month = siteToday().slice(0, 7);
      const data = await api("hc/pharmacy/requirements", {patient: patientId, month}).catch(() => null);
      if (!current()) return;
      if (!data) {box.replaceChildren(el("p", "算定の確認を読み込めませんでした。", "state-note")); return;}
      const req = data.requirements, nodes = [];
      nodes.push(el("p", `${month} の確認の目安です。回数の数え方や届出の要否は、一次資料で確かめるまで目安として出します。`, "hc-quiet"));
      if (!req.items.length) nodes.push(el("p", "確認することがありません。", "state-note"));
      for (const item of req.items)
        nodes.push(el("p", item.label, item.level === "confirm" ? "hc-caution" : "hc-quiet"));
      const candidates = req.building_candidates || [];
      const open = candidates.filter(candidate => candidate.confirmed === null);
      if (open.length) {
        nodes.push(el("h4", "同じ建物の可能性のある患者"));
        for (const candidate of open) {
          const row = el("div", null, "hc-inline");
          row.append(el("span", candidate.name));
          const yes = el("button", "同じ建物", "text-button"); yes.type = "button";
          const no = el("button", "別の建物", "text-button"); no.type = "button";
          const answer = answerValue => async () => {
            if (!confirm(`${candidate.name} はこの患者と${answerValue ? "同じ" : "別の"}建物にいる、で合っていますか？`)) return;
            try {
              await hcPost("pharmacy/building.confirm", {patient_a: Math.min(patientId, candidate.patient_id),
                patient_b: Math.max(patientId, candidate.patient_id), same_building: answerValue, note: "",
                expected_version: candidate.confirmation_version || 0});
              await reload();
            } catch (error) {fail(error);}
          };
          yes.onclick = answer(true); no.onclick = answer(false);
          row.append(yes, no);
          nodes.push(row);
        }
      }
      nodes.push(el("p", "確かめるだけで、請求の判断は人が行います。", "hc-quiet"));
      box.replaceChildren(...nodes);
    });
    const RECORD_LABELS = {adherence: "服用の状況", storage: "保管の状況", leftover: "残薬", concurrent: "併用している薬・食品",
      condition_change: "体調の変化", interactions: "相互作用の確かめ", support: "服用の支援", guidance: "指導の内容",
      consultation: "相談・連絡", points: "留意点", patient_specific: "患者個別の確認結果（確定に必須）"};
    const visitRecords = registerSection("訪問の記録", async (box, reload) => {
      const data = await api("hc/pharmacy/visit-records", {patient_id: patientId}).catch(() => null);
      if (!current()) return;
      if (!data) {box.replaceChildren(el("p", "訪問の記録を読み込めませんでした。", "state-note")); return;}
      const rows = [];
      for (const record of data.records) {
        const entry = el("div", null, "hc-absence");
        const head = el("div", null, "hc-inline");
        head.append(el("span", `${dayLabel((record.visit_date || "").slice(0, 10)) || `記録 ${record.record_id}`}`),
                    el("span", record.status === "confirmed" ? "確定" : "下書き", record.status === "confirmed" ? "hc-quiet" : "hc-caution"));
        entry.append(head);
        const bits = Object.entries(RECORD_LABELS).filter(([key]) => record[key]).map(([key, label]) => `${label}: ${record[key]}`);
        if (record.leftover_none) bits.push("残薬: なし");
        if (bits.length) entry.append(el("p", bits.join("。"), "hc-quiet"));
        const actions = el("div", null, "hc-actions");
        if (record.status === "draft") {
          const confirmButton = el("button", "確定する（薬剤師）", "btn"); confirmButton.type = "button";
          confirmButton.onclick = async () => {
            if (!record.patient_specific) {fail(new Error("患者個別の確認結果を入れてから確定してください。")); return;}
            if (!confirm("この記録を確定します。確定した記録は書き換わらず、あとの修正は訂正として残ります。よろしいですか？")) return;
            try {
              await hcPost("pharmacy/visit-record.confirm", {id: record.record_id, expected_version: record.version});
              await reload();
            } catch (error) {fail(error);}
          };
          const editButton = el("button", "直す", "text-button"); editButton.type = "button";
          editButton.onclick = () => entry.append(visitRecordForm(patientId, record, reload));
          actions.append(confirmButton, editButton);
        } else {
          const correctButton = el("button", "訂正する", "text-button"); correctButton.type = "button";
          correctButton.onclick = () => entry.append(visitRecordForm(patientId, record, reload, true));
          actions.append(correctButton);
        }
        entry.append(actions);
        rows.push(entry);
      }
      if (!rows.length) rows.push(el("p", "訪問の記録はまだありません。確定は薬剤師だけができ、確定した記録は訂正でしか変わりません。", "state-note"));
      box.replaceChildren(...rows);
    }, {label: "＋ 訪問の記録を書く", form: added => visitRecordForm(patientId, null, added)});
    const reports = registerSection("医師・ケアマネジャーへの報告", async (box, reload) => {
      const [data, recordsData] = await Promise.all([
        api("hc/pharmacy/reports", {patient_id: patientId}).catch(() => null),
        api("hc/pharmacy/visit-records", {patient_id: patientId}).catch(() => null)]);
      if (!current()) return;
      if (!data) {box.replaceChildren(el("p", "報告の記録を読み込めませんでした。", "state-note")); return;}
      const METHOD_LABELS = {hand: "手渡し", fax: "FAX", mail: "郵送", electronic: "電磁的方法", other: "その他"};
      const rows = [];
      const confirmedRecords = (recordsData?.records || []).filter(record => record.status === "confirmed");
      for (const report of data.reports) {
        const entry = el("div", null, "hc-absence"), head = el("div", null, "hc-inline");
        head.append(el("span", `${report.recipient_kind === "physician" ? "医師" : "ケアマネジャー"}${report.recipient ? `: ${report.recipient}` : ""}`),
                    el("span", report.provided_on ? `${dayLabel(report.provided_on)}に提供（${METHOD_LABELS[report.provided_method] || report.provided_method}）`
                      : report.status === "confirmed" ? "確定・未提供" : "下書き", "hc-quiet"));
        entry.append(head);
        const actions = el("div", null, "hc-actions"), state = el("span", "", "hc-quiet");
        if (report.status === "draft") {
          const confirmButton = el("button", "確定する（薬剤師）", "btn"); confirmButton.type = "button";
          confirmButton.onclick = async () => {
            try {
              await hcPost("pharmacy/report.confirm", {id: report.report_id, expected_version: report.version});
              await reload();
            } catch (error) {state.textContent = error.message;}
          };
          actions.append(confirmButton);
        } else if (!report.provided_on) {
          const print = el("button", "書面を開く", "text-button"); print.type = "button";
          print.onclick = async () => {
            const doc = await api("hc/pharmacy/report-document", {id: report.report_id}).catch(() => null);
            if (!doc) {state.textContent = "書面を読み込めませんでした。"; return;}
            const win = window.open("", "_blank");
            if (win) {win.document.write(doc.document); win.document.close();}
          };
          const provided = el("button", "提供したことを記録", "text-button"); provided.type = "button";
          provided.onclick = async () => {
            const method = prompt("方法を選んでください（1: 手渡し、2: FAX、3: 郵送、4: 電磁的方法、5: その他）", "2");
            const methods = {1: "hand", 2: "fax", 3: "mail", 4: "electronic", 5: "other"};
            if (!methods[method]) return;
            const day = prompt("提供した日（YYYY-MM-DD）", siteToday());
            if (!day) return;
            try {
              await hcPost("pharmacy/report.provided", {id: report.report_id, expected_version: report.version,
                values: {provided_method: methods[method], provided_on: day}});
              await reload();
            } catch (error) {state.textContent = error.message;}
          };
          actions.append(print, provided);
        }
        entry.append(actions, state);
        rows.push(entry);
      }
      if (confirmedRecords.length) {
        const draftRow = el("div", null, "hc-inline");
        const recordPicker = el("select");
        recordPicker.append(el("option", "どの記録から作るか選ぶ", null, {value: ""}));
        for (const record of confirmedRecords) {
          const node = el("option", `記録 ${record.record_id}（${dayLabel((record.visit_date || "").slice(0, 10)) || ""}）`);
          node.value = String(record.record_id); recordPicker.append(node);
        }
        const kindPicker = el("select");
        kindPicker.append(el("option", "医師", null, {value: "physician"}), el("option", "ケアマネジャー", null, {value: "caremanager"}));
        const recipientInput = el("input"); recipientInput.placeholder = "相手の名前・施設（100字まで）"; recipientInput.maxLength = 100;
        const draftButton = el("button", "報告の下書きを作る", "btn"); draftButton.type = "button";
        const state = el("span", "", "hc-quiet");
        draftButton.onclick = async () => {
          if (!recordPicker.value) {state.textContent = "記録を選んでください。"; return;}
          try {
            await hcPost("pharmacy/report.draft", {record_id: parseInt(recordPicker.value, 10), recipient_kind: kindPicker.value,
              recipient: recipientInput.value});
            await reload();
          } catch (error) {state.textContent = error.message;}
        };
        draftRow.append(recordPicker, kindPicker, recipientInput, draftButton, state);
        rows.push(el("h4", "新しい報告"), draftRow);
      }
      if (!rows.length) rows.push(el("p", "確定した訪問の記録から報告を作れます。提供の事実だけを記録し、送信は人が行います。", "state-note"));
      box.replaceChildren(...rows);
    });
    const carePlans = registerSection("薬学的管理指導計画", async (box, reload) => {
      const data = await api("hc/pharmacy/care-plans", {patient_id: patientId}).catch(() => null);
      if (!current()) return;
      if (!data) {box.replaceChildren(el("p", "計画の記録を読み込めませんでした。", "state-note")); return;}
      const rows = [];
      const materials = await api("hc/pharmacy/care-plan-materials", {patient: patientId}).catch(() => null);
      if (materials && materials.materials) {
        const bits = [];
        if (!materials.materials.conditions.length) bits.push("病名: 未登録");
        if (!materials.materials.prescriptions.length) bits.push("処方: 未登録");
        if (!materials.materials.coverage) bits.push("保険: 未登録");
        if (!materials.materials.pharmacists.length) bits.push("担当の薬剤師: 未登録");
        if (bits.length) rows.push(el("p", `台帳にない材料があります（${bits.join("・")}）。空のままにし、推測では埋めません。`, "hc-quiet"));
      }
      for (const plan of data.plans || []) {
        const entry = el("div", null, "hc-absence"), head = el("div", null, "hc-inline");
        head.append(el("span", `${plan.valid_from ? dayLabel(plan.valid_from) : "期間の始まり 未入力"}から`),
                    el("span", plan.status === "confirmed" ? "確定" : "下書き", plan.status === "confirmed" ? "hc-quiet" : "hc-caution"));
        if (plan.disease) head.append(el("span", plan.disease, "hc-quiet"));
        entry.append(head);
        const bits = [["policy", "方針"], ["management", "管理"], ["guidance", "指導"], ["frequency", "頻度"]]
          .filter(([key]) => plan[key]).map(([key, label]) => `${label}: ${plan[key]}`);
        if (bits.length) entry.append(el("p", bits.join("。"), "hc-quiet"));
        const actions = el("div", null, "hc-actions"), state = el("span", "", "hc-quiet");
        if (plan.status === "draft") {
          const editButton = el("button", "直す", "text-button"); editButton.type = "button";
          editButton.onclick = () => entry.append(carePlanForm(patientId, plan, reload));
          const confirmButton = el("button", "確定する（薬剤師）", "btn"); confirmButton.type = "button";
          confirmButton.onclick = async () => {
            if (!confirm("この計画を確定します。確定した版だけが書類として出せます。よろしいですか？")) return;
            try {
              await hcPost("pharmacy/care-plan.confirm", {id: plan.plan_id, expected_version: plan.version});
              await reload();
            } catch (error) {state.textContent = error.message;}
          };
          actions.append(editButton, confirmButton);
        } else {
          const reviseButton = el("button", "見直す", "text-button"); reviseButton.type = "button";
          reviseButton.onclick = () => entry.append(carePlanForm(patientId, plan, reload, true));
          actions.append(reviseButton);
        }
        const print = el("button", plan.status === "confirmed" ? "書面を出す" : "下書きの書面を出す", "text-button"); print.type = "button";
        print.onclick = async () => {
          try {
            const doc = await hcPost("pharmacy/care-plan-document.issue", {patient: patientId, draft: plan.status !== "confirmed"});
            const win = window.open("", "_blank");
            if (win) {win.document.write(doc.document.html || doc.document); win.document.close();}
          } catch (error) {state.textContent = error.message;}
        };
        actions.append(print);
        entry.append(actions, state);
        rows.push(entry);
      }
      if (!data.plans || !data.plans.length) rows.push(el("p", "計画はまだありません。確定は薬剤師だけができます。", "state-note"));
      box.replaceChildren(...rows);
    }, {label: "＋ 計画を作る", form: added => carePlanForm(patientId, null, added)});
    return [previsit, prescriptions, requirements, visitRecords, reports, carePlans];
  },
  // The visit-sheet card: today's insurance first (unregistered stays unregistered), then the latest prescriptions.
  sheet(part) {
    const kindNames = {medical: "医療保険", care: "介護保険"};
    const nodes = [];
    if ("coverage" in part) {
      const coverage = part.coverage;
      const level = coverage && coverage.care_level ? `（${coverage.care_level}）` : "";
      nodes.push(el("p", coverage ? `保険: ${kindNames[coverage.kind] || coverage.kind}${level}` : "保険: 未登録", "hc-quiet"));
      if (part.count_exception) nodes.push(el("p", "回数の例外: あり", "hc-caution"));
    }
    nodes.push(...part.prescriptions.map(rxSummary));
    return card(part.label, nodes.length ? nodes : [el("p", "処方の記録はまだありません。", "hc-quiet")]);
  },
};
