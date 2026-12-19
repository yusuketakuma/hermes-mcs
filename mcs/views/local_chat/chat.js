// ---------- 「チャット」画面: a deck of newest-first columns ----------
// The mixed feed is the permanent first column; patient columns open beside it. Columns
// are identified by the patient's integrated channel, never by a single room, so the same
// chart cannot appear twice. Activating an open patient scrolls to its column instead of
// closing it; only the explicit close button removes a column, and closing forgets that
// column's state. Column state (items, paging, the post-based reading anchor, expansions)
// lives in memory only and survives screen transitions, so a round trip into the patient
// timeline restores the same reading position. A scope or operator change forgets it all
// (the saved posts and the visit flow included); a new snapshot generation forgets the cursors
// and closed columns but keeps the saved references, which are checked again whenever they are
// opened (chatForgetState). Reads go through a
// small concurrency-limited loader: offscreen columns load lazily, closing a column cancels
// its read, and a stale answer is always discarded. Posts render through the unchanged
// post() cards, so summaries, urgency, stamps and detail/thread reads behave exactly as in
// the patient timeline.

// ---------- workspace state ----------
const CHAT_READ_CONCURRENCY = 3;
const CHAT_PATIENT_COLUMN_LIMIT = 20;
const CHAT_POST_LIMIT = 500;
const chatWorkspace = {
  columns: [],        // ordered keys; "feed" first, then "p<primary project id>"
  activeKey: "feed",  // the visible column on mobile, the focused one on desktop
  density: "standard",
  maximized: null,   // the one column shown alone, or null; restore holds the deck to go back to
  restore: null,
  feedCollapsed: false,  // 「すべての患者」 folded to its heading
  epoch: null,       // {sig, generation} the held state belongs to (chatCheckEpoch)
  deckLeft: 0,       // the deck's horizontal position, restored on return
  notice: null,      // a deck-level note shown in the feed (a column that could not open)
};
const chatColumnState = new Map();  // key -> column state, survives navigation within the session
const chatMobile = globalThis.matchMedia?.("(max-width: 899px)");
// The one place the deck asks for the phone layout (the DOM checks replace it to simulate one).
function mobileColumns() {
  return Boolean(chatMobile?.matches);
}

function chatScopeSig() {
  return `${typeof hc === "undefined" || !hc.enabled ? "all" : hc.scope}:${typeof hc === "undefined" ? "" : hc.actor ?? ""}`;
}
function chatKey(project) {
  if (project == null) return "feed";
  const row = chatPatientRow(project);
  const ids = row ? channelIds(row) : [];
  return "p" + (ids.length ? ids[0] : project);
}
function chatColumn(key) {
  let cs = chatColumnState.get(key);
  if (!cs) {
    cs = {
      key, feed: key === "feed", project: key === "feed" ? null : Number(key.slice(1)),
      name: null, pinned: false,
      items: [], cursor: null, exhausted: false, loaded: false, error: null,
      // Replies page separately from parents: their own cursor (null = none or the server
      // has no continuation) and whether the reader already paged them.
      repliesCursor: null, repliesPaged: false, repliesTruncated: false, repliesContinuation: false, repliesHead: null,
      loading: false, queued: false, controller: null, generation: null,
      readToken: 0, readScope: null, near: false, inView: false, stale: false,
      // Reading position by post: {message, delta} of the first visible card; a pending
      // search for it after a new generation ({pages}); whether the search gave up.
      anchor: null, seek: null, restoreFailed: false, rooms: "",
      scrollTop: 0, expandedPosts: new Set(), expandedPostsTouched: new Set(), newestKey: null, reviewedKey: null, width: null,
      pendingDiff: chatEmptyDiff(),
      feedView: "time", viewPlaces: {}, expandedGroups: new Set(), groupOrder: null,
      // Quick filters: the selected conditions (OR), whether the second row is open, whether
      // undecidable posts are shown too, and where the unfiltered reader was.
      filters: new Set(), filtersMore: false, showUndecided: false, unfilteredPlace: null, filterEls: null,
      visitChanges: null, visitChangesOpen: false, visitPeriod: "visit",
      // This column's density over the deck-wide one (null follows the deck); the threads
      // opened inside cards (keys, and the read sections kept for re-renders).
      density: null, openReplies: new Set(), inlineThreads: new Map(),
      el: null, postsEl: null, headEls: null,
    };
    chatColumnState.set(key, cs);
  }
  return cs;
}

function chatDayLabel(ts) {
  const day = fmt(ts, {year: "numeric", month: "long", day: "numeric", weekday: "short"});
  if (ts == null) return day;
  const jstDay = ms => new Date(ms + 9 * 3600e3).toDateString();
  const today = jstDay(Date.now()), own = jstDay(ts * 1000);
  if (own === today) return `今日　${day}`;
  const yesterday = jstDay(Date.now() - 86400e3);
  return own === yesterday ? `昨日　${day}` : day;
}

function writeChatCols(cols) {
  state.chatCols = cols;
  writeScreenHash({cols: cols.length ? cols.join(",") : null});
}
// The open set in column order, as project ids for the hash.
function chatColsOrder() {
  return chatWorkspace.columns.filter(key => key !== "feed").map(key => chatColumn(key).project);
}
function chatPatientColumnCount(keys = chatWorkspace.columns) {
  return keys.filter(key => key !== "feed").length;
}
function chatCapColumns(keys) {
  const out = [];
  let patients = 0, omitted = 0;
  for (const key of new Set(keys)) {
    if (key === "feed" || patients < CHAT_PATIENT_COLUMN_LIMIT) {
      out.push(key);
      if (key !== "feed") ++patients;
    } else ++omitted;
  }
  return {keys: out, omitted};
}

function chatPatientRow(project) {
  if (project == null) return null;
  return state.patients.find(row => visibleChannel(row) && channelIds(row).includes(project)) || null;
}
function chatPatientName(project, fallback = null) {
  const row = chatPatientRow(project);
  return row && patientTitle(row) || fallback || `MCS ID ${project}`;
}
// A column's display name: the patient row when linked, else whatever the feed revealed.
function chatColumnName(cs) {
  if (cs.feed) return "すべての患者";
  return cs.name || chatPatientName(cs.project, null);
}

// ---------- concurrency-limited loader ----------
// At most three reads run at once. Waiting reads start in priority order, decided when a
// slot frees (so a re-selection moves a column up): the selected column first, then the
// columns in view, then the ones just outside it (PC prefetch margin); FIFO within a rank.
// A slot is held until its request settles — an aborted request frees it as soon as the
// browser rejects it, one without AbortController only when the network answers.
let chatReadsActive = 0, chatReadSeq = 0;
const chatReadQueue = [];
// Test-facing counters: API requests actually sent, and the highest concurrency reached.
// Restoring ten columns is not ten requests; these keep the two apart.
const chatReadStats = {requests: 0, peak: 0};
function chatReadPriority(cs) {
  if (cs.key === chatWorkspace.activeKey) return 0;
  return cs.inView ? 1 : 2;
}
function chatPumpReads() {
  while (chatReadsActive < CHAT_READ_CONCURRENCY && chatReadQueue.length) {
    let best = 0;
    for (let at = 1; at < chatReadQueue.length; at++) {
      if (chatReadPriority(chatReadQueue[at].cs) < chatReadPriority(chatReadQueue[best].cs)) best = at;
    }
    const [job] = chatReadQueue.splice(best, 1);
    if (job.cs.queued !== job) continue;  // superseded or cancelled before it started
    job.cs.queued = false;
    chatReadsActive += 1;
    chatReadStats.peak = Math.max(chatReadStats.peak, chatReadsActive);
    job.run().finally(() => {chatReadsActive -= 1; chatPumpReads();});
  }
}
function chatQueueRead(cs, kind, run) {
  if (cs.queued) {
    // One queue entry per column: the newer request replaces the stale one.
    const at = chatReadQueue.indexOf(cs.queued);
    if (at >= 0) chatReadQueue.splice(at, 1);
  }
  const job = {cs, kind, run};
  cs.queued = job;
  chatReadQueue.push(job);
  chatPumpReads();
}
// Cancelling also retires the read's token, so its answer is recognised as replaced even
// where AbortController does not exist and the request runs to completion.
function chatCancelRead(cs) {
  cs.readToken = ++chatReadSeq;
  try {cs.controller?.abort();} catch {}
  cs.controller = null;
  cs.loading = false;
  cs.postsEl?.removeAttribute("aria-busy");
  if (cs.queued) {
    const at = chatReadQueue.indexOf(cs.queued);
    if (at >= 0) chatReadQueue.splice(at, 1);
    cs.queued = false;
  }
}
// Whether a column is on screen for reading purposes — the one rule behind lazy first
// reads, refreshes and selection. Mobile shows only the selected column; a maximized column
// hides the rest; a PC without IntersectionObserver cannot tell, so every deck column counts.
function chatColumnShown(cs) {
  if (!cs.el || !chatWorkspace.columns.includes(cs.key)) return false;
  if (chatWorkspace.maximized && cs.key !== chatWorkspace.maximized) return false;
  if (mobileColumns()) return cs.key === chatWorkspace.activeKey;
  if (cs.feed && chatWorkspace.feedCollapsed) return false;
  if (!globalThis.IntersectionObserver) return true;
  return cs.key === chatWorkspace.activeKey || Boolean(cs.near);
}
// A shown column reads what it is missing: its first page, or the refresh it skipped
// while hidden. Columns already reading or waiting are left alone.
function chatEnsureRead(cs) {
  if (!chatColumnShown(cs) || cs.loading || cs.queued) return;
  if (cs.stale) {
    chatSetStale(cs, false);
    chatReadColumn(cs, {restart: true});
  } else if (!cs.loaded && !cs.error) chatReadColumn(cs, {});
}
// Waiting reads of columns that are no longer shown are dropped (they re-queue when shown
// again); reads already on the wire finish and fill the column's cache.
function chatDropHiddenReads() {
  for (const key of chatWorkspace.columns) {
    const cs = chatColumn(key);
    if (!cs.queued || chatColumnShown(cs)) continue;
    chatCancelRead(cs);
    if (cs.loaded) chatSetStale(cs, true);
  }
}
// A hidden column skips 「更新」 and only carries a mark; it reads when it is shown again.
function chatSetStale(cs, on) {
  cs.stale = on;
  if (!cs.el) return;
  if (on) cs.el.dataset.stale = "true";
  else delete cs.el.dataset.stale;
}

// ---------- rendering ----------
function chatPatientChip(row) {
  if (!row.patient_name) return null;
  const jump = el("button", null, "chat-patient", {type: "button"});
  jump.append(icon("patients"), el("span", row.patient_name));
  jump.title = "この患者の列を表示";
  jump.setAttribute("aria-label", `${row.patient_name} の列を表示`);
  jump.onclick = () => openOrFocusChatColumn(row.project_id, {name: row.patient_name});
  return jump;
}

// An explicit request is tier-1 reading, not one line inside the summary: the action
// zone's line moves out of the summary box to just under the heading, so it stays visible
// in every density. Moving (never copying) keeps the original-passage links working.
function chatHoistRequests(card, content) {
  const summaryBox = content.querySelector(".post-summary");
  if (!summaryBox) return;
  for (const line of summaryBox.querySelectorAll(".zone-act")) {
    const label = line.querySelector(".zone-label");
    if (!label || !label.textContent.startsWith("📌")) continue;
    line.classList.add("chat-request-line");
    content.querySelector(".post-heading").after(line);
    return;
  }
}
// Compact density folds tier-2/3 (stamps, confirmations, fetch states, commands) into one
// disclosure. What decides care — urgency, missing bodies, missing replies, uncertainty —
// is a warning and never folds; neither does an observed edit or deletion of the post.
function chatFoldTiers(card, content) {
  const footer = content.querySelector(".post-footer");
  const commands = content.querySelector(".post-commands");
  if (!footer && !commands) return;
  const details = el("details", null, "chat-tiers",
    el("summary", "状態・確認・操作"));
  const keep = el("div", null, "post-footer chat-footer-keep");
  if (footer) {
    for (const node of [...footer.children]) {
      const classes = node.className || "";
      const warning = /chip-warn|chip-urgent|observed-change/.test(classes);
      const primary = /reply-link|post-original|chat-inline-replies-toggle/.test(classes);
      if (warning || primary) keep.append(node);
      else details.append(node);
    }
    if (footer.children.length === 0) footer.remove();
  }
  if (commands) details.append(commands);
  if (details.children.length > 1) content.append(details);
  if (keep.children.length) content.append(keep);
}
// A short post reads faster as its own text than as a summary: at most 80 characters (the
// count the card's 「原文（N字）」 shows) and at most two lines.
const CHAT_SHORT_BODY = 80, CHAT_SHORT_LINES = 2;
function chatShortBody(text) {
  if (!text) return false;
  return Array.from(text).length <= CHAT_SHORT_BODY && text.replace(/\s+$/, "").split("\n").length <= CHAT_SHORT_LINES;
}
// A short post shown in full needs no restatement. Summary lines that only repeat its text
// (the headline and the plain change zones) leave; urgency, conditional requests and the
// hearsay / family / unverified qualifiers stay, because the text alone does not flag them.
function chatTrimShortSummary(content) {
  const box = content.querySelector(".post-summary");
  if (!box) return;
  for (const line of [...box.children]) {
    if (/post-summary-head/.test(line.className)) continue;
    if (!/\bzone-(urgent|act|aside)\b/.test(line.className)) line.remove();
  }
  if (box.children.length <= 1) box.remove();
  else box.querySelector(".zone-legend")?.remove();  // its counts described the removed lines too
}
// Three densities, deck-wide with a per-column override.
const CHAT_DENSITIES = [["standard", "標準"], ["compact", "コンパクト"], ["original", "原文重視"]];
function chatDensity(cs) {return cs?.density || chatWorkspace.density;}
function chatDensityLabel(key) {return CHAT_DENSITIES.find(([value]) => value === key)?.[1] || "標準";}
// Replies open inside the card through the shared thread reader (replySection), with the
// column as its scroll panel. An opened thread is column state: a re-render re-attaches the
// same section instead of reading it again, and a new snapshot generation reads it afresh.
function chatInlineReply(reply) {
  const card = post(reply, false);
  card.className += " chat-inline-reply";
  const stray = card.querySelector(".chip-info");
  if (stray?.textContent === "返信の検索結果") stray.textContent = "返信";
  return card;
}
function chatInlineThread(row, cs, key) {
  const kept = cs.inlineThreads.get(key);
  if (kept && kept.generation === state.generation) return kept;
  const project = row.project_id;
  const entry = {generation: state.generation, thread: null};
  const current = () => chatColumnState.get(cs.key) === cs && cs.inlineThreads.get(key) === entry &&
    project != null && scopeAllowsProject(project);
  const {thread, readReplies} = replySection({source: row, project, current,
    read: (kind, values) => api(kind, values), render: chatInlineReply,
    scrollPanel: () => cs.postsEl || $("timeline")});
  thread.className += " chat-inline-thread";
  entry.thread = thread;
  kept?.thread.remove();
  cs.inlineThreads.set(key, entry);
  void readReplies(null);
  return entry;
}
function chatInlineToggle(row, cs, key, content) {
  const button = el("button", null, "text-button chat-inline-replies-toggle", {type: "button"});
  const sync = () => {
    const open = cs.openReplies.has(key);
    button.textContent = open ? "返信を閉じる" : `返信${row.stored_replies}件をここで開く`;
    button.setAttribute("aria-expanded", String(open));
  };
  sync();
  button.onclick = () => {
    if (cs.openReplies.has(key)) {
      cs.openReplies.delete(key);
      cs.inlineThreads.get(key)?.thread.remove();
    } else {
      cs.openReplies.add(key);
      content.append(chatInlineThread(row, cs, key).thread);
    }
    sync();
  };
  return button;
}
// ---------- review position: 「ここまで確認」 ----------
// Review work breaks constantly — a phone call, a visitor — and the interruption costs the
// mental position: which posts in this column are already absorbed. One tap on a card marks
// it as the review frontier: the strip reads 「ここまで確認済み」 for this post and everything
// newer above it, and the unread remainder below is where the review resumes. The mark is a
// per-column session memory, so it survives moving between screens but never leaves memory.
function chatToggleReviewed(cs, key) {
  cs.reviewedKey = cs.reviewedKey === key ? null : key;
  renderChatPosts(cs);
}
function chatReviewedButton(cs, key) {
  const on = cs.reviewedKey === key;
  const button = el("button", null, "chat-reviewed-toggle" + (on ? " active" : ""), {type: "button"});
  button.setAttribute("aria-pressed", String(on));
  button.title = on ? "確認の位置の印をはずす" : "この投稿まで確認した印をつける";
  button.replaceChildren(icon("check"), el("span", on ? "確認位置" : "ここまで確認", "sr-only"));
  button.onclick = () => chatToggleReviewed(cs, key);
  return button;
}
function chatPost(row, cs, {feed = false, cont = false} = {}) {
  const density = chatDensity(cs);
  const card = post(row, false);
  card.dataset.message = `${row.project_id}:${row.message_id}`;
  if (cont) card.classList.add("chat-post-cont");
  if (density !== "standard") card.dataset.density = density;
  const content = card.querySelector(".post-content");
  if (!content) return card;
  // A feed reply card leads with its root's opening lines, so a late answer to an old
  // post reads in context without opening the detail. Activating the card's detail
  // button lands on this reply inside the thread.
  if ("reply_card" in row) {
    const quote = el("div", null, "chat-reply-quote");
    const root = row.reply_card;
    if (root) {
      const head = el("div", null, "chat-reply-quote-head");
      head.append(el("span", `返信先: ${root.sender_name || "投稿者未取得"}`),
        el("time", postTime(root.posted_at_ts), "timestamp"));
      quote.append(head);
      // A deleted root is said as such — never as "not fetched", and its old text is not repeated.
      if (root.body_state === "deleted") quote.append(el("p", "削除された投稿への返信です。", "state-note"));
      else quote.append(el("p", root.snippet || "返信先の本文は未取得です。", "chat-reply-quote-text"));
    } else {
      quote.append(el("p", "返信先の投稿は保存されていません。", "state-note"));
    }
    content.prepend(quote);
    const stray = card.querySelector(".chip-info");
    if (stray?.textContent === "返信の検索結果") stray.textContent = "返信";
  }
  const footer = content.querySelector(".post-footer");
  const original = footer?.querySelector(".post-original") || content.querySelector(".post-original");
  const shortBody = chatShortBody(row.body_text);
  if (original) {
    if (original.parentNode === footer) content.insertBefore(original, footer);
    // Short posts lead with their text (80 characters, two lines at most): it is faster to
    // read than its summary. 原文重視 opens every original.
    if ((shortBody || density === "original") && !cs.expandedPostsTouched.has(card.dataset.message)) original.open = true;
    // The open/closed original is part of the column state: it survives navigation.
    if (cs.expandedPosts.has(card.dataset.message)) original.open = true;
    original.addEventListener("toggle", () => {
      cs.expandedPostsTouched.add(card.dataset.message);
      if (original.open) cs.expandedPosts.add(card.dataset.message);
      else cs.expandedPosts.delete(card.dataset.message);
    });
  }
  if (feed) {
    const patient = chatPatientChip(row);
    if (patient) content.prepend(patient);
  }
  // Hoisting and folding run after the original has found its final place. A short post
  // shown in full drops the summary lines that only restate it — after the request line
  // has moved out, so the request stays tier-1.
  chatHoistRequests(card, content);
  if (shortBody && original?.open) chatTrimShortSummary(content);
  // A root with stored replies opens them in place; the toggle sits beside the detail link.
  const key = card.dataset.message;
  const replyToggle = !row.parent_id && row.stored_replies > 0 ? chatInlineToggle(row, cs, key, content) : null;
  if (replyToggle) {
    const link = content.querySelector(".reply-link");
    if (link) link.after(replyToggle);
    else content.append(replyToggle);
  }
  // The save toggle is a card-level command, so it folds with the other operations in compact.
  const save = chatSaveButton(row);
  const reviewed = chatReviewedButton(cs, card.dataset.message);
  const commands = content.querySelector(".post-commands");
  if (commands) commands.append(save, reviewed);
  else content.append(el("div", null, "post-commands", save, reviewed));
  if (cs.reviewedKey === card.dataset.message) {
    card.className += " chat-reviewed";
    card.prepend(el("div", "ここまで確認済み", "chat-reviewed-strip", {role: "note"}));
  }
  if (density === "compact") chatFoldTiers(card, content);
  if (replyToggle && cs.openReplies.has(key)) content.append(chatInlineThread(row, cs, key).thread);
  return card;
}

// ---------- feed arrangements: time / per-patient / per-change ----------
// The tiered summary's zones already carry the grouping the arrangements need; no new
// inference runs for them. Everything arranges only what the column has loaded, and the
// views say so — grouping never claims to cover posts beyond the read window.
const CHAT_ZONE_ORDER = ["action", "medication", "condition", "measurements", "services", "life"];
const CHAT_ZONE_NAMES = {action: "依頼", medication: "薬", condition: "状態", measurements: "測定",
  services: "予定・出来事", life: "生活・意向", hearsay: "伝聞", others: "ご家族・ほかの方", unverified: "原文で確かめる"};
function chatZoneItems(row) {
  const out = [];
  for (const zone of row.summary_zones || []) {
    for (const item of zone.items || []) out.push({zone: zone.key, label: CHAT_ZONE_NAMES[zone.key] || zone.label, text: item.text, row});
  }
  return out;
}
// ---------- quick filters ----------
// Structured reads over the loaded window, no typing needed. Every condition answers true
// (matches), false (does not) or null (what the server sent cannot decide it): the one table
// below defines all three, and the bar, the counts and the note read it. Selected conditions
// combine with OR; a post counts once however many it matches. Deleted posts are outside every
// condition; undecidable posts are counted apart by reason and can be shown on request.
function chatRowBasis(row) {
  if (row.body_state === "deleted") return "deleted";
  if (row.body_state && row.body_state !== "full") return "unfetched";
  // A post with no summary yet (or an older server that does not say) cannot be judged by its
  // content; only a finished summary with no lines means "nothing classified".
  if (!chatZoneItems(row).length && !(row.summary_lines || []).some(line => line?.trim()) &&
      row.summary_state !== "done") return "pending";
  return "ok";
}
const chatZoneTest = key => row => chatZoneItems(row).some(item => item.zone === key) ? true : chatRowBasis(row) === "ok" ? false : null;
const chatBool = value => typeof value === "boolean" ? value : null;
const CHAT_FILTERS = [
  // [key, label, tier, test, title]
  ["action", "依頼", "main", chatZoneTest("action")],
  ["medication", "薬剤", "main", chatZoneTest("medication")],
  ["reply", "返信", "main", row => Boolean(row.parent_id)],
  ["condition", "症状・状態", "more", chatZoneTest("condition")],
  ["measurements", "測定", "more", chatZoneTest("measurements")],
  ["services", "予定", "more", chatZoneTest("services")],
  // A post whose body is not fetched cannot say it has no attachments.
  ["attachment", "添付", "more", row => (row.attachments || []).length > 0 ? true : chatRowBasis(row) === "unfetched" ? null : false],
  ["mention_self", "自分宛て", "more", row => chatBool(row.flags?.mention_self?.value),
    "取得に使っている MCS アカウント宛ての @メンションです。操作者ごとの宛先ではありません。"],
  ["own_station", "自事業所発", "more", row => row.sender_own_station == null ? null : Boolean(row.sender_own_station && !row.sender_self),
    "自事業所の職員の投稿です（取得に使っているアカウント本人の投稿は除きます）。"],
  ["own_station_mention", "自事業所宛て", "more", row => chatBool(row.mention_own_station), "自事業所宛ての投稿です。"],
  ["review", "要確認", "more", row => row.urgency?.review === true ? true : row.urgency || chatRowBasis(row) === "ok" ? false : null,
    "要約で確認が必要とされた投稿です。"],
  ["unclassified", "未分類", "more", row => chatRowBasis(row) === "ok" ? !chatZoneItems(row).length : null,
    "要約はあるものの、どの分類にも当たらなかった投稿です。"],
  // The catch-all: what no other condition holds (未分類 aside, which it contains), so nothing
  // falls between the cracks.
  ["uncovered", "どれにも当たらない", "more", row => {
    if (chatRowBasis(row) !== "ok") return null;
    const answers = CHAT_FILTERS.filter(([key]) => !["uncovered", "unclassified"].includes(key)).map(([, , , test]) => test(row));
    // Any match: covered. Any condition it cannot decide: it cannot be said to match none.
    return answers.includes(true) ? false : answers.includes(null) ? null : true;
  },
  "ほかのどの条件にも当たらない投稿です（未分類の投稿を含みます）。"],
];
function chatFilterTest(key) {return CHAT_FILTERS.find(([name]) => name === key)?.[3] || (() => null);}
function chatFilterLabel(key) {return CHAT_FILTERS.find(([name]) => name === key)?.[1] || key;}
// The loaded window split by the selected conditions: matched (any true), undecidable (none
// true, some null), and the deleted posts no condition covers.
function chatFilterSplit(cs) {
  const tests = [...cs.filters].map(chatFilterTest);
  const matched = [], undecided = [], excluded = [];
  for (const row of cs.items) {
    if (row.body_state === "deleted") {excluded.push(row); continue;}
    const answers = tests.map(test => test(row));
    if (answers.includes(true)) matched.push(row);
    else if (answers.includes(null)) undecided.push(row);
  }
  return {matched, undecided, excluded};
}
function chatFilteredItems(cs) {
  if (!cs.filters.size) return cs.items;
  const {matched, undecided} = chatFilterSplit(cs);
  if (!cs.showUndecided) return matched;
  const keep = new Set([...matched, ...undecided]);
  return cs.items.filter(row => keep.has(row));
}
// Selecting or clearing conditions. The first condition remembers where the unfiltered reader
// was; clearing them all returns there.
function chatSetFilters(cs, keys) {
  const before = cs.filters.size;
  if (!before && keys.size) cs.unfilteredPlace = {top: cs.postsEl?.scrollTop ?? cs.scrollTop, anchor: chatCaptureAnchor(cs) || cs.anchor};
  cs.filters = keys;
  if (!keys.size) cs.showUndecided = false;
  if (before && !keys.size && cs.unfilteredPlace) {
    cs.scrollTop = cs.unfilteredPlace.top;
    cs.anchor = cs.unfilteredPlace.anchor;
    cs.unfilteredPlace = null;
    renderChatPosts(cs, {switched: true});
  } else renderChatPosts(cs);
}
function chatFilterButton(cs, key, label, title) {
  const button = el("button", null, "chat-filter", {type: "button"});
  button.dataset.filter = key;
  if (title) button.title = title;
  button.onclick = () => {
    const next = new Set(cs.filters);
    if (next.has(key)) next.delete(key); else next.add(key);
    chatSetFilters(cs, next);
  };
  button.append(el("span", label), el("span", "", "chat-filter-count"));
  return button;
}
// The bar's state and counts follow the loaded window; a condition no loaded post can decide is
// disabled with the reason. The head shows what is applied, with a one-tap 解除.
function syncChatFilterBar(cs) {
  const els = cs.filterEls;
  if (!els) return;
  const live = cs.items.filter(row => row.body_state !== "deleted");
  for (const button of els.bar.querySelectorAll(".chat-filter")) {
    const key = button.dataset.filter;
    if (!key) continue;  // その他 only opens the second row
    if (key === "all") {
      const on = !cs.filters.size;
      button.setAttribute("aria-pressed", String(on));
      button.classList.toggle("active", on);
      continue;
    }
    const test = chatFilterTest(key);
    const answers = live.map(test);
    const count = answers.filter(answer => answer === true).length;
    const decidable = !live.length || answers.some(answer => answer !== null);
    const on = cs.filters.has(key);
    button.setAttribute("aria-pressed", String(on));
    button.classList.toggle("active", on);
    button.querySelector(".chat-filter-count").textContent = cs.loaded ? String(count) : "";
    button.disabled = !decidable && !on;
    const title = CHAT_FILTERS.find(([name]) => name === key)?.[4] || "";
    button.title = decidable ? title : "読込み済みの投稿には、この条件を判定できる情報がありません。";
  }
  els.more.setAttribute("aria-expanded", String(cs.filtersMore));
  els.moreRow.hidden = !cs.filtersMore;
  els.active.hidden = !cs.filters.size;
  if (cs.filters.size) {
    els.activeText.textContent = `絞込み: ${[...cs.filters].map(chatFilterLabel).join("・")}`;
  }
}

function chatPatientGroups(items) {
  // Group by the patient, not the room: the two rooms of one chart are one person. The
  // channel resolution is whatever the loaded list knows; rooms it cannot resolve stay
  // their own group, never merged into a patient they might not belong to, and say so; a
  // facility's shared room is its own group too.
  const groups = new Map();
  for (const row of items) {
    const patient = chatPatientRow(row.project_id);
    const ids = patient ? channelIds(patient) : [];
    const key = ids.length ? ids[0] : row.project_id;
    if (!groups.has(key)) {
      groups.set(key, {project: key, name: patient ? patientTitle(patient) : row.patient_name, rows: [], replies: 0, latest: null,
        kind: !patient ? "unresolved" : patient.is_group ? "shared" : "person"});
    }
    const group = groups.get(key);
    group.rows.push(row);
    if (row.parent_id) group.replies += 1;
    if (row.posted_at_ts != null) group.latest = Math.max(group.latest ?? row.posted_at_ts, row.posted_at_ts);
    if (!group.name && row.patient_name) group.name = row.patient_name;
  }
  const latest = group => group.latest ?? -Infinity;
  return [...groups.values()].sort((a, b) => latest(b) - latest(a));
}
// The per-patient brief: zone items in reading order. The same sentence from several posts is
// one line that keeps every post it came from (time, sender, room), newest first; posts whose
// summary cannot be confirmed and posts marked urgent or for review are counted.
const CHAT_BRIEF_ZONES = [...CHAT_ZONE_ORDER, "unverified"];
const CHAT_BRIEF_SHOWN = 3;
function chatGroupBrief(group) {
  const lines = new Map();
  const rows = [...group.rows].sort((a, b) => (b.posted_at_ts ?? -1) - (a.posted_at_ts ?? -1));
  for (const key of CHAT_BRIEF_ZONES) {
    for (const row of rows) {
      for (const item of chatZoneItems(row)) {
        if (item.zone !== key) continue;
        const id = `${key}\n${item.text}`;
        if (!lines.has(id)) lines.set(id, {...item, refs: []});
        lines.get(id).refs.push(row);
      }
    }
  }
  const unsummarized = group.rows.filter(row => row.body_state !== "deleted" &&
    !(row.summary_lines || []).some(line => line?.trim())).length;
  const warnings = group.rows.filter(row => row.urgency?.label || row.urgency?.review).length;
  return {bullets: [...lines.values()], unsummarized, warnings};
}
function chatBriefRefLabel(row, rooms) {
  return [postTime(row.posted_at_ts), row.sender_name, rooms > 1 ? `MCS ID ${row.project_id}` : null].filter(Boolean).join(" · ");
}
function renderChatPatientView(cs, fragment, items) {
  // What was summed: only the loaded window, parents and replies counted apart.
  const roots = items.filter(row => !row.parent_id).length, replies = items.length - roots;
  const more = cs.cursor || cs.repliesCursor;
  // While news waits in the pill, the patients keep the order the reader last accepted: a
  // refresh never moves a card under the reader's eyes. Accepting (the pill, or the top) re-sorts.
  let groups = chatPatientGroups(items);
  const held = Boolean(cs.groupOrder && chatDiffCount(cs));
  if (held) {
    const at = new Map(cs.groupOrder.map((key, index) => [key, index]));
    groups = groups.map((group, index) => ({group, index}))
      .sort((a, b) => (at.get(a.group.project) ?? 1e9 + a.index) - (at.get(b.group.project) ?? 1e9 + b.index))
      .map(entry => entry.group);
  } else cs.groupOrder = groups.map(group => group.project);
  fragment.append(el("p", `読込み済みの範囲（投稿${roots}件・返信${replies}件）を患者ごとにまとめています。` +
    (more ? "続きは投稿順の表示で読み込めます。" : "") +
    (held ? "並びは更新前のままです。上の帯を押すと新しい順に並べ直します。" : ""), "chat-group-scope"));
  for (const group of groups) {
    const card = el("section", null, "chat-group");
    const head = el("div", null, "chat-group-head");
    const name = el("h3", group.name || `MCS ID ${group.project}`);
    head.append(name);
    if (group.kind === "shared") head.append(el("span", "施設の共有部屋", "chat-group-kind"));
    if (group.kind === "unresolved") head.append(el("span", "患者を確認できない部屋", "chat-group-kind"));
    const {bullets, unsummarized, warnings} = chatGroupBrief(group);
    const meta = el("div", null, "chat-group-meta");
    const counts = `投稿${group.rows.length - group.replies}` + (group.replies ? `・返信${group.replies}` : "");
    meta.append(el("span", `最終 ${postTime(group.latest)}`), el("span", counts));
    if (warnings) meta.append(el("span", `緊急・要確認 ${warnings}件`, "chat-group-warn"));
    head.append(meta);
    card.append(head);
    if (bullets.length) {
      const briefKey = "b" + group.project;
      const all = cs.expandedGroups.has(briefKey);
      const shown = all ? bullets : bullets.slice(0, CHAT_BRIEF_SHOWN);
      const rooms = new Set(group.rows.map(row => row.project_id)).size;
      const list = el("ul", null, "chat-group-brief");
      for (const item of shown) {
        const line = el("li", null, "chat-group-line");
        const [newest, ...older] = item.refs;
        const jump = el("button", null, "chat-group-jump", {type: "button"});
        jump.append(el("span", item.label, "chat-group-zone"), item.text,
          el("small", chatBriefRefLabel(newest, rooms), "chat-group-ref-meta"));
        jump.title = "根拠の投稿を開く";
        jump.onclick = () => openDetail(newest);
        line.append(jump);
        if (older.length) {
          // The same sentence was reported again: every report stays reachable on its own.
          const again = el("div", null, "chat-group-refs", {role: "group", "aria-label": "同じ内容のほかの報告"});
          again.append(el("span", `同じ内容の報告 ほか${older.length}件:`, "chat-group-refs-label"));
          for (const row of older) {
            const ref = el("button", chatBriefRefLabel(row, rooms), "text-button chat-group-ref", {type: "button"});
            ref.onclick = () => openDetail(row);
            again.append(ref);
          }
          line.append(again);
        }
        list.append(line);
      }
      card.append(list);
      if (bullets.length > CHAT_BRIEF_SHOWN) {
        // The rest stays one key press away, and what it holds is never silent.
        const hidden = bullets.slice(CHAT_BRIEF_SHOWN);
        const requests = hidden.filter(item => item.zone === "action").length;
        const checks = hidden.filter(item => item.zone === "unverified").length;
        const extra = [requests && `依頼 ${requests}件`, checks && `原文で確かめる ${checks}件`].filter(Boolean).join("・");
        const toggle = el("button", all ? "要点をたたむ" : `ほか${hidden.length}件の要点を表示` + (extra ? `（${extra}）` : ""),
          "text-button chat-group-more", {type: "button"});
        toggle.dataset.focusKey = "brief:" + group.project;
        toggle.setAttribute("aria-expanded", String(all));
        toggle.onclick = () => {
          if (all) cs.expandedGroups.delete(briefKey); else cs.expandedGroups.add(briefKey);
          renderChatPosts(cs);
        };
        card.append(toggle);
      }
    }
    if (unsummarized) card.append(el("p", `うち${unsummarized}件は要約を確認できません。原文で確認してください。`, "state-note"));
    const actions = el("div", null, "chat-group-actions");
    const expand = el("button", null, "text-button", {type: "button"});
    const openKey = "g" + group.project;
    expand.dataset.focusKey = "related:" + group.project;
    const expanded = cs.expandedGroups.has(openKey);
    const syncExpand = () => {
      expand.textContent = `${cs.expandedGroups.has(openKey) ? "関連投稿を閉じる" : `関連投稿${group.rows.length}件`}`;
      expand.setAttribute("aria-expanded", String(cs.expandedGroups.has(openKey)));
    };
    syncExpand();
    expand.onclick = () => {
      if (cs.expandedGroups.has(openKey)) cs.expandedGroups.delete(openKey);
      else cs.expandedGroups.add(openKey);
      renderChatPosts(cs);
    };
    const open = el("button", "患者チャットを開く", "text-button", {type: "button"});
    open.onclick = () => openOrFocusChatColumn(group.project, {name: group.name});
    actions.append(expand, open);
    card.append(actions);
    if (expanded) {
      const postsBox = el("div", null, "chat-group-posts");
      for (const row of group.rows) postsBox.append(chatPost(row, cs, {feed: false}));
      card.append(postsBox);
    }
    fragment.append(card);
  }
}

function renderChatChangeView(cs, fragment, items) {
  const byZone = new Map(), unclassified = [];
  for (const row of items) {
    const items = chatZoneItems(row);
    if (!items.length) {unclassified.push(row); continue;}
    for (const item of items) {
      if (!byZone.has(item.zone)) byZone.set(item.zone, []);
      byZone.get(item.zone).push(item);
    }
  }
  const keys = [...CHAT_ZONE_ORDER, "hearsay", "others", "unverified"].filter(key => byZone.has(key));
  for (const key of keys) {
    const items = byZone.get(key);
    const section = el("section", null, "chat-change-zone");
    section.append(el("h3", CHAT_ZONE_NAMES[key] || key));
    const list = el("ul", null, "chat-change-list");
    const openKey = "z" + key;
    const cap = cs.expandedGroups.has(openKey) ? Infinity : 20;
    const seen = new Set();
    let shown = 0;
    for (const item of items) {
      const dedupeKey = `${item.row.project_id}:${item.text}`;
      if (seen.has(dedupeKey) || shown >= cap) continue;
      seen.add(dedupeKey);
      shown += 1;
      const line = el("li", null, "chat-group-line");
      const jump = el("button", null, "chat-group-jump", {type: "button"});
      jump.append(el("span", item.row.patient_name || `MCS ID ${item.row.project_id}`, "chat-group-zone"),
        item.text,
        el("time", postTime(item.row.posted_at_ts), "timestamp"));
      jump.title = "根拠の投稿を開く";
      jump.onclick = () => openDetail(item.row);
      line.append(jump);
      list.append(line);
    }
    section.append(list);
    const distinct = new Set(items.map(item => `${item.row.project_id}:${item.text}`)).size;
    if (distinct > 20) {
      // The 21st and later lines are one key press away.
      const open = cs.expandedGroups.has(openKey);
      const toggle = el("button", open ? "20件までに戻す" : `ほか${distinct - shown}件を表示`, "text-button chat-change-more", {type: "button"});
      toggle.dataset.focusKey = "zone:" + key;
      toggle.setAttribute("aria-expanded", String(open));
      toggle.onclick = () => {
        if (open) cs.expandedGroups.delete(openKey); else cs.expandedGroups.add(openKey);
        renderChatPosts(cs);
      };
      section.append(toggle);
    }
    fragment.append(section);
  }
  if (unclassified.length) {
    // Why each post has no line here, by reason: none of them is assumed to say nothing.
    const reasons = {ok: 0, pending: 0, unfetched: 0, deleted: 0};
    for (const row of unclassified) reasons[chatRowBasis(row)] += 1;
    const parts = [reasons.ok && `未分類 ${reasons.ok}件`, reasons.pending && `解析待ち ${reasons.pending}件`,
      reasons.unfetched && `本文未取得 ${reasons.unfetched}件`, reasons.deleted && `削除 ${reasons.deleted}件`].filter(Boolean).join("・");
    const note = el("p", `分類の行がない投稿 ${unclassified.length}件（${parts}）。投稿順の表示に原文があります。`, "state-note chat-change-unclassified");
    fragment.append(note);
  }
}

// The sender is matched by the server's opaque sender key. An older server without the key
// falls back to the display name; a missing key or name never matches anything.
function chatSameSender(a, b) {
  if ("sender_key" in a || "sender_key" in b) return a.sender_key != null && a.sender_key === b.sender_key;
  return Boolean(a.sender_name) && a.sender_name === b.sender_name;
}
// Rebuild a column's posts from its cached items. Cheaper than it looks: pages arrive in
// chunks of 50 and renders only happen on data change, never on scroll. Every rebuild keeps
// the reader on the same post: rows can arrive above it (new posts, older replies merged by
// their time), so the pixel offset alone would point at unrelated content.
function renderChatPosts(cs, {switched = false} = {}) {
  const posts = cs.postsEl;
  if (!posts) return;
  // While a search for the remembered post is pending, that post wins over whatever card
  // happens to be at the top; a remount (no cards yet) falls back to the remembered anchor;
  // switching arrangements restores the place that arrangement had.
  const live = cs.seek || switched ? null : chatCaptureAnchor(cs);
  const anchor = live || cs.anchor;
  // A toggle inside the posts re-renders them: focus returns to the same control afterwards.
  const active = document.activeElement;
  const focusKey = active && posts.contains?.(active) ? active.dataset?.focusKey : null;
  const fragment = document.createDocumentFragment();
  const items = chatFilteredItems(cs);
  if (cs.feed && cs.feedView === "patient") renderChatPatientView(cs, fragment, items);
  else if (cs.feed && cs.feedView === "change") renderChatChangeView(cs, fragment, items);
  else {
    let lastDay = null, previous = null;
    for (const row of items) {
      const day = chatDayLabel(row.posted_at_ts);
      if (day !== lastDay) {fragment.append(el("h3", day, "date-divider")); lastDay = day; previous = null;}
      // Consecutive posts by the same sender in the same room and thread read as one train
      // of thought: tighter spacing, never merged identity; each keeps its own time.
      // Patients, threads and days always break the run.
      const cont = Boolean(previous && chatSameSender(row, previous) && row.project_id === previous.project_id &&
        (row.parent_id ?? null) === (previous.parent_id ?? null));
      fragment.append(chatPost(row, cs, {feed: cs.feed, cont}));
      previous = row;
    }
  }
  const status = el("p", null, "empty", {role: "status"});
  const more = el("button", "さらに過去の投稿を表示", "button chat-more", {type: "button"});
  more.hidden = true;
  posts.replaceChildren(fragment, status, more);
  syncChatSaveButtons();
  syncChatColumnTail(cs);
  syncChatFilterBar(cs);
  posts.scrollTop = cs.scrollTop;
  cs.lastSetTop = posts.scrollTop;
  if (chatRestoreAnchor(cs, anchor)) {
    cs.anchor = anchor;
    cs.seek = null;
  }
  if (focusKey) posts.querySelector(`[data-focus-key="${focusKey}"]`)?.focus({preventScroll: true});
}
// Status line, the paging button and the new-posts pill reflect the column state.
function syncChatColumnTail(cs) {
  const posts = cs.postsEl;
  if (!posts) return;
  const status = posts.querySelector(".empty");
  const more = posts.querySelector(".chat-more");
  const empty = cs.loaded && !cs.items.length && !cs.error;
  if (!cs.loaded && (cs.loading || cs.queued)) {
    status.hidden = false;
    status.textContent = "投稿を読込中…";
  } else if (empty) {
    status.hidden = false;
    status.textContent = cs.feed
      ? "表示できる投稿はまだありません。収集が進むとここに並びます。"
      : "この患者の保存済みの投稿はありません。";
  } else if (cs.loaded && cs.filters.size && !chatFilteredItems(cs).length && !cs.error) {
    status.hidden = false;
    status.textContent = "この範囲で一致なし（読込み済みの投稿に、選んだ条件に当たるものはありません）。";
  } else if (!cs.error) {
    status.hidden = true;
  }
  // One read per column at a time: while one runs, both paging buttons wait and say so.
  const busy = Boolean(cs.loaded && (cs.loading || cs.queued));
  const limitReached = Boolean(cs.cursor && cs.items.length >= CHAT_POST_LIMIT);
  more.hidden = !cs.cursor || limitReached;
  more.disabled = busy;
  more.textContent = busy && cs.readKind === "page" ? "読込中…" : "さらに過去の投稿を表示";
  more.onclick = () => {if (cs.cursor) chatReadColumn(cs, {page: true});};
  let limitNote = posts.querySelector(".chat-post-limit");
  if (limitReached) {
    if (!limitNote) {
      const again = el("button", "最新から読み直す", "text-button chat-post-limit-reset", {type: "button"});
      again.dataset.focusKey = "post-limit-reset";
      again.onclick = () => {
        chatResetWindow(cs);
        cs.scrollTop = 0; cs.anchor = null; cs.seek = null; cs.restoreFailed = false;
        renderChatPosts(cs);
        chatReadColumn(cs, {restart: true});
      };
      limitNote = el("p", null, "chat-post-limit", {role: "status"},
        `表示を軽く保つため、読込みは${CHAT_POST_LIMIT}件までです。これより過去は検索で確認してください。`, again);
      more.after(limitNote);
    }
    limitNote.querySelector(".chat-post-limit-reset").disabled = busy;
  } else limitNote?.remove();
  let filterNote = posts.querySelector(".chat-filter-note");
  if (cs.filters.size && cs.loaded) {
    if (!filterNote) {
      filterNote = el("div", null, "chat-filter-note", {role: "status"});
      posts.append(filterNote);
    }
    const {matched, undecided, excluded} = chatFilterSplit(cs);
    const labels = [...cs.filters].map(chatFilterLabel).join("・");
    const lines = [el("p", `「${labels}」${cs.filters.size > 1 ? "のいずれか" : ""}に当たる投稿${matched.length}件を、読込み済みの範囲から表示しています。`)];
    if (undecided.length) {
      // What could not be decided, by reason, and the way to read them.
      const reasons = {pending: 0, unfetched: 0, ok: 0};
      for (const row of undecided) reasons[chatRowBasis(row)] = (reasons[chatRowBasis(row)] || 0) + 1;
      const parts = [reasons.pending && `解析待ち ${reasons.pending}件`, reasons.unfetched && `本文未取得 ${reasons.unfetched}件`,
        reasons.ok && `判定に必要な情報なし ${reasons.ok}件`].filter(Boolean).join("・");
      const show = el("button", cs.showUndecided ? "判定できない投稿を隠す" : "判定できない投稿も表示", "text-button chat-filter-undecided", {type: "button"});
      show.setAttribute("aria-pressed", String(cs.showUndecided));
      show.dataset.focusKey = "undecided";
      show.onclick = () => {cs.showUndecided = !cs.showUndecided; renderChatPosts(cs);};
      lines.push(el("p", null, null, `判定できない投稿 ${undecided.length}件（${parts}）。`, show));
    }
    if (excluded.length) lines.push(el("p", `削除された投稿${excluded.length}件は絞込みの対象外です。`));
    filterNote.replaceChildren(...lines);
  } else filterNote?.remove();
  let restoreNote = posts.querySelector(".chat-restore-note");
  if (cs.restoreFailed) {
    if (!restoreNote) {
      restoreNote = el("p", "元の位置を復元できません。最新の投稿から表示しています。", "chat-restore-note", {role: "status"});
      posts.prepend(restoreNote);
    }
  } else restoreNote?.remove();
  let notice = posts.querySelector(".chat-deck-notice");
  if (cs.feed && chatWorkspace.notice) {
    if (!notice) {
      notice = el("p", null, "chat-deck-notice", {role: "status"});
      posts.prepend(notice);
    }
    notice.textContent = chatWorkspace.notice;
  } else notice?.remove();
  // Replies beyond the first window: a server with the continuation offers 「以前の返信を
  // 表示」 (queued like any read); an older server only says some may be missing.
  let repliesMore = posts.querySelector(".chat-replies-more");
  if (!repliesMore) {
    repliesMore = el("button", "以前の返信を表示", "button chat-replies-more", {type: "button"});
    more.before(repliesMore);
  }
  repliesMore.hidden = !cs.repliesCursor;
  repliesMore.disabled = busy;
  repliesMore.textContent = busy && cs.readKind === "replies" ? "読込中…" : "以前の返信を表示";
  repliesMore.onclick = () => {if (cs.repliesCursor) chatReadColumn(cs, {replies: true});};
  let note = posts.querySelector(".chat-replies-note");
  const noteText = cs.repliesCursor
    ? "返信は新しいものから表示しています。以前の返信は、読み込むと投稿の日時の位置に加わります。"
    : cs.repliesTruncated && !cs.repliesContinuation
      ? "古い返信はここに並びきらないことがあります。患者の画面ではすべての返信を確認できます。" : null;
  if (noteText) {
    if (!note) {
      note = el("p", null, "chat-replies-note");
      repliesMore.before(note);
    }
    note.textContent = noteText;
  } else note?.remove();
}

// The reading position as a message anchor: the first card visible in the column's scroll
// port plus its pixel distance from the port's top. Layout-less environments (tests) simply
// capture nothing and keep the plain pixel fallback inside renderChatPosts.
function chatCaptureAnchor(cs) {
  const posts = cs.postsEl;
  if (!posts || typeof posts.getBoundingClientRect !== "function") return null;
  const viewTop = posts.getBoundingClientRect().top;
  for (const card of posts.querySelectorAll(".post")) {
    if (!card.dataset?.message) continue;
    const rect = card.getBoundingClientRect();
    if (rect.bottom > viewTop + 1) return {message: card.dataset.message, delta: rect.top - viewTop};
  }
  return null;
}
function chatRestoreAnchor(cs, anchor) {
  const posts = cs.postsEl;
  if (!posts || !anchor || typeof posts.getBoundingClientRect !== "function") return;
  for (const card of posts.querySelectorAll(".post")) {
    if (card.dataset?.message !== anchor.message) continue;
    const now = card.getBoundingClientRect().top - posts.getBoundingClientRect().top;
    posts.scrollTop += now - anchor.delta;
    cs.scrollTop = cs.lastSetTop = posts.scrollTop;
    return true;
  }
  return false;
}
// After a new generation the window restarts from its first page; the remembered post is
// searched for over at most three more pages. The search stops when the reader scrolls or
// touches the column, and gives up honestly: 「元の位置を復元できません」 and the newest posts.
const CHAT_SEEK_PAGES = 3;
function chatContinueSeek(cs) {
  if (!cs.seek) return;
  if (cs.items.some(row => `${row.project_id}:${row.message_id}` === cs.anchor?.message)) {cs.seek = null; return;}
  if (cs.cursor && cs.seek.pages < CHAT_SEEK_PAGES) {
    cs.seek.pages += 1;
    chatReadColumn(cs, {page: true, restart: true});
    return;
  }
  chatSeekFailed(cs);
}
function chatSeekFailed(cs) {
  cs.seek = null; cs.anchor = null; cs.restoreFailed = true; cs.scrollTop = 0;
  if (!cs.postsEl) return;
  cs.postsEl.scrollTop = cs.lastSetTop = 0;
  syncChatColumnTail(cs);
}
// The reader took over: a pending restore stops, and the failure note has served its purpose.
function chatUserMoved(cs) {
  cs.seek = null;
  if (!cs.restoreFailed) return;
  cs.restoreFailed = false;
  cs.postsEl?.querySelector(".chat-restore-note")?.remove();
}

// Roots and independently read replies (first page, or later replies-only pages) merge into
// one newest-first stream by their own posted time. A reply page can repeat a row the column
// already holds; the key guard keeps each post exactly once.
function mergeChatActivity(roots, replies) {
  const seen = new Set(), merged = [];
  for (const item of [...roots, ...replies]) {
    const key = `${item.project_id}:${item.message_id}`;
    if (seen.has(key)) continue;
    seen.add(key);
    merged.push(item);
  }
  merged.sort((a, b) => (b.posted_at_ts ?? -1) - (a.posted_at_ts ?? -1) || b.message_id - a.message_id);
  return merged;
}

// A loaded window is a memory budget as well as a reading aid. Keep the newest posts and
// drop every per-post expansion or cached thread whose card fell outside the window.
function chatEnforcePostLimit(cs) {
  if (cs.items.length <= CHAT_POST_LIMIT) return;
  cs.items = cs.items.slice(0, CHAT_POST_LIMIT);
  const kept = new Set(cs.items.map(item => `${item.project_id}:${item.message_id}`));
  for (const set of [cs.expandedPosts, cs.expandedPostsTouched, cs.openReplies]) {
    for (const key of [...set]) if (!kept.has(key)) set.delete(key);
  }
  for (const [key, entry] of [...cs.inlineThreads]) {
    if (kept.has(key)) continue;
    entry.thread?.remove();
    cs.inlineThreads.delete(key);
  }
  for (const key of [...cs.pendingDiff.kinds.keys()]) if (!kept.has(key)) cs.pendingDiff.kinds.delete(key);
  if (cs.anchor && !kept.has(cs.anchor.message)) cs.anchor = null;
  if (cs.newestKey && !kept.has(cs.newestKey)) cs.newestKey = null;
  if (cs.reviewedKey && !kept.has(cs.reviewedKey)) cs.reviewedKey = null;
}

// ---------- reads ----------
// One read lifetime per column state, identified by a token. The answer is applied only
// when the token is still the column's (not closed, cancelled or replaced — with or without
// AbortController) and the scope it was asked in is still the screen's scope.
async function chatPerformRead(cs, kind) {
  const page = kind === "page", replies = kind === "replies", first = !page && !replies;
  const token = ++chatReadSeq;
  const controller = globalThis.AbortController ? new AbortController() : null;
  cs.readToken = token;
  cs.controller = controller;
  cs.loading = true;
  // api() rejects an answer from another snapshot generation; a scope or operator switch
  // is not visible to it, so the scope is captured here and compared on arrival.
  const startScope = chatScopeSig();
  cs.readScope = startScope;
  const live = () => cs.readToken === token && chatColumnState.get(cs.key) === cs;
  try {
    // A replies page asks only for replies after the column's replies cursor; it never
    // moves the parents' cursor.
    const params = scopeParams(replies ? {replies_cursor: cs.repliesCursor} : {cursor: page ? cs.cursor : null});
    if (!cs.feed) params.project = cs.project;
    chatReadStats.requests += 1;
    const data = await api("chats", params, {signal: controller?.signal});
    if (!live()) return;
    if (chatScopeSig() !== startScope) {chatScopeMoved(cs); return;}
    const before = cs.items.length && first ? cs.items[0] : null;
    let rows = replies ? data.replies || [] : data.items || [];
    if (first && data.replies?.length) rows = mergeChatActivity(rows, data.replies);
    if (replies) {
      cs.items = mergeChatActivity(cs.items, rows);
      cs.repliesCursor = typeof data.replies_next_cursor === "string" ? data.replies_next_cursor : null;
      cs.repliesPaged = true;
    } else if (page) {
      cs.items = mergeChatActivity(cs.items, rows);
      cs.cursor = data.next_cursor; cs.exhausted = !data.next_cursor;
    } else {
      // The old window's newest post and newest reply are looked up in the new first page.
      // Found (or the page holds everything), the counts below are exact and the window joins
      // on. Not found while more lies beyond the page, more arrived than one page holds: the
      // count is unknown (「更新あり」 without a number) and the window cannot join without a gap.
      const key = item => `${item.project_id}:${item.message_id}`;
      const oldRoot = first ? cs.items.find(item => !item.parent_id) : null;
      // The newest reply is the one the last first page carried; replies paged in later are
      // older by construction and never stand for the head.
      const rootsJoin = !oldRoot || (data.items || []).some(row => key(row) === key(oldRoot)) || !data.next_cursor;
      const repliesJoin = !first || !cs.repliesHead || (data.replies || []).some(row => key(row) === cs.repliesHead) ||
        !(data.replies_truncated || typeof data.replies_next_cursor === "string");
      // Diff the first page against everything the column knows, by kind: new posts and
      // replies (they sit at the top, so they only count while the reader is scrolled away),
      // records that arrived late, posts without a known time, edits, deletions and summaries
      // made again (a re-analysis is never a new post). The last ones never move to the top,
      // so they count until acknowledged.
      if (before && rows.length) {
        const oldByKey = new Map(cs.items.map(item => [key(item), item]));
        const headTime = oldRoot?.posted_at_ts ?? null;
        const diff = cs.pendingDiff;
        for (const row of rows) {
          const old = oldByKey.get(key(row));
          if (!old) {
            chatDiffAdd(diff, key(row), row.posted_at_ts == null ? "untimed" : row.parent_id ? "replies"
              : headTime != null && row.posted_at_ts < headTime ? "backfill" : "posts");
          } else if (row.body_state === "deleted" && old.body_state !== "deleted") {
            chatDiffAdd(diff, key(row), "deleted");
          } else if (old.body_state === "full" && row.body_state === "full" && row.body_text !== old.body_text) {
            // Only a text the column already held in full can be edited; a body arriving late is not an edit.
            chatDiffAdd(diff, key(row), "edits");
          } else if (chatHasSummary(old) && chatSummarySig(row) !== chatSummarySig(old)) {
            // A first summary is not a re-analysis; only one that replaced an earlier summary is.
            chatDiffAdd(diff, key(row), "reanalyzed");
          }
        }
        if (!rootsJoin || !repliesJoin) diff.unknown = true;
        if (cs.scrollTop <= 80) chatDiffSeenTop(diff);
      }
      // A refresh re-reads the first page only. The reader may hold several pages of
      // history: when the old newest post is in the new page, union instead of replacing, so
      // the loaded window and the paging position at its end survive. When it is not (more
      // arrived than a page holds), or the window was read on an older snapshot generation
      // (its cursors are void there), the column restarts from this first page and searches
      // for the post the reader was on (chatContinueSeek) — never a window with a hole.
      const regenerated = cs.generation != null && state.generation != null && cs.generation !== state.generation;
      const restart = cs.items.length > 0 && (regenerated || !rootsJoin);
      const hadWindow = cs.items.length > 0 && !restart;
      if (restart) {
        cs.anchor = chatCaptureAnchor(cs) || cs.anchor;
        cs.repliesPaged = false;
        if (cs.anchor && !rows.some(row => key(row) === cs.anchor.message)) cs.seek = {pages: 0};
      }
      // Replies that no longer join the window's newest reply page from the new cursor again.
      if (!repliesJoin) cs.repliesPaged = false;
      const priorCursor = cs.cursor, priorExhausted = cs.exhausted;
      cs.items = hadWindow ? mergeChatActivity(rows, cs.items) : rows;
      if (hadWindow) {cs.cursor = priorCursor; cs.exhausted = priorExhausted;}
      else {cs.cursor = data.next_cursor; cs.exhausted = !data.next_cursor;}
      // The replies continuation follows the same rule: once the reader paged replies, the
      // deep replies cursor stays; otherwise the newest first page decides. A server without
      // the key has no continuation at all (only the truncation note).
      cs.repliesTruncated = Boolean(data.replies_truncated);
      cs.repliesContinuation = "replies_next_cursor" in data;
      const newest = (data.replies || []).reduce((top, row) => !top || (row.posted_at_ts ?? -1) > (top.posted_at_ts ?? -1) ? row : top, null);
      cs.repliesHead = newest ? key(newest) : null;
      if (!hadWindow || !cs.repliesPaged) {
        cs.repliesCursor = typeof data.replies_next_cursor === "string" ? data.replies_next_cursor : null;
        cs.repliesPaged = false;
      }
    }
    chatEnforcePostLimit(cs);
    cs.loaded = true;
    cs.error = null;
    cs.generation = state.generation;
    cs.scopeSig = startScope;
    if (!cs.feed) cs.rooms = chatRoomSig(cs);
    if (first) chatSetStale(cs, false);
    if (chatWorkspace.epoch && !chatWorkspace.epoch.generation) chatWorkspace.epoch.generation = state.generation;
    if (!cs.feed && !cs.name) {
      const found = rows.find(item => item.patient_name)?.patient_name;
      if (found) {cs.name = found; syncChatColumnHead(cs);}
    }
    if (cs.newestKey == null && rows.length) cs.newestKey = `${rows[0].project_id}:${rows[0].message_id}`;
    if (!cs.postsEl) return;
    renderChatPosts(cs);
    if (first) syncChatNewPill(cs);
    chatContinueSeek(cs);
  } catch (error) {
    if (!live()) return;
    if (error?.name === "AbortError") return;
    if (chatScopeSig() !== startScope) {chatScopeMoved(cs); return;}
    // A cursor that outlived its snapshot or scope is not a failure of the reader:
    // drop it and start the column again from the newest page.
    if (!first && error?.code === "cursor_scope_or_generation_changed") {
      chatResetWindow(cs);
      chatReadColumn(cs, {restart: true});
      return;
    }
    // A patient column the server refuses (an id outside the allowed rooms, or malformed)
    // closes; the deck falls back to the feed and says which column could not open.
    if (first && !cs.feed && ["project_not_allowed", "bad_arguments"].includes(error?.code)) {
      chatWorkspace.notice = `MCS ID ${cs.project} の列は開けないため閉じました。`;
      const wasActive = chatWorkspace.activeKey === cs.key;
      closeChatColumn(cs.project);
      if (wasActive) setActiveChatColumn("feed");
      const feed = chatColumnState.get("feed");
      if (feed?.postsEl) syncChatColumnTail(feed);
      return;
    }
    if (cs.seek) {cs.seek = null; cs.restoreFailed = true;}
    cs.error = error;
    cs.loaded = true;
    if (!cs.postsEl) return;
    renderChatPosts(cs);
    const posts = cs.postsEl, status = posts.querySelector(".empty");
    status.hidden = false;
    status.replaceChildren(readProblem(
      replies ? "以前の返信を取得できませんでした。" : page ? "過去の投稿を取得できませんでした。" : "投稿を取得できませんでした。",
      error, () => chatReadColumn(cs, {page, replies})));
  } finally {
    if (cs.readToken === token) {
      cs.loading = false;
      cs.controller = null;
      if (cs.postsEl) {
        cs.postsEl.removeAttribute("aria-busy");
        syncChatColumnTail(cs);  // the paging buttons are free again
      }
    }
  }
}
// The scope or operator changed while a read was out: its rows belong to the old scope and
// are never drawn. The column starts over in the new scope if it is still allowed and shown.
function chatScopeMoved(cs) {
  chatResetWindow(cs);
  cs.error = null;
  if (cs.postsEl) renderChatPosts(cs);
  if (!cs.feed && !scopeAllowsProject(cs.project)) return;
  if (chatColumnShown(cs)) chatReadColumn(cs, {restart: true});
}

// The patient's rooms as the list knows them now ("" while its row is not loaded).
function chatRoomSig(cs) {
  const row = chatPatientRow(cs.project);
  return row ? channelIds(row).join(",") : "";
}
// Stop and drop a column's 「前回の訪問からの変化」 read.
function chatStopVisitChanges(cs) {
  try {cs.visitChanges?.controller?.abort();} catch {}
  cs.visitChanges = null;
}
// Forget the loaded window and both continuation positions; the next read starts fresh.
function chatResetWindow(cs) {
  cs.items = []; cs.cursor = null; cs.exhausted = false; cs.loaded = false; cs.scopeSig = null;
  cs.repliesCursor = null; cs.repliesPaged = false; cs.repliesTruncated = false; cs.repliesContinuation = false; cs.repliesHead = null;
  for (const entry of cs.inlineThreads.values()) entry.thread?.remove();
  cs.inlineThreads.clear();
  chatClearDiff(cs);
}

// One place forgets what the deck holds for patients.
// - "scope" (scope or operator changed): every column's window, reading position, expansions,
//   marks and names; closed columns' kept state; the saved tray. Shown columns read again.
// - "generation" (a new snapshot): the cursors (void on the new generation), closed columns'
//   state and the visit-change reads. The saved tray holds references only and stays: its next
//   opening reads them again; an open tray or comparison closes so no old content stays up. Open columns keep their window until
//   their next first-page read replaces it and searches for the reader's post; reading
//   position and expansions belong to the same staff and scope, so they stay.
function chatForgetState(reason) {
  const everything = reason !== "generation";
  for (const [key, cs] of [...chatColumnState]) {
    chatStopVisitChanges(cs);
    // Off the chat screen the column elements are stale: the panel reads again when it remounts.
    if (cs.el && hc.mode === "chats") syncChatVisitChanges(cs);
    if (!chatWorkspace.columns.includes(key)) {
      chatCancelRead(cs);
      chatColumnState.delete(key);
      continue;
    }
    if (everything) {
      chatCancelRead(cs);
      chatResetWindow(cs);
      Object.assign(cs, {error: null, generation: null, name: null, newestKey: null, reviewedKey: null,
        scrollTop: 0, anchor: null, seek: null, restoreFailed: false, rooms: "", viewPlaces: {}});
      for (const set of [cs.expandedPosts, cs.expandedPostsTouched, cs.openReplies, cs.expandedGroups]) set.clear();
      chatSetStale(cs, false);
    } else {
      const reading = cs.loading || cs.queued;
      if (reading) chatCancelRead(cs);
      cs.cursor = null; cs.repliesCursor = null; cs.repliesPaged = false;
      if (cs.loaded || reading) chatSetStale(cs, true);
    }
    if (cs.postsEl) renderChatPosts(cs);
  }
  if (everything) {
    chatSavedPosts.clear();
    chatFlow = null;
    chatFlowEnded = null;  // names a patient and a visit of the old scope
    closeChatFlow({restore: false});
    syncChatFlowBars();
  }
  chatPeopleCache = null;
  closeChatSavedTray();
  closeChatCompare();
  syncChatSaved();
  chatWorkspace.notice = null;
  if (everything) {
    // Nothing stays maximized on, or selected to, a column the new scope excludes: the
    // selection falls to the first allowed patient column, else the feed.
    if (!chatKeyInScope(chatWorkspace.activeKey)) {
      chatWorkspace.activeKey = chatWorkspace.columns.find(key => key !== "feed" && chatKeyInScope(key)) || "feed";
      chatWorkspace.columns.forEach(k => chatColumnState.get(k)?.el?.classList.toggle("chat-col-active", k === chatWorkspace.activeKey));
    }
    syncChatMobileVisibility();
  }
  if (everything && hc.mode === "chats") {
    for (const key of chatWorkspace.columns) {
      const cs = chatColumn(key);
      syncChatColumnHead(cs);
      if (cs.feed || scopeAllowsProject(cs.project)) chatEnsureRead(cs);
    }
  }
}
function chatKeyInScope(key) {
  const cs = chatColumnState.get(key);
  return !cs || cs.feed || scopeAllowsProject(cs.project);
}
// Compare the held state's scope and generation with the screen's; forget on a change.
// Called where those change (scope bar, operator select, a new snapshot) and on entry.
function chatCheckEpoch() {
  const sig = chatScopeSig(), generation = state.generation ?? null;
  const epoch = chatWorkspace.epoch;
  chatWorkspace.epoch = {sig, generation: generation ?? epoch?.generation ?? null};
  if (!epoch) return;
  if (epoch.sig !== sig) chatForgetState("scope");
  else if (epoch.generation && generation && epoch.generation !== generation) chatForgetState("generation");
}

function chatReadColumn(cs, {page = false, replies = false, restart = false} = {}) {
  if (cs.loading || cs.queued) {
    if (!restart) return;  // an equivalent read is already in flight or queued
    chatCancelRead(cs);
  }
  if (cs.postsEl) {
    cs.postsEl.setAttribute("aria-busy", "true");
    const status = cs.postsEl.querySelector(".empty");
    if (status && !cs.loaded && !page && !replies) {status.hidden = false; status.textContent = "投稿を読込中…";}
  }
  const kind = replies ? "replies" : page ? "page" : "first";
  cs.readKind = kind;
  chatQueueRead(cs, kind, () => chatPerformRead(cs, kind));
  if (cs.postsEl && cs.loaded) syncChatColumnTail(cs);
}

// The chat screen refreshes in place: the generation advances, every shown column re-reads
// its first page, and positions, expansions and the hash survive. What arrived shows in the
// per-column pill by kind — a full reload would drop all of that context. Hidden columns
// (mobile's unselected ones, those scrolled far away) only take a mark and read when shown.
async function refreshChatDeck() {
  // A generation published since the last periodic probe must be adopted before the columns read:
  // otherwise every answer is rejected as belonging to the generation the screen does not know yet.
  await checkSnapshotGeneration();
  // The visit panels re-read with the posts: a cached answer would otherwise outlive the
  // refresh it was supposed to follow. Dropped first, so a generation change that forgets
  // state below and the redraw here start one read per open panel, not two.
  const visits = chatWorkspace.columns.map(key => chatColumn(key)).filter(cs => !cs.feed && cs.visitChanges);
  for (const cs of visits) chatStopVisitChanges(cs);
  usePendingSnapshot();
  chatCheckEpoch();
  for (const cs of visits) if (cs.el) syncChatVisitChanges(cs);
  for (const key of chatWorkspace.columns) {
    const cs = chatColumn(key);
    // A column that never started reading still has its first read due when shown.
    if (!cs.loaded && !cs.loading && !cs.queued && !cs.stale) continue;
    if (chatColumnShown(cs)) chatReadColumn(cs, {restart: true});
    else {
      // A read already out was asked on the previous generation; it would only fail.
      if (cs.loading || cs.queued) chatCancelRead(cs);
      chatSetStale(cs, true);
    }
  }
}

// ---------- saved posts: a session tray of references for later reads and comparison ----------
// Saving keeps a reference only — the room, the post, its parent, the generation it was read
// on and when the collector last observed a change to it — never the text or the patient's
// name. Every opening reads the post again and checks the reference: an edit, a deletion, a
// room outside the scope or a failed read marks it unusable instead of showing an old copy.
// The tray lives in this tab's memory only: a scope or operator change, and closing the
// column of the post's patient, drop it. A new generation keeps it; the next opening checks it.
const chatSavedPosts = new Map();  // "project:message" -> {project, message, parent, generation, changedAt, savedAt}
// The same post can sit in the feed and a patient column at once: every mounted toggle is
// registered, so one click syncs them all. Disconnected buttons drop out of the registry.
const chatSaveButtons = new Set();
function chatSaveKey(row) {return `${row.project_id}:${row.message_id}`;}
function chatSaveRef(row) {
  return {project: row.project_id, message: row.message_id, parent: row.parent_id ?? null,
    generation: state.generation ?? null, changedAt: row.change_observed_at ?? null, savedAt: Date.now()};
}
function syncChatSaveButtons() {
  for (const node of [...chatSaveButtons]) {
    if (!node.isConnected) chatSaveButtons.delete(node);
    else syncChatSaveButton(node);
  }
}
function syncChatSaved() {
  syncChatSaveButtons();
  syncChatSavedBadge();
}
function chatToggleSave(row) {
  const key = chatSaveKey(row);
  if (chatSavedPosts.has(key)) chatSavedPosts.delete(key);
  else chatSavedPosts.set(key, chatSaveRef(row));
  syncChatSaved();
}
// Closing a patient's column drops the saved posts of that patient's rooms.
function chatDropSavedFor(cs) {
  // The rooms of the chart as the list knows them, and the rooms the column itself read (a
  // column opened before the list arrived knows only those).
  const row = chatPatientRow(cs.project);
  const rooms = new Set([cs.project, ...(row ? channelIds(row) : []), ...String(cs.rooms || "").split(",").filter(Boolean).map(Number),
    ...cs.items.map(item => item.project_id)]);
  for (const [key, ref] of [...chatSavedPosts]) if (rooms.has(ref.project)) chatSavedPosts.delete(key);
  syncChatSaved();
}
function syncChatSaveButton(button) {
  const on = chatSavedPosts.has(button.dataset.key);
  button.setAttribute("aria-pressed", String(on));
  button.classList.toggle("active", on);
  button.title = on ? "あとで確認から外す" : "あとで確認に一時保存";
  button.replaceChildren(icon("bookmark"), el("span", on ? "一時保存済み" : "あとで確認", "sr-only"));
}
function chatSaveButton(row) {
  const button = el("button", null, "chat-save", {type: "button"});
  button.dataset.key = chatSaveKey(row);
  button.onclick = () => chatToggleSave(row);
  syncChatSaveButton(button);
  chatSaveButtons.add(button);
  return button;
}
const chatSavedOpeners = new Set();
function syncChatSavedBadge() {
  for (const node of [...chatSavedOpeners]) {
    if (!node.isConnected) {chatSavedOpeners.delete(node); continue;}
    const count = chatSavedPosts.size;
    node.replaceChildren(icon("bookmark"), el("span", count ? `保存 ${count}` : "保存"));
    node.title = "あとで確認の投稿を開く";
  }
}
// Read a saved reference again (the single-post read the evidence links use) and decide whether
// it still points at the same post. A different room, post or parent is never substituted.
async function chatResolveSaved(ref) {
  if (!scopeAllowsProject(ref.project)) return {ref, problem: "閲覧範囲の外のため表示できません。"};
  try {
    const row = (await api("evidence", {project: ref.project, message: ref.message}))?.message;
    if (!row || row.project_id !== ref.project || row.message_id !== ref.message || (row.parent_id ?? null) !== ref.parent) {
      return {ref, problem: "保存した投稿と一致しないため表示できません。"};
    }
    if (row.body_state === "deleted" || row.deleted_observed_at != null) return {ref, problem: "削除された投稿のため表示できません。"};
    if ((row.change_observed_at ?? null) !== ref.changedAt) {
      return {ref, problem: "保存した後に変更されたため、比較には使えません。投稿を開いて確かめてください。", row};
    }
    return {ref, row};
  } catch (error) {
    if (error?.code === "project_not_allowed") return {ref, problem: "閲覧範囲の外のため表示できません。"};
    return {ref, problem: "投稿を取得できませんでした。"};
  }
}
// Several references, at most three reads at once, answers in the references' order.
async function chatResolveAllSaved(refs) {
  const results = new Array(refs.length);
  let next = 0;
  const worker = async () => {
    while (next < refs.length) {
      const at = next++;
      results[at] = await chatResolveSaved(refs[at]);
    }
  };
  await Promise.all(Array.from({length: Math.min(3, refs.length)}, worker));
  return results;
}
// Two posts compare only inside one patient's own chat: both rooms belong to the same loaded
// patient row, and that row is not a facility's shared room. An unknown room never compares.
function chatSavedComparable(a, b) {
  if (!a?.row || !b?.row || a.problem || b.problem) return false;
  if (a.ref.project === b.ref.project && a.ref.message === b.ref.message) return false;
  const row = chatPatientRow(a.ref.project);
  if (!row || row.is_group) return false;
  const rooms = channelIds(row);
  return rooms.includes(a.ref.project) && rooms.includes(b.ref.project);
}
function chatSavedName(row) {
  const patient = chatPatientRow(row.project_id);
  return patient ? patientTitle(patient) : row.patient_name || `MCS ID ${row.project_id}`;
}

// ---------- columns ----------
// The secondary identifiers that tell same-named patients apart: MCS ids and the place.
function chatSubIds(row, project = null) {
  if (!row) return project == null ? "" : `MCS ID ${project}`;
  return [mcsIds(row), ...placeNames(row)].join(" · ");
}
function syncChatColumnHead(cs) {
  if (!cs.headEls) return;
  const name = chatColumnName(cs) || `MCS ID ${cs.project}`;
  cs.headEls.name.textContent = name;
  if (cs.headEls.sub) cs.headEls.sub.textContent = chatSubIds(chatPatientRow(cs.project), cs.project);
  cs.el.setAttribute("aria-label", cs.feed ? "すべての患者の投稿" : `${name} の投稿`);
}
function chatFocusHead(cs) {
  cs?.headEls?.title.focus({preventScroll: true});
}

// News since the reader last looked: one kind per post (key -> kind), so a post counts once
// however many refreshes saw it change. A deletion outranks everything; an arrival (new post,
// reply, late record, untimed record) outranks a later edit or summary of that same post; an
// edit outranks a re-analysis.
const CHAT_DIFF_RANK = {deleted: 4, posts: 3, replies: 3, backfill: 3, untimed: 3, edits: 2, reanalyzed: 1};
function chatEmptyDiff() {
  return {kinds: new Map(), unknown: false};
}
function chatDiffAdd(diff, key, kind) {
  const held = diff.kinds.get(key);
  if (!held || CHAT_DIFF_RANK[kind] > CHAT_DIFF_RANK[held]) diff.kinds.set(key, kind);
}
function chatDiffTally(diff) {
  const tally = {posts: 0, replies: 0, backfill: 0, untimed: 0, edits: 0, deleted: 0, reanalyzed: 0};
  for (const kind of diff.kinds.values()) tally[kind] += 1;
  return tally;
}
// New posts and replies sit at the top: reaching the top has shown them.
function chatDiffSeenTop(diff) {
  for (const [key, kind] of [...diff.kinds]) if (kind === "posts" || kind === "replies") diff.kinds.delete(key);
  diff.unknown = false;
}
function chatHasSummary(row) {
  return row.summary_state === "done" || (row.summary_lines || []).some(line => line?.trim()) || chatZoneItems(row).length > 0;
}
function chatDiffCount(cs) {
  return cs.pendingDiff.kinds.size + (cs.pendingDiff.unknown ? 1 : 0);
}
function chatClearDiff(cs) {
  cs.pendingDiff = chatEmptyDiff();
}
// What a summary says, to tell a re-analysis from an edit of the text.
function chatSummarySig(row) {
  return JSON.stringify([row.summary_lines || [], (row.summary_zones || []).map(zone => (zone.items || []).map(item => item.text)),
    row.summary_state ?? null]);
}
// The pill names what arrived by kind. Activating it jumps to the news: the top for new
// posts, the first changed card when only edits or late records arrived.
function syncChatNewPill(cs) {
  if (!cs.el) return;
  let pill = cs.el.querySelector(".chat-new-pill");
  if (!chatDiffCount(cs)) {pill?.remove(); return;}
  if (!pill) {
    pill = el("button", null, "chat-new-pill", {type: "button"});
    pill.onclick = () => {
      const diff = cs.pendingDiff, tally = chatDiffTally(diff);
      const jumpKey = !tally.posts && !tally.replies && !diff.unknown && diff.kinds.size ? [...diff.kinds.keys()][0] : null;
      chatClearDiff(cs);
      if (cs.feed && cs.feedView === "patient") renderChatPosts(cs);  // the held order is released
      const target = jumpKey && cs.postsEl?.querySelector(`[data-message="${jumpKey}"]`);
      if (target && cs.postsEl) {
        target.scrollIntoView({block: "start"});
      } else if (cs.postsEl) {
        cs.postsEl.scrollTo({top: 0, behavior: "smooth"});
      }
      syncChatNewPill(cs);
    };
    cs.el.append(pill);
  }
  const diff = chatDiffTally(cs.pendingDiff), parts = [];
  // More arrived than one page holds: no number is claimed.
  if (cs.pendingDiff.unknown) parts.push("更新あり（件数は確認できません）");
  else {
    if (diff.posts) parts.push(`新しい投稿 ${diff.posts}件`);
    if (diff.replies) parts.push(`返信 ${diff.replies}件`);
  }
  if (diff.backfill) parts.push(`あとから届いた記録 ${diff.backfill}件`);
  if (diff.untimed) parts.push(`投稿日時が不明な記録 ${diff.untimed}件`);
  if (diff.edits) parts.push(`編集 ${diff.edits}件`);
  if (diff.deleted) parts.push(`削除 ${diff.deleted}件`);
  if (diff.reanalyzed) parts.push(`要約の更新 ${diff.reanalyzed}件`);
  pill.textContent = "↑ " + parts.join("・");
}

// ---------- changes since the last visit ----------
// 「前回の訪問から」 reads the visit sheet's brief (hc/sheet-brief), which resolves the ledger link
// and the last visit itself; a chosen period reads the room's own panel route with that start.
// Either way the change is judged by the collector's times (first seen, edit observed), so the
// panel names its start and that rule. Later pages must come from the same generation and
// start as the first page, or the panel says it could not continue.
const CHAT_VISIT_PERIODS = [["visit", "前回の訪問から"], ["today", "本日"], ["day", "直近24時間"], ["week", "直近7日"]];
function chatVisitSince(period) {
  const now = Math.floor(Date.now() / 1000);
  if (period === "today") return Math.floor((now + 9 * 3600) / 86400) * 86400 - 9 * 3600;  // 0:00 JST
  return now - (period === "day" ? 86400 : 7 * 86400);
}
async function readChatVisitChanges(cs, {page = 0, turn = false} = {}) {
  if (cs.visitChanges?.status === "reading" && !turn) return;
  // The read is identified by its own entry: a stopped read's late answer never lands, also
  // where AbortController does not exist.
  const controller = globalThis.AbortController ? new AbortController() : null;
  const first = turn ? cs.visitChanges?.first : null;
  const period = cs.visitPeriod || "visit";
  const entry = {status: "reading", controller, period, first};
  cs.visitChanges = entry;
  if (turn && cs.visitChangesOpen && cs.el) syncChatVisitChanges(cs);  // a page turn shows it is reading
  try {
    let panel, generation, base;
    if (period === "visit") {
      const result = await api("hc/sheet-brief", scopeParams({project: cs.project, section: "changes", page}),
        {signal: controller?.signal});
      if (cs.visitChanges !== entry) return;
      if (!result?.data?.panel || result.mcs?.project_id == null) throw Object.assign(new Error("visit_changes_unreadable"), {code: "visit_changes_unreadable"});
      panel = result.data.panel;
      generation = result.snapshot?.generation_id ?? result.data.snapshot?.generation_id ?? null;
      base = {since: result.mcs.since ?? null, group: result.mcs.kind === "facility_group",
        onHold: Boolean(result.mcs.on_hold), projectIds: result.data.project_ids || null};
    } else {
      // The panel route reads one room channel by the launch scope; it takes no scope argument.
      const since = first?.since ?? chatVisitSince(period);
      const result = await api("panel", {project: cs.project, section: "changes", page, since}, {signal: controller?.signal});
      if (cs.visitChanges !== entry) return;
      if (!result?.panel) throw Object.assign(new Error("visit_changes_unreadable"), {code: "visit_changes_unreadable"});
      panel = result.panel;
      generation = result.snapshot?.generation_id ?? null;
      base = {since, group: Boolean(chatPatientRow(cs.project)?.is_group), onHold: false, projectIds: result.project_ids || null};
    }
    // A later page belongs to the first page's generation and start, or it is not shown.
    if (first && (first.generation !== generation || first.since !== base.since)) {
      throw Object.assign(new Error("visit_changes_moved"), {code: "visit_changes_moved"});
    }
    cs.visitChanges = {status: "ready", period, panel, ...base, generation,
      first: first || {generation, since: base.since}};
  } catch (error) {
    if (cs.visitChanges !== entry) return;
    if (period === "visit" && (error?.code === "patient_link_ambiguous" || error?.message === "patient_link_ambiguous")) {
      cs.visitChanges = {status: "ambiguous", period};
    } else if (period === "visit" && (error?.code === "patient_not_linked" || error?.message === "patient_not_linked")) {
      // No ledger patient links this room: the visit start does not apply; a period still does.
      cs.visitChanges = {status: "unlinked", period};
    } else {
      cs.visitChanges = {status: "error", error, period, moved: error?.code === "visit_changes_moved"};
    }
  }
  if (cs.visitChangesOpen) syncChatVisitChanges(cs);
}
// The start the panel counts from, in words, and how a change is judged.
function chatVisitStartLine(visit) {
  if (visit.period === "visit") {
    return visit.since == null ? "起点: 訪問の記録がないため直近7日" : `起点: 前回の訪問（${postTime(visit.since)}）`;
  }
  const label = CHAT_VISIT_PERIODS.find(([key]) => key === visit.period)?.[1] || "";
  return `起点: ${postTime(visit.since)}（${label}）`;
}
function syncChatVisitChanges(cs, box = null) {
  box = box || cs.el?.querySelector(".chat-visit");
  if (!box) return;
  if (!hc.enabled) {box.replaceChildren(); return;}  // no ledger, no visit baseline
  // An open panel whose read was dropped (a refresh, or a scope, operator or generation
  // change) reads again as soon as it is drawn.
  if (cs.visitChangesOpen && !cs.visitChanges) void readChatVisitChanges(cs);
  const stateNow = cs.visitChanges;
  if (!cs.visitChangesOpen) {
    const open = el("button", "前回の訪問からの変化", "chat-visit-toggle", {type: "button"});
    open.setAttribute("aria-expanded", "false");
    open.onclick = () => {
      cs.visitChangesOpen = true;
      syncChatVisitChanges(cs, box);
    };
    box.replaceChildren(open);
    return;
  }
  const wrap = el("div", null, "chat-visit-panel");
  const close = el("button", "前回の訪問からの変化", "chat-visit-toggle open", {type: "button"});
  close.setAttribute("aria-expanded", "true");
  close.onclick = () => {cs.visitChangesOpen = false; syncChatVisitChanges(cs, box);};
  wrap.append(close);
  // The period: the last visit (the ledger's), or a fixed span read from the room itself.
  const period = el("select", null, "chat-visit-period", {"aria-label": "変化を数える期間"});
  for (const [key, label] of CHAT_VISIT_PERIODS) period.append(new Option(label, key));
  period.value = cs.visitPeriod || "visit";
  period.onchange = () => {
    cs.visitPeriod = period.value;
    chatStopVisitChanges(cs);
    syncChatVisitChanges(cs, box);
  };
  wrap.append(period);
  if (!stateNow || stateNow.status === "reading") {
    wrap.append(el("p", "変化を読込んでいます…", "state-note"));
  } else if (stateNow.status === "unlinked") {
    wrap.append(el("p", "この部屋は患者台帳と対応付いていないため、訪問を基準にした変化は表示できません。期間を選ぶと、その期間の変化を表示します。", "state-note"));
  } else if (stateNow.status === "ambiguous") {
    wrap.append(el("p", "この部屋には複数の患者が対応付いているため、誰の訪問を基準にするか決められません。期間を選ぶと、その期間の変化を表示します。", "state-note"));
  } else if (stateNow.status === "error") {
    const retry = () => {chatStopVisitChanges(cs); syncChatVisitChanges(cs, box);};
    wrap.append(readProblem(stateNow.moved ? "表示中の内容が更新されたため、変化の続きを確認できませんでした。最初から読み直してください。"
      : "訪問後の変化を確認できませんでした。", stateNow.moved ? null : stateNow.error, retry));
  } else {
    const panel = stateNow.panel;
    wrap.append(el("p", chatVisitStartLine(stateNow), "chat-visit-start"),
      el("p", "変化は取得側の時刻（初めて取得した時刻・編集を観測した時刻）で判定しています。", "chat-visit-rule"));
    if (stateNow.onHold) wrap.append(el("p", "もう一方の部屋は患者を確認できないため、確認できた部屋の記録だけを表示します（対応付けは保留中です）。", "state-note chat-visit-hold"));
    if (stateNow.group) wrap.append(el("p",
      "この部屋は施設で共有しています。ほかの入居者についての投稿も含まれるため、この患者の変化の件数としては数えません。", "state-note"));
    // A period read says 「前回の訪問: …」 in its own head; the start line above replaces it.
    const head = (panel.head || []).filter(line => stateNow.period === "visit" || !/^前回の訪問/.test(line));
    for (const line of head) wrap.append(el("p", line, "panel-head"));
    const single = !stateNow.projectIds || stateNow.projectIds.length <= 1;
    const items = panel.items || [];
    if (!items.length && panel.body == null) wrap.append(el("p", panel.empty || "変化はありません。", "state-note"));
    else if (!stateNow.group && (panel.pages || 1) <= 1) wrap.append(el("p", `変化 ${items.length}件`, "chat-visit-count"));
    let group = null, unlinked = 0;
    const list = el("div", null, "chat-visit-items");
    for (const item of items) {
      if (item.group && item.group !== group) {group = item.group; list.append(el("h4", group, "chat-visit-group"));}
      const row = el("div", null, "chat-visit-item");
      if (item.quotes?.length) for (const quote of item.quotes) row.append(el("blockquote", quote));
      else row.append(el("p", item.text || ""));
      const project = item.project_id ?? (single ? cs.project : null);
      if (item.message_id && project != null) {
        const jump = el("button", "根拠の投稿を開く", "text-button", {type: "button"});
        jump.onclick = () => openDetail({project_id: project, message_id: item.message_id}, {opener: jump});
        const meta = el("div", null, "panel-item-meta");
        meta.append(jump);
        row.append(meta);
      } else unlinked += 1;
      list.append(row);
    }
    wrap.append(list);
    if (unlinked) wrap.append(el("p", `根拠の投稿を特定できない項目が${unlinked}件あります。元の部屋の投稿から確かめてください。`, "state-note chat-visit-unlinked"));
    if (panel.notes?.length) wrap.append(panelNotes(panel.notes));
    // Pages of eight: the same read with the next page, checked against the first page.
    if ((panel.pages || 1) > 1) {
      const pager = el("nav", null, "panel-pager chat-visit-pager", {"aria-label": "変化のページ"});
      const page = panel.page || 0;
      if (page > 0) {
        const back = el("button", "前のページ", "text-button", {type: "button"});
        back.onclick = () => void readChatVisitChanges(cs, {page: page - 1, turn: true});
        pager.append(back);
      }
      pager.append(el("span", `${page + 1} / ${panel.pages}`));
      if (page + 1 < panel.pages) {
        const next = el("button", "次のページ", "text-button", {type: "button"});
        next.onclick = () => void readChatVisitChanges(cs, {page: page + 1, turn: true});
        pager.append(next);
      }
      wrap.append(pager);
    }
  }
  box.replaceChildren(wrap);
}

// Build a column's DOM. Reads do not start here: visibility decides that, so columns
// outside the viewport (or inactive on mobile) cost nothing until they are shown.
// ---------- column width (desktop) ----------
// A desktop reader sizes each column for its content: a grip at the column's edge drags the
// width between 280 and 640px, and arrow keys on the focused grip step it by 24px (the
// window-splitter pattern). The width is per-column session state and reapplies on remount.
const CHAT_COL_MIN = 280, CHAT_COL_MAX = 640;
function chatApplyWidth(cs, width) {
  cs.width = Math.round(Math.min(CHAT_COL_MAX, Math.max(CHAT_COL_MIN, width)));
  if (cs.el) {
    cs.el.style.flexBasis = `${cs.width}px`;
    cs.el.querySelector(".chat-col-grip")?.setAttribute("aria-valuenow", String(cs.width));
  }
}
function chatWidthGrip(cs) {
  const grip = el("div", null, "chat-col-grip", {role: "separator", tabindex: "0",
    "aria-orientation": "vertical", "aria-valuemin": String(CHAT_COL_MIN), "aria-valuemax": String(CHAT_COL_MAX)});
  grip.title = "列の幅を変える（ドラッグまたは←→キー）";
  grip.setAttribute("aria-label", `${chatColumnName(cs) || "列"} の幅を変える`);
  grip.addEventListener("pointerdown", event => {
    if (event.button) return;
    event.preventDefault();
    const startX = event.clientX, startWidth = cs.width || cs.el?.getBoundingClientRect?.().width || 360;
    const move = moveEvent => chatApplyWidth(cs, startWidth + moveEvent.clientX - startX);
    const up = () => {
      document.removeEventListener("pointermove", move);
      document.removeEventListener("pointerup", up);
      document.removeEventListener("pointercancel", up);
    };
    document.addEventListener("pointermove", move);
    document.addEventListener("pointerup", up);
    document.addEventListener("pointercancel", up);
  });
  grip.addEventListener("keydown", event => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    const current = cs.width || cs.el?.getBoundingClientRect?.().width || 360;
    chatApplyWidth(cs, current + (event.key === "ArrowRight" ? 24 : -24));
  });
  return grip;
}
// The density control: the feed's sets the deck-wide density, a patient column's overrides
// it for that column only. Re-rendering keeps the reading position and sends nothing.
function chatDensityControl(cs) {
  const select = el("select", null, "chat-density");
  select.setAttribute("aria-label", cs.feed ? "カードの表示密度（すべての列）" : "この列のカードの表示密度");
  select.title = cs.feed ? "カードの表示密度（標準・コンパクト・原文重視）。患者の列では列ごとに変えられます。"
    : "この列だけの表示密度。「全体と同じ」で「すべての患者」の列の設定に従います。";
  select.syncDensity = () => {
    const options = cs.feed ? [] : [new Option(`全体と同じ（${chatDensityLabel(chatWorkspace.density)}）`, "")];
    for (const [value, label] of CHAT_DENSITIES) options.push(new Option(label, value));
    select.replaceChildren(...options);
    select.value = cs.feed ? chatWorkspace.density : cs.density || "";
  };
  select.syncDensity();
  select.onchange = () => {
    const value = CHAT_DENSITIES.some(([key]) => key === select.value) ? select.value : null;
    if (!cs.feed) {
      cs.density = value;
      renderChatPosts(cs);
      return;
    }
    chatWorkspace.density = value || "standard";
    for (const key of chatWorkspace.columns) {
      const other = chatColumn(key);
      other.headEls?.density?.syncDensity();
      if (other.feed || !other.density) renderChatPosts(other);
    }
  };
  return select;
}
// ---------- column arrangement: pin, move, maximize, fold the feed ----------
// The reader arranges the deck; nothing else does (new posts and filters never reorder or
// resize columns). Pinned columns sit right after the feed and move only among themselves;
// the others never cut in front of them. One reorder serves the buttons, the keys and drag.
// Moving re-attaches the existing column elements, so nothing reads again, and the hash keeps
// only the column order — never widths, the maximized column or names.
function chatPinnedCount() {
  return chatWorkspace.columns.filter(key => chatColumnState.get(key)?.pinned).length;
}
function chatMoveColumn(key, to) {
  const cols = chatWorkspace.columns, from = cols.indexOf(key), cs = chatColumnState.get(key);
  if (from < 1 || !cs) return false;
  const pinned = chatPinnedCount();
  const [low, high] = cs.pinned ? [1, pinned] : [pinned + 1, cols.length - 1];
  const target = Math.min(high, Math.max(low, to));
  if (target === from) return false;
  cols.splice(from, 1);
  cols.splice(target, 0, key);
  chatApplyOrder();
  return true;
}
// Pinning puts the column at the end of the pinned run; releasing it, at the start of the rest.
function chatTogglePin(key) {
  const cols = chatWorkspace.columns, from = cols.indexOf(key), cs = chatColumnState.get(key);
  if (from < 1 || !cs) return;
  cs.pinned = !cs.pinned;
  const pinned = chatPinnedCount();
  cols.splice(from, 1);
  cols.splice(cs.pinned ? pinned : pinned + 1, 0, key);
  chatApplyOrder();
}
function chatApplyOrder() {
  writeChatCols(chatColsOrder());
  const deck = $("timeline");
  if (deck && hc.mode === "chats") {
    const invite = deck.querySelector(".chat-invite");
    for (const key of chatWorkspace.columns) {
      const cs = chatColumnState.get(key);
      if (!cs?.el) continue;
      deck.insertBefore(cs.el, invite);
      // Re-attaching can reset a scroll box: the column keeps its own place.
      if (cs.postsEl && cs.postsEl.scrollTop !== cs.scrollTop) {cs.lastSetTop = cs.scrollTop; cs.postsEl.scrollTop = cs.scrollTop;}
    }
  }
  syncChatArrangement();
  syncChatOpenList();
}
// Buttons follow the order: a pinned column says so, moves stop at the pinned boundary.
function syncChatArrangement() {
  const cols = chatWorkspace.columns, pinned = chatPinnedCount();
  for (const [at, key] of cols.entries()) {
    const cs = chatColumnState.get(key);
    if (!cs?.el) continue;
    if (cs.feed) {
      const collapsed = chatWorkspace.feedCollapsed && !mobileColumns();
      cs.el.classList.toggle("chat-col-collapsed", collapsed);
      const fold = cs.el.querySelector(".chat-feed-fold");
      if (fold) {
        fold.setAttribute("aria-expanded", String(!collapsed));
        fold.textContent = collapsed ? "広げる" : "たたむ";
        fold.title = collapsed ? "すべての患者の列を広げる" : "すべての患者の列をたたんで、患者の列を広く使う";
      }
      continue;
    }
    cs.el.classList.toggle("chat-col-pinned", Boolean(cs.pinned));
    cs.el.classList.toggle("chat-col-pin-edge", Boolean(cs.pinned) && at === pinned);
    cs.el.classList.toggle("chat-col-max", chatWorkspace.maximized === key);
    const tools = cs.el.querySelector(".chat-col-arrange");
    if (!tools) continue;
    const [low, high] = cs.pinned ? [1, pinned] : [pinned + 1, cols.length - 1];
    const pin = tools.querySelector(".chat-col-pin");
    pin.setAttribute("aria-pressed", String(Boolean(cs.pinned)));
    pin.querySelector("span").textContent = cs.pinned ? "固定を外す" : "固定";
    const [left, right] = tools.querySelectorAll(".chat-col-move");
    left.disabled = at <= low;
    right.disabled = at >= high;
    const max = tools.querySelector(".chat-col-maximize");
    const on = chatWorkspace.maximized === key;
    max.setAttribute("aria-pressed", String(on));
    max.textContent = on ? "元の表示に戻す" : "最大化";
  }
}
// Maximizing remembers the deck's place and selection; restoring returns to them. Every
// column keeps its own reading position because hidden columns are only hidden.
function chatMaximize(key) {
  if (!chatWorkspace.columns.includes(key) || key === "feed") return;
  if (!chatWorkspace.maximized) chatWorkspace.restore = {deckLeft: chatWorkspace.deckLeft, activeKey: chatWorkspace.activeKey};
  chatWorkspace.maximized = key;
  setActiveChatColumn(key);
  syncChatArrangement();
}
function chatRestoreLayout({focus = true} = {}) {
  const key = chatWorkspace.maximized;
  if (!key) return false;
  const back = chatWorkspace.restore;
  chatWorkspace.maximized = null;
  chatWorkspace.restore = null;
  syncChatMobileVisibility();
  const deck = $("timeline");
  if (deck && back && hc.mode === "chats") deck.scrollLeft = chatWorkspace.deckLeft = back.deckLeft;
  for (const other of chatWorkspace.columns) chatEnsureRead(chatColumn(other));
  syncChatArrangement();
  const cs = chatColumnState.get(key);
  if (focus && cs) cs.el?.querySelector(".chat-col-maximize")?.focus({preventScroll: true});
  return true;
}
// Esc, after the detail reader (boot.js closes that first): leaves the maximized column.
// It is never taken from a text field or a dialog.
function chatEscape(event) {
  if (hc.mode !== "chats" || !chatWorkspace.maximized) return false;
  const target = event?.target;
  if (target?.closest?.('[role="dialog"]') || ["INPUT", "TEXTAREA", "SELECT"].includes(String(target?.tagName).toUpperCase()) ||
      target?.isContentEditable) return false;
  return chatRestoreLayout();
}
function chatToggleFeed() {
  chatWorkspace.feedCollapsed = !chatWorkspace.feedCollapsed;
  const feed = chatColumnState.get("feed");
  syncChatArrangement();
  if (!chatWorkspace.feedCollapsed && feed) chatEnsureRead(feed);
  else chatDropHiddenReads();
}
// The row of arrangement controls under a patient column's name. Alt+←/→ on the column moves
// it too; drag of the heading does the same through the same reorder.
let chatDragKey = null;
function chatArrangeControls(cs) {
  const tools = el("div", null, "chat-col-arrange", {role: "group", "aria-label": "列の配置"});
  const pin = el("button", null, "text-button chat-col-pin", {type: "button"});
  pin.append(icon("pin"), el("span", "固定"));
  pin.title = "固定した列は「すべての患者」のすぐ右に並び、ほかの列が前に入りません";
  pin.onclick = () => chatTogglePin(cs.key);
  const move = (dir, label, key) => {
    const button = el("button", null, "text-button chat-col-move", {type: "button", "aria-keyshortcuts": key});
    button.append(icon("chevron"), el("span", label));
    button.dataset.dir = String(dir);
    button.setAttribute("aria-label", dir < 0 ? "列を左へ移す" : "列を右へ移す");
    button.onclick = () => {chatMoveColumn(cs.key, chatWorkspace.columns.indexOf(cs.key) + dir); button.focus({preventScroll: true});};
    return button;
  };
  const max = el("button", "最大化", "text-button chat-col-maximize", {type: "button"});
  max.onclick = () => chatWorkspace.maximized === cs.key ? chatRestoreLayout() : chatMaximize(cs.key);
  tools.append(pin, move(-1, "左へ", "Alt+ArrowLeft"), move(1, "右へ", "Alt+ArrowRight"), max);
  return tools;
}
function chatWireArrangement(section, head, cs) {
  section.addEventListener("keydown", event => {
    if (!event.altKey || (event.key !== "ArrowLeft" && event.key !== "ArrowRight")) return;
    const tag = String(event.target?.tagName).toUpperCase();
    if (["INPUT", "TEXTAREA", "SELECT"].includes(tag) || event.target?.isContentEditable) return;
    event.preventDefault();
    chatMoveColumn(cs.key, chatWorkspace.columns.indexOf(cs.key) + (event.key === "ArrowLeft" ? -1 : 1));
    event.target?.focus?.({preventScroll: true});
  });
  head.draggable = true;
  head.addEventListener("dragstart", event => {
    chatDragKey = cs.key;
    // Only the gesture moves; nothing about the patient goes into the drag data.
    event.dataTransfer?.setData?.("text/plain", "");
    if (event.dataTransfer) event.dataTransfer.effectAllowed = "move";
  });
  head.addEventListener("dragend", () => {chatDragKey = null;});
  section.addEventListener("dragover", event => {
    if (chatDragKey && chatDragKey !== cs.key) event.preventDefault();
  });
  section.addEventListener("drop", event => {
    if (!chatDragKey || chatDragKey === cs.key) return;
    event.preventDefault();
    chatMoveColumn(chatDragKey, chatWorkspace.columns.indexOf(cs.key));
    chatDragKey = null;
  });
}
// 「開いている患者」 at the top of the patient list: every open column in deck order, so a
// column scrolled out of view is one press away.
function syncChatOpenList() {
  const list = $("patients");
  if (!list?.parentNode) return;
  let box = $("chat-open-list");
  const keys = chatWorkspace.columns.filter(key => key !== "feed");
  if (hc.mode !== "chats" || !keys.length) {if (box) box.hidden = true; return;}
  if (!box) {
    box = el("section", null, "chat-open-list", {id: "chat-open-list", "aria-label": "開いている患者"});
    list.before(box);
  }
  box.hidden = false;
  const rows = keys.map(key => {
    const cs = chatColumn(key);
    const button = el("button", null, "chat-open-row" + (key === chatWorkspace.activeKey ? " active" : ""), {type: "button"});
    button.dataset.chatKey = key;
    button.append(el("span", chatColumnName(cs) || `MCS ID ${cs.project}`, "chat-open-name"),
      el("small", [cs.pinned ? "固定" : "", chatWorkspace.maximized === key ? "最大化中" : ""].filter(Boolean).join("・"), "chat-open-state"));
    if (key === chatWorkspace.activeKey) button.setAttribute("aria-current", "true");
    button.onclick = () => focusChatColumn(cs.project);
    return button;
  });
  box.replaceChildren(el("h3", "開いている患者", "chat-open-title"), ...rows);
}

function mountChatColumn(deck, cs) {
  const section = el("section", null, cs.feed ? "chat-col chat-feed" : "chat-col");
  section.dataset.chatKey = cs.key;
  if (!cs.feed) section.dataset.project = String(cs.project);
  if (cs.stale) section.dataset.stale = "true";
  section.setAttribute("aria-label", cs.feed ? "すべての患者の投稿" : `${chatColumnName(cs) || "MCS ID " + cs.project} の投稿`);
  const head = el("div", null, "chat-col-head");
  // On mobile the column name is the patient switcher; there is no horizontal travel. A real
  // button inside the heading keeps the gesture reachable from keyboards as well.
  const title = el("h2", null, "chat-col-title");
  // The heading button is the column's focus target (selection, re-selection, closing a
  // neighbour); a patient column also names its MCS ids and place under the name.
  const titleName = el("span", cs.feed ? "すべての患者" : chatColumnName(cs) || `MCS ID ${cs.project}`, "chat-col-name");
  const titleSub = cs.feed ? null : el("span", chatSubIds(chatPatientRow(cs.project), cs.project), "chat-col-sub");
  const titleButton = el("button", null, "chat-col-title-button", {type: "button"}, titleName, titleSub);
  titleButton.title = "表示を切り替える";
  titleButton.onclick = () => {if (mobileColumns()) openChatSwitcher();}
  title.append(titleButton);
  head.append(title);
  if (cs.feed) {
    // Time order, per-patient grouping, per-change grouping over the same loaded window.
    const views = el("div", null, "chat-feed-views", {role: "group", "aria-label": "フィードの整理方法"});
    for (const [mode, label] of [["time", "投稿順"], ["patient", "患者別"], ["change", "変化別"]]) {
      const button = el("button", label, "chat-feed-view", {type: "button"});
      button.dataset.feedView = mode;
      button.setAttribute("aria-pressed", String(cs.feedView === mode));
      if (cs.feedView === mode) button.classList.add("active");
      button.onclick = () => {
        if (cs.feedView === mode) return;
        // Each arrangement keeps its own place: leaving one remembers where the reader was,
        // coming back returns there (by post in the time order).
        cs.viewPlaces[cs.feedView] = {top: cs.postsEl?.scrollTop ?? cs.scrollTop,
          anchor: cs.feedView === "time" ? chatCaptureAnchor(cs) || cs.anchor : null};
        cs.feedView = mode;
        const back = cs.viewPlaces[mode] || {top: 0, anchor: null};
        cs.scrollTop = back.top;
        cs.anchor = back.anchor;
        for (const peer of views.children) {
          const on = peer.dataset.feedView === mode;
          peer.classList.toggle("active", on);
          peer.setAttribute("aria-pressed", String(on));
        }
        renderChatPosts(cs, {switched: true});
      };
      views.append(button);
    }
    head.append(views);
    const savedOpen = el("button", null, "chat-feed-view chat-saved-open", {type: "button"});
    savedOpen.onclick = () => openChatSavedTray();
    chatSavedOpeners.add(savedOpen);
    if (chatFlowAvailable()) {
      const flow = el("button", "訪問の順に開く", "chat-feed-view chat-flow-open", {type: "button", "aria-haspopup": "dialog"});
      flow.onclick = () => openChatFlow(flow);
      head.append(flow);
    }
    const fold = el("button", "たたむ", "text-button chat-feed-fold", {type: "button"});
    fold.onclick = () => chatToggleFeed();
    head.append(chatDensityControl(cs), savedOpen, fold);
    syncChatSavedBadge();
  }
  if (!cs.feed) {
    const full = el("button", "タイムライン", "chip chip-link", {type: "button"});
    full.title = "患者ごとの画面で投稿・背景・検索を開く";
    full.onclick = () => setScreen("patients", {view: "mcs", project: cs.project});
    const close = el("button", null, "chat-col-close", {type: "button"});
    close.append(icon("close"), el("span", "列を閉じる", "sr-only"));
    close.setAttribute("aria-label", `${chatColumnName(cs) || "この患者"} の列を閉じる`);
    close.onclick = () => closeChatColumn(cs.project);
    head.append(chatDensityControl(cs), full, close, chatArrangeControls(cs));
    chatWireArrangement(section, head, cs);
  }
  // Quick filters: one tap narrows the loaded window by structured kinds. The first row holds
  // すべて・依頼・薬剤・返信 and その他, which opens the rest. The bar is part of the column
  // chrome, so it remounts with the column and reflects the column state.
  const filters = el("div", null, "chat-filters", {role: "group", "aria-label": "絞込み"});
  const mainRow = el("div", null, "chat-filter-row");
  const moreRow = el("div", null, "chat-filter-row chat-filter-more-row", {role: "group", "aria-label": "その他の条件"});
  const all = el("button", "すべて", "chat-filter", {type: "button"});
  all.dataset.filter = "all";
  all.onclick = () => chatSetFilters(cs, new Set());
  mainRow.append(all);
  for (const [key, label, tier, , title] of CHAT_FILTERS) {
    (tier === "main" ? mainRow : moreRow).append(chatFilterButton(cs, key, label, title));
  }
  const moreFilters = el("button", "その他", "chat-filter chat-filter-more", {type: "button"});
  moreFilters.onclick = () => {cs.filtersMore = !cs.filtersMore; syncChatFilterBar(cs);};
  mainRow.append(moreFilters);
  filters.append(mainRow, moreRow);
  filters.hidden = !cs.filters.size;  // opened from the header button; closed by default to keep posts dense
  const toggle = el("button", "絞込み", "chip chip-link chat-filter-toggle", {type: "button"});
  toggle.setAttribute("aria-expanded", String(!filters.hidden));
  toggle.onclick = () => {
    filters.hidden = !filters.hidden;
    toggle.setAttribute("aria-expanded", String(!filters.hidden));
  };
  head.append(toggle);
  // What is applied stays in the head while the bar is folded, with a one-tap release.
  const activeText = el("span", null, "chat-filter-active-text");
  const release = el("button", "解除", "text-button chat-filter-clear", {type: "button"});
  release.onclick = () => chatSetFilters(cs, new Set());
  const active = el("div", null, "chat-filter-active", {role: "status"}, activeText, release);
  head.append(active);
  cs.filterEls = {bar: filters, more: moreFilters, moreRow, active, activeText};
  syncChatFilterBar(cs);
  // 「前回の訪問からの変化」: the visit sheet's own read, reused inside the column. The
  // evidence posts open in the detail reader; a shared facility room never attributes
  // other residents' notes to this patient.
  let visitBox = null;
  if (!cs.feed) {
    visitBox = el("div", null, "chat-visit");
    const syncVisit = () => syncChatVisitChanges(cs, visitBox);
    visitBox.sync = syncVisit;
    syncVisit();
  }
  const posts = el("div", null, "chat-col-posts");
  // Scroll position is column state: capture it continuously so any rebuild restores it.
  posts.addEventListener("scroll", () => {
    // A scroll to a position the page did not set (a scrollbar drag included) is the reader's own.
    if (cs.seek && posts.scrollTop !== cs.lastSetTop) chatUserMoved(cs);
    cs.scrollTop = posts.scrollTop;
    // The anchor follows the reader; a restore in progress keeps the one it is looking for.
    if (!cs.seek) cs.anchor = chatCaptureAnchor(cs) || cs.anchor;
    if (!posts.scrollTop && chatDiffCount(cs)) {
      const before = chatDiffCount(cs);
      chatDiffSeenTop(cs.pendingDiff);
      if (chatDiffCount(cs) !== before) {
        syncChatNewPill(cs);
        // Nothing left to accept: the patient grouping takes its new order.
        if (!chatDiffCount(cs) && cs.feed && cs.feedView === "patient") renderChatPosts(cs);
      }
    }
  }, {passive: true});
  // Any direct move by the reader stops an automatic restore.
  for (const type of ["wheel", "touchstart", "keydown"]) posts.addEventListener(type, () => chatUserMoved(cs), {passive: true});
  const status = el("p", "投稿を読込中…", "empty", {role: "status"});
  const more = el("button", "さらに過去の投稿を表示", "button chat-more", {type: "button"});
  more.hidden = true;
  posts.append(status, more);
  section.append(head, filters, ...(visitBox ? [visitBox] : []), posts, chatWidthGrip(cs));
  deck.append(section);
  cs.el = section;
  cs.postsEl = posts;
  cs.headEls = {title: titleButton, name: titleName, sub: titleSub, density: head.querySelector(".chat-density")};
  if (cs.width) chatApplyWidth(cs, cs.width);
  if (cs.items.length || cs.loaded) renderChatPosts(cs);
  syncChatNewPill(cs);
  chatObserveColumn(cs);
  return section;
}

// Lazy reads: a column reads its first page when it comes near the viewport, and never
// while it is hidden (mobile's inactive columns stay unloaded until selected). Two watchers
// stay attached for the column's lifetime: "near" (with the PC prefetch margin) decides
// whether a column is shown, "in view" (no margin) only ranks waiting reads. Callbacks for
// an element the column no longer owns (closed, remounted) are ignored.
let chatObservers = null;
function chatWatchers() {
  if (!globalThis.IntersectionObserver) return null;
  if (chatObservers) return chatObservers;
  const watch = (field, rootMargin) => new IntersectionObserver(entries => {
    for (const entry of entries) {
      const cs = chatColumnState.get(entry.target.dataset.chatKey);
      if (!cs || cs.el !== entry.target) continue;
      cs[field] = Boolean(entry.isIntersecting);
      if (field !== "near") continue;
      if (cs.near) chatEnsureRead(cs);
      else chatDropHiddenReads();
    }
    chatPumpReads();
  }, {root: $("timeline"), rootMargin, threshold: 0.01});
  chatObservers = {near: watch("near", "0px 240px 0px 240px"), view: watch("inView", "0px")};
  return chatObservers;
}
function chatUnwatchAll() {
  chatObservers?.near.disconnect();
  chatObservers?.view.disconnect();
  chatObservers = null;
}
function chatObserveColumn(cs) {
  if (!cs.el) return;
  const watchers = chatWatchers();
  if (watchers) {
    watchers.view.observe(cs.el);
    watchers.near.observe(cs.el);
  }
  chatEnsureRead(cs);
}

// Mobile visibility: only the active column is shown; hidden columns must not be focusable.
function syncChatMobileVisibility() {
  const mobile = mobileColumns();
  const deck = $("timeline");
  // A maximized column that closed or left the scope leaves nothing maximized.
  if (chatWorkspace.maximized && (!chatWorkspace.columns.includes(chatWorkspace.maximized) ||
      !chatKeyInScope(chatWorkspace.maximized))) {
    chatWorkspace.maximized = null;
    chatWorkspace.restore = null;
  }
  document.body.classList.toggle("chat-maximized", Boolean(chatWorkspace.maximized));
  if (!deck || hc.mode !== "chats") return;
  // A folded feed unfolds on the phone (which has no fold control) and folds again on the PC.
  syncChatArrangement();
  for (const key of chatWorkspace.columns) {
    const cs = chatColumn(key);
    if (!cs.el) continue;
    const hide = (mobile && key !== chatWorkspace.activeKey) ||
      (chatWorkspace.maximized && key !== chatWorkspace.maximized);
    cs.el.classList.toggle("chat-col-hidden", Boolean(hide));
    cs.el.inert = Boolean(hide);
  }
  const invite = deck.querySelector(".chat-invite");
  if (invite) invite.classList.toggle("chat-col-hidden", Boolean(mobile && chatWorkspace.activeKey !== "feed" && chatWorkspace.columns.length > 1));
  document.body.classList.toggle("chat-mobile", Boolean(mobile));
  updateChatMobileBar();
}

function setActiveChatColumn(key, {scroll = false} = {}) {
  // Choosing another column while one is maximized first returns to the full deck.
  if (chatWorkspace.maximized && chatWorkspace.maximized !== key) chatRestoreLayout({focus: false});
  chatWorkspace.activeKey = key;
  chatWorkspace.columns.forEach(k => chatColumn(k).el?.classList.toggle("chat-col-active", k === key));
  syncChatMobileVisibility();
  const cs = chatColumn(key);
  if (cs.el && scroll) cs.el.scrollIntoView({behavior: "smooth", block: "nearest", inline: "nearest"});
  // An inactive column may never have loaded; becoming visible is its first read. A
  // re-selection also re-ranks the waiting reads, and drops those no longer shown.
  chatDropHiddenReads();
  chatEnsureRead(cs);
  chatPumpReads();
  syncChatRowMarks();
  syncChatOpenList();
}

// ---------- column operations ----------
// Opening is idempotent: an open patient scrolls into view instead of duplicating or closing.
function openOrFocusChatColumn(project, {name = null, button = null} = {}) {
  const key = chatKey(project);
  if (chatWorkspace.columns.includes(key)) return focusChatColumn(project);
  if (chatPatientColumnCount() >= CHAT_PATIENT_COLUMN_LIMIT) {
    chatWorkspace.notice = `患者の列は${CHAT_PATIENT_COLUMN_LIMIT}人までです。不要な列を閉じてから開いてください。`;
    const feed = chatColumnState.get("feed");
    if (feed?.postsEl) syncChatColumnTail(feed);
    shell.openList(false);
    chatWorkspace.feedCollapsed = false;
    setActiveChatColumn("feed");
    return Promise.resolve(null);
  }
  const cs = chatColumn(key);
  if (name && !cs.name) cs.name = name;
  chatWorkspace.columns.push(key);
  writeChatCols(chatColsOrder());
  const deck = $("timeline");
  if (deck && hc.mode === "chats") {
    const invite = deck.querySelector(".chat-invite");
    mountChatColumn(deck, cs);
    if (invite) deck.append(invite);
    syncChatRows();
  }
  const keepListOpen = !mobileColumns() && document.body.classList.contains("list-open");
  if (!keepListOpen) shell.openList(false);
  chatWorkspace.notice = null;
  setActiveChatColumn(key, {scroll: true});
  syncChatArrangement();
  updateChatHeading();
  if (!keepListOpen) chatFocusHead(cs);
  return Promise.resolve(cs.el);
}
// Re-selecting an open patient moves to its column (keeping its vertical position) and puts
// focus on the column's heading button, so keyboard and screen-reader users land there too.
// A wide drawer stays open for adding another column; the small-screen drawer closes first.
function focusChatColumn(project) {
  const key = chatKey(project);
  const cs = chatColumn(key);
  if (mobileColumns()) {
    setActiveChatColumn(key);
  } else {
    setActiveChatColumn(key, {scroll: true});
  }
  const keepListOpen = !mobileColumns() && document.body.classList.contains("list-open");
  if (!keepListOpen) {
    shell.openList(false);
    chatFocusHead(cs);
  }
  return Promise.resolve(cs.el);
}
// Only the close control removes a column, and closing forgets it: its reads (posts and
// 「前回の訪問からの変化」) stop and its state is deleted, so reopening starts fresh. The
// selection moves right, else left, else to the feed; focus follows to that heading.
function closeChatColumn(project) {
  const key = chatKey(project);
  const at = chatWorkspace.columns.indexOf(key);
  if (at < 0) return Promise.resolve();
  chatWorkspace.columns.splice(at, 1);
  writeChatCols(chatColsOrder());
  const cs = chatColumn(key);
  chatCancelRead(cs);
  chatStopVisitChanges(cs);
  if (cs.el) {chatObservers?.near.unobserve(cs.el); chatObservers?.view.unobserve(cs.el);}
  const active = document.activeElement;
  const focusNext = !active || active === document.body || cs.el?.contains(active);
  const neighborKey = chatWorkspace.columns[at] || chatWorkspace.columns[at - 1] || "feed";
  chatDropSavedFor(cs);
  // Closing the patient the visit flow is on ends the flow: the reader chose to leave it.
  if (chatFlow && chatKey(chatFlow.steps[chatFlow.at]?.project) === key) chatFlow = null;
  cs.el?.remove();
  chatColumnState.delete(key);
  // The last patient column closing never leaves a folded feed as the whole deck.
  if (chatWorkspace.columns.length === 1 && chatWorkspace.feedCollapsed) {
    chatWorkspace.feedCollapsed = false;
    syncChatArrangement();
    chatEnsureRead(chatColumn("feed"));
  }
  const wasActive = chatWorkspace.activeKey === key;
  syncChatRows();
  updateChatHeading();
  if (wasActive) setActiveChatColumn(neighborKey);
  else syncChatMobileVisibility();
  syncChatArrangement();
  syncChatOpenList();
  syncChatFlowBars();
  if (focusNext) chatFocusHead(chatColumnState.get(wasActive ? neighborKey : chatWorkspace.activeKey));
  return Promise.resolve();
}
// Kept for the sidebar rows: the first activation opens, the next one focuses — never closes.
function toggleChatColumn(project, {name = null, button = null} = {}) {
  return openOrFocusChatColumn(project, {name, button});
}

// Column keys come from the patients list, which pages in lazily: a column opened by a
// non-primary room id (before its chart row arrived) migrates to the channel's primary key
// as soon as the row is known. The server resolves the same channel for either room id, so
// the content is identical and only the key moves. If the canonical column already exists
// the room-keyed duplicate closes instead — one chart never shows as two columns.
function rekeyChatColumns() {
  let changed = false;
  for (const key of [...chatWorkspace.columns]) {
    if (key === "feed") continue;
    const cs = chatColumnState.get(key);
    if (!cs) continue;
    const canonical = chatKey(cs.project);
    if (canonical === key) continue;
    const at = chatWorkspace.columns.indexOf(key);
    if (chatWorkspace.columns.includes(canonical)) {
      // Both keys are open for the same chart: keep the canonical column, drop the duplicate.
      chatWorkspace.columns.splice(at, 1);
      chatCancelRead(cs);
      chatStopVisitChanges(cs);
      cs.el?.remove();
      chatColumnState.delete(key);
      if (chatWorkspace.activeKey === key) chatWorkspace.activeKey = canonical;
    } else {
      chatColumnState.delete(key);
      cs.key = canonical;
      cs.project = Number(canonical.slice(1));
      chatColumnState.set(canonical, cs);
      if (cs.el) {cs.el.dataset.chatKey = canonical; cs.el.dataset.project = String(cs.project);}
      chatWorkspace.columns[at] = canonical;
      if (chatWorkspace.activeKey === key) chatWorkspace.activeKey = canonical;
    }
    changed = true;
  }
  if (changed) {
    writeChatCols(chatColsOrder());
    // A merged-away column can leave the survivor hidden on mobile: resync what shows.
    syncChatMobileVisibility();
    updateChatHeading();
    syncChatArrangement();
    syncChatOpenList();
  }
  return changed;
}
function syncChatRows() {
  rekeyChatColumns();
  // Patient grouping keys sharpen as the list resolves: regroup the feed in place, even when
  // no column key changed (a feed-only deck has nothing to rekey but everything to regroup).
  const feed = chatColumnState.get("feed");
  if (feed?.loaded && feed.feedView === "patient" && feed.el) renderChatPosts(feed);
  for (const key of chatWorkspace.columns) {
    const cs = chatColumnState.get(key);
    if (!cs || cs.feed) continue;
    syncChatColumnHead(cs);
    // A column read while its rooms were unknown just learns them. A column whose known
    // rooms changed (linked, separated) holds rows of the old set: it drops them and reads again.
    let rooms = chatRoomSig(cs);
    // Its own row unlisted (a later page, another search): another room of the known set
    // listing apart from this column's room is enough to know the set split.
    if (!rooms && cs.rooms.includes(",") && cs.rooms.split(",").map(Number).some(id => id !== cs.project &&
        chatPatientRow(id) && !channelIds(chatPatientRow(id)).includes(cs.project))) rooms = String(cs.project);
    if (!rooms) continue;
    if (cs.rooms && cs.rooms !== rooms && (cs.loaded || cs.loading || cs.queued)) {
      chatCancelRead(cs);
      chatResetWindow(cs);
      cs.error = null;
      if (cs.postsEl) renderChatPosts(cs);
      chatEnsureRead(cs);
    }
    cs.rooms = rooms;
  }
  syncChatRowMarks();
  syncChatOpenList();
}
// The list tells an open column from the selected one: 「開いている」 is a quiet mark,
// 「表示中」 the selection (aria-current). Rows of closed patients carry neither.
function chatMarkRow(button) {
  const project = Number(button.dataset.project);
  const key = Number.isSafeInteger(project) ? chatKey(project) : null;
  const open = key != null && chatWorkspace.columns.includes(key);
  const active = open && chatWorkspace.activeKey === key;
  button.className = "patient" + (active ? " selected" : open ? " open" : "");
  button.setAttribute("aria-current", active ? "true" : "false");
  let mark = button.querySelector(".patient-open-mark");
  if (!open) {mark?.remove(); return;}
  const top = button.querySelector(".patient-top");
  if (!top) return;
  if (!mark) {mark = el("span", null, "patient-open-mark"); top.append(mark);}
  mark.textContent = active ? "表示中" : "開いている";
}
function syncChatRowMarks() {
  if (hc.mode !== "chats") return;
  for (const button of $("patients").querySelectorAll(".patient")) chatMarkRow(button);
}

// ---------- mobile patient switcher ----------
// Three ways to the next column: the feed (すべて), the open columns (開いている), and a
// patient search over the same patients read as the list. Rows carry the MCS ids and place
// so same-named patients stay apart. Choosing moves focus to the chosen column's heading;
// cancelling (閉じる, Esc, the backdrop) returns it to the button that opened the sheet.
let chatSwitcherSheet = null, chatSwitcherSearch = 0;
function chatSwitcherRow(label, sub, {current = false, note = null, iconName = "patients"} = {}) {
  const row = el("button", null, "chat-switcher-row" + (current ? " active" : ""), {type: "button"});
  const text = el("span", null, "chat-switcher-text", el("span", label, "chat-switcher-name"));
  if (sub) text.append(el("small", sub, "chat-switcher-sub"));
  row.append(icon(iconName), text);
  if (current) {row.append(el("span", "表示中", "chat-switcher-current")); row.setAttribute("aria-current", "true");}
  else if (note) row.append(el("span", note, "chat-switcher-stale"));
  return row;
}
function openChatSwitcher() {
  if (chatSwitcherSheet) {closeChatSwitcher(); return;}
  const opener = document.activeElement;
  const sheet = el("div", null, "chat-switcher", {id: "chat-switcher"});
  const panel = el("div", null, "chat-switcher-panel", {role: "dialog", "aria-label": "患者を切り替える"});
  panel.append(el("h2", "チャットの表示を切り替える", "chat-switcher-title"));
  const body = el("div", null, "chat-switcher-list");
  const choose = key => {
    closeChatSwitcher();
    setActiveChatColumn(key);
    chatFocusHead(chatColumnState.get(key));
  };
  const feed = chatColumn("feed");
  const all = chatSwitcherRow("すべての患者", "範囲内のすべての投稿", {current: chatWorkspace.activeKey === "feed",
    note: feed.stale ? "表示すると更新" : null, iconName: "chat"});
  all.onclick = () => choose("feed");
  body.append(el("section", null, "chat-switcher-section", el("h3", "すべて"), all));
  const open = el("section", null, "chat-switcher-section", el("h3", "開いている患者"));
  const patientKeys = chatWorkspace.columns.filter(key => key !== "feed");
  if (!patientKeys.length) open.append(el("p", "開いている患者の列はありません。", "chat-switcher-hint"));
  for (const key of patientKeys) {
    const cs = chatColumn(key);
    const row = chatSwitcherRow(chatColumnName(cs) || `MCS ID ${cs.project}`, chatSubIds(chatPatientRow(cs.project), cs.project),
      {current: key === chatWorkspace.activeKey, note: cs.stale ? "表示すると更新" : null});
    row.onclick = () => choose(key);
    open.append(row);
  }
  body.append(open);
  // Search: the patients route with the screen's scope, rows filtered to visible channels.
  const search = el("section", null, "chat-switcher-section", el("h3", "患者検索"));
  const form = el("form", null, "chat-switcher-search", {role: "search"});
  const input = el("input", null, "chat-switcher-input", {type: "search", "aria-label": "患者の氏名・MCS IDで検索", placeholder: "氏名・MCS ID"});
  const submit = el("button", "検索", "button", {type: "submit"});
  form.append(input, submit);
  const results = el("div", null, "chat-switcher-results");
  const status = el("p", null, "chat-switcher-hint", {role: "status"});
  form.onsubmit = async event => {
    event?.preventDefault?.();
    const q = input.value.trim();
    if (!q) {status.textContent = "氏名かMCS IDを入れてください。"; return;}
    const request = ++chatSwitcherSearch;
    status.textContent = "検索しています…";
    try {
      const page = await api("patients", scopeParams({q}));
      if (request !== chatSwitcherSearch || chatSwitcherSheet !== sheet) return;
      const rows = (Array.isArray(page?.items) ? page.items : []).filter(visibleChannel);
      results.replaceChildren(...rows.map(row => {
        const key = chatKey(row.project_id);
        const button = chatSwitcherRow(patientTitle(row), chatSubIds(row),
          {current: key === chatWorkspace.activeKey, note: chatWorkspace.columns.includes(key) ? "開いている" : null});
        button.onclick = () => {
          closeChatSwitcher();
          openOrFocusChatColumn(row.project_id, {name: patientTitle(row)});
        };
        return button;
      }));
      status.textContent = rows.length ? `${rows.length}${page.next_cursor ? "件以上" : "件"}見つかりました。` : "該当する患者はいません。";
    } catch (error) {
      if (request !== chatSwitcherSearch || chatSwitcherSheet !== sheet) return;
      status.replaceChildren(readProblem("患者を検索できませんでした。", error, () => form.onsubmit()));
    }
  };
  search.append(form, status, results);
  body.append(search);
  panel.append(body);
  const close = el("button", "閉じる", "button chat-switcher-close", {type: "button"});
  close.onclick = () => closeChatSwitcher();
  panel.append(close);
  sheet.append(panel);
  sheet.addEventListener("click", event => {if (event.target === sheet) closeChatSwitcher();});
  sheet.addEventListener("keydown", event => {if (event.key === "Escape") {event.preventDefault?.(); closeChatSwitcher();}});
  document.body.append(sheet);
  setModal(panel, true);
  sheet.opener = opener;
  chatSwitcherSheet = sheet;
  body.querySelector(".active")?.focus({preventScroll: true});
}
function closeChatSwitcher() {
  const sheet = chatSwitcherSheet;
  if (!sheet) return;
  chatSwitcherSheet = null;
  setModal(sheet.querySelector(".chat-switcher-panel"), false);
  const opener = sheet.opener;
  sheet.remove();
  if (opener?.isConnected) opener.focus({preventScroll: true});
}
// ---------- the saved-posts tray and the side-by-side comparison ----------
let chatTraySheet = null;
function chatTraySnippet(row) {
  const zone = (row.summary_zones || []).flatMap(z => z.items || []).map(item => item.text).find(Boolean);
  const text = zone || (row.body_text || "").trim();
  return Array.from(text).slice(0, 60).join("") + (Array.from(text).length > 60 ? "…" : "");
}
const CHAT_SAVED_NOTE = "一時保存はこのタブだけに残り、タブを閉じると消えます。範囲や操作者を切り替えたときと、その患者の列を閉じたときにも消えます。本文は保存せず、開くたびに読み直して確かめます。";
function openChatSavedTray() {
  if (chatTraySheet) {closeChatSavedTray(); return;}
  const opener = document.activeElement;
  const sheet = el("div", null, "chat-switcher chat-tray", {id: "chat-tray"});
  const panel = el("div", null, "chat-switcher-panel chat-tray-panel", {role: "dialog", "aria-label": "あとで確認の投稿"});
  panel.append(el("h2", "あとで確認の投稿", "chat-switcher-title"), el("p", CHAT_SAVED_NOTE, "chat-tray-note"));
  const list = el("div", null, "chat-tray-list");
  const picked = new Set();
  const resolved = new Map();  // key -> {ref, row?, problem?}
  const hint = el("p", null, "chat-tray-hint", {role: "status"});
  const compareButton = el("button", "2件を比較する", "button chat-tray-compare", {type: "button", disabled: true});
  const clearAll = el("button", "すべて外す", "text-button chat-tray-clear", {type: "button"});
  const close = el("button", "閉じる", "button chat-switcher-close", {type: "button"});
  const empty = () => list.replaceChildren(el("p", "一時保存した投稿はありません。投稿の「あとで確認」で追加できます。", "state-note"));
  const syncCompare = () => {
    const [a, b] = [...picked].map(key => resolved.get(key));
    const ok = picked.size === 2 && chatSavedComparable(a, b);
    compareButton.disabled = !ok;
    hint.textContent = picked.size < 2 ? "比較する投稿を、同じ患者の個人のチャットから2件選んでください。"
      : ok ? "" : "別の患者・施設の共有部屋・関係を確認できない部屋の投稿は比較できません。";
    clearAll.hidden = !chatSavedPosts.size;
  };
  const drop = key => {
    chatSavedPosts.delete(key);
    picked.delete(key);
    resolved.delete(key);
    // Focus moves to the next row (else the previous one, else 閉じる), never to the page.
    const row = list.querySelector(`.chat-tray-row[data-key="${key}"]`);
    const rows = [...list.querySelectorAll(".chat-tray-row")];
    const at = rows.indexOf(row);
    const neighbour = rows[at + 1] || rows[at - 1] || null;
    row?.remove();
    if (!chatSavedPosts.size) empty();
    syncChatSaved();
    syncCompare();
    (neighbour?.querySelector("button") || close).focus({preventScroll: true});
  };
  const fill = (item, key, result) => {
    resolved.set(key, result);
    const {row, problem} = result;
    const head = el("div", null, "chat-tray-row-head");
    if (row) head.append(el("span", chatSavedName(row), "chat-tray-patient"), el("time", postTime(row.posted_at_ts), "timestamp"));
    else head.append(el("span", `MCS ID ${result.ref.project}`, "chat-tray-patient"));
    const nodes = [head];
    if (problem) {
      item.classList.add("invalid");
      nodes.push(el("p", problem, "chat-tray-problem"));
    } else {
      if (row.sender_name) nodes.push(el("p", [row.sender_name, row.profession].filter(Boolean).join(" · "), "chat-tray-sender"));
      nodes.push(el("p", chatTraySnippet(row), "chat-tray-snippet"));
    }
    const actions = el("div", null, "chat-tray-actions");
    if (row) {
      const open = el("button", "詳細を開く", "text-button", {type: "button"});
      open.onclick = () => {closeChatSavedTray(); openDetail(row);};
      actions.append(open);
    }
    if (!problem) {
      const pick = el("button", "比較に選ぶ", "text-button chat-tray-pick", {type: "button"});
      pick.setAttribute("aria-pressed", "false");
      pick.dataset.key = key;
      pick.onclick = () => {
        // Two picks at most; a third replaces the oldest, so the pair is always the latest choice.
        if (picked.has(key)) picked.delete(key);
        else {
          if (picked.size >= 2) picked.delete(picked.keys().next().value);
          picked.add(key);
        }
        for (const node of list.querySelectorAll(".chat-tray-pick")) {
          const on = picked.has(node.dataset.key);
          node.setAttribute("aria-pressed", String(on));
          node.classList.toggle("active", on);
        }
        syncCompare();
      };
      actions.append(pick);
    }
    const remove = el("button", "外す", "text-button", {type: "button"});
    remove.onclick = () => drop(key);
    actions.append(remove);
    nodes.push(actions);
    item.replaceChildren(...nodes);
  };
  const entries = [...chatSavedPosts];
  if (!entries.length) empty();
  for (const [key] of entries) {
    const item = el("div", null, "chat-tray-row");
    item.dataset.key = key;
    item.append(el("p", "投稿を確かめています…", "state-note"));
    list.append(item);
  }
  // Every opening checks every reference again; answers for a closed tray or another scope are dropped.
  const scope = chatScopeSig();
  void chatResolveAllSaved(entries.map(([, ref]) => ref)).then(results => {
    if (chatTraySheet !== sheet || chatScopeSig() !== scope) return;
    entries.forEach(([key], at) => {
      const item = list.querySelector(`.chat-tray-row[data-key="${key}"]`);
      if (item && chatSavedPosts.has(key)) fill(item, key, results[at]);
    });
    syncCompare();
  });
  compareButton.onclick = () => {
    const refs = [...picked].map(key => chatSavedPosts.get(key));
    if (refs.length !== 2 || refs.some(ref => !ref)) return;
    const back = sheet.opener;
    closeChatSavedTray();
    openChatCompare(refs[0], refs[1], back);
  };
  clearAll.onclick = () => {
    chatSavedPosts.clear();
    picked.clear();
    resolved.clear();
    empty();
    syncChatSaved();
    syncCompare();
    close.focus({preventScroll: true});
  };
  syncCompare();
  close.onclick = () => closeChatSavedTray();
  const footer = el("div", null, "chat-tray-footer", compareButton, clearAll, close);
  panel.append(list, hint, footer);
  sheet.append(panel);
  sheet.addEventListener("click", event => {if (event.target === sheet) closeChatSavedTray();});
  sheet.addEventListener("keydown", event => {if (event.key === "Escape") {event.preventDefault?.(); closeChatSavedTray();}});
  document.body.append(sheet);
  setModal(panel, true);
  sheet.opener = opener;
  chatTraySheet = sheet;
  close.focus({preventScroll: true});
}
function closeChatSavedTray({restore = true} = {}) {
  const sheet = chatTraySheet;
  if (!sheet) return;
  chatTraySheet = null;
  setModal(sheet.querySelector(".chat-tray-panel"), false);
  const opener = sheet.opener;
  sheet.remove();
  if (restore && opener?.isConnected) opener.focus({preventScroll: true});
}
// One side of the comparison, read again just now: the original leads, the zone lines follow,
// and the card names its room and offers the original post and the room's column.
function chatCompareCard(row) {
  const card = el("article", null, "chat-compare-card");
  const head = el("div", null, "chat-compare-head");
  head.append(el("strong", chatSavedName(row)),
    el("span", `元の部屋: MCS ID ${row.project_id}`, "chat-compare-room"),
    el("span", [row.sender_name, row.profession].filter(Boolean).join(" · "), "chat-compare-sender"),
    el("time", postTime(row.posted_at_ts), "timestamp"));
  card.append(head);
  card.append(el("p", row.body_text || "本文は未取得です。", "chat-compare-body"));
  const zones = [];
  for (const zone of row.summary_zones || []) {
    for (const item of zone.items || []) {
      if (item.text?.trim()) zones.push(`${zone.label || ""} ${item.text}`);
    }
  }
  if (zones.length) {
    const list = el("ul", null, "chat-compare-zones");
    for (const text of zones.slice(0, 8)) list.append(el("li", text));
    card.append(list);
  }
  const actions = el("div", null, "chat-compare-actions");
  const original = el("button", "原文を開く", "text-button chat-compare-original", {type: "button"});
  original.onclick = () => {const back = chatCompareSheet?.opener; closeChatCompare({restore: false}); openDetail(row, {opener: back});};
  const room = el("button", "元の部屋の列を開く", "text-button chat-compare-column", {type: "button"});
  room.onclick = () => {closeChatCompare({restore: false}); openOrFocusChatColumn(row.project_id);};
  actions.append(original, room);
  card.append(actions);
  return card;
}
let chatCompareSheet = null;
function closeChatCompare({restore = true} = {}) {
  const sheet = chatCompareSheet;
  if (!sheet) return;
  chatCompareSheet = null;
  setModal(sheet.querySelector(".chat-compare-panel"), false);
  const opener = sheet.opener;
  sheet.remove();
  if (restore && opener?.isConnected) opener.focus({preventScroll: true});
}
// The pair is read again on opening. Only two valid posts of one patient's own chat compare;
// when one side no longer holds, the other is shown alone with the reason.
function openChatCompare(a, b, opener = document.activeElement) {
  closeChatCompare({restore: false});
  const sheet = el("div", null, "chat-switcher chat-compare", {id: "chat-compare"});
  const panel = el("div", null, "chat-switcher-panel chat-compare-panel", {role: "dialog", "aria-label": "投稿の比較"});
  panel.append(el("h2", "投稿の比較", "chat-switcher-title"));
  const grid = el("div", null, "chat-compare-grid");
  grid.append(el("p", "投稿を確かめています…", "state-note"));
  panel.append(grid);
  const close = el("button", "閉じる", "button chat-switcher-close", {type: "button"});
  close.onclick = () => closeChatCompare();
  panel.append(close);
  sheet.append(panel);
  sheet.addEventListener("click", event => {if (event.target === sheet) closeChatCompare();});
  sheet.addEventListener("keydown", event => {if (event.key === "Escape") {event.preventDefault?.(); closeChatCompare();}});
  document.body.append(sheet);
  sheet.opener = opener;
  chatCompareSheet = sheet;
  setModal(panel, true);
  close.focus({preventScroll: true});
  const scope = chatScopeSig();
  return chatResolveAllSaved([a, b]).then(([left, right]) => {
    if (chatCompareSheet !== sheet || chatScopeSig() !== scope) return;
    const valid = [left, right].filter(side => !side.problem);
    const nodes = [];
    if (valid.length === 2 && !chatSavedComparable(left, right)) {
      nodes.push(el("p", "2件が同じ患者の個人のチャットにあることを確かめられないため、比較できません。", "chat-compare-problem"));
    } else {
      for (const side of [left, right]) {
        nodes.push(side.problem ? el("p", `比較できない投稿があります: ${side.problem}`, "chat-compare-problem") : chatCompareCard(side.row));
      }
    }
    grid.replaceChildren(...nodes);
  });
}

// ---------- the visit flow: today's schedule into the chat, one patient after another ----------
// Candidates come from the ledger's own reads (the day's visits, its facility rounds) joined to
// MCS through the people list, so a visit only opens a chat its patient is linked to and the
// scope allows. Nothing is written: choosing, opening and moving on only read. The scope is
// checked when the candidates are made and again at every step; a visit that was cancelled,
// moved to another patient or left the scope since ends the flow and asks to choose again.
// One patient visited twice keeps one column; each step keeps its own visit ID, which stays
// internal: the screen names a visit by its day and time, as the visit list does.
const CHAT_FLOW_KINDS = [["today", "本日の訪問"], ["mine", "自分の担当"], ["facility", "施設の巡回"]];
let chatFlow = null;        // {sig, date, steps: [{visitId, patientId, project, name, time, staff, kind, visitDate}], at}
let chatFlowSheet = null;
let chatFlowEnded = null;   // why the last flow ended, shown in the column the reader is on until dismissed
let chatPeopleCache = null; // {sig, generation, map: patient_id -> {project, state}}
function chatFlowAvailable() {return Boolean(hc.enabled);}
async function chatPeopleMap() {
  const sig = chatScopeSig(), generation = state.generation ?? null;
  if (chatPeopleCache?.sig === sig && chatPeopleCache.generation === generation) return chatPeopleCache.map;
  const data = await api("people", scopeParams({}));
  if (!Array.isArray(data?.items)) throw new Error("患者一覧の応答を読み取れませんでした。");
  const map = new Map();
  for (const row of data.items) {
    if (row.patient_id == null) continue;
    map.set(row.patient_id, {project: row.project_id ?? null, state: row.mcs_state || null,
      linkKind: row.link_kind || null});
  }
  chatPeopleCache = {sig, generation, map};
  return map;
}
// Why a visit cannot open a chat, in words that name the next step; null when it can.
function chatFlowProblem(step) {
  if (step.status === "cancelled") return "中止の訪問です。";
  if (!scopeAllowsPatient(step.patientId)) return "いまの範囲に入らない患者です。";
  if (step.project == null) {
    return {on_hold: "MCSとの連携を保留しています。患者の画面で連携を確かめてください。",
      out_of_scope: "MCSの部屋がこの端末の閲覧範囲外です。"}[step.state] ||
      "MCSの部屋と連携していません。患者の画面で連携すると開けます。";
  }
  if (!scopeAllowsProject(step.project)) return "MCSの部屋がいまの範囲に入りません。";
  return null;
}
function chatFlowStep(visit, people, extra = {}) {
  const link = people.get(visit.patient_id) || {project: null, state: "missing"};
  return {visitId: visit.visit_id, patientId: visit.patient_id, name: visit.patient_name || "氏名未取得",
    time: visit.start_time || null, staff: visit.staff_name || null, staffId: visit.staff_id ?? null, status: visit.status,
    kind: visit.kind || null, absence: visit.absence_kind || null, visitDate: visit.visit_date || null,
    project: link.project, state: link.state, linkKind: link.linkKind || null, ...extra};
}
// The day's candidates by kind, in the schedule's own order (time, or the round order).
async function chatFlowCandidates(date) {
  const [schedule, rounds, people] = await Promise.all([api("hc/schedule", {date}), api("hc/rounds", {date}), chatPeopleMap()]);
  if (!Array.isArray(schedule?.visits) || !Array.isArray(rounds?.items)) throw new Error("予定の応答を読み取れませんでした。");
  const visits = schedule.visits.filter(visit => scopeAllowsPatient(visit.patient_id)).map(visit => chatFlowStep(visit, people));
  const facility = rounds.items.flatMap(round => (round.visits || []).filter(visit => scopeAllowsPatient(visit.patient_id))
    .map(visit => chatFlowStep({...visit, visit_date: round.round_date}, people,
      {place: [round.facility_name, round.unit_name].filter(Boolean).join(" / "), room: visit.room_label || null})));
  return {today: visits, mine: hc.actor == null ? null : visits.filter(visit => visit.staffId === hc.actor), facility};
}
function chatFlowWhen(step, date) {
  return visitWhen({visit_date: step.visitDate || date, start_time: step.time});
}
function chatFlowLabel(step) {
  return [step.time || "時刻未定", step.name, `患者ID ${step.patientId}`].join("　");
}
// The picker: the three kinds as one switch, each row chosen explicitly. Unopenable rows stay
// listed with the reason, so the day reads in full.
function openChatFlow(opener = document.activeElement) {
  if (chatFlowSheet) {closeChatFlow(); return;}
  const date = siteToday(), sig = chatScopeSig();
  const sheet = el("div", null, "chat-switcher chat-flow", {id: "chat-flow"});
  const panel = el("div", null, "chat-switcher-panel chat-flow-panel", {role: "dialog", "aria-label": "訪問の順にチャットを開く"});
  panel.append(el("h2", "訪問の順にチャットを開く", "chat-switcher-title"),
    el("p", `${longDay(date)}の予定から選んだ患者のチャットを、選んだ順に1人ずつ開きます。開くだけで訪問や確認の記録は付きません。`, "chat-tray-note"));
  const kinds = el("div", null, "chat-feed-views chat-flow-kinds", {role: "group", "aria-label": "候補の種類"});
  const list = el("div", null, "chat-flow-list");
  const status = el("p", null, "chat-tray-hint", {role: "status"});
  const start = el("button", "選んだ患者を順に開く", "button button-primary chat-flow-start", {type: "button", disabled: true});
  const close = el("button", "閉じる", "button chat-switcher-close", {type: "button"});
  const picked = [];   // steps in the order chosen
  let data = null, kind = "today";
  const sync = () => {
    start.disabled = !picked.length;
    start.textContent = picked.length ? `選んだ${picked.length}人を順に開く` : "選んだ患者を順に開く";
    for (const row of list.querySelectorAll(".chat-flow-pick")) {
      const at = picked.findIndex(step => step.visitId === Number(row.dataset.visit));
      row.setAttribute("aria-pressed", String(at >= 0));
      row.classList.toggle("active", at >= 0);
      row.querySelector(".chat-flow-order").textContent = at >= 0 ? String(at + 1) : "";
    }
  };
  const draw = () => {
    for (const button of kinds.children) {
      const on = button.dataset.kind === kind;
      button.classList.toggle("active", on);
      button.setAttribute("aria-pressed", String(on));
    }
    if (!data) return;  // still reading: the list says so
    const rows = data[kind];
    if (rows === null) {
      list.replaceChildren(el("p", "操作者を選ぶと、自分が担当する訪問が出ます。画面上部で操作者を選んでください。", "state-note"));
      return;
    }
    if (!rows.length) {
      const empty = el("p", kind === "facility" ? "今日の施設の巡回はありません。" : "今日の訪問予定はありません。", "state-note");
      const go = el("button", "訪問の予定を開く", "text-button", {type: "button"});
      go.onclick = () => {closeChatFlow({restore: false}); setScreen("visits", {date});};
      list.replaceChildren(empty, go);
      return;
    }
    let place = null;
    const nodes = [];
    for (const step of rows) {
      if (kind === "facility" && step.place !== place) {place = step.place; nodes.push(el("h3", place || "施設", "chat-flow-place"));}
      const problem = chatFlowProblem(step);
      const item = el("div", null, "chat-flow-row" + (problem ? " invalid" : ""));
      const text = el("span", null, "chat-flow-text", el("span", chatFlowLabel(step), "chat-flow-name"),
        el("small", [step.room, step.staff ? `担当 ${step.staff}` : "担当未定", step.kind ? kindLabel(step.kind) : null]
          .filter(Boolean).join("・"), "chat-flow-sub"));
      if (step.absence) text.append(el("small", absentLabel(step.absence), "chat-flow-caution"));
      if (problem) {
        item.append(el("span", null, "chat-flow-order"), text, el("small", problem, "chat-flow-problem"));
      } else {
        const pick = el("button", null, "chat-flow-pick", {type: "button", "aria-pressed": "false"});
        pick.dataset.visit = String(step.visitId);
        pick.setAttribute("aria-label", `${chatFlowLabel(step)} を選ぶ`);
        pick.append(el("span", "", "chat-flow-order", {"aria-hidden": "true"}), text);
        pick.onclick = () => {
          const at = picked.findIndex(other => other.visitId === step.visitId);
          if (at >= 0) picked.splice(at, 1); else picked.push(step);
          sync();
        };
        item.append(pick);
      }
      nodes.push(item);
    }
    list.replaceChildren(...nodes);
    sync();
  };
  for (const [key, label] of CHAT_FLOW_KINDS) {
    const button = el("button", label, "chat-feed-view", {type: "button"});
    button.dataset.kind = key;
    button.onclick = () => {kind = key; draw();};
    kinds.append(button);
  }
  const read = async () => {
    list.replaceChildren(el("p", "今日の予定を読み込んでいます…", "state-note"));
    try {
      const result = await chatFlowCandidates(date);
      if (chatFlowSheet !== sheet) return;
      if (chatScopeSig() !== sig) {list.replaceChildren(el("p", "範囲が変わりました。閉じて開き直してください。", "state-note")); return;}
      data = result;
      draw();
    } catch (error) {
      if (chatFlowSheet !== sheet) return;
      list.replaceChildren(readProblem("今日の予定を読み込めませんでした。", error, read));
    }
  };
  start.onclick = () => {
    const steps = [...picked];
    closeChatFlow({restore: false});
    startChatFlow(steps, {sig, date});
  };
  close.onclick = () => closeChatFlow();
  panel.append(kinds, list, status, el("div", null, "chat-tray-footer", start, close));
  sheet.append(panel);
  sheet.addEventListener("click", event => {if (event.target === sheet) closeChatFlow();});
  sheet.addEventListener("keydown", event => {if (event.key === "Escape") {event.preventDefault?.(); closeChatFlow();}});
  document.body.append(sheet);
  setModal(panel, true);
  sheet.opener = opener;
  chatFlowSheet = sheet;
  draw();
  kinds.querySelector(".active")?.focus({preventScroll: true});
  return read();
}
function closeChatFlow({restore = true} = {}) {
  const sheet = chatFlowSheet;
  if (!sheet) return;
  chatFlowSheet = null;
  setModal(sheet.querySelector(".chat-flow-panel"), false);
  const opener = sheet.opener;
  sheet.remove();
  if (restore && opener?.isConnected) opener.focus({preventScroll: true});
}
function startChatFlow(steps, {sig, date}) {
  if (!steps.length) return Promise.resolve(false);
  chatFlowEnded = null;
  chatFlow = {sig, date, steps, at: -1};
  return chatFlowGo(0);
}
// Every step checks again before it opens: same scope, the visit still on the day's schedule
// for the same patient and not cancelled, the link still allowed. A failed check ends the flow.
// The step opens only where it was asked for: a reader who left the chat screen (or whose
// button went) while the schedule was read is not pulled back; the flow stops and says why.
async function chatFlowGo(at, {from = null} = {}) {
  const flow = chatFlow;
  if (!flow || !flow.steps[at]) return false;
  const step = flow.steps[at];
  const mode = hc.mode, link = hc.linkRequest;
  const left = () => (from && !from.isConnected) || hc.mode !== mode || hc.linkRequest !== link || hc.mode !== "chats";
  const end = message => {
    chatFlow = null;
    chatFlowEnded = message;
    syncChatFlowBars({focus: true});
    return false;
  };
  if (chatScopeSig() !== flow.sig) return end("範囲か操作者が変わったため、訪問の流れを終えました。「訪問の順に開く」から選び直してください。");
  let current;
  try {
    chatPeopleCache = null;  // the link is checked again at every step, not taken from the picker's read
    const [schedule, people] = await Promise.all([api("hc/schedule", {date: flow.date}), chatPeopleMap()]);
    const visit = (schedule?.visits || []).find(row => row.visit_id === step.visitId);
    current = visit && chatFlowStep(visit, people);
  } catch {
    if (chatFlow !== flow) return false;
    return end("予定を確かめられなかったため、訪問の流れを止めました。「訪問の順に開く」から選び直してください。");
  }
  if (chatFlow !== flow) return false;
  if (chatScopeSig() !== flow.sig) return end("範囲か操作者が変わったため、訪問の流れを終えました。「訪問の順に開く」から選び直してください。");
  if (left()) return end("読み込み中に画面を移ったため、次の患者を開かずに訪問の流れを止めました。「訪問の順に開く」から選び直してください。");
  if (!current || current.patientId !== step.patientId || chatFlowProblem(current) || current.project == null) {
    return end(`${step.name}（${chatFlowWhen(step, flow.date)}の訪問）の予定が変わったため、訪問の流れを終えました。「訪問の順に開く」から選び直してください。`);
  }
  flow.steps[at] = {...step, ...current, place: step.place, room: step.room};
  flow.at = at;
  if (current.linkKind === "facility_group") {
    chatColumn(chatKey(current.project)).name = null;
    await openOrFocusChatColumn(current.project);
  } else {
    await openOrFocusChatColumn(current.project, {name: current.name});
  }
  syncChatFlowBars();
  return true;
}
function endChatFlow() {
  chatFlow = null;
  chatFlowEnded = null;
  syncChatFlowBars();
  chatFocusHead(chatColumnState.get(chatWorkspace.activeKey));
}
// The bar of the flow sits in the current patient's column: where the visit stands, the
// next patient by name and ID, and the visit's own memo, message and task.
function syncChatFlowBars({focus = false} = {}) {
  for (const cs of chatColumnState.values()) cs.el?.querySelector(".chat-flow-bar")?.remove();
  const feedOpen = chatColumnState.get("feed")?.el?.querySelector(".chat-flow-open");
  if (feedOpen) feedOpen.textContent = chatFlow ? `訪問の順 ${chatFlow.at + 1}/${chatFlow.steps.length}` : "訪問の順に開く";
  if (!chatFlow && chatFlowEnded) {
    // An ended flow says why where the reader is looking (the selected column, which stays
    // shown when the feed is folded, a column is maximized or the phone shows one column).
    const cs = chatColumnState.get(chatWorkspace.activeKey);
    if (!cs?.el) return;
    const bar = el("section", null, "chat-flow-bar chat-flow-ended", {"aria-label": "訪問の流れ"});
    const repick = el("button", "選び直す", "button button-primary chat-flow-repick", {type: "button", "aria-haspopup": "dialog"});
    // Closing the picker returns to 「訪問の順に開く」 when the feed is shown, else to this column's head
    // (a folded feed, a maximized column or the phone's single column hide the feed's button).
    const feedCs = chatColumnState.get("feed");
    repick.onclick = () => {
      chatFlowEnded = null;
      syncChatFlowBars();
      openChatFlow(feedOpen && feedCs && chatColumnShown(feedCs) ? feedOpen : cs.headEls?.title || null);
    };
    const dismiss = el("button", "閉じる", "text-button chat-flow-dismiss", {type: "button"});
    dismiss.onclick = () => {chatFlowEnded = null; syncChatFlowBars(); chatFocusHead(cs);};
    bar.append(el("p", chatFlowEnded, "chat-flow-reason", {role: "status"}), el("div", null, "chat-flow-moves", repick, dismiss));
    cs.el.querySelector(".chat-col-head").after(bar);
    if (focus && hc.mode === "chats") repick.focus({preventScroll: true});
    return;
  }
  const step = chatFlow?.steps[chatFlow.at];
  if (!step) return;
  const cs = chatColumnState.get(chatKey(step.project));
  if (!cs?.el) return;
  const bar = el("section", null, "chat-flow-bar", {"aria-label": "訪問の流れ"});
  bar.append(el("p", null, "chat-flow-where", el("strong", `訪問 ${chatFlow.at + 1}/${chatFlow.steps.length}`),
    el("span", chatFlowWhen(step, chatFlow.date))));
  const actions = el("div", null, "chat-flow-actions");
  const memo = el("button", "訪問メモを開く", "text-button chat-flow-memo", {type: "button"});
  memo.title = `${step.name} の「訪問・業務」を開きます。${chatFlowWhen(step, chatFlow.date)}の訪問の行でメモを書けます`;
  memo.onclick = () => {chatFlow.back = ".chat-flow-memo"; setScreen("patients", {patient: step.patientId, tab: "visits"});};
  actions.append(memo);
  if (typeof notifEnabled === "function" && notifEnabled()) {
    const context = `${chatFlowWhen(step, chatFlow.date)}の訪問`;
    const message = el("button", "事業所内に連絡", "text-button chat-flow-message", {type: "button"});
    message.title = "事業所内の連絡です。MCSには送りません。";
    message.onclick = () => openQuickMessageDialog({patientId: step.patientId, patientName: step.name, contextNote: context});
    const task = el("button", "タスクを作る", "text-button chat-flow-task", {type: "button"});
    task.onclick = () => openVisitTaskDialog({patient_id: step.patientId, patient_name: step.name, visit_date: step.visitDate || chatFlow.date,
      start_time: step.time, kind: step.kind});
    actions.append(message, task);
  }
  bar.append(actions);
  const nextStep = chatFlow.steps[chatFlow.at + 1];
  const moves = el("div", null, "chat-flow-moves");
  if (nextStep) {
    const next = el("button", null, "button button-primary chat-flow-next", {type: "button"});
    next.append(el("span", "次の患者へ"), el("small", `${nextStep.name}（患者ID ${nextStep.patientId}）`));
    next.onclick = () => chatFlowGo(chatFlow.at + 1, {from: next});
    moves.append(next);
  } else moves.append(el("span", "選んだ患者はこれで最後です。", "chat-flow-last"));
  const schedule = el("button", "訪問の予定へ", "text-button chat-flow-schedule", {type: "button"});
  schedule.onclick = () => {chatFlow.back = ".chat-flow-schedule"; setScreen("visits", {date: chatFlow.date});};
  const stop = el("button", "訪問の流れを終える", "text-button chat-flow-end", {type: "button"});
  stop.onclick = () => endChatFlow();
  moves.append(schedule, stop);
  bar.append(moves);
  cs.el.querySelector(".chat-col-head").after(bar);
  // Coming back from the memo lands on the control the reader left from.
  if (chatFlow.back && hc.mode === "chats") {
    bar.querySelector(chatFlow.back)?.focus({preventScroll: true});
    chatFlow.back = null;
  }
}
// From the schedule, the rounds and the residents: open this ledger patient's chat. A patient
// without an allowed MCS link says why beside the button instead of opening anything.
function chatOpenButton(patientId, name) {
  const wrap = el("span", null, "chat-open-from");
  const button = el("button", null, "text-button chat-open-chat", {type: "button"});
  button.append(icon("chat"), el("span", "チャットを開く"));
  button.setAttribute("aria-label", `${ledgerIdentity(name, patientId)} のチャットを開く`);
  const note = el("small", null, "chat-open-note", {role: "status"});
  button.onclick = async () => {
    note.textContent = "";
    // Moving on while the link is read keeps the reader where they went.
    const mode = hc.mode, request = hc.linkRequest;
    try {
      const link = (await chatPeopleMap()).get(patientId) || {project: null, state: "missing"};
      const problem = chatFlowProblem({patientId, project: link.project, state: link.state});
      if (problem) {note.textContent = problem; return;}
      if (!button.isConnected || hc.mode !== mode || hc.linkRequest !== request) return;
      await setScreen("chats", {project: link.project});
    } catch {
      note.textContent = "連携を確かめられませんでした。もう一度押してください。";
    }
  };
  wrap.append(button, note);
  return wrap;
}

function updateChatMobileBar() {
  // On mobile the column head doubles as the switcher affordance; nothing else is needed.
  if (!mobileColumns()) closeChatSwitcher();
}

// ---------- heading ----------
function updateChatHeading() {
  if (hc.mode !== "chats") return;
  const count = chatWorkspace.columns.length - 1;
  shell.heading("チャット", count ? `新しい順 · すべての患者と ${count}人の列` : "新しい順 · 範囲内のすべての患者");
}

// The invite at the deck's end: the empty width is where patient columns open.
function chatDeckInvite(deck) {
  const invite = el("div", null, "chat-invite");
  const text = el("p", "「一覧」ボタンか、投稿の患者帯を押すと、その患者の列がここに並びます。");
  const open = el("button", "一覧を開く", "text-button", {type: "button"});
  open.prepend(icon("patients"));
  open.onclick = () => {
    shell.openList(true);
    $("patient-search")?.focus({preventScroll: true});
  };
  invite.append(text, open);
  deck.append(invite);
}

// ---------- screen ----------
async function showChats(options = {}) {
  ++state.contextRequest; abortRead("context"); clearTimeline();
  $("patient-context").replaceChildren(); $("panel-view").replaceChildren();
  $("panel-view").hidden = true; $("timeline").hidden = false; $("timeline-status").hidden = true;
  $("timeline-tools").hidden = true;
  state.project = null;
  // A hash restore names its columns exactly; in-app navigation keeps the session's deck.
  const restored = options.cols ? options.cols.map(project => chatKey(project)) : null;
  const keys = restored ?? [...chatWorkspace.columns];
  if (!keys.includes("feed")) keys.unshift("feed");
  const capped = chatCapColumns(keys);
  chatWorkspace.columns = capped.keys;
  state.chatCols = chatColsOrder();
  if (!chatWorkspace.columns.includes(chatWorkspace.activeKey)) chatWorkspace.activeKey = "feed";
  const deck = $("timeline");
  const deckLeft = chatWorkspace.deckLeft;  // emptying the deck reports a scroll to 0
  deck.replaceChildren();
  // Unmount column elements without discarding their state: items, the reading anchor and
  // expansions are reapplied as each column remounts. Visibility is re-learned per mount.
  chatUnwatchAll();
  for (const cs of chatColumnState.values()) {cs.el = null; cs.postsEl = null; cs.headEls = null; cs.near = false; cs.inView = false;}
  // A scope, operator or generation change since the deck was last shown forgets what it
  // must before anything remounts; columns the scope excludes then close.
  chatCheckEpoch();
  if (capped.omitted) {
    chatWorkspace.notice = `患者の列は${CHAT_PATIENT_COLUMN_LIMIT}人までです。リンクの${capped.omitted}件は開きませんでした。`;
    chatWorkspace.feedCollapsed = false;
  }
  const sig = chatScopeSig();
  for (const key of [...chatWorkspace.columns]) {
    const cs = chatColumn(key);
    if (!cs.feed && cs.project != null && !scopeAllowsProject(cs.project)) {
      chatWorkspace.columns.splice(chatWorkspace.columns.indexOf(key), 1);
      chatCancelRead(cs);
      chatStopVisitChanges(cs);
      chatDropSavedFor(cs);
      chatColumnState.delete(key);
      if (chatWorkspace.activeKey === key) chatWorkspace.activeKey = "feed";
      continue;
    }
    // A read still out under the previous scope is cancelled; the column reads again once mounted.
    if (cs.loading && cs.readScope && cs.readScope !== sig) chatCancelRead(cs);
    if (cs.loaded && cs.scopeSig && cs.scopeSig !== sig) chatResetWindow(cs);
  }
  // The initial selection: an allowed explicit patient link, else the session's selection
  // while it is still open, else the feed.
  // An explicit patient (a link, the schedule's 「チャットを開く」) opens its column when needed.
  if (options.project != null && scopeAllowsProject(options.project)) {
    const key = chatKey(options.project);
    if (!chatWorkspace.columns.includes(key) && chatPatientColumnCount() < CHAT_PATIENT_COLUMN_LIMIT) chatWorkspace.columns.push(key);
    if (chatWorkspace.columns.includes(key)) chatWorkspace.activeKey = key;
    else {
      chatWorkspace.notice = `患者の列は${CHAT_PATIENT_COLUMN_LIMIT}人までです。不要な列を閉じてから開いてください。`;
      chatWorkspace.feedCollapsed = false;
    }
  }
  // The hash names the columns that are open now: after the scope closed some, before any mounts.
  state.chatCols = chatColsOrder();
  updateChatHeading();
  writeScreenHash({cols: state.chatCols.length ? state.chatCols.join(",") : null, project: null});
  for (const key of chatWorkspace.columns) mountChatColumn(deck, chatColumn(key));
  chatDeckInvite(deck);
  syncChatRows();
  syncChatMobileVisibility();
  for (const key of chatWorkspace.columns) {
    const cs = chatColumn(key);
    if (cs.loaded && cs.postsEl) renderChatPosts(cs);
  }
  // The deck's horizontal position comes back with it.
  if (!deck.chatScrollWatch) {
    deck.chatScrollWatch = true;
    deck.addEventListener("scroll", () => {if (hc.mode === "chats") chatWorkspace.deckLeft = deck.scrollLeft;}, {passive: true});
  }
  deck.scrollLeft = chatWorkspace.deckLeft = deckLeft;
  setActiveChatColumn(chatWorkspace.activeKey);
  syncChatArrangement();
  syncChatOpenList();
  syncChatFlowBars();
}

// Crossing the phone breakpoint changes which columns are shown, so it changes what reads.
chatMobile?.addEventListener?.("change", () => {
  if (hc.mode !== "chats") return;
  syncChatMobileVisibility();
  chatDropHiddenReads();
  for (const key of chatWorkspace.columns) chatEnsureRead(chatColumn(key));
});

hcScreens.register("chats", {
  label: "チャット",
  order: 10,
  show: options => showChats(options),
  available: () => true,
  listKind: "mcs",
});
