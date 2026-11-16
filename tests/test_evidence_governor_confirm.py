import json
import random
import time

import pytest

from conftest import ARCHIVE, ARCHIVE_T, SCORER, fake_plan
from sa_auto import config as C
from sa_auto import confirm, evidence, knowledge, review, scoring
from sa_auto.adapters.fake import synth_rows
from sa_auto.governor import Governor


# ---- scoring through the loaded implementation -----------------------------------------------------------------
def test_components_are_the_scorers_own(home):
    mod, sha = scoring.scorer()
    cc = {'snp_hom': [6000, 400, 5], 'snp_het': [11000, 900, 450], 'indel_1bp': [1450, 150, 160],
          'indel_2_3bp': [640, 90, 120], 'indel_4_7bp': [490, 60, 120], 'indel_8bp': [190, 35, 100]}
    comp = scoring.components(cc, 950.0, 400.0)
    assert comp['score'] == mod.compute_score_v2({'fp_per_target': 950.0 / 400.0}, scoring.class_counts(cc))
    assert comp['scorer_sha256'] == sha == scoring.sha256_file(SCORER)
    # the parts add up to the score exactly (nonlinear germline term included)
    lost = sum(c['points_lost'] for c in comp['classes'].values()) + comp['germline_points_lost']
    assert abs((100.0 - lost) - comp['score']) < 1e-9
    d = scoring.delta(comp, scoring.components(dict(cc, indel_1bp=[1460, 140, 150]), 940.0, 400.0))
    assert d['classes']['indel_1bp']['tp'] == 10 and d['score'] > 0


def test_gate_zero_is_reported_not_mismatched(home, tmp_path):
    rows = synth_rows(5)
    rows[2]['score'] = 0.0                              # the harness gate zeroed it
    p = tmp_path / 'runs.jsonl'
    p.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
    (tmp_path / 'summary.json').write_text(json.dumps({'runs': {'runs': 6},
                                                      'max_score': max(r['score'] for r in rows[1:])}))
    (tmp_path / 'harness.txt').write_text('INSTRUMENT OK\n')
    ev = evidence.validate_c_result({'runs.jsonl': str(p), 'summary.json': str(tmp_path / 'summary.json'),
                                     'harness.txt': str(tmp_path / 'harness.txt')}, 400.0)
    assert ev['gated'] == 1


@pytest.mark.skipif(not ARCHIVE.exists(), reason='archived experiment fixture not present')
def test_archived_experiment_reproduces_through_the_scorer():
    """Every one of the archived run's scored rows is re-derived exactly by the loaded scorer at the round's T."""
    files = {'runs.jsonl': str(ARCHIVE / 'runs.jsonl'), 'summary.json': str(ARCHIVE / 'summary.json'),
             'harness.txt': str(ARCHIVE / f'{ARCHIVE.name}.txt')}
    ev = evidence.validate_c_result(files, ARCHIVE_T, scorer_path=SCORER, mode='REPLAY')
    assert ev['scored'] == 12252 and ev['failed'] == 381
    assert ev['baseline'] is not None and ev['best']['score'] == pytest.approx(82.69844085836314)
    assert ev['deployable'] is False


# ---- governor --------------------------------------------------------------------------------------------------
class _Ad:
    pool = 'C'

    def external_busy(self):
        return False, 'idle'

    def priority_busy(self, own=None):
        return False, 'none'


def test_expensive_pool_refused_without_active_and_profile(store):
    g = Governor(store)                                  # reads the (absent) profile
    ok, why = g.expensive_allowed('C')
    assert not ok and 'inactive' in why
    C.ACTIVE_FLAG.write_text('x')
    ok, why = Governor(store).expensive_allowed('C')
    assert not ok and 'no budget profile' in why
    prof = {'approved_by': 'Boris', 'approval_ref': 'test', 'enabled_pools': {'C': True},
            'limits': {k: 1 for k in C.REQUIRED_LIMITS}}
    C.BUDGET_PROFILE.write_text(json.dumps(prof))
    ok, why = Governor(store).expensive_allowed('C')
    assert ok, why


def test_profile_incomplete_lists_missing(store):
    C.BUDGET_PROFILE.write_text(json.dumps({'limits': {'c_max_hours_per_day': 2}}))
    p, probs = C.load_budget_profile()
    assert p is None and any('c_max_cpu_threads' in x for x in probs) and any('approved_by' in x for x in probs)


def test_ceiling_and_extension_rules(store):
    g = Governor(store, profile=None, problems=['t'])
    from sa_auto.adapters.fake import FakeAdapter
    ad = FakeAdapter(C.ROOT / 'r')
    x = store.create_experiment({'hypothesis': 'h', 'mode': 'DISCOVERY', 'kind': 'offline',
                                 'plan': fake_plan(resources={'hours': 99})}, state='WAIT_RESOURCE')
    rid, why = g.try_reserve(store.get(x), ad)
    assert rid is None and 'ceilings' in why
    y = store.create_experiment({'hypothesis': 'h', 'mode': 'DISCOVERY', 'kind': 'offline',
                                 'plan': fake_plan(resources={'hours': 1})}, state='WAIT_RESOURCE')
    rid, why = g.try_reserve(store.get(y), ad)
    assert rid
    with pytest.raises(PermissionError):
        g.extend(y, {'hours': 1}, 'need more', requested_by='agent', authorized_by='agent')   # no self-extension
    with pytest.raises(PermissionError):
        g.extend(y, {'hours': 1}, '', requested_by='agent', authorized_by='Boris')             # no reason
    am = g.extend(y, {'hours': 1}, 'the climb is still rising', requested_by='agent', authorized_by='Boris')
    assert am['hours'] == 2.0


# ---- decisions -------------------------------------------------------------------------------------------------
def test_discovery_never_accept_and_reviewer_only_lowers():
    plan = fake_plan()
    ev = {'mode': 'DISCOVERY', 'best_minus_baseline': 0.5, 'scored': 50}
    assert review.decide(plan, ev, {'recommendation': 'ACCEPT'})[0] == 'CONFIRM'
    evc = dict(ev, mode='CONFIRMATION')
    assert review.decide(plan, evc, {'recommendation': 'ACCEPT'})[0] == 'ACCEPT'
    assert review.decide(plan, evc, {'recommendation': 'REJECT'})[0] == 'REJECT'          # the reviewer can veto
    bad = dict(evc, best_minus_baseline=-0.1)
    assert review.decide(plan, bad, {'recommendation': 'ACCEPT'})[0] == 'REJECT'          # but never raise
    cut = dict(bad, ended_early='yielded: C runnable tasks: 30.0 foreign')
    assert review.decide(plan, cut, {'recommendation': 'REJECT'})[0] == 'CONTINUE'        # a truncated search never REJECTs


# ---- confirmation: live-only decisions -----------------------------------------------------------------------------
def _rounds(seed, published_noise=None):
    rnd = random.Random(seed)
    out = []
    for k in range(4):
        live = [{'i': i, 'kind': 'vcf', 'score': 80 + rnd.random(), 'params': {'p': i}} for i in range(30)]
        pub = {evidence.config_hash(r['params']): (published_noise() if published_noise else r['score'] - 0.1)
               for r in live}
        out.append({'round_key': f'round_{k}', 'live_rows': live, 'baseline_published': 80.2, 'published_of': pub,
                    'cost': {'h': 1}, 'baseline_cost': {'h': 1}})
    return out


def test_confirmation_decisions_ignore_published_values():
    crit = {'min_rounds': 3, 'min_mean_gain': 0.01, 'max_losses': 1}
    a = confirm.run_protocol({'name': 'm', 'v': 1}, _rounds(7), crit)
    rnd = random.Random(99)
    b = confirm.run_protocol({'name': 'm', 'v': 1}, _rounds(7, published_noise=lambda: rnd.uniform(-50, 150)), crit)
    assert confirm.decisions_only(a) == confirm.decisions_only(b)        # arbitrary published values: same decisions
    assert a['method_hash'] == b['method_hash'] and a['n'] == 4


def test_view_blocks_post_reveal(store):
    t0 = time.time()
    knowledge.record(store, 'round_x', 'bam_profile', 'PRE_SEARCH', t0 - 100, 'db_seed', {'depth_median': 30})
    knowledge.record(store, 'round_x', 'recovered_T', 'DURING_SEARCH', t0 - 50, 'recovery', 412)
    knowledge.record(store, 'round_x', 'published_T', 'POST_REVEAL', t0 + 3600, 'reveal', 400)
    v = knowledge.View(store, 'round_x', 'CONFIRMATION', as_of=t0)
    assert v.get('recovered_T') == 412 and v.reads[-1]['availability'] == 'DURING_SEARCH'
    with pytest.raises(knowledge.Leakage):
        v.get('published_T')
    early = knowledge.View(store, 'round_x', 'LIVE', as_of=t0 - 75)
    with pytest.raises(knowledge.Unavailable):
        early.get('recovered_T')                         # not yet available at that time
    snap = v.snapshot(expected_names=('bam_profile', 'recovered_T', 'donor'))
    assert snap['missing'] == ['donor'] and 'published_T' not in snap['values']
    assert knowledge.View(store, 'round_x', 'DISCOVERY', as_of=t0 + 7200).get('published_T') == 400


def test_retrieval_wins_and_losses_and_time(store):
    past = [{'round_key': 'w', 'features': {'depth_median': 30, 'read_len': 150}, 'outcome': {'rank': 1},
             'revealed_at': 10},
            {'round_key': 'l', 'features': {'depth_median': 31, 'read_len': 150}, 'outcome': {'rank': 25},
             'revealed_at': 10},
            {'round_key': 'future', 'features': {'depth_median': 30, 'read_len': 150}, 'outcome': {'rank': 1},
             'revealed_at': 99}]
    hits = knowledge.retrieve({'features': {'depth_median': 30, 'read_len': 150, 'clip_frac': 0.01}, 'as_of': 50}, past)
    assert [h['round_key'] for h in hits] == ['w', 'l'] and not hits[1]['won']
    assert 'clip_frac' in hits[0]['features_missing']


def test_live_variant_has_no_post_reveal(tmp_path):
    src = tmp_path / 'data'
    src.mkdir()
    (src / 'round.json').write_text(json.dumps({'t_true': 383, 'winner': 'x', 'winner_rs': 1, 'winner_ri': 2,
                                               'rank': 25, 'region': 'chr10:1-2', 'our_sub': 'old'}))
    (src / 'meta.json').write_text('{}')
    rec = tmp_path / 'rec'
    rec.mkdir()
    import gzip
    for f in ('truth.vcf.gz', 'mutations.vcf.gz'):
        with gzip.open(rec / f, 'wt') as g:
            g.write('#h\nchr10\t5\t.\tA\tC\n')
        (rec / (f + '.tbi')).write_bytes(b'x')
    man = confirm.build_live_variant(src, rec, 412.0, 'sub1', {'advanced_score': 82.5}, tmp_path / 'live')
    assert confirm.check_no_leak(tmp_path / 'live')
    rj = json.loads((tmp_path / 'live' / 'round.json').read_text())
    assert rj['t_true'] == 412.0 and 'winner' not in rj and man['provenance']['pub'].startswith('recovered')


# ---- the C priority sampler: our own run's load is never priority work -------------------------------------------
def test_foreign_sampler_counts_own_tree_as_own(tmp_path):
    import subprocess, sys
    from sa_auto.adapters.ctest import _FOREIGN_PY
    name = 'sa_au_selftest_x9'
    busy = 'import sys,time\nt=time.time()+6\nwhile time.time()<t: pass\n'
    kids = [subprocess.Popen([sys.executable, '-c', busy, name]) for _ in range(3)]   # 3 busy procs named like a run
    try:
        out = subprocess.run([sys.executable, '-', name], input=_FOREIGN_PY, capture_output=True, text=True,
                             timeout=30).stdout.split()
        mine, foreign = float(out[-2]), float(out[-1])
        assert mine >= 2.0                     # the busy children (and the sampler itself) are ours
    finally:
        for k in kids:
            k.kill()
