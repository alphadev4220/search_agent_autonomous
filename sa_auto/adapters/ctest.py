"""CTEST: server C through the EXISTING harness tool, search_agent/tools/sa_ctest.py (prep / run / status / fetch / stop).

Inactive by default: the controller reaches launch() only through a governor reservation, and the governor refuses the
C pool without <root>/ACTIVE and a valid approved budget profile. Read-only calls (lookup, status, external_busy,
priority_busy, identities) only read the agent's registry and C's process table / logs.

THE STABLE REMOTE ID is the harness run name, chosen and persisted BEFORE launch: 'au_<experiment id tail>' (the
harness prefixes 'sa_'). sa_ctest.py refuses a reused name, so a lost acknowledgement is reconciled by name:
  1. the agent's registry (ctests/registry.jsonl) has the name -> it launched;
  2. else C has out/sa_<name>.txt or a process with the name in its arguments -> it launched but the registry line was
     never written (the ssh died after the start) -> treated as running, status read from C directly;
  3. else nothing started -> a retry is safe.
DISCOVERY ONLY as it stands: the harness scores against the PUBLISHED key (see confirm.py for confirmation mode).
"""
import json
import re
import shlex
import subprocess
import time
from pathlib import Path

from . import AdapterRefused, LaunchUncertain
from .. import config as C

PY = '/mnt/work/venv/bin/python'
RD = '/mnt/work/minos_worktree/inv_c'
HOST = 'root@213.136.71.64'
SSH_KEY = '/mnt/work/minos/secrets/serverC.key'           # a path only; never read or printed here
SSH_OPTS = ['-i', SSH_KEY, '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', '-o', 'StrictHostKeyChecking=no',
            '-o', 'UserKnownHostsFile=/dev/null', '-o', 'LogLevel=ERROR']
PRIORITY_LOAD = 28.0                                      # the recovery agent's scans: above this, no new dispatch
#: while OUR run is on C, the load average is mostly our own 24 configs in flight (38 seen on 11-16 23:17Z, which
#: drained the c33b discovery after 1.8 min): the check then counts only runnable tasks OUTSIDE our run's process tree
FOREIGN_RUNNABLE_LIMIT = 20.0
#: runs on C (python3, stdlib only): mean runnable (R/D) tasks inside / outside OUR run, over 10 samples 0.2 s apart.
#: Ours = the process trees whose cmdline holds argv[1] (the harness, its forked scorers, its docker CLI calls) PLUS any
#: process whose mount table names it: the harness's `docker run` bcftools / hap.py containers hang off containerd-shim,
#: not off the harness, but every one bind-mounts runs/<name>/... (11-16 23:30Z: 14.5 runnable bcftools in containers
#: read as foreign and struck once). Anything else (the recovery agent's replays, other tests) counts as foreign.
_FOREIGN_PY = r"""
import os, sys, time
name = sys.argv[1].encode()
def snap():
    pp, st = {}, {}
    for d in os.listdir('/proc'):
        if not d.isdigit():
            continue
        pid = int(d)
        try:
            pp[pid] = int(open('/proc/%d/stat' % pid).read().rsplit(')', 1)[1].split()[1])
            n = 0
            for t in os.listdir('/proc/%d/task' % pid):
                try:
                    if open('/proc/%d/task/%s/stat' % (pid, t)).read().rsplit(')', 1)[1].split()[0] in 'RD':
                        n += 1
                except OSError:
                    pass
            st[pid] = n
        except (OSError, ValueError, IndexError):
            pass
    return pp, st
own_n = for_n = 0.0
K = 10
for _ in range(K):
    pp, st = snap()
    own = set()
    for pid in pp:
        try:
            if name in open('/proc/%d/cmdline' % pid, 'rb').read():
                own.add(pid)
        except OSError:
            pass
    grew = True
    while grew:
        grew = False
        for pid, par in pp.items():
            if par in own and pid not in own:
                own.add(pid)
                grew = True
    for p, n in st.items():
        if not n or p in own:
            continue
        try:
            mi = open('/proc/%d/mountinfo' % p, 'rb').read()
            if b'/' + name + b'/' in mi or b'/' + name + b'_' in mi:     # a run, or one arm of a replay pair
                own.add(p)
        except OSError:
            pass
    own_n += sum(n for p, n in st.items() if p in own)
    for_n += sum(n for p, n in st.items() if p not in own)
    time.sleep(0.2)
print('%.2f %.2f' % (own_n / K, for_n / K))
"""


def proc_pattern(name):
    """A pgrep -f pattern for a process named `name` that can NOT match the shell carrying the pgrep (the classic
    self-match: the pattern text is in that shell's own command line). '[s]a_x' matches 'sa_x' but not '[s]a_x'."""
    return f'[{name[0]}]{name[1:]}'


def remote_name(exp_id):
    tail = re.sub(r'[^A-Za-z0-9]', '', exp_id)[-20:]
    return f'au_{tail}'


class CTestAdapter:
    pool = 'C'

    def __init__(self, ctest_tool=None, ctests_dir=None, timeout_s=240):
        self.tool = str(ctest_tool or C.SA_CTEST)
        self.ct = Path(ctests_dir or C.CTESTS)
        self.timeout_s = timeout_s

    def _ssh(self, cmd, timeout=60):
        r = subprocess.run(['ssh'] + SSH_OPTS + [HOST, cmd], capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr

    def _tool(self, args, timeout=None):
        r = subprocess.run([PY, self.tool] + args, capture_output=True, text=True, timeout=timeout or self.timeout_s)
        return r.returncode, r.stdout + r.stderr

    def _registry(self):
        p = self.ct / 'registry.jsonl'
        return [json.loads(x) for x in open(p) if x.strip()] if p.exists() else []

    def identities(self, plan):
        rc, out, _ = self._ssh(f'md5sum {RD}/h/sa_search.py {RD}/h/eng.py 2>/dev/null | cut -c1-32')
        md5 = out.split() if rc == 0 else []
        key = plan.get('round_key')
        tag = 'sa_' + key[6:14] if key else None
        rc2, out2, _ = self._ssh(f'sha256sum {RD}/data/{tag}/prep.json 2>/dev/null | cut -c1-64') if tag else (1, '', '')
        return {'adapter': 'ctest', 'engine': 'GATK 4.5.0.0 (C harness)', 'harness_md5': md5,
                'prep_sha256': out2.strip() or None, 'truth': 'PUBLISHED (discovery only)'}

    def external_busy(self):
        for e in self._registry()[-5:]:
            if e['name'].startswith('sa_au_'):
                continue                                   # our own: the governor's reservation covers it
            rc, out, _ = self._ssh(f'ps -p {int(e["pid"])} -o args= 2>/dev/null')
            if rc == 0 and e['name'] in out:
                return True, f'the running agent\'s C test {e["name"]} is still running'
        return False, 'no other agent test running'

    def priority_busy(self, own=None):
        """Before dispatch (own None): C's 1-min load above PRIORITY_LOAD. While our run `own` (its full harness name,
        sa_...) is on C: the runnable tasks OUTSIDE its process tree above FOREIGN_RUNNABLE_LIMIT -- our own load is
        never priority work."""
        if own:
            rc, out, _ = self._ssh(f'python3 - {shlex.quote(own)} <<\'PYEOF\'\n{_FOREIGN_PY}\nPYEOF', timeout=60)
            try:
                mine, foreign = (float(x) for x in out.split()[-2:])
            except ValueError:
                return True, f'foreign-load check failed (rc {rc}): yielding to be safe'
            return foreign > FOREIGN_RUNNABLE_LIMIT, (f'C runnable tasks: {foreign:.1f} foreign (limit '
                                                      f'{FOREIGN_RUNNABLE_LIMIT:.0f}), {mine:.1f} our own run')
        rc, out, _ = self._ssh('cat /proc/loadavg')
        if rc != 0:
            return True, 'C unreachable'
        load1 = float(out.split()[0])
        return load1 > PRIORITY_LOAD, f'C load {load1:.1f} (priority work above {PRIORITY_LOAD})'

    def lookup(self, rid):
        nm = 'sa_' + rid
        e = next((x for x in self._registry() if x['name'] == nm), None)
        if e:
            return {'state': 'registered', 'pid': e['pid'], 'start_utc': e.get('start_utc')}
        rc, out, _ = self._ssh(f'test -f {RD}/out/{nm}.txt && echo OUT; pgrep -f "{proc_pattern(nm)} " >/dev/null && '
                               'echo PROC; true')
        if 'OUT' in out or 'PROC' in out:
            return {'state': 'unregistered', 'evidence': out.split()}
        return None

    def launch(self, rid, plan):
        if (plan.get('mode') or 'DISCOVERY') != 'DISCOVERY':
            raise AdapterRefused('the existing C harness scores against the PUBLISHED key: discovery only '
                                 '(confirmation goes through confirm.py)')
        prior = self.lookup(rid)
        if prior:
            return prior
        args = ['run', rid, plan['round_key'], '--obj', plan.get('objective', 'score'),
                '--hours', str(plan['resources']['hours']), '--inflight', str(plan['resources'].get('inflight', 24)),
                '--note', f'sa_auto experiment {plan.get("exp_id")}']
        if plan.get('seeds_file'):
            args += ['--seeds', plan['seeds_file']]
        for k in ('random',):
            if plan.get(k):
                args += [f'--{k}', str(plan[k])]
        if plan.get('seeds_only'):
            args.append('--seeds-only')
        if plan.get('bounds'):
            args += ['--bounds', json.dumps(plan['bounds'])]
        try:
            rc, out = self._tool(args)
        except subprocess.TimeoutExpired as e:
            raise LaunchUncertain(f'sa_ctest.py run timed out: {e}') from e
        if rc != 0 or 'STARTED' not in out:
            again = self.lookup(rid)
            if again:
                return again
            raise AdapterRefused(f'sa_ctest.py refused: {out.strip()[-300:]}')
        return {'state': 'registered', 'stdout': out.strip()[-300:]}

    def status(self, rid):
        nm = 'sa_' + rid
        e = next((x for x in self._registry() if x['name'] == nm), None)
        alive = False
        if e:
            rc, out, _ = self._ssh(f'ps -p {int(e["pid"])} -o args= 2>/dev/null')
            alive = rc == 0 and nm in out
        else:
            rc, out, _ = self._ssh(f'pgrep -f "{proc_pattern(nm)} " >/dev/null && echo PROC; test -f {RD}/out/{nm}.txt && '
                                   'echo OUT; true')
            if 'OUT' not in out and 'PROC' not in out:
                return {'state': 'missing', 'use': {}, 'detail': 'no registry line, no process, no log'}
            alive = 'PROC' in out
        rc, tail, _ = self._ssh(f'tail -n 40 {RD}/out/{nm}.txt 2>/dev/null')
        start = time.mktime(time.strptime(e['start_utc'], '%Y-%m-%dT%H:%M:%SZ')) - time.timezone if e else None
        use = {'elapsed_h': (time.time() - start) / 3600.0} if start else {}
        if alive:
            return {'state': 'running', 'use': use, 'detail': tail.strip().splitlines()[-1:] if tail else ''}
        bad = re.search(r'INSTRUMENT FAIL|Traceback|refused', tail or '')
        return {'state': 'failed' if bad else 'finished', 'use': use, 'detail': (tail or '').strip()[-300:]}

    def stop(self, rid):
        if not rid.startswith('au_'):
            raise AdapterRefused('stop() only ever ends this system\'s own runs')
        self._tool(['stop', rid], timeout=120)

    def fetch(self, rid, dest):
        nm = 'sa_' + rid
        rc, out = self._tool(['fetch', rid], timeout=1800)
        src = self.ct / nm
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        got = {}
        for f, tgt in (('summary.json', 'summary.json'), ('runs.jsonl', 'runs.jsonl'), (f'{nm}.txt', 'harness.txt')):
            s = src / f
            if s.exists():
                t = dest / tgt
                if not t.exists():
                    t.write_bytes(s.read_bytes())
                got[tgt] = str(t)
        return got


def plan_args_preview(rid, plan):
    """The exact sa_ctest.py command a launch would run (for dry runs and reports)."""
    return ' '.join(shlex.quote(x) for x in [PY, str(C.SA_CTEST), 'run', rid, plan.get('round_key', '?'),
                                             '--obj', plan.get('objective', 'score'),
                                             '--hours', str((plan.get('resources') or {}).get('hours'))])
