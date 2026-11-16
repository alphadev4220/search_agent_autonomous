"""CALIBRATION: the live-only instrument must reproduce our live score before any confirmation is read."""
import gzip
import json

import pytest

from sa_auto import calibration as CAL
from sa_auto import config as C
from sa_auto import review
from sa_auto.controller import Controller
from sa_auto.evidence import InvalidEvidence
from sa_auto.governor import Governor

PROF = {'tp_snp': 316.0, 'fn_snp': 13.0, 'fp_snp': 0.0, 'tp_indel': 52.0, 'fn_indel': 1.0, 'fp_indel': 0.0,
        'region_fp_snp': 476.0, 'region_fp_indel': 504.0, 'titv_query_snp': 2.149, 'hethom_query_snp': 1.848,
        'hethom_query_indel': 1.81}


def _world(tmp_path):
    data = tmp_path / 'ctests_data' / 'sa_e7a95976'
    data.mkdir(parents=True)
    cfg = {'assembly_region_padding': 23, 'min_pruning': 2}
    (data / 'ours_cfg.json').write_text(json.dumps(cfg))
    (data / 'round.json').write_text(json.dumps({'our_sub': 'sub1', 'chrom': 'chr10', 't_true': 383.0, 'ours': 82.784,
                                                'n_hat': 383.0, 'winner': 'x', 'winner_rs': 1, 'winner_ri': 2,
                                                'rank': 25}))
    (data / 'meta.json').write_text('{}')
    (data / 'field.json').write_text('[]')
    truth = tmp_path / 'truth'
    truth.mkdir()
    for f in ('truth.vcf.gz', 'mutations.vcf.gz'):
        with gzip.open(truth / f, 'wt') as g:
            g.write('#h\nchr10\t5\t.\tA\tC\n')
        (truth / (f + '.tbi')).write_bytes(b'x')
    trials = tmp_path / 'trials.jsonl'
    rows = [dict(PROF, event='DONE', params=dict(cfg, extra=1), score=84.98209672820416, fp_per_target=1.7986124132758299,
                 region_fp_total=981.0, config_id='222ca7458568'),
            dict(event='DONE', params={'assembly_region_padding': 9, 'min_pruning': 2}, score=80.0, fp_per_target=2.0,
                 region_fp_total=900.0)]
    trials.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
    return data, truth, trials


def test_build_takes_our_live_row_and_live_T(tmp_path):
    data, truth, trials = _world(tmp_path)
    cal = CAL.build('round_e7a95976eeb18b5b', data, truth, trials, tmp_path / 'variant')
    assert cal['live_T'] == pytest.approx(981.0 / 1.7986124132758299) and cal['published_T'] == 383.0
    assert cal['live_score'] == 84.98209672820416 and cal['published_score'] == 82.784
    field = json.loads((tmp_path / 'variant' / 'field.json').read_text())
    assert field[0]['m']['advanced_score'] == 84.98209672820416 and field[0]['m']['region_fp_snp'] == 476.0
    rj = json.loads((tmp_path / 'variant' / 'round.json').read_text())
    assert 'winner' not in rj and rj['t_true'] == pytest.approx(cal['live_T'])
    assert 'ours' not in rj and rj['n_hat'] == pytest.approx(cal['live_T'])        # the 11-16 review's findings
    assert 'ours' in rj['removed_post_reveal_keys']


def _log(tmp_path, ok=True, score=84.98209672820416, prof=None):
    p = tmp_path / 'harness.txt'
    pr = dict(PROF, **(prof or {}))
    p.write_text(f'## 08:00:00Z INSTRUMENT {"OK" if ok else "FAIL"}: our config -> score {score} vs published '
                 f'84.98209672820416; profile {pr!r}\n')
    return {'harness.txt': str(p)}


def test_validate_ok_fail_and_missing(tmp_path):
    plan = {'calibration': {'live_profile': PROF, 'published_score': 82.784, 'live_T': 545.4, 'published_T': 383.0}}
    ev = CAL.validate(_log(tmp_path), plan)
    assert ev['calibration_reproduced'] == 1.0 and ev['abs_diff'] == 0 and ev['profile_differences'] == {}
    assert ev['live_minus_published'] == pytest.approx(84.98209672820416 - 82.784) and ev['mode'] == 'CALIBRATION'
    ev = CAL.validate(_log(tmp_path, ok=False, score=84.9, prof={'region_fp_snp': 480.0}), plan)
    assert ev['calibration_reproduced'] == 0.0 and ev['profile_differences'] == {'region_fp_snp': (480.0, 476.0)}
    (tmp_path / 'harness.txt').write_text('## nothing here\n')
    with pytest.raises(InvalidEvidence):
        CAL.validate({'harness.txt': str(tmp_path / 'harness.txt')}, plan)


class _CalAdapter:
    pool = 'fake'

    def __init__(self, d, ok):
        self.d, self.ok, self.started = d, ok, set()

    def identities(self, plan):
        return {'adapter': 'calfake', 'engine': 'x'}

    def external_busy(self):
        return False, ''

    def priority_busy(self, own=None):
        return False, ''

    def lookup(self, rid):
        return {'state': 'registered'} if rid in self.started else None

    def launch(self, rid, plan):
        self.started.add(rid)
        return {'state': 'registered'}

    def status(self, rid):
        return {'state': 'finished', 'use': {}, 'detail': ''}

    def stop(self, rid):
        pass

    def fetch(self, rid, dest):
        dest.mkdir(parents=True, exist_ok=True)
        f = _log(dest, ok=self.ok, score=84.98209672820416 if self.ok else 84.9)
        return f


@pytest.mark.parametrize('ok,state,action', [(True, 'CONFIRM', 'record_calibration'), (False, 'REJECT', 'stop')])
def test_calibration_through_the_controller(store, home, ok, state, action):
    gov = Governor(store, profile=None, problems=['t'])
    ad = _CalAdapter(home / 'r', ok)
    c = Controller(store, gov, {'cal': ad}, sessions=review.Sessions('rules', governor=gov))
    plan = {'kind': 'calibration', 'round_key': 'round_' + 'e' * 16, 'adapter': 'cal', 'mode': 'CALIBRATION',
            'role': 'calibration', 'calibration': {'live_profile': PROF, 'published_score': 82.784},
            'resources': {'hours': 0.5, 'evals': 10}, 'author': 'main-session',
            'criteria': {'metric': 'calibration_reproduced', 'accept_at_least': 1.0, 'reject_below': 1.0, 'min_scored': 1},
            'reject_conditions': ['instrument fails'], 'expected': {'calibration_reproduced': 1.0}}
    x = c.submit('calibrate', plan, mode='CALIBRATION')
    for _ in range(10):
        c.tick()
    e = store.get(x)
    # the rules reviewer is a recorded FALLBACK: a reproduced calibration stays CONFIRM until an Opus review
    assert e['state'] == state and e['rec']['evidence']['calibration_reproduced'] == (1.0 if ok else 0.0)
    if ok:
        assert 'DIFFERENT condition' in e['rec']['decision_reason']
    else:
        assert e['rec']['next_action']['action'] == action
    assert not store.get(f'{x}_confirm') and not store.get(f'{x}_cont')      # a calibration never spawns follow-ups


def test_calibration_accepts_with_a_policy_model_review():
    ev = {'mode': 'CALIBRATION', 'calibration_reproduced': 1.0, 'scored': 1}
    plan = {'criteria': {'metric': 'calibration_reproduced', 'accept_at_least': 1.0, 'reject_below': 1.0,
                         'min_scored': 1}}
    v = {'recommendation': 'ACCEPT', '_session': {'fallback': False}}
    assert review.decide(plan, ev, v)[0] == 'ACCEPT'
    assert review.decide(plan, dict(ev, calibration_reproduced=0.0), v)[0] == 'REJECT'
