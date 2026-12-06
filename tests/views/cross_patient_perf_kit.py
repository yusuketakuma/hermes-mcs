"""Synthetic cross-patient case generation and read measurement helpers.

The generated rows are fully synthetic.  They are shaped like the ledger
tables used by local-chat reads, but they are not copied from any real MCS
room, patient, staff member, facility, or post.
"""
import json
import random
import time

import ledger
import patient_list_stats


BASE_TS = 1_780_000_000


def build_cross_patient_snapshot(root, *, patients, seed=20261202, facilities=4,
                                 min_posts=50, max_posts=500):
    """Build and publish a deterministic synthetic snapshot for ``patients`` rooms."""
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"cross-patient-{patients}.db"
    store = ledger.Ledger(str(path))
    rng = random.Random(seed + patients)
    try:
        with store.db:
            store.db.executemany(
                "INSERT INTO patients(project_id,project_type,patient_name,disease,station_name,"
                "fetch_state,last_complete_fetch,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [(pid, "medical", f"合成 患者{pid:04d}", f"合成疾患{pid % 17}",
                  f"合成施設{1 + pid % facilities}", "incomplete", BASE_TS, BASE_TS)
                 for pid in range(1, patients + 1)])

            message_rows, attachment_rows, request_rows, signal_rows = [], [], [], []
            message_stats = {}
            mid = 1
            for pid in range(1, patients + 1):
                count = rng.randint(min_posts, max_posts)
                root_mid = mid
                for seq in range(count):
                    parent = root_mid if seq and rng.random() < 0.35 else None
                    ts = BASE_TS + pid * 1000 + seq * 10
                    body = f"合成投稿{pid}-{seq}。体温と服薬の記録。"
                    message_rows.append(
                        (mid, pid, parent, 1000 + seq % 9, f"合成職員{seq % 9}", "staff",
                         "看護師" if seq % 3 else "薬剤師", "合成事業所", None, ts, 0,
                         body, body, "full", f"{mid:064x}", max(0, count // 10) if parent is None else 0,
                         float(ts), float(ts)))
                    stats = message_stats.setdefault(pid, {"message_count": 0, "latest_at": 0})
                    stats["message_count"] += 1
                    stats["latest_at"] = ts
                    if seq % 20 == 4:
                        request_rows.append(
                            (pid, mid, f"{mid:064x}", f"合成依頼{mid}", None, None, "open", 1,
                             float(ts), float(ts)))
                    if seq % 25 == 7:
                        attachment_rows.append(
                            (mid, f"file-{mid}", f"合成資料{mid}.pdf", None, None, 1200,
                             f"{mid:064x}", "done", float(ts), float(ts)))
                    mid += 1
                if pid % 12 == 0:
                    sig = {"project_id": pid, "state": "open", "type": "request_aging",
                           "detected_at": float(BASE_TS), "evidence": {"message_id": root_mid},
                           "context": {}, "note": "合成シグナル"}
                    signal_rows.append(
                        ("signal_v1", pid, root_mid, json.dumps(sig, ensure_ascii=False), "mcs_signals",
                         json.dumps({"key": f"synthetic-{pid}", "type": "request_aging"}), float(BASE_TS)))

            store.db.executemany(
                "INSERT INTO messages(message_id,project_id,parent_id,sender_id,sender_name,sender_type,"
                "profession,organization,posted_at,posted_at_ts,is_unread,body_html,body_text,body_state,"
                "content_hash,reply_count,first_seen,updated_seen) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                message_rows)
            store.db.executemany(
                "INSERT INTO attachments(message_id,file_id,name,url,local_path,bytes,sha256,state,"
                "downloaded_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)", attachment_rows)
            store.db.executemany(
                "INSERT INTO requests(project_id,source_message_id,source_hash,title,assignee,due_date,"
                "status,revision,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)", request_rows)
            store.db.executemany(
                "INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at) "
                "VALUES(?,?,?,?,?,?,?)", signal_rows)
            # The publish step copies only already-derived list stats. Give the
            # synthetic case the same proof-bearing rollup rows a real derive pass writes.
            valid_until = time.time() + 3600
            request_counts = {}
            for pid, *_ in request_rows:
                request_counts[pid] = request_counts.get(pid, 0) + 1
            for pid in range(1, patients + 1):
                meta = {"inference_engine_version": "1.0", "valid_until": valid_until}
                cursor = store.db.execute(
                    "INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at) "
                    "VALUES('patient_rollup',?,NULL,?,?,?,?)",
                    (pid, "{}", "synthetic", json.dumps(meta, sort_keys=True), float(BASE_TS)))
                patient_list_stats.write_reply_stats_tx(
                    store.db, pid, rollup_artifact_id=cursor.lastrowid, cfg={},
                    counts={"message_count": message_stats[pid]["message_count"],
                            "latest_at": message_stats[pid]["latest_at"],
                            "requests": request_counts.get(pid, 0),
                            "not_found": 0,
                            "unknown": 0})
        return ledger.publish_snapshot(str(path), str(root / "snapshots"))
    finally:
        store.close()


def measure_read(db, read):
    """Run ``read`` and return ``(value, measurements)``.

    ``sqlite_steps`` is SQLite VM work observed through the progress handler.
    It is the stable row-work proxy available in the standard library; it is
    not wall-clock time and not a byte count.
    """
    queries, steps = [], []

    def progress():
        steps.append(1)
        return 0

    db.set_trace_callback(queries.append)
    db.set_progress_handler(progress, 100)
    started = time.perf_counter()
    try:
        value = read()
    finally:
        elapsed = time.perf_counter() - started
        db.set_trace_callback(None)
        db.set_progress_handler(None, 0)
    return value, {"elapsed_s": elapsed, "query_count": len(queries),
                   "sqlite_steps": len(steps) * 100}
