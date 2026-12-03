"""The policy loop's last steps (sa_auto/policy/promote.py): an approved env change becomes a bundle whose loader and
undo an operator arms after a submission (never code); the commit it needs (the live one when it reads every setting,
else the replay tree's fast-forward); a code change waits; OBSERVE waits for the load, then compares the trial rounds
with the baseline -- outright wins first, then the mean margin -- KEEP or ROLLBACK."""
import json
import subprocess
import time

from sa_auto.policy import capture as CP
from sa_auto.policy import promote as PR


def _state(env=None, kind='env'):
    ch = {'type': kind, 'env': env or {'MINOS_V2_SEEDGEN_DEV_GEN2': '1'}} if kind == 'env' else {'type': 'code', 'code': 'x'}
    return {'cycle_id': 'PC_aaaa', 'proposal': {'proposal_id': 'PP_0123456789', 'role': 'opening_selection',
                                                'policy_change': ch},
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


def test_an_env_change_becomes_a_bundle_with_a_loader_and_an_undo_that_code_never_arms(home, monkeypatch):
    _fake_git(monkeypatch)
    r = PR.promote(_state(), 'f548de6')
    assert r['bundle_id'] == 'PB_0123456789' and r['armed'] is False and r['to_commit'] == '2c12fd7'
    b = json.loads((PR.bundles_dir() / r['bundle_id'] / 'bundle.json').read_text())
    assert b['env'] == {'MINOS_V2_SEEDGEN_DEV_GEN2': '1'} and b['approved_by'] == 'Boris' and b['state'] == 'STAGED'
    for f in ('load.sh', 'undo.sh'):
        txt = (PR.bundles_dir() / r['bundle_id'] / f).read_text()
        assert '@' not in txt.replace('@{', '') or '@BID@' not in txt
        assert subprocess.run(['bash', '-n', str(PR.bundles_dir() / r['bundle_id'] / f)]).returncode == 0
    load = (PR.bundles_dir() / r['bundle_id'] / 'load.sh').read_text()
    assert 'MINOS_ALLOW_RESUBMIT=0' in load and 'TARGET_ROUND' in load and 'MINOS_V2_SEEDGEN_DEV_GEN2' in load
    assert 'FROM=2c12fd7; TO=2c12fd7' in load


def test_a_change_the_live_code_cannot_read_takes_the_replay_trees_fast_forward(home, monkeypatch):
    _fake_git(monkeypatch, live_reads=False)
    r = PR.promote(_state(), 'f548de6')
    assert r['from_commit'] == '2c12fd7' and r['to_commit'] == 'f548de6'
    _fake_git(monkeypatch, live_reads=False, ancestor=False)
    assert 'not a fast-forward' in PR.promote(_state(), 'f548de6')['wait']
    assert 'code change' in PR.promote(_state(kind='code'), 'f548de6')['wait']


class _Probe:
    """No live reads in a test: every round submitted, the miner online, the bundle's settings in .env."""

    def rounds(self):
        return None

    def pm2(self):
        return {'status': 'unknown'}

    def env(self, keys):
        return None


def _cap(rid, margin, outcome, switches):
    rk = 'round_' + rid.replace(':', '').replace('-', '')[:16]
    CP.write_json_atomic(CP.captures_dir() / f'{rk}.json', {
        'round_id': rid, 'round_key': rk, 'live': {'policy': {'switches': switches}},
        'published': {'state': 'scored', 'margin': margin, 'outcome': outcome, 'ours': {'apollo': {'rank': 3}}}})


def test_observe_waits_for_the_load_then_keeps_or_rolls_back_on_wins_then_mean_margin(home, monkeypatch):
    _fake_git(monkeypatch)
    s = _state()
    s['promotion'] = PR.promote(s, 'f548de6')
    assert PR.observe(s, probe=_Probe())['final'] is False and 'armed' in PR.observe(s, probe=_Probe())['why']
    t_load = CP.t_of('2026-12-03T00:00:00+00:00')
    (PR.bundles_dir() / 'PB_0123456789' / 'loaded.json').write_text(json.dumps({'ts': t_load}))
    on, off = {'MINOS_V2_SEEDGEN_DEV_GEN2': '1'}, {}
    for h in range(6):
        _cap(f'2026-12-02T{10 + h:02d}:18:00+00:00', -0.05, 'loss', off)
    for h in range(3):
        _cap(f'2026-12-03T{1 + h:02d}:18:00+00:00', 0.02, 'win', on)
    o = PR.observe(s, n_trial=6, n_base=6, probe=_Probe())
    assert o['final'] is False and o['why'] == '3 of 6 trial rounds scored' and o['baseline_stats']['n'] == 6
    for h in range(3):
        _cap(f'2026-12-03T{5 + h:02d}:18:00+00:00', -0.01, 'loss', on)
    _cap('2026-12-03T09:18:00+00:00', 0.5, 'win', off)                        # not the trial's settings: not counted
    o = PR.observe(s, n_trial=6, n_base=6, probe=_Probe())
    assert o['final'] and o['verdict'] == 'KEEP' and o['trial_stats']['wins'] == 3 and o['undo'] is None
    s2 = _state(env={'MINOS_V2_OTHER': '2'})
    s2['proposal']['proposal_id'] = 'PP_9999999999'
    s2['promotion'] = PR.promote(s2, 'f548de6')
    (PR.bundles_dir() / 'PB_9999999999' / 'loaded.json').write_text(json.dumps({'ts': t_load}))
    for h in range(6):
        _cap(f'2026-12-04T{1 + h:02d}:18:00+00:00', -0.2, 'loss', {'MINOS_V2_OTHER': '2'})
    o2 = PR.observe(s2, n_trial=6, n_base=6, probe=_Probe(), now=CP.t_of('2026-12-04T07:00:00+00:00'))
    assert not o2['final'] and o2['verdict'] == 'ROLLBACK' and o2['need_undo'] and o2['undo'].endswith('undo.sh')
    (PR.bundles_dir() / 'PB_9999999999' / 'undone.json').write_text('{}')
    o3 = PR.observe(s2, n_trial=6, n_base=6, probe=_Probe())
    assert o3['final'] and o3['verdict'] == 'ROLLBACK' and o3['why'].startswith('tripwire: ')
