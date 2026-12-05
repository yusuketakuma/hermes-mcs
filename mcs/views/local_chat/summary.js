"use strict";
// まとめ配信: the stored periodic summaries, newest first, with the posts of the patients in this staff member's scope. Needs app.js and homecare.js.
function summaryLine(entry, unsummarized) {
  const item = el("li");
  const who = el("button", entry.name || `患者 ${entry.project_id}`, "text-button"); who.type = "button";
  who.title = "この患者の投稿を開く"; who.onclick = () => openMcs(entry.project_id).catch(fail);
  item.append(who, `（${postTime(entry.posted_at)}）`);
  if (!unsummarized) item.append(`— ${entry.summary || "要約なし（本文を確認してください）"}`);
  return item;
}
function summaryCard(record) {
  const slot = Date.parse(record.slot) / 1000;
  const nodes = [el("p", (record.total ? `新しい投稿は${record.total}件。` : "新しい投稿はありません。")
    + `（${postTime(record.since)}〜${postTime(record.until)}に届いた投稿）`, "summary-lead")];
  for (const section of record.sections) {
    nodes.push(el("h4", `${section.title}（${section.entries.length}件）`));
    const list = el("ul", null, "summary-entries");
    list.append(...section.entries.map(entry => summaryLine(entry, section.key === "unsummarized")));
    nodes.push(list);
  }
  const notes = [
    record.outside_scope && `閲覧範囲外の患者の投稿が${record.outside_scope}件あります（ここには表示していません）。`,
    record.other && `薬局に関係しない投稿は${record.other}件でした。`,
    record.attachment_only && `添付だけの投稿は${record.attachment_only}件ありました（添付の中身は読んでいません）。`,
    record.unfetched && `本文をまだ取得できていない投稿が${record.unfetched}件あります（内容は確認できていません）。`,
    record.skipped && `前回のまとめから24時間以上あいたため、それより前の${record.skipped}件は対象にしていません。`,
    record.upcoming && `${fmt(record.until, {hour: "2-digit", minute: "2-digit"})}以降の投稿は、次回（${postTime(Date.parse(record.upcoming) / 1000)}）のまとめで確認します。`,
  ].filter(Boolean);
  nodes.push(...notes.map(text => el("p", text, "hc-quiet")));
  return card(`${postTime(slot)}のまとめ`, nodes, {wide: true});
}
async function showSummaries() {
  const current = hcScreen(); markPatient(null);
  shell.heading("まとめ配信", "決めた時刻ごとに、前回のまとめ以降の新着をまとめています");
  const list = el("div", null, "summary-list");
  const more = el("button", "以前のまとめを表示", "load-more"); more.type = "button"; more.hidden = true;
  const status = el("p", "読込中…", "empty");
  hcMain(status, list, more);
  let cursor = null;
  async function load() {
    more.disabled = true;
    let data;
    try {data = await api("summaries", {cursor});} catch (error) {
      if (!current()) return;
      status.hidden = false; status.textContent = "まとめを読み込めませんでした。「更新」で読み直してください。"; fail(error);
      return;
    }
    if (!current()) return;
    list.append(...data.items.map(summaryCard));
    cursor = data.next_cursor;
    more.hidden = !cursor; more.disabled = false;
    status.hidden = list.childElementCount > 0;
    status.textContent = "まだまとめはありません。設定した時刻になると、ここに表示します。";
  }
  more.onclick = load;
  await load();
}
hcScreens.register("summary", {label: "まとめ配信", order: 45, show: () => showSummaries(), available: () => Boolean(hc.summary), listKind: "none"});
