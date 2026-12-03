"""v3 pre-start撤回（cancel-prestart）: abort証拠の耐久保存・中央への通知・status観測による終端。"""
import hashlib
import json

from adapters.sdc import release_auto_contract as contract
from adapters.sdc import release_auto_state as auto_state
import release_auto_owner
from release_auto_ids import _expected_grant_id, _request_ids, deterministic_uuid
from release_auto_owner import ABORT_PATH, STATUS_PATH, OwnerError


def _abort_evidence_id(operation_id):
    return 'prestart-abort-' + operation_id


def _has_abort_evidence(owner, operation_id):
    return any(e.get('logical_id') == _abort_evidence_id(operation_id)
               for e in owner['operation_evidence'])


def _load_abort_raw(store, deps, owner, operation_id):
    """耐久済みabort証拠のraw bytesをobject_key経由で復元する。

    証拠が無ければNone。hash/size不一致は改竄として拒否する。
    """
    entry = next((e for e in owner['operation_evidence']
                  if e.get('logical_id') == _abort_evidence_id(operation_id)), None)
    if entry is None:
        return None
    try:
        raw = deps.evidence_load(entry['object_key'])
    except Exception as e:
        raise OwnerError('EVIDENCE_UNAVAILABLE') from e
    if (not isinstance(raw, (bytes, bytearray)) or len(raw) != entry['size']
            or hashlib.sha256(bytes(raw)).hexdigest() != entry['sha256']):
        raise OwnerError('EVIDENCE_MISMATCH')
    return bytes(raw)


def _build_abort(store, deps, owner, active, operation_id, reason, grant_id):
    """PrestartAbortを決定論的に構築する(receipt_idもseed由来で固定)。"""
    public = active['private_witness']['public']
    abort_request_id, abort_nonce = _request_ids(
        'prestart-abort', operation_id, active['attempt_key'])
    start_request_id, _ = _request_ids('start', operation_id, active['attempt_key'])
    abort = {'schema_version': 'mcs.prestart-abort.v3',
             'request_id': abort_request_id, 'request_nonce': abort_nonce,
             'scope': owner['scope'], 'operation_id': operation_id,
             'start_request_id': start_request_id,
             # grant_idは中央がoperation作成時に決定論的採番する値。
             # grant未受領でもrequest_id/operation_idから再現できる。
             'grant_id': (grant_id if grant_id is not None
                          else _expected_grant_id(operation_id,
                                                  active['attempt_key'])),
             'prepare_nonce': active['prepare_nonce'],
             'execution_revision': public['execution_revision'],
             'local_abort_receipt_id': deterministic_uuid(
                 'local-abort-receipt|' + operation_id + '|' + active['attempt_key']),
             'reason': reason, 'observed_at': deps.now_ms()}
    abort = contract.parse_typed(json.dumps(abort).encode(), 'PrestartAbort')
    return json.dumps(abort, ensure_ascii=True, separators=(',', ':')).encode()


def _send_abort(store, deps, owner, operation_id, abort_raw):
    """中央cancel-prestartへ通知しcancelled_prestartを確認する。

    送信/検証の失敗はABORT_PENDING(証拠は耐久済み・resumeが再送する)。
    中央の明示拒否のみABORT_REJECTEDで区別する。
    """
    try:
        response = deps.signed_send(ABORT_PATH, abort_raw)
        payload = deps.verify(ABORT_PATH, response)
        status = contract.parse_typed(json.dumps(payload).encode(), 'OperationStatus')
    except OwnerError:
        raise
    except Exception as e:
        raise OwnerError('ABORT_PENDING') from e
    abort = json.loads(abort_raw)
    # 中央のOperationStatus.object_idはprestart_abort kindでは
    # request.local_abort_receipt_idをechoする(固定値・一意照合)。
    if not (status['schema_version'] == 'mcs.operation-status.v3'
            and status['request_id'] == abort['request_id']
            and status['request_nonce'] == abort['request_nonce']
            and status['kind'] == 'prestart_abort'
            and status['operation_id'] == operation_id
            and status['scope'] == owner['scope']
            and status['state'] == 'cancelled_prestart'
            and status['object_id'] == abort['local_abort_receipt_id']):
        raise OwnerError('ABORT_REJECTED')


def _query_start_status(store, deps, owner, active):
    """kind=start/object_id=採番grant_idで中央のoperation状態を観測する。

    戻り値はOperationStatus.state('not_found'含む)。start requestが
    中央へ未到達なら'not_found'、到達済みならpending/granted等を返す。
    送信/検証失敗・応答不整合はOwnerErrorでfail-closed(不明をnot_foundと
    みなさない)。
    """
    operation_id = active['operation_id']
    grant_id = _expected_grant_id(operation_id, active['attempt_key'])
    request_id, request_nonce = _request_ids(
        'status', operation_id, active['attempt_key'], 'start', grant_id)
    request = {'schema_version': 'mcs.status-request.v3',
               'request_id': request_id, 'request_nonce': request_nonce,
               'scope': owner['scope'], 'operation_id': operation_id,
               'kind': 'start', 'object_id': grant_id}
    request = contract.parse_typed(json.dumps(request).encode(), 'StatusRequest')
    raw = json.dumps(request, ensure_ascii=True,
                     separators=(',', ':')).encode()
    try:
        response = deps.signed_send(STATUS_PATH, raw)
        payload = deps.verify(STATUS_PATH, response)
        status = contract.parse_typed(json.dumps(payload).encode(),
                                      'OperationStatus')
    except OwnerError:
        raise
    except Exception as e:
        raise OwnerError('STATUS_PENDING') from e
    if not (status['operation_id'] == operation_id
            and status['kind'] == 'start'
            and status['object_id'] == grant_id):
        raise OwnerError('STATUS_MISMATCH')
    return status['state']


def cancel_prestart(store, deps, operation_id, reason='PREPARE_DEFERRED',
                    grant_id=None):
    """pre-start撤回(02§8/SEM21): intent/SPENT不在を証明して終端する。

    - STAGED/PREPARING: 中央へstart要求未到達なのでlocal DEFERRED終端のみ。
    - PREPARED: abort証拠をevidence/へ耐久保存→operation_evidenceへ記録
      (exec_rev前進でprepared grant束縛も無効化)→中央cancel-prestartで
      cancelled_prestartを確認→CANCELLED_NO_EFFECT終端。送信が不明な場合は
      kind=start/object_id=採番grant_idのstatus観測で中央状態を確定する:
      not_found→DEFERRED終端、cancelled_prestart→CANCELLED_NO_EFFECT終端、
      op残存/観測不能→ABORT_PENDINGで保持し同bytesを再送する。証拠既存時は
      保存bytesを使う。
    - START_INTENT以降・intent/SPENT有りは拒否(観測的復旧の領域)。
    検査〜終端はconsume_startと同じlock集合で直列化する(CAS)。
    """
    if reason not in ('EXPIRED_BEFORE_START', 'REVOKED_BEFORE_START',
                      'PREPARE_DEFERRED'):
        raise OwnerError('REASON_INVALID')
    owner = auto_state.load(store)
    active = owner['active']
    if active is None or active['operation_id'] != operation_id:
        raise OwnerError('PHASE_MISMATCH')
    if active['phase'] not in ('STAGED', 'PREPARING', 'PREPARED'):
        raise OwnerError('PHASE_MISMATCH')

    if active['phase'] != 'PREPARED':
        if active['phase'] == 'PREPARING':
            # prepareが停止済みのserviceを先に戻す。失敗時はactiveを残し次tickで再試行する。
            deps.restart_same_version()
        with deps.acquire_locks(('G', 'U', 'Q', 'R', 'C', 'A', 'M')):
            release_auto_owner._defer_active(store, deps, operation_id, 'DEFERRED')
        return {'action': 'deferred', 'notified': False}

    # PREPARED: lock内で証拠の有無を確定し、無ければ構築→耐久保存→記録する。
    # 記録はexec_revを進めるため、以後のconsume_startはSTALEで拒否される。
    with deps.acquire_locks(('G', 'U', 'Q', 'R', 'C', 'A', 'M')):
        owner = auto_state.load(store)
        active = owner['active']
        if (active is None or active['operation_id'] != operation_id
                or active['phase'] != 'PREPARED'
                or active['private_witness'] is None):
            raise OwnerError('STALE_STATE')
        intent = auto_state.load_intent(store)
        if intent is not None and intent['operation_id'] == operation_id:
            raise OwnerError('START_ALREADY_ATTEMPTED')
        if any(s['operation_id'] == operation_id for s in owner['spent']):
            raise OwnerError('START_ALREADY_ATTEMPTED')
        abort_raw = _load_abort_raw(store, deps, owner, operation_id)
        if abort_raw is None:
            abort_raw = _build_abort(store, deps, owner, active, operation_id,
                                     reason, grant_id)
            object_key = deps.evidence_store(abort_raw)
            evidence_sha = hashlib.sha256(abort_raw).hexdigest()

            def record_evidence(new):
                a = new['active']
                if (a is None or a['operation_id'] != operation_id
                        or a['phase'] != 'PREPARED'):
                    raise OwnerError('PHASE_MISMATCH')
                new['operation_evidence'] = list(new['operation_evidence']) + [{
                    'logical_id': _abort_evidence_id(operation_id),
                    'sha256': evidence_sha, 'size': len(abort_raw),
                    'object_key': object_key}]

            release_auto_owner._mutate(store, record_evidence)
            owner = auto_state.load(store)

    # lock解放後に中央へ通知(networkはlock外)。同bytesの再送は中央で冪等。
    try:
        _send_abort(store, deps, owner, operation_id, abort_raw)
    except OwnerError as e:
        if e.code != 'ABORT_PENDING':
            raise
        # abort送信が不明なまま残る場合、中央のoperation状態をstatus観測で
        # 確定する。start request未到達(not_found)なら取消対象が存在しない
        # ためlocal DEFERREDで終端。cancelled/released_prestart(予約解放済み)
        # ならCANCELLED_NO_EFFECTで終端 — reconciler解放などabort receipt無しの
        # 経路でも同bytes再送がALREADY_STARTEDで詰まるのを防ぐ。観測不能・
        # op残存(pending/granted等)はABORT_PENDINGのまま保持して再送する。
        # STATUS_*のOwnerErrorは証拠不整合の信号なのでそのまま伝播する。
        try:
            central_state = _query_start_status(store, deps, owner, active)
        except OwnerError:
            raise
        except Exception as exc:
            raise OwnerError('ABORT_PENDING') from exc
        if central_state == 'not_found':
            _restart_then_terminate(store, deps, operation_id, 'DEFERRED')
            return {'action': 'deferred', 'notified': False}
        if central_state == 'cancelled_prestart':
            _restart_then_terminate(store, deps, operation_id, 'CANCELLED_NO_EFFECT')
            return {'action': 'cancelled', 'notified': True}
        raise OwnerError('ABORT_PENDING')

    _restart_then_terminate(store, deps, operation_id, 'CANCELLED_NO_EFFECT')
    return {'action': 'cancelled', 'notified': True}


def _restart_then_terminate(store, deps, operation_id, state):
    """同版復帰を確定してからPREPAREDを終端する(owner側PREPARING期限切れと同順)。

    復帰に失敗したらactiveはPREPAREDのまま残り、次のresumeが保存済みabort証拠の
    同bytes再送→status観測→ここを再実行する。"""
    deps.restart_same_version()
    with deps.acquire_locks(('G', 'U', 'Q', 'R', 'C', 'A', 'M')):
        release_auto_owner._defer_active(store, deps, operation_id, state)
