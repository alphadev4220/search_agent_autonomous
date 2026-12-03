"""CAPTURE: one revealed round, frozen and joined with the published scores (the policy loop's first node).

What the round ran with (all live-available; the improvement daemon froze it at solve start, manifests/<round>/start.json):
the loaded commit and process start, the settings (secrets excluded by the daemon's rule) -- here the search-policy
switches and the settings hash --, the legal bounds, the donor, the key counts, the recovered key's file hashes, the
target-count estimate. What the search did (the trial store): evaluations, failures and worker seconds per source, the
round-best curve per round minute with the MINUTE-5 checkpoint, the round-best steps and their sources; the opening's
lineage (seed_dev.jsonl), the staged and family records. What we submitted (manifests/<round>/results.json).

THE MEASURE (published, joined once the platform has scored the round): our final score minus the best competing miner's
score. Ours = apollo (5GE7LUos...). Miracle (5EP7RNpq...) is ours too and never a competitor. Miners are told apart by
hotkey, before the identity reveal by submission id, one record per miner (its highest validator score, as
round_report.py). margin > 0: an outright win; 0: a tie; < 0: a loss, its size how far off.
"""
import hashlib
import json
import os
import re
import subprocess
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .. import config as C

MANIFESTS = Path(os.environ.get('SA_POLICY_MANIFESTS') or '/mnt/work/miner_improvement/manifests')
SMAC3 = Path(os.environ.get('SA_POLICY_SMAC3') or '/mnt/work/minos/smac3')
REVEALS = Path(os.environ.get('SA_POLICY_REVEALS') or '/mnt/work/minos/reveals/manifest.jsonl')
API = os.environ.get('SA_POLICY_API') or 'https://api.theminos.ai'
MINER_LOG = Path(os.environ.get('SA_POLICY_MINER_LOG') or '/root/.pm2/logs/minos-miner-out.log')
OURS = {'5GE7LUosU7Ro7mCZxTAmDwSmjQAnBJcTaMEs41bNXGTa2Ega': 'apollo',
        '5EP7RNpqmyeEfTnXH1DZ3gzaBz6Ry73TUcwmFs7BtAB58suo': 'miracle'}
#: the settings that make the search policy (the rest of the process environment is recorded by its hash only)
POLICY_PREFIXES = ('MINOS_V2_', 'MINOS_EARLY_SUBMIT', 'MINOS_TRUTH_RESERVE_S', 'MINOS_SEED_DONOR')
OK_TERMS = ('REAL', 'REUSE')


def captures_dir():
    return C.ROOT / 'policy' / 'captures'


def write_json_atomic(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(obj, indent=1, sort_keys=True, default=str))
    os.replace(tmp, path)


def sha256_of(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def is_final(pub):
    """A capture's published part is final: scored AND the platform's round status 'completed' (an older capture may
    say 'scored' while its round was still 'scoring': not final)."""
    pub = pub or {}
    return pub.get('state') == 'scored' and pub.get('status') == 'completed'


def t_of(round_id):
    return datetime.fromisoformat(str(round_id).replace('Z', '+00:00')).timestamp()


def manifest_dir(round_id):
    """'2026-12-02T18:18:00+00:00' -> MANIFESTS/2026-12-02T18-18-00Z"""
    dt = datetime.fromtimestamp(t_of(round_id), timezone.utc)
    return MANIFESTS / dt.strftime('%Y-%m-%dT%H-%M-%SZ')


def round_ids(since_ts=None):
    """The rounds the daemon froze (start.json and results.json both written), oldest first."""
    out = []
    for d in sorted(MANIFESTS.glob('*')):
        if not ((d / 'start.json').exists() and (d / 'results.json').exists()):
            continue
        try:
            rid = json.loads((d / 'start.json').read_text()).get('round_id')
        except (OSError, ValueError):
            continue
        if rid and (since_ts is None or t_of(rid) >= since_ts):
            out.append(rid)
    return out


# ---- what the search did --------------------------------------------------------------------------------------------
def search_story(round_key, t0, step_min=0.001):
    """Per source: evaluations, failed, worker seconds; the round-best curve per round minute (MINUTE 5 included); the
    round-best steps (larger than step_min) with their source."""
    path = SMAC3 / round_key / 'trials.jsonl'
    if not path.exists():
        return {'available': False, 'why': f'no {path}'}
    per, done = {}, []
    with open(path) as f:
        for ln in f:
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if r.get('event') != 'DONE':
                continue
            gen = str(r.get('generator') or r.get('source') or '?')
            p = per.setdefault(gen, {'evaluations': 0, 'failed': 0, 'worker_s': 0.0})
            p['evaluations'] += 1
            p['worker_s'] += float(r.get('runtime_s') or 0.0)
            if r.get('failed') or r.get('score') is None:
                p['failed'] += 1
                continue
            if r.get('finish_ts'):
                done.append((float(r['finish_ts']), float(r['score']), gen, r.get('config_id')))
    done.sort(key=lambda x: x[0])
    curve, steps, best, i = [], [], None, 0
    last_min = int(max(0.0, (done[-1][0] - t0) / 60.0)) + 1 if done else 0
    for m in range(0, last_min + 1):
        while i < len(done) and done[i][0] <= t0 + 60.0 * m:
            ts, sc, gen, cid = done[i]
            if best is None or sc > best[1] + step_min:
                steps.append({'minute': round((ts - t0) / 60.0, 2), 'score': sc, 'source': gen, 'config': cid,
                              'gain': None if best is None else round(sc - best[1], 6)})
            if best is None or sc > best[1]:
                best = (ts, sc, gen, cid)
            i += 1
        curve.append([m, None if best is None else round(best[1], 6)])
    at = {m: v for m, v in curve}
    for p in per.values():
        p['worker_s'] = round(p['worker_s'], 1)
    return {'available': True, 'by_source': per, 'evaluations': sum(p['evaluations'] for p in per.values()),
            'worker_s': round(sum(p['worker_s'] for p in per.values()), 1),
            'curve': curve, 'minute5': at.get(5), 'final_local': best[1] if best else None,
            'final_config': best[3] if best else None, 'final_source': best[2] if best else None,
            'final_minute': round((best[0] - t0) / 60.0, 2) if best else None,
            'first_result_minute': round((done[0][0] - t0) / 60.0, 2) if done else None, 'steps': steps}


def _jsonl(path):
    try:
        return [json.loads(l) for l in open(path) if l.strip()]
    except (OSError, ValueError):
        return []


def ancestry(round_key):
    """The opening's lineage and the staged / family records, compact (the full files stay in the trial store)."""
    d = SMAC3 / round_key
    sd = _jsonl(d / 'seed_dev.jsonl')
    opening = {'events': [e.get('event') for e in sd]}
    start = next((e for e in sd if e.get('event') == 'start'), None)
    if start:
        opening['first_step'] = {'t_s': start.get('t_s'), 'rule': start.get('rule'), 'parents': start.get('parents'),
                                 'followups': len(start.get('followups') or ())}
    g2 = next((e for e in sd if e.get('event') == 'gen2'), None)
    if g2:
        opening['second_step'] = {k: g2.get(k) for k in ('t_s', 't_after_step1_s', 'why', 'skipped', 'families')}
        opening['second_step']['followups'] = len(g2.get('followups') or ())
    lin = next((e for e in reversed(sd) if e.get('event') == 'lineage'), None)
    if lin:
        opening['lineage'] = {'families': lin.get('families'), 'final': lin.get('final')}
    end = next((e for e in reversed(sd) if e.get('event') == 'end'), None)
    if end:
        opening['round_best_is_followup'] = end.get('round_best_is_followup')
    st = _jsonl(d / 'staged.jsonl')
    staged = {'events': {}}
    for e in st:
        staged['events'][e.get('event')] = staged['events'].get(e.get('event'), 0) + 1
    staged['info'] = [e for e in st if e.get('event') == 'info'][-2:]
    staged['last'] = next((e for e in reversed(st) if e.get('event') in ('done', 'summary')), None)
    fm = _jsonl(d / 'family.jsonl')
    family = {'summary': next((e for e in reversed(fm) if e.get('event') == 'summary'), None),
              'last_families': next((e for e in reversed(fm) if e.get('event') == 'families'), None),
              'champion_steps': [e for e in fm if e.get('event') == 'champion']}
    return {'opening': opening, 'staged': staged, 'family': family}


# ---- what we posted (the miner log: every early-submit post, the round end's action) ----------------------------------
R_ON = re.compile(r'\[early-submit\] on for round (\S+?):? ')
R_POST = re.compile(r'\[early-submit\] #(\d+) (accepted|replaced) at minute ([\d.]+) \(([^)]+)\): champion (\w+), '
                    r'local ([\d.]+)')
R_END_POST = re.compile(r'\[early-submit\] #(\d+) replaced at the round end \(([^)]+)\): local ([\d.]+)')
R_END_CHAMP = re.compile(r'\[early-submit\] round end: the final config \(champion (\w+), local ([\d.]+)\)')
R_END_KEEP = re.compile(r'\[early-submit\] round end: keeping ')


#: our own round's search story for the diagnoser (Boris 2026-12-03: which of PROPOSE / PICK / CLIMB failed): the lines
#: that say when searches restart, areas and branch roots are founded, posts go in and the round ends
STORY = re.compile(r'\[v2-restart\] (search #\d+ .*starts|search #\d+: CARRY|the final pick|round: )|\[v2-br\] b\d+ founded|'
                   r'\[v2-pol\] area|\[v2\] seedgen: seed phase over|\[early-submit\] (#\d+|round end)|'
                   r'\[v2-supply\] t=\s*\d+(\.0|\.5)m|\[v2-family\] round:|\[v2-staged\] round:')


def log_story(round_id, lines=None, limit=220):
    """The round's story lines from the miner log (None when the round is no longer in the log's tail)."""
    from . import livelog
    try:
        seg = livelog.segment(str(round_id)[:16], lines)
    except OSError:
        return None
    if not seg:
        return None
    out = [ln[11:19] + ' ' + ln[ln.find(']', 30) + 1:].strip()[:400] if '[solve]' in ln[:60] else ln[11:19] + ' ' + ln[33:].strip()[:400]
           for ln in seg if STORY.search(ln)]
    ticks = [x for x in out if '[v2-supply] t=' in x][::10]         # the throughput line every ~5 minutes
    br = [x for x in out if '[v2-br] b' in x]                       # ~200 branch roots a round: the first 8, then counts
    keep = [x for x in out if '[v2-supply] t=' not in x and '[v2-br] b' not in x]
    counts = {}
    for x in br[8:]:
        counts.setdefault(x[:4] + '0', []).append(x)                 # per 10 minutes of the clock (HH:M0)
    summ = [f'{k}:00 [v2-br] {len(v)} more branch root(s) founded in these 10 min, best parent '
            + max((float(m.group(1)) for m in (re.search(r'founded on \w+ ([\d.]+)', y) for y in v) if m), default=0)
            .__format__('.3f') for k, v in sorted(counts.items())]
    return sorted(keep + ticks + br[:8] + summ)[:limit]


def policy_of(start):
    """The live policy a round manifest's start.json describes; version = the loaded commit + the search switches."""
    settings = start.get('settings') or {}
    policy = {'loaded_commit': (start.get('code') or {}).get('loaded_commit'),
              'process_start': (start.get('code') or {}).get('process_start'),
              'code_diff_files': (start.get('code') or {}).get('diff_files'),
              'settings_sha256': start.get('settings_sha256'),
              'switches': {k: v for k, v in sorted(settings.items()) if k.startswith(POLICY_PREFIXES)}}
    policy['version'] = 'P_' + sha256_of({'commit': policy['loaded_commit'], 'switches': policy['switches']})[:10]
    return policy


def early_posts(round_id, lines=None):
    """-> {'posts': [{'n', 'kind', 'minute', 'at', 'config', 'local'}], 'round_end': 'kept'|'replaced'|None,
    'final': the last post (the one the platform keeps)} from the miner log's early-submit lines of this round."""
    key = str(round_id)[:16]
    if lines is None:
        try:
            out = subprocess.run(['grep', '-a', '-F', '[early-submit]', str(MINER_LOG)], capture_output=True, text=True,
                                 timeout=120, errors='replace')
            lines = out.stdout.splitlines()
        except (OSError, subprocess.SubprocessError):
            lines = []
    posts, end, inside, champ = [], None, False, None
    for ln in lines:
        m = R_ON.search(ln)
        if m:
            inside = m.group(1).rstrip(':')[:16] == key
            continue
        if not inside:
            continue
        m = R_POST.search(ln)
        if m:
            posts.append({'n': int(m.group(1)), 'kind': m.group(2), 'minute': float(m.group(3)), 'at': m.group(4),
                          'config': m.group(5), 'local': float(m.group(6))})
            continue
        m = R_END_CHAMP.search(ln)
        if m:
            champ = (m.group(1), float(m.group(2)))
            continue
        m = R_END_POST.search(ln)
        if m:
            posts.append({'n': int(m.group(1)), 'kind': 'replaced_at_round_end', 'minute': None, 'at': m.group(2),
                          'config': champ[0] if champ else None, 'local': float(m.group(3))})
            end = 'replaced'
            continue
        if R_END_KEEP.search(ln):
            end = 'kept'
    return {'posts': posts, 'round_end': end, 'final': posts[-1] if posts else None, 'source': str(MINER_LOG)}


# ---- the published join -----------------------------------------------------------------------------------------------
def _get(url, timeout=45):
    req = urllib.request.Request(url, headers={'User-Agent': 'minos-policy'})
    return json.load(urllib.request.urlopen(req, timeout=timeout))


def published(round_id, our_subs, get=None):
    """-> {'state': 'scored'|'pending'|'absent', ...}. our_subs: {submission_id: name} of our rows (apollo, miracle)."""
    get = get or _get
    lst = get(f'{API}/scoring/rounds?limit=60')
    rs = lst if isinstance(lst, list) else (lst.get('rounds') or lst.get('data') or [])
    hit = next((r for r in rs if r.get('round_id') == round_id), None)
    if hit is None:
        return {'state': 'absent', 'why': 'not in the listed rounds'}
    s = get(f"{API}/scoring/rounds/{urllib.parse.quote(round_id, safe='')}/scores")
    rows = [x for x in (s.get('scores') or []) if x.get('status') == 'scored'
            and (x.get('metrics') or {}).get('advanced_score') is not None]
    if not rows:
        return {'state': 'pending', 'status': hit.get('status'), 'why': 'no scored rows yet'}
    seen, miners = set(), []
    for x in sorted(rows, key=lambda x: -float(x['metrics']['advanced_score'])):
        k = x.get('miner_hotkey') or x.get('submission_id')
        if k in seen:
            continue
        seen.add(k)
        miners.append(x)

    def who(x):
        hk = x.get('miner_hotkey')
        if hk in OURS:
            return OURS[hk]
        return our_subs.get(x.get('submission_id'))
    ours = {}
    for i, x in enumerate(miners):
        w = who(x)
        if w and w not in ours:
            ours[w] = {'score': float(x['metrics']['advanced_score']), 'rank': i + 1,
                       'fp_per_target': x['metrics'].get('fp_per_target'),
                       'region_fp_total': x['metrics'].get('region_fp_total'), 'submission_id': x.get('submission_id')}
    others = [x for x in miners if not who(x)]
    best = others[0] if others else None
    # FINAL only when the platform says so: a round in 'scoring' has part of the field scored (2026-12-03: the 03:54
    # round was frozen with 23 of ~40 miners and without us; 05:06 with 25) -- kept as 'scoring' and captured again
    final = hit.get('status') == 'completed'
    out = {'state': 'scored' if final else 'scoring', 'status': hit.get('status'),
           'revealed': any(x.get('miner_hotkey') for x in miners),
           'n_miners': len(miners), 'ours': ours,
           'best_competitor': ({'score': float(best['metrics']['advanced_score']), 'rank': miners.index(best) + 1}
                               if best else None),
           'scores_sha256': sha256_of(sorted((x.get('submission_id'), x['metrics']['advanced_score']) for x in rows))}
    me = ours.get('apollo')
    if me and best:
        m = me['score'] - out['best_competitor']['score']
        out['margin'] = round(m, 6)
        out['outcome'] = 'win' if m > 1e-9 else ('tie' if m >= -1e-9 else 'loss')
    return out


def true_t(region, round_id):
    """The platform's target count of the round (the reveal harvest's scored_targets), or None."""
    t0 = t_of(round_id)
    try:
        for ln in open(REVEALS):
            e = json.loads(ln)
            if e.get('region') == region and abs(t_of(e['round_id']) - t0) < 60:
                return e.get('scored_targets')
    except (OSError, ValueError):
        return None
    return None


# ---- the capture -----------------------------------------------------------------------------------------------------
def capture(round_id, force=False, get=None, story=True):
    """-> (capture dict, path). Written once per round; force rewrites it (a later reveal, a fixed reader)."""
    md = manifest_dir(round_id)
    start = json.loads((md / 'start.json').read_text())
    results = json.loads((md / 'results.json').read_text())
    rk = start.get('round_key') or results.get('round_key')
    path = captures_dir() / f'{rk}.json'
    if path.exists() and not force:
        cap = json.loads(path.read_text())
        if is_final(cap.get('published')):
            return cap, path
    t0 = t_of(round_id)
    subs = results.get('submissions') or {}
    our_subs = {v.get('submission_id'): ('apollo' if k == 'apollo' else 'miracle')
                for k, v in subs.items() if isinstance(v, dict) and v.get('submission_id')}
    policy = policy_of(start)
    story = log_story(round_id)
    if story is None and path.exists():                     # the round left the log's tail: keep the story we had
        try:
            story = (json.loads(path.read_text()) or {}).get('log_story')
        except (OSError, ValueError):
            story = None
    cap = {
        'round_id': round_id, 'round_key': rk, 'region': start.get('region'), 'donor': start.get('donor'),
        'log_story': story,
        'captured_at': time.time(), 'manifest': str(md),
        'live': {                                   # what the round knew while it ran
            'policy': policy, 'bounds': start.get('bounds'), 'denominator': start.get('denominator'),
            'key_counts': start.get('key_counts'), 'recovered_truth': start.get('recovered_truth'),
            'recovery': {k: (start.get('recovery') or {}).get(k) for k in ('donor', 'identity_rate', 'mode', 'recovery_id')},
            'lanes': {k: v.get('lanes') for k, v in ((start.get('lanes') or {}).get('remote') or {}).items()},
            'solve_start': start.get('solve_start'),
            'submissions': {k: {kk: v.get(kk) for kk in ('config_id', 'local_score', 'submitted_at', 'match', 'submission_id',
                                                            'replacements', 'final_replacement', 'round_end')}
                            for k, v in subs.items() if isinstance(v, dict)},
            'submissions_note': ('the daemon record (results.json): config_id / local_score are the FIRST accepted post '
                                 'only (replacements unrecorded before mi fix/early-replacements); `posted` is the truth'),
            'posted': early_posts(round_id),
        },
        'search': search_story(rk, t0) if story else {'available': False, 'why': 'not read'},
        'ancestry': ancestry(rk),
    }
    t = true_t(cap['region'], round_id)
    n_hat = (start.get('denominator') or {}).get('n_hat')
    cap['post_reveal'] = {'true_t': t, 't_error': (None if (t is None or n_hat is None) else round(float(n_hat) / float(t) - 1.0, 4))}
    try:
        cap['published'] = published(round_id, our_subs, get=get)
    except Exception as e:  # noqa: BLE001 -- the published join is retried on the next capture
        cap['published'] = {'state': 'error', 'why': f'{type(e).__name__}: {e}'}
    cap['sha256'] = sha256_of({k: v for k, v in cap.items() if k not in ('captured_at', 'sha256')})
    write_json_atomic(path, cap)
    return cap, path


def brief(cap):
    """The capture as the model sessions read it first: the measure, the curve's checkpoints, the sources, the opening."""
    s, p = cap.get('search') or {}, cap.get('published') or {}
    curve = dict((m, v) for m, v in (s.get('curve') or []))
    return {
        'round': cap.get('round_id'), 'round_key': cap.get('round_key'), 'region': cap.get('region'),
        'donor': cap.get('donor'), 'policy_version': ((cap.get('live') or {}).get('policy') or {}).get('version'),
        'margin': p.get('margin'), 'outcome': p.get('outcome'), 'ours': (p.get('ours') or {}).get('apollo'),
        'best_competitor': p.get('best_competitor'), 'n_miners': p.get('n_miners'),
        'local_at_minute': {m: curve.get(m) for m in (5, 10, 15, 20, 30, 40, 50, 60) if m in curve},
        'posted': [(x.get('n'), x.get('kind'), x.get('minute'), x.get('local'), x.get('config'))
                   for x in (((cap.get('live') or {}).get('posted') or {}).get('posts') or [])],
        'final_posted_local': ((((cap.get('live') or {}).get('posted') or {}).get('final')) or {}).get('local'),
        'final_local': s.get('final_local'), 'final_minute': s.get('final_minute'), 'final_source': s.get('final_source'),
        'evaluations': s.get('evaluations'), 'by_source': s.get('by_source'),
        'steps': (s.get('steps') or [])[-25:], 'opening': (cap.get('ancestry') or {}).get('opening'),
        't_error': (cap.get('post_reveal') or {}).get('t_error')}
