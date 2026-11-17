"""REPLAY PAIRS: is a rule's contribution worth it on a round it never saw? (Boris 2026-11-16 "yes": a rule is proven
only by replays that close the gap.)

One pair = two arms of the C harness on the round's LIVE VARIANT (recovered key, live T: only what we knew live), run
side by side (same start time, same hours, same in-flight share, same RNG seed), each choosing its final by LIVE score:
    base  the live search's knowledge at the moment the rule's first proposal of the round was taken: the top
          BASE_K distinct scored live configs finished before it (the then-champion included)
    with  base + that proposal's configs, exactly as the live miner evaluated them
Only after both choices are the two picks scored on the PUBLISHED key: a seeds-only screen of the two configs on the
round's published data directory (the recovered key is not the published one record for record -- its mutations file is
the whole insertion pool, and a few truth records differ -- so the class counts cannot be carried over).
gain = published(with) - published(base); the gap to the winner is reported.
A NULL pair (rule None) runs base against base: the spread of null gains is the noise a real gain must clear.

"A round it never saw": the round started after the rule's current version was written (its creation or last edit),
so the rule cannot have been fitted to it. Only the rule's FIRST proposal in the round is used: later proposals were
written from later live champions, which would leak the live search's later knowledge into the 'with' arm.

Records go to the agent's knowledge (REPLAYS, append-only JSONL) where its study step reads them; this module never
edits the agent's rules.
"""
import datetime
import json
import math
from pathlib import Path

from . import config as C
from . import evidence as EV
from . import scoring
from .confirm import choose_final

SMAC3 = Path('/mnt/work/minos/smac3')
TRUTH = Path('/mnt/work/minos/truth')
BASE_K = 50
REPLAYS = C.SA_HOME / 'knowledge' / 'replays.jsonl'
NULL_MIN = 2                       # null pairs before any rule pair is judged
THR_FLOOR = 0.02                   # a gain under 0.02 points is never called real
THR_MULT = 1.5                     # x the largest null |gain|


# ---- the three jobs (Boris 2026-11-17 "ok"): each has its own record, status and replay test ------------------------
JOBS = ('opening', 'refinement', 'seeds')
JOB_ORDER = {'seeds': 0, 'opening': 1, 'refinement': 2}     # the replay queue's order of jobs
#: restart-seed pairs run at 1/8 of the live start count: the live restart starts N = 384 configs, up to 256 of them the
#: agent's seeds and the rest uniform random; on C an arm starts SEED_STARTS with the same agent share
LIVE_STARTS, SEED_STARTS = 384, 48


def job_of_kind(kind):
    """The digest's proposal kind -> its job: the opening, restart seeds, or refinement (everything proposed in-round)."""
    return 'opening' if kind == 'opening' else 'seeds' if kind == 'seeds' else 'refinement'


# ---- the arms ------------------------------------------------------------------------------------------------------
def first_proposal(round_key, rule, job=None, digest=None):
    """The rule's first proposal of the round (of `job`, classified by the round digest's proposal kinds):
    (prop id, its agent.jsonl 'taken' line) or (None, None). For 'seeds': the seeds that started a search (s<NN>)."""
    if job == 'seeds':
        for sd in sorted((digest or {}).get('seeded') or [], key=lambda x: int(x.get('search') or 0)):
            if sd.get('rule') == rule:
                return f's{int(sd["search"]):02d}', sd
        return None, None
    kinds = {g.get('prop'): job_of_kind(g.get('kind')) for g in (digest or {}).get('agent') or []}
    p = SMAC3 / round_key / 'agent.jsonl'
    if not p.exists():
        return None, None
    for ln in open(p):
        try:
            e = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if e.get('event') == 'taken' and e.get('rule') == rule and (job is None or kinds.get(e['id']) == job):
            return e['id'], e
    return None, None


def seed_arm_seeds(round_key, rule, prop, starts=SEED_STARTS):
    """A RESTART-SEED pair: both arms are a NEW search (nothing of the earlier searches: the miner keeps restarted
    searches apart). base = `starts` uniform random configs (the miner's default restart); with = the rule's seeds, as
    many as the live share (seeds used / 384) of `starts`, in the order the miner read them, + random for the rest --
    the same random draws as base (the harness's fixed RNG), so the arms differ only by the swapped-in seeds."""
    rows = [r for r in _done_rows(SMAC3 / round_key / 'trials.jsonl')
            if r.get('agent_prop') == prop and r.get('agent_rule') == rule and r.get('design_source') == 'agent_seed']
    if not rows:
        raise ValueError(f'{round_key}: no seed rows of {rule} / {prop}')
    rows.sort(key=lambda r: float(r.get('start_ts') or r['ts']))
    seen, seeds = set(), []
    for r in rows:
        if r['config_id'] not in seen:
            seen.add(r['config_id'])
            seeds.append({'params': r['params'], 'src': f'seed_{rule}'})
    k = max(1, min(starts, round(starts * min(len(seeds), LIVE_STARTS) / LIVE_STARTS)))
    meta = {'seeds_live': len(seeds), 'seeds_used': k, 'starts': starts, 'random_with': starts - k,
            'seeds_failed_live': sum(1 for r in rows if r.get('failed')),
            'seed_live_best': max((float(r['score']) for r in rows if r.get('score') is not None), default=None)}
    return {'base': [], 'with': seeds[:k], 'random': {'base': starts, 'with': starts - k}, 'meta': meta}


def _done_rows(trials):
    with open(trials) as f:
        for ln in f:
            if '"DONE"' not in ln:
                continue
            try:
                r = json.loads(ln)
            except json.JSONDecodeError:
                continue                                  # a partly written last line
            if r.get('event') == 'DONE':
                yield r


def arm_seeds(round_key, rule=None, prop=None, base_k=BASE_K, t0=None):
    """-> {'base': [...], 'with': [...], 'meta': {...}}. rule None = a NULL pair at time t0 (or the first agent row)."""
    trials = SMAC3 / round_key / 'trials.jsonl'
    rows = list(_done_rows(trials))
    mine = [r for r in rows if prop and r.get('agent_prop') == prop and r.get('agent_rule') == rule]
    if rule is not None and not mine:
        raise ValueError(f'{round_key}: no live rows of {rule} / {prop}')
    if t0 is None:
        cands = mine or [r for r in rows if r.get('generator') == 'agent']
        if not cands:
            raise ValueError(f'{round_key}: no agent rows to time a null pair by')
        t0 = min(float(r.get('start_ts') or r['ts']) for r in cands)
    known, seen = [], set()
    for r in sorted((r for r in rows if r.get('score') is not None and not r.get('failed')
                     and float(r.get('finish_ts') or r['ts']) < t0), key=lambda r: -float(r['score'])):
        if r['config_id'] in seen:
            continue
        seen.add(r['config_id'])
        known.append(r)
        if len(known) >= base_k:
            break
    if not known:
        raise ValueError(f'{round_key}: nothing scored before {t0}')
    base = [{'params': r['params'], 'src': 'live_known'} for r in known]
    add, aseen = [], set()
    for r in mine:
        if r['config_id'] in aseen:
            continue
        aseen.add(r['config_id'])
        add.append({'params': r['params'], 'src': f'rule_{rule}'})
    meta = {'t0': t0, 'base_n': len(base), 'rule_n': len(add), 'champion_then': float(known[0]['score']),
            'rule_live_best': max((float(r['score']) for r in mine if r.get('score') is not None), default=None),
            'rule_failed_live': sum(1 for r in mine if r.get('failed'))}
    return {'base': base, 'with': base + add if rule is not None else list(base), 'meta': meta}


# ---- eligibility --------------------------------------------------------------------------------------------------
def version_ts(rule):
    """When the rule's CURRENT version was written: its creation or its last edit of the move, the situation (when) or
    the generator -- the edits sa_rules.py counts as a new version. Edits of why / title / n leave the version."""
    best = rule.get('created')
    for h in rule.get('history') or []:
        w, ts = str(h.get('what', '')), h.get('ts')
        if not ts:
            continue
        if w == 'created':
            best = max(best or ts, ts)
        elif w.startswith('edited '):
            head = w[len('edited '):].split(':', 1)[0]
            if any(x in head for x in ('move', 'when', 'generator')):
                best = max(best or ts, ts)
    return best


def _utc(s):
    return datetime.datetime.strptime(s, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc).timestamp()


def _has_job(d, rule_id, job):
    if job == 'seeds':
        return any(sd.get('rule') == rule_id for sd in d.get('seeded') or ())
    return any(a.get('rule') == rule_id and (job is None or job_of_kind(a.get('kind')) == job) for a in d.get('agent') or ())


def eligible_rounds(rule_id, rule, digests_dir=None, done=(), job=None):
    """Revealed rounds, newest first, that started after the rule's current version, where it worked in `job`, whose
    recovered key and trials exist, and which were not replayed for it (in that job) yet."""
    vt = version_ts(rule)
    if not vt:
        return []
    vts = _utc(vt)
    out = []
    for p in sorted(Path(digests_dir or C.SA_HOME / 'knowledge' / 'rounds').glob('round_*.json'), reverse=False):
        try:
            d = json.loads(p.read_text())
        except Exception:                                                # noqa: BLE001
            continue
        k = d.get('round_key')
        if not k or k in done or d.get('winner_score') is None or d.get('platform_score') is None:
            continue
        if not d.get('start_utc') or _utc(d['start_utc']) <= vts:
            continue
        if not _has_job(d, rule_id, job):
            continue
        if not (TRUTH / k / 'truth.vcf.gz').exists() or not (SMAC3 / k / 'trials.jsonl').exists():
            continue
        out.append((d['start_utc'], k, d))
    return [(k, d) for _s, k, d in sorted(out, reverse=True)]


# ---- evidence ------------------------------------------------------------------------------------------------------
def _same_params(a, b):
    if set(a) != set(b):
        return False
    for k, v in a.items():
        w = b[k]
        if isinstance(v, (int, float)) and isinstance(w, (int, float)) and not isinstance(v, bool):
            if not math.isclose(float(v), float(w), rel_tol=1e-9, abs_tol=1e-12):
                return False
        elif v != w:
            return False
    return True


def _rows(path):
    return [json.loads(x) for x in open(path) if x.strip()]


def validate_pair(files, plan, scorer_path=None):
    """files: {'base/..', 'with/..', 'screen/..' (runs.jsonl, summary.json, harness.txt), 'picks.json', 'pair.txt'}.
    Each arm is validated at the LIVE T and its pick re-derived from its own rows (it must equal the pick C made); the
    screen is validated at the PUBLISHED T and gives each pick's published score. Raises like validate_c_result."""
    cal, rp = plan['calibration'], plan['replay']
    sub = lambda pre: {n[len(pre):]: q for n, q in files.items() if n.startswith(pre)}
    ev, picks = {}, {}
    for arm in ('base', 'with'):
        ev[arm] = EV.validate_c_result(sub(f'{arm}/'), cal['live_T'], scorer_path=scorer_path, mode='CONFIRMATION')
        search = [r for r in _rows(sub(f'{arm}/')['runs.jsonl'])
                  if r.get('kind') == 'vcf' and r.get('score') is not None and r.get('src') != 'ours']
        picks[arm] = choose_final(search)
        if picks[arm] is None:
            raise EV.InvalidEvidence(f'the {arm} arm scored no search row')
    if 'picks.json' in files and Path(files['picks.json']).exists():
        made = json.loads(Path(files['picks.json']).read_text())
        for arm in ('base', 'with'):
            if not _same_params(made[arm]['params'], picks[arm]['params']):
                raise EV.InvalidEvidence(f'the {arm} pick C made differs from the best live row of its own arm')
    ev['screen'] = EV.validate_c_result(sub('screen/'), cal['published_T'], scorer_path=scorer_path,
                                        mode='CONFIRMATION')
    scr = [r for r in _rows(sub('screen/')['runs.jsonl']) if r.get('kind') == 'vcf' and r.get('score') is not None]
    out_arms = {}
    win = float(rp['winner_score'])
    for arm in ('base', 'with'):
        hit = next((r for r in scr if _same_params(r['params'], picks[arm]['params'])), None)
        if hit is None:
            raise EV.InvalidEvidence(f'the screen has no scored row for the {arm} pick')
        out_arms[arm] = {'live_score': float(picks[arm]['score']), 'published_score': float(hit['score']),
                         'gap_to_winner': win - float(hit['score']), 'config_hash': EV.config_hash(picks[arm]['params']),
                         'src': picks[arm].get('src'), 'params': picks[arm]['params'],
                         'rows': ev[arm]['rows'], 'scored': ev[arm]['scored'], 'failed': ev[arm]['failed'],
                         'minutes': ev[arm]['costs']['minutes']}
    gain = out_arms['with']['published_score'] - out_arms['base']['published_score']
    arts = {}
    for k in ('base', 'with', 'screen'):
        arts.update({f'{k}/{n}': v for n, v in ev[k]['artifacts'].items()})
    return {'mode': 'CONFIRMATION', 'deployable': False, 'kind': 'replay_pair',
            'label': 'replay pair: both arms chose on LIVE scores; only their two picks were then scored on the '
                     'published key (seeds-only screen)',
            'rule': rp.get('rule'), 'prop': rp.get('prop'), 'round_key': plan['round_key'], 'null': rp.get('rule') is None,
            'arms': out_arms, 'pair_gain': gain,
            'live_gain': out_arms['with']['live_score'] - out_arms['base']['live_score'], 'winner_score': win,
            'null_pair_measured': 1.0 if rp.get('rule') is None else None,
            # the comparison's baseline is the base arm; every run passed its INSTRUMENT check (our submission re-made
            # exactly: at the live T on the variant, at the published T in the screen) or validation would have raised
            'baseline': {'arm': 'base', 'published_score': out_arms['base']['published_score'],
                         'live_score': out_arms['base']['live_score'], 'instrument': 'OK (both arms and the screen)'},
            'threshold': rp.get('threshold'), 'seeds_meta': rp.get('meta'),
            'scorer_sha256': ev['base'].get('scorer_sha256'), 'targets': cal['live_T'], 'published_T': cal['published_T'],
            'artifacts': arts,
            'scored': ev['base']['scored'] + ev['with']['scored'], 'rows': ev['base']['rows'] + ev['with']['rows'],
            'failed': ev['base']['failed'] + ev['with']['failed'],
            'costs': {k: sum((ev[a]['costs'].get(k) or 0) for a in ('base', 'with', 'screen'))
                      for k in ('engine_s_scored', 'engine_s_failed', 'wall_s_all', 'evaluations')}}


# ---- the record the agent reads -----------------------------------------------------------------------------------
def record(exp_id, plan, ev, decision, path=None):
    """Append the pair's outcome to the agent's replay record (idempotent by experiment id)."""
    path = Path(path or REPLAYS)
    if path.exists() and any(json.loads(x).get('exp') == exp_id for x in open(path) if x.strip()):
        return False
    rp = plan['replay']
    thr = rp.get('threshold')
    g = ev.get('pair_gain')
    line = {'exp': exp_id, 'ts': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'rule': rp.get('rule'), 'rule_version_ts': rp.get('version_ts'), 'prop': rp.get('prop'),
            'job': rp.get('job'),
            'round_key': plan['round_key'], 'null': rp.get('rule') is None, 'gain': g, 'threshold': thr,
            # a gain counts only when the pair was ACCEPTED (an Opus review on the requested model agreed); a gain the
            # reviewer lowered or that a fallback review saw is 'not_accepted' and never counts either way
            'verdict': (None if rp.get('rule') is None or g is None or thr is None else
                        ('closes' if decision == 'ACCEPT' else 'not_accepted') if g >= thr else
                        'worse' if g <= -thr else 'no_effect'),
            'decision': decision,
            'gap_base': ev['arms']['base']['gap_to_winner'], 'gap_with': ev['arms']['with']['gap_to_winner']}
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a') as f:
        f.write(json.dumps(line, sort_keys=True) + '\n')
    return True


def read_records(path=None):
    path = Path(path or REPLAYS)
    return [json.loads(x) for x in open(path) if x.strip()] if path.exists() else []


def noise_threshold(records=None, kind='known'):
    """None until NULL_MIN null pairs of the kind exist; then max(THR_FLOOR, THR_MULT x the largest null |gain|).
    kind 'known': arms that start from what the live search knew (opening / refinement pairs); 'seeds': arms that
    start a NEW search from random configs (restart-seed pairs) -- a fresh search scatters more, so it has its own."""
    nulls = [r['gain'] for r in (records if records is not None else read_records()) if r.get('null')
             and r.get('gain') is not None and (('seeds' if r.get('job') == 'seeds' else 'known') == kind)]
    if len(nulls) < NULL_MIN:
        return None
    return max(THR_FLOOR, THR_MULT * max(abs(g) for g in nulls))


def rule_verdict(records, rule_id, version_ts_now, job=None):
    """The replay record of one rule's CURRENT version in one JOB (None = every job): proven when 2+ distinct rounds
    close the gap and none is worse; failed when 2+ rounds are judged and it is not proven."""
    rs = [r for r in records if r.get('rule') == rule_id and r.get('verdict') in ('closes', 'worse', 'no_effect') and
          (version_ts_now is None or r.get('rule_version_ts') == version_ts_now) and
          (job is None or (r.get('job') or 'refinement') == job)]
    by_round = {}
    for r in rs:
        by_round[r['round_key']] = r                        # one judgement per round (the latest)
    v = list(by_round.values())
    closes = sum(1 for r in v if r['verdict'] == 'closes')
    worse = sum(1 for r in v if r['verdict'] == 'worse')
    gains = [r['gain'] for r in v]
    state = ('proven' if closes >= 2 and worse == 0 else 'failed' if len(v) >= 2 else 'pending')
    return {'state': state, 'pairs': len(v), 'closes': closes, 'worse': worse,
            'mean_gain': (sum(gains) / len(gains)) if gains else None,
            'rounds': [r['round_key'] for r in v]}


def _finite(x):
    return x is not None and not (isinstance(x, float) and math.isnan(x))


# ---- plans and the queue ------------------------------------------------------------------------------------------
ARM_HOURS = 0.6
RULES = C.SA_HOME / 'knowledge' / 'rules.json'
SKIPS = C.STATE / 'replay_skips.json'


def _ensure_prepped(round_key):
    """The round's published data directory, prepped by the agent's own tool: round.json on A (prep keeps no key here)
    and data/sa_<hash8>/{prep.json, bam/, pub/truth.vcf.gz} on C. Prep runs only when one of them is missing."""
    import subprocess
    from .adapters.ctest import HOST, RD, SSH_OPTS
    tag = f'sa_{round_key[6:14]}'
    local = C.CTESTS / 'data' / tag
    on_c = subprocess.run(['ssh'] + SSH_OPTS + [HOST, f'test -f {RD}/data/{tag}/prep.json && test -d {RD}/data/{tag}/bam '
                                                     f'&& test -f {RD}/data/{tag}/pub/truth.vcf.gz && echo OK; true'],
                          capture_output=True, text=True, timeout=60).stdout
    if not (local / 'round.json').exists() or 'OK' not in on_c:
        r = subprocess.run(['/mnt/work/venv/bin/python', str(C.SA_CTEST), 'prep', round_key], capture_output=True,
                           text=True, timeout=1800)
        if r.returncode != 0 or 'PREPPED' not in (r.stdout + r.stderr):
            raise ValueError(f'prep {round_key} failed: {(r.stdout + r.stderr).strip()[-200:]}')
    return local


def build_plan(round_key, digest, exp_id, rule_id=None, rule=None, threshold=None, records_path=None, job=None):
    """A replay_pair plan (rule None = a null pair) for one job. Raises ValueError when the round cannot carry one."""
    from . import calibration as CAL
    local = _ensure_prepped(round_key)
    dest = C.EXPERIMENTS / exp_id / 'live_variant'
    cal = CAL.build(round_key, local, TRUTH / round_key, SMAC3 / round_key / 'trials.jsonl', dest)
    prop = None
    job = job or ('refinement' if rule_id is not None else None)
    if rule_id is not None:
        prop, _taken = first_proposal(round_key, rule_id, job, digest)
        if prop is None:
            raise ValueError(f'{round_key}: {rule_id} has no {job} proposal')
    if job == 'seeds' and rule_id is None:                 # a seed NULL pair: two fresh searches from the same randoms
        seeds = {'base': [], 'with': [], 'random': {'base': SEED_STARTS, 'with': SEED_STARTS},
                 'meta': {'starts': SEED_STARTS, 'null': 'seeds'}}
    elif job == 'seeds':
        seeds = seed_arm_seeds(round_key, rule_id, prop)
    else:
        seeds = arm_seeds(round_key, rule_id, prop)
    null = rule_id is None
    crit = ({'metric': 'null_pair_measured', 'accept_at_least': 1.0, 'reject_below': 1.0, 'min_scored': 20} if null else
            {'metric': 'pair_gain', 'accept_at_least': float(threshold), 'reject_below': float(threshold),
             'min_scored': 20})
    return {
        'kind': 'replay_pair', 'round_key': round_key, 'adapter': 'replay_pair_c', 'mode': 'CONFIRMATION',
        'role': 'replay', 'calibration': cal, 'local_variant': str(dest),
        'replay': {'rule': rule_id, 'prop': prop, 'version_ts': version_ts(rule) if rule else None,
                   'arm_hours': ARM_HOURS,
                   'threshold': threshold, 'winner_score': float(digest['winner_score']),
                   'job': job, 'random': seeds.get('random') or {'base': 0, 'with': 0},
                   'seeds': {'base': seeds['base'], 'with': seeds['with']}, 'meta': seeds['meta'],
                   'records_path': str(records_path) if records_path else None},
        'resources': {'hours': ARM_HOURS + 0.3, 'inflight': 24, 'evals': 20000, 'cpu_threads': 24, 'ram_gb': 48},
        'criteria': crit,
        'reject_conditions': (['the arms differ only by run-to-run noise: this pair MEASURES that noise'] if null else
                              [f'published(with) - published(base) < {threshold} (the noise threshold from the null '
                               'pairs)', 'an arm fails its instrument check', 'an arm scores fewer than 20 configs']),
        'expected': ({'pair_gain': 0.0, 'note': 'identical arms: any difference is noise'} if null else
                     {'pair_gain': [float(threshold), None],
                      'note': ('a NEW search started from the rule\'s seeds (at the live share, random for the rest) '
                               'climbs closer to the winner than one started from random configs alone, by more than '
                               'the noise' if job == 'seeds' else
                               'the rule\'s first ' + str(job) + ' proposal of the round, added to what the live search '
                               'knew then, closes the gap to the winner by more than the noise')}),
        'author': 'replay-queue (code)', 'follow_ups_left': 0,
    }


def _skips():
    try:
        return json.loads(SKIPS.read_text())
    except Exception:                                                    # noqa: BLE001
        return {}


def _skip(key, why):
    s = _skips()
    s[key] = {'why': str(why)[:300], 'ts': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}
    SKIPS.parent.mkdir(parents=True, exist_ok=True)
    SKIPS.write_text(json.dumps(s, indent=1, sort_keys=True))


def next_plan(store, controller, rules_path=None, digests_dir=None, records_path=None):
    """File at most ONE replay pair when none is in flight: null pairs until the noise is measured, then the rules the
    agent marked replay-due (candidates first, then rules proven under the old record). -> (exp id, what) or None."""
    from .lifecycle import TERMINAL
    if any(e['rec'].get('plan', {}).get('kind') == 'replay_pair' and e['state'] not in TERMINAL
           for e in store.list_experiments(active_only=True)):
        return None
    recs = read_records(records_path)
    thrs = {'known': noise_threshold(recs, 'known'), 'seeds': noise_threshold(recs, 'seeds')}
    digests = Path(digests_dir or C.SA_HOME / 'knowledge' / 'rounds')
    skips = _skips()
    for kind in ('known', 'seeds'):                      # the noise of each pair type is measured before it judges
        if thrs[kind] is not None:
            continue
        nulls_done = {r['round_key'] for r in recs if r.get('null') and
                      ('seeds' if r.get('job') == 'seeds' else 'known') == kind}
        for p in sorted(digests.glob('round_*.json'), key=lambda p: p.stat().st_mtime, reverse=True)[:40]:
            try:
                d = json.loads(p.read_text())
            except Exception:                                            # noqa: BLE001
                continue
            k = d.get('round_key')
            xid = f'XNULL{"S" if kind == "seeds" else ""}_{(k or "")[6:14]}'
            if (not k or k in nulls_done or d.get('winner_score') is None or store.get(xid) or xid in skips
                    or not (TRUTH / k / 'truth.vcf.gz').exists() or not (SMAC3 / k / 'agent.jsonl').exists()):
                continue
            try:
                plan = build_plan(k, d, xid, records_path=records_path, job='seeds' if kind == 'seeds' else None)
            except Exception as e:                                       # noqa: BLE001
                _skip(xid, e)
                continue
            what = ('two fresh searches from the same random starts' if kind == 'seeds' else
                    'two identical arms from what the live search knew')
            controller.submit(f'NULL replay pair ({kind}) on {k}: how far apart do {what} land (the noise floor)?',
                              plan, mode='CONFIRMATION', exp_id=xid)
            return xid, f'null pair ({kind})'
        return None                                      # no round can carry the missing null pair yet
    try:
        rules = json.loads(Path(rules_path or RULES).read_text())['rules']
    except Exception:                                                    # noqa: BLE001
        return None
    due = []
    for rid, r in rules.items():
        if r.get('status') == 'retired':
            continue
        for job, jr in (r.get('jobs') or {}).items():
            if job in JOBS and (jr.get('replay') or {}).get('due'):
                # RESTART SEEDS FIRST (Boris 2026-11-17 "okay"): the agent's one job whose predictions held (85% -> 78%)
                # and whose seeds start the final search in 9 of 15 rounds; then candidates before rules proven earlier
                due.append((JOB_ORDER.get(job, 9), 0 if jr.get('status') != 'proven' else 1, rid, job))
    for _o, _p, rid, job in sorted(due):
        thr = thrs['seeds' if job == 'seeds' else 'known']
        r = rules[rid]
        vt = version_ts(r)
        done = {x['round_key'] for x in recs if x.get('rule') == rid and x.get('rule_version_ts') == vt
                and (x.get('job') or 'refinement') == job}
        for k, d in eligible_rounds(rid, r, digests_dir=digests, done=done, job=job):
            xid = (f'XRP_{rid}_{job[0]}_{k[6:14]}_'
                   f'{(vt or "")[5:16].replace("-", "").replace(":", "").replace("T", "")}')
            if store.get(xid) or xid in skips:
                continue
            try:
                plan = build_plan(k, d, xid, rid, r, thr, records_path=records_path, job=job)
            except Exception as e:                                       # noqa: BLE001
                _skip(xid, e)
                continue
            q = ('does a new search from its seeds climb closer to the winner than one from random starts'
                 if job == 'seeds' else f'does its first {job} proposal, added to what the live search knew then, close '
                 'the gap to the winner')
            controller.submit(f'REPLAY PAIR {rid} [{job}] on {k}: {q} by more than the noise ({thr:.3f})?',
                              plan, mode='CONFIRMATION', exp_id=xid)
            return xid, f'{rid} [{job}] on {k}'
    return None
