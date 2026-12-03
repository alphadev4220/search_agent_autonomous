"""The policy loop's C replay, A's side (sa_auto/policy/replay.py; Boris 2026-12-02 "okay" to the scaled screen): the
arm settings (budget counts scaled with the lanes from the live value or the code's default, floors, a wave = the lanes,
the replay overrides, the candidate's change last, the mechanism's counts kept), the live seeds from the trial store, the
seed store snapshot before the round, and the arm queue: one arm at a time, waits while C is busy, reconciles an arm
launched before a crash, one retry under a new name, the comparison's result per round."""
import json
import os
import time

import pytest

from sa_auto.policy import capture as CP
from sa_auto.policy import replay as RP


@pytest.fixture(autouse=True)
def _keys_harvested(monkeypatch):
    """These tests are about launching, reconciling and judging: every round's published key is harvested (the wait
    for a missing key has its own test in test_policy_protocol.py)."""
    monkeypatch.setattr(RP, 'key_harvested', lambda round_id: True)


def test_budget_counts_scale_with_the_lanes_the_mechanism_is_kept_and_the_live_only_switches_are_off():
    base = {'MINOS_V2_SEEDGEN_N': '10000', 'MINOS_V2_ORIGIN_COUNT': '480', 'MINOS_V2_SEEDGEN_DEV_N': '8',
            'MINOS_V2_EARLY_START': '1', 'MINOS_EARLY_SUBMIT': '1', 'MINOS_V2_REMOTE_LANES': '96', 'OTHER': 'x',
            'MINOS_V2_SUPPLY_AGENT': '1'}
    s, rec = RP.arm_settings(base, lanes=18, n_hat=627.0)
    assert s['MINOS_V2_SEEDGEN_N'] == '375' and s['MINOS_V2_ORIGIN_COUNT'] == '18'
    assert s['MINOS_V2_MAX_GATK_LANES'] == '18' and s['MINOS_V2_LARGE_LANE_THRESHOLD'] == '18'
    assert s['MINOS_INJECTED_COUNT'] == '627' and 'MINOS_V2_POLISH_LANES' not in rec['scaled']
    assert s['MINOS_V2_SUPPLY_STAGED_MIN_ROWS'] == '20'                 # unset live: from the default 200, at its floor
    assert s['MINOS_V2_SUPPLY_TARGET_RATE'] == '1.0' and rec['scaled']['MINOS_V2_SUPPLY_TARGET_RATE'][0] == '(default 25.0)'
    assert s['MINOS_V2_SEEDGEN_DEV_N'] == '8'                           # a mechanism count: kept
    assert s['MINOS_V2_EARLY_START'] == '0' and s['MINOS_EARLY_SUBMIT'] == '0' and s['MINOS_V2_REMOTE_LANES'] == '0'
    assert s['MINOS_V2_SUPPLY_AGENT'] == '0' and 'OTHER' not in s and s['MINOS_V2_SCORING_SLOTS'] == '18'
    c, rec2 = RP.arm_settings(base, lanes=18, policy={'MINOS_V2_SEEDGEN_DEV_GEN2': '1', 'MINOS_V2_SEEDGEN_N': '999'})
    assert c['MINOS_V2_SEEDGEN_DEV_GEN2'] == '1' and c['MINOS_V2_SEEDGEN_N'] == '999'   # the arm's policy comes last
    assert rec2['policy'] == {'MINOS_V2_SEEDGEN_DEV_GEN2': '1', 'MINOS_V2_SEEDGEN_N': '999'}
    assert rec['scale'] == pytest.approx(18 / 480)


def test_the_live_seeds_come_from_the_rounds_restart_and_history_rows_in_launch_order(tmp_path, monkeypatch):
    monkeypatch.setattr(CP, 'SMAC3', tmp_path)
    d = tmp_path / 'round_x'
    d.mkdir()
    rows = [('restart', 3.0, 'b', {'p': 2}), ('history', 5.0, 'h1', {'p': 9}), ('restart', 1.0, 'base', {'p': 1}),
            ('smac3', 2.0, 's', {'p': 7}), ('restart', 3.5, 'b', {'p': 2}), ('restart', 4.0, 'c', {'p': 3})]
    with open(d / 'trials.jsonl', 'w') as f:
        for g, t, cid, params in rows:
            f.write(json.dumps({'event': 'DONE', 'generator': g, 'start_ts': t, 'config_id': cid, 'params': params}) + '\n')
    o = RP.origins_from_trials('round_x')
    assert o['base'] == {'p': 1} and o['origins'] == [['R1', {'p': 2}], ['R2', {'p': 3}], ['H1', {'p': 9}]]


def test_the_seed_store_snapshot_holds_only_what_was_written_before_the_round(tmp_path, monkeypatch):
    store = tmp_path / 'store'
    store.mkdir()
    for name, age in (('round_a.json', 3600), ('round_b.json', 10), ('round_c.json', 7200)):
        p = store / name
        p.write_text('{}')
        os.utime(p, (time.time() - age, time.time() - age))
    monkeypatch.setattr(RP, 'SEEDGEN', store)
    n = RP.seedgen_snapshot(time.time() - 600, tmp_path / 'snap')
    assert n == 2 and sorted(p.name for p in (tmp_path / 'snap').iterdir()) == ['round_a.json', 'round_c.json']


class FakeC:
    def __init__(self):
        self.runs, self.free, self.launched, self.prepared = {}, (True, 'C load 0.1'), [], []

    def install(self, mp):
        mp.setattr(RP, 'status', lambda n: dict(self.runs.get(n) or {'state': 'missing'}))
        mp.setattr(RP, 'fetch', lambda n: self.runs[n]['result'])
        mp.setattr(RP, 'c_free', lambda own=None: self.free)
        mp.setattr(RP, 'prepare', lambda rid, log=None: (self.prepared.append(rid) or ('/c/data/x', {'chrom': 'chr7'})))
        mp.setattr(RP, '_ssh_cat', lambda p: json.dumps({'MINOS_V2_SEEDGEN_N': '10000'}))
        mp.setattr(RP, 'launch', lambda name, *a: (self.launched.append((name, a[2])) or 'started'))
        mp.setattr(RP.PolicyReplay, 'no_consumer', lambda self, env: [])

    def finish(self, name, pub, live=85.0):
        self.runs[name] = {'state': 'done', 'result': {'pick': {'published_score': pub, 'live_score_search': live},
                                                       'minute5': 84.0, 'evaluations': 900}}


def test_the_arms_run_one_at_a_time_and_the_result_compares_the_frozen_picks_per_round(home, monkeypatch):
    fc = FakeC()
    fc.install(monkeypatch)
    rk = 'round_f17737523c3cb4fb'
    CP.write_json_atomic(CP.captures_dir() / f'{rk}.json', {'round_id': '2026-12-02T05:06:00+00:00', 'round_key': rk})
    plan = {'exp_id': 'XPOL_abc', 'rounds': [rk], 'candidate': {'env_change': {'MINOS_V2_SEEDGEN_DEV_GEN2': '1'}}}
    rp = RP.PolicyReplay('/c/trees/f548de6', lanes=18, wall_min=35, log=lambda *a: None)
    fc.free = (False, 'C load 30.0')
    assert rp(plan) == {'state': 'waiting', 'why': 'C load 30.0'}
    fc.free = (True, 'ok')
    r = rp(plan)
    inc, cand = 'XPOL_abc_f1773752_inc', 'XPOL_abc_f1773752_can'
    assert r['state'] == 'running' and fc.launched[-1][0] == inc
    fc.runs[inc] = {'state': 'searching'}
    assert rp(plan)['state'] == 'running' and len(fc.launched) == 1
    fc.finish(inc, 85.10)
    r = rp(plan)
    assert r['state'] == 'running' and fc.launched[-1][0] == cand
    settings = fc.launched[-1][1]
    assert settings['MINOS_V2_SEEDGEN_DEV_GEN2'] == '1' and settings['MINOS_V2_SEEDGEN_N'] == '375'
    assert 'MINOS_V2_SEEDGEN_DEV_GEN2' not in fc.launched[0][1]
    fc.finish(cand, 85.20)
    r = rp(plan)
    assert r['state'] == 'done'
    row = r['result']['rounds'][0]
    assert row['incumbent'] == 85.10 and row['candidate'] == 85.20 and r['result']['lanes'] == 18


def test_an_arm_launched_before_a_crash_is_reconciled_and_a_failed_arm_gets_one_retry(home, monkeypatch):
    fc = FakeC()
    fc.install(monkeypatch)
    rk = 'round_f17737523c3cb4fb'
    CP.write_json_atomic(CP.captures_dir() / f'{rk}.json', {'round_id': '2026-12-02T05:06:00+00:00', 'round_key': rk})
    plan = {'exp_id': 'XPOL_def', 'rounds': [rk], 'candidate': {'env_change': {}}}
    rp = RP.PolicyReplay('/c/trees/f548de6', log=lambda *a: None)
    inc = 'XPOL_def_f1773752_inc'
    fc.runs[inc] = {'state': 'searching'}                                 # on C already, the record lost
    assert 'reconciled' in rp(plan)['why'] and fc.launched == []
    fc.runs[inc] = {'state': 'failed', 'why': 'engine'}
    r = rp(plan)
    assert r['state'] == 'running' and fc.launched[-1][0] == inc + '_r2'
    fc.runs[inc + '_r2'] = {'state': 'failed', 'why': 'engine again'}
    assert rp(plan)['state'] == 'failed'


def test_a_candidate_setting_without_a_consumer_in_the_replay_tree_fails_before_any_launch(home, monkeypatch):
    fc = FakeC()
    fc.install(monkeypatch)
    monkeypatch.setattr(RP.PolicyReplay, 'no_consumer', lambda self, env: list(env))
    rk = 'round_f17737523c3cb4fb'
    CP.write_json_atomic(CP.captures_dir() / f'{rk}.json', {'round_id': '2026-12-02T05:06:00+00:00', 'round_key': rk})
    r = RP.PolicyReplay('/c/trees/f548de6', log=lambda *a: None)(
        {'exp_id': 'XPOL_g', 'rounds': [rk], 'candidate': {'env_change': {'MINOS_V2_NOPE': '1'}}})
    assert r['state'] == 'failed' and 'MINOS_V2_NOPE' in r['why'] and fc.launched == []


def test_a_smoke_plan_runs_the_candidates_arm_alone_with_its_overrides_and_reports_the_log_checks(home, monkeypatch):
    fc = FakeC()
    fc.install(monkeypatch)
    walls = []
    monkeypatch.setattr(RP, 'launch', lambda name, cdir, chrom, settings, lanes, wall, *a: (
        fc.launched.append((name, settings)) or walls.append(wall) or 'started'))
    monkeypatch.setattr(RP, 'log_checks', lambda name, marker=None: {'errors': [], 'fired': True if marker else None})
    rk = 'round_f17737523c3cb4fb'
    CP.write_json_atomic(CP.captures_dir() / f'{rk}.json', {'round_id': '2026-12-02T05:06:00+00:00', 'round_key': rk})
    plan = {'exp_id': 'XPOL_smk', 'kind': 'smoke', 'rounds': [rk],
            'candidate': {'env_change': {'MINOS_V2_SUPPLY_RESTART_STALL_MIN': '12'}},
            'smoke': {'wall_min': 15.0, 'overrides': {'MINOS_V2_SUPPLY_RESTART_STALL_MIN': '3'}, 'marker': 'starts'}}
    rp = RP.PolicyReplay('/c/trees/f548de6', log=lambda *a: None)
    assert rp(plan)['state'] == 'running'
    name, settings = fc.launched[0]
    assert name == 'XPOL_smk_f1773752_can' and len(fc.launched) == 1 and walls == [15.0]
    assert settings['MINOS_V2_SUPPLY_RESTART_STALL_MIN'] == '3'              # the smoke override wins
    fc.finish(name, 85.0)
    r = rp(plan)
    assert r['state'] == 'done' and r['result']['kind'] == 'smoke'
    assert r['result']['ok'] and r['result']['fired'] is True and r['result']['marker'] == 'starts'



def test_the_arm_status_reads_one_json_line_and_tells_never_launched_from_died(monkeypatch):
    import subprocess as SP
    import tempfile

    def run_on(d):
        """Runs status()'s own remote command locally against a run directory."""
        def fake(cmd, timeout=120, inp=None):
            cmd = cmd.replace(f'{RP.RC}/runs/', d + '/')
            r = SP.run(['bash', '-c', cmd], capture_output=True, text=True)
            return r.returncode, r.stdout, r.stderr
        monkeypatch.setattr(RP, '_ssh', fake)

    root = tempfile.mkdtemp()
    run_on(root)
    assert RP.status('XPOL_never')['state'] == 'missing'
    d = os.path.join(root, 'XPOL_done')
    os.makedirs(d)
    with open(os.path.join(d, 'status.json'), 'w') as f:
        json.dump({'state': 'done', 'evaluations': 1275, 'trace': 'x' * 50}, f, indent=1)   # indented, as the arm writes
    open(os.path.join(d, 'rc'), 'w').write('0\n')
    st = RP.status('XPOL_done')
    assert st['state'] == 'done' and st['evaluations'] == 1275 and st['rc'] == '0' and 'trace' not in st
    g = os.path.join(root, 'XPOL_gone')
    os.makedirs(g)
    with open(os.path.join(g, 'status.json'), 'w') as f:
        json.dump({'state': 'searching'}, f, indent=1)
    open(os.path.join(g, 'pid'), 'w').write('999999999')
    assert RP.status('XPOL_gone')['state'] == 'died'
    a = os.path.join(root, 'XPOL_alive')
    os.makedirs(a)
    with open(os.path.join(a, 'status.json'), 'w') as f:
        json.dump({'state': 'searching'}, f, indent=1)
    open(os.path.join(a, 'pid'), 'w').write(str(os.getpid()))
    assert RP.status('XPOL_alive')['state'] == 'searching'



def test_a_setting_read_under_a_built_name_has_a_consumer(monkeypatch):
    code = ["_num(env, 'MINOS_V2_SUPPLY_RESTART_' + k.upper(), v)", "DEFAULTS = {'stall_min': 30.0}", "X = 'MINOS_V2_LIT'"]
    monkeypatch.setattr(RP, '_grep', lambda commit, pat: any(pat in ln for ln in code))
    assert RP.has_consumer('c', 'MINOS_V2_LIT')
    assert RP.has_consumer('c', 'MINOS_V2_SUPPLY_RESTART_STALL_MIN')
    assert not RP.has_consumer('c', 'MINOS_V2_SUPPLY_RESTART_NOPE_MIN')
    assert not RP.has_consumer('c', 'MINOS_V2_OTHER_STALL_MIN')



def test_a_marker_with_placeholders_matches_the_line_the_code_wrote():
    import re
    m = '[v2-restart] search #{n} starts at round minute {m} ({left} min left): search #{n-1} stalled'
    line = '22:03:07Z   [v2-restart] search #1 starts at round minute 3.7 (10.9 min left): search #0 stalled -- its best'
    assert re.search(RP.marker_regex(m), line)
    assert not re.search(RP.marker_regex(m), '[v2-restart] SEARCH RESTART ON: once the current search')
    assert re.search(RP.marker_regex('plain text (x)'), 'a plain text (x) b')
