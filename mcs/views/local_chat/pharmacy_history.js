"use strict";
// Only the server may format a copy, and only after its output event has been stored.
// New prescriptions are registered from a wide screen: a full prescription is multi-line entry where a mistake
// reaches the patient. Narrow screens keep reading and correction. Lightweight entries hide by CSS, which reacts
// to rotation live; a heavy draft form is not built at all while the screen is narrow.
const rxNarrowScreen = () => globalThis.matchMedia?.("(max-width: 699px)")?.matches;
const RX_MOBILE_NOTE = "新しい処方の登録は、画面の広い端末で行えます。処方の参照と訂正はこの画面で行えます。";
function rxTable(lines) {
  // One 服用期間 column holds both dates, so the headings match the cells.
  const labels = [...RX_LINE.slice(0, 4).map(([, label]) => label.replace("（必須）", "")), "服用期間", "区分"];
  const {table, body} = rowTable(labels, {label: "処方薬と服用期間", className: "rx-table"});
  for (const line of lines) {
    const row = el("tr", null, "", {role: "row"});
    // Each cell names its field, which phones show in place of the hidden column headings.
    const period = line.started_on || line.ended_on ? `${line.started_on ? dayLabel(line.started_on) : ""}〜${line.ended_on ? dayLabel(line.ended_on) : ""}` : "";
    const kind = line.line_kind ? RX_LINE_KINDS[line.line_kind] || "" : "未設定";
    [line.drug_name, line.dose, line.usage, line.days ? `${line.days}日分` : "", period, kind].forEach((value, index) => {
      const more = [];
      if (index === 0 && line.drug_code) more.push("コード " + line.drug_code);
      if (index === 0) {
        const marks = [line.one_pack && "一包化", line.mixing && "混合"].filter(Boolean);
        if (marks.length) more.push("指示　" + marks.join("・"));
        if (line.comment) more.push("コメント　" + line.comment);
      }
      if (index === 2) {
        if (line.timings?.length) more.push(Object.keys(RX_TIMINGS).filter(key => line.timings.includes(key)).map(key => RX_TIMINGS[key]).join("・"));
        if (line.per_day) more.push(`1日${line.per_day}回`);
        if (line.daily_quantity) more.push(`1日量 ${line.daily_quantity}${line.quantity_unit || ""}`);
        if (line.interval_days) more.push(`間隔 ${line.interval_days}日`);
      }
      const cell = el("td", value || (more.length ? "" : "—"), !value && !more.length ? "hc-none" : "", {role: "cell"});
      if (more.length) cell.append(el("small", more.join(" ／ ")));
      cell.dataset.label = labels[index]; row.append(cell);
    });
    body.append(row);
  }
  return table;
}
function rxEntryInfo(rx) {
  const details = ["定期・臨時　" + RX_KINDS[rx.prescription_kind || ""], "登録方法　" + RX_METHODS[rx.entry_method || ""]];
  if (rx.received_at) details.push("受付　" + rx.received_at.replace("T", " ") + "（日本時間）");
  if (rx.prescription_kind === "temporary") details.push("次回の見込み日には含めません");
  return el("p", details.join(" ／ "), "rx-entry-info hc-quiet");
}
function rxSummary(rx) {
  const box = el("div", null, "rx-summary"), head = el("div", null, "rx-head");
  head.append(el("b", dayLabel(rx.issued_on)), el("span", [rx.institution, rx.department, rx.prescriber].filter(Boolean).join(" · ") || "医療機関・処方医は未登録", "hc-quiet"));
  if (rx.voided_at) head.append(el("span", `取消し（${RX_VOID_KINDS[rx.void_kind] || rx.void_kind}）`, "hc-caution"));
  box.append(head, rxEntryInfo(rx), rxTable(rx.lines));
  if (rx.note) box.append(el("p", rx.note, "hc-note"));
  return box;
}

const RX_VOID_KINDS = {wrong_patient: "患者の取り違え", entry_error: "入力の誤り", reissued: "出し直しで不要", duplicate: "二重の登録", other: "その他"};
function rxIdentity(rx) {
  return [rxPatient(rx.patient_id), ["処方", `${dayLabel(rx.issued_on)}（処方ID ${rx.prescription_id}）`],
    ["処方元", [rx.institution, rx.department, rx.prescriber].filter(Boolean).join(" ・ ")],
    ["薬剤", `${rx.lines.length}件`]];
}

function rxVoidForm(rx, reload) {
  const form = el("form", null, "rx-reason");
  const kind = pickList([["", "理由を選択"], ...Object.entries(RX_VOID_KINDS)]);
  const note = el("textarea", null, "", {rows: 2, maxLength: 200});
  const actions = recordActions("処方の取消し", reload);
  const go = el("button", "取消しの内容を確認", "button", {type: "submit"});
  kind.required = true;
  const noteField = reviewField("理由のメモ", note);
  kind.onchange = () => {
    note.required = kind.value === "other";
    noteField.firstChild.textContent = note.required ? "理由のメモ（必須）" : "理由のメモ（任意）";
    note.setCustomValidity("");
  };
  note.oninput = () => note.setCustomValidity("");
  actions.controls.append(reviewField("取り消す理由（必須）", kind), noteField, go);
  form.append(actions.box);
  const reset = guardForm(form, "処方を取り消す理由");
  form.onsubmit = event => {
    event.preventDefault();
    if (!kind.value) {kind.focus(); return;}
    if (note.required && !note.value.trim()) {
      note.setCustomValidity("理由を入力してください。"); note.reportValidity(); return;
    }
    const body = {id: rx.prescription_id, kind: kind.value, note: note.value.trim(), expected_version: rx.version};
    return actions.submit({op: "pharmacy/prescription.void", body, review: {
      title: "この処方を取り消しますか？",
      fields: [...rxIdentity(rx), ["理由", RX_VOID_KINDS[body.kind]], ["メモ", body.note]],
      description: "履歴に行と理由を残し、見込み日やお知らせの計算から外します。",
      controls: [rxTable(rx.lines)], accept: "処方を取り消す",
    }, clearDraft: reset, saved: "処方を取り消しました。"});
  };
  return form;
}

function rxRestore(rx, reload) {
  const actions = recordActions("処方の取消しを戻す", reload);
  const go = el("button", "取消しを戻す", "button", {type: "button"});
  go.onclick = () => actions.submit({op: "pharmacy/prescription.restore",
    body: note => ({id: rx.prescription_id, expected_version: rx.version, note}),
    review: {title: "処方の取消しを戻しますか？", fields: [...rxIdentity(rx),
      ["取消しの理由", RX_VOID_KINDS[rx.void_kind]], ["理由のメモ", rx.void_note]],
    description: "見込み日やお知らせの計算に再び含めます。", controls: [rxTable(rx.lines)],
    reason: {label: "戻す理由（必須）", limit: 200}, accept: "取消しを戻す"},
    saved: "処方の取消しを戻しました。"});
  actions.controls.append(go);
  return actions.box;
}

function rxComparisonLabel(other, state) {
  if (other) return [other.issued_on, other.institution, other.department].filter(Boolean).join(" ・ ");
  const reasons = {temporary: "臨時の処方は前回の処方と比べていません。",
    no_same_source: "同じ処方元の前回の処方はありません。処方元の違う処方とは比べていません。",
    unlinked: "処方元が記録されていないため、同じ処方元の前回の処方を確かめられません。"};
  return reasons[state] || "比べる前回の処方はありません。";
}
function rxLineLabel(line, i) {
  return [`${i + 1}行目　${line.drug_name}`, line.dose, line.usage, line.days ? `${line.days}日分` : ""].filter(Boolean).join(" ・ ");
}
function rxCopyButtons(rx, reload) {
  const actions = recordActions("処方を写す", reload);
  const area = el("div", null, "rx-output");
  const clear = () => area.replaceChildren();
  const delivered = async ({record}) => {
    const value = record.text;
    try {
      await navigator.clipboard.writeText(value);
      actions.message.textContent = "患者名を含む内容を写しました。貼り付け先を確認してください。";
    } catch {
      if (!area.isConnected || !area.getClientRects().length) return;
      const field = el("textarea", null, "rx-selectable", {readOnly: true, rows: 6, value});
      const close = el("button", "写す内容を閉じる", "text-button", {type: "button"});
      close.onclick = () => {clear(); full.focus();};
      area.replaceChildren(reviewField("写す内容（患者名を含む）", field), close);
      actions.message.textContent = "クリップボードに入れられませんでした。枠の文字を選択してコピーしてください。出力は記録済みです。";
      field.focus(); field.select();
    }
  };
  const choose = (format, index = null) => {
    clear();
    return actions.submit(async () => {
      const params = {id: rx.prescription_id, format};
      if (index !== null) params.position = index + 1;
      const info = await api("hc/pharmacy/prescription-copy", params);
      if (info.version !== rx.version || info.prescription_id !== rx.prescription_id ||
          info.patient.patient_id !== rx.patient_id || !info.digest) {
        return {stale: true, notice: "処方が変わりました。最新の記録を読み直してから写してください。"};
      }
      const fields = [patientRef(info.patient), ...rxIdentity(rx).slice(1, 3)];
      if (rx.voided_at) fields.push(["状態", `取消し済み（${RX_VOID_KINDS[rx.void_kind]}）`]);
      if (format === "diff") {
        fields.push(["対象", "前回との違い（薬剤名・用量・用法・日数）"],
          ["比較する処方", rxComparisonLabel(info.previous, info.comparison_state)]);
      } else if (format === "full") {
        fields.push(["対象", `処方全体（薬剤${rx.lines.length}件）`], ["処方のメモ", rx.note]);
      } else fields.push(["対象", rxLineLabel(rx.lines[index], index)]);
      return {op: "pharmacy/prescription.copy-text", body: {...params, expected_digest: info.digest},
        review: {title: "患者名を含めて写しますか？", fields,
          description: "端末のクリップボードに写します。貼り付け先を確認してください。出力したことは記録に残ります。",
          controls: format === "full" ? [rxTable(rx.lines)] : [], accept: "患者名を含めて写す"},
        progress: "出力を記録しています…", staleNotice: "確認中に内容が変わりました。出力を止めました。最新の記録を読み直してください。",
        onResult: delivered};
    });
  };
  const full = el("button", "全体を写す", "button", {type: "button", onclick: () => choose("full")});
  const diff = el("button", "前回との違いを写す", "button", {type: "button", onclick: () => choose("diff")});
  const lines = el("div", null, "rx-copy-lines");
  rx.lines.forEach((line, index) => lines.append(el("button", rxLineLabel(line, index), "text-button",
    {type: "button", onclick: () => choose("line", index)})));
  actions.controls.append(el("div", null, "hc-inline", full, diff),
    el("p", "比較は同じ処方元の前回の処方だけを使います。処方元の違う処方とは比べません。", "hc-quiet"),
    el("h4", "1行だけ写す"), lines);
  const caution = rx.void_kind === "wrong_patient" ? "取り違えで取り消した処方です。取消し前に登録された患者名が入ります。" :
    "どの書式にも患者名が入ります。";
  const box = el("div", null, "rx-copy", el("p", caution, "hc-caution"), actions.box, area);
  box.clearCopy = clear;
  return box;
}

// Only a prescription voided for the wrong patient can be copied across records.
function rxRecipient(sourceId, choose) {
  const search = el("input", null, "", {type: "search", placeholder: "氏名・かな・患者ID", autocomplete: "off", disabled: true});
  const picker = pickList([]);
  picker.disabled = true;
  const status = el("div", null, "state-note", {role: "status"});
  const fields = el("div", null, "rx-draft", reviewField("候補を絞り込む", search),
    reviewField("写す先の患者（必須）", picker), status);
  let candidates = [];
  const filter = () => {
    const terms = search.value.trim().split(/\s+/).map(directoryKey);
    const rows = candidates.filter(row => {
      const name = directoryKey(row.name + " " + (row.kana || ""));
      return terms.every(term => name.includes(term) || String(row.patient_id) === term);
    });
    const placeholder = rows.length ? `患者を選択（${rows.length}人）` : "該当する患者はいません";
    picker.replaceChildren(el("option", placeholder, "", {value: ""}),
      ...rows.map(row => el("option", patientRef(row)[1], "", {value: String(row.patient_id)})));
    picker.value = ""; picker.disabled = !rows.length;
    choose(null);
    status.textContent = !candidates.length ? "この範囲に写せるほかの患者はいません。" :
      !rows.length ? "氏名やかなの一部か、患者IDの全桁で検索してください。" : "";
  };
  const load = async () => {
    picker.replaceChildren(el("option", "患者を読み込んでいます…", "", {value: ""}));
    status.replaceChildren();
    try {
      const rows = await readPatientRows();
      if (!fields.isConnected) return;
      if (rows.some(row => !Number.isSafeInteger(row?.patient_id) || row.patient_id < 1)) throw new Error("患者のIDを確認できません。");
      candidates = rows.filter(row => row.patient_id !== sourceId);
      search.disabled = !candidates.length;
      filter();
    } catch (error) {
      if (!fields.isConnected) return;
      picker.replaceChildren(el("option", "取得できませんでした", "", {value: ""}));
      status.replaceChildren(readProblem("写す先の患者を読み込めませんでした。", error, load));
    }
  };
  search.oninput = filter;
  picker.onchange = () => choose(candidates.find(row => row.patient_id === Number(picker.value)));
  load();
  return fields;
}

function rxDraftFrom(rx, reload, shortcut = false) {
  const cross = rx.void_kind === "wrong_patient", box = el("div", null, "rx-draft");
  const note = el("p", "", "state-note", {role: "status"});
  const source = [rx.institution || "処方元未登録", rx.department, rx.issued_on && dayLabel(rx.issued_on),
    rx.prescription_kind && RX_KINDS[rx.prescription_kind]].filter(Boolean);
  const go = el("button", shortcut ? source.join(" ・ ") + "から作る" : cross ? "写す先を確認" : "この処方から作る",
    "button", {type: "button"});
  let selected, fields;
  if (cross) {
    go.disabled = true;
    fields = rxRecipient(rx.patient_id, row => {
      selected = row; go.disabled = !row; note.textContent = "";
    });
    box.append(el("p", "取り消した処方は元の台帳に残ります。写す先の患者を選んでください。"), fields);
  } else if (!shortcut) box.append(el("p", "処方日と服用期間が空欄の下書きを作ります。元の処方は変わりません。", "hc-quiet"));
  go.onclick = async () => {
    if (go.disabled) return;
    if (!cross) selected = ledgerPatient(rx.patient_id);
    const id = selected?.patient_id;
    if (!id || !scopeAllowsPatient(id)) {note.textContent = "患者を確認できません。台帳を読み直してください。"; return;}
    const actor = hc.actor;
    if (!actor) {note.textContent = HC_ERRORS.actor_required; $("hc-actor").focus(); return;}
    go.disabled = true;
    if (fields) fields.inert = true;
    note.textContent = "患者を確認しています…";
    try {
      const [{patient}, found] = await Promise.all([
        api("hc/patient", {patient: id}),
        shortcut ? api("hc/pharmacy/prescriptions", {patient: id, id: rx.prescription_id}) : null,
      ]);
      if (!box.isConnected || actor !== hc.actor) return;
      if (patient.patient_id !== id || selected?.patient_id !== id || selected.name !== patient.name || !scopeAllowsPatient(id)) {
        note.textContent = "患者の情報が変わりました。台帳を読み直してください。"; return;
      }
      const original = shortcut ? found?.items?.[0] : rx;
      if (shortcut && (!original || original.patient_id !== id || original.prescription_id !== rx.prescription_id ||
          original.version !== rx.version || original.voided_at)) {
        note.textContent = "前回の処方が変わりました。台帳を読み直してください。"; return;
      }
      if (cross) {
        note.textContent = "";
        const ok = await reviewAction({title: "写す先を確認", fields: [
          ["元の患者", rxPatient(rx.patient_id)[1]], ["写す先", patientRef(patient)[1]], ...rxIdentity(rx).slice(1)],
        controls: [rxTable(rx.lines)], description: "薬剤と処方元を下書きに写します。元の患者のメモと薬剤のコメントは写しません。登録は次の画面で確認します。",
        accept: "下書きを開く"});
        if (!ok || !box.isConnected || actor !== hc.actor || !scopeAllowsPatient(id)) return;
      }
      const draft = {...original, issued_on: "", received_at: "", period_confirmed_at: null, period_confirmed_by: null,
        note: cross ? "" : original.note, lines: original.lines.map(line => ({
          ...line, started_on: null, ended_on: null, comment: cross ? "" : line.comment,
        }))};
      const form = rxForm(id, draft, async saved => {
        showNotice(`${patientRef(patient)[1]}に処方を登録しました。`, "done");
        await reload(saved);
      }, {id: rx.prescription_id, version: rx.version, patient});
      box.replaceChildren(form);
      if (shortcut && Array.isArray(patient.allergies?.items)) await form.reviewCopy();
      else rxInput(form, "issued_on").focus();
    } catch {note.textContent = "患者の情報を確認できませんでした。もう一度お試しください。";}
    finally {
      if (fields) fields.inert = false;
      go.disabled = !selected;
      if (box.isConnected && actor !== hc.actor) note.textContent = "操作者が変わりました。もう一度お試しください。";
    }
  };
  box.append(go, note);
  return box;
}

function rxHeadline(rx, reason) {
  const state = rx.voided_at ? `取消し済み（${reason}）` : rx.period_confirmed_at ? "服用期間 確定済み" : "服用期間 確定待ち";
  const from = [rx.institution, rx.department, rx.prescriber].filter(Boolean).join(" ・ ") || "処方元は未登録";
  return el("summary", null, "rx-headline",
    el("span", null, "rx-main-date", el("b", dayLabel(rx.issued_on))),
    el("span", from, "rx-origin"), el("span", `薬剤 ${rx.lines.length}件`), el("span", state, rx.voided_at ? "hc-caution" : "hc-quiet"));
}
function rxReadView(rx) {
  const view = el("div", null, "rx-read", rxEntryInfo(rx), rxTable(rx.lines));
  if (rx.note) view.append(el("p", rx.note, "hc-note"));
  return view;
}
function rxSheetEntry(rx, expanded) {
  const entry = el("details", null, "rx-record", rxHeadline(rx), rxReadView(rx));
  entry.open = expanded;
  return entry;
}
// Rule-based date candidates for the next visit after a prescription arrived (#690).
// The rules only offer; a person adopts anything in the schedule itself. A candidate only opens that day's schedule.
function scheduleDayButton(label, day, accessible = label) {
  const button = el("button", label, "text-button", {type: "button"});
  button.setAttribute("aria-label", accessible);
  button.onclick = () => setScreen("visits", {date: day});
  return button;
}
function rxVisitCandidates(rx) {
  const box = el("div", null, "rx-visit-candidates");
  // The live region is in place before the read so the loading text is announced.
  const status = el("p", "", "hc-quiet", {role: "status"}), result = el("div");
  box.append(status, result);
  let turn = 0;
  const load = async () => {
    const now = ++turn;
    status.textContent = "訪問候補を読み込んでいます…";
    result.replaceChildren();
    try {
      const reply = await api("hc/pharmacy/visit-candidates", {prescription_id: rx.prescription_id});
      if (turn !== now || !box.isConnected) return;
      status.textContent = "";
      const data = reply?.candidates;
      if (data?.prescription_id !== rx.prescription_id || data?.patient_id !== rx.patient_id) {
        result.replaceChildren(readProblem("処方と候補を照合できませんでした。処方の記録を読み直してください。", null, load));
        return;
      }
      const nodes = [];
      nodes.push(el("p", `服用開始の見込みは ${data.first_dosing_day ? longDay(data.first_dosing_day) : "未定"} です。決まった規則で出した空きの候補で、患者の都合や入院は考慮していません。採用は人が確かめてから行います。`, "hc-note"));
      if (data.patient_absent) nodes.push(el("p", "この期間は不在期間と重なります。訪問の予定は不在の記録を確かめてから入れてください。", "visit-caution"));
      const candidates = data.candidates || [];
      if (!candidates.length) {
        const day = data.first_dosing_day && data.first_dosing_day > siteToday() ? data.first_dosing_day : siteToday();
        nodes.push(el("p", "担当の薬剤師に空きの候補はありませんでした。", "hc-quiet"),
          scheduleDayButton("予定表で別の日を探す", day, `予定表で別の日を探す（${longDay(day)}から）`));
      } else {
        const list = el("ul", null, "hc-list");
        for (const candidate of candidates) {
          list.append(el("li", null, "", [longDay(candidate.date), candidate.start || "時刻未定", staffLabel(candidate.staff_id)].join("　"), " ",
            scheduleDayButton("この日で予定表を開く", candidate.date, `${longDay(candidate.date)}の予定表を開く`)));
        }
        nodes.push(list);
      }
      result.replaceChildren(...nodes);
    } catch (error) {
      if (turn !== now || !box.isConnected) return;
      status.textContent = "";
      result.replaceChildren(readProblem("訪問候補を読み込めませんでした。", error, load));
    }
  };
  load();
  return box;
}

function rxEntry(rx, reload) {
  const item = el("details", null, "rx-record");
  const actor = hc.staff.find(person => person.staff_id === rx.voided_by);
  const reason = RX_VOID_KINDS[rx.void_kind] || rx.void_kind;
  const headline = rxHeadline(rx, reason);
  const content = el("div", null, "rx-content");
  item.append(headline, content);
  item.ontoggle = () => {
    if (!item.open) {content.querySelector(".rx-copy")?.clearCopy(); return;}
    if (content.childElementCount) return;
    if (rx.voided_at && (rx.void_note || actor)) content.append(el("p", [
      rx.void_note && `取消しメモ　${rx.void_note}`, actor && `記録者　${staffRef(actor)[1]}`
    ].filter(Boolean).join(" ／ "), "hc-caution"));
    const panels = new Map([["read", ["内容", () => {
      const view = rxReadView(rx);
      if (!rx.voided_at) view.append(rxConfirmation(rx.patient_id, rx, reload, view));
      return view;
    }]]]);
    if (!rx.voided_at) panels.set("candidates", ["訪問候補", () => rxVisitCandidates(rx)]);
    if (!rx.voided_at) panels.set("edit", ["編集", () => rxForm(rx.patient_id, rx, reload)]);
    panels.set("copy", ["写す", () => rxCopyButtons(rx, reload)]);
    panels.set("draft", [rx.void_kind === "wrong_patient" ? "患者を選び直す" : "下書き",
      () => rxNarrowScreen() ? el("p", "この処方から作る登録は、画面の広い端末で行えます。", "hc-quiet") : rxDraftFrom(rx, reload)]);
    if (rx.voided_at) panels.set("restore", ["取消しを戻す", () => rxRestore(rx, reload)]);
    else panels.set("void", ["取り消す", () => rxVoidForm(rx, reload)]);
    recordTasks(content, `処方ID ${rx.prescription_id}`, "rx", panels, "read", reload);
  };
  return item;
}

function rxSourceManagement(readPart = api) {
  const box = el("div", null, "rx-sources");
  const name = row => `${rxSourceLabel(row)}（処方元ID ${row.source_id}）`;
  const load = async () => {
    try {
      const found = await readPart("hc/pharmacy/sources");
      if (!box.isConnected) return;
      const sources = new Map(found.items.map(row => [row.source_id, row]));
      const merged = found.items.filter(row => row.merged_into);
      const section = el("details", null, "rx-source-tasks");
      const pairs = (found.candidates || []).length;
      if (!pairs && !merged.length) {box.replaceChildren(); return;}
      section.append(el("summary", `処方元の表記　候補 ${pairs}組・統合済み ${merged.length}件`),
        el("p", "事業所全体で使う処方元を整理します。登録した処方の表記は変わりません。", "hc-quiet"));
      const item = (from, into, undo) => {
        const label = undo ? "分けて戻す" : "1つにまとめる";
        if (!into) return el("p", "まとめ先の情報を取得できませんでした。", "hc-caution");
        const actions = recordActions(label, load);
        const go = el("button", label, "button", {type: "button"});
        go.onclick = () => actions.submit({op: undo ? "pharmacy/source.unmerge" : "pharmacy/source.merge",
          body: note => ({...(undo ? {id: from.source_id} : {from: from.source_id, into: into.source_id}),
            note, expected_version: from.version}),
          review: {title: undo ? "処方元を分けて戻しますか？" : "処方元を1つにまとめますか？",
            fields: [["範囲", "事業所全体"], [undo ? "戻す表記" : "まとめる表記", name(from)],
              [undo ? "今のまとめ先" : "まとめ先", name(into)]],
            reason: {label: undo ? "戻す理由（必須）" : "まとめる理由（必須）", limit: 200}, accept: label},
          failure: error => error.code === "invalid_fields" ? "処方元の組み合わせを変更できません。画面を読み直して候補を確認してください。" : error.message,
          saved: undo ? "処方元を分けて戻しました。" : "処方元をまとめました。"});
        actions.controls.append(el("span", `${name(from)} → ${name(into)}`), go);
        return actions.box;
      };
      if (pairs) section.append(el("h4", "同じ処方元の候補"));
      for (const pair of found.candidates || []) section.append(item(pair.from, pair.into, false));
      if (merged.length) section.append(el("h4", "まとめた処方元"));
      for (const row of merged) section.append(item(row, sources.get(row.merged_into), true));
      section.open = !!box.querySelector("details")?.open;
      box.replaceChildren(section);
    } catch (error) {
      if (box.isConnected) box.replaceChildren(readProblem("処方元の候補を読み込めませんでした。", error, load));
    }
  };
  load();
  return box;
}

function rxHistory(patientId, current, refreshBrief, readPart = api) {
  const fetchPage = async offset => {
    const data = await readPart("hc/pharmacy/prescriptions", {patient: patientId, offset, previous: offset ? null : "1"});
    if ([...data.items, ...(data.previous || [])].some(rx => rx.patient_id !== patientId)) {
      throw new Error("患者と処方を照合できませんでした。");
    }
    return data;
  };
  return registerSection("処方", async (box, reload, initial) => {
    if (!initial) refreshBrief?.();
    try {
      const data = await fetchPage(0);
      if (!current() || preserveEditors(box, reload, "処方")) return;
      const list = el("div", null, "rx-history");
      list.append(el("p", RX_MOBILE_NOTE, "rx-mobile-note hc-quiet"));
      if (data.previous?.length) {
        list.append(el("div", null, "rx-previous rx-create-entry", el("h4", "前回の処方から作る"),
          data.previous.map(rx => rxDraftFrom(rx, reload, true))));
      }
      if (!data.items.length) list.append(el("p", "処方の記録はまだありません。", "hc-quiet"));
      const more = historyPages(list, data, rx => rxEntry(rx, reload), fetchPage, "以前の処方を表示", current);
      box.replaceChildren(list, more, rxSourceManagement(readPart));
    } catch (error) {
      if (!current()) return;
      if (!initial && box.querySelector(".rx-history")) throw error;
      box.replaceChildren(readProblem("処方の記録を読み込めませんでした。", error, reload));
    }
  }, {label: "＋ 処方を登録する", cls: "rx-create-entry", form: added => rxForm(patientId, null, added)});
}
