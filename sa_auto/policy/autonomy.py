"""AUTONOMY (Boris 2026-12-03: "To be honest, I want the langgraph agent do everything without me."): every tick takes
the acts an operator took before, each under code guards, each written to policy/autonomy.jsonl.

  APPROVE  a pending approval, when the review's decision is ADVANCE (the independent reviewer AND the code's evidence
           rule) and no other trial is live: ONE full-fleet trial at a time, from its approval to KEEP or ROLLBACK.
  ARM      a promoted bundle's load.sh for the round in progress. The script itself waits for that round's submission and
           Miracle's post, takes the deploy agent's lock, checks its guards and restarts once with
           MINOS_ALLOW_RESUBMIT=0. An aborted load is re-armed on a later round (at most MAX_LOAD_TRIES); a live tree that
           moved re-builds the bundle first; at most MAX_LOADS_PER_DAY loads in 24 h.
  UNDO     a ROLLBACK (the verdict or a tripwire, promote.observe): undo.sh for the round in progress -- at once
           (UNDO_NOW=1) when the miner crashes, stalls or misses submissions, else after that round's submission.
  BUILD    (sa_auto/policy/build.py) a code proposal: a builder session edits a scratch worktree; code commits it, runs
           the test suite on C, puts its tree on C and registers it, so the C smoke run and the review decide.

ON/OFF: policy/autonomy.json {"enabled": true, ...} (written by `cli autonomy on --by --ref`); absent = off. THE KILL
SWITCH: policy/STOP -- no act is taken, and every armed load.sh / undo.sh aborts before it touches anything.
The scripts run detached (their own session); under the systemd timer the tick's unit needs KillMode=process so they
outlive the tick (bin/policy_tick.sh refuses to act otherwise)."""
import json
import os
import subprocess
import time
from pathlib import Path

from .. import config as C
from . import capture as CP
from . import promote as PR

BY = 'policy-autonomy'
GRANT = 'Boris 2026-12-03: "To be honest, I want the langgraph agent do everything without me."'
MAX_LOAD_TRIES = 6
MAX_UNDO_NOW_TRIES = 3
MAX_LOADS_PER_DAY = 3
ACTS = ('approve', 'arm', 'undo', 'build', 'map')     # map: C's peak mapping (mapper.py, Boris 2026-12-03)


def settings_path():
    return C.ROOT / 'policy' / 'autonomy.json'


def journal_path():
    return C.ROOT / 'policy' / 'autonomy.jsonl'


def _json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def settings():
    """{'enabled', 'stop', <act>: bool, 'raw'}: an act is on when autonomy is enabled, the act is not switched off and
    policy/STOP does not exist."""
    raw = _json(settings_path(), {}) or {}
    stop = PR.stop_path().exists()
    on = bool(raw.get('enabled')) and not stop
    out = {'enabled': on, 'stop': stop, 'raw': raw}
    for a in ACTS:
        out[a] = on and (raw.get(a, True) is not False if a != 'map' else raw.get('map') is True)   # map: opt-in
    return out


def set_enabled(enabled, by, ref, acts=None):
    raw = _json(settings_path(), {}) or {}
    raw.update(enabled=bool(enabled), by=by, ref=ref, at=time.time())
    for a in ACTS:                                    # no list given: every act on (an earlier hold does not linger)
        raw[a] = (a in acts) if acts is not None else (a != 'map' or raw.get('map') is True)
    CP.write_json_atomic(settings_path(), raw)
    journal({'act': 'settings', 'enabled': bool(enabled), 'by': by, 'ref': ref, 'acts': acts})
    return raw


def journal(rec):
    rec = dict(rec, ts=time.time(), at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
    journal_path().parent.mkdir(parents=True, exist_ok=True)
    with open(journal_path(), 'a') as f:
        f.write(json.dumps(rec, default=str) + '\n')
    return rec


def journal_tail(n=30):
    try:
        lines = open(journal_path()).read().splitlines()
    except OSError:
        return []
    out = []
    for ln in lines[-n:]:
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue
    return out


# ---- the detached scripts --------------------------------------------------------------------------------------------
def arms(d, kind=None):
    a = _json(Path(d) / 'arms.json', []) or []
    return [x for x in a if kind is None or x.get('kind') == kind]


def alive(rec, proc='/proc'):
    pid = rec.get('pid')
    if not pid:
        return False
    try:
        cmd = open(f'{proc}/{int(pid)}/cmdline', 'rb').read().replace(b'\0', b' ').decode(errors='replace')
    except OSError:
        return False
    return rec.get('script', '\0') in cmd


def outcome(rec):
    """What a finished (or running) script logged: {'done', 'abort', 'guards', 'exit'}."""
    try:
        lines = open(rec['log']).read().splitlines()
    except (OSError, KeyError):
        lines = []
    done = any(' DONE: ' in ln for ln in lines)
    aborts = [ln.split(' ', 1)[1] for ln in lines if ' ABORT' in ln and ln[:4].isdigit()]
    guards = [ln.split(' ', 1)[1] for ln in lines if ' GUARD: ' in ln]
    ex = next((ln for ln in reversed(lines) if ln.startswith('EXIT rc=')), None)
    return {'done': done, 'abort': aborts[-1] if aborts else None, 'guards': guards,
            'exit': int(ex.split('=', 1)[1]) if ex and ex.split('=', 1)[1].strip().lstrip('-').isdigit() else None}


def spawn(d, kind, target, now_mode=False, popen=None):
    """Start load.sh / undo.sh detached (its own session; it outlives the tick) for the round `target`."""
    popen = popen or subprocess.Popen
    d = Path(d)
    script = d / ('load.sh' if kind == 'load' else 'undo.sh')
    allr = arms(d)
    n = len(allr) + 1
    log = d / f'{kind}_{n}.log'
    env = {'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': '/root', 'LANG': 'C.UTF-8',
           'TARGET_ROUND': target}
    if now_mode:
        env['UNDO_NOW' if kind == 'undo' else 'LOAD_NOW'] = '1'
    with open(log, 'a') as f:
        p = popen(['bash', '-c', 'bash "$1"; echo "EXIT rc=$?"', '_', str(script)], env=env, stdout=f,
                  stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=str(d), start_new_session=True)
    rec = {'n': n, 'kind': kind, 'target': target, 'now': bool(now_mode), 'pid': p.pid, 'script': str(script),
           'log': str(log), 'started': time.time()}
    CP.write_json_atomic(d / 'arms.json', allr + [rec])
    return rec


def loads_last_day(now=None):
    now = time.time() if now is None else now
    n = 0
    for p in PR.bundles_dir().glob('PB_*/loaded.json'):
        lj = _json(p, {}) or {}
        if now - float(lj.get('ts') or 0) < 86400:
            n += 1
    return n


# ---- the acts --------------------------------------------------------------------------------------------------------
def live_trial(vals):
    """A cycle that holds THE live-trial place: approved, not closed, its observation not final."""
    return (not vals.get('closed') and bool((vals.get('approval') or {}).get('approved'))
            and not (vals.get('observation') or {}).get('final'))


class Probe:
    """The live reads the acts need (tests inject their own)."""

    def current_round(self):
        from . import livelog
        try:
            return livelog.current_round()
        except OSError:
            return None

    def incumbent(self):
        from . import protocol as PT
        try:
            return PT.incumbent()
        except (OSError, ValueError):
            return None

    def resubmit_off(self):
        from . import livelog
        v = livelog.env_values(['MINOS_ALLOW_RESUBMIT'])
        return v is not None and v.get('MINOS_ALLOW_RESUBMIT') == '0'


def run(loop, reg, probe=None, popen=None, now=None, builder=None):
    """One autonomy pass over every open cycle (after the tick advanced them). -> {'settings', 'acts': [...]}"""
    st = settings()
    out = {'enabled': st['enabled'], 'stop': st['stop'], 'acts': []}
    if not st['enabled']:
        return out
    probe = probe or Probe()
    now = time.time() if now is None else now
    states = {}
    for cid in sorted(reg):
        try:
            states[cid] = loop.state(cid)
        except Exception as e:  # noqa: BLE001
            out['acts'].append(journal({'act': 'error', 'cycle': cid, 'why': f'state: {type(e).__name__}: {e}'}))
    holders = [cid for cid, (v, _n, _i) in states.items() if live_trial(v)]
    rnd = None
    for cid, (vals, _nxt, ints) in states.items():
        if vals.get('closed'):
            continue
        try:
            # a registered build follows the live tree (Build.refresh): its rebase step takes the cycle's turn
            r = builder.refresh(loop, cid, vals) if (builder is not None and st['build']
                                                     and hasattr(builder, 'refresh')) else None
            if r:
                pass
            elif ints:
                r = _approve(loop, cid, vals, holders, st, now)
            elif vals.get('promotion'):
                if rnd is None:
                    rnd = probe.current_round() or {}
                r = _bundle(loop, cid, vals, rnd, st, probe, popen, now)
            elif builder is not None and st['build']:
                r = builder(loop, cid, vals)
            else:
                r = None
        except Exception as e:  # noqa: BLE001 -- one cycle's error never stops the others
            r = journal({'act': 'error', 'cycle': cid, 'why': f'{type(e).__name__}: {str(e)[:300]}'})
        if r:
            out['acts'].append(r)
    return out


def _approve(loop, cid, vals, holders, st, now):
    if not st['approve']:
        return None
    rv = vals.get('review') or {}
    if not (rv.get('decision') == 'ADVANCE' and rv.get('recommendation') == 'ADVANCE'
            and rv.get('code_decision') == 'ADVANCE'):
        return {'act': 'approve-wait', 'cycle': cid, 'why': f'review {rv.get("decision")} (reviewer '
                f'{rv.get("recommendation")}, code {rv.get("code_decision")}): left to an operator'}
    others = [c for c in holders if c != cid]
    if others:
        return {'act': 'approve-wait', 'cycle': cid, 'why': f'another trial is live: {others}'}
    if loads_last_day(now) >= MAX_LOADS_PER_DAY:
        return {'act': 'approve-wait', 'cycle': cid, 'why': f'{MAX_LOADS_PER_DAY} loads in the last 24 h'}
    ref = (f'{GRANT} Review ADVANCE (reviewer {rv.get("recommendation")}, code {rv.get("code_decision")}); '
           'no other trial live.')
    loop.decide(cid, True, BY, ref)
    holders.append(cid)
    return journal({'act': 'approve', 'cycle': cid, 'proposal': (vals.get('proposal') or {}).get('proposal_id'),
                    'change': (vals.get('proposal') or {}).get('policy_change'), 'ref': ref})


def _bundle(loop, cid, vals, rnd, st, probe, popen, now):
    b = vals['promotion']
    d = Path(b['dir'])
    obs = vals.get('observation') or {}
    if obs.get('final'):
        return None
    if not (d / 'loaded.json').exists():
        return _arm_load(loop, cid, b, d, rnd, st, probe, popen, now)
    if obs.get('need_undo') and not (d / 'undone.json').exists():
        return _arm_undo(cid, b, d, obs, rnd, st, popen)
    return None


def _arm_load(loop, cid, b, d, rnd, st, probe, popen, now):
    if not st['arm']:
        return None
    bj = _json(d / 'bundle.json', {}) or {}
    tries = arms(d, 'load')
    last = tries[-1] if tries else None
    if last and alive(last):
        return None                                     # armed: it waits for its round's submission
    if bj.get('template') != PR.TEMPLATE:
        loop.repromote(cid, f'the loader is rebuilt from template v{PR.TEMPLATE}')
        return journal({'act': 'repromote', 'cycle': cid, 'bundle': b.get('bundle_id'),
                        'why': f'template v{bj.get("template")} -> v{PR.TEMPLATE}'})
    from . import protocol as PT
    rec, err = PT.load(d / 'protocol.json')
    if rec is None:
        loop.repromote(cid, f'the trial protocol: {err}')
        return journal({'act': 'repromote', 'cycle': cid, 'bundle': b.get('bundle_id'), 'why': f'protocol: {err}'})
    inc = probe.incumbent()
    if inc and inc.get('version') and inc['version'] != rec['incumbent']['version']:
        why = (f'the incumbent changed ({rec["incumbent"]["version"]} -> {inc["version"]}): the baseline is frozen '
               'again from its own rounds')
        loop.repromote(cid, why)
        return journal({'act': 'repromote', 'cycle': cid, 'bundle': b.get('bundle_id'), 'why': why})
    if last:
        oc = outcome(last)
        if oc['done']:
            return None                                 # loaded.json lands with it
        why = '; '.join(oc['guards']) or oc['abort'] or f'exit {oc["exit"]}'
        if any('HEAD is not' in g or 'not a descendant' in g or 'branch is not' in g for g in oc['guards']):
            loop.repromote(cid, f'the live tree moved: {why}')
            return journal({'act': 'repromote', 'cycle': cid, 'bundle': b.get('bundle_id'), 'why': why})
        if any('RESUBMIT is not 0' in g for g in oc['guards']) and not probe.resubmit_off():
            return {'act': 'arm-wait', 'cycle': cid, 'why': 'ALERT: MINOS_ALLOW_RESUBMIT is not 0 in the live .env'}
        if len(tries) >= MAX_LOAD_TRIES:
            loop.close_defect(cid, f'the bundle {b.get("bundle_id")} could not be loaded in {len(tries)} attempts; '
                                   f'last: {why}')
            return journal({'act': 'give-up', 'cycle': cid, 'bundle': b.get('bundle_id'), 'why': why})
        if last.get('target') == rnd.get('round'):
            return None                                 # this round was tried: the next one
    if not rnd.get('round'):
        return {'act': 'arm-wait', 'cycle': cid, 'why': 'no round in the miner log'}
    if loads_last_day(now) >= MAX_LOADS_PER_DAY:
        return {'act': 'arm-wait', 'cycle': cid, 'why': f'{MAX_LOADS_PER_DAY} loads in the last 24 h'}
    rec = spawn(d, 'load', rnd['round'], popen=popen)
    return journal({'act': 'arm-load', 'cycle': cid, 'bundle': b.get('bundle_id'), 'target': rnd['round'],
                    'attempt': len(tries) + 1, 'pid': rec['pid'], 'log': rec['log'], 'env': b.get('env')})


def _arm_undo(cid, b, d, obs, rnd, st, popen):
    if not st['undo']:
        return None
    tries = arms(d, 'undo')
    last = tries[-1] if tries else None
    if last and alive(last):
        return None
    now_mode = bool(obs.get('undo_now'))
    if now_mode and len([a for a in tries if a.get('now')]) >= MAX_UNDO_NOW_TRIES:
        now_mode = False                                # three immediate undos failed: after a submission instead
    if last and not now_mode:
        if outcome(last)['done']:
            return None
        if last.get('target') == rnd.get('round') and not last.get('now'):
            return None
    if not rnd.get('round'):
        return {'act': 'undo-wait', 'cycle': cid, 'why': 'no round in the miner log'}
    rec = spawn(d, 'undo', rnd['round'], now_mode=now_mode, popen=popen)
    return journal({'act': 'arm-undo', 'cycle': cid, 'bundle': b.get('bundle_id'), 'target': rnd['round'],
                    'now': now_mode, 'attempt': len(tries) + 1, 'why': obs.get('why'), 'pid': rec['pid'],
                    'log': rec['log']})


def view():
    """The dashboard's view: the settings, the journal's tail, every open bundle's scripts."""
    st = settings()
    bundles = []
    for p in sorted(PR.bundles_dir().glob('PB_*/bundle.json')):
        d = p.parent
        a = arms(d)
        if not a and not (d / 'rollback.json').exists():
            continue
        bundles.append({'bundle': d.name, 'arms': [dict(x, alive=alive(x), outcome=outcome(x)) for x in a[-4:]],
                        'rollback': _json(d / 'rollback.json'), 'loaded': (d / 'loaded.json').exists(),
                        'undone': (d / 'undone.json').exists()})
    return {'enabled': st['enabled'], 'stop': st['stop'], 'acts': {a: st[a] for a in ACTS},
            'set_by': st['raw'].get('by'), 'ref': st['raw'].get('ref'), 'journal': journal_tail(25)[::-1],
            'bundles': bundles}
