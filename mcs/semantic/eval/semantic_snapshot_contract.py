"""Validate the sealed snapshot run envelope shared by generation and blind review."""
from __future__ import annotations

from mcs_util import payload_hash
from semantic_evaluation_records import EvaluationError


RUN_FIELDS = frozenset({'records', 'manifest', 'candidate_fingerprint', 'run', 'predictions_sha256'})


def generated_run_hash(generated: dict) -> str:
    """Bind source/run identity and review manifest together with predictions."""
    return payload_hash({key: generated[key] for key in sorted(RUN_FIELDS)})


def validate_generated_run(generated: dict) -> None:
    if (not isinstance(generated, dict)
            or set(generated) != RUN_FIELDS | {'run_seal_sha256'}
            or generated.get('run_seal_sha256') != generated_run_hash(generated)):
        raise EvaluationError('generated_run_seal_mismatch')
