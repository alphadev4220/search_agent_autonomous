import json
import time

import pytest

from conftest import fake_plan
from sa_auto import audit, bundles, families, live, roles
from sa_auto import config as C


# ---- families ---------------------------------------------------------------------------------------------------
def _rows(batch, n, base, fail=0, dup=False, cls=None):
    out = []
    for i in range(n):
        out.append({'config_hash': f'b{batch}c{i}', 'params': {'assembly_region_padding': 20 + i},
                    'parent_hash': 'champ', 'parent_kind': 'draw_champion',
                    'profile_hash': 'same' if dup else f'p{batch}{i}', 'score': None if i < fail else base + i * 0.001,
                    'failed': i < fail, 'cost_s': 10.0, 'classes': cls})
    return out


def _fam(store, **kw):
    families.open_family(store, 'F1', 'refinement', 'round_x', 'h', {}, 'g1', 'r1', 1, budget_configs=kw.get('budget', 200),
                         deadline_ts=time.time() + 3600, bounds_explored=kw.get('bounds'))


def test_weak_first_batch_gets_its_minimum_opportunity(store):
    _fam(store)
    families.record_batch(store, 'F1', 1, _rows(1, 10, 80.0))
    a, why = families.next_action(store, 'F1', time.time(), 60, round_best=85.0)
    assert a == 'REFINE'                                   # 5 points below the round's best, still continues
    families.record_batch(store, 'F1', 2, _rows(2, 10, 79.0))
    families.record_batch(store, 'F1', 3, _rows(3, 10, 79.0))
    a, why = families.next_action(store, 'F1', time.time(), 60, round_best=85.0)
    assert a == 'STOP' and 'without improving' in why


@pytest.mark.parametrize('case', ['failures', 'repeats', 'deadline', 'budget'])
def test_hard_stops(store, case):
    _fam(store, budget=15 if case == 'budget' else 200)
    if case == 'failures':
        families.record_batch(store, 'F1', 1, _rows(1, 10, 80.0, fail=5))
    elif case == 'repeats':
        families.record_batch(store, 'F1', 1, _rows(1, 10, 80.0, dup=True))
        families.record_batch(store, 'F1', 2, _rows(2, 10, 80.0, dup=True))
    else:
        families.record_batch(store, 'F1', 1, _rows(1, 20, 80.0))
    lat = 7200 if case == 'deadline' else 60
    a, why = families.next_action(store, 'F1', time.time(), lat, round_best=85.0)
    assert a == 'STOP', (case, why)
    assert store.get_family('F1')['state'] == 'CLOSED'


def test_confirm_compensate_expand(store):
    _fam(store, bounds={'assembly_region_padding': [20, 29]})
    families.record_batch(store, 'F1', 1, _rows(1, 10, 86.0))
    a, _ = families.next_action(store, 'F1', time.time(), 60, round_best=85.0)
    assert a == 'CONFIRM'
    cls1 = {'indel_1bp': {'tp': 100, 'fn': 10, 'fp': 10}}
    cls2 = {'indel_1bp': {'tp': 110, 'fn': 0, 'fp': 30}}
    families.record_batch(store, 'F1', 2, _rows(2, 10, 86.5, cls=cls1))
    families.next_action(store, 'F1', time.time(), 60, round_best=90.0)
    families.record_batch(store, 'F1', 3, _rows(3, 10, 86.7, cls=cls2))
    a, why = families.next_action(store, 'F1', time.time(), 60, round_best=90.0)
    assert a == 'JOINT_COMPENSATE', why
    families.record_batch(store, 'F1', 4, _rows(4, 10, 86.9))
    a, why = families.next_action(store, 'F1', time.time(), 60, round_best=90.0)
    assert a == 'EXPAND_BOUNDARY' and 'assembly_region_padding' in why


# ---- roles ------------------------------------------------------------------------------------------------------
def test_roles_kept_apart_and_allocation(store):
    roles.record_opening(store, 'r367', 3, 'round_a', 256, +0.05, -0.8)          # a low raw seed, a good finish
    roles.record_opening(store, 'r367', 3, 'round_b', 256, +0.02, -1.2)
    roles.record_opening(store, 'r488', 1, 'round_a', 256, -0.10, -0.1)
    roles.record_refinement(store, 'r23', 4, 'round_a', 0.01, 0.15, False, 3600, 2, 'draw_champion', source='p1')
    roles.record_prediction(store, 'r263', 4, 'round_a', 'p2', [89.9, 90.2], 90.1)
    s = roles.summary(store, 'opening', 'r367')
    assert s['n'] == 2 and s['above'] == 2 and s['causal'] == 'association'
    assert roles.summary(store, 'predictor', 'r263')['note'].startswith('prediction quality')
    cands = [{'id': 'A', 'role': 'opening', 'evidence': roles.summary(store, 'opening', 'r367')},
             {'id': 'B', 'role': 'opening', 'evidence': roles.summary(store, 'opening', 'r488')},
             {'id': 'C', 'role': 'refinement', 'evidence': roles.summary(store, 'refinement', 'r23')},
             {'id': 'P', 'role': 'predictor', 'evidence': None}]
    al = roles.allocate(cands, 300)
    assert sum(al.values()) == 300 and 'P' not in al and al['B'] >= 10 and al['A'] > al['B']


def test_validated_gain_only_from_accepted_confirmation(store):
    x = store.create_experiment({'hypothesis': 'h', 'mode': 'DISCOVERY', 'kind': 'offline',
                                 'plan': fake_plan(rule_id='r1'), 'evidence': {'mode': 'DISCOVERY'}}, state='REVIEWING')
    store.transition(x, 'CONFIRM', 'controller', 'd')
    with pytest.raises(PermissionError):
        roles.record_validated_gain(store, store.get(x), {'rule_version': 1}, {}, 0.05, 0.02)
    y = store.create_experiment({'hypothesis': 'h', 'mode': 'CONFIRMATION', 'kind': 'offline',
                                 'plan': fake_plan(rule_id='r1'), 'evidence': {'mode': 'CONFIRMATION', 'artifacts': {}}},
                                state='REVIEWING')
    store.transition(y, 'ACCEPT', 'controller', 'd')
    assert roles.record_validated_gain(store, store.get(y), {'rule_version': 1}, {'donor': 'giab'}, 0.05, 0.02)
    assert store.role_evidence(role='validated_gain')[0]['rec']['note'].startswith('separate from the operational')


# ---- bundles ----------------------------------------------------------------------------------------------------
def _bundle(store, body='print(1)\n', review={'recommendation': 'ACCEPT'}):
    p = C.ROOT / f'gen_{abs(hash(body))}.py'
    p.write_text(body)
    return bundles.create(store, {'generator.py': str(p)}, 'opening_generator', entrypoint='generator.py',
                          supporting=['X1'], review=review, rollback_conditions=['2 rounds below baseline'])


def test_bundle_immutable_and_versioned(store):
    b1 = _bundle(store)
    assert _bundle(store) == b1                            # same content, same id
    b2 = _bundle(store, body='print(2)\n')
    assert b2 != b1                                        # a behavioural change is a new version
    import os
    import stat
    f = C.BUNDLES / b1 / 'generator.py'
    os.chmod(f, stat.S_IWUSR | stat.S_IRUSR)
    f.write_text('print(666)\n')
    with pytest.raises(RuntimeError):
        bundles.verify(b1)


def test_authorization_required_and_queue_and_rollback(store):
    b1 = _bundle(store)
    ok, why = bundles.authorize(store, b1)
    assert not ok and 'no applicable authorization' in why
    store.put_authorization('activate_bundle', b1, 'Boris', '"okay" 2026-11-16', standing=False)
    assert bundles.authorize(store, b1)[0]
    assert bundles.activate(store, b1, 'after the next submission')[0] == 'ACTIVE'
    b2 = _bundle(store, body='print(3)\n')
    store.put_authorization('activate_bundle', None, 'Boris', 'standing: opening generators', standing=True,
                            rec={'kinds': ['opening_generator']})
    assert bundles.authorize(store, b2)[0]                 # covered by the standing authorization
    x = store.create_experiment({'hypothesis': 'cmp', 'mode': 'CONFIRMATION', 'kind': 'offline',
                                 'plan': fake_plan(controlled=True, bundle_id=b1)}, state='RUNNING')
    st, why = bundles.activate(store, b2, 'next round')
    assert st == 'QUEUED' and x in why
    st, _ = bundles.activate(store, b2, 'next round', force=True)
    assert st == 'ACTIVE' and 'confounded' in store.get(x)['rec']
    bundles.rollback(store, b2, 'two rounds below baseline')
    assert bundles.active_pin()['bundle'] == b1
    assert 'sa_open.py set --cmd' in bundles.activation_instruction(b1)


def test_unreviewed_bundle_cannot_be_authorized(store):
    b = _bundle(store, body='x=1\n', review=None)
    store.put_authorization('activate_bundle', b, 'Boris', 'ref', standing=False)
    ok, why = bundles.authorize(store, b)
    assert not ok and 'independent review' in why


# ---- live (inactive) ----------------------------------------------------------------------------------------------
def test_live_stale_epoch_and_dry_run(store, gov):
    st = {'round_key': 'round_y', 'search': 2, 'written': time.time(), 'region': 'chr1:1-2'}
    batch = {'epoch': 1, 'rule_id': 'r23', 'configs_path': '/tmp/c.json', 'predict': {'score': [1, 2]},
             'exp_id': 'X1', 'family': 'F1', 'rule_version': 4}
    with pytest.raises(live.StaleEpoch):
        live.submit(gov, st, batch)
    batch['epoch'] = 2
    out = live.submit(gov, st, batch)
    assert out['submitted'] is False and 'inactive' in out['why'] and '--dry' in out['dry_run']
    assert 'rule_v=4' in out['dry_run'] and 'epoch=2' in out['dry_run']
    with pytest.raises(live.StaleEpoch):
        live.ingest_result({'search': 1}, {'epoch': 2})
    with pytest.raises(live.StaleEpoch):
        live.ingest_result({'search': 2, 'rule_version': 3}, {'epoch': 2, 'rule_version': 4})
    ctx = live.context_snapshot(st)
    assert 'donor' in ctx['missing'] and ctx['snapshot_hash']


# ---- audit and complete ingestion -----------------------------------------------------------------------------------
def test_audit_and_ingest_keep_entirely_failed_proposals(store, tmp_path):
    rk = 'round_' + 'a' * 16
    rows = [{'event': 'DONE', 'generator': 'smac3', 'score': 80.0, 'ts': 1, 'config_id': 'c0', 'runtime_s': 5},
            {'event': 'DONE', 'generator': 'agent', 'agent_rule': 'r1', 'agent_prop': 'p0001', 'score': 80.5, 'ts': 2,
             'status': 'SUCCESS', 'config_id': 'c1', 'runtime_s': 6, 'parent_hash': 'c0'},
            {'event': 'DONE', 'generator': 'agent', 'agent_rule': 'r2', 'agent_prop': 'p0002', 'failed': True,
             'status': 'CALLER_FAILURE', 'ts': 3, 'config_id': 'c2', 'runtime_s': 2},
            {'event': 'DONE', 'generator': 'agent', 'agent_rule': 'r2', 'agent_prop': 'p0002', 'failed': True,
             'status': 'CALLER_FAILURE', 'ts': 4, 'config_id': 'c3', 'runtime_s': 3}]
    tp = tmp_path / 'trials.jsonl'
    tp.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
    props = [{'round_key': rk, 'id': 'p0001', 'rule': 'r1', 'rule_version': 2},
             {'round_key': rk, 'id': 'p0002', 'rule': 'r2', 'rule_version': 1},
             {'round_key': rk, 'id': None, 'rule': 'r1', 'kind': 'seeds', 'rule_version': 2}]
    pp = tmp_path / 'proposals.jsonl'
    pp.write_text('\n'.join(json.dumps(p) for p in props) + '\n')
    dg = tmp_path / 'digest.json'
    dg.write_text(json.dumps({'agent': [{'prop': 'p0001'}]}))       # the digest knows only the scored proposal
    f = audit.round_audit(tp, pp, rk, digest_path=dg)
    assert f['entirely_failed_proposals']['n'] == 1 and f['entirely_failed_proposals']['missing_from_digest'] == ['p0002']
    assert f['failed_time']['engine_s'] == 5.0 and f['rows_without_rule_version'] == 3
    assert f['seed_files_without_identity'] == 1
    n = audit.ingest_round(store, tp, pp, rk)
    ev = {e['rec']['source']: e for e in store.role_evidence(role='refinement')}
    assert n == 2 and ev['p0002']['rec']['failed'] == 2 and ev['p0002']['rec']['cost_s'] == 5.0
    assert ev['p0001']['rec']['round_best_gain'] == pytest.approx(0.5) and ev['p0001']['rec']['final_selection']
    assert ev['p0001']['subject_version'] == '2' and ev['p0001']['rec']['parent_kind'] == 'draw_champion'
