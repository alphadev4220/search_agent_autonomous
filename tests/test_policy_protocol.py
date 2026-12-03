"""Boris 2026-12-03 review: (1) THE TRIAL PROTOCOL -- one machine-readable record (round count, baseline identities,
rejection conditions) that the loader and the evaluator both use, the conditions judged from the round's mechanics (a
late restart's gain over the round's best when it started, the final pick); (2) a restarted search measured against the
best anywhere in the round, not against its own reset best; (3) C's budget enforced at launch through the governor, for
replays and the builder's tests. Plus: the proposer restates a missing protocol before the review; a build revision."""
import json
import math

import pytest

from sa_auto.policy import capture as CP
from sa_auto.policy import protocol as PT

pytest.importorskip('langgraph')


def test_validate_takes_only_the_vocabulary_with_its_params_ids_and_words():
    ok = {'rounds': 8, 'reject_if': [{'id': 'a', 'kind': 'late_restart_no_gain', 'text': 't',
                                      'params': {'after_min': 40, 'min_rounds': 3, 'min_gain': 0.005}}]}
    assert PT.validate(ok) is None
    assert 'unknown condition kind' in PT.validate({'rounds': 8, 'reject_if': [{'id': 'a', 'kind': 'vibes', 'text': 't'}]})
    assert 'lacks params' in PT.validate({'rounds': 8, 'reject_if': [{'id': 'a', 'kind': 'late_restart_no_gain',
                                                                      'text': 't', 'params': {}}]})
    assert 'outside' in PT.validate(dict(ok, rounds=40))
    assert 'own id' in PT.validate({'rounds': 8, 'reject_if': ok['reject_if'] * 2})


# ---- mechanics: a restarted search against the round's best --------------------------------------------------------
T0 = CP.t_of('2026-12-03T00:18:00+00:00')


def _ln(minute, text):
    import time as _t
    return _t.strftime('%Y-%m-%d %H:%M:%S +00:00', _t.gmtime(T0 + minute * 60)) + ':    [solve]  ' + text


def _round(final_cfg='c_home', final_local=92.4759, late_gain=0.0):
    """search #0 reaches 92.4759 by minute 30; a stall restart at 41 (its parent 92.40); the way home at 60."""
    seg = [_ln(41, '[v2-restart] search #1 starts at round minute 41.0 (31.0 min left): search #0 stalled -- its best '
                   '92.4000 rose only +0.01'),
           _ln(41.1, '[v2-restart] search #1: CARRY 24 config(s) around 2 area elite(s) of the earlier searches: x'),
           _ln(60, '[v2-restart] search #2 (THE WAY HOME) starts at round minute 60.0 (12.0 min left): ...'),
           _ln(70, 'Submission ID: 9c0a8941-682f-48...')]
    rows = [(T0 + 60, T0 + 70, 92.10, 'c1'), (T0 + 1700, T0 + 1800, 92.4759, 'c_best'),
            (T0 + 41.5 * 60, T0 + 44 * 60, 92.30, 'c2'), (T0 + 45 * 60, T0 + 47 * 60, 92.3780, 'c3'),
            (T0 + 50 * 60, T0 + 52 * 60, 92.4759 + late_gain, 'c_late'), (T0 + 61 * 60, T0 + 62 * 60, 92.4759, 'c_home')]
    cap = {'round_id': '2026-12-03T00:18:00+00:00', 'round_key': 'round_x',
           'live': {'posted': {'final': {'config': final_cfg, 'local': final_local}}},
           'search': {'curve': [[10, 92.20], [40, 92.4759]]}}
    return cap, seg, rows


def test_mechanics_measure_a_restarted_search_against_the_best_anywhere_in_the_round():
    cap, seg, rows = _round()
    m = PT.mechanics(cap, seg, rows)
    r1, home = m['restarts']
    assert r1['n'] == 1 and not r1['home'] and r1['minute'] == 41.0 and r1['carry'] == {'configs': 24, 'elites': 2}
    assert r1['round_best_at_start'] == 92.4759 and r1['parent_best'] == 92.40
    assert abs(r1['search_best'] - 92.4759) < 1e-9 and abs(r1['gain_over_parent'] - 0.0759) < 1e-9
    assert abs(r1['gain_over_round_best']) < 1e-9 and r1['minutes_to_record'] is None   # it never beat the round best
    assert home['home'] and home['produced_final'] and not r1['produced_final']
    cap3, seg3, rows3 = _round()                     # the build's own lines win over the time window
    seg3.append(_ln(45, PT.NEWBEST_LINE.format(n=1, score=92.3780, gain_parent=-0.022, parent=92.40, gain_round=-0.0979,
                                               round_best=92.4759)))
    r3 = PT.mechanics(cap3, seg3, rows3)['restarts'][0]
    assert r3['search_best'] == 92.378 and abs(r3['gain_over_round_best'] + 0.0979) < 1e-9 and r3['new_bests'] == 1
    assert r3['measured_by'].startswith('the miner log')
    # two successive +0.004 records: the protocol's gain is best minus the round best at the START (+0.008)
    cap4, seg4, rows4 = _round()
    seg4 += [_ln(45, PT.NEWBEST_LINE.format(n=1, score=92.4799, gain_parent=0.08, parent=92.40, gain_round=0.004,
                                            round_best=92.4759)),
             _ln(48, PT.NEWBEST_LINE.format(n=1, score=92.4839, gain_parent=0.084, parent=92.40, gain_round=0.004,
                                            round_best=92.4799))]
    r4 = PT.mechanics(cap4, seg4, rows4)['restarts'][0]
    assert abs(r4['gain_over_round_best'] - 0.008) < 1e-9 and abs(r4['max_step_over_round_best'] - 0.004) < 1e-9
    m = PT.mechanics(*_round())
    assert m['complete'] and not m['attribution_exact'] and 'APPROXIMATE' in m['restarts'][0]['attribution']
    cap2, seg2, rows2 = _round(final_cfg='c_late', final_local=92.4859, late_gain=0.01)
    r1b = PT.mechanics(cap2, seg2, rows2)['restarts'][0]
    assert abs(r1b['gain_over_round_best'] - 0.01) < 1e-9 and r1b['produced_final'] and r1b['minutes_to_record'] == 11.0


# ---- the restart-timing trial: its three conditions ---------------------------------------------------------------
RT = [{'id': 'a', 'kind': 'late_restart_no_gain', 'params': {'after_min': 40, 'min_rounds': 3, 'min_gain': 0.005},
       'text': '(a)'},
      {'id': 'b', 'kind': 'mean_margin_below_baseline', 'params': {'delta': 0.05}, 'text': '(b)'},
      {'id': 'c', 'kind': 'final_below_restart_best', 'params': {'loss': 0.01, 'min_rounds': 2}, 'text': '(c)'}]


def _rec(n=8, base_mean=-0.095):
    return {'trial': {'rounds': n}, 'reject_if': RT,
            'baseline': {'mean_margin': base_mean, 'median_margin': base_mean, 'worst_margin': -0.23, 'n': 7}}


def _trial(n, margin=-0.05):
    return [{'round': f'r{i}', 'round_key': f'k{i}', 'margin': margin, 'outcome': 'loss'} for i in range(n)]


def _mech(n, minute=45, gain=0.0, final_cfg_late=False, final_local=92.4759, rb=92.4759):
    out = {}
    for i in range(n):
        out[f'k{i}'] = {'round': f'r{i}', 'final_local': final_local, 'local_at_minute': {}, 'complete': True,
                        'restarts': [{'n': 1, 'home': False, 'minute': minute, 'round_best_at_start': rb,
                                      'gain_over_round_best': gain, 'produced_final': final_cfg_late, 'carry': None,
                                      'minutes_to_record': None, 'left_min': 72 - minute}]}
    return out


def test_the_restart_timing_conditions_are_judged_as_approved():
    rec = _rec()
    ev = PT.evaluate(rec, _trial(5), _mech(5))
    assert ev['verdict'] is None and ev['n'] == 5 and ev['of'] == 8           # (a) and (b) wait for the 8 rounds
    ev = PT.evaluate(rec, _trial(8), _mech(8))
    held = {c['id'] for c in ev['conditions'] if c['holds']}
    assert ev['verdict'] == 'ROLLBACK' and held == {'a'}                       # late restarts fired, never helped
    ev = PT.evaluate(rec, _trial(8), _mech(8, gain=0.006))
    assert ev['verdict'] == 'KEEP'                                            # one late search gained 0.006
    ev = PT.evaluate(rec, _trial(8, margin=-0.2), _mech(8, gain=0.006))
    assert ev['verdict'] == 'ROLLBACK' and [c['id'] for c in ev['conditions'] if c['holds']] == ['b']
    ev = PT.evaluate(rec, _trial(2), _mech(2, gain=0.006, final_local=92.40))   # (c): decided after two rounds
    assert ev['verdict'] == 'ROLLBACK' and [c['id'] for c in ev['conditions'] if c['holds']] == ['c']
    ev = PT.evaluate(rec, _trial(3), {})                                       # mechanics not computed yet
    assert ev['verdict'] is None
    m = _mech(8, gain=0.0)                                                     # one round's evidence is incomplete:
    m['k3'].update(complete=False, missing=['the log segment does not reach the round end (truncated)'])
    ev = PT.evaluate(rec, _trial(8), m)                                        # never a passed check
    a = next(c for c in ev['conditions'] if c['id'] == 'a')
    assert ev['verdict'] is None and a['holds'] is None and a['detail'].startswith('UNKNOWN')


def test_an_incomplete_round_is_reported_and_engine_search_ids_win_over_the_window():
    cap, seg, rows = _round()
    m = PT.mechanics(cap, seg[:-1], rows)                                      # no round end in the segment
    assert not m['complete'] and 'truncated' in m['missing'][0]
    cap2 = dict(cap, live={'posted': {'final': {}}})
    assert 'the final pick is unknown' in PT.mechanics(cap2, seg, rows)['missing']
    rows_ids = [r + ((1 if r[0] >= T0 + 41 * 60 and r[0] < T0 + 60 * 60 else 2 if r[0] >= T0 + 60 * 60 else 0),)
                for r in rows]
    rows_ids[4] = rows_ids[4][:4] + (0,)                                       # the engine: c_late was search #0's
    r1 = PT.mechanics(cap, seg, rows_ids)['restarts'][0]
    assert r1['attribution'].startswith('the engine') and abs(r1['search_best'] - 92.378) < 1e-9


def test_the_engines_round_line_gives_each_search_its_own_best_and_the_final_configs_search():
    cap, seg, rows = _round()
    seg.insert(-1, _ln(69, '[v2-restart] the final pick: c_home 92.4759 of search #2 over the last search\'s best x'))
    seg.insert(-1, _ln(69, '[v2-restart] round: 3 search(es) -- #0 min 0.0-41.0 best 92.4759, 900 results (smac3 9); '
                           '#1 min 41.0-60.0 best 92.3780, 256 agent seeds + 224 random, 500 results (polish 5); '
                           '#2 (home) min 60.0-end best 92.4759, 480 around the round\'s best, 99 results (polish 9); '
                           'the final config came from search #2'))
    m = PT.mechanics(cap, seg, rows)
    r1, home = m['restarts']
    assert m['engine_searches'] == {0: 92.4759, 1: 92.378, 2: 92.4759} and m['final_search'] == 2
    assert r1['search_best'] == 92.378 and abs(r1['gain_over_round_best'] + 0.0979) < 1e-9 and not r1['produced_final']
    assert home['produced_final'] and m['attribution_exact'] and r1['attribution'].startswith('the engine')


def test_identity_diff_names_what_differs():
    exp = {'commit_prefix': '2c12fd7', 'diff_files': [], 'settings': {'A': '1', 'B': '2'}, 'scorer_blobs': {'s': 1},
           'recovery_switches': {'T': '1'}}
    same = {'commit': '2c12fd7abc', 'diff_files': [], 'settings': {'A': '1', 'B': '2'}, 'scorer_blobs': {'s': 1},
            'recovery_switches': {'T': '1'}}
    assert PT.identity_diff(exp, same) == []
    assert PT.identity_diff(exp, dict(same, settings={'A': '1', 'B': '2', 'MINOS_ALLOW_RESUBMIT': '1'})) == []
    d = PT.identity_diff(exp, dict(same, commit='e790451', settings={'A': '1', 'B': '3', 'C': '1'}))
    assert d[0].startswith('commit') and 'B=' in d[1] and 'C=' in d[1]


def test_the_carry_conditions_use_the_gain_over_the_round_best():
    rec = {'trial': {'rounds': 3}, 'baseline': {'mean_margin': -0.09},
           'reject_if': [{'id': 'r', 'kind': 'carry_no_new_record', 'params': {'min_rounds': 2, 'min_gain': 0.0001},
                          'text': 'no carried search sets a new round record'}]}
    m = _mech(3, minute=30)
    for v in m.values():
        v['restarts'][0]['carry'] = {'configs': 24, 'elites': 2}
    assert PT.evaluate(rec, _trial(3), m)['verdict'] == 'ROLLBACK'
    m['k1']['restarts'][0]['gain_over_round_best'] = 0.02
    assert PT.evaluate(rec, _trial(3), m)['verdict'] == 'KEEP'


# ---- the C budget --------------------------------------------------------------------------------------------------
class FakeGov:
    def __init__(self, ok=True):
        self.ok, self.held, self.asked = ok, [], []

    def limits(self, pool):
        return {'c_max_hours_per_experiment': 1.5}

    def holding(self, pool=None):
        return [{'exp_id': e} for e in self.held]

    def try_reserve(self, exp, adapter):
        self.asked.append(exp)
        if not self.ok:
            return None, 'occupied by other work: the running agent\'s C test sa_x'
        self.held.append(exp['id'])
        return 'R1', 'reserved'

    def release(self, exp_id, why):
        self.held = [e for e in self.held if e != exp_id]
        return ['R1']


def test_the_budget_refuses_over_the_per_experiment_hours_and_sizes_the_screen():
    from sa_auto.policy.cbudget import CBudget, screen_rounds_that_fit, replay_hours
    g = FakeGov()
    b = CBudget(gov=g, adapter=object())
    assert b.reserve('XPOL_a', 3.5, 18)[0] is None and not g.asked          # 3 rounds x 2 arms x 35 min: refused
    assert b.reserve('XPOL_a', replay_hours(2, 35), 18)[0] == 'R1' and b.holds('XPOL_a')
    b.release('XPOL_a', 'done')
    assert not b.holds('XPOL_a')
    assert screen_rounds_that_fit(1.5, 35) == 1 and screen_rounds_that_fit(0, 35) == 3
    from sa_auto.policy import graph as G
    assert G._screen_rounds({'c_max_hours_per_experiment': 1.5, 'replay': {'wall_min_per_arm': 35}}) == 1


def test_a_replay_waits_for_the_governor_before_it_launches(home, monkeypatch):
    from sa_auto.policy import replay as RP
    from sa_auto.policy.cbudget import CBudget
    CP.write_json_atomic(CP.captures_dir() / 'round_aaaa.json', {'round_id': '2026-12-03T00:18:00+00:00',
                                                               'round_key': 'round_aaaa'})
    monkeypatch.setattr(RP, 'status', lambda name: {'state': 'missing'})
    monkeypatch.setattr(RP, 'c_free', lambda own=None: (True, 'free'))
    monkeypatch.setattr(RP, 'has_consumer', lambda commit, key: True)
    launched = []
    monkeypatch.setattr(RP, 'prepare', lambda rid, log=print: launched.append(rid) or ('/c', {'chrom': 'chr1'}))
    g = FakeGov(ok=False)
    rp = RP.PolicyReplay('/c/trees/abc', lanes=18, wall_min=35, budget=CBudget(gov=g, adapter=object()))
    plan = {'exp_id': 'XPOL_x', 'rounds': ['round_aaaa'], 'kind': 'smoke', 'smoke': {'wall_min': 15},
            'candidate': {'env_change': {'MINOS_V2_A': '1'}}}
    r = rp(plan)
    assert r['state'] == 'waiting' and r['why'].startswith('C budget:') and not launched
    assert g.asked and g.asked[0]['rec']['plan']['resources']['hours'] == pytest.approx(21 / 60)


# ---- the builder: the reservation, a revision ----------------------------------------------------------------------
def test_the_builders_suites_wait_for_the_governor_and_a_revision_asks_again_without_using_an_attempt(home):
    from sa_auto.policy import build as BD
    from sa_auto.policy.cbudget import CBudget

    class Sess:
        def __init__(self):
            self.req = []

        def request(self, kind, cid, packet, author=None):
            self.req.append(packet)
            return {'state': 'started'}

    class C_:
        def __init__(self):
            self.started = []

        def suite_state(self, name):
            return {'state': 'missing'}

        def start_suite(self, name, sha):
            self.started.append(name)

    class Loop:
        def state(self, cid):
            return ({'cycle_id': cid, 'proposal': {'proposal_id': 'PP_z'}, 'diagnosis': {}}, [], [])

    g = FakeGov(ok=False)
    sess, c = Sess(), C_()
    b = BD.Builder(sess, cside=c, budget=CBudget(gov=g, adapter=object()))
    bs = {'cycle': 'PC_z', 'stage': 'queued', 'attempt': 1, 'history': [], 'commit': 'f' * 40, 'base': 'b' * 40,
          'worktree': '/w', 'branch': 'policy-build/PC_z', 'suites': {'built': 'XPOLT_PC_z_ffffffff',
                                                                      'base': 'XPOLT_base_bbbbbbbbbbbb'}}
    r = b._queued(Loop(), 'PC_z', {}, bs)
    assert r['act'] == 'build-wait' and 'C budget' in r['why'] and not c.started
    g.ok = True
    b._queued(Loop(), 'PC_z', {}, bs)
    assert sorted(c.started) == ['XPOLT_PC_z_ffffffff', 'XPOLT_base_bbbbbbbbbbbb'] and bs['stage'] == 'testing'
    b._save('PC_z', bs)
    b.revise(Loop(), 'PC_z', 'log the gain over the round best on every new best of a restarted search')
    pk = sess.req[-1]
    assert pk['revision'].startswith('log the gain') and pk['attempt'] == 1 and pk['committed'] == 'f' * 40
    assert json.loads((BD.builds_dir() / 'PC_z.json').read_text())['stage'] == 'session' and not g.held


# ---- the graph: the protocol before the review ---------------------------------------------------------------------
def test_a_proposal_without_a_protocol_is_restated_by_its_proposer_before_the_review(home):
    from pathlib import Path
    from sa_auto.policy import graph as G
    from sa_auto.policy.sessions import PolicySessions, ANSWER
    rid = '2026-12-02T15:54:00+00:00'

    def capture(r, force=False, get=None, story=True):
        cap = {'round_id': r, 'round_key': 'round_0123456789abcdef', 'sha256': 'x',
               'live': {'policy': {'loaded_commit': 'abc', 'switches': {}, 'version': 'P_1'}},
               'published': {'state': 'scored', 'status': 'completed', 'margin': -0.01}}
        p = CP.captures_dir() / 'round_0123456789abcdef.json'
        CP.write_json_atomic(p, cap)
        return cap, p
    deps = G.Deps(PolicySessions(backend='file'), capture=capture, brief=lambda c: {},
                  run_c=lambda plan: {'state': 'done', 'result': {'kind': 'smoke', 'ok': True, 'fired': True}},
                  promote=lambda s: {'wait': 'x'}, observe=lambda s: {'final': False})
    lp = G.Loop(deps, db=home / 'policy' / 'graph.db')
    cid = 'PC_pppp'

    def answer(kind, obj):
        d = Path(home) / 'handoffs' / cid
        d.mkdir(parents=True, exist_ok=True)
        (d / ANSWER[kind]).write_text(json.dumps(obj))
    lp.start(cid, [rid])
    G.CODE_ONLY = False                                 # the general flow; production is code-only
    answer('diagnose', {'opportunity': 'o', 'role': 'climb_peak', 'decision': {'minute': 40}, 'evidence': [1],
                        'claim': {'text': 't', 'status': 'UNTESTED_CLAIM'}})
    lp.advance(cid)
    answer('propose', {'policy_change': {'type': 'env', 'env': {'MINOS_V2_A': '1'}}, 'role': 'climb_peak',
                       'mechanism': 'm', 'compute_budget': {'rounds': ['round_0123456789abcdef']},
                       'reject_if': 'reject if the mean margin falls 0.05 below the incumbent', 'expected': 'e',
                       'acts_in': {'phase': 'late'}})
    vals, _, _ = lp.advance(cid)
    assert vals['wait'] == 'protocol session pending' and not vals.get('review')
    pk = json.loads((Path(home) / 'handoffs' / cid / 'protocol_packet.json').read_text())
    assert pk['task'] == 'protocol' and 'mean_margin_below_baseline' in pk['kinds']
    answer('protocol', {'rounds': 6, 'reject_if': [{'id': 'b', 'kind': 'mean_margin_below_baseline',
                                                    'params': {'delta': 0.05}, 'text': 'the mean margin falls 0.05'}]})
    vals, _, _ = lp.advance(cid)
    assert vals['trial_protocol']['rounds'] == 6 and vals['wait'] == 'policy_review session pending'
    rp = json.loads((Path(home) / 'handoffs' / cid / 'policy_review_packet.json').read_text())
    assert rp['trial_protocol']['reject_if'][0]['kind'] == 'mean_margin_below_baseline'
    G.CODE_ONLY = True


def test_a_screen_waits_for_its_rounds_published_key_and_a_smoke_run_does_not(home, monkeypatch):
    from sa_auto.policy import replay as RP
    CP.write_json_atomic(CP.captures_dir() / 'round_aaaa.json', {'round_id': '2026-12-03T00:18:00+00:00',
                                                               'round_key': 'round_aaaa'})
    monkeypatch.setattr(RP, 'status', lambda name: {'state': 'missing'})
    monkeypatch.setattr(RP, 'c_free', lambda own=None: (True, 'free'))
    monkeypatch.setattr(RP, 'has_consumer', lambda commit, key: True)
    launched = []
    monkeypatch.setattr(RP, 'prepare', lambda rid, log=print: launched.append(rid) or ('/c', {'chrom': 'chr1'}))
    monkeypatch.setattr(RP, '_ssh_cat', lambda path: '{}')
    monkeypatch.setattr(RP, 'arm_settings', lambda base, lanes, policy, n_hat=None: ({}, {}))
    monkeypatch.setattr(RP, 'launch', lambda *a, **k: launched.append('launch'))
    harvested = {'v': False}
    monkeypatch.setattr(RP, 'key_harvested', lambda rid: harvested['v'])
    plan = {'exp_id': 'XPOL_s', 'rounds': ['round_aaaa'], 'kind': 'screen',
            'candidate': {'env_change': {'MINOS_V2_A': '1'}}}
    rp = RP.PolicyReplay('/c/trees/abc', lanes=18, wall_min=35)
    r = rp(plan)
    assert r['state'] == 'waiting' and 'published key' in r['why'] and not launched
    harvested['v'] = True
    assert rp(plan)['state'] == 'running' and 'launch' in launched
    smoke = dict(plan, exp_id='XPOL_k', kind='smoke', smoke={'wall_min': 15})
    harvested['v'] = False
    assert RP.PolicyReplay('/c/trees/abc', lanes=18, wall_min=35)(smoke)['state'] == 'running'


# ---- C's peak mapping ------------------------------------------------------------------------------------------------
def test_peak_mapping_maps_the_newest_completed_round_once_and_records_every_peak(home):
    from sa_auto.policy import mapper as MP
    for h, rid in enumerate(('2026-12-03T00:18:00+00:00', '2026-12-03T01:30:00+00:00')):
        CP.write_json_atomic(CP.captures_dir() / f'round_{h:016d}.json', {
            'round_id': rid, 'round_key': f'round_{h:016d}', 'published': {'state': 'scored', 'status': 'completed'}})
    calls = []

    class FakeReplay:
        def __init__(self, tree, lanes, wall_min, budget, log):
            pass

        def __call__(self, plan):
            calls.append(plan)
            return {'state': 'running'} if len(calls) == 1 else {'state': 'done', 'result': {'rounds': [{}]}}
    ev = [{'event': 'founded', 'peak': 1, 't_min': 3.0, 'score': 80.0, 'd_leader': 0.5, 'leader': 80.5, 'cfg': {'a': 1}},
          {'event': 'gen', 'peak': 1, 'gain': 0.1, 'best': 80.1},
          {'event': 'founded', 'peak': 2, 't_min': 4.0, 'score': 79.0, 'd_leader': 0.9, 'leader': 80.5, 'cfg': {'a': 2}},
          {'event': 'gen', 'peak': 2, 'gain': 0.6, 'best': 79.6}, {'event': 'gen', 'peak': 2, 'gain': 0.9, 'best': 80.5},
          {'event': 'led', 'peak': 2}]
    m = MP.PeakMapper('/c/trees/x', 18, budget=None, replay_cls=FakeReplay, fetch_events=lambda arm, rk: ev)
    r1 = m.tick()
    assert r1['state'] == 'running' and r1['round_key'] == 'round_0000000000000001'          # the newest first
    assert calls[0]['candidate']['env_change']['MINOS_V2_SUPPLY_PEAKS_MAP'] == '1'
    r2 = m.tick()
    assert r2 == {'state': 'mapped', 'round_key': 'round_0000000000000001', 'peaks': 2}
    recs = MP.records()
    top = next(r for r in recs if r['is_top'])
    assert top['peak'] == 2 and top['gains'] == [0.6, 0.9] and top['led'] == 1 and 'cfg' not in top
    m.tick()
    assert calls[-1]['rounds'] == ['round_0000000000000000']                                 # then the next one


def test_the_portfolio_must_take_the_round_lead_in_enough_trial_rounds():
    rec = {'trial': {'rounds': 3}, 'baseline': {'mean_margin': -0.09},
           'reject_if': [{'id': 'p', 'kind': 'peaks_lead_rounds_below', 'params': {'k': 2}, 'text': 'leads < 2'}]}
    m = _mech(3)
    for i, v in enumerate(m.values()):
        v['peaks_led'] = 1 if i == 0 else 0
    assert PT.evaluate(rec, _trial(3), m)['verdict'] == 'ROLLBACK'
    m['k2']['peaks_led'] = 3
    assert PT.evaluate(rec, _trial(3), m)['verdict'] == 'KEEP'
    cap, seg, rows = _round()
    seg.insert(1, _ln(42, '[v2-peaks] P3 LEADS at minute 42.0: 92.5 is the round\'s best'))
    mm = PT.mechanics(cap, seg, rows)
    assert mm['peaks_led'] == 1 and not mm['peaks_on']
