"""Resident-screen human-approval operations: preview, confirm, receipt lookup and the requests read.

Synthetic only — a real ledger and its published snapshot, never any live data."""
from email.message import Message
from io import BytesIO
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

import ledger
import local_chat_homecare as hc
import mcs_local_chat as chat
import stamp_contract
import mcs_util
import request_build

TAILNET = "synthetic-mac.example-tail.ts.net"
IDENT = chat.IDENTITY
HASH1 = "ab" * 32
HASH2 = "cd" * 32


@pytest.fixture
def env(tmp_path):
    import homecare_store
    import homecare_catalog
    root = tmp_path
    live = root / "data" / "ledger.db"
    live.parent.mkdir()
    store = ledger.Ledger(str(live))
    with store.db:
        store.db.execute("INSERT INTO patients(project_id,patient_name,fetch_state) VALUES(1,'合成 花子','incomplete')")
        store.db.execute("INSERT INTO messages(message_id,project_id,sender_id,sender_name,posted_at_ts,"
                         "body_text,body_state,content_hash,first_seen) VALUES(100,1,7,'合成 看護師',1000,'合成記録','full',?,1000)",
                         (HASH1,))
        store.db.execute("INSERT INTO requests(project_id,source_message_id,source_hash,title,status,revision,"
                         "created_at,updated_at) VALUES(1,100,?,'合成の依頼','open',1,1000,1000)", (HASH1,))
        store.db.execute("INSERT INTO followup_items(item_id,source_key,kind,project_id,message_id,priority,"
                         "first_seen_at,last_seen_at,opened_at) VALUES(?,?,?,?,?,?,?,?,?)",
                         ("a" * 32, "own:100", "mention", 1, 100, 20, 1000, 1000, 1000))
    snapdir = root / "data" / "snapshots"
    snapshot = ledger.publish_snapshot(str(live), str(snapdir))
    store.close()
    inbox = root / "data" / "cmd"
    inbox.mkdir()
    cmd_int = root / "data" / "cmd_int"
    cmd_int.mkdir()
    homecare = root / "homecare.db"
    registry = homecare_catalog.registry(("pharmacy",))
    homecare_store.connect(homecare, registry.modules).close()
    server = SimpleNamespace(server_port=8765, token="cap", csrf="synthetic-csrf", snapshot=snapshot,
                             allowed=None, homecare=homecare, homecare_registry=registry, route_settings=None,
                             tailnet_host=TAILNET, cmd_int=cmd_int, access_log_dir=root / "data",
                             command_inbox=inbox, live_ledger=live, denials=chat.DenialRecords())
    import homecare_sessions
    db = homecare_store.connect(homecare, registry.modules)
    token = homecare_sessions.issue_enrollment(db, first_admin=True)
    session, staff = homecare_sessions.redeem(db, token, "nurse@example.invalid", registry=registry, name="合成 薬剤師")
    db.close()
    return SimpleNamespace(server=server, cookie=session, staff=staff, inbox=inbox, cmd_int=cmd_int, live=live, snapshot=snapshot)


def call(server, method, path, body=None, cookie=None, login="nurse@example.invalid", capability=False):
    obj = chat.ChatHandler.__new__(chat.ChatHandler)
    obj.server, obj.path, obj.headers, obj.serve_peer = server, path, Message(), True
    data = b"" if body is None else json.dumps(body).encode()
    host = "127.0.0.1:8765" if capability else TAILNET
    rows = [("Host", host), ("Origin", f"http://{host}" if capability else "https://" + TAILNET),
            ("Sec-Fetch-Site", "same-origin"),
            ("Content-Type", "application/json"), ("Content-Length", str(len(data))), ("X-MCS-CSRF", "synthetic-csrf")]
    if cookie is not None:
        rows.append(("Cookie", f"{hc.SESSION_COOKIE}={cookie}"))
    for name, value in rows + ([(IDENT, login)] if login else []):
        obj.headers[name] = value
    obj.rfile = BytesIO(data)
    results = []
    obj._send = lambda *args: results.append(args)
    obj.wfile = BytesIO()
    obj.send_response = lambda status: results.append((status,))
    obj.send_header = lambda *a: None
    obj.end_headers = lambda: None
    obj.do_POST() if method == "POST" else obj.do_GET()
    if results and len(results[0]) == 1:
        return results[0][0], obj.wfile.getvalue() or b"{}"
    return results[0][0], (results[0][1:] or (b"{}",))[0]


CREATE = {"action": "create", "project_id": 1, "source_message_id": 100,
          "title": "合成タイトル", "reason": "合成の理由"}


def preview(env, body=CREATE, **kw):
    kw.setdefault("cookie", env.cookie)
    return call(env.server, "POST", "/api/ops/request.preview", body, **kw)


def test_session_carries_the_canonical_vocabulary(env):
    status, raw = call(env.server, "GET", "/api/session", cookie=env.cookie)
    answer = json.loads(raw)
    assert status == 200
    vocabulary = answer["vocabulary"]
    assert vocabulary["followup_states"] == {
        "unseen": "未確認", "acknowledged": "確認済み", "assigned": "担当あり",
        "digest": "まとめへ", "external_done": "MCSの外で対応済み"}
    assert vocabulary["acquisition_states"] == {
        "not_fetched": "未取得", "fetch_failed": "取得失敗", "pending": "判定中"}
    assert vocabulary["request_statuses"]["open"] == "受け入れ待ち"


def test_preview_builds_only_server_side_payload(env):
    status, raw = preview(env)
    answer = json.loads(raw)
    assert status == 200 and answer["phase"] == "preview"
    payload = answer["payload"]
    assert payload["actor"] == f"homecare:{env.staff['staff_id']}"
    assert payload["cmd"] == "request.create" and payload["human_confirmed"] is True
    assert payload["source_hash"] == HASH1  # derived from the snapshot, never from input
    assert answer["payload_hash"] == mcs_util.payload_hash(payload)
    assert mcs_util.valid_uuid(payload["command_id"])


def test_preview_refuses_browser_supplied_actor_and_bad_input(env):
    status, raw = preview(env, {**CREATE, "actor": "homecare:1"})
    assert status == 400 and json.loads(raw)["error"] == "bad_request"
    assert preview(env, {**CREATE, "command_id": "x"})[0] == 400
    missing_reason = {k: v for k, v in CREATE.items() if k != "reason"}
    assert json.loads(preview(env, missing_reason)[1])["error"] == "reason_required"
    assert json.loads(preview(env, {**CREATE, "source_message_id": 999})[1])["error"] == "source_missing"
    assert json.loads(preview(env, {**CREATE, "source_message_id": -1})[1])["error"] == "bad_source_message_id"
    assert json.loads(preview(env, {**CREATE, "unknown": 1})[1])["error"] == "bad_request"


def test_preview_update_checks_revision_and_source(env):
    body = {"action": "update", "project_id": 1, "request_id": 1, "patch": {"status": "done"},
            "expected_revision": 1, "expected_source_hash": HASH1, "reason": "完了したため"}
    status, raw = preview(env, body)
    assert status == 200
    payload = json.loads(raw)["payload"]
    assert payload["cmd"] == "request.update" and payload["expected_revision"] == 1
    stale = json.loads(preview(env, {**body, "expected_revision": 2})[1])
    assert stale["error"] == "revision_conflict"
    changed = json.loads(preview(env, {**body, "expected_source_hash": HASH2})[1])
    assert changed["error"] == "source_changed"
    assert json.loads(preview(env, {**body, "request_id": 999})[1])["error"] == "request_not_found"


def test_confirm_enqueues_with_access_log_and_receipt_is_not_success(env):
    _status, raw = preview(env)
    answer = json.loads(raw)
    status, raw2 = call(env.server, "POST", "/api/ops/request.confirm",
                        {"payload": answer["payload"], "payload_hash": answer["payload_hash"]}, cookie=env.cookie)
    outcome = json.loads(raw2)
    assert status == 200 and outcome["receipt"]["outcome"] == "queued"
    queued = list(env.inbox.glob("*.json"))
    assert len(queued) == 1
    published = json.loads(queued[0].read_text())
    assert published["command_id"] == answer["payload"]["command_id"]
    # the submission is in the access log with kind and project only — never the title or reason
    import access_log
    entries = [entry for entry in access_log.read(env.server.access_log_dir) if entry.get("op") == "command"]
    assert len(entries) == 1 and entries[0]["kind"] == "request.create" and entries[0]["outcome"] == "submit"
    assert "合成タイトル" not in json.dumps(entries, ensure_ascii=False)
    # queued is never displayed as a completed result: the live ledger has no row yet
    result = request_build.lookup_command_receipt(
        env.live, answer["payload"]["command_id"], answer["payload_hash"])
    assert result["outcome"] == "not_processed"


def test_confirm_rejects_tampering(env):
    _status, raw = preview(env)
    answer = json.loads(raw)
    payload = answer["payload"]
    def confirm(body):
        return call(env.server, "POST", "/api/ops/request.confirm", body, cookie=env.cookie)
    assert json.loads(confirm({"payload": payload, "payload_hash": HASH2})[1])["error"] == "payload_hash_mismatch"
    evil = {**payload, "actor": "homecare:999"}
    assert json.loads(confirm({"payload": evil, "payload_hash": mcs_util.payload_hash(evil)})[1])["error"] == "actor_mismatch"
    assert json.loads(confirm({"payload": payload})[1])["error"] == "bad_confirmation"
    broken = {**payload, "title": ""}
    assert json.loads(confirm({"payload": broken, "payload_hash": mcs_util.payload_hash(broken)})[1])["error"] == "invalid_command"
    assert not list(env.inbox.glob("*.json"))


def test_confirm_detects_snapshot_state_change(env, tmp_path):
    _status, raw = preview(env, {"action": "update", "project_id": 1, "request_id": 1,
                                 "patch": {"status": "done"}, "reason": "完了したため"})
    answer = json.loads(raw)
    # someone else updates the request before confirm: revision moves, republish the snapshot
    store = ledger.Ledger(str(env.live))
    with store.db:
        store.db.execute("UPDATE requests SET revision=2 WHERE request_id=1")
    snapshot = ledger.publish_snapshot(str(env.live), str(tmp_path / "data" / "snapshots"))
    store.close()
    env.server.snapshot = snapshot
    status, raw2 = call(env.server, "POST", "/api/ops/request.confirm",
                        {"payload": answer["payload"], "payload_hash": answer["payload_hash"]}, cookie=env.cookie)
    assert status == 409 and json.loads(raw2)["error"] == "snapshot_changed"
    assert not list(env.inbox.glob("*.json"))


def test_operations_api_is_resident_and_session_only(env):
    env.server.tailnet_host = None
    # normal launch: the operations API does not exist at all
    assert call(env.server, "POST", "/cap/api/ops/request.preview", CREATE, cookie=env.cookie, capability=True)[0] == 404
    env.server.tailnet_host = TAILNET
    assert preview(env, cookie=None)[0] == 403  # no session: never the operations API
    env.server.command_inbox = None
    assert preview(env)[0] == 403


def test_receipt_lookup_matches_command_and_payload(env):
    command_id = "12345678-1234-4234-8234-123456789abc"
    digest = "ef" * 32
    db = sqlite3.connect(env.live)
    db.execute("INSERT INTO command_receipts VALUES(?,?,NULL,NULL,'applied',?,?)",
               (command_id, digest, json.dumps({"outcome": "applied"}), time.time()))
    db.commit()
    db.close()
    found = request_build.lookup_command_receipt(env.live, command_id, digest)
    assert found["outcome"] == "applied"
    conflict = request_build.lookup_command_receipt(env.live, command_id, "ab" * 32)
    assert conflict["outcome"] == "rejected" and conflict["error"] == "command_id_conflict"
    missing = request_build.lookup_command_receipt(env.live, "22345678-1234-4234-8234-123456789abc", digest)
    assert missing["outcome"] == "not_processed"
    unavailable = request_build.lookup_command_receipt(env.live.parent / "absent.db", command_id, digest)
    assert unavailable["outcome"] == "result_unavailable"
    corrupt = sqlite3.connect(env.live)
    corrupt.execute("INSERT INTO command_receipts VALUES(?,?,NULL,NULL,'applied','not json',?)",
                    ("32345678-1234-4234-8234-123456789abc", digest, time.time()))
    corrupt.commit()
    corrupt.close()
    bad = request_build.lookup_command_receipt(env.live, "32345678-1234-4234-8234-123456789abc", digest)
    assert bad["outcome"] == "unknown" and bad["error"] == "receipt_corrupt"


def test_receipt_endpoint_uses_only_the_live_ledger(env):
    command_id = "42345678-1234-4234-8234-123456789abc"
    digest = "ef" * 32
    db = sqlite3.connect(env.live)
    db.execute("INSERT INTO command_receipts VALUES(?,?,1,NULL,'rejected',?,?)",
               (command_id, digest, json.dumps({"outcome": "rejected", "error": "source_changed", "project_id": 1}),
                time.time()))
    db.commit()
    db.close()
    status, raw = call(env.server, "GET", f"/api/ops/receipt?command_id={command_id}&payload_hash={digest}",
                       cookie=env.cookie)
    answer = json.loads(raw)
    assert status == 200 and answer["receipt"]["outcome"] == "rejected"


def test_requests_read_lists_and_scopes(env):
    status, raw = call(env.server, "GET", "/api/requests?project=1&status=open", cookie=env.cookie)
    answer = json.loads(raw)
    assert status == 200
    rows = answer["items"]
    assert len(rows) == 1 and rows[0]["title"] == "合成の依頼" and rows[0]["source_state"] == "unchanged"
    env.server.allowed = {2}
    denied = json.loads(call(env.server, "GET", "/api/requests?project=1", cookie=env.cookie)[1])
    assert denied["error"] == "project_not_allowed"
    env.server.allowed = None
    env.server.tailnet_host = None
    assert call(env.server, "GET", "/cap/api/requests?project=1", cookie=env.cookie, capability=True)[0] == 404


def test_receipt_query_is_audited_even_when_pending_and_fail_closed(env, tmp_path):
    _status, raw = preview(env)
    answer = json.loads(raw)
    status0, raw0 = call(env.server, "POST", "/api/ops/request.confirm",
                         {"payload": answer["payload"], "payload_hash": answer["payload_hash"]}, cookie=env.cookie)
    assert status0 == 200 and json.loads(raw0)["receipt"]["outcome"] == "queued"
    query = f"command_id={answer['payload']['command_id']}&payload_hash={answer['payload_hash']}"
    import access_log
    before = len(list(access_log.read(env.server.access_log_dir)))
    status, raw2 = call(env.server, "GET", f"/api/ops/receipt?{query}", cookie=env.cookie)
    assert status == 200 and json.loads(raw2)["receipt"]["outcome"] == "not_processed"
    # even a pending answer is a logged view: the compliance contract covers every result query
    entries = [entry for entry in access_log.read(env.server.access_log_dir)
               if entry.get("op") == "view" and entry.get("kind") == "ops_receipt"]
    assert len(entries) == 1 and len(list(access_log.read(env.server.access_log_dir))) == before + 1
    # when the log cannot be written the answer is refused instead of returned unaudited
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory")
    env.server.access_log_dir = blocker
    status, _raw3 = call(env.server, "GET", f"/api/ops/receipt?{query}", cookie=env.cookie)
    assert status == 503


def test_preview_is_a_logged_view_and_refused_when_the_log_cannot_be_written(env, tmp_path):
    import access_log
    assert preview(env)[0] == 200
    entries = [entry for entry in access_log.read(env.server.access_log_dir)
               if entry.get("op") == "view" and entry.get("kind") == "request_preview"]
    assert len(entries) == 1 and entries[0]["project_id"] == 1 and entries[0]["outcome"] == "ok"
    # a refused input reads nothing and leaves no view behind
    assert preview(env, {**CREATE, "source_message_id": 999})[0] == 400
    assert len([entry for entry in access_log.read(env.server.access_log_dir)
                if entry.get("kind") == "request_preview"]) == 1
    # the preview answers from the room's records, so it is refused like any other read once the log cannot be written
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory")
    env.server.access_log_dir = blocker
    assert preview(env)[0] == 503


def test_refusals_are_logged_once_per_login_and_reason_in_a_window(env):
    import access_log
    for _attempt in range(5):
        assert preview(env, cookie=None)[0] == 403
    assert preview(env, cookie=None, login="other@example.invalid")[0] == 403
    denied = [(entry["actor"], entry["kind"]) for entry in access_log.read(env.server.access_log_dir)
              if entry.get("op") == "denied"]
    assert denied == [("tailscale:nurse@example.invalid", "session_required"),
                      ("tailscale:other@example.invalid", "session_required")]
    records = chat.DenialRecords()
    assert records.due("a", "session_required", now=0.0) and not records.due("a", "session_required", now=59.0)
    assert records.due("a", "enrollment_failed", now=59.0) and records.due("a", "session_required", now=60.0)
    # a refusal whose record could not be written is not counted: the next one is recorded once the log is back
    records.forget("a", "enrollment_failed")
    assert records.due("a", "enrollment_failed", now=59.5)
    log_dir, blocker = env.server.access_log_dir, env.server.access_log_dir / "blocked"
    blocker.write_text("not a directory")
    env.server.access_log_dir = blocker
    assert preview(env, cookie=None, login="late@example.invalid")[0] == 403
    env.server.access_log_dir = log_dir
    assert preview(env, cookie=None, login="late@example.invalid")[0] == 403
    assert ("tailscale:late@example.invalid", "session_required") in [
        (entry["actor"], entry["kind"]) for entry in access_log.read(log_dir) if entry.get("op") == "denied"]
    # more refused logins in one window than the table holds: nothing grows, and the next window records again
    flood = chat.DenialRecords()
    assert all(flood.due(f"login-{index}", "session_required", now=0.0) for index in range(chat.DENIED_RECORD_KEYS))
    assert not flood.due("one-more", "session_required", now=1.0)
    assert flood.due("one-more", "session_required", now=61.0)


def test_an_id_beyond_the_integer_range_is_a_bad_request(env):
    huge = 10 ** 30
    for path in (f"/api/messages?project={huge}", f"/api/hc/patient?patient_id={huge}"):
        status, raw = call(env.server, "GET", path, cookie=env.cookie)
        assert (status, json.loads(raw)) == (400, {"error": "bad_request"}), path


def test_stamp_kinds_match_the_stamp_contract():
    """ops.js matches one's own stamp by its emoji, so its copy of STAMP_TYPES must stay identical."""
    ops = (chat.ASSETS / "ops.js").read_text()
    expected = "{" + ", ".join(f'{kind}: ["{label}", "{emoji}"]' for kind, (label, emoji) in
                              stamp_contract.STAMP_TYPES.items()) + "}"
    assert f"const stampKinds = {expected};" in ops


def _stored_receipt(env, command_id, receipt):
    digest = "ef" * 32
    db = sqlite3.connect(env.live)
    db.execute("INSERT INTO command_receipts VALUES(?,?,?,NULL,?,?,?)",
               (command_id, digest, receipt.get("project_id"), receipt["outcome"], json.dumps(receipt), time.time()))
    db.commit()
    db.close()
    return f"/api/ops/receipt?command_id={command_id}&payload_hash={digest}"


def test_receipt_answer_is_scoped_to_its_project_and_logged_with_it(env):
    import access_log
    path = _stored_receipt(env, "52345678-1234-4234-8234-123456789abc", {
        "outcome": "applied", "error": None, "project_id": 1, "request_id": 1, "revision": 2,
        "reason": "合成の理由", "before": {"title": "合成の件名"}, "after": {"title": "合成の件名2"}})
    status, raw = call(env.server, "GET", path, cookie=env.cookie)
    assert status == 200
    assert json.loads(raw)["receipt"] == {"outcome": "applied", "error": None, "request_id": 1, "revision": 2}
    entries = [entry for entry in access_log.read(env.server.access_log_dir) if entry.get("kind") == "ops_receipt"]
    assert [(entry["project_id"], entry["patients"]) for entry in entries] == [(1, [1])]
    env.server.allowed = {2}
    status, raw = call(env.server, "GET", path, cookie=env.cookie)
    assert status == 400 and json.loads(raw)["error"] == "project_not_allowed"


def test_receipt_endpoint_does_not_answer_project_less_operation_receipts(env):
    path = _stored_receipt(env, "62345678-1234-4234-8234-123456789abc", {
        "outcome": "applied", "error": None, "project_id": None, "backup": "/synthetic/backup/path"})
    status, raw = call(env.server, "GET", path, cookie=env.cookie)
    assert status == 400 and b"synthetic/backup" not in raw


@pytest.mark.parametrize("body", [
    {k: v for k, v in CREATE.items() if k != "title"},
    {"action": "update", "project_id": 1, "request_id": 1, "reason": "合成の理由"},
    {**CREATE, "project_id": 2**63},
    {**CREATE, "source_message_id": 2**63},
    {"action": "update", "project_id": 1, "request_id": 2**63, "patch": {"status": "done"}, "reason": "合成の理由"},
])
def test_preview_answers_malformed_input_with_a_fixed_400(env, body):
    status, raw = preview(env, body)
    assert status == 400 and json.loads(raw)["error"].isidentifier()


def test_nonfinite_json_numbers_are_refused_as_bad_request(env):
    _status, raw = preview(env)
    answer = json.loads(raw)
    status, raw = call(env.server, "POST", "/api/ops/request.confirm",
                       {"payload": {**answer["payload"], "due_date": float("nan")}, "payload_hash": answer["payload_hash"]},
                       cookie=env.cookie)
    assert status == 400 and json.loads(raw)["error"] == "bad_request"


def round_preview(env, body=None, **kw):
    kw.setdefault("cookie", env.cookie)
    return call(env.server, "POST", "/api/ops/round.preview",
                body or {"project_id": 1, "message_id": 100, "state": "confirmed"}, **kw)


def test_round_preview_and_confirm_enqueue_a_server_built_operation(env):
    status, raw = round_preview(env)
    answer = json.loads(raw)
    assert status == 200 and answer["operation"] == "round"
    payload = answer["payload"]
    assert payload["cmd"] == "ops.round_confirmation"
    assert payload["actor"] == f"homecare:{env.staff['staff_id']}"
    assert payload["source_hash"] == HASH1
    assert payload["reason"] == "巡回画面で「確認した」を選択"

    status, raw2 = call(env.server, "POST", "/api/ops/round.confirm",
                        {"payload": payload, "payload_hash": answer["payload_hash"]}, cookie=env.cookie)
    outcome = json.loads(raw2)
    assert status == 200 and outcome["receipt"]["outcome"] == "queued"
    queued = list(env.cmd_int.glob("*.json"))
    assert len(queued) == 1 and json.loads(queued[0].read_text())["command_id"] == payload["command_id"]
    assert not list(env.inbox.glob("*.json"))


def test_round_operations_reject_browser_actor_bad_state_and_missing_session(env):
    assert round_preview(env, {"project_id": 1, "message_id": 100, "state": "confirmed", "actor": "homecare:1"})[0] == 400
    assert json.loads(round_preview(env, {"project_id": 1, "message_id": 100, "state": "closed"})[1])["error"] == "bad_state"
    assert round_preview(env, cookie=None)[0] == 403
    env.server.tailnet_host = None
    assert call(env.server, "POST", "/cap/api/ops/round.preview", {"project_id": 1, "message_id": 100, "state": "confirmed"}, cookie=env.cookie, capability=True)[0] == 404


def test_round_batch_preview_builds_one_operation_with_per_post_command_ids(env):
    status, raw = round_preview(env, {"project_id": 1, "item_ids": ["a" * 32]})
    answer = json.loads(raw)
    assert status == 200
    payload = answer["payload"]
    assert payload["cmd"] == "ops.round_confirmation_batch"
    assert payload["entries"] == [{"message_id": 100, "source_hash": HASH1,
                                   "entry_command_id": payload["entries"][0]["entry_command_id"]}]
    assert payload["entries"][0]["entry_command_id"] != payload["command_id"]
    status, raw2 = call(env.server, "POST", "/api/ops/round.confirm",
                        {"payload": payload, "payload_hash": answer["payload_hash"]}, cookie=env.cookie)
    assert status == 200 and json.loads(raw2)["receipt"]["outcome"] == "queued"


def test_round_batch_preview_rejects_a_mention_with_attention_evidence(env, tmp_path):
    store = ledger.Ledger(str(env.live))
    with store.db:
        store.db.execute("INSERT INTO followup_items(item_id,source_key,kind,project_id,message_id,priority,"
                         "first_seen_at,last_seen_at,opened_at) VALUES(?,?,?,?,?,?,?,?,?)",
                         ("b" * 32, "urgent:100", "urgent", 1, 100, 3, 1000, 1000, 1000))
    store.close()
    env.server.snapshot = ledger.publish_snapshot(str(env.live), str(tmp_path / "data" / "snapshots"))
    status, raw = round_preview(env, {"project_id": 1, "item_ids": ["a" * 32]})
    assert status == 400 and json.loads(raw)["error"] == "batch_forbidden_kind"


def test_round_batch_preview_rejects_individual_attention_kinds(env, tmp_path):
    store = ledger.Ledger(str(env.live))
    with store.db:
        store.db.execute("UPDATE followup_items SET kind='urgent' WHERE item_id=?", ("a" * 32,))
    store.close()
    env.server.snapshot = ledger.publish_snapshot(str(env.live), str(tmp_path / "data" / "snapshots"))
    status, raw = round_preview(env, {"project_id": 1, "item_ids": ["a" * 32]})
    assert status == 400 and json.loads(raw)["error"] == "batch_forbidden_kind"
    assert not list(env.inbox.glob("*.json"))


def test_closing_preview_confirm_and_history_are_resident_operations(env):
    db = sqlite3.connect(env.live)
    db.execute("UPDATE messages SET first_seen=? WHERE message_id=100", (time.time(),))
    db.commit()
    db.close()
    status, raw = call(env.server, "POST", "/api/ops/closing.preview", {}, cookie=env.cookie)
    answer = json.loads(raw)
    assert status == 200 and answer["operation"] == "closing"
    assert answer["payload"]["cmd"] == "ops.daily_close"
    assert answer["closing"]["counts"]["unconfirmed"] == 1
    status, raw2 = call(env.server, "POST", "/api/ops/closing.confirm",
                        {"payload": answer["payload"], "payload_hash": answer["payload_hash"]}, cookie=env.cookie)
    assert status == 200 and json.loads(raw2)["receipt"]["outcome"] == "queued"
    status, raw3 = call(env.server, "GET", "/api/ops/closing.history", cookie=env.cookie)
    assert status == 200 and json.loads(raw3)["items"] == []
    assert call(env.server, "POST", "/api/ops/closing.preview", {}, cookie=None)[0] == 403


def test_closing_preview_and_confirm_refuse_future_and_old_dates(env):
    from datetime import datetime, timedelta
    import closing_view
    today = datetime.now(closing_view.JST).date()
    for close_date, code in (((today + timedelta(days=1)).isoformat(), "close_date_in_future"),
                             ("1970-01-01", "close_date_too_old")):
        status, raw = call(env.server, "POST", "/api/ops/closing.preview", {"close_date": close_date},
                           cookie=env.cookie)
        assert status == 400 and json.loads(raw)["error"] == code
    answer = json.loads(call(env.server, "POST", "/api/ops/closing.preview", {}, cookie=env.cookie)[1])
    payload = {**answer["payload"], "close_date": (today + timedelta(days=1)).isoformat()}
    import mcs_util
    status, raw = call(env.server, "POST", "/api/ops/closing.confirm",
                       {"payload": payload, "payload_hash": mcs_util.payload_hash(payload)}, cookie=env.cookie)
    assert status == 400 and json.loads(raw)["error"] == "close_date_in_future"
    assert not list(env.inbox.glob("*.json"))


def test_system_status_returns_counts_and_operational_lines_without_patient_names(env):
    now = time.time()
    (env.server.access_log_dir / "health.json").write_text(json.dumps({
        "at": now, "overall": "ok", "unread_at": now, "collection": "incomplete",
        "semantic_jobs": {"pending": 2, "oldest_age_s": 30},
        "extract_qc_jobs": {"pending": 1, "oldest_age_s": 20},
        "notify": {"pending": 3, "oldest_age_s": 10},
        "run": {"last_interrupt": {"status": "recorded", "reason": None, "detected_at": None, "count_24h": 0}},
        "backup": {"state": "disabled", "local": {"state": "missing"}}}))
    status, raw = call(env.server, "GET", "/api/ops/system.status", cookie=env.cookie)
    answer = json.loads(raw)
    assert status == 200
    assert answer["patients"] == {"total": 1, "not_complete": 1}
    assert answer["operation"]["queues"]["semantic_jobs"]["pending"] == 2
    assert answer["operation"]["queues"]["notify"]["pending"] == 3
    assert any("意味チェック" in line for line in answer["operation"]["lines"])
    assert "合成 花子" not in raw.decode() and "合成記録" not in raw.decode()
    assert len(answer["operation"]["lines"]) == len(set(answer["operation"]["lines"]))


def test_closing_carryover_returns_only_ids_and_scopes(env):
    from datetime import datetime, timedelta
    import closing_view
    yesterday = (datetime.fromtimestamp(time.time(), closing_view.JST).date() - timedelta(days=1)).isoformat()
    db = sqlite3.connect(env.live)
    db.execute(
        "INSERT INTO daily_closings(close_date,version,actor,command_id,input_hash,counts_json,"
        "unconfirmed_json,uncounted_json,at) VALUES(?,1,'homecare:1','carry-command','hash','{}','[100]','[]',?)",
        (yesterday, time.time()))
    db.commit()
    db.close()
    status, raw = call(env.server, "GET", "/api/ops/closing.carryover", cookie=env.cookie)
    answer = json.loads(raw)
    assert status == 200 and answer["items"] == [{"message_id": 100, "project_id": 1}]
    assert "合成記録" not in raw.decode()
    env.server.allowed = {2}
    answer = json.loads(call(env.server, "GET", "/api/ops/closing.carryover", cookie=env.cookie)[1])
    assert answer["items"] == [] and answer["count"] == 0

def _round_receipt(env, command_id, receipt, at, outcome="applied"):
    db = sqlite3.connect(env.live)
    db.execute("INSERT INTO command_receipts VALUES(?,?,?,NULL,?,?,?)",
               (command_id, "ef" * 32, receipt.get("project_id", 1), outcome, json.dumps(receipt), at))
    db.commit()
    db.close()


# Receipts sit inside the overlay's look-back window; T is the client's snapshot time.
T = time.time() - 600


def round_marks(env, since=T):
    return call(env.server, "GET", f"/api/ops/round.marks?message_ids=100&since={since}", cookie=env.cookie)


def test_round_marks_overlay_reads_only_applied_receipts(env):
    command = "72345678-1234-4234-8234-123456789abc"
    # A direct row in the feature table is intentionally ignored: this endpoint's live-ledger boundary is command_receipts.
    db = sqlite3.connect(env.live)
    db.execute("INSERT INTO round_confirmations(message_id,project_id,actor,state,command_id,at) VALUES(?,?,?,?,?,?)",
               (100, 1, "homecare:99", "confirmed", "82345678-1234-4234-8234-123456789abc", T + 1))
    db.commit()
    db.close()
    status, raw = round_marks(env)
    assert status == 200 and json.loads(raw)["items"] == [{"message_id": 100, "confirmations": []}]
    _round_receipt(env, command, {"outcome": "applied", "record": "round_confirmations", "message_id": 100,
                                  "state": "confirmed", "actor": "homecare:1", "command_id": command,
                                  "at": T + 2, "project_id": 1}, T + 2)
    status, raw = round_marks(env)
    answer = json.loads(raw)
    assert status == 200
    assert answer["items"][0]["confirmations"] == [{"actor": "homecare:1", "state": "confirmed",
                                                    "command_id": command, "at": T + 2}]
    assert answer["withdrawn"] == []
    status, raw = round_marks(env, since=T + 2.5)
    assert json.loads(raw)["items"][0]["confirmations"] == []


def test_round_marks_reads_no_further_back_than_the_lookback_window(env):
    import local_chat_rounds
    command = "d2345678-1234-4234-8234-123456789abc"
    old = time.time() - local_chat_rounds.MARKS_LOOKBACK_S - 60
    _round_receipt(env, command, {"outcome": "applied", "record": "round_confirmations", "message_id": 100,
                                  "state": "confirmed", "actor": "homecare:1", "command_id": command,
                                  "at": old, "project_id": 1}, old)
    status, raw = round_marks(env, since=0)
    assert status == 200 and json.loads(raw)["items"][0]["confirmations"] == []


def test_round_marks_apply_batch_and_withdrawal_receipts_in_order(env):
    batch = "92345678-1234-4234-8234-123456789abc"
    entry = "a2345678-1234-4234-8234-123456789abc"
    withdraw = "b2345678-1234-4234-8234-123456789abc"
    _round_receipt(env, batch, {"outcome": "applied", "record": "round_confirmations", "state": "confirmed",
                                "actor": "homecare:1", "at": T + 2, "count": 1, "project_id": 1,
                                "entries": [{"message_id": 100, "confirmation_id": 1, "command_id": entry}]}, T + 2)
    status, raw = round_marks(env)
    assert json.loads(raw)["items"][0]["confirmations"][0]["command_id"] == entry
    _round_receipt(env, withdraw, {"outcome": "applied", "record": "round_confirmations", "message_id": 100,
                                   "confirmation_command_id": entry, "withdrawn": True, "project_id": 1}, T + 3)
    status, raw = round_marks(env)
    answer = json.loads(raw)
    assert answer["items"][0]["confirmations"] == []
    assert answer["withdrawn"] == [{"message_id": 100, "command_id": entry}]


def test_round_marks_reports_withdrawal_of_a_confirmation_already_in_the_snapshot(env):
    withdraw = "e2345678-1234-4234-8234-123456789abc"
    snapshot_confirmation = "f2345678-1234-4234-8234-123456789abc"
    _round_receipt(env, withdraw, {"outcome": "applied", "record": "round_confirmations", "message_id": 100,
                                   "confirmation_command_id": snapshot_confirmation, "withdrawn": True,
                                   "project_id": 1}, T + 3)
    answer = json.loads(round_marks(env)[1])
    assert answer["items"][0]["confirmations"] == []
    assert answer["withdrawn"] == [{"message_id": 100, "command_id": snapshot_confirmation}]


def test_round_marks_requires_since_and_scopes_the_receipt_project(env):
    assert round_marks(env, since="")[0] == 400
    command = "c2345678-1234-4234-8234-123456789abc"
    _round_receipt(env, command, {"outcome": "applied", "record": "round_confirmations", "message_id": 100,
                                  "state": "confirmed", "actor": "homecare:1", "command_id": command,
                                  "at": T + 2, "project_id": 1}, T + 2)
    env.server.allowed = {2}
    assert round_marks(env)[0] == 403
    env.server.allowed = None


def test_round_confirm_reruns_the_batch_guard_on_a_payload_the_preview_built(env, tmp_path):
    status, raw = round_preview(env, {"project_id": 1, "item_ids": ["a" * 32]})
    answer = json.loads(raw)
    assert status == 200
    store = ledger.Ledger(str(env.live))
    with store.db:
        store.db.execute("INSERT INTO followup_items(item_id,source_key,kind,project_id,message_id,priority,"
                         "first_seen_at,last_seen_at,opened_at) VALUES(?,?,?,?,?,?,?,?,?)",
                         ("c" * 32, "urgent:100", "urgent", 1, 100, 3, 1000, 1000, 1000))
    store.close()
    env.server.snapshot = ledger.publish_snapshot(str(env.live), str(tmp_path / "data" / "snapshots"))
    status, raw = call(env.server, "POST", "/api/ops/round.confirm",
                       {"payload": answer["payload"], "payload_hash": answer["payload_hash"]}, cookie=env.cookie)
    assert status == 400 and json.loads(raw)["error"] == "batch_forbidden_kind"
    assert not list(env.cmd_int.glob("*.json")) and not list(env.inbox.glob("*.json"))


def test_system_status_homecare_file_counts(tmp_path, monkeypatch):
    import hashlib
    import homecare_catalog
    import homecare_store
    import local_backup
    import local_chat_system

    backups = tmp_path / "backups"
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    monkeypatch.setattr(local_backup, "FILES_BACKUP_DIR", str(backups / "homecare_files"))
    monkeypatch.setattr(local_backup, "HOMECARE_DB", str(tmp_path / "missing.db"))

    handler = SimpleNamespace(server=SimpleNamespace(homecare=str(tmp_path / "missing.db")))
    assert local_chat_system._homecare_files(handler)["available"] is False

    registry = homecare_catalog.registry(["pharmacy"])
    homecare_db = tmp_path / "homecare.db"
    db = homecare_store.connect(homecare_db, registry.modules)
    db.close()
    files_root = tmp_path / "homecare_files"
    files_root.mkdir(mode=0o700)
    digest = hashlib.sha256(b"x").hexdigest()
    (files_root / digest).write_bytes(b"x")  # orphan: no ledger row names it

    handler = SimpleNamespace(server=SimpleNamespace(homecare=str(homecare_db)))
    info = local_chat_system._homecare_files(handler)
    assert info["available"] is True and info["orphan_content"] == 1
    assert info["missing_content"] == 0 and info["last_backup"] is None
