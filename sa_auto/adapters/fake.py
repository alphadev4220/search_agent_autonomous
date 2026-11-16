"""FAKE: a simulated remote with fault injection, for tests. Its rows are scored by the REAL loaded scorer, so the
validation path is the production one. It runs no GATK.

faults (counters decrement as they fire):
    lose_ack          launch starts the run, then raises LaunchUncertain
    launch_fails      launch raises before starting anything
    run_fails         the run ends 'failed'
    running_polls     status() says 'running' this many times first
    missing_on_fetch  list of artifact names absent from the next fetch(es) (missing_times, default 1)
    instrument_fail   the harness log says INSTRUMENT FAIL
    corrupt_score     one row's score is altered (validation must catch it)
    all_failed        every evaluated config fails (an entirely failed batch)
    external_busy / priority_busy    occupancy / higher-priority work
"""
import json
import os
import random
import time
from pathlib import Path

from . import LaunchUncertain
from .. import scoring

T_DEFAULT = 400.0


def synth_rows(n, seed=1, all_failed=False, corrupt=False, scorer_path=None, t=T_DEFAULT, best_shift=0.0):
    rnd = random.Random(seed)
    rows = []
    base_cc = {'snp_hom': [6000, 400, 5], 'snp_het': [11000, 900, 450], 'indel_1bp': [1450, 150, 160],
               'indel_2_3bp': [640, 90, 120], 'indel_4_7bp': [490, 60, 120], 'indel_8bp': [190, 35, 100]}

    def mk(src, i, cc, rfp, params, kind='vcf', parent=None):
        comp = scoring.components(cc, rfp, t, path=scorer_path)
        return {'src': src, 'i': i, 'kind': kind, 'parent': parent, 'params': params, 'cc': cc,
                'prof': {'region_fp_snp': rfp * 0.48, 'region_fp_indel': rfp * 0.52}, 'score': comp['score'],
                'core': comp['core'], 'engine_s': 10.0 + rnd.random() * 5, 'wall_s': 12.0 + rnd.random() * 5}

    ours = mk('ours', 1, base_cc, 950.0, {'assembly_region_padding': 20, 'min_pruning': 2})
    rows.append(ours)
    for i in range(2, n + 2):
        if all_failed:
            rows.append({'src': 'agent', 'i': i, 'kind': 'gatk_failure', 'parent': None,
                         'params': {'assembly_region_padding': rnd.randint(5, 60), 'min_pruning': rnd.randint(1, 4)},
                         'score': None, 'engine_s': 2.0, 'wall_s': 3.0,
                         'reason': 'removePathsNotConnectedToRef: Graph must have ref source and sink vertices'})
            continue
        cc = {k: [v[0] + rnd.randint(-30, 30), v[1] + rnd.randint(-20, 20), max(0, v[2] + rnd.randint(-25, 25))]
              for k, v in base_cc.items()}
        rfp = 950.0 + rnd.randint(-80, 80) - (60.0 if (best_shift and i == 2) else 0.0)
        rows.append(mk('agent', i, cc, rfp, {'assembly_region_padding': rnd.randint(5, 60),
                                             'min_pruning': rnd.randint(1, 4)}, parent=1))
    if corrupt and len(rows) > 2:
        rows[2]['score'] = (rows[2]['score'] or 0) + 0.5
    return rows


class FakeAdapter:
    pool = 'fake'

    def __init__(self, state_dir, faults=None, n_rows=40, scorer_path=None, t=T_DEFAULT, seed=1):
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.faults = dict(faults or {})
        self.n_rows, self.scorer_path, self.t, self.seed = n_rows, scorer_path, t, seed
        self.calls = {'launch': 0, 'fetch': 0, 'stop': 0, 'status': 0}

    def _fire(self, k):
        v = self.faults.get(k, 0)
        if isinstance(v, bool):
            return v
        if v and v > 0:
            self.faults[k] = v - 1
            return True
        return False

    def _p(self, rid):
        return self.state_dir / f'{rid}.json'

    def identities(self, plan):
        return {'adapter': 'fake', 'engine': 'fake-engine-1', 'harness': 'fake-harness-1', 't': self.t}

    def external_busy(self):
        return bool(self.faults.get('external_busy')), 'simulated other work' if self.faults.get('external_busy') \
            else 'idle'

    def priority_busy(self, own=None):
        return bool(self.faults.get('priority_busy')), 'simulated priority work' if self.faults.get('priority_busy') \
            else 'none'

    def lookup(self, rid):
        p = self._p(rid)
        return json.loads(p.read_text()) if p.exists() else None

    def launch(self, rid, plan):
        self.calls['launch'] += 1
        if self._fire('launch_fails'):
            raise LaunchUncertain('simulated: ssh died before the start')  # nothing started: lookup() finds nothing
        if self.lookup(rid):
            return self.lookup(rid)
        rec = {'remote_id': rid, 'started': time.time(), 'polls': 0, 'stopped': False}
        self._p(rid).write_text(json.dumps(rec))
        if self._fire('lose_ack'):
            raise LaunchUncertain('simulated lost acknowledgement (the run DID start)')
        return rec

    def status(self, rid):
        self.calls['status'] += 1
        r = self.lookup(rid)
        if r is None:
            return {'state': 'missing', 'use': {}, 'detail': 'no such run'}
        if r.get('stopped'):
            return {'state': 'failed', 'use': {}, 'detail': 'stopped'}
        if self._fire('running_polls'):
            return {'state': 'running', 'use': {'elapsed_h': 0.01, 'evals': 3}, 'detail': 'running'}
        if self.faults.get('run_fails'):
            return {'state': 'failed', 'use': {}, 'detail': 'simulated harness crash'}
        return {'state': 'finished', 'use': {'elapsed_h': 0.02, 'evals': self.n_rows + 1}, 'detail': 'done'}

    def stop(self, rid):
        self.calls['stop'] += 1
        r = self.lookup(rid)
        if r:
            r['stopped'] = True
            self._p(rid).write_text(json.dumps(r))

    def fetch(self, rid, dest):
        self.calls['fetch'] += 1
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        rows = synth_rows(self.n_rows, seed=self.seed, all_failed=bool(self.faults.get('all_failed')),
                          corrupt=bool(self.faults.get('corrupt_score')), scorer_path=self.scorer_path, t=self.t,
                          best_shift=self.faults.get('best_shift', 0.0))
        ok = [r for r in rows if r.get('kind') == 'vcf']
        best = max((r['score'] for r in ok if r.get('src') != 'ours'), default=None)   # as the harness: no instrument row
        files = {
            'runs.jsonl': '\n'.join(json.dumps(r, sort_keys=True) for r in rows) + '\n',
            'summary.json': json.dumps({'runs': {'runs': len(rows), 'ok': len(ok), 'fail': len(rows) - len(ok)},
                                        'minutes': 1.2, 'max_score': best}),
            'harness.txt': ('## INSTRUMENT FAIL: our config differs\n' if self.faults.get('instrument_fail') else
                            f'## INSTRUMENT OK: our config -> score {rows[0]["score"]}\n') + '## END runs\n',
        }
        missing = set(self.faults.get('missing_on_fetch') or [])
        if missing and self.faults.get('missing_times', 1) > 0:
            self.faults['missing_times'] = self.faults.get('missing_times', 1) - 1
        else:
            missing = set()
        out = {}
        for name, body in files.items():
            if name in missing:
                continue
            p = dest / name
            if not p.exists():
                p.with_suffix('.part').write_text(body)
                os.replace(p.with_suffix('.part'), p)
            out[name] = str(p)
        return out
