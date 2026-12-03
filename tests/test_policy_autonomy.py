"""The policy loop's AUTONOMY (Boris 2026-12-03 "I want the langgraph agent do everything without me"):
sa_auto/policy/{autonomy,build,livelog}.py and the v2 loader / undo with their tripwires (promote.py).

Off unless policy/autonomy.json says on; policy/STOP stops everything. APPROVE only a review both the reviewer and the
code call ADVANCE, one live trial at a time. ARM the loader for the round in progress, never twice for one round, a
moved live tree or an old template re-promotes, MAX_LOAD_TRIES closes the cycle. UNDO at once for a crash / stall /
missed submission, else after a submission. OBSERVE rolls back on a tripwire and the decision stands. The undo restores
only the bundle's own settings. BUILD: worktree, session, path and consumer checks, the suite on C against the base's
known failures, one fix session, then `built` or a closed cycle."""
import json
import re
import subprocess
from pathlib import Path

import pytest

from sa_auto.policy import autonomy as AU
from sa_auto.policy import build as BD
from sa_auto.policy import capture as CP
from sa_auto.policy import livelog as LL
from sa_auto.policy import promote as PR
from sa_auto.policy import protocol as PT


# ---- settings ------------------------------------------------------------------------------------------------------
def test_autonomy_is_off_until_switched_on_and_stop_stops_every_act(home):
    assert not AU.settings()['enabled'] and not AU.settings()['arm']
    AU.set_enabled(True, 'Boris', 'do everything without me')
    s = AU.settings()
    assert s['enabled'] and all(s[a] for a in AU.ACTS if a != 'map') and not s['map']     # mapping: opt-in
    AU.set_enabled(True, 'Boris', 'no builds', acts=['approve', 'arm', 'undo'])
    assert AU.settings()['arm'] and not AU.settings()['build']
    AU.set_enabled(True, 'Boris', 'hold the loads', acts=['approve', 'undo', 'build'])
    assert not AU.settings()['arm']
    AU.set_enabled(True, 'Boris', 'lift the hold')                    # no list: every act back on (map stays opt-in)
    assert all(AU.settings()[a] for a in AU.ACTS if a != 'map')
    AU.set_enabled(True, 'Boris', 'map too', acts=list(AU.ACTS))
    assert AU.settings()['map']
    PR.stop_path().write_text('stop')
    s = AU.settings()
    assert s['stop'] and not s['enabled'] and not any(s[a] for a in AU.ACTS)
    assert AU.run(FakeLoop({}), {})['acts'] == []


# ---- fakes ---------------------------------------------------------------------------------------------------------
class FakeLoop:
    def __init__(self, states):
        self.states, self.calls = dict(states), []

    def state(self, cid):
        return self.states[cid]

    def decide(self, cid, approved, by, ref):
        self.calls.append(('decide', cid, by, ref))
        v = dict(self.states[cid][0], approval={'approved': approved, 'by': by, 'ref': ref})
        self.states[cid] = (v, [], [])

    def repromote(self, cid, why):
        self.calls.append(('repromote', cid, why))

    def close_defect(self, cid, why):
        self.calls.append(('close_defect', cid, why))

    def reopen(self, cid, why):
        self.calls.append(('reopen', cid, why))

    def fail(self, cid, why):
        self.calls.append(('fail', cid, why))

    def built(self, cid, commit, tree, switches, marker=None):
        self.calls.append(('built', cid, commit, tree, switches, marker))


class FakePopen:
    n = 1000

    def __init__(self):
        self.calls = []

    def __call__(self, argv, env=None, **kw):
        FakePopen.n += 1
        self.calls.append({'argv': argv, 'env': env, 'cwd': kw.get('cwd'), 'session': kw.get('start_new_session')})

        class P:
            pid = FakePopen.n
        return P()


class FakeProbe:
    def __init__(self, rnd='2026-12-03T03:54', resubmit_off=True, version='P_inc'):
        self.rnd, self.off, self.version = rnd, resubmit_off, version

    def current_round(self):
        return {'round': self.rnd} if self.rnd else None

    def incumbent(self):
        return {'version': self.version}

    def resubmit_off(self):
        return self.off


REVIEW = {'decision': 'ADVANCE', 'recommendation': 'ADVANCE', 'code_decision': 'ADVANCE'}


def _pending(cid):
    return ({'cycle_id': cid, 'review': dict(REVIEW), 'proposal': {'proposal_id': 'PP_' + cid[3:],
                                                                     'policy_change': {'type': 'env'}}},
            ['approve'], [{'proposal_id': 'PP_' + cid[3:]}])


def _record(bid, rounds=3, reject_if=None, base=(-0.10, -0.06, -0.04, -0.08), version='P_inc'):
    rows = [{'round': f'2026-12-02T{10 + i:02d}:18:00+00:00', 'round_key': f'round_b{i}', 'margin': m, 'outcome': 'loss'}
            for i, m in enumerate(base)]
    m = [r['margin'] for r in rows]
    rec = {'protocol_version': 1, 'bundle': bid, 'incumbent': {'version': version, 'seen_in': 'inc'},
           'change': {'env': {'MINOS_V2_X': '1'}, 'to_commit': 'abc1234'},
           'trial': {'rounds': rounds}, 'keep_if': PT.KEEP_RULE, 'abort_if': PT.ABORTS,
           'baseline': {'rounds': rows, 'n': len(rows), 'mean_margin': sum(m) / len(m),
                        'median_margin': sorted(m)[len(m) // 2], 'worst_margin': min(m), 'wins': 0},
           'reject_if': reject_if or [{'id': 'a', 'kind': 'rounds_margin_not_above_baseline',
                                       'params': {'ref': 'worst', 'k': 2}, 'text': '2 rounds below the worst'}]}
    rec['sha256'] = PT.record_sha(rec)
    return rec


def _bundle_dir(home, bid='PB_1234567890', template=PR.TEMPLATE, env=None, record=None):
    d = PR.bundles_dir() / bid
    d.mkdir(parents=True, exist_ok=True)
    CP.write_json_atomic(d / 'bundle.json', {'bundle_id': bid, 'env': env or {'MINOS_V2_X': '1'}, 'template': template,
                                             'cycle': 'PC_x', 'approved_by': 'policy-autonomy'})
    (d / 'protocol.json').write_text(json.dumps(record or _record(bid), indent=1, sort_keys=True))
    for f in ('load.sh', 'undo.sh'):
        (d / f).write_text('#!/bin/bash\n')
    return d


def _loaded(d, **kw):
    import hashlib
    kw['protocol_file_sha256'] = hashlib.sha256((d / 'protocol.json').read_bytes()).hexdigest()
    (d / 'loaded.json').write_text(json.dumps(kw))


def _promoted(d, obs=None):
    return ({'cycle_id': 'PC_x', 'approval': {'approved': True},
             'promotion': {'bundle_id': d.name, 'dir': str(d), 'loader': str(d / 'load.sh'), 'undo': str(d / 'undo.sh'),
                           'env': {'MINOS_V2_X': '1'}},
             'observation': obs or {'final': False}}, [], [])


# ---- approve -------------------------------------------------------------------------------------------------------
def test_an_advance_review_is_approved_by_the_autonomy_one_live_trial_at_a_time(home):
    AU.set_enabled(True, 'Boris', 'do everything without me')
    lp = FakeLoop({'PC_a': _pending('PC_a'), 'PC_b': _pending('PC_b')})
    out = AU.run(lp, {'PC_a': {}, 'PC_b': {}}, probe=FakeProbe(), popen=FakePopen())
    dec = [c for c in lp.calls if c[0] == 'decide']
    assert len(dec) == 1 and dec[0][1] == 'PC_a' and dec[0][2] == AU.BY and 'without me' in dec[0][3]
    assert any(a.get('act') == 'approve-wait' and 'another trial is live' in a['why'] for a in out['acts'])
    assert json.loads(AU.journal_path().read_text().splitlines()[-1])['act'] == 'approve'
    # a review the reviewer did not call ADVANCE is left to an operator
    v, n, i = _pending('PC_c')
    v['review'] = dict(REVIEW, recommendation='MORE_EVIDENCE')
    lp2 = FakeLoop({'PC_c': (v, n, i)})
    AU.run(lp2, {'PC_c': {}}, probe=FakeProbe(), popen=FakePopen())
    assert not [c for c in lp2.calls if c[0] == 'decide']


def test_nothing_is_approved_or_armed_while_autonomy_is_off(home):
    d = _bundle_dir(home)
    lp = FakeLoop({'PC_a': _pending('PC_a'), 'PC_x': _promoted(d)})
    pop = FakePopen()
    AU.run(lp, {'PC_a': {}, 'PC_x': {}}, probe=FakeProbe(), popen=pop)
    assert lp.calls == [] and pop.calls == []


# ---- arm -----------------------------------------------------------------------------------------------------------
def test_the_loader_is_armed_for_the_round_in_progress_once_per_round_detached(home, monkeypatch):
    AU.set_enabled(True, 'Boris', 'do everything without me')
    d = _bundle_dir(home)
    pop = FakePopen()
    lp = FakeLoop({'PC_x': _promoted(d)})
    AU.run(lp, {'PC_x': {}}, probe=FakeProbe('2026-12-03T03:54'), popen=pop)
    assert len(pop.calls) == 1 and pop.calls[0]['env']['TARGET_ROUND'] == '2026-12-03T03:54'
    assert pop.calls[0]['session'] and pop.calls[0]['argv'][-1].endswith('load.sh') and 'UNDO_NOW' not in pop.calls[0]['env']
    monkeypatch.setattr(AU, 'alive', lambda rec, proc='/proc': True)
    AU.run(lp, {'PC_x': {}}, probe=FakeProbe('2026-12-03T03:54'), popen=pop)
    assert len(pop.calls) == 1                                   # armed and alive: never a second loader
    monkeypatch.setattr(AU, 'alive', lambda rec, proc='/proc': False)
    Path(AU.arms(d)[-1]['log']).write_text('2026-12-03T05:05:00Z ABORT: only 30s before the next round -- nothing changed\n'
                                           'EXIT rc=2\n')
    AU.run(lp, {'PC_x': {}}, probe=FakeProbe('2026-12-03T03:54'), popen=pop)
    assert len(pop.calls) == 1                                   # this round was tried
    AU.run(lp, {'PC_x': {}}, probe=FakeProbe('2026-12-03T05:06'), popen=pop)
    assert len(pop.calls) == 2 and pop.calls[1]['env']['TARGET_ROUND'] == '2026-12-03T05:06'


def test_a_moved_live_tree_or_an_old_template_repromotes_and_too_many_tries_close_the_cycle(home, monkeypatch):
    AU.set_enabled(True, 'Boris', 'do everything without me')
    monkeypatch.setattr(AU, 'alive', lambda rec, proc='/proc': False)
    old = _bundle_dir(home, 'PB_old', template=1)
    lp = FakeLoop({'PC_x': _promoted(old)})
    AU.run(lp, {'PC_x': {}}, probe=FakeProbe(), popen=FakePopen())
    assert lp.calls and lp.calls[0][0] == 'repromote' and 'template' in lp.calls[0][2]
    inc = _bundle_dir(home, 'PB_inc')                                   # the incumbent changed since the freeze
    lp = FakeLoop({'PC_x': _promoted(inc)})
    pop0 = FakePopen()
    AU.run(lp, {'PC_x': {}}, probe=FakeProbe(version='P_new'), popen=pop0)
    assert lp.calls[0][0] == 'repromote' and 'incumbent changed' in lp.calls[0][2] and not pop0.calls
    bad = _bundle_dir(home, 'PB_bad')                                   # a record edited after its freeze
    rec = json.loads((bad / 'protocol.json').read_text())
    rec['trial']['rounds'] = 9
    (bad / 'protocol.json').write_text(json.dumps(rec))
    lp = FakeLoop({'PC_x': _promoted(bad)})
    AU.run(lp, {'PC_x': {}}, probe=FakeProbe(), popen=pop0)
    assert lp.calls[0][0] == 'repromote' and 'sha256' in lp.calls[0][2] and not pop0.calls
    d = _bundle_dir(home)
    pop = FakePopen()
    lp = FakeLoop({'PC_x': _promoted(d)})
    AU.run(lp, {'PC_x': {}}, probe=FakeProbe('2026-12-03T03:54'), popen=pop)
    Path(AU.arms(d)[-1]['log']).write_text('2026-12-03T05:04:00Z GUARD: HEAD is not 2c12fd7 (it is 9abcdef)\n'
                                           '2026-12-03T05:04:00Z ABORT: a guard failed -- nothing changed\nEXIT rc=2\n')
    AU.run(lp, {'PC_x': {}}, probe=FakeProbe('2026-12-03T05:06'), popen=pop)
    assert lp.calls[-1][0] == 'repromote' and 'HEAD is not' in lp.calls[-1][2] and len(pop.calls) == 1
    recs = AU.arms(d)
    for k in range(AU.MAX_LOAD_TRIES - 1):
        recs.append(dict(recs[0], n=k + 2, target=f'r{k}', log=recs[0]['log']))
    CP.write_json_atomic(d / 'arms.json', recs)
    Path(recs[0]['log']).write_text('2026-12-03T05:04:00Z ABORT: no submission of r in time -- nothing changed\n')
    lp = FakeLoop({'PC_x': _promoted(d)})
    AU.run(lp, {'PC_x': {}}, probe=FakeProbe('2026-12-03T09:00'), popen=pop)
    assert lp.calls[-1][0] == 'close_defect' and 'could not be loaded' in lp.calls[-1][2]


def test_a_rollback_arms_the_undo_at_once_for_a_crash_and_after_a_submission_for_margins(home, monkeypatch):
    AU.set_enabled(True, 'Boris', 'do everything without me')
    monkeypatch.setattr(AU, 'alive', lambda rec, proc='/proc': False)
    d = _bundle_dir(home)
    _loaded(d, ts=1.0)
    pop = FakePopen()
    obs = {'final': False, 'verdict': 'ROLLBACK', 'need_undo': True, 'undo_now': True, 'why': 'abort: crash'}
    lp = FakeLoop({'PC_x': _promoted(d, obs)})
    for _ in range(AU.MAX_UNDO_NOW_TRIES + 1):
        AU.run(lp, {'PC_x': {}}, probe=FakeProbe('2026-12-03T03:54'), popen=pop)
    now_flags = [c['env'].get('UNDO_NOW') for c in pop.calls]
    assert all(c['argv'][-1].endswith('undo.sh') for c in pop.calls)
    assert now_flags[:AU.MAX_UNDO_NOW_TRIES] == ['1'] * AU.MAX_UNDO_NOW_TRIES and now_flags[-1] is None
    d2 = _bundle_dir(home, 'PB_2')
    _loaded(d2, ts=1.0)
    pop2 = FakePopen()
    lp2 = FakeLoop({'PC_x': _promoted(d2, dict(obs, undo_now=False))})
    AU.run(lp2, {'PC_x': {}}, probe=FakeProbe('2026-12-03T03:54'), popen=pop2)
    AU.run(lp2, {'PC_x': {}}, probe=FakeProbe('2026-12-03T03:54'), popen=pop2)
    assert len(pop2.calls) == 1 and 'UNDO_NOW' not in pop2.calls[0]['env']
    (d2 / 'undone.json').write_text('{}')
    AU.run(lp2, {'PC_x': {}}, probe=FakeProbe('2026-12-03T05:06'), popen=pop2)
    assert len(pop2.calls) == 1


# ---- observe: the protocol's operational aborts and its conditions ------------------------------------------------
class ObsProbe:
    def __init__(self, rounds=None, pm2=None, env=None):
        self.r, self.p, self.e = rounds, pm2 or {'status': 'online', 'restarts': 10}, env

    def rounds(self):
        return self.r

    def pm2(self):
        return self.p

    def env(self, keys):
        return self.e if self.e is not None else {k: '1' for k in keys}

    def segment(self, round_hm):
        return None

    def rows(self, round_key):
        return []


def _manifest(name, settings):
    md = CP.C.ROOT / 'manifests' / name
    md.mkdir(parents=True, exist_ok=True)
    (md / 'start.json').write_text(json.dumps({'code': {'loaded_commit': 'abc1234ffff', 'diff_files': []},
                                               'settings': settings}))
    return md


def _cap(rid, margin, outcome, switches, ours=True):
    rk = 'round_' + rid.replace(':', '').replace('-', '')[:16]
    pub = {'state': 'scored', 'status': 'completed', 'ours': {'apollo': {'rank': 3}} if ours else {}}
    if ours:
        pub.update(margin=margin, outcome=outcome)
    md = _manifest(rk, dict(switches))
    CP.write_json_atomic(CP.captures_dir() / f'{rk}.json', {'round_id': rid, 'round_key': rk, 'manifest': str(md),
                                                            'live': {'policy': {'switches': switches}},
                                                            'published': pub})


def _obs_state(home, bid='PB_1234567890', record=None):
    import sa_auto.policy.capture as _cp
    _cp.MANIFESTS = CP.C.ROOT / 'manifests'            # the test home's manifests (restored by the home fixture's paths)
    _manifest('inc', {})
    d = _bundle_dir(home, bid, record=record)
    return {'promotion': {'bundle_id': d.name, 'dir': str(d), 'loader': str(d / 'load.sh'),
                          'undo': str(d / 'undo.sh'), 'env': {'MINOS_V2_X': '1'}}}, d


def test_observe_rolls_back_at_once_on_a_missed_submission_and_the_decision_stands(home):
    s, d = _obs_state(home)
    t0 = CP.t_of('2026-12-03T00:00:00+00:00')
    _loaded(d, ts=t0 + 60, restart_ts=t0, pm2_restarts=10)
    rs = [{'round': '2026-12-03T00:02', 'seen': t0 + 120, 'submitted': None, 'posts': 0, 'ended': True},
          {'round': '2026-12-03T01:14', 'seen': t0 + 4440, 'submitted': None, 'posts': 2, 'ended': False}]
    o = PR.observe(s, probe=ObsProbe(rounds=rs), now=t0 + 4500)
    assert not o['final'] and o['need_undo'] and o['undo_now'] and o['trips'][0]['kind'] == 'missed_submission'
    assert json.loads((d / 'rollback.json').read_text())['now'] is True
    o2 = PR.observe(s, probe=ObsProbe(rounds=[]), now=t0 + 4600)          # the decision stands
    assert o2['need_undo'] and o2['verdict'] == 'ROLLBACK'
    (d / 'undone.json').write_text(json.dumps({'ts': t0 + 5000}))
    o3 = PR.observe(s, probe=ObsProbe(rounds=[]), now=t0 + 5100)
    assert o3['final'] and o3['verdict'] == 'ROLLBACK' and 'no submission' in o3['why']


def test_observe_aborts_on_a_crash_loop_rolls_back_on_the_records_condition_and_stops_on_an_outside_change(home):
    s, d = _obs_state(home)
    t0 = CP.t_of('2026-12-03T00:00:00+00:00')
    _loaded(d, ts=t0, restart_ts=t0, pm2_restarts=10)
    ok_rounds = [{'round': 'r', 'seen': t0 + 100, 'submitted': t0 + 4000, 'posts': 3, 'ended': False}]
    o = PR.observe(s, probe=ObsProbe(rounds=ok_rounds, pm2={'status': 'online', 'restarts': 13}), now=t0 + 200)
    assert o['need_undo'] and o['undo_now'] and o['trips'][0]['kind'] == 'crash_loop'
    s2, d2 = _obs_state(home, 'PB_m')                    # the record: roll back on 2 rounds below the baseline worst
    _loaded(d2, ts=t0, restart_ts=t0, pm2_restarts=10)
    o = PR.observe(s2, probe=ObsProbe(rounds=ok_rounds), now=t0 + 300)
    assert not o['final'] and not o.get('need_undo') and o['baseline_stats']['n'] == 4
    _cap('2026-12-03T01:18:00+00:00', -0.20, 'loss', {'MINOS_V2_X': '1'})
    _cap('2026-12-03T02:30:00+00:00', -0.30, 'loss', {'MINOS_V2_X': '1'})
    o = PR.observe(s2, probe=ObsProbe(rounds=ok_rounds), now=t0 + 400)
    assert o['need_undo'] and not o['undo_now'] and o['why'].startswith('ROLLBACK decided (protocol: (a)')
    s3, d3 = _obs_state(home, 'PB_e')
    _loaded(d3, ts=t0, restart_ts=t0)
    o = PR.observe(s3, probe=ObsProbe(rounds=ok_rounds, env={'MINOS_V2_X': '0'}), now=t0 + 400)
    assert o['final'] and o['verdict'] == 'INTERRUPTED'


# ---- the scripts ---------------------------------------------------------------------------------------------------
def _heredoc(tpl, opener):
    i = tpl.index(opener)
    start = tpl.index('\n', i) + 1
    return tpl[start:tpl.index('\nPYEOF\n', start)]


def test_the_v2_scripts_take_the_deploy_lock_honour_stop_and_the_undo_restores_only_the_bundles_settings(home, tmp_path,
                                                                                                          monkeypatch):
    def git(*args):
        if args[:2] == ('rev-parse', '--short'):
            return 0, '2c12fd7'
        if args[:2] == ('rev-parse', '--abbrev-ref'):
            return 0, 'truth-indel-hom-floor'
        return 0, ''
    monkeypatch.setattr(PR, '_git', git)
    monkeypatch.setattr(PR, 'reads_all', lambda commit, env: True)
    monkeypatch.setattr(PT, 'incumbent', lambda manifest=None: {'version': 'P_inc'})
    for h in range(4):
        CP.write_json_atomic(CP.captures_dir() / f'round_b{h}.json', {
            'round_id': f'2026-12-02T{10 + h:02d}:18:00+00:00', 'round_key': f'round_b{h}',
            'live': {'policy': {'version': 'P_inc'}}, 'published': {'state': 'scored', 'status': 'completed', 'margin': -0.05,
                                                    'outcome': 'loss'}})
    s = {'cycle_id': 'PC_aaaa', 'proposal': {'proposal_id': 'PP_0123456789', 'role': 'restart_seeding',
                                             'policy_change': {'type': 'env', 'env': {'MINOS_V2_A': '6', 'MINOS_V2_NEW': '1'}},
                                             'trial_protocol': {'rounds': 4, 'reject_if': [
                                                 {'id': 'b', 'kind': 'mean_margin_below_baseline',
                                                  'params': {'delta': 0.05}, 'text': 'mean 0.05 below'}]}},
         'approval': {'approved': True, 'by': AU.BY, 'ref': 'r', 'at': 1.0}}
    r = PR.promote(s, 'f548de6')
    d = Path(r['dir'])
    load, undo = (d / 'load.sh').read_text(), (d / 'undo.sh').read_text()
    for f in ('load.sh', 'undo.sh'):
        assert subprocess.run(['bash', '-n', str(d / f)]).returncode == 0
    for txt in (load, undo):
        assert 'flock' in txt and '/mnt/work/deploy_agent/deploy.lock' in txt and str(PR.stop_path()) in txt
        assert not re.findall(r'@[A-Z_]+@', txt) and 'tail -c 8000000' in txt and 'MINOS_ALLOW_RESUBMIT=0' in txt
    assert 'BRANCH=truth-indel-hom-floor' in load and json.loads((d / 'bundle.json').read_text())['template'] == PR.TEMPLATE
    live = tmp_path / 'env'
    live.write_text('A_SECRET=keep\nMINOS_V2_A=10\nMINOS_ALLOW_RESUBMIT=0\n')
    bk = tmp_path / 'env.bak'
    bk.write_text(live.read_text())
    code = _heredoc(PR.LOAD_SH, "python3 - \"$B/bundle.json\" .env <<'PYEOF'")
    assert subprocess.run(['python3', '-', str(d / 'bundle.json'), str(live)], input=code, text=True).returncode == 0
    after = live.read_text()
    assert 'MINOS_V2_A=6' in after and 'MINOS_V2_NEW=1' in after and '# policy bundle PB_0123456789' in after
    live.write_text(after.replace('A_SECRET=keep', 'A_SECRET=changed-by-a-deploy'))
    code = _heredoc(PR.UNDO_SH, "python3 - \"$B/bundle.json\" \"$BK\" .env <<'PYEOF'")
    assert subprocess.run(['python3', '-', str(d / 'bundle.json'), str(bk), str(live)], input=code,
                          text=True).returncode == 0
    back = live.read_text()
    assert 'MINOS_V2_A=10' in back and 'MINOS_V2_NEW' not in back and 'policy bundle' not in back
    assert 'A_SECRET=changed-by-a-deploy' in back and 'MINOS_ALLOW_RESUBMIT=0' in back


# ---- the miner log -------------------------------------------------------------------------------------------------
def test_the_miner_log_gives_rounds_submissions_and_posts():
    lines = ['partial line',
             '2026-12-03 03:42:33 +01:00:    Round ID: 2026-12-03T02:42...',
             '2026-12-03 03:50:00 +01:00:    [early-submit] #1 accepted at minute 7.4 (x): champion ab, local 1',
             '2026-12-03 04:52:20 +01:00:    Submission ID: 9c0a8941-682f-48...',
             '2026-12-03 04:54:39 +01:00:    Round ID: 2026-12-03T03:54...',
             '2026-12-03 06:06:39 +01:00:    Round ID: 2026-12-03T05:06...']
    rs = LL.rounds(lines)
    assert [r['round'] for r in rs] == ['2026-12-03T02:42', '2026-12-03T03:54', '2026-12-03T05:06']
    assert rs[0]['submitted'] == LL.ts_of('2026-12-03 04:52:20 +01:00') and rs[0]['posts'] == 1 and rs[0]['ended']
    assert rs[1]['submitted'] is None and rs[1]['posts'] == 0 and rs[1]['ended'] and not rs[2]['ended']
    assert LL.current_round(rs)['round'] == '2026-12-03T05:06'
    assert LL.ts_of('2026-12-03 04:52:20 +01:00') == CP.t_of('2026-12-03T03:52:20+00:00')


# ---- build ---------------------------------------------------------------------------------------------------------
def test_build_checks_paths_answers_and_junit():
    assert BD.check_paths([(' M', 'scripts/solver_v2/a.py'), ('??', 'tests/test_policy_a.py')]) is None
    assert 'outside' in BD.check_paths([(' M', 'neurons/miner.py')])
    assert 'deleted' in BD.check_paths([(' D', 'tests/test_x.py')])
    assert BD.check_paths([]) == 'nothing changed'
    assert BD.check_answer({'switches': {'MINOS_V2_A': '1'}, 'tests': ['tests/t.py']}) is None
    assert 'outside' in BD.check_answer({'switches': {'OTHER': '1'}, 'tests': ['t']})
    xml = ('<testsuites><testsuite><testcase classname="tests.test_policy_a" name="t1"/>'
           '<testcase classname="tests.test_b" name="t2"><failure message="boom">tb</failure></testcase>'
           '</testsuite></testsuites>')
    total, fails, msgs = BD.junit_fails(xml)
    assert total == 2 and fails == {'tests.test_b::t2'} and 'boom' in msgs['tests.test_b::t2']
    assert BD.ran_all(xml, ['tests.test_policy_a']) and not BD.ran_all(xml, ['tests.test_policy_z'])


class FakeSessions:
    def __init__(self):
        self.requests, self.answers = [], {}

    def request(self, kind, cid, packet, author=None):
        self.requests.append(packet)
        return {'state': 'started'}

    def collect(self, kind, cid):
        return self.answers.pop(cid, None)


class FakeC:
    def __init__(self):
        self.started, self.junits, self.trees = [], {}, []

    def start_suite(self, name, sha):
        self.started.append((name, sha))

    def suite_state(self, name):
        return {'state': 'done', 'rc': 1} if any(n == name for n, _ in self.started) else {'state': 'missing'}

    def junit(self, name):
        return self.junits[name.split('_')[1]]

    def make_tree(self, sha, short, suite_name):
        self.trees.append(short)
        return f'/c/trees/{short}'


def _xml(cases):
    return '<testsuites><testsuite>' + ''.join(
        f'<testcase classname="{c}" name="{n}">' + ('<failure message="m">tb</failure>' if bad else '') + '</testcase>'
        for c, n, bad in cases) + '</testsuite></testsuites>'


def _repo(tmp_path, monkeypatch):
    live = tmp_path / 'live'
    (live / 'scripts' / 'solver_v2').mkdir(parents=True)
    (live / 'tests').mkdir()
    (live / 'scripts' / 'solver_v2' / 'restart.py').write_text('DEFAULTS = {}\n')
    (live / 'tests' / 'test_old.py').write_text('def test_old():\n    pass\n')
    for args in (['init', '-q', '-b', 'main'], ['add', '-A'], ['-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '-m', 'base']):
        subprocess.run(['git', '-C', str(live)] + args, check=True, capture_output=True)
    from sa_auto.policy import replay as RP
    monkeypatch.setattr(BD, 'LIVE', live)
    monkeypatch.setattr(BD, 'BUILD_ROOT', tmp_path / 'wt')
    monkeypatch.setattr(RP, 'REPO', live)
    return live


def _code_vals(cid):
    return ({'cycle_id': cid, 'wait': 'a code change: the builder implements it ...',
             'c_plan': {'candidate': {'code': 'restart area carry'}, 'smoke': {'marker': 'x'}},
             'proposal': {'proposal_id': 'PP_' + cid[3:], 'role': 'restart_seeding',
                          'policy_change': {'type': 'code', 'code': 'restart area carry'}, 'mechanism': 'm'},
             'diagnosis': {'opportunity': 'o'}}, [], [])


def _edit(wt, bad=False):
    (Path(wt) / 'scripts' / 'solver_v2' / 'restart.py').write_text(
        "import os\nCARRY = os.environ.get('MINOS_V2_SUPPLY_RESTART_CARRY_K', '0')\n")
    (Path(wt) / 'tests' / 'test_policy_carry.py').write_text('def test_carry():\n    pass\n')
    if bad:
        (Path(wt) / 'neurons.py').write_text('x = 1\n')


ANS = {'switches': {'MINOS_V2_SUPPLY_RESTART_CARRY_K': '4'}, 'marker': '[restart-carry] seeded {n}',
       'files': ['scripts/solver_v2/restart.py'], 'tests': ['tests/test_policy_carry.py'], 'summary': 'carry'}


def test_the_builder_commits_tests_on_c_against_the_known_failures_and_registers(home, tmp_path, monkeypatch):
    live = _repo(tmp_path, monkeypatch)
    sess, c = FakeSessions(), FakeC()
    b = BD.Builder(sess, cside=c)
    lp = FakeLoop({'PC_q': _code_vals('PC_q')})
    b(lp, 'PC_q', lp.state('PC_q')[0])
    pk = sess.requests[-1]
    assert Path(pk['worktree']).is_dir() and pk['contract'] == BD.CONTRACT and pk['previous_failure'] is None
    assert subprocess.run(['git', '-C', str(live), 'status', '--porcelain'], capture_output=True, text=True).stdout == ''
    assert b(lp, 'PC_q', lp.state('PC_q')[0]) is None                    # the session works
    _edit(pk['worktree'])
    sess.answers['PC_q'] = dict(ANS)
    b(lp, 'PC_q', lp.state('PC_q')[0])
    bs = json.loads((BD.builds_dir() / 'PC_q.json').read_text())
    assert bs['stage'] == 'testing' and set(bs['suites']) == {'built', 'base'} and len(c.started) == 2
    c.junits = {'base': _xml([('tests.test_old', 'test_old', True)]),
                'PC': _xml([('tests.test_old', 'test_old', True), ('tests.test_policy_carry', 'test_carry', False)])}
    c.junits[bs['suites']['built'].split('_')[1]] = c.junits.pop('PC')
    b(lp, 'PC_q', lp.state('PC_q')[0])
    built = [x for x in lp.calls if x[0] == 'built']
    assert built and built[0][2] == bs['commit'][:7] and built[0][4] == ANS['switches'] and built[0][5] == ANS['marker']
    assert (BD.known_dir() / f'{bs["base"]}.txt').read_text().count('tests.test_old::test_old') == 1
    msg = subprocess.run(['git', '-C', str(live), 'log', '-1', '--format=%B', bs['commit']], capture_output=True,
                         text=True).stdout
    assert 'Co-Authored-By: Claude Opus 5.5' in msg and 'PP_q' in msg


def test_a_failing_build_gets_one_fix_session_then_closes_the_cycle(home, tmp_path, monkeypatch):
    _repo(tmp_path, monkeypatch)
    sess, c = FakeSessions(), FakeC()
    b = BD.Builder(sess, cside=c)
    lp = FakeLoop({'PC_r': _code_vals('PC_r')})
    b(lp, 'PC_r', lp.state('PC_r')[0])
    _edit(sess.requests[-1]['worktree'], bad=True)                        # an edit outside scripts/ and tests/
    sess.answers['PC_r'] = dict(ANS)
    b(lp, 'PC_r', lp.state('PC_r')[0])
    pk = sess.requests[-1]
    assert len(sess.requests) == 2 and 'outside scripts/' in pk['previous_failure'] and pk['attempt'] == 2
    assert not (Path(pk['worktree']) / 'neurons.py').exists()             # the rejected edits are dropped
    sess.answers['PC_r'] = {'switches': {}, 'tests': []}
    b(lp, 'PC_r', lp.state('PC_r')[0])
    assert lp.calls[-1][0] == 'fail' and lp.calls[-1][2].startswith('BUILD:')
    assert json.loads((BD.builds_dir() / 'PC_r.json').read_text())['stage'] == 'failed'


# ---- REBASE: a registered build follows the live tree (Boris 2026-12-03 "yes") --------------------------------------

def _registered_build(tmp_path, monkeypatch, cid):
    live = _repo(tmp_path, monkeypatch)
    sess, c = FakeSessions(), FakeC()
    b = BD.Builder(sess, cside=c)
    lp = FakeLoop({cid: _code_vals(cid)})
    b(lp, cid, lp.state(cid)[0])
    _edit(sess.requests[-1]['worktree'])
    sess.answers[cid] = dict(ANS)
    b(lp, cid, lp.state(cid)[0])
    c.junits = {'base': _xml([('tests.test_old', 'test_old', True)]),
                'PC': _xml([('tests.test_old', 'test_old', True), ('tests.test_policy_carry', 'test_carry', False)])}
    b(lp, cid, lp.state(cid)[0])
    bs = json.loads((BD.builds_dir() / f'{cid}.json').read_text())
    assert bs['stage'] == 'registered'
    vals = dict(lp.state(cid)[0], wait='', c_plan={'candidate': {'code': 'carry', 'built_commit': bs['commit'][:7]}},
                c_result={'state': 'done'})
    lp.states[cid] = (vals, [], [])
    return live, sess, c, b, lp, bs


def _live_commit(live, path, text):
    (live / path).write_text(text)
    for args in (['add', '-A'], ['-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '-m', 'live moved']):
        subprocess.run(['git', '-C', str(live)] + args, check=True, capture_output=True)
    return subprocess.run(['git', '-C', str(live), 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()


def test_a_registered_build_is_rebased_onto_a_live_tree_that_moved_and_registered_again(home, tmp_path, monkeypatch):
    live, sess, c, b, lp, bs = _registered_build(tmp_path, monkeypatch, 'PC_s')
    old = bs['commit']
    assert b.refresh(lp, 'PC_s', lp.state('PC_s')[0]) is None            # the live tree has not moved
    head = _live_commit(live, 'scripts/solver_v2/peaks.py', 'K = 6\n')    # another change lands on the live tree
    r = b.refresh(lp, 'PC_s', lp.state('PC_s')[0])
    bs = json.loads((BD.builds_dir() / 'PC_s.json').read_text())
    assert r['act'] == 'build-test' and bs['stage'] == 'testing' and bs['base'] == head and bs['commit'] != old
    assert subprocess.run(['git', '-C', str(live), 'merge-base', '--is-ancestor', head, bs['commit']]).returncode == 0
    assert 'MINOS_V2_SUPPLY_RESTART_CARRY_K' in subprocess.run(
        ['git', '-C', str(live), 'show', f'{bs["commit"]}:scripts/solver_v2/restart.py'], capture_output=True,
        text=True).stdout                                                  # the same change, on the new tree
    assert set(bs['suites']) == {'built', 'base'} and (bs['suites']['built'], bs['commit']) in c.started
    c.junits['PC'] = c.junits['PC']
    r = b.refresh(lp, 'PC_s', lp.state('PC_s')[0])
    bs = json.loads((BD.builds_dir() / 'PC_s.json').read_text())
    built = [x for x in lp.calls if x[0] == 'built']
    assert r['act'] == 'build-registered' and built[-1][2] == bs['commit'][:7] and built[-1][4] == ANS['switches']
    assert bs['stage'] == 'registered' and 'rebasing' not in bs and bs['rebases'][0]['from'] == old
    assert 'rebased from' in bs['history'][-1]['event']
    assert BD.Builder(sess, cside=c).refresh(lp, 'PC_s', dict(lp.state('PC_s')[0], promotion={'bundle_id': 'PB'})) is None
    _live_commit(live, 'scripts/solver_v2/peaks.py', 'K = 7\n')            # moved again, but its C run is not done
    assert b.refresh(lp, 'PC_s', dict(lp.state('PC_s')[0], c_result=None)) is None


def test_a_rebase_that_conflicts_goes_back_to_the_builder_session(home, tmp_path, monkeypatch):
    live, sess, c, b, lp, bs = _registered_build(tmp_path, monkeypatch, 'PC_t')
    head = _live_commit(live, 'scripts/solver_v2/restart.py', 'DEFAULTS = {"x": 1}\n')   # the same lines, changed
    n = len(sess.requests)
    r = b.refresh(lp, 'PC_t', lp.state('PC_t')[0])
    bs2 = json.loads((BD.builds_dir() / 'PC_t.json').read_text())
    pk = sess.requests[-1]
    assert r['act'] == 'build-session' and len(sess.requests) == n + 1 and pk['revision'].startswith('REBASE:')
    assert bs['commit'] in pk['revision'] and bs2['stage'] == 'session' and bs2['base'] == head
    assert bs2['rebasing']['how'] == 'session'
    wt_head = subprocess.run(['git', '-C', pk['worktree'], 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout
    assert wt_head.strip() == head                                          # the builder starts from the live tree
    assert subprocess.run(['git', '-C', pk['worktree'], 'status', '--porcelain'], capture_output=True,
                          text=True).stdout == ''                           # no rebase left half-done
