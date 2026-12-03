"""THE POLICY AGENT'S DASHBOARD (Boris 2026-12-02 "can you build dashboard (showing running with gui mode) for this
agent?"; 2026-12-03 "only display what is essential and make it more smart and clean").

  /mnt/work/venv_graph/bin/python -m sa_auto.policy.dashboard [--port 8765] [--host 127.0.0.1]

Serves dashboard.html at / and ONE essential view as JSON at /api/state, every state already put into words here:
  health    is the agent running (the timer, the last tick, its errors), autonomy on / off / STOP
  alerts    only what needs a look: a stopped or failing agent, a blocked step, a rollback, a failed build
  trial     THE live trial: armed / live / observed n of 6 / rolling back, trial against baseline
  pipeline  every open cycle in one line: its stage (Diagnose, Propose, Test, Review, Trial) and what happens now
  results   our published margin against the best competing miner, the last rounds and their summary
  actions   what the agent did, in words;  closed  the last ideas closed and how
Read-only: it never changes anything. Listens on 127.0.0.1 only (an SSH tunnel or the editor's port forwarding).
"""
import argparse
import json
import math
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .. import config as C
from . import autonomy as AU
from . import capture as CP
from . import graph as G

HTML = Path(__file__).with_name('dashboard.html')
SESSION_LIMIT = 30
N_TRIAL = 6
STAGES = ('Diagnose', 'Propose', 'Test', 'Review', 'Trial')
STAGE_OF = {'capture': 0, 'diagnose': 0, 'propose': 1, 'run_c': 2, 'review': 3, 'approve': 3, 'promote': 4,
            'observe': 4, 'close': 4}
WHO = {'diagnose': 'The diagnoser', 'propose': 'The proposer', 'policy_review': 'The reviewer', 'build': 'The builder'}
STEP_KIND = {'diagnose': 'diagnose', 'propose': 'propose', 'review': 'policy_review'}
ANSWERS = {'diagnose': 'diagnosis.json', 'propose': 'proposal.json', 'policy_review': 'policy_review.json',
           'build': 'build.json'}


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


def _short(x, n=160):
    s = ' '.join(str(x or '').split())
    return s if len(s) <= n else s[:n - 1] + '…'


def _hm(x):
    """A round id or a time -> 'HH:MMZ'."""
    if isinstance(x, (int, float)):
        return time.strftime('%H:%MZ', time.gmtime(x))
    m = re.search(r'T(\d\d:\d\d)', str(x or ''))
    return (m.group(1) + 'Z') if m else str(x or '')


def _mins(ts, now):
    return None if not ts else max(0.0, (now - float(ts)) / 60.0)


def _strip(k):
    return str(k).replace('MINOS_V2_', '')


def _env_text(env):
    return ' '.join(f'{_strip(k)}={v}' for k, v in (env or {}).items())


def _change_text(p, plan=None):
    ch = (p or {}).get('policy_change') or {}
    if ch.get('type') == 'env':
        return _env_text(ch.get('env'))
    if ch.get('type') == 'code':
        sw = ((plan or {}).get('candidate') or {}).get('env_change')
        return 'code: ' + _short(ch.get('code'), 90) + (f' · {_env_text(sw)}' if sw else '')
    return ''


# ---- the graph's cycles ------------------------------------------------------------------------------------------------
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


def _cycles():
    reg = _json(G.policy_dir() / 'cycles.json', {}) or {}
    out = []
    for cid, ent in reg.items():
        try:
            vals, _nxt, ints = _loop().state(cid)
        except Exception as e:  # noqa: BLE001 -- one unreadable cycle never takes the page down
            out.append((cid, ent, {'_error': f'{type(e).__name__}: {e}'}, []))
            continue
        out.append((cid, ent, vals, ints))
    out.sort(key=lambda x: -(x[1].get('created') or 0))
    return out


# ---- sessions, C runs, builds ----------------------------------------------------------------------------------------
_SESS = {}


def _session_cost(log):
    try:
        size = os.path.getsize(log)
    except OSError:
        return None
    hit = _SESS.get(log)
    if hit and hit[0] == size:
        return hit[1]
    cost = None
    try:
        with open(log, 'rb') as f:
            f.seek(max(0, size - 60000))
            for ln in f.read().decode(errors='replace').splitlines():
                if '"type":"result"' in ln.replace(' ', ''):
                    try:
                        cost = json.loads(ln).get('total_cost_usd')
                    except ValueError:
                        pass
    except OSError:
        pass
    _SESS[log] = (size, cost)
    return cost


def budget(now):
    n, usd = 0, 0.0
    for rec_path in C.HANDOFFS.glob('PC_*/**/*_session.json'):
        rec = _json(rec_path, {}) or {}
        if (rec.get('started') or 0) < now - 86400:
            continue
        n += 1
        usd += float(_session_cost(rec.get('log') or '') or 0.0)
    return {'sessions_24h': n, 'limit': SESSION_LIMIT, 'cost_24h': round(usd, 2)}


def _replays():
    out = {}
    for p in (G.policy_dir() / 'replays').glob('*.json'):
        st = _json(p, {}) or {}
        out[st.get('exp_id')] = st
    return out


def _builds():
    out = {}
    for p in (G.policy_dir() / 'builds').glob('PC_*.json'):
        b = _json(p, {}) or {}
        out[b.get('cycle')] = b
    return out


# ---- health ------------------------------------------------------------------------------------------------------------
def timer():
    def q():
        r = subprocess.run(['systemctl', 'show', 'sa-policy-tick.timer', '-p', 'ActiveState'], capture_output=True,
                           text=True)
        kv = dict(x.split('=', 1) for x in r.stdout.splitlines() if '=' in x)
        return {'active': kv.get('ActiveState') == 'active', 'state': kv.get('ActiveState')}
    return CACHE.get('timer', 20, q)


def last_tick():
    """The last tick in policy/watch.log: {'ts', 'rc', 'refused', 'errors'}."""
    p = G.policy_dir() / 'watch.log'
    try:
        with open(p, 'rb') as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 80000))
            lines = f.read().decode(errors='replace').splitlines()
    except OSError:
        return {}
    out = {}
    for ln in lines:
        if ln.startswith('=== '):
            m = re.match(r'=== (\S+Z) (tick|REFUSED.*)', ln)
            if m:
                ts = datetime.strptime(m.group(1), '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).timestamp()
                out = {'ts': ts, 'rc': None, 'errors': [], 'refused': m.group(2) if m.group(2) != 'tick' else None}
        elif ln.startswith('rc=') and out:
            try:
                out['rc'] = int(ln[3:].strip())
            except ValueError:
                pass
        elif out and ('"error"' in ln or 'Traceback' in ln):
            out['errors'].append(_short(ln.strip(), 220))
    return out


def health(now, au):
    tm, lt = timer(), last_tick()
    nxt = math.ceil(now / 300.0) * 300.0
    since = _mins(lt.get('ts'), now)
    if not tm.get('active'):
        st, label, detail = 'stopped', 'Stopped', 'the 5-minute timer is not running'
    elif lt.get('refused'):
        st, label, detail = 'error', 'Refused', lt['refused']
    elif not lt.get('ts'):
        st, label, detail = 'starting', 'Starting', 'no tick yet'
    elif since > 12 and since is not None:
        st, label, detail = 'stale', 'Stalled', f'no tick for {since:.0f} min'
    elif lt.get('rc') not in (0, None):
        st, label, detail = 'error', 'Error', f'the last tick failed (rc {lt["rc"]})'
    else:
        st, label, detail = 'running', 'Running', f'ticked {since:.0f} min ago · next {_hm(nxt)}'
    mode = 'STOP' if au.get('stop') else ('ON' if au.get('enabled') else 'OFF')
    return {'state': st, 'label': label, 'detail': detail, 'last_tick': lt.get('ts'), 'next_tick': nxt,
            'autonomy': mode, 'tick_errors': lt.get('errors') or []}


# ---- the live trial ----------------------------------------------------------------------------------------------------
def trial_view(cid, vals, now):
    pr, obs, p = vals.get('promotion') or {}, vals.get('observation') or {}, vals.get('proposal') or {}
    n_trial = int(((obs.get('protocol') or {}).get('rounds')) or pr.get('n_trial') or N_TRIAL)   # the frozen record's
    out = {'cycle': cid, 'bundle': pr.get('bundle_id'), 'change': _change_text(p, vals.get('c_plan')),
           'role': p.get('role'), 'approved_by': (vals.get('approval') or {}).get('by'), 'n_trial': n_trial,
           'done': 0, 'tone': 'working'}
    steps = {'Approved': 'done', 'Armed': 'todo', 'Live': 'todo', 'Observed': 'todo', 'Verdict': 'todo'}
    if not pr:
        out.update(stage='approved', text='Approved: the bundle is being written', steps=steps)
        return out
    d = Path(pr['dir'])
    loaded = _json(d / 'loaded.json') if (d / 'loaded.json').exists() else None
    undone = (d / 'undone.json').exists()
    rb = _json(d / 'rollback.json') if (d / 'rollback.json').exists() else None
    arms = AU.arms(d)
    loads, undos = [a for a in arms if a.get('kind') == 'load'], [a for a in arms if a.get('kind') == 'undo']
    n = len(obs.get('trial') or [])
    out.update(done=n, trial=obs.get('trial_stats'), baseline=obs.get('baseline_stats'),
               trial_rounds=obs.get('trial'), baseline_rounds=obs.get('baseline'))
    if loaded:
        steps.update(Armed='done', Live='done', Observed='current')
        out['live_since'] = loaded.get('restart_ts') or loaded.get('ts')
    if undone:
        steps.update(Observed='done', Verdict='bad')
        out.update(stage='rolled back', tone='bad',
                   text=f'Rolled back: {_short((rb or {}).get("why") or obs.get("why"), 200)}')
    elif rb:
        steps.update(Verdict='bad')
        last = undos[-1] if undos else None
        how = ''
        if last and AU.alive(last):
            how = (f' Undo armed for round {_hm(last.get("target"))}, '
                   + ('at once.' if last.get('now') else 'right after its submission.'))
        out.update(stage='rolling back', tone='bad', text=f'Rolling back: {_short(rb.get("why"), 200)}.{how}')
    elif loaded:
        out.update(stage='observing', text=f'Live since {_hm(out["live_since"])}: {n} of {n_trial} trial rounds scored'
                                           f' -- the verdict comes after round {n_trial}.')
    else:
        last = loads[-1] if loads else None
        if last and AU.alive(last):
            steps['Armed'] = 'current'
            out.update(stage='armed', text=f'Loader armed for round {_hm(last.get("target"))}: it restarts the miner '
                                           'right after that round\'s submission, then 6 rounds decide.')
        elif last:
            oc = AU.outcome(last)
            why = '; '.join(oc.get('guards') or []) or oc.get('abort') or 'ended'
            out.update(stage='arming', tone='waiting',
                       text=f'The load for round {_hm(last.get("target"))} did not happen ({_short(why, 140)}); '
                            'it is re-armed for the next round.')
        else:
            out.update(stage='arming', text='The loader is armed on the next tick.')
    if obs.get('final'):
        steps.update(Observed='done', Verdict='good' if obs.get('verdict') == 'KEEP' else 'bad')
    out['steps'] = steps
    out['trips'] = [t.get('why') for t in (obs.get('trips') or [])]
    return out


# ---- one line per cycle ----------------------------------------------------------------------------------------------
def describe(cid, vals, ints, ctx):
    """(stage index, text, tone) of an open cycle: tone working | waiting | blocked | attention."""
    now = ctx['now']
    wait = vals.get('wait') or ''
    step = G.route(dict(vals, wait=''))
    step = 'close' if step == '__end__' else step
    stage = STAGE_OF.get(step, 0)
    if vals.get('failed'):
        return stage, f'Ending: {_short(vals["failed"], 140)}', 'blocked'
    if step == 'capture':
        return stage, 'Waiting for the round\'s published scores', 'waiting'
    if step in STEP_KIND:
        kind = STEP_KIND[step]
        if 'refused' in wait:
            return stage, f'{WHO[kind]} cannot start: {_short(wait.split("refused:", 1)[-1], 120)}', 'blocked'
        rec = _json(C.HANDOFFS / cid / f'{kind}_session.json', {}) or {}
        m = _mins(rec.get('started'), now)
        return stage, f'{WHO[kind]} is working' + (f' · {m:.0f} min' if m is not None else ''), 'working'
    if step == 'run_c':
        plan = vals.get('c_plan') or {}
        cand = plan.get('candidate') or {}
        if cand.get('code') and not cand.get('built_commit'):
            b = ctx['builds'].get(cid) or {}
            bst, att = b.get('stage'), b.get('attempt') or 1
            if bst == 'testing':
                return stage, f'Full test suite on C (≈30 min) · attempt {att}', 'working'
            if bst == 'queued':
                return stage, 'Committed; the test suites wait for C (the governor\'s reservation)', 'waiting'
            if bst == 'failed':
                return stage, 'The build failed', 'blocked'
            rec = _json(C.HANDOFFS / cid / 'build_session.json', {}) or {}
            m = _mins(rec.get('started'), now)
            if not b or not ctx['autonomy_on']:
                return stage, 'Waits for the builder (autonomy off)' if not ctx['autonomy_on'] else \
                    'The builder starts on the next tick', 'waiting'
            return stage, f'The builder is writing the code · {m:.0f} min · attempt {att}' if m is not None else \
                'The builder is writing the code', 'working'
        rp = ctx['replays'].get(plan.get('exp_id')) or {}
        what = 'smoke run' if (plan.get('kind') or rp.get('kind')) == 'smoke' else 'comparison'
        arm = next((a for a in rp.get('arms') or () if a.get('state') == 'running'), None)
        if arm:
            m = _mins(arm.get('launched'), now) or 0
            return stage, f'C {what}: {m:.0f} of {float(rp.get("wall_min") or 0):.0f} min', 'working'
        if 'error' in wait:
            return stage, f'C {what} error, retried: {_short(wait, 120)}', 'blocked'
        if 'waiting' in wait or 'busy' in wait.lower():
            return stage, f'C {what} queued: C is busy', 'waiting'
        return stage, f'C {what} starting', 'working'
    if step == 'approve' or ints:
        if ctx['autonomy_on']:
            other = ctx.get('trial_cycle')
            if other and other != cid:
                return stage, f'Review ADVANCE · waits for the live trial ({other}) to end', 'waiting'
            return stage, 'Review ADVANCE · the agent approves it on the next tick', 'working'
        return stage, 'Review ADVANCE · needs your approval (autonomy is off)', 'attention'
    if step in ('promote', 'observe'):
        t = trial_view(cid, vals, now)
        return stage, t['text'], {'bad': 'blocked'}.get(t.get('tone'), t.get('tone') or 'working')
    return stage, _short(wait or vals.get('status'), 140), 'waiting'


def pipeline(cycles, ctx):
    out = []
    for cid, ent, vals, ints in cycles:
        if vals.get('_error'):
            out.append({'id': cid, 'stage': 0, 'text': vals['_error'], 'tone': 'blocked'})
            continue
        if vals.get('closed'):
            continue
        stage, text, tone = describe(cid, vals, ints, ctx)
        d, p, rv, res = (vals.get('diagnosis') or {}, vals.get('proposal') or {}, vals.get('review') or {},
                         vals.get('c_result') or {})
        rounds = ent.get('rounds') or vals.get('rounds') or []
        out.append({
            'id': cid, 'focus': _hm(rounds[-1]) if rounds else None, 'started': ent.get('created'),
            'stage': stage, 'text': text, 'tone': tone, 'role': (p or d).get('role'),
            'title': _short(d.get('opportunity'), 150) or 'diagnosis pending',
            'change': _change_text(p, vals.get('c_plan')) or None,
            'detail': {k: v for k, v in (
                ('Missed opportunity', _short(d.get('opportunity'), 700)),
                ('Claim', _short(((d.get('claim') or {}).get('status') or '') + ': '
                                 + str((d.get('claim') or {}).get('text') or ''), 400) if d.get('claim') else None),
                ('Change', _change_text(p, vals.get('c_plan'))),
                ('Mechanism', _short(p.get('mechanism'), 500)),
                ('Rejected if', _short(p.get('reject_if'), 300)),
                ('C evidence', _short(json.dumps({k: res.get(k) for k in ('kind', 'ok', 'fired', 'evaluations')
                                                  if k in res}) if res else None, 300)),
                ('Review', _short(f'{rv.get("decision")} (reviewer {rv.get("recommendation")}, code '
                                  f'{rv.get("code_decision")}): {rv.get("why")}', 500) if rv else None)) if v}})
    return out


# ---- results, actions, closed ------------------------------------------------------------------------------------------
def results(trial_since=None):
    rs = []
    for p in CP.captures_dir().glob('round_*.json'):
        c = _json(p, {}) or {}
        pub = c.get('published') or {}
        if not CP.is_final(pub) or pub.get('margin') is None:
            continue
        me = (pub.get('ours') or {}).get('apollo') or {}
        t = CP.t_of(c['round_id'])
        rs.append({'round': c['round_id'], 't': t, 'margin': pub['margin'], 'outcome': pub.get('outcome'),
                   'rank': me.get('rank'), 'n': pub.get('n_miners'), 'ours': me.get('score'),
                   'best': (pub.get('best_competitor') or {}).get('score'),
                   'trial': bool(trial_since) and t >= float(trial_since)})
    rs.sort(key=lambda r: r['t'])
    shown = rs[-24:]                                  # the bars and the numbers over the SAME completed rounds
    m = [r['margin'] for r in shown]
    summ = {'n': len(shown), 'wins': sum(r['outcome'] == 'win' for r in shown),
            'ties': sum(r['outcome'] == 'tie' for r in shown), 'losses': sum(r['outcome'] == 'loss' for r in shown),
            'mean': (sum(m) / len(m)) if m else None, 'last': rs[-1] if rs else None,
            'best_rank': min((r['rank'] for r in shown if r.get('rank')), default=None)}
    return {'rounds': shown, 'summary': summ}


# ---- the peak portfolio on the live round (Boris's design, 2026-12-03) -------------------------------------------------
R_PK_ON = re.compile(r'\[v2-peaks\] ON at minute ([\d.]+)')
R_PK_FOUND = re.compile(r'\[v2-peaks\] P(\d+) founded on (\w+) ([\d.]+) at minute ([\d.]+) \(distance ([\d.]+|None)')
R_PK_GEN = re.compile(r'\[v2-peaks\] P(\d+) generation (\d+): .* best ([\d.]+) \(([+-][\d.]+)\), projected ([\d.]+)')
R_PK_RET = re.compile(r'\[v2-peaks\] P(\d+) retired after (\d+) generation\(s\): (.*)')
R_PK_LEAD = re.compile(r'\[v2-peaks\] P(\d+) LEADS at minute ([\d.]+): ([\d.]+)')
R_RESTART = re.compile(r'\[v2-restart\] search #(\d+) (\(THE WAY HOME\) )?starts at round minute ([\d.]+)')


def peaks_live():
    """The live round's peaks from the miner log: when the portfolio switched on, every peak with its status, its
    best, its projection, its generations and its leads (cached 20 s; the log's tail only)."""
    def q():
        from . import livelog as LLG
        try:
            rnd = LLG.current_round()
            seg = LLG.segment(rnd['round']) if rnd else []
        except (OSError, TypeError):
            return {'round': None}
        out = {'round': rnd.get('round') if rnd else None, 'on': None, 'peaks': {}, 'leads': 0, 'search': 0,
               'restarts': []}
        for ln in seg:
            if '[v2-' not in ln:
                continue
            m = R_RESTART.search(ln)
            if m:
                out['search'] = int(m.group(1))
                out['restarts'].append({'n': int(m.group(1)), 'home': bool(m.group(2)), 'minute': float(m.group(3))})
                out['peaks'] = {}                        # a new search: its own peaks
                continue
            m = R_PK_ON.search(ln)
            if m:
                out['on'] = float(m.group(1))
                continue
            m = R_PK_FOUND.search(ln)
            if m:
                out['peaks'][m.group(1)] = {'id': f'P{m.group(1)}', 'status': 'probing', 'found': float(m.group(3)),
                                            'best': float(m.group(3)), 'proj': float(m.group(3)), 'gens': 0, 'led': 0,
                                            't_found': float(m.group(4)), 'dist': m.group(5)}
                continue
            m = R_PK_GEN.search(ln)
            if m and m.group(1) in out['peaks']:
                p = out['peaks'][m.group(1)]
                p.update(gens=int(m.group(2)), best=float(m.group(3)), proj=float(m.group(5)))
                if p['status'] == 'probing' and p['gens'] >= 2:
                    p['status'] = 'ranked'
                continue
            m = R_PK_RET.search(ln)
            if m and m.group(1) in out['peaks']:
                out['peaks'][m.group(1)].update(status='retired', why=m.group(3)[:120])
                continue
            m = R_PK_LEAD.search(ln)
            if m and m.group(1) in out['peaks']:
                p = out['peaks'][m.group(1)]
                p['led'] += 1
                p['best'] = max(p['best'], float(m.group(3)))
                p['status'] = 'leads' if p['status'] != 'retired' else p['status']
                out['leads'] += 1
        out['peaks'] = sorted(out['peaks'].values(), key=lambda p: -p['best'])
        return out
    return CACHE.get('peaks_live', 20, q)


def _act_text(e):
    a, cy, b = e.get('act'), e.get('cycle') or '', e.get('bundle') or ''
    if a == 'settings':
        return f'Autonomy switched {"on" if e.get("enabled") else "off"} by {e.get("by")}', 'info'
    if a == 'approve':
        return f'Approved {cy} for a full-fleet trial · {_env_text((e.get("change") or {}).get("env")) or "code"}', 'good'
    if a == 'repromote':
        return f'Rebuilt bundle {b} ({_short(e.get("why"), 90)})', 'info'
    if a == 'arm-load':
        return f'Armed the loader of {b} for round {_hm(e.get("target"))} (attempt {e.get("attempt")})', 'info'
    if a == 'arm-undo':
        return f'Armed the rollback of {b} for round {_hm(e.get("target"))}' + (' — at once' if e.get('now') else ''), 'bad'
    if a == 'give-up':
        return f'Gave up loading {b}: {_short(e.get("why"), 120)}', 'bad'
    if a == 'build-session':
        return f'Builder started on {cy} (attempt {e.get("attempt")})', 'info'
    if a == 'build-test':
        return f'Build of {cy} committed ({str(e.get("commit"))[:7]}): full suite running on C', 'info'
    if a == 'build-registered':
        return f'Build of {cy} passed {e.get("tests")} tests: C smoke run next', 'good'
    if a == 'load-now':
        return f'Loaded {b} at once, mid-round ({e.get("by")}: {_short(e.get("ref"), 80)})', 'good'
    if a == 'end-trial':
        return f'Trial {cy} ended early by {e.get("by")}: {_short(e.get("ref"), 100)}', 'warn'
    if a == 'build-revise':
        return f'Build of {cy} revised: {_short(e.get("why"), 120)}', 'info'
    if a == 'build-failed':
        return f'Build of {cy} failed: {_short(e.get("why"), 140)}', 'bad'
    if a in ('error', 'build-error'):
        return f'Error on {cy}: {_short(e.get("why"), 140)}', 'warn'
    if a == 'STOP':
        return f'STOP set: {_short(e.get("why"), 120)}', 'warn'
    if a == 'resume':
        return 'STOP removed', 'info'
    return None, None


def actions(n=10):
    out = []
    for e in AU.journal_tail(60):
        text, tone = _act_text(e)
        if text:
            out.append({'ts': e.get('ts'), 'text': text, 'tone': tone})
    for p in (G.policy_dir() / 'bundles').glob('PB_*/arms.json'):
        for a in _json(p, []) or []:
            if AU.alive(a):
                continue
            oc = AU.outcome(a)
            try:
                ts = os.path.getmtime(a['log'])
            except (OSError, KeyError):
                continue
            what = 'loaded' if a.get('kind') == 'load' else 'rolled back'
            if oc.get('done'):
                out.append({'ts': ts, 'text': f'{p.parent.name} {what} after round {_hm(a.get("target"))}',
                            'tone': 'good' if a.get('kind') == 'load' else 'bad'})
            else:
                why = '; '.join(oc.get('guards') or []) or oc.get('abort') or f'exit {oc.get("exit")}'
                out.append({'ts': ts, 'text': f'{p.parent.name} not {what} for round {_hm(a.get("target"))}: '
                                              f'{_short(why, 120)}', 'tone': 'warn'})
    out.sort(key=lambda x: -(x.get('ts') or 0))
    return out[:n]


def _verdict(why):
    w = str(why or '')
    if 'ENDED EARLY' in w:
        return 'Ended early', 'warn'
    for pre, label, tone in (('observed: KEEP', 'Not rejected', 'good'), ('observed: ROLLBACK', 'Rolled back', 'bad'),
                             ('observed: INTERRUPTED', 'Interrupted', 'warn'), ('review: REJECT', 'Rejected', 'bad'),
                             ('review: MORE_EVIDENCE', 'More evidence', 'warn'), ('BUILD:', 'Not buildable', 'bad'),
                             ('DEFECT:', 'Tool defect', 'warn'), ('not approved', 'Not approved', 'warn'),
                             ('C comparison failed', 'C run failed', 'bad')):
        if w.startswith(pre):
            return label, tone
    return 'Closed', 'info'


def closed(open_ids=(), n=6):
    """The last closures, newest first: one per cycle, none of a cycle that was re-opened since."""
    out, seen = [], set(open_ids)
    for r in G.ledger(n=60, ideas_only=False)[::-1]:
        if r.get('cycle') in seen:
            continue
        seen.add(r.get('cycle'))
        if len(out) >= n:
            break
        label, tone = _verdict(r.get('why'))
        out.append({'cycle': r.get('cycle'), 'at': r.get('at'), 'label': label, 'tone': tone,
                    'what': _change_text({'policy_change': r.get('change')}) or _short(r.get('opportunity'), 100),
                    'why': _short(r.get('why'), 220)})
    return out


# ---- the view --------------------------------------------------------------------------------------------------------
def alerts(h, trial, pipe, acts):
    out = []
    if h['state'] in ('stopped', 'error', 'stale'):
        out.append({'level': 'critical', 'text': f'The agent is {h["label"].lower()}: {h["detail"]}.'})
    if h['autonomy'] == 'STOP':
        out.append({'level': 'warning', 'text': 'STOP is set: the agent takes no action (cli resume to lift it).'})
    for e in h.get('tick_errors')[:2]:
        out.append({'level': 'warning', 'text': f'Last tick: {e}'})
    if trial and trial.get('stage') in ('rolling back',):
        out.append({'level': 'warning', 'text': f'{trial["bundle"]}: {trial["text"]}'})
    for c in pipe:
        if c['tone'] in ('blocked', 'attention'):
            out.append({'level': 'warning', 'text': f'{c["id"]}: {c["text"]}'})
    open_ids = {c['id'] for c in pipe}
    for a in acts:
        stale = any(f' {cid} ' in f' {a["text"]} ' for cid in open_ids) and a['text'].startswith('Build of')
        if a['tone'] == 'bad' and (time.time() - (a.get('ts') or 0)) < 6 * 3600 and not stale \
                and 'rollback' not in a['text'].lower():
            out.append({'level': 'warning', 'text': a['text']})
    return out[:6]


def view():
    now = time.time()
    au = AU.view()
    cyc = _cycles()
    trial = None
    for cid, _ent, vals, _ints in cyc:
        if not vals.get('_error') and AU.live_trial(vals):
            trial = trial_view(cid, vals, now)
            break
    if trial and not (au.get('acts') or {}).get('arm') and trial.get('stage') in ('arming', 'armed', 'approved'):
        trial.update(stage='held', tone='waiting', text='Held: loading is switched off (Boris 2026-12-03, until the trial '
                                                        'protocol is in place). Nothing loads while it is off.')
        trial['steps'] = dict(trial['steps'], Armed='todo')
    ctx = {'now': now, 'replays': _replays(), 'builds': _builds(), 'autonomy_on': au.get('enabled'),
           'trial_cycle': trial and trial['cycle']}
    pipe = pipeline(cyc, ctx)
    for c in pipe:                                    # the trial's own row says what the trial card says
        if trial and c['id'] == trial['cycle']:
            c.update(text=trial['text'], tone=trial.get('tone') if trial.get('tone') != 'bad' else 'blocked')
    acts = actions()
    h = health(now, au)
    res = results(trial and trial.get('live_since'))
    return {'now': now, 'health': h, 'alerts': alerts(h, trial, pipe, acts), 'trial': trial, 'pipeline': pipe,
            'peaks': peaks_live(),
            'stages': STAGES, 'results': res, 'actions': acts, 'budget': budget(now),
            'closed': closed([c[0] for c in cyc if not c[2].get('closed')]),
            'acts_on': au.get('acts')}


_STATE_LK = threading.Lock()


def state():
    with _STATE_LK:                                  # one SQLite connection under the graph: one reader at a time
        return view()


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
