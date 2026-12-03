"""The policy loop's last steps (sa_auto/policy/promote.py) under THE TRIAL PROTOCOL (Boris 2026-12-03: "Make the agent
execute the trial it approved"): an approved change becomes a bundle only with a frozen protocol.json -- the proposal's
round count and rejection conditions, the baseline frozen as the incumbent's OWN rounds -- whose hash the loader checks;
the commit it needs (the live one when it reads every setting, else the replay tree's fast-forward); a code change
waits; OBSERVE judges the trial rounds by exactly that record: KEEP when no condition holds after its N rounds, ROLLBACK
as soon as one holds."""
import hashlib
import json
import subprocess

from sa_auto.policy import capture as CP
from sa_auto.policy import promote as PR
from sa_auto.policy import protocol as PT

TP = {'rounds': 3, 'reject_if': [
    {'id': 'a', 'kind': 'rounds_margin_not_above_baseline', 'params': {'ref': 'median', 'k': 2},
     'text': 'margin no better than the incumbent median on 2 of 3 rounds'},
    {'id': 'b', 'kind': 'mean_margin_below_baseline', 'params': {'delta': 0.05},
     'text': 'mean margin more than 0.05 below the incumbent mean'}]}


def _state(env=None, kind='env', tp=TP, pid='PP_0123456789'):
    ch = {'type': kind, 'env': env or {'MINOS_V2_SEEDGEN_DEV_GEN2': '1'}} if kind == 'env' else {'type': 'code', 'code': 'x'}
    return {'cycle_id': 'PC_aaaa', 'proposal': {'proposal_id': pid, 'role': 'opening_selection', 'policy_change': ch,
                                                'trial_protocol': tp, 'reject_if': 'the words'},
            'approval': {'approved': True, 'by': 'Boris', 'ref': 'yes, trial it', 'at': 1.0}}


def _fake_git(monkeypatch, live='2c12fd7', live_reads=True, ancestor=True):
    def git(*args):
        if args[:2] == ('rev-parse', '--short'):
            return 0, live
        if args[:2] == ('rev-parse', '--abbrev-ref'):
            return 0, 'truth-indel-hom-floor'
        if args[0] == 'merge-base':
            return (0 if ancestor else 1), ''
        return 0, ''
    monkeypatch.setattr(PR, '_git', git)
    monkeypatch.setattr(PR, 'reads_all', lambda commit, env: live_reads if commit == live else True)
    monkeypatch.setattr(PT, 'incumbent', lambda manifest=None: {'version': 'P_inc', 'commit': live,
                                                                'settings_sha256': 'x', 'switches_sha256': 'y',
                                                                'seen_in': 'inc'})
    monkeypatch.setattr(CP, 'MANIFESTS', CP.C.ROOT / 'manifests')
    _manifest('inc', BASE_SETTINGS)


BASE_SETTINGS = {'MINOS_V2_BASE': '1', 'MINOS_TRIM_X': '1'}


def _manifest(name, settings, commit='2c12fd7aaaaaaaaaa'):
    md = CP.C.ROOT / 'manifests' / name
    md.mkdir(parents=True, exist_ok=True)
    (md / 'start.json').write_text(json.dumps({'code': {'loaded_commit': commit, 'diff_files': [],
                                                        'scorer_blobs': {'s': '1'}},
                                               'settings': settings, 'recovery': {'switches': {'T': '1'}}}))
    return md


def _cap(rid, margin, outcome, switches, version='P_inc', settings=None):
    rk = 'round_' + rid.replace(':', '').replace('-', '')[:16]
    md = _manifest(rk, dict(BASE_SETTINGS, **(settings if settings is not None else switches)))
    CP.write_json_atomic(CP.captures_dir() / f'{rk}.json', {
        'round_id': rid, 'round_key': rk, 'manifest': str(md),
        'live': {'policy': {'switches': switches, 'version': version}},
        'published': {'state': 'scored', 'status': 'completed', 'margin': margin, 'outcome': outcome,
                      'ours': {'apollo': {'rank': 3}}}})


def _baseline(margins=(-0.10, -0.06, -0.04, -0.08), other=(0.5, 0.4)):
    for h, m in enumerate(margins):
        _cap(f'2026-12-02T{10 + h:02d}:18:00+00:00', m, 'loss', {}, 'P_inc')
    for h, m in enumerate(other):                                    # another policy's rounds: never the baseline
        _cap(f'2026-12-01T{10 + h:02d}:18:00+00:00', m, 'win', {}, 'P_other')


def test_a_bundle_needs_a_machine_readable_protocol_whose_baseline_is_the_incumbents_own_rounds(home, monkeypatch):
    _fake_git(monkeypatch)
    assert 'no trial protocol' in PR.promote(_state(tp=None), 'f548de6')['wait']
    assert 'baseline needs' in PR.promote(_state(), 'f548de6')['wait']             # no incumbent round scored yet
    _baseline()
    r = PR.promote(_state(), 'f548de6')
    d = PR.bundles_dir() / r['bundle_id']
    rec, err = PT.load(d / 'protocol.json')
    assert err is None and rec['trial']['rounds'] == 3 and [c['id'] for c in rec['reject_if']] == ['a', 'b']
    assert rec['baseline']['n'] == 4 and abs(rec['baseline']['mean_margin'] + 0.07) < 1e-9
    assert all(x['round'].startswith('2026-12-02') for x in rec['baseline']['rounds'])   # never P_other's rounds
    b = json.loads((d / 'bundle.json').read_text())
    fsha = hashlib.sha256((d / 'protocol.json').read_bytes()).hexdigest()
    assert b['n_trial'] == 3 and b['protocol_file_sha256'] == fsha and b['template'] == PR.TEMPLATE == 4
    load = (d / 'load.sh').read_text()
    assert f'PROTO={fsha}' in load and 'proto_ok' in load and 'MINOS_ALLOW_RESUBMIT=0' in load
    assert 'FROM=2c12fd7; TO=2c12fd7' in load
    for f in ('load.sh', 'undo.sh'):
        assert subprocess.run(['bash', '-n', str(d / f)]).returncode == 0


def test_a_change_the_live_code_cannot_read_takes_the_replay_trees_fast_forward(home, monkeypatch):
    _fake_git(monkeypatch, live_reads=False)
    _baseline()
    r = PR.promote(_state(), 'f548de6')
    assert r['from_commit'] == '2c12fd7' and r['to_commit'] == 'f548de6'
    _fake_git(monkeypatch, live_reads=False, ancestor=False)
    assert 'not a fast-forward' in PR.promote(_state(), 'f548de6')['wait']
    assert 'code change' in PR.promote(_state(kind='code'), 'f548de6')['wait']


class _Probe:
    """No live reads in a test: no miner log, pm2 unknown, the bundle's settings in .env."""

    def rounds(self):
        return None

    def pm2(self):
        return {'status': 'unknown'}

    def env(self, keys):
        return None

    def segment(self, round_hm):
        return None

    def rows(self, round_key):
        return []


def _load(d, t_load):
    fsha = hashlib.sha256((d / 'protocol.json').read_bytes()).hexdigest()
    (d / 'loaded.json').write_text(json.dumps({'ts': t_load, 'restart_ts': t_load, 'protocol_file_sha256': fsha}))


def test_observe_judges_by_the_record_keep_after_its_rounds_rollback_as_soon_as_a_condition_holds(home, monkeypatch):
    _fake_git(monkeypatch)
    _baseline()                                         # median -0.07, mean -0.07
    s = _state()
    s['promotion'] = PR.promote(s, 'f548de6')
    d = PR.bundles_dir() / 'PB_0123456789'
    assert PR.observe(s, probe=_Probe())['final'] is False and 'armed' in PR.observe(s, probe=_Probe())['why']
    t_load = CP.t_of('2026-12-03T00:00:00+00:00')
    _load(d, t_load)
    on = {'MINOS_V2_SEEDGEN_DEV_GEN2': '1'}
    _cap('2026-12-03T01:18:00+00:00', 0.02, 'win', on)
    _cap('2026-12-03T02:30:00+00:00', -0.08, 'loss', on)                  # at or below the median: 1 of 2
    o = PR.observe(s, probe=_Probe())
    assert not o['final'] and o['why'].startswith('2 of 3 trial rounds') and o['protocol']['rounds'] == 3
    _cap('2026-12-03T03:42:00+00:00', -0.01, 'loss', on)
    _cap('2026-12-03T04:54:00+00:00', 0.9, 'win', {})                     # not the trial's settings: not counted
    o = PR.observe(s, probe=_Probe())
    assert o['final'] and o['verdict'] == 'KEEP' and 'not rejected' in o['why'] and 'not a demonstrated' in o['meaning']
    # a second trial: condition (a) holds after two bad rounds -- decided at once, not after the third
    s2 = _state(env={'MINOS_V2_OTHER': '2'}, pid='PP_9999999999')
    s2['promotion'] = PR.promote(s2, 'f548de6')
    d2 = PR.bundles_dir() / 'PB_9999999999'
    _load(d2, CP.t_of('2026-12-04T00:00:00+00:00'))
    for h in (1, 2):
        _cap(f'2026-12-04T0{h}:18:00+00:00', -0.2, 'loss', {'MINOS_V2_OTHER': '2'})
    o2 = PR.observe(s2, probe=_Probe(), now=CP.t_of('2026-12-04T03:00:00+00:00'))
    assert not o2['final'] and o2['verdict'] == 'ROLLBACK' and o2['need_undo'] and '(a)' in o2['why']
    (d2 / 'undone.json').write_text('{}')
    o3 = PR.observe(s2, probe=_Probe())
    assert o3['final'] and o3['verdict'] == 'ROLLBACK' and o3['why'].startswith('protocol: (a)')


def test_observe_refuses_a_record_that_is_not_the_one_loaded(home, monkeypatch):
    _fake_git(monkeypatch)
    _baseline()
    s = _state()
    s['promotion'] = PR.promote(s, 'f548de6')
    d = PR.bundles_dir() / 'PB_0123456789'
    _load(d, CP.t_of('2026-12-03T00:00:00+00:00'))
    rec = json.loads((d / 'protocol.json').read_text())
    rec['trial']['rounds'] = 6                                                # edited after the freeze
    (d / 'protocol.json').write_text(json.dumps(rec))
    o = PR.observe(s, probe=_Probe())
    assert not o['final'] and o['why'].startswith('PROTOCOL:') and o.get('need_attention')


def test_a_trial_round_must_run_the_trials_full_policy_else_it_is_confounded(home, monkeypatch):
    _fake_git(monkeypatch)
    _baseline()
    s = _state()
    s['promotion'] = PR.promote(s, 'f548de6')
    d = PR.bundles_dir() / 'PB_0123456789'
    _load(d, CP.t_of('2026-12-03T00:00:00+00:00'))
    on = {'MINOS_V2_SEEDGEN_DEV_GEN2': '1'}
    _cap('2026-12-03T01:18:00+00:00', 0.02, 'win', on)                                     # exactly the trial
    _cap('2026-12-03T02:30:00+00:00', 0.03, 'win', on, settings=dict(on, MINOS_TRIM_X='0'))  # a recovery switch moved
    o = PR.observe(s, probe=_Probe())
    assert [r['round'][:16] for r in o['trial']] == ['2026-12-03T01:18'] and len(o['confounded']) == 1
    assert 'MINOS_TRIM_X' in o['confounded'][0]['diff'][0] and not o.get('need_undo')
    for h in (3, 4):
        _cap(f'2026-12-03T0{h}:42:00+00:00', 0.03, 'win', on, settings=dict(on, MINOS_V2_OTHER='9'))
    o = PR.observe(s, probe=_Probe())
    assert o['need_undo'] and not o['undo_now'] and 'confounded: 3' in o['why']


def test_an_operator_ends_a_loaded_trial_early_and_it_is_no_verdict_on_the_idea(home, monkeypatch):
    _fake_git(monkeypatch)
    _baseline()
    s = _state()
    s['promotion'] = PR.promote(s, 'f548de6')
    d = PR.bundles_dir() / 'PB_0123456789'
    with __import__('pytest').raises(ValueError):
        PR.end_trial(s, 'Boris', 'end it')                                   # nothing loaded yet
    _load(d, CP.t_of('2026-12-03T00:00:00+00:00'))
    PR.end_trial(s, 'Boris', 'end it -- trial the peak portfolio')
    o = PR.observe(s, probe=_Probe())
    assert o['need_undo'] and not o['undo_now'] and 'ENDED EARLY by Boris' in o['why']
    (d / 'undone.json').write_text('{}')
    o = PR.observe(s, probe=_Probe())
    assert o['final'] and o['verdict'] == 'ROLLBACK' and o['why'].startswith('ENDED EARLY')
