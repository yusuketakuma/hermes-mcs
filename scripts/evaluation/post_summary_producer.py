"""Normalize synthetic post-summary extraction artifacts for the 15-domain bench."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "mcs"))
import _mcs_path  # noqa: F401,E402
import post_summary  # noqa: E402

_STATUS = {
    'mentioned': 'current',
    'requested': 'planned',
    'resolved': 'past',
}
_ALLOWED_STATUS = {'current', 'past', 'planned', 'conditional', 'completed', 'cancelled', 'unknown'}


def _status(value):
    value = _STATUS.get(value, value)
    return value if value in _ALLOWED_STATUS else 'unknown'


def _claim_from_row(row):
    state = row.state
    condition = state.get('condition')
    claim = {
        'domain': row.domain,
        'kind': row.kind,
        'fields': dict(row.fields),
        'subject': str(row.subject or 'unknown'),
        'time': row.time if isinstance(row.time, str) else None,
        'state': {
            'status': _status(state.get('status')),
            'negated': state.get('negated') is True,
            'condition': condition if isinstance(condition, str) else None,
        },
        'attribution': {
            'directness': row.attribution.get('directness') if row.attribution.get('directness') in ('direct', 'hearsay', 'unknown') else 'unknown',
            'observer': row.attribution.get('observer') if isinstance(row.attribution.get('observer'), str) else None,
            'instructor': row.attribution.get('instructor') if isinstance(row.attribution.get('instructor'), str) else None,
        },
        'evidence_refs': [
            {key: value for key, value in {
                'surface': ref.surface, 'quote': ref.quote, 'start': ref.start, 'end': ref.end,
            }.items() if value is not None}
            for ref in row.evidence_refs
        ],
        'priority': row.priority,
        'surfaces': ['summary'],
        'verification': 'candidate' if state.get('verification') == 'candidate' else 'confirmed',
    }
    if row.kind == 'patient_context' and row.fields.get('category') == 'adl':
        match = re.match(r'(?P<activity>[^。\n]{1,30})は(?P<level>[^。\n]{1,30})(?:です|だ)?。?$', str(row.fields.get('statement') or ''))
        if match:
            claim['kind'] = 'adl_level'
            claim['fields'] = {'activity': match.group('activity'), 'level': re.sub(r'(?:です|だ)$', '', match.group('level'))}
    return claim


def claims_from_frame(frame):
    """Rows of one post-summary IR as normalized bench claims."""
    return [_claim_from_row(row) for group in frame.groups for row in group.rows]


def claims_from_documents(v1, llm, body, *, legacy_lines=(), selected_facts=None, sender=None):
    """Normalize one already-produced extraction document without model or service calls."""
    frame = post_summary.post_summary_from_documents(
        v1, llm, body=body, legacy_lines=legacy_lines, selected_facts=selected_facts, sender=sender)
    return claims_from_frame(frame)


def display_claims_from_documents(v1, llm, body, *, legacy_lines=(), selected_facts=None, sender=None, max_chars=1000):
    """Claims selected by the grouped summary display, empty when it falls back."""
    frame = post_summary.post_summary_from_documents(
        v1, llm, body=body, legacy_lines=legacy_lines, selected_facts=selected_facts, sender=sender)
    rendered = post_summary.render_post_summary(frame, max_chars=max_chars)
    unbounded = post_summary.render_post_summary(frame)
    if not frame.groups or rendered != unbounded or (legacy_lines and rendered == list(legacy_lines)):
        return []
    return claims_from_frame(frame)


def report_from_predictions(cases, predictions):
    """Build extraction/validation/display outputs from synthetic per-case artifacts.

    ``predictions`` is ``{case_id: {"v1": ..., "extraction": ..., "validation": ...}}``.
    The artifacts must already exist; this function never calls a model or service.
    """
    stages = {'extraction': {}, 'validation': {}, 'display': {}}
    for case in cases:
        prediction = predictions.get(case['id'], {})
        if not isinstance(prediction, dict):
            prediction = {}
        v1 = prediction.get('v1') if isinstance(prediction.get('v1'), dict) else {}
        extraction = prediction.get('extraction') if isinstance(prediction.get('extraction'), dict) else {}
        validation = prediction.get('validation') if isinstance(prediction.get('validation'), dict) else extraction
        body = case['body']
        sender = prediction.get('sender') if isinstance(prediction.get('sender'), str) else None
        stages['extraction'][case['id']] = claims_from_documents(v1, extraction, body, sender=sender)
        stages['validation'][case['id']] = claims_from_documents(v1, validation, body, sender=sender)
        stages['display'][case['id']] = display_claims_from_documents(v1, validation, body, sender=sender)
    return {'stages': stages}


def main(argv=None):
    """Score a prediction file against the frozen synthetic corpus."""
    import argparse
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import post_summary_bench as bench  # noqa: E402

    parser = argparse.ArgumentParser(description='post-summary extraction/display benchmark')
    parser.add_argument('--cases', default='evaluation/post_summary_cases.json')
    parser.add_argument('--predictions', required=True,
                        help='JSON {case_id: {v1, extraction, validation}}; fully synthetic artifacts only')
    parser.add_argument('--out')
    args = parser.parse_args(argv)
    cases = bench.load_cases(args.cases)
    predictions = json.loads(Path(args.predictions).read_text(encoding='utf-8'))
    report = bench.score_report(cases, report_from_predictions(cases, predictions))
    text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    if args.out:
        Path(args.out).write_text(text + '\n', encoding='utf-8')
    else:
        print(text)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
