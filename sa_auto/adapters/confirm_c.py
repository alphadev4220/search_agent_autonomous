"""CONFIRM_C: the existing C harness (h/sa_search.py through h/runh_sa.sh) on a LIVE VARIANT data directory.

prep(): the published data directory of the round must already exist on C (sa_ctest.py prep, the agent's own tool);
the live variant built on A (calibration.build / confirm.build_live_variant) is copied to C as a NEW directory
data/au_<tag>_live/, with bam/, prep.json and the reference shared from the published directory by symlink. Nothing
existing on C is changed; runs are named sa_au_<id tail> (runh_sa.sh accepts only sa_* names) and write only their own
out/ and runs/ entries. The stable remote id is that name; our own registry (state/confirm_c_registry.jsonl) records the
pid. One run at a time is the governor's job; the running agent's own C tests count as occupancy.
"""
import json
import re
import shlex
import subprocess
import time
from pathlib import Path

from . import AdapterRefused, LaunchUncertain
from .. import config as C
from .ctest import HOST, PRIORITY_LOAD, RD, SSH_OPTS, CTestAdapter, proc_pattern


class ConfirmCAdapter:
    pool = 'C'

    def __init__(self, timeout_s=300):
        self.timeout_s = timeout_s
        self.reg = C.STATE / 'confirm_c_registry.jsonl'
        self._ct = CTestAdapter()                          # occupancy / priority checks shared with the ctest adapter

    # ---- plumbing ---------------------------------------------------------------------------------------------------
    def _ssh(self, cmd, timeout=120):
        r = subprocess.run(['ssh'] + SSH_OPTS + [HOST, cmd], capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr

    def _rsync(self, src, dst, timeout=1800):
        e = 'ssh ' + ' '.join(shlex.quote(x) for x in SSH_OPTS)
        r = subprocess.run(['rsync', '-a', '-e', e, src, dst], capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            raise AdapterRefused(f'rsync {src} -> {dst}: {r.stderr.strip()[:200]}')

    def _registry(self):
        return [json.loads(x) for x in open(self.reg) if x.strip()] if self.reg.exists() else []

    def _entry(self, rid):
        return next((e for e in self._registry() if e['remote_id'] == rid), None)

    @staticmethod
    def live_tag(tag):
        return f'au_{tag[3:]}_live' if tag.startswith('sa_') else f'au_{tag}_live'

    # ---- contract -----------------------------------------------------------------------------------------------------
    def identities(self, plan):
        rc, out, _ = self._ssh(f'md5sum {RD}/h/sa_search.py {RD}/h/eng.py {RD}/h/runh_sa.sh 2>/dev/null | cut -c1-32')
        cal = plan.get('calibration') or {}
        return {'adapter': 'confirm_c', 'engine': 'GATK 4.5.0.0 (C harness)', 'harness_md5': out.split() if rc == 0 else [],
                'truth': 'RECOVERED key (live-only variant)', 'live_T': cal.get('live_T'),
                'variant_files': (cal.get('variant_manifest') or {}).get('files')}

    def external_busy(self):
        return self._ct.external_busy()

    def priority_busy(self, own=None):
        return self._ct.priority_busy(own=own)

    def lookup(self, rid):
        e = self._entry(rid)
        if e:
            return {'state': 'registered', 'pid': e['pid']}
        rc, out, _ = self._ssh(f'test -f {RD}/out/sa_{rid}.txt && echo OUT; pgrep -f "{proc_pattern("sa_" + rid)} " '
                               '>/dev/null && echo PROC; true')
        if 'OUT' in out or 'PROC' in out:
            return {'state': 'unregistered', 'evidence': out.split()}
        return None

    def prep(self, plan, local_variant):
        """Copy the live variant to C as a new directory; share bam/ and prep.json with the published directory."""
        cal = plan['calibration']
        tag = cal['tag']
        # the variant's own content names it on C: a changed variant never reuses an older directory
        import hashlib
        msha = hashlib.sha256(Path(local_variant, 'variant_manifest.json').read_bytes()).hexdigest()[:8]
        lt = f'{self.live_tag(tag)}_{msha}'
        rc, out, _ = self._ssh(f'test -f {RD}/data/{tag}/prep.json && test -d {RD}/data/{tag}/bam && echo OK; '
                               f'test -e {RD}/data/{lt} && echo EXISTS; true')
        if 'OK' not in out:
            raise AdapterRefused(f'the published data directory {RD}/data/{tag} is not prepped on C '
                                 f'(sa_ctest.py prep {plan["round_key"]})')
        if 'EXISTS' not in out:
            self._rsync(str(local_variant).rstrip('/') + '/', f'{HOST}:{RD}/data/.{lt}.part/')
            rc, out, err = self._ssh(f'cd {RD}/data && ln -s ../{tag}/bam .{lt}.part/bam && '
                                     f'cp -p {tag}/prep.json .{lt}.part/prep.json && mv .{lt}.part {lt} && echo DONE')
            if 'DONE' not in out:
                raise AdapterRefused(f'live variant setup on C failed: {(out + err)[-200:]}')
        return f'{RD}/data/{lt}'

    def launch(self, rid, plan):
        if (plan.get('mode') or '') not in ('CONFIRMATION', 'CALIBRATION'):
            raise AdapterRefused('confirm_c runs live-only variants: CONFIRMATION or CALIBRATION plans only')
        prior = self.lookup(rid)
        if prior:
            return prior
        cal = plan['calibration']
        local_variant = Path(plan['local_variant'])
        ddir = self.prep(plan, local_variant)
        name = f'sa_{rid}'
        seeds = local_variant.parent / f'seeds_{name}.json'
        seeds.write_text(json.dumps([{'params': cal['ours_cfg'], 'src': 'ours_live'}] if plan.get('kind') == 'calibration'
                                    else plan.get('seeds') or []))
        self._rsync(str(seeds), f'{HOST}:{ddir}/seeds_{name}.json')
        env = {'INV_SKIP_SEEDS': '1', 'INV_OBJ': 'score', 'INV_SCORERS': '4', 'INV_EXTRA_SEEDS': f'seeds_{name}.json'}
        if plan.get('kind') == 'calibration' or plan.get('seeds_only'):
            env['INV_SEEDS_ONLY'] = '1'
        hours = float(plan['resources']['hours'])
        inflight = int(plan['resources'].get('inflight', 4))
        envs = ' '.join(f'{k}={shlex.quote(v)}' for k, v in env.items())
        cmd = (f'cd {RD} && {envs} TMO={int(hours * 3600 + 600)} bash h/runh_sa.sh {name} {shlex.quote(cal["chrom"])} '
               f'{ddir} {name} {hours} {inflight}')
        try:
            rc, out, err = self._ssh(cmd, timeout=self.timeout_s)
        except subprocess.TimeoutExpired as e:
            raise LaunchUncertain(f'start timed out: {e}') from e
        m = re.search(r'started (\d+)', out)
        if rc != 0 or not m:
            again = self.lookup(rid)
            if again:
                return again
            raise AdapterRefused(f'the start failed: {(out + err).strip()[:300]}')
        e = {'remote_id': rid, 'name': name, 'pid': int(m.group(1)), 'data_dir': ddir, 'env': env,
             'start_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'exp_id': plan.get('exp_id')}
        C.STATE.mkdir(parents=True, exist_ok=True)
        with open(self.reg, 'a') as f:
            f.write(json.dumps(e) + '\n')
        return {'state': 'registered', 'pid': e['pid']}

    def status(self, rid):
        name = f'sa_{rid}'
        e = self._entry(rid)
        if e:
            rc, out, _ = self._ssh(f'ps -p {int(e["pid"])} -o args= 2>/dev/null')
            alive = rc == 0 and name in out
        else:
            rc, out, _ = self._ssh(f'pgrep -f "{proc_pattern(name)} " >/dev/null && echo PROC; test -f {RD}/out/{name}.txt '
                                   '&& echo OUT; true')
            if 'OUT' not in out and 'PROC' not in out:
                return {'state': 'missing', 'use': {}, 'detail': 'no registry line, no process, no log'}
            alive = 'PROC' in out
        rc, tail, _ = self._ssh(f'tail -n 30 {RD}/out/{name}.txt 2>/dev/null')
        start = time.mktime(time.strptime(e['start_utc'], '%Y-%m-%dT%H:%M:%SZ')) - time.timezone if e else None
        use = {'elapsed_h': (time.time() - start) / 3600.0} if start else {}
        if alive:
            return {'state': 'running', 'use': use, 'detail': (tail or '').strip().splitlines()[-1:]}
        return {'state': 'finished', 'use': use, 'detail': (tail or '').strip()[-300:]}

    def stop(self, rid):
        if not rid.startswith('au_'):
            raise AdapterRefused('stop() only ends this system\'s own runs')
        e = self._entry(rid)
        if e:
            self._ssh(f'ps -p {int(e["pid"])} -o args= | grep -q "sa_{rid}" && kill -TERM {int(e["pid"])}; true')

    def fetch(self, rid, dest):
        name = f'sa_{rid}'
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        got = {}
        for remote, local in ((f'{HOST}:{RD}/out/{name}.txt', 'harness.txt'),
                              (f'{HOST}:{RD}/runs/{name}/runs.jsonl', 'runs.jsonl'),
                              (f'{HOST}:{RD}/runs/{name}/summary.json', 'summary.json')):
            t = dest / local
            if not t.exists():
                try:
                    self._rsync(remote, str(t) + '.part')
                    Path(str(t) + '.part').rename(t)
                except AdapterRefused:
                    continue
            got[local] = str(t)
        return got


class DiscoveryCAdapter(ConfirmCAdapter):
    """DISCOVERY on C: the existing harness on the round's PUBLISHED data directory (data/sa_<hash8>, made by the agent's
    own `sa_ctest.py prep`), with the plan's objective (score, or cap with region false-call caps), sub-space (bounds,
    cats), random starts and seed configs -- the settings the agent's tool used to pass, under this loop's own run names,
    registry and records. Published truth guides it: its results are never deployable evidence."""

    def identities(self, plan):
        ids = super().identities(plan)
        ids.update(adapter='discovery_c', truth='PUBLISHED key (discovery only)')
        return ids

    def prep(self, plan, local_variant=None):
        tag = 'sa_' + plan['round_key'][6:14]
        rc, out, _ = self._ssh(f'test -f {RD}/data/{tag}/prep.json && test -d {RD}/data/{tag}/bam && echo OK; true')
        if 'OK' not in out:
            r = subprocess.run(['/mnt/work/venv/bin/python', str(C.SA_CTEST), 'prep', plan['round_key']],
                               capture_output=True, text=True, timeout=1800)
            if r.returncode != 0 or 'PREPPED' not in (r.stdout + r.stderr):
                raise AdapterRefused(f'prep failed: {(r.stdout + r.stderr).strip()[-300:]}')
        return f'{RD}/data/{tag}'

    def env_for(self, plan, name):
        ob = plan.get('objective_spec') or {'kind': 'score'}
        inflight = int(plan['resources'].get('inflight', 24))
        env = {'INV_SKIP_SEEDS': '1', 'INV_MULTI': '1', 'INV_SCORERS': str(max(4, min(12, inflight // 2)))}
        if ob['kind'] == 'match':
            # FIELD MATCH (Boris 11-17, option 1): the harness's own default objective -- the distance to the WINNER's
            # published call set (h/sa_search.py loss_to, TM = the field's best); its default starts (our live + DB
            # configs + 200 uniform random) unless the plan skips them; INV_MULTI only when asked
            env = {'INV_SCORERS': str(max(4, min(12, inflight // 2)))}
            if ob.get('multi'):
                env['INV_MULTI'] = '1'
            if plan.get('skip_default_seeds'):
                env['INV_SKIP_SEEDS'] = '1'
        elif ob['kind'] == 'cap':
            env.update(INV_OBJ='cap', INV_CAP_RS=str(float(ob['rs'])), INV_CAP_RI=str(float(ob['ri'])),
                       INV_CAP_LAMBDA=str(float(ob.get('lambda', 0.1))))
        else:
            env['INV_OBJ'] = 'score'
        if plan.get('random'):
            env['INV_RANDOM_SEEDS'] = str(int(plan['random']))
        if plan.get('bounds'):
            env['INV_BOUNDS'] = json.dumps(plan['bounds'])
        if plan.get('cats'):
            env['INV_CATS'] = json.dumps(plan['cats'])
        if plan.get('seeds'):
            env['INV_EXTRA_SEEDS'] = f'seeds_{name}.json'
        if plan.get('seeds_only'):
            env['INV_SEEDS_ONLY'] = '1'
        return env

    def launch(self, rid, plan):
        if (plan.get('mode') or '') != 'DISCOVERY':
            raise AdapterRefused('discovery_c runs DISCOVERY plans only')
        prior = self.lookup(rid)
        if prior:
            return prior
        ddir = self.prep(plan)
        name = f'sa_{rid}'
        if plan.get('seeds'):
            sp = C.EXPERIMENTS / plan['exp_id'] / f'seeds_{name}.json'
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_text(json.dumps([{'params': s['params'], 'src': str(s.get('src') or 'agent')[:40]}
                                      for s in plan['seeds']]))
            self._rsync(str(sp), f'{HOST}:{ddir}/seeds_{name}.json')
        env = self.env_for(plan, name)
        hours = float(plan['resources']['hours'])
        inflight = int(plan['resources'].get('inflight', 24))
        envs = ' '.join(f'{k}={shlex.quote(v)}' for k, v in env.items())
        chrom = json.loads((C.CTESTS / 'data' / ('sa_' + plan['round_key'][6:14]) / 'round.json').read_text())['chrom'] \
            if (C.CTESTS / 'data' / ('sa_' + plan['round_key'][6:14]) / 'round.json').exists() else plan['chrom']
        cmd = (f'cd {RD} && {envs} TMO={int(hours * 3600 + 1500)} bash h/runh_sa.sh {name} {shlex.quote(chrom)} '
               f'{ddir} {name} {hours} {inflight}')
        try:
            rc, out, err = self._ssh(cmd, timeout=self.timeout_s)
        except subprocess.TimeoutExpired as e:
            raise LaunchUncertain(f'start timed out: {e}') from e
        m = re.search(r'started (\d+)', out)
        if rc != 0 or not m:
            again = self.lookup(rid)
            if again:
                return again
            raise AdapterRefused(f'the start failed: {(out + err).strip()[:300]}')
        e = {'remote_id': rid, 'name': name, 'pid': int(m.group(1)), 'data_dir': ddir, 'env': env,
             'start_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'exp_id': plan.get('exp_id')}
        C.STATE.mkdir(parents=True, exist_ok=True)
        with open(self.reg, 'a') as f:
            f.write(json.dumps(e) + '\n')
        return {'state': 'registered', 'pid': e['pid']}


#: the pair's remote job (bash, on C): both arms side by side on the LIVE variant, then -- only after both have picked
#: on live scores -- the two picks scored on the PUBLISHED data directory (a seeds-only screen). The picks are made by
#: pick_<name>.py from the arms' own rows (best live score, earliest on ties), so no published value reaches them.
PAIR_SH = r"""#!/bin/bash
set -u
RD=/mnt/work/minos_worktree/inv_c
NAME=$1; LIVE=$2; PUB=$3; CHROM=$4; HOURS=$5; PER_ARM=$6; TMO_ARM=$7; RAND_B=${8:-0}; RAND_W=${9:-0}; FIRST=${10:-base}
cd $RD
start_run() {  # name datadir seeds hours inflight extra-env...
  local n=$1 d=$2 sd=$3 h=$4 inf=$5; shift 5
  env INV_SKIP_SEEDS=1 INV_OBJ=score INV_EXTRA_SEEDS=$sd "$@" bash h/runh_sa.sh $n $CHROM $d $n $h $inf \
    | sed -n 's/^started \([0-9]*\)$/\1/p'
}
# the arm started first alternates between pairs (FIRST): both of the first two null pairs had the SECOND-started
# arm end lower (-0.052, -0.061) -- a start-order edge must not sit on one side of every pair
if [ "$FIRST" = with ]; then
  PW=$(start_run ${NAME}_with $LIVE seeds_${NAME}_with.json $HOURS $PER_ARM INV_SCORERS=4 TMO=$TMO_ARM INV_RANDOM_SEEDS=$RAND_W)
  PB=$(start_run ${NAME}_base $LIVE seeds_${NAME}_base.json $HOURS $PER_ARM INV_SCORERS=4 TMO=$TMO_ARM INV_RANDOM_SEEDS=$RAND_B)
else
  PB=$(start_run ${NAME}_base $LIVE seeds_${NAME}_base.json $HOURS $PER_ARM INV_SCORERS=4 TMO=$TMO_ARM INV_RANDOM_SEEDS=$RAND_B)
  PW=$(start_run ${NAME}_with $LIVE seeds_${NAME}_with.json $HOURS $PER_ARM INV_SCORERS=4 TMO=$TMO_ARM INV_RANDOM_SEEDS=$RAND_W)
fi
echo "FIRST $FIRST"
echo "$(date -u +%H:%M:%SZ) ARMS base ${PB:-none} with ${PW:-none}"
if [ -z "$PB" ] || [ -z "$PW" ]; then kill -TERM $PB $PW 2>/dev/null; echo "ARM START FAILED"; exit 3; fi
while kill -0 $PB 2>/dev/null || kill -0 $PW 2>/dev/null; do sleep 10; done
echo "$(date -u +%H:%M:%SZ) ARMS DONE"
/mnt/work/venv/bin/python $LIVE/pick_${NAME}.py $RD/runs/${NAME}_base/runs.jsonl $RD/runs/${NAME}_with/runs.jsonl \
  $PUB/seeds_${NAME}_screen.json $LIVE/picks_${NAME}.json || { echo "PICK FAILED"; exit 4; }
PS=$(start_run ${NAME}_screen $PUB seeds_${NAME}_screen.json 0.5 2 INV_SCORERS=2 INV_SEEDS_ONLY=1 TMO=2400)
echo "$(date -u +%H:%M:%SZ) SCREEN ${PS:-none}"
[ -n "$PS" ] || { echo "SCREEN START FAILED"; exit 5; }
while kill -0 $PS 2>/dev/null; do sleep 5; done
echo "$(date -u +%H:%M:%SZ) PAIR DONE"
"""

PICK_PY = r"""import json, sys
def pick(path):
    rows = [json.loads(x) for x in open(path) if x.strip()]
    ok = [r for r in rows if r.get('kind') == 'vcf' and r.get('score') is not None and r.get('src') != 'ours']
    if not ok:
        sys.exit('no scored search row in ' + path)
    return max(ok, key=lambda r: (r['score'], -int(r.get('i') or 0)))
b, w = pick(sys.argv[1]), pick(sys.argv[2])
json.dump([{'params': b['params'], 'src': 'pick_base'}, {'params': w['params'], 'src': 'pick_with'}], open(sys.argv[3], 'w'))
json.dump({'base': {'i': b.get('i'), 'live_score': b['score'], 'params': b['params']},
           'with': {'i': w.get('i'), 'live_score': w['score'], 'params': w['params']}}, open(sys.argv[4], 'w'))
print('picked', b['score'], w['score'])
"""


class ReplayPairCAdapter(ConfirmCAdapter):
    """A REPLAY PAIR on C (replay.py), one remote job per pair (PAIR_SH): arms sa_<rid>_base / sa_<rid>_with side by
    side on the live variant for the same hours with half the in-flight share each, then sa_<rid>_screen scores the two
    live picks on the published data directory. The job's log is out/sa_<rid>_pair.txt and its pid the registry's;
    reconciliation finds that log or any of the three runs."""
    ARMS = ('base', 'with')
    RUNS = ('base', 'with', 'screen')

    def identities(self, plan):
        ids = super().identities(plan)
        ids.update(adapter='replay_pair_c', arms=list(self.ARMS), screen='published data directory, seeds-only')
        return ids

    def lookup(self, rid):
        e = self._entry(rid)
        if e:
            return {'state': 'registered', 'pid': e.get('pid')}
        chk = [f'test -f {RD}/out/sa_{rid}_pair.txt && echo OUT'] + \
              [f'pgrep -f "{proc_pattern(f"sa_{rid}_{a}")} " >/dev/null && echo PROC' for a in self.RUNS]
        rc, out, _ = self._ssh('; '.join(chk) + '; true')
        if 'OUT' in out or 'PROC' in out:
            return {'state': 'unregistered', 'evidence': out.split()}
        return None

    def launch(self, rid, plan):
        if plan.get('kind') != 'replay_pair' or plan.get('mode') != 'CONFIRMATION':
            raise AdapterRefused('replay_pair_c runs replay_pair CONFIRMATION plans only')
        prior = self.lookup(rid)
        if prior:
            return prior
        cal, rp = plan['calibration'], plan['replay']
        local_variant = Path(plan['local_variant'])
        live_dir = self.prep(plan, local_variant)
        pub_dir = f'{RD}/data/{cal["tag"]}'
        name = f'sa_{rid}'
        stage = local_variant.parent / 'pair_files'
        stage.mkdir(parents=True, exist_ok=True)
        for arm in self.ARMS:
            (stage / f'seeds_{name}_{arm}.json').write_text(json.dumps(rp['seeds'][arm]))
        (stage / f'pick_{name}.py').write_text(PICK_PY)
        (stage / f'pair_{name}.sh').write_text(PAIR_SH)
        self._rsync(str(stage).rstrip('/') + '/', f'{HOST}:{live_dir}/')
        hours = float(rp.get('arm_hours') or plan['resources']['hours'])
        per_arm = max(2, int(plan['resources'].get('inflight', 24)) // 2)
        import hashlib
        first = 'with' if int(hashlib.sha1(rid.encode()).hexdigest(), 16) % 2 else 'base'   # alternates across pairs
        # `cd X || exit; nohup ... &` -- NOT `cd X && nohup ... &`: that backgrounds the whole list in a subshell
        # whose stdout is the ssh channel and which waits for the job, so ssh hung until the pair ended (11-17 01:03Z)
        cmd = (f'cd {RD} || exit 3; nohup setsid bash {live_dir}/pair_{name}.sh {name} {live_dir} {pub_dir} '
               f'{shlex.quote(cal["chrom"])} {hours} {per_arm} {int(hours * 3600 + 900)} '
               f'{int((rp.get("random") or {}).get("base", 0))} {int((rp.get("random") or {}).get("with", 0))} '
               f'{first} '
               f'> {RD}/out/{name}_pair.txt 2>&1 < /dev/null & echo started $!')
        try:
            rc, out, err = self._ssh(cmd, timeout=self.timeout_s)
        except subprocess.TimeoutExpired as e:
            raise LaunchUncertain(f'start timed out: {e}') from e
        m = re.search(r'started (\d+)', out)
        if rc != 0 or not m:
            again = self.lookup(rid)
            if again:
                return again
            raise AdapterRefused(f'the pair job failed to start: {(out + err).strip()[:300]}')
        e = {'remote_id': rid, 'name': name, 'pid': int(m.group(1)), 'data_dir': live_dir, 'published_dir': pub_dir,
             'start_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'exp_id': plan.get('exp_id'),
             'per_arm_inflight': per_arm, 'arm_hours': hours, 'first_started': first}
        C.STATE.mkdir(parents=True, exist_ok=True)
        with open(self.reg, 'a') as f:
            f.write(json.dumps(e) + '\n')
        return {'state': 'registered', 'pid': e['pid']}

    def status(self, rid):
        name = f'sa_{rid}'
        e = self._entry(rid)
        if e:
            rc, out, _ = self._ssh(f'ps -p {int(e["pid"])} -o args= 2>/dev/null')
            alive = rc == 0 and name in out
        else:
            if self.lookup(rid) is None:
                return {'state': 'missing', 'use': {}, 'detail': 'no registry line, no job, no log'}
            rc, out, _ = self._ssh(f'pgrep -f "{proc_pattern(f"pair_{name}.sh")}" >/dev/null && echo PROC; true')
            alive = 'PROC' in out
        rc, tail, _ = self._ssh(f'tail -n 4 {RD}/out/{name}_pair.txt 2>/dev/null; true')
        start = time.mktime(time.strptime(e['start_utc'], '%Y-%m-%dT%H:%M:%SZ')) - time.timezone if e else None
        use = {'elapsed_h': (time.time() - start) / 3600.0} if start else {}
        if alive:
            return {'state': 'running', 'use': use, 'detail': (tail or '').strip().splitlines()[-1:]}
        done = 'PAIR DONE' in (tail or '')
        return {'state': 'finished' if done else 'failed', 'use': use, 'detail': (tail or '').strip()[-300:]}

    def stop(self, rid):
        if not rid.startswith('au_'):
            raise AdapterRefused('stop() only ends this system\'s own runs')
        e = self._entry(rid)
        kills = [f'ps -p {int(e["pid"])} -o args= | grep -q "sa_{rid}" && kill -TERM {int(e["pid"])}'] if e else \
            [f'pkill -TERM -f "{proc_pattern(f"pair_sa_{rid}.sh")}"']       # no registry line: the job by its script
        kills += [f'pkill -TERM -f "{proc_pattern(f"sa_{rid}_{a}")} "' for a in self.RUNS]
        self._ssh('; '.join(kills) + '; true')

    def fetch(self, rid, dest):
        dest = Path(dest)
        got = {}
        e = self._entry(rid) or {}
        items = [(f'{HOST}:{RD}/out/sa_{rid}_pair.txt', dest / 'pair.txt', 'pair.txt')]
        ddir = e.get('data_dir')
        if not ddir:                                  # no registry line (an uncertain launch): find the picks file
            rc, out, _ = self._ssh(f'ls -d {RD}/data/*/picks_sa_{rid}.json 2>/dev/null | head -1; true')
            ddir = str(Path(out.strip()).parent) if out.strip() else None
        if ddir:
            items.append((f'{HOST}:{ddir}/picks_sa_{rid}.json', dest / 'picks.json', 'picks.json'))
        for run in self.RUNS:
            name = f'sa_{rid}_{run}'
            for remote, local in ((f'{HOST}:{RD}/out/{name}.txt', 'harness.txt'),
                                  (f'{HOST}:{RD}/runs/{name}/runs.jsonl', 'runs.jsonl'),
                                  (f'{HOST}:{RD}/runs/{name}/summary.json', 'summary.json')):
                items.append((remote, dest / run / local, f'{run}/{local}'))
        for remote, t, key in items:
            t.parent.mkdir(parents=True, exist_ok=True)
            if not t.exists():
                try:
                    self._rsync(remote, str(t) + '.part')
                    Path(str(t) + '.part').rename(t)
                except AdapterRefused:
                    continue
            got[key] = str(t)
        return got


#: the coverage job (bash, on C): one harness run per area on the PUBLISHED data directory, side by side, each started by
#: its own launcher (cov_<name>_a<i>.sh: the area's bounds / categories / seeds / random draws), then waited for
COVER_SH = r"""#!/bin/bash
set -u
RD=/mnt/work/minos_worktree/inv_c
NAME=$1; PUB=$2; N=$3
cd $RD || exit 3
PIDS=""
for i in $(seq 0 $((N - 1))); do
  P=$(bash $PUB/cov_${NAME}_a$i.sh | sed -n 's/^started \([0-9]*\)$/\1/p')
  echo "$(date -u +%H:%M:%SZ) AREA $i ${P:-none}"
  if [ -z "$P" ]; then kill -TERM $PIDS 2>/dev/null; echo "AREA START FAILED"; exit 3; fi
  PIDS="$PIDS $P"
done
for p in $PIDS; do while kill -0 $p 2>/dev/null; do sleep 10; done; done
echo "$(date -u +%H:%M:%SZ) COVER DONE"
"""


class CoverageCAdapter(ConfirmCAdapter):
    """The COVERAGE TEST on C (coverage.py): every promising area of one revealed round searched side by side on the
    round's PUBLISHED data directory (DISCOVERY), one harness run per area (sa_<rid>_a<i>), one job per experiment
    (log out/sa_<rid>_cover.txt, pid in our registry). Reconciliation finds the job's log or any area run."""

    def identities(self, plan):
        ids = super().identities(plan)
        ids.update(adapter='coverage_c', truth='PUBLISHED key (discovery only)', areas=len(plan.get('areas') or ()))
        return ids

    def _runs(self, rid, plan=None, n=None):
        n = n if n is not None else len((plan or {}).get('areas') or ())
        return [f'sa_{rid}_a{i}' for i in range(n)]

    def lookup(self, rid):
        e = self._entry(rid)
        if e:
            return {'state': 'registered', 'pid': e.get('pid')}
        rc, out, _ = self._ssh(f'test -f {RD}/out/sa_{rid}_cover.txt && echo OUT; '
                               f'pgrep -f "{proc_pattern(f"sa_{rid}_a0")} " >/dev/null && echo PROC; true')
        if 'OUT' in out or 'PROC' in out:
            return {'state': 'unregistered', 'evidence': out.split()}
        return None

    def launch(self, rid, plan):
        if plan.get('kind') != 'coverage' or plan.get('mode') != 'DISCOVERY':
            raise AdapterRefused('coverage_c runs coverage DISCOVERY plans only')
        prior = self.lookup(rid)
        if prior:
            return prior
        pub = DiscoveryCAdapter.prep(self, plan)            # the round's published data directory (prepped if needed)
        name = f'sa_{rid}'
        areas = plan['areas']
        per = max(2, int(plan['resources'].get('inflight', 24)) // max(1, len(areas)))
        hours = float(plan.get('run_hours') or plan['resources']['hours'])
        stage = C.EXPERIMENTS / plan['exp_id'] / 'cover_files'
        stage.mkdir(parents=True, exist_ok=True)
        for i, a in enumerate(areas):
            run = f'{name}_a{i}'
            (stage / f'seeds_{run}.json').write_text(json.dumps(a['seeds']))
            env = {'INV_SKIP_SEEDS': '1', 'INV_OBJ': 'score', 'INV_SCORERS': '2', 'INV_EXTRA_SEEDS': f'seeds_{run}.json',
                   'INV_RANDOM_SEEDS': str(int(plan.get('random_per_area') or 0)),
                   'INV_BOUNDS': json.dumps(a['box']), 'INV_CATS': json.dumps(a['cats']),
                   'TMO': str(int(hours * 3600 + 900))}
            envs = ' '.join(f'{k}={shlex.quote(v)}' for k, v in env.items())
            (stage / f'cov_{name}_a{i}.sh').write_text(
                f'cd {RD} || exit 3\n{envs} bash h/runh_sa.sh {run} {shlex.quote(plan["chrom"])} {pub} {run} {hours} {per}\n')
        (stage / f'cover_{name}.sh').write_text(COVER_SH)
        self._rsync(str(stage).rstrip('/') + '/', f'{HOST}:{pub}/')
        cmd = (f'cd {RD} || exit 3; nohup setsid bash {pub}/cover_{name}.sh {name} {pub} {len(areas)} '
               f'> {RD}/out/{name}_cover.txt 2>&1 < /dev/null & echo started $!')
        try:
            rc, out, err = self._ssh(cmd, timeout=self.timeout_s)
        except subprocess.TimeoutExpired as e:
            raise LaunchUncertain(f'start timed out: {e}') from e
        m = re.search(r'started (\d+)', out)
        if rc != 0 or not m:
            again = self.lookup(rid)
            if again:
                return again
            raise AdapterRefused(f'the coverage job failed to start: {(out + err).strip()[:300]}')
        e = {'remote_id': rid, 'name': name, 'pid': int(m.group(1)), 'data_dir': pub, 'areas': len(areas),
             'start_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'exp_id': plan.get('exp_id'),
             'per_area_inflight': per, 'hours': hours}
        C.STATE.mkdir(parents=True, exist_ok=True)
        with open(self.reg, 'a') as f:
            f.write(json.dumps(e) + '\n')
        return {'state': 'registered', 'pid': e['pid']}

    def status(self, rid):
        name = f'sa_{rid}'
        e = self._entry(rid)
        if e:
            rc, out, _ = self._ssh(f'ps -p {int(e["pid"])} -o args= 2>/dev/null')
            alive = rc == 0 and name in out
        else:
            if self.lookup(rid) is None:
                return {'state': 'missing', 'use': {}, 'detail': 'no registry line, no job, no log'}
            rc, out, _ = self._ssh(f'pgrep -f "{proc_pattern(f"cover_{name}.sh")}" >/dev/null && echo PROC; true')
            alive = 'PROC' in out
        rc, tail, _ = self._ssh(f'tail -n 4 {RD}/out/{name}_cover.txt 2>/dev/null; true')
        start = time.mktime(time.strptime(e['start_utc'], '%Y-%m-%dT%H:%M:%SZ')) - time.timezone if e else None
        use = {'elapsed_h': (time.time() - start) / 3600.0} if start else {}
        if alive:
            return {'state': 'running', 'use': use, 'detail': (tail or '').strip().splitlines()[-1:]}
        return {'state': 'finished' if 'COVER DONE' in (tail or '') else 'failed', 'use': use,
                'detail': (tail or '').strip()[-300:]}

    def stop(self, rid):
        if not rid.startswith('au_'):
            raise AdapterRefused('stop() only ends this system\'s own runs')
        e = self._entry(rid)
        n = int((e or {}).get('areas') or 8)
        kills = ([f'ps -p {int(e["pid"])} -o args= | grep -q "sa_{rid}" && kill -TERM {int(e["pid"])}'] if e else
                 [f'pkill -TERM -f "{proc_pattern(f"cover_sa_{rid}.sh")}"'])
        kills += [f'pkill -TERM -f "{proc_pattern(r)} "' for r in self._runs(rid, n=n)]
        self._ssh('; '.join(kills) + '; true')

    def fetch(self, rid, dest):
        dest = Path(dest)
        e = self._entry(rid) or {}
        n = int(e.get('areas') or 0)
        if not n:                                     # no registry line: count the area logs on C
            rc, out, _ = self._ssh(f'ls {RD}/out/ 2>/dev/null | grep -c "^sa_{rid}_a[0-9]*\\.txt$"; true')
            n = int((out.strip() or '0').splitlines()[-1])
        got = {}
        items = [(f'{HOST}:{RD}/out/sa_{rid}_cover.txt', dest / 'cover.txt', 'cover.txt')]
        for i, run in enumerate(self._runs(rid, n=n)):
            for remote, local in ((f'{HOST}:{RD}/out/{run}.txt', 'harness.txt'),
                                  (f'{HOST}:{RD}/runs/{run}/runs.jsonl', 'runs.jsonl'),
                                  (f'{HOST}:{RD}/runs/{run}/summary.json', 'summary.json')):
                items.append((remote, dest / f'a{i}' / local, f'a{i}/{local}'))
        for remote, t, key in items:
            t.parent.mkdir(parents=True, exist_ok=True)
            if not t.exists():
                try:
                    self._rsync(remote, str(t) + '.part')
                    Path(str(t) + '.part').rename(t)
                except AdapterRefused:
                    continue
            got[key] = str(t)
        return got
