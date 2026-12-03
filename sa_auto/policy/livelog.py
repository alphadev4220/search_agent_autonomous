"""Read-only probes of the live miner for the policy loop's autonomy (Boris 2026-12-03): its rounds and submissions from
the tail of the miner log, and its pm2 state. Nothing here writes or restarts anything.

The miner log is ~2 GB: only its tail is read (TAIL_BYTES, ~25 rounds). `Round ID` and `Submission ID` lines were never
lost in 161 audited rounds (pm2 loses only lines of fast bursts); a missed submission is still told only by BOTH the
final `Submission ID` and every `[early-submit] #n` post being absent from a finished round."""
import json
import os
import re
import subprocess
from datetime import datetime

MINER_LOG = '/root/.pm2/logs/minos-miner-out.log'
TAIL_BYTES = 40_000_000
PM2 = '/usr/bin/pm2'
APP = 'ap_thread'
LIVE_GIT = '/mnt/work/minos_subnet/.git'

_TS = r'(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d\d:\d\d):'
R_ROUND = re.compile(_TS + r'\s+Round ID: (\d{4}-\d\d-\d\dT\d\d:\d\d)')
R_SUB = re.compile(_TS + r'\s+Submission ID: (\S+)')
R_POST = re.compile(_TS + r'\s+\[early-submit\] #\d+ (?:accepted|replaced)')


def ts_of(s):
    """'2026-12-03 05:08:36 +01:00' -> epoch seconds."""
    return datetime.strptime(s, '%Y-%m-%d %H:%M:%S %z').timestamp()


def tail_lines(path=MINER_LOG, nbytes=TAIL_BYTES):
    with open(path, 'rb') as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - nbytes))
        data = f.read()
    lines = data.decode(errors='replace').splitlines()
    return lines[1:] if size > nbytes else lines            # the first line of a tail is partial


def rounds(lines=None, path=MINER_LOG):
    """The miner's rounds in the log tail, oldest first: [{'round': '2026-12-03T03:54' (the TARGET_ROUND a loader takes),
    'seen': ts, 'submitted': ts | None, 'posts': n, 'ended': a later round began}]."""
    if lines is None:
        lines = tail_lines(path)
    out = []
    for ln in lines:
        if 'Round ID:' in ln:
            m = R_ROUND.search(ln)
            if m:
                if out:
                    out[-1]['ended'] = True
                out.append({'round': m.group(2), 'seen': ts_of(m.group(1)), 'submitted': None, 'posts': 0,
                            'ended': False})
        elif out and 'Submission ID:' in ln:
            m = R_SUB.search(ln)
            if m:
                out[-1]['submitted'] = ts_of(m.group(1))
        elif out and '[early-submit] #' in ln:
            if R_POST.search(ln):
                out[-1]['posts'] += 1
    return out


def segment(round_hm, lines=None, path=MINER_LOG):
    """The miner-log lines of one round ('2026-12-03T03:54'): from its `Round ID` line to the next one."""
    if lines is None:
        lines = tail_lines(path)
    out, inside = [], False
    for ln in lines:
        if 'Round ID:' in ln:
            m = R_ROUND.search(ln)
            if m:
                if inside:
                    break
                inside = m.group(2) == round_hm
                continue
        if inside:
            out.append(ln)
    return out


def current_round(rs=None):
    """The round in progress (the last one the miner logged), or None."""
    rs = rounds() if rs is None else rs
    return rs[-1] if rs else None


def pm2_state(app=APP, run=subprocess.run):
    """{'pid', 'status', 'restarts'} of the miner's pm2 app (read-only `pm2 jlist` in a clean environment, as the
    loaders do), {'status': 'missing'} when pm2 does not list it, {'status': 'unknown', 'why'} when pm2 cannot be read."""
    if not os.path.isdir(LIVE_GIT):               # only the miner host is probed (never pm2 on a test host)
        return {'status': 'unknown', 'why': 'not the miner host'}
    pdir = os.path.dirname(os.path.realpath(PM2))
    env = {'HOME': '/root', 'LANG': 'C.UTF-8', 'PATH': f'{pdir}:/usr/local/bin:/usr/bin:/bin'}
    try:
        r = run([PM2, 'jlist'], env=env, cwd='/', capture_output=True, text=True, timeout=60)
        d = json.loads(r.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        return {'status': 'unknown', 'why': f'{type(e).__name__}: {str(e)[:200]}'}
    a = next((x for x in d if x.get('name') == app), None)
    if a is None:
        return {'status': 'missing'}
    pe = a.get('pm2_env') or {}
    return {'pid': a.get('pid'), 'status': pe.get('status'), 'restarts': pe.get('restart_time')}


def env_values(keys, path='/mnt/work/minos_subnet/.env'):
    """The live .env's values of `keys` only (None for an absent key); nothing else of the file is read out."""
    want, out = set(keys), {k: None for k in keys}
    try:
        for ln in open(path):
            k, sep, v = ln.rstrip('\n').partition('=')
            if sep and k in want:
                out[k] = v
    except OSError:
        return None
    return out
