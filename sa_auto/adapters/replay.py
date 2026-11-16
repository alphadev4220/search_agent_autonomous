"""REPLAY: an archived, completed C experiment (search_agent/ctests/sa_<name>/) served as if it ran now.

It runs no GATK and buys nothing: launch() records a simulated remote run under the stable remote id; status() reports
it finished after `duration_s`; fetch() copies the archived artifacts. Used for the vertical-slice demonstration and
for tests of the lifecycle around a real result. The evidence it yields is labelled REPLAY with the archive's own
identities -- never as a new run.
"""
import json
import os
import shutil
import time
from pathlib import Path

from . import LaunchUncertain


class ReplayAdapter:
    pool = 'replay'

    def __init__(self, archive, state_dir, duration_s=0.0, faults=None):
        self.archive = Path(archive)
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.duration_s = float(duration_s)
        self.faults = dict(faults or {})              # e.g. {'lose_ack': 1, 'missing_on_fetch': ['summary.json']}

    def _rpath(self, remote_id):
        return self.state_dir / f'{remote_id}.json'

    def identities(self, plan):
        name = self.archive.name
        txt = self.archive / f'{name}.txt'
        return {'adapter': 'replay', 'archive': str(self.archive), 'engine': 'GATK 4.5.0.0 (archived C harness run)',
                'harness_run': name, 'log_bytes': txt.stat().st_size if txt.exists() else None}

    def external_busy(self):
        return False, 'replay'

    def priority_busy(self, own=None):
        return bool(self.faults.get('priority_busy')), 'simulated priority work' if self.faults.get('priority_busy') \
            else 'none'

    def lookup(self, remote_id):
        p = self._rpath(remote_id)
        return json.loads(p.read_text()) if p.exists() else None

    def launch(self, remote_id, plan):
        if self.lookup(remote_id):
            return self.lookup(remote_id)
        rec = {'remote_id': remote_id, 'started': time.time(), 'state': 'running'}
        tmp = self._rpath(remote_id).with_suffix('.tmp')
        tmp.write_text(json.dumps(rec))
        os.replace(tmp, self._rpath(remote_id))
        if self.faults.get('lose_ack', 0) > 0:          # the run started but the caller never hears it
            self.faults['lose_ack'] -= 1
            raise LaunchUncertain('simulated lost acknowledgement')
        return rec

    def status(self, remote_id):
        r = self.lookup(remote_id)
        if r is None:
            return {'state': 'missing', 'use': {}, 'detail': 'no such run'}
        el = time.time() - r['started']
        st = 'finished' if el >= self.duration_s else 'running'
        n = sum(1 for _ in open(self.archive / 'runs.jsonl')) if st == 'finished' else 0
        return {'state': st, 'use': {'elapsed_h': el / 3600.0, 'evals': n}, 'detail': f'replay {self.archive.name}'}

    def stop(self, remote_id):
        r = self.lookup(remote_id)
        if r is not None:
            r['state'] = 'stopped'
            self._rpath(remote_id).write_text(json.dumps(r))

    def fetch(self, remote_id, dest):
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        missing = set(self.faults.get('missing_on_fetch') or [])
        if missing and self.faults.get('missing_times', 1) > 0:
            self.faults['missing_times'] = self.faults.get('missing_times', 1) - 1
        else:
            missing = set()
        out = {}
        name = self.archive.name
        for f in ('summary.json', 'runs.jsonl', f'{name}.txt'):
            if f in missing:
                continue
            src = self.archive / f
            if src.exists():
                tgt = dest / ('harness.txt' if f.endswith('.txt') else f)
                if not tgt.exists():
                    shutil.copyfile(src, str(tgt) + '.part')
                    os.replace(str(tgt) + '.part', tgt)
                out[tgt.name] = str(tgt)
        return out
