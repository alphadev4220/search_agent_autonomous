import json

import pytest

from conftest import fake_plan
from sa_auto.adapters.fake import FakeAdapter
from sa_auto.controller import Controller, SimulatedCrash
from sa_auto.governor import Governor
from sa_auto.review import Sessions

CRASH_POINTS = ('after_remote_id', 'after_launch', 'after_completion_event', 'after_fetch', 'after_evidence',
                'after_release', 'before_decision', 'after_decision')


def ctl(store, gov, fake, crash=()):
    return Controller(store, gov, {'fake': fake}, sessions=Sessions('rules'), crash_points=crash)


def run(c, ticks=30):
    for _ in range(ticks):
        c.tick()


def test_vertical_slice_record_complete(store, gov, home):
    fake = FakeAdapter(home / 'remote', faults={'best_shift': 1.0})
    c = ctl(store, gov, fake)
    x = c.submit('padding x pruning joint move lowers indel false calls', fake_plan())
    run(c)
    e = store.get(x)
    r = e['rec']
    assert e['state'] in ('CONFIRM', 'REJECT', 'CONTINUE')            # discovery is never ACCEPT
    for k in ('id', 'hypothesis', 'plan', 'plan_hash', 'identities', 'expected', 'reject_conditions', 'limits',
              'remote_id', 'evidence', 'review', 'decision', 'next_action'):
        assert k in r, k
    ids = r['identities']
    assert ids['scorer_sha256'] and ids['round_key'] and ids['engine']
    ev = r['evidence']
    assert ev['mode'] == 'DISCOVERY' and ev['deployable'] is False and 'NOT deployable' in ev['label']
    assert 'engine_s_failed' in ev['costs'] and ev['rows'] == ev['scored'] + ev['failed']
    assert len(store.artifacts(x)) == 3
    assert fake.calls['launch'] == 1
    assert not gov.holding('fake')                                    # the reservation was released
    assert [h['to_state'] for h in store.history(x)] == ['PLANNED', 'WAIT_RESOURCE', 'RESERVED', 'RUNNING',
                                                         'VALIDATING', 'REVIEWING', e['state']]


@pytest.mark.parametrize('point', CRASH_POINTS)
def test_restart_at_every_transition(store, gov, home, point):
    """The controller dies at `point`; a NEW controller instance finishes. Same end state, one launch, no duplicates."""
    fake = FakeAdapter(home / 'remote', faults={'best_shift': 1.0})
    c1 = ctl(store, gov, fake, crash=(point,))
    x = c1.submit('h', fake_plan())
    with pytest.raises(SimulatedCrash):
        run(c1)
    store.release(f'exp:{x}', c1.owner)                               # a dead process's lease; or wait for expiry
    c2 = ctl(store, gov, fake)
    run(c2)
    e = store.get(x)
    assert e['state'] in ('CONFIRM', 'REJECT', 'CONTINUE'), (point, e['state'], e['rec'].get('failure'))
    assert fake.calls['launch'] == 1, point
    assert len(store.artifacts(x)) == 3
    rows = store.db.execute('SELECT resource, COUNT(*) n FROM ledger WHERE exp_id=? GROUP BY resource', (x,)).fetchall()
    assert all(r['n'] == 1 for r in rows), [dict(r) for r in rows]
    if e['state'] == 'CONFIRM':
        child = store.get(f'{x}_confirm')                               # the follow-up exists exactly once ...
        assert child is not None and child['state'] == 'QUESTION'       # ... waiting for a confirmation plan
        assert child['rec']['required_mode'] == 'CONFIRMATION'
        assert child['rec']['context']['exclude_rounds'] == [fake_plan()['round_key']]


def test_lost_ack_reconciled_not_relaunched(store, gov, home):
    fake = FakeAdapter(home / 'remote', faults={'lose_ack': 1})
    c = ctl(store, gov, fake)
    x = c.submit('h', fake_plan())
    run(c)
    assert fake.calls['launch'] == 1
    assert store.get(x)['state'] in ('CONFIRM', 'REJECT', 'CONTINUE')
    assert any('reconciled' in (h['reason'] or '') for h in store.history(x))


def test_launch_never_happens_fails_after_bounded_attempts(store, gov, home):
    fake = FakeAdapter(home / 'remote', faults={'launch_fails': 99})
    c = ctl(store, gov, fake)
    x = c.submit('h', fake_plan())
    run(c, 20)
    e = store.get(x)
    assert e['state'] == 'FAILED' and 'launch attempts' in e['rec']['failure']
    assert fake.calls['launch'] == 3
    assert not gov.holding('fake')


def test_duplicate_launch_two_controllers(store, gov, home):
    fake = FakeAdapter(home / 'remote', faults={'running_polls': 3})
    a, b = ctl(store, gov, fake), ctl(store, gov, fake)
    x = a.submit('h', fake_plan())
    for _ in range(10):
        a.tick()
        b.tick()
    assert fake.calls['launch'] == 1
    assert store.get(x)['state'] in ('CONFIRM', 'REJECT', 'CONTINUE')


def test_duplicate_completion_events(store, gov, home):
    fake = FakeAdapter(home / 'remote')
    c = ctl(store, gov, fake)
    x = c.submit('h', fake_plan())
    run(c)
    rid = store.get(x)['rec']['remote_id']
    assert not store.put_event('completed', x, {}, idem=f'{rid}:finished')   # the same completion again
    run(c)
    assert len(store.artifacts(x)) == 3 and fake.calls['fetch'] == 1


def test_missing_artifacts_retry_then_success(store, gov, home):
    fake = FakeAdapter(home / 'remote', faults={'missing_on_fetch': ['summary.json'], 'missing_times': 2})
    c = ctl(store, gov, fake)
    x = c.submit('h', fake_plan())
    run(c)
    e = store.get(x)
    assert e['state'] in ('CONFIRM', 'REJECT', 'CONTINUE'), e['rec'].get('failure')
    assert e['rec']['fetch_attempts'] == 2
    assert sum(1 for h in store.history(x) if h['to_state'] == 'RETRY_WAIT') == 2


def test_missing_artifacts_forever_fails(store, gov, home):
    fake = FakeAdapter(home / 'remote', faults={'missing_on_fetch': ['runs.jsonl'], 'missing_times': 99})
    c = ctl(store, gov, fake)
    x = c.submit('h', fake_plan())
    run(c, 40)
    e = store.get(x)
    assert e['state'] == 'FAILED' and 'still missing' in e['rec']['failure']


@pytest.mark.parametrize('fault,needle', [('instrument_fail', 'INSTRUMENT'), ('corrupt_score', 'do not match')])
def test_invalid_evidence_fails(store, gov, home, fault, needle):
    fake = FakeAdapter(home / 'remote', faults={fault: True})
    c = ctl(store, gov, fake)
    x = c.submit('h', fake_plan())
    run(c)
    e = store.get(x)
    assert e['state'] == 'FAILED' and needle in e['rec']['failure']
    assert 'evidence' not in e['rec'] or e['rec']['evidence'] is None


def test_entirely_failed_batch_is_recorded(store, gov, home):
    fake = FakeAdapter(home / 'remote', faults={'all_failed': True})
    c = ctl(store, gov, fake)
    x = c.submit('h', fake_plan())
    run(c)
    e = store.get(x)
    ev = e['rec']['evidence']
    assert ev['scored'] == 1 and ev['failed'] == 40                   # only our instrument row scored
    assert ev['costs']['engine_s_failed'] > 0
    assert e['state'] == 'CONTINUE'                                    # inconclusive: too few scored


def test_budget_exhaustion_waits(store, home):
    fake = FakeAdapter(home / 'remote')
    g = Governor(store, profile=None, problems=['test'], sim_limits={'c_max_hours_per_day': 0.4})
    c = Controller(store, g, {'fake': fake}, sessions=Sessions('rules'))
    x = c.submit('h', fake_plan())                                     # wants 0.5 h > 0.4 h/day
    run(c)
    e = store.get(x)
    assert e['state'] == 'WAIT_RESOURCE' and 'daily budget' in e['rec']['waiting']
    assert fake.calls['launch'] == 0


def test_single_c_slot_second_waits(store, gov, home):
    fake = FakeAdapter(home / 'remote', faults={'running_polls': 4})
    c = ctl(store, gov, fake)
    x1 = c.submit('one', fake_plan())
    x2 = c.submit('two', fake_plan())
    c.tick()
    states = {store.get(x1)['state'], store.get(x2)['state']}
    assert 'WAIT_RESOURCE' in states and 'RUNNING' in states
    run(c)
    assert all(store.get(x)['state'] in ('CONFIRM', 'REJECT', 'CONTINUE') for x in (x1, x2))
    assert fake.calls['launch'] == 2


def test_resource_pressure_no_dispatch_and_drain(store, gov, home):
    fake = FakeAdapter(home / 'remote', faults={'priority_busy': True})
    c = ctl(store, gov, fake)
    x = c.submit('h', fake_plan())
    run(c, 5)
    assert store.get(x)['state'] == 'WAIT_RESOURCE' and 'yielding' in store.get(x)['rec']['waiting']
    fake.faults['priority_busy'] = False
    fake.faults['running_polls'] = 4
    c.tick()
    assert store.get(x)['state'] == 'RUNNING'
    fake.faults['priority_busy'] = True                                # priority work arrives while we run
    c.tick()
    assert fake.calls['stop'] == 0 and store.get(x)['rec']['yield_strikes'] == 1   # one busy sample is not enough
    c.tick()
    assert fake.calls['stop'] == 1 and store.get(x)['rec']['drained'].startswith('yielded')
    fake.faults['priority_busy'] = False
    c.tick()                                                           # the stopped run is requeued, never judged
    r = store.get(x)
    assert r['state'] in ('WAIT_RESOURCE', 'RESERVED', 'RUNNING')    # requeued (and relaunched in the same tick)
    assert r['rec']['attempt'] == 2 and r['rec']['remote_id'].endswith('r2') and not r['rec'].get('evidence')
    assert r['rec']['drain_history'][0]['why'].startswith('yielded')
    assert [h['to_state'] for h in store.history(x)].count('WAIT_RESOURCE') == 2
    run(c)
    r = store.get(x)
    assert r['state'] in ('CONFIRM', 'REJECT', 'CONTINUE') and fake.calls['launch'] == 2
    assert 'ended_early' not in r['rec']['evidence']                   # the judged run is the full second one


def test_drain_limit_fails(store, gov, home, monkeypatch):
    from sa_auto import config as CF
    monkeypatch.setattr(CF, 'MAX_DRAINS', 1)
    fake = FakeAdapter(home / 'remote', faults={'running_polls': 50})
    c = ctl(store, gov, fake)
    x = c.submit('h', fake_plan())
    run(c, 4)
    assert store.get(x)['state'] == 'RUNNING'
    fake.faults['priority_busy'] = True
    run(c, 4)
    r = store.get(x)
    assert r['state'] == 'FAILED' and 'drained 1 times' in r['rec']['failure'] and not gov.holding()


def test_strike_resets_when_priority_work_goes(store, gov, home):
    fake = FakeAdapter(home / 'remote', faults={'running_polls': 6})
    c = ctl(store, gov, fake)
    x = c.submit('h', fake_plan())
    run(c, 4)
    assert store.get(x)['state'] == 'RUNNING'
    fake.faults['priority_busy'] = True
    c.tick()
    fake.faults['priority_busy'] = False
    c.tick()
    assert fake.calls['stop'] == 0 and store.get(x)['rec']['yield_strikes'] == 0


def test_monitoring_stops_over_reservation(store, gov, home):
    fake = FakeAdapter(home / 'remote', faults={'running_polls': 5})
    c = ctl(store, gov, fake)
    x = c.submit('h', fake_plan(resources={'hours': 0.001, 'evals': 1}))
    for _ in range(3):
        c.tick()
    assert fake.calls['stop'] >= 1 and 'over the reservation' in store.get(x)['rec']['stopped_for']


def test_cancel_releases(store, gov, home):
    fake = FakeAdapter(home / 'remote', faults={'running_polls': 10})
    c = ctl(store, gov, fake)
    x = c.submit('h', fake_plan())
    c.tick()
    assert store.get(x)['state'] == 'RUNNING' and gov.holding('fake')
    c.cancel(x, 'test')
    assert store.get(x)['state'] == 'CANCELLED' and not gov.holding('fake') and fake.calls['stop'] == 1


def test_external_occupancy_waits(store, gov, home):
    fake = FakeAdapter(home / 'remote', faults={'external_busy': True})
    c = ctl(store, gov, fake)
    x = c.submit('h', fake_plan())
    run(c, 3)
    assert store.get(x)['state'] == 'WAIT_RESOURCE' and 'occupied' in store.get(x)['rec']['waiting']


def test_reviewer_cannot_be_author(store, gov, home):
    fake = FakeAdapter(home / 'remote')
    c = ctl(store, gov, fake)
    x = c.submit('h', fake_plan(author='rules-reviewer-v1'))
    run(c)
    e = store.get(x)
    assert e['state'] == 'FAILED' and 'approve itself' in e['rec']['failure']


def test_question_waits_for_reasoner_plan(store, gov, home):
    from sa_auto import config as C
    fake = FakeAdapter(home / 'remote')
    c = ctl(store, gov, fake)
    x = c.submit('why do long indels fail on deep reads?')
    run(c, 3)
    assert store.get(x)['state'] == 'QUESTION'
    assert (C.HANDOFFS / x / 'reason_packet.json').exists()
    (C.HANDOFFS / x / 'plan.json').write_text(json.dumps(fake_plan()))
    run(c)
    assert store.get(x)['state'] in ('CONFIRM', 'REJECT', 'CONTINUE')
