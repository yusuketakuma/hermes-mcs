"""Attachment text uses synthetic files, a temporary ledger, and a stub OCR runtime."""
import extract_llm_resident
import hashlib
import json
import signal
import os
from pathlib import Path
import sqlite3
import subprocess
from types import SimpleNamespace
import sys

import pytest

import attachment_ocr as ocr
import extract_llm


@pytest.fixture
def setup(tmp_path, monkeypatch):
    root = tmp_path / "data"
    (root / "attachments").mkdir(parents=True)
    path = root / "attachments" / "1"
    blob = b"\x89PNG\r\n\x1a\nsynthetic image bytes"
    path.write_bytes(blob)
    db = sqlite3.connect(root / "ledger.db")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE messages(message_id INTEGER PRIMARY KEY,project_id INTEGER,body_state TEXT,parent_id INTEGER,body_text TEXT,posted_at_ts INTEGER);
        CREATE TABLE patients(project_id INTEGER PRIMARY KEY,is_archived INTEGER,fetch_state TEXT,fetch_reason TEXT);
        INSERT INTO patients VALUES(20,0,NULL,NULL);
        CREATE TABLE notification_meta(singleton INTEGER PRIMARY KEY,notify_dirty INTEGER);
        CREATE TABLE attachments(attachment_id INTEGER PRIMARY KEY,message_id INTEGER,state TEXT,sha256 TEXT,bytes INTEGER,local_path TEXT);
        CREATE TABLE artifacts(artifact_id INTEGER PRIMARY KEY,kind TEXT,project_id INTEGER,message_id INTEGER,content TEXT,model TEXT,meta TEXT,created_at REAL);
        INSERT INTO messages VALUES(10,20,'full',NULL,'chat stays separate',1);
    """)
    db.execute("INSERT INTO attachments VALUES(1,10,'downloaded',?,?,?)",
               (hashlib.sha256(blob).hexdigest(), len(blob), str(path)))
    db.commit()
    ledger = SimpleNamespace(db=db, path=str(root / "ledger.db"))
    monkeypatch.setattr(ocr.os, "access", lambda *args: True)
    monkeypatch.setattr(ocr.os.path, "isfile", lambda path: True)
    monkeypatch.setattr(ocr.writer_lock, "updater_state", lambda: (False, 1))
    monkeypatch.setattr(extract_llm, "_context_memory_available", lambda: True)
    monkeypatch.setattr(extract_llm_resident, '_context_memory_available', extract_llm._context_memory_available)
    pages = [{"page": 1, "engine": "yomitoku", "text": "合成資料", "text_hash": ocr._hash("合成資料")}]
    calls = []

    def runtime(executable, snapshot, output, timeout, hf):
        assert Path(hf) == Path(ledger.path).resolve().parent / "huggingface"
        assert Path(snapshot).name == "source.png"
        assert Path(snapshot).read_bytes() == blob
        assert Path(snapshot).stat().st_mode & 0o777 == 0o600
        assert not ledger.db.in_transaction
        # The shared lock is available during the expensive runtime.
        fd = ocr.writer_lock.acquire_run_lock(str(root / "run.lock"))
        assert fd is not None
        os.close(fd)
        calls.append(str(snapshot))
        return pages

    monkeypatch.setattr(ocr, "_runtime", runtime)
    cfg = {"attachment_ocr": {"enabled": True, "executable": "/synthetic/venv/bin/yomitoku"}}
    monkeypatch.setattr(ocr, "load_config", lambda: cfg)
    yield ledger, cfg, pages, calls, path
    db.close()


def test_run_separate_source_deduplicates_and_detail_only(setup):
    ledger, cfg, pages, calls, _ = setup
    assert ocr.run_pending(ledger, cfg)["complete"] == 1
    assert ocr.run_pending(ledger, cfg)["complete"] == 0
    assert len(calls) == 1
    assert not Path(calls[0]).exists()
    doc = ocr.current(ledger.db, 1, project_id=20)
    assert doc["pages"] == pages
    assert (doc["project_id"], doc["message_id"], doc["artifact_id"]) == (20, 10, 1)
    assert ocr.current(ledger.db, 1, project_id=21) is None
    assert "pages" not in ocr.view(ledger.db, 1)
    assert "合成資料" not in json.dumps(ocr.view(ledger.db, 1), ensure_ascii=False)
    assert ocr.view(ledger.db, 1, include_text=True)["pages"] == pages
    assert ledger.db.execute("SELECT body_text FROM messages").fetchone()[0] == "chat stays separate"


@pytest.mark.parametrize("state,usable", [("pruned", True), ("withdrawn", False), ("failed", False), ("pending", False)])
def test_current_retention_and_withdrawal(setup, state, usable):
    ledger, cfg, _, _, path = setup
    ocr.run_pending(ledger, cfg)
    path.unlink()
    ledger.db.execute("UPDATE attachments SET state=?", (state,))
    ledger.db.commit()
    doc = ocr.current(ledger.db, 1)
    assert bool(doc) is usable
    if usable:
        assert doc["original_available"] is False


@pytest.mark.parametrize("mutation", ["UPDATE messages SET body_state='deleted'", "UPDATE attachments SET sha256='changed'",
                                      "UPDATE attachments SET bytes=1", "UPDATE messages SET project_id=21"])
def test_source_change_during_processing_rejects_result(setup, monkeypatch, mutation):
    ledger, cfg, pages, _, _ = setup

    def runtime(*args):
        ledger.db.execute(mutation)
        ledger.db.commit()
        return pages

    monkeypatch.setattr(ocr, "_runtime", runtime)
    assert ocr.run_pending(ledger, cfg)["deferred"] == 1
    assert ledger.db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 0


def _record(ledger, state):
    sha, size = ledger.db.execute("SELECT sha256,bytes FROM attachments WHERE attachment_id=1").fetchone()
    doc = {"schema": ocr.SCHEMA, "runtime_contract": ocr.RUNTIME_CONTRACT, "attachment_id": 1,
           "input_sha256": sha, "input_bytes": size, "state": state, "pages": [],
           "attempts": 1, "next_try": 0, "reason": "timeout"}
    ledger.db.execute("INSERT INTO artifacts(kind,project_id,message_id,content,meta,created_at) "
                      "VALUES(?,20,10,?,?,1)", (ocr.KIND, json.dumps(doc), json.dumps({"attachment_id": 1})))
    ledger.db.commit()


@pytest.mark.parametrize("record,expected", [
    (None, "original_pruned"), ("failed", "unavailable"),
    ("unavailable", "unavailable"), ("unsupported", "unsupported")])
def test_pruned_original_is_settled_only_without_any_ocr_record(setup, record, expected):
    ledger, cfg, _, _, path = setup
    if record:
        _record(ledger, record)
    path.unlink()
    with ledger.db:
        ledger.db.execute("UPDATE attachments SET state='pruned' WHERE attachment_id=1")
    assert ocr.view(ledger.db, 1, cfg=cfg) == {"state": expected, "page_count": 0, "original_available": False}
    assert (expected in ocr.EXCLUDED_STATES) is (record in (None, "unsupported"))


@pytest.mark.parametrize("state", ["pending", "failed"])
def test_download_retry_state_keeps_its_pending_view(setup, state):
    ledger, cfg, _, _, _ = setup
    with ledger.db:
        ledger.db.execute("UPDATE attachments SET state=? WHERE attachment_id=1", (state,))
    assert ocr.view(ledger.db, 1, cfg=cfg)["state"] == "unavailable"
    assert "unavailable" not in ocr.EXCLUDED_STATES


def test_empty_is_completed_not_unprocessed(setup):
    ledger, cfg, pages, _, _ = setup
    pages[0].update(text="", text_hash=ocr._hash(""))
    assert ocr.run_pending(ledger, cfg)["empty"] == 1
    assert ocr.current(ledger.db, 1)["state"] == "empty"


def test_detail_medical_categories_use_exact_source_and_aggregate_is_text_free(setup):
    ledger, cfg, pages, _, _ = setup
    text = "【傷病名】\n合成疾患\n【PCAポンプ】\n残量: 12.5 mL\n"
    pages[0].update(text=text, text_hash=ocr._hash(text))
    ocr.run_pending(ledger, cfg)
    before = ledger.db.execute("SELECT content FROM artifacts").fetchone()[0]
    detail = ocr.view(ledger.db, 1, include_text=True)
    assert detail["pages"][0]["text"] == text
    medical = detail["medical"]
    assert any(section["category"] == "diagnosis" for section in medical["sections"])
    candidate = medical["pump_candidates"][0]
    start, end = candidate["evidence_span"]
    assert text[start:end] == candidate["evidence"]
    assert candidate["number"] == "12.5" and candidate["unit"] == "mL"
    assert candidate["status"] == "literal_candidate"
    aggregate = ocr.view(ledger.db, 1, include_text=False)
    assert "medical" not in aggregate and "pages" not in aggregate
    assert "合成疾患" not in json.dumps(aggregate, ensure_ascii=False)
    assert ledger.db.execute("SELECT content FROM artifacts").fetchone()[0] == before


def test_timeout_is_sanitized_and_backed_off(setup, monkeypatch):
    ledger, cfg, _, _, _ = setup

    def runtime(*args):
        raise subprocess.TimeoutExpired("private command", 1, output="never save this")

    monkeypatch.setattr(ocr, "_runtime", runtime)
    assert ocr.run_pending(ledger, cfg)["failed"] == 1
    assert ocr.current(ledger.db, 1) is None
    assert ocr.view(ledger.db, 1)["state"] == "failed"
    assert ocr.run_pending(ledger, cfg)["failed"] == 0
    raw = ledger.db.execute("SELECT content FROM artifacts").fetchone()[0]
    assert "never save this" not in raw and "private command" not in raw


def test_unsupported_magic_does_not_start_runtime(setup):
    ledger, cfg, _, calls, path = setup
    path.write_bytes(b"synthetic unsupported")
    raw = path.read_bytes()
    ledger.db.execute("UPDATE attachments SET bytes=?,sha256=?", (len(raw), hashlib.sha256(raw).hexdigest()))
    ledger.db.commit()
    assert ocr.run_pending(ledger, cfg)["unsupported"] == 1
    assert not calls
    assert ocr.run_pending(ledger, cfg)["unsupported"] == 0


def test_hash_mismatch_never_starts_runtime(setup):
    ledger, cfg, _, calls, path = setup
    path.write_bytes(b"changed bytes")
    assert ocr.run_pending(ledger, cfg)["failed"] == 1
    assert not calls


def test_disabled_and_unavailable_do_not_scan_or_write(setup, monkeypatch):
    ledger, cfg, _, calls, _ = setup
    assert ocr.run_pending(None, {})["reason"] == "disabled"
    monkeypatch.setattr(ocr.os.path, "isfile", lambda path: False)
    assert ocr.run_pending(ledger, cfg)["reason"] == "runtime_unavailable"
    assert ocr.run_pending(ledger, cfg)["reason"] == "runtime_unavailable"
    assert not calls and ledger.db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 0


def test_newer_failure_or_tamper_never_falls_back(setup):
    ledger, cfg, _, _, _ = setup
    ocr.run_pending(ledger, cfg)
    ledger.db.execute("UPDATE artifacts SET content=json_set(content,'$.pages[0].text','changed')")
    ledger.db.commit()
    assert ocr.current(ledger.db, 1) is None
    assert ocr.run_pending(ledger, cfg)["complete"] == 1
    assert ocr.current(ledger.db, 1)


def test_yomitoku_json_paragraphs_tables_figures_and_pdf_text():
    value = {"engine_version": ocr.ENGINE_VERSION, "pages": [
        {"page": 1, "engine": "pdf_text", "text": "合成PDF本文\r\n"},
        {"page": 2, "engine": "yomitoku", "document": {
            "paragraphs": [{"order": 0, "contents": "段落"}],
            "tables": [{"order": 1, "cells": [{"row": 1, "col": 0, "contents": "下段"},
                                                     {"row": 0, "col": 0, "contents": "上段"}]}],
            "figures": [{"order": 2, "paragraphs": [{"order": None, "contents": "図内の文字"}]}]}}]}
    pages = ocr._parse_output(json.dumps(value).encode())
    assert pages[0]["text"] == "合成PDF本文\r\n"
    assert pages[1]["text"] == "段落\n上段\n下段\n図内の文字"
    assert all(page["text_hash"] == ocr._hash(page["text"]) for page in pages)


def test_document_table_preserves_sparse_rows_columns_and_empty_cells():
    cells = [{"row": 0, "col": 0, "contents": "項目"},
             {"row": 0, "col": 2, "contents": "用量"},
             {"row": 1, "col": 0, "contents": "合成A"},
             {"row": 1, "col": 15, "contents": "5 mg"},
             {"row": 3, "col": 1, "contents": None}]
    text, unrecovered = ocr._document_text({"paragraphs": [], "tables": [{"cells": list(reversed(cells))}]})
    assert unrecovered == 0
    assert text == "項目\t\t用量\n合成A" + "\t" * 15 + "5 mg\n\n\t"
    assert text.splitlines()[1].split("\t")[2] == ""


def test_document_table_spans_reserve_blank_positions_without_repeating_text():
    cells = [{"row": 0, "col": 0, "contents": "合成見出し", "row_span": 2, "col_span": 2},
             {"row": 0, "col": 2, "contents": "用量"},
             {"row": 1, "col": 2, "contents": "5 mg"}]
    assert ocr._document_text({"paragraphs": [], "tables": [{"cells": cells}]}) == ("合成見出し\t\t用量\n\t\t5 mg", 0)


@pytest.mark.parametrize("cell", [
    {"row": -1}, {"col": -1}, {"row": True}, {"col": False},
    {"row": 10 ** 100}, {"col": 10 ** 100},
    {"row_span": 0}, {"col_span": -1}, {"row_span": True}, {"col_span": 1.5},
    {"row_span": 10 ** 100}, {"col_span": 10 ** 100},
])
def test_document_table_rejects_invalid_indices_and_spans(cell):
    with pytest.raises(ValueError, match="output_schema"):
        ocr._document_text({"paragraphs": [], "tables": [{"cells": [{"row": 0, "col": 0, **cell}]}]})


@pytest.mark.parametrize("first,second", [
    ({}, {}), ({"row_span": 2}, {"row": 1}), ({"col_span": 2}, {"col": 1}),
])
def test_document_table_with_duplicate_or_overlapping_cells_is_left_out_unrecovered(first, second):
    cells = [{"row": 0, "col": 0, "contents": "A", **first},
             {"row": 0, "col": 0, "contents": "B", **second}]
    # No cell text of a table whose grid cannot be placed is emitted; the table is counted.
    assert ocr._document_text({"paragraphs": [], "tables": [{"cells": cells}]}) == ("", 1)


def test_document_table_bounds_padding_and_combined_blocks(monkeypatch):
    monkeypatch.setattr(ocr, "MAX_OUTPUT", 16)
    document = {"paragraphs": [], "tables": [{"cells": [{"row": 0, "col": 16, "contents": "x"}]}]}
    with pytest.raises(ValueError, match="output_schema"):
        ocr._document_text(document)
    document["tables"][0]["cells"][0]["col"] = 15
    assert ocr._document_text(document) == ("\t" * 15 + "x", 0)
    document["paragraphs"] = [{"contents": "x"}]
    with pytest.raises(ValueError, match="output_schema"):
        ocr._document_text(document)


_GOOD_TABLE = {"order": 2, "cells": [{"row": 0, "col": 0, "contents": "合成項目"},
                                     {"row": 0, "col": 1, "contents": "5 mg"}]}
_OVERLAPPING_TABLES = [
    [{"row": 0, "col": 0, "col_span": 2, "contents": "合成A"}, {"row": 0, "col": 1, "contents": "合成B"}],
    [{"row": 0, "col": 0, "row_span": 2, "col_span": 2, "contents": "合成A"},
     {"row": 1, "col": 1, "contents": "合成B"}],
    [{"row": 0, "col": 0, "contents": "合成A"}, {"row": 0, "col": 0, "contents": "合成B"}],
]


def _mixed_output(bad_tables):
    """Three pages of paragraphs, figures and a good table, with the given tables on pages 2 and 3."""
    return {"engine_version": ocr.ENGINE_VERSION, "pages": [
        {"page": 1, "engine": "pdf_text", "text": "合成PDF本文"},
        {"page": 2, "engine": "yomitoku", "document": {
            "paragraphs": [{"order": 0, "contents": "合成段落一"}, {"order": 3, "contents": "合成段落二"}],
            "tables": [*({"order": 1, "cells": cells} for cells in bad_tables[:1]), _GOOD_TABLE],
            "figures": [{"order": 4, "paragraphs": [{"contents": "合成図内"}]}]}},
        {"page": 3, "engine": "yomitoku", "document": {
            "paragraphs": [{"order": 0, "contents": "合成三頁"}],
            "tables": [{"order": index + 1, "cells": cells} for index, cells in enumerate(bad_tables[1:])]}}]}


@pytest.mark.parametrize("bad", _OVERLAPPING_TABLES)
def test_unrecovered_table_leaves_every_other_block_and_page_byte_identical(bad):
    pages = ocr._parse_output(json.dumps(_mixed_output([bad, bad, bad])).encode())
    without = ocr._parse_output(json.dumps(_mixed_output([])).encode())
    assert [{k: v for k, v in page.items() if k != "tables_unrecovered"} for page in pages] == without
    assert [page.get("tables_unrecovered") for page in pages] == [None, 1, 2]
    assert pages[1]["text"] == "合成段落一\n合成項目\t5 mg\n合成段落二\n合成図内"
    assert "合成A" not in json.dumps(pages, ensure_ascii=False)
    assert "合成B" not in json.dumps(pages, ensure_ascii=False)
    assert ocr.tables_unrecovered(pages) == 3 and ocr._valid_pages(pages)


def test_unrecovered_table_policy_is_one_function(monkeypatch):
    document = {"paragraphs": [{"order": 0, "contents": "合成段落"}],
                "tables": [{"order": 1, "cells": _OVERLAPPING_TABLES[0]}]}
    assert ocr._document_text(document) == ("合成段落", 1)
    monkeypatch.setattr(ocr, "_unrecovered_table_text", lambda cells: "（合成の目印）")
    assert ocr._document_text(document) == ("合成段落\n（合成の目印）", 1)


def test_overlapping_table_past_the_output_limit_still_fails_the_document(monkeypatch):
    monkeypatch.setattr(ocr, "MAX_OUTPUT", 16)
    cells = [{"row": 0, "col": 0, "col_span": 2, "contents": "A"},
             {"row": 0, "col": 1, "contents": "B"}, {"row": 1, "col": 15, "contents": "C"}]
    with pytest.raises(ValueError, match="^output_schema$"):
        ocr._document_text({"paragraphs": [], "tables": [{"cells": cells}]})


def test_table_left_out_never_moves_the_blocks_that_follow_it():
    good = {"cells": [{"row": 0, "col": 0, "contents": "合成G"}]}
    overlapping = {"cells": _OVERLAPPING_TABLES[0]}
    paragraph = {"order": 1, "contents": "合成P"}
    expected = ocr._document_text({"paragraphs": [paragraph], "tables": [good]})
    assert ocr._document_text({"paragraphs": [paragraph], "tables": [overlapping, good]}) == (expected[0], 1)


def test_malformed_cells_in_an_overlapping_table_still_fail_the_document():
    cells = [*_OVERLAPPING_TABLES[0], {"row": 0, "col": 3, "row_span": 0}]
    with pytest.raises(ValueError, match="^output_schema$"):
        ocr._document_text({"paragraphs": [], "tables": [{"cells": cells}]})


@pytest.mark.parametrize("value,valid", [(1, True), (30, True), (0, False), (-1, False),
                                         (True, False), (1.0, False), ("1", False), (None, False)])
def test_pages_validate_the_unrecovered_table_count(value, valid):
    pages = [{"page": 1, "engine": "yomitoku", "text": "", "text_hash": ocr._hash(""),
              "tables_unrecovered": value}]
    assert ocr._valid_pages(pages) is valid


def test_view_and_detail_expose_unrecovered_tables_of_a_completed_document(setup):
    ledger, cfg, pages, _, _ = setup
    pages[:] = ocr._parse_output(json.dumps(_mixed_output(_OVERLAPPING_TABLES)).encode())
    assert ocr.run_pending(ledger, cfg)["complete"] == 1
    view = ocr.view(ledger.db, 1)
    assert view["state"] == "complete" and view["tables_unrecovered"] == 3
    detail = ocr.view(ledger.db, 1, include_text=True)
    assert [page.get("tables_unrecovered") for page in detail["pages"]] == [None, 1, 2]
    document = ocr.current(ledger.db, 1)
    assert document["text_hash"] == ocr._hash(json.dumps(document["pages"], ensure_ascii=False, sort_keys=True))
    pages[:] = ocr._parse_output(json.dumps(_mixed_output([])).encode())
    ledger.db.execute("DELETE FROM artifacts")
    ledger.db.commit()
    assert ocr.run_pending(ledger, cfg)["complete"] == 1
    assert "tables_unrecovered" not in ocr.view(ledger.db, 1)


@pytest.mark.parametrize("value", [{}, {"engine_version": "0.5.1", "pages": []},
                                    {"engine_version": ocr.ENGINE_VERSION, "pages": [{"page": 2, "engine": "pdf_text", "text": "x"}]}])
def test_rejects_invalid_runtime_output(value):
    with pytest.raises(ValueError):
        ocr._parse_output(json.dumps(value))


def test_runtime_timeout_kills_group_without_capturing_private_output(tmp_path, monkeypatch):
    killed = []
    process = SimpleNamespace(pid=1234, returncode=None)

    def wait(timeout):
        raise subprocess.TimeoutExpired("stub", timeout)

    process.wait = wait

    def popen(command, **kwargs):
        assert command[0] == "/usr/bin/sandbox-exec" and "(deny network*)" in command[2]
        assert "(deny file-read*)" in command[2]
        assert kwargs["stdout"] == subprocess.DEVNULL and kwargs["stderr"] == subprocess.DEVNULL
        assert kwargs["env"]["HF_HUB_OFFLINE"] == "1"
        assert kwargs["env"]["ORT_DISABLE_TELEMETRY"] == "1"
        assert "TOKEN" not in kwargs["env"] and kwargs["start_new_session"]
        return process

    monkeypatch.setattr(ocr.subprocess, "Popen", popen)
    monkeypatch.setattr(ocr.os, "killpg", lambda *args: killed.append(args))
    monkeypatch.setattr(ocr, "reap_worker", lambda process: None)
    with pytest.raises(subprocess.TimeoutExpired):
        ocr._runtime("/synthetic/bin/yomitoku", tmp_path / "source.pdf", tmp_path / "out.json", 1, tmp_path / "hf")
    assert killed


def test_runtime_rejects_symlink_output(tmp_path, monkeypatch):
    target = tmp_path / "target"
    target.write_text("{}")
    output = tmp_path / "out.json"
    output.symlink_to(target)
    process = SimpleNamespace(pid=1234, returncode=0, wait=lambda **kwargs: None)
    monkeypatch.setattr(ocr.subprocess, "Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr(ocr.os, "killpg", lambda *args: None)
    with pytest.raises(OSError):
        ocr._runtime("/synthetic/bin/yomitoku", tmp_path / "source.pdf", output, 1, tmp_path / "hf")


@pytest.mark.parametrize("config", [{"enabled": "yes"}, {"enabled": True, "executable": "relative"},
                                    {"timeout_seconds": float("nan")}, {"timeout_seconds": 601}, {"unknown": 1}])
def test_invalid_configuration(config):
    assert ocr.config_error({"attachment_ocr": config})


def test_bootstrap_is_valid_python_and_has_predecode_limits():
    compile(ocr._BOOTSTRAP, "ocr-runtime", "exec")
    assert ocr._BOOTSTRAP.index("textpage.get_text_range") < ocr._BOOTSTRAP.index("page.render")
    assert "rendered > 80000000" in ocr._BOOTSTRAP
    assert "image.width * image.height <= 40000000" in ocr._BOOTSTRAP
    assert '"infer_onnx": False' in ocr._BOOTSTRAP


def _bootstrap_pdf(tmp_path, monkeypatch, texts, sizes=None, image_pages=(), raster_pages=(),
                   failure=None):
    """Execute only the optional runtime's preflight using fully synthetic modules."""
    import importlib.metadata

    class TextPage:
        def __init__(self, text):
            self.text = text

        def close(self):
            pass

        def count_chars(self):
            return len(self.text)

        def get_text_range(self):
            return self.text

    class Page(TextPage):
        def __init__(self, text, index):
            super().__init__(text)
            self.index = index

        def get_size(self):
            return (sizes or [(72, 72)] * len(texts))[self.index]

        def get_textpage(self):
            return TextPage(self.text)

        def render(self, **kwargs):
            if failure == "decode":
                raise OSError("synthetic_private_decode")
            assert self.index in (*image_pages, *raster_pages), "preflight rasterized an unexpected synthetic page"
            return Bitmap("")

        def get_objects(self, **kwargs):
            return [SimpleNamespace(type=3, level=0)] if self.index in image_pages else []

    class Bitmap(TextPage):
        def to_pil(self):
            return SimpleNamespace(convert=lambda mode: "synthetic raster")

    class Analyzer:
        def __init__(self, **kwargs):
            if failure == "load":
                raise RuntimeError("synthetic_private_model")
            configs = kwargs["configs"]
            for section in configs.values():
                for model in section.values():
                    config = json.loads(Path(model["path_cfg"]).read_text())
                    assert config["hf_hub_repo"].startswith(str(tmp_path / "synthetic-model-hub"))

        def __call__(self, image):
            if failure == "cancel":
                raise KeyboardInterrupt
            if failure == "inference":
                raise RuntimeError("synthetic_private_inference")
            assert image == "synthetic raster"
            return SimpleNamespace(model_dump=lambda: {"paragraphs": [
                {"order": 0, "contents": "合成画像内文字"}], "tables": []}), None, None

    class Array:
        def __getitem__(self, key):
            return "synthetic raster"

    class Document(TextPage):
        def __len__(self):
            return len(texts)

        def __getitem__(self, index):
            return Page(texts[index], index)

    monkeypatch.setattr(importlib.metadata, "version", lambda name: ocr.ENGINE_VERSION)
    monkeypatch.setitem(sys.modules, "pypdfium2", SimpleNamespace(PdfDocument=Document))
    monkeypatch.setitem(sys.modules, "cv2", SimpleNamespace(setNumThreads=lambda count: None))
    monkeypatch.setitem(sys.modules, "numpy", SimpleNamespace(array=lambda image: Array()))
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(set_num_threads=lambda count: None,
                                                             set_num_interop_threads=lambda count: None))
    monkeypatch.setitem(sys.modules, "yomitoku", SimpleNamespace(DocumentAnalyzer=Analyzer))
    def snapshot_download(*, repo_id, revision, local_files_only):
        assert (repo_id, revision) in ocr.MODELS.values()
        assert local_files_only is True
        assert repo_id.startswith("KotaroKinoshita/")
        assert "cell-detector" not in repo_id
        return str(tmp_path / "synthetic-model-hub" / repo_id.rsplit("/", 1)[1])

    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(snapshot_download=snapshot_download))
    monkeypatch.setitem(sys.modules, "resource", SimpleNamespace(RLIMIT_FSIZE=1, RLIMIT_CORE=2, setrlimit=lambda *args: None))
    output = tmp_path / "result.json"
    monkeypatch.setattr(sys, "argv", ["bootstrap", str(tmp_path / "source.pdf"), str(output)])
    exec(compile(ocr._BOOTSTRAP, "synthetic-ocr-bootstrap", "exec"), {})
    return json.loads(output.read_text())


def test_bootstrap_pdf_text_layer_skips_ocr_and_preserves_pages(tmp_path, monkeypatch):
    result = _bootstrap_pdf(tmp_path, monkeypatch, ["合成第一頁\r\n", "合成第二頁"])
    assert result["pages"] == [{"page": 1, "engine": "pdf_text", "text": "合成第一頁\r\n"},
                               {"page": 2, "engine": "pdf_text", "text": "合成第二頁"}]


def test_bootstrap_nonempty_pdf_text_with_embedded_image_still_uses_ocr(tmp_path, monkeypatch):
    result = _bootstrap_pdf(tmp_path, monkeypatch, ["合成本文のみ", "2"], image_pages=(1,))
    pages = ocr._parse_output(json.dumps(result))
    assert pages[0]["engine"] == "pdf_text" and pages[0]["text"] == "合成本文のみ"
    assert pages[1]["engine"] == "yomitoku" and pages[1]["text"] == "合成画像内文字"


def test_bootstrap_broken_native_pdf_control_characters_fall_back_to_ocr(tmp_path, monkeypatch):
    result = _bootstrap_pdf(tmp_path, monkeypatch, ["合成\x13\x11文字"], raster_pages=(0,))
    pages = ocr._parse_output(json.dumps(result))
    assert pages[0]["engine"] == "yomitoku" and pages[0]["text"] == "合成画像内文字"


@pytest.mark.skipif(not Path("/usr/bin/sandbox-exec").exists(), reason="macOS sandbox runtime only")
def test_actual_sandbox_boots_python_through_alias_and_confines_source_and_cache(tmp_path, monkeypatch):
    home = tmp_path / "home"
    hub = tmp_path / "data" / "huggingface" / "hub"
    hub.mkdir(parents=True)
    model = hub / "synthetic-model"
    model.write_text("synthetic model")
    token = hub.parent / "token"
    token.write_text("synthetic token")
    other_cache = home / ".cache" / "huggingface" / "hub" / "stale-model"
    other_cache.parent.mkdir(parents=True)
    other_cache.write_text("synthetic unrelated cache")
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    real_python = Path(sys.executable).resolve()
    alias = tmp_path / "python-alias"
    alias.symlink_to(real_python.parent.parent, target_is_directory=True)
    python = venv / "bin" / "python"
    python.symlink_to(alias / "bin" / real_python.name)
    private = tmp_path / "private"
    private.mkdir()
    source = private / "source.pdf"
    source.write_text("synthetic source")
    denied = tmp_path / "outside"
    denied.write_text("synthetic outside")
    profile = ocr._sandbox_profile(str(venv / "bin" / "yomitoku"), str(python), source, hub)
    code = """import json, sys
from pathlib import Path
result = []
for path in sys.argv[1:]:
    try:
        Path(path).read_bytes()
        result.append(True)
    except PermissionError:
        result.append(False)
print(json.dumps(result))
"""
    result = subprocess.run(["/usr/bin/sandbox-exec", "-p", profile, str(python), "-I", "-S", "-c", code,
                             str(source), str(model), str(token), str(other_cache), str(denied)],
                            env={"PATH": "/usr/bin:/bin", "HOME": str(home)},
                            capture_output=True, text=True, timeout=15, check=True)
    assert json.loads(result.stdout) == [True, True, False, False, False]


@pytest.mark.parametrize("texts,sizes", [([""] * 31, None),
                                        ([""], [(10000, 10000)]),
                                        (["", "", ""], [(2200, 2200)] * 3)])
def test_bootstrap_pdf_rejects_page_or_pixel_limits_before_render(tmp_path, monkeypatch, texts, sizes):
    with pytest.raises(SystemExit) as caught:
        _bootstrap_pdf(tmp_path, monkeypatch, texts, sizes)
    assert caught.value.code == 22


def test_structured_table_columns_remain_ambiguous_in_medical_detail(setup, monkeypatch):
    ledger, cfg, _, _, _ = setup
    value = {"engine_version": ocr.ENGINE_VERSION, "pages": [{"page": 1, "engine": "yomitoku", "document": {
        "paragraphs": [], "tables": [{"cells": [
            {"row": 0, "col": 0, "contents": "既往歴"},
            {"row": 0, "col": 1, "contents": "処方薬"},
            {"row": 1, "col": 0, "contents": "合成病A"},
            {"row": 1, "col": 1, "contents": "合成薬B"}]}]}}]}
    pages = ocr._parse_output(json.dumps(value))
    monkeypatch.setattr(ocr, "_runtime", lambda *args: pages)
    assert ocr.run_pending(ledger, cfg)["complete"] == 1
    detail = ocr.view(ledger.db, 1, include_text=True)
    assert detail["pages"][0]["text"] == "既往歴\t処方薬\n合成病A\t合成薬B"
    assert all(section["category"] == "other" and section["status"] == "needs_review"
               for section in detail["medical"]["sections"])


def test_expired_deadline_never_scans(setup, monkeypatch):
    ledger, cfg, _, calls, _ = setup
    statements = []
    ledger.db.set_trace_callback(statements.append)
    assert ocr.run_pending(ledger, cfg, deadline=0)["complete"] == 0
    assert not calls and not any("SELECT attachment_id" in sql for sql in statements)


def test_busy_settle_waits_without_recomputing_and_marks_snapshot(setup, monkeypatch):
    ledger, cfg, _, calls, path = setup
    real = ocr.writer_lock.acquire_run_lock
    attempts = []

    def acquire(lock):
        if str(lock).endswith("run.lock") and calls:
            return None
        return real(lock)

    def wait(lock, **kwargs):
        attempts.append(kwargs)
        return real(lock)

    monkeypatch.setattr(ocr.writer_lock, "acquire_run_lock", acquire)
    monkeypatch.setattr(ocr.writer_lock, "wait_run_lock", wait)
    assert ocr.run_pending(ledger, cfg)["complete"] == 1
    assert len(calls) == len(attempts) == 1
    assert ledger.db.execute("SELECT notify_dirty FROM notification_meta").fetchone()[0] == 1


def test_settle_waits_past_five_seconds_within_deadline_without_recomputing(setup, monkeypatch):
    ledger, cfg, _, calls, _ = setup
    real_acquire = ocr.writer_lock.acquire_run_lock
    clock = [ocr.time.monotonic()]
    waits = []

    def acquire(lock):
        if str(lock).endswith("run.lock") and calls and len(waits) < 3:
            return None
        return real_acquire(lock)

    def wait(lock, **kwargs):
        clock[0] += kwargs["wait_s"]
        waits.append(kwargs["wait_s"])
        return None if len(waits) < 3 else real_acquire(lock)

    monkeypatch.setattr(ocr.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ocr.writer_lock, "acquire_run_lock", acquire)
    monkeypatch.setattr(ocr.writer_lock, "wait_run_lock", wait)
    start = clock[0]
    assert ocr.run_pending(ledger, cfg, deadline=start + 30)["complete"] == 1
    assert len(calls) == 1 and waits == [5, 5, 5] and clock[0] - start > 5


def test_settle_stops_at_deadline_and_keeps_result_unsaved(setup, monkeypatch):
    ledger, cfg, _, calls, _ = setup
    real_acquire = ocr.writer_lock.acquire_run_lock
    clock = [ocr.time.monotonic()]
    waits = []

    def acquire(lock):
        if str(lock).endswith("run.lock") and calls:
            return None
        return real_acquire(lock)

    def wait(lock, **kwargs):
        clock[0] += kwargs["wait_s"]
        waits.append(kwargs["wait_s"])
        return None

    monkeypatch.setattr(ocr.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ocr.writer_lock, "acquire_run_lock", acquire)
    monkeypatch.setattr(ocr.writer_lock, "wait_run_lock", wait)
    start = clock[0]
    result = ocr.run_pending(ledger, cfg, deadline=start + 10)
    assert result["deferred"] == 1 and result["complete"] == 0 and len(calls) == 1
    # the clock starts at the real monotonic value, so the last wait is the
    # remaining budget only up to float rounding (e.g. 4.000000000000014)
    assert waits == pytest.approx([5, 4]) and clock[0] <= start + 10 + 1e-9
    assert ledger.db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 0


def test_settle_refuses_write_when_deadline_expired_at_acquire(setup, monkeypatch):
    ledger, cfg, _, calls, _ = setup
    real_acquire = ocr.writer_lock.acquire_run_lock
    clock = [ocr.time.monotonic()]
    acquires = []

    def acquire(lock):
        if str(lock).endswith("run.lock") and calls:
            acquires.append(lock)
        return real_acquire(lock)

    patched = ocr._runtime

    def runtime(*args):
        pages_out = patched(*args)
        clock[0] += 5
        return pages_out

    monkeypatch.setattr(ocr.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ocr.writer_lock, "acquire_run_lock", acquire)
    monkeypatch.setattr(ocr, "_runtime", runtime)
    start = clock[0]
    result = ocr.run_pending(ledger, cfg, deadline=start + 3)
    assert result["deferred"] == 1 and len(acquires) == 0
    assert ledger.db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 0


def test_settle_refuses_write_when_deadline_expires_during_wait(setup, monkeypatch):
    ledger, cfg, _, calls, _ = setup
    real_acquire = ocr.writer_lock.acquire_run_lock
    clock = [ocr.time.monotonic()]
    waits = []

    def acquire(lock):
        if str(lock).endswith("run.lock") and calls and not waits:
            return None
        return real_acquire(lock)

    def wait(lock, **kwargs):
        waits.append(kwargs["wait_s"])
        clock[0] += kwargs["wait_s"] * 2
        return real_acquire(lock)

    monkeypatch.setattr(ocr.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ocr.writer_lock, "acquire_run_lock", acquire)
    monkeypatch.setattr(ocr.writer_lock, "wait_run_lock", wait)
    start = clock[0]
    result = ocr.run_pending(ledger, cfg, deadline=start + 10)
    assert result["deferred"] == 1 and waits == [5]
    assert ledger.db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 0


def test_settle_exits_when_update_begins_during_wait(setup, monkeypatch):
    ledger, cfg, _, calls, _ = setup
    real_acquire = ocr.writer_lock.acquire_run_lock
    clock = [ocr.time.monotonic()]
    waits = []

    def acquire(lock):
        if str(lock).endswith("run.lock") and calls:
            return None
        return real_acquire(lock)

    def wait(lock, **kwargs):
        waits.append(kwargs["wait_s"])
        clock[0] += 1
        return None

    monkeypatch.setattr(ocr.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ocr.writer_lock, "updater_state", lambda: (False, 9 if waits else 1))
    monkeypatch.setattr(ocr.writer_lock, "acquire_run_lock", acquire)
    monkeypatch.setattr(ocr.writer_lock, "wait_run_lock", wait)
    start = clock[0]
    result = ocr.run_pending(ledger, cfg, deadline=start + 30)
    assert result["deferred"] == 1 and waits == [5]
    assert ledger.db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 0


@pytest.mark.parametrize("fixed", sorted(ocr._RUNTIME_REASONS))
def test_runtime_failure_keeps_only_fixed_reasons(setup, monkeypatch, fixed):
    ledger, cfg, _, _, _ = setup
    monkeypatch.setattr(ocr, "_runtime", lambda *args: (_ for _ in ()).throw(ValueError(fixed)))
    assert ocr.run_pending(ledger, cfg)["failed"] == 1
    content = json.loads(ledger.db.execute("SELECT content FROM artifacts").fetchone()[0])
    assert content["reason"] == fixed


@pytest.mark.parametrize("error", [ValueError("synthetic_secret_xyz"), OSError("synthetic_secret_xyz")])
def test_runtime_unknown_exception_stays_generic_and_leaks_nothing(setup, monkeypatch, error):
    ledger, cfg, _, _, _ = setup
    monkeypatch.setattr(ocr, "_runtime", lambda *args: (_ for _ in ()).throw(error))
    assert ocr.run_pending(ledger, cfg)["failed"] == 1
    row = ledger.db.execute("SELECT content FROM artifacts").fetchone()[0]
    assert json.loads(row)["reason"] == "local_processing_failed"
    assert "synthetic_secret" not in row


def test_settle_without_deadline_keeps_single_five_second_wait(setup, monkeypatch):
    ledger, cfg, _, calls, _ = setup
    real_acquire = ocr.writer_lock.acquire_run_lock
    waits = []

    def acquire(lock):
        if str(lock).endswith("run.lock") and calls:
            return None
        return real_acquire(lock)

    def wait(lock, **kwargs):
        waits.append(kwargs["wait_s"])
        return None

    monkeypatch.setattr(ocr.writer_lock, "acquire_run_lock", acquire)
    monkeypatch.setattr(ocr.writer_lock, "wait_run_lock", wait)
    assert ocr.run_pending(ledger, cfg)["deferred"] == 1
    assert len(calls) == 1 and waits == [5]


@pytest.mark.parametrize("case", ["generation", "source", "settings"])
def test_settle_validation_refusal_never_retries(setup, monkeypatch, case):
    ledger, cfg, pages, calls, _ = setup
    real_acquire = ocr.writer_lock.acquire_run_lock
    acquires, waits = [], []

    def acquire(lock):
        if str(lock).endswith("run.lock") and calls:
            acquires.append(lock)
        return real_acquire(lock)

    if case == "generation":
        monkeypatch.setattr(ocr.writer_lock, "updater_state", lambda: (False, 9 if calls else 1))
    elif case == "source":
        patched = ocr._runtime

        def runtime(*args):
            pages_out = patched(*args)
            ledger.db.execute("UPDATE attachments SET sha256='tampered'")
            ledger.db.commit()
            return pages_out

        monkeypatch.setattr(ocr, "_runtime", runtime)
    else:
        changed = {"attachment_ocr": {**cfg["attachment_ocr"], "executable": "/synthetic/other"}}
        monkeypatch.setattr(ocr, "load_config", lambda: cfg if not calls else changed)

    monkeypatch.setattr(ocr.writer_lock, "acquire_run_lock", acquire)
    monkeypatch.setattr(ocr.writer_lock, "wait_run_lock",
                        lambda *args, **kwargs: waits.append(kwargs["wait_s"]))
    result = ocr.run_pending(ledger, cfg, deadline=ocr.time.monotonic() + 30)
    assert result["deferred"] == 1 and len(acquires) == (1 if case == "source" else 0) and waits == []
    assert ledger.db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 0


@pytest.mark.parametrize("number", [ocr.signal.SIGTERM, ocr.signal.SIGHUP])
def test_parent_signal_kills_runtime_group_and_restores_handler(tmp_path, monkeypatch, number):
    old = ocr.signal.getsignal(number)
    killed = []
    process = SimpleNamespace(pid=1234, returncode=None)

    def wait(timeout):
        ocr.signal.getsignal(number)(number, None)

    process.wait = wait
    monkeypatch.setattr(ocr.subprocess, "Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr(ocr.os, "killpg", lambda *args: killed.append(args))
    monkeypatch.setattr(ocr, "reap_worker", lambda process: None)
    with pytest.raises(SystemExit) as caught:
        ocr._runtime("/synthetic/bin/yomitoku", tmp_path / "source.pdf", tmp_path / "out.json", 1, tmp_path / "hf")
    assert caught.value.code == 128 + number
    assert killed and ocr.signal.getsignal(number) == old


def test_bounded_scan_reaches_backfill_beyond_completed_prefix(setup):
    ledger, cfg, _, calls, _ = setup
    for aid in range(2, 601):
        ledger.db.execute("INSERT INTO attachments SELECT ?,message_id,state,sha256,bytes,local_path "
                          "FROM attachments WHERE attachment_id=1", (aid,))
    ledger.db.commit()
    # The first candidate stays priority; backfill cursor must advance independently.
    for _ in range(6):
        assert ocr.run_pending(ledger, cfg)["complete"] == 1
    assert len(calls) == 6
    cursor = json.loads((Path(ledger.path).parent / "attachment_ocr_cursor.json").read_text())
    assert cursor["after"] >= 3 and cursor["turn"] == 6


def test_priority_uses_active_patient_activity_before_archived(setup, monkeypatch):
    ledger, cfg, pages, _, _ = setup
    ledger.db.execute("UPDATE patients SET is_archived=1 WHERE project_id=20")
    ledger.db.execute("INSERT INTO patients VALUES(21,0,NULL,NULL)")
    ledger.db.execute("INSERT INTO messages VALUES(11,21,'full',NULL,'synthetic active',2)")
    ledger.db.execute("INSERT INTO attachments SELECT 2,11,state,sha256,bytes,local_path FROM attachments WHERE attachment_id=1")
    ledger.db.commit()
    monkeypatch.setattr(ocr, "_runtime", lambda *args: pages)
    assert ocr.run_pending(ledger, cfg)["complete"] == 1
    assert ocr.current(ledger.db, 2) and ocr.current(ledger.db, 1) is None


def test_backfill_cursor_advances_past_bounded_cached_prefix(setup, monkeypatch):
    ledger, cfg, pages, _, _ = setup
    monkeypatch.setattr(ocr, "_runtime", lambda *args: pages)
    ocr.run_pending(ledger, cfg)
    template = json.loads(ledger.db.execute("SELECT content FROM artifacts").fetchone()[0])
    for aid in range(2, 602):
        ledger.db.execute("INSERT INTO attachments SELECT ?,message_id,state,sha256,bytes,local_path "
                          "FROM attachments WHERE attachment_id=1", (aid,))
        if aid <= 600:
            doc = {**template, "attachment_id": aid}
            ledger.db.execute("INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at) "
                              "VALUES(?,20,10,?,'yomitoku',?,1)", (ocr.KIND, json.dumps(doc),
                                                                    json.dumps({"attachment_id": aid})))
    ledger.db.commit()
    for _ in range(6):
        ocr.run_pending(ledger, cfg)
    assert ocr.current(ledger.db, 601) is not None


def test_status_keeps_backoff_failure_until_success(setup, monkeypatch):
    ledger, cfg, pages, _, _ = setup

    def fail(*args):
        raise ValueError("synthetic failure")

    monkeypatch.setattr(ocr, "_runtime", fail)
    first = ocr.run_pending(ledger, cfg)
    assert first["pending_failed"] == 1 and first["queue_status"] == "known"
    assert first["failure_reason_counts"] == {"local_processing_failed": 1}
    assert first["exhausted_failed"] == 0
    backed_off = ocr.run_pending(ledger, cfg)
    assert backed_off["failed"] == 0 and backed_off["pending_failed"] == 1
    ledger.db.execute("UPDATE artifacts SET content=json_set(content,'$.next_try',0)")
    ledger.db.commit()
    monkeypatch.setattr(ocr, "_runtime", lambda *args: pages)
    for _ in range(3):
        recovered = ocr.run_pending(ledger, cfg)
        if recovered["complete"]:
            break
    assert recovered["complete"] == 1 and recovered["pending_failed"] == 0
    assert recovered["queue_status"] == "known"
    assert recovered["failure_reason_counts"] == {} and recovered["exhausted_failed"] == 0


def test_failure_diagnostics_keep_history_and_exhausted_attempts(setup, monkeypatch):
    ledger, cfg, _, _, _ = setup
    clock, calls = [1000], []

    def fail(*args):
        calls.append(clock[0])
        raise ValueError("engine_inference_failed")

    monkeypatch.setattr(ocr.time, "time", lambda: clock[0])
    monkeypatch.setattr(ocr, "_runtime", fail)
    for attempt in range(1, 4):
        for _ in range(3):
            result = ocr.run_pending(ledger, cfg)
            if result["failed"]:
                break
        assert result["failed"] == 1 and len(calls) == attempt
        assert result["pending_failed"] == 1
        assert result["failure_reason_counts"] == {"engine_inference_failed": 1}
        assert result["exhausted_failed"] == (1 if attempt == 3 else 0)
        assert ocr.run_pending(ledger, cfg)["failed"] == 0
        assert len(calls) == attempt
        clock[0] += 3601
    before = ledger.db.execute("SELECT * FROM artifacts ORDER BY artifact_id").fetchall()
    assert [json.loads(row["content"])["attempts"] for row in before] == [1, 2, 3]
    for _ in range(3):
        result = ocr.run_pending(ledger, cfg)
        assert result["failed"] == 0 and result["exhausted_failed"] == 1
    assert len(calls) == 3
    assert ledger.db.execute("SELECT * FROM artifacts ORDER BY artifact_id").fetchall() == before
    assert ocr.current(ledger.db, 1) is None
    last_at = before[-1]["created_at"]
    clock[0] = last_at + ocr.FAILURE_RETRY_S - 1
    for _ in range(3):
        assert ocr.run_pending(ledger, cfg)["failed"] == 0
    assert len(calls) == 3
    clock[0] += 1
    for _ in range(3):
        result = ocr.run_pending(ledger, cfg)
        if result["failed"]:
            break
    assert result["failed"] == 1 and result["exhausted_failed"] == 1
    assert len(calls) == 4
    after = ledger.db.execute("SELECT * FROM artifacts ORDER BY artifact_id").fetchall()
    assert after[:-1] == before
    assert json.loads(after[-1]["content"])["attempts"] == 3
    assert json.loads(after[-1]["content"])["next_try"] == clock[0] + ocr.FAILURE_RETRY_S
    for _ in range(3):
        assert ocr.run_pending(ledger, cfg)["failed"] == 0
    assert len(calls) == 4
    assert ocr.current(ledger.db, 1) is None


def test_input_limits_stop_daily_retry_until_manual_retry_or_contract_change(setup, monkeypatch):
    ledger, cfg, _, _, _ = setup
    clock, calls = [1000], []

    def fail(*args):
        calls.append(clock[0])
        raise ValueError("input_limits")

    monkeypatch.setattr(ocr.time, "time", lambda: clock[0])
    monkeypatch.setattr(ocr, "_runtime", fail)
    for attempt in range(1, 4):
        for _ in range(3):
            result = ocr.run_pending(ledger, cfg)
            if result["failed"]:
                break
        assert result["failed"] == 1 and len(calls) == attempt
        clock[0] += 3601
    rows = ledger.db.execute("SELECT created_at,content FROM artifacts ORDER BY artifact_id").fetchall()
    assert len(rows) == 3
    assert all(json.loads(row["content"])["input_limits_version"] == ocr.INPUT_LIMITS_VERSION for row in rows)
    clock[0] = rows[-1]["created_at"] + ocr.FAILURE_RETRY_S + 1
    for _ in range(3):
        assert ocr.run_pending(ledger, cfg)["failed"] == 0
    assert len(calls) == 3

    result = ocr.run_pending(ledger, cfg, retry_failed_before=clock[0])
    assert result["failed"] == 1 and len(calls) == 4
    clock[0] += ocr.FAILURE_RETRY_S + 1
    assert ocr.run_pending(ledger, cfg)["failed"] == 0
    assert len(calls) == 4

    monkeypatch.setattr(ocr, "RUNTIME_CONTRACT", "synthetic-contract-change")
    for _ in range(3):
        result = ocr.run_pending(ledger, cfg)
        if result["failed"]:
            break
    assert result["failed"] == 1
    assert len(calls) == 5


@pytest.mark.parametrize("state,reason,attempts", [
    ("failed", "synthetic_private_reason", True),
    ("unavailable", ["synthetic_private_reason"], 4),
])
def test_failure_diagnostics_omit_unknown_reason_and_unverified_attempts(setup, monkeypatch,
                                                                      state, reason, attempts):
    ledger, cfg, _, _, _ = setup
    monkeypatch.setattr(ocr, "_runtime", lambda *args: (_ for _ in ()).throw(ValueError("engine_failed")))
    assert ocr.run_pending(ledger, cfg)["failed"] == 1
    doc = json.loads(ledger.db.execute("SELECT content FROM artifacts").fetchone()[0])
    doc.update(state=state, reason=reason, attempts=attempts)
    raw = json.dumps(doc)
    ledger.db.execute("UPDATE artifacts SET content=?", (raw,))
    ledger.db.commit()
    result = ocr.run_pending(ledger, cfg)
    assert result["pending_failed"] == 1 and result["queue_status"] == "known"
    assert result["failure_reason_counts"] == {} and result["exhausted_failed"] == 0
    assert "synthetic_private" not in json.dumps(result)
    assert ledger.db.execute("SELECT content FROM artifacts").fetchall()[0][0] == raw
    assert ledger.db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 1


def test_failure_diagnostics_cover_only_the_bounded_queue_sample(setup, monkeypatch):
    ledger, cfg, _, _, _ = setup
    monkeypatch.setattr(ocr, "_runtime", lambda *args: (_ for _ in ()).throw(ValueError("engine_inference_failed")))
    assert ocr.run_pending(ledger, cfg)["failed"] == 1
    doc = json.loads(ledger.db.execute("SELECT content FROM artifacts").fetchone()[0])
    doc["attempts"] = 3
    ledger.db.execute("UPDATE artifacts SET content=?", (json.dumps(doc),))
    for aid in range(2, 258):
        ledger.db.execute("INSERT INTO attachments SELECT ?,message_id,state,sha256,bytes,local_path "
                          "FROM attachments WHERE attachment_id=1", (aid,))
        clone = {**doc, "attachment_id": aid,
                 "reason": "timeout" if aid == 257 else "engine_inference_failed"}
        ledger.db.execute("INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at) "
                          "VALUES(?,20,10,?,'yomitoku',?,1)",
                          (ocr.KIND, json.dumps(clone), json.dumps({"attachment_id": aid})))
    ledger.db.commit()
    changes = ledger.db.total_changes
    result = ocr.run_pending(ledger, cfg)
    assert result["failed"] == 0 and result["queue_status"] == "partial"
    assert result["pending_failed"] == result["exhausted_failed"] == 256
    assert result["failure_reason_counts"] == {"engine_inference_failed": 256}
    assert ledger.db.total_changes == changes


def test_queue_status_does_not_claim_unobserved_rows_have_no_failures(setup, monkeypatch):
    ledger, cfg, pages, _, _ = setup
    for aid in range(2, 258):
        ledger.db.execute("INSERT INTO attachments SELECT ?,message_id,state,sha256,bytes,local_path "
                          "FROM attachments WHERE attachment_id=1", (aid,))
    ledger.db.commit()
    monkeypatch.setattr(ocr, "_runtime", lambda *args: pages)
    result = ocr.run_pending(ledger, cfg)
    assert result["queue_status"] == "partial"


@pytest.mark.parametrize('available', [False, None])
def test_memory_refusal_never_starts_ocr_or_consumes_an_attempt(setup, monkeypatch, available):
    ledger, cfg, _, calls, _ = setup
    monkeypatch.setattr(extract_llm, '_context_memory_available', lambda: available)
    monkeypatch.setattr(extract_llm_resident, '_context_memory_available', extract_llm._context_memory_available)
    changes = ledger.db.total_changes
    result = ocr.run_pending(ledger, cfg)
    assert result['deferred'] == 1 and result['reason'] == 'memory_deferred'
    assert result['complete'] == result['failed'] == 0 and calls == []
    assert ledger.db.total_changes == changes
    assert ledger.db.execute('SELECT COUNT(*) FROM artifacts').fetchone()[0] == 0
    cursor = json.loads((Path(ledger.path).parent / 'attachment_ocr_cursor.json').read_text())
    assert cursor['offset'] == cursor['after'] == 0


@pytest.mark.parametrize("phase,code", [("load", 24), ("inference", 25), ("decode", 26)])
def test_bootstrap_failure_reports_only_fixed_phase(tmp_path, monkeypatch, phase, code):
    with pytest.raises(SystemExit) as failure:
        _bootstrap_pdf(tmp_path, monkeypatch, [""], image_pages=(0,), failure=phase)
    assert failure.value.code == code
    assert not (tmp_path / "result.json").exists()


@pytest.mark.parametrize("code,reason", [
    (24, "engine_load_failed"), (25, "engine_inference_failed"),
    (26, "input_decode_failed"), (1, "engine_failed"), (127, "engine_failed"),
    (-signal.SIGKILL, "engine_killed"), (-signal.SIGTERM, "engine_terminated"),
    (-signal.SIGHUP, "engine_terminated"), (-signal.SIGINT, "engine_terminated"),
    (-signal.SIGABRT, "engine_crashed"), (-signal.SIGSEGV, "engine_crashed"),
    (-99, "engine_failed"),
])
def test_runtime_failure_exit_maps_only_fixed_reason(tmp_path, monkeypatch, code, reason):
    process = SimpleNamespace(pid=1234, returncode=code, wait=lambda **kwargs: None)
    def popen(command, **kwargs):
        assert kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
        assert "(deny network*)" in command[2]
        return process
    monkeypatch.setattr(ocr.subprocess, "Popen", popen)
    monkeypatch.setattr(ocr.os, "killpg", lambda *args: None)
    with pytest.raises(ValueError, match="^" + reason + "$"):
        ocr._runtime("/synthetic/bin/yomitoku", tmp_path / "source.pdf", tmp_path / "out.json", 1, tmp_path / "hf")


def test_bootstrap_control_exception_is_not_mislabeled(tmp_path, monkeypatch):
    with pytest.raises(KeyboardInterrupt):
        _bootstrap_pdf(tmp_path, monkeypatch, [""], image_pages=(0,), failure="cancel")
    assert not (tmp_path / "result.json").exists()


@pytest.mark.parametrize("pixels,expected", [(1, 26), (40000001, 22)])
def test_bootstrap_image_decode_phase_checks_bounds_first(tmp_path, monkeypatch, pixels, expected):
    import importlib.metadata
    loaded = []
    class Image:
        width, height, n_frames = pixels, 1, 1
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def load(self):
            loaded.append(True)
            raise OSError("synthetic_private_image_path")
    monkeypatch.setattr(importlib.metadata, "version", lambda name: ocr.ENGINE_VERSION)
    monkeypatch.setitem(sys.modules, "PIL", SimpleNamespace(Image=SimpleNamespace(open=lambda path: Image())))
    monkeypatch.setitem(sys.modules, "resource", SimpleNamespace(RLIMIT_FSIZE=1, RLIMIT_CORE=2, setrlimit=lambda *args: None))
    monkeypatch.setattr(sys, "argv", ["bootstrap", str(tmp_path / "source.jpg"), str(tmp_path / "result.json")])
    with pytest.raises(SystemExit) as failure:
        exec(compile(ocr._BOOTSTRAP, "synthetic-image-bootstrap", "exec"), {})
    assert failure.value.code == expected
    assert loaded == ([True] if pixels == 1 else [])
    assert not (tmp_path / "result.json").exists()


def test_daily_failure_retry_adopts_only_verified_new_result(setup, monkeypatch):
    ledger, cfg, pages, calls, _ = setup
    runtime = ocr._runtime
    clock = [1000]
    monkeypatch.setattr(ocr.time, "time", lambda: clock[0])
    monkeypatch.setattr(ocr, "_runtime", lambda *args: (_ for _ in ()).throw(ValueError("timeout")))
    for _ in range(3):
        for _ in range(3):
            if ocr.run_pending(ledger, cfg)["failed"]:
                break
        clock[0] += 3601
    before = ledger.db.execute("SELECT * FROM artifacts ORDER BY artifact_id").fetchall()
    clock[0] = before[-1]["created_at"] + ocr.FAILURE_RETRY_S
    monkeypatch.setattr(ocr, "_runtime", runtime)
    for _ in range(3):
        result = ocr.run_pending(ledger, cfg)
        if result["complete"]:
            break
    assert result["complete"] == 1 and len(calls) == 1
    assert ocr.current(ledger.db, 1)["pages"] == pages
    assert ledger.db.execute("SELECT * FROM artifacts ORDER BY artifact_id").fetchall()[:-1] == before
    clock[0] += 3 * ocr.FAILURE_RETRY_S
    for _ in range(3):
        assert ocr.run_pending(ledger, cfg)["complete"] == 0
    assert len(calls) == 1


@pytest.mark.parametrize("recorded_at", [None, True, -1, float("inf"), float("nan"), "1000", 10**1000])
def test_daily_retry_rejects_unverified_record_time(setup, monkeypatch, recorded_at):
    ledger, _, _, _, _ = setup
    source = ocr._source(ledger.db, 1)
    doc = {"schema": ocr.SCHEMA, "runtime_contract": ocr.RUNTIME_CONTRACT,
           "attachment_id": 1, "input_sha256": source["sha256"], "input_bytes": source["bytes"],
           "state": "failed", "attempts": 3, "next_try": 0, "_recorded_at": recorded_at}
    monkeypatch.setattr(ocr.time, "time", lambda: 1e9)
    assert not ocr._due(doc, source)


def test_explicit_retry_cutoff_reprocesses_failed_attachment_once_without_overwriting_history(setup, monkeypatch):
    ledger, cfg, _, _, _ = setup
    clock, calls = [1000], []
    monkeypatch.setattr(ocr.time, 'time', lambda: clock[0])
    def fail(*args):
        calls.append(clock[0])
        raise ValueError('engine_inference_failed')
    monkeypatch.setattr(ocr, '_runtime', fail)
    assert ocr.run_pending(ledger, cfg)['failed'] == 1
    before = ledger.db.execute('SELECT * FROM artifacts ORDER BY artifact_id').fetchall()
    clock[0] = 1100
    assert ocr.run_pending(ledger, cfg)['failed'] == 0
    for _ in range(3):
        result = ocr.run_pending(ledger, cfg, retry_failed_before=1100)
        if result['failed']:
            break
    assert result['failed'] == 1 and len(calls) == 2
    for _ in range(3):
        assert ocr.run_pending(ledger, cfg, retry_failed_before=1100)['failed'] == 0
    assert len(calls) == 2
    assert ledger.db.execute('SELECT * FROM artifacts ORDER BY artifact_id').fetchall()[:-1] == before


def test_explicit_retry_never_reopens_a_successful_result(setup):
    ledger, cfg, _, calls, _ = setup
    assert ocr.run_pending(ledger, cfg)['complete'] == 1
    for _ in range(3):
        assert ocr.run_pending(ledger, cfg, retry_failed_before=10**1000)['complete'] == 0
    assert len(calls) == 1


def test_a_deeply_nested_runtime_output_is_one_failed_attachment_not_a_stuck_queue(setup, monkeypatch):
    # The sandboxed engine writes this file: nesting past the parser's depth
    # raised out of run_pending before the cursor advanced, so every later
    # run hit the same attachment again and nothing behind it was read.
    led, cfg, _, _, _ = setup
    nested = (b'{"engine_version": "' + ocr.ENGINE_VERSION.encode() + b'", "pages": '
              + b"[" * 1_000_000 + b"]" * 1_000_000 + b"}")
    assert len(nested) <= ocr.MAX_OUTPUT            # an output the size limit lets through
    with pytest.raises(ValueError, match="^output_schema$"):
        ocr._parse_output(nested)
    monkeypatch.setattr(ocr, "_runtime", lambda *args: ocr._parse_output(nested))
    assert ocr.run_pending(led, cfg)["failed"] == 1
    row = led.db.execute("SELECT content FROM artifacts WHERE kind=?", (ocr.KIND,)).fetchone()[0]
    assert json.loads(row)["state"] == "failed" and json.loads(row)["reason"] == "output_schema"
    assert json.loads(row)["attempts"] == 1 and json.loads(row)["pages"] == []
