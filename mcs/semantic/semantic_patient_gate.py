"""One per-patient semantic gate judgment, shared by every caller.

The fixed codes are the whole vocabulary: ``invalid_project``,
``permission``, ``scope``, ``paused``. The function is pure: callers
evaluate the facts they have always evaluated (a pause read, the rollout
scope list, the row's fetch_reason, the id's shape) and pass them in, and
``order`` names the caller's priority so overlapping conditions resolve
exactly as that caller resolved them before the consolidation. Facts a
caller never checks keep their passing defaults; a fact already cleared
(or not yet evaluable) at one judgment point is simply not passed there,
so several invocation points inside one caller still share the one
priority order. Whether permission participates at all is the caller's
choice of facts, exactly as before.
"""

CODES = frozenset({"invalid_project", "permission", "scope", "paused"})


def patient_gate(order, *, paused=False, in_scope=True,
                 permission_denied=False, project_valid=True):
    """The first failing per-patient code in ``order``, or None when it passes."""
    failing = {"paused": bool(paused), "scope": not in_scope,
               "permission": bool(permission_denied),
               "invalid_project": not project_valid}
    result = None
    for code in order:
        if code not in CODES:
            raise ValueError("bad_gate_order")
        if result is None and failing[code]:
            result = code
    return result
