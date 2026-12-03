"""THE POLICY AGENT'S DASHBOARD (Boris 2026-12-02 "can you build dashboard (showing running with gui mode) for this
agent?"; 2026-12-03 "only display what is essential and make it more smart and clean").

  /mnt/work/venv_graph/bin/python -m sa_auto.policy.dashboard [--port 8765] [--host 127.0.0.1]

Serves dashboard.html at / and ONE essential view as JSON at /api/state, every state already put into words here:
  health    is the agent running (the timer, the last tick, its errors), autonomy on / off / STOP
  alerts    only what needs a look: a stopped or failing agent, a blocked step, a rollback, a failed build
  trial     THE live trial: armed / live / where its rounds stand (the next one, running, waiting for scores) /
            observed n of N / rolling back; its baseline and its frozen rejection conditions as they read now
  peaks     the live round's peak portfolio: peaks proposed, how each climbs, which led, the champion and whether it
            came from a peak -- or why there is none; the earlier rounds' peak results
  pipeline  every open cycle in one line: its stage (Diagnose, Propose, Test, Review, Trial) and what happens now
  results   our published margin against the best competing miner, the last rounds and their summary
(Boris 2026-12-03 "remove other unnecessary sections": no agent card -- cost, sessions, acts --, no action log, no
closed ideas; a bad act of the last hours still reaches the alerts.)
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
N_TRIAL = 6                      # only when neither the frozen record nor the bundle says
ROUND_S = 72 * 60                # rounds every 72 minutes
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


def _round_t(rid):
    """'2026-12-03T08:42' (or a longer round id) -> the round's start, epoch seconds."""
    return datetime.strptime(str(rid)[:16], '%Y-%m-%dT%H:%M').replace(tzinfo=timezone.utc).timestamp()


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


# ---- C runs, builds -------------------------------------------------------------------------------------------------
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


def c_holds():
    """What holds C in the governor now (read-only: the store's database opened mode=ro; cached 20 s):
    [{'exp_id', 'since', 'hours'}]."""
    def q():
        import sqlite3
        try:
            db = sqlite3.connect(f'file:{C.DB_PATH}?mode=ro', uri=True, timeout=5.0)
            try:
                rows = db.execute("SELECT exp_id, amounts, created FROM reservations WHERE state='HELD' AND pool='C'"
                                  ).fetchall()
            finally:
                db.close()
        except sqlite3.Error:
            return []
        out = []
        for exp_id, amounts, created in rows:
            try:
                hours = float((json.loads(amounts or '{}') or {}).get('hours') or 0.0)
            except (ValueError, TypeError):
                hours = 0.0
            out.append({'exp_id': exp_id, 'since': created, 'hours': hours})
        return out
    return CACHE.get('c_holds', 20, q)


def _holds_text(holds, now):
    if not holds:
        return ''
    h = holds[0]
    over = h['since'] and h['hours'] and now - float(h['since']) > h['hours'] * 3600
    return (f'{h["exp_id"]} holds C since {_hm(h["since"])} ({h["hours"]:.2f} h'
            + (', past its hours' if over else '') + ')' + (f' +{len(holds) - 1} more' if len(holds) > 1 else ''))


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
def _name_of(p):
    """A change's short name: a code change's upper-case title ('THE PEAK PORTFOLIO (...' -> 'Peak portfolio'), else its
    settings' common stem ('SUPPLY_RESTART_* settings')."""
    ch = (p or {}).get('policy_change') or {}
    m = re.match(r'\s*([A-Z0-9][A-Z0-9 /&+-]{2,}?)\s*(?=[:(.,]|$)', str(ch.get('code') or ''))
    if m:
        t = re.sub(r'^THE ', '', m.group(1).strip())
        return t[:1] + t[1:].lower()
    keys = [_strip(k) for k in (ch.get('env') or {})]
    if keys:
        stem = os.path.commonprefix(keys).rstrip('_')
        return f'{stem}_* settings' if len(keys) > 1 and stem else keys[0]
    return 'Policy change'


def _switches(p, plan=None):
    env = ((p or {}).get('policy_change') or {}).get('env') or ((plan or {}).get('candidate') or {}).get('env_change') or {}
    return [f'{_strip(k)}={v}' for k, v in env.items()]


def trial_rounds(loaded, scored, n_trial, now):
    """The trial's N round slots and a one-line headline, from the judge's scored rows and the miner log. A trial round
    is one that STARTED after the restart (the judge's rule, promote.observe); the round the load landed in is not one."""
    t0 = float(loaded.get('restart_ts') or loaded.get('ts'))
    lv = live_log()
    last = {}
    for r in lv['rounds']:                            # a re-joined round is logged twice: its LAST entry counts
        last[r['round']] = r
    by = {str(r['round'])[:16]: r for r in scored}
    ids = sorted(set(by) | {k for k in last if _round_t(k) >= t0})[:n_trial]
    cur = lv['round']
    slots, running = [], None
    for k in ids:
        r, lg = by.get(k), last.get(k) or {}
        if r:
            slots.append({'round': k, 'state': {'win': 'won', 'tie': 'tie'}.get(r.get('outcome'), 'lost'),
                          'margin': r.get('margin'), 'rank': r.get('rank')})
        elif lg.get('ended'):
            slots.append({'round': k, 'state': 'scoring'})
        elif lv['sits_out'] and cur and cur['round'] == k:
            slots.append({'round': k, 'state': 'sat out'})
        else:
            running = len(slots) + 1
            slots.append({'round': k, 'state': 'running', 'minute': max(0.0, (now - _round_t(k)) / 60.0)})
    base = (_round_t(ids[-1]) if ids else (_round_t(cur['round']) if cur else now)) + ROUND_S
    while len(slots) < n_trial:                       # the rounds still to come, at the 72-minute cadence
        t = base + ROUND_S * (len(slots) - len(ids))
        slots.append({'round': time.strftime('%Y-%m-%dT%H:%M', time.gmtime(t)), 'state': 'next' if len(slots) == len(ids)
                      else 'todo', 'starts': t})
    n_scored = sum(1 for s in slots if s['state'] in ('won', 'lost', 'tie'))
    waiting = sum(1 for s in slots if s['state'] == 'scoring')
    nxt = next((s for s in slots if s['state'] == 'next'), None)
    if running:
        head = f'Round {running} of {n_trial} running · minute {slots[running - 1]["minute"]:.0f}'
    elif n_scored == n_trial:
        head = f'All {n_trial} rounds scored · the verdict is due'
    elif waiting and not nxt:
        head = f'{n_scored} of {n_trial} scored · waiting for the platform\'s scores'
    elif nxt:
        mins = (nxt['starts'] - now) / 60.0
        head = f'Round {len(ids) + 1} of {n_trial} starts at {_hm(nxt["starts"])}' + (f' · in {mins:.0f} min' if mins > 0 else '')
    else:
        head = f'{n_scored} of {n_trial} scored'
    if n_scored and not running and nxt:
        head = f'{n_scored} of {n_trial} scored · ' + head[0].lower() + head[1:]
    note = None
    tgt = loaded.get('target_round')
    if not ids and tgt and _round_t(tgt) < t0:
        note = f'{_hm(tgt)} does not count: the trial was loaded at its minute {(t0 - _round_t(tgt)) / 60.0:.1f}'
    return slots, head, note


def _goals(d, ev, obs, n_trial):
    """What the trial must do to be kept -- its frozen rejection conditions turned around, each with its reading now:
    state pass | fail | open (and, open, whether it leans ahead or behind)."""
    rec = _json(d / 'protocol.json', {}) or {}
    params = {c.get('id'): c.get('params') or {} for c in rec.get('reject_if') or []}
    base = ((rec.get('baseline') or {}).get('mean_margin'))
    tm = (obs.get('trial_stats') or {}).get('mean_margin')
    out = []
    for c in ev.get('conditions') or []:
        k, holds, det = c.get('kind'), c.get('holds'), str(c.get('detail') or '')
        g = {'id': c.get('id'), 'state': 'fail' if holds is True else 'pass' if holds is False else 'open',
             'text': c.get('text'), 'detail': det}
        if k == 'mean_margin_not_above_baseline' and base is not None:
            g.update(kind='margin', label='Mean margin', now=tm, need=f'must beat {base:+.3f}, the {n_trial} rounds before'.replace('-', '−'))
            if g['state'] == 'open' and tm is not None:
                g['lean'] = 'ahead' if tm > base else 'behind'
        elif k == 'peaks_lead_rounds_below':
            m = re.search(r'(\d+) round', det)
            g.update(kind='count', label='Peak leads', have=int(m.group(1)) if m else 0,
                     k=int((params.get(c.get('id')) or {}).get('k') or 0),
                     need=f'a peak must take the round\'s lead in {int((params.get(c.get("id")) or {}).get("k") or 0)} '
                          f'of the {n_trial} rounds')
        else:
            g.update(kind='text', label=f'Rejected if ({c.get("id")})')
        out.append(g)
    return out


STATUS = {'observing': ('Observing', 'working'), 'armed': ('Armed', 'working'), 'arming': ('Arming', 'waiting'),
          'approved': ('Approved', 'working'), 'held': ('Held', 'waiting'), 'rolling back': ('Rolling back', 'blocked'),
          'rolled back': ('Rolled back', 'blocked')}


def trial_view(cid, vals, now):
    pr, obs, p = vals.get('promotion') or {}, vals.get('observation') or {}, vals.get('proposal') or {}
    n_trial = int(((obs.get('protocol') or {}).get('rounds')) or pr.get('n_trial') or N_TRIAL)   # the frozen record's
    out = {'cycle': cid, 'bundle': pr.get('bundle_id'), 'name': _name_of(p),
           'switches': _switches(p, vals.get('c_plan')), 'role': p.get('role'), 'n_trial': n_trial, 'done': 0,
           'tone': 'working', 'slots': [], 'goals': [], 'note': None}
    if not pr:
        out.update(stage='approved', text='Approved: the bundle is being written')
        return out
    d = Path(pr['dir'])
    loaded = _json(d / 'loaded.json') if (d / 'loaded.json').exists() else None
    undone = (d / 'undone.json').exists()
    rb = _json(d / 'rollback.json') if (d / 'rollback.json').exists() else None
    arms = AU.arms(d)
    loads, undos = [a for a in arms if a.get('kind') == 'load'], [a for a in arms if a.get('kind') == 'undo']
    n = len(obs.get('trial') or [])
    ev = (obs.get('protocol') or {}).get('evaluation') or {}
    out.update(done=n, goals=_goals(d, ev, obs, n_trial), confounded=len(obs.get('confounded') or []))
    if loaded:
        out['live_since'] = loaded.get('restart_ts') or loaded.get('ts')
        out['slots'], head, out['note'] = trial_rounds(loaded, obs.get('trial') or [], n_trial, now)
    if undone:
        out.update(stage='rolled back', tone='bad',
                   text=f'Rolled back: {_short((rb or {}).get("why") or obs.get("why"), 200)}')
    elif rb:
        last = undos[-1] if undos else None
        how = ''
        if last and AU.alive(last):
            how = (f' Undo armed for round {_hm(last.get("target"))}, '
                   + ('at once.' if last.get('now') else 'right after its submission.'))
        out.update(stage='rolling back', tone='bad', text=f'Rolling back: {_short(rb.get("why"), 200)}.{how}')
    elif loaded:
        out.update(stage='observing', text=head)
    else:
        last = loads[-1] if loads else None
        if last and AU.alive(last):
            out.update(stage='armed', text=f'Loads right after round {_hm(last.get("target"))}\'s submission; then '
                                           f'{n_trial} rounds decide')
        elif last:
            oc = AU.outcome(last)
            why = '; '.join(oc.get('guards') or []) or oc.get('abort') or 'ended'
            out.update(stage='arming', tone='waiting',
                       text=f'The load for round {_hm(last.get("target"))} did not happen ({_short(why, 140)}); '
                            'it is re-armed for the next round')
        else:
            out.update(stage='arming', text='The loader is armed on the next tick')
    if obs.get('final'):
        out['stage'] = 'kept' if obs.get('verdict') == 'KEEP' else out['stage']
    lab, tone = STATUS.get(out['stage'], ('Kept', 'good') if out['stage'] == 'kept' else (out['stage'].title(), 'working'))
    out['status'] = {'label': lab, 'tone': tone}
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
                held = _holds_text(ctx.get('c_holds') or [], now)
                return stage, (f'Committed {str(b.get("commit") or "")[:7]}; the test suites wait for C'
                               + (f': {held}' if held else ' (the governor\'s reservation)')), 'waiting'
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
            return stage, f'C {what} queued: ' + (_holds_text(ctx.get('c_holds') or [], now) or 'C is busy'), 'waiting'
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
        ours = pub.get('ours') or {}
        me = ours.get('apollo') or {}
        # our team's place: the better of our hotkeys (a tie on score goes to the earlier post -- often Miracle's)
        who, top = min(((k, v) for k, v in ours.items() if (v or {}).get('rank')), key=lambda kv: kv[1]['rank'],
                       default=('apollo', me))
        t = CP.t_of(c['round_id'])
        rs.append({'round': c['round_id'], 't': t, 'margin': pub['margin'], 'outcome': pub.get('outcome'),
                   'rank': top.get('rank'), 'rank_who': who, 'n': pub.get('n_miners'), 'ours': me.get('score'),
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
# Its record is the round's peaks.jsonl (supply/peaks.py: on / founded / gen / retired / led / search_summary / summary,
# each with its ts) in the trial-store directory <MINOS_V2_SMAC_DIR>/<round key>/; the posts and the final config come
# from the miner log. A peak child is told to the trial store as an ordinary row, so "the final came from a peak" is
# read from the peaks' own LEADS records (the hashes that became the round's best).
R_RESTART = re.compile(r'\[v2-restart\] search #(\d+) (\(THE WAY HOME\) )?starts at round minute ([\d.]+)')
R_EPOST = re.compile(r'\[early-submit\] #(\d+) (accepted|replaced) at minute ([\d.]+) .*?champion (\w+), local ([\d.]+)')
R_EEND = re.compile(r'\[early-submit\] round end: the final config \(champion (\w+), local ([\d.]+)\)')
R_SUBMIT_FINAL = re.compile(r'\[submit\] round (\S+) final: .*\((#\d+ of \d+) accepted, \d+ refused; (\w+)\)')
R_LOGTS = re.compile(r'(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d\d:\d\d):')
MINER_START = 'Starting Minos Miner'
SMAC3_DIR = '/mnt/work/minos/smac3'
PK_COLORS = 2                    # peaks named in colour (blue, aqua); amber is 'peaks' as a group: 3 hues, all pairs valid
PK_ROWS = 10                     # peaks listed in the table
PK_RECENT = 8                    # earlier rounds with a peak record


def round_key(rid):
    """'2026-12-03T08:42' -> 'round_d600f27b0c230325' (the miner's key: sha256 of the round's ISO start)."""
    import hashlib
    return 'round_' + hashlib.sha256(f'{str(rid)[:16]}:00+00:00'.encode()).hexdigest()[:16]


def live_log():
    """ONE read of the miner log's tail (cached 20 s): its rounds, the round in progress, that round's lines from its
    LAST `Round ID` line (a miner that re-joins a round logs it again), the miner's starts inside it, whether the miner
    sits that round out (it started inside the round and has not solved since), and every round's posts and final."""
    def q():
        from . import livelog as LLG
        try:
            lines = LLG.tail_lines()
        except OSError:
            return {'rounds': [], 'round': None, 'seg': [], 'starts': [], 'sits_out': False, 'subs': {}}
        rs = LLG.rounds(lines)
        cur = rs[-1] if rs else None
        i0, rid, subs = None, None, {}
        for i, ln in enumerate(lines):
            if 'Round ID:' in ln:
                m = LLG.R_ROUND.search(ln)
                if m:
                    i0, rid = i, m.group(2)
                    subs.setdefault(rid, {'posts': [], 'end': None, 'final': None})
                continue
            if rid is None or 'submit]' not in ln:
                continue
            m = R_EPOST.search(ln)
            if m:
                subs[rid]['posts'].append({'n': int(m.group(1)), 'minute': float(m.group(3)), 'hash': m.group(4),
                                           'score': float(m.group(5))})
                continue
            m = R_EEND.search(ln)
            if m:
                subs[rid]['end'] = {'hash': m.group(1), 'score': float(m.group(2))}
                continue
            m = R_SUBMIT_FINAL.search(ln)
            if m:
                subs[rid]['final'] = {'which': m.group(2), 'how': m.group(3)}
        seg = lines[i0 + 1:] if i0 is not None else []
        starts, solved = [], False
        sv = _solver_blank()
        for ln in seg:
            if MINER_START in ln:
                m = R_LOGTS.match(ln)
                if m:
                    starts.append(LLG.ts_of(m.group(1)))
                solved = False
                sv = _solver_blank()                  # a restarted miner: the old process's search is gone
            elif '[solve]' in ln or '[early-submit]' in ln:
                solved = True
                _solver_line(sv, ln, LLG.ts_of)
        return {'rounds': rs, 'round': cur, 'seg': seg, 'starts': starts, 'sits_out': bool(starts) and not solved,
                'subs': subs, 'solver': sv}
    return CACHE.get('live_log', 10, q)


# ---- the search solver, live: its 30-second heartbeat ([v2-supply] t=...), its champion, its end ---------------------
R_SUP = re.compile(r'\[v2-supply\] t=([\d.]+)m launched ([\d.]+)/s last min \((\d+) results\); in flight (\d+)/(\d+);'
                   r'(?: queues ([^;]*);)? mix ([^;]*);')
R_CHAMP = re.compile(r'champion (?:([0-9a-f]{6,})\.\. )?(\d{2,3}\.\d+)\)?')
R_V2FINAL = re.compile(r'\[v2\] final ([\d.]+) after (\d+) epoch\(s\), (\d+) REAL of (\d+) evals')


def _solver_blank():
    return {'sup': None, 'champ': None, 'trail': [], 'final': None, 't_first': None, 't_last': None}


def _solver_line(sv, ln, ts_of):
    """One solve line into the solver's state: the heartbeat, a champion score (branch lines carry it, early posts
    too), the round's final line."""
    m0 = R_LOGTS.match(ln)
    if not m0:
        return
    if sv['t_first'] is None:
        sv['t_first'] = ts_of(m0.group(1))
    if '[v2-supply] t=' in ln:
        m = R_SUP.search(ln)
        if m:
            mix = {}
            parts = (m.group(7) or '').split()
            for a, b in zip(parts[::2], parts[1::2]):
                try:
                    mix[a] = float(b)
                except ValueError:
                    pass
            ts = ts_of(m0.group(1))
            qs = {}
            qp = (m.group(6) or '').split()
            for a, b in zip(qp[::2], qp[1::2]):
                try:
                    qs[a] = int(b)
                except ValueError:
                    pass
            sv['sup'] = {'ts': ts, 't_min': float(m.group(1)), 'rate': float(m.group(2)), 'results': int(m.group(3)),
                         'inflight': int(m.group(4)), 'lanes': int(m.group(5)), 'mix': mix, 'queues': qs}
            sv['hist'] = (sv.get('hist') or [])[-200:] + [[ts, round(mix.get('peaks', 0.0), 3), float(m.group(2))]]
            sv['t_last'] = ts
        return
    if 'champion' in ln and ('[v2-br]' in ln or '[early-submit] #' in ln):
        m = R_EPOST.search(ln) if '[early-submit] #' in ln else R_CHAMP.search(ln)
        if m:
            h, sc = (m.group(4), float(m.group(5))) if '[early-submit] #' in ln else (m.group(1), float(m.group(2)))
            if sv['champ'] is None or sc > sv['champ']['score'] + 1e-9:
                ts = ts_of(m0.group(1))
                sv['champ'] = {'hash': h or (sv['champ'] or {}).get('hash'), 'score': sc, 'ts': ts}
                sv['trail'].append([ts, round(sc, 4), h])
            elif h and sv['trail'] and not sv['trail'][-1][2] and abs(sc - sv['champ']['score']) < 1e-9:
                sv['trail'][-1][2] = h                # a step-done line told the score; a founded line names it
                sv['champ']['hash'] = h
        return
    if '[v2] final' in ln:
        m = R_V2FINAL.search(ln)
        if m:
            sv['final'] = {'score': float(m.group(1)), 'ts': ts_of(m0.group(1)), 'evals': int(m.group(4)),
                           'real': int(m.group(3))}


def solver_view(now):
    """The live search solver in words and numbers: searching / done / idle / waiting, the round minute, launches per
    second, results, lanes in flight, the producers' mix, the champion and its climb this round."""
    lv = live_log()
    rnd, sv = lv['round'], lv.get('solver') or _solver_blank()
    out = {'round': rnd.get('round') if rnd else None, 'state': 'waiting', 'next_round': None}
    if rnd:
        t_round = _round_t(rnd['round'])
        out.update(minute=round((now - t_round) / 60.0, 1), next_round=t_round + ROUND_S)
        # who made each step of the round's best: a peak (its LEADS record holds that config) or the main search
        ev = _pk_events(Path(CACHE.get('live_env', 60, _live_env).get('MINOS_V2_SMAC_DIR') or SMAC3_DIR)
                        / round_key(rnd['round']) / 'peaks.jsonl',
                        max(lv['starts'][-1] if lv['starts'] else 0.0, float(rnd.get('seen') or 0.0) - 5.0)) or []
        leads = [e for e in ev if e.get('event') == 'led' and e.get('ts')]
        by_hash = {str(e.get('hash'))[:8]: f'P{e.get("peak")}' for e in leads if e.get('hash')}
        steps = [(ts, v, by_hash.get(str(h or '')[:8]), False) for ts, v, h in sv['trail']]
        named = {str(h)[:8] for _ts, _v, h in sv['trail'] if h}
        # the log prints the best to 3 decimals: a peak's lead (4 decimals, its own time) the log could not tell apart
        # is a step of its own when it reaches the round's best within that rounding
        steps += [(float(e['ts']), round(float(e['score']), 4), f'P{e.get("peak")}', True) for e in leads
                  if str(e.get('hash'))[:8] not in named]
        trail, best = [], None
        for ts, v, who, inserted in sorted(steps, key=lambda x: x[0]):
            if best is None or v > best + 1e-9 or (inserted and v >= best - 5e-4):
                trail.append([round((ts - t_round) / 60.0, 2), v, who])
                best = v if best is None else max(best, v)
        out['trail'] = trail
        out['steps'] = {'main': sum(1 for x in out['trail'] if not x[2]), 'peaks': sum(1 for x in out['trail'] if x[2])}
        # the main search's restarts, and the newest search's own best when it is not the first (from the portfolio's
        # record of the search best)
        rs_ = []
        for ln in lv['seg']:
            if MINER_START in ln:
                rs_ = []
            elif '[v2-restart] search #' in ln:
                m = R_RESTART.search(ln)
                if m:
                    rs_.append({'n': int(m.group(1)), 'minute': float(m.group(3)), 'home': bool(m.group(2))})
        out['restarts'] = rs_
        cur_s = max([int(e.get('search') or 0) for e in ev] + [0])
        if cur_s:
            pts, best = [], None
            for e in ev:
                if int(e.get('search') or 0) == cur_s and e.get('leader') is not None and e.get('ts'):
                    if best is None or e['leader'] > best + 1e-9:
                        best = e['leader']
                        pts.append([round((e['ts'] - t_round) / 60.0, 2), round(best, 4)])
            out['search_line'] = {'n': cur_s, 'pts': pts}
    sup = sv.get('sup')
    if sup:
        out['sup'] = dict(sup, age_s=round(now - sup['ts'], 1))
    if rnd and sv.get('hist'):
        out['hist'] = [[round((ts - _round_t(rnd['round'])) / 60.0, 2), pk, r] for ts, pk, r in sv['hist']]
    if sv.get('champ'):
        out['champion'] = {'hash': sv['champ']['hash'], 'score': sv['champ']['score']}
    if lv['sits_out']:
        out.update(state='idle', why=f'restarted at {_hm(lv["starts"][-1])}; it searches again from the next round')
    elif sv.get('final') and (not sup or sv['final']['ts'] >= sup['ts']):
        out.update(state='done', final=sv['final'])
    elif sup and now - sup['ts'] <= 120:
        out['state'] = 'searching'
    elif sup:
        out.update(state='quiet', why=f'no heartbeat for {(now - sup["ts"]) / 60:.0f} min')
    elif sv.get('t_first'):
        out['state'] = 'starting'
    return out


def _live_env():
    from . import livelog as LLG
    return LLG.env_values(['MINOS_V2_SUPPLY_PEAKS', 'MINOS_V2_SMAC_DIR']) or {}


_PKF = {}


def _pk_events(path, t_from=0.0):
    """The records of one round's peaks.jsonl (re-read only when the file grew), from t_from on."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    hit = _PKF.get(path)
    if not hit or hit[0] != size:
        ev = []
        try:
            with open(path) as f:
                for ln in f:
                    try:
                        ev.append(json.loads(ln))
                    except ValueError:
                        pass                     # a line still being written
        except OSError:
            return None
        hit = _PKF[path] = (size, ev)
    return [e for e in hit[1] if float(e.get('ts') or 0) >= t_from]


def _final_of(sub):
    """(hash, score, how) of the config in effect for a round: the round end's new post, else the last early post."""
    if not sub:
        return None
    if sub.get('end'):
        return dict(sub['end'], post=None)
    if sub.get('posts'):
        p = sub['posts'][-1]
        return {'hash': p['hash'], 'score': p['score'], 'post': p['n'], 'minute': p['minute']}
    return None


def peak_round(ev, t_round, now=None):
    """One round's peak portfolio from its records: every peak with its trajectory in ROUND minutes, the search's best,
    the counts, and three stable colour slots -- for the peaks that took the round's lead, then the highest ones that
    were climbed (one generation or more); a peak keeps its slot while it stays among those three."""
    rm = lambda ts: round((float(ts) - t_round) / 60.0, 2)  # noqa: E731
    peaks, leader, ons, slot, cfg = {}, [], [], {}, {}
    summary, closed_searches = None, set()

    def recolor():
        elig = [p for p in peaks.values() if p['gens'] or p['led']]
        top = sorted(elig, key=lambda p: (not p['led'], -p['best']))[:PK_COLORS]
        ids = {p['n'] for p in top}
        for n in [n for n in slot if n not in ids]:
            del slot[n]
        for p in top:
            if p['n'] not in slot:
                slot[p['n']] = min(set(range(1, PK_COLORS + 1)) - set(slot.values()))

    for e in ev:
        k, s, ts = e.get('event'), int(e.get('search') or 0), e.get('ts')
        n = e.get('peak')
        if k == 'on':
            ons.append({'search': s, 'minute': rm(ts)})
            cfg = e.get('cfg') or cfg
        elif k == 'founded':
            peaks[n] = {'n': n, 'id': f'P{n}', 'search': s, 'code': 'probing', 't_found': rm(ts), 'found': e['score'],
                        'best': e['score'], 'proj': e['score'], 'gens': 0, 'scored': 0, 'led': 0,
                        'd_leader': e.get('d_leader'), 'why': None, 'hash': e.get('hash'),
                        'pts': [[rm(ts), e['score']]], 'leads': [], 'lead_hashes': [], 'cfg': e.get('cfg')}
            if e.get('leader') is not None:
                leader.append([rm(ts), e['leader'], s])
            recolor()
        elif k == 'gen' and n in peaks:
            p = peaks[n]
            p['gens'] += 1
            p['scored'] += int(e.get('back') or 0)
            p['proj'] = e.get('proj', p['proj'])
            if e.get('best') is not None and e['best'] > p['best']:
                p['best'] = e['best']
            p['pts'].append([rm(ts), p['best']])
            if p['code'] == 'probing' and p['gens'] >= int(cfg.get('probe_gens') or 2):
                p['code'] = 'ranked'
            if e.get('leader') is not None:
                leader.append([rm(ts), e['leader'], s])
            recolor()
        elif k == 'retired' and n in peaks:
            peaks[n].update(code='retired', why=e.get('why'), t_end=rm(ts))
        elif k == 'led' and n in peaks:
            p = peaks[n]
            p['led'] += 1
            p['leads'].append([rm(ts), e['score']])
            p['lead_hashes'].append(e.get('hash'))
            p['best'] = max(p['best'], e['score'])
            p['pts'].append([rm(ts), p['best']])
            leader.append([rm(ts), e['score'], s])
            recolor()
        elif k == 'search_summary':
            closed_searches.add(s)
        elif k == 'summary':
            summary = e.get('stats') or {}
    cur = max([p['search'] for p in peaks.values()] + [o['search'] for o in ons] + [0])
    lead_now = max((x[1] for x in leader if x[2] == cur), default=None)
    for p in peaks.values():
        if p['code'] == 'retired':
            p['status'] = 'retired'
        elif p['search'] < cur:
            p['status'] = 'closed'                   # its search ended: a restart began a new one
        elif summary is not None or p['search'] in closed_searches:
            p['status'] = 'open_end'                 # still open when the round ended
        elif lead_now is not None and p['best'] >= lead_now - 1e-6:
            p['status'] = 'leading'
        else:
            p['status'] = p['code']
        p['slot'] = slot.get(p['n'])
    lst = sorted(peaks.values(), key=lambda p: -p['best'])
    open_ = [p for p in lst if p['status'] in ('probing', 'ranked', 'leading')]
    counts = {'proposed': len(lst), 'open': len(open_), 'probing': sum(p['status'] == 'probing' for p in lst),
              'retired': sum(p['status'] == 'retired' for p in lst), 'gens': sum(p['gens'] for p in lst),
              'scored': sum(p['scored'] for p in lst), 'lead_steps': sum(p['led'] for p in lst),
              'peaks_led': sum(1 for p in lst if p['led'])}
    if summary:
        counts.update(gens=summary.get('gens', counts['gens']), scored=summary.get('results', counts['scored']))
    steps = []                                        # the search's best at each change (it only rises within a search)
    for x in leader:
        v = round(x[1], 4)
        if steps and steps[-1][2] == x[2] and steps[-1][1] == v:
            continue
        steps.append([x[0], v, x[2]])
    return {'peaks': lst, 'leader': steps, 'on': ons, 'search': cur, 'counts': counts, 'ended': summary is not None,
            'cfg': {k: cfg.get(k) for k in ('k', 'gen', 'probe_gens', 'd_min', 'band', 'share') if k in cfg}}


# ---- the peak landscape: every peak placed by how alike its config is to the others (the miner's own distance) ---------
LAND_MAX = 120                   # peaks placed on the landscape (the highest ones)
CFG_SCAN = 4 << 30               # bytes of a round's trials.jsonl read (from its end) for the champion's config: all of it, once (cached)
_META, _CFG = {}, {}


def _round_meta(store):
    """The round's bounds and log axes from its trial store's meta.json (re-read when it changes)."""
    p = Path(store) / 'meta.json'
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return None
    hit = _META.get(str(p))
    if hit and hit[0] == mt:
        return hit[1]
    m = _json(p, {}) or {}
    val = {'bounds': m.get('axis_bounds') or {}, 'log': set(m.get('log_axes') or [])}
    _META[str(p)] = (mt, val)
    return val


def _cfg_of(store, h):
    """A config's settings by its hash, from the round's trials.jsonl read backwards (the champion is recent)."""
    key = (str(store), h)
    if key in _CFG:
        return _CFG[key]
    want, found = f'"config_id": "{h}"'.encode(), None
    try:
        with open(Path(store) / 'trials.jsonl', 'rb') as f:
            f.seek(0, 2)
            pos, end, carry = f.tell(), f.tell(), b''
            while pos > 0 and end - pos < CFG_SCAN and found is None:
                start = max(0, pos - (4 << 20))
                f.seek(start)
                buf = f.read(pos - start) + carry
                i = buf.rfind(want)
                if i >= 0:
                    a, b = buf.rfind(b'\n', 0, i) + 1, buf.find(b'\n', i)
                    try:
                        found = (json.loads(buf[a:b if b >= 0 else None]).get('params')) or None
                    except ValueError:
                        found = None
                    break
                nl = buf.find(b'\n')
                carry = buf[:nl] if nl >= 0 else buf
                pos = start
    except OSError:
        return None
    _CFG[key] = found
    return found


def _cfg_dist(a, b, meta, cat_w=0.25):
    """The miner's peak distance (generators/polish.py _norm_dist): every bounded axis scaled to its range (log10 on a
    log axis), plus cat_w per differing setting -- a setting one side leaves at the engine default counts as equal."""
    s = 0.0
    for k, (lo, hi) in (meta['bounds'] or {}).items():
        try:
            x, y, lo, hi = float(a.get(k)), float(b.get(k)), float(lo), float(hi)
        except (TypeError, ValueError):
            continue
        if hi <= lo:
            continue
        if k in meta['log'] and min(x, y, lo) > 0:
            x, y, lo, hi = math.log10(x), math.log10(y), math.log10(lo), math.log10(hi)
        s += ((x - y) / (hi - lo)) ** 2
    for k in set(a) & set(b):
        if k in meta['bounds']:
            continue
        va, vb = a.get(k), b.get(k)
        if (isinstance(va, (str, bool)) or isinstance(vb, (str, bool))) and str(va) != str(vb):
            s += cat_w
    return math.sqrt(s)


def _mds1(d):
    """Classical MDS to one axis: positions whose gaps keep the distances as well as one line can."""
    n = len(d)
    if n < 2:
        return [0.0] * n
    sq = [[x * x for x in row] for row in d]
    rm = [sum(r) / n for r in sq]
    gm = sum(rm) / n
    b = [[-0.5 * (sq[i][j] - rm[i] - rm[j] + gm) for j in range(n)] for i in range(n)]
    v = [math.sin(1.0 + i) for i in range(n)]      # deterministic, not orthogonal to the leading eigenvector
    for _ in range(200):
        w = [sum(bi[j] * v[j] for j in range(n)) for bi in b]
        nrm = math.sqrt(sum(x * x for x in w)) or 1.0
        w = [x / nrm for x in w]
        done = max(abs(p - q) for p, q in zip(v, w)) < 1e-8
        v = w
        if done:
            break
    lam = sum(v[i] * sum(b[i][j] * v[j] for j in range(n)) for i in range(n))
    return [x * math.sqrt(max(lam, 0.0)) for x in v]


_LAND = {}


def landscape(store, peaks, champion):
    """x of every placed peak and of the champion's config (the reference, at 0), from the miner's distance on the
    round's bounds; cached until a peak is founded or the champion changes."""
    meta = _round_meta(store)
    placed = [p for p in sorted(peaks, key=lambda p: -p['best'])[:LAND_MAX] if p.get('cfg')]
    if not meta or not meta['bounds'] or not placed:
        return None
    ccfg = _cfg_of(store, champion['hash']) if champion and champion.get('hash') else None
    key = (str(store), tuple(p['n'] for p in placed), champion and champion.get('hash'), bool(ccfg))
    hit = _LAND.get(str(store))
    if hit and hit[0] == key:
        return hit[1]
    cfgs = [p['cfg'] for p in placed] + ([ccfg] if ccfg else [])
    d = [[_cfg_dist(a, b, meta) if i != j else 0.0 for j, b in enumerate(cfgs)] for i, a in enumerate(cfgs)]
    xs = _mds1(d)
    x0 = xs[-1] if ccfg else sum(xs) / len(xs)
    xs = [x - x0 for x in xs]
    first = min(range(len(placed)), key=lambda i: placed[i]['n'])
    if xs[first] < 0:                                 # the first proposed peak sits right of the champion, always
        xs = [-x for x in xs]
    out = {'x': {p['n']: round(xs[i], 4) for i, p in enumerate(placed)},
           'champion': ({'x': 0.0, 'hash': champion['hash'], 'score': champion['score']} if ccfg else None)}
    _LAND[str(store)] = (key, out)
    return out


def _origin(final, peaks):
    """The peak whose LEADS record is the final config's hash, else None (the rest of the search found it)."""
    if not final:
        return None
    for p in peaks:
        if final.get('hash') in p['lead_hashes']:
            return p['id']
    return None


def _slim(p):
    keep = ('id', 'search', 'status', 't_found', 'found', 'best', 'proj', 'gens', 'scored', 'led', 'd_leader', 'why', 't_end',
            'slot', 'x')
    out = {k: p.get(k) for k in keep}
    for k in ('found', 'best', 'proj'):
        out[k] = round(out[k], 4) if out.get(k) is not None else None
    pts = []
    for i, (a, b) in enumerate(p.get('pts') or []):
        b = round(b, 4)
        if pts and pts[-1][1] == b and i < len(p['pts']) - 1:
            continue
        pts.append([a, b])
    out['pts'] = pts
    return out


def peaks_view(now=None):
    """The live round's peaks: proposed, how each climbs, which leads, the champion and where it came from -- or why
    there are none (the switch is off, the miner sits the round out, the portfolio waits for the opening); and the
    earlier rounds' peak results."""
    def q():
        t = time.time() if now is None else now
        lv = live_log()
        env = CACHE.get('live_env', 60, _live_env)
        sdir = Path(env.get('MINOS_V2_SMAC_DIR') or SMAC3_DIR)
        rnd = lv['round']
        out = {'round': rnd.get('round') if rnd else None, 'switch': env.get('MINOS_V2_SUPPLY_PEAKS'),
               'state': 'none', 'recent': []}
        if rnd:
            t_round = _round_t(rnd['round'])
            # the running process's records only: it began at its last start inside the round, or before the round's
            # LAST `Round ID` line when it re-joined the round (that line is logged again on a re-entry)
            t_from = max(lv['starts'][-1] if lv['starts'] else 0.0, float(rnd.get('seen') or 0.0) - 5.0)
            out['minute'] = round((t - t_round) / 60.0, 1)
            out['next_round'] = t_round + ROUND_S
            ev = _pk_events(sdir / round_key(rnd['round']) / 'peaks.jsonl', t_from)
            seg = lv['seg']
            restarts = []
            for ln in seg:
                if MINER_START in ln:
                    restarts = []
                    continue
                m = R_RESTART.search(ln) if '[v2-restart]' in ln else None
                if m:
                    restarts.append({'n': int(m.group(1)), 'home': bool(m.group(2)), 'minute': float(m.group(3))})
            out['restarts'] = restarts
            sub = (lv['subs'] or {}).get(rnd['round']) or {}
            out['posts'] = sub.get('posts') or []
            if out['switch'] != '1':
                out['state'] = 'off'
            elif lv['sits_out']:
                out['state'] = 'sits_out'
                out['sits_out'] = {'restarted': lv['starts'][-1], 'next_round': t_round + ROUND_S}
            elif not ev:
                out['state'] = 'waiting'
                sup = (lv.get('solver') or {}).get('sup') or {}
                cold = (sup.get('queues') or {}).get('cold')
                if cold is not None and sup.get('rate'):
                    out['seed'] = {'left': cold, 'eta_s': round(cold / max(sup['rate'], 1.0) + 60.0 * (cold == 0)),
                                   'ts': sup.get('ts')}
            if ev:
                pr = peak_round(ev, t_round, t)
                fin = _final_of(sub)
                store = sdir / round_key(rnd['round'])
                try:
                    land = landscape(store, pr['peaks'], fin)
                except Exception:  # noqa: BLE001 -- the landscape costs itself, never the panel
                    land = None
                for pk_ in pr['peaks']:
                    pk_['x'] = (land or {}).get('x', {}).get(pk_['n'])
                out.update(pr, peaks=[_slim(p) for p in pr['peaks']],
                           land={'champion': (land or {}).get('champion'), 'd_min': pr['cfg'].get('d_min') or 0.35})
                out['state'] = 'ended' if (pr['ended'] or rnd.get('submitted')) else 'on'
                if fin:
                    out['champion'] = dict(fin, peak=_origin(fin, pr['peaks']), final=bool(sub.get('final')),
                                           how=(sub.get('final') or {}).get('how'))
                best_peak = pr['peaks'][0] if pr['peaks'] else None
                if best_peak:
                    out['best_peak'] = {'id': best_peak['id'], 'best': best_peak['best']}
        # earlier rounds with a peak record: what the portfolio did, and whether the final came from a peak
        live_id = rnd.get('round') if rnd else None
        done = [r for r in lv['rounds'] if r['ended'] and r['round'] != live_id]
        if not out.get('peaks'):                      # nothing proposed yet this round: the last round's peaks stay
            for r in reversed(done):
                ev_p = _pk_events(sdir / round_key(r['round']) / 'peaks.jsonl')
                if not ev_p:
                    continue
                pr = peak_round(ev_p, _round_t(r['round']))
                fin = _final_of((lv['subs'] or {}).get(r['round']))
                try:
                    land = landscape(sdir / round_key(r['round']), pr['peaks'], fin)
                except Exception:  # noqa: BLE001
                    land = None
                for pk_ in pr['peaks']:
                    pk_['x'] = (land or {}).get('x', {}).get(pk_['n'])
                out.update({k: v for k, v in pr.items() if k != 'peaks'}, peaks=[_slim(p) for p in pr['peaks']],
                           land={'champion': (land or {}).get('champion'), 'd_min': pr['cfg'].get('d_min') or 0.35},
                           shown_round=r['round'])
                if fin:
                    out['champion'] = dict(fin, peak=_origin(fin, pr['peaks']), final=True)
                if pr['peaks']:
                    out['best_peak'] = {'id': pr['peaks'][0]['id'], 'best': pr['peaks'][0]['best']}
                break
        seen = set()
        for r in reversed(done):
            if r['round'] in seen or len(out['recent']) >= PK_RECENT:
                continue
            seen.add(r['round'])
            ev = _pk_events(sdir / round_key(r['round']) / 'peaks.jsonl')
            if not ev:
                continue
            pr = peak_round(ev, _round_t(r['round']))
            fin = _final_of((lv['subs'] or {}).get(r['round']))
            bp = pr['peaks'][0] if pr['peaks'] else None
            out['recent'].append({'round': r['round'], 'proposed': pr['counts']['proposed'],
                                  'peaks_led': pr['counts']['peaks_led'], 'lead_steps': pr['counts']['lead_steps'],
                                  'best_peak': bp and bp['id'], 'best_peak_score': bp and bp['best'],
                                  'final': fin and fin['score'], 'final_peak': _origin(fin, pr['peaks'])})
        return out
    return CACHE.get('peaks_view', 20, q)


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


# ---- the agents at work, live ----------------------------------------------------------------------------------------
AGENT_NAMES = {'policy-diagnoser': 'The diagnoser', 'policy-proposer': 'The proposer', 'policy-reviewer': 'The reviewer',
               'policy-builder': 'The builder', 'search-agent': 'The search agent', 'recovery-agent': 'The recovery agent',
               'sa-auto-reasoner': 'The reasoner', 'sa-auto-reviewer': 'The experiment reviewer'}
TOOL_WORD = {'Read': 'reading', 'Grep': 'searching', 'Glob': 'looking for', 'Edit': 'editing', 'Write': 'writing',
             'MultiEdit': 'editing', 'Bash': 'running', 'WebFetch': 'fetching', 'Task': 'delegating', 'Agent': 'delegating'}


def _proc_age(pid, now):
    try:
        with open('/proc/uptime') as f:
            up = float(f.read().split()[0])
        with open(f'/proc/{pid}/stat') as f:
            st = f.read().rsplit(')', 1)[1].split()
        return max(0.0, up - int(st[19]) / os.sysconf('SC_CLK_TCK'))
    except (OSError, ValueError, IndexError):
        return None


def _last_step(log_path):
    """What a session did last, from the tail of its stream-json log: 'editing supply/refresh.py', 'thinking', ..."""
    try:
        with open(log_path, 'rb') as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 200_000))
            lines = f.read().decode(errors='replace').splitlines()
    except OSError:
        return None, 0
    steps = 0
    for ln in reversed(lines):
        if '"type":"assistant"' not in ln.replace(' ', ''):
            continue
        try:
            msg = (json.loads(ln).get('message') or {}).get('content') or []
        except ValueError:
            continue
        for c in reversed(msg):
            if c.get('type') == 'tool_use':
                inp = c.get('input') or {}
                tgt = inp.get('file_path') or inp.get('path') or inp.get('pattern') or inp.get('command') or ''
                tgt = os.path.basename(str(tgt)) if (inp.get('file_path') or inp.get('path')) else _short(tgt, 50)
                return (TOOL_WORD.get(c.get('name'), str(c.get('name') or '').lower()) + (f' {tgt}' if tgt else '')), steps
            if c.get('type') in ('text', 'thinking'):
                return 'thinking', steps
        steps += 1
    return None, steps


def agents_view(now, h):
    """Who is working now: every live agent session on this box (its role, cycle, minutes, last step), C's jobs (a
    build's test suites, a comparison or smoke run), and the agent's own 5-minute tick."""
    def q():
        sess = []
        for pdir in Path('/proc').glob('[0-9]*'):
            try:
                argv = [a.decode(errors='replace') for a in (pdir / 'cmdline').read_bytes().split(b'\0') if a]
            except OSError:
                continue
            if '--agent' not in argv or not argv or os.path.basename(argv[0]) in ('timeout', 'bash', 'sh'):
                continue
            name = argv[argv.index('--agent') + 1] if argv.index('--agent') + 1 < len(argv) else '?'
            prompt = argv[-1] if argv else ''
            m = re.search(r'cycle (PC_\w+)', prompt)
            try:
                log = os.readlink(pdir / 'fd' / '1')
            except OSError:
                log = None
            step, _n = _last_step(log) if log and log.endswith('.jsonl') else (None, 0)
            sess.append({'who': AGENT_NAMES.get(name, name), 'agent': name, 'cycle': m.group(1) if m else None,
                         'age_s': _proc_age(pdir.name, time.time()), 'step': step, 'pid': int(pdir.name)})
        return sess
    sess = CACHE.get('agents_live', 5, q)
    jobs = []
    for cid, b in _builds().items():
        if b.get('stage') == 'testing':
            t0 = (b.get('reservation') or {}).get('at')
            jobs.append({'what': f'Full test suite of the build {str(b.get("commit") or "")[:7]}', 'cycle': cid,
                         'since': t0, 'expect_min': 30})
    for exp, rp in _replays().items():
        for a in rp.get('arms') or ():
            if a.get('state') == 'running':
                jobs.append({'what': f'{"Smoke run" if rp.get("kind") == "smoke" else "Comparison"} arm {a.get("arm")}',
                             'cycle': exp, 'since': a.get('launched'), 'expect_min': float(rp.get('wall_min') or 0) or None})
    return {'sessions': sorted(sess, key=lambda x: -(x['age_s'] or 0)), 'c_jobs': jobs,
            'tick': {'last': h.get('last_tick'), 'next': h.get('next_tick'), 'state': h.get('state')}}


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
                and 'rollback' not in a['text'].lower() and 'rolled back' not in a['text'].lower():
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
        trial.update(stage='held', tone='waiting', status={'label': 'Held', 'tone': 'waiting'},
                     text='Held: the autonomy\'s load act is off -- nothing loads until it is switched back on '
                          '(cli autonomy on)')
    ctx = {'now': now, 'replays': _replays(), 'builds': _builds(), 'autonomy_on': au.get('enabled'),
           'trial_cycle': trial and trial['cycle'], 'c_holds': c_holds()}
    pipe = pipeline(cyc, ctx)
    for c in pipe:                                    # the trial's own row says what the trial card says
        if trial and c['id'] == trial['cycle']:
            c.update(text=trial['text'], tone=trial.get('tone') if trial.get('tone') != 'bad' else 'blocked')
    acts = actions()
    h = health(now, au)
    res = results(trial and trial.get('live_since'))
    pk = peaks_view()
    if pk.get('recent'):                              # each earlier peak round with its published margin
        by = {str(r['round'])[:16]: r for r in res['rounds']}
        pk = dict(pk, recent=[dict(x, margin=(by.get(x['round']) or {}).get('margin'),
                                   outcome=(by.get(x['round']) or {}).get('outcome')) for x in pk['recent']])
    return {'now': now, 'health': h, 'alerts': alerts(h, trial, pipe, acts), 'trial': trial, 'pipeline': pipe,
            'peaks': pk,
            'stages': STAGES, 'results': res, 'live': {'solver': solver_view(now), 'agents': agents_view(now, h)},
            'page': HTML.stat().st_mtime}             # the page reloads itself when this file changes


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
