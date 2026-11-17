"""The coverage test (Boris 11-17): our own promising areas found from the live rows, boxed, and judged on the
published key against the winner; the controller books it and never spawns a follow-up."""
import json
from pathlib import Path

import pytest

from conftest import SCORER
from sa_auto import coverage as CV
from sa_auto import scoring
from sa_auto.adapters.fake import FakeAdapter
from sa_auto.controller import Controller
from sa_auto.review import Sessions

META = {'axes': ['assembly_region_padding', 'active_probability_threshold', 'min_pruning', 'max_assembly_region_size',
                 'heterozygosity', 'pcr_indel_model', 'min_mapping_quality_score'],
        'axis_bounds': {'assembly_region_padding': [0, 500], 'active_probability_threshold': [0.001, 0.05],
                        'min_pruning': [2, 10], 'max_assembly_region_size': [100, 700],
                        'heterozygosity': [0.0001, 0.01], 'min_mapping_quality_score': [0, 60]},
        'log_axes': ['active_probability_threshold', 'heterozygosity'], 'axis_upper': {}}
A = {'assembly_region_padding': 13, 'active_probability_threshold': 0.02, 'min_pruning': 2,
     'max_assembly_region_size': 103, 'heterozygosity': 0.001, 'pcr_indel_model': 'AGGRESSIVE',
     'min_mapping_quality_score': 20}
B = {'assembly_region_padding': 30, 'active_probability_threshold': 0.003, 'min_pruning': 5,
     'max_assembly_region_size': 400, 'heterozygosity': 0.001, 'pcr_indel_model': 'NONE',
     'min_mapping_quality_score': 20}


def _round(tmp_path, monkeypatch):
    sm = tmp_path / 'smac3'
    k = 'round_' + 'cd' * 8
    (sm / k).mkdir(parents=True)
    (sm / k / 'meta.json').write_text(json.dumps(META))
    rows, i = [], 0
    for base, top, n in ((A, 85.90, 60), (B, 85.80, 12)):
        for j in range(n):
            p = dict(base, min_mapping_quality_score=20 + j % 5, heterozygosity=0.001 * (1 + 0.01 * j))
            rows.append({'event': 'DONE', 'config_id': f'c{i}', 'params': p, 'score': top - 0.001 * j, 'failed': False,
                         'ts': 1000 + i})
            i += 1
    rows.append({'event': 'DONE', 'config_id': 'far_low', 'params': dict(B, min_pruning=9, max_assembly_region_size=650,
                                                                         assembly_region_padding=2), 'score': 80.0,
                 'failed': False, 'ts': 5000})                                       # far, but 5.9 points down
    (sm / k / 'trials.jsonl').write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
    monkeypatch.setattr(CV, 'SMAC3', sm)
    return k


def test_areas_are_distinct_promising_and_boxed(tmp_path, monkeypatch):
    k = _round(tmp_path, monkeypatch)
    areas, info = CV.find_areas(k)
    assert len(areas) == 2 and info['live_best'] == pytest.approx(85.90)        # the far low row is not promising
    a, b = areas
    assert a['centre']['pcr_indel_model'] == 'AGGRESSIVE' and b['centre']['pcr_indel_model'] == 'NONE'
    assert a['n_members'] == 60 and b['n_members'] == 13          # the low row is 3 axes from B: same area, a member
    # padding uses the live cap 0-40: +-12.5% of 40 = 5 around 13
    assert a['box']['assembly_region_padding'] == [8, 18] and a['cats']['pcr_indel_model'] == ['AGGRESSIVE']
    assert set(a['cats']) <= set(CV.HARNESS_CATS)                 # nothing the harness keeps fixed
    lo, hi = a['box']['active_probability_threshold']
    assert lo < 0.02 < hi and hi <= 0.05
    assert len(a['seeds']) == CV.SEEDS_PER_AREA and a['seeds'][0]['params'] == a['centre']
    assert CV.another_area(info['axes'], A, B) and not CV.another_area(info['axes'], A, dict(A, min_pruning=3))


PUB_T = 400.0


class FakeCover(FakeAdapter):
    """Two areas: a1 holds a row 150 fewer region false calls than our own, scored at the published T."""

    def fetch(self, rid, dest):
        got = {}
        for i in range(2):
            files = super().fetch(rid, Path(dest) / f'a{i}')
            if i == 1:
                rp = Path(files['runs.jsonl'])
                rows = [json.loads(x) for x in rp.read_text().splitlines() if x.strip()]
                if not any(r.get('src') == 'better' for r in rows):
                    o = rows[0]
                    rfp = o['prof']['region_fp_snp'] + o['prof']['region_fp_indel'] - 150.0
                    c = scoring.components(o['cc'], rfp, self.t, path=self.scorer_path)
                    rows.append(dict(o, src='better', i=len(rows) + 1, score=c['score'], core=c['core'],
                                     prof={'region_fp_snp': rfp * 0.48, 'region_fp_indel': rfp * 0.52}))
                    rp.write_text('\n'.join(json.dumps(r, sort_keys=True) for r in rows) + '\n')
                    sp = Path(files['summary.json'])
                    sm = json.loads(sp.read_text())
                    sm['runs']['runs'] = len(rows)
                    sm['max_score'] = max(r['score'] for r in rows if r.get('src') != 'ours' and r.get('score') is not None)
                    sp.write_text(json.dumps(sm))
            got.update({f'a{i}/{n}': q for n, q in files.items()})
        return got


def _plan(winner):
    return {'kind': 'coverage', 'round_key': 'round_' + 'cd' * 8, 'adapter': 'fake', 'mode': 'DISCOVERY',
            'role': 'diagnostic', 'published_T': PUB_T, 'winner_score': winner, 'ours_published': 80.0,
            'areas': [{'centre_score': 85.9, 'n_members': 60}, {'centre_score': 85.8, 'n_members': 12}],
            'resources': {'hours': 0.5, 'evals': 1000, 'cpu_threads': 8, 'ram_gb': 16},
            'criteria': {'metric': 'best_minus_winner', 'accept_at_least': 0.0, 'reject_below': 0.0, 'min_scored': 5},
            'reject_conditions': ['x'], 'expected': {}, 'targets': PUB_T, 'author': 'coverage-test (code)',
            'follow_ups_left': 0}


def test_validate_reports_the_best_inside_each_area_against_the_winner(home):
    files = FakeCover(home / 'remote', t=PUB_T, scorer_path=SCORER).fetch('x', home / 'art')
    ev = CV.validate(files, _plan(winner=0.0), scorer_path=SCORER)
    assert len(ev['areas']) == 2 and ev['best_area'] == 1
    assert ev['best_minus_winner'] == pytest.approx(ev['areas'][1]['best_published'])        # winner 0.0
    assert ev['areas'][1]['best_published'] > ev['areas'][0]['best_published']
    assert ev['areas_beating_winner'] == 2 and not ev['deployable']
    high = CV.validate(files, _plan(winner=1000.0), scorer_path=SCORER)
    assert high['areas_beating_winner'] == 0 and high['best_minus_winner'] < 0


def test_controller_books_coverage_without_follow_ups(store, gov, home):
    fake = FakeCover(home / 'remote', t=PUB_T, scorer_path=SCORER)
    c = Controller(store, gov, {'fake': fake}, sessions=Sessions('rules'), scorer_path=SCORER,
                   targets_of=lambda e: PUB_T)
    x = c.submit('cov', _plan(winner=1000.0), mode='DISCOVERY', exp_id='XCOV_test')
    for _ in range(30):
        c.tick()
    r = store.get(x)
    assert r['state'] == 'REJECT' and r['rec']['next_action']['action'] == 'record_coverage'
    assert 'nothing inside our own areas' in r['rec']['next_action']['why']
    assert not store.get(x + '_confirm') and not store.get(x + '_cont')
