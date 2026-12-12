"""Patient-file routes: resident-only upload and serve, CSRF shape, view recording."""
import io
from email.message import Message
from types import SimpleNamespace

import pytest

import homecare_catalog
import homecare_files
import homecare_records
import homecare_store
import local_chat_files
import mcs_local_chat as chat

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def ledger(tmp_path):
    db = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    actor = homecare_records.create(db, "staff", {"name": "合成 職員"}, actor=None, registry=REGISTRY)["staff_id"]
    patient = homecare_records.create(db, "patient", {"name": "合成 花子", "phone": "000"},
                                      actor=actor, registry=REGISTRY)["patient_id"]
    db.close()
    return tmp_path / "homecare.db", actor, patient


def _jpeg():
    out = bytearray(b"\xff\xd8")
    out += b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    payload = b"secret comment"
    out += b"\xff\xfe" + (len(payload) + 2).to_bytes(2, "big") + payload
    sos = b"\x01\x01\x00\x00\x3f\x00"
    out += b"\xff\xda" + (len(sos) + 2).to_bytes(2, "big") + sos
    out += b"\x11\x22\xff\xd9"
    return bytes(out)


def _handler(ledger_path, staff_id, *, tailnet=True, user=True, csrf="token", body=b"", ctype="application/octet-stream"):
    obj = chat.ChatHandler.__new__(chat.ChatHandler)
    obj.server = SimpleNamespace(tailnet_host="unit.test.ts.net" if tailnet else None,
                                 csrf=csrf, homecare=str(ledger_path), homecare_registry=REGISTRY)
    obj.user = {"staff_id": staff_id} if user else None
    obj.rfile = io.BytesIO(body)
    obj.headers = Message()
    obj.headers["Content-Length"] = str(len(body))
    obj.headers["Content-Type"] = ctype
    obj.headers["X-MCS-CSRF"] = "token"
    sent, jsoned, errors = [], [], []
    obj._send = lambda *args, **kw: sent.append(args)
    obj._json = lambda code, payload: jsoned.append((code, payload))
    obj._error = lambda code, text: errors.append((code, text))
    return obj, sent, jsoned, errors


def test_upload_stores_the_file_and_strips_metadata(ledger):
    path, actor, patient = ledger
    query = f"patient={patient}&kind=directions&title=%E7%8E%84%E9%96%A2&taken_on="
    obj, sent, jsoned, errors = _handler(path, actor, body=_jpeg())
    local_chat_files.upload(obj, query)
    assert jsoned and jsoned[0][0] == 200 and jsoned[0][1]["ok"] is True
    db = homecare_store.connect(path, REGISTRY.modules)
    rows = homecare_files.of_patient(db, patient)
    assert len(rows) == 1 and rows[0]["kind"] == "directions" and rows[0]["title"] == "玄関"
    stored = (homecare_files.root_for(db) / rows[0]["sha256"]).read_bytes()
    assert b"secret comment" not in stored
    db.close()


def test_upload_requires_resident_session_and_csrf(ledger):
    path, actor, patient = ledger
    query = f"patient={patient}&kind=other&title=x&taken_on="
    obj, sent, jsoned, _ = _handler(path, actor, tailnet=False, body=_jpeg())
    local_chat_files.upload(obj, query)
    assert sent[0][0] == 404  # a normal launch has no such route
    obj, sent, jsoned, _ = _handler(path, actor, user=False, body=_jpeg())
    local_chat_files.upload(obj, query)
    assert sent[0][0] == 403
    obj, sent, jsoned, _ = _handler(path, actor, body=_jpeg(), ctype="multipart/form-data")
    local_chat_files.upload(obj, query)
    assert sent[0][0] == 403  # a safelisted content type never carries the write


def test_upload_rejects_oversize_and_bad_format(ledger):
    path, actor, patient = ledger
    query = f"patient={patient}&kind=other&title=x&taken_on="
    obj, sent, jsoned, _ = _handler(path, actor, body=b"x" * (homecare_files.MAX_SIZE + 1))
    local_chat_files.upload(obj, query)
    assert sent[0][0] == 413
    obj, sent, jsoned, _ = _handler(path, actor, body=b"not an image")
    local_chat_files.upload(obj, query)
    assert jsoned[0][0] == 400 and jsoned[0][1]["error"] == "bad_format"


def test_upload_answers_empty_bodies_and_extra_fields_with_400(ledger):
    path, actor, patient = ledger
    obj, sent, jsoned, errors = _handler(path, actor, body=b"")
    local_chat_files.upload(obj, f"patient={patient}&kind=other&title=x&taken_on=")
    assert errors == [(400, "bad_request")] and not sent and not jsoned
    obj, sent, jsoned, errors = _handler(path, actor, body=_jpeg())
    local_chat_files.upload(obj, f"patient={patient}&kind=other&title=x&taken_on=&a=1&b=2")
    assert errors == [(400, "bad_request")] and not jsoned


def test_served_pdf_is_sandboxed_and_other_responses_are_not():
    def headers_for(mime):
        obj = chat.ChatHandler.__new__(chat.ChatHandler)
        sent = []
        obj.send_response = lambda status: None
        obj.send_header = lambda name, value: sent.append((name, value))
        obj.end_headers = lambda: None
        obj.wfile = io.BytesIO()
        obj._send(200, b"%PDF-synthetic", mime, (("Content-Disposition", 'inline; filename="file.pdf"'),))
        return dict(sent)

    pdf = headers_for("application/pdf")
    assert pdf["Content-Security-Policy"].endswith("; sandbox")
    assert pdf["Content-Disposition"].startswith("inline")
    assert "sandbox" not in headers_for("image/jpeg")["Content-Security-Policy"]
