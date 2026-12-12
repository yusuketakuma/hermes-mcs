"""Patient files: metadata stripping, format validation by leading bytes, withdrawal, view recording."""
import time

import pytest

import homecare_catalog
import homecare_files as files
import homecare_records as records
import homecare_store
from homecare_store import transaction

REGISTRY = homecare_catalog.registry(["pharmacy"])
TODAY = time.strftime("%Y-%m-%d", time.localtime())


@pytest.fixture
def db(tmp_path):
    connection = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield connection
    connection.close()


def _setup(db):
    actor = records.create(db, "staff", {"name": "合成 職員"}, actor=None, registry=REGISTRY)["staff_id"]
    patient = records.create(db, "patient", {"name": "合成 花子", "phone": "000"}, actor=actor, registry=REGISTRY)["patient_id"]
    return actor, patient


def _jpeg(*, exif=True, comment=True, trailing=True, orientation=6):
    """A minimal synthetic JPEG: SOI, APP0, optional Exif APP1, optional COM, SOS, entropy, EOI, garbage."""
    out = bytearray(b"\xff\xd8")
    app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    out += app0
    if exif:
        # little-endian TIFF, IFD0 at offset 8, one entry: tag 0x0112 SHORT = orientation
        tiff = b"II" + (42).to_bytes(2, "little") + (8).to_bytes(4, "little")
        tiff += (1).to_bytes(2, "little")
        tiff += (0x0112).to_bytes(2, "little") + (3).to_bytes(2, "little") + (1).to_bytes(4, "little")
        tiff += orientation.to_bytes(2, "little") + b"\x00\x00"
        tiff += (0).to_bytes(4, "little")
        payload = b"Exif\x00\x00" + tiff
        out += b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload
    if comment:
        payload = b"secret comment"
        out += b"\xff\xfe" + (len(payload) + 2).to_bytes(2, "big") + payload
    sos_payload = b"\x01\x01\x00\x00\x3f\x00"
    out += b"\xff\xda" + (len(sos_payload) + 2).to_bytes(2, "big") + sos_payload
    out += b"\x11\x22\x33\xff\x00\x44"  # entropy bytes with a stuffed FF
    out += b"\xff\xd9"
    if trailing:
        out += b"TRAILINGGARBAGE"
    return bytes(out)


def _png(*, text=True, trailing=True):
    out = bytearray(b"\x89PNG\r\n\x1a\n")

    def chunk(kind, payload):
        return len(payload).to_bytes(4, "big") + kind + payload + b"\x00\x00\x00\x00"

    out += chunk(b"IHDR", b"\x00" * 13)
    if text:
        out += chunk(b"tEXt", b"Comment\x00secret")
        out += chunk(b"eXIf", b"exif-bytes")
        out += chunk(b"tIME", b"\x07\xe8\x01\x01\x00\x00\x00")
    out += chunk(b"IDAT", b"\x78\x9c")
    out += chunk(b"IEND", b"")
    if trailing:
        out += b"GARBAGE"
    return bytes(out)


def test_jpeg_is_stripped_of_exif_comments_and_trailing_garbage(db):
    actor, patient = _setup(db)
    original = _jpeg()
    written = files.add(db, {"patient_id": patient, "kind": "directions", "title": "玄関"}, original, actor=actor)
    assert written["format"] == "jpeg" and written["orientation"] == 6
    stored = (files.root_for(db) / written["sha256"]).read_bytes()
    assert b"secret comment" not in stored and b"TRAILINGGARBAGE" not in stored
    assert b"Exif" not in stored
    assert stored.startswith(b"\xff\xd8") and stored.endswith(b"\xff\xd9")
    assert b"JFIF" in stored  # APP0 stays


def test_png_is_stripped_of_text_chunks_and_trailing_garbage(db):
    actor, patient = _setup(db)
    written = files.add(db, {"patient_id": patient, "kind": "other", "title": "駐車位置"}, _png(), actor=actor)
    stored = (files.root_for(db) / written["sha256"]).read_bytes()
    assert b"tEXt" not in stored and b"eXIf" not in stored and b"tIME" not in stored
    assert b"GARBAGE" not in stored
    assert b"IHDR" in stored and stored.endswith(b"IEND\x00\x00\x00\x00")


def test_format_is_decided_by_leading_bytes_not_the_name(db):
    actor, patient = _setup(db)
    with pytest.raises(ValueError, match="bad_format"):
        files.add(db, {"patient_id": patient, "kind": "other", "title": "偽装"}, b"not an image at all", actor=actor)
    with pytest.raises(ValueError, match="bad_format"):
        files.add(db, {"patient_id": patient, "kind": "other", "title": "切断"}, b"\xff\xd8\xff\xe0\x00", actor=actor)
    # a pdf outside the document kind is refused: its embedded information cannot be stripped
    with pytest.raises(ValueError, match="pdf_document_only"):
        files.add(db, {"patient_id": patient, "kind": "directions", "title": "指示書"}, b"%PDF-1.4 fake", actor=actor)
    written = files.add(db, {"patient_id": patient, "kind": "document", "title": "指示書"}, b"%PDF-1.4 fake", actor=actor)
    assert written["format"] == "pdf"


def test_size_and_count_limits(db):
    actor, patient = _setup(db)
    big = b"\xff\xd8" + b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + \
        b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00" + b"\x00" * (files.MAX_SIZE) + b"\xff\xd9"
    with pytest.raises(ValueError, match="file_too_large"):
        files.add(db, {"patient_id": patient, "kind": "other", "title": "大きすぎ"}, big, actor=actor)
    for n in range(files.MAX_PER_PATIENT):
        files.add(db, {"patient_id": patient, "kind": "other", "title": f"写真{n}"},
                  _jpeg(comment=False, trailing=False), actor=actor)
    # identical content collapses to one stored file, but the row count still caps
    with pytest.raises(ValueError, match="too_many_files"):
        files.add(db, {"patient_id": patient, "kind": "other", "title": "超過"}, _jpeg(), actor=actor)


def test_withdrawal_hides_the_file_and_the_row_stays(db):
    actor, patient = _setup(db)
    written = files.add(db, {"patient_id": patient, "kind": "other", "title": "玄関"}, _jpeg(), actor=actor)
    assert len(files.of_patient(db, patient)) == 1
    files.withdraw(db, written["file_id"], actor=actor)
    assert files.of_patient(db, patient) == []
    assert len(files.of_patient(db, patient, include_withdrawn=True)) == 1
    with pytest.raises(ValueError, match="not_found"):
        files.withdraw(db, written["file_id"], actor=actor)
    with pytest.raises(ValueError, match="not_found"):
        with transaction(db):
            files.serve_tx(db, written["file_id"], actor=actor)


def test_serving_records_the_view(db):
    actor, patient = _setup(db)
    written = files.add(db, {"patient_id": patient, "kind": "other", "title": "玄関"}, _jpeg(), actor=actor)
    with transaction(db):
        row, content = files.serve_tx(db, written["file_id"], actor=actor)
    assert content.startswith(b"\xff\xd8") and row["orientation"] == 6
    views = db.execute("SELECT * FROM audit_events WHERE kind='file.view' AND entity_id=?",
                       (written["file_id"],)).fetchall()
    assert len(views) == 1 and views[0]["actor_staff_id"] == actor


def test_check_counts_the_three_mismatches(db):
    actor, patient = _setup(db)
    written = files.add(db, {"patient_id": patient, "kind": "other", "title": "玄関"}, _jpeg(), actor=actor)
    root = files.root_for(db)
    assert files.check(db, root) == {"missing_content": 0, "size_mismatch": 0, "orphan_content": 0}
    (root / written["sha256"]).unlink()
    (root / ("0" * 64)).write_bytes(b"orphan")
    out = files.check(db, root)
    assert out["missing_content"] == 1 and out["orphan_content"] == 1


def test_api_routes_list_serve_and_withdraw(db):
    import homecare_api
    actor, patient = _setup(db)
    written = files.add(db, {"patient_id": patient, "kind": "directions", "title": "玄関"}, _jpeg(), actor=actor)
    listed = homecare_api.read(db, "files", {"patient": str(patient)}, registry=REGISTRY, mcs_patients=[])
    assert [row["file_id"] for row in listed["items"]] == [written["file_id"]]
    served = homecare_api.read(db, "file", {"id": str(written["file_id"]), "actor": str(actor)},
                               registry=REGISTRY, mcs_patients=[])
    assert served.mime == "image/jpeg" and served.data.startswith(b"\xff\xd8")
    views = db.execute("SELECT count(*) AS n FROM audit_events WHERE kind='file.view'").fetchone()["n"]
    assert views == 1
    homecare_api.write(db, "file.withdraw", {"actor": actor, "id": written["file_id"]},
                       registry=REGISTRY, allowed=set(), mcs_patients=[])
    with pytest.raises(ValueError, match="not_found"):
        homecare_api.read(db, "file", {"id": str(written["file_id"]), "actor": str(actor)},
                          registry=REGISTRY, mcs_patients=[])


def test_prune_withdrawn_removes_old_content_but_keeps_live_references(db):
    actor, patient = _setup(db)
    written = files.add(db, {"patient_id": patient, "kind": "other", "title": "玄関"}, _jpeg(), actor=actor)
    root = files.root_for(db)
    files.withdraw(db, written["file_id"], actor=actor)
    db.execute("UPDATE patient_files SET withdrawn_at=? WHERE file_id=?", (time.time() - 31 * 86400, written["file_id"]))
    # same content re-registered and still live: never pruned
    again = files.add(db, {"patient_id": patient, "kind": "other", "title": "玄関2"}, _jpeg(), actor=actor)
    assert files.prune_withdrawn(db, root, days=30) == 0
    assert (root / written["sha256"]).exists()
    files.withdraw(db, again["file_id"], actor=actor)
    assert files.prune_withdrawn(db, root, days=30) == 1
    assert not (root / written["sha256"]).exists()
    # the rows themselves stay
    assert len(files.of_patient(db, patient, include_withdrawn=True)) == 2


def test_prune_withdrawn_never_follows_a_planted_symlink(db, tmp_path):
    actor, patient = _setup(db)
    written = files.add(db, {"patient_id": patient, "kind": "other", "title": "玄関"}, _jpeg(), actor=actor)
    root = files.root_for(db)
    files.withdraw(db, written["file_id"], actor=actor)
    db.execute("UPDATE patient_files SET withdrawn_at=? WHERE file_id=?", (time.time() - 31 * 86400, written["file_id"]))
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    link = root / written["sha256"]
    link.unlink()
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable")
    files.prune_withdrawn(db, root, days=30)
    assert outside.read_text() == "keep me" and not link.exists()


def test_upload_stops_when_the_disk_is_below_the_floor(db, monkeypatch):
    actor, patient = _setup(db)
    monkeypatch.setattr(files, "enough_free", lambda root, needed, **kw: False)
    with pytest.raises(ValueError, match="disk_full"):
        files.add(db, {"patient_id": patient, "kind": "other", "title": "玄関"}, _jpeg(), actor=actor)


def test_a_damaged_stored_copy_is_rewritten_and_no_temporary_file_is_left(db):
    actor, patient = _setup(db)
    written = files.add(db, {"patient_id": patient, "kind": "other", "title": "玄関"}, _jpeg(), actor=actor)
    root = files.root_for(db)
    stored = (root / written["sha256"]).read_bytes()
    (root / written["sha256"]).write_bytes(stored[:10])  # 途中で切れた保存
    again = files.add(db, {"patient_id": patient, "kind": "other", "title": "玄関2"}, _jpeg(), actor=actor)
    assert again["sha256"] == written["sha256"]
    assert (root / written["sha256"]).read_bytes() == stored
    assert sorted(p.name for p in root.iterdir()) == [written["sha256"]]
    assert files.check(db, root) == {"missing_content": 0, "size_mismatch": 0, "orphan_content": 0}


def test_taken_on_must_be_a_real_day(db):
    actor, patient = _setup(db)
    with pytest.raises(records.InvalidFields) as error:
        files.add(db, {"patient_id": patient, "kind": "other", "title": "玄関", "taken_on": "2026-99-99"}, _jpeg(),
                  actor=actor)
    assert error.value.fields == ["taken_on"]
