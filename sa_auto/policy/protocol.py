"""THE TRIAL PROTOCOL (Boris 2026-12-03: "Make the agent execute the trial it approved ... Put the round count, baseline
identities and rejection conditions in one machine-readable record. Require the loader and evaluator to use that exact
record."): policy/bundles/PB_<id>/protocol.json, frozen when the bundle is written. Its sha256 is written into load.sh
(the loader refuses any other record), into loaded.json at the load, and the evaluator refuses a record whose hash is
not the one that was loaded.

  trial      rounds: N -- the first N rounds that start after the load's restart, run the bundle's settings, scored
  baseline   the INCUMBENT's identity (policy version = loaded commit + search switches, from the round manifest) and the
             scored rounds that ran exactly it (ids, margins, mean / median / worst), frozen; at least MIN_BASE of them
  reject_if  the proposal's rejection conditions, each one of KINDS with its parameters and the proposal's own words
  keep_if    none of reject_if holds once the N trial rounds are scored
  abort_if   operational aborts only (a missed submission, a stalled or crashing miner, a round scored without us)

A proposal brings its conditions as `trial_protocol` {"rounds": N, "reject_if": [{"id", "kind", "params", "text"}]};
the vocabulary is KINDS (the proposer's definition lists it). Per-round MECHANICS (restarts, the gain of each restarted
search over its parent and over the round's best when it started, the final pick) come from the round's miner-log
segment and its trial store, computed once per round and cached beside the bundle.
"""
import hashlib
import json
import math
import re
import statistics
import time
from pathlib import Path

from .. import config as C
from . import capture as CP
from . import livelog as LL

PROTOCOL_VERSION = 1
BASE_N = 8                     # the incumbent's last scored rounds that make the baseline
MIN_BASE = 4                   # fewer: the protocol cannot be frozen yet (the bundle waits)
TRIAL_RULE = ('the first N rounds that start after the load\'s restart, ran the bundle\'s settings and have published '
              'scores')
BASE_RULE = ('the last scored rounds before the freeze whose live policy version (loaded commit + search switches) is '
             'the incumbent\'s')
KEEP_RULE = ('none of reject_if holds once the trial\'s N rounds are scored -- KEEP means NOT REJECTED by the protocol, '
             'not a demonstrated score gain')
ABORTS = [{'kind': 'missed_submission', 'now': True}, {'kind': 'stalled', 'now': True},
          {'kind': 'crash', 'now': True}, {'kind': 'crash_loop', 'now': True}, {'kind': 'not_scored', 'now': False}]

#: THE VOCABULARY: kind -> (required params, when it can decide: 'count' = as soon as k rounds show it, 'end' = after N)
KINDS = {
    'mean_margin_below_baseline': (('delta',), 'end'),
    'mean_margin_not_above_baseline': (('rounds',), 'end'),
    'rounds_margin_not_above_baseline': (('ref', 'k'), 'count'),
    'late_restart_no_gain': (('after_min', 'min_rounds', 'min_gain'), 'end'),
    'final_below_restart_best': (('loss', 'min_rounds'), 'count'),
    'rounds_gain_after_minute_below': (('minute', 'value', 'k'), 'count'),
    'carry_no_new_record': (('min_rounds', 'min_gain'), 'end'),
    'restart_minutes_to_record_not_below': (('value_min', 'by_min', 'min_left_min'), 'end'),
    'peaks_lead_rounds_below': (('k',), 'end'),
}
KIND_DOC = {
    'mean_margin_below_baseline': 'mean published margin of the trial rounds < the baseline mean - delta',
    'mean_margin_not_above_baseline': 'mean margin of the trial rounds ("all" or "carry_fired") <= the baseline mean',
    'rounds_margin_not_above_baseline': 'k or more trial rounds with margin <= the baseline ref ("mean"|"median"|"worst")',
    'late_restart_no_gain': 'a stall restart fires at minute >= after_min in >= min_rounds rounds, and in none of them a '
                            'search started at >= after_min makes the final pick or gains >= min_gain over the round best '
                            'at its start',
    'final_below_restart_best': 'in >= min_rounds rounds the final pick\'s local score is more than loss below the round '
                                'best at the last stall restart',
    'rounds_gain_after_minute_below': 'k or more rounds where the final local minus the round best at `minute` < value',
    'carry_no_new_record': 'the carry fires (>= 1 elite) in >= min_rounds rounds and no carried search ever gains >= '
                           'min_gain over the round best at its start',
    'restart_minutes_to_record_not_below': 'over restarts with >= min_left_min left where the carry fired: the median '
                                           'minutes to pass the round best at the restart (never = inf) is not below '
                                           'value_min - by_min',
    'peaks_lead_rounds_below': 'the peak portfolio took the round\'s lead (a [v2-peaks] ... LEADS line) in fewer than k '
                               'of the trial rounds',
}


def sha(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(',', ':'), default=str).encode()).hexdigest()


def record_sha(rec):
    return sha({k: v for k, v in rec.items() if k != 'sha256'})


def validate(tp):
    """None, or why the trial_protocol is not usable."""
    if not isinstance(tp, dict):
        return 'not an object'
    try:
        n = int(tp.get('rounds'))
    except (TypeError, ValueError):
        return 'rounds is not a number'
    if not 2 <= n <= 12:
        return f'rounds {n} outside 2..12'
    conds = tp.get('reject_if')
    if not isinstance(conds, list) or not conds:
        return 'no reject_if conditions'
    ids = set()
    for c in conds:
        if not isinstance(c, dict) or c.get('kind') not in KINDS:
            return f'unknown condition kind {c.get("kind") if isinstance(c, dict) else c!r} (allowed: {sorted(KINDS)})'
        need = KINDS[c['kind']][0]
        miss = [k for k in need if k not in (c.get('params') or {})]
        if miss:
            return f'{c["kind"]} lacks params {miss}'
        if not c.get('id') or c['id'] in ids:
            return 'every condition needs its own id'
        ids.add(c['id'])
        if not c.get('text'):
            return f'{c["id"]}: no text (the proposal\'s words)'
    return None


# ---- the incumbent and its baseline -------------------------------------------------------------------------------
def newest_manifest():
    ms = sorted(p for p in Path(CP.MANIFESTS).glob('20*') if (p / 'start.json').exists())
    return ms[-1] if ms else None


def incumbent(manifest=None):
    """The live policy now: from the newest round manifest (the round in progress)."""
    md = Path(manifest) if manifest else newest_manifest()
    if md is None:
        return None
    start = json.loads((md / 'start.json').read_text())
    pol = CP.policy_of(start)
    return {'version': pol['version'], 'commit': pol['loaded_commit'], 'settings_sha256': pol['settings_sha256'],
            'switches_sha256': sha(pol['switches']), 'seen_in': md.name}


def baseline(version, n=BASE_N):
    caps = []
    for p in CP.captures_dir().glob('round_*.json'):
        try:
            c = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        pub = c.get('published') or {}
        if (((c.get('live') or {}).get('policy') or {}).get('version') == version and CP.is_final(pub)
                and pub.get('margin') is not None):
            caps.append(c)
    caps.sort(key=lambda c: CP.t_of(c['round_id']))
    rows = [{'round': c['round_id'], 'round_key': c['round_key'], 'margin': c['published']['margin'],
             'outcome': c['published'].get('outcome'), 'rank': ((c['published'].get('ours') or {}).get('apollo') or {})
             .get('rank')} for c in caps[-n:]]
    m = [r['margin'] for r in rows]
    return {'policy_version': version, 'rounds': rows, 'n': len(rows), 'rule': BASE_RULE,
            'mean_margin': (sum(m) / len(m)) if m else None, 'median_margin': statistics.median(m) if m else None,
            'worst_margin': min(m) if m else None, 'wins': sum(1 for r in rows if r['outcome'] == 'win')}


# ---- the trial's full identity (Boris 2026-12-03 review: "Bind every trial round to the expected full effective policy
# and relevant versions; otherwise mark it confounded") -----------------------------------------------------------------
IDENTITY_FIELDS = ('commit', 'diff_files', 'settings', 'scorer_blobs', 'recovery_switches')
#: operational switches that never change the search: not part of a trial's identity (2026-12-03: the miner restarted
#: once with MINOS_ALLOW_RESUBMIT=1 to retry a round; its process keeps the value until its next restart)
OPERATIONAL = ('MINOS_ALLOW_RESUBMIT', 'MINER_PAY_FOR_RESUBMISSIONS')


def identity_of(start):
    """A round's full effective policy from its manifest start.json: the loaded commit, uncommitted files, EVERY setting,
    the scorer blobs, the recovery switches (the search-space hash is per round -- its region -- and stays out)."""
    c = start.get('code') or {}
    return {'commit': c.get('loaded_commit'), 'diff_files': sorted(c.get('diff_files') or []),
            'settings': dict(start.get('settings') or {}), 'scorer_blobs': c.get('scorer_blobs'),
            'recovery_switches': (start.get('recovery') or {}).get('switches')}


def expected_identity(rec):
    """The trial's expected identity: the incumbent's (the manifest the record names) with the bundle's settings, at
    the bundle's commit. None when that manifest is gone."""
    md = Path(CP.MANIFESTS) / str((rec.get('incumbent') or {}).get('seen_in') or '')
    try:
        start = json.loads((md / 'start.json').read_text())
    except (OSError, ValueError):
        return None
    ident = identity_of(start)
    ident['settings'].update({k: str(v) for k, v in ((rec.get('change') or {}).get('env') or {}).items()})
    ident['commit_prefix'] = str((rec.get('change') or {}).get('to_commit') or '')
    return ident


def identity_diff(expected, got):
    """[what differs] between the expected identity and a round's (empty: the round ran exactly the trial)."""
    out = []
    cp = expected.get('commit_prefix') or ''
    if not str(got.get('commit') or '').startswith(cp) or not got.get('commit'):
        out.append(f'commit {str(got.get("commit"))[:10]} is not {cp}')
    for k in ('diff_files', 'scorer_blobs', 'recovery_switches'):
        if expected.get(k) != got.get(k):
            out.append(f'{k} differ')
    es, gs = expected.get('settings') or {}, got.get('settings') or {}
    sd = sorted(k for k in set(es) | set(gs) if k not in OPERATIONAL and str(es.get(k)) != str(gs.get(k)))
    if sd:
        out.append('settings differ: ' + ', '.join(f'{k}={gs.get(k)!r} (expected {es.get(k)!r})' for k in sd[:6])
                   + (f' and {len(sd) - 6} more' if len(sd) > 6 else ''))
    return out


def trial_protocol_of(s):
    """(the proposal's machine-readable trial protocol, where it came from) or (None, why)."""
    p = s.get('proposal') or {}
    if p.get('trial_protocol'):
        return p['trial_protocol'], 'the proposal'
    if s.get('trial_protocol'):
        return s['trial_protocol'], 'the proposer\'s restatement (the protocol step)'
    f = C.HANDOFFS / s.get('cycle_id', '') / 'trial_protocol.json'
    if f.exists():
        try:
            tp = json.loads(f.read_text())
        except ValueError:
            return None, f'{f} is not JSON'
        return tp, str(f)
    return None, 'the proposal has no machine-readable trial_protocol (nor handoffs/<cycle>/trial_protocol.json)'


def freeze(s, bundle_id, env, from_commit, to_commit, inc=None, now=None):
    """-> (record, None) or (None, why)."""
    tp, src = trial_protocol_of(s)
    if tp is None:
        return None, src
    err = validate(tp)
    if err:
        return None, f'the trial protocol ({src}) is invalid: {err}'
    inc = inc or incumbent()
    if not inc or not inc.get('version'):
        return None, 'the incumbent policy is unreadable (no round manifest)'
    base = baseline(inc['version'])
    if base['n'] < MIN_BASE:
        return None, (f'only {base["n"]} scored round(s) ran the incumbent {inc["version"]}: the baseline needs '
                      f'{MIN_BASE}')
    p = s['proposal']
    rec = {'protocol_version': PROTOCOL_VERSION, 'bundle': bundle_id, 'cycle': s.get('cycle_id'),
           'proposal_id': p.get('proposal_id'), 'proposal_sha256': p.get('frozen_sha256'),
           'change': {'env': dict(env), 'from_commit': from_commit, 'to_commit': to_commit},
           'incumbent': inc, 'trial': {'rounds': int(tp['rounds']), 'which': TRIAL_RULE}, 'baseline': base,
           'reject_if': [{'id': c['id'], 'kind': c['kind'], 'params': c['params'], 'text': c['text'],
                          'decides': KINDS[c['kind']][1]} for c in tp['reject_if']],
           'keep_if': KEEP_RULE, 'abort_if': ABORTS,
           'source': {'protocol_from': src, 'proposal_reject_if': p.get('reject_if'),
                      'note': tp.get('note')},
           'frozen_at': time.time() if now is None else now}
    rec['sha256'] = record_sha(rec)
    return rec, None


def load(path):
    """The record at `path` if its hash is intact, else (None, why)."""
    try:
        rec = json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        return None, f'no protocol record: {e}'
    if rec.get('sha256') != record_sha(rec):
        return None, 'the protocol record was changed after it was frozen (sha256 mismatch)'
    return rec, None


# ---- per-round mechanics ------------------------------------------------------------------------------------------
R_RESTART = re.compile(r'\[v2-restart\] search #(\d+) (\(THE WAY HOME\) )?starts at round minute ([\d.]+)')
R_STALLED_BEST = re.compile(r'its best ([\d.]+)')
R_CARRY = re.compile(r'\[v2-restart\] search #(\d+): CARRY (\d+) config\(s\) around (\d+) area elite')
#: the miner's own measure of a restarted search (asked of the carry build, Boris 2026-12-03 item 2): on every new best of
#: a restarted search, its gain over its parent and over the best anywhere in the round before it
NEWBEST_LINE = ('[v2-restart] search #{n} new best {score:.4f}: {gain_parent:+.4f} over its parent {parent:.4f}, '
                '{gain_round:+.4f} over the round best {round_best:.4f}')
R_NEWBEST = re.compile(r'\[v2-restart\] search #(\d+) new best ([\d.]+): ([+-][\d.]+) over its parent ([\d.]+), '
                       r'([+-][\d.]+) over the round best ([\d.]+)')


def done_rows(round_key, smac3=None):
    """[(start_ts, finish_ts, score, config_id, search id or None)] of the round's scored evaluations; the search id is
    the engine's own (a row's `search`, the search that dispatched it) when the code records it."""
    path = Path(smac3 or CP.SMAC3) / round_key / 'trials.jsonl'
    out = []
    with open(path, 'rb') as f:
        for ln in f:
            if b'"DONE"' not in ln[:40]:
                continue
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            sc = e.get('score')
            if sc is None or e.get('failed') or e.get('status') not in (None, 'SUCCESS'):
                continue
            out.append((float(e.get('start_ts') or e.get('finish_ts') or 0), float(e.get('finish_ts') or 0), float(sc),
                        e.get('config_id'), e.get('search')))
    return out


R_ROUND_END = re.compile(r'Submission ID:|\[early-submit\] round end')
R_PEAK_LEADS = re.compile(r'\[v2-peaks\] P\d+ LEADS')
R_PEAKS_ON = re.compile(r'\[v2-peaks\] ON at minute')
#: the ENGINE's own per-search accounting at the round end (scripts/solver_v2/supply/restart.py:495, on 2c12fd7):
#: '[v2-restart] round: 4 search(es) -- #0 min 0.0-22.5 best 87.8448, ...; #3 (home) min 58.4-end best 87.9001, ...;
#: the final config came from search #1' -- each search's own best and the final config's search, exactly
R_ROUND_LINE = re.compile(r'\[v2-restart\] round: \d+ search\(es\) -- (.*)')
R_SEARCH_PART = re.compile(r'#(\d+)( \(home\))? min ([\d.]+)-(?:[\d.]+|end) best ([\d.]+)')
R_FINAL_SEARCH = re.compile(r'the final config came from search #(\d+)')


def mechanics(cap, seg_lines, rows):
    """One round's restart story: every restart with its window, the round best when it started, its own best, the
    gains over its parent (the stalled search's best) and over the round best, the minutes to pass the round best, the
    carry; the final pick and the round best at each restart."""
    t0 = CP.t_of(cap['round_id'])
    rows = [tuple(r) + (None,) * (5 - len(r)) for r in rows]
    rs, logged, engine, final_search = [], {}, {}, None
    for ln in seg_lines:
        m = R_ROUND_LINE.search(ln)
        if m:
            for part in m.group(1).split('; #'):
                mp = R_SEARCH_PART.search('#' + part.lstrip('#'))
                if mp:
                    engine[int(mp.group(1))] = float(mp.group(4))
            mf = R_FINAL_SEARCH.search(ln)
            if mf:
                final_search = int(mf.group(1))
            continue
        m = R_NEWBEST.search(ln)
        if m:
            k = int(m.group(1))
            v = logged.setdefault(k, {'best': -math.inf, 'gain_parent': -math.inf, 'gain_round': -math.inf, 'n': 0})
            v['n'] += 1
            v['best'] = max(v['best'], float(m.group(2)))
            v['gain_parent'] = max(v['gain_parent'], float(m.group(3)))
            v['gain_round'] = max(v['gain_round'], float(m.group(5)))
            continue
        m = R_RESTART.search(ln)
        if m:
            ts = LL.ts_of(ln[:26])
            pb = R_STALLED_BEST.search(ln)
            rs.append({'n': int(m.group(1)), 'home': bool(m.group(2)), 'minute': float(m.group(3)), 'ts': ts,
                       'parent_best': float(pb.group(1)) if pb and not m.group(2) else None, 'carry': None})
            continue
        m = R_CARRY.search(ln)
        if m:
            for r in rs:
                if r['n'] == int(m.group(1)):
                    r['carry'] = {'configs': int(m.group(2)), 'elites': int(m.group(3))}
    by_finish = sorted(rows, key=lambda r: r[1])
    fin_ts = [r[1] for r in by_finish]
    run_best, b = [], -math.inf
    for r in by_finish:
        b = max(b, r[2])
        run_best.append(b)

    def best_before(t):
        lo, hi = 0, len(fin_ts)
        while lo < hi:
            mid = (lo + hi) // 2
            if fin_ts[mid] <= t:
                lo = mid + 1
            else:
                hi = mid
        return run_best[lo - 1] if lo else None
    final = (((cap.get('live') or {}).get('posted') or {}).get('final') or {})
    fcfg = final.get('config')
    frow = min((r for r in rows if r[3] == fcfg), key=lambda r: r[0], default=None) if fcfg else None
    first_seen = {}                                   # a config belongs to the search that first evaluated it
    for x in rows:
        if x[3] not in first_seen or x[0] < first_seen[x[3]]:
            first_seen[x[3]] = x[0]
    by_id = any(x[4] is not None for x in rows)       # the engine's own search ids: exact attribution
    for i, r in enumerate(rs):
        end = rs[i + 1]['ts'] if i + 1 < len(rs) else math.inf
        if by_id:
            own = [x for x in rows if x[4] is not None and int(x[4]) == r['n']]
        else:                                         # dispatched in the window: in-flight work of the previous
            own = [x for x in rows if r['ts'] <= first_seen.get(x[3], x[0]) < end]   # search started before it
        rb = best_before(r['ts'])
        sb = max((x[2] for x in own), default=None)
        first = min((x[1] for x in own if rb is not None and x[2] > rb), default=None)
        fin = (int(frow[4]) == r['n']) if (by_id and frow and frow[4] is not None) else \
            bool(frow and r['ts'] <= first_seen.get(frow[3], frow[0]) < end)
        r.update(round_best_at_start=rb, search_best=sb,
                 gain_over_round_best=(sb - rb) if sb is not None and rb is not None else None,
                 gain_over_parent=(sb - r['parent_best']) if sb is not None and r['parent_best'] is not None else None,
                 minutes_to_record=((first - r['ts']) / 60.0) if first else None,
                 left_min=72.0 - r['minute'] if r['minute'] is not None else None, produced_final=fin,
                 attribution=('the engine\'s search ids' if by_id else
                              'dispatch-time window (APPROXIMATE: this round\'s rows carry no search id)'))
        if r['n'] in engine:
            # the engine's round line: this search's own best and whether it made the final config -- exact
            eb = engine[r['n']]
            r.update(search_best=eb, gain_over_round_best=(eb - rb) if rb is not None else None,
                     gain_over_parent=(eb - r['parent_best']) if r['parent_best'] is not None else None,
                     attribution='the engine\'s round line (its search bests and the final config\'s search)')
            if final_search is not None:
                r['produced_final'] = final_search == r['n']
        lg = logged.get(r['n'])
        if lg:
            # the miner's own lines: its search's best is exact; the PROTOCOL's gain is that best minus the round's
            # best when the search started (Boris 2026-12-03: two +0.004 steps are +0.008, not the largest step)
            r.update(search_best=lg['best'], new_bests=lg['n'],
                     gain_over_round_best=(lg['best'] - rb) if rb is not None else None,
                     max_step_over_round_best=lg['gain_round'], max_gain_over_parent=lg['gain_parent'],
                     gain_over_parent=(lg['best'] - r['parent_best']) if r['parent_best'] is not None else None,
                     measured_by='the miner log (new-best lines) + the trial store (the round best at the start)')
    curve = dict((m, v) for m, v in (((cap.get('search') or {}).get('curve')) or []))
    # EVIDENCE COMPLETENESS (Boris 2026-12-03: "Incomplete mechanics can count as a successful check"): a missing piece
    # makes every mechanism condition UNKNOWN for this round, never a passed check
    missing = []
    if not seg_lines:
        missing.append('no miner-log segment')
    elif not any(R_ROUND_END.search(ln) for ln in seg_lines):
        missing.append('the log segment does not reach the round end (truncated)')
    if not rows:
        missing.append('no scored rows in the trial store')
    if not fcfg or final.get('local') is None:
        missing.append('the final pick is unknown')
    elif frow is None:
        missing.append('the final pick is not in the trial store')
    return {'round': cap['round_id'], 'round_key': cap['round_key'], 't0': t0, 'restarts': rs,
            'final_config': fcfg, 'final_local': final.get('local'), 'round_best': run_best[-1] if run_best else None,
            'local_at_minute': {str(k): v for k, v in curve.items()}, 'computed_at': time.time(),
            'peaks_on': any(R_PEAKS_ON.search(ln) for ln in seg_lines or ()),
            'peaks_led': sum(1 for ln in seg_lines or () if R_PEAK_LEADS.search(ln)),
            'complete': not missing, 'missing': missing, 'attribution_exact': by_id or bool(engine),
            'engine_searches': engine, 'final_search': final_search,
            'evidence': {'segment_lines': len(seg_lines or []), 'rows': len(rows)}}


# ---- evaluation ---------------------------------------------------------------------------------------------------
def _stall(rs):
    return [r for r in rs if not r['home']]


def _cond(c, trial, mech, base, n_total, complete):
    """-> {'id', 'holds': True|False|None, 'detail'}: None = not decided yet."""
    k, p = c['kind'], c['params']
    margins = [r['margin'] for r in trial if r.get('margin') is not None]
    ms = [mech.get(r['round_key']) for r in trial]
    if k == 'mean_margin_below_baseline':
        if not complete:
            return None, f'{len(margins)} of {n_total} rounds'
        mean = sum(margins) / len(margins)
        thr = base['mean_margin'] - float(p['delta'])
        return mean < thr, f'trial mean {mean:+.4f} vs the threshold {thr:+.4f} (baseline {base["mean_margin"]:+.4f})'
    if k == 'mean_margin_not_above_baseline':
        rows = trial
        if p.get('rounds') == 'carry_fired':
            rows = [r for r, m in zip(trial, ms) if m and any((x.get('carry') or {}).get('elites', 0) >= 1
                                                             for x in m['restarts'])]
        if not complete:
            return None, f'{len(trial)} of {n_total} rounds'
        mm = [r['margin'] for r in rows if r.get('margin') is not None]
        if not mm:
            return True, 'no trial round where it fired'
        mean = sum(mm) / len(mm)
        return mean <= base['mean_margin'], f'mean {mean:+.4f} over {len(mm)} round(s) vs baseline {base["mean_margin"]:+.4f}'
    if k == 'rounds_margin_not_above_baseline':
        ref = base[{'mean': 'mean_margin', 'median': 'median_margin', 'worst': 'worst_margin'}[p['ref']]]
        bad = [r['round'] for r in trial if r.get('margin') is not None and r['margin'] <= ref]
        if len(bad) >= int(p['k']):
            return True, f'{len(bad)} round(s) at or below the baseline {p["ref"]} {ref:+.4f}: {bad}'
        return (False if complete else None), f'{len(bad)} of {int(p["k"])} needed (baseline {p["ref"]} {ref:+.4f})'
    if any(m is None for m in ms):
        return None, 'UNKNOWN: the mechanics of a trial round are not computed yet'
    bad = [f'{m["round"]}: {"; ".join(m.get("missing") or ["incomplete"])}' for m in ms if not m.get('complete', False)]
    if bad:
        return None, 'UNKNOWN: incomplete evidence -- ' + ' | '.join(bad)
    if k == 'late_restart_no_gain':
        a, g = float(p['after_min']), float(p['min_gain'])
        fired = [m for m in ms if any(r['minute'] >= a for r in _stall(m['restarts']))]
        helped = [m['round'] for m in fired if any(r['minute'] >= a and (r['produced_final'] or
                                                                         (r['gain_over_round_best'] or -1) >= g)
                                                   for r in m['restarts'])]
        if not complete:
            return None, f'fired in {len(fired)} round(s), helped in {len(helped)} so far'
        return (len(fired) >= int(p['min_rounds']) and not helped), \
            f'a stall restart at minute >= {a:g} fired in {len(fired)} round(s); a late search helped in {len(helped)}'
    if k == 'final_below_restart_best':
        loss, bad = float(p['loss']), []
        for m in ms:
            st = _stall(m['restarts'])
            if st and st[-1]['round_best_at_start'] is not None and m['final_local'] is not None \
                    and st[-1]['round_best_at_start'] - m['final_local'] > loss:
                bad.append(f'{m["round"]} final {m["final_local"]:.4f} < {st[-1]["round_best_at_start"]:.4f}')
        if len(bad) >= int(p['min_rounds']):
            return True, '; '.join(bad)
        return (False if complete else None), f'{len(bad)} of {int(p["min_rounds"])} rounds so far'
    if k == 'rounds_gain_after_minute_below':
        mn, v, bad = str(p['minute']), float(p['value']), []
        for m in ms:
            at = m['local_at_minute'].get(mn)
            if at is not None and m['final_local'] is not None and m['final_local'] - at < v:
                bad.append(f'{m["round"]} {m["final_local"] - at:+.4f}')
        if len(bad) >= int(p['k']):
            return True, '; '.join(bad)
        return (False if complete else None), f'{len(bad)} of {int(p["k"])} rounds so far'
    if k == 'carry_no_new_record':
        g = float(p['min_gain'])
        fired = [m for m in ms if any((r.get('carry') or {}).get('elites', 0) >= 1 for r in m['restarts'])]
        rec_ = [m['round'] for m in fired if any((r.get('carry') or {}).get('elites', 0) >= 1
                                                 and (r['gain_over_round_best'] or -1) >= g for r in m['restarts'])]
        if not complete:
            return None, f'carry fired in {len(fired)} round(s), a new round record in {len(rec_)}'
        return (len(fired) >= int(p['min_rounds']) and not rec_), \
            f'carry fired in {len(fired)} round(s); a carried search set a new round record in {len(rec_)}'
    if k == 'peaks_lead_rounds_below':
        led = [m['round'] for m in ms if (m.get('peaks_led') or 0) > 0]
        if not complete:
            return None, f'the portfolio led in {len(led)} round(s) so far'
        return len(led) < int(p['k']), f'the portfolio took the round\'s lead in {len(led)} of {len(ms)} round(s)'
    if k == 'restart_minutes_to_record_not_below':
        xs = [r['minutes_to_record'] if r['minutes_to_record'] is not None else math.inf
              for m in ms for r in m['restarts'] if not r['home'] and (r.get('carry') or {}).get('elites', 0) >= 1
              and (r['left_min'] or 0) >= float(p['min_left_min'])]
        if not complete:
            return None, f'{len(xs)} carried restart(s) so far'
        if not xs:
            return True, 'no carried restart with enough time left'
        med = statistics.median(xs)
        thr = float(p['value_min']) - float(p['by_min'])
        return not (med < thr), f'median {med:.1f} min to pass the round best vs the threshold {thr:.1f} min'
    return None, f'unknown kind {k}'


def evaluate(rec, trial, mech):
    """trial: the trial rounds in order [{'round', 'round_key', 'margin', 'outcome'}]; mech: {round_key: mechanics}.
    -> {'verdict': None | 'KEEP' | 'ROLLBACK', 'n', 'conditions': [...]}"""
    n_total = int(rec['trial']['rounds'])
    tr = trial[:n_total]
    complete = len(tr) >= n_total
    out = []
    for c in rec['reject_if']:
        holds, detail = _cond(c, tr, mech, rec['baseline'], n_total, complete)
        out.append({'id': c['id'], 'kind': c['kind'], 'text': c['text'], 'holds': holds, 'detail': detail})
    if any(c['holds'] is True for c in out):
        verdict = 'ROLLBACK'
    elif complete and all(c['holds'] is False for c in out):
        verdict = 'KEEP'
    else:
        verdict = None
    return {'verdict': verdict, 'n': len(tr), 'of': n_total, 'conditions': out}
