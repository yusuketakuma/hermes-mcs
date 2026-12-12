"""患者ファイルの上げる・返す経路: 常駐モードの認証済み職員だけ。通常起動では経路そのものがない。"""
import sqlite3
from urllib.parse import parse_qs

import homecare_api
import homecare_files
import homecare_store

# Upload bodies may carry a photo; the JSON ceiling of every other write stays as it is.
MAX_UPLOAD = homecare_files.MAX_SIZE


def upload(handler, query):
    """Store one binary body as a patient file; metadata comes in the query string, never in the body."""
    server = handler.server
    if not server.tailnet_host:
        handler._send(404)
        return
    # application/octet-stream is not a CORS-safelisted type either, so the header check of the JSON
    # writes holds here the same way: a cross-site page cannot send either without a preflight.
    import hmac
    csrf_ok = handler.headers.get("Content-Type") == "application/octet-stream" and hmac.compare_digest(
        handler.headers.get("X-MCS-CSRF", "").encode(), server.csrf.encode())
    if handler.user is None or not csrf_ok:
        handler._send(403)
        return
    length = handler.headers.get("Content-Length", "")
    if not length.isdigit():
        handler._send(411)
        return
    if int(length) == 0:
        handler._error(400, "bad_request")
        return
    if int(length) > MAX_UPLOAD:
        handler._send(413)
        return
    try:
        params = parse_qs(query, keep_blank_values=True, max_num_fields=5)
    except ValueError:  # more fields than the four this route reads
        handler._error(400, "bad_request")
        return
    values = {}
    for key in ("patient", "kind", "title", "taken_on"):
        found = params.get(key, [""])
        if len(found) != 1:
            handler._error(400, "bad_request")
            return
        values[{"patient": "patient_id"}.get(key, key)] = found[0]
    try:
        values["patient_id"] = int(values["patient_id"] or "0")
    except ValueError:
        values["patient_id"] = 0
    content = handler.rfile.read(int(length))
    db = homecare_store.connect(server.homecare, server.homecare_registry.modules)
    try:
        try:
            written = homecare_files.add(db, values, content, actor=handler.user["staff_id"])
        except homecare_store.Conflict as exc:
            handler._json(409, homecare_api.error_body(exc))
            return
        except ValueError as exc:
            handler._json(400, homecare_api.error_body(exc))
            return
    except (OSError, sqlite3.Error):
        handler._error(503, "storage_unavailable")
        return
    finally:
        db.close()
    handler._json(200, {"ok": True, "record": written})
