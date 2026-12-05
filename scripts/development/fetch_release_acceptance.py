#!/usr/bin/env python3
"""中央に登録済みのReleaseAcceptanceを署名検証して取得する。"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'mcs'))
import _mcs_path  # noqa: E402,F401
import release_publish_api as _api  # noqa: E402
import sdc_support_signatures as _sig  # noqa: E402
from adapters.sdc import release_auto_contract as _contract  # noqa: E402


def _fail(code):
    raise SystemExit('fetch_release_acceptance: ' + code)


def fetch_acceptance(acceptance_id, request_id, pins_path, output, *,
                     opener=None, now_ms=None):
    """central read routeから受入票を読み、署名・hash・契約を照合して保存する。"""
    base = _api.api_base()
    body = {'request_id': request_id, 'acceptance_id': acceptance_id}
    raw = _api.api_request(
        'POST', base + '/v3/mcs/publications/acceptances/read',
        token=_api.oidc_token, body=body, opener=opener)
    try:
        receipt = json.loads(raw)
    except Exception:
        _fail('ACCEPTANCE_RESPONSE_INVALID')
    acceptance = receipt.get('acceptance') if isinstance(receipt, dict) else None
    envelope = receipt.get('envelope') if isinstance(receipt, dict) else None
    if not isinstance(acceptance, dict) or not isinstance(envelope, dict) \
            or receipt.get('acceptance_id') != acceptance_id \
            or acceptance.get('acceptance_id') != acceptance_id:
        _fail('ACCEPTANCE_RESPONSE_INVALID')
    try:
        _contract.parse_document(json.dumps(acceptance).encode(),
                                 'ReleaseAcceptance', max_bytes=1048576)
    except Exception:
        _fail('ACCEPTANCE_INVALID')
    acceptance_sha = _contract.hash_v3('release-acceptance', acceptance)
    if receipt.get('acceptance_sha256') != acceptance_sha:
        _fail('ACCEPTANCE_RESPONSE_INVALID')
    pins = json.loads(Path(pins_path).read_text())
    envelope_raw = json.dumps(envelope, ensure_ascii=False, sort_keys=True,
                              separators=(',', ':')).encode()
    try:
        signed = _sig.verify_v3_envelope(
            envelope_raw, purpose='mcs-release-acceptance-v3', pins=pins,
            expected={'acceptance_id': acceptance_id},
            now_ms=int(time.time() * 1000) if now_ms is None else now_ms)
    except Exception:
        _fail('ACCEPTANCE_SIGNATURE_INVALID')
    if signed != acceptance:
        _fail('ACCEPTANCE_SIGNATURE_MISMATCH')
    Path(output).parent.mkdir(parents=True, exist_ok=True)
    Path(output).write_text(json.dumps(
        acceptance, ensure_ascii=False, sort_keys=True,
        separators=(',', ':')) + '\n')
    return acceptance


def main(argv=None):
    parser = argparse.ArgumentParser(prog='fetch_release_acceptance')
    parser.add_argument('--acceptance-id', required=True)
    parser.add_argument('--request-id', required=True)
    parser.add_argument('--pins', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args(argv)
    fetch_acceptance(args.acceptance_id, args.request_id, args.pins,
                     args.output)


if __name__ == '__main__':
    main()
