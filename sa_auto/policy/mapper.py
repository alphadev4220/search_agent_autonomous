"""PEAK MAPPING ON C (Boris 2026-12-03, "yes" to: C maps peaks on past rounds' BAMs -- area by area, how good its first
evaluations looked and how high it finally climbed -- so the agents learn which areas hold the best peaks and how early
a peak's height can be read; no look-back replays to diagnose rounds).

Whenever C is free (the governor's reservation, as every C job), one MAP job: the newest completed round not yet mapped,
its frozen live inputs, the solver of the peak-portfolio tree with MINOS_V2_SUPPLY_PEAKS=1 + MAP=1 (no retirement, equal
generations, up to K_MAP peaks) for WALL_MIN on the replay's lanes. Its peaks.jsonl (each peak: founded with its score
and config, every generation with its best and gain, its last best) is stored as policy/peaks/<round_key>.jsonl, and one
line per peak goes to policy/peaks/index.jsonl -- the records the proposer reads.
"""
import json
import time
from pathlib import Path

from .. import config as C
from . import capture as CP

WALL_MIN = 35.0
K_MAP = 10
MAP_ENV = {'MINOS_V2_SUPPLY_PEAKS': '1', 'MINOS_V2_SUPPLY_PEAKS_MAP': '1', 'MINOS_V2_SUPPLY_PEAKS_K': str(K_MAP),
           'MINOS_V2_SUPPLY_PEAKS_MIN_ROWS': '100'}


def peaks_dir():
    return C.ROOT / 'policy' / 'peaks'


def _state():
    try:
        return json.loads((peaks_dir() / 'state.json').read_text())
    except (OSError, ValueError):
        return {'mapped': {}, 'job': None}


def _save(st):
    CP.write_json_atomic(peaks_dir() / 'state.json', st)


def candidates():
    """Completed captured rounds, newest first."""
    out = []
    for p in CP.captures_dir().glob('round_*.json'):
        try:
            c = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if CP.is_final(c.get('published')):
            out.append((CP.t_of(c['round_id']), c['round_key'], c['round_id']))
    return [(rk, rid) for _t, rk, rid in sorted(out, reverse=True)]


def summarize(rk, events):
    """One record per peak from a map run's peaks.jsonl: where it started, its gains, how high it ended."""
    peaks = {}
    for e in events:
        pid = e.get('peak')
        if e.get('event') == 'founded' and pid is not None:
            peaks[pid] = {'round_key': rk, 'peak': pid, 't_found': e.get('t_min'), 'found': e.get('score'),
                          'd_leader': e.get('d_leader'), 'leader_at_found': e.get('leader'), 'cfg': e.get('cfg'),
                          'gains': [], 'best': e.get('score'), 'led': 0}
        elif e.get('event') == 'gen' and pid in peaks:
            peaks[pid]['gains'].append(e.get('gain'))
            peaks[pid]['best'] = e.get('best')
        elif e.get('event') == 'led' and pid in peaks:
            peaks[pid]['led'] += 1
    recs = list(peaks.values())
    top = max((r['best'] for r in recs if r['best'] is not None), default=None)
    for r in recs:
        r['final_rank'] = 1 + sum(1 for o in recs if (o['best'] or 0) > (r['best'] or 0))
        r['is_top'] = top is not None and r['best'] == top
    return recs


class PeakMapper:
    """One MAP job at a time on C, through PolicyReplay (the governor's reservation, the frozen inputs)."""

    def __init__(self, tree, lanes, budget, replay_cls=None, fetch_events=None, log=print, max_rounds=None):
        from .replay import PolicyReplay
        self.tree, self.lanes, self.budget, self.log = tree, int(lanes), budget, log
        self.replay_cls = replay_cls or PolicyReplay
        self.fetch_events = fetch_events or _fetch_events
        self.max_rounds = max_rounds

    def _plan(self, rk):
        return {'exp_id': f'XPOL_map_{rk[6:14]}', 'rounds': [rk], 'kind': 'smoke',
                'smoke': {'wall_min': WALL_MIN, 'overrides': {}, 'marker': '[v2-peaks] {p} founded on'},
                'candidate': {'env_change': dict(MAP_ENV)}, 'tree': None}

    def tick(self):
        """-> what it did: {'state': 'idle' | 'running' | 'waiting' | 'mapped' | 'failed', ...}"""
        st = _state()
        job = st.get('job')
        if job is None:
            mapped = st.get('mapped') or {}
            todo = [(rk, rid) for rk, rid in candidates() if rk not in mapped]
            if self.max_rounds is not None and len(mapped) >= self.max_rounds:
                return {'state': 'idle', 'why': f'{len(mapped)} round(s) mapped (the limit)'}
            if not todo:
                return {'state': 'idle', 'why': 'every completed round is mapped'}
            rk, rid = todo[0]
            job = {'round_key': rk, 'round_id': rid, 'plan': self._plan(rk), 'started': time.time()}
            st['job'] = job
            _save(st)
        rp = self.replay_cls(self.tree, lanes=self.lanes, wall_min=WALL_MIN, budget=self.budget, log=self.log)
        r = rp(job['plan'])
        if r.get('state') == 'done':
            arm = f'{job["plan"]["exp_id"]}_{job["round_key"][6:14]}_can'
            events = self.fetch_events(arm, job['round_key'])
            recs = summarize(job['round_key'], events)
            peaks_dir().mkdir(parents=True, exist_ok=True)
            (peaks_dir() / f'{job["round_key"]}.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in events))
            with open(peaks_dir() / 'index.jsonl', 'a') as f:
                for rec in recs:
                    f.write(json.dumps(dict(rec, mapped_at=time.time()), default=str) + '\n')
            st['mapped'][job['round_key']] = {'at': time.time(), 'peaks': len(recs),
                                              'evaluations': ((r.get('result') or {}).get('rounds') or [{}])[0]
                                              .get('candidate_evaluations')}
            st['job'] = None
            _save(st)
            return {'state': 'mapped', 'round_key': job['round_key'], 'peaks': len(recs)}
        if r.get('state') == 'failed':
            st['mapped'][job['round_key']] = {'at': time.time(), 'failed': r.get('why')}
            st['job'] = None
            _save(st)
            return {'state': 'failed', 'round_key': job['round_key'], 'why': r.get('why')}
        return {'state': r.get('state'), 'round_key': job['round_key'], 'why': r.get('why')}


def _fetch_events(arm, round_key):
    """The map arm's peaks.jsonl from C (runs/<arm>/smac3/<round_key>/peaks.jsonl)."""
    from .replay import RC, _ssh
    rc, out, _e = _ssh(f'cat {RC}/runs/{arm}/smac3/{round_key}/peaks.jsonl 2>/dev/null', timeout=120)
    events = []
    for ln in (out or '').splitlines():
        try:
            events.append(json.loads(ln))
        except ValueError:
            continue
    return events


def records(n=60):
    """The proposer's view: the last n peak records (one per mapped peak)."""
    p = peaks_dir() / 'index.jsonl'
    try:
        rows = [json.loads(ln) for ln in open(p) if ln.strip()]
    except (OSError, ValueError):
        return []
    return [{k: v for k, v in r.items() if k != 'cfg'} for r in rows[-n:]]
