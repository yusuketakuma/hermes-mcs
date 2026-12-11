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
  const answer = await csrfPost("api/hc/stamp", body, hc.csrf);
  if (answer.unknown) {
    // The stamp could be queued, so the button stays pressed.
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

// Servers started before api/session carried the vocabulary use this copy; the source is
// mcs/views/local_chat_vocabulary.py REQUEST_STATUSES.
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
const requestErrors = {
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
  command_id_conflict: "同じ操作番号が別の内容で使われています。",
  connection_lost: "サーバーに接続できませんでした。",
  error_403: "依頼の操作は今は使えません。職員としてログインしているか、依頼の受付の準備ができているかを確かめてください。",
};
const requestErrorText = error => requestErrors[error.message] || "送信できませんでした。入力と状態を確かめてください。";

function opsAvailable() {
  return typeof hc !== "undefined" && hc.resident && hc.user;
}

// csrfPost decides what is definite; an `unknown` answer is thrown with `unknown` set.
async function opsPost(route, body) {
  const {ok, unknown, status, data} = await csrfPost(route, body, hc.csrf);
  if (unknown) throw Object.assign(new Error("connection_lost"), {unknown: true});
  if (!ok) throw new Error(data.error || `error_${status}`);
  return data;
}

function requestCreateButton(row) {
  if (!opsAvailable() || row.body_state !== "full" || state.project == null) return null;
  const button = el("button", "依頼", "stamp-button");
  button.type = "button";
  button.onclick = () => {closeDetail(); requestFormPanel({mode: "create", project: state.project, sourceMessageId: row.message_id});};
  return button;
}

function requestRow(project, item) {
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
  return row;
}

async function openRequestsPanel(project, status = "open") {
  if (!opsAvailable()) return;
  shell.main(el("p", "依頼を読込中…", "context-empty"));
  // Each shell.main is a new turn of the main area: an answer for an older turn or another patient is dropped.
  let turn = state.mainRequest;
  const current = () => turn === state.mainRequest && state.project === project;
  const page = async cursor => {
    const query = new URLSearchParams({project});
    if (status) query.set("status", status);
    if (cursor) query.set("cursor", cursor);
    const data = await (await fetch(`api/requests?${query}`, {credentials: "same-origin"})).json();
    if (data.error) throw new Error(data.error);
    return data;
  };
  let data;
  try {data = await page(null);} catch {
    if (current()) shell.main(el("p", "依頼を読み込めませんでした。", "context-empty"));
    return;
  }
  if (!current()) return;
  const strip = tabs(Object.entries(requestStatuses()), status,
    key => openRequestsPanel(project, key));
  const list = el("div", null, "requests-list");
  const items = data.items || [];
  if (!items.length) list.append(el("p", "この状態の依頼はありません。", "context-empty"));
  list.append(...items.map(item => requestRow(project, item)));
  const more = el("button", "さらに表示", "load-more");
  more.type = "button";
  let cursor = data.next_cursor;
  more.onclick = async () => {
    more.disabled = true;
    let next;
    try {next = await page(cursor);} catch {
      if (current()) {more.disabled = false; fail({message: "続きの依頼を読み込めませんでした。"});}
      return;
    }
    if (!current()) return;
    list.append(...(next.items || []).map(item => requestRow(project, item)));
    cursor = next.next_cursor;
    if (cursor) more.disabled = false; else more.remove();
  };
  shell.main(el("h2", "依頼"), strip, list, ...(cursor ? [more] : []));
  turn = state.mainRequest;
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
  // `unconfirmed` holds a confirmed payload whose answer was lost; only it may be sent again.
  const request = {mode, project, sourceMessageId, item, title, assignee, due, reason, status, submit, outcome, unconfirmed: null};
  form.onsubmit = event => {
    event.preventDefault();
    return submitRequest(request);
  };
  const back = el("button", "依頼一覧へ戻る", "reply-link");
  back.type = "button";
  back.onclick = () => openRequestsPanel(project);
  shell.main(el("h2", mode === "create" ? "依頼の作成" : "依頼の編集"), back, form);
}

function requestBody({mode, project, sourceMessageId, item, title, assignee, due, reason, status}) {
  if (mode === "create") {
    const body = {action: "create", project_id: project, source_message_id: sourceMessageId,
                  title: title.value.trim(), reason: reason.value};
    if (assignee.value) body.assignee = assignee.value;
    if (due.value) body.due_date = due.value;
    return body;
  }
  const patch = {};
  if (title.value.trim() !== item.title) patch.title = title.value.trim();
  if ((assignee.value || "") !== (item.assignee || "")) patch.assignee = assignee.value || null;
  if ((due.value || "") !== (item.due_date || "")) patch.due_date = due.value || null;
  if (status.value !== item.status) patch.status = status.value;
  if (!Object.keys(patch).length) throw new Error("no_changes");
  return {action: "update", project_id: project, request_id: item.request_id, patch,
          expected_revision: item.revision, expected_source_hash: item.current_source_hash,
          reason: reason.value};
}

// What the staff member approves: the patient, and for an update every field it changes.
function requestConfirmText({mode, project, item, reason}, payload) {
  const patient = state.openPatient?.project_id === project ? patientTitle(state.openPatient) : `ID ${project}`;
  const lines = [mode === "create" ? "依頼を作成します。" : "依頼を更新します。", `患者: ${patient}`];
  if (mode === "create") lines.push(`件名: ${payload.title}`);
  else {
    const patch = payload.patch || {}, shown = value => value || "なし";
    lines.push(`件名: ${item.title}`);
    if ("title" in patch) lines.push(`件名の変更: ${item.title} → ${patch.title}`);
    if ("assignee" in patch) lines.push(`担当: ${shown(item.assignee)} → ${shown(patch.assignee)}`);
    if ("due_date" in patch) lines.push(`期限: ${shown(item.due_date)} → ${shown(patch.due_date)}`);
    if ("status" in patch) lines.push(`状態: ${requestStatusLabel(item.status)} → ${requestStatusLabel(patch.status)}`);
  }
  lines.push(`理由: ${reason.value}`);
  return `${lines.join("\n")}\n\nこの内容で送信しますか？`;
}

function lockRequestForm(request) {
  for (const input of [request.title, request.assignee, request.due, request.reason, request.status]) input.disabled = true;
}

async function submitRequest(request) {
  const {submit, outcome} = request;
  submit.disabled = true;
  outcome.textContent = "";
  let sent = request.unconfirmed;
  if (!sent) {
    let preview;
    try {
      preview = await opsPost("api/ops/request.preview", requestBody(request));
    } catch (error) {
      // A preview changes nothing, so every failure here can simply be tried again.
      outcome.textContent = requestErrorText(error);
      submit.disabled = false;
      return;
    }
    if (!globalThis.confirm(requestConfirmText(request, preview.payload))) {
      submit.disabled = false;
      return;
    }
    sent = {payload: preview.payload, payload_hash: preview.payload_hash};
  }
  let receipt;
  try {
    receipt = (await opsPost("api/ops/request.confirm", sent)).receipt;
  } catch (error) {
    if (!error.unknown && !request.unconfirmed) {
      outcome.textContent = requestErrorText(error);
      submit.disabled = false;
      return;
    }
    receipt = null;
    if (!error.unknown) {
      // The earlier send may already have created it: a refusal of the resend does not settle that, and the same
      // command id stays safe to send again.
      outcome.textContent = `${requestOutcomes.unknown}。再送は受け付けられませんでした（${requestErrorText(error)}）依頼一覧で確かめてください。`;
      submit.disabled = false;
      return;
    }
  }
  if (!receipt?.command_id) {
    // The command may be queued.  Its command id makes a resend of the same payload a replay, never a second request.
    request.unconfirmed = sent;
    lockRequestForm(request);
    submit.textContent = "同じ内容で再送";
    submit.disabled = false;
    const check = request.mode === "create" ? "見つからなければ" : "変更されていなければ";
    outcome.textContent = `${requestOutcomes.unknown}。送信できたか確認できませんでした。依頼一覧で確かめ、${check}「同じ内容で再送」を押してください（同じ操作は二重に適用されません）。`;
    return;
  }
  lockRequestForm(request);
  const accepted = receipt.outcome === "queued";
  outcome.textContent = accepted ? `受理されました。${requestOutcomes.queued}` : `${requestOutcomes.unknown}。登録できたか確認しています。`;
  pollOpsReceipt(receipt.command_id, receipt.payload_hash, outcome, accepted);
}

// Waits for an accepted command's receipt, for five minutes (processing can take that long; see changes/v133-local-request-ops.json).
// Resolves to {outcome: "applied" | "rejected" | "unknown", error, last}: `last` is the newest outcome the server reported.
function awaitOpsReceipt(receipt) {
  return new Promise(resolve => pollUntil(async attempt => {
    let found = {};
    try {found = (await api("ops/receipt", {command_id: receipt.command_id, payload_hash: receipt.payload_hash})).receipt || {};}
    catch { /* a failed lookup is no answer: the next attempt decides */ }
    if (found.outcome === "applied" || found.outcome === "rejected") {resolve({outcome: found.outcome, error: found.error, last: found.outcome}); return true;}
    if (attempt < 75) return false;
    resolve({outcome: "unknown", last: found.outcome});
    return true;
  }));
}

// The one preview -> confirm -> receipt path of every previewed write. `approve(preview)` may ask the person first; a "no" resolves
// to null and nothing is sent. Otherwise resolves once the confirm is accepted, with the preview, the answer and `receipt`, a promise
// of awaitOpsReceipt's result. A failed preview or confirm throws (`unknown` set when the confirm may have been stored).
async function runOpsCommand(kind, body, approve = null) {
  const preview = await opsPost(`api/ops/${kind}.preview`, body);
  if (approve && !approve(preview)) return null;
  const answer = await opsPost(`api/ops/${kind}.confirm`, {payload: preview.payload, payload_hash: preview.payload_hash});
  const receipt = awaitOpsReceipt(answer.receipt);
  receipt.then(result => {if (result.outcome === "applied") navBadgesStale();});
  return {preview, answer, receipt};
}

function pollOpsReceipt(commandId, digest, target, accepted) {
  awaitOpsReceipt({command_id: commandId, payload_hash: digest}).then(result => {
    if (result.outcome === "applied") target.textContent = "適用されました。一覧に反映されます。";
    else if (result.outcome === "rejected") target.textContent = `拒否されました（${requestErrors[result.error] || "理由を判別できません"}）。`;
    else {
      // Only an enqueue the server confirmed is 受理; otherwise the last word stays 結果不明.
      const last = accepted ? requestOutcomes[result.last] || requestOutcomes.unknown : requestOutcomes.unknown;
      target.textContent = `${last}。再送せず、あとで依頼一覧で確かめてください。`;
    }
  });
}
