"""Prove, approve and permit the local rebuild of paid reextract units whose answer was never stored.

A unit qualifies only when its whole retained cloud history (every model and unit key of
the message) verifies, every reservation predates input binding (the key is absent) and
settled as exactly one successful HTTP 200 result whose stored answer is the empty object,
no checkpoint row of any model, generation or state is left (a frame alone is an input and
does not count), and no valid material final exists. A human approves a bounded bundle of such units; the approval
grants a local attempt from the current source only, never a cloud send, reservation or
change to accounting.

Limit: retention writes its prune mark in the deleting transaction, so a database without
the mark has never pruned usage rows through that path; any mark at all fails closed, so
once retention has pruned, no further unit can be approved and every existing approval
turns into PROOF_CHANGED. A deletion outside that
maintenance path leaves no evidence and cannot be ruled out.

Not a per-wire check: the permit is re-proved before every local call (first, repair, split)
and inside every checkpoint and adoption transaction, but the local backend's own format probe
and degrade retries after that guard are not individually re-checked. The local result is
bound by the existing source/context/frame/piece/leaf proofs, not by a request fingerprint.
"""
import contextlib
from contextlib import contextmanager
import os
import re
import sqlite3
import time
from types import SimpleNamespace

import cloud_policy
import cloud_request_guard
import cloud_usage_tally
import inference_dependency_loss
import inference_version as inference
import mcs_queries
from extract_llm_context import _context_contract
from extract_llm_qc import _current, pending_pred
from extract_llm_source_contract import KIND, UPGRADE_KIND, _INFERENCE_VERSION
from extraction_predicates import json_or_null
from mcs_util import payload_hash, strict_json, valid_hash, valid_text
import sql_deadline

# Proposed initial bundle size. Raise it only with dry-run evidence that a bundle of
# the new size verifies every unit's whole history inside APPROVE_SECONDS.
BUNDLE_LIMIT = 20
# The approval's re-verification budget inside the writer transaction, chosen below the
# resident workers' 3-second lock wait. Not a hard wall-time bound: SQL is interrupted at the
# deadline, but Python JSON/hash work between statements is not, so the final check rejects a
# bundle that finished late instead of guaranteeing the workers were never kept waiting.
APPROVE_SECONDS = 2.0
COMMAND = 'ops.cloud_local_rebuild_approve'
RECEIPT_KIND = 'cloud_local_rebuild_approval'
PLAN_SCHEMA = 'cloud_local_rebuild_plan_v2'
ROUTE = 'reextract'
# Why a candidate is not eligible (fixed set; never identifiers or values).
EXCLUSIONS = frozenset({
    'source_missing', 'already_current', 'not_pending', 'tally_invalid', 'history_pruned',
    'no_history', 'receipt_inconsistent', 'binding_present', 'disposition', 'result_missing',
    'not_success', 'answer_stored', 'checkpoint_present', 'unverified'})
# What a unit's approval means right now (permit). Only ACTIVE allows local work.
UNAPPROVED, ACTIVE, ADOPTED = 'unapproved', 'active', 'adopted'
PROOF_CHANGED, UNVERIFIED = 'local_rebuild_proof_changed', 'local_rebuild_unverified'
PERMIT_STATES = frozenset({UNAPPROVED, ACTIVE, ADOPTED, PROOF_CHANGED, UNVERIFIED})
# Contracts that may appear on an existing approval. The current contract must stay in this
# tuple even when extraction inputs change: the test pins it, so the author must keep the
# previous value here instead of invalidating every already approved rebuild.
_APPROVED_CONTRACTS = (
    '1319bc783559cfddf3d5d51e633ba8d00beef97cba7a02fcd9186a71793b530c',  # v1.3.3
    '1319c85df396a347e8ce623129212b53cfbf71ed91095905a424a8c07c21740b',  # v1.3.2
    '88b7f0dd6ac7a73e1f8185ec19108889592e60f805d41758be3ccb3476653f92',  # v1.3.1
    '5e0fbf99023ecc18e1d005c0d591ab1e6435aa82907da1885c011d263ee862c2',  # v1.3.0
    '5659ec26c1dbf34d07cbd876c04ae77ea67826aa9b38e862b9a1184ef38c6e46',  # v1.2.1
)


def _approval_contracts():
    return frozenset(_APPROVED_CONTRACTS)


# The states whose unit runs under its approval's own local guards and tag: an adopted unit that
# QC, a human report or a thin retry makes pending again is re-processed the same way.
RUNNABLE = frozenset({ACTIVE, ADOPTED})
_USAGE_KINDS = ('cloud_usage_reserve', 'cloud_usage_result', 'cloud_usage_disposition')


_ABSENT = object()


class _Excluded(Exception):
    pass


def _message(db, project_id, message_id):
    row = db.execute("SELECT * FROM messages WHERE project_id=? AND message_id=?",
                     (project_id, message_id)).fetchone()
    return dict(row) if row is not None else None


def _selected_final(db, row):
    """The final every reader selects for this message (the progress/material contract's row)."""
    return db.execute(
        "SELECT artifact_id,meta FROM artifacts WHERE kind=? AND message_id=? AND (project_id IS NULL OR project_id=?) AND "
        + inference.current_meta_pred("meta", target=_INFERENCE_VERSION)
        + " AND COALESCE(json_extract(" + json_or_null("meta") + ",'$.invalidated'),0)=0 "
        "ORDER BY artifact_id DESC LIMIT 1", (KIND, row["message_id"], row["project_id"])).fetchone()


def _valid_material(db, row):
    final = _selected_final(db, row)
    return final is not None and mcs_queries.selected_artifact_proof_valid(db, final[0], material=True)


def _chunk_tags(db, row):
    """The local_rebuild tag of every raw checkpoint row of the message (every model, generation
    and invalidated state, quality repair started/origin records included); None when untagged.
    A reader's empty answer is never taken as absence: the raw rows decide."""
    tags = []
    for (raw,) in db.execute("SELECT meta FROM artifacts WHERE kind='extract_llm_chunk' AND project_id=? "
                             "AND message_id=? ORDER BY artifact_id", (row["project_id"], row["message_id"])):
        try:
            meta = strict_json(raw) if isinstance(raw, str) else None
        except (ValueError, TypeError, RecursionError):
            meta = None
        tags.append(meta.get('local_rebuild') if type(meta) is dict else None)
    return tags


def _hold_tags(db, row):
    """The local_rebuild tag of every tagged retention-hold receipt of the message.
    Malformed tagged meta is evidence of interference, so it reads as None."""
    tags = []
    for (raw,) in db.execute("SELECT meta FROM artifacts WHERE kind=? AND project_id=? "
                             "AND message_id=? AND instr(COALESCE(meta,''),'\"local_rebuild\"')>0 "
                             "ORDER BY artifact_id", (UPGRADE_KIND, row["project_id"], row["message_id"])):
        try:
            meta = strict_json(raw) if isinstance(raw, str) else None
        except (ValueError, TypeError, RecursionError):
            meta = None
        tags.append(meta.get('local_rebuild') if type(meta) is dict else None)
    return tags


def _work_left(db, row, stop):
    """Initial eligibility: no checkpoint row of any kind is left. A frame alone is an input, not
    work, and never excludes."""
    if _chunk_tags(db, row):
        raise _Excluded('checkpoint_present')


def _tally_valid(ledger, stop=()):
    """The month's accounting tally verifies; checked once per dry run, approval or permit."""
    try:
        return not cloud_usage_tally._tally(ledger).invalid
    except stop:
        raise
    except (cloud_policy.AnthropicError, ArithmeticError, ValueError, TypeError, KeyError):
        return False


def _history_pruned(db):
    """Any prune mark (or an unreadable one) fails closed; no mark means never pruned."""
    return db.execute("SELECT 1 FROM artifacts WHERE kind=? LIMIT 1",
                      (cloud_policy.PRUNE_MARK_KIND,)).fetchone() is not None


def _check_unit(ledger, project_id, message_id, stop=()):
    """-> (source_binding, history digest); raises _Excluded(reason). The caller has already
    verified the tally; `stop` are the reader's limit errors, never classified as a reason."""
    db = ledger.db
    row = _message(db, project_id, message_id)
    binding = inference_dependency_loss.source_binding(db, project_id, message_id)
    if row is None or not isinstance(binding, str) or not binding:
        raise _Excluded('source_missing')
    if _valid_material(db, row) or _current(ledger, message_id, row["content_hash"]):
        raise _Excluded('already_current')
    # A published v4 projection closes ordinary legacy extraction, but it does not
    # settle the paid reextract unit this human-approved local rebuild exists to close.
    pending = db.execute(f"SELECT ({pending_pred(db, include_projection=False, include_protected_holds=False)}) "
                         "FROM messages m WHERE m.project_id=? AND m.message_id=?",
                         (project_id, message_id)).fetchone()
    if pending is None or not pending[0]:
        raise _Excluded('not_pending')
    _work_left(db, row, stop)
    return binding, _history_proof(ledger, project_id, message_id, stop)


def _history_proof(ledger, project_id, message_id, stop=()):
    """The usage-history proof alone (shared by eligibility and every later re-check): -> digest
    of the message's reextract usage rows; raises _Excluded(reason). The caller verified the tally."""
    db = ledger.db
    with cloud_policy._accounting_snapshot(db):
        if _history_pruned(db):
            raise _Excluded('history_pruned')
        try:
            rows = cloud_request_guard._verified_request_history(
                ledger, route=ROUTE, project_id=project_id, message_id=message_id, unit_key=str(message_id))
        except cloud_policy.AnthropicError:
            raise _Excluded('receipt_inconsistent') from None
        if not rows:
            raise _Excluded('no_history')
        history = db.execute(
            "SELECT artifact_id,kind,project_id,message_id,model,meta,created_at FROM artifacts "
            "WHERE kind IN (?,?,?) "
            "AND project_id=? AND message_id IS ? ORDER BY artifact_id",
            (*_USAGE_KINDS, project_id, message_id)).fetchall()
        results, discarded, routes, proven, foreign = {}, set(), {}, [], {}
        contents = {}

        def content(item):
            artifact_id = item['artifact_id']
            if artifact_id not in contents:
                row = db.execute("SELECT content FROM artifacts WHERE artifact_id=?",
                                 (artifact_id,)).fetchone()
                if row is None:
                    raise _Excluded('receipt_inconsistent')
                contents[artifact_id] = row['content']
            return contents[artifact_id]
        try:
            # Every raw usage row is attributed through its own reservation: reextract rows (every
            # model, unit key, piece and repair) form the proof; rows that link to another route's
            # valid reservation are outside it; an unknown route, a broken reservation or an
            # orphan result/disposition fails closed instead of being filtered away.
            for item in history:
                if item['kind'] != 'cloud_usage_reserve':
                    continue
                meta = cloud_policy._receipt_meta(item['meta'])
                rid, route = meta.get('reservation_id'), meta.get('route')
                if (not isinstance(rid, str) or re.fullmatch(r'[0-9a-f]{32}', rid) is None
                        or route not in cloud_policy.ROUTES or rid in routes):
                    raise _Excluded('receipt_inconsistent')
                routes[rid] = route
                if route == ROUTE:
                    proven.append(item)
                else:
                    foreign[rid] = (meta, item, [])
            for item in history:
                if item['kind'] == 'cloud_usage_reserve':
                    continue
                meta = cloud_policy._receipt_meta(item['meta'])
                rid = meta.get('reservation_id')
                if not isinstance(rid, str) or rid not in routes:
                    raise _Excluded('receipt_inconsistent')   # an orphan or malformed row is never ignored
                if routes[rid] != ROUTE:
                    if item['kind'] == 'cloud_usage_result':
                        foreign[rid][2].append((meta, item))
                    continue
                proven.append(item)
                if item['kind'] == 'cloud_usage_disposition':
                    discarded.add(rid)
                else:
                    results.setdefault(rid, []).append((meta, item))
            for item in rows:
                reservation = cloud_policy._receipt_meta(item['meta'])
                if reservation.get('route') != ROUTE:
                    raise _Excluded('receipt_inconsistent')
                if 'input_binding' in reservation:
                    raise _Excluded('binding_present')
                fingerprint = reservation.get('logical_request_fp', _ABSENT)
                if fingerprint is not _ABSENT and not valid_hash(fingerprint):
                    raise _Excluded('receipt_inconsistent')   # an explicit null or malformed fp is not absent
                rid = reservation['reservation_id']
                if rid in discarded:
                    raise _Excluded('disposition')
                matches = results.get(rid, [])
                if not matches:
                    raise _Excluded('result_missing')
                if len(matches) != 1:
                    raise _Excluded('receipt_inconsistent')
                maximum = cloud_policy._reserve_valid(reservation, item)
                _, settled = cloud_policy._settled(reservation, maximum, matches)
                result, result_row = matches[0]
                if result.get('disposition'):
                    raise _Excluded('disposition')
                if not (settled and result.get('http_class') == 'http_200'
                        and result.get('usage') is not None and result.get('error_kind') is None):
                    raise _Excluded('not_success')
                raw = content(result_row)
                answer = strict_json(raw) if isinstance(raw, str) else None
                if type(answer) is not dict:
                    raise _Excluded('receipt_inconsistent')
                if answer:
                    raise _Excluded('answer_stored')
            # Another route's rows are left out only once they verify as that route's accounting:
            # each row parses and links to a reservation id of a valid route, the reservation passes
            # _reserve_valid and its results _settled as a set. Its dispositions are only linked,
            # never settled here, and whether that other send settled never changes this proof.
            for meta, item, linked in foreign.values():
                maximum = cloud_policy._reserve_valid(meta, item)
                if linked:
                    cloud_policy._settled(meta, maximum, linked)
        except (_Excluded, *stop):
            raise
        except (cloud_policy.AnthropicError, ArithmeticError, ValueError, TypeError, KeyError, RecursionError):
            raise _Excluded('receipt_inconsistent') from None
        digest = payload_hash([[item['artifact_id'], item['kind'], item['model'], item['meta'], content(item)]
                               for item in sorted(proven, key=lambda item: item['artifact_id'])])
    return digest


def unit_proof(ledger, project_id, message_id, stop=()):
    """-> {'project_id','message_id','source_binding','contract','proof'} or raise ValueError(reason).
    Verify the tally first (_tally_valid); `stop` errors propagate unclassified."""
    try:
        binding, digest = _check_unit(ledger, project_id, message_id, stop)
    except _Excluded as excluded:
        raise ValueError(excluded.args[0]) from None
    return {'project_id': project_id, 'message_id': message_id, 'source_binding': binding,
            'contract': _context_contract(), 'proof': digest}


def _candidates(db):
    """Messages with a reextract reservation that predates input binding (key absent)."""
    return db.execute(
        "SELECT DISTINCT project_id,message_id FROM artifacts WHERE kind='cloud_usage_reserve' "
        "AND typeof(project_id)='integer' AND typeof(message_id)='integer' AND CASE WHEN json_valid(meta) "
        "THEN json_extract(meta,'$.route')=? AND json_type(meta,'$.input_binding') IS NULL END "
        "ORDER BY message_id DESC, project_id DESC", (ROUTE,)).fetchall()


def preview(ledger, *, limit=BUNDLE_LIMIT, after=None, stop=(sqlite3.OperationalError,), tally_reader=None):
    """Read-only dry run: counts with fixed exclusion reasons and one bundle plan.

    Candidates are examined newest first, below ``after`` (the previous run's ``next_after``)
    when given, and the run stops as soon as the bundle holds ``limit`` units: the counts then
    cover the examined candidates only (state ``bundle_full``). The caller's reader enforces the
    deadline and budget and names its limit errors in `stop`; hitting one leaves the rest
    unverified (never eligible), the preview partial and ``stopped_at`` naming the stage.
    ``tally_reader``, when given, is the caller's context for the single month-tally check (the
    CLI's own finite tally budget); it is entered exactly once per preview."""
    if type(limit) is not int or not 1 <= limit <= BUNDLE_LIMIT:
        raise ValueError('local_rebuild_limit_invalid')
    if after is not None and (type(after) is not int or after <= 0):
        raise ValueError('local_rebuild_after_invalid')
    db = ledger.db
    excluded = dict.fromkeys(sorted(EXCLUSIONS), 0)
    approved = dict.fromkeys(sorted(PERMIT_STATES - {UNAPPROVED}), 0)
    units, rows, done, eligible, state, stage, last = [], [], 0, 0, 'complete', 'approvals', None
    stop = tuple(stop) + (sqlite3.OperationalError,)
    try:
        approvals = approved_units(db)
        stage = 'candidates'
        rows = [row for row in _candidates(db) if after is None or row[1] < after]
        stage = 'tally'
        with (tally_reader() if tally_reader is not None else contextlib.nullcontext()):
            tally = _tally_valid(ledger, stop)
        stage = 'history'
        for project_id, message_id in rows:
            # Stop only between message ids: messages.message_id is the table's primary key, so a
            # message id can add at most one unit, and every candidate row sharing it is examined
            # in this run; the next run's `after` (a message id) then never splits a group.
            if len(units) >= limit and message_id != last:
                state = 'bundle_full'
                break
            try:
                if not tally:
                    raise ValueError('tally_invalid')
                if (project_id, message_id) in approvals:
                    # an approved unit is never offered again, whatever its state (no re-approval)
                    approved[_approval_state(ledger, project_id, message_id, approvals, stop, tally=tally)] += 1
                else:
                    proof = unit_proof(ledger, project_id, message_id, stop)
                    if len(units) >= limit:     # a second unit for one message id breaks the key
                        raise ValueError('receipt_inconsistent')
                    units.append(proof)
                    eligible += 1
            except stop:
                raise
            except ValueError as error:
                excluded[str(error) if str(error) in EXCLUSIONS else 'receipt_inconsistent'] += 1
            done += 1
            last = message_id
    except stop:
        # the reader's deadline or budget interrupted: the rest stays unverified, never eligible
        state = 'partial'
        excluded['unverified'] += len(rows) - done
    plan = None
    if units and state != 'partial':   # a partial read never yields a plan (no partial approval)
        plan = {'schema': PLAN_SCHEMA, 'database': _database_identity(db), 'units': units}
        plan['bundle_digest'] = _bundle_digest(plan)
    return {'state': state, 'candidates': len(rows), 'examined': done, 'eligible': eligible,
            'excluded': excluded, 'approved': approved, 'bundle_limit': BUNDLE_LIMIT,
            'stopped_at': stage if state == 'partial' else None,
            'next_after': last if state == 'bundle_full' else None, 'plan': plan}


def _bundle_digest(plan):
    return payload_hash({key: plan[key] for key in ('schema', 'database', 'units')})


def _database_identity(db):
    path = db.execute('PRAGMA database_list').fetchone()[2]
    if not path:
        raise ValueError('local_rebuild_database_unverified')
    stat = os.stat(path)
    return [stat.st_dev, stat.st_ino]


def _same_database(db, recorded):
    """The recorded [st_dev, st_ino] names this file: a replaced or copied database has a new
    inode, while a reboot or remount only renumbers st_dev, which is therefore not compared."""
    return _database_identity(db)[1] == recorded[1]


def _valid_unit(unit):
    return (type(unit) is dict and set(unit) == {'project_id', 'message_id', 'source_binding', 'contract', 'proof'}
            and type(unit['project_id']) is int and unit['project_id'] > 0
            and type(unit['message_id']) is int and unit['message_id'] > 0
            and isinstance(unit['source_binding'], str) and 0 < len(unit['source_binding']) <= 128
            and valid_hash(unit['contract']) and valid_hash(unit['proof']))


def valid_plan(plan):
    if (type(plan) is not dict or set(plan) != {'schema', 'database', 'units', 'bundle_digest'}
            or plan['schema'] != PLAN_SCHEMA or type(plan['units']) is not list
            or not 1 <= len(plan['units']) <= BUNDLE_LIMIT
            or not all(_valid_unit(unit) for unit in plan['units'])
            or type(plan['database']) is not list or len(plan['database']) != 2
            or not all(type(value) is int for value in plan['database'])):
        return False
    keys = [(unit['project_id'], unit['message_id']) for unit in plan['units']]
    return len(set(keys)) == len(keys) and plan['bundle_digest'] == _bundle_digest(plan)


def validate_operation(req, base):
    """Operation rules for the shared human-confirmed envelope (projectless)."""
    if req.get('project_id') is not None:
        return 'bad_project_id'
    if req.keys() - (base | {'reason', 'plan'}):
        return 'unknown_field'
    if not valid_text(req.get('reason'), 2000):
        return 'bad_reason'
    return None if valid_plan(req.get('plan')) else 'local_rebuild_plan_invalid'


@contextmanager
def _bounded(db, seconds):
    """The approval's whole re-verification runs under one deadline (SELECTs only, so an
    interrupt never rolls back the caller's write transaction)."""
    deadline = time.monotonic() + seconds
    sql_deadline.stop_at(db, deadline, steps=1000, clock=time.monotonic)
    try:
        yield deadline
    finally:
        sql_deadline.release(db)


def warm_tally(ledger):
    """Before apply_command's BEGIN IMMEDIATE: build the month tally on this ledger, so the
    approval re-checks it incrementally instead of recounting the whole month under the lock.
    Any failure is left for the approval itself, which recounts and fails closed."""
    try:
        cloud_usage_tally._tally(ledger)
    except (sqlite3.Error, cloud_policy.AnthropicError, ArithmeticError, ValueError, TypeError, KeyError):
        pass


def approve_tx(owner, req, now):
    """Inside apply_command's BEGIN IMMEDIATE: re-verify every unit; any change rejects the bundle.

    ``owner`` is the ledger object whose tally warm_tally built, or a bare connection."""
    plan = req['plan']
    db = getattr(owner, 'db', owner)
    ledger = owner if owner is not db else SimpleNamespace(db=db)
    try:
        with _bounded(db, APPROVE_SECONDS) as deadline:
            if not _same_database(db, plan['database']):
                return 'local_rebuild_database_changed', {}
            approvals = approved_units(db)
            if not _tally_valid(ledger):
                return UNVERIFIED, {}
            for unit in plan['units']:
                if time.monotonic() >= deadline:
                    return UNVERIFIED, {}
                if (unit['project_id'], unit['message_id']) in approvals:
                    return 'local_rebuild_already_approved', {}   # no re-approval, in any state
                if unit_proof(ledger, unit['project_id'], unit['message_id']) != unit:
                    return 'local_rebuild_bundle_changed', {}
            if time.monotonic() >= deadline:
                return UNVERIFIED, {}
    except sqlite3.OperationalError:
        return UNVERIFIED, {}   # the bundle could not be re-verified in time: reject it whole
    except (OSError, ValueError):
        return 'local_rebuild_bundle_changed', {}
    return None, {'kind': RECEIPT_KIND, 'reason': req['reason'], 'bundle_digest': plan['bundle_digest'],
                  'database': plan['database'], 'units': plan['units'], 'approved': len(plan['units'])}


def _receipt_units(command_id, digest, raw):
    """The units of one applied approval receipt, or None when any part fails to verify."""
    try:
        receipt = strict_json(raw) if isinstance(raw, str) and len(raw) <= 65536 else None
    except (ValueError, TypeError, RecursionError):
        return None
    if (type(receipt) is not dict or receipt.get('kind') != RECEIPT_KIND or receipt.get('outcome') != 'applied'
            or receipt.get('error') is not None or receipt.get('command_id') != command_id
            or receipt.get('payload_hash') != digest or not valid_text(receipt.get('actor'), 120)):
        return None
    plan = {'schema': PLAN_SCHEMA, 'database': receipt.get('database'), 'units': receipt.get('units'),
            'bundle_digest': receipt.get('bundle_digest')}
    if not valid_plan(plan) or receipt.get('approved') != len(plan['units']):
        return None
    # The stored payload hash must be the exact human-confirmed envelope that was applied.
    envelope = {'version': 1, 'cmd': COMMAND, 'command_id': command_id, 'actor': receipt['actor'],
                'human_confirmed': True, 'project_id': None, 'reason': receipt.get('reason'), 'plan': plan}
    if payload_hash(envelope) != digest:
        return None
    return [{**unit, 'command_id': command_id, 'database': plan['database']} for unit in plan['units']]


def approved_units(db):
    """Latest verified approval per (project_id, message_id); a broken receipt grants nothing."""
    units = {}
    for command_id, digest, raw in db.execute(
            "SELECT command_id,payload_hash,receipt_json FROM command_receipts WHERE outcome='applied' "
            "AND project_id IS NULL AND request_id IS NULL AND CASE WHEN json_valid(receipt_json) "
            "THEN json_extract(receipt_json,'$.kind')=? END ORDER BY processed_at,command_id", (RECEIPT_KIND,)):
        for unit in _receipt_units(command_id, digest, raw) or ():
            units[(unit['project_id'], unit['message_id'])] = unit
    return units


def health_counts(db):
    """Cheap counts for health (no identifiers, no history proof): verified approvals, those
    with a final written under their tag, and those whose retries are exhausted."""
    from extract_llm_source_contract import EXTRACT_VERSION, REVIVE_PER_INPUT
    units = approved_units(db)
    written = exhausted = held_long = 0
    long_until = time.time() + 3600   # a claim this far out is the PROOF_CHANGED long hold
    for (project_id, message_id), unit in units.items():
        written += db.execute(
            "SELECT 1 FROM artifacts WHERE kind=? AND project_id=? AND message_id=? AND CASE WHEN "
            "json_valid(meta) THEN json_extract(meta,'$.local_rebuild.command_id')=? END LIMIT 1",
            (KIND, project_id, message_id, unit['command_id'])).fetchone() is not None
        exhausted += db.execute(
            "SELECT 1 FROM artifacts WHERE kind=? AND message_id=? AND CASE WHEN json_valid(meta) THEN "
            "json_extract(meta,'$.error')=1 AND COALESCE(json_extract(meta,'$.extract_version'),0)=? "
            "AND COALESCE(json_extract(meta,'$.attempts'),0)>=5 "
            "AND COALESCE(json_extract(meta,'$.auto_retry'),0)>=? END LIMIT 1",
            (KIND, message_id, EXTRACT_VERSION, REVIVE_PER_INPUT)).fetchone() is not None
        held_long += db.execute(
            "SELECT 1 FROM fetch_jobs WHERE kind='extract_claim' AND project_id=? AND message_id=? "
            "AND typeof(next_try) IN ('integer','real') AND next_try>? LIMIT 1",
            (project_id, message_id, long_until)).fetchone() is not None
    return {'approved': len(units), 'written': written, 'exhausted': exhausted, 'held_long': held_long}


def permit_for(ledger, unit):
    """permit() for the approval a row was prepared with: a newer or different current approval
    of the same unit is not this one."""
    try:
        approvals = approved_units(ledger.db)
    except sqlite3.Error:
        return UNVERIFIED
    current = approvals.get((unit['project_id'], unit['message_id']))
    if current is None or tag(current) != tag(unit):
        return PROOF_CHANGED
    return permit(ledger, unit['project_id'], unit['message_id'], approvals=approvals)


def permit(ledger, project_id, message_id, *, approvals=None):
    """The shared local-rebuild verdict for one unit (one of PERMIT_STATES); an unreadable
    state is UNVERIFIED, so callers fail closed and never read it as a grant."""
    try:
        return _approval_state(ledger, project_id, message_id,
                               approved_units(ledger.db) if approvals is None else approvals)
    except sqlite3.Error:
        return UNVERIFIED


def approval(ledger, project_id, message_id, *, approvals):
    """-> (permit state, the approved unit or None): the prepare-time verdict for one row."""
    try:
        return _approval_state(ledger, project_id, message_id, approvals), approvals.get((project_id, message_id))
    except sqlite3.Error:
        return UNVERIFIED, approvals.get((project_id, message_id))


def _approval_state(ledger, project_id, message_id, approvals, stop=(), *, tally=None):
    """`tally` is the caller's single check for its whole pass (None: check here once)."""
    unit = approvals.get((project_id, message_id))
    if unit is None:
        return UNAPPROVED
    try:
        if not _same_database(ledger.db, unit['database']):
            return PROOF_CHANGED   # a copied or replaced database never inherits the approval
    except (OSError, ValueError):
        return UNVERIFIED
    if unit['contract'] not in _approval_contracts():
        return PROOF_CHANGED
    if inference_dependency_loss.source_binding(ledger.db, project_id, message_id) != unit['source_binding']:
        return PROOF_CHANGED
    if not (_tally_valid(ledger, stop) if tally is None else tally):
        return UNVERIFIED
    # The usage history is re-proven before any verdict, adopted included: a new reservation
    # or a changed usage row after the local final lifts the cloud suppression.
    try:
        if _history_proof(ledger, project_id, message_id, stop) != unit['proof']:
            return PROOF_CHANGED
    except _Excluded:
        return PROOF_CHANGED   # e.g. a prune mark appeared: an approved unit stops qualifying
    row = _message(ledger.db, project_id, message_id)
    if row is None:
        return PROOF_CHANGED
    # After approval only this approval's own tagged work may exist, adopted or not; any other
    # row (untagged, another approval, broken meta) or a final it did not adopt invalidates it.
    if any(item != tag(unit) for item in _chunk_tags(ledger.db, row)):
        return PROOF_CHANGED
    if tag(unit) in _hold_tags(ledger.db, row):
        return PROOF_CHANGED   # this approval's protected-loss attempt is terminal
    if adopted(ledger.db, unit):
        return ADOPTED
    if _valid_material(ledger.db, row) or _current(ledger, message_id, row["content_hash"]):
        return PROOF_CHANGED
    return ACTIVE


def tag(unit):
    """The closed tag every local-rebuild write carries (checkpoints and the final)."""
    return {'command_id': unit['command_id'], 'proof': unit['proof']}


def adopted(db, unit):
    """The selected final itself is this approval's local result, still authentic for the current
    source and contract (the material proof without the adverse QC/human review, which decides
    re-processing, never the adoption itself); a tag on any other row, or the receipt alone,
    never counts."""
    row = _message(db, unit['project_id'], unit['message_id'])
    final = _selected_final(db, row) if row is not None else None
    if final is None:
        return False
    try:
        meta = strict_json(final[1])
    except (ValueError, TypeError, RecursionError):
        return False
    written = meta.get('local_rebuild') if type(meta) is dict else None
    return (written == tag(unit)
            and meta.get('hash') == row['content_hash']
            and mcs_queries.selected_artifact_proof_valid(db, final[0], material=True, adverse_review=False))
