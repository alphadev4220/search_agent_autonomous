"""The policy loop (Boris 2026-12-02 "build a LangGraph agent that learns how to select and develop several search areas
... Capture, Diagnose, Propose, Run on C, Review and promote"): sa_auto/policy.

Capture: the published join (ours against the best competing miner, Miracle never a competitor, margin and outcome), the
round-best curve with the minute-5 checkpoint, the manifest mapping. Graph: a cycle waits for the published scores, the
model answers and the C run; resumes from its checkpoint after a crash; an approval is an interrupt that only a named
answer with the operator's words resumes; the reviewer can lower the code's decision, never raise it; failures and
rejections are written to the ledger; stable ids across resumes. Driver: one cycle before its approval at a time."""
import json
import time
from pathlib import Path

import pytest

pytest.importorskip('langgraph')

from sa_auto.policy import capture as CP  # noqa: E402
from sa_auto.policy import graph as G  # noqa: E402
from sa_auto.policy.sessions import PolicySessions, ANSWER  # noqa: E402

APOLLO, MIRACLE = '5GE7LUosU7Ro7mCZxTAmDwSmjQAnBJcTaMEs41bNXGTa2Ega', '5EP7RNpqmyeEfTnXH1DZ3gzaBz6Ry73TUcwmFs7BtAB58suo'
RID = '2026-12-02T15:54:00+00:00'


# ---- capture -------------------------------------------------------------------------------------------------------
def _api(scores, status='completed'):
    def get(url, timeout=45):
        if url.endswith('/scores'):
            return {'scores': scores}
        return [{'round_id': RID, 'status': status}]
    return get


def _row(score, hk=None, sid=None, val='v1'):
    return {'status': 'scored', 'miner_hotkey': hk, 'submission_id': sid or f's_{hk or score}_{val}',
            'metrics': {'advanced_score': score, 'fp_per_target': 1.0, 'region_fp_total': 500}}


def test_the_published_join_measures_us_against_the_best_other_miner_and_never_against_miracle():
    rows = [_row(90.10, MIRACLE), _row(90.07, APOLLO), _row(90.08, '5Other1'), _row(90.08, '5Other1', val='v2'),
            _row(90.05, '5Other2')]
    out = CP.published(RID, {}, get=_api(rows))
    assert out['state'] == 'scored' and out['n_miners'] == 4 and out['revealed']
    assert out['ours']['apollo']['score'] == 90.07 and out['ours']['miracle']['score'] == 90.10
    assert out['best_competitor']['score'] == 90.08 and out['margin'] == pytest.approx(-0.01) and out['outcome'] == 'loss'
    won = CP.published(RID, {}, get=_api([_row(90.2, APOLLO), _row(90.1, '5Other')]))
    assert won['outcome'] == 'win' and won['margin'] == pytest.approx(0.1)
    tie = CP.published(RID, {}, get=_api([_row(90.1, APOLLO), _row(90.1, '5Other')]))
    assert tie['outcome'] == 'tie'


def test_a_round_still_scoring_is_never_final_and_a_partial_round_without_us_is_no_absence(home):
    rows = [_row(90.10, '5Other1'), _row(90.05, '5Other2')]                      # we are not scored yet
    part = CP.published(RID, {}, get=_api(rows, status='scoring'))
    assert part['state'] == 'scoring' and not CP.is_final(part) and part.get('margin') is None
    done = CP.published(RID, {}, get=_api(rows + [_row(90.07, APOLLO)], status='completed'))
    assert done['state'] == 'scored' and CP.is_final(done) and done['margin'] == pytest.approx(-0.03)
    assert not CP.is_final({'state': 'scored', 'status': 'scoring'})          # an older frozen partial capture


def test_before_the_identity_reveal_our_rows_are_found_by_submission_id():
    rows = [_row(88.0, None, 'sub-ours'), _row(88.5, None, 'sub-them'), _row(88.7, None, 'sub-miracle')]
    out = CP.published(RID, {'sub-ours': 'apollo', 'sub-miracle': 'miracle'}, get=_api(rows))
    assert not out['revealed'] and out['best_competitor']['score'] == 88.5 and out['margin'] == pytest.approx(-0.5)
    assert CP.published(RID, {}, get=_api([]))['state'] == 'pending'
    assert CP.published('2020-01-01T00:00:00+00:00', {}, get=_api(rows))['state'] == 'absent'


def test_the_round_best_curve_has_the_minute_five_checkpoint_and_the_steps_their_source(tmp_path, monkeypatch):
    monkeypatch.setattr(CP, 'SMAC3', tmp_path)
    t0 = CP.t_of(RID)
    d = tmp_path / 'round_x'
    d.mkdir()
    rows = [('sobol', 2.5, 80.0), ('sobol', 4.0, 81.0), ('polish', 4.5, 80.5), ('smac3', 6.0, 82.0),
            ('smac3', 30.0, 82.5), ('polish', 31.0, None)]
    with open(d / 'trials.jsonl', 'w') as f:
        f.write(json.dumps({'event': 'LAUNCH', 'generator': 'sobol'}) + '\n')
        for gen, m, sc in rows:
            f.write(json.dumps({'event': 'DONE', 'generator': gen, 'finish_ts': t0 + 60 * m, 'score': sc,
                                'failed': sc is None, 'runtime_s': 10.0, 'config_id': f'{gen}{m}'}) + '\n')
    s = CP.search_story('round_x', t0)
    curve = dict(s['curve'])
    assert curve[2] is None and curve[3] == 80.0 and curve[5] == 81.0 and s['minute5'] == 81.0 and curve[7] == 82.0
    assert s['final_local'] == 82.5 and s['final_source'] == 'smac3' and s['final_minute'] == 30.0
    assert [(x['source'], x['score']) for x in s['steps']] == [('sobol', 80.0), ('sobol', 81.0), ('smac3', 82.0),
                                                               ('smac3', 82.5)]
    assert s['by_source']['polish'] == {'evaluations': 2, 'failed': 1, 'worker_s': 20.0}


def test_the_manifest_of_a_round_is_its_start_minute_in_utc():
    assert CP.manifest_dir('2026-12-02T18:18:00+00:00').name == '2026-12-02T18-18-00Z'


# ---- the graph -----------------------------------------------------------------------------------------------------
class Rig:
    """A fake world: captures that turn scored on demand, file-backend sessions, a C run that finishes on demand."""

    def __init__(self, home):
        self.home = home
        self.scored = {}
        self.c_calls = []
        self.c_done = None
        self.promoted, self.observed = [], []

    def capture(self, rid, force=False, get=None, story=True):
        rk = 'round_' + str(abs(hash(rid)))[:16].ljust(16, '0')
        cap = {'round_id': rid, 'round_key': rk, 'region': 'chr1:1-2', 'sha256': 'x' + rk,
               'live': {'policy': {'loaded_commit': 'abc', 'switches': {'MINOS_V2_SEEDGEN_DEV': '1'}, 'version': 'P_1'}},
               'published': {'state': 'scored' if self.scored.get(rid) else 'pending', 'margin': -0.01,
                             'status': 'completed' if self.scored.get(rid) else 'open'},
               'search': {'curve': [[5, 80.0]]}}
        path = CP.captures_dir() / f'{rk}.json'
        CP.write_json_atomic(path, cap)
        return cap, path

    def run_c(self, plan):
        self.c_calls.append(plan['exp_id'])
        self.last_plan = plan
        if self.c_done is None:
            return {'state': 'running'}
        return {'state': 'done', 'result': self.c_done}

    def promote(self, s):
        self.promoted.append(s['proposal']['proposal_id'])
        return {'bundle_id': 'PB_' + s['proposal']['proposal_id'][3:], 'loader': '/x/load.sh', 'armed': False}

    def observe(self, s):
        self.observed.append(1)
        return {'final': True, 'verdict': 'KEEP', 'rounds': 3}

    def loop(self, **kw):
        deps = G.Deps(PolicySessions(backend='file'), capture=self.capture, brief=lambda c: {'round': c['round_id']},
                      run_c=kw.get('run_c', self.run_c), promote=self.promote, observe=self.observe, limits={'x': 1})
        return G.Loop(deps, db=self.home / 'policy' / 'graph.db')


@pytest.fixture(autouse=True)
def _general_flow(monkeypatch):
    """These tests walk the graph's general flow with settings proposals and screens; production runs code-only and
    smoke-only (Boris 2026-12-03) -- that rule has its own test below."""
    monkeypatch.setattr(G, 'CODE_ONLY', False)
    monkeypatch.setattr(G, 'SCREEN_PHASES', ('opening', 'early'))


def test_production_takes_only_search_code_and_smoke_runs(monkeypatch):
    monkeypatch.setattr(G, 'CODE_ONLY', True)
    monkeypatch.setattr(G, 'SCREEN_PHASES', ())
    assert 'settings-only' in G.check_proposal(PROP)
    code = dict(PROP, policy_change={'type': 'code', 'code': 'a peak portfolio', 'env': {'MINOS_V2_PEAKS': '1'}})
    assert G.check_proposal(code) is None
    assert G.check_diagnosis(dict(DIAG, role='area_refinement')).startswith('unknown role')


def answer(home, cid, kind, obj):
    d = Path(home) / 'handoffs' / cid
    d.mkdir(parents=True, exist_ok=True)
    (d / ANSWER[kind]).write_text(json.dumps(obj))


DIAG = {'opportunity': 'a high-core parent entered at minute 14 and got no descendants', 'role': 'pick_peak',
        'decision': {'what': 'no follow-ups', 'minute': 14, 'time_left_min': 50}, 'evidence': [{'fact': 'f', 'observed': True}],
        'claim': {'text': 'its children would have won', 'status': 'UNTESTED_CLAIM'}}
PROP = {'policy_change': {'type': 'env', 'env': {'MINOS_V2_SEEDGEN_DEV_GEN2': '1'}}, 'role': 'pick_peak',
        'mechanism': 'grandchildren from the best child', 'compute_budget': {'rounds': ['round_a'], 'workers': 20, 'wall_min': 30},
        'reject_if': 'the candidate loses on 2 of 3 rounds', 'expected': '+0.01',
        'trial_protocol': {'rounds': 6, 'reject_if': [{'id': 'b', 'kind': 'mean_margin_below_baseline',
                                                       'params': {'delta': 0.05}, 'text': 'mean 0.05 below'}]}}


def test_a_cycle_walks_capture_diagnose_propose_c_review_approval_promote_observe_and_closes(home):
    rig = Rig(home)
    lp = rig.loop()
    cid = 'PC_aaaa'
    vals, nxt, ints = lp.start(cid, [RID])
    assert vals['wait'].startswith('published scores not in yet') and vals['status'] == 'capture'
    rig.scored[RID] = True
    vals, _, _ = lp.advance(cid)
    assert vals['captures_ok'] and vals['wait'] == 'diagnose session pending'
    assert (home / 'handoffs' / cid / 'diagnose_packet.json').exists()
    answer(home, cid, 'diagnose', DIAG)
    vals, _, _ = lp.advance(cid)
    assert vals['diagnosis']['role'] == 'pick_peak' and vals['wait'] == 'propose session pending'
    pk = json.loads((home / 'handoffs' / cid / 'propose_packet.json').read_text())
    assert pk['diagnosis']['opportunity'] == DIAG['opportunity'] and pk['live_policy']['version'] == 'P_1'
    answer(home, cid, 'propose', PROP)
    vals, _, _ = lp.advance(cid)
    pid = vals['proposal']['proposal_id']
    assert pid.startswith('PP_') and vals['c_plan']['exp_id'] == 'XPOL_' + pid[3:]
    assert vals['c_plan']['candidate']['switches'] == {'MINOS_V2_SEEDGEN_DEV': '1', 'MINOS_V2_SEEDGEN_DEV_GEN2': '1'}
    assert vals['wait'].startswith('C comparison XPOL_')
    lp.advance(cid)
    assert rig.c_calls == ['XPOL_' + pid[3:]] * 2                 # the same stable id on every tick
    rig.c_done = {'rounds': [{'round': 'round_a', 'incumbent': 85.0, 'candidate': 85.1}]}
    vals, _, _ = lp.advance(cid)
    assert vals['c_result'] and vals['wait'] == 'policy_review session pending'
    answer(home, cid, 'policy_review', {'recommendation': 'ADVANCE', 'why': 'w', 'checks': {}})
    vals, nxt, ints = lp.advance(cid)
    assert vals['review']['decision'] == 'ADVANCE' and nxt == ['approve'] and ints and ints[0]['proposal_id'] == pid
    vals, nxt, ints = lp.advance(cid)                             # a tick never answers an approval
    assert nxt == ['approve'] and not rig.promoted
    vals, nxt, ints = lp.decide(cid, True, 'Boris', 'yes, trial it')
    assert vals['approval']['approved'] and rig.promoted == [pid] and rig.observed == [1]
    assert vals['closed'] and vals['status'] == 'closed'
    led = [json.loads(l) for l in open(G.ledger_path())]
    assert led[-1]['cycle'] == cid and led[-1]['proposal_id'] == pid and 'KEEP' in led[-1]['why']
    assert lp.advance(cid)[0]['closed']                           # a closed cycle stays closed


def test_a_new_process_resumes_the_cycle_from_its_checkpoint(home):
    rig = Rig(home)
    rig.scored[RID] = True
    lp = rig.loop()
    lp.start('PC_bbbb', [RID])
    answer(home, 'PC_bbbb', 'diagnose', DIAG)
    lp.advance('PC_bbbb')
    lp.con.close()                                                # the process dies
    lp2 = rig.loop()
    vals, _, _ = lp2.state('PC_bbbb')
    assert vals['diagnosis']['opportunity'] == DIAG['opportunity'] and vals['wait'] == 'propose session pending'
    answer(home, 'PC_bbbb', 'propose', PROP)
    vals, _, _ = lp2.advance('PC_bbbb')
    assert vals['proposal']['proposal_id'] and vals['c_plan']


def test_an_invalid_answer_closes_the_cycle_and_is_written_to_the_ledger(home):
    rig = Rig(home)
    rig.scored[RID] = True
    lp = rig.loop()
    lp.start('PC_cccc', [RID])
    answer(home, 'PC_cccc', 'diagnose', dict(DIAG, claim={'text': 'x', 'status': 'PROVEN'}))
    vals, _, _ = lp.advance('PC_cccc')
    assert vals['closed'] and 'invalid answer' in vals['closed']['why']
    led = [json.loads(l) for l in open(G.ledger_path())]
    assert led[-1]['cycle'] == 'PC_cccc' and 'UNTESTED_CLAIM' in led[-1]['why']


def _to_review(home, rig, cid, c_done, rec):
    rig.scored[RID] = True
    rig.c_done = c_done
    lp = rig.loop()
    lp.start(cid, [RID])
    answer(home, cid, 'diagnose', DIAG)
    answer(home, cid, 'propose', PROP)
    answer(home, cid, 'policy_review', {'recommendation': rec, 'why': 'r', 'checks': {}})
    return lp, lp.advance(cid)


def test_the_reviewer_lowers_the_codes_decision_and_never_raises_it(home):
    lost = {'rounds': [{'incumbent': 85.1, 'candidate': 85.0}, {'incumbent': 85.1, 'candidate': 85.2},
                       {'incumbent': 85.1, 'candidate': 85.0}]}
    _lp, (vals, nxt, ints) = _to_review(home, Rig(home), 'PC_dddd', lost, 'ADVANCE')
    assert vals['review']['code_decision'] == 'REJECT' and vals['review']['decision'] == 'REJECT'
    assert vals['closed'] and not ints and 'review: REJECT' in vals['closed']['why']
    won = {'rounds': [{'incumbent': 85.0, 'candidate': 85.2}]}
    _lp, (vals, nxt, ints) = _to_review(home, Rig(home), 'PC_eeee', won, 'MORE_EVIDENCE')
    assert vals['review']['code_decision'] == 'ADVANCE' and vals['review']['decision'] == 'MORE_EVIDENCE'
    assert vals['closed'] and not ints


def test_an_approval_needs_a_name_and_the_operators_words(home):
    rig = Rig(home)
    lp, (vals, nxt, ints) = _to_review(home, rig, 'PC_ffff', {'rounds': [{'incumbent': 85.0, 'candidate': 85.2}]},
                                       'ADVANCE')
    assert ints
    vals, nxt, ints = lp.decide('PC_ffff', True, 'Boris', '')
    assert not vals['approval']['approved'] and vals['closed'] and not rig.promoted
    with pytest.raises(ValueError):
        lp.decide('PC_ffff', True, 'Boris', 'yes')


def test_a_code_change_waits_for_the_builder_and_no_c_run_starts(home):
    rig = Rig(home)
    rig.scored[RID] = True
    lp = rig.loop()
    lp.start('PC_gggg', [RID])
    answer(home, 'PC_gggg', 'diagnose', DIAG)
    answer(home, 'PC_gggg', 'propose', dict(PROP, policy_change={'type': 'code', 'code': 'a new opening rule'}))
    vals, _, _ = lp.advance('PC_gggg')
    assert vals['wait'].startswith('a code change') and vals['c_plan']['candidate']['code'] and rig.c_calls == []


def test_without_the_c_replay_the_plan_is_frozen_and_the_cycle_waits(home):
    rig = Rig(home)
    rig.scored[RID] = True
    lp = rig.loop(run_c=None)
    lp.start('PC_hhhh', [RID])
    answer(home, 'PC_hhhh', 'diagnose', DIAG)
    answer(home, 'PC_hhhh', 'propose', PROP)
    vals, _, _ = lp.advance('PC_hhhh')
    assert 'not built yet' in vals['wait'] and vals['c_plan']['judge'].startswith('published key')


# ---- the driver ----------------------------------------------------------------------------------------------------
def test_the_driver_runs_one_cycle_before_its_approval_at_a_time(home, monkeypatch):
    from sa_auto.policy import cli as CLI
    rig = Rig(home)
    rids = ['2026-12-02T15:54:00+00:00', '2026-12-02T17:06:00+00:00', '2026-12-02T18:18:00+00:00']
    for r in rids:
        rig.scored[r] = True
    monkeypatch.setattr(CP, 'round_ids', lambda since_ts=None: list(rids))
    monkeypatch.setattr(CP, 'capture', rig.capture)
    lp = rig.loop()
    out = CLI.tick(lp, since='2026-12-02T00:00:00+00:00', max_captures=10, log=lambda *a: None)
    cid = out['started']
    assert cid and len(CLI.registry()[cid]['rounds']) == 3
    out2 = CLI.tick(lp, since='2026-12-02T00:00:00+00:00', max_captures=10, log=lambda *a: None)
    assert out2['started'] is None                               # the first cycle is still before its approval
    answer(home, cid, 'diagnose', dict(DIAG, claim={'text': 'x', 'status': 'BAD'}))
    rids.append('2026-12-02T19:30:00+00:00')
    rig.scored[rids[-1]] = True
    out3 = CLI.tick(lp, since='2026-12-02T00:00:00+00:00', max_captures=10, log=lambda *a: None)
    assert out3['advanced'][cid]['closed'] and out3['started'] and out3['started'] != cid
    assert CLI.registry()[out3['started']]['rounds'] == [rids[-1]]


# ---- what we posted, and defects ----------------------------------------------------------------------------------
LOG = ['x [early-submit] on for round 2026-12-02T18:18: a config stable for 120s goes in from minute 5',
       'x [early-submit] #1 accepted at minute 5.0 (2026-12-02T18:23:00.000Z): champion aaa, local 80.0000, BASE 1',
       'x [early-submit] round end: keeping s1: the final config is the standing one',
       'x [early-submit] on for round 2026-12-02T19:30: a config stable for 120s goes in from minute 5',
       'x [early-submit] #1 accepted at minute 7.6 (2026-12-02T19:37:37.301Z): champion cce170cec571, local 78.9586, BASE',
       'x [early-submit] #2 replaced at minute 10.6 (2026-12-02T19:40:36.858Z): champion 6acac2113c84, local 79.3284 > 7',
       'x [early-submit] round end: the final config (champion bbb, local 79.5000) is strictly better than s (79.3284); posting it',
       'x [early-submit] #3 replaced at the round end (2026-12-02T20:39:00Z): local 79.5000 > 79.3284 -> submission s (same id)',
       'x [early-submit] on for round 2026-12-02T20:42: a config stable for 120s goes in from minute 5',
       'x [early-submit] #1 accepted at minute 5.2 (2026-12-02T20:47:13Z): champion ccc, local 82.0000, BASE']


def test_the_posts_come_from_the_miner_log_and_the_last_one_is_what_the_platform_keeps():
    e = CP.early_posts('2026-12-02T19:30:00+00:00', lines=LOG)
    assert [(p['n'], p['kind'], p['config'], p['local']) for p in e['posts']] == [
        (1, 'accepted', 'cce170cec571', 78.9586), (2, 'replaced', '6acac2113c84', 79.3284),
        (3, 'replaced_at_round_end', 'bbb', 79.5)]
    assert e['round_end'] == 'replaced' and e['final']['config'] == 'bbb' and e['posts'][1]['minute'] == 10.6
    k = CP.early_posts('2026-12-02T18:18:00+00:00', lines=LOG)
    assert k['round_end'] == 'kept' and [p['config'] for p in k['posts']] == ['aaa']
    assert CP.early_posts('2026-12-02T21:54:00+00:00', lines=LOG)['posts'] == []


def test_an_operator_closes_a_cycle_as_a_defect_and_its_rounds_are_diagnosed_again(home, monkeypatch):
    from sa_auto.policy import cli as CLI
    rig = Rig(home)
    rids = ['2026-12-02T15:54:00+00:00', '2026-12-02T17:06:00+00:00']
    for r in rids:
        rig.scored[r] = True
    monkeypatch.setattr(CP, 'round_ids', lambda since_ts=None: list(rids))
    monkeypatch.setattr(CP, 'capture', rig.capture)
    lp = rig.loop()
    cid = CLI.tick(lp, max_captures=10, log=lambda *a: None)['started']
    vals, _, _ = lp.close_defect(cid, 'the capture read the first post only')
    assert vals['closed']['why'].startswith('DEFECT:')
    led = [json.loads(l) for l in open(G.ledger_path())]
    assert led[-1]['kind'] == 'defect' and G.ledger() == [] and G.ledger(ideas_only=False)[-1]['cycle'] == cid
    reg = CLI.registry()
    reg[cid]['defect'] = 'the capture read the first post only'
    CLI.save_registry(reg)
    out = CLI.tick(lp, max_captures=10, log=lambda *a: None)
    assert out['started'] == cid + '_2' and CLI.registry()[cid + '_2']['rounds'] == rids


# ---- when a mechanism acts: the scaled screen or a smoke run ------------------------------------------------------
def test_when_it_acts_comes_from_the_proposal_else_from_the_diagnosed_minute():
    assert G.acts_in({'acts_in': {'phase': 'early'}}, {'decision': {'minute': 50}}) == ('early', 'the proposal')
    assert G.acts_in({}, {'decision': {'minute': 38.5}})[0] == 'late'
    assert G.acts_in({}, {'decision': {'minute': 20}})[0] == 'mid'
    assert G.acts_in({}, {'decision': {'minute': 5}})[0] == 'opening'
    assert G.acts_in({}, {})[0] == 'mid'


def test_a_late_mechanism_gets_a_smoke_run_of_its_own_arm_and_an_opening_one_the_scaled_screen(home):
    rig = Rig(home)
    rig.scored[RID] = True
    lp = rig.loop()
    lp.start('PC_late', [RID])
    answer(home, 'PC_late', 'diagnose', dict(DIAG, decision={'what': 'x', 'minute': 38.5, 'time_left_min': 34}))
    answer(home, 'PC_late', 'propose', dict(PROP, smoke={'overrides': {'MINOS_V2_X_STALL_MIN': '3'}, 'marker': 'fired!'}))
    vals, _, _ = lp.advance('PC_late')
    plan = vals['c_plan']
    assert plan['kind'] == 'smoke' and plan['phase'] == 'late' and plan['arms'] == ['candidate']
    assert plan['rounds'] == [vals['captures'][-1]['round_key']]
    assert plan['smoke'] == {'wall_min': 15.0, 'overrides': {'MINOS_V2_X_STALL_MIN': '3'}, 'marker': 'fired!'}
    lp.start('PC_open', [RID])
    answer(home, 'PC_open', 'diagnose', DIAG)
    answer(home, 'PC_open', 'propose', dict(PROP, acts_in={'phase': 'opening'},
                                            compute_budget={'rounds': ['a', 'b', 'c', 'd'], 'workers': 18, 'wall_min': 35}))
    vals, _, _ = lp.advance('PC_open')
    assert vals['c_plan']['kind'] == 'screen' and vals['c_plan']['rounds'] == ['a', 'b', 'c']
    assert vals['c_plan']['arms'] == ['incumbent', 'candidate'] and vals['c_plan']['smoke'] is None


def test_a_smoke_run_advances_only_when_it_ran_clean_and_its_mechanism_fired():
    assert G.code_decision({'kind': 'smoke', 'ok': True, 'fired': True}) == 'ADVANCE'
    assert G.code_decision({'kind': 'smoke', 'ok': True, 'fired': None}) == 'ADVANCE'     # no marker: the reviewer judges
    assert G.code_decision({'kind': 'smoke', 'ok': True, 'fired': False}) == 'REJECT'
    assert G.code_decision({'kind': 'smoke', 'ok': False, 'fired': True}) == 'REJECT'



# ---- operator verbs: redo a step, register a built code change; the sessions' read access -------------------------
def test_an_operator_redoes_a_step_and_its_session_files_are_archived(home):
    rig = Rig(home)
    rig.scored[RID] = True
    lp = rig.loop()
    lp.start('PC_redo', [RID])
    answer(home, 'PC_redo', 'diagnose', DIAG)
    answer(home, 'PC_redo', 'propose', PROP)
    vals, _, _ = lp.advance('PC_redo')
    first = vals['proposal']['proposal_id']
    vals, _, _ = lp.redo('PC_redo', 'propose', 'the proposer could not read the code')
    assert not vals.get('proposal') and vals['wait'] == 'propose session pending' and vals['diagnosis']
    assert (home / 'handoffs' / 'PC_redo' / 'redo_1' / 'proposal.json').exists()
    answer(home, 'PC_redo', 'propose', dict(PROP, mechanism='another mechanism', policy_change={
        'type': 'env', 'env': {'MINOS_V2_OTHER': '2'}}))
    vals, _, _ = lp.advance('PC_redo')
    assert vals['proposal']['proposal_id'] != first and vals['c_plan']['candidate']['env_change'] == {'MINOS_V2_OTHER': '2'}


def test_a_code_change_runs_on_c_once_the_builder_registers_its_commit_and_switch(home):
    rig = Rig(home)
    rig.scored[RID] = True
    lp = rig.loop()
    lp.start('PC_code', [RID])
    answer(home, 'PC_code', 'diagnose', DIAG)
    answer(home, 'PC_code', 'propose', dict(PROP, policy_change={'type': 'code', 'code': 'an elite restart'}))
    vals, _, _ = lp.advance('PC_code')
    assert vals['wait'].startswith('a code change') and rig.c_calls == []
    with pytest.raises(ValueError):
        lp.built('PC_code', 'abc1234', '/c/trees/abc1234', {})
    vals, _, _ = lp.built('PC_code', 'abc1234', '/c/trees/abc1234', {'MINOS_V2_SUPPLY_RESTART_ELITE': '1'})
    assert rig.c_calls and rig.last_plan['tree'] == '/c/trees/abc1234'
    assert rig.last_plan['candidate']['env_change'] == {'MINOS_V2_SUPPLY_RESTART_ELITE': '1'}
    assert rig.last_plan['candidate']['built_commit'] == 'abc1234'


def test_the_sessions_read_the_miner_tree_and_the_trial_stores(home):
    from sa_auto.policy import sessions as PS
    seen = []

    class Gov:
        def model_allowed(self, kind):
            return True, 'ok'

        def charge_model_start(self, *a):
            pass
    ps = PS.PolicySessions(backend='claude', governor=Gov(), popen=lambda argv, **k: seen.append(argv))
    assert ps.request('diagnose', 'PC_argv', {'x': 1})['state'] == 'started'
    argv = seen[0]
    i = argv.index('--add-dir')
    assert argv[i + 1:i + 1 + len(PS.READ_DIRS)] == list(PS.READ_DIRS) and argv[i + 1 + len(PS.READ_DIRS)] == '--model'
    assert '/mnt/work/minos_subnet' in PS.READ_DIRS and argv[argv.index('--agent') + 1] == 'policy-diagnoser'



def test_the_answer_is_the_outermost_json_object_of_the_final_message():
    from sa_auto.policy.sessions import extract_outer_json
    text = ('I have what I need. Here is the proposal.\n\n{"policy_change": {"type": "env", "env": {"MINOS_V2_A": "1"}}, '
            '"role": "restart_seeding", "smoke": {"overrides": {"MINOS_V2_B": "2"}, "marker": "x {n} y"}}\n'
            'That is all.')
    got = extract_outer_json(text)
    assert got['role'] == 'restart_seeding' and got['smoke']['marker'] == 'x {n} y'
    assert extract_outer_json('no json here') is None and extract_outer_json('') is None


def test_an_unusable_answer_is_ledgered_as_a_defect_not_an_idea(home):
    rig = Rig(home)
    rig.scored[RID] = True
    lp = rig.loop()
    lp.start('PC_bad', [RID])
    answer(home, 'PC_bad', 'diagnose', dict(DIAG, role='nonsense'))
    vals, _, _ = lp.advance('PC_bad')
    led = [json.loads(l) for l in open(G.ledger_path())]
    assert vals['closed'] and led[-1]['cycle'] == 'PC_bad' and led[-1]['kind'] == 'defect'
