"""Execution adapters. Each wraps an existing way of running configs; none of them is an optimizer.

Contract (every method idempotent for the same remote_id):
    pool                      the governor pool ('C', 'live', 'replay', 'fake')
    identities(plan)          engine / harness / input identities the result will carry
    external_busy()           (bool, why): other work occupies the resource (e.g. the running agent's own C test)
    priority_busy()           (bool, why): higher-priority work wants the resource -> stop NEW dispatch
    lookup(remote_id)         None, or {'state': ...}: reconcile a launch whose acknowledgement may have been lost
    launch(remote_id, plan)   start; raises LaunchUncertain when it cannot tell whether the start happened
    status(remote_id)         {'state': 'running'|'finished'|'failed'|'missing', 'use': {...}, 'detail': str}
    stop(remote_id)           stop OUR run only
    fetch(remote_id, dest)    copy the artifacts into dest (a fresh directory); returns {name: path}
"""


class LaunchUncertain(RuntimeError):
    """The launch may or may not have happened (lost acknowledgement): reconcile with lookup() before retrying."""


class AdapterRefused(RuntimeError):
    """The adapter refuses (inactive, unauthorized, bad plan)."""


def get_adapter(name, **kw):
    if name == 'replay':
        from .replay import ReplayAdapter
        return ReplayAdapter(**kw)
    if name == 'fake':
        from .fake import FakeAdapter
        return FakeAdapter(**kw)
    if name == 'ctest':
        from .ctest import CTestAdapter
        return CTestAdapter(**kw)
    raise ValueError(f'unknown adapter {name}')
