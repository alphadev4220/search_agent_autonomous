"""THE MODEL POLICY: claude-opus-5-5 at high effort for search, interpretation and review; separate review sessions on the
frozen protocol and the raw evidence; requested and actual models recorded; fallbacks are a different condition; the
approved model budget is enforced; no model call per GATK evaluation."""
import json
import re

import pytest

from conftest import fake_plan
from sa_auto import config as C
from sa_auto import review, roles
from sa_auto.adapters.fake import FakeAdapter
from sa_auto.controller import Controller
from sa_auto.governor import Governor


def _activate(limits=None):
    C.ACTIVE_FLAG.write_text('test')
    lim = {k: 100 for k in C.REQUIRED_LIMITS}
    lim.update(limits or {})
    C.BUDGET_PROFILE.write_text(json.dumps({'approved_by': 'test', 'approval_ref': 'test', 'enabled_pools': {},
                                            'limits': lim}))


class FakeClaude:
    """Stands in for a headless session: writes the stream log (init + assistant + result) with `model` and the answer."""

    def __init__(self, model='claude-opus-5-5', answer=None):
        self.model, self.answer, self.calls = model, answer, []

    def __call__(self, argv, stdout=None, **kw):
        self.calls.append(argv)
        sid = argv[argv.index('--session-id') + 1]
        stdout.write(json.dumps({'type': 'system', 'subtype': 'init', 'model': self.model, 'session_id': sid}) + '\n')
        stdout.write(json.dumps({'type': 'assistant', 'message': {'model': self.model}}) + '\n')
        stdout.write(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'total_cost_usd': 0.42,
                                 'usage': {'input_tokens': 1000, 'output_tokens': 200},
                                 'modelUsage': {self.model: {'costUSD': 0.42}}}) + '\n')
        stdout.flush()
        pk = re.search(r'Read (\S+_packet\.json)\.', argv[-1]).group(1)
        ans = re.search(r'written also to (\S+\.json)\.', argv[-1]).group(1)
        packet = json.loads(open(pk).read())
        if self.answer:
            v = self.answer(packet)
        elif packet.get('kind') == 'review':
            v = dict(review.rules_review(packet), reviewer='sa-auto-reviewer')
        else:
            v = None                                    # a planning session that has nothing to say (no answer file)
        if v is not None:
            open(ans, 'w').write(json.dumps(v))
        return None

    def reviews(self):
        return [a for a in self.calls if '(review)' in a[-1]]


def _ctl(store, popen, n_rows=40, faults=None):
    gov = Governor(store)                                   # reads the profile written by _activate()
    ses = review.Sessions('claude', governor=gov, popen=popen)
    fake = FakeAdapter(C.ROOT / 'remote', faults=dict({'best_shift': 1.0}, **(faults or {})), n_rows=n_rows)
    return Controller(store, gov, {'fake': fake}, sessions=ses), gov


def _run(c, n=30):
    for _ in range(n):
        c.tick()


def test_review_session_requests_opus_high_and_records_the_actual_model(store):
    _activate()
    fc = FakeClaude()
    c, gov = _ctl(store, fc)
    x = c.submit('h', fake_plan(mode='CONFIRMATION'), mode='CONFIRMATION')
    _run(c)
    e = store.get(x)
    argv = fc.calls[0]
    assert argv[argv.index('--model') + 1] == 'claude-opus-5-5' and argv[argv.index('--effort') + 1] == 'high'
    s = e['rec']['sessions']['review']
    assert s['requested_model'] == 'claude-opus-5-5' and s['requested_effort'] == 'high'
    assert s['actual_models'] == ['claude-opus-5-5'] and s['fallback'] is False
    assert e['rec']['model_condition']['review'] == {'requested': 'claude-opus-5-5', 'effort': 'high',
                                                     'actual': ['claude-opus-5-5'], 'fallback': False}
    assert e['state'] == 'ACCEPT'                             # a confirmation reviewed on the policy model
    assert store.spent('model', 'sessions') == 1 and store.spent('model', 'cost_usd') == pytest.approx(0.42)
    roles.record_validated_gain(store, e, {'rule_version': 1}, {}, 0.1, 0.05)   # allowed: the requested model


def test_a_fallback_model_is_recorded_and_never_accepts(store):
    _activate()
    c, gov = _ctl(store, FakeClaude(model='claude-sonnet-5-5'))
    x = c.submit('h', fake_plan(mode='CONFIRMATION'), mode='CONFIRMATION')
    _run(c)
    e = store.get(x)
    s = e['rec']['sessions']['review']
    assert s['fallback'] is True and s['actual_models'] == ['claude-sonnet-5-5']
    assert e['state'] == 'CONFIRM' and 'DIFFERENT condition' in e['rec']['decision_reason']
    with pytest.raises(PermissionError):
        roles.record_validated_gain(store, dict(e, state='ACCEPT'), {'rule_version': 1}, {}, 0.1, 0.05)


def test_the_rules_reviewer_is_a_recorded_fallback(store):
    gov = Governor(store, profile=None, problems=['t'])
    fake = FakeAdapter(C.ROOT / 'remote', faults={'best_shift': 1.0})
    c = Controller(store, gov, {'fake': fake}, sessions=review.Sessions('rules', governor=gov))
    x = c.submit('h', fake_plan(mode='CONFIRMATION'), mode='CONFIRMATION')
    _run(c)
    e = store.get(x)
    assert e['rec']['sessions']['review']['actual_models'] == ['rules-reviewer-v1 (code)']
    assert e['state'] == 'CONFIRM'                            # never ACCEPT without the policy model's review


def test_model_budget_is_enforced_without_fallback(store):
    _activate({'model_sessions_per_day': 1})
    fc = FakeClaude()
    c, gov = _ctl(store, fc, faults={'running_polls': 0})
    x1 = c.submit('one', fake_plan(mode='CONFIRMATION'), mode='CONFIRMATION')
    x2 = c.submit('two', fake_plan(mode='CONFIRMATION'), mode='CONFIRMATION')
    _run(c)
    states = sorted(store.get(x)['state'] for x in (x1, x2))
    assert states == ['ACCEPT', 'REVIEWING'] and len(fc.reviews()) == 1
    waiting = [store.get(x) for x in (x1, x2) if store.get(x)['state'] == 'REVIEWING'][0]
    assert 'model budget' in waiting['rec']['waiting']
    assert not (C.HANDOFFS / waiting['id'] / 'review_verdict.json').exists()   # no other reviewer stepped in


def test_inactive_starts_no_session(store):
    gov = Governor(store)
    fc = FakeClaude()
    ses = review.Sessions('claude', governor=gov, popen=fc)
    st = ses.request('review', 'X1', {'plan': {}, 'evidence': {}})
    assert st['state'] == 'refused' and 'inactive' in st['why'] and not fc.calls


@pytest.mark.parametrize('n_rows', [5, 600])
def test_one_review_session_per_experiment_whatever_the_evaluations(store, n_rows):
    _activate()
    fc = FakeClaude()
    c, gov = _ctl(store, fc, n_rows=n_rows)
    x = c.submit('h', fake_plan(mode='CONFIRMATION'), mode='CONFIRMATION')
    _run(c)
    assert len(fc.reviews()) == 1 and store.get(x)['rec']['evidence']['rows'] == n_rows + 1
    _run(c)                                                   # more ticks: still one review session
    assert len(fc.reviews()) == 1


def test_review_packet_has_the_frozen_protocol_and_raw_evidence(store):
    _activate()
    seen = {}

    def answer(packet):
        if packet.get('kind') != 'review':
            return None
        seen.update(packet)
        return dict(review.rules_review(packet), reviewer='sa-auto-reviewer')
    c, gov = _ctl(store, FakeClaude(answer=answer))
    x = c.submit('h', fake_plan(), mode='DISCOVERY')
    _run(c)
    e = store.get(x)
    assert seen['protocol']['plan_hash'] == e['rec']['plan_hash'] and seen['protocol']['frozen'] is True
    assert seen['protocol']['criteria'] == fake_plan()['criteria']
    raw = {a['name']: a for a in seen['raw_evidence']}
    assert set(raw) == {'harness.txt', 'runs.jsonl', 'summary.json'} and all(len(a['sha256']) == 64 for a in raw.values())
    assert seen['requested_model'] == 'claude-opus-5-5' and seen['requested_effort'] == 'high'


def test_follow_up_planning_is_an_interpretation_session(store):
    _activate()

    def answer(packet):
        if packet.get('kind') == 'review':
            return dict(review.rules_review(packet), reviewer='sa-auto-reviewer')
        return dict(fake_plan(mode='CONFIRMATION', round_key='round_' + '1' * 16), follow_ups_left=5)
    fc = FakeClaude(answer=answer)
    c, gov = _ctl(store, fc)
    x = c.submit('h', fake_plan(), mode='DISCOVERY')
    _run(c, 4)
    child = store.get(f'{x}_confirm')
    if child is None:
        pytest.skip('the discovery did not reach CONFIRM in this draw')
    _run(c, 3)
    interp = [a for a in fc.calls if '(interpret)' in a[-1]]
    assert len(interp) == 1 and interp[0][interp[0].index('--model') + 1] == 'claude-opus-5-5'
    ch = store.get(child['id'])
    assert ch['rec']['sessions']['interpret']['actual_models'] == ['claude-opus-5-5']
    assert ch['rec']['plan']['author'].startswith('interpret-session:')


def test_review_in_the_planning_session_is_refused(store):
    _activate()
    c, gov = _ctl(store, FakeClaude())
    x = c.submit('h', fake_plan(mode='CONFIRMATION'), mode='CONFIRMATION')
    store.update_rec(x, {'sessions': {'reason': {'session_id': 'S1'}}})
    orig = c.sessions.session_meta

    def same_session(kind, exp_id, answer=None):
        m = orig(kind, exp_id, answer)
        m['session_id'] = 'S1'
        return m
    c.sessions.session_meta = same_session
    _run(c)
    e = store.get(x)
    assert e['state'] == 'FAILED' and 'separate session' in e['rec']['failure']


def test_auxiliary_models_are_not_a_fallback_and_the_final_message_is_the_answer(store, tmp_path):
    """11-16 first real review: the CLI's auxiliary haiku call showed in modelUsage, and the reviewer (no write
    permission) gave its verdict only as its final message."""
    _activate()
    log = tmp_path / 'review_session.jsonl'
    verdict = {'recommendation': 'ACCEPT', 'reviewer': 'sa-auto-reviewer', 'why': 'reproduced'}
    lines = [{'type': 'system', 'subtype': 'init', 'model': 'claude-opus-5-5'},
             {'type': 'assistant', 'message': {'model': 'claude-opus-5-5'}},
             {'type': 'result', 'is_error': False, 'total_cost_usd': 0.3, 'usage': {'input_tokens': 5, 'output_tokens': 7},
              'result': 'Review done.\n```json\n' + json.dumps(verdict) + '\n```',
              'modelUsage': {'claude-opus-5-5': {}, 'claude-haiku-5-5': {}}}]
    log.write_text('\n'.join(json.dumps(x) for x in lines) + '\n')
    got = review.parse_session_log(log)
    assert got['actual_models'] == ['claude-opus-5-5'] and got['auxiliary_models'] == ['claude-haiku-5-5']
    d = review.packet_dir('XR1')
    (d / 'review_session.json').write_text(json.dumps({'kind': 'review', 'backend': 'claude', 'session_id': 's1',
                                                       'requested_model': 'claude-opus-5-5', 'requested_effort': 'high',
                                                       'log': str(log)}))
    ses = review.Sessions('claude', governor=Governor(store))
    a = ses.collect('review', 'XR1')
    assert a['recommendation'] == 'ACCEPT' and 'final message' in a['_answer_source']
    assert a['_session']['fallback'] is False and a['_session']['auxiliary_models'] == ['claude-haiku-5-5']
