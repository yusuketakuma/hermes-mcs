"""Synthetic deadline deferral preserves source fences and transaction ownership."""

import rollup_builder
import rollup_source_pages
from contextlib import closing
import sqlite3

import pytest

import rollup
import rollup_scan
import rollup_source_signature
from test_inference_v1_rollup import _seed


def _stored(ledger):
    return [tuple(row) for row in ledger.db.execute(
        "SELECT artifact_id,content,meta FROM artifacts WHERE kind=? ORDER BY artifact_id", (rollup_builder.KIND,))]


def test_expired_scan_keeps_every_unvisited_patient_unknown(tmp_path, monkeypatch):
    with closing(_seed(tmp_path)) as ledger:
        ledger.ensure_patient(2)
        monkeypatch.setattr(rollup_source_pages.time, "monotonic", lambda: 10)
        monkeypatch.setattr(rollup_scan, "_dirty_project_snapshot", lambda *a, **k: pytest.fail("expired scan"))
        scan = rollup_scan.scan_dirty_projects(ledger, deadline=10)
        assert scan.dirty == () and scan.unknown == (1, 2) and scan.incomplete
        assert dict(scan.unknown_reasons) == {"deadline": 2}
        assert not ledger.db.in_transaction


def test_scan_that_crosses_deadline_does_not_mark_partial_check_clean(tmp_path, monkeypatch):
    with closing(_seed(tmp_path)) as ledger:
        ledger.ensure_patient(2)
        clock = [0]
        monkeypatch.setattr(rollup_source_pages.time, "monotonic", lambda: clock[0])
        def slow(*args, **kwargs):
            clock[0] = 10
            return False
        monkeypatch.setattr(rollup_scan, "_dirty_project_snapshot", slow)
        scan = rollup_scan.scan_dirty_projects(ledger, deadline=5)
        assert scan.unknown == (1, 2) and scan.incomplete and scan.dirty == ()
        assert dict(scan.unknown_reasons) == {"deadline": 2}


def test_recheck_deadline_keeps_unconfirmed_clean_patients_unknown(tmp_path, monkeypatch):
    with closing(_seed(tmp_path)) as ledger:
        ledger.ensure_patient(2)
        ledger.db.execute("CREATE TABLE synthetic_marker(value INTEGER)")
        ledger.db.commit()
        clock, calls = [0], []
        monkeypatch.setattr(rollup_source_pages.time, "monotonic", lambda: clock[0])
        def probe(*args, **kwargs):
            calls.append(True)
            if len(calls) == 1:
                with sqlite3.connect(ledger.db.execute("PRAGMA database_list").fetchone()[2]) as other:
                    other.execute("INSERT INTO synthetic_marker VALUES(1)")
            if len(calls) == 3:
                clock[0] = 10
            return False
        monkeypatch.setattr(rollup_scan, "_dirty_project_snapshot", probe)
        scan = rollup_scan.scan_dirty_projects(ledger, deadline=5)
        assert scan.unknown == (1, 2) and scan.incomplete and scan.rechecked == 1
        assert dict(scan.unknown_reasons) == {"deadline": 2}
        assert not ledger.db.in_transaction


def test_rebuild_after_build_deadline_writes_nothing_and_keeps_remaining_work(tmp_path, monkeypatch):
    with closing(_seed(tmp_path)) as ledger:
        ledger.ensure_patient(2)
        rollup.rebuild(ledger, 1)
        before = _stored(ledger)
        real = rollup.build_rollup
        clock = [0]
        monkeypatch.setattr(rollup_source_pages.time, "monotonic", lambda: clock[0])
        def slow(*args, **kwargs):
            result = real(*args, **kwargs)
            clock[0] = 10
            return result
        monkeypatch.setattr(rollup, "build_rollup", slow)
        unknown, reasons = [], {}
        assert rollup.rebuild_many(ledger, [1, 2], deadline=5, source_unknown=unknown,
                                   source_unknown_reasons=reasons) == 0
        assert unknown == [1, 2] and _stored(ledger) == before
        assert reasons == {"deadline": 2}
        assert not ledger.db.in_transaction


def test_rebuild_mixed_unverified_and_deadline_preserves_legacy_unknown_list(tmp_path, monkeypatch):
    with closing(_seed(tmp_path)) as ledger:
        clock = [0]
        monkeypatch.setattr(rollup_source_pages.time, "monotonic", lambda: clock[0])

        def unverified(*args, **kwargs):
            clock[0] = 10
            raise rollup_builder.RollupSourceUnverified("SYNTHETIC_PRIVATE_ERROR")

        monkeypatch.setattr(rollup, "rebuild", unverified)
        unknown, reasons = [], {}
        assert rollup.rebuild_many(ledger, [1, 2, 3], deadline=5, source_unknown=unknown,
                                   source_unknown_reasons=reasons) == 0
        assert unknown == [1, 2, 3]
        assert reasons == {"source_unverified": 1, "deadline": 2}
        assert "SYNTHETIC_PRIVATE_ERROR" not in str(reasons)
        assert not ledger.db.in_transaction


def test_deadline_after_epoch_write_rolls_back_entire_rollup(tmp_path, monkeypatch):
    with closing(_seed(tmp_path)) as ledger:
        clock = [0]
        real = ledger.bump_inference_analysis_epoch_tx
        monkeypatch.setattr(rollup_source_pages.time, "monotonic", lambda: clock[0])
        def expire(*args, **kwargs):
            real(*args, **kwargs)
            clock[0] = 10
        monkeypatch.setattr(ledger, "bump_inference_analysis_epoch_tx", expire)
        with pytest.raises(rollup_source_pages.RollupDeadlineExceeded):
            rollup.rebuild(ledger, 1, deadline=5)
        assert _stored(ledger) == [] and not ledger.db.in_transaction


@pytest.mark.parametrize("target_changes", [False, True])
def test_external_commit_rejects_only_changed_patient_inputs(tmp_path, monkeypatch, target_changes):
    with closing(_seed(tmp_path)) as ledger:
        ledger.db.execute("CREATE TABLE synthetic_marker(value INTEGER)")
        ledger.db.commit()
        real = rollup.build_rollup
        def change(*args, **kwargs):
            result = real(*args, **kwargs)
            with sqlite3.connect(ledger.db.execute("PRAGMA database_list").fetchone()[2]) as other:
                if target_changes:
                    other.execute("UPDATE messages SET body_text='完全合成の訂正' WHERE message_id=1")
                else:
                    other.execute("INSERT INTO synthetic_marker VALUES(1)")
            return result
        monkeypatch.setattr(rollup, "build_rollup", change)
        monkeypatch.setattr(rollup_source_pages.time, "monotonic", lambda: 0)
        if target_changes:
            with pytest.raises(rollup_builder.RollupSourceChanged):
                rollup.rebuild(ledger, 1, deadline=5)
            assert _stored(ledger) == []
        else:
            assert rollup.rebuild(ledger, 1, deadline=5) > 0
            assert len(_stored(ledger)) == 1
        assert not ledger.db.in_transaction


def test_normal_rebuild_completes_within_budget(tmp_path, monkeypatch):
    with closing(_seed(tmp_path)) as ledger:
        monkeypatch.setattr(rollup_source_pages.time, "monotonic", lambda: 0)
        unknown = []
        assert rollup.rebuild_many(ledger, [1], deadline=5, source_unknown=unknown) == 1
        assert len(_stored(ledger)) == 1 and unknown == [] and not ledger.db.in_transaction


def test_deadline_does_not_end_borrowed_transaction_or_replace_progress_handler(tmp_path, monkeypatch):
    with closing(_seed(tmp_path)) as ledger:
        ledger.db.execute("UPDATE patients SET fetch_reason='synthetic-pending' WHERE project_id=1")
        calls = []
        ledger.db.set_progress_handler(lambda: calls.append(True) or 0, 1)
        monkeypatch.setattr(rollup_source_pages.time, "monotonic", lambda: 10)
        with pytest.raises(rollup_source_pages.RollupDeadlineExceeded):
            rollup.build_rollup(ledger.db, 1, deadline=5)
        assert ledger.db.in_transaction
        calls.clear()
        ledger.db.execute("SELECT count(*) FROM messages").fetchone()
        assert calls
        ledger.db.set_progress_handler(None, 0)
        ledger.db.rollback()
        assert ledger.db.execute("SELECT fetch_reason FROM patients WHERE project_id=1").fetchone()[0] is None


@pytest.mark.parametrize("kind", ["body", "extraction"])
def test_streamed_source_signature_checks_deadline(tmp_path, monkeypatch, kind):
    with closing(_seed(tmp_path)) as ledger:
        if kind == "extraction":
            ledger.artifact_add("extract_llm", "x" * 70000, project_id=1, message_id=1)
        monkeypatch.setattr(rollup_source_pages.time, "monotonic", lambda: 10)
        with pytest.raises(rollup_source_pages.RollupDeadlineExceeded):
            if kind == "body":
                rollup_source_signature._body_source_fingerprint(ledger.db, 1, "text", deadline=5)
            else:
                rollup_source_signature._extraction_source_signature(ledger.db, 1, deadline=5)
        assert not ledger.db.in_transaction


def test_default_build_preserves_legacy_page_reader_call_contract(tmp_path, monkeypatch):
    with closing(_seed(tmp_path)) as ledger:
        original = rollup_source_pages._rollup_source_pages
        calls = []
        def legacy(db, pid, cursor, first_page, cfg, *, html_available):
            calls.append(True)
            yield from original(db, pid, cursor, first_page, cfg, html_available=html_available)
        monkeypatch.setattr(rollup_builder, "_rollup_source_pages", legacy)
        assert rollup.build_rollup(ledger.db, 1)["msg_count"] == 1
        assert calls == [True] and not ledger.db.in_transaction
