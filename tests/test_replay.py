"""Replay pairs: arm seeds from a live round, rule versions, verdicts, the noise threshold, pair evidence and the
controller path from plan to the agent's replay record."""
import json
from pathlib import Path

import pytest

from conftest import SCORER, fake_plan
from sa_auto import replay as RP
from sa_auto import scoring
from sa_auto.adapters.fake import FakeAdapter
from sa_auto.controller import Controller
from sa_auto.review import Sessions


# ---- a synthetic live round ----------------------------------------------------------------------------------------
def _live_round(tmp_path, monkeypatch):
    sm = tmp_path / 'smac3'
    k = 'round_' + 'ab' * 8
    d = sm / k
    d.mkdir(parents=True)
    rows = []
    for i in range(30):                                   # the live search before the agent: scores rise with time
        rows.append({'event': 'DONE', 'config_id': f'c{i:03d}', 'params': {'p': i}, 'score': 80.0 + i * 0.1,
                     'failed': False, 'start_ts': 1000.0 + i, 'finish_ts': 1000.5 + i, 'ts': 1000.5 + i,
                     'generator': 'smac3'})
    rows.append({'event': 'DONE', 'config_id': 'c010', 'params': {'p': 10}, 'score': 81.0, 'failed': False,
                 'start_ts': 1011.0, 'finish_ts': 1011.5, 'ts': 1011.5, 'generator': 'polish'})      # a repeat
    rows.append({'event': 'DONE', 'config_id': 'bad', 'params': {'p': -1}, 'score': None, 'failed': True,
                 'start_ts': 1012.0, 'finish_ts': 1012.5, 'ts': 1012.5, 'generator': 'smac3'})
    for j in range(5):                                    # the rule's first proposal, taken at t 1100
        rows.append({'event': 'DONE', 'config_id': f'a{j}', 'params': {'p': 100 + j}, 'score': 82.0 + j * 0.01,
                     'failed': False, 'start_ts': 1100.0 + j, 'finish_ts': 1101.0 + j, 'ts': 1101.0 + j,
                     'generator': 'agent', 'agent_rule': 'r7', 'agent_prop': 'p0002'})
    for i in range(30, 40):                               # later live knowledge: must NOT reach either arm
        rows.append({'event': 'DONE', 'config_id': f'c{i:03d}', 'params': {'p': i}, 'score': 90.0 + i * 0.1,
                     'failed': False, 'start_ts': 1200.0 + i, 'finish_ts': 1200.5 + i, 'ts': 1200.5 + i,
                     'generator': 'smac3'})
    rows.append({'event': 'DONE', 'config_id': 'a9', 'params': {'p': 900}, 'score': 95.0, 'failed': False,
                 'start_ts': 1300.0, 'finish_ts': 1301.0, 'ts': 1301.0, 'generator': 'agent', 'agent_rule': 'r7',
                 'agent_prop': 'p0009'})                  # its LATER proposal: never used
    (d / 'trials.jsonl').write_text('\n'.join(json.dumps(r) for r in rows) + '\n{"event": "DO')   # torn last line
    (d / 'agent.jsonl').write_text('\n'.join(json.dumps(e) for e in (
        {'event': 'taken', 'id': 'p0001', 'rule': 'r3'}, {'event': 'taken', 'id': 'p0002', 'rule': 'r7'},
        {'event': 'taken', 'id': 'p0009', 'rule': 'r7'})) + '\n')
    monkeypatch.setattr(RP, 'SMAC3', sm)
    return k


def test_arm_seeds_use_only_what_was_known(tmp_path, monkeypatch):
    k = _live_round(tmp_path, monkeypatch)
    assert RP.first_proposal(k, 'r7')[0] == 'p0002'
    s = RP.arm_seeds(k, 'r7', 'p0002', base_k=10)
    base_p = [x['params']['p'] for x in s['base']]
    assert base_p == list(range(29, 19, -1))              # the top 10 finished before t0, best first, no repeats
    assert all(p < 30 for p in base_p)                    # nothing from after the proposal was taken
    added = [x['params']['p'] for x in s['with'][len(s['base']):]]
    assert added == [100, 101, 102, 103, 104]             # the first proposal only (not p0009's 900)
    assert s['meta']['champion_then'] == pytest.approx(82.9) and s['meta']['rule_n'] == 5
    null = RP.arm_seeds(k, None, None, base_k=10)
    assert null['with'] == null['base'] and null['meta']['t0'] == 1100.0


def test_version_ts_counts_only_behaviour_edits():
    r = {'created': '2026-11-10T00:00:00Z', 'history': [
        {'ts': '2026-11-10T00:00:00Z', 'what': 'created'},
        {'ts': '2026-11-11T00:00:00Z', 'what': 'edited move, why: tighter'},
        {'ts': '2026-11-12T00:00:00Z', 'what': 'edited why: wording'},
        {'ts': '2026-11-12T06:00:00Z', 'what': 'status proven (record: ...)'}]}
    assert RP.version_ts(r) == '2026-11-11T00:00:00Z'
    r['history'].append({'ts': '2026-11-13T00:00:00Z', 'what': 'edited generator (the move template is gone): v2'})
    assert RP.version_ts(r) == '2026-11-13T00:00:00Z'


def test_noise_threshold_and_verdicts():
    recs = [{'null': True, 'gain': 0.01}]
    assert RP.noise_threshold(recs) is None               # one null pair is not a noise estimate
    recs.append({'null': True, 'gain': -0.03})
    assert RP.noise_threshold(recs) == pytest.approx(0.045)
    v = 'T1'
    mk = lambda k, g, verdict, vt=v: {'rule': 'r7', 'rule_version_ts': vt, 'round_key': k, 'gain': g, 'verdict': verdict}
    assert RP.rule_verdict([mk('k1', 0.1, 'closes')], 'r7', v)['state'] == 'pending'
    assert RP.rule_verdict([mk('k1', 0.1, 'closes'), mk('k2', 0.2, 'closes')], 'r7', v)['state'] == 'proven'
    assert RP.rule_verdict([mk('k1', 0.1, 'closes'), mk('k2', 0.2, 'closes'), mk('k3', -0.2, 'worse')],
                           'r7', v)['state'] == 'failed'
    assert RP.rule_verdict([mk('k1', 0.1, 'closes'), mk('k2', 0.0, 'no_effect')], 'r7', v)['state'] == 'failed'
    # an older version's pairs never count for the current one
    assert RP.rule_verdict([mk('k1', 0.1, 'closes', 'T0'), mk('k2', 0.2, 'closes', 'T0')], 'r7', v)['state'] == 'pending'


# ---- pair evidence -------------------------------------------------------------------------------------------------
LIVE_T, PUB_T = 400.0, 380.0


class FakePair(FakeAdapter):
    """Two arms from the same synthetic run ('with' also holds one clearly better row, 120 fewer region false calls than
    our own row, at the live T) and the screen: our row and the two live picks scored at the PUBLISHED T."""

    def fetch(self, rid, dest):
        from sa_auto.confirm import choose_final
        dest = Path(dest)
        got, picks, ours = {}, {}, None
        for arm in ('base', 'with'):
            files = super().fetch(rid, dest / arm)
            rp = Path(files['runs.jsonl'])
            rows = [json.loads(x) for x in rp.read_text().splitlines() if x.strip()]
            for r in rows:                          # one config per row (the synthetic params collide; real ones do not)
                r['params'] = dict(r['params'], row=r['i'])
            rp.write_text('\n'.join(json.dumps(r, sort_keys=True) for r in rows) + '\n')
            if arm == 'with' and not any(r.get('src') == 'better' for r in rows):
                o = rows[0]
                rfp = o['prof']['region_fp_snp'] + o['prof']['region_fp_indel'] - 120.0
                comp = scoring.components(o['cc'], rfp, self.t, path=self.scorer_path)
                rows.append(dict(o, src='better', i=len(rows) + 1, score=comp['score'], core=comp['core'],
                                 params=dict(o['params'], row=len(rows) + 1),
                                 prof={'region_fp_snp': rfp * 0.48, 'region_fp_indel': rfp * 0.52}))
                rp.write_text('\n'.join(json.dumps(r, sort_keys=True) for r in rows) + '\n')
                sp = Path(files['summary.json'])
                sm = json.loads(sp.read_text())
                sm['runs']['runs'] = len(rows)
                sm['max_score'] = max(r['score'] for r in rows if r.get('src') != 'ours' and r.get('score') is not None)
                sp.write_text(json.dumps(sm))
            ours = rows[0]
            picks[arm] = choose_final([r for r in rows if r.get('src') != 'ours' and r.get('kind') == 'vcf'])
            got.update({f'{arm}/{n}': q for n, q in files.items()})

        def at_pub(r, src, i):
            rfp = r['prof']['region_fp_snp'] + r['prof']['region_fp_indel']
            c = scoring.components(r['cc'], rfp, PUB_T, path=self.scorer_path)
            return dict(r, src=src, i=i, score=c['score'], core=c['core'])
        scr = [at_pub(ours, 'ours', 1), at_pub(picks['base'], 'pick_base', 2), at_pub(picks['with'], 'pick_with', 3)]
        sd = dest / 'screen'
        sd.mkdir(parents=True, exist_ok=True)
        (sd / 'runs.jsonl').write_text('\n'.join(json.dumps(r, sort_keys=True) for r in scr) + '\n')
        (sd / 'summary.json').write_text(json.dumps({'runs': {'runs': 3}, 'minutes': 0.1,
                                                     'max_score': max(r['score'] for r in scr[1:])}))
        (sd / 'harness.txt').write_text(f'## INSTRUMENT OK: our config -> score {scr[0]["score"]}\n## END runs\n')
        got.update({f'screen/{n}': str(sd / n) for n in ('runs.jsonl', 'summary.json', 'harness.txt')})
        pk = dest / 'picks.json'
        if not pk.exists():
            pk.write_text(json.dumps({a: {'params': picks[a]['params'], 'live_score': picks[a]['score']}
                                      for a in ('base', 'with')}))
        got['picks.json'] = str(pk)
        return got


def _pair_plan(tmp_path, rule='r7', thr=0.02):
    return {'kind': 'replay_pair', 'round_key': 'round_' + 'ab' * 8, 'adapter': 'fake', 'mode': 'CONFIRMATION',
            'role': 'replay', 'resources': {'hours': 0.5, 'evals': 1000, 'cpu_threads': 8, 'ram_gb': 16},
            'calibration': {'live_T': LIVE_T, 'published_T': PUB_T},
            'replay': {'rule': rule, 'prop': 'p0002', 'version_ts': 'T1', 'threshold': thr, 'winner_score': 90.0,
                       'seeds': {'base': [], 'with': []}, 'meta': {},
                       'records_path': str(tmp_path / 'replays.jsonl')},
            'criteria': ({'metric': 'pair_gain', 'accept_at_least': thr, 'reject_below': thr, 'min_scored': 5} if rule
                         else {'metric': 'null_pair_measured', 'accept_at_least': 1.0, 'reject_below': 1.0,
                               'min_scored': 5}),
            'reject_conditions': ['x'], 'expected': {'pair_gain': [thr, None]}, 'targets': LIVE_T,
            'author': 'replay-queue (code)', 'follow_ups_left': 0}


def test_validate_pair_scores_live_choice_on_published_T(home, tmp_path):
    fake = FakePair(home / 'remote', t=LIVE_T, scorer_path=SCORER)
    files = fake.fetch('x', home / 'art')
    plan = _pair_plan(tmp_path)
    ev = RP.validate_pair(files, plan, scorer_path=SCORER)
    for arm in ('base', 'with'):
        rows = [json.loads(x) for x in open(files[f'{arm}/runs.jsonl']) if x.strip()]
        ch = max((r for r in rows if r.get('src') != 'ours' and r.get('kind') == 'vcf'), key=lambda r: r['score'])
        rfp = ch['prof']['region_fp_snp'] + ch['prof']['region_fp_indel']
        pub = scoring.components(ch['cc'], rfp, PUB_T, path=SCORER)['score']
        assert ev['arms'][arm]['published_score'] == pytest.approx(pub)       # chosen live, scored at published T
        assert ev['arms'][arm]['gap_to_winner'] == pytest.approx(90.0 - pub)
    assert ev['pair_gain'] == pytest.approx(ev['arms']['with']['published_score'] - ev['arms']['base']['published_score'])
    assert ev['pair_gain'] > 0                                                # the shifted arm is better
    # the pick C made must be its arm's best live row: a pick that differs is refused
    pk = json.loads(Path(files['picks.json']).read_text())
    pk['with']['params'] = dict(pk['with']['params'], min_pruning=99)
    Path(files['picks.json']).write_text(json.dumps(pk))
    with pytest.raises(Exception, match='pick C made'):
        RP.validate_pair(files, plan, scorer_path=SCORER)


def test_controller_books_pairs_on_the_replay_record(store, gov, home, tmp_path):
    fake = FakePair(home / 'remote', t=LIVE_T, scorer_path=SCORER)
    c = Controller(store, gov, {'fake': fake}, sessions=Sessions('rules'), scorer_path=SCORER,
                   targets_of=lambda e: LIVE_T)
    x = c.submit('pair r7', _pair_plan(tmp_path), mode='CONFIRMATION', exp_id='XRP_r7_test')
    n = c.submit('null', _pair_plan(tmp_path, rule=None), mode='CONFIRMATION', exp_id='XNULL_test')
    for _ in range(40):
        c.tick()
    # the rules backend is not the requested Opus model: a different condition, capped at CONFIRM
    assert store.get(x)['state'] == 'CONFIRM' and store.get(n)['state'] == 'CONFIRM'
    assert store.get(x)['rec']['next_action']['action'] == 'record_replay'
    assert not store.get(x + '_confirm') and not store.get(x + '_cont')       # a pair never spawns follow-ups
    recs = RP.read_records(tmp_path / 'replays.jsonl')
    assert {r['exp'] for r in recs} == {x, n}
    rr = next(r for r in recs if r['exp'] == x)
    assert rr['verdict'] == 'not_accepted' and rr['rule'] == 'r7' and rr['rule_version_ts'] == 'T1'
    assert RP.rule_verdict(recs + [dict(rr, round_key='k2')], 'r7', 'T1')['pairs'] == 0     # never counted
    assert next(r for r in recs if r['exp'] == n)['null'] is True
    assert RP.record(x, store.get(x)['rec']['plan'], store.get(x)['rec']['evidence'], 'ACCEPT',
                     path=tmp_path / 'replays.jsonl') is False               # idempotent


def test_replay_plan_validation():
    from sa_auto.controller import validate_plan
    p = fake_plan(kind='replay_pair', mode='CONFIRMATION')
    assert 'replay_pair' in validate_plan(p)
    p.update(calibration={'live_T': 1.0}, replay={'rule': 'r7'})
    assert validate_plan(p) is None


def test_record_counts_a_gain_only_when_accepted(tmp_path):
    plan = _pair_plan(tmp_path)
    ev = {'pair_gain': 0.05, 'arms': {'base': {'gap_to_winner': 0.3}, 'with': {'gap_to_winner': 0.25}}}
    p = tmp_path / 'r.jsonl'
    RP.record('e1', plan, ev, 'ACCEPT', path=p)
    RP.record('e2', dict(plan, round_key='round_' + 'cd' * 8), ev, 'REJECT', path=p)          # the reviewer vetoed
    RP.record('e3', dict(plan, round_key='round_' + 'ef' * 8), dict(ev, pair_gain=-0.05), 'REJECT', path=p)
    v = {r['exp']: r['verdict'] for r in RP.read_records(p)}
    assert v == {'e1': 'closes', 'e2': 'not_accepted', 'e3': 'worse'}
    assert RP.rule_verdict(RP.read_records(p), 'r7', 'T1') == dict(RP.rule_verdict(RP.read_records(p), 'r7', 'T1'),
                                                                     state='failed', pairs=2, closes=1, worse=1)


# ---- the three jobs ------------------------------------------------------------------------------------------------
def _add_seed_rows(k, n=256, prop='s02', rule='r7'):
    p = RP.SMAC3 / k / 'trials.jsonl'
    txt = p.read_text().rsplit('\n', 1)[0] + '\n'               # drop the torn last line
    rows = [{'event': 'DONE', 'config_id': f'sd{i}', 'params': {'p': 5000 + i}, 'score': 70.0, 'failed': i % 10 == 0,
             'start_ts': 2000.0 + (n - i), 'finish_ts': 2001.0 + (n - i), 'ts': 2001.0 + (n - i),
             'generator': 'agent', 'design_source': 'agent_seed', 'agent_rule': rule, 'agent_prop': prop, 'search': 2}
            for i in range(n)]
    p.write_text(txt + '\n'.join(json.dumps(r) for r in rows) + '\n')


def test_first_proposal_by_job(tmp_path, monkeypatch):
    k = _live_round(tmp_path, monkeypatch)
    d = {'agent': [{'prop': 'p0002', 'rule': 'r7', 'kind': 'redraw'}, {'prop': 'p0009', 'rule': 'r7', 'kind': 'opening'}],
         'seeded': [{'search': 3, 'rule': 'r7'}, {'search': 2, 'rule': 'r7'}]}
    assert RP.first_proposal(k, 'r7', 'refinement', d)[0] == 'p0002'
    assert RP.first_proposal(k, 'r7', 'opening', d)[0] == 'p0009'
    assert RP.first_proposal(k, 'r7', 'seeds', d)[0] == 's02'              # the earliest seeded search
    assert RP.first_proposal(k, 'r3', 'seeds', d) == (None, None)
    assert [RP.job_of_kind(x) for x in ('opening', 'seeds', 'redraw', 'generated', None)] == \
        ['opening', 'seeds', 'refinement', 'refinement', 'refinement']


def test_seed_pair_swaps_seeds_in_at_the_live_share(tmp_path, monkeypatch):
    k = _live_round(tmp_path, monkeypatch)
    _add_seed_rows(k, n=256)
    s = RP.seed_arm_seeds(k, 'r7', 's02')
    assert s['base'] == [] and s['random'] == {'base': 48, 'with': 16}     # 256 of 384 starts -> 32 of 48
    assert len(s['with']) == 32
    assert [x['params']['p'] for x in s['with'][:3]] == [5255, 5254, 5253]  # in the order the miner read them
    assert s['meta']['seeds_failed_live'] == 26 and s['meta']['seeds_used'] == 32
    with pytest.raises(ValueError):
        RP.seed_arm_seeds(k, 'r7', 's09')


def test_noise_and_verdicts_are_per_kind_and_job():
    recs = [{'null': True, 'gain': 0.01}, {'null': True, 'gain': -0.03},
            {'null': True, 'gain': 0.2, 'job': 'seeds'}]
    assert RP.noise_threshold(recs, 'known') == pytest.approx(0.045)
    assert RP.noise_threshold(recs, 'seeds') is None                         # one seed null is not enough
    recs.append({'null': True, 'gain': -0.1, 'job': 'seeds'})
    assert RP.noise_threshold(recs, 'seeds') == pytest.approx(0.3)           # fresh searches scatter more
    mk = lambda k, job: {'rule': 'r7', 'rule_version_ts': 'T1', 'round_key': k, 'gain': 0.5, 'verdict': 'closes',
                         'job': job}
    rs = [mk('k1', 'seeds'), mk('k2', 'seeds'), mk('k3', 'refinement')]
    assert RP.rule_verdict(rs, 'r7', 'T1', 'seeds')['state'] == 'proven'
    assert RP.rule_verdict(rs, 'r7', 'T1', 'refinement')['state'] == 'pending'   # success in one job is not another's
    assert RP.rule_verdict(rs, 'r7', 'T1', 'opening')['pairs'] == 0


def test_queue_files_nulls_of_each_kind_then_due_jobs(store, gov, home, tmp_path, monkeypatch):
    c = Controller(store, gov, {}, sessions=Sessions('rules'))
    built = []

    def fake_build(k, d, xid, rid=None, r=None, thr=None, records_path=None, job=None):
        built.append((xid, rid, job, thr))
        return dict(_pair_plan(tmp_path, rule=rid, thr=thr or 0.02), round_key=k)
    monkeypatch.setattr(RP, 'build_plan', fake_build)
    monkeypatch.setattr(RP, 'TRUTH', tmp_path / 'truth')
    monkeypatch.setattr(RP, 'SMAC3', tmp_path / 'smac3')
    monkeypatch.setattr(RP, 'SKIPS', tmp_path / 'skips.json')
    dg = tmp_path / 'rounds'
    dg.mkdir()
    for i, k in enumerate(('round_' + 'a1' * 8, 'round_' + 'b2' * 8)):
        (tmp_path / 'truth' / k).mkdir(parents=True)
        (tmp_path / 'truth' / k / 'truth.vcf.gz').write_text('x')
        (tmp_path / 'smac3' / k).mkdir(parents=True)
        (tmp_path / 'smac3' / k / 'agent.jsonl').write_text('')
        (tmp_path / 'smac3' / k / 'trials.jsonl').write_text('')
        (dg / f'{k}.json').write_text(json.dumps({'round_key': k, 'winner_score': 90, 'platform_score': 89,
                                                  'start_utc': f'2026-11-16T1{i}:00:00Z',
                                                  'agent': [{'rule': 'r7', 'prop': 'p1', 'kind': 'redraw'}],
                                                  'seeded': [{'rule': 'r7', 'search': 1}]}))
    rules = tmp_path / 'rules.json'
    rules.write_text(json.dumps({'rules': {'r7': {
        'status': 'proven', 'created': '2026-11-01T00:00:00Z', 'history': [{'ts': '2026-11-01T00:00:00Z', 'what': 'created'}],
        'jobs': {'seeds': {'status': 'trial', 'replay': {'due': True}},
                 'refinement': {'status': 'proven', 'replay': {'due': True}},
                 'opening': {'status': 'trial', 'replay': {'due': False}}}}}}))
    recp = tmp_path / 'replays.jsonl'
    kw = dict(rules_path=rules, digests_dir=dg, records_path=recp)
    x = RP.next_plan(store, c, **kw)
    assert x[1] == 'null pair (known)'
    assert RP.next_plan(store, c, **kw) is None                    # one replay pair in flight at a time
    store.transition(x[0], 'CANCELLED', 'test', 'done')
    recp.write_text('\n'.join(json.dumps(r) for r in ({'null': True, 'gain': 0.0, 'round_key': 'a'},
                                                      {'null': True, 'gain': 0.01, 'round_key': 'b'})) + '\n')
    x = RP.next_plan(store, c, **kw)
    assert x[1] == 'null pair (seeds)' and built[-1][2] == 'seeds'
    store.transition(x[0], 'CANCELLED', 'test', 'done')
    with open(recp, 'a') as f:
        for k in ('a', 'b'):
            f.write(json.dumps({'null': True, 'gain': 0.1, 'job': 'seeds', 'round_key': k}) + '\n')
    x = RP.next_plan(store, c, **kw)
    assert built[-1][1:3] == ('r7', 'seeds')                       # the TRIAL job first (a candidate), then proven
    assert built[-1][3] == pytest.approx(0.15)                     # judged against the SEEDS noise floor
    assert x[0].startswith('XRP_r7_s_')
