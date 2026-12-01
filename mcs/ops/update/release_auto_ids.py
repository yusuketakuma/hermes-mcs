"""v3 deterministic request identifiers for retry-safe release automation."""
import hashlib

from adapters.sdc import release_auto_contract as contract


def deterministic_uuid(seed):
    """sha256 seedから決定論的なv4形uuidを作る。論理requestのretryで固定するため。"""
    h = hashlib.sha256(seed.encode()).digest()
    b = bytearray(h[:16])
    b[6] = (b[6] & 0x0F) | 0x40
    b[8] = (b[8] & 0x3F) | 0x80
    s = b.hex()
    return f'{s[0:8]}-{s[8:12]}-{s[12:16]}-{s[16:20]}-{s[20:32]}'


def _central_uuid(kind, value):
    """中央derivedUuid相当: hash_v3(kind,value)先頭32hexをUUIDv4形へ整形する。

    CSDC fleet/releases/auto/consent.js の derivedUuid と同一手順
    ("MCS-AUTO-v3\n"+kind+"\n"+canonicalのsha256先頭32文字、version/variant固定)。
    """
    h = list(contract.hash_v3(kind, value)[:32])
    h[12] = '4'
    h[16] = '89ab'[int(h[16], 16) & 3]
    s = ''.join(h)
    return f'{s[0:8]}-{s[8:12]}-{s[12:16]}-{s[16:20]}-{s[20:32]}'


def _expected_grant_id(operation_id, attempt_key):
    """中央がstart request受理時にoperationへ採番するgrant_idを再現する。

    releases.js: derivedUuid('start-grant-id',{request_id,operation_id})。
    request_idは_start_requestと同じ決定論的導出のため、grant未受領でも
    abort/statusのbindingに使える(署名grantのgrant_idと一致する)。
    """
    request_id, _ = _request_ids('start', operation_id, attempt_key)
    return _central_uuid('start-grant-id',
                         {'request_id': request_id,
                          'operation_id': operation_id})


def _request_ids(kind, *parts):
    """(request_id, request_nonce)を論理request内容から決定論的に導出する。"""
    seed = hashlib.sha256(
        ('mcs-auto-v3|' + kind + '|' + '|'.join(str(p) for p in parts)).encode()
    ).hexdigest()
    request_id = deterministic_uuid('id|' + seed)
    request_nonce = hashlib.sha256(('nonce|' + seed).encode()).hexdigest()
    return request_id, request_nonce
