import time

import pytest

from sa_auto.lifecycle import allowed
from sa_auto.store import IllegalTransition, StaleWrite


def mk(store, state='QUESTION'):
    return store.create_experiment({'hypothesis': 'h', 'mode': 'DISCOVERY', 'kind': 'offline'}, state=state)


def test_forward_path_and_side_states():
    path = ['QUESTION', 'PLANNED', 'WAIT_RESOURCE', 'RESERVED', 'RUNNING', 'VALIDATING', 'REVIEWING']
    for a, b in zip(path, path[1:]):
        assert allowed(a, b)
    for d in ('CONTINUE', 'CONFIRM', 'ACCEPT', 'REJECT'):
        assert allowed('REVIEWING', d)
    assert not allowed('PLANNED', 'RUNNING')
    assert not allowed('ACCEPT', 'REJECT')                  # terminal
    assert allowed('RUNNING', 'RETRY_WAIT') and allowed('RETRY_WAIT', 'RUNNING', resume_to='RUNNING')
    assert not allowed('RETRY_WAIT', 'REVIEWING', resume_to='RUNNING')
    assert allowed('RUNNING', 'PAUSED') and allowed('PAUSED', 'RUNNING', resume_to='RUNNING')


def test_transition_idempotent_and_illegal(store):
    x = mk(store)
    assert store.transition(x, 'PLANNED', 'controller', 'p', idem='k1') is True
    assert store.transition(x, 'PLANNED', 'controller', 'p', idem='k1') is False   # the same step again: no-op
    with pytest.raises(IllegalTransition):
        store.transition(x, 'RUNNING', 'controller', 'skip', idem='k2')
    assert [h['to_state'] for h in store.history(x)] == ['QUESTION', 'PLANNED']


def test_pause_resume_remembers(store):
    x = mk(store, 'RUNNING')
    store.transition(x, 'PAUSED', 'human', 'hold', idem='p1')
    assert store.get(x)['resume_to'] == 'RUNNING'
    store.transition(x, 'RUNNING', 'human', 'go', idem='p2')
    assert store.get(x)['state'] == 'RUNNING' and store.get(x)['resume_to'] is None


def test_evidence_and_plan_immutable(store):
    x = mk(store)
    store.update_rec(x, {'plan': {'a': 1}, 'plan_frozen': True})
    with pytest.raises(PermissionError):
        store.update_rec(x, {'plan': {'a': 2}})
    store.update_rec(x, {'evidence': {'best': 1}})
    store.update_rec(x, {'evidence': {'best': 1}})            # the same value again is fine
    with pytest.raises(PermissionError):
        store.update_rec(x, {'evidence': {'best': 2}})


def test_optimistic_version(store):
    x = mk(store)
    v = store.get(x)['version']
    store.update_rec(x, {'note': 1}, expect_version=v)
    with pytest.raises(StaleWrite):
        store.update_rec(x, {'note': 2}, expect_version=v)


def test_artifact_never_changes(store):
    x = mk(store)
    assert store.add_artifact(x, 'runs.jsonl', 'a' * 64, 10, '/p')
    assert not store.add_artifact(x, 'runs.jsonl', 'a' * 64, 10, '/p')
    with pytest.raises(PermissionError):
        store.add_artifact(x, 'runs.jsonl', 'b' * 64, 10, '/p')


def test_events_dedupe_and_leases(store):
    assert store.put_event('completed', 'X1', {'a': 1}, idem='r1:finished')
    assert not store.put_event('completed', 'X1', {'a': 1}, idem='r1:finished')
    assert len(store.pending_events()) == 1
    assert store.claim('exp:X1', 'A', ttl=60)
    assert not store.claim('exp:X1', 'B', ttl=60)            # held by A
    assert store.claim('exp:X1', 'A', ttl=60)                # A renews
    assert store.claim('exp:X2', 'A', ttl=-1)                # an expired lease ...
    assert store.claim('exp:X2', 'B', ttl=60)                # ... is free for another controller


def test_ledger_idempotent(store):
    assert store.charge('X', 'fake', 'evaluations', 5, idem='X:evaluations')
    assert not store.charge('X', 'fake', 'evaluations', 5, idem='X:evaluations')
    assert store.spent('fake', 'evaluations') == 5
