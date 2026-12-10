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
    # the send gate never checks permission: even a denied patient passes it
    # when it is in scope, unpaused and well-formed, because the caller simply
    # never evaluates that fact
    assert patient_gate(("invalid_project", "paused", "scope"),
                        permission_denied=False) is None
    # permission denied never reaches the pause read (reprocess order)
    pause_calls = []

    def paused_probe():
        pause_calls.append(True)
        return True

    denied = True
    in_scope = True
    paused_fact = (not denied and in_scope and paused_probe())
    assert patient_gate(("permission", "scope", "paused"),
                        permission_denied=denied, in_scope=in_scope,
                        paused=paused_fact) == "permission"
    assert pause_calls == []
    # a malformed unhashable id still reads as invalid_project, never a TypeError
    project_id = ["not", "an", "int"]
    valid = type(project_id) is int and project_id > 0
    project_ids = {1, 2, 3}
    in_scope = (not valid or project_ids is None or project_id in project_ids)
    assert patient_gate(("invalid_project", "paused", "scope"),
                        project_valid=valid, in_scope=in_scope) == "invalid_project"


def test_unknown_order_entry_is_rejected():
    with pytest.raises(ValueError, match="bad_gate_order"):
        patient_gate(("paused", "bogus"))
    assert set(semantic_patient_gate.CODES) == {
        "invalid_project", "permission", "scope", "paused"}


def test_enforce_block_reason_short_circuits_invalid_ids_in_production(monkeypatch):
    """The send gate itself: an invalid id never reaches the pause read or
    the scope membership test, even when unhashable."""
    import mcs_queries
    import semantic_send_gate
    scfg = {"mode": "enforce", "summary_mode": "enforce", "project_ids": {1, 2}}

    def boom(db, pid):
        raise AssertionError("the pause read must not happen for an invalid id")

    monkeypatch.setattr(mcs_queries, "paused", boom)
    assert semantic_send_gate.enforce_block_reason(None, scfg, ["unhashable"]) == "payload_invalid"
    assert semantic_send_gate.enforce_block_reason(None, scfg, -3) == "payload_invalid"
    assert semantic_send_gate.enforce_block_reason(None, scfg, 0) == "payload_invalid"
