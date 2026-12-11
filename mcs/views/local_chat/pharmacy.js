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
  const save = el("button", record ? "保存" : "登録", "button button-primary");
  form.append(el("h4", "薬剤"), lines, more, save, message);
  let current = record;
  form.onsubmit = async event => {
    event.preventDefault(); save.disabled = true; message.textContent = "";
    for (const node of form.querySelectorAll(".invalid")) node.classList.remove("invalid");
    const values = {issued_on: form.querySelector('[name="issued_on"]').value, institution: form.querySelector('[name="institution"]').value,
                    department: form.querySelector('[name="department"]').value,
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
hc.modules.pharmacy = {
  // The register section: prescriptions as rows that open to their edit form, newest first.
  patient(patientId, current) {
    return registerSection("処方", async (box, reload) => {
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
            box.append(el("p", `取消し：${RX_VOID_KINDS[rx.void_kind] || rx.void_kind}${rx.void_note ? ` — ${rx.void_note}` : ""}`, "hc-caution"), rxSummary(rx), rxRestore(rx, reload));
            return box;
          }, 4);
        }
        return expandRow(cells, () => {
          const box = el("div");
          box.append(rxForm(patientId, rx, reload), el("h4", "この処方を取り消す"), rxVoidForm(rx, reload));
          return box;
        }, 4);
      };
      if (!data.items.length) body.append(emptyRow("処方の記録はまだありません。", 4));
      // Folded-spelling candidates only ever list: merging is a deliberate write with a reason, and can be undone.
      api("hc/pharmacy/sources").then(found => {
        if (!current() || !(found.candidates || []).length) return;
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
        box.prepend(detail);
      }).catch(() => {});
      box.replaceChildren(table, historyPages(body, data, rxRow, offset => api("hc/pharmacy/prescriptions", {patient: patientId, offset}), "以前の処方を表示", current));
    }, {label: "＋ 処方を登録する", form: added => rxForm(patientId, null, added)});
  },
  // The visit-sheet card: the latest prescriptions with their drugs as a table.
  sheet(part) {
    const nodes = part.prescriptions.map(rxSummary);
    return card(part.label, nodes.length ? nodes : [el("p", "処方の記録はまだありません。", "hc-quiet")]);
  },
};
