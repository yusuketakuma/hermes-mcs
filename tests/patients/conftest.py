"""Shared fixtures for the patient context tests."""
import pytest

import patient_context_schedule


@pytest.fixture
def audit_before_overview(monkeypatch):
    """Take a source audit that is due before the overview of the same patient.

    An overview no longer waits for the source audit, so the schedule may run
    either first. Tests that follow one source through scan, audit and overview
    in that order pin it here; the order itself is a legal one, not a gate.
    """
    rotate = patient_context_schedule.lane_rotation

    def rotation(best, state):
        if 'A' in best and 'C' in best:
            best = {lane: unit for lane, unit in best.items() if lane != 'A'}
        return rotate(best, state)

    monkeypatch.setattr(patient_context_schedule, 'lane_rotation', rotation)
