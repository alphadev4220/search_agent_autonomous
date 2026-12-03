"""THE C POLICY REPLAY, A's side (the policy loop's "Run on C"; Boris 2026-12-02 "okay" to the scaled screen).

A comparison = for every round of the plan, two ARMS (the incumbent policy and the candidate) of the miner's own search
on server C (c_side/replay_arm.py), from the SAME frozen live inputs, with EQUAL lanes and wall time; each arm picks by
live scores, its frozen pick is judged on the published key. C is ~4% of the fleet (18 lanes against 480), so:
  * BUDGET COUNTS scale with the lanes (x lanes / 480, never under a floor) -- a count whose share of a round's
    evaluations is what the policy sets (the seed total, a wave, staged / family row thresholds, trial caps, the
    supply's rate and window); a setting unset live scales from the code's default;
  * the MECHANISM's counts and all times are KEPT (follow-ups per parent, new roots, branches, batch sizes, minutes);
  * the REPLAY OVERRIDES switch off what only the live miner may do (remote lanes, the early start, submissions, the
    agent inbox, server scoring).
Every arm's settings are recorded with the scaled table, so the review sees exactly what ran. One arm at a time, only
while C is free of other work; an arm has a stable remote name (XPOL_<proposal>_<round>_<arm>) and is reconciled by it.

The frozen inputs of a round (prepare): rec/ = the recovered key the live round had (truth/<round>/), pub/ = the
published key (reveals/, read by the judge only), bam/ (bam_archive/), round.json (the live target estimate n_hat from
the improvement daemon's start record; t_true = the platform's), origins.json (the live round's own seeds: its restart
and history rows, the first restart row as the base), seedgen/ (the seed store's entries written before the round
started), base_settings.json (the live round's MINOS_* settings).
"""
import json
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path

from .. import config as C
from ..adapters import ctest as CT
from . import capture as CP

RC = '/mnt/work/minos_worktree/policy_replay'               # on C
PREP_VERSION = 2                                            # a round prepared by an older prepare() is prepared again
LIVE_LANES = 480
LANES = 18                                                  # C's 24 threads: 18 lanes + the search's own processes
WALL_MIN = 35.0
TIMEOUT_PAD_S = 1500                                        # the engine start, the judge, slack
TRUTH = Path(os.environ.get('SA_POLICY_TRUTH') or '/mnt/work/minos/truth')
BAMS = Path(os.environ.get('SA_POLICY_BAMS') or '/mnt/work/minos/bam_archive')
REVEAL_DIR = Path(os.environ.get('SA_POLICY_REVEAL_DIR') or '/mnt/work/minos/reveals')
SEEDGEN = Path(os.environ.get('SA_POLICY_SEEDGEN') or '/mnt/work/minos/seedgen')
REPO = Path(os.environ.get('SA_POLICY_REPO') or '/mnt/work/minos_subnet')

#: budget counts: setting -> (the code's default when unset live, the floor)
SCALE = {'MINOS_V2_SEEDGEN_N': (10000, 50), 'MINOS_V2_SUPPLY_RESTART_AGENT_SEEDS_MAX': (256, 8),
         'MINOS_V2_BRANCH_LANES': (64, 2),
         'MINOS_V2_SUPPLY_STAGED_MIN_ROWS': (200, 20), 'MINOS_V2_SUPPLY_STAGED_TRIAL_CAP': (320, 24),
         'MINOS_V2_SUPPLY_FAMILY_MIN_ROWS': (200, 20), 'MINOS_V2_SUPPLY_TARGET_RATE': (25.0, 1.0),
         'MINOS_V2_SUPPLY_WINDOW': (600, 40)}
#: a wave = the lanes
WAVE = ('MINOS_V2_ORIGIN_COUNT', 'MINOS_V2_SUPPLY_RESTART_N')
#: NOT scaled here: the lane table scales the SMAC3 / polish slots itself (declared x lanes / MINOS_V2_SMAC_LANES), so
#: MINOS_V2_SMAC_LANES and MINOS_V2_POLISH_LANES stay as live; the replay's lanes are LOCAL lanes
#: (MINOS_V2_MAX_GATK_LANES) and the large-table threshold is moved to them so the round keeps the live lane table.
#: Files of the miner's data folder the search reads that are not round-specific (copied from A into the overlay):
MINOS_FILES = ('v2_param_ranges_cache.json', 'v2_configspace_audit.json', 'calibration/parameter_ranges.json')
#: what only the live miner may do
OVERRIDES = {'MINOS_V2_EARLY_START': '0', 'MINOS_EARLY_SUBMIT': '0', 'MINOS_V2_SUPPLY_AGENT': '0',
             'MINOS_V2_SUPPLY_RESTART_AGENT_SEEDS': '0', 'MINOS_V2_REMOTE_SCORE': '0', 'MINOS_V2_LANE_ENGINE_HOSTS': '',
             'MINOS_V2_REMOTE_HOST': '', 'MINOS_V2_REMOTE_LANES': '0', 'MINOS_V2_REMOTE_LANES_2': '0',
             'MINOS_V2_REMOTE_LANES_3': '0', 'MINOS_V2_REMOTE_LANES_4': '0', 'MINOS_V2_REMOTE_LANES_5': '0',
             'MINOS_V2_REMOTE_LANES_6': '0', 'MINOS_V2_C_SUBMIT_BAND': '0', 'MINOS_V2_SCORE_PROCS': '0',
             'MINOS_V2_SUPPLY_CORES': '6', 'MINOS_V2_SUPPLY_SMAC_PROCS': '2', 'MINOS_V2_SUPPLY_SMAC_RF_THREADS': '1',
             'MINOS_REMOTE_RECOVER': '0'}


def arm_settings(base, lanes=LANES, policy=None, n_hat=None):
    """-> (settings, record): the live round's MINOS_* settings, the budget counts scaled to `lanes`, the replay
    overrides (local lanes, the live lane table, the live target estimate n_hat as the round's fixed price), then the
    arm's policy (the candidate's change; None for the incumbent)."""
    r = float(lanes) / LIVE_LANES
    s = {k: str(v) for k, v in dict(base or {}).items() if k.startswith('MINOS_')}
    scaled = {}
    for k, (dflt, floor) in SCALE.items():
        raw = s.get(k)
        try:
            v = float(raw) if raw not in (None, '') else float(dflt)
        except ValueError:
            continue
        new = max(float(floor), v * r)
        new = new if isinstance(dflt, float) else int(round(new))
        s[k] = str(new)
        scaled[k] = [raw if raw not in (None, '') else f'(default {dflt})', s[k]]
    for k in WAVE:
        scaled[k] = [s.get(k), str(int(lanes))]
        s[k] = str(int(lanes))
    s.update(OVERRIDES)
    s['MINOS_V2_SCORING_SLOTS'] = str(int(lanes))
    s['MINOS_V2_MAX_GATK_LANES'] = str(int(lanes))
    s['MINOS_V2_LARGE_LANE_THRESHOLD'] = str(int(lanes))
    if n_hat:
        s['MINOS_INJECTED_COUNT'] = f'{float(n_hat):g}'      # the live round's fp price, an override (never saved)
    pol = {k: str(v) for k, v in dict(policy or {}).items()}
    s.update(pol)
    return s, {'lanes': int(lanes), 'scale': round(r, 6), 'scaled': scaled, 'overrides': dict(OVERRIDES),
               'policy': pol, 'kept': 'the mechanism counts (follow-ups per parent, new roots, branches, batches) and all times'}


def origins_from_trials(round_key):
    """{'base': cfg, 'origins': [[name, cfg], ...]}: the live round's restart and history rows in launch order; the first
    restart row is the base (the seeds list starts with BASE)."""
    path = CP.SMAC3 / round_key / 'trials.jsonl'
    rows = {}
    with open(path) as f:
        for ln in f:
            if '"restart"' not in ln and '"history"' not in ln:
                continue
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if r.get('generator') not in ('restart', 'history') or not r.get('params'):
                continue
            cid = r.get('config_id')
            t = r.get('start_ts') or r.get('ts') or 0
            if cid not in rows or t < rows[cid][0]:
                rows[cid] = (t, r['generator'], dict(r['params']))
    order = sorted(rows.values(), key=lambda x: x[0])
    restart = [x for x in order if x[1] == 'restart']
    if not restart:
        raise ValueError(f'{round_key}: no restart rows in its trial store')
    base = restart[0][2]
    out = [[f'R{i}', c] for i, (_t, _g, c) in enumerate(restart[1:], 1)]
    out += [[f'H{i}', c] for i, (_t, g, c) in enumerate([x for x in order if x[1] == 'history'], 1)]
    return {'base': base, 'origins': out}


def seedgen_snapshot(before_ts, dest):
    """The seed store's entries written before the round started, copied to dest (the replay never sees the round
    itself or anything after it)."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    n = 0
    for p in sorted(SEEDGEN.glob('round_*.json')):
        if p.stat().st_mtime < before_ts:
            shutil.copy2(p, dest / p.name)
            n += 1
    return n


def _grep(commit, pat):
    r = subprocess.run(['git', '-C', str(REPO), 'grep', '-q', '-F', pat, commit, '--', 'scripts', 'utils'],
                       capture_output=True, text=True)
    return r.returncode == 0


def has_consumer(commit, key):
    """Does the code at `commit` read the setting `key`? Its literal name, or a name BUILT from a prefix and a key the
    code knows -- e.g. _num(env, 'MINOS_V2_SUPPLY_RESTART_' + k.upper(), ...) over restart.DEFAULTS' 'stall_min'."""
    if _grep(commit, key):
        return True
    parts = key.split('_')
    for i in range(len(parts) - 1, 2, -1):
        prefix, rest = '_'.join(parts[:i]) + '_', '_'.join(parts[i:]).lower()
        if (_grep(commit, f"'{prefix}' +") or _grep(commit, f'"{prefix}" +')) and \
                (_grep(commit, f"'{rest}'") or _grep(commit, f'"{rest}"')):
            return True
    return False


def _ssh(cmd, timeout=120, inp=None):
    r = subprocess.run(['ssh'] + CT.SSH_OPTS + [CT.HOST, cmd], capture_output=True, text=True, timeout=timeout, input=inp)
    return r.returncode, r.stdout, r.stderr


def _rsync(src, dst, timeout=1800):
    r = subprocess.run(['rsync', '-a', '-e', 'ssh ' + ' '.join(CT.SSH_OPTS), str(src), f'{CT.HOST}:{dst}'],
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f'rsync {src} -> {dst}: {r.stderr.strip()[:300]}')


def prepare(round_id, log=print):
    """The round's frozen live inputs on C (once): -> (C data dir, round.json)."""
    md = CP.manifest_dir(round_id)
    start = json.loads((md / 'start.json').read_text())
    rk = start['round_key']
    tag = rk[6:14]
    cdir = f'{RC}/data/{tag}'
    rc, out, _ = _ssh(f'cat {cdir}/prep.json 2>/dev/null')
    if rc == 0 and out.strip():
        try:
            prep = json.loads(out)
            if prep.get('v') == PREP_VERSION and (prep.get('published_key') or not _harvested(start, round_id)):
                return cdir, prep                   # prepared again once the published key has been harvested
        except ValueError:
            pass
    stage = C.ROOT / 'policy' / 'replay_data' / tag
    if stage.exists():
        shutil.rmtree(stage)
    (stage / 'rec').mkdir(parents=True)
    (stage / 'pub').mkdir(parents=True)
    for f in ('truth.vcf.gz', 'truth.vcf.gz.tbi', 'mutations.vcf.gz', 'mutations.vcf.gz.tbi'):
        shutil.copy2(TRUTH / rk / f, stage / 'rec' / f)
    rev = None
    for ln in open(CP.REVEALS):
        e = json.loads(ln)
        if e.get('region') == start['region'] and abs(CP.t_of(e['round_id']) - CP.t_of(round_id)) < 60:
            rev = e
    if rev is not None:                          # the published key judges a pick; a smoke run needs none
        for f in ('truth.vcf.gz', 'truth.vcf.gz.tbi', 'mutations.vcf.gz', 'mutations.vcf.gz.tbi'):
            shutil.copy2(Path(rev['dir']) / f, stage / 'pub' / f)
    chrom = start['region'].split(':')[0]
    rj = {'round_key': rk, 'round_id': round_id, 'region': start['region'], 'chrom': chrom, 'donor': start.get('donor'),
          'n_hat': float((start.get('denominator') or {}).get('n_hat')),
          't_true': float(rev['scored_targets']) if rev is not None else None,
          't_source': 'n_hat: the live estimate (improvement daemon start.json); t_true: the platform (judge only)'}
    (stage / 'round.json').write_text(json.dumps(rj, indent=1, sort_keys=True))
    (stage / 'origins.json').write_text(json.dumps(origins_from_trials(rk)))
    n_store = seedgen_snapshot(CP.t_of(round_id), stage / 'seedgen')
    base = {k: v for k, v in (start.get('settings') or {}).items() if k.startswith('MINOS_')}
    (stage / 'base_settings.json').write_text(json.dumps(base, indent=1, sort_keys=True))
    for f in MINOS_FILES:
        src = Path('/mnt/work/minos') / f
        if src.exists():
            (stage / 'minos_files' / Path(f).parent).mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, stage / 'minos_files' / f)
    bam = BAMS / rk / 'input.bam'
    if not (bam.exists() and Path(str(bam) + '.bai').exists()):
        raise RuntimeError(f'{rk}: the round BAM is not in the archive')
    rc, _o, err = _ssh(f'mkdir -p {cdir}/bam /mnt/work/minos_worktree/inv_c/datasets_A/reference/{chrom}')
    if rc != 0:
        raise RuntimeError(f'C: {err.strip()[:200]}')
    _rsync(str(stage) + '/', cdir + '/')
    _rsync(bam, f'{cdir}/bam/input.bam')
    _rsync(str(bam) + '.bai', f'{cdir}/bam/input.bam.bai')
    _rsync(str(REPO / 'datasets' / 'reference' / chrom) + '/', f'/mnt/work/minos_worktree/inv_c/datasets_A/reference/{chrom}/')
    prep = dict(rj, seedgen_entries=n_store, prepared=time.time(), v=PREP_VERSION, published_key=rev is not None)
    _ssh(f'cat > {cdir}/prep.json', inp=json.dumps(prep))
    log(f'prepared {rk} on C: {cdir} (store {n_store} entries, n_hat {rj["n_hat"]:g}, t_true '
        + (f'{rj["t_true"]:g}' if rj['t_true'] is not None else 'not harvested yet') + ')')
    return cdir, prep


def key_harvested(round_id):
    """Is the round's PUBLISHED key harvested (reveals manifest; ~72-84 min after the round ends)? A screen is judged
    on it, so a screen arm never launches before it (Boris 2026-12-03 "yes, fix it": PC_05be9278's screen ran both
    arms on the 03:54 round at 05:30Z, its key came at 06:24Z, and neither frozen pick could be judged)."""
    try:
        start = json.loads((CP.manifest_dir(round_id) / 'start.json').read_text())
    except (OSError, ValueError):
        return False
    return _harvested(start, round_id)


def _harvested(start, round_id):
    try:
        for ln in open(CP.REVEALS):
            e = json.loads(ln)
            if e.get('region') == start.get('region') and abs(CP.t_of(e['round_id']) - CP.t_of(round_id)) < 60:
                return True
    except (OSError, ValueError):
        return False
    return False


def c_free(own=None):
    """(free, why): no other policy-replay arm or C search harness running, and C's load under the priority threshold."""
    rc, out, _ = _ssh("ps -eo args= | grep -E 'policy_replay/h/replay_arm.py|inv_c/h/(sa_search|area_search|capsearch|"
                      "invsearch)\\.py' | grep -v grep; cat /proc/loadavg")
    if rc != 0:
        return False, 'C unreachable'
    lines = [x for x in out.strip().splitlines() if x.strip()]
    load1 = float(lines[-1].split()[0]) if lines else 99.0
    others = [x for x in lines[:-1] if not (own and own in x)]
    if others:
        return False, f'C is running other search work ({len(others)} process(es))'
    if not own and load1 > CT.PRIORITY_LOAD:
        return False, f'C load {load1:.1f} (priority work above {CT.PRIORITY_LOAD})'
    return True, f'C load {load1:.1f}'


def launch(name, cdir, chrom, settings, lanes, wall_min, seed, tree):
    rc, _o, err = _ssh(f'mkdir -p {RC}/runs && cat > {RC}/runs/{name}.settings.json', inp=json.dumps(settings))
    if rc != 0:
        raise RuntimeError(f'C: {err.strip()[:200]}')
    tmo = int(wall_min * 60 + TIMEOUT_PAD_S)
    args = ['--data', cdir, '--arm', name, '--settings', f'{RC}/runs/{name}.settings.json', '--lanes', str(lanes),
            '--wall-min', str(wall_min), '--out', f'{RC}/runs/{name}', '--seed', str(seed)]
    cmd = f'bash {RC}/h/run_arm.sh {name} {shlex.quote(tree)} {chrom} {tmo} -- ' + ' '.join(shlex.quote(a) for a in args)
    rc, out, err = _ssh(cmd, timeout=120)
    if rc != 0 or 'started' not in out:
        raise RuntimeError(f'launch {name}: {(out + err).strip()[:300]}')
    return out.strip()


def status(name):
    """The arm's state on C as one JSON line (status.json is written indented): its state and progress, the wrapper's
    exit code, whether its process is alive, and whether it ever existed. Not alive and neither done nor failed:
    'died' when its run directory exists, 'missing' when it was never launched."""
    d = f'{RC}/runs/{name}'
    cmd = (f"python3 - {shlex.quote(d)} <<'PYEOF'\n"
           "import json, os, sys\n"
           "d = sys.argv[1]\n"
           "try:\n    out = json.load(open(d + '/status.json'))\nexcept Exception:\n    out = {}\n"
           "out.pop('trace', None)\n"
           "try:\n    out['rc'] = open(d + '/rc').read().strip() or None\nexcept Exception:\n    out['rc'] = None\n"
           "alive = False\n"
           "try:\n    os.kill(int(open(d + '/pid').read().strip()), 0)\n    alive = True\nexcept Exception:\n    pass\n"
           "out['alive'] = alive\n"
           "out['_found'] = os.path.isdir(d)\n"
           "print(json.dumps(out))\n"
           "PYEOF")
    rc, out, _ = _ssh(cmd)
    try:
        st = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {'state': 'unknown', 'why': 'status unreadable', 'alive': False, 'rc': None}
    found = bool(st.pop('_found', False))
    if not st.get('alive') and st.get('state') not in ('done', 'failed'):
        st['state'] = 'died' if found else 'missing'
    return st


def fetch(name):
    rc, out, _ = _ssh(f'cat {RC}/runs/{name}/result.json')
    if rc != 0:
        raise RuntimeError(f'{name}: no result.json')
    return json.loads(out)


def marker_regex(marker):
    """A marker as the proposer writes it -- often the code's f-string with {placeholders} -- as a regex: the literal
    text escaped, every {...} any run of characters."""
    import re
    parts = re.split(r'\{[^{}]*\}', str(marker))
    return '.+?'.join(re.escape(p) for p in parts)


def log_checks(name, marker=None):
    """An arm's log: its error lines (tracebacks, source faults, sources that did not start) and whether the marker
    (a line the mechanism writes when it fires; {placeholders} match anything) appears; fired None when none named."""
    import re
    rc, out, _ = _ssh(f"grep -aE 'Traceback|\\] [a-z_0-9]+ fault \\(|not started \\(|FAILED' {RC}/runs/{name}/log.txt "
                      "| head -20")
    errors = [x.strip()[:300] for x in out.splitlines() if x.strip()]
    fired, hits = None, []
    if marker:
        lit = re.split(r'\{[^{}]*\}', str(marker))[0][:60] or str(marker)[:60]
        rc2, out2, _ = _ssh(f'grep -aF {shlex.quote(lit)} {RC}/runs/{name}/log.txt | head -50')
        rx = re.compile(marker_regex(marker))
        hits = [x.strip()[:300] for x in out2.splitlines() if rx.search(x)]
        fired = bool(hits)
    return {'errors': errors, 'fired': fired, 'fired_lines': hits[:5]}


def stop(name):
    _ssh(f'p=$(cat {RC}/runs/{name}/pid 2>/dev/null) && kill -TERM -- -$(ps -o pgid= -p $p | tr -d " ") 2>/dev/null; true')


class PolicyReplay:
    """The graph's run_c: a plan's arms, one at a time on C, reconciled by their stable names; state in
    policy/replays/<exp_id>.json. -> {'state': 'running'|'waiting'|'done'|'failed', ...}"""

    def __init__(self, tree, lanes=LANES, wall_min=WALL_MIN, seed=1234, log=print, budget=None):
        self.tree, self.lanes, self.wall_min, self.seed, self.log = tree, int(lanes), float(wall_min), int(seed), log
        self.commit = Path(tree).name                       # trees/<commit> on C, the same commit in A's repository
        self.budget = budget                                # cbudget.CBudget: the governor's reservation (None: tests)

    def no_consumer(self, env):
        """The candidate's settings that the replay tree's code never reads (a candidate must run the code it names)."""
        return [k for k in env if not has_consumer(self.commit, k)]

    def _path(self, exp_id):
        return C.ROOT / 'policy' / 'replays' / f'{exp_id}.json'

    def __call__(self, plan):
        if plan.get('tree') and plan['tree'] != self.tree:    # a built code change: the builder's tree on C
            return PolicyReplay(plan['tree'], self.lanes, self.wall_min, self.seed, self.log,
                                budget=self.budget)(dict(plan, tree=None))
        p = self._path(plan['exp_id'])
        st = json.loads(p.read_text()) if p.exists() else None
        if st is None:
            rounds = []
            for rk in plan['rounds']:
                cap = CP.captures_dir() / f'{rk}.json'
                if not cap.exists():
                    return {'state': 'failed', 'why': f'{rk}: not a captured round'}
                rounds.append(json.loads(cap.read_text())['round_id'])
            kind = plan.get('kind') or 'screen'
            sides = ('incumbent', 'candidate') if kind == 'screen' else ('candidate',)
            arms = [{'name': f'{plan["exp_id"]}_{CP_rk(rid)}_{a[:3]}', 'round_id': rid, 'arm': a, 'state': 'queued'}
                    for rid in rounds for a in sides]
            wall = self.wall_min if kind == 'screen' else float((plan.get('smoke') or {}).get('wall_min') or 15.0)
            st = {'exp_id': plan['exp_id'], 'kind': kind, 'arms': arms, 'lanes': self.lanes, 'wall_min': wall,
                  'tree': self.tree, 'created': time.time(), 'smoke': plan.get('smoke')}
            CP.write_json_atomic(p, st)
        for a in st['arms']:
            if a['state'] == 'running':
                s = status(a['name'])
                a['last'] = {k: s.get(k) for k in ('state', 'evaluations', 'best_live', 'why', 'rc')}
                if s.get('state') == 'done':
                    a['result'], a['state'] = fetch(a['name']), 'done'
                    a['checks'] = log_checks(a['name'], (st.get('smoke') or {}).get('marker'))
                    self.log(f'{a["name"]}: done, published {a["result"]["pick"].get("published_score")}')
                elif s.get('state') in ('failed', 'died', 'missing'):
                    if not a.get('retried'):                # one more attempt under a new name (infrastructure)
                        a.update(retried=a['name'], name=a['name'] + '_r2', state='queued',
                                 first_failure=s.get('why') or s.get('state'))
                    else:
                        a['state'], a['why'] = 'failed', s.get('why') or s.get('state')
                CP.write_json_atomic(p, st)
                if a['state'] == 'running':
                    return {'state': 'running', 'why': f'{a["name"]} {s.get("state")}'}
        failed = [a for a in st['arms'] if a['state'] == 'failed']
        if failed:
            self._release(plan['exp_id'], 'failed')
            return {'state': 'failed', 'why': '; '.join(f'{a["name"]}: {a.get("why")}' for a in failed)[:500]}
        nxt = next((a for a in st['arms'] if a['state'] == 'queued'), None)
        if nxt is None:
            self._release(plan['exp_id'], 'done')
            return {'state': 'done', 'result': self.result(plan, st)}
        known = status(nxt['name'])                 # reconcile: launched before a crash lost the record
        if known.get('state') not in (None, 'missing'):
            nxt['state'], nxt['launched'] = 'running', time.time()
            CP.write_json_atomic(p, st)
            return {'state': 'running', 'why': f'reconciled {nxt["name"]} ({known.get("state")})'}
        bad = self.no_consumer((plan.get('candidate') or {}).get('env_change') or {})
        if bad:
            return {'state': 'failed', 'why': f'the replay tree {self.commit} has no consumer of {bad}'}
        if (st.get('kind') or 'screen') == 'screen':
            waiting = [a['round_id'] for a in st['arms'] if a['state'] == 'queued' and not key_harvested(a['round_id'])]
            if waiting:
                return {'state': 'waiting', 'why': f'the published key of {sorted(set(waiting))[0]} is not harvested yet '
                                                   '(about 80 min after its round): a screen is judged on it'}
        free, why = c_free()
        if not free:
            return {'state': 'waiting', 'why': why}
        if self.budget is not None and not self.budget.holds(plan['exp_id']):
            from .cbudget import replay_hours
            left = [a for a in st['arms'] if a['state'] == 'queued']
            hours = replay_hours(len(left), st['wall_min'])
            rid, rwhy = self.budget.reserve(plan['exp_id'], hours, self.lanes)
            if rid is None:
                return {'state': 'waiting', 'why': f'C budget: {rwhy}'}
            st['reservation'] = {'id': rid, 'hours': round(hours, 3), 'at': time.time()}
            CP.write_json_atomic(p, st)
        cdir, prep = prepare(nxt['round_id'], log=self.log)
        base = json.loads(_ssh_cat(f'{cdir}/base_settings.json'))
        policy = None if nxt['arm'] == 'incumbent' else dict(plan['candidate'].get('env_change') or {})
        if st.get('kind') == 'smoke' and policy is not None:
            policy.update((st.get('smoke') or {}).get('overrides') or {})    # what makes it fire in the short window
        settings, rec = arm_settings(base, self.lanes, policy, n_hat=prep.get('n_hat'))
        nxt['settings_record'] = rec
        launch(nxt['name'], cdir, prep['chrom'], settings, self.lanes, st['wall_min'], self.seed, self.tree)
        nxt['state'], nxt['launched'] = 'running', time.time()
        CP.write_json_atomic(p, st)
        return {'state': 'running', 'why': f'launched {nxt["name"]}'}

    def _release(self, exp_id, why):
        if self.budget is not None:
            try:
                self.budget.release(exp_id, why)
            except Exception as e:  # noqa: BLE001 -- a release failure never loses the result
                self.log(f'{exp_id}: release failed: {type(e).__name__}: {e}')

    def result(self, plan, st):
        if st.get('kind') == 'smoke':
            a = st['arms'][0]
            r = a.get('result') or {}
            ck = log_checks(a['name'], (st.get('smoke') or {}).get('marker'))     # fresh: the rule may have changed
            a['checks'] = ck
            return {'kind': 'smoke', 'round': a['round_id'], 'ok': not ck.get('errors'), 'fired': ck.get('fired'),
                    'fired_lines': ck.get('fired_lines'),
                    'marker': (st.get('smoke') or {}).get('marker'), 'errors': ck.get('errors'),
                    'evaluations': r.get('evaluations'), 'pick': r.get('pick'), 'minute5': r.get('minute5'),
                    'lanes': st['lanes'], 'wall_min': st['wall_min'], 'tree': st['tree'],
                    'settings_record': a.get('settings_record')}
        by = {}
        for a in st['arms']:
            r = a.get('result') or {}
            by.setdefault(a['round_id'], {})[a['arm']] = r
        rounds = []
        for rid, d in by.items():
            i, c = d.get('incumbent') or {}, d.get('candidate') or {}
            rounds.append({'round': rid, 'incumbent': (i.get('pick') or {}).get('published_score'),
                           'candidate': (c.get('pick') or {}).get('published_score'),
                           'incumbent_live': (i.get('pick') or {}).get('live_score_search'),
                           'candidate_live': (c.get('pick') or {}).get('live_score_search'),
                           'incumbent_minute5': i.get('minute5'), 'candidate_minute5': c.get('minute5'),
                           'evaluations': [i.get('evaluations'), c.get('evaluations')]})
        return {'rounds': rounds, 'lanes': st['lanes'], 'wall_min': st['wall_min'], 'tree': st['tree'],
                'scale': round(st['lanes'] / LIVE_LANES, 6),
                'settings_records': {a['name']: a.get('settings_record') for a in st['arms']}}


def _ssh_cat(path):
    rc, out, err = _ssh(f'cat {path}')
    if rc != 0:
        raise RuntimeError(f'C: cannot read {path}: {err.strip()[:200]}')
    return out


def CP_rk(round_id):
    """The round key's 8-character tag of a captured round."""
    for p in CP.captures_dir().glob('round_*.json'):
        try:
            c = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if c.get('round_id') == round_id:
            return c['round_key'][6:14]
    raise KeyError(round_id)
