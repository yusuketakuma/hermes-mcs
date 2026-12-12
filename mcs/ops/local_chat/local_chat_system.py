"""事業所画面のシステム状態を、患者名を含まない件数と運用記録で返す。ファイル実体の欠けも件数だけで示す。"""
import sqlite3
import time

import operational_status
from mcs_view import View


def _homecare_files(handler):
    """Content-check counts and the last file-backup day; patients are never named, only counted."""
    import glob
    import os
    import re

    import homecare_files
    import homecare_store
    import local_backup

    path = getattr(handler.server, "homecare", None) or local_backup.HOMECARE_DB
    if not os.path.exists(path):
        return {"available": False}
    try:
        db = homecare_store.connect_readonly(path)
        try:
            counts = homecare_files.check(db, homecare_files.root_for(db))
        finally:
            db.close()
    except (OSError, sqlite3.Error, ValueError):
        return {"available": False}
    days = sorted(re.sub(r"^homecare-(\d{8})\.db$", r"\1", os.path.basename(each))
                  for each in glob.glob(os.path.join(local_backup.FILES_BACKUP_DIR, "*.files")))
    last = None
    daily = sorted(glob.glob(os.path.join(local_backup.BACKUP_DIR, "homecare-2*.db")))
    if daily:
        match = re.search(r"homecare-(\d{8})\.db$", daily[-1])
        if match:
            last = match.group(1)
    return {"available": True, **counts, "last_backup": last, "days_with_content": len(days)}


def status(handler, query):
    if handler.server.tailnet_host and handler.user is None:
        handler._send(403)
        return
    if query:
        handler._error(400, "bad_request")
        return
    view = None
    try:
        view = View(handler.server.snapshot)
        row = view.db.execute(
            """SELECT count(*) AS total,
                      count(CASE WHEN COALESCE(fetch_state,'')!='complete' THEN 1 END) AS not_complete
               FROM patients WHERE COALESCE(is_archived,0)=0""").fetchone()
        answer = {"snapshot": view.meta,
                  "patients": {"total": row["total"], "not_complete": row["not_complete"]},
                  "operation": {"status": "unavailable", "lines": ["運用記録: 読取不能"]}}
        if handler.server.access_log_dir is not None:
            try:
                report = operational_status.stored_status(
                    handler.server.access_log_dir.parent, {}, now=time.time())
                lines = list(dict.fromkeys(operational_status.status_lines(report)))
                answer["operation"] = {**report, "lines": lines}
            except (OSError, ValueError):
                pass
        answer["homecare_files"] = _homecare_files(handler)
    except (OSError, sqlite3.Error, ValueError):
        handler._error(503, "snapshot_unavailable")
        return
    finally:
        if view is not None:
            view.close()
    handler._json(200, answer)
