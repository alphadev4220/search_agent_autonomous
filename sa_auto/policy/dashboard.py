"""THE POLICY LOOP'S DASHBOARD (Boris 2026-12-02 "can you build dashboard (showing running with gui mode) for this
agent?"): a read-only web page of the loop as it runs.

  /mnt/work/venv_graph/bin/python -m sa_auto.policy.dashboard [--port 8765] [--host 127.0.0.1]

Serves dashboard.html at / and the loop's state as JSON at /api/state, refreshed by the page every few seconds:
every cycle with its step strip (done / running / waiting / failed) and what it waits for, the model sessions (running or
answered, model, cost), the C replay runs (the running arm's live status from C, cached), the captured rounds' published
margins against the best competing miner, pending approvals, bundles, the ledger, the tick timer and the tick log.
It never changes anything: approvals, redo, built and close stay in the CLI. It listens on 127.0.0.1 only (open it
through an SSH tunnel or the editor's port forwarding).
"""
import argparse
import json
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .. import config as C
from . import capture as CP
from . import graph as G

STEPS = ('capture', 'diagnose', 'propose', 'run_c', 'review', 'approve', 'promote', 'observe', 'close')
STEP_LABEL = {'capture': 'Capture', 'diagnose': 'Diagnose', 'propose': 'Propose', 'run_c': 'Run on C',
              'review': 'Review', 'approve': 'Approval', 'promote': 'Promote', 'observe': 'Observe', 'close': 'Closed'}
DONE_FIELD = {'capture': 'captures_ok', 'diagnose': 'diagnosis', 'propose': 'proposal', 'run_c': 'c_result',
              'review': 'review', 'approve': 'approval', 'promote': 'promotion'}
SESSION_LIMIT = 30
HTML = Path(__file__).with_name('dashboard.html')


class _Cache:
    def __init__(self):
        self.lk = threading.Lock()
        self.d = {}

    def get(self, key, ttl, fn):
        now = time.time()
        with self.lk:
            hit = self.d.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1]
        val = fn()
        with self.lk:
            self.d[key] = (now, val)
        return val


CACHE = _Cache()


def _json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def _short(x, n=400):
    s = '' if x is None else str(x)
    return s if len(s) <= n else s[:n - 1] + '…'


# ---- cycles ----------------------------------------------------------------------------------------------------------
class _NoDeps:
    sessions = capture = brief = run_c = promote = observe = None
    limits = {}

    @staticmethod
    def clock():
        return time.time()


_LOOP = {}


def _loop():
    if 'l' not in _LOOP:
        _LOOP['l'] = G.Loop(_NoDeps())
    return _LOOP['l']


def step_states(vals, ints):
    """{step: 'done' | 'current' | 'waiting' | 'approval' | 'failed' | 'todo'} for the strip."""
    st = {s: 'todo' for s in STEPS}
    for s, f in DONE_FIELD.items():
        if vals.get(f):
            st[s] = 'done'
    if (vals.get('observation') or {}).get('final'):
        st['observe'] = 'done'
    closed = vals.get('closed')
    if closed:
        st['close'] = 'done'
        why = str(closed.get('why') or '')
        if not why.startswith('observed'):
            nxt = next((s for s in STEPS if st[s] == 'todo'), None)
            if nxt and nxt != 'close':
                st[nxt] = 'failed'
        return st
    cur = G.route(dict(vals, wait=''))
    cur = 'close' if cur == '__end__' else cur
    if cur in st:
        st[cur] = 'approval' if ints else ('waiting' if vals.get('wait') else 'current')
    return st


def cycle_view(cid, reg_entry):
    try:
        vals, nxt, ints = _loop().state(cid)
    except Exception as e:  # noqa: BLE001 -- one unreadable cycle never takes the page down
        return {'id': cid, 'error': f'{type(e).__name__}: {e}'}
    d, p = vals.get('diagnosis') or {}, vals.get('proposal') or {}
    plan, res, rv = vals.get('c_plan') or {}, vals.get('c_result') or {}, vals.get('review') or {}
    ch = p.get('policy_change') or {}
    rounds = reg_entry.get('rounds') or vals.get('rounds') or []
    return {
        'id': cid, 'created': reg_entry.get('created'), 'rounds': rounds, 'focus': rounds[-1] if rounds else None,
        'status': vals.get('status'), 'wait': vals.get('wait') or None, 'closed': vals.get('closed'),
        'defect': reg_entry.get('defect'), 'steps': step_states(vals, ints), 'approval_pending': bool(ints),
        'interrupt': ints[0] if ints else None,
        'diagnosis': ({'opportunity': _short(d.get('opportunity'), 900), 'role': d.get('role'),
                       'confidence': d.get('confidence'), 'claim': (d.get('claim') or {}).get('status'),
                       'claim_text': _short((d.get('claim') or {}).get('text'), 500),
                       'minute': (d.get('decision') or {}).get('minute'),
                       'time_left_min': (d.get('decision') or {}).get('time_left_min')} if d else None),
        'proposal': ({'id': p.get('proposal_id'), 'role': p.get('role'), 'type': ch.get('type'), 'env': ch.get('env'),
                      'code': _short(ch.get('code'), 700), 'mechanism': _short(p.get('mechanism'), 700),
                      'acts_in': p.get('acts_in'), 'reject_if': _short(p.get('reject_if'), 500),
                      'expected': _short(p.get('expected'), 400)} if p else None),
        'c_plan': ({'exp_id': plan.get('exp_id'), 'kind': plan.get('kind'), 'phase': plan.get('phase'),
                    'phase_source': plan.get('phase_source'), 'rounds': plan.get('rounds'), 'arms': plan.get('arms'),
                    'built': (plan.get('candidate') or {}).get('built_commit')} if plan else None),
        'c_result': res or None,
        'review': ({'decision': rv.get('decision'), 'recommendation': rv.get('recommendation'),
                    'code_decision': rv.get('code_decision'), 'why': _short(rv.get('why'), 700)} if rv else None),
        'approval': vals.get('approval'), 'promotion': vals.get('promotion'), 'observation': vals.get('observation'),
        'log': (vals.get('log') or [])[-12:]}


def cycles():
    reg = _json(G.policy_dir() / 'cycles.json', {}) or {}
    out = [cycle_view(cid, reg[cid]) for cid in reg]
    out.sort(key=lambda c: -(c.get('created') or 0))
    return out


# ---- sessions --------------------------------------------------------------------------------------------------------
_SESS = {}


def _session_usage(log):
    """(models, cost, ended) from a session's stream log, cached by size."""
    try:
        size = os.path.getsize(log)
    except OSError:
        return [], None, False
    hit = _SESS.get(log)
    if hit and hit[0] == size:
        return hit[1]
    models, cost, ended = set(), None, False
    try:
        with open(log) as f:
            for ln in f:
                if '"model"' not in ln and '"result"' not in ln:
                    continue
                try:
                    e = json.loads(ln)
                except ValueError:
                    continue
                if e.get('type') == 'system' and e.get('subtype') == 'init' and e.get('model'):
                    models.add(e['model'])
                elif e.get('type') == 'assistant':
                    m = (e.get('message') or {}).get('model')
                    if m:
                        models.add(m)
                elif e.get('type') == 'result':
                    ended, cost = True, e.get('total_cost_usd')
    except OSError:
        pass
    val = (sorted(models), cost, ended)
    _SESS[log] = (size, val)
    return val


def sessions():
    ps = subprocess.run(['ps', '-eo', 'args='], capture_output=True, text=True).stdout
    answers = {'diagnose': 'diagnosis.json', 'propose': 'proposal.json', 'policy_review': 'policy_review.json'}
    out = []
    for rec_path in C.HANDOFFS.glob('PC_*/*_session.json'):
        rec = _json(rec_path, {}) or {}
        kind = rec.get('kind') or rec_path.name.replace('_session.json', '')
        if kind not in answers:
            continue
        models, cost, ended = _session_usage(rec.get('log') or '')
        sid = rec.get('session_id') or ''
        running = bool(sid) and sid in ps
        out.append({'cycle': rec_path.parent.name, 'kind': kind, 'started': rec.get('started'), 'session': sid[:8],
                    'models': models, 'cost': cost, 'running': running,
                    'answered': (rec_path.parent / answers[kind]).exists(), 'ended': ended})
    out.sort(key=lambda s: -(s.get('started') or 0))
    return out


def budget(sess):
    since = time.time() - 86400
    day = [s for s in sess if (s.get('started') or 0) >= since]
    return {'sessions_24h': len(day), 'limit': SESSION_LIMIT,
            'cost_24h': round(sum(s['cost'] or 0.0 for s in day), 2), 'running': sum(1 for s in sess if s['running'])}


# ---- C replays -------------------------------------------------------------------------------------------------------
def _arm_live(name):
    from . import replay as RP
    try:
        return RP.status(name)
    except Exception as e:  # noqa: BLE001
        return {'state': 'unknown', 'why': f'{type(e).__name__}'}


def replays():
    out = []
    for p in sorted((G.policy_dir() / 'replays').glob('*.json')):
        st = _json(p, {}) or {}
        arms = []
        for a in st.get('arms') or ():
            live = None
            if a.get('state') == 'running':
                live = CACHE.get(('arm', a['name']), 15, lambda n=a['name']: _arm_live(n))
            r = (a.get('result') or {}).get('pick') or {}
            arms.append({'name': a['name'], 'round': a.get('round_id'), 'arm': a.get('arm'), 'state': a.get('state'),
                         'launched': a.get('launched'), 'live': live, 'published': r.get('published_score'),
                         'live_score': r.get('live_score_search'), 'evaluations': (a.get('result') or {}).get('evaluations'),
                         'why': a.get('why')})
        out.append({'exp_id': st.get('exp_id'), 'kind': st.get('kind'), 'lanes': st.get('lanes'),
                    'wall_min': st.get('wall_min'), 'created': st.get('created'), 'arms': arms})
    out.sort(key=lambda r: -(r.get('created') or 0))
    return out


# ---- rounds, ledger, bundles, timer, log -----------------------------------------------------------------------------
def rounds():
    out = []
    for p in CP.captures_dir().glob('round_*.json'):
        c = _json(p, {}) or {}
        pub, s = c.get('published') or {}, c.get('search') or {}
        curve = dict((m, v) for m, v in (s.get('curve') or []))
        posted = ((c.get('live') or {}).get('posted') or {})
        out.append({'round': c.get('round_id'), 'key': c.get('round_key'), 'region': c.get('region'),
                    'donor': c.get('donor'), 'state': pub.get('state'), 'margin': pub.get('margin'),
                    'outcome': pub.get('outcome'), 'n_miners': pub.get('n_miners'),
                    'ours': ((pub.get('ours') or {}).get('apollo') or {}).get('score'),
                    'rank': ((pub.get('ours') or {}).get('apollo') or {}).get('rank'),
                    'best_other': (pub.get('best_competitor') or {}).get('score'), 'minute5': curve.get(5),
                    'final_local': s.get('final_local'), 'posts': len(posted.get('posts') or ()),
                    'final_posted': (posted.get('final') or {}).get('local'),
                    'policy': (((c.get('live') or {}).get('policy') or {}).get('version'))})
    out.sort(key=lambda r: CP.t_of(r['round']) if r.get('round') else 0)
    return out


def ledger():
    return G.ledger(n=30, ideas_only=False)[::-1]


def bundles():
    out = []
    for p in sorted((G.policy_dir() / 'bundles').glob('PB_*/bundle.json')):
        b = _json(p, {}) or {}
        d = p.parent
        out.append({'id': b.get('bundle_id'), 'cycle': b.get('cycle'), 'env': b.get('env'), 'from': b.get('from_commit'),
                    'to': b.get('to_commit'), 'approved_by': b.get('approved_by'),
                    'loaded': _json(d / 'loaded.json'), 'undone': _json(d / 'undone.json'),
                    'loader': str(d / 'load.sh'), 'undo': str(d / 'undo.sh')})
    return out


def timer():
    def q():
        r = subprocess.run(['systemctl', 'show', 'sa-policy-tick.timer', '-p', 'ActiveState', '-p',
                            'NextElapseUSecRealtime', '-p', 'LastTriggerUSec'], capture_output=True, text=True)
        kv = dict(x.split('=', 1) for x in r.stdout.splitlines() if '=' in x)
        return {'active': kv.get('ActiveState') == 'active', 'state': kv.get('ActiveState'),
                'next': kv.get('NextElapseUSecRealtime') or None, 'last': kv.get('LastTriggerUSec') or None}
    return CACHE.get('timer', 20, q)


def watch_tail(n=40):
    p = G.policy_dir() / 'watch.log'
    try:
        with open(p, 'rb') as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 20000))
            lines = f.read().decode(errors='replace').splitlines()[-n:]
        return [ln for ln in lines if ln.strip()]
    except OSError:
        return []


_STATE_LK = threading.Lock()


def state():
    with _STATE_LK:                                  # one SQLite connection under the graph: one reader at a time
        return _state()


def autonomy():
    from . import autonomy as AU
    try:
        return AU.view()
    except Exception as e:  # noqa: BLE001 -- the page shows the error, never fails on it
        return {'error': f'{type(e).__name__}: {e}'}


def builds():
    out = []
    for p in sorted((G.policy_dir() / 'builds').glob('PC_*.json')):
        b = _json(p, {}) or {}
        h = b.get('history') or []
        out.append({'cycle': b.get('cycle'), 'stage': b.get('stage'), 'attempt': b.get('attempt'),
                    'commit': (b.get('commit') or '')[:10], 'last': (h[-1] or {}).get('event') if h else None,
                    'errors': len(b.get('errors') or [])})
    return out


def _state():
    sess = sessions()
    return {'now': time.time(), 'timer': timer(), 'budget': budget(sess), 'cycles': cycles(), 'sessions': sess[:30],
            'replays': replays()[:12], 'rounds': rounds(), 'ledger': ledger(), 'bundles': bundles(),
            'watch': watch_tail(), 'autonomy': autonomy(), 'builds': builds()}


# ---- the server ------------------------------------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        try:
            if self.path in ('/', '/index.html'):
                return self._send(200, HTML.read_bytes(), 'text/html; charset=utf-8')
            if self.path.startswith('/api/state'):
                return self._send(200, json.dumps(state(), default=str), 'application/json')
            return self._send(404, json.dumps({'error': 'not found'}), 'application/json')
        except Exception as e:  # noqa: BLE001 -- the page shows the error instead of a dead tab
            return self._send(500, json.dumps({'error': f'{type(e).__name__}: {e}'}), 'application/json')

    def log_message(self, *a):
        pass


def main(argv=None):
    ap = argparse.ArgumentParser(prog='sa_auto.policy.dashboard')
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=8765)
    a = ap.parse_args(argv)
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f'policy dashboard on http://{a.host}:{a.port}/', flush=True)
    srv.serve_forever()


if __name__ == '__main__':
    main()
