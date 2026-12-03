"use strict";
// Resident-screen operations: sending stamps (#463) and creating or updating MCS requests (#467). Needs ui_kit.js and homecare.js's hc at call time.
// Resident-screen stamp sending (#463): the browser names only the target, the operation and
// its reason; the server derives the actor from the staff session and the evidence from the
// snapshot.  The answer is the queued state — the outcome arrives later through stamp-status.
// Kind → [label, emoji], as mcs/stamps/stamp_contract.py STAMP_TYPES; the snapshot names one's own stamps by emoji.
const stampKinds = {viewed: ["見ました", "👀"], accepted: ["承知", "🙆"], thanked: ["感謝", "🙏"], good: ["いいね", "👍"], completed: ["完了", "✅"]};
const stampOutcomes = {confirmed: "送信確認済み", unknown: "結果不明", rejected: "拒否", queued: "受理（送信待ち）"};
const stampErrors = {stamp_not_allowed: "スタンプの送信が許可されていません（操作者またはアカウントの設定を確認）",
  stamp_target_invalid: "この投稿には送信できません", stamp_observation_required: "スタンプの観測が未確認のため送信できません",
  stamp_own_changed: "自分のスタンプの状態が変わっています。更新して確認してください",
  stamp_unavailable: "スタンプ送信は現在使えません", bad_request: "送信内容を確認できませんでした"};

function localStampControls(row) {
  if (typeof hc === "undefined" || !hc.resident || !hc.user || row.body_state === "deleted") return null;
  if (hc.stamps !== true) {
    if (hc.stamps === "intake_unavailable") {
      return el("span", "スタンプ送信は現在使えません（コマンド取込みの準備ができていません）", "stamp-unavailable");
    }
    if (hc.stamps === "not_operator") {
      return el("span", "スタンプの操作者として登録されていないため送信できません", "stamp-unavailable");
    }
    if (hc.stamps === "sending_disabled") {
      return el("span", "スタンプの送信が無効か、MCSアカウントが未設定のため送信できません", "stamp-unavailable");
    }
    return null;
  }
  const box = el("span", null, "stamp-controls");
  const self = row.stamps?.self || "";
  for (const [kind, [label, emoji]] of Object.entries(stampKinds)) {
    if (self.includes(emoji)) continue;  // already pressed: only cancelling it makes sense
    const button = el("button", label, "stamp-button");
    button.onclick = () => sendLocalStamp(row, "add", kind, label, button);
    box.append(button);
  }
  // Any own stamp can be taken back, including a kind this page has no button for (❔).
  if (self) {
    const cancel = el("button", "取り消し", "stamp-button stamp-cancel");
    cancel.onclick = () => sendLocalStamp(row, "cancel", null, null, cancel);
    box.append(cancel);
  }
  return box;
}

async function sendLocalStamp(row, op, kind, label, button) {
  const reason = globalThis.prompt(op === "cancel" ? "取り消す理由（必須）" : `「${label}」を送る理由（必須）`);
  if (reason === null) return;
  if (!reason.trim()) {globalThis.alert("理由は必須です。"); return;}
  button.disabled = true;
  // One note per button: a later attempt replaces it.
  let status = button.nextElementSibling?.className === "stamp-status" ? button.nextElementSibling : null;
  if (!status) {status = el("span", null, "stamp-status"); button.after(status);}
  status.textContent = "";
  const body = {project_id: row.project_id, message_id: row.message_id, op, reason: reason.trim()};
  if (op === "add") body.reaction_type = kind;
  let answer;
  try {
    answer = await csrfPost("api/hc/stamp", body, hc.csrf);
  } catch {
    // The request may have reached the server: the stamp could be queued, so the button stays pressed.
    status.textContent = `${stampOutcomes.unknown}（送信されたか確認できません。投稿のスタンプ状態は更新で確認できます）`;
    return;
  }
  if (!answer.ok) {
    status.textContent = stampErrors[answer.data.error] || "送信できませんでした";
    button.disabled = false;
    return;
  }
  // 受理: queued on the server, never sent yet.  The outcome is polled a few times, then
  // left to the next screen refresh — the wire proof is the ledger's receipt, not this page.
  status.textContent = stampOutcomes.queued;
  pollStampStatus(answer.data.command_id, status);
}

function pollStampStatus(commandId, status) {
  if (!commandId) return;
  pollUntil(async attempt => {
    if (attempt > 5) {
      status.textContent = "結果不明（この送信結果の確認は終了しました。投稿のスタンプ状態は更新で確認できます）";
      return true;
    }
    try {
      const reply = await fetch(`api/hc/stamp-status?id=${encodeURIComponent(commandId)}`, {cache: "no-store",
        credentials: "same-origin", referrerPolicy: "no-referrer"});
      const data = await reply.json().catch(() => ({}));
      if (data.state === "confirmed") {status.textContent = stampOutcomes.confirmed; return true;}
      if (data.state === "rejected") {status.textContent = `${stampOutcomes.rejected}（${stampErrors[data.error] || "理由を判別できません"}）`; return true;}
      if (data.state === "unknown") {status.textContent = stampOutcomes.unknown; return true;}
    } catch { /* the next attempt decides */ }
    return false;
  });
}

// Pre-restart servers do not carry api/session vocabulary yet; the Python table is the source and
// tests/meta keep this compatibility fallback identical to it.
const requestStatusFallback = {open: "受け入れ待ち", in_progress: "対応中", done: "完了", cancelled: "取り消し"};
function requestStatuses() {
  return hc.vocabulary?.request_statuses || requestStatusFallback;
}
function requestStatusLabel(status) {
  return requestStatuses()[status] || "状態不明";
}
const requestOutcomes = {
  applied: "適用されました",
  rejected: "拒否されました",
  not_processed: "受理（処理待ち）",
  result_unavailable: "結果を確認できません",
  unknown: "結果不明",
  queued: "受理（送信待ち）",
};

function opsAvailable() {
  return typeof hc !== "undefined" && hc.resident && hc.user;
}

async function opsPost(route, body) {
  const response = await fetch(route, {
    method: "POST", credentials: "same-origin",
    headers: {"Content-Type": "application/json", "X-MCS-CSRF": hc.csrf},
    body: JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `error_${response.status}`);
  return data;
}

function requestCreateButton(row) {
  if (!opsAvailable() || row.body_state !== "full" || state.project == null) return null;
  const button = el("button", "依頼", "stamp-button");
  button.type = "button";
  button.onclick = () => {closeDetail(); requestFormPanel({mode: "create", project: state.project, sourceMessageId: row.message_id});};
  return button;
}

async function openRequestsPanel(project, status = "open") {
  if (!opsAvailable()) return;
  shell.main(el("p", "依頼を読込中…", "context-empty"));
  let data;
  try {
    const query = status ? `?project=${project}&status=${status}` : `?project=${project}`;
    data = await (await fetch(`api/requests${query}`, {credentials: "same-origin"})).json();
  } catch {
    shell.main(el("p", "依頼を読み込めませんでした。", "context-empty"));
    return;
  }
  if (data.error) {shell.main(el("p", "依頼を読み込めませんでした。", "context-empty")); return;}
  const strip = tabs(Object.entries(requestStatuses()), status,
    key => openRequestsPanel(project, key));
  const list = el("div", null, "requests-list");
  const items = data.items || [];
  if (!items.length) list.append(el("p", "この状態の依頼はありません。", "context-empty"));
  for (const item of items) {
    const row = el("div", null, "request-row");
    const head = el("div", null, "request-head");
    head.append(el("strong", item.title), chip(requestStatusLabel(item.status), item.status === "open" ? "warn" : "muted"));
    row.append(head);
    const meta = [];
    if (item.assignee) meta.push(`担当 ${item.assignee}`);
    if (item.due_date) meta.push(`期限 ${item.due_date}`);
    meta.push(`更新 ${postTime(item.updated_at)}`);
    row.append(el("div", meta.join(" · "), "request-meta"));
    if (item.source_state === "stale") row.append(chip("起点の投稿は変更されています", "warn"));
    if (item.source_state === "source_missing") row.append(chip("起点の投稿が見つかりません", "warn"));
    const edit = el("button", "編集", "stamp-button");
    edit.type = "button";
    edit.onclick = () => requestFormPanel({mode: "edit", project, item});
    row.append(edit);
    list.append(row);
  }
  shell.main(el("h2", "依頼"), strip, list);
}

function requestFormPanel({mode, project, sourceMessageId = null, item = null}) {
  const form = el("form", null, "request-form");
  const title = el("textarea");
  title.required = true; title.maxLength = 1000; title.rows = 2;
  title.value = item ? item.title : "";
  const assignee = el("input");
  assignee.maxLength = 120;
  assignee.value = item?.assignee || "";
  const due = el("input");
  due.type = "date";
  due.value = item?.due_date || "";
  const reason = el("textarea");
  reason.required = true; reason.rows = 2;
  const status = el("select");
  for (const [key, label] of Object.entries(requestStatuses())) status.append(new Option(label, key));
  if (item) status.value = item.status;
  const labeled = (label, input) => {
    const box = el("label", null, "request-field");
    box.append(el("span", label), input);
    return box;
  };
  form.append(labeled("件名（必須）", title), labeled("担当", assignee), labeled("期限", due));
  if (mode === "edit") form.append(labeled("状態", status));
  form.append(labeled("理由（必須・記録に残ります）", reason));
  const submit = el("button", mode === "create" ? "依頼を作成" : "依頼を更新", "stamp-button");
  submit.type = "submit";
  const outcome = el("p", null, "request-outcome");
  form.append(submit, outcome);
  form.onsubmit = event => {
    event.preventDefault();
    submitRequest({mode, project, sourceMessageId, item, title, assignee, due, reason, status, submit, outcome});
  };
  const back = el("button", "依頼一覧へ戻る", "reply-link");
  back.type = "button";
  back.onclick = () => openRequestsPanel(project);
  shell.main(el("h2", mode === "create" ? "依頼の作成" : "依頼の編集"), back, form);
}

async function submitRequest({mode, project, sourceMessageId, item, title, assignee, due, reason, status, submit, outcome}) {
  submit.disabled = true;
  outcome.textContent = "";
  try {
    let body;
    if (mode === "create") {
      body = {action: "create", project_id: project, source_message_id: sourceMessageId,
              title: title.value.trim(), reason: reason.value};
    } else {
      const patch = {};
      if (title.value.trim() !== item.title) patch.title = title.value.trim();
      if ((assignee.value || "") !== (item.assignee || "")) patch.assignee = assignee.value || null;
      if ((due.value || "") !== (item.due_date || "")) patch.due_date = due.value || null;
      if (status.value !== item.status) patch.status = status.value;
      if (!Object.keys(patch).length) throw new Error("no_changes");
      body = {action: "update", project_id: project, request_id: item.request_id, patch,
              expected_revision: item.revision, expected_source_hash: item.current_source_hash,
              reason: reason.value};
    }
    if (assignee.value && mode === "create") body.assignee = assignee.value;
    if (due.value && mode === "create") body.due_date = due.value;
    const preview = await opsPost("api/ops/request.preview", body);
    const summary = mode === "create"
      ? `依頼を作成します。\n件名: ${preview.payload.title}`
      : `依頼を更新します。\n件名: ${preview.payload.patch.title || item.title}`;
    if (!globalThis.confirm(`${summary}\n理由: ${reason.value}\n\nこの内容で送信しますか？`)) {
      submit.disabled = false;
      return;
    }
    const confirmed = await opsPost("api/ops/request.confirm", {
      payload: preview.payload, payload_hash: preview.payload_hash});
    outcome.textContent = `受理されました。${requestOutcomes.queued}`;
    pollOpsReceipt(confirmed.receipt.command_id, confirmed.receipt.payload_hash, outcome);
  } catch (error) {
    const messages = {
      no_changes: "変更がありません。",
      reason_required: "理由は必須です。", bad_reason: "理由を正しく入力してください。",
      revision_conflict: "他の人が先に更新しています。一覧を開き直してください。",
      source_changed: "起点の投稿が変わっています。内容を確かめてからやり直してください。",
      snapshot_changed: "状態が変わっています。一覧を開き直してください。",
      source_incomplete: "起点の投稿の本文がそろっていないため作成できません。",
      loop_candidate_stale: "確認した候補が変わっています。やり直してください。",
      access_log_unavailable: "操作を記録できないため送信できません。",
      enqueue_failed: "コマンドを登録できませんでした。",
      bad_request: "入力を確かめてください。",
    };
    outcome.textContent = messages[error.message] || `送信できませんでした（${error.message}）。`;
    submit.disabled = false;
  }
}

function pollOpsReceipt(commandId, digest, target) {
  pollUntil(async attempt => {
    try {
      const response = await fetch(`api/ops/receipt?command_id=${commandId}&payload_hash=${digest}`,
        {credentials: "same-origin"});
      const data = await response.json();
      const receipt = data.receipt || {};
      if (receipt.outcome === "applied" || receipt.outcome === "rejected") {
        target.textContent = receipt.outcome === "applied"
          ? "適用されました。一覧に反映されます。"
          : `拒否されました（${receipt.error || "理由不明"}）。`;
        return true;
      }
      // Processing can take minutes (see changes/v133-local-request-ops.json):
      // keep polling for five minutes so a slow rejection is still reported here.
      if (receipt.outcome === "not_processed" && attempt < 75) return false;
      target.textContent = `${requestOutcomes[receipt.outcome] || requestOutcomes.unknown}。再送せず、あとで依頼一覧で確かめてください。`;
    } catch {
      target.textContent = `${requestOutcomes.unknown}。あとで一覧で確かめてください。`;
    }
    return true;
  });
}
