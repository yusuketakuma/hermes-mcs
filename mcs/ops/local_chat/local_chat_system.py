"""事業所画面のシステム状態を、患者名を含まない件数と運用記録で返す。"""
import sqlite3
import time

import operational_status
from mcs_view import View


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
    except (OSError, sqlite3.Error, ValueError):
        handler._error(503, "snapshot_unavailable")
        return
    finally:
        if view is not None:
            view.close()
    handler._json(200, answer)
