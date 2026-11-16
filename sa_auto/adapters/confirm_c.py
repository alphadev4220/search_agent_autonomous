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
        if ob['kind'] == 'cap':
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


class ReplayPairCAdapter(ConfirmCAdapter):
    """A REPLAY PAIR on C (replay.py): two arms of the harness on the round's live variant, started together and run
    side by side for the same hours with half the in-flight share each, so both see the same C conditions. Arm names
    sa_<rid>_base / sa_<rid>_with (runh_sa.sh accepts sa_* names); one registry line holds both pids. The stable remote
    id is <rid>; reconciliation finds either arm's log or process."""
    ARMS = ('base', 'with')

    def identities(self, plan):
        ids = super().identities(plan)
        ids.update(adapter='replay_pair_c', arms=list(self.ARMS))
        return ids

    def lookup(self, rid):
        e = self._entry(rid)
        if e:
            return {'state': 'registered', 'pids': e.get('pids')}
        names = [f'sa_{rid}_{a}' for a in self.ARMS]
        chk = '; '.join(f'test -f {RD}/out/{n}.txt && echo OUT; pgrep -f "{proc_pattern(n)} " >/dev/null && echo PROC'
                        for n in names)
        rc, out, _ = self._ssh(chk + '; true')
        if 'OUT' in out or 'PROC' in out:
            return {'state': 'unregistered', 'evidence': out.split()}
        return None

    def launch(self, rid, plan):
        if plan.get('kind') != 'replay_pair' or plan.get('mode') != 'CONFIRMATION':
            raise AdapterRefused('replay_pair_c runs replay_pair CONFIRMATION plans only')
        prior = self.lookup(rid)
        if prior:
            return prior
        cal = plan['calibration']
        local_variant = Path(plan['local_variant'])
        ddir = self.prep(plan, local_variant)
        hours = float(plan['resources']['hours'])
        per_arm = max(2, int(plan['resources'].get('inflight', 24)) // 2)
        pids = {}
        for arm in self.ARMS:
            name = f'sa_{rid}_{arm}'
            seeds = local_variant.parent / f'seeds_{name}.json'
            seeds.write_text(json.dumps(plan['replay']['seeds'][arm]))
            self._rsync(str(seeds), f'{HOST}:{ddir}/seeds_{name}.json')
            env = {'INV_SKIP_SEEDS': '1', 'INV_OBJ': 'score', 'INV_SCORERS': '4', 'INV_EXTRA_SEEDS': f'seeds_{name}.json'}
            envs = ' '.join(f'{k}={shlex.quote(v)}' for k, v in env.items())
            cmd = (f'cd {RD} && {envs} TMO={int(hours * 3600 + 900)} bash h/runh_sa.sh {name} '
                   f'{shlex.quote(cal["chrom"])} {ddir} {name} {hours} {per_arm}')
            try:
                rc, out, err = self._ssh(cmd, timeout=self.timeout_s)
            except subprocess.TimeoutExpired as e:
                raise LaunchUncertain(f'start of {arm} timed out: {e}') from e
            m = re.search(r'started (\d+)', out)
            if rc != 0 or not m:
                for p in pids.values():                       # never leave one arm running alone
                    self._ssh(f'kill -TERM {int(p)} 2>/dev/null; true')
                raise AdapterRefused(f'the {arm} arm failed to start: {(out + err).strip()[:300]}')
            pids[arm] = int(m.group(1))
        e = {'remote_id': rid, 'names': {a: f'sa_{rid}_{a}' for a in self.ARMS}, 'pids': pids, 'pid': pids['base'],
             'data_dir': ddir, 'start_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
             'exp_id': plan.get('exp_id'), 'per_arm_inflight': per_arm}
        C.STATE.mkdir(parents=True, exist_ok=True)
        with open(self.reg, 'a') as f:
            f.write(json.dumps(e) + '\n')
        return {'state': 'registered', 'pids': pids}

    def status(self, rid):
        e = self._entry(rid)
        alive = []
        for arm in self.ARMS:
            name = f'sa_{rid}_{arm}'
            if e and (e.get('pids') or {}).get(arm):
                rc, out, _ = self._ssh(f'ps -p {int(e["pids"][arm])} -o args= 2>/dev/null')
                if rc == 0 and name in out:
                    alive.append(arm)
            else:
                rc, out, _ = self._ssh(f'pgrep -f "{proc_pattern(name)} " >/dev/null && echo PROC; true')
                if 'PROC' in out:
                    alive.append(arm)
        if not e and not alive and self.lookup(rid) is None:
            return {'state': 'missing', 'use': {}, 'detail': 'no registry line, no process, no log'}
        start = time.mktime(time.strptime(e['start_utc'], '%Y-%m-%dT%H:%M:%SZ')) - time.timezone if e else None
        use = {'elapsed_h': (time.time() - start) / 3600.0} if start else {}
        if alive:
            return {'state': 'running', 'use': use, 'detail': f'arms running: {alive}'}
        rc, tail, _ = self._ssh('; '.join(f'tail -n 2 {RD}/out/sa_{rid}_{a}.txt 2>/dev/null' for a in self.ARMS) + '; true')
        return {'state': 'finished', 'use': use, 'detail': (tail or '').strip()[-300:]}

    def stop(self, rid):
        if not rid.startswith('au_'):
            raise AdapterRefused('stop() only ends this system\'s own runs')
        e = self._entry(rid)
        for arm, pid in ((e or {}).get('pids') or {}).items():
            self._ssh(f'ps -p {int(pid)} -o args= | grep -q "sa_{rid}_{arm}" && kill -TERM {int(pid)}; true')

    def fetch(self, rid, dest):
        dest = Path(dest)
        got = {}
        for arm in self.ARMS:
            name = f'sa_{rid}_{arm}'
            d = dest / arm
            d.mkdir(parents=True, exist_ok=True)
            for remote, local in ((f'{HOST}:{RD}/out/{name}.txt', 'harness.txt'),
                                  (f'{HOST}:{RD}/runs/{name}/runs.jsonl', 'runs.jsonl'),
                                  (f'{HOST}:{RD}/runs/{name}/summary.json', 'summary.json')):
                t = d / local
                if not t.exists():
                    try:
                        self._rsync(remote, str(t) + '.part')
                        Path(str(t) + '.part').rename(t)
                    except AdapterRefused:
                        continue
                got[f'{arm}/{local}'] = str(t)
        return got
