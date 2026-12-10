"""Judge the cloud mode one route runs under from the live configuration."""


def _cloud_route_state(cfg, route, project_id, *, send_open=None, root=None):
    """``(mode, stop)``: the mode a unit runs under and, when that is off, the check that decided it."""
    import cloud_inference
    import cloud_policy
    import cloud_profile_contract
    from mcs_util import HOME

    if root is None:
        root = HOME
    if send_open is None:
        send_open = cloud_policy.route_open(route, cfg if isinstance(cfg, dict) else {})
    if not send_open:
        # A closed send route can never need provider settings — resolving
        # them here would read provider keys for work that cannot send.
        return "off", "route_closed"
    settings = cloud_inference.resolve_cloud_settings(cfg)
    if not cloud_policy.in_scope(settings, route, project_id):
        return "off", "scope"
    mode = settings["mode"]
    purpose = "patient_context" if route == "patient_context" else "backlog"
    selection, errors = cloud_profile_contract.resolve_runtime_profile(
        cfg, route=route, purpose=purpose, root=root)
    if errors or selection is None:
        return "off", "profile_invalid"
    # Quota/circuit denial is decided after recovering/checking this input's
    # prior attempt. Turning the route off here could send an unknown unit locally.
    # The key's problem is named now, with the mode: a key that the next read finds usable
    # was a temporary read failure, which waits, never an unknown stop.
    stop = cloud_policy.key_stop(cfg, root) if mode in ("on", "shadow") else None
    return ("off", stop) if stop else (mode, None)


def _cloud_mode(ledger, cfg, route, project_id, *, send_open=None, root=None):
    return _cloud_route_state(cfg, route, project_id, send_open=send_open, root=root)[0]


def _off_code(cfg, stop, route, project_id, *, root=None):
    """The ``cloud_send_admission.classify_refusal`` code of one :func:`_cloud_route_state` stop."""
    import cloud_policy
    from mcs_util import HOME

    if root is None:
        root = HOME
    if stop == "scope":
        return cloud_policy.refusal_code(cfg if isinstance(cfg, dict) else {}, "scope", model=None, root=root,
                                         route=route, project_id=project_id)
    if type(stop) is str and stop.startswith("key:"):
        return stop[len("key:"):]
    return stop


def cloud_route_mode(ledger, cfg, route, project_id, *, root=None):
    """``(mode, off_reason)`` from one reading of the route, the scope and the key.

    ``off_reason`` is :func:`cloud_off_reason` of that same reading, so a key read that fails
    and then succeeds cannot pair an off mode with no reason. None unless the mode is off."""
    mode, stop = _cloud_route_state(cfg, route, project_id, root=root)
    return mode, (_off_code(cfg, stop, route, project_id, root=root) if mode == "off" else None)


def cloud_off_reason(ledger, cfg, route, project_id, *, root=None):
    """Why :func:`_cloud_mode` answers off, as a code for ``cloud_send_admission.classify_refusal``.

    An explicit off, the patient's scope, a provider the facility review has not approved and a
    closed route are named as such; a key that cannot be used is named by its own problem. None
    while this configuration leaves the cloud available, which a caller reads as unknown."""
    return _off_code(cfg, _cloud_route_state(cfg, route, project_id, root=root)[1], route, project_id, root=root)
