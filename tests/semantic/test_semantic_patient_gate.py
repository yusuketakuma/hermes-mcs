"""Overlap priorities of the shared per-patient gate, per caller order."""
import pytest

import semantic_patient_gate
from semantic_patient_gate import patient_gate

# (order, failing facts, expected code) — every overlap resolves to the
# first failing fact in the caller's own priority, never to another order's.
TABLE = [
    # drain loop: paused before scope
    (("paused", "scope"), {"paused", "scope"}, "paused"),
    (("paused", "scope"), {"scope"}, "scope"),
    (("paused", "scope"), {"paused"}, "paused"),
    # guard: paused before permission before scope
    (("paused", "permission", "scope"), {"paused", "permission", "scope"}, "paused"),
    (("paused", "permission", "scope"), {"permission", "scope"}, "permission"),
    (("paused", "permission", "scope"), {"paused", "scope"}, "paused"),
    (("paused", "permission", "scope"), {"scope"}, "scope"),
    # reprocess_target_state: permission before scope before paused
    (("permission", "scope", "paused"), {"permission", "scope", "paused"}, "permission"),
    (("permission", "scope", "paused"), {"scope", "paused"}, "scope"),
    (("permission", "scope", "paused"), {"permission", "paused"}, "permission"),
    (("permission", "scope", "paused"), {"paused"}, "paused"),
    # send gate: a malformed id first, then pause, then scope
    (("invalid_project", "paused", "scope"), {"invalid_project", "paused", "scope"}, "invalid_project"),
    (("invalid_project", "paused", "scope"), {"paused", "scope"}, "paused"),
    (("invalid_project", "paused", "scope"), {"invalid_project", "scope"}, "invalid_project"),
    # reprocess patient state: scope before permission before paused
    (("scope", "permission", "paused"), {"scope", "permission", "paused"}, "scope"),
    (("scope", "permission", "paused"), {"permission", "paused"}, "permission"),
]
_FACT_KWARG = {"paused": "paused", "scope": "in_scope",
               "permission": "permission_denied", "invalid_project": "project_valid"}


@pytest.mark.parametrize("order,failing,expected", TABLE,
                         ids=[f"{'-'.join(o)}:{'+'.join(sorted(f))}" for o, f, _e in TABLE])
def test_overlap_resolves_in_the_callers_order(order, failing, expected):
    kwargs = {}
    for code in failing:
        kwarg = _FACT_KWARG[code]
        kwargs[kwarg] = code == "paused" or code == "permission" if code in ("paused", "permission") else False
    assert patient_gate(order, **kwargs) == expected


def test_passing_facts_return_none():
    for order in {o for o, _f, _e in TABLE}:
        assert patient_gate(order) is None
        assert patient_gate(order, paused=False, in_scope=True,
                            permission_denied=False, project_valid=True) is None


def test_facts_a_caller_never_checks_do_not_participate():
    # the send gate never checks permission: a denied patient still passes
    # when it is in scope, unpaused and well-formed
    assert patient_gate(("invalid_project", "paused", "scope"),
                        permission_denied=False) is None


def test_unknown_order_entry_is_rejected():
    with pytest.raises(ValueError, match="bad_gate_order"):
        patient_gate(("paused", "bogus"))
    assert set(semantic_patient_gate.CODES) == {
        "invalid_project", "permission", "scope", "paused"}
